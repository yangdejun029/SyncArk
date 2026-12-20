"""同舟内置的 SFTP 接收端（Windows 桌面版启用）。

Windows 没有 sshd，装系统 OpenSSH Server 又要管理员权限、配账号、改端口，
对普通用户太重。这里用 paramiko 在进程内起一个最小 SSH 服务：对端看到的
就是一台普通主机，push / pull 那套代码一行都不用改。

能力面刻意收窄，够用就行：
- 只认 publickey 认证，公钥从 ssh/authorized_keys 现读（和 Linux 版同一份，
  配对流程完全复用）；每次连接都重读，新配对的机器不用重启。
- 只开 session 通道；subsystem 只认 sftp。
- exec 只放行同舟自己生成的那条「cd … && cat … > … && rm -f …」合并命令，
  其余一律 127。不做 shell，不解析管道、重定向以外的东西。
- 路径不做沙盒：对端是已配对的主机，权限模型等同于本机登录用户，
  没配对成功的连都连不上。
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import socket
import threading
import time
import traceback

import paramiko
from paramiko import (
    SFTP_FAILURE,
    SFTP_NO_SUCH_FILE,
    SFTP_OK,
    SFTP_PERMISSION_DENIED,
    SFTPAttributes,
    SFTPHandle,
    SFTPServer,
    SFTPServerInterface,
)


def _err(e: OSError) -> int:
    if isinstance(e, FileNotFoundError):
        return SFTP_NO_SUCH_FILE
    if isinstance(e, PermissionError):
        return SFTP_PERMISSION_DENIED
    return SFTP_FAILURE


_DRIVE_LEAD = re.compile(r"^[\\/]+([A-Za-z]):(.*)$")


def _long(p: str) -> str:
    """Windows 长路径：超过 ~240 字符就加 \\\\?\\ 前缀。

    内置的 python.exe 没有 longPathAware 清单，即使注册表开了 LongPathsEnabled，
    os.* 也还是按 MAX_PATH(260) 走 —— 深层目录会「远端目录建不出来」，
    用户看到的是整个任务失败。加前缀后 Win32 会走扩展长度路径，把这一步绕开。
    """
    if os.name != "nt" or not p or p.startswith("\\\\?\\"):
        return p
    if len(p) < 240:
        return p
    if p.startswith("\\\\"):                 # UNC：\\server\share → \\?\UNC\server\share
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def _abs(path: str) -> str:
    """把 SFTP 客户端给的路径落到本机绝对路径。

    标准 OpenSSH sftp / WinSCP 会把 C:/a/b 规范化成 /C:/a/b 再发过来，
    直接 os.path.abspath 会拼成当前盘符根下的怪路径（写不进去），所以先把
    前导斜杠 + 盘符的写法还原成 C:\\a\\b。
    """
    p = (path or "").strip()
    if os.name == "nt" and p:
        m = _DRIVE_LEAD.match(p)
        if m:
            p = m.group(1).upper() + ":" + (m.group(2) or "\\")
        p = p.replace("/", "\\")
    if not p:
        p = os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else os.getcwd()
    return _long(os.path.abspath(p))


# ---------------------------------------------------------------- 文件句柄
class _Handle(SFTPHandle):
    """把 SFTP 的 open/read/write/seek 直接落到本机文件上。

    上传直写会按偏移量随机写同一个文件（多进程分片），所以写模式必须开成
    r+b 并关掉缓冲，seek + write 才是确定的。
    """

    def __init__(self, path: str, flags: int, attr):
        super().__init__(flags)
        self.path = path
        mode = 0o666
        if attr is not None and attr.st_mode is not None:
            try:
                mode = (attr.st_mode & 0o7777) or 0o666
            except Exception:
                mode = 0o666
        fl = 0
        if flags & os.O_WRONLY:
            fl |= os.O_WRONLY
        elif flags & os.O_RDWR:
            fl |= os.O_RDWR
        else:
            fl |= os.O_RDONLY
        for f in (os.O_APPEND, os.O_CREAT, os.O_TRUNC, os.O_EXCL):
            if flags & f:
                fl |= f
        fl |= getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, fl, mode)
        except PermissionError:
            # 目标文件带「只读」属性时写不进去。Windows 上这种情况太常见了：
            # 从 U 盘/光盘/系统目录拷过来的文件、被别的备份软件摸过的文件都可能是只读的。
            # 以前直接失败成「之一个文件没传成功（权限）」，用户只能自己去右键取消只读。
            # 这里先摘掉只读位再重试一次（同步端本来就该覆盖它）。
            if not (fl & (os.O_WRONLY | os.O_RDWR)):
                raise
            try:
                os.chmod(path, 0o666)
                fd = os.open(path, fl, mode)
            except OSError:
                raise
        if fl & (os.O_WRONLY | os.O_RDWR):
            py_mode = "r+b" if (fl & os.O_RDWR) else "wb"
            self.writefile = os.fdopen(fd, py_mode, buffering=0)
            self.readfile = self.writefile
        else:
            self.readfile = os.fdopen(fd, "rb", buffering=0)

    def stat(self):
        try:
            return SFTPAttributes.from_stat(os.fstat(self.readfile.fileno()))
        except OSError as e:
            return _err(e)

    def chattr(self, attr):
        # paramiko 默认实现用 fchmod/futime，Windows 上不可靠，统一按路径改。
        try:
            if attr is not None and attr.st_mode is not None:
                try:
                    os.chmod(self.path, attr.st_mode & 0o777)
                except OSError:
                    pass
            if attr is not None and (attr.st_atime is not None or attr.st_mtime is not None):
                cur = os.stat(self.path)
                at = attr.st_atime if attr.st_atime is not None else cur.st_atime
                mt = attr.st_mtime if attr.st_mtime is not None else cur.st_mtime
                os.utime(self.path, (at, mt))
            return SFTP_OK
        except OSError as e:
            return _err(e)


# ---------------------------------------------------------------- 目录/属性
class _Iface(SFTPServerInterface):
    def __init__(self, server, *largs, **kwargs):
        super().__init__(server, *largs, **kwargs)

    def canonicalize(self, path):
        # 客户端连上来第一件事就是 realpath(".") 当自己的初始目录；不特殊处理就会
        # 落到"进程启动时的工作目录"（可能是某个 exe 所在目录或快捷方式的起始位置），
        # 对外看着莫名其妙。统一给系统盘根。
        p = (path or "").strip()
        if p in ("", ".", "./", "/", "\\"):
            return _abs("")
        return _abs(path)

    def list_folder(self, path):
        try:
            out = []
            with os.scandir(_abs(path)) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    a = SFTPAttributes.from_stat(st)
                    a.filename = e.name
                    out.append(a)
            return out
        except OSError as e:
            return _err(e)

    def stat(self, path):
        try:
            return SFTPAttributes.from_stat(os.stat(_abs(path)))
        except OSError as e:
            return _err(e)

    def lstat(self, path):
        try:
            return SFTPAttributes.from_stat(os.lstat(_abs(path)))
        except OSError as e:
            return _err(e)

    def open(self, path, flags, attr):
        # paramiko 要求直接返回句柄对象，出错返回错误码（不是元组）
        try:
            return _Handle(_abs(path), flags, attr)
        except OSError as e:
            return _err(e)

    def remove(self, path):
        p = _abs(path)
        try:
            os.remove(p)
            return SFTP_OK
        except PermissionError:
            # 只读文件（Windows 上很常见）删不掉：摘掉只读位再删一次
            try:
                os.chmod(p, 0o666)
                os.remove(p)
                return SFTP_OK
            except OSError as e:
                return _err(e)
        except OSError as e:
            return _err(e)

    def rename(self, oldpath, newpath):
        o, n = _abs(oldpath), _abs(newpath)
        try:
            try:
                os.replace(o, n)
            except PermissionError:
                # 目标是个只读文件 → os.replace 直接被拒；把目标摘成可写再来一次
                if os.path.exists(n):
                    try:
                        os.chmod(n, 0o666)
                    except OSError:
                        pass
                    os.replace(o, n)
                else:
                    raise
            except OSError:
                # 跨盘时 replace 不行，退回搬运
                shutil.move(o, n)
            return SFTP_OK
        except OSError as e:
            return _err(e)

    posix_rename = rename

    def mkdir(self, path, attr):
        try:
            p = _abs(path)
            # 有的客户端（含自家老版本）只会发一次整条 mkdir，父目录不存在就失败；
            # 这里按递归建，少了父目录也能建出来。
            if not os.path.isdir(p):
                os.makedirs(p, exist_ok=True)
            if attr is not None:
                self.chattr(p, attr)
            return SFTP_OK
        except OSError as e:
            return _err(e)

    def rmdir(self, path):
        try:
            os.rmdir(_abs(path))
            return SFTP_OK
        except OSError as e:
            return _err(e)

    def chattr(self, path, attr):
        p = _abs(path)
        try:
            if attr is not None and attr.st_mode is not None:
                try:
                    os.chmod(p, attr.st_mode & 0o777)
                except OSError:
                    pass
            if attr is not None and (attr.st_atime is not None or attr.st_mtime is not None):
                cur = os.stat(p)
                at = attr.st_atime if attr.st_atime is not None else cur.st_atime
                mt = attr.st_mtime if attr.st_mtime is not None else cur.st_mtime
                os.utime(p, (at, mt))
            return SFTP_OK
        except OSError as e:
            return _err(e)

    def readlink(self, path):
        try:
            return os.readlink(_abs(path))
        except OSError as e:
            return _err(e)

    def symlink(self, target_path, path):
        try:
            os.symlink(_abs(target_path), _abs(path))
            return SFTP_OK
        except OSError as e:
            return _err(e)


# ---------------------------------------------------------------- exec 白名单
_MERGE = re.compile(
    r"^cd\s+(.+?)\s*&&\s*cat\s+(.+?)\s*>\s*(.+?)\s*&&\s*rm\s+-f\s+(.+)$",
    re.S,
)


def _run_allowed(cmd: str) -> int:
    """只认同舟非 Windows 发起方多段上传后的那条合并命令。"""
    m = _MERGE.match((cmd or "").strip())
    if not m:
        return 127
    try:
        d = shlex.split(m.group(1))[0]
        srcs = shlex.split(m.group(2))
        dst = shlex.split(m.group(3))[0]
        rms = shlex.split(m.group(4))
    except Exception:
        return 127
    base = _abs(d)
    if not srcs or not dst:
        return 127
    target = _abs(os.path.join(base, dst))
    try:
        if os.path.exists(target):
            try:
                os.chmod(target, 0o666)     # 目标只读时 wb 打开会失败，先摘只读位
            except OSError:
                pass
        with open(target, "wb") as out:
            for s in srcs:
                with open(_abs(os.path.join(base, s)), "rb") as f:
                    shutil.copyfileobj(f, out, 4 * 1024 * 1024)
        for s in rms:
            try:
                os.remove(_abs(os.path.join(base, s)))
            except OSError:
                pass
        return 0
    except OSError:
        return 1


def _exec_guarded(channel, cmd, log):
    rc = 1
    try:
        rc = _run_allowed(cmd)
        if rc == 127 and "LAN_SYNC_OK" not in cmd:
            # 发起方每 5 分钟探一次「对端有没有 shell」，这不是错误，别写进日志吓人
            log(f"[接收端] 拒绝执行命令：{cmd[:120]}")
    except Exception:
        log("[接收端] exec 异常：" + traceback.format_exc(limit=2))
        rc = 1
    finally:
        try:
            channel.send_exit_status(rc)
        except Exception:
            pass
        try:
            channel.close()
        except Exception:
            pass


class _Server(paramiko.ServerInterface):
    def __init__(self, allowed, log, peer=""):
        self.allowed = allowed
        self.log = log
        self.peer = peer                 # 对端 IP，只用来在日志里说清「是谁」
        self._denied = {}                # 同一把钥刷屏只记一次

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def get_allowed_auths(self, username):
        return "publickey"

    def check_auth_publickey(self, username, key):
        want = f"{key.get_name()} {key.get_base64()}"
        if want in self.allowed:
            return paramiko.AUTH_SUCCESSFUL
        # 同一把没授权的钥匙每 20 秒来敲一次是常态（对端在重试），别把日志刷满：
        # 第一次记清楚「谁 IP、哪把钥」，之后 10 分钟内的重复只记次数，不再逐条打。
        tag = (self.peer, username, key.get_base64()[:20])
        ent = self._denied.get(tag)
        now = time.time()
        if ent is None:
            self._denied[tag] = {"n": 1, "t": now}
            self.log(f"[接收端] 拒绝未授权的公钥（{username}@{self.peer or '未知'}"
                     f"，{key.get_base64()[:20]}…）")
        else:
            ent["n"] += 1
            if now - ent["t"] > 600:
                self.log(f"[接收端] 还在用同一把没授权的公钥试探（{username}@{self.peer or '未知'}"
                         f"，{key.get_base64()[:20]}…，已试 {ent['n']} 次）")
                ent["t"] = now
                ent["n"] = 1
        return paramiko.AUTH_FAILED

    def check_channel_exec_request(self, channel, command):
        cmd = command.decode("utf-8", "replace") if isinstance(command, bytes) else str(command)
        threading.Thread(target=_exec_guarded, args=(channel, cmd, self.log), daemon=True).start()
        return True


# ---------------------------------------------------------------- 生命周期
_lock = threading.Lock()
_state = {"sock": None, "on": False, "port": 0}


def _load_allowed(path) -> set:
    out = set()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[0].startswith("ssh-"):
                    out.add(f"{parts[0]} {parts[1]}")
    except OSError:
        pass
    return out


def _load_key(path):
    p = str(path)
    if not os.path.exists(p):
        return None
    for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        try:
            return cls.from_private_key_file(p)
        except Exception:
            continue
    return None


def _serve_conn(conn, addr, host_key, auth_file, log):
    t = None
    try:
        allowed = _load_allowed(auth_file)
        if not allowed:
            log("[接收端] authorized_keys 是空的，先配对再开接收")
            conn.close()
            return
        t = paramiko.Transport(conn)
        t.add_server_key(host_key)
        srv = _Server(allowed, log, peer=addr[0] if addr else "")
        t.set_subsystem_handler("sftp", SFTPServer, _Iface)
        t.start_server(server=srv)
        deadline = time.time() + 24 * 3600
        while t.is_active() and time.time() < deadline:
            time.sleep(1)
    except Exception as e:
        # 端口探活（连上就断）会抛 banner/EOF/10053，这不是故障
        _low = str(e).lower()
        if not any(x in _low for x in ("banner", "aborted", "eof", "10053", "10054", "10038")):
            log(f"[接收端] {addr[0]} 连接异常：{e}")
    finally:
        try:
            if t is not None:
                t.close()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass


def _accept_loop(sock, host_key, auth_file, log):
    while True:
        try:
            conn, addr = sock.accept()
        except OSError:
            return
        threading.Thread(target=_serve_conn,
                         args=(conn, addr, host_key, auth_file, log),
                         daemon=True).start()


def start(port, key_file, auth_file, log=print) -> bool:
    with _lock:
        if _state["on"]:
            return True
        host_key = _load_key(key_file)
        if host_key is None:
            log(f"[接收端] 找不到可用的主机密钥：{key_file}")
            return False
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", int(port)))
            s.listen(32)
        except OSError as e:
            log(f"[接收端] 监听 {port} 失败：{e}")
            try:
                s.close()
            except Exception:
                pass
            return False
        _state.update(sock=s, on=True, port=int(port))
        threading.Thread(target=_accept_loop,
                         args=(s, host_key, str(auth_file), log),
                         daemon=True).start()
    log(f"[接收端] 已开启，监听 0.0.0.0:{port}")
    return True


def stop(log=print) -> bool:
    with _lock:
        s = _state.get("sock")
        was = _state["on"]
        _state.update(sock=None, on=False)
    if s is not None:
        try:
            s.close()
        except Exception:
            pass
    if was:
        log("[接收端] 已关闭")
    return True


def running() -> bool:
    return bool(_state.get("on"))
