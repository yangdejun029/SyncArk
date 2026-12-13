#!/usr/bin/env python3
"""同舟 SyncArk · 卷检测

给 1.2.0 的可移动介质同步打地基：认得出插进来的是什么盘、里面有没有东西、
还有多少空间、能不能安全拔走。

只用标准库，Linux 读 lsblk / /proc/mounts，Windows 走 ctypes，macOS 读 /Volumes。
单独跑就是一个人看的体检工具：

    python3 app/volumes.py            # 打一份 JSON
    python3 app/volumes.py --pretty   # 人看的表格
    python3 app/volumes.py --watch    # 盯着插拔，变化时打一行事件

设计上的几条线：
- 只看「已经挂载并且看起来像外接盘」的卷，系统盘不往里塞
- 认卷的身份用 UUID 优先，没有 UUID 才退回挂载点，避免拔了再插换个名字就认不出
- 不主动挂载、不卸载、不格式化，只读状态。真正动手的动作留给上层，且要用户确认
"""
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


# 容器里把 /media、/usb 这类目录 bind 进来时，挂载表里会多出一条"设备=宿主机系统盘、
# 挂载点正好是 /media"的假卷（真机实测：设置页会凭空多出一块 48G 的盘）。
# 真的 U 盘不会用 ext4/xfs 这类系统盘文件系统，借此把它们区分开。
_SYSTEM_FS = ("ext4", "xfs", "btrfs", "zfs", "overlay", "f2fs")


def _looks_removable(vol):
    """这块盘值不值得当成「可移动介质」对待。"""
    mp = (vol.get("mountpoint") or "").lower()
    if not mp:
        return False
    # 前缀整体命中也要挡：群晖容器把 /volumeUSB1 bind 进来，容器里看的挂载点是 /volumeusb1，
    # 老写法只比对"/volumeusb"这种精确值，于是没拔盘也会凭空多出一块盘。
    if not (vol.get("rm") or vol.get("hotplug")) \
            and (vol.get("fstype") or "").lower() in _SYSTEM_FS \
            and mp.startswith(REMOVABLE_PREFIXES):
        return False
    if vol.get("rm") or vol.get("hotplug"):
        return True
    return mp.startswith(REMOVABLE_PREFIXES)


def norm_uuid(s):
    """把 UUID 归一化成一种写法：大写、去掉连字符。

    同一块盘 Linux 的 blkid 读出来是 B411-71AB，Windows 的
    GetVolumeInformationW 是 B41171AB —— 同一条身份，两种写法。
    任务跟着盘跨机器跑（总舵 / 渡口）时，这两种写法必须能对上。
    """
    return "".join(ch for ch in str(s or "").upper() if ch in "0123456789ABCDEF")


def _vol_key(vol):
    """卷的身份：优先 UUID，其次卷标 + 容量，最后挂载点。"""
    if vol.get("uuid"):
        return "uuid:" + norm_uuid(vol["uuid"])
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


def _blkid(dev):
    """没有 lsblk 的系统（群晖 DSM 就是），用 blkid 补 UUID / 文件系统 / 卷标。

    群晖既没有 lsblk，也没有 /dev/disk/by-uuid，唯一的身份来源就是 blkid。
    拿不到就返回空字典，调用方继续退回 path: 前缀。
    """
    exe = shutil.which("blkid") or "/usr/sbin/blkid"
    if not os.path.exists(exe):
        return {}
    try:
        out = subprocess.run([exe, "-o", "export", dev],
                             capture_output=True, text=True, timeout=6)
        if out.returncode != 0:
            return {}
        info = {}
        for line in (out.stdout or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                info[k.strip()] = v.strip()
        return {"uuid": info.get("UUID", ""), "fstype": info.get("TYPE", ""),
                "label": info.get("LABEL", "")}
    except Exception:
        return {}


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
    dev = "/dev/" + (node.get("name") or "")
    label = node.get("label") or ""
    uuid = node.get("uuid") or ""
    fstype = node.get("fstype") or ""
    if not uuid:
        info = _blkid(dev)
        uuid = info.get("uuid", "")
        fstype = fstype or info.get("fstype", "")
        label = label or info.get("label", "")
    out.append({
        "name": node.get("name") or "",
        "device": dev,
        "label": label,
        "uuid": uuid,
        "fstype": fstype,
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
                    info = _blkid(dev)
                    v["uuid"] = info.get("uuid", "")
                    v["fstype"] = info.get("fstype") or fstype
                    v["label"] = info.get("label", "")
                    free_total, free = _statvfs(mp)
                    v["size"] = free_total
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
def _win_bus_type(root):
    """这块盘到底插在 USB 上，还是焊在主板上的。

    为什么不能只用 GetDriveTypeW：U 盘刚插上、或者盘上带着"需要修复"的脏标志时，
    系统会短暂把 removable 报成 DRIVE_FIXED（真机踩过：同一块 FAT32 U 盘，
    插着不动时类型是 2，拔了再插回来那几秒变成 3，于是被判成"不是可移动盘"，
    整块盘从列表里消失、盯着它的任务也不触发）。
    这里直接问存储栈要 BusType 和 RemovableMedia 标志，不靠盘符猜。
    """
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        path = "\\\\.\\" + root.rstrip("\\")
        h = k32.CreateFileW(ctypes.c_wchar_p(path), 0, 3, None, 3, 0, None)  # 只问信息，不要读写权限
        if not h or h == wintypes.HANDLE(-1).value:
            return ""
        try:
            IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1400

            class SPQ(ctypes.Structure):
                _fields_ = [("PropertyId", ctypes.c_int), ("QueryType", ctypes.c_int),
                            ("Additional", ctypes.c_byte * 4)]

            buf = ctypes.create_string_buffer(1024)
            returned = wintypes.DWORD(0)
            q = SPQ(0, 0, (ctypes.c_byte * 4)(0, 0, 0, 0))
            ok = k32.DeviceIoControl(h, IOCTL_STORAGE_QUERY_PROPERTY, ctypes.byref(q),
                                     ctypes.sizeof(q), buf, ctypes.sizeof(buf),
                                     ctypes.byref(returned), None)
            if not ok or returned.value < 29:
                return ""
            # STORAGE_DEVICE_DESCRIPTOR：RemovableMedia 在偏移 10，BusType 在偏移 28
            if buf.raw[10]:
                return "usb-removable"
            bustype = buf.raw[28]
            return {0x01: "scsi", 0x02: "atapi", 0x03: "ata", 0x04: "1394", 0x06: "fibre",
                    0x07: "usb", 0x08: "raid", 0x09: "iscsi", 0x0A: "sas", 0x0B: "sata",
                    0x0C: "sd", 0x0D: "mmc", 0x11: "nvme", 0x12: "scm"}.get(bustype, f"bus{bustype}")
        finally:
            k32.CloseHandle(h)
    except Exception:
        return ""


def list_volumes_windows():
    """盘符扫描。拿不到卷标就当空字符串，不抛异常。"""
    vols = []
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        DRIVE_REMOVABLE = 2
        DRIVE_FIXED, DRIVE_REMOTE = 3, 4
        # 先问系统"现在有哪些盘符"。但有些盘明明插着却不在这张表里：
        # 带"需要修复"脏标志的盘、以及刚拔插过的盘，Windows 要等有人真的去访问它，
        # 才会把挂载点挂上（真机踩过：资源管理器里能看到 D:，程序这边 GetLogicalDrives
        # 一个盘都没有，插上就跑自然也不会触发）。所以对没进表的盘符再戳一下：
        # 列一下它的根目录，系统就会把这块盘挂上来，之后照常认。
        roots = [chr(ord("A") + i) + ":\\" for i in range(26)]
        bitmask = k32.GetLogicalDrives()
        live = []
        for i, root in enumerate(roots):
            if (bitmask >> i) & 1:
                live.append(root)
                continue
            if i < 2:                       # A: / B: 老软驱位，不用管
                continue
            try:
                os.listdir(root)            # 戳一下，逼系统挂载
            except Exception:
                continue
            if k32.GetDriveTypeW(ctypes.c_wchar_p(root)) in (DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_REMOTE):
                live.append(root)
        for root in live:
            dtype = k32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if dtype not in (DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_REMOTE):
                continue
            # 刚插上的那几秒，卷还没就绪，GetVolumeInformationW 会失败，
            # 于是卷序列号取空、fstype 也取空。这时候如果照报不误，上层拿到的
            # 是一个"没有身份"的卷（key 退化成 path:D:\\），盯着它的任务就对不上、
            # 不触发（真机踩过：系统日志写着"检测到接入"，任务却一动不动）。
            # 所以这里多试几次；还是拿不到就这一轮先不报，等下一轮它带着卷序列号出现。
            label_buf = ctypes.create_unicode_buffer(261)
            fs_buf = ctypes.create_unicode_buffer(261)
            serial = wintypes.DWORD(0)
            for _try in range(5):
                label_buf = ctypes.create_unicode_buffer(261)
                fs_buf = ctypes.create_unicode_buffer(261)
                serial = wintypes.DWORD(0)
                k32.GetVolumeInformationW(ctypes.c_wchar_p(root), label_buf, 261,
                                          ctypes.byref(serial), None, None, fs_buf, 261)
                if fs_buf.value:
                    break
                time.sleep(0.3)
            if not fs_buf.value:
                continue
            free = ctypes.c_ulonglong(0)
            total = ctypes.c_ulonglong(0)
            k32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(root),
                                    ctypes.byref(free), ctypes.byref(total), None)
            # 卷序列号当身份：盘没卷标时也能认出来，换个盘符插进来照样对得上
            uuid = f"{serial.value:08X}" if serial.value else ""
            # 盘符类型不一定靠谱（见 _win_bus_type 的说明），USB 总线上的盘一律算可移动
            bus = _win_bus_type(root)
            removable = dtype == DRIVE_REMOVABLE or bus.startswith("usb")
            vols.append({
                "name": root[:2], "device": root, "label": label_buf.value or "",
                "uuid": uuid, "fstype": fs_buf.value or "", "mountpoint": root,
                "size": int(total.value), "total": int(total.value), "free": int(free.value),
                "rm": removable, "hotplug": removable,
                "model": "", "bus": bus, "tran": "usb" if removable else bus,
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
    # Windows 那边是"扫全部盘符"，系统盘 C: 也会被捞进来（真机实测：设置页显示
    # 认到 2 个外接卷，其中一个其实是 1.9T 的 C 盘）。统一过一遍可移动判定。
    vols = [v for v in vols if _looks_removable(v)]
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


def _print_table(vols):
    if not vols:
        print("没发现可移动的卷（插一块 U 盘或移动硬盘再试）")
        return
    print(f"{'卷':<22}{'挂载点':<26}{'文件系统':<8}{'总量':>9}{'可用':>9}  {'可写':<5}{'标识'}")
    for v in vols:
        label = (v.get("label") or v.get("name") or "—")[:20]
        print(f"{label:<22}{v['mountpoint'][:24]:<26}{v.get('fstype') or '?':<8}"
              f"{human(v.get('total')):>9}{human(v.get('free')):>9}  "
              f"{'是' if v.get('writable') else '否':<5}{v.get('key','')[:28]}"
              + ("" if v.get("exists") else "  [挂载点不可访问]"))


def main(argv):
    if "--watch" in argv:
        prev = list_volumes()
        print(f"盯着看（{len(prev)} 个卷已插着），插拔时打一行事件，Ctrl+C 退出", flush=True)
        interval = 2.0
        while True:
            time.sleep(interval)
            cur = list_volumes()
            for ev in diff_volumes(prev, cur):
                v = ev["volume"]
                act = "插入" if ev["event"] == "add" else "拔出"
                print(json.dumps({"event": ev["event"], "at": int(time.time()),
                                  "act": act, "label": v.get("label"), "mountpoint": v.get("mountpoint"),
                                  "key": v.get("key")}, ensure_ascii=False), flush=True)
            prev = cur
    vols = list_volumes()
    if "--pretty" in argv:
        _print_table(vols)
        return 0
    print(json.dumps({"system": platform.system(), "volumes": vols}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))