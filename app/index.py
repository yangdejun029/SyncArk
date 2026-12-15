"""同舟 本地索引：把「这台机器上这棵树里有什么」记成 SQLite，之后只扫变了的目录。

设计原则（重要）：
  1. 索引只用来「缩小范围 + 算进度 + 切并行片」，绝不用来决定某个文件不用传。
     最终每个文件要不要传，仍然交给 rsync 自己比对（--files-from 只缩小它要看的范围）。
  2. 一棵树一份索引，主键 (设备, 真实路径)。任务只是引用树，不复制索引。
  3. 索引缺了、坏了、格式不对，一律回退到全量扫描，不影响同步正确性。

表结构：
  trees        一棵树的元信息：gen 单调递增，每轮扫描 +1
  dirs         目录缓存：记每个目录的 mtime。mtime 没变就整棵子树跳过，这是增量的关键
  entries      文件/目录条目：rel, size, mtime, ino, is_dir, gen
  tombs        墓碑：被删掉的路径。不记墓碑的话对端永远以为它还在
  peer_trees   对端索引快照的元信息（我只是缓存它告诉我的）
  peer_entries 对端索引的条目缓存，按 (peer_id, root) 存

gen 的用法：每次扫描把树 gen +1，这一轮动过的条目写上这个 gen。
对端要增量时问「since=你上次拿到的 gen」，只回 gen 更大的条目和墓碑，
几十万文件第二次起通常只有几十上百条。
"""

import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS trees (
    root       TEXT PRIMARY KEY,
    device     TEXT,
    gen        INTEGER NOT NULL DEFAULT 0,
    scanned_at REAL    NOT NULL DEFAULT 0,
    entries    INTEGER NOT NULL DEFAULT 0,
    bytes      INTEGER NOT NULL DEFAULT 0,
    complete   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dirs (
    root  TEXT NOT NULL,
    rel   TEXT NOT NULL,
    mtime REAL NOT NULL,
    gen   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (root, rel)
);
CREATE TABLE IF NOT EXISTS entries (
    root   TEXT NOT NULL,
    rel    TEXT NOT NULL,
    size   INTEGER NOT NULL DEFAULT 0,
    mtime  REAL    NOT NULL DEFAULT 0,
    ino    INTEGER NOT NULL DEFAULT 0,
    is_dir INTEGER NOT NULL DEFAULT 0,
    gen    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (root, rel)
);
CREATE INDEX IF NOT EXISTS idx_entries_gen ON entries(root, gen);
CREATE TABLE IF NOT EXISTS tombs (
    root TEXT NOT NULL,
    rel  TEXT NOT NULL,
    gen  INTEGER NOT NULL DEFAULT 0,
    at   REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (root, rel)
);
CREATE INDEX IF NOT EXISTS idx_tombs_gen ON tombs(root, gen);
CREATE TABLE IF NOT EXISTS peer_trees (
    peer_id    TEXT NOT NULL,
    root       TEXT NOT NULL,
    gen        INTEGER NOT NULL DEFAULT 0,
    entries    INTEGER NOT NULL DEFAULT 0,
    bytes      INTEGER NOT NULL DEFAULT 0,
    scanned_at REAL NOT NULL DEFAULT 0,
    fetched_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (peer_id, root)
);
CREATE TABLE IF NOT EXISTS peer_entries (
    peer_id TEXT NOT NULL,
    root    TEXT NOT NULL,
    rel     TEXT NOT NULL,
    size    INTEGER NOT NULL DEFAULT 0,
    mtime   REAL    NOT NULL DEFAULT 0,
    is_dir  INTEGER NOT NULL DEFAULT 0,
    gen     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (peer_id, root, rel)
);
CREATE INDEX IF NOT EXISTS idx_peer_entries_gen ON peer_entries(peer_id, root, gen);
"""

MTIME_TOL = 2.0  # FAT/SMB 的 mtime 精度常是 2 秒，判等时给点余量


class Index:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    # ---------- 基础 ----------
    def tree(self, root):
        row = self.db.execute("SELECT * FROM trees WHERE root=?", (root,)).fetchone()
        return dict(row) if row else None

    def head(self, root):
        t = self.tree(root)
        if not t:
            return {"root": root, "gen": 0, "entries": 0, "bytes": 0,
                    "scanned_at": 0, "complete": 0}
        return {"root": root, "gen": t["gen"], "entries": t["entries"],
                "bytes": t["bytes"], "scanned_at": t["scanned_at"],
                "complete": t["complete"]}

    def forget(self, root):
        with self.db:
            for t in ("trees", "dirs", "entries", "tombs"):
                self.db.execute(f"DELETE FROM {t} WHERE root=?", (root,))

    # ---------- 扫描 ----------
    def scan(self, root, device="", excludes=None, max_seconds=None, progress=None, dir_cache=False):
        """扫描/更新一棵树。

        默认整棵树都走一遍（readdir + stat），因为「目录 mtime」只在增删改名时变，
        文件内容被就地改写时父目录 mtime 不变——只靠目录 mtime 会漏掉修改，漏传是不可接受的。
        全量 stat 走一遍在 10 万文件上约 1-2 秒（本地盘），远小于对端跨网络遍历一次。
        dir_cache=True 时才用目录 mtime 跳过整棵子树，那是给「已知有外部事件监控」的场景提速用的。

        返回 {"gen","entries","bytes","scanned_dirs","skipped_dirs","elapsed"}
        """
        root = os.path.abspath(root).rstrip("/") or "/"
        if not os.path.isdir(root):
            raise NotADirectoryError(root)
        excludes = excludes or []
        started = time.time()
        with self.db:
            row = self.db.execute("SELECT gen FROM trees WHERE root=?", (root,)).fetchone()
            cur_gen = row["gen"] if row else 0
            gen = cur_gen + 1          # 只是候选号，最后确认有变化才生效
            self.db.execute(
                "INSERT INTO trees(root, device, gen, scanned_at, complete) VALUES(?,?,?,?,0) "
                "ON CONFLICT(root) DO UPDATE SET device=excluded.device",
                (root, device, gen, started))
        stats = {"gen": gen, "scanned_dirs": 0, "skipped_dirs": 0, "files": 0, "bytes": 0,
                 "changed": 0}
        seen = set()          # 本轮见过的 rel（用来判墓碑）
        cutoff = (started + max_seconds) if max_seconds else None
        truncated = False

        # 手写栈遍历：大目录深度用递归会栈溢出
        stack = [""]
        while stack:
            rel = stack.pop()
            if cutoff and time.time() > cutoff:
                truncated = True
                break
            full = os.path.join(root, rel) if rel else root
            try:
                st = os.stat(full)
            except OSError:
                continue
            old = self.db.execute("SELECT mtime FROM dirs WHERE root=? AND rel=?",
                                  (root, rel)).fetchone() if dir_cache else None
            if old and abs(old["mtime"] - st.st_mtime) < 1e-6:
                # 目录没动过：整棵子树跳过，只把它标记为「本轮仍然存在」
                stats["skipped_dirs"] += 1
                seen.add(rel)
                for r in self.db.execute(
                        "SELECT rel FROM entries WHERE root=? AND rel LIKE ?",
                        (root, (rel + "/%") if rel else "%")):
                    seen.add(r["rel"])
                continue
            stats["scanned_dirs"] += 1
            with self.db:
                cur = self.db.execute("INSERT INTO dirs(root, rel, mtime, gen) VALUES(?,?,?,?) "
                                "ON CONFLICT(root, rel) DO UPDATE SET mtime=excluded.mtime, gen=excluded.gen "
                                "WHERE dirs.mtime<>excluded.mtime",
                                (root, rel, st.st_mtime, gen))
                stats["changed"] += 1 if cur.rowcount else 0
                # 目录本身也是一条目（rsync 需要建目录）
                self.db.execute("INSERT INTO entries(root, rel, size, mtime, ino, is_dir, gen) "
                                "VALUES(?,?,?,?,?,1,?) ON CONFLICT(root, rel) DO UPDATE "
                                "SET mtime=excluded.mtime, ino=excluded.ino, gen=excluded.gen "
                                "WHERE entries.mtime<>excluded.mtime OR entries.ino<>excluded.ino",
                                (root, rel, 0, st.st_mtime, st.st_ino, gen))
            seen.add(rel)
            try:
                names = os.listdir(full)
            except OSError:
                continue
            for name in names:
                child_rel = f"{rel}/{name}" if rel else name
                child = os.path.join(full, name)
                if _excluded(child_rel, excludes):
                    continue
                try:
                    cst = os.lstat(child)
                except OSError:
                    continue
                if os.path.isdir(child) and not os.path.islink(child):
                    stack.append(child_rel)
                    continue
                seen.add(child_rel)
                stats["files"] += 1
                stats["bytes"] += cst.st_size
                with self.db:
                    cur = self.db.execute(
                        "INSERT INTO entries(root, rel, size, mtime, ino, is_dir, gen) "
                        "VALUES(?,?,?,?,?,0,?) ON CONFLICT(root, rel) DO UPDATE SET "
                        "size=excluded.size, mtime=excluded.mtime, ino=excluded.ino, gen=excluded.gen "
                        "WHERE entries.size<>excluded.size OR entries.mtime<>excluded.mtime "
                        "   OR entries.ino<>excluded.ino",
                        (root, child_rel, cst.st_size, cst.st_mtime, cst.st_ino, gen))
                    stats["changed"] += 1 if cur.rowcount else 0
                if progress and stats["files"] % 5000 == 0:
                    progress(stats)
        # 墓碑：本轮没见到的（截断时不判，免得多余墓碑）
        if not truncated:
            missing = [r["rel"] for r in self.db.execute(
                "SELECT rel FROM entries WHERE root=? AND rel NOT LIKE '__deleted__%'", (root,))
                if r["rel"] not in seen]
            with self.db:
                for rel_m in missing:
                    self.db.execute("DELETE FROM entries WHERE root=? AND rel=?", (root, rel_m))
                    self.db.execute("INSERT INTO tombs(root, rel, gen, at) VALUES(?,?,?,?) "
                                    "ON CONFLICT(root, rel) DO UPDATE SET gen=excluded.gen, at=excluded.at",
                                    (root, rel_m, gen, time.time()))
                agg = self.db.execute(
                    "SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM entries WHERE root=? AND is_dir=0",
                    (root,)).fetchone()
                final_gen = gen if (stats["changed"] or missing) else cur_gen
                self.db.execute("UPDATE trees SET gen=?, scanned_at=?, entries=?, bytes=?, complete=? "
                                "WHERE root=?",
                                (final_gen, time.time(), agg["n"], agg["b"],
                                 0 if truncated else 1, root))
                stats["gen"] = final_gen
        stats["elapsed"] = round(time.time() - started, 2)
        stats["bytes_total"] = self.head(root)["bytes"]
        stats["entries_total"] = self.head(root)["entries"]
        return stats

    # ---------- 增量导出（给对端拉）----------
    def delta(self, root, since=0, limit=5000, cursor=""):
        rows = self.db.execute(
            "SELECT rel, size, mtime, is_dir, gen FROM entries "
            "WHERE root=? AND gen>? AND rel>? ORDER BY rel LIMIT ?",
            (root, since, cursor, limit)).fetchall()
        tombs = self.db.execute(
            "SELECT rel, gen FROM tombs WHERE root=? AND gen>? AND rel>? ORDER BY rel LIMIT ?",
            (root, since, cursor, limit)).fetchall()
        items = [{"rel": r["rel"], "size": r["size"], "mtime": r["mtime"],
                  "is_dir": r["is_dir"], "gen": r["gen"], "op": "put"} for r in rows]
        items += [{"rel": r["rel"], "gen": r["gen"], "op": "del"} for r in tombs]
        items.sort(key=lambda x: x["rel"])
        items = items[:limit]
        head = self.head(root)
        return {"root": root, "head": head,
                "items": items,
                "next": items[-1]["rel"] if len(items) >= limit else "",
                "done": len(items) < limit}

    # ---------- 对端索引缓存 ----------
    def apply_peer_delta(self, peer_id, root, items, head_gen=0, head_meta=None):
        with self.db:
            for it in items:
                if it.get("op") == "del":
                    self.db.execute("DELETE FROM peer_entries WHERE peer_id=? AND root=? AND rel=?",
                                    (peer_id, root, it["rel"]))
                else:
                    self.db.execute(
                        "INSERT INTO peer_entries(peer_id, root, rel, size, mtime, is_dir, gen) "
                        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(peer_id, root, rel) DO UPDATE SET "
                        "size=excluded.size, mtime=excluded.mtime, is_dir=excluded.is_dir, gen=excluded.gen",
                        (peer_id, root, it["rel"], it.get("size", 0), it.get("mtime", 0),
                         int(it.get("is_dir", 0)), it.get("gen", 0)))
            meta = head_meta or {}
            self.db.execute(
                "INSERT INTO peer_trees(peer_id, root, gen, entries, bytes, scanned_at, fetched_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(peer_id, root) DO UPDATE SET "
                "gen=excluded.gen, entries=excluded.entries, bytes=excluded.bytes, "
                "scanned_at=excluded.scanned_at, fetched_at=excluded.fetched_at",
                (peer_id, root, head_gen, meta.get("entries", 0), meta.get("bytes", 0),
                 meta.get("scanned_at", 0), time.time()))

    def peer_head(self, peer_id, root):
        row = self.db.execute("SELECT * FROM peer_trees WHERE peer_id=? AND root=?",
                              (peer_id, root)).fetchone()
        return dict(row) if row else {"peer_id": peer_id, "root": root, "gen": 0,
                                      "entries": 0, "bytes": 0, "scanned_at": 0, "fetched_at": 0}

    # ---------- 算候选 ----------
    def candidates(self, root, peer_id, peer_root, direction="push", limit=0):
        """我这边 vs 对端缓存，算出这一轮需要 rsync 去看的路径。

        direction=push：本机是源，要对端没有或不一样的
        direction=pull：对端是源，要本机没有或不一样的
        返回 (rels, stats)。注意：这只是「候选」，最终由 rsync 逐个判定。
        """
        if direction == "pull":
            rows = self.db.execute(
                "SELECT p.rel, p.size, p.mtime, p.is_dir, "
                "       l.size AS lsize, l.mtime AS lmtime, l.rel AS lrel "
                "FROM peer_entries p LEFT JOIN entries l "
                "  ON l.root=? AND l.rel=p.rel "
                "WHERE p.peer_id=? AND p.root=? AND p.is_dir=0",
                (root, peer_id, peer_root)).fetchall()
        else:
            rows = self.db.execute(
                "SELECT l.rel, l.size, l.mtime, l.is_dir, "
                "       p.size AS psize, p.mtime AS pmtime, p.rel AS prel "
                "FROM entries l LEFT JOIN peer_entries p "
                "  ON p.peer_id=? AND p.root=? AND p.rel=l.rel "
                "WHERE l.root=? AND l.is_dir=0",
                (peer_id, peer_root, root)).fetchall()
        need, need_bytes, seen = [], 0, 0
        for r in rows:
            seen += 1
            if direction == "pull":
                if r["lrel"] is None:
                    need.append(r["rel"]); need_bytes += r["size"]; continue
                if r["lsize"] != r["size"] or abs((r["lmtime"] or 0) - r["mtime"]) > MTIME_TOL:
                    need.append(r["rel"]); need_bytes += r["size"]
            else:
                if r["prel"] is None:
                    need.append(r["rel"]); need_bytes += r["size"]; continue
                if r["psize"] != r["size"] or abs((r["pmtime"] or 0) - r["mtime"]) > MTIME_TOL:
                    need.append(r["rel"]); need_bytes += r["size"]
        if limit:
            need = need[:limit]
        return need, {"compared": seen, "need": len(need), "need_bytes": need_bytes}

    def slice_files(self, root, rels, slices=1, out_dir="/tmp"):
        """按大小装箱把候选切成 N 片，写成 --files-from 清单，返回 [(path,bytes)]。"""
        rows = []
        CH = 500
        for i in range(0, len(rels), CH):
            chunk = rels[i:i + CH]
            q = ",".join("?" * len(chunk))
            rows += [(r["rel"], r["size"]) for r in self.db.execute(
                f"SELECT rel, size FROM entries WHERE root=? AND rel IN ({q})", [root] + chunk)]
        sizes = dict(rows)
        rels = sorted(rels, key=lambda r: -sizes.get(r, 0))
        buckets = [[] for _ in range(max(1, slices))]
        loads = [0] * len(buckets)
        for r in rels:
            i = loads.index(min(loads))
            buckets[i].append(r)
            loads[i] += sizes.get(r, 0)
        paths = []
        os.makedirs(out_dir, exist_ok=True)
        for i, b in enumerate(buckets):
            p = os.path.join(out_dir, f"slice-{i}.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(b))
            paths.append((p, loads[i]))
        return paths


def _excluded(rel, excludes):
    import fnmatch
    for pat in excludes:
        p = pat.strip().strip("/")
        if not p:
            continue
        if fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(os.path.basename(rel), p):
            return True
        if rel == p or rel.startswith(p + "/"):
            return True
    return False
