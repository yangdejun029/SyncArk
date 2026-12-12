"""Windows 桌面版入口：双击启动 → 起服务 → 自动打开浏览器。

和 NAS 版是同一份 app.py，差别只在：配置放 %APPDATA%\\SyncArk、
数据默认 用户目录\\SyncArkData、同步走内置 SFTP 引擎（不需要 rsync.exe）。
"""
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
HERE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import plat  # noqa: E402

os.environ.setdefault("CONFIG_DIR", str(plat.app_home()))
os.environ.setdefault("SSH_DIR", str(plat.app_home() / "ssh"))
os.environ.setdefault("DATA_DIR", str(plat.default_data_dir()))
BASE = Path(getattr(sys, "_MEIPASS", HERE))
os.environ.setdefault("WEB_ROOT", str(BASE / "web"))
os.environ.setdefault("TZ", os.environ.get("TZ", "Asia/Shanghai"))

import app  # noqa: E402


def _open_ui():
    time.sleep(2)
    try:
        webbrowser.open(f"http://127.0.0.1:{app.WEB_PORT}/")
    except Exception:
        pass


if __name__ == "__main__":
    for d in (os.environ["CONFIG_DIR"], os.environ["SSH_DIR"], os.environ["DATA_DIR"]):
        Path(d).mkdir(parents=True, exist_ok=True)
    threading.Thread(target=_open_ui, daemon=True).start()
    app.main()
