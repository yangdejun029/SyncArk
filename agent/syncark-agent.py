#!/usr/bin/env python3
"""同舟 SyncArk · 主机代理（源文件）

给别人直接用的版本是 dist/syncark-agent.py（单文件，卷检测已内联进去）。
改完这里跑一遍 `python3 scripts/build-agent.py` 重新生成。

跑在宿主机上（不是容器里），干三件事：

1. 每几秒看一眼插了什么盘，认得出卷标、容量、文件系统
2. 有变化就报给容器里的同舟（HTTP + token），容器负责真正的搬运
3. 什么都不变的时候也报一次心跳，让控制台知道它还活着

为什么要有它：容器经常看不到 /dev、也没有 udev，插拔事件传不进去。宿主机上跑一个
几 KB 的脚本，比在容器里硬塞权限干净得多。

用法：

    # 1. 在控制台「设置 → 功能模块 → 可移动介质」里拿 token
    # 2. 跑起来（前台看输出，先确认能连上）
    SYNCARK_URL=http://192.168.0.21:18089 SYNCARK_TOKEN=<token> ./syncark-agent.py

    # 只看一眼现在认到什么，不上报
    ./syncark-agent.py --once --pretty

    # 测试能不能连上控制台
    ./syncark-agent.py --check

配置也可以写成同目录的 agent.json：

    {"url": "http://192.168.0.21:18089", "token": "…", "interval": 3}

命令行参数优先于环境变量，环境变量优先于 agent.json。

注意：容器要能看到盘的挂载路径（compose 里把 /media 或 /mnt 之类 bind 进去），
否则代理报得上来、容器搬不动。代理自己只读状态，不挂载、不卸载、不格式化。
"""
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
for cand in (HERE, HERE.parent / "app"):
    if (cand / "volumes.py").exists() and str(cand) not in sys.path:
        sys.path.insert(0, str(cand))

try:
    from volumes import list_volumes, diff_volumes
except Exception as e:      # pragma: no cover
    sys.stderr.write(f"找不到 volumes.py（应该和本脚本放在一起）：{e}\n")
    sys.exit(2)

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