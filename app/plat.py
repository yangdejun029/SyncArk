"""跨平台适配：Linux 容器 / Windows 桌面 / macOS。

Windows 版和 NAS 版共用同一套 app.py，差别都收在这里：
- 程序自己带 rsync.exe / ssh.exe（打包后放在 exe 旁边的 bin/ 目录）
- 配置和数据默认放在 %APPDATA%\\SyncArk
- rsync 在 Windows 上只认 C:/a/b 这种正斜杠写法
"""
import os
import shutil
import sys
from pathlib import Path

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
FROZEN = bool(getattr(sys, "frozen", False))


def here() -> Path:
    """可执行文件所在目录；源码运行时是 app/ 目录。"""
    if FROZEN:
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def app_home() -> Path:
    """程序自己的家目录（放配置、密钥、日志）。"""
    if IS_WIN:
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "SyncArk"
    if IS_MAC:
        return Path.home() / "Library" / "Application Support" / "SyncArk"
    return Path("/config")


def find_bin(name: str, fallbacks=()) -> str:
    """找外部程序：先看程序自带目录，再看系统。找不到就把名字原样返回（让报错更直观）。"""
    exe = name + (".exe" if IS_WIN and not name.endswith(".exe") else "")
    for c in (here() / "bin" / exe, here() / exe):
        if c.exists():
            return str(c)
    for f in fallbacks:
        if Path(f).exists():
            return f
    found = shutil.which(name)
    return found or name


RSYNC_BIN = os.environ.get("RSYNC_BIN") or find_bin(
    "rsync", (r"C:\Program Files\SyncArk\bin\rsync.exe", "/usr/bin/rsync", "/usr/local/bin/rsync"))
SSH_BIN = os.environ.get("SSH_BIN") or find_bin(
    "ssh", (r"C:\Windows\System32\OpenSSH\ssh.exe", "/usr/bin/ssh"))
SSH_KEYGEN_BIN = os.environ.get("SSH_KEYGEN_BIN") or find_bin(
    "ssh-keygen", (r"C:\Windows\System32\OpenSSH\ssh-keygen.exe", "/usr/bin/ssh-keygen"))
RCLONE_BIN = os.environ.get("RCLONE_BIN") or find_bin("rclone", ("/usr/bin/rclone", "/usr/local/bin/rclone"))


def rsync_path(p):
    """把本机路径转成 rsync 认的写法。Windows 上反斜杠会让 rsync 当成转义字符。"""
    if not IS_WIN:
        return p
    s = str(p)
    if len(s) > 1 and s[1] == ":":
        return s.replace("\\", "/")
    return s.replace("\\", "/")


def default_data_dir() -> Path:
    """Windows 上没有一个"放数据的地方"，默认用 用户目录\\SyncArkData。"""
    if IS_WIN:
        return Path.home() / "SyncArkData"
    return Path("/data")


def hidden_startup_note() -> str:
    return "Windows 版由托盘程序负责开机自启（登录时启动），不需要另装服务。"