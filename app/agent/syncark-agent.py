#!/usr/bin/env python3
"""同舟 SyncArk 主机探针（syncark-agent）

为什么需要它：容器看不见宿主机新插进来的盘。这个脚本跑在宿主机上，
每隔几秒扫一次挂载表，把「插上了 / 拔掉了」这两件事报给容器，容器里
的「插上就跑」任务才知道该动了。

它只读状态，不挂载、不卸载、不格式化、不动任何文件。

环境变量（也可用命令行参数覆盖）：
    SYNCARK_URL       控制台地址，默认 http://127.0.0.1:18089
    SYNCARK_TOKEN     控制台「设备配对 → 主机代理」里给的令牌
    SYNCARK_INTERVAL  扫描间隔秒，默认 5
    SYNCARK_HEARTBEAT 心跳间隔秒，默认 30（没变化也要报一次，证明还活着）

单独跑一次看看：
    python3 syncark-agent.py --once
"""
import argparse
import fcntl
import json
import os
import platform
import socket
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import volumes  # noqa: E402  同目录下的卷检测，纯标准库


def log(msg):
    sys.stdout.write(time.strftime("[%m-%d %H:%M:%S] ") + msg + "\n")
    sys.stdout.flush()


def post(base, token, payload, timeout=8):
    url = base.rstrip("/") + "/api/agent/report"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-SyncArk-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def host_name():
    try:
        return socket.gethostname()[:80]
    except Exception:
        return "unknown"


def plat_name():
    if os.path.exists("/etc/synoinfo.conf"):
        return "synology"
    return platform.system().lower()


def snapshot():
    return volumes.list_volumes()


def main(argv=None):
    ap = argparse.ArgumentParser(description="同舟 SyncArk 主机探针")
    ap.add_argument("--url", default=os.environ.get("SYNCARK_URL", "http://127.0.0.1:18089"))
    ap.add_argument("--token", default=os.environ.get("SYNCARK_TOKEN", ""))
    ap.add_argument("--interval", type=float, default=float(os.environ.get("SYNCARK_INTERVAL", "5")))
    ap.add_argument("--heartbeat", type=float, default=float(os.environ.get("SYNCARK_HEARTBEAT", "30")))
    ap.add_argument("--once", action="store_true", help="只报一次，然后退出（排查用）")
    a = ap.parse_args(argv)

    if not a.token:
        log("缺令牌：到控制台「设备配对 → 主机代理」里复制完整安装命令")
        return 2

    # 只允许一个实例：重复安装、cron 和自启撞在一起时不要互相抢着上报
    lock = None
    if not os.environ.get("SYNCARK_NO_LOCK"):
        lock_path = os.path.join(HERE, ".agent.lock")
        try:
            lock = open(lock_path, "w")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except PermissionError:
            # 不是 root 跑一次排查（文件归 root），不挡着，只是没有单实例保护
            lock = None
        except OSError:
            log("已经有一个探针在跑，这次不重复启动")
            return 0

    log(f"启动：{a.url} · 每 {a.interval:g}s 扫一次 · 心跳 {a.heartbeat:g}s")
    prev = None
    last_hb = 0.0
    fails = 0

    while True:
        try:
            vols = snapshot()
            events = volumes.diff_volumes(prev, vols) if prev is not None else []
            now = time.time()
            if events or prev is None or (now - last_hb) >= a.heartbeat:
                payload = {
                    "host": host_name(),
                    "platform": plat_name(),
                    "volumes": vols,
                    "events": events,
                }
                r = post(a.url, a.token, payload)
                last_hb = now
                for ev in events:
                    v = ev.get("volume") or {}
                    log(("接入" if ev.get("event") == "add" else "移除")
                        + f"：{v.get('label') or v.get('name') or '未命名'} → {v.get('mountpoint')}")
                if r.get("triggered"):
                    log(f"触发了 {len(r['triggered'])} 个任务")
                if fails:
                    log("连接恢复了")
                    fails = 0
            prev = vols
        except urllib.error.HTTPError as e:
            msg = ""
            try:
                msg = e.read().decode("utf-8", "ignore")[:200]
            except Exception:
                pass
            if fails == 0:
                log(f"上报被拒（{e.code}）：{msg}。检查令牌是否和控制台里的一致")
            fails += 1
        except Exception as e:
            if fails == 0:
                log(f"上报失败：{e}")
            fails += 1
            if fails in (10, 60):
                log("还没连上，继续重试；控制台地址和容器是否在跑值得看一眼")
            # 每 10 分钟说一句，别静默躺尸：真机踩过「进程还在、心跳早停了、日志也不写」
            if fails % 200 == 0:
                log(f"已经连续失败 {fails} 次（约 {int(fails * a.interval / 60)} 分钟），还在重试")
        if a.once:
            return 0
        # 连续失败超过 10 分钟就换一个新进程（os.execv 保留 PID，自启脚本不用管）：
        # 容器重建、端口短暂不可用之后，老进程有时候会一直连不上，只能靠重启恢复。
        if fails and fails * max(1.0, a.interval) >= 600:
            log("连续失败太久，自己重启一次接着上报")
            try:
                os.execv(sys.executable, [sys.executable] + sys.argv)
            except Exception as e:
                log(f"自重启没成功：{e}，继续原地重试")
                fails = 0
        time.sleep(max(1.0, a.interval))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)