"""Windows 多进程分片：一个大文件切成几段，交给几个子进程各自传。

为什么要进程：paramiko 是同步阻塞库，同一进程里开 4 条还是 6 条连接都只有一个
GIL，加密解密全挤在一个核上 —— 千兆有线下实测 4 段和 6 段都是 50MB/s 封顶，
而线速是 118MB/s。分成 4~6 个进程，每个进程独立 GIL、独立连接，才能把多核
和千兆一起吃满。

只给 Windows 用；NAS / Linux 侧还是 rsync，完全不进这个文件。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

def max_procs(lanes=None):
    """子进程个数：按 CPU 核数取，上限 8。

    实测（千兆有线下拉 1GB）：4 进程 50MB/s、8 进程 78MB/s、12 进程反而掉到
    49MB/s —— 12 核机器上 12 个 paramiko 进程加上主进程和线程已经超额订阅，
    NAS 侧并发连接也被打散。8 是这台机器的甜点，所以上限固定 8。
    lanes <= 2 的低带宽档位（100m）网络本来就吃不掉，只开 2 个，省 CPU。
    """
    if lanes is not None and lanes <= 2:
        return 2
    n = os.cpu_count() or 4
    return max(2, min(8, n))


def split_segs(segs, k):
    """把 n 个段分给 k 个进程：连续切块，避免每段都多一次握手。"""
    k = max(1, min(k, len(segs)))
    if k <= 1:
        return [list(segs)]
    per = (len(segs) + k - 1) // k
    return [list(segs[i:i + per]) for i in range(0, len(segs), per)]


def _worker_cmd(spec_path):
    exe = sys.executable or "python"
    if getattr(sys, "frozen", False):
        # 打包后 sys.executable 就是 SyncArk.exe，靠入口参数把自己拉起来
        return [exe, "--sftp-worker", spec_path]
    return [exe, os.path.abspath(__file__), spec_path]


def run_segments(specs, on_bytes, should_stop=None, journal=None):
    """起 len(specs) 个子进程各传自己那份。返回 (ok, errs)。"""
    errs, lock = [], threading.Lock()
    procs, tmp = [], []
    try:
        for sp in specs:
            fd, p = tempfile.mkstemp(prefix="syncark-seg-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(sp, f, ensure_ascii=False)
            tmp.append(p)
            pr = subprocess.Popen(_worker_cmd(p),
                                  stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL)
            procs.append(pr)

        def pump(pr):
            try:
                for raw in iter(pr.stdout.readline, b""):
                    s = raw.decode("utf-8", "ignore").strip()
                    if not s:
                        continue
                    try:
                        d = json.loads(s)
                    except Exception:
                        continue
                    if "b" in d:
                        on_bytes(int(d["b"]))
                    if journal and "i" in d:
                        try:
                            with open(journal, "a", encoding="utf-8") as jf:
                                jf.write(f"{int(d['i'])}\n")
                                jf.flush()
                        except Exception:
                            pass
                    elif "err" in d:
                        with lock:
                            errs.append(str(d["err"])[:300])
            finally:
                try:
                    pr.stdout.close()
                except Exception:
                    pass

        ths = [threading.Thread(target=pump, args=(pr,), daemon=True) for pr in procs]
        for t in ths:
            t.start()
        while any(pr.poll() is None for pr in procs):
            time.sleep(0.15)
            if should_stop and should_stop():
                for pr in procs:
                    try:
                        pr.terminate()
                    except Exception:
                        pass
                with lock:
                    errs.append("已停止")
                break
        for t in ths:
            t.join(timeout=5)
        for pr in procs:
            rc = pr.poll()
            if rc not in (0, None):
                with lock:
                    errs.append(f"段进程退出码 {rc}")
            elif rc is None:
                try:
                    pr.kill()
                except Exception:
                    pass
        ok = not errs
        return ok, errs
    finally:
        for p in tmp:
            try:
                os.remove(p)
            except OSError:
                pass


def _emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def worker_main(path):
    """子进程入口：读 spec、自己建连、只跑分给自己的段，字节数按行报给父进程。"""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import sftp_sync as eng

    with open(path, encoding="utf-8") as f:
        spec = json.load(f)
    peer = spec["peer"]
    key_file = spec.get("key_file")
    known = spec.get("known")
    resume = bool(spec.get("resume"))
    mode = spec["mode"]
    lim = eng._Limiter((spec.get("rate") or 0))
    cli = None
    try:
        cli = eng._connect(peer, key_file, known, timeout=20)
        sf = cli.open_sftp()
        try:
            if mode == "pwrite":
                _pwrite_group(sf, spec, lim)
            else:
                for seg in spec["segs"]:
                    i, a, b = seg[0], seg[1], seg[2]
                    if mode == "up":
                        _up_seg(sf, spec, i, a, b, resume, lim)
                    else:
                        _down_seg(sf, spec, i, a, b, resume, lim)
        finally:
            try:
                sf.close()
            except Exception:
                pass
        _emit({"ok": 1})
    except Exception as e:
        _emit({"err": f"{type(e).__name__}: {e}"[:300]})
    finally:
        if cli is not None:
            try:
                cli.close()
            except Exception:
                pass


def _up_seg(sf, spec, i, a, b, resume, lim):
    """第 i 段：本地 [a,b) → 对端 base.sk{i}，支持按远端已有大小续传。"""
    local, rdir, base = spec["local"], spec["remote_dir"], spec["base"]
    name = f"{base}.sk{i}"
    rpath = f"{rdir}/{name}"
    want = b - a
    have = 0
    if resume:
        try:
            have = sf.stat(rpath).st_size
        except IOError:
            have = 0
        if have > want:
            have = 0
    if have == want:
        _emit({"b": want})
        return
    with open(local, "rb") as f, sf.open(rpath, "r+b" if have else "wb") as o:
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
            chunk = f.read(min(512 * 1024, want - got))
            if not chunk:
                break
            o.write(chunk)
            got += len(chunk)
            lim.add(len(chunk))
            _emit({"b": len(chunk)})


def _pwrite_group(sf, spec, lim):
    """把分给本进程的连续几段，直接写进对端最终文件的各自偏移。

    一个进程只开一次远端句柄，按段顺序 seek 后连着写。三个关键点都是实测出来的
    （千兆有线、1GB、8 进程、md5 校验一致）：
      * pipelined 打开数据通道：不逐包等确认，76 → 92MB/s，接近千兆线速的上限；
      * 一个进程一个句柄：每段各开一次在 NFS 上要多付元数据往返，会掉 20~30MB/s；
      * 2MB 块：512KB / 2MB / 8MB 三档实测 87.6 / 92.9 / 92.5MB/s，2MB 刚好。
    进度按块报：每写满 8MB 就给父进程一行，段号仍然在整段写完后才落记录文件，
    续传不会出现「记了但没写全」。以前是整段写完才报一次，2GB 切成 8 段、每段
    256MB，第一条进度要等 256MB 才出现（慢链路上就是一两分钟），看着像卡死。
    """
    local, part, rec = spec["local"], spec["remote_part"], spec["record"]
    blk = 2 * 1024 * 1024
    # 进度上报粒度：8MB 一次。2MB 太碎（高速时每秒几十行，父进程解析不过来），
    # 一段一次又太粗（首屏要等一整段）。8MB 在千兆上 0.1 秒、在 3MB/s 的 WiFi 上 2.7 秒。
    PROG_STEP = 8 * 1048576
    # 段号一段一记：进程被中断（关窗/断电/手动停）时，已经写完的段才不会白传。
    # 早先是「整组写完才一次性追加」，一中断整组都当没写，续传等于从头再来。
    jpath = spec.get("journal") or ""
    rrec = None
    if jpath:
        try:
            rrec = open(jpath, "a", encoding="utf-8")
        except Exception:
            rrec = None
    if rrec is None:
        try:
            rrec = sf.open(rec, "a")       # 本地写不了才退回远端
        except Exception:
            rrec = None
    try:
        with open(local, "rb") as f, sf.open(part, "r+b") as o:
            try:
                o.set_pipelined(True)
            except Exception:
                pass
            for seg in spec["segs"]:
                a, b = seg[1], seg[2]
                want = b - a
                f.seek(a)
                o.seek(a)
                got = 0
                rep = 0                    # 距上次报进度已经写了多少
                while got < want:
                    chunk = f.read(min(blk, want - got))
                    if not chunk:
                        break
                    o.write(chunk)
                    got += len(chunk)
                    rep += len(chunk)
                    lim.add(len(chunk))
                    if rep >= PROG_STEP:
                        _emit({"b": rep})
                        rep = 0
                if rrec is not None:
                    try:
                        rrec.write(f"{seg[0]}\n")
                        rrec.flush()
                    except Exception:
                        pass
                _emit({"b": rep, "i": seg[0]})
    finally:
        if rrec is not None:
            try:
                rrec.close()
            except Exception:
                pass


def _down_seg(sf, spec, i, a, b, resume, lim):
    """第 i 段：对端 remote 的 [a,b) → 本地 local.part.i。"""
    remote, local = spec["remote"], spec["local"]
    p = f"{local}.part.{i}"
    want = b - a
    have = 0
    if resume and os.path.exists(p):
        have = os.path.getsize(p)
        if have > want:
            have = 0
    if have == want:
        _emit({"b": want})
        return
    with sf.open(remote, "rb") as f, open(p, "r+b" if have else "wb") as o:
        f.seek(a + have)
        o.seek(have)
        try:
            f.set_pipelined(True)
        except Exception:
            pass
        got = have
        while got < want:
            chunk = f.read(min(512 * 1024, want - got))
            if not chunk:
                break
            o.write(chunk)
            got += len(chunk)
            lim.add(len(chunk))
            _emit({"b": len(chunk)})


if __name__ == "__main__":
    if len(sys.argv) >= 2:
        worker_main(sys.argv[1])
    else:
        sys.exit("用法：sftp_par.py <spec.json>")
