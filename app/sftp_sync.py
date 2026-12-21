"""Windows 版的内置同步引擎 —— 不依赖 rsync.exe。

NAS 侧仍是 rsync（快、成熟）；Windows 侧拿不到干净的 rsync.exe，
就用 paramiko 走 SFTP 自己做：目录对比、增量传输、断点续传、删除同步。

行为对齐 rsync 版：同样的排除规则、同样的 --delete 语义、同样的历史明细格式，
所以上层 run_task 里那套解析、通知、历史统计一行都不用改。
"""
import fnmatch
import hashlib
import os
import re
import shlex
import stat as statmod
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import paramiko


def _lp(path):
    r"""Windows 长路径：超过约 240 字符就加 \\?\ 前缀，绕开 260 的 MAX_PATH 上限。
    本地读写（上传时读源、下载时写目标）都得走这个，否则深目录里的文件传不动。"""
    if os.name != "nt" or not path:
        return path
    p = path
    if p.startswith("\\\\?\\"):
        return p
    if len(p) < 240:
        return p
    p = p.replace("/", "\\")      # \\?\ 前缀不做分隔符归一，混用 / 会马上 WinError 123
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    if len(p) >= 2 and p[1] == ":":
        return "\\\\?\\" + p
    return p


def _gb(n):
    """人类可读的字节数，日志里用（1.0G / 320.5M / 12K）。"""
    try:
        n = float(n)
    except Exception:
        return "0B"
    for unit, base in (("T", 1099511627776.0), ("G", 1073741824.0),
                       ("M", 1048576.0), ("K", 1024.0)):
        if n >= base:
            return f"{n / base:.1f}{unit}"
    return f"{int(n)}B"


def _par_mod():
    """多进程分片模块（只有 Windows 用得上）。拿不到就当没有，自动退回线程版。"""
    if os.name != "nt":
        return None
    try:
        import sftp_par
        return sftp_par
    except Exception:
        return None

# 单条 SFTP 通道吃掉一个 CPU 核、一次只能跑一个请求循环，实测单流被压在 4~7MB/s。
# 大文件切成几段、每段一条独立连接并发跑，实测：
#   下行 200MB 单流 3.7MB/s → 8 段 15.2MB/s（scp 27MB/s）
#   上行 200MB 单流 6.8MB/s → 8 段 15.1MB/s（scp 11.2MB/s）
PAR_BLOCK = 512 * 1024

# 带宽档位 -> 传输参数。用户只需要在设置里选自己网络大概多快，
# 底下开几路、切多大段由这里决定。
#   seg   每段目标大小（越小切得越细，但每条连接的握手开销摊得越薄）
#   max   单文件最多切几段
#   lanes 同时传几个小文件
#   min   小于这个尺寸不分段（握手开销不划算）
PROFILES = {
    "100m":  {"seg": 32 * 1048576, "max": 4,  "lanes": 2, "min": 128 * 1048576},
    "1000m": {"seg": 16 * 1048576, "max": 12, "lanes": 4, "min": 64 * 1048576},
    # 2.5G：真机实测单连接 ~113MB/s、4 条 177MB/s，瓶颈在 CPU/磁盘写，
    # 段切得比千兆略小、并发多两路，能多吃一点带宽又不至于把内存打满。
    "2500m": {"seg": 12 * 1048576, "max": 14, "lanes": 6, "min": 48 * 1048576},
    "10g":   {"seg": 8 * 1048576,  "max": 16, "lanes": 8, "min": 32 * 1048576},
}
PAR_MIN = PROFILES["1000m"]["min"]      # 兼容旧引用
# 小于这个大小的文件不做断点探测：探一次 .part 就是一个来回，而重传这点字节更便宜。
# 几万个碎文件时这一条直接省掉 3 万次 stat。
_RESUME_MIN = 8 * 1048576
# 续传记录的最小单位：段再大也不能大过它。3.8MB/s 的 WiFi 上 16MB 约 4 秒，
# 断网损失的进度上限就是这 4 秒。
_RESUME_CHUNK = 16 * 1048576
_RESUME_TAG = "V2"          # 续传记录文件的版本头，段号含义一变就必须换


def _parse_bw(v):
    """把界面上的限速翻成字节/秒。空值或看不懂就返回 0（不限速）。

    和 rsync 一样按 KB 记：填 500 就是 500KB/s，也可以写 10M、1G。
    """
    t = str(v or "").strip().upper().replace("B", "")
    if not t:
        return 0
    mul = 1024                      # 不带后缀按 KB 算，和 rsync --bwlimit 一致
    if t[-1] in "KMG":
        mul = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3}[t[-1]]
        t = t[:-1]
    try:
        n = float(t)
    except ValueError:
        return 0
    if n <= 0:
        return 0
    return int(n * mul)


class _Limiter:
    """全局限速：所有分片共用一条额度，靠「下一片最早能走的时刻」排队。

    锁里只算时间、不睡觉：旧实现在锁内 sleep，几路分片互相把对方堵在锁外，
    实测只跑到标称值的七成多（200MB@10M 用了 27 秒）。现在每路拿到自己的
    放行时刻就到锁外等，合起来正好贴住限速。限速为 0 时完全不走这条路。
    """

    def __init__(self, bytes_per_sec):
        self.rate = bytes_per_sec or 0
        self.next_t = time.time()
        self.lock = threading.Lock()

    def add(self, n):
        if not self.rate or not n:
            return
        with self.lock:
            now = time.time()
            if self.next_t < now:
                self.next_t = now          # 空闲时别把额度攒起来，下一波立刻放行
            self.next_t += n / float(self.rate)
            wait = self.next_t - now
        if wait > 0:
            time.sleep(wait)


def profile(task):
    key = (task or {}).get("_bw") or "1000m"
    return PROFILES.get(key, PROFILES["1000m"])


def _seg_count(size, pr=None):
    """按档位定的段大小算段数：段太小就净花在握手上了。"""
    pr = pr or PROFILES["1000m"]
    if size < pr["min"]:
        return 1
    return min(pr["max"], max(2, int(size // pr["seg"])))


def _is_excluded(rel, pats):
    base = rel.rsplit("/", 1)[-1]
    for p in pats:
        if not p:
            continue
        if fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(base, p):
            return True
    return False


def _tf(sock, disabled_algorithms=None, **kw):
    """自己造 Transport：默认窗口 2MB 太小，64MB 窗口让对端能连续灌数据。
    注意窗口必须在这里给 —— connect() 之后再设就没用了。

    **kw 是留给 paramiko 的：3.4 起 connect() 会把 gss_kex / gss_host 这些参数
    一起交给 transport_factory，签名卡死就会 TypeError（Linux 上就栽在这）。"""
    return paramiko.Transport(
        sock,
        default_window_size=64 * 1024 * 1024,
        default_max_packet_size=1024 * 1024,
        disabled_algorithms=disabled_algorithms,
        **kw
    )


def _connect(peer, key_file, known_hosts, timeout=10):
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kw = dict(hostname=peer["host"], port=int(peer.get("port", 22)),
              username=peer.get("user") or "lansync", timeout=timeout,
              allow_agent=False, look_for_keys=False, transport_factory=_tf)
    if key_file and os.path.exists(str(key_file)):
        kw["key_filename"] = str(key_file)
    cli.connect(**kw)
    try:
        tr = cli.get_transport()
        # 单条 SSH 通道最多 32 个未完成请求，放开 SFTP 层面的并行度
        tr.set_keepalive(15)
    except Exception:
        pass
    return cli


_NET_PAT = (
    "socket is closed", "socket closed", "connection reset", "broken pipe",
    "connection aborted", "connection closed", "transport is closed",
    "ssh session not active", "no existing session", "channel closed",
    "server connection dropped", "eof", "timed out", "timeout",
    "winerror 1005", "10054", "10053", "already closed",
    "network is unreachable", "host is down", "no route to host",
    # WinError 10013（WSAEACCES）：本机防火墙/安全软件把到对端的端口挡了。它长得像
    # 「没权限」，其实就是网络层被拦，必须按断网算，否则会被说成「目标目录没写权限」。
    "10013",
    # 分段并行失败时我们自己的那句「连接在传输中断了」：也算中断，要走 26 号
    # 文案（重跑续传），不能掉进 23 号「权限或路径」。
    "连接在传输中断了",
)


def _is_net_err(e):
    """这个异常是不是「连接断了」，而不是权限/路径/磁盘的问题。

    以前不分青红皂白，链路一断就把 paramiko 的 "Socket is closed" 当权限问题，
    给用户显示「远端目录建不出来：C:/Users（Socket is closed）。多半是对端账号
    对这个位置没有写权限，换一个目录试试」—— 用户会去折腾账号和路径，白忙。
    """
    t = str(e or "").lower()
    return any(p in t for p in _NET_PAT)


def _fresh_sftp(peer, key_file, known, timeout=20):
    """另起一条连接（原连接断了时用）。返回 (client, sftp)，用完要 client.close()。"""
    c = _connect(peer, key_file, known, timeout=timeout)
    return c, c.open_sftp()


def _walk_local(root, pats, out):
    walk_root = _lp(root)            # 深目录要 \\?\ 前缀才走得下去（Windows 260 上限）
    for base_dir, dirs, files in os.walk(walk_root):
        dirs[:] = [d for d in dirs if not _is_excluded(
            os.path.relpath(os.path.join(base_dir, d), walk_root).replace("\\", "/"), pats)]
        for f in files:
            full = os.path.join(base_dir, f)
            rel = os.path.relpath(full, walk_root).replace("\\", "/")
            if _is_excluded(rel, pats):
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if statmod.S_ISLNK(st.st_mode):
                continue           # 符号链接暂不同步，避免 Windows 上建不出链
            out[rel] = (int(st.st_size), int(st.st_mtime))


def _walk_remote(sftp, root, pats, out):
    stack = [("", root)]
    while stack:
        rel_dir, abs_dir = stack.pop()
        try:
            entries = sftp.listdir_attr(abs_dir)
        except IOError:
            continue
        for e in entries:
            rel = f"{rel_dir}/{e.filename}" if rel_dir else e.filename
            if _is_excluded(rel, pats):
                continue
            if statmod.S_ISDIR(e.st_mode):
                stack.append((rel, f"{abs_dir}/{e.filename}"))
            elif statmod.S_ISREG(e.st_mode):
                out[rel] = (int(e.st_size), int(e.st_mtime))


def _dirs_local(root, pats):
    """本地所有目录的相对路径（rsync 会建空目录，这里也得建）。"""
    out = []
    wr = _lp(root)
    for base_dir, dirs, _files in os.walk(wr):
        dirs[:] = [d for d in dirs if not _is_excluded(
            os.path.relpath(os.path.join(base_dir, d), wr).replace("\\", "/"), pats)]
        for d in dirs:
            out.append(os.path.relpath(os.path.join(base_dir, d), wr).replace("\\", "/"))
    return out


def _dirs_remote(sftp, root, pats):
    out = []
    stack = [("", root)]
    while stack:
        rel_dir, abs_dir = stack.pop()
        try:
            entries = sftp.listdir_attr(abs_dir)
        except IOError:
            continue
        for e in entries:
            rel = f"{rel_dir}/{e.filename}" if rel_dir else e.filename
            if _is_excluded(rel, pats):
                continue
            if statmod.S_ISDIR(e.st_mode):
                out.append(rel)
                stack.append((rel, f"{abs_dir}/{e.filename}"))
    return out


def _ensure_remote_dir(sftp, path, cache=None):
    """逐级把远端目录建出来；建不动就把话说清楚，别留一个 No such file 让人猜。

    cache 是一次同步里共享的「已经确认存在的目录」集合。碎文件场景原来每个文件都要
    从头 stat 每一级目录（300 目录 × 100 文件就是 3 万次重复 stat），加上缓存后同一
    个目录只确认一次。
    """
    # Windows 对端的路径是反斜杠（C:\Users\x\y）：以前只按 "/" 切，
    # 整条路径被当成一级，父目录不存在就报 [Errno 2] No such file。
    raw = (path or "").strip().replace("\\", "/")
    if not raw.strip("/"):
        return
    # 相对路径必须保持相对：以前这里无条件补 "/"，"data" 会变成 "/data"，
    # 对端账号对它没权限，报的却是"目录建不出来"，其实是路径被改了。
    drive = ""
    m = re.match(r"^([A-Za-z]:)(/|$)", raw)
    if m:
        drive = m.group(1)
        raw = raw[2:]
        absolute = True
    else:
        absolute = raw.startswith("/")
    parts = [x for x in raw.split("/") if x not in ("", ".")]
    cur = (drive + "/") if drive else ("/" if absolute else "")
    for p in parts:
        if p == "..":
            cur = cur.rstrip("/").rsplit("/", 1)[0] or ("/" if absolute else "")
            continue
        cur = (cur.rstrip("/") + "/" + p) if cur.strip("/") else (cur + p)
        if cache is not None and cur in cache:
            continue
        try:
            sftp.stat(cur)
            if cache is not None:
                cache.add(cur)
        except IOError:
            try:
                sftp.mkdir(cur)
                if cache is not None:
                    cache.add(cur)
            except IOError as e:
                try:
                    sftp.stat(cur)      # 可能是别的线程刚建好，或者本来就在
                    if cache is not None:
                        cache.add(cur)
                    continue
                except IOError:
                    if _is_net_err(e):
                        raise IOError("与对端的连接断了（%s）。这是网络中断，"
                                      "不是权限问题：网线/WiFi 掉了或对端重启，"
                                      "重跑会从断点接着传。" % e) from None
                    hint = ("远端目录建不出来：%s（%s）。"
                            % (cur, e))
                    if len(cur) > 240:
                        hint += (f"这条路径已经 {len(cur)} 个字符，Windows 对端超过 260 就建不出来；"
                                 f"把同步目录挪浅一点（比如 D:\\sync\\xx）再试。")
                    else:
                        hint += "多半是对端账号对这个位置没有写权限，换一个它有权限的目录试试。"
                    raise IOError(hint) from None


def _ensure_local_dir(path):
    os.makedirs(_lp(path), exist_ok=True)


def _put(sftp, local, remote, size, state, on_bytes, mtime=None, should_stop=None,
         dir_cache=None):
    """上传并支持断点续传：先写 .part，续传时从已有字节接着写。

    碎文件的每个来回都要花时间，所以这里把「能省的请求」都省掉：
    目录走 dir_cache、几 MB 以内的小文件不探 .part 断点（重传一次比多一个来回便宜）、
    覆盖同名文件先直接 rename（对端 Windows 的 rename 就是 os.replace，能覆盖），
    只有真的被拒了才退回「先删再改名」。30000 个 4KB 文件实测比逐个 stat 快数倍。
    """
    part = remote + ".part"
    done = 0
    if state.get("resume") and size >= _RESUME_MIN:
        try:
            done = sftp.stat(part).st_size
        except IOError:
            done = 0
        if done > size:
            done = 0
    mode = "r+b" if done else "wb"
    _ensure_remote_dir(sftp, remote.rsplit("/", 1)[0], cache=dir_cache)
    with open(_lp(local), "rb") as fsrc:
        fsrc.seek(done)
        with sftp.open(part, mode) as fdst:
            if done:
                fdst.seek(done)
            else:
                # 流水线：不逐块等对端回执，实测把 Windows→NAS 从 2MB/s 拉到几十 MB/s。
                # 续传时有 seek 偏移，不能用它。
                try:
                    fdst.set_pipelined(True)
                except Exception:
                    pass
            while True:
                if should_stop and should_stop():
                    raise IOError("已停止")
                chunk = fsrc.read(4194304)
                if not chunk:
                    break
                fdst.write(chunk)
                done += len(chunk)
                on_bytes(len(chunk))
    try:
        sftp.rename(part, remote)
    except IOError:
        # 对端不认覆盖改名（老版 OpenSSH sftp-server、或者目标只读）：
        # 先删掉目标再改名；还不行就摘掉只读位再盖一次。
        try:
            sftp.remove(remote)
        except IOError:
            pass
        try:
            sftp.rename(part, remote)
        except IOError:
            try:
                sftp.chmod(remote, 0o666)
            except Exception:
                pass
            sftp.rename(part, remote)
    if mtime:
        try:
            sftp.utime(remote, (int(mtime), int(mtime)))
        except Exception:
            pass
    # 「只读」属性跟着文件走：源是只读，目标也设成只读，不然用户在两台机器上看到的
    # 文件状态不一样（以前目标的只读位直接在同步里丢了）。
    try:
        if not os.access(_lp(local), os.W_OK):
            sftp.chmod(remote, 0o444)
    except Exception:
        pass


def _get(sftp, remote, local, size, state, on_bytes, mtime=None, should_stop=None):
    part = local + ".part"
    done = 0
    if state.get("resume") and os.path.exists(_lp(part)):
        done = os.path.getsize(_lp(part))
        if done > size:
            done = 0
    _ensure_local_dir(os.path.dirname(local) or ".")
    with sftp.open(remote, "rb") as fsrc:
        if done:
            fsrc.seek(done)
        else:
            try:
                fsrc.set_pipelined(True)
            except Exception:
                pass
        with open(_lp(part), "ab" if done else "wb") as fdst:
            while True:
                if should_stop and should_stop():
                    raise IOError("已停止")
                chunk = fsrc.read(4194304)
                if not chunk:
                    break
                fdst.write(chunk)
                done += len(chunk)
                on_bytes(len(chunk))
    if os.path.exists(_lp(local)):
        os.remove(_lp(local))
    os.replace(_lp(part), _lp(local))
    if mtime:
        try:
            os.utime(_lp(local), (int(mtime), int(mtime)))
        except Exception:
            pass


def _get_par(peer, key_file, known, remote, local, size, state, on_bytes,
             mtime=None, should_stop=None, pr=None):
    """分段并行下载到 local.part.0..n，再拼接。返回 True 表示已处理完。"""
    n = _seg_count(size, pr)
    if n <= 1:
        return False
    part = local + ".part"
    _ensure_local_dir(os.path.dirname(local) or ".")
    step = size // n
    segs = [(i, i * step, size if i == n - 1 else (i + 1) * step) for i in range(n)]
    resume = bool(state.get("resume"))
    errs = []

    def one(i, a, b):
        p = f"{part}.{i}"
        want = b - a
        have = 0
        if resume and os.path.exists(p):
            have = os.path.getsize(p)
            if have > want:
                have = 0
        if have == want:
            on_bytes(want)
            return
        cli = None
        try:
            try:
                cli = _connect(peer, key_file, known, timeout=20)
            except Exception:
                time.sleep(0.8)     # 对端 MaxStartups 限流时错开重试一次
                cli = _connect(peer, key_file, known, timeout=20)
            sf = cli.open_sftp()
            try:
                with sf.open(remote, "rb") as f, open(p, "r+b" if have else "wb") as o:
                    f.seek(a + have)
                    o.seek(have)
                    try:
                        f.set_pipelined(True)
                    except Exception:
                        pass
                    got = have
                    while got < want:
                        if should_stop and should_stop():
                            raise IOError("已停止")
                        chunk = f.read(min(PAR_BLOCK, want - got))
                        if not chunk:
                            break
                        o.write(chunk)
                        got += len(chunk)
                        on_bytes(len(chunk))
            finally:
                sf.close()
        except Exception as e:
            errs.append(f"段{i}: {e}")
        finally:
            if cli:
                try:
                    cli.close()
                except Exception:
                    pass

    pm = _par_mod()
    if pm is not None and n >= 2:
        rate = int(state.get("rate") or 0)
        groups = pm.split_segs(segs, pm.max_procs((pr or {}).get("lanes")))
        specs = [{"mode": "down", "peer": peer, "key_file": key_file, "known": known,
                  "remote": remote, "local": local, "segs": [list(x) for x in g],
                  "resume": resume,
                  "rate": (rate // len(groups)) if rate else 0}
                 for g in groups]
        state["_in_procs"] = True
        try:
            _pok, _perrs = pm.run_segments(specs, on_bytes, should_stop)
        finally:
            state["_in_procs"] = False
        errs.extend(_perrs)
    else:
        with ThreadPoolExecutor(max_workers=n) as ex:
            list(ex.map(lambda s: one(*s), segs))
    if errs:
        for i, _, _ in segs:
            try:
                os.remove(f"{part}.{i}")
            except OSError:
                pass
        return False

    with open(part, "wb") as o:
        for i, _, _ in segs:
            p = f"{part}.{i}"
            with open(p, "rb") as f:
                while True:
                    b = f.read(8 * 1048576)
                    if not b:
                        break
                    o.write(b)
            try:
                os.remove(p)
            except OSError:
                pass
    if os.path.exists(_lp(local)):
        os.remove(_lp(local))
    os.replace(_lp(part), _lp(local))
    if mtime:
        try:
            os.utime(_lp(local), (int(mtime), int(mtime)))
        except Exception:
            pass
    return True


def _split_fine(segs, resume):
    """把段再切成 16MB 的小块，只为了让「已传完多少」能记细一点。

    段号会重新编号（0..n-1）。不改并发方式：调用方还是按进程数把整串小块分给
    各进程，一个进程连续写自己那串，seek 是同一个句柄上的，几乎没有额外开销。
    续传关掉时保持原样，少切一次、少记一堆行。
    """
    if not resume:
        return segs
    out = []
    for _i, a, b in segs:
        while b - a > _RESUME_CHUNK:
            out.append((a, a + _RESUME_CHUNK))
            a += _RESUME_CHUNK
        out.append((a, b))
    return [(i, a, b) for i, (a, b) in enumerate(out)]


def _put_direct(peer, key_file, known, cli, local, remote, size, state,
                on_bytes, mtime, should_stop, pr, segs):
    """Windows 大文件上传：几个进程直接写对端最终文件的各自偏移。

    省掉「每段先写 .skN、最后串行 cat 合并」那一步。1GB 实测 16s → 13.4s，
    落地 md5 与本地一致。段号追加在 .ls-part.segs 里，断了能认出哪些段已完成。
    返回 True 表示已处理完（含改名落地）；False 表示没成，让上层退回单流重传。
    """
    pm = _par_mod()
    if "/" in remote:
        d, base = remote.rsplit("/", 1)
    else:
        d, base = "", remote
    part = f"{d}/{base}.ls-part" if d else f"{base}.ls-part"
    rec = part + ".segs"
    resume = bool(state.get("resume"))
    # 续传的最小单位要细：以前段数被 _seg_count 卡在 12，2GB 就是 12 个 170MB 的段，
    # 慢速链路（3.8MB/s）跑了 80 秒才 64MB，一个整段都没写完 → 段记录是空的，
    # 「续传」等于从头再来。现在按 16MB 重新切一遍，只用于记进度和续传，
    # 具体哪个进程拿哪些段仍由 split_segs 按进程数分，并发度不变。
    segs = _split_fine(segs, resume)
    # 段完成记录写在本机临时目录：进程被强杀（关窗/断电/手动停）时远端文件可能一个字都没落，
    # 本机的文件已经写完并 flush，续传时以它为准。
    jdir = os.path.join(tempfile.gettempdir(), "syncark-resume")
    try:
        os.makedirs(jdir, exist_ok=True)
    except Exception:
        pass
    jkey = hashlib.sha1((str(peer.get("id") or peer.get("node_id") or peer.get("host"))
                         + "|" + remote).encode("utf-8")).hexdigest()[:16]
    jpath = os.path.join(jdir, jkey + ".segs")

    sf = cli.open_sftp()
    done = set()
    try:
        if resume:
            # 记录文件第一行是版本头 V2（16MB 小块）。老版本写的记录没有这行、
            # 段号含义也不一样（170MB 一段），读到就整份丢掉、从头传 —— 宁可慢一轮，
            # 也不能拿旧段号去跳新块，那会直接拼出一份坏文件。
            ok_head = False
            if os.path.exists(jpath):
                try:
                    with open(jpath, encoding="utf-8") as jf:
                        head = jf.readline().strip()
                        ok_head = (head == _RESUME_TAG)
                        if ok_head:
                            for ln in jf.read().split():
                                if ln.strip().isdigit():
                                    done.add(int(ln))
                except Exception:
                    ok_head = False
            if not ok_head:
                done = set()
                try:
                    with open(jpath, "w", encoding="utf-8") as jf:
                        jf.write(_RESUME_TAG + "\n")     # 没记录就先把头写好
                except Exception:
                    pass
            try:
                _ps = sf.stat(part).st_size
            except IOError:
                _ps = 0
            if _ps > size:
                done = set()              # 比源文件还大，记录不可信
            elif _ps < size and done:
                # 预分配没成功时 .ls-part 只有真正写到的那一段；超过这个位置的段不能信
                _end = {}
                for _i, _a, _b in segs:
                    _end[_i] = _b
                done = {i for i in done if _end.get(i, size + 1) <= _ps}
        try:
            sf.stat(part)
        except IOError:
            with sf.open(part, "wb"):
                pass
            try:
                sf.truncate(part, size)   # 预分配，别让各段边写边扩文件
            except Exception:
                pass
    finally:
        sf.close()

    todo = [x for x in segs if x[0] not in done]
    if resume and done and size:
        _have = sum(b - a for i, a, b in segs if i in done)
        if _have:
            (state.get("_log") or (lambda *_a: None))(
                "  接着上次传：%s（已传 %.1fMB / 共 %.1fMB，剩 %.1fMB，不再从头开始）"
                % (base, _have / 1048576.0, size / 1048576.0, (size - _have) / 1048576.0))
    rate = int(state.get("rate") or 0)
    state["_in_procs"] = True
    try:
        for i, a, b in segs:              # 续传时把已经好的段补进进度
            if i in done:
                on_bytes(b - a)
        if todo:
            groups = pm.split_segs(todo, pm.max_procs((pr or {}).get("lanes")))
            specs = [{"mode": "pwrite", "peer": peer, "key_file": key_file, "known": known,
                      "local": local, "remote_part": part, "record": rec,
                      "journal": jpath,
                      "segs": [list(x) for x in g], "resume": resume,
                      "rate": (rate // len(groups)) if rate else 0}
                     for g in groups]
            ok, _errs = pm.run_segments(specs, on_bytes, should_stop, journal=jpath)
        else:
            ok = True
    finally:
        state["_in_procs"] = False

    if not ok:
        # 失败时**保留** .ls-part 和段记录：以前这里把两个都删了、然后返回 False 让上层
        # 退回单流，等于把已经传完的那部分一起扔掉、从 0 重传。实测（2GB、封网 80 秒）：
        # 第二轮日志是「需要同步 1 个 / 2048.0MB」，241 秒从头发了一遍。
        # 现在留着，上层看到 state["_keep_part"] 就不再回退单流，重跑时按段记录接着传。
        state["_keep_part"] = True
        return False

    sf = cli.open_sftp()
    try:
        try:
            sf.remove(remote)
        except IOError:
            pass
        sf.rename(part, remote)
        try:
            sf.remove(rec)
        except IOError:
            pass
        try:
            if os.path.exists(jpath):
                os.remove(jpath)
        except Exception:
            pass
        if mtime:
            try:
                sf.utime(remote, (int(mtime), int(mtime)))
            except Exception:
                pass
    finally:
        sf.close()
    return True


def _put_par(peer, key_file, known, cli, local, remote, size, state, on_bytes,
             mtime=None, should_stop=None, pr=None):
    """分段并行上传到 remote.sk0..n，再让对端 cat 合并。返回 True 表示已处理完。

    合并依赖对端能执行 shell 命令；SFTP-only 的账号会失败并回退单流。
    """
    n = _seg_count(size, pr)
    if n <= 1:
        return False
    if peer.get("_shell_ok") is False:
        return False
    d, base = remote.rsplit("/", 1)
    step = size // n
    segs = [(i, i * step, size if i == n - 1 else (i + 1) * step) for i in range(n)]
    resume = bool(state.get("resume"))
    errs = []

    def one(i, a, b):
        name = f"{base}.sk{i}"
        seg_cli = None
        for attempt in range(2):
            try:
                seg_cli = _connect(peer, key_file, known, timeout=20)
                break
            except Exception as e:
                if attempt:
                    errs.append(f"段{i} 连接失败: {e}")
                    return
                time.sleep(0.8)
        try:
            sf = seg_cli.open_sftp()
            try:
                want = b - a
                have = 0
                if resume:
                    try:
                        have = sf.stat(f"{d}/{name}").st_size
                    except IOError:
                        have = 0
                    if have > want:
                        have = 0
                if have == want:
                    on_bytes(want)
                    return
                with open(_lp(local), "rb") as f, sf.open(f"{d}/{name}", "r+b" if have else "wb") as o:
                    f.seek(a + have)
                    if have:
                        o.seek(have)
                    else:
                        try:
                            o.set_pipelined(True)
                        except Exception:
                            pass
                    got = have
                    while got < want:
                        if should_stop and should_stop():
                            raise IOError("已停止")
                        chunk = f.read(min(PAR_BLOCK, want - got))
                        if not chunk:
                            break
                        o.write(chunk)
                        got += len(chunk)
                        on_bytes(len(chunk))
            finally:
                sf.close()
        except Exception as e:
            errs.append(f"段{i}: {e}")
        finally:
            try:
                seg_cli.close()
            except Exception:
                pass

    pm = _par_mod()
    if pm is not None and n >= 2:
        return _put_direct(peer, key_file, known, cli, local, remote, size, state,
                           on_bytes, mtime, should_stop, pr, segs)
    with ThreadPoolExecutor(max_workers=n) as ex:
        list(ex.map(lambda s: one(*s), segs))

    names = [f"{base}.sk{i}" for i in range(n)]

    def _cleanup():
        try:
            sf = cli.open_sftp()
            for nm in names:
                try:
                    sf.remove(f"{d}/{nm}")
                except IOError:
                    pass
            sf.close()
        except Exception:
            pass

    if errs:
        _cleanup()
        return False

    q = shlex.quote
    cmd = ("cd {d} && cat {src} > {dst} && rm -f {src}".format(
        d=q(d or "."), src=" ".join(q(x) for x in names), dst=q(base + ".part")))
    try:
        _in, _out, _err = cli.exec_command(cmd, timeout=600)
        rc = _out.channel.recv_exit_status()
        msg = (_err.read() or b"").decode("utf-8", "ignore")
    except Exception:
        rc, msg = -1, "exec 失败"
    if rc != 0:
        peer["_shell_ok"] = False
        _cleanup()
        return False
    peer["_shell_ok"] = True
    sf = cli.open_sftp()
    try:
        try:
            sf.remove(remote)
        except IOError:
            pass
        sf.rename(f"{d}/{base}.part", remote)
        if mtime:
            try:
                sf.utime(remote, (int(mtime), int(mtime)))
            except Exception:
                pass
    finally:
        sf.close()
    return True


def run(task, peer, excludes, log=print, on_progress=None, should_stop=None):
    """返回 (code, out)：out 是合成的 rsync 风格文本，交给上层原有解析。"""
    direction = task.get("direction", "push")
    src, dst = task["src"].rstrip("/"), (task.get("dst") or task["src"]).rstrip("/")
    delete = bool(task.get("delete"))
    hist = bool(task.get("hist_files"))
    pats = list(excludes or [])
    key_file = task.get("_key_file")
    known = task.get("_known_hosts")

    if peer is None:
        return _run_local(task, pats, log, on_progress, should_stop)

    pr = profile(task)
    limiter = _Limiter(_parse_bw(task.get("bwlimit")))
    state = {"resume": bool(task.get("resume")), "stop": False,
             "rate": _parse_bw(task.get("bwlimit")), "_in_procs": False,
             "_log": log}      # 下层的 _put_direct 也要能写一行「接着上次传」，靠它

    cli = None
    items, files_n, bytes_n, del_n, errors = [], 0, 0, 0, 0
    link_lost = 0          # 其中有多少个是「连接断了」而不是权限/路径问题
    total_target = 0
    done_bytes = 0
    t0 = time.time()

    _log_at = [0.0, False]      # [上次打日志的时间, 100% 那行打过没有]

    def on_bytes(n):
        nonlocal done_bytes
        if not state.get("_in_procs"):
            limiter.add(n)          # 多进程阶段由子进程各自按分摊额度限，父进程不再重复限
        done_bytes += n
        if on_progress and total_target:
            el = max(time.time() - t0, 0.001)
            on_progress({"bytes": done_bytes,
                         "pct": min(100, int(done_bytes * 100 / total_target)),
                         "speed": f"{done_bytes / el / 1048576:.1f}MB/s",
                         "eta": f"{int((total_target - done_bytes) / max(done_bytes / el, 1))}s"})
        # 大文件传输也要在日志里留痕：以前 5GB 传了 4 分钟，日志里从「对比完成」直接跳到
        # 「结束」，中间一行没有，看着就像卡死了。这里每 15 秒补一行进度。
        if total_target < 32 * 1048576:
            return
        now = time.time()
        finished = done_bytes >= total_target
        if (now - _log_at[0] < 15) or (finished and _log_at[1]):
            return
        _log_at[0] = now
        _log_at[1] = _log_at[1] or finished
        el = max(now - t0, 0.001)
        sp = done_bytes / el
        pct = min(100, int(done_bytes * 100 / total_target))
        left = max(total_target - done_bytes, 0)
        log(f"传输中：{_gb(done_bytes)} / {_gb(total_target)}（{pct}%），"
            f"{sp / 1048576:.1f}MB/s"
            + (f"，还剩约 {int(left / sp)}s" if sp > 0 and left else ""))

    link = {"cli": None}     # 断线重连时替换，_put_par 合并阶段跟着换新连接
    try:
        cli = _connect(peer, key_file, known)
        link["cli"] = cli
        sftp = cli.open_sftp()
        # 已经确认存在的远端目录。碎文件场景下每个文件都重 stat 一遍目录是纯浪费，
        # 3 万个文件能省掉近 10 万次来回。
        dir_cache = set()
        local_map, remote_map = {}, {}

        snap = task.get("_index") or {}
        if direction == "push":
            if snap.get("local_files") is not None:
                # 索引按目录缓存，不带任务自己的排除规则；这里必须再筛一遍，
                # 否则配了排除也照传（以前就是这个问题）。
                local_map = {k: tuple(v) for k, v in snap["local_files"].items()
                             if not _is_excluded(k, pats)}
                log("本机文件清单取自索引（不再遍历本地磁盘）")
            else:
                _walk_local(src, pats, local_map)
            try:
                sftp.stat(dst)
                dir_cache.add(dst.replace("\\", "/"))
            except IOError:
                _ensure_remote_dir(sftp, dst, cache=dir_cache)
            if snap.get("remote_files") is not None:
                remote_map = {k: tuple(v) for k, v in snap["remote_files"].items()
                              if not _is_excluded(k, pats)}
                have_dirs = set(snap.get("remote_dirs") or [])
                need_dirs = [d for d in (snap.get("local_dirs") or [])
                             if d not in have_dirs and not _is_excluded(d, pats)]
                log(f"对端清单取自索引（{len(remote_map)} 个文件、{len(have_dirs)} 个目录，"
                    f"没有连上去遍历对端）")
            else:
                _walk_remote(sftp, dst, pats, remote_map)
                need_dirs = _dirs_local(src, pats)
            for d in need_dirs:
                _ensure_remote_dir(sftp, f"{dst}/{d}", cache=dir_cache)
            jobs = [(rel, size, mt, "up") for rel, (size, mt) in local_map.items()
                    if rel not in remote_map or remote_map[rel][0] != size
                    or abs(remote_map[rel][1] - mt) > 2]
        elif direction == "pull":
            if snap.get("remote_files") is not None:
                remote_map = {k: tuple(v) for k, v in snap["remote_files"].items()
                              if not _is_excluded(k, pats)}
                log(f"对端清单取自索引（{len(remote_map)} 个文件），没有连上去遍历对端")
            else:
                _walk_remote(sftp, src, pats, remote_map)
            _ensure_local_dir(dst)
            if snap.get("local_files") is not None:
                local_map = {k: tuple(v) for k, v in snap["local_files"].items()
                             if not _is_excluded(k, pats)}
            else:
                _walk_local(dst, pats, local_map)
            if snap.get("remote_dirs") is not None:
                need_dirs = [d for d in snap["remote_dirs"] if d not in set(snap.get("local_dirs") or [])]
            else:
                need_dirs = _dirs_remote(sftp, src, pats)
            for d in need_dirs:
                _ensure_local_dir(os.path.join(dst, d))
            jobs = [(rel, size, mt, "down") for rel, (size, mt) in remote_map.items()
                    if rel not in local_map or local_map[rel][0] != size
                    or abs(local_map[rel][1] - mt) > 2]
        else:  # both：两边都要，以 mtime 新的一方为准
            _walk_local(src, pats, local_map)
            _walk_remote(sftp, dst, pats, remote_map)
            jobs = []
            for rel in set(local_map) | set(remote_map):
                l, r = local_map.get(rel), remote_map.get(rel)
                if l and not r:
                    jobs.append((rel, l[0], l[1], "up"))
                elif r and not l:
                    jobs.append((rel, r[0], r[1], "down"))
                elif l[0] != r[0] or abs(l[1] - r[1]) > 2:
                    jobs.append((rel, l[0], l[1], "up" if l[1] >= r[1] else "down"))

        total_target = sum(j[1] for j in jobs)
        log(f"对比完成：源 {len(local_map) if direction != 'pull' else len(remote_map)} 个文件，"
            f"需要同步 {len(jobs)} 个，共 {total_target / 1048576:.1f}MB")
        if on_progress and jobs:
            on_progress({"files": len(jobs), "bytes": 0, "pct": 0})

        lock = threading.Lock()

        def _xfer_do(job, sf, use_par, st):
            """传一个文件（单次尝试）。use_par=False 时只走单流。"""
            rel, size, mt, way = job
            if way == "up":
                lf, rf = os.path.join(src, rel), f"{dst}/{rel}"
                if use_par and _put_par(peer, key_file, known, link["cli"], lf, rf, size, st,
                                        on_bytes, mt, should_stop, pr):
                    return
                if st.get("_keep_part"):
                    # 分段并行失败但半成品留着：这时候绝不能退回单流，单流会另起一个
                    # .part 从 0 重传，把刚才那些段白扔。直接报错，等下一次任务按段记录续传。
                    st.pop("_keep_part", None)
                    raise IOError("与对端的连接在传输中断了（已传的部分留在 .ls-part，重跑会接着传）")
                _put(sf, lf, rf, size, st, on_bytes, mt, should_stop, dir_cache=dir_cache)
            else:
                base = src if direction == "pull" else dst
                lf = os.path.join(dst if direction == "pull" else src, rel)
                rm = f"{base}/{rel}"
                if use_par and _get_par(peer, key_file, known, rm, lf, size, st,
                                        on_bytes, mt, should_stop, pr):
                    return
                _get(sf, rm, lf, size, st, on_bytes, mt, should_stop)

        def _xfer(job, sf, use_par):
            """传一个文件；链路中途断了就重连续传，不让整个任务白跑。

            真机实测：5GB 传到 8% 时拔掉网线，以前整个任务直接失败，日志还赖成
            「对端没写权限」。现在断线后自动重连（最多 2 次、每次隔 3 秒），
            从 .part 的断点接着传。
            """
            rel = job[0]
            tmpc = None
            _waits = (3, 5, 10, 15, 20)      # 断线后的等待节奏，合计约 50 秒
            for attempt in range(1, 7):
                if attempt > 1:
                    time.sleep(_waits[min(attempt - 2, len(_waits) - 1)])
                    if should_stop and should_stop():
                        raise IOError("已停止")
                    try:
                        tmpc, sf = _fresh_sftp(peer, key_file, known)
                        link["cli"] = tmpc          # 分段合并那一步也要用活着的连接
                        log(f"  已重新连上对端，接着传：{rel}")
                    except Exception as e2:
                        log(f"  重连失败（第 {attempt - 1} 次，网络还没恢复）：{e2}")
                        if attempt >= 6:
                            raise
                        continue
                try:
                    st = state if attempt == 1 else dict(state, resume=True)
                    _xfer_do(job, sf, use_par, st)
                    return
                except Exception as e:
                    if (not _is_net_err(e)) or attempt >= 6 or (should_stop and should_stop()):
                        raise
                    log(f"  传输中断（{e}），3 秒后自动重连续传（{rel}）")
                finally:
                    if tmpc is not None and tmpc is not link.get("cli"):
                        try:
                            tmpc.close()
                        except Exception:
                            pass
                    tmpc = None

        def _ok(job):
            nonlocal files_n, bytes_n
            with lock:
                files_n += 1
                bytes_n += job[1]
                if hist:
                    items.append(f">f+++++++++|{job[0]}")
            if not job[1]:
                on_bytes(0)

        def _bad(job, e):
            nonlocal errors, link_lost
            with lock:
                errors += 1
                if _is_net_err(e):
                    link_lost += 1
            if _is_net_err(e):
                if "10013" in str(e):
                    log(f"  失败：{job[0]}（本机防火墙或安全软件挡了到对端的连接：{e}）")
                else:
                    log(f"  失败：{job[0]}（连接断了，重连两次也没恢复：{e}）")
            else:
                log(f"  失败：{job[0]}（{e}）")

        # 小文件单独排队并发跑：每个文件一个来回，串行时几乎全耗在往返延迟上。
        lanes = [j for j in jobs if j[1] < pr["min"]]
        heavy = [j for j in jobs if j[1] >= pr["min"]]
        q = list(lanes)

        def _lane():
            c2 = None
            try:
                c2 = _connect(peer, key_file, known, timeout=20)
                s2 = c2.open_sftp()
            except Exception as e:
                log(f"  并发通道建立失败，剩余小文件改单流：{e}")
                return
            try:
                while True:
                    if should_stop and should_stop():
                        state["stop"] = True
                        return
                    with lock:
                        if not q:
                            return
                        job = q.pop(0)
                    try:
                        _xfer(job, s2, False)
                        _ok(job)
                    except Exception as e:
                        _bad(job, e)
            finally:
                try:
                    c2.close()
                except Exception:
                    pass

        want = pr["lanes"]
        if len(lanes) >= 200:
            # 碎文件时瓶颈是「每个文件一次来回」而不是带宽，多开几条通道直接摊薄延迟。
            # 上限 8 条：再多对端 accept 和本机 CPU 都会开始互相拖。
            want = max(want, 8)
        n_lane = min(want, 12, len(lanes))
        if n_lane > 1:
            ths = [threading.Thread(target=_lane, daemon=True) for _ in range(n_lane)]
            for t in ths:
                t.start()
            for t in ths:
                t.join()

        # 队列里剩下的（并发通道没起来 / 中途停了）用主连接补
        while q:
            if should_stop and should_stop():
                state["stop"] = True
                break
            job = q.pop(0)
            try:
                _xfer(job, sftp, False)
                _ok(job)
            except Exception as e:
                _bad(job, e)

        # 大文件走分段并发，一条一条来，避免连接数翻倍
        for job in heavy:
            if should_stop and should_stop():
                state["stop"] = True
                break
            try:
                _xfer(job, sftp, True)
                _ok(job)
            except Exception as e:
                _bad(job, e)

        if delete and direction in ("push", "pull") and not state["stop"]:
            base_map = local_map if direction == "push" else remote_map
            other_map = remote_map if direction == "push" else local_map
            for rel in set(other_map) - set(base_map):
                if should_stop and should_stop():
                    break
                try:
                    if direction == "push":
                        sftp.remove(f"{dst}/{rel}")
                    else:
                        os.remove(os.path.join(dst, rel))
                    del_n += 1
                    if hist:
                        items.append(f"*deleting |{rel}")
                except Exception:
                    pass

        cli.close()
    except Exception as e:
        # 已经连上了才出的错（远端建目录失败、写不进去…）不能报「连不上对端」：
        # 以前一律返回 255，用户看到的是「连不上对端：未知错误」，真实原因埋在括号里。
        if cli is not None:
            if _is_net_err(e):
                return 26, f"rsync: 与对端的连接断了：{e}"
            return 23, f"rsync: {e}"
        # 连不上时把"用的哪把钥匙、能不能读"一并带出去，
        # 否则 sshd 只说 Authentication failed，用户和日志都看不出是钥匙没读到
        _diag = ""
        if key_file:
            _kp = str(key_file)
            if not os.path.exists(_kp):
                _diag = f"（密钥文件不存在：{_kp}）"
            else:
                try:
                    with open(_kp, "rb") as _f:
                        _f.read(16)
                    _diag = f"（用的密钥：{_kp}）"
                except Exception as _ie:
                    _diag = f"（密钥读不了：{_kp}：{_ie}）"
        else:
            _diag = "（这次没拿到密钥路径）"
        return 255, f"rsync: {e}{_diag}"

    out = [
        f"Number of regular files transferred: {files_n}",
        f"Total transferred file size: {bytes_n} bytes",
        f"Number of deleted files: {del_n}",
    ] + items
    if state["stop"]:
        return 20, "\n".join(out) + "\nrsync: [sender] received signal (stopped)"
    if link_lost:
        return 26, "\n".join(out) + (f"\nrsync: 与对端的连接断了，{link_lost} 个文件没传完"
                                      f"（已传的部分留在 .part，重跑会从断点续传）")
    if errors:
        return 23, "\n".join(out) + f"\nrsync: {errors} 个文件传输失败"
    return 0, "\n".join(out)

def _run_local(task, pats, log, on_progress, should_stop=None):
    """两端都在本机：不连 SSH，直接文件系统搬运。

    同样认三个方向：
    push —— src 是源，dst 是目标
    pull —— dst 是源，src 是目标（"从目标目录取回源目录"）
    both —— 两边合并，只传更新的版本，从不删除
    """
    import shutil
    src, dst = task["src"].rstrip("/"), (task.get("dst") or task["src"]).rstrip("/")
    direction, delete = task.get("direction", "push"), bool(task.get("delete"))
    hist = bool(task.get("hist_files"))
    if src == dst:
        return 0, "Number of regular files transferred: 0"
    if direction == "pull":
        a_dir, b_dir = dst, src       # 反向：目标目录的东西回源目录
    else:
        a_dir, b_dir = src, dst
    a, b = {}, {}
    _walk_local(a_dir, pats, a)
    _ensure_local_dir(b_dir)
    _walk_local(b_dir, pats, b)
    for d in _dirs_local(a_dir, pats):
        _ensure_local_dir(os.path.join(b_dir, d))

    jobs, items, n, size_n, del_n = [], [], 0, 0, 0
    if direction == "both":
        # 合并：谁新用谁，两个方向都可能发生
        for rel in sorted(set(a) | set(b)):
            sa, sb = a.get(rel), b.get(rel)
            if sa and not sb:
                jobs.append((rel, sa[0], a_dir, b_dir))
            elif sb and not sa:
                jobs.append((rel, sb[0], b_dir, a_dir))
            elif sa[0] != sb[0] or abs(sa[1] - sb[1]) > 2:
                if sa[1] >= sb[1]:
                    jobs.append((rel, sa[0], a_dir, b_dir))
                else:
                    jobs.append((rel, sb[0], b_dir, a_dir))
    else:
        for rel, (sz, mt) in a.items():
            if rel not in b or b[rel][0] != sz or abs(b[rel][1] - mt) > 2:
                jobs.append((rel, sz, a_dir, b_dir))

    total = sum(j[1] for j in jobs) or 1
    done = 0
    for rel, sz, from_dir, to_dir in jobs:
        if should_stop and should_stop():
            break
        target = os.path.join(to_dir, rel)
        _ensure_local_dir(os.path.dirname(target) or ".")
        try:
            shutil.copy2(os.path.join(from_dir, rel), target)
        except OSError as e:
            log(f"  失败：{rel}（{e}）")
            continue
        n += 1
        size_n += sz
        done += sz
        if hist:
            items.append(f">f+++++++++|{rel}")
        if on_progress:
            on_progress({"bytes": done, "pct": min(100, int(done * 100 / total))})

    if delete and direction in ("push", "pull"):
        # 严格镜像：把目标端多出来的删掉（拉取时"目标端"是 src）
        for rel in set(b) - set(a):
            try:
                os.remove(os.path.join(b_dir, rel))
                del_n += 1
                if hist:
                    items.append(f"*deleting |{rel}")
            except Exception:
                pass
    out = [f"Number of regular files transferred: {n}",
           f"Total transferred file size: {size_n} bytes",
           f"Number of deleted files: {del_n}"] + items
    return 0, "\n".join(out)
