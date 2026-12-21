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


def _lp(path):
    r"""Windows 长路径：超过约 240 字符就加 \\?\ 前缀，绕开 260 的 MAX_PATH 上限。

    不加这个前缀时 os.stat / os.scandir 在深层目录上直接 OSError，
    以前这些条目被静默跳过，任务还会报「成功 0 个文件」，用户以为备份好了其实没传。
    """
    if os.name != "nt" or not path:
        return path
    p = path
    if p.startswith("\\\\?\\"):
        return p
    if len(p) < 240:
        return p
    p = p.replace("/", "\\")      # \\?\ 前缀不做分隔符归一，混用 / 会马上 WinError 123
    if p.startswith("\\\\"):                      # UNC：\\server\share → \\?\UNC\server\share
        return "\\\\?\\UNC\\" + p[2:]
    if len(p) >= 2 and p[1] == ":":
        return "\\\\?\\" + p
    return p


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
        try:
            self.db.execute("ALTER TABLE trees ADD COLUMN last_full REAL NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:
            pass
        self.db.commit()

    # ---------- 基础 ----------
    def tree(self, root):
        row = self.db.execute("SELECT * FROM trees WHERE root=?", (root,)).fetchone()
        return dict(row) if row else None

    def head(self, root):
        t = self.tree(root)
        if not t:
            return {"root": root, "gen": 0, "entries": 0, "bytes": 0,
                    "scanned_at": 0, "complete": 0, "last_full": 0}
        return {"root": root, "gen": t["gen"], "entries": t["entries"],
                "bytes": t["bytes"], "scanned_at": t["scanned_at"],
                "complete": t["complete"], "last_full": t.get("last_full") or 0}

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
        stats = {"gen": 0, "scanned_dirs": 0, "skipped_dirs": 0, "files": 0, "bytes": 0,
                 "changed": 0, "deleted": 0}
        cutoff = (started + max_seconds) if max_seconds else None
        truncated = False

        self.db.execute("PRAGMA synchronous=OFF")     # 这趟只写，不用每条等 fsync
        with self.db:                       # 整趟一个事务（原来每个文件一次 commit，10 万文件要 34 秒）
            row = self.db.execute("SELECT gen FROM trees WHERE root=?", (root,)).fetchone()
            cur_gen = row["gen"] if row else 0
            gen = cur_gen + 1
            self.db.execute(
                "INSERT INTO trees(root, device, gen, scanned_at, complete) VALUES(?,?,?,?,0) "
                "ON CONFLICT(root) DO UPDATE SET device=excluded.device",
                (root, device, gen, started))

            def _layer(rel):
                """把这一层已有的条目捞回来（含目录自身那条），一条 SQL 搞定。"""
                out = {}
                if rel:
                    prefix, hi = rel + "/", rel + "0"
                    rows = self.db.execute(
                        "SELECT rel, size, mtime, ino, is_dir FROM entries WHERE root=? "
                        "AND rel>=? AND rel<?", (root, prefix, hi))
                    depth = prefix.count("/")
                else:
                    # 根这一层没有前缀可用（文件名什么样都有），只能按「不含 /」筛
                    rows = self.db.execute(
                        "SELECT rel, size, mtime, ino, is_dir FROM entries WHERE root=? "
                        "AND instr(rel, '/')=0", (root,))
                    depth = 0
                for r in rows:
                    if r["rel"].count("/") == depth:
                        out[r["rel"]] = r
                me = self.db.execute("SELECT rel, size, mtime, ino, is_dir FROM entries "
                                     "WHERE root=? AND rel=?", (root, rel)).fetchone()
                if me:
                    out[rel] = me
                return out

            stack = [""]
            while stack:
                rel = stack.pop()
                if cutoff and time.time() > cutoff:
                    truncated = True
                    break
                full = os.path.join(root, rel) if rel else root
                try:
                    st = os.stat(_lp(full))
                except OSError:
                    stats["errors"] = stats.get("errors", 0) + 1
                    continue
                old_dir = self.db.execute("SELECT mtime FROM dirs WHERE root=? AND rel=?",
                                          (root, rel)).fetchone() if dir_cache else None
                dir_same = bool(old_dir and abs(old_dir["mtime"] - st.st_mtime) < 1e-6)
                if not dir_same:
                    stats["scanned_dirs"] += 1
                    had = _layer(rel)
                    prev = had.get(rel)
                    if not prev or abs(prev["mtime"] - st.st_mtime) > 1e-6 or not prev["is_dir"]:
                        self.db.execute(
                            "INSERT INTO entries(root, rel, size, mtime, ino, is_dir, gen) "
                            "VALUES(?,?,?,?,?,1,?) ON CONFLICT(root, rel) DO UPDATE SET "
                            "size=excluded.size, mtime=excluded.mtime, ino=excluded.ino, "
                            "is_dir=1, gen=excluded.gen",
                            (root, rel, 0, st.st_mtime, st.st_ino, gen))
                        stats["changed"] += 1
                    self.db.execute(
                        "INSERT INTO dirs(root, rel, mtime, gen) VALUES(?,?,?,?) "
                        "ON CONFLICT(root, rel) DO UPDATE SET mtime=excluded.mtime, gen=excluded.gen",
                        (root, rel, st.st_mtime, gen))
                else:
                    stats["skipped_dirs"] += 1
                    had = {}

                # scandir 一次拿到本层所有名字（找子目录必须做，这部分省不掉）
                head = full if full.endswith("/") else full + "/"
                try:
                    it = list(os.scandir(_lp(full)))
                except OSError:
                    stats["errors"] = stats.get("errors", 0) + 1
                    it = []
                seen_here = set()
                puts = []
                for de in it:
                    name = de.name
                    child_rel = f"{rel}/{name}" if rel else name
                    if excludes and _excluded(child_rel, excludes):
                        continue
                    if de.is_dir(follow_symlinks=False):
                        # 子目录也要记进 seen_here！不记的话，这一层的每个子目录都会被算成
                        # 「已经没了」，于是把整棵子树删掉+写墓碑，等下一轮扫描再原样加回来。
                        # 结果是 entries 和 tombs 里同一批 rel 各有一条，对端拉增量时
                        # 先 put 再 del，本地缓存永远被清空 → 每轮都重传全部文件。
                        seen_here.add(child_rel)
                        stack.append(child_rel)
                        continue
                    if dir_same:
                        continue                    # 这个目录没动过：文件就不用一个个 stat 了
                    try:
                        cst = de.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    child = head + name
                    seen_here.add(child_rel)
                    stats["files"] += 1
                    stats["bytes"] += cst.st_size
                    o = had.get(child_rel)
                    if (o and o["size"] == cst.st_size and abs(o["mtime"] - cst.st_mtime) < 1e-6
                            and o["ino"] == cst.st_ino and not o["is_dir"]):
                        stats["unchanged"] = stats.get("unchanged", 0) + 1
                        continue                # 没变：不动 gen，对端增量才不会虚高
                    puts.append((root, child_rel, cst.st_size, cst.st_mtime, cst.st_ino, 0, gen))
                if puts:
                    self.db.executemany(
                        "INSERT INTO entries(root, rel, size, mtime, ino, is_dir, gen) "
                        "VALUES(?,?,?,?,?,?,?) ON CONFLICT(root, rel) DO UPDATE SET "
                        "size=excluded.size, mtime=excluded.mtime, ino=excluded.ino, "
                        "is_dir=excluded.is_dir, gen=excluded.gen", puts)
                    stats["changed"] += len(puts)

                # 墓碑：这个目录动过时，才需要看有没有东西被删（目录没动必然没增删）
                if had:
                    gone = [k for k in had if k != rel and k not in seen_here]
                    if gone:
                        # 删掉的可能是整棵子树（Windows 上尤其常见：把一整个深层目录搬走/删掉）。
                        # 以前只给「文件」写墓碑，目录条目会一直赖在索引里，变成幽灵目录：
                        # 每轮任务都拿它去对端 mkdir，建不出来就整轮失败，而且源和目标都清理干净了
                        # 也自愈不了（得手工删 index.db）。这里改成目录连子孙一起埋。
                        victims, subtree_dirs = [], []
                        for k in gone:
                            if had[k]["is_dir"]:
                                subtree_dirs.append(k)
                                prefix, hi = k + "/", k + "0"
                                rows = self.db.execute(
                                    "SELECT rel FROM entries WHERE root=? AND rel>=? AND rel<?",
                                    (root, prefix, hi)).fetchall()
                                victims.extend(r["rel"] for r in rows)
                            else:
                                victims.append(k)
                        victims = sorted(set(victims))
                        # 目录自己的那条也算进 victims（文件那条循环里已经包含自身）
                        victims = sorted(set(victims) | set(subtree_dirs))
                        now = time.time()
                        self.db.executemany("DELETE FROM entries WHERE root=? AND rel=?",
                                            [(root, k) for k in victims])
                        self.db.executemany(
                            "INSERT INTO tombs(root, rel, gen, at) VALUES(?,?,?,?) "
                            "ON CONFLICT(root, rel) DO UPDATE SET gen=excluded.gen, at=excluded.at",
                            [(root, k, gen, now) for k in victims])
                        # 目录 mtime 缓存也要跟着清：否则同名目录被重新建出来时，
                        # 旧缓存可能让这一层被判定成「没动过」而整棵跳过。
                        for k in subtree_dirs:
                            self.db.execute("DELETE FROM dirs WHERE root=? AND (rel=? OR "
                                            "(rel>=? AND rel<?))", (root, k, k + "/", k + "0"))
                        stats["deleted"] = stats.get("deleted", 0) + len(victims)
                        stats["changed"] += len(victims)
                if progress and stats["files"] and stats["files"] % 50000 == 0:
                    progress(stats)

            agg = self.db.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM entries WHERE root=? AND is_dir=0",
                (root,)).fetchone()
            final_gen = gen if (stats["changed"] or truncated) else cur_gen
            self.db.execute("UPDATE trees SET gen=?, scanned_at=?, entries=?, bytes=?, complete=? "
                            "WHERE root=?",
                            (final_gen, time.time(), agg["n"], agg["b"],
                             0 if truncated else 1, root))
            if not dir_cache:       # 这一趟是逐文件真扫的，记下「上次全量」的时间
                self.db.execute("UPDATE trees SET last_full=? WHERE root=?", (time.time(), root))
            # 还在的条目不可能是「被删」的：把历史遗留的幽灵墓碑清掉
            # （老版本每扫一次就给整棵子树补一批假墓碑，不清的话对端永远同步不上）
            self.db.execute(
                "DELETE FROM tombs WHERE root=? AND rel IN (SELECT rel FROM entries WHERE root=?)",
                (root, root))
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
        # 只导「现在真的不在」的墓碑：同一个 rel 如果还活着，以 entries 为准，
        # 否则消费方按顺序 put→del，会把刚拿到的文件又删掉。
        tombs = self.db.execute(
            "SELECT t.rel, t.gen FROM tombs t WHERE t.root=? AND t.gen>? AND t.rel>? "
            "AND NOT EXISTS (SELECT 1 FROM entries e WHERE e.root=t.root AND e.rel=t.rel) "
            "ORDER BY t.rel LIMIT ?",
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
        # 先删后加：同一个 rel 万一同时带着 put 和 del（老版本生成的幽灵墓碑），
        # 以「现在还在」的 put 为准，别把刚写进去的条目又删掉。
        items = sorted(items, key=lambda x: (0 if x.get("op") == "del" else 1))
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

    def clear_peer(self, peer_id, root):
        """对端那棵树已经不在了（被删/换盘）：把我们的快照清掉，别拿它当准。"""
        with self.db:
            self.db.execute("DELETE FROM peer_entries WHERE peer_id=? AND root=?", (peer_id, root))
            self.db.execute("DELETE FROM peer_trees WHERE peer_id=? AND root=?", (peer_id, root))

    def peer_head(self, peer_id, root):
        row = self.db.execute("SELECT * FROM peer_trees WHERE peer_id=? AND root=?",
                              (peer_id, root)).fetchone()
        return dict(row) if row else {"peer_id": peer_id, "root": root, "gen": 0,
                                      "entries": 0, "bytes": 0, "scanned_at": 0, "fetched_at": 0}

    # ---------- 算候选 ----------
    def candidates(self, root, peer_id, peer_root, direction="push", limit=0):
        """我这边 vs 对端缓存，算出这一轮需要看的路径。

        direction=push：本机是源，要对端没有或不一样的
        direction=pull：对端是源，要本机没有或不一样的
        返回 (rels, stats)。注意：这只是「候选」，最终由 rsync / 引擎逐个判定。

        两边都按 rel 排序做归并，比 JOIN 快得多（几十万条时差好几秒）。
        """
        if direction == "pull":
            qa = ("SELECT rel, size, mtime FROM peer_entries WHERE peer_id=? AND root=? AND is_dir=0 "
                  "ORDER BY rel", (peer_id, peer_root))
            qb = ("SELECT rel, size, mtime FROM entries WHERE root=? AND is_dir=0 ORDER BY rel", (root,))
        else:
            qa = ("SELECT rel, size, mtime FROM entries WHERE root=? AND is_dir=0 ORDER BY rel", (root,))
            qb = ("SELECT rel, size, mtime FROM peer_entries WHERE peer_id=? AND root=? AND is_dir=0 "
                  "ORDER BY rel", (peer_id, peer_root))
        # 用元组而不是 Row 对象，并且成批取：50 万条能快好几倍
        rf = self.db.row_factory
        self.db.row_factory = None
        try:
            ca, cb = self.db.execute(*qa), self.db.execute(*qb)
        finally:
            self.db.row_factory = rf

        def _next(cur):
            batch = cur.fetchmany(20000)
            return batch, 0

        a_buf, ai = _next(ca)
        b_buf, bi = _next(cb)

        def more(buf, i, cur):
            if i < len(buf):
                return buf, i
            nb = cur.fetchmany(20000)
            return nb, 0

        need, need_bytes, seen = [], 0, 0
        while True:
            a_buf, ai = more(a_buf, ai, ca)
            if ai >= len(a_buf):
                break
            a_rel, a_size, a_mtime = a_buf[ai]
            ai += 1
            seen += 1
            while True:
                b_buf, bi = more(b_buf, bi, cb)
                if bi >= len(b_buf) or b_buf[bi][0] >= a_rel:
                    break
                bi += 1
            b = b_buf[bi] if bi < len(b_buf) else None
            if b is None or b[0] != a_rel:
                need.append(a_rel); need_bytes += a_size
            elif b[1] != a_size or abs((b[2] or 0) - (a_mtime or 0)) > MTIME_TOL:
                need.append(a_rel); need_bytes += a_size
        if limit:
            need = need[:limit]
        return need, {"compared": seen, "need": len(need), "need_bytes": need_bytes}

    # ---------- 给内置引擎用的快照 ----------
    def local_listing(self, root):
        """本机这棵树的文件与目录（给引擎替代 os.walk）。返回 ({rel:(size,mtime)}, [dirs])"""
        files, dirs = {}, []
        for r in self.db.execute("SELECT rel, size, mtime, is_dir FROM entries WHERE root=?", (root,)):
            if r["is_dir"]:
                dirs.append(r["rel"])
            else:
                files[r["rel"]] = (r["size"], r["mtime"])
        return files, dirs

    def peer_listing(self, peer_id, root):
        """对端缓存的文件与目录。返回 ({rel:(size,mtime)}, [dirs])"""
        files, dirs = {}, []
        for r in self.db.execute("SELECT rel, size, mtime, is_dir FROM peer_entries "
                                 "WHERE peer_id=? AND root=?", (peer_id, root)):
            if r["is_dir"]:
                dirs.append(r["rel"])
            else:
                files[r["rel"]] = (r["size"], r["mtime"])
        return files, dirs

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
