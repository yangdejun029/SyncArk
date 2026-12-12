"""Windows 版的内置同步引擎 —— 不依赖 rsync.exe。

NAS 侧仍是 rsync（快、成熟）；Windows 侧拿不到干净的 rsync.exe，
就用 paramiko 走 SFTP 自己做：目录对比、增量传输、断点续传、删除同步。

行为对齐 rsync 版：同样的排除规则、同样的 --delete 语义、同样的历史明细格式，
所以上层 run_task 里那套解析、通知、历史统计一行都不用改。
"""
import fnmatch
import os
import stat as statmod
import time

import paramiko


def _is_excluded(rel, pats):
    base = rel.rsplit("/", 1)[-1]
    for p in pats:
        if not p:
            continue
        if fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(base, p):
            return True
    return False


def _connect(peer, key_file, known_hosts, timeout=10):
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kw = dict(hostname=peer["host"], port=int(peer.get("port", 22)),
              username=peer.get("user") or "lansync", timeout=timeout,
              allow_agent=False, look_for_keys=False)
    if key_file and os.path.exists(str(key_file)):
        kw["key_filename"] = str(key_file)
    cli.connect(**kw)
    try:
        cli.get_transport().default_window_size = 64 * 1024 * 1024
        cli.get_transport().default_max_packet_size = 1024 * 1024
    except Exception:
        pass
    return cli


def _walk_local(root, pats, out):
    for base_dir, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not _is_excluded(
            os.path.relpath(os.path.join(base_dir, d), root).replace("\\", "/"), pats)]
        for f in files:
            full = os.path.join(base_dir, f)
            rel = os.path.relpath(full, root).replace("\\", "/")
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
    for base_dir, dirs, _files in os.walk(root):
        dirs[:] = [d for d in dirs if not _is_excluded(
            os.path.relpath(os.path.join(base_dir, d), root).replace("\\", "/"), pats)]
        for d in dirs:
            out.append(os.path.relpath(os.path.join(base_dir, d), root).replace("\\", "/"))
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


def _ensure_remote_dir(sftp, path):
    parts, cur = path.strip("/").split("/"), ""
    for p in parts:
        cur += "/" + p
        try:
            sftp.stat(cur)
        except IOError:
            try:
                sftp.mkdir(cur)
            except IOError:
                pass


def _ensure_local_dir(path):
    os.makedirs(path, exist_ok=True)


def _put(sftp, local, remote, size, state, on_bytes, mtime=None):
    """上传并支持断点续传：先写 .part，续传时从已有字节接着写。"""
    part = remote + ".part"
    done = 0
    if state.get("resume"):
        try:
            done = sftp.stat(part).st_size
        except IOError:
            done = 0
        if done > size:
            done = 0
    mode = "r+b" if done else "wb"
    _ensure_remote_dir(sftp, remote.rsplit("/", 1)[0])
    with open(local, "rb") as fsrc:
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
                chunk = fsrc.read(4194304)
                if not chunk:
                    break
                fdst.write(chunk)
                done += len(chunk)
                on_bytes(len(chunk))
    try:
        sftp.remove(remote)
    except IOError:
        pass
    sftp.rename(part, remote)
    if mtime:
        try:
            sftp.utime(remote, (int(mtime), int(mtime)))
        except Exception:
            pass


def _get(sftp, remote, local, size, state, on_bytes, mtime=None):
    part = local + ".part"
    done = 0
    if state.get("resume") and os.path.exists(part):
        done = os.path.getsize(part)
        if done > size:
            done = 0
    _ensure_local_dir(os.path.dirname(local) or ".")
    with sftp.open(remote, "rb") as fsrc:
        if done:
            fsrc.seek(done)
        else:
            try:
                fsrc.set_pipelined(True)
                fsrc.prefetch(size)
            except Exception:
                pass
        with open(part, "ab" if done else "wb") as fdst:
            while True:
                chunk = fsrc.read(4194304)
                if not chunk:
                    break
                fdst.write(chunk)
                done += len(chunk)
                on_bytes(len(chunk))
    if os.path.exists(local):
        os.remove(local)
    os.replace(part, local)
    if mtime:
        try:
            os.utime(local, (int(mtime), int(mtime)))
        except Exception:
            pass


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

    state = {"resume": bool(task.get("resume")), "stop": False}
    cli = None
    items, files_n, bytes_n, del_n, errors = [], 0, 0, 0, 0
    total_target = 0
    done_bytes = 0
    t0 = time.time()

    def on_bytes(n):
        nonlocal done_bytes
        done_bytes += n
        if on_progress and total_target:
            el = max(time.time() - t0, 0.001)
            on_progress({"bytes": done_bytes,
                         "pct": min(100, int(done_bytes * 100 / total_target)),
                         "speed": f"{done_bytes / el / 1048576:.1f}MB/s",
                         "eta": f"{int((total_target - done_bytes) / max(done_bytes / el, 1))}s"})

    try:
        cli = _connect(peer, key_file, known)
        sftp = cli.open_sftp()
        local_map, remote_map = {}, {}

        if direction == "push":
            _walk_local(src, pats, local_map)
            try:
                sftp.stat(dst)
            except IOError:
                _ensure_remote_dir(sftp, dst)
            _walk_remote(sftp, dst, pats, remote_map)
            for d in _dirs_local(src, pats):
                _ensure_remote_dir(sftp, f"{dst}/{d}")
            jobs = [(rel, size, mt, "up") for rel, (size, mt) in local_map.items()
                    if rel not in remote_map or remote_map[rel][0] != size
                    or abs(remote_map[rel][1] - mt) > 2]
        elif direction == "pull":
            _walk_remote(sftp, src, pats, remote_map)
            _ensure_local_dir(dst)
            _walk_local(dst, pats, local_map)
            for d in _dirs_remote(sftp, src, pats):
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

        for idx, (rel, size, mt, way) in enumerate(jobs, 1):
            if should_stop and should_stop():
                state["stop"] = True
                break
            try:
                if way == "up":
                    _put(sftp, os.path.join(src, rel), f"{dst}/{rel}", size, state, on_bytes, mt)
                    if hist:
                        items.append(f">f+++++++++|{rel}")
                else:
                    base = src if direction == "pull" else dst
                    _get(sftp, f"{base}/{rel}", os.path.join(dst if direction == "pull" else src, rel),
                         size, state, on_bytes, mt)
                    if hist:
                        items.append(f">f+++++++++|{rel}")
                files_n += 1
                bytes_n += size
                if not size:
                    on_bytes(0)
            except Exception as e:
                errors += 1
                log(f"  失败：{rel}（{e}）")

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
        return 255, f"rsync: {e}"

    out = [
        f"Number of regular files transferred: {files_n}",
        f"Total transferred file size: {bytes_n} bytes",
        f"Number of deleted files: {del_n}",
    ] + items
    if state["stop"]:
        return 20, "\n".join(out) + "\nrsync: [sender] received signal (stopped)"
    if errors:
        return 23, "\n".join(out) + f"\nrsync: {errors} 个文件传输失败"
    return 0, "\n".join(out)

def _run_local(task, pats, log, on_progress, should_stop=None):
    """两端都在本机：不连 SSH，直接文件系统搬运。"""
    import shutil
    src, dst = task["src"].rstrip("/"), (task.get("dst") or task["src"]).rstrip("/")
    direction, delete = task.get("direction", "push"), bool(task.get("delete"))
    hist = bool(task.get("hist_files"))
    if src == dst:
        return 0, "Number of regular files transferred: 0"
    a, b = {}, {}
    _walk_local(src, pats, a)
    _ensure_local_dir(dst)
    _walk_local(dst, pats, b)
    for d in _dirs_local(src, pats):
        _ensure_local_dir(os.path.join(dst, d))
    jobs, items, n, size_n, del_n = [], [], 0, 0, 0
    for rel, (sz, mt) in a.items():
        if rel not in b or b[rel][0] != sz or abs(b[rel][1] - mt) > 2:
            jobs.append((rel, sz))
    total = sum(j[1] for j in jobs) or 1
    done = 0
    for rel, sz in jobs:
        if should_stop and should_stop():
            break
        target = os.path.join(dst, rel)
        _ensure_local_dir(os.path.dirname(target) or ".")
        shutil.copy2(os.path.join(src, rel), target)
        n += 1
        size_n += sz
        done += sz
        if hist:
            items.append(f">f+++++++++|{rel}")
        if on_progress:
            on_progress({"bytes": done, "pct": min(100, int(done * 100 / total))})
    if delete and direction == "push":
        for rel in set(b) - set(a):
            try:
                os.remove(os.path.join(dst, rel))
                del_n += 1
                if hist:
                    items.append(f"*deleting |{rel}")
            except Exception:
                pass
    out = [f"Number of regular files transferred: {n}",
           f"Total transferred file size: {size_n} bytes",
           f"Number of deleted files: {del_n}"] + items
    return 0, "\n".join(out)
