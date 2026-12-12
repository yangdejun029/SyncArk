"""Windows 托盘：程序没有主窗口，托盘就是它的门脸。

只做四件事：打开控制台、把任务全跑一遍、看当前在忙什么、退出。
菜单动作都走本机 HTTP 接口，不直接碰 app 里的全局状态，省得两套逻辑打架。
"""
import json
import os
import threading
import time
import urllib.request
from pathlib import Path

_LOG_PATH = Path(os.environ.get("CONFIG_DIR") or ".") / "logs" / "tray.log"


def _log(msg):
    """托盘是看不见的进程，出问题只能靠这个文件说话（%APPDATA%\\SyncArk\\logs\\tray.log）。"""
    try:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if _LOG_PATH.exists() and _LOG_PATH.stat().st_size > 256 * 1024:
            _LOG_PATH.unlink()
        with open(_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass

ICON_COLOR = (28, 108, 216)


def _img():
    """画一个图标：蓝底圆角 + 白色双箭头（同步）。不依赖外部图片文件。"""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((1, 1, 62, 62), radius=15, fill=ICON_COLOR + (255,))
    d.rectangle((14, 21, 38, 28), fill="white")
    d.polygon([(37, 15), (49, 24), (37, 33)], fill="white")
    d.rectangle((26, 36, 50, 43), fill="white")
    d.polygon([(27, 30), (15, 39), (27, 48)], fill="white")
    return img


def _api(port, path, body=None, timeout=6):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8") or "{}"
    return json.loads(raw)


def start(port, open_ui, log=print):
    """起托盘线程。返回 Icon 对象（失败返回 None，主程序照常跑）。"""
    try:
        import pystray
    except Exception as e:
        _log(f"托盘不可用：{e}")
        log(f"托盘不可用（{e}），程序仍可通过 http://127.0.0.1:{port}/ 使用")
        return None

    def run_all(icon=None, item=None):
        try:
            st = _api(port, "/api/state")
            n = 0
            for t in st.get("tasks", []):
                try:
                    _api(port, "/api/tasks/run", {"id": t["id"]})
                    n += 1
                except Exception:
                    pass
            if icon:
                try:
                    icon.notify(f"已提交 {n} 个任务" if n else "没有可跑的任务", "同舟 SyncArk")
                except Exception:
                    pass
            return n
        except Exception as e:
            log(f"托盘触发同步失败：{e}")
            return 0

    def _busy_count():
        """正在跑的任务有几个。查不到就当 0，别让退出卡住。"""
        try:
            st = _api(port, "/api/state", timeout=4)
            return sum(1 for s in (st.get("status") or {}).values()
                       if s.get("state") == "running")
        except Exception:
            return 0

    def _confirm_quit(busy):
        """有任务在跑就拦一下，避免手滑把同步掐了。"""
        try:
            import ctypes
            MB_YESNO, MB_ICONWARNING, MB_SETFOREGROUND, IDYES = 0x04, 0x30, 0x10000, 6
            msg = (f"现在有 {busy} 个任务正在同步。\n\n退出会立刻中断，"
                   f"对端可能只收到半个文件。\n确定要退出吗？")
            return ctypes.windll.user32.MessageBoxW(
                0, msg, "同舟 SyncArk", MB_YESNO | MB_ICONWARNING | MB_SETFOREGROUND) == IDYES
        except Exception as e:
            _log(f"退出确认框没弹出来：{e}")
            return True

    def quit_app(icon, item):
        busy = _busy_count()
        if busy:
            _log(f"退出前确认：{busy} 个任务在跑")
            if not _confirm_quit(busy):
                _log("用户取消退出")
                return
        try:
            icon.stop()
        except Exception:
            pass
        os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem("打开控制台", lambda: open_ui(), default=True),
        pystray.MenuItem("立即同步全部任务", run_all),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", quit_app),
    )
    icon = pystray.Icon("SyncArk", _img(), "同舟 SyncArk", menu)

    def tick():
        """tooltip 显示在忙什么，不用点开也能知道同步跑没跑。"""
        while True:
            try:
                st = _api(port, "/api/state", timeout=4)
                busy, pct = [], 0
                for s in (st.get("status") or {}).values():
                    if s.get("state") == "running":
                        busy.append(s.get("pct") or 0)
                        pct = max(pct, s.get("pct") or 0)
                if not getattr(icon, "_said_ok", False):
                    icon._said_ok = True
                    _log(f"托盘就绪，图标已显示（visible={getattr(icon, 'visible', None)}）")
                if busy:
                    icon.title = f"同舟 · 正在同步 {len(busy)} 个任务 {pct}%"
                else:
                    icon.title = f"同舟 SyncArk · 空闲（{len(st.get('tasks') or [])} 个任务）"
            except Exception as e:
                icon.title = "同舟 SyncArk · 服务未响应"
                _log(f"查状态失败：{e}")
            time.sleep(2)

    _log("托盘启动中")
    threading.Thread(target=icon.run, daemon=True).start()
    threading.Thread(target=tick, daemon=True).start()
    return icon