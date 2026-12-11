#!/usr/bin/env python3
"""同舟 SyncArk · 网盘（rclone）

rsync 只会跟「另一台机器的目录」说话，网盘不认。所以网盘这一路交给 rclone：
它认一百多种后端（阿里云盘、百度网盘、OneDrive、S3、WebDAV……），一次配置到处用。

只用标准库封装它的命令行，不引 Python 包：

    python3 app/cloud.py                # 看 rclone 在不在、有哪些远端
    python3 app/cloud.py --ls gdrive:photos
    python3 app/cloud.py --about gdrive:

几个约定：
- 配置默认读 /config/rclone/rclone.conf（可用 RCLONE_CONFIG 覆盖），和 rclone 自己一致
- 远端名字一律带冒号（`gdrive:`），这是 rclone 的语法，不给用户改
- 既支持命令行 rclone config，也支持网页上建/改/删远端（走 config create/update/delete）
- 需要浏览器授权的那种网盘，网页上填 token；不想碰命令行也行，用「粘贴 token」那一档
- 传输只走 copy / sync 两个动作，不碰 mount（容器里挂 FUSE 要额外权限，不值得）
"""
import json
import os
import shutil
import subprocess
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))

# rclone 可执行文件：环境变量 > PATH > 常见位置
CANDIDATES = [
    os.environ.get("SYNCARK_RCLONE", ""),
    "rclone",
    "/usr/local/bin/rclone",
    "/usr/bin/rclone",
    os.path.join(APP_DIR, "rclone"),
]


def bin_path():
    for c in CANDIDATES:
        if not c:
            continue
        p = c if os.path.sep in c else shutil.which(c)
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


def config_path():
    return os.environ.get("RCLONE_CONFIG") or "/config/rclone/rclone.conf"


def _run(args, timeout=30):
    exe = bin_path()
    if not exe:
        raise RuntimeError("没找到 rclone")
    cmd = [exe] + list(args)
    cfg = config_path()
    if cfg and os.path.isfile(cfg):
        cmd += ["--config", cfg]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or "").strip().splitlines()
        raise RuntimeError(msg[-1] if msg else f"rclone 退出码 {p.returncode}")
    return p.stdout


def status():
    """给界面用的一句话体检：装没装、什么版本、配了几个远端、配置文件在哪。"""
    exe = bin_path()
    out = {"installed": bool(exe), "path": exe, "version": "", "config": config_path(),
           "config_exists": os.path.isfile(config_path()), "remotes": [], "error": ""}
    if not exe:
        out["error"] = "镜像里没有 rclone"
        return out
    try:
        first = (subprocess.run([exe, "version"], capture_output=True, text=True, timeout=10)
                 .stdout.splitlines() or [""])[0]
        out["version"] = first.replace("rclone", "").strip()
    except Exception as e:
        out["error"] = f"跑不起来：{e}"
    try:
        out["remotes"] = list_remotes()
    except Exception as e:
        out["error"] = out["error"] or str(e)
    return out


def list_remotes():
    """只要名字，不带冒号的那种（rclone listremotes 会带）。"""
    txt = _run(["listremotes"])
    return [line.strip().rstrip(":") for line in txt.splitlines() if line.strip()]


def about(remote):
    """远端容量，网盘大多支持；不支持的会报错，调用方忽略即可。"""
    remote = remote if remote.endswith(":") else remote + ":"
    try:
        return json.loads(_run(["about", remote, "--json"], timeout=20))
    except Exception:
        return {}


def ls(remote, path="", dirs_only=False):
    """列一个远端目录。返回 [{name, path, is_dir, size, modtime}]，按名字排。"""
    remote = remote if remote.endswith(":") else remote + ":"
    target = remote + (path or "").lstrip("/")
    args = ["lsjson", target, "--no-mimetype", "--fast-list"]
    if dirs_only:
        args.append("--dirs-only")
    try:
        items = json.loads(_run(args, timeout=60) or "[]")
    except RuntimeError as e:
        # --fast-list 有些后端不支持，退回普通列法
        if "fast-list" in str(e).lower() or "not supported" in str(e).lower():
            items = json.loads(_run(["lsjson", target, "--no-mimetype"], timeout=60) or "[]")
        else:
            raise
    out = []
    for it in items:
        out.append({"name": it.get("Name") or "",
                    "path": it.get("Path") or it.get("Name") or "",
                    "is_dir": bool(it.get("IsDir")),
                    "size": it.get("Size") or 0})
    out.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return out


def split_remote(spec):
    """把 `gdrive:Photos/2026` 拆成（`gdrive:`, `Photos/2026`）。没有冒号就当本地路径。"""
    spec = (spec or "").strip()
    if ":" not in spec:
        return "", spec
    name, _, rest = spec.partition(":")
    return name + ":", rest.lstrip("/")


def join_remote(remote, path):
    remote = (remote or "").strip()
    if remote and not remote.endswith(":"):
        remote += ":"
    return remote + (path or "").lstrip("/")


def build_transfer(src, dst, mode="copy", excludes=(), bwlimit="", transfers=4,
                   checkers=8, dry_run=False, fast_list=False):
    """拼一条 rclone 命令。

    mode: copy（只加不删）/ sync（让目标跟源一致，会删东西）/ check（只比对不动）
    返回 (args, 说明文字)。
    """
    exe = bin_path()
    if not exe:
        raise RuntimeError("没找到 rclone")
    args = [exe, mode, src, dst,
            "--stats", "1s", "--use-json-log", "--stats-log-level", "NOTICE",
            "--transfers", str(max(1, int(transfers or 4))),
            "--checkers", str(max(1, int(checkers or 8))),
            "--retries", "3", "--low-level-retries", "10",
            "--contimeout", "30s", "--timeout", "5m"]
    cfg = config_path()
    if cfg and os.path.isfile(cfg):
        args += ["--config", cfg]
    if fast_list:
        args.append("--fast-list")
    if bwlimit:
        args += ["--bwlimit", str(bwlimit)]
    for pat in excludes or ():
        pat = str(pat).strip()
        if pat:
            args += ["--exclude", pat]
    if dry_run:
        args.append("--dry-run")
    return args


def parse_stats_line(line):
    """rclone 的 --use-json-log --stats 输出是一行一个 JSON。

    只挑出带 stats 的那种，换成界面用的进度结构；别的行返回 None。
    """
    line = (line or "").strip()
    if not line.startswith("{"):
        return None
    try:
        d = json.loads(line)
    except Exception:
        return None
    st = d.get("stats")
    if not isinstance(st, dict):
        # 文件级日志：带 object 的才是真的搬了东西
        if d.get("object"):
            return {"_object": d.get("object"), "_msg": d.get("msg") or ""}
        return None
    total = st.get("totalBytes") or 0
    done = st.get("bytes") or 0
    pct = int(done * 100 / total) if total else 0
    speed = st.get("speed") or 0
    eta = st.get("eta")
    return {
        "pct": max(0, min(100, pct)),
        "bytes": done,
        "total": total,
        "files": st.get("transfers") or 0,
        "files_total": st.get("totalTransfers") or 0,
        "errors": st.get("errors") or 0,
        "speed": _rate(speed),
        "eta": _eta(eta),
        "deletes": st.get("deletes") or 0,
    }


def _rate(bps):
    bps = float(bps or 0)
    if bps <= 0:
        return ""
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bps < 1024 or unit == "GB/s":
            return f"{bps:.1f}{unit}" if unit != "B/s" else f"{int(bps)}B/s"
        bps /= 1024
    return ""


def _eta(v):
    try:
        v = float(v or 0)
    except Exception:
        return ""
    if v <= 0:
        return ""
    v = int(v)
    if v >= 3600:
        return f"{v // 3600}h{v % 3600 // 60:02d}m"
    if v >= 60:
        return f"{v // 60}m{v % 60:02d}s"
    return f"{v}s"


def providers():
    """rclone 认识的整份后端清单（名称、说明、每一项要填什么），给网页画表单用。

    只留界面上真正要画的信息：把 Dump 掉的无聊字段剔掉，Help 只取第一段。
    """
    data = json.loads(_run(["config", "providers"], timeout=60))
    out = []
    for p in data:
        opts = []
        for o in p.get("Options") or []:
            if o.get("Hide"):
                continue
            opts.append({
                "name": o.get("Name", ""),
                "help": (o.get("Help") or "").split("\n\n")[0],
                "type": o.get("Type", "string"),
                "default": o.get("DefaultStr") or "",
                "required": bool(o.get("Required")),
                "advanced": bool(o.get("Advanced")),
                "password": bool(o.get("IsPassword")) or bool(o.get("Sensitive")),
                "exclusive": bool(o.get("Exclusive")),
                "examples": [{"v": e.get("Value"), "h": e.get("Help")}
                             for e in (o.get("Examples") or [])][:20],
            })
        out.append({"name": p.get("Name", ""), "desc": p.get("Description", ""), "options": opts})
    return out


def dump():
    """现有远端及其参数（原样，含 token，别直接甩给界面）。"""
    try:
        return json.loads(_run(["config", "dump"]))
    except Exception:
        return {}


SECRET_KEYS = {"token", "pass", "password", "client_secret", "secret", "key", "api_key",
               "service_account_credentials", "sas_url", "bearer_token"}


def remotes_detail():
    """界面用的远端清单：名字、类型、能公开看的几个参数，敏感值一律遮掉。"""
    d = dump()
    out = []
    for name, cfg in d.items():
        safe = {}
        for k, v in cfg.items():
            if k in ("type",):
                continue
            if k.lower() in SECRET_KEYS or "secret" in k.lower() or "token" in k.lower():
                safe[k] = "***"
            elif isinstance(v, str) and len(v) > 120:
                safe[k] = v[:60] + "…"
            else:
                safe[k] = v
        out.append({"name": name, "type": cfg.get("type", ""), "options": safe})
    return out


def _valid_name(name):
    name = (name or "").strip()
    if not name or ":" in name or "/" in name or name.startswith("-"):
        raise ValueError("网盘名字不能为空，也不能带冒号或斜杠")
    return name


def create_remote(name, rtype, options=None):
    """网页上建一个远端。options 是 {键: 值}，密码类由 rclone 自己 obscure。"""
    name = _valid_name(name)
    if not rtype:
        raise ValueError("要先选网盘类型")
    args = ["config", "create", name, rtype, "--non-interactive", "--obscure"]
    for k, v in (options or {}).items():
        if v is None or v == "":
            continue
        args += [k, "true" if v is True else "false" if v is False else str(v)]
    _run(args, timeout=120)
    return name


def update_remote(name, options=None):
    name = _valid_name(name)
    args = ["config", "update", name, "--non-interactive", "--obscure"]
    for k, v in (options or {}).items():
        if v is None or v == "":
            continue
        args += [k, "true" if v is True else "false" if v is False else str(v)]
    _run(args, timeout=120)
    return name


def delete_remote(name):
    name = _valid_name(name)
    _run(["config", "delete", name], timeout=60)
    # 删完把多余的节和注释留在文件里也没事，rclone 自己会理
    return name


def auth_url(remote_type="drive"):
    """给「还没配过远端」的人一个下一步：用 rclone authorize 生成 token 的说明链接。"""
    return "https://rclone.org/commands/rclone_authorize/"


def main(argv):
    if "--ls" in argv:
        i = argv.index("--ls")
        spec = argv[i + 1] if len(argv) > i + 1 else ""
        remote, path = split_remote(spec)
        print(json.dumps(ls(remote, path), ensure_ascii=False, indent=2))
        return 0
    if "--about" in argv:
        i = argv.index("--about")
        print(json.dumps(about(argv[i + 1] if len(argv) > i + 1 else ""), ensure_ascii=False, indent=2))
        return 0
    st = status()
    if "--pretty" in argv:
        print(f"rclone：{st['version'] or '没装'}  {st['path']}")
        print(f"配置：{st['config']}（{'存在' if st['config_exists'] else '不存在'}）")
        print(f"远端：{', '.join(st['remotes']) or '（没有，先 rclone config 加一个）'}")
        for name in st["remotes"]:
            ab = about(name)
            if ab.get("total"):
                print(f"  · {name}: 已用 {ab.get('used', 0) / 2**30:.1f}G / 共 {ab['total'] / 2**30:.1f}G")
        if st["error"]:
            print(f"注意：{st['error']}")
        return 0
    print(json.dumps(st, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))