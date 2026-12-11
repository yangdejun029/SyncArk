#!/usr/bin/env python3
"""同舟 SyncArk · 主机代理（单文件版）

这个文件是 scripts/build-agent.py 生成的，别手改。改逻辑请改 app/volumes.py 或
agent/syncark-agent.py，然后重新生成。

它做的事：

1. 每几秒看一眼插了什么盘，认得出卷标、容量、文件系统
2. 有变化就报给容器里的同舟（HTTP + token），容器负责真正的搬运
3. 什么都不变的时候也报一次心跳，让控制台知道它还活着

用法（复制到任何地方都能跑，只要那台机器有 python3）：

    chmod +x syncark-agent.py

    # 先看一眼现在认到什么盘
    ./syncark-agent.py --once --pretty

    # 测能不能连上控制台
    SYNCARK_URL=http://192.168.1.10:18089 SYNCARK_TOKEN=<token> ./syncark-agent.py --check

    # 正式跑
    SYNCARK_URL=http://192.168.1.10:18089 SYNCARK_TOKEN=<token> ./syncark-agent.py

也可以把参数写进同目录的 agent.json：

    {"url": "http://192.168.1.10:18089", "token": "…", "interval": 3}

命令行参数 > 环境变量 > agent.json。
"""

# ==================== 卷检测（内联自 app/volumes.py，构建时生成） ====================
import json
import os
import platform
import shutil
import subprocess
import sys
import time

# 外接盘常见的挂载前缀（群晖 / 威联通 / 通用 Linux / macOS）
REMOVABLE_PREFIXES = (
    "/media", "/mnt", "/run/media", "/volumes",
    "/volumeusb", "/volume1/usbshare", "/share/external", "/usb", "/sdcard",
)


def _size_to_bytes(s):
    """lsblk 的 "14.1G" / "894M" 换成字节数。认不出来返回 0。"""
    if not s:
        return 0
    s = str(s).strip().upper().replace("B", "")
    units = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4, "P": 1024 ** 5}
    num, unit = "", ""
    for ch in s:
        if ch.isdigit() or ch == ".":
            num += ch
        else:
            unit += ch
    try:
        return int(float(num) * units.get(unit, 1))
    except Exception:
        return 0


def _statvfs(path):
    """挂载点的总量 / 可用量。读不到就返回 0。"""
    try:
        st = os.statvfs(path)
        return st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
    except Exception:
        return 0, 0


def _looks_removable(vol):
    """这块盘值不值得当成「可移动介质」对待。"""
    mp = (vol.get("mountpoint") or "").lower()
    if not mp:
        return False
    if vol.get("rm") or vol.get("hotplug"):
        return True
    return mp.startswith(REMOVABLE_PREFIXES)


def _vol_key(vol):
    """卷的身份：优先 UUID，其次卷标 + 容量，最后挂载点。"""
    if vol.get("uuid"):
        return "uuid:" + vol["uuid"]
    if vol.get("label"):
        return f"label:{vol['label']}:{vol.get('total', 0)}"
    return "path:" + (vol.get("mountpoint") or "")


# ---------------------------------------------------------------- Linux
def _lsblk_tree():
    """拿到 lsblk 的 JSON 树。测试时可以塞 SYNCARK_LSBLK_JSON 顶掉真实调用。"""
    fake = os.environ.get("SYNCARK_LSBLK_JSON")
    if fake:
        try:
            return json.loads(open(fake, "rb").read().decode("utf-8"))
        except Exception:
            pass
    exe = shutil.which("lsblk")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "-J", "-b", "-o", "NAME,LABEL,UUID,FSTYPE,SIZE,TYPE,MOUNTPOINT,RM,HOTPLUG,MODEL,TRAN"],
            capture_output=True, text=True, timeout=8)
        if out.returncode != 0:
            return None
        return json.loads(out.stdout or "{}")
    except Exception:
        return None


def _walk(node, out):
    """把 lsblk 的树压平成一层，只留挂载着的分区。"""
    kids = node.get("children") or []
    if kids:
        for k in kids:
            _walk(k, out)
        return
    mp = node.get("mountpoint")
    if not mp or node.get("type") not in (None, "part", "disk", "loop"):
        return
    total = int(node.get("size") or 0) or 0
    free_total, free = _statvfs(mp)
    out.append({
        "name": node.get("name") or "",
        "device": "/dev/" + (node.get("name") or ""),
        "label": node.get("label") or "",
        "uuid": node.get("uuid") or "",
        "fstype": node.get("fstype") or "",
        "mountpoint": mp,
        "size": total,
        "total": free_total or total,
        "free": free,
        "rm": bool(node.get("rm")),
        "hotplug": bool(node.get("hotplug")),
        "model": (node.get("model") or "").strip(),
        "tran": node.get("tran") or "",
    })


def _proc_mounts_fallback():
    """没有 lsblk 的极简系统：只认 /proc/mounts 里前缀命中且不是根的那些。"""
    vols = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3 or not parts[1].startswith("/"):
                    continue
                dev, mp, fstype = parts[0], parts[1], parts[2]
                if not dev.startswith("/dev/"):
                    continue
                rm_flag = False
                try:
                    base = os.path.basename(dev).rstrip("0123456789")
                    with open(f"/sys/block/{base}/removable") as rf:
                        rm_flag = rf.read().strip() == "1"
                except Exception:
                    pass
                v = {"name": os.path.basename(dev), "device": dev, "label": "", "uuid": "",
                     "fstype": fstype, "mountpoint": mp, "size": 0, "rm": rm_flag,
                     "hotplug": rm_flag, "model": "", "tran": ""}
                if _looks_removable(v):
                    free_total, free = _statvfs(mp)
                    v["total"] = free_total
                    v["free"] = free
                    vols.append(v)
    except Exception:
        pass
    return vols


def list_volumes_linux():
    tree = _lsblk_tree()
    vols = []
    if tree:
        for dev in tree.get("blockdevices") or []:
            _walk(dev, vols)
    else:
        vols = _proc_mounts_fallback()
    return [v for v in vols if _looks_removable(v)]


# ---------------------------------------------------------------- macOS
def list_volumes_macos():
    vols = []
    try:
        for name in os.listdir("/Volumes"):
            mp = os.path.join("/Volumes", name)
            if not os.path.ismount(mp):
                continue
            total, free = _statvfs(mp)
            vols.append({"name": name, "device": "", "label": name, "uuid": "",
                         "fstype": "", "mountpoint": mp, "size": total, "total": total,
                         "free": free, "rm": True, "hotplug": True, "model": "", "tran": ""})
    except Exception:
        pass
    return vols


# ---------------------------------------------------------------- Windows
def list_volumes_windows():
    """盘符扫描。拿不到卷标就当空字符串，不抛异常。"""
    vols = []
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        bitmask = k32.GetLogicalDrives()
        DRIVE_REMOVABLE = 2
        for i in range(26):
            if not (bitmask >> i) & 1:
                continue
            root = chr(ord("A") + i) + ":\\"
            dtype = k32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if dtype not in (DRIVE_REMOVABLE, 3, 4):
                continue
            label_buf = ctypes.create_unicode_buffer(261)
            fs_buf = ctypes.create_unicode_buffer(261)
            k32.GetVolumeInformationW(ctypes.c_wchar_p(root), label_buf, 261, None, None, None, fs_buf, 261)
            free = ctypes.c_ulonglong(0)
            total = ctypes.c_ulonglong(0)
            k32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(root),
                                    ctypes.byref(free), ctypes.byref(total), None)
            vols.append({
                "name": root[:2], "device": root, "label": label_buf.value or "",
                "uuid": "", "fstype": fs_buf.value or "", "mountpoint": root,
                "size": int(total.value), "total": int(total.value), "free": int(free.value),
                "rm": dtype == DRIVE_REMOVABLE, "hotplug": dtype == DRIVE_REMOVABLE,
                "model": "", "tran": "usb" if dtype == DRIVE_REMOVABLE else "",
            })
    except Exception:
        pass
    return vols


# ---------------------------------------------------------------- 对外
def list_volumes():
    """当前插着的、看起来可移动的卷。"""
    system = platform.system()
    if system == "Linux":
        vols = list_volumes_linux()
    elif system == "Darwin":
        vols = list_volumes_macos()
    elif system == "Windows":
        vols = list_volumes_windows()
    else:
        vols = []
    for v in vols:
        v["key"] = _vol_key(v)
        mp = v.get("mountpoint") or ""
        v["exists"] = os.path.isdir(mp)
        v["writable"] = _writable(mp) if v["exists"] else False
        # 读不到容量（挂载点还没就绪、或没权限）就不要报个 100% 出来吓人
        v["used_pct"] = round((1 - (v["free"] / v["total"])) * 100) if v.get("total") and v.get("free") is not None else None
    return sorted(vols, key=lambda x: x.get("mountpoint") or "")


def _writable(path):
    try:
        return os.access(path, os.W_OK)
    except Exception:
        return False


def diff_volumes(before, after):
    """对比两次快照，给插拔事件。after 里有、before 里没有的算插入，反之算拔出。"""
    b = {v["key"]: v for v in before}
    a = {v["key"]: v for v in after}
    events = []
    for k, v in a.items():
        if k not in b:
            events.append({"event": "add", "key": k, "volume": v})
    for k, v in b.items():
        if k not in a:
            events.append({"event": "remove", "key": k, "volume": v})
    return events


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}TB"


# ==================== 代理本体（内联自 agent/syncark-agent.py） ====================
import argparse
import json
import os
import platform
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


HERE = Path(__file__).resolve().parent

AGENT_VERSION = "0.1.0"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def load_conf(args):
    conf = {"url": "", "token": "", "interval": 3}
    f = HERE / "agent.json"
    if f.exists():
        try:
            conf.update(json.loads(f.read_text("utf-8")))
        except Exception as e:
            log(f"agent.json 读不了，先忽略：{e}")
    conf["url"] = args.url or os.environ.get("SYNCARK_URL") or conf.get("url") or ""
    conf["token"] = args.token or os.environ.get("SYNCARK_TOKEN") or conf.get("token") or ""
    if args.interval:
        conf["interval"] = args.interval
    try:
        conf["interval"] = max(1.0, float(conf["interval"]))
    except Exception:
        conf["interval"] = 3.0
    conf["url"] = conf["url"].rstrip("/")
    return conf


def post(conf, path, payload, timeout=8):
    url = conf["url"] + path
    body = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-SyncArk-Token", conf["token"])
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def get(conf, path, timeout=6):
    with urllib.request.urlopen(conf["url"] + path, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def host_info():
    return {"host": socket.gethostname(), "platform": platform.platform()[:80]}


def cmd_once(pretty=False):
    vols = list_volumes()
    if pretty:
        if not vols:
            print("没发现可移动的卷")
            return 0
        for v in vols:
            print(f"{v.get('label') or v.get('name'):<20} {v.get('mountpoint'):<24} "
                  f"{v.get('fstype') or '?':<8} 可用 {round((v.get('free') or 0)/1073741824, 1)}G  "
                  f"{'可写' if v.get('writable') else '只读'}  {v.get('key')}")
        return 0
    print(json.dumps({"agent": AGENT_VERSION, **host_info(), "volumes": vols},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_check(conf):
    if not conf["url"]:
        log("还没配地址，用 SYNCARK_URL=http://对方:18089 或 agent.json 里的 url")
        return 2
    try:
        info = get(conf, "/api/agent/ping")
        log(f"控制台连得上：{info.get('node_name')} · 同舟 {info.get('version')} · {conf['url']}")
    except Exception as e:
        log(f"连不上 {conf['url']}：{e}")
        return 1
    if not conf["token"]:
        log("还没填 token，去控制台「设置 → 功能模块 → 可移动介质」里复制")
        return 1
    try:
        r = post(conf, "/api/agent/report",
                 {"host": socket.gethostname(), "platform": platform.platform()[:80],
                  "volumes": [], "events": []}, timeout=8)
        if r.get("ok"):
            log("token 通过，容器收下了一次空上报")
            return 0
        log(f"上报被拒：{r.get('error')}")
        return 1
    except urllib.error.HTTPError as e:
        log(f"上报被拒（HTTP {e.code}）：token 可能不对，或者代理上报被关了")
        return 1
    except Exception as e:
        log(f"上报失败：{e}")
        return 1


def cmd_run(conf):
    if not conf["url"] or not conf["token"]:
        log("缺少地址或 token：SYNCARK_URL=… SYNCARK_TOKEN=… （或写进 agent.json）")
        return 2
    log(f"代理 {AGENT_VERSION} 启动 → {conf['url']}，每 {conf['interval']}s 看一次")
    prev = list_volumes()
    log(f"现在认到 {len(prev)} 个可移动卷")
    for v in prev:
        log(f"  · {v.get('label') or v.get('name')}  {v.get('mountpoint')}  "
            f"可用 {round((v.get('free') or 0) / 1073741824, 1)}G")

    fail = 0
    last_report = 0.0
    # 一启动先报一次：让控制台马上知道代理活着、现在插着什么，不用等下一个心跳
    try:
        post(conf, "/api/agent/report", {**host_info(), "volumes": prev, "events": []})
        last_report = time.time()
        log("已把当前状态报给控制台")
    except Exception as e:
        log(f"首次上报失败：{e}（会继续重试）")
        fail = 1
    while True:
        try:
            time.sleep(conf["interval"])
            cur = list_volumes()
            events = diff_volumes(prev, cur)
            for ev in events:
                v = ev["volume"]
                log(f"{'插上' if ev['event'] == 'add' else '拔出'}：{v.get('label') or v.get('name')}"
                    f"  {v.get('mountpoint')}")
            # 有变化立刻报，没变化也按 30 秒发一次心跳
            if events or time.time() - last_report > 30:
                r = post(conf, "/api/agent/report",
                         {**host_info(), "volumes": cur, "events": events})
                last_report = time.time()
                if r.get("triggered"):
                    log(f"容器已按规则开跑 {len(r['triggered'])} 个任务")
            prev = cur
            if fail:
                log("连接恢复正常")
                fail = 0
        except KeyboardInterrupt:
            log("收到 Ctrl+C，代理退出")
            return 0
        except Exception as e:
            fail += 1
            if fail in (1, 5) or fail % 20 == 0:
                log(f"上报失败（第 {fail} 次）：{e}；继续重试，本地快照照常更新")
            prev = locals().get("cur", prev)
            time.sleep(min(30, 2 ** min(fail, 5)))


def main():
    ap = argparse.ArgumentParser(description="同舟 SyncArk 主机代理：把插拔报给容器")
    ap.add_argument("--url", help="控制台地址，如 http://192.168.0.21:18089")
    ap.add_argument("--token", help="控制台里的代理 token")
    ap.add_argument("--interval", type=float, help="扫描间隔秒数，默认 3")
    ap.add_argument("--once", action="store_true", help="只看一眼当前卷，不上报")
    ap.add_argument("--pretty", action="store_true", help="配合 --once，打人看的表格")
    ap.add_argument("--check", action="store_true", help="测控制台连通与 token")
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args()
    if args.version:
        print(AGENT_VERSION)
        return 0
    if args.once:
        return cmd_once(args.pretty)
    conf = load_conf(args)
    if args.check:
        return cmd_check(conf)
    return cmd_run(conf)


if __name__ == "__main__":
    sys.exit(main())
