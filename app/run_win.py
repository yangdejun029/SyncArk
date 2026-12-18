"""Windows 桌面版入口：双击启动 → 起服务 → 托盘常驻 → 自动打开浏览器。

和 NAS 版是同一份 app.py，差别只在：配置放 %APPDATA%\\SyncArk、
数据默认 用户目录\\SyncArkData、同步走内置 SFTP 引擎（不需要 rsync.exe）。

命令行参数：
  --silent   静默启动（开机自启用）：不开浏览器，只进托盘
"""
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
ARGS = set(a.lower() for a in sys.argv[1:])
SILENT = "--silent" in ARGS
# 自动重启时带上的标记：老进程还在收尾，新进程要等它把端口让出来，别一看占用就退出。
RESTARTED = "--restarted" in ARGS

HERE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 无控制台的程序里，任何子进程（ssh / ssh-keygen / rclone）都会自己弹一个黑窗口出来闪一下。
# 这里一次性给所有子进程加上 CREATE_NO_WINDOW + SW_HIDE，别让它们露头。
if os.name == "nt":
    import subprocess as _sp

    _NO_WINDOW = 0x08000000
    _SI = _sp.STARTUPINFO()
    _SI.dwFlags |= _sp.STARTF_USESHOWWINDOW
    _SI.wShowWindow = 0
    _OrigPopen = _sp.Popen

    class _HiddenPopen(_OrigPopen):
        def __init__(self, *args, **kwargs):
            kwargs["creationflags"] = int(kwargs.get("creationflags") or 0) | _NO_WINDOW
            if kwargs.get("startupinfo") is None:
                kwargs["startupinfo"] = _SI
            super().__init__(*args, **kwargs)

    _sp.Popen = _HiddenPopen

# 多进程分片的子进程入口：父进程把自己再拉起来一次，只跑分给自己的那几段就退出。
# 放在起服务之前，免得子进程也去抢端口、开托盘。
if "--sftp-worker" in sys.argv[1:]:
    _i = sys.argv.index("--sftp-worker")
    if _i + 1 >= len(sys.argv):
        sys.exit("缺少 spec 文件参数")
    import sftp_par  # noqa: E402

    sftp_par.worker_main(sys.argv[_i + 1])
    sys.exit(0)

import plat  # noqa: E402

os.environ.setdefault("CONFIG_DIR", str(plat.app_home()))
os.environ.setdefault("SSH_DIR", str(plat.app_home() / "ssh"))
os.environ.setdefault("DATA_DIR", str(plat.default_data_dir()))
BASE = Path(getattr(sys, "_MEIPASS", HERE))
os.environ.setdefault("WEB_ROOT", str(BASE / "web"))

import app  # noqa: E402


def open_ui():
    try:
        webbrowser.open(f"http://127.0.0.1:{app.WEB_PORT}/")
    except Exception:
        pass


def already_running(port, wait=0.0) -> bool:
    """端口被占说明上一份还在跑：不再起第二个服务，直接把浏览器唤出来。

    wait > 0 用于自动重启：老进程正在退出，给它几秒把端口让出来，
    否则新进程一看占用就退出，两边都没了（alpha35 就栽在这）。
    """
    deadline = time.time() + wait
    while True:
        s = socket.socket()
        s.settimeout(0.6)
        try:
            s.connect(("127.0.0.1", port))
            busy = True
        except OSError:
            busy = False
        finally:
            s.close()
        if not busy:
            return False
        if time.time() >= deadline:
            return True
        time.sleep(0.5)


if __name__ == "__main__":
    # 卷探针：主进程看不到外接盘时，会开一个"自己"来问一次（见 app.volumes_now）。
    # 这个分支必须放在 already_running 之前——否则探针一看端口被占用就退出了，
    # 什么也不写（alpha32/33 两次都栽在这里）。
    if "--probe-volumes" in ARGS:
        app.main()
        sys.exit(0)

    for d in (os.environ["CONFIG_DIR"], os.environ["SSH_DIR"], os.environ["DATA_DIR"]):
        Path(d).mkdir(parents=True, exist_ok=True)

    if already_running(app.WEB_PORT, wait=12 if RESTARTED else 0):
        if not SILENT:
            open_ui()
        sys.exit(0)

    if not SILENT:
        threading.Thread(target=lambda: (time.sleep(2), open_ui()), daemon=True).start()

    try:
        import tray
        tray.start(app.WEB_PORT, open_ui)
    except Exception as e:      # 托盘只是体验加成，起不来不能拦着同步
        print(f"[tray] 跳过：{e}")

    try:
        app.main()
    except Exception:
        # 无控制台版：崩了要让人看得见，写日志 + 弹窗，别静悄悄退出
        import traceback
        tb = traceback.format_exc()
        try:
            err = plat.app_home() / "last_error.log"
            err.parent.mkdir(parents=True, exist_ok=True)
            err.write_text(tb, encoding="utf-8")
        except Exception:
            err = None
        if plat.IS_WIN:
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(
                    0, f"同舟启动失败：\n\n{tb[-800:]}\n\n日志：{err}",
                    "同舟 SyncArk", 0x10)
            except Exception:
                pass
        raise