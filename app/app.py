#!/usr/bin/env python3
"""同舟 SyncArk（同步的渡船）控制台：一个容器同时扮演「接收端」和「发送端」，带 Web UI。

只用标准库，镜像里不需要 pip 装任何东西。
"""
import concurrent.futures
import hashlib
import json
import ipaddress
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from volumes import list_volumes as _list_volumes
except Exception:      # 卷检测只是可选能力，导不进来不能拖垮主程序
    _list_volumes = None
try:
    import plat
except Exception:      # 平台层抽不出来也不能拖垮主程序，退回 Linux 容器的老假设
    plat = None

try:
    import cloud as cloud_mod
except Exception:      # 网盘同理：镜像里没装 rclone 也只是这一块不可用
    cloud_mod = None

try:
    import hub_client as hub_mod
except Exception:      # 总舵客户端只是可选叠加层，导不进来不能拖垮船
    hub_mod = None

APP_VERSION = "1.6.19"
def _build_stamp():
    """构建时间，按「看这台机器的人」的本地时区显示。

    打包时 CI 会写一个 _build.txt（UTC ISO），这里读出来换算成本机时区——
    以前直接拿 exe 的 mtime，但 zip 里存的是打包机的本地时间且不带时区，
    解压后就整体差出一个时差（Windows 上实测慢 8 小时）。"""
    import sys as _sys        # 这个函数在模块最前面就跑，此时顶部的 import sys 还没执行到
    from datetime import datetime, timezone
    base = []
    try:
        if getattr(_sys, "_MEIPASS", None):
            base.append(_sys._MEIPASS)
    except Exception:
        pass
    for p in (getattr(_sys, "executable", None), globals().get("__file__")):
        try:
            if p:
                base.append(os.path.dirname(os.path.abspath(p)))
        except Exception:
            pass
    for root in base:
        try:
            f = os.path.join(root, "_build.txt")
            if os.path.exists(f):
                with open(f, encoding="utf-8-sig") as fh:
                    s = fh.read().strip()[:19]
                dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                return dt.astimezone().strftime("%Y-%m-%d %H:%M")
        except Exception:
            continue
    for p in (globals().get("__file__"), getattr(_sys, "executable", None)):
        try:
            if p and os.path.exists(p):
                return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(p)))
        except Exception:
            continue
    return "—"
BUILD_TIME = _build_stamp()
try:
    import platform as _plat_mod
    RUNTIME_DESC = f"{_plat_mod.system()} {_plat_mod.release()} · Python {_plat_mod.python_version()}"
except Exception:
    RUNTIME_DESC = "—"
IS_WIN = bool(plat and plat.IS_WIN)
try:   # 在容器里才谈得上「挂载」：原生 Linux 直接跑时目录本来就在盘上
    IN_CONTAINER = Path("/.dockerenv").exists() or "docker" in Path("/proc/1/cgroup").read_text("utf-8", "ignore")
except Exception:
    IN_CONTAINER = False
RSYNC_BIN = os.environ.get("RSYNC_BIN") or (plat.RSYNC_BIN if plat else "rsync")
SSH_BIN = os.environ.get("SSH_BIN") or (plat.SSH_BIN if plat else "ssh")
SSH_KEYGEN_BIN = os.environ.get("SSH_KEYGEN_BIN") or (plat.SSH_KEYGEN_BIN if plat else "ssh-keygen")

# 功能模块：界面显隐 + 后端是否加载，都由它们决定
# base 永远开着（同舟最小可用的形态就是"本机目录搬运"）
MODULES = {
    "base":      {"label": "基础目录同步", "icon": "📁", "always": True,
                  "desc": "本机目录之间的搬运，也是最稳的试水方式"},
    "peer":      {"label": "对端设备", "icon": "🖧",
                  "desc": "两台同舟互相推送 / 拉取 / 双向同步（走 SSH）"},
    "removable": {"label": "可移动介质", "icon": "🖴",
                  "desc": "U 盘、移动硬盘、SD 卡插上就自动同步"},
    "cloud":     {"label": "网盘", "icon": "☁️",
                  "desc": "OneDrive、S3、PikPak 等 rclone 直连；阿里云盘、百度网盘走 OpenList 转 WebDAV"},
    "webdav":    {"label": "WebDAV", "icon": "🗄",
                  "desc": "群晖、飞牛、Alist、Nextcloud 等给了地址就能用的存储"},
    "mobile":    {"label": "手机接入", "icon": "📱",
                  "desc": "手机扫码打开上传页，照片、文件直接传进来，不用装 App"},
}
MODULE_ORDER = ["base", "peer", "removable", "cloud", "webdav", "mobile"]

# 用途（用户语言）→ 模块（工程单位）。引导页和设置页都认这张表
PURPOSES = {
    "backup":   {"label": "把东西备份到另一台电脑 / NAS", "modules": ["peer"]},
    "removable": {"label": "插上 U 盘、移动硬盘或相机卡就自动同步", "modules": ["removable"]},
    "cloud":    {"label": "和网盘同步", "modules": ["cloud"]},
    "webdav":   {"label": "和 NAS 上的 WebDAV 同步", "modules": ["webdav"]},
    "mobile":   {"label": "手机照片自动进库", "modules": ["mobile"]},
    "local":    {"label": "只在本机整理，或先跑通试试", "modules": []},
}

# 来源类型 → 任务卡上的介质标签
SRC_KINDS = {
    "local":     {"label": "本机", "icon": "📁", "ready": True},
    "ssh":       {"label": "对端", "icon": "🖧", "ready": True},
    "removable": {"label": "移动盘", "icon": "🖴", "ready": True},
    "cloud":     {"label": "网盘", "icon": "☁️", "ready": True},
    "webdav":    {"label": "WebDAV", "icon": "🗄", "ready": True},
    "phone":     {"label": "手机", "icon": "📱", "ready": False},
}
TRIGGERS = {"interval": "按间隔", "manual": "仅手动", "attach": "插上就跑"}
_PLAT_HOME = plat.app_home() if plat else Path("/config")
_PLAT_DATA = plat.default_data_dir() if plat else Path("/data")
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", str(_PLAT_HOME)))
DATA_DIR = Path(os.environ.get("DATA_DIR", str(_PLAT_DATA)))
SSH_DIR = Path(os.environ.get("SSH_DIR", str(_PLAT_HOME / "ssh")))
WEB_PORT = int(os.environ.get("WEB_PORT", "18089"))
WEB_ROOT = Path(os.environ.get("WEB_ROOT", "/app/web"))
SSHD_CTL = os.environ.get("SSHD_CTL", "/opt/lansync/sshd-ctl.sh")
SSH_PORT = int(os.environ.get("SSH_PORT", "19722"))
# Windows 桌面版内置接收端（SFTP 服务）的端口：只用于「别人推到本机」，
# 本机主动连别人的客户端口还是 SSH_PORT，两者不混。
SERVE_PORT = int(os.environ.get("SERVE_PORT", "19723"))
SYNC_USER = os.environ.get("SYNC_USER", "lansync")
CONFIG_FILE = CONFIG_DIR / "config.json"
SECRET_FILE = CONFIG_DIR / ".secret.key"     # 配置里敏感字段的加密钥匙，权限 600，跟配置分开
ENS_PREFIX = "enc:v1:"
# 通知渠道里这些键算敏感：webhook 地址本身带密钥，别明文躺着
SECRET_KEYS = {"key", "token", "secret", "webhook", "url", "password", "bot_token", "apikey", "api_key"}
_fernet_cache = {}


def _fernet():
    """拿配置文件加密用的 Fernet。第一次启动生成钥匙并存到 /config/.secret.key。"""
    if "f" in _fernet_cache:
        return _fernet_cache["f"]
    from cryptography.fernet import Fernet
    key = b""
    try:
        key = SECRET_FILE.read_bytes().strip()
    except Exception:
        key = b""
    if not key:
        key = Fernet.generate_key()
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            SECRET_FILE.write_bytes(key)
            os.chmod(str(SECRET_FILE), 0o600)
        except Exception:
            pass
    f = Fernet(key)
    _fernet_cache["f"] = f
    return f


def enc_value(v):
    if not isinstance(v, str) or not v or v.startswith(ENS_PREFIX):
        return v
    try:
        return ENS_PREFIX + _fernet().encrypt(v.encode("utf-8")).decode("ascii")
    except Exception:
        return v


def dec_value(v):
    if not isinstance(v, str) or not v.startswith(ENS_PREFIX):
        return v
    try:
        return _fernet().decrypt(v[len(ENS_PREFIX):].encode("ascii")).decode("utf-8")
    except Exception as e:
        log_line("system", f"配置里有一条加密字段解不开（钥匙换了？）：{e}")
        return ""


def _cfg_bundle(passphrase=""):
    """打一个配置备份包：config.json + .secret.key + manifest。

    有口令就整包再套一层 Fernet（PBKDF2 派生），没口令就是普通 zip。
    没有 .secret.key 时配置里的密文字段解不开，所以钥匙必须一起带走。
    """
    import base64
    import io
    import zipfile
    buf = io.BytesIO()
    manifest = {"app": "SyncArk", "version": APP_VERSION,
                "node_name": (cfg.get("node_name") or ""),
                "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "note": "这个包里含通知密钥的加密钥匙 .secret.key，别随手发人。"}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        # 直接用磁盘上那份：里面敏感字段已经是密文
        if CONFIG_FILE.exists():
            z.writestr("config.json", CONFIG_FILE.read_bytes())
        if SECRET_FILE.exists():
            z.writestr(".secret.key", SECRET_FILE.read_bytes())
    raw = buf.getvalue()
    if not passphrase:
        return raw, "zip"
    from cryptography.fernet import Fernet
    salt = os.urandom(16)
    key = base64.urlsafe_b64encode(hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 200000, 32))
    tok = Fernet(key).encrypt(raw)
    blob = json.dumps({"fmt": "syncark-backup-1",
                       "salt": base64.b64encode(salt).decode(),
                       "data": base64.b64encode(tok).decode()}).encode("utf-8")
    return blob, "sarbak"


def _cfg_restore(blob, passphrase=""):
    """还原备份：校验格式 → 备份现有配置 → 写回配置和钥匙 → 重新加载。"""
    import base64
    import io
    import zipfile
    if blob[:2] == b"PK":
        raw = blob
    else:
        try:
            wrap = json.loads(blob.decode("utf-8"))
        except Exception:
            raise RuntimeError("这个文件不是同舟的备份包")
        if wrap.get("fmt") != "syncark-backup-1":
            raise RuntimeError("备份包格式不认识（可能不是同舟导出的）")
        if not passphrase:
            raise RuntimeError("这个包加了口令，要填口令才能还原")
        from cryptography.fernet import Fernet
        try:
            salt = base64.b64decode(wrap.get("salt") or "")
            key = base64.urlsafe_b64encode(hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, 200000, 32))
            raw = Fernet(key).decrypt(base64.b64decode(wrap.get("data") or ""))
        except Exception:
            raise RuntimeError("口令不对，或者包被改坏了")
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
        names = z.namelist()
        conf = z.read("config.json")
        json.loads(conf.decode("utf-8"))       # 先确认是能解析的配置
    except Exception as e:
        raise RuntimeError(f"备份包里没有可用的配置：{e}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if CONFIG_FILE.exists():
        shutil.copy2(CONFIG_FILE, CONFIG_FILE.with_name(f"config.json.bak-{stamp}"))
    CONFIG_FILE.write_bytes(conf)
    try:
        os.chmod(str(CONFIG_FILE), 0o600)
    except Exception:
        pass
    if ".secret.key" in names:
        if SECRET_FILE.exists():
            shutil.copy2(SECRET_FILE, SECRET_FILE.with_name(f".secret.key.bak-{stamp}"))
        SECRET_FILE.write_bytes(z.read(".secret.key"))
        try:
            os.chmod(str(SECRET_FILE), 0o600)
        except Exception:
            pass
        _fernet_cache.clear()
    load_config()
    return {"tasks": len(cfg.get("tasks") or []), "peers": len(cfg.get("peers") or []),
            "backup": f"config.json.bak-{stamp}"}


def _walk_channels(obj, fn):
    """只处理通知渠道的 params——配置里其它地方不存明文密码（WebDAV 密码在 rclone.conf 里是 obscure 过的）。"""
    n = (obj or {}).get("notify") or {}
    for ch in (n.get("channels") or []):
        params = ch.get("params")
        if isinstance(params, dict):
            for k in list(params.keys()):
                if k in SECRET_KEYS and isinstance(params[k], str):
                    params[k] = fn(params[k])
    if isinstance(n.get("webhook"), str) and n["webhook"]:
        n["webhook"] = fn(n["webhook"])


def seal_secrets(obj):
    """写盘前：把敏感字段加密。obj 是内存配置的深拷贝，别动它本身。"""
    _walk_channels(obj, enc_value)


def unseal_secrets(obj):
    """读盘后：把敏感字段解成明文放进内存。"""
    _walk_channels(obj, dec_value)
KEYS_DIR = SSH_DIR / "keys"
KEY_FILE = KEYS_DIR / "id_ed25519"
AUTH_KEYS = SSH_DIR / "authorized_keys"
# Linux 容器里沿用老位置（已配对主机的指纹都在那）；Windows 没好地方就放 SSH_DIR
KNOWN_HOSTS = Path(os.environ.get("KNOWN_HOSTS",
                                  str(SSH_DIR / "known_hosts") if IS_WIN else "/root/.ssh/known_hosts"))
LOG_DIR = CONFIG_DIR / "logs"
HISTORY_DIR = CONFIG_DIR / "history"
HISTORY_KEEP = 200

cfg_lock = threading.RLock()
cfg = {}
running = {}          # task_id -> bool
task_logs = {}        # task_id -> deque[str]
task_status = {}      # task_id -> dict
running_procs = {}    # task_id -> Popen，用于取消本轮
cancel_requested = set()
retry_state = {}      # task_id -> {"tries": n, "at": ts}  失败后的自动重试
_speed_track = {}     # task_id -> (已传字节, 时间)，用来自己算速度
agent_volumes = []    # 主机代理上报的当前卷快照
local_volumes = []    # 容器自己看到的卷（/media 之类的 bind mount 就靠这个，不需要装代理）
local_vol_keys = None # 上一轮的本机卷 key 集合，用来判断"新插进来一块"
agent_seen = {"host": "", "platform": "", "last_seen": 0}
deleted_tids = set()     # 刚被删掉的任务：跑完收尾还会往里写日志/历史，得拦住
start_lock = threading.Lock()
pending_start = set()      # 已受理、还没真正开跑的任务，防止同一个任务被连点两次
_run_queue = []            # 并发满了还点了「立即运行」的任务，排队等空位
_run_queue_lock = threading.Lock()


# ---------------------------------------------------------------- 配置
def default_config():
    return {
        "node_name": socket.gethostname() or "syncark",
        "pair_code": "".join(secrets.choice("0123456789") for _ in range(6)),
        "allow_receive": True,
        "ssh_port": SSH_PORT,
        "web_port": WEB_PORT,
        # Windows 桌面版的接收端：内置 SFTP 服务，默认关，设置里打开才监听。
        # Linux 版有真 sshd，这段配置不参与。
        "serve": {"enabled": False, "port": SERVE_PORT},
        # 1.6.0 总舵要用的两个身份字段：先有字段，语义后面再定。
        # role: node = 一条船，hub = 总舵；node_id 是这台机器的稳定指纹，改名不改号。
        "role": "node",
        "node_id": "",
        # 总舵（1.6.0）：默认不连。url/token 由「加入总舵」写入，mode 只能在本机改。
        "hub": {"url": "", "token": "", "mode": "L0", "group": "",
                "local_override": False, "joined_at": 0},
        # 手机上传（1.5.0）：token 放在链接里，只有上传和列目录两个能力，拿不到控制台
        "mobile": {"token": "", "inbox": "", "dirs": []},
        "peers": [],
        "tasks": [],
        "incoming": [],
        # WebDAV 服务器（1.3.4）：和"网盘"平级的一条独立途径。
        # 密码不落在这里，只存在 rclone.conf 对应节的 pass（已是 obscure 过的）
        "webdav": [],
        "notify": {"enabled": False, "webhook": "", "on": "fail",
                   "channels": [], "offline_enabled": False, "offline_hours": 24,
                   "done_enabled": False, "done_idle_min": 3,
                   "on_start": False, "skip_empty": True, "fail_threshold": 3, "recover": True,
                   "format": "text",
                   "digest": {"enabled": False, "at": "09:00", "last_sent": ""}},
        "auth": {"enabled": False, "user": "admin", "salt": "", "hash": "", "sessions": {}},
        "startup_sync": False,
        "startup_delay": 15,
        # 新版本提示：只提示，不自动升级；关掉就完全不联网查
        "update_check": True,
        "portable_mode": False,
        # 功能模块（1.1.0）：界面只显示打开的那几个，后端也只加载它们的逻辑
        "modules": {"base": True, "peer": True, "removable": False, "cloud": False,
                    "webdav": False, "mobile": False},
        "onboarded": False,
        # 主机代理（1.2.0）：跑在宿主机上，负责发现插拔并报给容器，容器负责搬文件
        "agent": {"enabled": True, "token": secrets.token_hex(16),
                  "host": "", "platform": "", "last_seen": 0},
        "ui_browse": True,
        "progress_enabled": True,
        # alpha155 索引加速：默认关，开了才用「本地索引 + 对端索引」替代全量遍历。
        # 关着的时候行为跟以前完全一样，出问题一键退回。
        "index_enabled": True,
        "index_dir_cache": True,
        "index_cache_min_entries": 50000,
        "index_full_scan_hours": 6,
        "index_peer_refresh_secs": 0,
        "streams": 0,
        "whole_file": True,
        "sock_buf_kb": 4096,
        "rsync_inplace": False,
        "ui_diag": True,
        # 公网/安全（2.17.0）
        "console_local_only": True,
        "pair_rotate": True,
        "bw_profile": "1000m",
        # 中转过站（1.4.0-alpha53）：「对端 ↔ 网盘/WebDAV」两头说不了话，得先落到本机再接一手。
        # dir 留空就用数据目录下的 relay/；keep_failed 默认保留，排查和续传都用得上。
        "relay": {"dir": "", "keep_failed": True},
        "max_parallel": 1,
        "streams": 1,
        "preflight": "warn",
        "retry_enabled": False,
        "retry_times": 3,
        "retry_delay": 60,
    }


def load_config():
    global cfg
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    first_time = not CONFIG_FILE.exists()
    if not first_time:
        try:
            cfg = json.loads(CONFIG_FILE.read_text("utf-8"))
            unseal_secrets(cfg)
        except Exception:
            cfg = default_config()
    else:
        cfg = default_config()
    base = default_config()
    # 1.1.0 之前的老配置没有 modules：说明他早就在用了，不该再弹引导；全新安装照常走引导
    legacy = (not first_time) and "modules" not in cfg
    for k, v in base.items():
        cfg.setdefault(k, v)
    if legacy:
        cfg["onboarded"] = True
        cfg["modules"] = {"base": True, "peer": bool(cfg.get("peers") or cfg.get("tasks")),
                          "removable": False, "cloud": False, "webdav": False, "mobile": False}
    # 字典型配置（notify / auth / modules）逐键补齐，老配置升级后也能拿到新开关的默认值
    for k in ("notify", "auth", "modules", "hub"):
        if isinstance(cfg.get(k), dict):
            for kk, vv in base[k].items():
                cfg[k].setdefault(kk, vv)
        else:
            cfg[k] = base[k]
    cfg["modules"]["base"] = True          # 基础目录同步永久开着
    # 通知渠道的老坑：早先新建渠道时前端把 id 传成空字符串，后端 setdefault 不认空值，
    # 结果 id 一直是空的——列表里看得见、点编辑打不开、点测试发不出去。
    # 加载时就补上，只补缺失的，不动已有 id。
    _chans = (cfg.get("notify") or {}).get("channels") or []
    _need = [c for c in _chans if isinstance(c, dict) and not c.get("id")]
    if _need:
        for _c in _need:
            _c["id"] = new_id("ch")
        try:
            save_config()
        except Exception:
            pass
    # 总舵口子：node_id 只生成一次，之后跟着配置走（导出/恢复配置也带着，换机器才换号）
    if not cfg.get("node_id"):
        cfg["node_id"] = secrets.token_hex(8)
    if cfg.get("role") not in ("node", "hub"):
        cfg["role"] = "node"
    mb = cfg.setdefault("mobile", {})
    if not isinstance(mb, dict):
        mb = cfg["mobile"] = {}
    if not mb.get("token"):
        mb["token"] = secrets.token_urlsafe(12)
    if not mb.get("inbox"):
        mb["inbox"] = str(DATA_DIR / "inbox")
    if not isinstance(mb.get("dirs"), list):
        mb["dirs"] = []
    if "auto" not in mb:
        mb["auto"] = False
    if not isinstance(mb.get("keep_days"), int):
        mb["keep_days"] = 0
    # desired 是「期望它跑还是不跑」，先跟实际状态对齐。以后总舵下发就是改这个字段，
    # 本地 reconcile 再拿它跟真实状态比，不需要另开一套数据结构。
    for t in cfg.get("tasks", []):
        if t.get("desired") not in ("running", "paused"):
            t["desired"] = "paused" if t.get("paused") else "running"
    # 老任务没有 src_kind / trigger：按有没有对端推断，然后写回配置，前端就不用到处兜底
    for t in cfg.get("tasks", []):
        if not t.get("src_kind"):
            t["src_kind"] = "ssh" if t.get("peer_id") else "local"
        if t.get("trigger") not in TRIGGERS:
            t["trigger"] = "interval"
    save_config()


UPDATE_INFO = {"latest": "", "newer": False, "at": 0, "error": "", "url": ""}
UPDATE_REPO = "yangdejun029/SyncArk"
UPDATE_PAGE = "https://github.com/yangdejun029/SyncArk/releases"


def _ver_tuple(v):
    """把 1.4.0-alpha76 拆成能比大小的元组。alpha < beta < rc < 正式版。"""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)(?:-(alpha|beta|rc)?\.?(\d+))?", str(v or ""))
    if not m:
        return (0, 0, 0, 3, 0)
    stage = {"alpha": 0, "beta": 1, "rc": 2}.get(m.group(4) or "", 3)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), stage, int(m.group(5) or 0))


def check_update(force=False):
    """问一下仓库最新的 tag 是什么。6 小时最多查一次，失败不打扰用户。"""
    if not force and (time.time() - float(UPDATE_INFO.get("at") or 0) < 6 * 3600):
        return UPDATE_INFO
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{UPDATE_REPO}/tags?per_page=40",
            headers={"User-Agent": "SyncArk/" + APP_VERSION, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=8) as r:
            tags = json.loads(r.read().decode("utf-8") or "[]")
        names = [x.get("name", "") for x in tags if isinstance(x, dict)]
        best = max(names, key=_ver_tuple) if names else ""
        newer = bool(best) and _ver_tuple(best) > _ver_tuple(APP_VERSION)
        UPDATE_INFO.update({"latest": best.lstrip("v"), "newer": newer, "at": time.time(),
                            "error": "", "url": UPDATE_PAGE})
    except Exception as e:
        UPDATE_INFO.update({"at": time.time(), "error": str(e)[:120]})
    return UPDATE_INFO


def update_loop():
    time.sleep(20)          # 别和开机体检抢启动那几秒
    while True:
        try:
            if cfg.get("update_check", True):
                info = check_update()
                if info.get("newer"):
                    log_line("system", f"发现新版本 {info.get('latest')}（当前 {APP_VERSION}），"
                                       f"设置里可以关掉这个检查")
        except Exception:
            pass
        time.sleep(6 * 3600)


def module_on(key):
    """某个功能模块是不是开着。未知模块一律当关，避免拼错字把功能打开了。"""
    if key not in MODULES:
        return False
    if MODULES[key].get("always"):
        return True
    return bool((cfg.get("modules") or {}).get(key))


def agent_online():
    return bool(agent_seen.get("last_seen")) and (time.time() - agent_seen["last_seen"] < 45)


def _volume_count():
    """模块关着报 -1（前端显示"—"）；代理在跑就用它的数，否则本地扫一遍。"""
    if not module_on("removable"):
        return -1
    if agent_online():
        return len(agent_volumes)
    if _list_volumes is None:
        return -1
    return len(local_volumes)


def module_stats():
    """每个模块当前的"配置了多少东西"，界面上显示未配置 / 已配置 N 条用。"""
    peers = cfg.get("peers") or []
    tasks = cfg.get("tasks") or []
    kinds = {}
    for t in tasks:
        k = t.get("src_kind") or ("ssh" if t.get("peer_id") else "local")
        kinds[k] = kinds.get(k, 0) + 1
    return {
        "base": {"tasks": kinds.get("local", 0)},
        "peer": {"peers": len(peers), "online": sum(1 for p in peers if p.get("online")),
                 "tasks": kinds.get("ssh", 0)},
        "removable": {"tasks": kinds.get("removable", 0), "volumes": _volume_count()},
        "cloud": {"tasks": kinds.get("cloud", 0), "remotes": _cloud_remotes()},
        "webdav": {"tasks": kinds.get("webdav", 0), "servers": len(dav_entries())},
        "mobile": {"tasks": kinds.get("phone", 0)},
    }


_PROVIDERS_CACHE = None
_CLOUD_TEST = {}   # 名字 -> {ok, ms, count, error, at}，落盘在 CONFIG_DIR/cloud_probe.json


def _probe_file():
    return CONFIG_DIR / "cloud_probe.json"


def _load_probe():
    try:
        _CLOUD_TEST.update(json.loads(_probe_file().read_text("utf-8")))
    except Exception:
        pass


def _save_probe():
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _probe_file().write_text(json.dumps(_CLOUD_TEST, ensure_ascii=False), "utf-8")
    except Exception:
        pass


def _cloud_status():
    if cloud_mod is None:
        return {"installed": False, "error": "网盘模块没加载", "remotes": [], "config": "", "version": ""}
    try:
        st = cloud_mod.status()
        # 归到 WebDAV 那一条途径的远端，网盘这边就不算了，免得一个东西数两遍
        claimed = {e.get("remote") for e in dav_entries()}
        st["remotes"] = [r for r in (st.get("remotes") or []) if r not in claimed]
        return st
    except Exception as e:
        return {"installed": False, "error": str(e), "remotes": [], "config": "", "version": ""}


def _cloud_remotes():
    if not module_on("cloud"):
        return -1
    st = _cloud_status()
    claimed = {e.get("remote") for e in dav_entries()}
    return len([r for r in (st.get("remotes") or []) if r not in claimed])


def _remote_spec_of(task, which):
    """取任务里某一端（src/dst）的远端说明：网盘用 cloud_remote:path，WebDAV 用 dav_<id>:path。"""
    if which == "dst":
        kind = (task.get("dst_kind") or "").strip()
        if kind == "webdav":
            ent = dav_find(task.get("dst_dav_id"))
            if not ent:
                raise RuntimeError("目标 WebDAV 已经不在列表里了，重新选一台")
            return cloud_mod.join_remote((ent.get("remote") or "") + ":", (task.get("dst_dav_path") or "").lstrip("/"))
        remote = (task.get("dst_cloud_remote") or "").strip()
        if not remote:
            raise RuntimeError("这个任务还没选目标网盘")
        return cloud_mod.join_remote(remote, (task.get("dst_cloud_path") or "").lstrip("/"))
    kind = (task.get("src_kind") or "").strip()
    if kind == "webdav":
        ent = dav_find(task.get("dav_id"))
        if not ent:
            raise RuntimeError("这台 WebDAV 已经不在列表里了，重新选一台")
        return cloud_mod.join_remote((ent.get("remote") or "") + ":", (task.get("dav_path") or "").lstrip("/"))
    remote = (task.get("cloud_remote") or "").strip()
    if not remote:
        raise RuntimeError("这个任务还没选网盘（远端）")
    return cloud_mod.join_remote(remote, (task.get("cloud_path") or "").lstrip("/"))


def _endpoint_label(task, side, peer=None):
    """把任务某一端说成一句人话：本机:/data/x、4125-FNOS:/photo、dav:path。

    side 只取 local / remote。约定 src 永远是源、dst 永远是目标：
    推送时本机是 src、远端是 dst；拉取时本机是 dst、远端是 src。
    """
    d = (task.get("direction") or "push").strip() or "push"
    local_which = "dst" if d == "pull" else "src"
    if side == "local":
        path = task.get(local_which) or ""
        kind = (task.get(local_which + "_kind") or "").strip()
        return f"U盘:{path}" if kind == "removable" else f"本机:{path}"

    which = "src" if d == "pull" else "dst"
    path = task.get(which) or ""
    kind = (task.get(which + "_kind") or "").strip()
    if kind in ("cloud", "webdav"):
        try:
            return _remote_spec_of(task, which)
        except Exception:
            # 那个 WebDAV / 网盘已经被删了，别把裸路径甩给用户
            if kind == "webdav":
                ent = dav_find(task.get("dst_dav_id" if which == "dst" else "dav_id")) or {}
                return (ent.get("name") or "WebDAV") + ":" + path
            return (task.get("dst_cloud_remote" if which == "dst" else "cloud_remote") or "网盘:") + path
    if kind == "removable":
        return f"U盘:{path}"
    if kind in ("peer", "ssh") or (not kind and task.get("peer_id")):
        return f"{(peer or {}).get('name') or '对端'}:{path}"
    if not kind and (task.get("cloud_remote") or task.get("dst_cloud_remote")):
        return (task.get("cloud_remote") or task.get("dst_cloud_remote") or "") + path
    return f"本机:{path}"


def path_desc(task, peer=None):
    """一句话描述数据流向，本机永远在左边。

    推送：本机 → 远端；拉取：本机 ← 远端；双向才用 ↔。
    """
    d = (task.get("direction") or "push").strip() or "push"
    if d == "both":
        # WebDAV / 网盘双向：远端就是 dav_path，别去读 dst（那儿放的是本机目录）
        _sk = (task.get("src_kind") or "").strip()
        if _sk in ("webdav", "cloud") and not (task.get("dst_kind") or "").strip():
            if _sk == "webdav":
                ent = dav_find(task.get("dav_id")) or {}
                name = ent.get("name") or "WebDAV"
                remote = f"{name}:{task.get('dav_path') or ''}"
            else:
                remote = f"{task.get('cloud_remote') or '网盘:'}{task.get('cloud_path') or ''}"
            return f"本机:{task.get('src') or ''} ↔ {remote}"
        return f"{_endpoint_label(task, 'local', peer)} ↔ {_endpoint_label(task, 'remote', peer)}"
    if d == "pull":
        return f"{_endpoint_label(task, 'local', peer)} ← {_endpoint_label(task, 'remote', peer)}"
    return f"{_endpoint_label(task, 'local', peer)} → {_endpoint_label(task, 'remote', peer)}"


def _clean_extra_targets(v):
    """一对多的额外目标：最多 3 个，每个都要有对端和路径，缺一个就丢掉。"""
    out = []
    for x in (v or [])[:3]:
        if not isinstance(x, dict):
            continue
        pid = str(x.get("peer_id") or "").strip()
        dst = str(x.get("dst") or "").strip().rstrip("/")
        if pid and dst:
            out.append({"peer_id": pid, "dst": dst})
    return out


def build_cloud_to_cloud_cmds(task, dst_kind):
    """网盘 / WebDAV → 网盘 / WebDAV：两头都在 rclone 手里，直接对拷，不落到本机。"""
    if cloud_mod is None:
        raise RuntimeError("这个镜像里没有网盘模块")
    if not cloud_mod.bin_path():
        raise RuntimeError("容器里没装 rclone，网盘同步用不了")
    src_spec = _remote_spec_of(task, "src")
    dst_spec = _remote_spec_of(task, "dst")
    excludes = split_excludes(task.get("excludes"))
    if task.get("skip_sysjunk", DEFAULT_SKIP_SYSJUNK):
        excludes += SYSJUNK_PATTERNS
    if task.get("skip_temp", DEFAULT_SKIP_TEMP):
        excludes += TEMP_PATTERNS
    mode = "sync" if task.get("delete") else "copy"
    args = cloud_mod.build_transfer(src_spec, dst_spec, mode=mode,
                                    excludes=excludes, bwlimit=_bw_value(task.get("bwlimit")))
    return [(f"{src_spec} → {dst_spec}", args)]


def build_local_remote_cmds(task, dst_kind):
    """本机目录（含 U 盘这类可移动介质）→ 网盘 / WebDAV。

    1.4.0-alpha40：目标不再只有"本机"和"对端"，同一份源也能直接丢到网盘或 WebDAV。
    做法是把目标那边的 remote/path 摊到 cloud_* 字段上，复用 rclone 那条现成的路。
    """
    fake = dict(task)
    if dst_kind == "webdav":
        ent = dav_find(task.get("dst_dav_id"))
        if not ent:
            raise RuntimeError("目标 WebDAV 已经不在列表里了，重新选一台")
        fake["cloud_remote"] = (ent.get("remote") or "") + ":"
        fake["cloud_path"] = task.get("dst_dav_path") or ""
    else:
        fake["cloud_remote"] = (task.get("dst_cloud_remote") or "").strip()
        fake["cloud_path"] = (task.get("dst_cloud_path") or "").strip()
        if not fake["cloud_remote"]:
            raise RuntimeError("这个任务还没选目标网盘")
    fake["src_kind"] = "cloud"          # 借 push 分支：本机 → 远端
    return build_cloud_cmds(fake, "push")


# ---------- 经本机中转（1.4.0-alpha53）----------
# 「对端 ↔ 网盘 / WebDAV」这两条组合里，SSH 和 rclone 谁也直接连不上谁：
# 对端只会说 SFTP，网盘只会说 rclone。所以落到本机硬盘上接一手——
# 前半程用内置 SFTP 引擎，后半程用 rclone，两段都是现成的，不新增协议。
def relay_root():
    r = cfg.get("relay") or {}
    d = str(r.get("dir") or "").strip()
    return Path(d) if d else (DATA_DIR / "relay")


def relay_keep_failed():
    return bool((cfg.get("relay") or {}).get("keep_failed", True))


def split_excludes(raw):
    """排除规则拆分：空格、英文逗号、中文逗号、换行都当分隔符。

    以前只按空白拆，用户从别处粘一份逗号分隔的清单会整条当一个模式，
    看着保存成功了其实一条都没生效。
    """
    txt = str(raw or "")
    for ch in (",", "，", "、", "\n", "\r", "\t"):
        txt = txt.replace(ch, " ")
    return [x for x in txt.split(" ") if x]


def _relay_excludes(task):
    pats = split_excludes(task.get("excludes"))
    if task.get("skip_sysjunk", DEFAULT_SKIP_SYSJUNK):
        pats += SYSJUNK_PATTERNS
    if task.get("skip_temp", DEFAULT_SKIP_TEMP):
        pats += TEMP_PATTERNS
    return pats


def build_relay_steps(task, peer):
    """拼一张两步的接力表：远端 → 本机中转目录 → 另一端。

    返回 [{"label", "kind", "args"/"task", "peer"}]，kind 为 cloud（rclone）或 sftp（内置引擎）。
    """
    if cloud_mod is None or not cloud_mod.bin_path():
        raise RuntimeError("这个镜像里没装 rclone，网盘 / WebDAV 这一路用不了")
    if peer is None:
        raise RuntimeError("这个任务没指定对端设备")
    src_kind = (task.get("src_kind") or "").strip()
    dst_kind = (task.get("dst_kind") or "").strip()
    ex = _relay_excludes(task)
    mode = "sync" if task.get("delete") else "copy"
    bw = _bw_value(task.get("bwlimit"))

    work = relay_root() / (str(task.get("id") or "task") + "-" + time.strftime("%Y%m%d-%H%M%S"))

    def sftp_task(src, dst, direction):
        sub = dict(task)
        sub.update({"src": src, "dst": dst, "direction": direction})
        sub["_key_file"] = str(KEY_FILE)
        sub["_bw"] = cfg.get("bw_profile") or "1000m"
        return sub

    if src_kind in ("cloud", "webdav") and dst_kind == "peer":
        spec = _remote_spec_of(task, "src")
        rdst = (task.get("dst") or task.get("src") or "").rstrip("/")
        if not rdst:
            raise RuntimeError("要填对端上的目标目录")
        steps = [
            {"label": f"{spec} → 本机中转 {work}",
             "kind": "cloud", "args": cloud_mod.build_transfer(spec, str(work), mode=mode,
                                                               excludes=ex, bwlimit=bw)},
            {"label": f"本机中转 → {peer.get('name')}:{rdst}",
             "kind": "sftp", "task": sftp_task(str(work), rdst, "push"), "peer": peer},
        ]
    elif src_kind == "ssh" and dst_kind in ("cloud", "webdav"):
        rsrc = (task.get("src") or "").rstrip("/")
        if not rsrc:
            raise RuntimeError("要填对端上的源目录")
        # 对端没这个目录时内置引擎会安静地"搬 0 个文件"并报成功，这里先挡一下
        if not remote_isdir(peer, rsrc):
            raise RuntimeError(f"对端没有这个目录：{peer.get('name')}:{rsrc}")
        spec = _remote_spec_of(task, "dst")
        steps = [
            {"label": f"{peer.get('name')}:{rsrc} → 本机中转 {work}",
             "kind": "sftp", "task": sftp_task(rsrc, str(work), "pull"), "peer": peer},
            {"label": f"本机中转 → {spec}",
             "kind": "cloud", "args": cloud_mod.build_transfer(str(work), spec, mode=mode,
                                                               excludes=ex, bwlimit=bw)},
        ]
    else:
        raise RuntimeError("这条组合不需要中转")
    # 目录放在校验之后建：参数不对时别留下空目录
    try:
        work.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        raise RuntimeError(f"中转目录建不出来：{work}（{e}）")
    return steps, work


def relay_cleanup(task_id, work, ok):
    """跑完清中转：成功一律清；失败看设置，默认留着好排查、也好续传。"""
    if not work:
        return
    if ok or not relay_keep_failed():
        if shutil.rmtree(str(work), ignore_errors=True):
            pass
        log_line(task_id, f"中转文件已清掉：{work}")
    else:
        log_line(task_id, f"失败后中转文件先留着：{work}（设置里可以改成失败也清）")


def build_cloud_cmds(task, direction):
    """拼网盘任务的 rclone 命令。返回值形状和 build_commands 一致：[(说明, argv)]。"""
    if cloud_mod is None:
        raise RuntimeError("这个镜像里没有网盘模块")
    if not cloud_mod.bin_path():
        raise RuntimeError("容器里没装 rclone，网盘同步用不了")
    remote = (task.get("cloud_remote") or "").strip()
    if not remote:
        raise RuntimeError("这个任务还没选网盘（远端）")
    cpath = (task.get("cloud_path") or "").strip().lstrip("/")
    spec = cloud_mod.join_remote(remote, cpath)
    excludes = split_excludes(task.get("excludes"))
    # 网盘一侧同样要把 NAS 系统目录和下载中的半截文件挡掉
    if task.get("skip_sysjunk", DEFAULT_SKIP_SYSJUNK):
        excludes += SYSJUNK_PATTERNS
    if task.get("skip_temp", DEFAULT_SKIP_TEMP):
        excludes += TEMP_PATTERNS
    mode = "sync" if task.get("delete") else "copy"
    bw = _bw_value(task.get("bwlimit"))
    if direction == "both":
        # 网盘也支持双向：和 WebDAV 一样两趟走（先拉后推），全程只增不删。
        # 双向时本机这一侧记在 src 里，拉取那趟要把它当目标用。
        policy = (task.get("both_policy") or "newer")
        t2 = dict(task)
        t2["delete"] = False
        # 本机这一侧：目标是块盘时它就是盘上的路径，否则记在 src 里。
        # 拉取那趟拿 dst 当落点，推送那趟拿 src 当来源，两边都得指到同一处。
        _local_side = (task.get("dst") if (task.get("dst_kind") or "") == "removable"
                       else (task.get("src") or ""))
        t2["dst"] = _local_side
        t2["src"] = _local_side
        if policy == "local":
            return build_cloud_cmds(t2, "push")
        if policy == "remote":
            return build_cloud_cmds(t2, "pull")
        t2["_dav_update"] = True       # 谁新听谁的，别来回翻烧饼
        return build_cloud_cmds(t2, "pull") + build_cloud_cmds(t2, "push")
    if direction == "pull":
        dst = (task.get("dst") or "").rstrip("/")
        if not dst:
            raise RuntimeError("拉取要填本机目标目录")
        if not Path(dst).exists():
            os.makedirs(dst, exist_ok=True)
        args = cloud_mod.build_transfer(spec, dst, mode=mode, excludes=excludes, bwlimit=bw,
                                        update=bool(task.get("_dav_update")))
        return [(f"{spec} → 本机 {dst}", args)]
    src = (task.get("src") or "").rstrip("/")
    if not src or not Path(src).is_dir():
        raise RuntimeError(f"本机目录不存在：{src}")
    args = cloud_mod.build_transfer(src, spec, mode=mode, excludes=excludes, bwlimit=bw,
                                    update=bool(task.get("_dav_update")))
    return [(f"本机 {src} → {spec}", args)]


# ---------- WebDAV 途径（1.3.4）----------
# 和「网盘」平级的一条独立途径：用户眼里就是"一台别人给了地址和账号的存储"，
# 不需要知道底下是 rclone。每台在 rclone.conf 里对应一个 dav_<id> 的节，
# 密码只存在那儿（已被 rclone obscure 过），config.json 里不留明文。
DAV_PREFIX = "dav_"


def dav_entries():
    return cfg.setdefault("webdav", [])


def dav_find(did):
    did = (did or "").strip()
    for e in dav_entries():
        if e.get("id") == did:
            return e
    return None


def dav_apply(ent, pass_plain=""):
    """把一台 WebDAV 写进 rclone.conf。pass_plain 为空表示沿用原来的密码。"""
    if cloud_mod is None:
        raise RuntimeError("这个镜像里没有 rclone，WebDAV 用不了")
    name = ent.get("remote") or (DAV_PREFIX + (ent.get("id") or ""))
    ent["remote"] = name
    opts = {"url": (ent.get("url") or "").strip(), "vendor": "other",
            "user": (ent.get("user") or "").strip(),
            "skip_verify": bool(ent.get("skip_verify"))}
    if pass_plain:
        opts["pass"] = pass_plain
        ent["has_pass"] = True
    if name in cloud_mod.list_remotes():
        cloud_mod.update_remote(name, opts)
    else:
        if not pass_plain:
            raise RuntimeError("第一次添加要填密码")
        cloud_mod.create_remote(name, "webdav", opts)
    return name


def dav_drop_remote(ent):
    if cloud_mod is None or not ent.get("remote"):
        return
    try:
        cloud_mod.delete_remote(ent["remote"])
    except Exception:
        pass


def dav_migrate():
    """早先按「网盘」加的 webdav 远端，启动时认领成独立的 WebDAV 途径。

    不改名、不重配，只是从此它也出现在 WebDAV 列表里 —— 老配置照旧能用。
    """
    if cloud_mod is None:
        return
    try:
        detail = cloud_mod.remotes_detail()
    except Exception:
        return
    known = {e.get("remote") for e in dav_entries()}
    added = 0
    for it in detail:
        if (it.get("type") or "").lower() != "webdav":
            continue
        nm = it.get("name") or ""
        if not nm or nm in known:
            continue
        o = it.get("options") or {}
        dav_entries().append({
            "id": new_id("d"), "name": nm, "remote": nm,
            "url": o.get("url", "") or "", "user": o.get("user", "") or "",
            "skip_verify": str(o.get("skip_verify", "")).lower() in ("true", "1"),
            "has_pass": bool(o.get("pass")),
            "migrated": True,
        })
        added += 1
    if added:
        save_config()
        log_line("system", f"[WebDAV] 从网盘列表里认领了 {added} 个 WebDAV，已独立成途径")


def dav_public():
    out = []
    for e in dav_entries():
        t = _CLOUD_TEST.get(e.get("remote") or "") or {}
        out.append({"id": e.get("id"), "name": e.get("name"), "remote": e.get("remote"),
                    "url": e.get("url"), "user": e.get("user"),
                    "skip_verify": bool(e.get("skip_verify")),
                    "has_pass": bool(e.get("has_pass")),
                    "migrated": bool(e.get("migrated")),
                    "test": (dict(t) if t else None)})
    return out


def build_dav_cmds(task, direction):
    """WebDAV 任务复用 rclone 引擎，只是"哪台"换成 dav_id。

    1.4.0-alpha76：支持双向。两个方向各跑一趟（先拉后推），全程 copy 不删；
    「一律以本机为准 / 一律以远端为准」就只跑对应那一趟。
    """
    ent = dav_find(task.get("dav_id"))
    if not ent:
        raise RuntimeError("这台 WebDAV 已经不在列表里了，重新选一台")
    fake = dict(task)
    fake["src_kind"] = "cloud"
    fake["cloud_remote"] = (ent.get("remote") or "") + ":"
    fake["cloud_path"] = task.get("dav_path") or ""
    if direction == "both":
        policy = (task.get("both_policy") or "newer")
        fake["delete"] = False
        # 双向时本机这一侧：目标是块盘时它就是盘上的路径，否则记在 src 里
        _ls = (task.get("dst") if (task.get("dst_kind") or "") == "removable"
               else (task.get("src") or ""))
        fake["dst"] = _ls
        fake["src"] = _ls
        if policy == "local":
            return build_cloud_cmds(fake, "push")
        if policy == "remote":
            return build_cloud_cmds(fake, "pull")
        # 先拉回来再推上去：本地没有的补下来，本地新的传上去，两边都不删
        fake["_dav_update"] = True      # 谁新听谁的：目标更新就不覆盖，别来回翻烧饼
        return build_cloud_cmds(fake, "pull") + build_cloud_cmds(fake, "push")
    return build_cloud_cmds(fake, direction)


def save_config():
    with cfg_lock:
        import copy as _copy
        snap = _copy.deepcopy(cfg)
        try:
            seal_secrets(snap)      # 落盘这一份加密，内存里保持明文好直接用
        except Exception as e:
            log_line("system", f"配置加密没做成，这次按原样写：{e}")
        tmp = CONFIG_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), "utf-8")
        try:
            os.chmod(str(tmp), 0o600)
        except Exception:
            pass
        tmp.replace(CONFIG_FILE)


SELFTEST = {"time": 0, "checked": 0, "issues": []}


def new_id(prefix):
    return prefix + secrets.token_hex(4)


# 复制 / 导出时要去掉的运行态字段：这些东西属于「这台机器跑到哪一步了」，
# 换了机器或者新建一条任务都该从零开始，不能跟着配置走。
TASK_RUNTIME_KEYS = ("id", "last_run", "last_result", "last_files", "last_size", "last_error",
                     "last_code", "last_kind", "running_since", "paused", "fail_streak", "next_run",
                     "last_items", "retry_count", "retry_at")


def _task_clean_copy(task):
    """任务配置的可搬运副本：去掉运行态，只留「该怎么同步」。"""
    n = json.loads(json.dumps(task))
    for k in TASK_RUNTIME_KEYS:
        n.pop(k, None)
    n["last_run"] = 0
    n["last_result"] = ""
    n["last_files"] = 0
    n["last_size"] = "0"
    return n


# ---------------------------------------------------------------- 公网防护
ALLOW_PUBLIC_CONSOLE = os.environ.get("ALLOW_PUBLIC_CONSOLE") == "1"

# 这几条是机器对机器要用的（配对、版本探测、公钥刷新），即使控制台限制成内网也要能通
PUBLIC_OK_PATHS = {"/api/info", "/api/login_info", "/api/pair_request", "/api/keys/apply",
                   "/api/agent/ping", "/api/agent/report"}

_LOCAL_NETS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "169.254.0.0/16",       # 链路本地
    "100.64.0.0/10",        # Tailscale / 运营商 CGNAT，组网工具都在这段
    "::1/128", "fc00::/7", "fe80::/10",
)]


def is_local_source(ip):
    """来源地址是不是内网 / VPN 隧道（不是公网地址）。"""
    ip = (ip or "").strip()
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in _LOCAL_NETS if net.version == addr.version)


_throttle = {}          # ip -> {"fails":[ts], "until":ts}
_throttle_lock = threading.Lock()
THROTTLE_MAX_FAILS = 5
THROTTLE_WINDOW = 600
THROTTLE_LOCK_SEC = 600


def throttle_blocked(ip):
    with _throttle_lock:
        return float((_throttle.get(ip) or {}).get("until") or 0) > time.time()


def throttle_fail(ip, what="配对"):
    """10 分钟内错 5 次，锁 10 分钟。公网上放任爆破 6 位配对码是几小时的事。"""
    now = time.time()
    with _throttle_lock:
        st = _throttle.setdefault(ip, {"fails": [], "until": 0})
        st["fails"] = [t for t in st["fails"] if now - t < THROTTLE_WINDOW] + [now]
        if len(st["fails"]) >= THROTTLE_MAX_FAILS:
            st["until"] = now + THROTTLE_LOCK_SEC
            st["fails"] = []
            locked = True
        else:
            locked = False
    if locked:
        log_line("system", f"{what}失败次数过多（来源 {ip}），锁定 10 分钟")


def throttle_ok(ip):
    with _throttle_lock:
        _throttle.pop(ip, None)


def new_pair_code():
    return "".join(secrets.choice("0123456789") for _ in range(6))


# ---------------------------------------------------------------- 工具
def _usable_ip(ip):
    """127/169.254/0.0.0.0 这类地址手机连不上，不算。"""
    if not ip:
        return False
    return not (ip.startswith("127.") or ip.startswith("169.254.") or ip == "0.0.0.0")


def system_info():
    """本机资源快照：给概览顶部那条状态带用。只用标准库，容器里也能跑。"""
    out = {"ok": True, "host": socket.gethostname(), "version": APP_VERSION,
           "build": BUILD_TIME, "uptime": int(time.time() - BOOT_TS),
           "tz": time.tzname[0] if time.tzname else "",
           "tz_offset": int(-time.timezone if not time.daylight else -time.altzone),
           "epoch": int(time.time())}
    # 负载
    try:
        out["load"] = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        out["load"] = None
    # 内存
    try:
        mem_total = mem_avail = 0
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    mem_avail = int(line.split()[1]) * 1024
        out["mem_total"] = mem_total
        out["mem_used"] = max(0, mem_total - mem_avail)
    except Exception:
        out["mem_total"] = out["mem_used"] = 0
    # 数据盘
    try:
        base = str(DATA_DIR) if os.path.isdir(str(DATA_DIR)) else "/"
        u = shutil.disk_usage(base)
        out["disk_path"] = base
        out["disk_total"], out["disk_used"], out["disk_free"] = u.total, u.used, u.free
    except Exception:
        out["disk_total"] = out["disk_used"] = out["disk_free"] = 0
    out["cpu_count"] = os.cpu_count() or 0
    return out


def local_ip():
    try:
        out = subprocess.run(["ip", "route", "get", "1.1.1.1"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"src\s+(\S+)", out)
        if m and _usable_ip(m.group(1)):
            return m.group(1)
    except Exception:
        pass
    # Windows 没有 ip 命令；UDP connect 只是问内核走哪块网卡，不会真的发包
    for probe in ("1.1.1.1", "223.5.5.5"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.6)
            s.connect((probe, 80))
            ip = s.getsockname()[0]
            s.close()
            if _usable_ip(ip):
                return ip
        except Exception:
            pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if _usable_ip(ip):
            return ip
    except Exception:
        pass
    return "127.0.0.1"


FIREWALL_RULE = "SyncArk-Mobile-Upload"
_FW_CACHE = {"at": 0.0, "ok": None}


def firewall_rule_exists(refresh=False):
    """Windows 上 18089 默认被防火墙挡着，手机才连不上。有规则就算放行。"""
    if not IS_WIN:
        return True
    now = time.time()
    if not refresh and _FW_CACHE["ok"] is not None and now - _FW_CACHE["at"] < 60:
        return _FW_CACHE["ok"]
    ok = False
    try:
        # 中文 Windows 下 netsh 输出是 GBK，用 text=True 解码会抛异常，
        # 这里只按字节找规则名，跟控制台语言无关。
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule",
                            f"name={FIREWALL_RULE}"],
                           capture_output=True, timeout=15,
                           creationflags=(0x08000000 if IS_WIN else 0))
        blob = (r.stdout or b"") + (r.stderr or b"")
        ok = FIREWALL_RULE.encode() in blob and r.returncode == 0
    except Exception:
        ok = False
    _FW_CACHE["at"] = now
    _FW_CACHE["ok"] = ok
    return ok


def firewall_open():
    """加一条入站放行规则。普通权限加不上，就提权弹一次 UAC 让用户点是。"""
    if not IS_WIN:
        return True, "不是 Windows，不需要放行"
    if firewall_rule_exists(refresh=True):
        return True, "已经放行过了"
    parts = ["advfirewall", "firewall", "add", "rule", f"name={FIREWALL_RULE}",
             "dir=in", "action=allow", "protocol=TCP",
             f"localport={WEB_PORT}", "profile=any"]
    try:
        subprocess.run(["netsh"] + parts, capture_output=True, timeout=20,
                       creationflags=0x08000000)
    except Exception:
        pass
    if firewall_rule_exists(refresh=True):
        return True, "已放行"
    arg = ",".join("'" + x.replace("'", "''") + "'" for x in parts)
    ps = f"Start-Process -FilePath netsh -ArgumentList {arg} -Verb RunAs -Wait -WindowStyle Hidden"
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=180,
                       creationflags=0x08000000)
    except Exception as e:
        return False, f"提权没成功：{e}"
    if firewall_rule_exists(refresh=True):
        return True, "已放行（刚才那个弹窗点是就对了）"
    return False, "没放行成功。可以手动执行：netsh advfirewall firewall add rule name=SyncArk-Mobile-Upload dir=in action=allow protocol=TCP localport=" + str(WEB_PORT)


FIREWALL_RULE_RECV = "SyncArk-Receive"
_FW_CACHE_RECV = {}   # 规则名 -> (查询时间, 在不在)


def firewall_recv_name(port=None):
    """一条规则只放行一个端口。

    之前全机共用一条 SyncArk-Receive：同机跑两个实例（正式安装版 + 绿色版）、
    或者端口换过（改过 SERVE_PORT / 被占用自动换）时，后来的那个会把规则改成
    自己的端口，前一个实例明明在监听、界面也显示"已开启"，外面就是连不进来。
    改成带端口号的名字，各放各自的。
    """
    if port is None:
        port = serve_cfg()["port"]
    return f"{FIREWALL_RULE_RECV}-{int(port)}"


def firewall_rule_show(name):
    """读一条防火墙规则的 netsh 原始输出（字符串，兼容中英文）。"""
    try:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule",
                            f"name={name}"],
                           capture_output=True, timeout=15,
                           creationflags=0x08000000)
        return ((r.stdout or b"") + (r.stderr or b"")).decode("utf-8", "ignore"), r.returncode
    except Exception:
        return "", -1


def firewall_recv_exists(refresh=False, name=None):
    """接收端（内置 SFTP）那一条入站规则在不在。"""
    if not IS_WIN:
        return True
    name = name or firewall_recv_name()
    now = time.time()
    hit = _FW_CACHE_RECV.get(name)
    if not refresh and hit and now - hit[0] < 60:
        return hit[1]
    blob, rc = firewall_rule_show(name)
    ok = bool(blob) and name in blob and rc == 0
    _FW_CACHE_RECV[name] = (now, ok)
    return ok


def firewall_recv_ports(name=None):
    """这条规则实际放行了哪些端口（读 netsh 输出，兼容中英文）。"""
    blob, _rc = firewall_rule_show(name or firewall_recv_name())
    found = []
    for line in blob.splitlines():
        if "LocalPort" in line or "本地端口" in line:
            tail = line.split(":", 1)[-1].split("：", 1)[-1].strip()
            for part in re.split(r"[,\s]+", tail):
                if part.isdigit():
                    found.append(int(part))
    return found


def firewall_recv_open():
    """放行接收端口。普通权限加不上就提权弹一次 UAC；失败不拦功能，只提示。"""
    if not IS_WIN:
        return True, "不是 Windows，不需要放行"
    port = serve_cfg()["port"]
    name = firewall_recv_name(port)
    if firewall_recv_exists(refresh=True, name=name):
        # 规则在，但端口可能还是上一次的（改过 SERVE_PORT / 端口被占用换过），
        # 端口对不上时用户看着"已放行"，实际上外面连不进来。
        cur = firewall_recv_ports(name)
        if not cur or port in cur:
            return True, "已经放行过了"
        try:
            subprocess.run(["netsh", "advfirewall", "firewall", "delete", "rule",
                            f"name={name}"],
                           capture_output=True, timeout=20,
                           creationflags=0x08000000)
        except Exception:
            pass
        _FW_CACHE_RECV.pop(name, None)
    parts = ["advfirewall", "firewall", "add", "rule", f"name={name}",
             "dir=in", "action=allow", "protocol=TCP",
             f"localport={port}", "profile=any"]
    try:
        subprocess.run(["netsh"] + parts, capture_output=True, timeout=20,
                       creationflags=0x08000000)
    except Exception:
        pass
    if firewall_recv_exists(refresh=True, name=name):
        return True, "已放行"
    arg = ",".join("'" + x.replace("'", "''") + "'" for x in parts)
    ps = f"Start-Process -FilePath netsh -ArgumentList {arg} -Verb RunAs -Wait -WindowStyle Hidden"
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=180,
                       creationflags=0x08000000)
    except Exception as e:
        return False, f"提权没成功：{e}"
    if firewall_recv_exists(refresh=True, name=name):
        return True, "已放行（刚才那个弹窗点是就对了）"
    return False, ("没放行成功。可以手动执行：netsh advfirewall firewall add rule "
                   f"name={name} dir=in action=allow protocol=TCP localport={port}")


def ssh_prefix(peer, key=KEY_FILE):
    # Windows 的 ssh.exe 默认从 stdin 读东西转发给对端，stdin 是管道时会一直挂住不返回
    # （真机实测：不加 -n 卡死 120 秒以上，加上 274ms 就回来）。-n 让它不碰 stdin。
    extra = ["-n"] if IS_WIN else []
    # 千兆/2.5G 上真正卡住的是 SSH 加解密那点 CPU（J4125 这种小机器四路就能吃满），
    # 不是网线。默认的 chacha20 在没 AES-NI 的机器上更慢、有 AES-NI 也不如 AES-GCM，
    # 所以明确挑 AES-GCM 优先、关掉 zlib（rsync 自己那层压缩对已压过的文件没用，还白烧 CPU）。
    return [
        SSH_BIN] + extra + ["-p", str(peer.get("port", SSH_PORT)), "-i", str(key),
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS}", "-o", "ConnectTimeout=5",
        "-o", "ServerAliveInterval=30", "-o", "LogLevel=ERROR",
        "-o", "Compression=no",
        "-c", "aes128-gcm@openssh.com,aes128-ctr,aes256-gcm@openssh.com",
    ]


def _nearest_existing(path):
    """往上找第一个真实存在的目录：目标目录还没建的时候，空间和权限要看它爹。"""
    p = (path or "").rstrip("/\\")
    if not p:
        return None
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if not parent or parent == p:
            return None
        p = parent
    return p


def _free_bytes_local(path):
    p = _nearest_existing(path)
    if not p:
        return None
    try:
        return shutil.disk_usage(p).free
    except Exception:
        return None


def _peer_run(peer, script, timeout=8):
    """在对端跑一小段 shell，返回 (stdout, err)。只用来问空间和判目录，不搬运数据。"""
    try:
        r = subprocess.run(ssh_prefix(peer) + [f"{SYNC_USER}@{peer['host']}", script],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return None, (r.stderr or f"退出码 {r.returncode}").strip()[:160]
        return (r.stdout or "").strip(), ""
    except Exception as e:
        return None, str(e)[:160]


# 对端能不能跑 shell 命令。Windows 当接收端时只有内置 SFTP，没有 shell；
# 探测一次记 5 分钟，免得每轮都白跑一次 ssh。
_SHELL_PROBE = {}


def _peer_has_shell(peer, timeout=8):
    if peer.get("shell") is False:
        return False        # 配对时就问清楚了，不用再探
    key = peer.get("id") or f"{peer.get('host')}:{peer.get('port')}"
    ent = _SHELL_PROBE.get(key)
    now = time.time()
    if ent and now - ent[1] < 300:
        return ent[0]
    out, _err = _peer_run(peer, "echo LAN_SYNC_OK", timeout=timeout)
    ok = bool(out) and "LAN_SYNC_OK" in out
    _SHELL_PROBE[key] = (ok, now)
    return ok


def peer_sftp(peer, timeout=10):
    """开一条到对端的 SFTP 会话，返回 (cli, sftp)。对端没有 shell 时用它判目录、建目录。"""
    import sftp_sync as _ss
    cli = _ss._connect(peer, str(KEY_FILE), str(KNOWN_HOSTS), timeout=timeout)
    return cli, cli.open_sftp()


def _peer_stat(peer, path):
    """用 SFTP 看对端这个路径：返回 stat / None（不存在）/ 抛异常（连不上）。"""
    cli, sftp = peer_sftp(peer)
    try:
        return sftp.stat(path)
    except IOError:
        return None
    finally:
        for _c in (sftp, cli):
            try:
                _c.close()
            except Exception:
                pass


def _peer_free_bytes(peer, path):
    """对端目标盘还剩多少：目标目录可能还没建，脚本会自己往上找到存在的祖先。"""
    if not _peer_has_shell(peer):
        return None, "对端只有 SFTP，问不到剩余空间"
    script = ('p=' + shlex.quote(path or "/") +
              '; while [ ! -d "$p" ] && [ "$p" != "/" ]; do p=$(dirname "$p"); done; '
              'df -Pk "$p" 2>/dev/null | tail -1 | awk \'{print $4}\'')
    out, err = _peer_run(peer, script)
    if not out:
        return None, err
    try:
        return int(out.split()[0]) * 1024, ""
    except Exception:
        return None, "读不到剩余空间"


def _peer_dir_exists(peer, path):
    if not _peer_has_shell(peer):
        try:
            st = _peer_stat(peer, path)
        except Exception:
            return None
        if st is None:
            return False
        return (st.st_mode & 0o170000) == 0o040000
    out, err = _peer_run(peer, 'test -d ' + shlex.quote(path) + ' && echo yes || echo no')
    if out is None:
        return None
    return out.strip() == "yes"


def _dir_size_capped(path, cap=2.0):
    """估一下要传多少：最多扫 cap 秒，扫不完就标成"约"。"""
    total, t0 = 0, time.time()
    done = True
    try:
        for root, dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
            if time.time() - t0 > cap:
                done = False
                break
    except Exception:
        return None, False
    return total, done


def fmt_skew(sec):
    """把秒差说成人话：3 小时 12 分 / 7 天 4 小时。"""
    a = abs(int(sec))
    if a >= 86400:
        return f"{a // 86400} 天 {a % 86400 // 3600} 小时"
    if a >= 3600:
        return f"{a // 3600} 小时 {a % 3600 // 60} 分"
    return f"{a // 60} 分钟"


def peer_clock_offset(peer, timeout=6):
    """对端时钟比本机快多少秒（负数=慢）。拿不到就返回 None，不瞎猜。"""
    out, _err = _peer_run(peer, 'date +%s', timeout=timeout)
    if not out or not out.strip().isdigit():
        return None
    return int(out.strip()) - int(time.time())


def dav_clock_offset(ent, timeout=6):
    """WebDAV 服务器时钟比本机快多少秒。

    服务端时间在 HTTP 响应的 Date 头里，连 401 也带 —— 所以不用密码就能问。
    这是双向同步判「谁更新」的依据，差太多会把旧文件当新的来回传。
    """
    import email.utils
    import ssl
    url = (ent.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    req = urllib.request.Request(url, method="HEAD")
    ctx = ssl._create_unverified_context() if ent.get("skip_verify") else None
    hdr = ""
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            hdr = r.headers.get("Date") or ""
    except urllib.error.HTTPError as e:
        hdr = (e.headers or {}).get("Date") or ""
    except Exception:
        return None
    if not hdr:
        return None
    try:
        remote = email.utils.parsedate_to_datetime(hdr).timestamp()
    except Exception:
        return None
    return int(remote - time.time())


CLOCK_SKEW_WARN = 120   # 秒。超过两分钟就值得说一句


def preflight(task, peer=None):
    """开跑前的体检：目录在不在、能不能写、空间够不够、对端活没活。

    返回 [{"level": error|warn, "msg": ..., "code": ...}]，空表示没发现问题。
    """
    issues = []

    def add(level, msg, code=""):
        issues.append({"level": level, "msg": msg, "code": code})

    d = (task.get("direction") or "push").strip() or "push"
    src_kind = (task.get("src_kind") or ("ssh" if task.get("peer_id") else "local")).strip()
    dst_kind = (task.get("dst_kind") or "").strip()
    wants_peer = bool(peer) or src_kind == "ssh" or dst_kind in ("peer", "ssh")
    # 中转过站：一头是网盘/WebDAV、另一头是对端，落到本机再接一手。路径语义是两段，
    # 这里不做目标上级检查，免得把中转目录误当成对端路径。
    relay = ((src_kind in ("cloud", "webdav") and dst_kind in ("peer", "ssh"))
             or (src_kind in ("ssh", "peer") and dst_kind in ("cloud", "webdav")))

    # 1) 对端活着吗。后面几步都要连它，连不上就先停，别报一堆连带错误
    if wants_peer:
        if not peer:
            add("error", "这条任务指向的对端已经被删了，重新选一台", "no_peer")
            return issues
        host, port = peer.get("host"), int(peer.get("port") or SSH_PORT)
        try:
            socket.create_connection((host, port), timeout=4).close()
        except Exception as e:
            add("error", f"对端「{peer.get('name')}」连不上（{host}:{port}）：{e}", "peer_offline")
            return issues

    # 2) 本机这一侧的目录
    local_which = "dst" if d == "pull" else "src"
    local_path = (task.get(local_which) or "").rstrip("/\\")
    local_kind = (task.get(local_which + "_kind") or "").strip() or ("local" if not wants_peer or local_which == "dst" else "local")
    if local_which == "src" and src_kind in ("local", "removable") and local_path:
        if not os.path.isdir(local_path):
            add("error", f"源目录不存在：{local_path}", "no_src")
    if local_which == "dst" and local_path:
        parent = _nearest_existing(local_path)
        if not parent:
            add("error", f"目标目录的上级不存在：{local_path}", "no_dst_parent")
        elif not os.access(parent, os.W_OK):
            add("error", f"本机没有写权限：{parent}", "no_write")

    # 2.5) 目标目录的上级必须在：rsync 只会建最后一级，不会替你 mkdir -p。
    #      以前这种情况要等 rsync 报了 code 11 才知道，报错还只说"文件读写失败"。
    if relay:
        pass
    elif d == "pull":
        parent = os.path.dirname((task.get("dst") or "").rstrip("/"))
        if parent and not os.path.isdir(parent):
            add("error", f"本机目标目录的上级不存在：{parent}", "no_dst_parent")
    elif wants_peer and peer and (dst_kind in ("", "peer", "ssh")):
        pd = os.path.dirname((task.get("dst") or "").rstrip("/")) or "/"
        if _peer_dir_exists(peer, pd) is False:
            # 目标机没这个目录不算错：同步时会自动逐级建（含 Windows 反斜杠路径）。
            # 只有真没权限建不动时才在日志里报，别在这里先把人拦住。
            add("warn", f"目标机上还没有这个目录：{peer.get('name')}:{pd}，第一次同步会自动建出来",
                "no_remote_parent")
    elif dst_kind == "removable":
        mp0 = volume_mount(task.get("dst_vol_key"))
        if not mp0:
            add("error", "目标那块盘现在不在位，插上再跑", "no_dst_volume")
        else:
            parent = os.path.dirname((task.get("dst") or mp0).rstrip("/")) or mp0
            if not os.path.isdir(parent):
                add("error", f"盘里这个目录的上级不存在：{parent}", "no_dst_parent")
    elif not wants_peer and dst_kind in ("", "local"):
        parent = os.path.dirname((task.get("dst") or "").rstrip("/"))
        if parent and not os.path.isdir(parent):
            add("error", f"目标目录的上级不存在：{parent}", "no_dst_parent")

    # 3) 空间。先估源体积，再问目标还剩多少
    #    注意：不能拿「源总共多大」去比「目标还剩多少」——两边已经同步过的部分是重叠的，
    #    真正要写的只有增量。这里把目标这一侧已有的大小减掉，得到「预计新增」。
    need, exact, src_total, dst_have, dst_known = None, False, None, None, False
    if d in ("push", "both") and src_kind in ("local", "removable") and local_path and os.path.isdir(local_path):
        src_total, exact = _dir_size_capped(local_path)
        need = src_total
        _dstp = (task.get("dst") or "").rstrip("/")
        if wants_peer and peer and dst_kind in ("", "peer", "ssh") and _dstp and _peer_has_shell(peer):
            out, _err = _peer_run(peer, 'du -sk ' + shlex.quote(_dstp) + ' 2>/dev/null | cut -f1', timeout=6)
            if out and out.isdigit():
                dst_have, dst_known = int(out) * 1024, True
        elif _dstp and os.path.isdir(_dstp):
            dst_have, dst_known = _dir_size_capped(_dstp)
    elif d == "pull" and wants_peer and peer and src_kind in ("ssh", "peer") and (task.get("src") or "") and _peer_has_shell(peer):
        out, _err = _peer_run(peer, 'du -sk ' + shlex.quote((task.get("src") or "").rstrip("/") or "/") +
                              ' 2>/dev/null | cut -f1', timeout=6)
        if out and out.isdigit():
            src_total, exact = int(out) * 1024, False
            need = src_total
        _dstp = (task.get("dst") or "").rstrip("/")
        if _dstp and os.path.isdir(_dstp):
            dst_have, dst_known = _dir_size_capped(_dstp)
    if need and dst_have:
        need = max(0, need - dst_have)

    target_side = "local" if d == "pull" else "remote"
    free = None
    if dst_kind == "removable":
        # 目标是一块盘：空间看盘，不看对端那台机器
        free = _free_bytes_local((task.get("dst") or "").rstrip("/"))
    elif target_side == "local":
        free = _free_bytes_local(local_path)
    elif wants_peer and peer:
        free = _peer_free_bytes(peer, (task.get("dst") or "").rstrip("/") or "/")[0]
    elif (dst_kind in ("", "local", "removable")):
        # 本机到本机：目标也在本机，空间得看目标目录那一侧
        free = _free_bytes_local((task.get("dst") or "").rstrip("/"))
    # 网盘 / WebDAV 拿不到可靠剩余空间，跳过

    if free is not None:
        if free < 500 * 1024 * 1024:
            add("warn", f"目标盘只剩 {fmt_bytes(free)}", "low_space")
        if need:
            approx = "" if exact else "约 "
            _detail = ""
            if dst_known and dst_have:
                _detail = f"（源总共 {fmt_bytes(src_total or 0)}，目标已有 {fmt_bytes(dst_have)}）"
            _uncertain = wants_peer and not dst_known and bool(task.get("dst"))
            if need > free * 0.98:
                if _uncertain:
                    # 没量到目标已有多少（对端 du 超时/没权限），只能说"可能装不下"，
                    # 不能替用户判定失败：以前就是这样把增量任务误拦成「空间不够」。
                    add("warn", f"源总共 {approx}{fmt_bytes(src_total or need)}，目标只剩 {fmt_bytes(free)}；"
                                f"没量到目标已有多少，可能要传的装不下，跑起来盯着点", "low_space")
                else:
                    add("error", f"预计要新写 {approx}{fmt_bytes(need)}{_detail}，目标只剩 {fmt_bytes(free)}",
                        "no_space")
            elif need > free * 0.85:
                add("warn", f"预计要新写 {approx}{fmt_bytes(need)}{_detail}，目标只剩 {fmt_bytes(free)}，"
                            f"跑起来可能会撑满", "low_space")

    # 3.5) 网盘 / WebDAV 这一侧：能不能连、目录在不在。以前这里是盲区，
    #      密码过期或路径写错要等 rclone 报错才知道，预检也查不出来。
    if not relay and cloud_mod is not None:
        def _probe(which, parent=False):
            try:
                spec = _remote_spec_of(task, which)
            except Exception as e:
                add("error", f"远端地址取不出来：{e}", "no_remote_spec")
                return
            if not spec:
                return
            remote, _, path = spec.partition(":")
            path = path.strip("/")
            if parent and path:
                # 推送时目标目录可能还没建，看它爹在不在就够（rclone 会自己建最后一级）
                path = "/".join(path.split("/")[:-1])
                spec = remote + ":" + path
            try:
                cloud_mod.ls(remote + ":", path)
            except Exception as e:
                msg = str(e).strip().replace("\n", " ")[:120]
                low = msg.lower()
                missing = any(x in low for x in ("not found", "doesn't exist", "directory not found",
                                                 "no such file", "object not found"))
                add("error" if missing else "warn",
                    f"远端这一侧连不上或列不出来：{spec}（{msg}）",
                    "no_remote_dir" if missing else "remote_unreachable")

        if dst_kind in ("cloud", "webdav") and d in ("push", "both") and not (src_kind in ("cloud", "webdav")):
            # 本机/U盘 → 远端：目标目录可能还没建，看它的上级在不在
            _probe("dst", parent=True)
        if src_kind in ("cloud", "webdav") and d in ("pull", "both") and dst_kind not in ("peer", "ssh"):
            # 远端 → 本机：源目录得先列得出来
            _probe("src")
        if src_kind in ("cloud", "webdav") and dst_kind in ("cloud", "webdav"):
            _probe("src")
            _probe("dst")

    # 3.6) 一对多：每一份副本的目标机也得连得上、上级目录得在
    for _i, _et in enumerate(_clean_extra_targets(task.get("extra_targets")), 1):
        _p2 = next((x for x in (cfg.get("peers") or []) if x["id"] == _et["peer_id"]), None)
        if not _p2:
            add("error", f"副本{_i} 指的那台设备已经不在列表里了", "no_extra_peer")
            continue
        _pd2 = os.path.dirname(_et["dst"].rstrip("/")) or "/"
        if _peer_dir_exists(_p2, _pd2) is False:
            add("error", f"副本{_i} 的目标上级不存在：{_p2.get('name')}:{_pd2}", "no_extra_parent")

    # 4) 拉取时对端的源目录在不在（不在就没得拉）
    if d == "pull" and wants_peer and peer and src_kind in ("ssh", "peer"):
        sp = (task.get("src") or "").rstrip("/") or "/"
        exists = _peer_dir_exists(peer, sp)
        if exists is False:
            add("error", f"对端上的源目录不存在：{peer.get('name')}:{sp}", "no_remote_src")

    # 5) 双向同步靠两端的文件时间判断谁更新，时钟差太多会来回重传。
    #    单向不需要，所以只在 both 时查，省一次往返。
    if d == "both":
        if wants_peer and peer:
            off = peer_clock_offset(peer)
            if off is not None and abs(off) > CLOCK_SKEW_WARN:
                add("warn",
                    f"对端「{peer.get('name')}」的时间比本机{'快' if off > 0 else '慢'} {fmt_skew(off)}，"
                    "双向同步可能把旧文件当成新的反复传；两端开一下 NTP 自动对时再跑",
                    "clock_skew")
        for which in ("src", "dst"):
            if (task.get(which + "_kind") or "") != "webdav":
                continue
            ent = dav_find(task.get("dav_id") if which == "src" else task.get("dst_dav_id"))
            if not ent:
                continue
            off = dav_clock_offset(ent)
            if off is not None and abs(off) > CLOCK_SKEW_WARN:
                add("warn",
                    f"WebDAV「{ent.get('name')}」的服务器时间比本机{'快' if off > 0 else '慢'} {fmt_skew(off)}，"
                    "双向同步可能把旧文件当成新的反复传；去那台 NAS 上把时间同步打开",
                    "clock_skew")

    return issues


def run_selfcheck():
    """启动时把每一台对端、每一条任务的路径过一遍，结果写系统日志。"""
    issues, checked = [], 0
    peers = {p["id"]: p for p in (cfg.get("peers") or [])}
    for t in cfg.get("tasks") or []:
        checked += 1
        peer = peers.get(t.get("peer_id") or "")
        try:
            got = preflight(t, peer)
        except Exception as e:
            got = [{"level": "warn", "msg": f"自检时出错：{e}", "code": "selfcheck_err"}]
        for it in got:
            issues.append({"task": t.get("name"), "task_id": t.get("id"), **it})
    now = time.time()
    SELFTEST.update({"time": now, "checked": checked, "issues": issues})
    bad = [x for x in issues if x.get("level") == "error"]
    if not issues:
        log_line("system", f"开机自检：{checked} 条任务，没发现问题")
    else:
        log_line("system", f"开机自检：{checked} 条任务，{len(bad)} 个问题、{len(issues) - len(bad)} 个提醒")
        for it in issues[:12]:
            log_line("system", f"  自检 · {it.get('task') or '系统'}：{it['msg']}")
    return SELFTEST


def _gen_keypair_py():
    """Windows 上没有 ssh-keygen：直接用密码学库生成标准 OpenSSH 格式的 ed25519，
    和 Linux 版生成的密钥一模一样，对端配对逻辑完全不用改。"""
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ed25519
    k = ed25519.Ed25519PrivateKey.generate()
    KEY_FILE.write_bytes(k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.OpenSSH,
                                         ser.NoEncryption()))
    pub = k.public_key().public_bytes(ser.Encoding.OpenSSH, ser.PublicFormat.OpenSSH).decode()
    (KEYS_DIR / "id_ed25519.pub").write_text(pub + " syncark\n", "utf-8")


def ensure_keypair():
    KEYS_DIR.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        if not KEY_FILE.exists():
            _gen_keypair_py()
        return
    KEY_FILE.chmod(0o600) if KEY_FILE.exists() else None
    if not KEY_FILE.exists():
        subprocess.run([SSH_KEYGEN_BIN, "-t", "ed25519", "-N", "", "-C", "syncark",
                        "-f", str(KEY_FILE), "-q"], check=True)
        KEY_FILE.chmod(0o600)
        (KEYS_DIR / "id_ed25519.pub").chmod(0o644)


def pubkey():
    p = KEYS_DIR / "id_ed25519.pub"
    return p.read_text("utf-8").strip() if p.exists() else ""


LOG_MAX_BYTES = 2 * 1024 * 1024
_log_tick = {}


def log_line(task_id, text):
    if task_id in deleted_tids:
        return                      # 任务已经删了，别再把它日志文件写回来
    buf = task_logs.setdefault(task_id, deque(maxlen=800))
    stamp = time.strftime("%m-%d %H:%M:%S")
    for line in str(text).rstrip().splitlines():
        buf.append(f"[{stamp}] {line}")
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        # 常驻的 NAS 上一跑就是几个月，日志不看着点能长到几百兆。
        # 每 200 次写查一下大小，到 2MB 就换一份，只留上一份（.log.1）。
        _log_tick[task_id] = _log_tick.get(task_id, 0) + 1
        if _log_tick[task_id] % 200 == 1:
            p = LOG_DIR / f"{task_id}.log"
            if p.exists() and p.stat().st_size > LOG_MAX_BYTES:
                try:
                    os.replace(p, LOG_DIR / f"{task_id}.log.1")
                except Exception:
                    pass
        with open(LOG_DIR / f"{task_id}.log", "a", encoding="utf-8") as f:
            f.write("\n".join(f"[{stamp}] {l}" for l in str(text).rstrip().splitlines()) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 任务历史
def history_path(tid):
    return HISTORY_DIR / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', str(tid))}.jsonl"


def history_append(tid, entry):
    if tid in deleted_tids:
        return
    """一轮一条，超过 HISTORY_KEEP 条就把最旧的丢掉。"""
    try:
        HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        p = history_path(tid)
        lines = []
        if p.exists():
            lines = p.read_text("utf-8", "ignore").strip().splitlines()
        lines.append(json.dumps(entry, ensure_ascii=False))
        p.write_text("\n".join(lines[-HISTORY_KEEP:]) + "\n", "utf-8")
    except Exception:
        pass


def history_read(tid, limit=60):
    p = history_path(tid)
    if not p.exists():
        return []
    out = []
    try:
        for line in p.read_text("utf-8", "ignore").strip().splitlines()[-max(1, min(200, limit)):]:
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    except Exception:
        return []
    return list(reversed(out))


def history_all(limit=200):
    """跨任务汇总历史：按 t0 倒序，带上任务名，给「同步历史」页用。"""
    rows = []
    for t in cfg.get("tasks", []) or []:
        for e in history_read(t.get("id"), min(200, limit)):
            if not isinstance(e, dict):
                continue
            e = dict(e)
            e["task_id"] = t.get("id")
            e["task_name"] = t.get("name") or t.get("id")
            rows.append(e)
    rows.sort(key=lambda x: x.get("t0") or 0, reverse=True)
    return rows[:max(1, min(400, limit))]


def history_clear(tid):
    try:
        p = history_path(tid)
        if p.exists():
            p.unlink()
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 目录浏览
_MOUNT_SKIP_PREFIX = ("/proc", "/sys", "/dev", "/run", "/etc", "/usr", "/lib",
                      "/bin", "/sbin", "/var/run", "/var/lib")


def _drive_roots():
    """Windows 上把每个存在的盘符都当浏览根：这是用户自己的机器，没道理只能看 data 目录。"""
    if not IS_WIN:
        return []
    out = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        p = Path(f"{letter}:\\")
        try:
            if p.exists():
                out.append(p)
        except Exception:
            pass
    return out


def _mount_roots():
    if IS_WIN:
        roots = _drive_roots()
        if roots:
            return roots
        return [DATA_DIR] if DATA_DIR.exists() else [Path.home()]
    """容器里 bind mount 进来的目录，从 /proc/self/mounts 里捡出来当浏览根。

    这样 compose 里多加几个 volumes，目录浏览器就自动能看到，不用去改 BROWSE_ROOTS。
    """
    found = []
    skip_exact = {"/", str(CONFIG_DIR), str(SSH_DIR), str(WEB_ROOT), str(LOG_DIR)}
    try:
        for line in Path("/proc/self/mounts").read_text("utf-8", "ignore").splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            mp = parts[1].replace("\\040", " ")
            if mp in skip_exact or mp.startswith(_MOUNT_SKIP_PREFIX):
                continue
            p = Path(mp)
            try:
                if not p.is_dir():
                    continue
            except Exception:
                continue
            found.append(p)
    except Exception:
        pass
    return found


def _browse_roots():
    roots = []
    for item in (os.environ.get("BROWSE_ROOTS") or str(DATA_DIR)).split():
        try:
            roots.append(Path(item).resolve())
        except Exception:
            pass
    for item in (cfg.get("browse_extra") or []):
        t = str(item or "").strip()
        if not t:
            continue
        try:
            roots.append(Path(t).expanduser().resolve())
        except Exception:
            pass
    if os.environ.get("BROWSE_AUTO", "1") != "0":
        roots.extend(_mount_roots())
    # 去掉重复和被上层目录覆盖的（上层能点到，下层就不用单独列）
    out = []
    for r in roots:
        try:
            if not r.is_dir():
                continue
        except Exception:
            continue
        if any(r == o or o in r.parents for o in out):
            continue
        out = [o for o in out if r not in o.parents]
        out.append(r)
    return out[:8] or [Path("/data")]


# ───────────────────────── 本地索引（alpha155）─────────────────────────
# 索引只用来「缩小范围 + 算准进度 + 切并行片」，绝不替 rsync 判定某个文件要不要传。
_INDEX = None
_INDEX_LOCK = threading.Lock()


def index_on():
    return bool(cfg.get("index_enabled"))


def index_db():
    global _INDEX
    with _INDEX_LOCK:
        if _INDEX is None:
            import index as index_mod
            _INDEX = index_mod.Index(str(CONFIG_DIR / "index.db"))
        return _INDEX


def index_local_scan(root, log=None, max_seconds=300):
    """把这棵树扫进索引。失败就返回 None，调用方直接退回全量扫描。"""
    try:
        idx = index_db()
        if log:
            log("先把本机这棵树的索引更新一下…")
        # 目录时间戳没变就跳过整棵子树：几十万文件时能从几十秒压到零点几秒。
        # 代价是「文件被就地改写、父目录时间戳不变」这种情况要等下一次全量核对才发现，
        # 所以隔一段时间（默认 6 小时）一定会老老实实逐文件扫一次。
        use_cache = bool(cfg.get("index_dir_cache", True))
        # 小树不吃目录缓存：几万文件全量 stat 也就一两秒，省下来的时间不值得
        # 冒「文件被就地改写、父目录时间戳没变 → 这一轮直接漏传」的风险。
        # 只有真正的超大目录（默认 ≥5 万条）才用目录时间戳跳子树。
        if use_cache:
            try:
                min_n = int(cfg.get("index_cache_min_entries", 50000) or 0)
            except Exception:
                min_n = 50000
            if min_n > 0:
                try:
                    n_now = (idx.head(root) or {}).get("entries") or 0
                except Exception:
                    n_now = 0
                if 0 < n_now < min_n:
                    use_cache = False
        hours = float(cfg.get("index_full_scan_hours", 6) or 0)
        if use_cache and hours > 0:
            last_full = (idx.head(root) or {}).get("last_full") or 0
            if not last_full or (time.time() - last_full) > hours * 3600:
                use_cache = False
        st = idx.scan(root, device=cfg.get("node_id") or "", max_seconds=max_seconds,
                      dir_cache=use_cache)
        if log:
            log(f"索引就绪：{st['entries_total']} 个条目 / {st['bytes_total'] / 1048576:.1f}MB"
                f"（扫了 {st['scanned_dirs']} 个目录"
                f"{'、跳过 ' + str(st['skipped_dirs']) + ' 个没动过的目录' if st['skipped_dirs'] else ''}"
                f"，{st['elapsed']}s"
                f"{'' if use_cache else '，这轮是逐文件全量核对'}）")
            if st.get("errors"):
                log("注意：有 %d 个目录/条目读不到（多半是路径太长或没权限），"
                    "这部分内容这轮没有参与同步" % st["errors"])
        return st
    except Exception as e:
        if log:
            log(f"索引没建成，这一轮按老办法全量对比：{e}")
        return None


def _peer_http(peer, path, timeout=30):
    """问对端的 HTTP 接口（主要是索引）。优先直连那台机器的网页端口；
    直连不通再退回「在对端容器里 curl 本地口」，照顾只映射了 SSH 端口的部署。"""
    host = peer.get("host") or "127.0.0.1"
    port = peer.get("web_port") or WEB_PORT
    url = f"http://{host}:{port}{path}"
    err = ""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except Exception as e:
        err = str(e)[:160]
    if _peer_has_shell(peer):
        local_url = f"http://127.0.0.1:{port}{path}"
        rc, out, _err = remote_shell(peer, f"curl -s -m {max(5, timeout - 5)} '{local_url}'", timeout=timeout)
        if rc == 0 and out:
            try:
                return json.loads(out)
            except Exception:
                pass
    raise RuntimeError(f"连不上对端索引接口（{url}）：{err or '无输出'}")


def peer_index_sync(peer, remote_root, log=None):
    """把对端的索引增量拉到本地缓存。返回 (ok, 说明)。"""
    try:
        head = _peer_http(peer, "/api/index/head?" + urllib.parse.urlencode({"path": remote_root}))
    except Exception as e:
        return False, f"对端索引接口不可用：{e}"
    if not head.get("gen"):
        # 对端还没有这棵树的索引，让它自己扫一遍（本地扫，不占带宽）
        try:
            _peer_http(peer, "/api/index/scan?" + urllib.parse.urlencode({"path": remote_root}), timeout=600)
            head = _peer_http(peer, "/api/index/head?" + urllib.parse.urlencode({"path": remote_root}))
        except Exception as e:
            return False, f"对端建索引失败：{e}"
        if not head.get("gen"):
            return False, "对端没建出索引"
    idx = index_db()
    # 对端那个目录不在了（被删掉、换了盘）：我们缓存的快照会把「已经没有的文件」当成还在，
    # 结果该传的不传。清掉快照，这一轮老老实实全量对比；等那边的目录建出来再重新建索引。
    try:
        if not remote_isdir(peer, remote_root):
            idx.clear_peer(peer["id"], remote_root)
            return False, "对端这个目录还不存在"
    except Exception:
        pass
    cached = idx.peer_head(peer["id"], remote_root)
    # 对端索引会「记得」已经不存在的文件：对端那边被人手动删掉、或者换了盘，
    # 我们照着旧快照就会把这些文件当成「已在」而不传。所以每个任务前先让对端
    # 刷新一次（它用目录时间戳跳过没动过的目录，几十万文件也就 1 秒上下），
    # 但不用每一轮都刷，默认 5 分钟内复用上次的。
    _ttl = float(cfg.get("index_peer_refresh_secs", 0) or 0)
    if _ttl >= 0 and (not cached.get("fetched_at")
                      or (time.time() - cached["fetched_at"]) > _ttl):
        try:
            _peer_http(peer, "/api/index/scan?" + urllib.parse.urlencode({"path": remote_root}),
                       timeout=900)
            head = _peer_http(peer, "/api/index/head?" + urllib.parse.urlencode({"path": remote_root}))
            if log:
                log("对端索引刚刷新过")
        except Exception as e:
            if log:
                log(f"对端索引刷不动（{e}），这一轮按老办法全量对比")
            return False, f"刷新对端索引失败：{e}"
    def _pull(since_gen):
        _since, _cursor, _pages = since_gen, "", 0
        while True:
            q = {"path": remote_root, "since": _since, "limit": 20000}
            if _cursor:
                q["cursor"] = _cursor
            d = _peer_http(peer, "/api/index/delta?" + urllib.parse.urlencode(q), timeout=120)
            idx.apply_peer_delta(peer["id"], remote_root, d.get("items") or [],
                                 head_gen=(d.get("head") or {}).get("gen", head.get("gen")),
                                 head_meta=d.get("head") or head)
            _pages += 1
            if d.get("done") or not d.get("next") or _pages > 400:
                break
            _cursor = d["next"]
        return _pages

    def _count():
        # 只数文件：对端 head 里的 entries 是「文件数」，目录不算（否则永远对不上，
        # 每一轮都会整棵重拉一遍，几十万文件就是几百页）。
        row = idx.db.execute(
            "SELECT COUNT(*) FROM peer_entries WHERE peer_id=? AND root=? AND is_dir=0",
            (peer["id"], remote_root)).fetchone()
        return row[0] if row else 0

    def _matches():
        # 增量是「按代数往后追」，只要中间有一代没算准（比如老版本墓碑漏记），
        # 本地缓存就会永远停在错的条数上，gen 却一路更新、看起来「已是最新」。
        # 所以每轮都对一下条数，对不上就整棵重拉一遍。
        try:
            return _count() == int(head.get("entries") or 0)
        except Exception:
            return True

    pages = 0
    if cached.get("gen") == head.get("gen") and cached.get("fetched_at") and _matches():
        if log:
            log(f"对端索引已是最新（{head.get('entries')} 个条目）")
        return True, "cached"
    if cached.get("gen") != head.get("gen"):
        pages = _pull(cached.get("gen", 0))
    if not _matches():
        idx.clear_peer(peer["id"], remote_root)
        pages = _pull(0)
        if log:
            log(f"对端缓存条数对不上，整棵重拉了一遍（{_count()} 条）")
        idx.apply_peer_delta(peer["id"], remote_root, [], head_gen=head.get("gen"),
                             head_meta=head)
    if log:
        log(f"对端索引已同步：{head.get('entries')} 个条目，本次增量 {pages} 页")
    return True, "synced"


def index_refresh_peer(peer, remote_root):
    """这一轮跑完，让对端顺手把自己的索引也更新一下（它本地扫，几乎不占带宽）。

    不刷新的话，对端快照会一直停在上一版：本轮已经传过去的文件下一轮还会被算成候选
    （rsync 会判成「不用传」，但日志里的候选数会虚高）。
    """
    def _work():
        try:
            _peer_http(peer, "/api/index/scan?" + urllib.parse.urlencode({"path": remote_root}),
                       timeout=900)
        except Exception:
            pass
    threading.Thread(target=_work, daemon=True).start()


def _files_from(idx, root, rels):
    out_dir = str(CONFIG_DIR / "filesfrom")
    return idx.slice_files(root, rels, slices=1, out_dir=out_dir)[0][0]


def _idx_root(path):
    """把任务里的路径变成索引里那把键（index.scan 存的是 abspath 结果）。

    Windows 上任务路径常被写成 C:/Users/x（正斜杠），索引里却是 C:\\Users\\x。
    两边不归一化，候选清单就会算成 0 个，任务报「成功」却一个文件都没传——
    这是 1.6.18 上的真事故（3 万碎文件任务，日志「源 0 个文件，需要同步 0 个」）。
    对面那台的路径按它自己的规则归一化：对面是 Windows 才转反斜杠，
    对面是 Linux 的 /home/x 就别拿 Windows 的规则去改它。
    """
    p = (path or "").strip()
    if not p:
        return ""
    winish = bool(re.match(r"^[A-Za-z]:[\\/]", p)) or p.startswith("\\\\")
    if os.name == "nt":
        if winish:
            return os.path.abspath(p).rstrip("/\\") or p
        return p.rstrip("/") or "/"
    if winish:
        q = p.replace("/", "\\")
        drv, rest = q[:2], q[2:]
        return drv + (rest.rstrip("\\") or "\\")
    return os.path.abspath(p).rstrip("/") or "/"


def index_plan(task, peer, direction, log=None, want_snap=False):
    """算这一轮要动的东西。

    返回 (files_from_path, stats, snapshot)：
      files_from：给 rsync 的 --files-from 清单（内置引擎那条路用不上，返回 None）
      snapshot  ：给内置引擎的清单快照 {"local_files","local_dirs","remote_files","remote_dirs"}
    两个都返回时由调用方各取所需；全 None 表示这一轮走不了索引，退回全量。
    """
    try:
        # 两边都按索引里的写法归一化，否则正斜杠/反斜杠不一样就永远匹配不上
        if direction == "push":
            local_root = _idx_root(task.get("src"))
            remote_root = _idx_root(task.get("dst"))
        else:
            local_root = _idx_root(task.get("dst"))
            remote_root = _idx_root(task.get("src"))
        if not local_root or not remote_root:
            return None, None, None
        if not os.path.isdir(local_root):
            return None, None, None
        st = index_local_scan(local_root, log)
        if st is None:
            return None, None, None
        ok, why = peer_index_sync(peer, remote_root, log)
        if not ok:
            if log:
                log(f"用不了对端索引（{why}），这一轮按老办法全量对比")
            return None, None, None
        idx = index_db()
        rels, stats = idx.candidates(local_root, peer["id"], remote_root, direction)
        if log:
            log(f"索引对比：本机 {stats['compared']} 个文件里，本轮需要动 {stats['need']} 个 / "
                f"{stats['need_bytes'] / 1048576:.1f}MB")
        # 保险：索引里明明有 N 条、候选却一个都没有，说明这把键没对上（路径写法/盘符大小写）。
        # 宁可多扫一遍全量，也不能把「0 个文件」当成这一轮的成功。
        _tree_n = ((idx.head(local_root) or {}).get("entries") or 0)
        if stats["compared"] == 0 and _tree_n > 0:
            if log:
                log(f"索引里有 {_tree_n} 条、候选却是 0 个（路径写法对不上），这一轮退回全量对比")
            return None, None, None
        stats["rels"] = rels          # 多流要用这份清单切流，别只在快照分支里才给
        if not want_snap:
            # 没有候选也要写一份空清单：rsync 拿到空 --files-from 只空转一圈就收工
            return _files_from(idx, local_root, rels), stats, None
        lf, ld = idx.local_listing(local_root)
        rf, rd = idx.peer_listing(peer["id"], remote_root)
        _pats = split_excludes(task.get("excludes"))
        if _pats:
            from sftp_sync import _is_excluded as _exc
            lf = {k: v for k, v in lf.items() if not _exc(k, _pats)}
            rf = {k: v for k, v in rf.items() if not _exc(k, _pats)}
            ld = [d for d in ld if not _exc(d, _pats)]
            rd = [d for d in rd if not _exc(d, _pats)]
            rels = [r for r in rels if not _exc(r, _pats)]
            stats["need"] = len(rels)
            stats["need_bytes"] = sum(lf.get(r, (0, 0))[0] for r in rels)
        snap = {"local_files": lf, "local_dirs": ld, "remote_files": rf, "remote_dirs": rd}
        # 空清单也写一个空文件：rsync 拿到空 --files-from 只空转一圈就收工，
        # 既不去遍历对端，也不会退回「全量对比」
        stats = dict(stats)
        stats["rels"] = rels
        return _files_from(idx, local_root, rels), stats, snap
    except Exception as e:
        if log:
            log(f"索引规划出错，这一轮按老办法全量对比：{e}")
        return None, None, None


def peer_by_id(pid):
    for p in cfg.get("peers", []):
        if p.get("id") == pid:
            return p
    raise RuntimeError("对端不存在，先去「设备配对」加一台")


def remote_shell(peer, cmd, timeout=15):
    args = ssh_prefix(peer) + [f"{SYNC_USER}@{peer['host']}", cmd]
    pr = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    return pr.returncode, pr.stdout or "", pr.stderr or ""


def _browse_remote_sftp(peer, raw, show_hidden=False):
    """对端只有 SFTP 时（Windows 当接收端）列目录：全用 SFTP 原语，不依赖对端 shell。"""
    path = (raw or "").strip()
    win_path = bool(re.match(r"^[A-Za-z]:[\\/]", path))
    if not path:
        path = "/"
    if win_path:
        path = path.rstrip("\\") if len(path.rstrip("\\")) > 3 else path
    else:
        if not path.startswith("/"):
            path = "/" + path
        path = re.sub(r"/{2,}", "/", path)
        if len(path) > 1:
            path = path.rstrip("/") or "/"
    cli, sftp = peer_sftp(peer)
    try:
        try:
            st = sftp.stat(path)
        except IOError:
            raise RuntimeError(f"对端没有这个目录：{path}")
        if (st.st_mode & 0o170000) != 0o040000:
            raise RuntimeError(f"对端这不是目录：{path}")
        dirs, n_files, hidden_n = [], 0, 0
        for a in sftp.listdir_attr(path):
            name = a.filename
            is_dir = (a.st_mode & 0o170000) == 0o040000
            if name.startswith("."):
                if is_dir:
                    hidden_n += 1
                if not show_hidden:
                    continue
            if not is_dir:
                n_files += 1
                continue
            sep = "\\" if win_path else "/"
            dirs.append({"name": name, "path": path.rstrip("\\/") + sep + name,
                         "items": -1, "mtime": a.st_mtime or 0})
        dirs.sort(key=lambda x: x["name"].lower())
        writable = bool(st.st_mode & 0o200)
        own_mtime = st.st_mtime or 0
    finally:
        for _c in (sftp, cli):
            try:
                _c.close()
            except Exception:
                pass
    if win_path:
        root = path[:3]
        parent = "" if path.rstrip("\\") == root.rstrip("\\") else os.path.dirname(path.rstrip("\\"))
        roots = [root]
    else:
        root, roots = "/", ["/"]
        parent = "" if path == "/" else os.path.dirname(path)
    return {"ok": True, "path": path, "root": root, "roots": roots, "parent": parent,
            "writable": writable, "dirs": dirs, "remote": True, "peer": peer.get("name"),
            "stat": {"dirs": len(dirs), "files": n_files, "mtime": own_mtime},
            "hidden": hidden_n, "show_hidden": show_hidden}


def browse_remote(peer, raw, show_hidden=False):
    """在对端容器里列目录：走同步用的那条 SSH 密钥，不依赖对端控制台。"""
    if not _peer_has_shell(peer):
        return _browse_remote_sftp(peer, raw, show_hidden)
    path = (raw or "/").strip() or "/"
    if not path.startswith("/"):
        path = "/" + path
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    q = shlex.quote(path)
    cmd = (f"ls -1Ap -- {q} 2>&1; echo __W__; test -w {q} && echo y || echo n; "
           f"echo __M__; stat -c %Y -- {q} 2>/dev/null || echo 0")
    code, out, err = remote_shell(peer, cmd)
    if "__W__" not in out:
        raise RuntimeError((err or out).strip().splitlines()[-1][:160] if (err or out).strip() else "连不上对端")
    listing, _, rest = out.partition("__W__")
    tail, _, mtime_s = rest.partition("__M__")
    if code != 0 and not listing.strip():
        msg = (listing or err).strip().splitlines()[-1:] or ["读取目录失败"]
        raise RuntimeError(str(msg[0])[:160])
    try:
        mtime = float((mtime_s or "0").strip().splitlines()[0])
    except Exception:
        mtime = 0
    dirs, n_files = [], 0
    for line in listing.splitlines():
        if not line:
            continue
        if line.endswith("/"):
            name = line[:-1]
            if not name or (name.startswith(".") and not show_hidden):
                continue
            dirs.append({"name": name, "path": (path.rstrip("/") + "/" + name), "items": -1, "mtime": 0})
        elif not line.startswith("."):
            n_files += 1
    hidden_n = sum(1 for l in listing.splitlines() if l.startswith(".") and l.endswith("/"))
    return {"ok": True, "path": path, "root": "/", "roots": ["/"],
            "parent": "" if path == "/" else os.path.dirname(path),
            "writable": "y" == (tail.strip().splitlines() or ["n"])[0],
            "dirs": dirs, "remote": True, "peer": peer.get("name"),
            "stat": {"dirs": len(dirs), "files": n_files, "mtime": mtime},
            "hidden": hidden_n, "show_hidden": show_hidden}


def remote_isdir(peer, path):
    """问一下对端这个目录在不在。拉取时源在对端，本机没有它很正常。"""
    if not _peer_has_shell(peer):
        try:
            st = _peer_stat(peer, path)
        except Exception as e:
            raise RuntimeError(
                f"连不上对端 {peer.get('name')}（{peer.get('host')}:{peer.get('port')}）：{str(e)[:200]}")
        return bool(st) and (st.st_mode & 0o170000) == 0o040000
    code, out, err = remote_shell(peer, f"test -d {shlex.quote(path)} && echo YES || echo NO")
    out, err = (out or "").strip(), (err or "").strip()
    if "YES" in out:
        return True
    if "NO" in out:
        return False
    # 命令根本没跑起来（密钥被拒/端口不通），不能当成"目录不存在"，
    # 否则用户会被误导去反复改路径（真机踩过：密钥对不上了还报"对端没有这个目录"）。
    raw = (err or out or "无输出").replace("\n", " ")[:200]
    low = raw.lower()
    if "host key verification failed" in low or "identification has changed" in low:
        raise RuntimeError(
            f"对端 {peer.get('name')} 的 SSH 主机指纹变了（{peer.get('host')}:{peer.get('port')}）。"
            f"通常是那台机器重装过或容器重建过；确认是自己的机器就点任务卡上的「信任新指纹」。"
            f"原始报错：{raw}")
    if "permission denied" in low or "publickey" in low or "unable to negotiate" in low:
        raise RuntimeError(
            f"连不上对端 {peer.get('name')}：SSH 密钥被拒绝（{peer.get('host')}:{peer.get('port')}）。"
            f"两边密钥对不上了（换机、重装、容器重建都会这样），"
            f"到「设备配对」里删掉这台设备、重新配对一次就能恢复。"
            + ("" if ssh_dir_mounted() else
               f"【先看这里】本机的 {SSH_DIR} 不是宿主机挂载点，公钥写进去容器一重启就没，"
               f"不修这个，重新配对多少次都一样。")
            + f"原始报错：{raw}")
    raise RuntimeError(
        f"连不上对端 {peer.get('name')}（{peer.get('host')}:{peer.get('port')}）：{raw}")


def mkdir_remote(peer, path):
    if not _peer_has_shell(peer):
        cli, sftp = peer_sftp(peer)
        try:
            from sftp_sync import _ensure_remote_dir
            _ensure_remote_dir(sftp, path)
            return True
        except Exception as e:
            raise RuntimeError(f"目标机建目录失败：{path}（{str(e)[:160]}）")
        finally:
            for _c in (sftp, cli):
                try:
                    _c.close()
                except Exception:
                    pass
    code, out, err = remote_shell(peer, f"mkdir -p -- {shlex.quote(path)} && echo OK")
    if "OK" not in out:
        raw = ((err or out).strip() or "建目录失败")[:200]
        low = raw.lower()
        if "denied" in low or "read-only" in low or "readonly" in low or "operation not permitted" in low:
            raise RuntimeError(
                f"目标机上这个目录建不了：{path}。"
                f"同步账号 {SYNC_USER}@{peer.get('host')} 在这里没有写权限（原始报错：{raw}）。"
                f"改成一个它自己有权限的位置（比如 ~/syncark/data/xxx），"
                f"或者先在目标机上把这个目录建好、chown 给 {SYNC_USER}。")
        raise RuntimeError(f"目标机建目录失败：{path}（{raw}）")
    return True


def browse_path(raw):
    roots = _browse_roots()
    target = Path(raw).resolve() if raw else roots[0]
    if IS_WIN:
        # 桌面版跑在用户自己的账户下，权限本来就由 Windows 管，这里不再额外圈地
        if not target.exists():
            raise FileNotFoundError(f"路径不存在：{target}")
        if not target.is_dir():
            raise FileNotFoundError(f"这不是目录：{target}")
        return target
    if not any(target == r or r in target.parents for r in roots):
        raise PermissionError("只能浏览挂载进容器的目录：" + "、".join(str(r) for r in roots))
    if not target.is_dir():
        raise FileNotFoundError(f"目录不存在：{target}")
    return target


def browse_list(raw, show_hidden=False):
    d = browse_path(raw)
    root = next((r for r in _browse_roots() if d == r or r in d.parents), d)
    dirs, n_files, hidden_n = [], 0, 0
    try:
        for child in sorted(d.iterdir(), key=lambda x: x.name.lower()):
            if child.name.startswith("."):
                if child.is_dir():
                    hidden_n += 1
                if not show_hidden:
                    continue
            if not child.is_dir():
                n_files += 1
                continue
            try:
                n = sum(1 for _ in child.iterdir())
            except Exception:
                n = -1
            try:
                mt = child.stat().st_mtime
            except Exception:
                mt = 0
            dirs.append({"name": child.name, "path": str(child), "items": n, "mtime": mt})
    except PermissionError:
        raise PermissionError("没有权限读取这个目录")
    try:
        own_mtime = d.stat().st_mtime
    except Exception:
        own_mtime = 0
    return {
        "ok": True,
        "path": str(d),
        "root": str(root),
        "roots": [str(r) for r in _browse_roots()],
        "parent": str(d.parent) if (d != root and d.parent != d) else "",
        "writable": os.access(d, os.W_OK),
        "dirs": dirs,
        "stat": {"dirs": len(dirs), "files": n_files, "mtime": own_mtime},
        "hidden": hidden_n,
        "show_hidden": show_hidden,
    }


def browse_mkdir(raw, name):
    name = (name or "").strip().strip("/")
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError("文件夹名不合法")
    base = browse_path(raw)
    new = base / name
    new.mkdir(parents=False, exist_ok=True)
    return {"ok": True, "path": str(new)}


# ---------------------------------------------------------------- 通知
CHANNEL_TYPES = {
    "wecom": {"label": "企业微信群机器人", "hint": "群设置 → 群机器人 → 添加 → 复制 Webhook，取 key= 后面那段",
              "fields": [["key", "机器人 Key", "693a91f6-7xxx-4bc4-97a0-0ec2sifa5aaa"]]},
    "feishu": {"label": "飞书群机器人", "hint": "飞书群 → 设置 → 群机器人 → 添加自定义机器人，复制 Webhook",
               "fields": [["webhook", "Webhook 地址", "https://open.feishu.cn/open-apis/bot/v2/hook/xxxx"]]},
    "dingtalk": {"label": "钉钉群机器人", "hint": "钉钉群 → 群设置 → 智能群助手 → 自定义机器人；加签的话把密钥也填上",
                 "fields": [["webhook", "Webhook 地址", "https://oapi.dingtalk.com/robot/send?access_token=xxx"],
                            ["secret", "加签密钥（可留空）", "SECxxxx"]]},
    "serverchan": {"label": "Server酱（微信推送）", "hint": "sct.ftqq.com 登录后拿 SendKey，消息会推到你的微信服务号",
                   "fields": [["sendkey", "SendKey", "SCTxxxxxx"]]},
    "pushplus": {"label": "PushPlus（微信推送）", "hint": "pushplus.plus 微信扫码登录，复制 token",
                 "fields": [["token", "Token", "xxxxxxxxxxxxxxxx"]]},
    "telegram": {"label": "Telegram Bot", "hint": "找 @BotFather 建机器人拿 token，再找 @userinfobot 拿自己的 chat_id",
                 "fields": [["token", "Bot Token", "123456:ABC-DEF..."], ["chat_id", "Chat ID", "123456789"]]},
    "bark": {"label": "Bark（iOS 推送）", "hint": "Bark App 里复制的那串地址，形如 https://api.day.app/你的key",
             "fields": [["url", "Bark 地址", "https://api.day.app/xxxxxx"]]},
    "ntfy": {"label": "ntfy（自建/公共推送）", "hint": "服务器地址 + 频道名；手机装 ntfy App 订阅同名频道",
             "fields": [["url", "服务器地址", "https://ntfy.sh"], ["topic", "频道名", "syncark"]]},
    "gotify": {"label": "Gotify（自建推送）", "hint": "自建 Gotify 的地址和应用 token",
               "fields": [["url", "服务器地址", "https://push.example.com"], ["token", "应用 Token", "A.xxxxxx"]]},
    "generic": {"label": "通用 Webhook（自定义）", "hint": "POST 一段 JSON：{\"text\": \"消息内容\"}，适合接自己的服务",
                "fields": [["url", "地址", "http://192.168.1.10:8080/hook"]]},
}


# 各平台的单条消息上限（字符数；企业微信按字节算，单独处理）。
# 超了平台会整条退回，所以宁可截断加省略号，也别让通知发不出去。
CHANNEL_LIMITS = {
    "wecom": 2000,        # 2048 字节，中文按 3 字节算，留点余量
    "dingtalk": 18000,    # 20000 字符
    "feishu": 20000,
    "telegram": 3900,     # 4096 字符
    "serverchan": 30000,  # 32KB
    "pushplus": 18000,
    "gotify": 30000,
    "ntfy": 4000,
    "bark": 3000,
    "generic": 20000,
}


def _clip(text, limit, by_bytes=False):
    """把消息裁到平台能收下的长度，末尾标一下被截断了。"""
    if not limit:
        return text
    if by_bytes:
        raw = text.encode("utf-8")
        if len(raw) <= limit:
            return text
        return raw[:max(0, limit - 3)].decode("utf-8", "ignore") + "…"
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 1)] + "…"


def _notify_format(ch=None):
    """单个渠道可以自己选格式；没选（空）就跟随设置里的全局开关。"""
    if ch:
        f = (ch.get("params") or {}).get("format")
        if f in ("text", "markdown"):
            return f
    return (cfg.get("notify") or {}).get("format") or "text"


def _md_color(head):
    """按消息首行的语义挑个颜色：成功绿、失败橙红、途中灰。"""
    if "❌" in head or "失败" in head or "异常" in head:
        return "warning"
    if "🔄" in head or "开始" in head:
        return "comment"
    if "⏸" in head or "等待" in head or "离线" in head or "⚠" in head:
        return "warning"
    return "info"


def _notify_kind(text):
    """这条消息是成功、失败还是过程提示，用来决定颜色和优先级。"""
    head = (text.splitlines() or [""])[0]
    if "❌" in head or "失败" in head or "异常" in head:
        return "fail"
    if "🔄" in head or "开始" in head:
        return "info"
    if "⏸" in head or "等待" in head or "离线" in head or "⚠" in head:
        return "warn"
    return "ok"


def _esc_md(s):
    """正文里的 < & 会被 markdown/HTML 当成标签，转义掉，显示时还是原字符。"""
    return str(s).replace("&", "&amp;").replace("<", "&lt;")


def _plain_md(text):
    """通用 markdown：首行加粗，其余做成列表。给 Server酱 / ntfy / Gotify 用。"""
    lines = [l.rstrip() for l in text.splitlines() if l.strip()]
    if not lines:
        return text
    return "**" + _esc_md(lines[0].strip()) + "**\n\n" + "\n".join(f"- {_esc_md(l)}" for l in lines[1:])


def _feishu_card(text, title):
    """飞书 interactive 卡片：顶栏按结果染色（绿/红/橙/灰），正文用 lark_md。

    post 富文本没有颜色，卡片有 header.template，一眼就能看出这轮成没成。
    """
    lines = [l.rstrip() for l in text.splitlines()]
    head = (lines[0].strip() if lines else "") or title
    rest = [l for l in lines[1:] if l.strip()]
    tpl = {"ok": "green", "fail": "red", "warn": "orange", "info": "grey"}.get(_notify_kind(text), "blue")
    elements = []
    if rest:
        elements.append({"tag": "div",
                         "text": {"tag": "lark_md", "content": "\n".join(_esc_md(l) for l in rest)}})
    elements.append({"tag": "note",
                     "elements": [{"tag": "plain_text", "content": time.strftime("%Y-%m-%d %H:%M:%S")}]})
    return {"msg_type": "interactive",
            "card": {"config": {"wide_screen_mode": True},
                     "header": {"template": tpl,
                                "title": {"tag": "plain_text", "content": _clip(head, 60)}},
                     "elements": elements}}


def _tg_html(text):
    """Telegram 的 HTML 模式：首行加粗，特殊字符要转义，否则会被当成标签。"""
    import html as _html
    lines = [l.rstrip() for l in text.splitlines()]
    if not lines:
        return _html.escape(text)
    out = ["<b>" + _html.escape(lines[0].strip()) + "</b>"]
    out.extend(_html.escape(l) for l in lines[1:] if l.strip())
    return "\n".join(out)


def _pushplus_html(text):
    """PushPlus 本来就是 html 模板，干脆带上颜色。"""
    import html as _html
    colors = {"ok": "#2b8a3e", "fail": "#c92a2a", "warn": "#e8590c", "info": "#495057"}
    lines = [l.rstrip() for l in text.splitlines()]
    if not lines:
        return text.replace("\n", "<br>")
    head = lines[0].strip()
    c = colors.get(_notify_kind(text), "#222")
    out = [f'<div style="font-weight:600;font-size:15px;color:{c}">{_html.escape(head)}</div>']
    for l in lines[1:]:
        if l.strip():
            out.append(f'<div style="margin-top:4px;color:#333">{_html.escape(l)}</div>')
    return "".join(out)


def _wecom_markdown(text):
    """企业微信 markdown：首行加粗上色，其余每行做成引用，手机上更好扫。"""
    lines = [l.rstrip() for l in text.splitlines()]
    if not lines:
        return text
    head = lines[0].strip()
    rest = [l for l in lines[1:] if l.strip()]
    out = [f'**<font color="{_md_color(head)}">{_esc_md(head)}</font>**']
    if rest:
        out.append("")
        out.extend(f"> {_esc_md(l)}" for l in rest)
    return "\n".join(out)


def _dingtalk_markdown(text):
    """钉钉 markdown 不支持 font color，用三级标题 + 列表来分层。"""
    lines = [l.rstrip() for l in text.splitlines()]
    if not lines:
        return text
    head = lines[0].strip()
    rest = [l for l in lines[1:] if l.strip()]
    out = [f"### {_esc_md(head)}"]
    out.extend(f"- {_esc_md(l)}" for l in rest)
    return "\n".join(out)


def _channel_request(ch, text, title="同舟 SyncArk"):
    """把一条消息翻译成各平台要的请求。返回 (url, data, headers, method)。"""
    t = ch.get("type")
    p = ch.get("params") or {}

    def fmt():
        return _notify_format(ch)
    j = {"Content-Type": "application/json"}

    def body(obj):
        return json.dumps(obj, ensure_ascii=False).encode()

    if t == "wecom":
        key = str(p.get("key", "")).strip()
        url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key}"
        if fmt() == "markdown":
            # markdown 的上限是 4096 字节，比 text 的 2048 松一倍
            return (url, body({"msgtype": "markdown",
                               "markdown": {"content": _clip(_wecom_markdown(text), 4096, by_bytes=True)}}),
                    j, "POST")
        return (url, body({"msgtype": "text",
                           "text": {"content": _clip(text, 2048, by_bytes=True)}}), j, "POST")
    if t == "feishu":
        url = str(p.get("webhook", "")).strip()
        if fmt() == "markdown":
            return (url, body(_feishu_card(_clip(text, CHANNEL_LIMITS["feishu"]), title)), j, "POST")
        return (url, body({"msg_type": "text",
                           "content": {"text": _clip(text, CHANNEL_LIMITS["feishu"])}}), j, "POST")
    if t == "dingtalk":
        url = str(p.get("webhook", "")).strip()
        secret = str(p.get("secret", "")).strip()
        if secret:
            import base64
            import hashlib
            import hmac
            ts = str(int(time.time() * 1000))
            sign = base64.b64encode(hmac.new(secret.encode(), f"{ts}\n{secret}".encode(),
                                             hashlib.sha256).digest())
            # 有人复制的是不带 access_token 的半截地址，这时得用 ? 起头，不能直接接 &
            sep = "&" if "?" in url else "?"
            url += f"{sep}timestamp={ts}&sign={urllib.parse.quote_plus(sign)}"
        if fmt() == "markdown":
            md = _dingtalk_markdown(text)
            return url, body({"msgtype": "markdown",
                              "markdown": {"title": title,
                                           "text": _clip(md, CHANNEL_LIMITS["dingtalk"])}}), j, "POST"
        return url, body({"msgtype": "text",
                          "text": {"content": _clip(text, CHANNEL_LIMITS["dingtalk"])}}), j, "POST"
    if t == "serverchan":
        key = str(p.get("sendkey", "")).strip()
        return (f"https://sctapi.ftqq.com/{key}.send",
                urllib.parse.urlencode({"title": title,
                                        "desp": _clip(_plain_md(text) if fmt() == "markdown" else text,
                                                      CHANNEL_LIMITS["serverchan"])}).encode(),
                {"Content-Type": "application/x-www-form-urlencoded"}, "POST")
    if t == "pushplus":
        return ("https://www.pushplus.plus/send",
                body({"token": str(p.get("token", "")).strip(), "title": title,
                      "content": _clip(_pushplus_html(text) if fmt() == "markdown"
                                       else _esc_md(text).replace("\n", "<br>"), CHANNEL_LIMITS["pushplus"]),
                      "template": "html"}), j, "POST")
    if t == "telegram":
        url = f"https://api.telegram.org/bot{str(p.get('token', '')).strip()}/sendMessage"
        if fmt() == "markdown":
            return (url, body({"chat_id": str(p.get("chat_id", "")).strip(),
                               "text": _clip(_tg_html(text), CHANNEL_LIMITS["telegram"]),
                               "parse_mode": "HTML"}), j, "POST")
        return (url, body({"chat_id": str(p.get("chat_id", "")).strip(),
                           "text": _clip(text, CHANNEL_LIMITS["telegram"])}), j, "POST")
    if t == "bark":
        base = str(p.get("url", "")).strip().rstrip("/")
        # 以前是把标题和正文拼在路径里，正文一出现 / 就被当成路径分隔符，直接 404；
        # 改成 POST 到 base，内容放 body。
        payload = {"title": title, "body": _clip(text, CHANNEL_LIMITS["bark"]), "group": "SyncArk"}
        if fmt() == "markdown":
            # Bark 没有富文本，但能让失败消息穿透专注模式，先响起来
            payload["level"] = "timeSensitive" if _notify_kind(text) == "fail" else "active"
        return (base, body(payload), j, "POST")
    if t == "ntfy":
        base = str(p.get("url", "https://ntfy.sh")).strip().rstrip("/")
        topic = str(p.get("topic", "")).strip()
        # 用 JSON publish：标题里的中文走 body，不用再往 HTTP 头里塞 UTF-8
        md = fmt() == "markdown"
        return (base, body({"topic": topic, "title": title,
                            "message": _clip(_plain_md(text) if md else text, CHANNEL_LIMITS["ntfy"]),
                            "priority": 5 if (md and _notify_kind(text) == "fail") else 3}), j, "POST")
    if t == "gotify":
        base = str(p.get("url", "")).strip().rstrip("/")
        return (f"{base}/message?token={str(p.get('token', '')).strip()}",
                body({"title": title,
                      "message": _clip(_plain_md(text) if fmt() == "markdown" else text,
                                       CHANNEL_LIMITS["gotify"]),
                      "priority": 7 if (fmt() == "markdown" and _notify_kind(text) == "fail") else 5,
                      **({"extras": {"client::display": {"contentType": "text/markdown"}}}
                         if fmt() == "markdown" else {})}), j, "POST")
    return (str(p.get("url", "")).strip(),
            body({"text": _clip(text, CHANNEL_LIMITS["generic"])}), j, "POST")


def _channel_err_text(raw):
    """平台把原因写在 body 里，尽量把它翻出来，比 "HTTP 400" 有用。"""
    try:
        j = json.loads(raw)
        if isinstance(j, dict):
            for k in ("message", "errmsg", "msg", "error", "description", "info", "detail"):
                v = j.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()[:120]
    except Exception:
        pass
    return ""


def _channel_http_hint(code):
    return {
        400: "请求格式不对，检查地址和参数",
        401: "没有权限，Key / Token 可能不对",
        403: "被拒绝了，检查 Key / Token 或机器人是否被移除",
        404: "地址不对，Webhook 路径可能少了一段",
        413: "内容太长，被平台拒收",
        429: "发得太频繁，被平台限流了",
        500: "平台自己出错了，晚点再试",
    }.get(code, "")


def send_to_channel(ch, text, title="同舟 SyncArk"):
    url, data, headers, method = _channel_request(ch, text, title)
    if not url:
        return False, "地址没填"
    try:
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read().decode("utf-8", "ignore")
        try:
            resp = json.loads(raw)
            if isinstance(resp, dict):
                code = resp.get("errcode", resp.get("code", resp.get("status", 0)))
                if str(code) not in ("0", "200", "None") and resp.get("ok") is not True:
                    return False, f"平台返回 {code}：{raw[:120]}"
        except Exception:
            pass
        return True, ""
    except urllib.error.HTTPError as e:
        # 平台喜欢用 4xx 把原因写在 body 里，光看 "HTTP Error 403" 没法排查
        try:
            raw = e.read().decode("utf-8", "ignore")
        except Exception:
            raw = ""
        why = _channel_err_text(raw)
        if why:
            return False, f"HTTP {e.code}：{why}"
        hint = _channel_http_hint(e.code)
        return False, f"HTTP {e.code}{('：' + hint) if hint else ''}{('｜' + raw[:120]) if raw else ''}"
    except Exception as e:
        msg = str(e)
        if "Connection refused" in msg or "Errno 111" in msg:
            msg = "连不上这个地址：端口没开，或者地址写错了"
        elif "Name or service not known" in msg or "nodename nor servname" in msg:
            msg = "解析不了这个域名"
        elif "timed out" in msg.lower():
            msg = "等太久没回应，对方可能不通或在墙外"
        return False, msg[:160]


def notify_channels():
    n = cfg.get("notify") or {}
    # 老版本存下来的渠道可能 id 是空的（新建时前端传了空字符串），补上并落盘，
    # 否则列表里能看见、点编辑却打不开、测试也发不出去
    fixed = False
    for c in (n.get("channels") or []):
        if isinstance(c, dict) and not c.get("id"):
            c["id"] = new_id("ch")
            fixed = True
    if fixed:
        try:
            with cfg_lock:
                save_config()
        except Exception:
            pass
    chans = [c for c in (n.get("channels") or []) if c.get("enabled", True)]
    if not chans and str(n.get("webhook", "")).strip():
        old = str(n["webhook"]).strip()
        chans = [{"id": "legacy", "type": "feishu" if "feishu" in old or "larksuite" in old else "generic",
                  "name": "默认", "enabled": True, "params": {"webhook": old} if "hook/=" in old or "feishu" in old else {"url": old}}]
    return chans


_NOTIFY_GUARD = {"key_at": {}, "hour_at": 0.0, "hour_n": 0}


def notify_guard_ok(text):
    """同类通知别刷屏。

    真机踩过：群晖关机那 20 分钟，企业微信每 30-40 秒被推一条「对端离线」，
    一晚上几十条。改成同样的内容 30 分钟内只发一次，且一小时最多 12 条。
    """
    n = cfg.get("notify") or {}
    try:
        win = max(1, int(n.get("dedupe_min") or 30)) * 60
    except Exception:
        win = 1800
    try:
        cap = max(1, int(n.get("hour_cap") or 12))
    except Exception:
        cap = 12
    now = time.time()
    key = "\n".join((text or "").strip().splitlines()[:2])[:200]
    if now - _NOTIFY_GUARD["key_at"].get(key, 0.0) < win:
        log_line("system", "同类通知刚发过，这次跳过（防刷屏）")
        return False
    if now - _NOTIFY_GUARD["hour_at"] > 3600:
        _NOTIFY_GUARD["hour_at"] = now
        _NOTIFY_GUARD["hour_n"] = 0
    if _NOTIFY_GUARD["hour_n"] >= cap:
        log_line("system", "一小时内的通知已达上限，这条先压住（防刷屏）")
        return False
    if len(_NOTIFY_GUARD["key_at"]) > 500:
        _NOTIFY_GUARD["key_at"] = {k: v for k, v in _NOTIFY_GUARD["key_at"].items() if now - v < win}
    _NOTIFY_GUARD["key_at"][key] = now
    _NOTIFY_GUARD["hour_n"] += 1
    return True


def send_notify(text, title="同舟 SyncArk"):
    n = cfg.get("notify") or {}
    if not n.get("enabled"):
        return False
    chans = notify_channels()
    if not chans:
        return False
    if not notify_guard_ok(text):
        return False
    ok_any = False
    for ch in chans:
        ok, err = send_to_channel(ch, text, title)
        name = ch.get("name") or CHANNEL_TYPES.get(ch.get("type"), {}).get("label", ch.get("type"))
        if ok:
            ok_any = True
            log_line("system", f"通知已发送：{name}")
        else:
            log_line("system", f"通知发送失败（{name}）：{err}")
    if ok_any:
        try:
            with cfg_lock:
                cfg.setdefault("notify", {})["last_sent"] = time.time()
                cfg["notify"]["last_sent_text"] = text.splitlines()[0][:60]
                save_config()
        except Exception:
            pass
    return ok_any


# ---------------------------------------------------------------- 登录鉴权
AUTH_COOKIE = "lansync_sid"
AUTH_DAYS = 30
AUTH_DISABLED = os.environ.get("DISABLE_AUTH", "").strip() in ("1", "true", "yes", "on")


def _pw_hash(password: str, salt: str = "") -> tuple:
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120000).hex()
    return salt, h


def auth_on() -> bool:
    return (not AUTH_DISABLED) and bool((cfg.get("auth") or {}).get("enabled"))


def _sessions() -> dict:
    a = cfg.setdefault("auth", {})
    return a.setdefault("sessions", {})


def new_session(days: int = AUTH_DAYS) -> str:
    tok = secrets.token_urlsafe(32)
    with cfg_lock:
        ses = _sessions()
        now = time.time()
        for k in [k for k, v in ses.items() if v < now]:
            ses.pop(k, None)
        ses[tok] = now + days * 86400
        save_config()
    return tok


def drop_session(tok: str):
    if not tok:
        return
    with cfg_lock:
        _sessions().pop(tok, None)
        save_config()


def check_password(user: str, password: str) -> bool:
    a = cfg.get("auth") or {}
    if not a.get("hash"):
        return False
    if user and a.get("user") and user != a["user"]:
        return False
    _, h = _pw_hash(password, a.get("salt", ""))
    return secrets.compare_digest(h, a["hash"])


# ---------------------------------------------------------------- 同步
ARCHIVE_NAME = ".lan-sync-archive"

# 下载器写盘中的半截文件后缀。同步时默认跳过：否则一边还在下载，另一边已经把
# 半截文件搬走并当成"完整文件"用，而且下一轮还会反复重传。
TEMP_PATTERNS = [
    "*.!qB", "*.!qB.*", "*.!ut", "*.!ut.*",      # qBittorrent / uTorrent
    "*.part", "*.part.*",                         # Transmission / Deluge / 各类 .part
    "*.partial", "*.aria2", "*.crdownload",       # aria2 / 浏览器
    "*.downloading", "*.dl_tmp",                  # 群晖 Download Station / 迅雷
    "*.tmp", "*.temp",
]
DEFAULT_SKIP_TEMP = True

# NAS / 系统自己长的目录，跟着同步只会把对方也塞满一堆缩略图和回收站。
# 群晖每个目录都有 @eaDir，飞牛有 #recycle，Windows 有 System Volume Information。
SYSJUNK_PATTERNS = [
    "@eaDir", "@EA-DIR", "#recycle", "@Recycle", ".@__thumb",
    ".DS_Store", "Thumbs.db", "desktop.ini",
    "System Volume Information", "$RECYCLE.BIN", ".Trash-*", ".Trashes",
]
DEFAULT_SKIP_SYSJUNK = True
# 已经压过的类型，开压缩时跳过（rsync 默认列表里没有 mkv 这些）
SKIP_COMPRESS_EXTS = [
    "mkv", "mp4", "m4v", "avi", "mov", "wmv", "flv", "ts", "m2ts", "rmvb",
    "iso", "zip", "rar", "7z", "gz", "bz2", "xz", "zst",
    "jpg", "jpeg", "png", "gif", "webp", "heic",
    "mp3", "flac", "aac", "m4a", "ogg", "opus",
]
ARCHIVE_KEEP_DAYS = int(os.environ.get("ARCHIVE_KEEP_DAYS", "7"))
DIRECTIONS = ("push", "pull", "both")


def _bw_value(v):
    """把界面填的限速翻成 rsync 认的写法。

    纯数字按 KB/s（老行为），也接受 100K / 10M / 1G 这类写法；
    rsync 的 --bwlimit 支持 K/M/G 后缀，rclone 也认，所以两家共用一份。
    解析不了就抛中文提示——以前这里直接 int() 会抛 "invalid literal for int()"，
    用户看到的是异常栈，根本不知道自己填错了。
    """
    s = str(v or "").strip().lower().replace("/s", "")
    if not s:
        return ""
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([kmg]?)(?:b)?$", s)
    if not m:
        raise RuntimeError(f"限速「{v}」看不懂：填 500 表示 500KB/s，也可以写 10M、1G")
    num, unit = m.group(1), m.group(2).upper()
    return f"{num}{unit}" if unit else num


def exclude_patterns(task):
    """任务的排除规则（rsync 和 Windows 内置引擎共用，保证两边一致）。"""
    pats = [".rsync-partial", ARCHIVE_NAME]
    if task.get("skip_temp", DEFAULT_SKIP_TEMP):
        pats += list(TEMP_PATTERNS)
        for pat in str(task.get("temp_patterns", "")).replace(",", " ").split():
            pats.append(pat if any(c in pat for c in "*?") else f"*{pat}")
    if task.get("skip_sysjunk", DEFAULT_SKIP_SYSJUNK):
        pats += list(SYSJUNK_PATTERNS)
    pats += split_excludes(task.get("excludes", ""))
    return pats


_TRUST_SENDER_CACHE = {}


def rsync_trust_sender_ok():
    """本机 rsync 支不支持 --trust-sender（3.2.5 起才有）。只探测一次。"""
    if "ok" in _TRUST_SENDER_CACHE:
        return _TRUST_SENDER_CACHE["ok"]
    ok = False
    try:
        out = subprocess.run([RSYNC_BIN, "--version"], capture_output=True, text=True,
                             timeout=10).stdout or ""
        m = re.search(r"version\s+(\d+)\.(\d+)\.(\d+)", out)
        if m:
            ok = tuple(int(x) for x in m.groups()) >= (3, 2, 5)
    except Exception:
        ok = False
    _TRUST_SENDER_CACHE["ok"] = ok
    return ok


def _opts(task):
    o = [RSYNC_BIN, "-a", "--numeric-ids", "--human-readable", "--stats", "--modify-window=2"]
    # 局域网里整文件传比算增量快得多：rsync 默认要两边一起滚校验块，CPU 全耗在这上面，
    # 而我们这儿大头是「新文件」「整个换掉」的情况，增量算法白算。公网/低带宽照旧。
    if cfg.get("whole_file", True):
        o.append("--whole-file")
    # 大文件走高速链路时，默认 64K 级的读写缓冲会把时间全花在系统调用上；
    # 4MB 收发缓冲实测能把千兆压到线速、2.5G 也更稳（内存开销可忽略）。
    # 直接写目标文件，不落 .tmp 再改名：大文件少一遍写放大（HDD 上尤其明显）。
    # 代价是传输中断时目标上留的是半截文件，靠 --partial 之外没有兜底，所以默认关。
    if cfg.get("rsync_inplace", False):
        o.append("--inplace")
    _sb = int(cfg.get("sock_buf_kb", 4096) or 0)
    if _sb >= 64:
        o.append(f"--sockopts=SO_SNDBUF={_sb * 1024},SO_RCVBUF={_sb * 1024}")
    # 逐字节比对：FAT32/exFAT 这类盘时间戳只有 2 秒精度，常出现"大小一样、时间差两秒"
    # 被当成变化反复重传，或者反过来该传的被判成没变。打开后改按内容校验，慢但准。
    if task.get("checksum"):
        o.append("--checksum")
    # 历史明细：让 rsync 报出每个变更项（>f 传输 / *deleting 删除），只影响输出不影响行为
    if task.get("hist_files"):
        o += ["--itemize-changes", "--out-format=%i|%n"]
    # 断点续传：--partial 只在"整次运行被打断"时保留半截文件，且留在目标目录里跟正常文件混着；
    # --partial-dir 把半截文件放进独立的 .rsync-partial 目录，下一轮能精确接着上次的字节继续传。
    # 局域网里差别不大，跨公网/易断链路才有意义，所以默认关。
    if task.get("resume"):
        o += ["--partial-dir=.rsync-partial"]
    else:
        o.append("--partial")
    # 进度条：任务级三态（空 = 跟随全局）
    pv = task.get("progress") or ""
    use_progress = (pv == "on") or (pv != "off" and cfg.get("progress_enabled", True))
    if use_progress:
        # flist2 让"数文件"这一步也吐进度。公网上目录树大时，这一步光靠延迟就能磨几分钟，
        # 没有它界面就是干等着 0%。
        o += ["--info=progress2,flist2", "--no-inc-recursive"]
    # 传输压缩：公网上行是瓶颈时有用；视频这类已经压过的靠 skip-compress 跳过，免得白烧 CPU
    comp = task.get("compress") or ""
    if comp == "on":
        o.append("--compress")
    elif comp == "smart":
        o += ["--compress", "--skip-compress=" + ",".join(SKIP_COMPRESS_EXTS)]
    _bw = _bw_value(task.get("bwlimit"))
    if _bw:
        o.append(f"--bwlimit={_bw}")
    for pat in exclude_patterns(task):
        o.append(f"--exclude={pat}")
    o += str(task.get("extra", "")).split()
    return o


def rp(p):
    """给 rsync 用的本机路径写法：Windows 上反斜杠会被当成转义符吃掉。"""
    return plat.rsync_path(p) if plat else str(p)


def build_commands(task, peer):
    """按任务的方向生成一到两条 rsync 命令。

    peer 为 None 表示本机内部搬运（源和目标都在本机，不过网络）
    push —— 本机推到对方，可选 --delete（对方严格镜像本机）
    pull —— 从对方拉回本机，可选 --delete（本机严格镜像对方）
    both —— 双向合并：强制关掉 --delete，加 --update（新版本优先），
            被覆盖的一方自动留档到 .lan-sync-archive/<时间戳>/
    """
    src = task["src"].rstrip("/")
    dst = (task.get("dst") or task["src"]).rstrip("/")
    direction = task.get("direction", "push")
    # 双向冲突策略：newer=两边都跑一趟较新者优先；local/remote=只朝一个方向覆盖，
    # 相当于把「双向」降级成带留档的单向镜像，免得两头互相覆盖。
    policy = (task.get("both_policy") or "newer") if direction == "both" else "newer"
    eff = {"local": "push", "remote": "pull"}.get(policy, direction) if direction == "both" else direction
    local = peer is None
    peer_src = bool(task.get("src_remote"))   # 源在对端（「从另一台设备来」那种任务）
    ssh_cmd = "" if local else " ".join(ssh_prefix(peer))
    stamp = time.strftime("%Y-%m-%d_%H%M%S")
    cmds = []
    who = "本机" if local else peer["name"]

    if peer_src:
        # 双向冲突策略：以本机为准 = 本机覆盖对端（回传一趟）；以对端为准 = 只取回
        if eff == "both":
            _pol = task.get("both_policy") or "newer"
            if _pol == "local":
                eff = "pushback"
            elif _pol == "remote":
                eff = "pull"
        if eff == "push":
            eff = "pushback"      # 源在对端时，"推送"只能是本机覆盖对端
        if eff == "pushback":
            o = _opts(task)
            if task.get("delete"):
                o.append("--delete")
            o += ["--backup", f"--backup-dir={ARCHIVE_NAME}/{stamp}"]
            cmds.append((f"覆盖 {who}:{src}（以本机为准）",
                         o + ["-e", ssh_cmd, f"{rp(dst)}/", f"{SYNC_USER}@{peer['host']}:{src}/"]))
            if IS_WIN:
                return [(label, None) for label, _ in cmds]
            return cmds
    if peer_src and eff in ("pull", "both"):
        # 源在对端：先取回来；双向就再回传一趟。src 始终是对端那条路径，dst 始终是本机。
        o = _opts(task)
        if eff == "pull" and task.get("delete"):
            o.append("--delete")
        o += (["--update", "--backup", f"--backup-dir={rp(dst)}/{ARCHIVE_NAME}/{stamp}"] if eff == "both"
              else (["--backup", f"--backup-dir={rp(dst)}/{ARCHIVE_NAME}/{stamp}"] if task.get("keep_versions") else []))
        _to_disk2 = (task.get("dst_kind") or "") == "removable"
        cmds.append((f"收进盘 {who}:{src} → {dst}" if _to_disk2 else f"拉取 {who}:{src} → 本机 {dst}",
                     o + ["-e", ssh_cmd, f"{SYNC_USER}@{peer['host']}:{src}/", f"{rp(dst)}/"]))
        if eff == "both":
            o2 = _opts(task) + ["--update", "--backup", f"--backup-dir={ARCHIVE_NAME}/{stamp}"]
            cmds.append((f"回传 本机 {dst} → {who}:{src}",
                         o2 + ["-e", ssh_cmd, f"{rp(dst)}/", f"{SYNC_USER}@{peer['host']}:{src}/"]))
        if IS_WIN:
            return [(label, None) for label, _ in cmds]
        return cmds

    if eff in ("push", "both"):
        o = _opts(task)
        if eff == "push" and task.get("delete"):
            o.append("--delete")
        if eff == "both":
            o += ["--update", "--backup", f"--backup-dir={ARCHIVE_NAME}/{stamp}"]
        elif task.get("keep_versions"):
            o += ["--backup", f"--backup-dir={ARCHIVE_NAME}/{stamp}"]
        _to_disk = (task.get("dst_kind") or "") == "removable"
        label = (f"搬运 {src} → {dst}" if task.get("src_kind") == "removable"
                 else (f"拷进盘 {src} → {dst}" if _to_disk else f"推送 {src} → {dst}")) if local else f"推送 {src} → {who}:{dst}"
        if local:
            cmds.append((label, o + [f"{rp(src)}/", f"{rp(dst)}/"]))
        else:
            cmds.append((label, o + ["-e", ssh_cmd, f"{src}/", f"{SYNC_USER}@{peer['host']}:{dst}/"]))

    if eff == "pull":
        # 1.3.3 起统一成"src 永远是源、dst 永远是目标"：拉取时源在对端，
        # 之前这里是反的（拿 dst 当对端源），和界面标签对不上，真机上拉取一直跑不通。
        o = _opts(task)
        if local:
            # 本机内部的"取回"：把目标目录的东西搬回源目录，等价于反向搬运
            if task.get("delete"):
                o.append("--delete")
            if task.get("keep_versions"):
                o += ["--backup", f"--backup-dir={rp(src)}/{ARCHIVE_NAME}/{stamp}"]
            cmds.append((f"取回 {dst} → {src}", o + [f"{rp(dst)}/", f"{rp(src)}/"]))
        else:
            if task.get("delete"):
                o.append("--delete")
            if task.get("keep_versions"):
                o += ["--backup", f"--backup-dir={rp(dst)}/{ARCHIVE_NAME}/{stamp}"]
            cmds.append((f"拉取 {peer['name']}:{src} → 本机 {dst}",
                         o + ["-e", ssh_cmd, f"{SYNC_USER}@{peer['host']}:{src}/", f"{rp(dst)}/"]))

    elif eff == "both":
        # 双向的第二趟：把对端 dst 上的改动并回本机 src
        o = _opts(task)
        o += ["--update", "--backup", f"--backup-dir={rp(src)}/{ARCHIVE_NAME}/{stamp}"]
        if local:
            cmds.append((f"合并回来 {dst} → {src}", o + [f"{rp(dst)}/", f"{rp(src)}/"]))
        else:
            cmds.append((f"回传 {peer['name']}:{dst} → {src}",
                         o + ["-e", ssh_cmd, f"{SYNC_USER}@{peer['host']}:{dst}/", f"{rp(src)}/"]))

    if IS_WIN:
        return [(label, None) for label, _ in cmds]
    return cmds


def _conflict_scan(task, peer):
    """双向任务先空跑两趟，找出「两边都改过」的文件。只扫不传，最多各扫 2 分钟。

    返回路径列表；None 表示没扫成（超时 / rsync 不认参数），调用方别当"没有冲突"。
    """
    base = [RSYNC_BIN, "-a", "--numeric-ids", "-n", "--itemize-changes",
            "--out-format=%i|%n", "--modify-window=2"]
    for pat in exclude_patterns(task):
        base.append("--exclude=" + pat)
    src = str(task.get("src") or "").rstrip("/")
    dst = str(task.get("dst") or task.get("src") or "").rstrip("/")
    if peer is not None and task.get("src_remote"):
        sshc0 = " ".join(ssh_prefix(peer))
        a = base + ["-e", sshc0, f"{SYNC_USER}@{peer['host']}:{src}/", dst + "/"]
        b = base + ["-e", sshc0, dst + "/", f"{SYNC_USER}@{peer['host']}:{src}/"]
    elif peer is None:
        a = base + [src + "/", dst + "/"]
        b = base + [dst + "/", src + "/"]
    else:
        sshc = " ".join(ssh_prefix(peer))
        a = base + ["-e", sshc, src + "/", f"{SYNC_USER}@{peer['host']}:{dst}/"]
        b = base + ["-e", sshc, f"{SYNC_USER}@{peer['host']}:{dst}/", src + "/"]

    def run(args):
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=120)
        except Exception:
            return None
        if r.returncode not in (0, 24):
            return None
        out = set()
        for ln in (r.stdout or "").splitlines():
            if "|" not in ln or ln.startswith("*deleting"):
                continue
            name = ln.split("|", 1)[1].strip()
            # 目录本身也会出现在 itemize 里（"./"、"sub/"），它们的时间变化不算内容冲突
            if name and not name.endswith("/") and name != ".":
                out.add(name)
        return out

    left, right = run(a), run(b)
    if left is None or right is None:
        return None
    return sorted(left & right)


def _hhmm(v):
    """把 2:5 / 02:05 这类写法统一成 HH:MM；不认识就留空（等于没限制）。"""
    m = re.match(r"^(\d{1,2}):(\d{1,2})$", str(v or "").strip())
    if not m:
        return ""
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return ""
    return f"{h:02d}:{mi:02d}"


def in_window(task, now=None):
    """定时窗口判断：起点晚于终点表示跨零点（比如 22:00–06:00）。没填就表示全天。"""
    frm = str(task.get("window_from") or "").strip()
    to = str(task.get("window_to") or "").strip()
    if not frm and not to:
        return True
    def minutes(v, default):
        m = re.match(r"^(\d{1,2}):(\d{2})$", v or "")
        return int(m.group(1)) * 60 + int(m.group(2)) if m else default
    cur = time.localtime(now or time.time())
    nowm = cur.tm_hour * 60 + cur.tm_min
    start = minutes(frm, 0)
    end = minutes(to, 24 * 60 - 1)
    if start == end:
        return True
    if start < end:
        return start <= nowm < end
    return nowm >= start or nowm < end


def prune_archive(path, keep_days=ARCHIVE_KEEP_DAYS):
    root = Path(path) / ARCHIVE_NAME
    if not root.is_dir():
        return
    cutoff = time.time() - keep_days * 86400
    for d in root.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                import shutil
                shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass


def prune_remote(peer, dst, keep_days=ARCHIVE_KEEP_DAYS):
    """顺手清掉对方那边过期的冲突留档。失败不影响主流程。"""
    if not _peer_has_shell(peer):
        return          # 对端只有 SFTP：没有 find/rm，留档就先不清理
    root = f"{dst.rstrip('/')}/{ARCHIVE_NAME}"
    try:
        subprocess.run(ssh_prefix(peer) + [
            f"{SYNC_USER}@{peer['host']}",
            f'find "{root}" -mindepth 1 -maxdepth 1 -type d -mtime +{keep_days} -exec rm -rf {{}} + 2>/dev/null; true'
        ], capture_output=True, timeout=30)
    except Exception:
        pass


PROGRESS_RE = re.compile(r"^\s*([\d,\.]+\s*[KMGT]?i?B?)?\s*(\d{1,3})%\s+([\d\.]+\s*[KMGT]?i?B/s)?", re.I)


def parse_progress(text):
    """把 rsync --info=progress2 / flist2 的一行解析成结构化进度。"""
    info = {}
    m = re.match(r"^([\d,]+) files? to consider$", text.strip())
    if m:
        info["considered"] = int(m.group(1).replace(",", ""))
        return info
    m = re.match(r"^([\d,]+) files?\.*\.*$", text.strip())
    if m:
        info["scanned"] = int(m.group(1).replace(",", ""))
        return info
    # 进度行的第一列是已传字节数（human-readable 打开时也常是 13,139,968 这种）
    m = re.match(r"^\s*([\d,]+)\s", text)
    if m:
        try:
            info["bytes"] = int(m.group(1).replace(",", ""))
        except Exception:
            pass
    m = re.search(r"(\d{1,3})%", text)
    if m:
        info["pct"] = min(100, int(m.group(1)))
    m = re.search(r"to-chk=(\d+)/(\d+)", text)
    if m:
        left, total = int(m.group(1)), int(m.group(2))
        info["files_total"] = total
        info["files_done"] = max(0, total - left)
    m = re.search(r"([\d\.]+\s*[KMGT]?i?B/s)", text)
    if m:
        info["speed"] = m.group(1).replace(" ", "")
    m = re.search(r"(\d+:\d{2}:\d{2})", text)
    if m:
        info["eta"] = m.group(1)
    return info


def run_streaming(args, on_line=None, on_progress=None, timeout=86400, key=None):
    """跑 rsync 并逐段读取输出；进度用 \r 刷新，必须自己切。"""
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if key:
        running_procs[key] = proc
    fd = proc.stdout.fileno()
    buf = b""
    lines = []
    deadline = time.time() + timeout
    while True:
        if time.time() > deadline:
            proc.kill()
            raise subprocess.TimeoutExpired(args, timeout)
        chunk = os.read(fd, 16384)
        if not chunk:
            break
        buf += chunk
        while True:
            i_cr, i_nl = buf.find(b"\r"), buf.find(b"\n")
            cand = [i for i in (i_cr, i_nl) if i >= 0]
            if not cand:
                break
            i = min(cand)
            seg, buf = buf[:i], buf[i + 1:]
            text = seg.decode("utf-8", "ignore").strip()
            if not text:
                continue
            if text.startswith("{"):
                # rclone 的 JSON 日志行：整行交给调用方解析，别当成 rsync 的进度条
                lines.append(text)
                if on_line:
                    on_line(text)
                continue
            if re.match(r"^[\d,]+ files?(\.*\.*| to consider)$", text) or \
                    ("%" in text and ("xfr" in text or "to-chk" in text or "B/s" in text)):
                if on_progress:
                    on_progress(parse_progress(text))
            else:
                lines.append(text)
                if on_line:
                    on_line(text)
    rc = proc.wait()
    if key:
        running_procs.pop(key, None)
    return rc, "\n".join(lines)


def run_multi_streams(shards, task_id, total_bytes, timeout=86400, log=None):
    """N 条 rsync 同时跑，进度按所有分片合计。

    单流在 J4125 这类机器上是被单核 CPU（校验 + 解密 + 落盘）卡住的，
    拆成几路各自一份 CPU 才吃得下千兆 / 2.5G 的带宽。
    返回 (code, out)：out 合成一段带总计的 rsync 统计，交给上层原有解析。
    """
    n = len(shards)
    per_bytes = {i: 0 for i in range(n)}
    per_files = {i: 0 for i in range(n)}
    codes, outs = {}, {}
    lock = threading.Lock()
    started = time.time()
    st = task_status.setdefault(task_id, {})

    def _on(i, info):
        with lock:
            if info.get("bytes") is not None:
                per_bytes[i] = info["bytes"]
            if info.get("files_done") is not None:
                per_files[i] = info["files_done"]
            tot = sum(per_bytes.values())
            el = max(time.time() - started, 0.001)
            pct = min(99, int(tot * 100 / total_bytes)) if total_bytes else 0
            st.update({"phase": "传输中（%d 路并行）" % n,
                       "pct": pct,
                       "bytes": tot,
                       "speed": f"{tot / el / 1048576:.1f}MB/s",
                       "eta": (f"{int((total_bytes - tot) / max(tot / el, 1))}s"
                               if tot else ""),
                       "files_done": sum(per_files.values()),
                       "updated": time.time(),
                       "elapsed": int(time.time() - float(st.get("started") or time.time()))})

    def _one(i, sh):
        key = f"{task_id}#{i}"
        try:
            code, out = run_streaming(sh["args"], on_progress=lambda info, _i=i: _on(_i, info),
                                      timeout=timeout, key=key)
        except Exception as e:
            code, out = 1, f"这一路出错：{e}"
        with lock:
            codes[i] = code
            outs[i] = out or ""

    threads = [threading.Thread(target=_one, args=(i, sh), daemon=True)
               for i, sh in enumerate(shards)]
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads):
        for t in threads:
            t.join(0.4)
        if task_id in cancel_requested:
            for i in range(n):
                pr = running_procs.get(f"{task_id}#{i}")
                if pr is not None:
                    try:
                        pr.kill()
                    except Exception:
                        pass

    files, size, code = 0, 0, 0
    for i in range(n):
        c = codes.get(i, 0)
        if c and not code:
            code = c
        f1, s1 = parse_stats(outs.get(i) or "")
        files += f1
        b = _size_bytes(s1)
        if b > 0:
            size += b
    if log:
        log(f"{n} 路合计：{files} 个文件 / {fmt_bytes(size)}")
    if code == 0:
        st.update({"pct": 100, "phase": "收尾中"})
    return code, (f"Number of regular files transferred: {files}\n"
                  f"Total transferred file size: {fmt_bytes(size)} bytes\n"
                  + "\n".join(outs.values()))


def parse_stats(out):
    files = re.search(r"Number of regular files transferred:\s*([\d,]+)", out)
    size = re.search(r"Total transferred file size:\s*([\d,\.]+\s*\w*)\s*bytes", out)
    return (int(files.group(1).replace(",", "")) if files else 0,
            size.group(1).strip() if size else "0")


def mark_failed(task, result, msg):
    """失败也要记一次时间，否则调度器会每 3 秒重试一遍，把日志刷满。"""
    try:
        with cfg_lock:
            task["last_run"] = time.time()
            task["last_result"] = result
            task["last_error"] = msg[:200]
            if result == "ok":
                task["last_kind"] = ""
            else:
                k, _h = _classify_ssh_error(msg or "")
                task["last_kind"] = k if k != "other" else ""
            save_config()
    except Exception:
        pass


def _size_bytes(s):
    """把 rsync 的 "0"/"0 bytes"/"1.20M"/"3,110" 都换算成字节数；认不出来返回 -1。"""
    m = re.match(r"^\s*([\d,]+(?:\.\d+)?)\s*([KMGTkmgt]?)", str(s or ""))
    if not m:
        return -1
    try:
        v = float(m.group(1).replace(",", ""))
    except Exception:
        return -1
    unit = (m.group(2) or "").upper()
    return v * {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[unit]


def fmt_bytes(n):
    """字节数 → 1.2G 这种（rsync 的统计也长这样，两个引擎统计口径统一）。"""
    n = float(n or 0)
    if n < 1024:
        return f"{int(n)}B"
    for unit, size in (("T", 1 << 40), ("G", 1 << 30), ("M", 1 << 20), ("K", 1 << 10)):
        if n >= size:
            return f"{n / size:.2f}{unit}"
    return f"{int(n)}B"


def _history_entries(tid, limit=600):
    p = history_path(tid)
    if not p.exists():
        return []
    out = []
    try:
        for line in p.read_text("utf-8").splitlines()[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    except Exception:
        pass
    return out


def _short_err(err, limit=90):
    """把 rsync / rclone 的长报错收成一句人话：先说人话，原始报错另起一行。

    以前是硬切 60 字，经常断在「rsync: [Re」这种地方，等于没说。
    """
    txt = str(err or "失败").replace("\r", "")
    raw = ""
    for sep in ("。原始报错：", "。原始报错:", "\n原始报错：", "\n原始报错:"):
        if sep in txt:
            txt, raw = txt.split(sep, 1)
            break
    txt = txt.strip()
    # 括号里的 rsync 编号太占地方，摘出来当备注
    m = re.search(r"^(.*?)（rsync[^）]*）\s*$", txt)
    if m and m.group(1).strip():
        txt = m.group(1).strip()
    if len(txt) > limit:
        cut = -1
        for i, ch in enumerate(txt[:limit]):
            if ch in "。；！？;!":
                cut = i
        txt = (txt[:cut + 1] if cut > limit * 0.4 else txt[:limit].rstrip() + "…")
    out = txt
    if raw:
        raw = raw.strip().replace("\n", " ")[:120]
        out += "\n    原始报错：" + raw
    return out


def build_digest(hours=24):
    """过去 N 小时的汇总，给「每天一条」用。只读历史，不碰任务。"""
    since = time.time() - hours * 3600
    runs = oks = bads = files = conflicts = 0
    size = 0
    fails = {}
    for t in cfg.get("tasks") or []:
        for e in _history_entries(t.get("id")):
            try:
                if float(e.get("t1") or 0) < since:
                    continue
            except Exception:
                continue
            runs += 1
            if e.get("ok"):
                oks += 1
            else:
                bads += 1
                key = t.get("name") or t.get("id")
                rec = fails.setdefault(key, {"n": 0, "err": ""})
                rec["n"] += 1
                rec["err"] = _short_err(e.get("error") or "失败")
            try:
                files += int(e.get("files") or 0)
            except Exception:
                pass
            size += _size_bytes(e.get("size") or "0")
            try:
                conflicts += int(e.get("conflict_count") or 0)
            except Exception:
                pass

    head = f"📊 同舟日报 · {time.strftime('%m-%d')}"
    if not runs:
        return f"{head}\n设备：{cfg.get('node_name')}\n过去 24 小时没有任务跑过。"
    body = (f"{head}\n设备：{cfg.get('node_name')}\n"
            f"过去 24 小时：{runs} 轮，成功 {oks}，失败 {bads}\n"
            f"传输：{files} 个文件 / {fmt_bytes(size)}")
    if conflicts:
        body += f"\n冲突：{conflicts} 个文件两边都改过（旧的已留档）"
    if fails:
        top = sorted(fails.items(), key=lambda kv: -kv[1]["n"])[:5]
        body += "\n失败："
        for k, v in top:
            body += f"\n· {k}（{v['n']} 次）{v['err']}"
    return body


def digest_loop():
    """每分钟看一眼到点没有；同一自然日只发一次。"""
    time.sleep(25)
    while True:
        try:
            g = (cfg.get("notify") or {}).get("digest") or {}
            if g.get("enabled"):
                now = time.localtime()
                hhmm = f"{now.tm_hour:02d}:{now.tm_min:02d}"
                today = time.strftime("%Y-%m-%d")
                if (g.get("at") or "09:00") == hhmm and (g.get("last_sent") or "") != today:
                    text = build_digest()
                    ok = send_notify(text, "同舟日报")
                    with cfg_lock:
                        cfg.setdefault("notify", {}).setdefault("digest", {})["last_sent"] = today
                        save_config()
                    log_line("system", "日报已发送" if ok else "日报没发出去：检查通知总开关和渠道")
        except Exception as e:
            log_line("system", f"日报出错：{e}")
        time.sleep(40)


def fmt_bytes_rate(bps):
    """把 字节/秒 变成 1.2MB/s 这种。慢链路上 kB/s 也该显示出来。"""
    bps = max(0.0, float(bps))
    for unit, size in (("GB/s", 1 << 30), ("MB/s", 1 << 20), ("kB/s", 1 << 10)):
        if bps >= size:
            return f"{bps / size:.1f}{unit}"
    return f"{bps:.0f}B/s"


def _classify_ssh_error(text):
    """把 ssh 的报错翻译成能直接照着做的提示。"""
    t = (text or "").lower()
    if "host key verification failed" in t or "identification has changed" in t:
        return ("hostkey", "对方的 SSH 主机指纹变了（通常是那台机器重装过容器或没挂载 /ssh 卷）。"
                           "在本机控制台点「重置对方指纹」再同步一次即可。")
    if "permission denied" in t:
        msg = ("密码/密钥被拒：对方没把本机公钥装进去，或者装进去了但没生效。"
               "先让对方重启一次容器（旧版本要重启才生效）；重启后还不行，就在「设备配对」里重新配一次。")
        if not ssh_dir_mounted():
            msg += (f"另外本机的 {SSH_DIR} 不是宿主机挂载点（多半挂成了 /root/.ssh 或漏写），"
                    "公钥容器一重启就丢，不修这个重新配对也没用。")
        return ("auth", msg)
    if "connection refused" in t:
        return ("refused", "端口能到但没人接。对方容器里的 sshd 没起来，或接收端被关掉了——"
                          "去对方控制台的「设置」确认接收端开着，或重启对方容器。")
    if "connection timed out" in t or "no route to host" in t or "unreachable" in t:
        return ("net", "网络层不通。两台机器不在同一局域网、对方关机或休眠了、或者对方 IP 变了。")
    if "connection closed" in t or "reset by peer" in t:
        return ("closed", "连接被断开，通常是对方 sshd 异常退出或端口被其它程序占用。")
    return ("other", "未知错误，看上面的原始报错。")


# rsync 退出码 → 用户能照着做的一句话。以前是把 `退出码 11` 直接甩给用户，
# 真机上一多半人卡在这儿：他们不知道 11 是"目标目录的上级不存在/没权限"。
RSYNC_CODES = {
    1: "rsync 语法或参数不对（一般是任务里填的自定义参数写错了）",
    2: "协议不兼容，两端 rsync 版本差太多",
    3: "两边目录树没对上，通常是对方中途改动了目录",
    5: "客户端启动失败，检查容器里的 rsync 是否正常",
    10: "传输中途连接断了（网络抖动或对方服务重启），会自动重试",
    11: "文件读写失败：目标目录的上级不存在、同步账号没写权限，或者目标盘满了",
    12: "和对方的 rsync 协议中断，通常是对方进程被杀的",
    13: "文件校验不一致，重跑一次一般就好",
    14: "文件校验不一致，重跑一次一般就好",
    20: "信号打断了这次同步（被手动停止或容器重启）",
    21: "对方返回了 rsync 不认识的错误",
    22: "rsync 内部错误，看上面的原始输出",
    23: "有部分文件没传成功（权限或路径问题），其余文件已经同步完",
    24: "传到一半源文件被删了（正在下载或正在移动的文件），跳过属正常",
    25: "有文件被限制不能删（--delete 撞上只读或占用）",
    26: "传到一半和对方的连接断了（网线松了、WiFi 掉线、对方重启或休眠）。"
        "已经传的部分留在断点，重跑会从断点接着传",
    30: "传输超时，对方没在规定时间里响应",
    35: "连不上对方，或者对方 sshd 没起",
}


def explain_code(code, engine="rsync", tail="", cloud_errors=0):
    """把退出码翻译成一句话；认不出来的保留原文，不编。"""
    code = int(code or 0)
    if engine == "rclone":
        if cloud_errors:
            return f"有 {cloud_errors} 个文件没传成功：{tail[:120]}" if tail else f"有 {cloud_errors} 个文件没传成功"
        return f"rclone 退出码 {code}" + (f"：{tail[:120]}" if tail else "")
    low = (tail or "").lower()
    if "no space left" in low or "disk quota exceeded" in low:
        return f"目标磁盘满了，写不进去了：清点东西再跑，或者把目标换到别的盘（rsync {code}）"
    if "permission denied" in low:
        return f"没有权限：目标目录的属主或权限挡住了同步账号（rsync {code}）。原始报错：{tail[:100]}"
    if "read-only file system" in low:
        return f"目标是只读的：这块盘被挂成只读了，或者 NAS 上那个共享设了只读（rsync {code}）"
    if "too many open files" in low:
        return f"打开的文件太多了：这台机器的文件句柄上限不够，同时传的东西少一点（rsync {code}）"
    hint = RSYNC_CODES.get(code)
    if hint:
        return f"{hint}（rsync {code}）" + (f"。原始报错：{tail[:100]}" if tail else "")
    return f"rsync 退出码 {code}" + (f"：{tail[:120]}" if tail else "")


def diagnose_task(task_id):
    with cfg_lock:
        task = next((t for t in cfg.get("tasks", []) if t["id"] == task_id), None)
        peer = next((p for p in cfg.get("peers", []) if p["id"] == task.get("peer_id")), None) if task else None
    if not task:
        return {"ok": False, "error": "任务不存在", "steps": []}
    if not peer:
        # 本机内部任务：没有对端可查，只检查两个目录
        src0 = task["src"].rstrip("/")
        dst0 = (task.get("dst") or "").rstrip("/")
        steps = [{"name": "源目录存在", "ok": Path(src0).is_dir(), "detail": src0, "fix": ""},
                 {"name": "目标目录存在", "ok": Path(dst0).is_dir() if dst0 else False, "detail": dst0 or "（没填）",
                  "fix": "目标目录不存在 rsync 会自动建，父目录权限得够"}]
        return {"ok": all(x["ok"] for x in steps), "error": "", "steps": steps}

    steps = []
    need_repair = {"v": False}
    http_unreachable = False

    def add(name, ok, detail="", fix=""):
        steps.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400], "fix": str(fix)[:300]})
        return ok

    src = task["src"].rstrip("/")
    dst = (task.get("dst") or task["src"]).rstrip("/")
    direction = task.get("direction", "push")

    # 先查本机：/ssh 没挂到数据目录时，后面的「密钥被拒」全是这个引起的
    # Windows 桌面版没有容器，密钥就放在本机目录里，这一项换一种说法。
    if IS_WIN:
        add("本机密钥目录可读写", os.access(str(SSH_DIR), os.W_OK) if SSH_DIR.exists() else False,
            f"{SSH_DIR}（Windows 原生版，密钥直接存本机，不涉及容器挂载）")
    else:
        add("本机公钥目录能持久保存", ssh_dir_mounted(),
            f"{SSH_DIR} 已由宿主机挂入" if ssh_dir_mounted()
            else f"{SSH_DIR} 是容器内部目录，公钥容器一重启就没了（配对显示的「成功」是假的）",
            "" if ssh_dir_mounted() else ssh_dir_mount_fix())
    add("本机目录存在", Path(src).is_dir(), src)

    host, port = peer["host"], int(peer.get("port", SSH_PORT))
    wp = int(peer.get("web_port") or WEB_PORT)
    base = f"http://{host}:{wp}"
    try:
        st = http_json(base + "/api/state", timeout=5)
        add("对端控制台可访问", True, f"版本 {st.get('version','?')} · {st.get('node_name','')}")
        names = [i.get("name") for i in (st.get("incoming") or [])]
        got = cfg.get("node_name") in names
        add("对端配对名单里有本机", got,
            "对端的「允许推数据到本机的设备」里有本机" if got
            else f"名单里没有这个名字（现有：{'、'.join(names) if names else '空'}）"
                 "——设备名会随容器重建而变，以公钥指纹为准")
        my_fp = key_fingerprint(pubkey())
        try:
            pf = http_json(base + "/api/keys/fps", {}, timeout=6)
            peer_fps = [k.get("fp") for k in (pf.get("keys") or [])]
            same = my_fp in peer_fps
            if not same:
                need_repair["v"] = True
            add("对端公钥与本机一致", same,
                f"本机 {my_fp}，对端 {len(peer_fps)} 个公钥" + ("" if same else "，没有匹配的"),
                "" if same else "点下面「重新推送公钥」；如果本机最近点过「重新生成密钥对」，也要重推")
        except Exception:
            pass
        try:
            sc = http_json(base + "/api/selfcheck", {}, timeout=8)
            _all = sc.get("items") or []
            # 只关心「对端目录能不能正常读写」这件事：rclone、手机、防火墙这些
            # 跟目录无关的检查项别混进来，否则一台 Windows 对端会因为没装 rclone
            # 被误判成「目录没挂载」，还给出改 compose 的错误建议。
            _skip = ("rclone", "网盘", "WebDAV", "手机", "防火墙")
            rel = [x for x in _all if not any(w in (x.get("name") or "") for w in _skip)]
            bad = [x["name"] for x in rel if not x["ok"]]
            _win_peer = peer.get("shell") is False
            add("对端目录能读能写" if _win_peer else "对端目录已挂到宿主机", not bad,
                "正常" if not bad else "未通过：" + "；".join(bad),
                "" if not bad else ("对端是 Windows：在它上面打开「设置 → 允许接收」再试一次" if _win_peer
                                    else "对端 compose 里补上 /config、/ssh 的 volumes 映射"))
        except Exception:
            pass
    except Exception as e:
        if getattr(e, "code", None) == 403:
            add("对端控制台可访问", True, "对端只允许内网访问控制台，这项跳过（不影响同步）")
        else:
            http_unreachable = True
            add("对端控制台可访问", False, f"{base} 打不开（{e}）")

    try:
        socket.setdefaulttimeout(5)
        with socket.create_connection((host, port), timeout=5):
            pass
        add("对端端口可连接", True, f"{host}:{port}")
    except Exception as e:
        add("对端端口可连接", False, f"{host}:{port} —— {e}")
        return {"ok": False, "steps": steps,
                "hint": "连不上对方的 SSH 端口。先确认对方设备开机、和本机在同一局域网，"
                        "再确认对方容器在运行、接收端开着。"}

    p = subprocess.run(ssh_prefix(peer) + [f"{SYNC_USER}@{host}", "echo LAN_SYNC_OK"],
                       capture_output=True, text=True, timeout=30)
    raw = (p.stderr or "").strip()
    authed = p.returncode == 0 and "LAN_SYNC_OK" in (p.stdout or "")
    if not authed:
        # 对端可能没有 shell（Windows 当接收端只开 SFTP）：能开起 SFTP 就说明密钥是通的
        try:
            _cli, _sftp = peer_sftp(peer, timeout=10)
            try:
                _sftp.close()
            finally:
                _cli.close()
            authed = True
        except Exception:
            pass
    if authed and http_unreachable:
        # 公网上通常只映射 SSH，控制台根本不对外，这一项不该算失败
        for it in steps:
            if it.get("name") == "对端控制台可访问":
                it["ok"] = True
                it["detail"] = "对端控制台端口没开（只映射了 SSH 时会这样），不影响同步"
                it["hint"] = ""
                it["optional"] = True
    _ssh_det = raw.splitlines()[-1] if raw else f"退出码 {p.returncode}"
    if authed and "LAN_SYNC_OK" not in (p.stdout or ""):
        # 对端是 Windows 接收端时只开 SFTP 不开 shell，echo 跑不了但链路是通的
        _ssh_det = "连上了（对端只开 SFTP 接收端口，不需要 shell，不影响同步）"
    add("SSH 免密钥登录", authed, _ssh_det)
    if not authed:
        kind, hint = _classify_ssh_error(raw)
        can_fix = False
        if kind == "auth":
            try:
                h = http_json(base + "/api/ssh_health", {}, timeout=10)
                for it in (h.get("items") or []):
                    add(it.get("name", ""), it.get("ok"), it.get("detail", ""), it.get("fix", ""))
                can_fix = not h.get("ok")
                log = h.get("log") or []
                mine = local_ip()
                hits = [l for l in log if mine in l or f"{SYNC_USER}@" in l and "publickey" in l.lower()]
                add("对端 sshd 记录了本次连接", bool(hits),
                    (hits[-1][:200] if hits else
                     f"对端 sshd 日志里没有本次连接的任何记录 —— 说明 {host}:{port} 上应答的不是这个容器里的 sshd"
                     "（旧容器没删干净，或者用了宿主机自带的 SSH）"),
                    "" if hits else "把两台机器的 SSH_PORT 一起改成别的端口（例如 19723）后再试")
            except Exception:
                pass
        return {"ok": False, "steps": steps, "hint": hint, "kind": kind,
                "need_repair": True if kind == "auth" else need_repair["v"],
                "can_fix": can_fix}

    remote_dir = dst if direction in ("push", "both") else src
    if not _peer_has_shell(peer):
        # 对端只有 SFTP（Windows 当接收端）：用 SFTP 判在不在、能不能写
        exists, writable = False, False
        try:
            _st = _peer_stat(peer, remote_dir)
            exists = bool(_st) and (_st.st_mode & 0o170000) == 0o040000
            writable = exists and bool(_st.st_mode & 0o200)
        except Exception:
            pass
        add("对端目录存在", exists, remote_dir if exists else f"{remote_dir}（不存在，推送时会自动建，但父目录必须在）")
        if exists:
            add("对端目录可写", writable, "可写" if writable else "只读，检查这个目录的权限")
        return {"ok": all(x["ok"] for x in steps), "steps": steps, "need_repair": need_repair["v"]}
    q = subprocess.run(ssh_prefix(peer) + [
        f"{SYNC_USER}@{host}",
        f"test -d {shlex.quote(remote_dir)} && echo YES || echo NO; "
        f"test -w {shlex.quote(remote_dir)} && echo W || echo RO"
    ], capture_output=True, text=True, timeout=30)
    out = (q.stdout or "")
    exists = "YES" in out
    add("对端目录存在", exists, remote_dir if exists else f"{remote_dir}（不存在，推送时会自动建，但父目录必须在）")
    if exists:
        add("对端目录可写", "W" in out, "可写" if "W" in out else "只读，检查 PUID/PGID 与宿主机权限")
    return {"ok": all(x["ok"] for x in steps), "steps": steps, "need_repair": need_repair["v"]}


def _mount_points():
    """挂载点 → 挂载根。

    宿主机目录 bind 进来时，根是那个宿主路径本身（容器外看不见，但 docker inspect
    能对上）；Dockerfile 里 `VOLUME` 自动建的匿名卷 / 用 `-v 卷名:/ssh` 起的命名卷，
    根是 /var/lib/docker/volumes/<id>/_data。两者在容器里看起来一样（都读写正常、
    重启同一个容器也还在），但 docker rm 重建之后就没了——等于没挂，只是把错藏起来。
    """
    pts = {}
    try:
        for line in open("/proc/self/mountinfo", encoding="utf-8", errors="ignore"):
            parts = line.split()
            if len(parts) > 4:
                pts[parts[4]] = parts[3]
    except Exception:
        pass
    return pts


def host_mounted(path):
    """是不是宿主机目录 bind 进来的（Docker 自己建的匿名卷 / 命名卷不算）。"""
    try:
        root = _mount_points().get(str(path))
    except Exception:
        return False
    if not root:
        return False
    return "/var/lib/docker/volumes/" not in root and "/volumes/" not in root.split("/_data")[0]


def ssh_dir_mounted():
    """数据目录真的挂到 SSH_DIR（容器里是 /ssh）了吗。

    挂错地方时（比如 compose 里写成 -v ./ssh:/root/.ssh），app 仍然会把公钥写进
    容器内的 /ssh ——那是个临时目录，容器一重启就清空，于是配对当时显示成功、
    之后每次同步都报「SSH 密钥被拒绝」，用户怎么重新配对都没用。
    这里只判断「是不是宿主机挂进来的」，Windows 原生版不涉及容器，永远算通过。"""
    if IS_WIN or not IN_CONTAINER:
        return True
    return host_mounted(SSH_DIR)


def ssh_dir_mount_fix():
    return (f"compose / docker run 里必须是 -v 你的数据目录/ssh:{SSH_DIR}"
            "（挂成 /root/.ssh 之类的别的路径无效，漏写更不行）；"
            "改完 docker compose up -d --force-recreate。数据目录里的东西不会丢")


def _port_open(port):
    try:
        c = socket.create_connection(("127.0.0.1", int(port)), timeout=1.5)
        c.close()
        return True
    except Exception:
        return False


def _rclone_status():
    """网盘和 WebDAV 都靠 rclone，Windows 上它跟主程序放在同一个目录。"""
    import shutil
    cands = []
    if IS_WIN:
        cands.append(str(Path(_sys.executable).parent / "rclone.exe"))
    w = shutil.which("rclone")
    if w:
        cands.append(w)
    for c in cands:
        if not c:
            continue
        if not (Path(c).exists() or shutil.which(c)):
            continue
        try:
            r = subprocess.run([c, "version"], capture_output=True, timeout=10,
                               creationflags=(0x08000000 if IS_WIN else 0))
            lines = (r.stdout or b"").decode("utf-8", "ignore").splitlines()
            if r.returncode == 0 and lines:
                return True, lines[0].strip()
        except Exception:
            continue
    return False, "没找到 rclone"


def _sec_suite():
    """装了第三方安全软件的话，它的网络防护跑在 Windows 防火墙前面：
    防火墙规则明明全是放行，别的电脑还是连不进来。这里只认目录，不跑进程查询，自检才够快。"""
    if not IS_WIN:
        return ""
    for name, path in (
        ("联想电脑管家", r"C:\Program Files (x86)\Lenovo\PCManager"),
        ("360 安全卫士", r"C:\Program Files (x86)\360\360Safe"),
        ("360 安全卫士", r"C:\Program Files\360\360Safe"),
        ("火绒安全", r"C:\Program Files\Huorong"),
        ("腾讯电脑管家", r"C:\Program Files (x86)\Tencent\QQPCMgr"),
        ("腾讯电脑管家", r"C:\Program Files\Tencent\QQPCMgr"),
        ("金山毒霸", r"C:\Program Files (x86)\Kingsoft"),
        ("McAfee", r"C:\Program Files\McAfee"),
    ):
        try:
            if Path(path).exists():
                return name
        except Exception:
            continue
    return ""


def selfcheck_win(items):
    """Windows 原生版没有容器，挂载/sshd 那套检查在这里全都不成立，换成本机该看的几项。"""
    def add(name, ok, detail, fix=""):
        items.append({"name": name, "ok": bool(ok), "detail": str(detail), "fix": fix})

    for path, why in ((CONFIG_DIR, "任务、配对记录、设置"),
                      (DATA_DIR, "同步中转和收件箱")):
        ok = False
        det = ""
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".selfcheck_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            ok = True
            det = f"{path} 能读能写（{why}）"
        except Exception as e:
            det = f"{path} 写不进去：{e}"
        add(f"{path} 可读写", ok, det,
            "" if ok else "换一个你有权限的目录，或看看杀毒软件是不是把这个文件夹锁住了")

    listening = _port_open(WEB_PORT)
    add(f"控制台端口 {WEB_PORT} 在监听", listening,
        "本机能连上自己的控制台" if listening else "端口没起来，界面可能也打不开",
        "" if listening else "退出 SyncArk（托盘右键退出）再启动一次")

    lan = local_ip()
    lan_ok = False
    if listening and lan and not lan.startswith("127."):
        try:
            _c = socket.create_connection((lan, int(WEB_PORT)), timeout=1.5)
            _c.close()
            lan_ok = True
        except Exception:
            lan_ok = False
    add(f"局域网地址能连上控制台（{lan}:{WEB_PORT}）", lan_ok,
        f"别的电脑和手机用 http://{lan}:{WEB_PORT} 就能打开" if lan_ok
        else "这个地址连不上，本机能开也只是本机能开，别的设备打不开",
        "" if lan_ok else "托盘右键退出同舟再启动一次，让端口和放行规则重新加载；还不行就看下面安全软件那条")

    suite = _sec_suite()
    if suite:
        add(f"发现第三方安全软件：{suite}", True,
            f"{suite} 有自己的网络防护，跑在 Windows 防火墙前面——规则全是放行也可能连不进来。"
            f"如果别的电脑打不开控制台，先在「{suite}」的程序联网 / 网络防护里把 SyncArk 设为允许"
            f"（第一次拦的时候它可能弹过一次窗，被点了「阻止」并记住了）")

    fw = firewall_rule_exists()
    add("防火墙已放行手机上传", fw,
        "已放行，手机扫二维码能连进来" if fw else "没放行，手机扫码会一直转圈打不开",
        "" if fw else "在「手机」卡片里点「一键放行防火墙」")

    rk, rv = _rclone_status()
    add("rclone 可用（网盘、WebDAV 要用）", rk, rv,
        "" if rk else "重装一次安装包，rclone.exe 应该和主程序在一起")

    add("这是 Windows 原生版", True,
        "不涉及容器和挂载，数据和配置都在本机的 SyncArkData 目录里")
    return items


def selfcheck():
    items = []

    def add(name, ok, detail, fix=""):
        items.append({"name": name, "ok": bool(ok), "detail": str(detail), "fix": fix})

    if IS_WIN:
        selfcheck_win(items)
        return {"ok": all(x["ok"] for x in items), "items": items, "version": APP_VERSION,
                "node_name": cfg.get("node_name", ""), "platform": "windows"}

    mp = _mount_points()
    for path, why in (
        (CONFIG_DIR, "任务、配对记录、设置都存在这里，没挂载的话容器一重启就全没了"),
        (SSH_DIR, "密钥和主机指纹存在这里；挂错路径（比如挂成 /root/.ssh）会让配对永远失败"),
        (DATA_DIR, "同步数据目录"),
    ):
        mounted = True if not IN_CONTAINER else host_mounted(path)
        if path == SSH_DIR:
            fix = "" if mounted else ssh_dir_mount_fix()
        else:
            fix = "" if mounted else "在 compose 的 volumes 里补上映射后 docker compose up -d"
        if mounted:
            det = why
        elif str(path) in mp:
            det = f"{why}（现在挂的是 Docker 自动建的匿名卷，容器一删就没了）"
        else:
            det = f"{why}（现在是容器内部路径）"
        add(f"{path} 已挂载到宿主机", mounted, det, fix)

    try:
        n = len([l for l in AUTH_KEYS.read_text("utf-8").splitlines() if l.strip()]) if AUTH_KEYS.exists() else 0
        home_n = len([l for l in (SSH_HOME / "authorized_keys").read_text("utf-8").splitlines() if l.strip()]) \
            if (SSH_HOME / "authorized_keys").exists() else 0
        add("已配对进来的设备数", True, f"{n} 台可以推数据到本机")
        add("公钥已即时生效", n == home_n, f"配置里 {n} 个 / 运行中 sshd 读到 {home_n} 个",
            "点「刷新已配对公钥」")
    except Exception as e:
        add("公钥状态", False, str(e))

    add("接收端（sshd）运行中", sshd_running(), "对方可以直接连进来" if sshd_running() else "接收端没起来",
        "看容器日志，或执行 docker compose restart")
    return {"ok": all(x["ok"] for x in items), "items": items, "version": APP_VERSION,
            "node_name": cfg.get("node_name", "")}


def repair_peer(peer_id, code):
    """重推公钥 + 让对端立刻生效 + 复测登录，专治 Permission denied。"""
    with cfg_lock:
        peer = next((p for p in cfg.get("peers", []) if p["id"] == peer_id), None)
    if not peer:
        return {"ok": False,
                "error": "没找到这个设备，先刷新页面再试" if peer_id else "先选一个设备再点修复"}
    base = f"http://{peer['host']}:{int(peer.get('web_port') or WEB_PORT)}"
    try:
        resp = http_json(base + "/api/pair_request",
                         {"code": str(code).strip(), "pubkey": pubkey(),
                          "from_name": cfg["node_name"]}, timeout=10)
    except Exception as e:
        return {"ok": False, "error": f"连不上对端控制台：{e}"}
    if not resp.get("ok"):
        return {"ok": False, "error": resp.get("error") or "对端拒绝了配对（配对码对不对？）"}
    try:
        http_json(base + "/api/keys/apply", {}, timeout=8)
    except Exception:
        pass
    ok = peer_online(peer)
    with cfg_lock:
        peer["online"] = ok
        save_config()
    log_line("system", f"重新推送公钥到 {peer['name']}：{'成功' if ok else '公钥已送达但登录仍被拒'}")
    return {"ok": ok, "online": ok,
            "error": "" if ok else "公钥已送到对端，但对端 sshd 仍不认。对端可能拿的是旧版本（需重启）"}


def _stat(path):
    if IS_WIN:                      # Windows 没有 uid/gid 这套，只看得到大小和时间
        try:
            st = os.stat(path)
            return {"ok": True, "size": st.st_size, "mtime": int(st.st_mtime),
                    "mode": "dir" if os.path.isdir(path) else "file", "owner": ""}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    import grp
    import pwd
    import stat as _st
    try:
        st = os.stat(path)
        try:
            owner = pwd.getpwuid(st.st_uid).pw_name
        except Exception:
            owner = str(st.st_uid)
        try:
            grpname = grp.getgrgid(st.st_gid).gr_name
        except Exception:
            grpname = str(st.st_gid)
        return _st.filemode(st.st_mode), f"{owner}:{grpname}"
    except Exception as e:
        return "", f"读不到（{e}）"


def ssh_health():
    """对端 sshd 到底认不认这把钥匙——把能查的事实全摊出来。"""
    items = []
    home = SSH_HOME.parent
    ak = SSH_HOME / "authorized_keys"

    def add(name, ok, detail, fix=""):
        items.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400], "fix": str(fix)[:300]})

    mode, owner = _stat(home)
    ok = owner.split(":")[0] == SYNC_USER and not (mode and mode[5:8].count("w"))
    add("家目录属主与权限", ok, f"{home} {mode} {owner}", "点「自动修复对端」")

    mode, owner = _stat(SSH_HOME)
    ok = owner.split(":")[0] == SYNC_USER and not (mode and mode[5:8].count("w"))
    add(".ssh 目录属主与权限", ok, f"{SSH_HOME} {mode} {owner}", "点「自动修复对端」")

    mode, owner = _stat(ak)
    ok = owner.split(":")[0] == SYNC_USER and mode.endswith("-------")
    add("authorized_keys 属主与权限", ok, f"{ak} {mode} {owner}", "点「自动修复对端」")

    try:
        pw = [l for l in open("/etc/passwd", encoding="utf-8").read().splitlines()
              if l.startswith(SYNC_USER + ":")]
        fields = pw[0].split(":") if pw else []
        home_field = fields[5] if len(fields) > 5 else ""
        pwd_field = fields[1] if len(fields) > 1 else ""
        shell = fields[6] if len(fields) > 6 else ""
        locked = pwd_field.startswith("!") or pwd_field.startswith("*")
        ok = home_field == str(home) and not locked and shell in ("/bin/sh", "/bin/bash")
        detail = (f"{SYNC_USER} 家目录 = {home_field or '没找到账号'} · shell = {shell or '?'}"
                  + (" · 账号被锁定" if locked else ""))
        add("同步账号可用于登录", ok, detail, "点「自动修复对端」")
    except Exception as e:
        add("同步账号可用于登录", False, str(e))

    ours = []
    try:
        ps = subprocess.run(["pgrep", "-af", "sshd"], capture_output=True, text=True, timeout=8).stdout
        ours = [l for l in ps.splitlines() if "sshd_config.lansync" in l]
        add("sshd 用的是本程序的配置", bool(ours), (ours[0] if ours else ps.strip()[:200]) or "没找到 sshd 进程",
            "点「自动修复对端」")
    except Exception as e:
        add("sshd 进程", False, str(e))

    try:
        ss = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, timeout=8).stdout
        line = [l for l in ss.splitlines() if f":{SSH_PORT} " in l]
        add(f"{SSH_PORT} 端口由本机 sshd 监听", bool(line) and "sshd" in (line[0] if line else ""),
            (line[0].strip()[:200] if line else "没有进程监听这个端口"), "点「自动修复对端」")
    except Exception:
        pass

    tail = []
    try:
        log = Path("/var/log/lansync-sshd.log")
        if log.exists():
            tail = [x.strip() for x in log.read_text("utf-8", "ignore").splitlines()[-40:] if x.strip()]
            add("sshd 最近日志", True, " / ".join(x[:90] for x in tail[-3:]) or "（空）")
        else:
            # 容器里的 sshd 是 `-D -e` 起的，日志直接进标准输出（docker logs），本来就不落文件。
            # 以前这里一律判失败还叫用户点「自动修复」，怎么修都修不好——按真实启动参数判断。
            if any("-e" in ln.split() for ln in ours):
                add("sshd 日志", True, "走标准输出（sshd -e），看日志用 docker logs syncark")
            else:
                add("sshd 日志文件", False, f"没有 {log}", "点「自动修复对端」")
    except Exception:
        pass
    return {"ok": all(x["ok"] for x in items), "items": items, "log": tail}


def ssh_health_fix():
    """权限/属主不对就掰回来，账号被占用或锁定也一并修，再重启 sshd。"""
    home = SSH_HOME.parent
    ensure_sync_account()
    try:
        import shutil as _sh
        for path in (home, SSH_HOME, SSH_HOME / "authorized_keys"):
            try:
                _sh.chown(path, user=SYNC_USER)
            except Exception:
                pass
        os.chmod(home, 0o755)
    except Exception:
        pass
    try:
        os.chmod(SSH_HOME, 0o700)
        if (SSH_HOME / "authorized_keys").exists():
            os.chmod(SSH_HOME / "authorized_keys", 0o600)
    except Exception:
        pass
    apply_authorized_keys()
    sshd_ctl("stop")
    time.sleep(1)
    sshd_ctl("start")
    time.sleep(1)
    return ssh_health()


def fix_remote_sshd(peer_id):
    with cfg_lock:
        peer = next((p for p in cfg.get("peers", []) if p["id"] == peer_id), None)
    if not peer:
        return {"ok": False, "error": "对端不存在"}
    base = f"http://{peer['host']}:{int(peer.get('web_port') or WEB_PORT)}"
    try:
        h = http_json(base + "/api/ssh_health_fix", {}, timeout=30)
    except Exception as e:
        return {"ok": False, "error": f"对端没响应：{e}"}
    ok = peer_online(peer)
    with cfg_lock:
        peer["online"] = ok
        save_config()
    log_line("system", f"修复对端 sshd（{peer['name']}）：{'已通' if ok else '仍有问题'}")
    return {"ok": ok, "peer_items": h.get("items", []),
            "error": "" if ok else "对端配置改好了但登录仍被拒，把诊断结果发我"}


def forget_host(peer_id):
    with cfg_lock:
        peer = next((p for p in cfg.get("peers", []) if p["id"] == peer_id), None)
    if not peer:
        return {"ok": False, "error": "对端不存在"}
    host, port = str(peer["host"]), int(peer.get("port") or SSH_PORT)
    done = False
    # 非 22 端口时 ssh 记的是 [host]:port 这种名字，光 -R host 删不掉
    names = {host, f"[{host}]:{port}"}
    for nm in list(names):
        try:
            r = subprocess.run([SSH_KEYGEN_BIN, "-R", nm, "-f", str(KNOWN_HOSTS)],
                               capture_output=True, text=True, timeout=20)
            if r.returncode == 0:
                done = True
        except Exception:
            pass
    # 不管 ssh-keygen 成没成，都按名字自己再扫一遍：端口写法、Windows 没 keygen 都能兜住
    try:
        if KNOWN_HOSTS.exists():
            keep = [ln for ln in KNOWN_HOSTS.read_text("utf-8", "ignore").splitlines()
                    if not (ln.strip() and ln.split()[0] in names)]
            KNOWN_HOSTS.write_text("\n".join(keep) + "\n", "utf-8")
            done = True
    except Exception:
        pass
    if not done:
        # Windows / 精简镜像里没有 ssh-keygen：自己把这几行删掉
        try:
            names = {host, f"[{host}]:{port}", f"[{host}]:22"}
            if KNOWN_HOSTS.exists():
                keep = [ln for ln in KNOWN_HOSTS.read_text("utf-8", "ignore").splitlines()
                        if not (ln.strip() and ln.split()[0] in names)]
                KNOWN_HOSTS.write_text("\n".join(keep) + "\n", "utf-8")
                done = True
        except Exception as e:
            return {"ok": False, "error": str(e)}
    if not done:
        return {"ok": False, "error": "没删掉旧指纹，检查 known_hosts 目录写权限"}
    log_line("system", f"已清除 {peer['name']} 的主机指纹，下次连接会重新记录")
    return {"ok": True}


def key_norm(k):
    """uuid: 开头的卷标识统一成大写、无连字符。

    Linux 的 blkid 给 B411-71AB，Windows 的卷序列号是 B41171AB，
    同一条身份两种写法；任务换台机器跑时必须能对上。
    """
    k = (k or "").strip()
    if k.lower().startswith("uuid:"):
        return "uuid:" + "".join(ch for ch in k[5:].upper() if ch in "0123456789ABCDEF")
    return k


def volume_mount(key):
    """按卷标识找它当前挂在哪。代理没上报或卷已拔出就返回空串。"""
    if not key:
        return ""
    want = key_norm(key)
    for v in list(agent_volumes) + list(local_volumes):
        cands = [v.get("key"), v.get("uuid"), v.get("label"), v.get("mountpoint")]
        if any(c and key_norm(c) == want for c in cands):
            return v.get("mountpoint") or ""
    return ""


def run_task(task_id, manual=False):
    with cfg_lock:
        task = next((t for t in cfg["tasks"] if t["id"] == task_id), None)
        peer = next((p for p in cfg["peers"] if p["id"] == task["peer_id"]), None) if task else None
        task_cfg = task          # 写结果要落到配置里这一份
        task = dict(task) if task else task   # 读的时候用副本：可移动介质的源路径每轮重算，别写回配置
    # 有没有对端参与，看的是「这一头在哪个设备上」，不是「源是不是本机」。
    # 以前写成 src_kind == "local" 就当成纯本机任务，结果「本机 → 对端」的推送被当成
    # 本机到本机：目标那个 /vol1/xxx 被当成本机路径直接写进容器自己的盘里，日志还报成功。
    needs_peer = bool(peer) or bool(task and (task.get("peer_id") or
                   (task.get("dst_kind") or "") in ("peer", "ssh") or
                   (task.get("src_kind") or "") in ("peer", "ssh")))
    if not task or (not peer and needs_peer):
        if task:
            log_line(task["id"], "这条任务要写到对端，但选中的设备已经不在了，先去「设备」里重新选一台")
        return {"ok": False, "error": "任务或目标节点不存在"}
    if not needs_peer:
        peer = None
    if (task.get("dst_kind") or "") == "removable":
        _mpd = volume_mount(task.get("dst_vol_key"))
        if not _mpd:
            log_line(task["id"], "目标那块盘现在不在位，等它插回来再跑")
            return {"ok": False, "error": "目标那块盘现在不在位，等它插回来再跑"}
        _subd = (task.get("dst_vol_sub") or "").strip("/")
        task["dst"] = os.path.join(_mpd, _subd) if _subd else _mpd
    if task.get("src_kind") == "removable":
        mp = volume_mount(task.get("volume_key"))
        if not mp:
            log_line(task["id"], "这块盘现在不在位，等它插回来再跑")
            return {"ok": False, "error": "这块盘现在不在位，等它插回来再跑"}
        sub = (task.get("src_sub") or "").strip("/")
        task["src"] = os.path.join(mp, sub) if sub else mp
    link_desc = path_desc(task, peer)
    conflicts = []

    # 开跑前体检（alpha72）：目录、权限、空间、对端在线。默认只提醒，不拦。
    pf_mode = (cfg.get("preflight") or "warn")
    if pf_mode != "off":
        try:
            _pf = preflight(task, peer)
        except Exception as e:
            _pf = [{"level": "warn", "msg": f"预检自己出错了：{e}", "code": "preflight_err"}]
        for it in _pf:
            log_line(task["id"], ("预检提醒：" if it["level"] == "warn" else "预检不通过：") + it["msg"])
        _hard = [it for it in _pf if it["level"] == "error" and it.get("code") == "no_peer"]
        if _hard:
            msg = "；".join(it["msg"] for it in _hard)
            log_line(task["id"], "没有可以写入的对端，这一轮没开跑")
            with cfg_lock:
                task_cfg["last_run"] = time.time()
                task_cfg["last_result"] = "error"
                task_cfg["last_error"] = msg
                save_config()
            return {"ok": False, "error": msg}
        if pf_mode == "strict" and any(it["level"] == "error" for it in _pf):
            msg = "；".join(it["msg"] for it in _pf if it["level"] == "error")
            log_line(task["id"], "设置里选了「预检拦截」，这一轮没开跑")
            with cfg_lock:
                task_cfg["last_run"] = time.time()
                task_cfg["last_result"] = "error"
                task_cfg["last_error"] = "预检没通过：" + msg
                save_config()
            return {"ok": False, "error": "预检没通过：" + msg}
    if running.get(task_id):
        return {"ok": False, "error": "这一轮还没跑完"}

    running[task_id] = True
    pending_start.discard(task_id)      # 真正开跑了，占位转正
    try:
        with cfg_lock:
            task_cfg["running_since"] = time.time()
            save_config()
    except Exception:
        pass
    # 一开跑就上发条：done_loop 靠轮询会漏掉跑得很快的任务
    if not done_state["armed"]:
        done_state["armed"] = True
        done_state["since"] = time.time()
    done_state["last_running"] = time.time()
    status = task_status.setdefault(task_id, {})
    status.update({"state": "running", "started": time.time()})
    _n = cfg.get("notify") or {}
    _start_state = {"sent": False}

    def notify_start():
        """开始通知改成"真的开始传文件"时才发：0 个文件的一轮不再白响一次。"""
        if _start_state["sent"]:
            return
        _start_state["sent"] = True
        if not _n.get("on_start"):
            return
        if not _n.get("enabled"):
            log_line(task_id, "开始通知没发：设置里的「开启通知」总开关还没打开")
            return
        if not notify_channels():
            log_line(task_id, "开始通知没发：还没有配置任何通知渠道")
            return
        send_notify(f"🔄 开始同步\n设备：{cfg['node_name']}\n任务：{task.get('name')}\n"
                    f"路径：{link_desc}\n"
                    f"时间：{time.strftime('%Y-%m-%d %H:%M')}")

    # 关了进度条就没有回调可以挂钩，只能在开跑时先发（这类任务无法区分空轮）
    _pv = task.get("progress") or ""
    _use_progress = (_pv == "on") or (_pv != "off" and cfg.get("progress_enabled", True))
    if not _use_progress:
        notify_start()
    _kind = task.get("src_kind") or "local"
    _dst_kind = (task.get("dst_kind") or "").strip()
    # 远端当目标时也走 rclone：进度和统计跟网盘任务一个样
    is_cloud = _kind in ("cloud", "webdav") or _dst_kind in ("cloud", "webdav")
    cloud_tally = {"files": 0, "bytes": 0, "deletes": 0, "errors": 0}
    seen_stats = {"n": 0}
    try:
        direction = task.get("direction", "push")
        relay_work = None
        relay = False
        if _dst_kind in ("cloud", "webdav") and _kind in ("local", "removable"):
            # 本机 / U 盘 → 网盘或 WebDAV
            cmds = build_local_remote_cmds(task, _dst_kind)
        elif _dst_kind in ("cloud", "webdav") and _kind in ("cloud", "webdav"):
            # 网盘 ↔ 网盘 / WebDAV：rclone 两头都在远端，直接对拷
            cmds = build_cloud_to_cloud_cmds(task, _dst_kind)
        elif _dst_kind == "peer" and _kind in ("cloud", "webdav"):
            # 网盘 / WebDAV → 对端：本机中转一手（alpha53）
            relay_steps, relay_work = build_relay_steps(task, peer)
            relay = True
            log_line(task_id, "这一单要经本机中转：先从远端拉下来，再推到对端")
        elif _dst_kind in ("cloud", "webdav") and _kind == "ssh":
            # 对端 → 网盘 / WebDAV：同样本机中转一手（alpha53）
            relay_steps, relay_work = build_relay_steps(task, peer)
            relay = True
            log_line(task_id, "这一单要经本机中转：先从对端拉下来，再传上远端")
        elif _kind == "webdav":
            cmds = build_dav_cmds(task, direction)
        elif is_cloud:
            cmds = build_cloud_cmds(task, direction)
        else:
            _dir = task.get("direction", "push")
            if peer is not None and _dir == "pull":
                # 拉取：源在对端，本机只负责落盘
                _dst = (task.get("dst") or "").rstrip("/")
                if not _dst:
                    raise RuntimeError("拉取要填本机目标目录")
                if not remote_isdir(peer, task["src"]):
                    raise RuntimeError(f"对端没有这个目录：{peer['name']}:{task['src']}")
                if not Path(_dst).exists():
                    try:
                        os.makedirs(_dst, exist_ok=True)
                        log_line(task_id, f"本机目标目录已建好：{_dst}")
                    except Exception as e:
                        raise RuntimeError(f"目标目录建不出来：{_dst}（{e}）")
                raise_skip = True
            else:
                raise_skip = False
            if not raise_skip and not Path(task["src"]).is_dir():
                if peer is None and _dir == "pull":
                    # 本机内"拉取"：src 是接收方，可以还不存在，建出来即可
                    try:
                        os.makedirs(task["src"], exist_ok=True)
                        log_line(task_id, f"接收目录已建好：{task['src']}")
                    except Exception as e:
                        raise RuntimeError(f"接收目录建不出来：{task['src']}（{e}）")
                else:
                    raise RuntimeError(f"本机目录不存在：{task['src']}")
            # 本机搬运时目标目录顺手建出来：rsync 只会建最后一级，父目录没有就报 mkdir failed
            if peer is None:
                _dst = (task.get("dst") or "").rstrip("/")
                if _dir == "pull" and _dst and not Path(_dst).is_dir():
                    raise RuntimeError(f"本机目录不存在：{_dst}（拉取时它是来源）")
                if _dst and not Path(_dst).exists():
                    try:
                        os.makedirs(_dst, exist_ok=True)
                        log_line(task_id, f"目标目录不存在，已自动建好：{_dst}")
                    except Exception as e:
                        raise RuntimeError(f"目标目录建不出来：{_dst}（{e}）")
            # 推送到对端时，目标目录的上级得先在那边存在：rsync 只会建最后一级，
            # 父目录没有就会报 code 11 —— 真机上这是最常见的"第一次就跑不起来"。
            # 双向冲突体检：先空跑两趟看同一个文件是不是两边都改过，扫不动就跳过
            if (direction == "both" and (task.get("both_policy") or "newer") == "newer"
                    and task.get("conflict_check", True)):
                log_line(task_id, "先比一遍两边有没有同一个文件都改过（只扫不动）")
                _cf = _conflict_scan(task, peer)
                if _cf is None:
                    log_line(task_id, "冲突检查没扫完（超时就跳过），这轮照常同步")
                elif _cf:
                    conflicts = _cf
                    log_line(task_id, f"发现 {len(_cf)} 个两边都改过的文件，按较新者保留，旧版本进留档")
                    for _p in _cf[:10]:
                        log_line(task_id, f"  冲突：{_p}")
                    if len(_cf) > 10:
                        log_line(task_id, f"  还有 {len(_cf) - 10} 个，完整清单在历史里")
                else:
                    log_line(task_id, "两边没有互相冲突的改动")

            if peer is not None and direction in ("push", "both"):
                _rdst = (task.get("dst") or task["src"]).rstrip("/")
                if _rdst:
                    try:
                        mkdir_remote(peer, _rdst)
                        log_line(task_id, f"目标机目录已就绪：{peer['name']}:{_rdst}")
                    except Exception as e:
                        log_line(task_id, f"目标机目录没建出来：{e}")
            cmds = build_commands(task, peer)
        if relay:
            steps = relay_steps
        else:
            if not cmds:
                raise RuntimeError(f"方向配置不合法：{direction}")
            # args 为 None 表示走内置引擎（本机搬运 / 对端），别当成 rclone 命令行
            steps = [{"label": l,
                      "kind": ("sftp" if a is None else ("cloud" if is_cloud else "cmd")),
                      "args": a, "task": task, "peer": peer}
                     for l, a in cmds]
            # 内置引擎得自己拿私钥和 known_hosts：网盘中转那条路在 sftp_task() 里补过，
            # 但「本机 ↔ 对端」这条主路径漏了，Windows 上直接报“没有可用的认证方式”。
            for _s in steps:
                if _s.get("kind") == "sftp" and not (_s["task"] or {}).get("_key_file"):
                    _sub = dict(_s["task"] or {})
                    _sub["_key_file"] = str(KEY_FILE)
                    _sub["_known_hosts"] = str(KNOWN_HOSTS)
                    _sub["_bw"] = cfg.get("bw_profile") or "1000m"
                    _s["task"] = _sub

            # 索引加速（alpha155）：只对「单方向 + 对端 rsync」生效。
            # 用索引算出候选清单，交给 rsync --files-from，对端只 stat 清单内文件，
            # 不再全树遍历；正确性仍由 rsync 自己判定。任何一步不成就静默退回全量。
            if (index_on() and peer is not None and not relay
                    and direction in ("push", "pull") and not task.get("delete")):
                _want_snap = any(_s.get("kind") == "sftp" for _s in steps)
                _fp, _ist, _snap = index_plan(task, peer, direction,
                                              lambda m: log_line(task_id, m), want_snap=_want_snap)
                if _fp is not None or _snap:
                    if _ist:
                        status.update({"files_total": _ist["need"],
                                       "files_done": 0,
                                       "need_bytes": _ist["need_bytes"],
                                       "index_used": True})
                        # 索引算出来的是精确增量，比预检里"源体积减目标已有"准得多。
                        # 这里有确切数字了，就按增量再卡一次空间，装不下就别白跑一趟。
                        _nb = int(_ist.get("need_bytes") or 0)
                        if _nb > 0:
                            try:
                                if direction == "pull":
                                    _fr2 = _free_bytes_local((task.get("dst") or "").rstrip("/"))
                                else:
                                    _fr2 = _peer_free_bytes(peer, (task.get("dst") or "").rstrip("/") or "/")[0]
                            except Exception:
                                _fr2 = None
                            if _fr2 and _nb > _fr2 * 0.98:
                                _msg = (f"目标盘装不下这一轮的增量：要新写 {fmt_bytes(_nb)}，"
                                        f"只剩 {fmt_bytes(_fr2)}")
                                log_line(task_id, _msg)
                                log_line(task_id, "先腾点空间、或者把目标换一块盘再跑；这一轮没开跑")
                                status.update({"state": "error", "finished": time.time()})
                                try:
                                    mark_failed(task_cfg or task, "error", _msg)
                                except Exception:
                                    pass
                                return {"ok": False, "error": _msg}
                    _hit = 0
                    for _s in steps:
                        if _s.get("kind") == "sftp" and _snap:
                            _s["task"]["_index"] = _snap      # 内置引擎：直接拿清单，不去遍历对端
                            _hit += 1
                        _a = _s.get("args")
                        if _s.get("kind") == "cmd" and _a and _fp and _fp != "__empty__":
                            _i = next((k for k, x in enumerate(_a) if "rsync" in str(x)), None)
                            if _i is not None and _fp:
                                _a.insert(_i + 1, "--files-from=" + _fp)
                                # rsync 3.2.5 起为了堵 CVE-2022-29154，接收端会校验清单里
                                # 每一项是不是"被请求过"，拉取时常常把清单里文件的隐式父目录
                                # 判成 unrequested（报 rejecting unrequested file-list name，
                                # 退出码 2/4），整轮直接失败。--trust-sender 关掉这层猜疑，
                                # 两端都是我们自己传的清单，不存在被恶意构造的风险。
                                # 接收端就是本机，所以只在拉取时加，推送时由对端解析会报未知参数。
                                if direction == "pull" and rsync_trust_sender_ok():
                                    _a.insert(_i + 2, "--trust-sender")
                                _hit += 1
                    if _hit:
                        log_line(task_id, "这一轮走索引：对端不再整棵树遍历，只认候选清单")
                    else:
                        log_line(task_id, "这条链路既不是内置引擎也不是 rsync，索引这轮没派上用场")
                    # 多流：把候选清单切成 N 份，每份一条 rsync 同时跑。
                    # 单流在 J4125 这类机器上被单核 CPU 卡住，切流才能把千兆/2.5G 喂满。
                    _streams_want = streams_count()
                    _rels = (_ist or {}).get("rels") or []
                    if (_streams_want > 1 and len(_rels) >= max(2, _streams_want) and _fp
                            and direction in ("push", "pull")
                            and not task.get("delete") and not relay and not IS_WIN):
                        _rsync_step = next((x for x in steps
                                            if x.get("kind") == "cmd" and x.get("args")), None)
                        if _rsync_step is not None:
                            _root2 = ((task.get("src") if direction == "push"
                                       else task.get("dst")) or "").rstrip("/")
                            _shards = index_db().slice_files(
                                _root2, _rels, slices=_streams_want,
                                out_dir=str(CONFIG_DIR / "filesfrom"))
                            if len(_shards) > 1:
                                _new = []
                                for _i2, (_p2, _b2) in enumerate(_shards):
                                    _args = list(_rsync_step["args"])
                                    _j = next((k for k, x in enumerate(_args)
                                               if str(x).startswith("--files-from=")), None)
                                    if _j is not None:
                                        _args[_j] = "--files-from=" + _p2
                                    _new.append({
                                        "label": f"{_rsync_step['label']}（第 {_i2 + 1}/{len(_shards)} 路）",
                                        "kind": "cmd", "args": _args, "_shard": _i2,
                                        "_shard_bytes": _b2})
                                steps = _new
                                status.update({"streams": len(_shards)})
                                log_line(task_id,
                                         f"切成 {len(_shards)} 路同时传，共 {len(_rels)} 个文件")

            # 一对多：同一次推送再抄一份到别的对端。只支持「推送」（拉取没有合并多源的意义）。
            _extras = _clean_extra_targets(task.get("extra_targets"))
            # 注意 src_kind=="ssh" 只表示"有对端参与"，推送时源仍在本机，别把这类漏掉
            if _extras and direction == "push" and not relay and _kind in ("local", "removable", "ssh"):
                for _i, _et in enumerate(_extras, 1):
                    _p2 = next((x for x in cfg.get("peers") or [] if x["id"] == _et["peer_id"]), None)
                    if not _p2:
                        log_line(task_id, f"副本{_i} 跳过：那台设备已经不在列表里了")
                        continue
                    try:
                        mkdir_remote(_p2, _et["dst"])
                    except Exception as e:
                        log_line(task_id, f"副本{_i} 目标机目录没建出来：{e}")
                    _t2 = dict(task)
                    _t2["dst"] = _et["dst"]
                    _c2 = [x for x in build_commands(_t2, _p2) if x[1] is not None]
                    for _l, _a in _c2[:1]:
                        steps.append({"label": f"副本{_i} · {_l}", "kind": "cmd",
                                      "args": _a, "task": _t2, "peer": _p2})
                    log_line(task_id, f"副本{_i}：再抄一份到 {_p2.get('name')}:{_et['dst']}")

        total_files, total_size, last_code, ok, err = 0, "0", 0, True, ""
        fail_kind = ""
        tail = ""
        deleted_total = 0
        stats_seen = False
        hist_items = []
        hist_total = 0
        if len(steps) > 1 and all(x.get("_shard") is not None for x in steps):
            steps = [{"label": f"同时 {len(steps)} 路并行", "kind": "multi", "shards": steps}]
            log_line(task_id, f"开始：{steps[0]['label']}")
        for step_no, step in enumerate(steps, 1):
            label = step["label"]
            args = step.get("args")
            step_kind = step["kind"]
            if step_kind == "cloud":
                # 每一步自己算自己那份统计，别把两段加在一起算成双倍
                cloud_tally.update({"files": 0, "bytes": 0, "deletes": 0, "errors": 0})
                seen_stats["n"] = 0
            _pfx = f"第 {step_no}/{len(steps)} 步：" if relay else ""
            log_line(task_id, f"开始：{_pfx}{label}")
            status.update({"state": "running", "step": label, "step_no": step_no,
                           "step_total": len(steps), "phase": "正在对比文件",
                           "pct": 0, "speed": "", "eta": "", "updated": time.time()})

            def on_progress(info, _sid=task_id):
                cur = task_status.setdefault(_sid, {})
                now = time.time()
                if "scanned" in info:
                    cur.update({"phase": f"正在对比文件（已数到 {info['scanned']} 个）",
                                "scanned": info["scanned"], "updated": now,
                                "elapsed": int(now - float(cur.get("started") or now))})
                    return
                if "considered" in info:
                    cur.update({"phase": f"对比完成：{info['considered']} 个文件",
                                "scanned": info["considered"], "updated": now,
                                "elapsed": int(now - float(cur.get("started") or now))})
                    return
                # 速度兜底：rsync 在慢链路上头几秒常报 0.00kB/s，用字节增量自己算
                b = info.pop("bytes", None)
                # 只看真的搬了字节/有百分比：空轮的进度行是 0 字节 0%，
                # 但 to-chk 也会给出"已检查 3 个"，不能拿它当"动起来了"
                if (b or 0) > 0 or (info.get("pct") or 0) > 0:
                    notify_start()
                if b is not None:
                    prev, prev_at = _speed_track.get(_sid, (None, now))
                    if prev is not None and b > prev and now - prev_at > 0.4:
                        sp = (b - prev) / (now - prev_at)
                        if not info.get("speed") or info["speed"].startswith("0.00"):
                            info["speed"] = fmt_bytes_rate(sp)
                    _speed_track[_sid] = (b, now)
                cur.update(info)
                cur["phase"] = "传输中"
                cur["updated"] = now
                cur["elapsed"] = int(now - float(cur.get("started") or now))
                if info.get("pct", 0) >= 100:
                    cur["phase"] = "收尾中"

            if step_kind == "multi":
                _tb = int(status.get("need_bytes") or 0)
                code, out = run_multi_streams(step["shards"], task_id, _tb,
                                              timeout=int(task.get("timeout", 86400)),
                                              log=lambda m: log_line(task_id, m))
                f1, s1 = parse_stats(out)
            elif step_kind == "sftp":
                try:
                    import sftp_sync
                except Exception as e:
                    hint = ""
                    if "paramiko" in str(e):
                        hint = ("（这个环境缺 SFTP 依赖 paramiko：官方镜像已自带，"
                                "自己打包的请在容器里装 py3-paramiko）")
                    raise RuntimeError(f"内置同步引擎加载失败：{e}{hint}")
                sub = step["task"]
                sub_peer = step["peer"]
                code, out = sftp_sync.run(
                    sub, sub_peer, exclude_patterns(sub),
                    log=lambda m: log_line(task_id, m),
                    on_progress=on_progress,
                    should_stop=lambda: (not running.get(task_id)) or (task_id in cancel_requested))
                if code == 255:
                    kind, hint = _classify_ssh_error(out)
                    fail_kind = kind
                    _raw = (out or "").strip().splitlines()
                    _raw = _raw[0][:200] if _raw else ""
                    raise RuntimeError(f"连不上对端：{hint}" + (f"（原始：{_raw}）" if _raw else ""))
                if code not in (0, 20) and "远端目录建不出来" in (out or ""):
                    # 已经连上了，是远端建目录失败：原样把原因抛出来，
                    # 别再套一层「连不上对端」让人以为是网络问题。
                    _ln = [x for x in (out or "").splitlines() if "远端目录建不出来" in x]
                    raise RuntimeError((_ln[0] if _ln else "远端目录建不出来")[:300])
                f1, s1 = parse_stats(out)
            elif step_kind == "cloud":
                def on_cloud_line(line, _sid=task_id):
                    info = cloud_mod.parse_stats_line(line)
                    if not info:
                        return
                    if info.get("_object"):
                        obj, msg = info["_object"], (info.get("_msg") or "")
                        if task.get("hist_files") and len(hist_items) < 800 and "Copied" in msg:
                            hist_items.append({"op": "更新", "path": obj})
                        return
                    seen_stats["n"] += 1
                    cloud_tally["files"] = info.get("files") or 0
                    cloud_tally["bytes"] = max(cloud_tally["bytes"], info.get("bytes") or 0)
                    cloud_tally["deletes"] = info.get("deletes") or 0
                    cloud_tally["errors"] = info.get("errors") or 0
                    if (info.get("bytes") or 0) > 0:
                        notify_start()
                    cur = task_status.setdefault(_sid, {})
                    now2 = time.time()
                    cur.update({"phase": "传输中" if (info.get("pct") or 0) < 100 else "收尾中",
                                "pct": info.get("pct", 0), "speed": info.get("speed", ""),
                                "eta": info.get("eta", ""), "updated": now2,
                                "files": info.get("files"), "files_total": info.get("files_total"),
                                "elapsed": int(now2 - float(cur.get("started") or now2))})
                code, out = run_streaming(args, on_line=on_cloud_line,
                                          timeout=int(task.get("timeout", 86400)), key=task_id)
            else:
                code, out = run_streaming(args, on_progress=on_progress,
                                          timeout=int(task.get("timeout", 86400)), key=task_id)
            if (code not in (0, 24)
                    and "rejecting unrequested file-list name" in (out or "")):
                # rsync 3.2.x 的版本通病（CVE-2022-29154 的连带）：清单里文件的隐式父目录
                # 被判成「没被请求」，整轮 0 个文件直接失败。这里把清单摘掉退回全量对比重跑，
                # 慢一点但不会让任务挂掉；下一轮照样先走索引。
                _base = args if isinstance(args, list) else (
                    (step.get("shards") or [{}])[0].get("args") if step_kind == "multi" else None)
                if _base and any(str(x).startswith("--files-from=") for x in _base):
                    _noff = [x for x in _base if not str(x).startswith("--files-from=")]
                    log_line(task_id,
                             "rsync 把清单里的父目录当成「没被请求」（rsync 3.2.x 的已知毛病），"
                             "这一路摘掉候选清单，退回全量对比重跑")
                    status.update({"index_used": False, "phase": "全量对比中", "streams": 1})
                    code, out = run_streaming(_noff, on_progress=on_progress,
                                              timeout=int(task.get("timeout", 86400)), key=task_id)
            if task_id in cancel_requested:
                cancel_requested.discard(task_id)
                log_line(task_id, "本轮已被手动停止")
                with cfg_lock:
                    task_cfg["last_run"] = time.time()
                    task_cfg["last_result"] = "cancelled"
                    task_cfg["last_error"] = "已手动停止这一轮"
                    save_config()
                status.update({"state": "cancelled", "finished": time.time(),
                               "pct": status.get("pct", 0), "phase": "", "speed": "", "eta": ""})
                relay_cleanup(task_id, relay_work, False)
                return {"ok": False, "cancelled": True}
            if step_kind == "cloud":
                # rclone 没有 rsync 那套统计行，用最后一条 stats 里的累计值
                f1 = int(cloud_tally["files"] or 0)
                s1 = fmt_bytes(cloud_tally["bytes"] or 0)
                deleted_total += int(cloud_tally["deletes"] or 0)
                if cloud_tally["errors"]:
                    code = code or 1
            else:
                f1, s1 = parse_stats(out)
            if task.get("hist_files"):
                for line in out.splitlines():
                    if "|" not in line:
                        continue
                    flag, _, name = line.partition("|")
                    flag = flag.strip()
                    name = name.strip()
                    if not name or ("/" in flag):
                        continue
                    # rsync 的 itemize 首字符还带方向：`>f` 是"收到本机"（拉取时看到），
                    # `<f` 是"发到对端"（推送时看到）。以前只认 `>f`，所以推送方向
                    # 永远只记得下目录、记不下文件——而推送才是用得最多的那个方向。
                    if flag.startswith("*deleting"):
                        op = "删除"
                    elif flag[:1] in ("<", ">", "c", "h") and flag[1:2] in ("f", "L"):
                        op = "新增" if "+" in flag[2:] else "更新"
                    elif flag.startswith("cd") or flag.startswith(".d"):
                        op = "目录"
                    else:
                        continue
                    if len(hist_items) < 800:
                        hist_items.append({"op": op, "path": name})
                    hist_total += 1
            if step_kind == "cloud":
                if seen_stats["n"]:
                    stats_seen = True
            elif re.search(r"Number of regular files transferred:", out):
                stats_seen = True
            if relay:
                # 两段搬的是同一批文件：取大的那份，别算成两倍
                total_files = max(total_files, int(f1 or 0))
            else:
                total_files += f1
            try:
                _m = re.search(r"Number of deleted files:\s*([\d,]+)", out)
                deleted_total += int(_m.group(1).replace(",", "")) if _m else 0
            except Exception:
                pass
            last_code = code
            # rsync 的英文统计行不进日志：调用方已经写了「结束：成功，本次传输 X 个文件 / Y」，
            # 混进 "Number of regular files transferred: 1" 对小白是噪音（删/改数量另算在 deleted_total）。
            _statre = re.compile(r"^(Number of (regular )?files transferred|Total transferred file size|"
                                 r"Total file size|Number of created files|Number of deleted files)\s*:", re.I)
            keep = [l for l in out.splitlines() if not l.lstrip().startswith("{")
                    and not _statre.match(l.strip())
                    and re.search(
                r"transferred file size|regular files transferred|deleted files|error|denied|failed|No space|Broken pipe", l, re.I)]
            if keep:
                log_line(task_id, "\n".join(keep))
            if relay:
                # 中转是两个独立引擎接力，各自把本段结果写一行，日志里才看得出先后
                _sz = str(s1 or "0")
                if _sz.replace(",", "").isdigit():
                    _sz = fmt_bytes(int(_sz.replace(",", "")))
                log_line(task_id, f"本段完成：{int(f1 or 0)} 个文件 / {_sz}")
            if not (code == 0 or code == 24):
                ok = False
                tail = ""
                for line in out.splitlines():
                    line = line.strip()
                    if line.startswith("rsync:"):
                        tail = line
                    elif line and not tail and not line.startswith("{"):
                        # rclone 的 JSON 统计行不是报错原因，别拿它当提示
                        tail = line
                if code == 255:
                    kind, hint = _classify_ssh_error(out)
                    err = f"连接对端失败（255）：{tail[:120] if tail else hint}"
                    if not cfg.get("portable_mode"):
                        log_line(task_id, f"  诊断：{hint}")
                else:
                    engine = "rclone" if step_kind == "cloud" else "rsync"
                    if step_kind == "cloud" and cloud_tally["errors"]:
                        err = explain_code(0, "rclone", cloud_mod.friendly(tail) if tail else "",
                                           cloud_tally["errors"])
                    elif step_kind == "cloud":
                        err = explain_code(code, "rclone", cloud_mod.friendly(tail) if tail else "")
                    else:
                        err = explain_code(code, "rsync", tail)
                if not (cfg.get("portable_mode") and code == 255):
                    log_line(task_id, f"  这一步失败：{err}")
                break
            if f1:
                if total_size in ("0",) or _size_bytes(s1) > _size_bytes(total_size):
                    total_size = s1

        if ok and status.get("index_used") and peer is not None and not relay:
            # 这一轮是对端按索引算的：让它顺手更新自己的索引，
            # 否则下一轮它还会说"这几个文件不一样"（rsync 判过就不传，但候选数会虚高）
            _remote_root = (task.get("dst") if direction == "push" else task.get("src")) or ""
            if _remote_root:
                index_refresh_peer(peer, _remote_root.rstrip("/"))

        portable = bool(cfg.get("portable_mode"))
        if not ok and portable and last_code == 255 and fail_kind not in ("hostkey", "auth"):
            ok = True
            err = ""
            portable_wait = True
            log_line(task_id, "对端不在线，本轮先跳过（便携模式：等它上线自动补）")
        else:
            portable_wait = False
        with cfg_lock:
            task_cfg["last_run"] = time.time()
            task_cfg["last_result"] = ("waiting" if portable_wait else ("ok" if ok else "error"))
            task_cfg["last_files"] = total_files
            task_cfg["last_size"] = total_size
            task_cfg["last_code"] = last_code
            if ok:
                fail_kind = ""
            elif not fail_kind:
                # 有些失败不是 rsync 返回的 255（比如预检阶段直接抛错），从文字里再认一次
                _k, _h = _classify_ssh_error((err or "") + "\n" + (tail or ""))
                fail_kind = _k if _k != "other" else ""
            task_cfg["last_kind"] = "" if ok else fail_kind
            task_cfg["last_error"] = "" if ok else (err or "同步失败")
            save_config()
        status.update({"state": "waiting" if portable_wait else ("ok" if ok else "error"),
                       "finished": time.time(),
                       "files": total_files, "size": total_size, "code": last_code,
                       "pct": 100 if ok else status.get("pct", 0),
                       "phase": "" if ok else status.get("phase", ""),
                       "speed": "", "eta": ""})
        relay_cleanup(task_id, relay_work, ok)
        _end_why = "" if ok or portable_wait else (f"（{err[:120]}）" if err else f"（rsync {last_code}）")
        _ts = str(total_size or "0")
        if _ts.replace(",", "").isdigit():
            _ts = fmt_bytes(int(_ts.replace(",", "")))
        log_line(task_id, f"结束：{'等对端上线' if portable_wait else ('成功' if ok else '失败')}，本次传输 {total_files} 个文件 / {_ts}{_end_why}")
        # WebDAV 的每个文件都要单独发一次请求，实测约 90 个/秒（LAB 真机：5000 个 54 秒），
        # 文件一多进度条看着像卡住，这里把预期说清楚，省得用户以为坏了。
        if ok and total_files >= 500 and "webdav" in (task.get("src_kind") or "", task.get("dst_kind") or ""):
            _mins = max(1, round(total_files / 90 / 60))
            log_line(task_id, f"提示：WebDAV 是一个文件一次通信，{total_files} 个文件大约要 "
                              f"{_mins} 分钟，进度条慢慢走是正常的")

        # 留档清理（双向模式或勾了历史版本）
        if direction == "both" or task.get("keep_versions"):
            keep = int(task.get("keep_days") or ARCHIVE_KEEP_DAYS)
            prune_archive(task["src"], keep)
            if direction in ("push", "both") and peer is not None:
                prune_remote(peer, task.get("dst") or task["src"], keep)

        # 通知：失败按「连续失败几次才通知」；成功按设置（all = 成功也发）
        n = cfg.get("notify") or {}
        # 空轮判定：文件数 0 且字节数确实为 0；只有删除动作的轮次不算"没变化"
        # 只有确实拿到了 rsync 的统计、且文件数/字节数都是 0、也没删东西，才算空轮；
        # 拿不到统计就不敢当空轮，宁可多发一条也别把该报的吞掉。
        empty_round = (stats_seen and total_files == 0 and _size_bytes(total_size) <= 0
                       and deleted_total == 0)
        try:
            threshold = max(1, min(50, int(n.get("fail_threshold") or 3)))
        except Exception:
            threshold = 3
        recovered_from = 0
        if ok:
            streak = 0
            recovered_from = int(task_cfg.get("fail_streak") or 0)
            if task_cfg.get("fail_streak"):
                with cfg_lock:
                    task_cfg["fail_streak"] = 0
        else:
            streak = int(task_cfg.get("fail_streak") or 0) + 1
            with cfg_lock:
                task_cfg["fail_streak"] = streak
            save_config()
        fail_notify = (not ok) and (streak % threshold == 0)
        if not ok and not fail_notify:
            log_line(task_id, f"连续失败第 {streak} 次，按设置攒到 {threshold} 次再通知")
        # 从「一直失败」转成「成功」时单独报一条：不然默认只在失败时通知，
        # 用户只知道它坏了，永远等不到它好的那条。
        if (ok and recovered_from > 0 and n.get("enabled") and n.get("recover", True)):
            send_notify(f"✅ 已恢复\n设备：{cfg['node_name']}\n任务：{task.get('name')}\n"
                        f"路径：{link_desc}\n"
                        f"之前连续失败 {recovered_from} 次，这一轮成功了\n"
                        f"时间：{time.strftime('%Y-%m-%d %H:%M')}")
            log_line(task_id, f"从连续失败 {recovered_from} 次里恢复，已发恢复通知")
        if empty_round and n.get("skip_empty", True) and ok:
            log_line(task_id, "本轮没有文件变化，按设置不发通知"
                             + ("（开始通知也没发）" if n.get("on_start") else ""))
        elif n.get("enabled") and ((ok and n.get("on") == "all") or (not ok and fail_notify)):
            head = "✅ 同步成功" if ok else "❌ 同步失败"
            body = (f"{head}\n设备：{cfg['node_name']}\n任务：{task.get('name')}\n"
                    f"路径：{link_desc}\n"
                    f"结果：{total_files} 个文件 / {total_size}\n时间：{time.strftime('%Y-%m-%d %H:%M')}")
            if not ok and task_cfg.get("last_error"):
                body += f"\n错误：{task_cfg['last_error']}"
            send_notify(body)

        if ok:
            retry_state.pop(task_id, None)
        else:
            schedule_retry(task, task_id)
        try:
            t0 = float(status.get("started") or time.time())
            history_append(task_id, {
                "t0": t0, "t1": time.time(), "dur": int(time.time() - t0),
                "ok": bool(ok), "code": last_code,
                "files": total_files, "size": str(total_size), "deleted": deleted_total,
                "empty": bool(empty_round), "portable_wait": bool(portable_wait),
                "error": (err or "")[:300],
                "items": hist_items if task.get("hist_files") else [],
                "items_total": hist_total,
                "conflicts": conflicts[:50],
                "conflict_count": len(conflicts),
            })
        except Exception:
            pass
        return {"ok": ok, "files": total_files, "size": total_size, "code": last_code}
    except subprocess.TimeoutExpired:
        log_line(task_id, "超时，已中断")
        status.update({"state": "error", "finished": time.time()})
        mark_failed(task_cfg or task, "error", "超时")
        schedule_retry(task, task_id)
        return {"ok": False, "error": "超时"}
    except Exception as e:
        log_line(task_id, f"异常：{e}")
        try:                                    # 带上栈，排障时不用猜是哪一行
            import traceback as _tb
            for _ln in _tb.format_exc().strip().splitlines()[-6:]:
                log_line(task_id, f"  {_ln}")
        except Exception:
            pass
        status.update({"state": "error", "finished": time.time()})
        mark_failed(task_cfg or task, "error", str(e))
        schedule_retry(task, task_id)
        return {"ok": False, "error": str(e)}
    finally:
        running[task_id] = False
        try:
            if task_cfg.pop("running_since", None) is not None:
                with cfg_lock:
                    save_config()
        except Exception:
            pass


def queue_run_when_free(task_id, manual=True, wait_limit=3600):
    """并发槽满了不直接拒绝，先排队，等前面的跑完自动开始。

    以前这里只回一句「同时最多跑 1 个任务」，小白点了「立即运行」看到失败，
    以为是程序坏了；其实只是别的任务占着（比如某轮卡在掉线的网盘上）。
    """
    with _run_queue_lock:
        if task_id in _run_queue:
            return max(1, len(_run_queue))
        _run_queue.append(task_id)
        pos = len(_run_queue)

    def go():
        end = time.time() + wait_limit
        while time.time() < end:
            with start_lock:
                busy = bool(running.get(task_id)) or task_id in pending_start
                free = running_count() < max_parallel()
            if busy:
                return
            if free and start_task_async(task_id, manual):
                with _run_queue_lock:
                    if task_id in _run_queue:
                        _run_queue.remove(task_id)
                log_line(task_id, "轮到空位了，这一轮手动触发开始跑")
                return
            time.sleep(2)
        with _run_queue_lock:
            if task_id in _run_queue:
                _run_queue.remove(task_id)
        log_line(task_id, f"等了 {int(wait_limit // 60)} 分钟一直没有空位，这一轮手动触发放弃了")

    threading.Thread(target=go, daemon=True).start()
    return pos


def running_count():
    return sum(1 for v in running.values() if v)


# 链路档位 → 同时开几路（真机实测出来的，不是拍脑袋）：
#   千兆 4 路 101MB/s（已贴线速），2.5G 5 路 131MB/s（瓶颈在 CPU 和磁盘写，再加路数反而掉）
AUTO_STREAMS = {"100m": 2, "1000m": 4, "2500m": 4, "10g": 6}


def streams_count():
    """一条任务同时开几条连接搬。0/空 = 自动按链路档位决定；1 = 老样子（单流）。"""
    try:
        v = int(cfg.get("streams") or 0)
    except Exception:
        v = 0
    if v <= 0:
        return AUTO_STREAMS.get(str(cfg.get("bw_profile") or "1000m"), 3)
    return max(1, min(6, v))


def max_parallel():
    try:
        return max(1, min(10, int(cfg.get("max_parallel") or 1)))
    except Exception:
        return 1


def retry_cfg():
    try:
        times = max(1, min(10, int(cfg.get("retry_times") or 3)))
    except Exception:
        times = 3
    try:
        base = max(5, min(3600, int(cfg.get("retry_delay") or 60)))
    except Exception:
        base = 60
    return times, base


def schedule_retry(task, tid):
    """失败后隔一会儿自己再试，不用干等下一个同步间隔（公网瞬断很常见）。"""
    if not cfg.get("retry_enabled"):
        return
    times, base = retry_cfg()
    st = retry_state.setdefault(tid, {"tries": 0, "at": 0})
    if st["tries"] >= times:
        log_line(tid, f"  自动重试已用完（{times} 次），等下一个同步间隔")
        retry_state.pop(tid, None)
        return
    st["tries"] += 1
    delay = min(base * (2 ** (st["tries"] - 1)), 3600)
    st["at"] = time.time() + delay
    log_line(tid, f"  将在 {delay} 秒后自动重试（第 {st['tries']} 次，最多 {times} 次）")


def start_task_async(task_id, manual=False):
    with start_lock:
        if running.get(task_id) or task_id in pending_start:
            return False
        if running_count() >= max_parallel():
            return False
        pending_start.add(task_id)

    def go():
        # 注意：这里不能提前把 pending_start 清掉。清早了、running 又还没置位，
        # 中间那段空窗里再点一次就会被放行，两个 rsync 同时往一个目录写。
        # 交给 run_task 在 running[task_id] = True 的同一刻清（见下）。
        try:
            run_task(task_id, manual)
        except Exception as e:
            # 线程里抛出去的异常只会打到 stderr，打包成 exe 后连控制台都没有，
            # 表现就是「点了没反应」。至少留一行日志 + 错误原因。
            import traceback
            try:
                log_line(task_id, f"这一轮没跑起来：{type(e).__name__}: {e}")
                traceback.print_exc()
            except Exception:
                pass
        finally:
            with start_lock:
                pending_start.discard(task_id)

    threading.Thread(target=go, daemon=True).start()
    return True


_VOL_PROBE = {"at": 0.0}


def probe_volumes_external():
    """开一个新的同程序进程，让它替我们看一眼现在插着什么盘。

    真机踩过的一个怪事：U 盘拔了再插，资源管理器能看到 D:、系统分区别里也有它，
    但一直跑着的这个进程里 GetLogicalDrives 就是没有这个盘符，任务一遍遍报
    "这块盘现在不在位"，只有重启程序才好。既然是"这个进程看到的视图旧了"，
    那就开个新进程去问——新进程看到的世界一定是新的。
    """
    if not IS_WIN or not _sys.executable:
        return None
    tmp = ""
    try:
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix="syncark-vol-", suffix=".json")
        os.close(fd)
        flags = 0x08000000          # CREATE_NO_WINDOW：别弹黑框出来吓人
        p = subprocess.run([_sys.executable, "--probe-volumes", tmp],
                           capture_output=True, timeout=20, creationflags=flags)
        if p.returncode != 0:
            return None
        with open(tmp, "r", encoding="utf-8") as f:
            data = json.loads(f.read() or "{}")
        return [v for v in (data.get("volumes") or []) if isinstance(v, dict)]
    except Exception:
        return None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:
                pass


def volumes_now():
    """本进程看到的卷；一个都看不到时，换个新进程再问一次。"""
    if _list_volumes is None:
        return []
    try:
        vols = [v for v in _list_volumes() if isinstance(v, dict)]
    except Exception:
        vols = []
    if vols or not IS_WIN:
        return vols
    now = time.time()
    if now - _VOL_PROBE["at"] < 8:      # 没插盘时别每轮都开进程
        return vols
    _VOL_PROBE["at"] = now
    fresh = probe_volumes_external()
    if fresh:
        names = "、".join((v.get("name") or v.get("mountpoint") or "?") for v in fresh)
        if names != _VOL_PROBE.get("last"):      # 同一件事只记一次，别刷日志
            _VOL_PROBE["last"] = names
            log_line("system", f"这个进程看不到外接盘，换了个新进程去问，发现 {len(fresh)} 个：{names}"
                               "（Windows 拔插后的老毛病，必要时会自动重启一次）")
        return fresh
    _VOL_PROBE["last"] = ""
    return vols


def volume_blind(v):
    """探针说这块盘在，这个进程自己却打不开它的目录。

    Windows 上拔了再插，长期跑着的进程会一直抱着旧的盘视图：GetLogicalDrives 里没它、
    os.path.isdir("D:\\") 也报不存在，但新开的进程一切正常（真机实测：
    资源管理器、python、程序自己的探针都能看到，只有主进程瞎）。
    这种进程级的老花，唯一的解法是换一个新进程——所以直接自动重启一次。
    """
    mp = (v.get("mountpoint") or "").rstrip("\\")
    if not mp:
        return False
    return not os.path.isdir(mp)


_restarting = {"flag": False}


def self_restart(reason):
    """自己重启一次：起一个新进程，接着老进程退出。"""
    if _restarting["flag"]:
        return
    _restarting["flag"] = True
    log_line("system", f"{reason}；3 秒后自动重启一次，重启完会补跑「插上就跑」的任务")
    running_now = [t for t in list(cfg.get("tasks", [])) if running.get(t["id"])]
    if running_now:
        log_line("system", "现在还有任务在跑，等它们跑完再重启")
    def _do():
        for _ in range(60):
            if not [t for t in list(cfg.get("tasks", [])) if running.get(t["id"])]:
                break
            time.sleep(2)
        time.sleep(1.5)
        try:
            flags = 0x08000000 if IS_WIN else 0
            # --restarted：告诉新进程"老进程正在退"，让它等端口让出来再起
            subprocess.Popen([_sys.executable] + (["--silent", "--restarted"] if IS_WIN else []),
                             creationflags=flags, close_fds=True)
        except Exception as e:
            log_line("system", f"自动重启没起来：{e}，请手动退出再打开一次")
            _restarting["flag"] = False
            return
        time.sleep(2)
        os._exit(0)
    threading.Thread(target=_do, daemon=True).start()


def fire_attach(v):
    """一块盘刚出现：把盯着它的任务都点着。代理上报和本机轮询共用这一份逻辑。"""
    label = v.get("label") or v.get("name") or "未命名卷"
    mp = v.get("mountpoint") or ""
    hit = []
    near = []
    for t in list(cfg.get("tasks", [])):
        if t.get("src_kind") != "removable" or not t.get("enabled") or t.get("paused"):
            continue
        if t.get("trigger") != "attach":
            continue
        if t.get("volume_key") not in (v.get("key"), v.get("label"), v.get("uuid"), mp):
            near.append(t)
            continue
        if volume_blind(v):
            # 盘是插上了，但这个进程已经打不开它（拔插后进程视图变旧），
            # 硬跑只会报"目录不存在"。重启一次世界就对了。
            log_line(t["id"], f"{label} 插上了，但这个进程已经看不到它的目录（{mp}），这次先不跑")
            self_restart(f"{label} 插上了，但这个进程的盘视图还停在拔之前")
            continue
        if start_task_async(t["id"], manual=False):
            hit.append(t["id"])
            log_line(t["id"], f"{label} 插上了，按规则立刻开跑")
    if near and not hit:
        # 盘插上了、也记了日志，但任务不跑——这种情况最费人：用户完全不知道为什么。
        # 把对不上的地方直接写进日志，省得去猜。
        for t in near[:3]:
            log_line(t["id"],
                     f"{label}（{mp}）插上了，但这个任务绑的卷身份是 {t.get('volume_key') or '空'}，"
                     f"现在这块盘的身份是 {v.get('key') or '空'}，对不上，所以没跑。"
                     f"到任务编辑里重新选一次这块盘就好。")
    return hit


def poll_local_volumes():
    """不装代理也能"插上就跑"：容器自己每几秒看一眼，多出来一块盘就触发。

    前提是这块盘的挂载点（或它的上一级，比如 /media）已经 bind mount 进容器。
    群晖、威联通、飞牛这类 NAS 插上 U 盘会自动挂到 /volumeUSB1 之类，只要把它挂进来就行。
    """
    global local_volumes, local_vol_keys
    if not module_on("removable") or _list_volumes is None:
        return []
    if agent_online():          # 代理在跑就让代理负责，避免同一块盘触发两遍
        return []
    vols = volumes_now()
    keys = {v.get("key") for v in vols if v.get("key")}
    fired = []
    # 先把卷列表换成本轮结果，再触发任务：fire_attach 会在新线程里立刻跑 run_task，
    # 而 run_task 要靠 local_volumes 把卷标换算成挂载点。顺序反过来就会
    # "日志写着插上了、任务却没跑"（真机踩过：同一块盘连续插拔三次只跑成功第一次）。
    local_volumes = vols
    first = local_vol_keys is None
    for v in vols:
        if v.get("key") and v["key"] not in (local_vol_keys or set()):
            label = v.get("label") or v.get("name") or "未命名卷"
            if first:
                # 程序刚起来时已经插着的盘也要跑一遍：不然一重启，"插上就跑"就漏了
                log_line("system", f"启动时已经插着：{label} → {v.get('mountpoint')}")
            else:
                log_line("system", f"检测到接入：{label} → {v.get('mountpoint')}")
            fired += fire_attach(v)
    local_vol_keys = keys
    return fired


_win_skip = {}


def scheduler_loop():
    try:
        poll_local_volumes()
    except Exception:
        pass
    tick = 0
    while True:
        try:
            tick += 1
            if tick % 2 == 1:      # 循环 3 秒一次，卷扫描 6 秒一次，别把 NAS 的盘吵醒
                poll_local_volumes()
            now = time.time()
            for t in list(cfg.get("tasks", [])):
                if not t.get("enabled") or t.get("paused") or running.get(t["id"]) or t["id"] in pending_start:
                    continue
                if t.get("trigger") == "manual":     # 仅手动：只认「立即同步」，定时器不管它
                    continue
                tid = t["id"]
                if not in_window(t):
                    # 不在允许时段：跳过这一轮，一小时只提醒一次，免得日志刷屏
                    if now - _win_skip.get(tid, 0) > 3600:
                        _win_skip[tid] = now
                        log_line(tid, f"当前不在允许时段（{t.get('window_from') or '—'}–{t.get('window_to') or '—'}），这轮跳过")
                    continue
                rs = retry_state.get(tid) or {}
                due = float(rs.get("at") or 0)
                if due:
                    if now < due or running_count() >= max_parallel():
                        continue
                    retry_state[tid] = {"tries": rs.get("tries", 0), "at": 0}
                    start_task_async(tid)
                    continue
                if now - float(t.get("last_run") or 0) >= int(t.get("interval", 300)):
                    if running_count() >= max_parallel():
                        continue
                    start_task_async(tid)
        except Exception as e:
            print("scheduler error:", e, flush=True)
        time.sleep(3)


def peer_port_open(peer, timeout=3):
    """只看端口通不通，比 SSH 登录快得多，用来判断"对端回没回来"。"""
    try:
        with socket.create_connection((str(peer["host"]), int(peer.get("port") or SSH_PORT)),
                                      timeout=timeout):
            return True
    except Exception:
        return False


startup_state = {"phase": "idle", "last_try": 0, "waited": 0}


def startup_kick():
    """开机即同步：等对端上线后立刻把所有任务先跑一轮，然后交回正常调度。"""
    if not cfg.get("startup_sync"):
        startup_state["phase"] = "off"
        return
    try:
        delay = max(0, min(600, int(cfg.get("startup_delay") or 15)))
    except Exception:
        delay = 15
    startup_state.update({"phase": "waiting", "waited": 0})
    time.sleep(delay)
    backoff = [10, 20, 30, 60]
    round_no = 0
    up = []
    while True:
        peers = list(cfg.get("peers", []))
        up = [p for p in peers if peer_port_open(p)] if peers else []
        if up:
            break
        round_no += 1
        startup_state.update({"phase": "waiting", "last_try": time.time(), "waited": round_no})
        if round_no in (1, 3) or round_no % 10 == 0:
            log_line("system", "还没发现对端，等待上线中…")
        time.sleep(backoff.pop(0) if backoff else 300)

    ups = {p["id"] for p in up}
    startup_state["phase"] = "kicked"
    log_line("system", f"对端已上线（{up[0].get('name')}），开始第一轮同步")

    # 排队，一个一个跑。以前是「一次性全部 start」，超过 max_parallel 的会被挡掉，
    # 而且被挡了也不吭声——用户看到的就是"开机只同步了第一个任务，其余干等着下一个间隔"。
    queue = [t for t in list(cfg.get("tasks", []))
             if t.get("enabled") and not t.get("paused")
             and (not t.get("peer_id") or t.get("peer_id") in ups)]
    if not queue:
        startup_state["phase"] = "done"
        return
    log_line("system", f"开机同步排队 {len(queue)} 个任务，按顺序跑")
    deadline = time.time() + 6 * 3600      # 兜底：最多排六小时，剩下的交回正常调度
    while queue and time.time() < deadline:
        t = queue[0]
        if start_task_async(t["id"]):
            queue.pop(0)
            log_line("system", f"开机同步：轮到「{t.get('name')}」，还剩 {len(queue)} 个")
        time.sleep(3)
    if queue:
        log_line("system", f"开机同步排队超过 6 小时，剩下 {len(queue)} 个交给正常调度")
        startup_state["phase"] = "timeout"
    else:
        log_line("system", "开机第一轮同步已全部跑完，交回正常调度")
        startup_state["phase"] = "done"


done_state = {"armed": False, "since": 0, "last_running": 0}


def done_loop():
    """所有任务都停下、且安静了 N 分钟，发一条"可以关机了"。"""
    while True:
        try:
            n = cfg.get("notify") or {}
            now = time.time()
            any_running = any(running.values())
            if any_running:
                if not done_state["armed"]:
                    done_state["armed"] = True
                    done_state["since"] = now
                done_state["last_running"] = now
            elif done_state["armed"] and n.get("done_enabled"):
                try:
                    idle_min = max(1, min(240, int(n.get("done_idle_min") or 3)))
                except Exception:
                    idle_min = 3
                if now - float(done_state["last_running"] or now) >= idle_min * 60:
                    tasks = [t for t in cfg.get("tasks", [])
                             if (t.get("last_run") or 0) >= float(done_state["since"]) - 1]
                    if tasks and (cfg.get("notify") or {}).get("enabled"):
                        files = sum(int(t.get("last_files") or 0) for t in tasks)
                        bad = [t for t in tasks if t.get("last_result") == "error"]
                        if files == 0 and not bad and n.get("skip_empty", True):
                            log_line("system", "本轮没有文件变化，不发「可以关机」提醒")
                            done_state["armed"] = False
                            time.sleep(10)
                            continue
                        lines = [f"{'⚠️ 有任务失败，先看一眼' if bad else '✅ 同步完成，可以关机带走了'}",
                                 f"设备：{cfg['node_name']}",
                                 f"{len(tasks)} 个任务 · 共 {files} 个文件"]
                        for t in tasks:
                            lines.append(f"· {t.get('name')}：{t.get('last_files', 0)} 个 / "
                                         f"{t.get('last_size', '0')}" + ("（失败）" if t.get("last_result") == "error" else ""))
                        lines.append(f"时间：{time.strftime('%Y-%m-%d %H:%M')}")
                        text = "\n".join(lines)
                        chans = notify_channels()
                        for ch in chans:
                            send_to_channel(ch, text, "syncark")
                        log_line("system", "已发送「同步完成」提醒")
                    done_state["armed"] = False
        except Exception as e:
            print("done_loop error:", e, flush=True)
        time.sleep(10)


def peer_online(peer):
    # 没有 shell 的对端（Windows 当接收端）：SSH 能连上、SFTP 能开，就算在线
    if not _peer_has_shell(peer, timeout=6):
        try:
            _cli, _sftp = peer_sftp(peer, timeout=8)
            try:
                _sftp.close()
            finally:
                _cli.close()
            return True
        except Exception:
            return False
    try:
        r = subprocess.run(ssh_prefix(peer) + [f"{SYNC_USER}@{peer['host']}", "echo LAN_SYNC_OK"],
                           capture_output=True, text=True, timeout=10)
        return "LAN_SYNC_OK" in (r.stdout or "")
    except Exception:
        return False


def monitor_loop():
    while True:
        n = cfg.get("notify") or {}
        try:
            hours = float(n.get("offline_hours") or 0)
        except Exception:
            hours = 0
        for p in list(cfg.get("peers", [])):
            try:
                online = peer_online(p)
            except Exception:
                online = False
            p["online"] = online
            p["checked"] = time.time()
            if online:
                p.pop("offline_since", None)
                p["offline_alerted"] = False
                continue
            if not p.get("offline_since"):
                p["offline_since"] = time.time()
            offline_for = time.time() - p["offline_since"]
            if (n.get("enabled") and n.get("offline_enabled") and hours > 0
                    and not p.get("offline_alerted") and offline_for >= hours * 3600):
                p["offline_alerted"] = True
                send_notify(
                    f"⚠️ 对端离线提醒\n设备：{cfg['node_name']}\n对端：{p.get('name')}（{p.get('host')}）\n"
                    f"已连续 {max(1, int(offline_for // 3600))} 小时无法连接，同步已停\n"
                    f"时间：{time.strftime('%Y-%m-%d %H:%M')}")
                save_config()
        time.sleep(20)


# ---------------------------------------------------------------- 配对 / 发现
def http_json(url, payload=None, timeout=4):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or "{}")


def discover(port=WEB_PORT):
    my_ip = local_ip()
    net = my_ip.rsplit(".", 1)[0]
    found = []

    def probe(i):
        ip = f"{net}.{i}"
        if ip == my_ip:
            return None
        try:
            info = http_json(f"http://{ip}:{port}/api/info", timeout=1.2)
            info["ip"] = ip
            info["web_port"] = port
            return info
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        for r in ex.map(probe, range(1, 255)):
            if r:
                found.append(r)
    known = {p["host"] for p in cfg.get("peers", [])}
    for f in found:
        f["paired"] = f["ip"] in known
    return found


def accept_peer_key(key, name, host):
    """出站配对时把对端回给我们的公钥收进本机：写 authorized_keys + 记 incoming。

    以前只有「别人配进来」这条路才收公钥，自己主动配别人时对端公钥根本没留下，
    结果同一个配对码只打通单向，反向往回推必须对方再来配一次。
    按公钥去重（同名多实例各自一把钥），上限 50。
    """
    key = (key or "").strip()
    if not key.startswith("ssh-"):
        return False
    try:
        add_authorized_key(key)
    except Exception as e:
        log_line("system", f"保存对端公钥失败：{e}")
        return False
    added = False
    with cfg_lock:
        inc = list(cfg.get("incoming") or [])
        same = next((i for i in inc if i.get("key") == key), None)
        if same:
            same["name"] = name
            same["at"] = time.time()
            same["host"] = host
        else:
            inc.append({"name": name, "at": time.time(), "key": key, "host": host})
            added = True
        if len(inc) > 50:
            inc = inc[-50:]
        cfg["incoming"] = inc
        save_config()
    return added


def auto_serve(reason):
    """配对成功就说明有对端要往这台推：Windows 上把内置接收端拉起来（含端口放行）。"""
    if not IS_WIN or serve_running():
        return False
    with cfg_lock:
        cfg.setdefault("serve", {})["enabled"] = True
        save_config()
    if sftpd_ctl("start"):
        log_line("system", f"[接收端] {reason}，已自动打开接收端（端口 {recv_port()}）")
        return True
    log_line("system", "[接收端] 自动打开失败，请到设置里手动开启")
    return False


def pair_with(host, code, web_port=WEB_PORT):
    """主动向对端发起配对：把本机公钥交给对端，对端校验配对码后加入 authorized_keys。"""
    info = http_json(f"http://{host}:{web_port}/api/info", timeout=4)
    resp = http_json(f"http://{host}:{web_port}/api/pair_request", {
        "code": str(code).strip(),
        "pubkey": pubkey(),
        "from_name": cfg["node_name"],
    }, timeout=6)
    if not resp.get("ok"):
        raise RuntimeError(resp.get("error") or "对端拒绝了配对")
    peer = {
        "id": new_id("p"),
        "name": resp.get("node_name") or info.get("node_name") or host,
        "host": host,
        "port": int(resp.get("ssh_port") or SSH_PORT),
        "web_port": web_port,
        "shell": bool(info.get("shell", True)),
        "os": info.get("os") or "linux",
        "online": True,
        "checked": time.time(),
    }
    with cfg_lock:
        cfg["peers"] = [p for p in cfg["peers"] if p["host"] != host]
        cfg["peers"].append(peer)
        save_config()
    peer["online"] = peer_online(peer)
    log_line("system", f"已与 {peer['name']}（{host}）配对"
                       + ("，连接正常" if peer["online"] else
                          "，但登录还被拒：对方需要重启容器或刷新已配对公钥（对方是 2.6.0 及更早版本时会出现）"))
    # 1.6.3：出站配对也要把反向通道建起来
    #   ① 对端在 /api/pair_request 里回了它自己的公钥 → 收下（对方 1.6.3+ 才有）
    #   ② 本机接收端顺手打开，这样对方立刻能往这台推，不用再拿本机配对码配一次
    peer_key = str(resp.get("pubkey") or "").strip()
    if peer_key:
        accept_peer_key(peer_key, peer["name"], host)
        auto_serve(f"已与 {peer['name']} 配对")
    else:
        log_line("system", f"{peer['name']} 版本较旧，没回公钥：反向往回推需要对方也用本机的配对码配一次")
    with cfg_lock:
        save_config()
    return peer


SSH_HOME = Path(os.environ.get("SSH_HOME", f"/home/{SYNC_USER}/.ssh"))


def ensure_sync_account():
    """Windows 版不做接收端（对端往这台机器推），没有 sshd 也没有同步账号这回事。"""
    if IS_WIN:
        return
    """同步账号必须是"能用密钥登录"的普通账号。

    基础镜像里自带一个 sync 系统账号（家目录 /sbin、密码锁定），
    sshd 会直接判定 "account is locked" / "invalid user" 拒绝登录，
    所以这里把被占用的同名账号改造成正常账号。
    """
    import pwd
    actions = []
    want_home = str(SSH_HOME.parent)
    try:
        rec = pwd.getpwnam(SYNC_USER)
    except KeyError:
        return actions
    path = Path(os.environ.get("PASSWD_FILE", "/etc/passwd"))
    try:
        lines = path.read_text("utf-8").splitlines()
    except Exception:
        return actions
    changed = False
    for i, line in enumerate(lines):
        f = line.split(":")
        if not f or f[0] != SYNC_USER or len(f) < 7:
            continue
        if f[5] != want_home:
            actions.append(f"家目录 {f[5]} → {want_home}")
            f[5] = want_home
            changed = True
        if f[6] not in ("/bin/sh", "/bin/bash"):
            actions.append(f"登录 shell {f[6]} → /bin/sh")
            f[6] = "/bin/sh"
            changed = True
        if f[1].startswith("!") or f[1].startswith("*"):
            actions.append("解锁账号（原密码字段被标记为锁定）")
            f[1] = "x"
            changed = True
        if changed:
            lines[i] = ":".join(f)
        break
    if changed:
        try:
            tmp = path.with_suffix(".lansync")
            tmp.write_text("\n".join(lines) + "\n", "utf-8")
            tmp.replace(path)
        except Exception as e:
            log_line("system", f"改写 /etc/passwd 失败：{e}")
            return actions
    # /etc/shadow 里如果也被标成锁定，一并解开（密码登录本来就关着，不影响安全）
    spath = Path(os.environ.get("SHADOW_FILE", "/etc/shadow"))
    try:
        if spath.exists():
            slines = spath.read_text("utf-8", "ignore").splitlines()
            s_changed = False
            for i, line in enumerate(slines):
                f = line.split(":")
                if f and f[0] == SYNC_USER and len(f) > 1 and (f[1].startswith("!") or f[1] == "*"):
                    f[1] = "x"
                    slines[i] = ":".join(f)
                    s_changed = True
                    actions.append("解锁 /etc/shadow 里的账号")
                    break
            if s_changed:
                spath.write_text("\n".join(slines) + "\n", "utf-8")
    except Exception:
        pass
    try:
        SSH_HOME.parent.mkdir(parents=True, exist_ok=True)
        import shutil as _sh
        _sh.chown(SSH_HOME.parent, user=SYNC_USER)
        os.chmod(SSH_HOME.parent, 0o755)
    except Exception:
        pass
    if actions:
        log_line("system", f"已修正同步账号 {SYNC_USER}：" + "；".join(actions))
    return actions


def key_fingerprint(line):
    """把一行公钥算成 SHA256:xxxx（和 ssh-keygen -lf 一致），不泄露公钥本身。"""
    import base64
    import hashlib
    try:
        parts = line.strip().split()
        if len(parts) < 2:
            return ""
        blob = base64.b64decode(parts[1] + "==")
        return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    except Exception:
        return ""


def authorized_fingerprints():
    try:
        lines = [l for l in AUTH_KEYS.read_text("utf-8").splitlines() if l.strip().startswith("ssh-")]
    except Exception:
        return []
    return [{"fp": key_fingerprint(l), "comment": " ".join(l.split()[2:])[:60]} for l in lines]


def apply_authorized_keys():
    """把 /ssh 里的公钥同步到 sshd 真正读取的位置。

    配对是运行中发生的，而 sshd 只认 ~/.ssh/authorized_keys；
    只在容器启动时拷一次的话，新配对的机器要等重启才能登进来。
    """
    if not AUTH_KEYS.exists():
        return False
    try:
        SSH_HOME.mkdir(parents=True, exist_ok=True)
        target = SSH_HOME / "authorized_keys"
        target.write_text(AUTH_KEYS.read_text("utf-8"), "utf-8")
        target.chmod(0o600)
        try:
            SSH_HOME.chmod(0o700)
        except Exception:
            pass
        try:
            import shutil as _sh
            _sh.chown(SSH_HOME, user=SYNC_USER)
            _sh.chown(target, user=SYNC_USER)
        except Exception:
            pass
        return True
    except Exception as e:
        log_line("system", f"公钥落位失败：{e}")
        return False


def add_authorized_key(key):
    AUTH_KEYS.parent.mkdir(parents=True, exist_ok=True)
    key = key.strip()
    if not key.startswith("ssh-"):
        raise ValueError("公钥格式不对")
    existing = AUTH_KEYS.read_text("utf-8").splitlines() if AUTH_KEYS.exists() else []
    if key not in existing:
        existing.append(key)
        AUTH_KEYS.write_text("\n".join(existing) + "\n", "utf-8")
        AUTH_KEYS.chmod(0o600)
        apply_authorized_keys()


def remove_authorized_key(key):
    """把某个公钥从 authorized_keys 里摘掉（解除配对时用），返回是否真的删了东西。"""
    key = (key or "").strip()
    if not key.startswith("ssh-"):
        return False
    core = " ".join(key.split()[:2])
    try:
        lines = AUTH_KEYS.read_text("utf-8").splitlines()
    except Exception:
        return False
    keep = [l for l in lines if " ".join(l.split()[:2]) != core]
    if len(keep) == len(lines):
        return False
    AUTH_KEYS.write_text("\n".join(keep) + ("\n" if keep else ""), "utf-8")
    AUTH_KEYS.chmod(0o600)
    apply_authorized_keys()
    return True


def sshd_ctl(action):
    if IS_WIN:
        return
    try:
        subprocess.run(["bash", SSHD_CTL, action], capture_output=True, timeout=20)
    except Exception:
        pass


def sshd_running():
    if IS_WIN:
        return False
    try:
        r = subprocess.run(["bash", SSHD_CTL, "status"], capture_output=True, text=True, timeout=10)
        return "running" in (r.stdout or "")
    except Exception:
        return False


# ---------------------------------------------------------------- 内置接收端（Windows）
# Windows 没有 sshd：要让它能"被别人推"，就在进程内起一个最小 SFTP 服务（见 sftpd.py）。
# Linux 版不受影响，这一组函数只有 Windows 的开关会用到。
_sftpd = None


def _sftpd_mod():
    global _sftpd
    if _sftpd is None:
        try:
            import sftpd as _m
            _sftpd = _m
        except Exception as e:
            log_line("system", f"接收端模块加载失败：{e}")
            _sftpd = False
    return _sftpd if _sftpd else None


def serve_cfg():
    s = cfg.get("serve") or {}
    try:
        port = int(s.get("port") or SERVE_PORT)
    except (TypeError, ValueError):
        port = SERVE_PORT
    return {"enabled": bool(s.get("enabled", False)), "port": port}


def sftpd_ctl(action):
    """start / stop 内置接收端。返回是否成功，失败原因写在系统日志里。"""
    m = _sftpd_mod()
    if m is None:
        return False

    def _say(s):
        log_line("system", s)

    if action == "start":
        if not AUTH_KEYS.exists() or not AUTH_KEYS.read_text("utf-8").strip():
            log_line("system", "接收端没开：还没有任何对端配对过，先让别人用配对码连进来")
            return False
        started = m.start(serve_cfg()["port"], KEY_FILE, AUTH_KEYS, _say)
        if started:
            # 起监听之后必须对一遍防火墙：端口换过（改过 SERVE_PORT / 被占用自动换）
            # 或同机多实例时，放行规则可能还指着老端口，界面显示"已开启"但外面连不进来。
            # 以前只有设置页手动开关那一处会放行，配对自动开、开机自愈这两条路都漏了。
            # 放行可能弹 UAC（最长等 180 秒），扔后台线程，别把响应卡住。
            # 失败只记日志，不影响接收端本身。
            def _fw_bg():
                try:
                    ok, msg = firewall_recv_open()
                    if ok:
                        log_line("system", f"[接收端] 端口 {serve_cfg()['port']} 已放行（{msg}）")
                    else:
                        log_line("system", f"[接收端] 端口 {serve_cfg()['port']} 没放行：{msg}")
                except Exception as e:
                    log_line("system", f"[接收端] 检查防火墙时出错：{e}")
            threading.Thread(target=_fw_bg, daemon=True).start()
        return started
    return m.stop(_say)


def serve_running():
    m = _sftpd_mod()
    return bool(m and m.running())


def recv_port():
    """对外公布"往我这推，连哪个端口"：Windows 是内置接收端，Linux 是 sshd。"""
    return serve_cfg()["port"] if IS_WIN else int(cfg.get("ssh_port") or SSH_PORT)


# ---------------------------------------------------------------- HTTP
BOOT_TS = time.time()


def effective_role():
    """这条船是什么角色：node（默认）还是 hub。环境变量优先，方便同一个镜像换身份。"""
    r = (os.environ.get("SYNCARK_ROLE") or cfg.get("role") or "node").strip().lower()
    return r if r in ("node", "hub") else "node"


def federation_payload():
    """给总舵（或脚本）看的一份「这条船现在怎么样」。

    只读、不含密码和密钥。1.6.0 的总舵就用它做设备目录和状态汇聚，
    这样到时候不用再改被控端，只加一个轮询。
    """
    tasks = cfg.get("tasks") or []
    run_ids = set(running.keys())
    last = []
    for t in tasks:
        last.append({
            "id": t.get("id"), "name": t.get("name"),
            "enabled": bool(t.get("enabled", True)),
            "desired": t.get("desired") or ("paused" if t.get("paused") else "running"),
            "running": t.get("id") in run_ids,
            "last_run": t.get("last_run") or 0,
            "last_result": t.get("last_result") or "",
            "last_kind": t.get("last_kind") or "",
            "last_files": t.get("last_files") or 0,
            "last_size": t.get("last_size") or "0",
            "last_error": (t.get("last_error") or "")[:200],
        })
    return {
        "ok": True,
        "schema": 1,
        "node_id": cfg.get("node_id") or "",
        "node_name": cfg.get("node_name") or "",
        "role": effective_role(),
        "version": APP_VERSION,
        # 构建时间取镜像里 app.py 的落盘时间：多阶段构建每层都新写文件，等价于镜像构建时刻
        "build": BUILD_TIME,
        "runtime": RUNTIME_DESC,
        "platform": "windows" if IS_WIN else ("macos" if (plat and getattr(plat, "IS_MAC", False)) else "linux"),
        "ts": time.time(),
        "uptime": int(time.time() - BOOT_TS),
        # 总舵要能在这台船上新建/修改任务：把可选项和现有任务定义一并报上去，
        # 只报名字和 id，网盘/WebDAV 的地址和口令一律不出去。
        "modules": {k: bool((cfg.get("modules") or {}).get(k)) for k in
                    ("cloud", "webdav", "removable", "mobile", "notify")},
        "peers": [{"id": x.get("id"), "name": x.get("name"), "online": bool(x.get("online"))}
                  for x in (cfg.get("peers") or [])],
        "davs": [{"id": x.get("id"), "name": x.get("name")} for x in (cfg.get("davs") or [])],
        "cloud_remotes": list((cfg.get("cloud") or {}).get("remotes") or [])[:40],
        "defs": [{k: t.get(k) for k in
                  ("id", "name", "src_kind", "direction", "src", "dst", "peer_id", "interval",
                   "trigger", "enabled", "dst_kind", "dst_cloud_remote", "dst_cloud_path",
                   "dst_dav_id", "dst_dav_path", "excludes", "delete")}
                 for t in tasks][:200],
        "tasks": {
            "total": len(tasks),
            "running": len(run_ids),
            "paused": sum(1 for t in tasks if t.get("paused")),
            "failed": sum(1 for x in last if x["last_result"] == "error"),
            "ok": sum(1 for x in last if x["last_result"] == "ok"),
        },
        "last": last[:200],
    }


def hub_status_payload():
    h = cfg.get("hub") or {}
    st = hub_mod.status() if hub_mod else {}
    return {
        "ok": True,
        "configured": bool(h.get("url") and h.get("token")),
        "url": h.get("url") or "",
        "mode": h.get("mode") or "L0",
        "group": h.get("group") or "",
        "local_override": bool(h.get("local_override")),
        "joined_at": h.get("joined_at") or 0,
        "last_report": st.get("last_report") or 0,
        "last_ok": st.get("last_ok") or 0,
        "error": st.get("error") or "",
        "hub_version": st.get("hub_version") or "",
        "node_id": cfg.get("node_id") or "",
    }


def apply_hub_action(a):
    """总舵发来的远程动作。只认白名单，认不出来就回拒绝原因。"""
    kind = (a.get("kind") or "").strip()
    try:
        pl = json.loads(a.get("payload") or "{}")
    except Exception:
        pl = {}
    tid = pl.get("task_id") or pl.get("id") or ""
    if kind == "task_save":
        task = pl.get("task") or {}
        if not task:
            return False, "总舵没带任务内容"
        res = api_task_save(task)
        if not res.get("ok"):
            return False, res.get("error") or "保存失败"
        log_line("system", f"总舵下发任务「{res['task'].get('name')}」")
        return True, "已保存"
    if kind == "task_delete":
        tids = pl.get("task_id") or ""
        with cfg_lock:
            gone = next((x for x in (cfg.get("tasks") or []) if x.get("id") == tids), None)
            if not gone:
                return False, "本机没有这个任务"
            cfg["tasks"] = [x for x in cfg["tasks"] if x.get("id") != tids]
            save_config()
        log_line("system", f"总舵删除任务「{gone.get('name')}」")
        return True, "已删除"
    if kind in ("pause", "resume", "run", "cancel"):
        t = next((x for x in (cfg.get("tasks") or []) if x.get("id") == tid), None)
        if not t:
            return False, "本机没有这个任务，可能刚被删掉了"
        if kind == "pause":
            with cfg_lock:
                t["paused"] = True
                t["desired"] = "paused"
                retry_state.pop(tid, None)
                save_config()
            log_line(tid, "总舵要求暂停调度")
            return True, "已暂停"
        if kind == "resume":
            with cfg_lock:
                t["paused"] = False
                t["desired"] = "running"
                save_config()
            log_line(tid, "总舵要求恢复调度")
            return True, "已恢复"
        if kind == "run":
            if running.get(tid) or tid in pending_start:
                return False, "这一轮还没跑完"
            if start_task_async(tid, manual=True):
                log_line(tid, "总舵要求立即运行")
                return True, "已开始"
            pos = queue_run_when_free(tid, manual=True)
            log_line(tid, f"总舵要求立即运行，已排队（第 {pos} 个）")
            return True, f"已排队（第 {pos} 个）"
        if kind == "cancel":
            proc = running_procs.get(tid)
            if not proc:
                if running.get(tid) or tid in pending_start:
                    cancel_requested.add(tid)
                    retry_state.pop(tid, None)
                    log_line(tid, "总舵要求停止本轮（内置引擎）")
                    return True, "已停止"
                return False, "这个任务当前没在跑"
            cancel_requested.add(tid)
            retry_state.pop(tid, None)
            try:
                proc.kill()
            except Exception as e:
                return False, str(e)
            log_line(tid, "总舵要求停止本轮")
            return True, "已停止"
    return False, f"不认识的动作：{kind}"


# ---------------------------------------------------------------- 手机上传（1.5.0）
MOBILE_MAX_MB = int(os.environ.get("MOBILE_MAX_MB") or 2048)


def mobile_conf():
    m = cfg.get("mobile") or {}
    inbox = m.get("inbox") or str(DATA_DIR / "inbox")
    dirs = [d for d in (m.get("dirs") or []) if isinstance(d, str) and d.strip()]
    return {"token": m.get("token") or "", "inbox": inbox, "dirs": dirs,
            "auto": bool(m.get("auto")), "keep_days": int(m.get("keep_days") or 0)}


def mobile_token_ok(tok):
    real = mobile_conf()["token"]
    return bool(real) and bool(tok) and secrets.compare_digest(str(tok), real)


def mobile_cleanup(days=None, log=False):
    """清收件箱里放太久的文件。days<=0 表示不清理（默认）。

    只动收件箱，不动用户手动加进来的目录；.part 半截文件单独走 janitor。
    """
    c = mobile_conf()
    days = c["keep_days"] if days is None else days
    if not days or days <= 0:
        return 0
    cutoff = time.time() - days * 86400
    n = 0
    for dp, _dns, fns in os.walk(c["inbox"]):
        for fn in fns:
            if fn.endswith(".part") or fn.startswith("."):
                continue
            p = os.path.join(dp, fn)
            try:
                if os.path.getmtime(p) < cutoff:
                    os.remove(p)
                    n += 1
            except Exception:
                pass
    if n and log:
        log_line("system", f"[手机] 收件箱清理：删掉 {n} 个超过 {days} 天的文件")
    return n


def mobile_janitor():
    """清上传中断留下的 .part（超过 6 小时）。"""
    c = mobile_conf()
    cutoff = time.time() - 6 * 3600
    n = 0
    for root in [c["inbox"]] + c["dirs"]:
        if not os.path.isdir(root):
            continue
        for dp, _dns, fns in os.walk(root):
            for fn in fns:
                if not fn.endswith(".part") or not fn.startswith("."):
                    continue
                p = os.path.join(dp, fn)
                try:
                    if os.path.getmtime(p) < cutoff:
                        os.remove(p)
                        n += 1
                except Exception:
                    pass
    if n:
        log_line("system", f"[手机] 清掉了 {n} 个没传完的半截文件")
    return n


def mobile_recent(limit=5):
    """手机上能看到「传完之后同步成没成」，不用回电脑查。"""
    ids = set(inbox_task_ids())
    rows = [t for t in (cfg.get("tasks") or []) if t.get("id") in ids]
    rows.sort(key=lambda t: t.get("last_run") or 0, reverse=True)
    out = []
    for t in rows[:limit]:
        out.append({"id": t.get("id"), "name": t.get("name") or "",
                    "state": t.get("last_result") or "", "files": t.get("last_files") or 0,
                    "size": t.get("last_size") or "0", "at": t.get("last_run") or 0,
                    "error": (t.get("last_error") or "")[:200]})
    return out


_KICK_LOCK = threading.Lock()
_KICK = {"at": 0.0, "busy": False}


def mobile_clean_loop():
    """每 6 小时看一眼收件箱：该清的清、该扫的扫。"""
    time.sleep(60)
    while True:
        try:
            if module_on("mobile"):
                mobile_janitor()
                mobile_cleanup(log=True)
        except Exception as e:
            log_line("system", f"[手机] 清理线程出错：{e}")
        time.sleep(6 * 3600)


def inbox_task_ids():
    """源目录落在收件箱（或手机可选的那些目录）里的任务。

    以前只认收件箱，而且把带 peer_id 的任务一律排除——结果「手机照片推到另一台机器」
    这种最常见的用法反而永远不触发。现在按「源在不在本机」判断：本机→本机、
    本机→对端（push）都算；从对端拉（pull）不算，那种源在对端。
    """
    c = mobile_conf()
    roots = [os.path.abspath(c["inbox"])] + [os.path.abspath(x) for x in (c.get("dirs") or [])]
    out = []
    for t in cfg.get("tasks") or []:
        kind = t.get("src_kind") or "local"
        if kind not in ("local", "ssh"):
            continue
        if kind == "ssh" and (t.get("direction") or "push") == "pull":
            continue
        src = os.path.abspath(t.get("src") or "")
        for r in roots:
            if src == r or src.startswith(r + os.sep):
                out.append(t["id"])
                break
    return out


def inbox_kick(delay=8):
    """手机传完文件后，隔几秒把收件箱相关的任务跑一轮。

    连拍十几张只跑一轮：每次上传把时间往后推，起一个后台线程等到点再统一触发。
    """
    if not module_on("mobile"):
        return
    if not mobile_conf()["auto"]:
        return
    with _KICK_LOCK:
        _KICK["at"] = time.time() + delay
        if _KICK["busy"]:
            return
        _KICK["busy"] = True

    def go():
        while True:
            with _KICK_LOCK:
                left = _KICK["at"] - time.time()
                if left <= 0:
                    _KICK["busy"] = False
                    break
            time.sleep(min(left, 2))
        try:
            ids = inbox_task_ids()
        except Exception:
            ids = []
        for tid in ids:
            if start_task_async(tid, manual=False):
                log_line(tid, "收件箱收到新文件，自动跑一轮")
            else:
                log_line(tid, "收件箱收到新文件，但这个任务正忙或并发满了，这轮跳过")

    threading.Thread(target=go, daemon=True).start()


def mobile_roots():
    c = mobile_conf()
    return [os.path.realpath(x) for x in [c["inbox"]] + c["dirs"]]


def mobile_dir_ok(path):
    """只允许写收件箱和设置里明确加进来的目录，防止 token 拿到就被当成任意写盘。"""
    rp = os.path.realpath(path)
    for r in mobile_roots():
        if rp == r or rp.startswith(r + os.sep):
            return True
    return False


def mobile_safe_name(name):
    n = os.path.basename((name or "").replace("\\", "/")).strip()
    n = "".join(ch for ch in n if ch not in "\x00\r\n\t")
    if not n or n in (".", ".."):
        return ""
    if len(n) > 180:
        base, ext = os.path.splitext(n)
        n = base[:180 - len(ext)] + ext
    return n


def mobile_free_name(dir_path, name):
    """同名不覆盖：IMG.jpg 已存在就存成 IMG-1.jpg。"""
    cand, i = name, 0
    base, ext = os.path.splitext(name)
    while os.path.exists(os.path.join(dir_path, cand)):
        i += 1
        cand = f"{base}-{i}{ext}"
    return cand


def qr_svg(text, scale=8, border=4):
    import qrcodegen
    qr = qrcodegen.QrCode.encode_text(text, qrcodegen.QrCode.Ecc.MEDIUM)
    size = qr.get_size()
    dim = (size + border * 2) * scale
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{dim}" height="{dim}" '
           f'viewBox="0 0 {dim} {dim}" shape-rendering="crispEdges">',
           '<rect width="100%" height="100%" fill="#fff"/>']
    for y in range(size):
        for x in range(size):
            if qr.get_module(x, y):
                out.append(f'<rect x="{(x + border) * scale}" y="{(y + border) * scale}" '
                           f'width="{scale}" height="{scale}" fill="#111"/>')
    out.append("</svg>")
    return "".join(out)


def snapshot():
    state = {}
    for t in cfg.get("tasks", []):
        st = dict(task_status.get(t["id"], {}))
        st["running"] = bool(running.get(t["id"]))
        state[t["id"]] = st
    return {
        "version": APP_VERSION,
        "build": BUILD_TIME,
        "runtime": RUNTIME_DESC,
        "now": time.time(),
        "node_name": cfg["node_name"],
        "node_id": cfg.get("node_id") or "",
        "role": effective_role(),
        "pair_code": cfg["pair_code"],
        "ip": local_ip(),
        "platform": "windows" if IS_WIN else ("macos" if (plat and getattr(plat, "IS_MAC", False)) else "linux"),
        "firewall": firewall_rule_exists(),
        "web_port": cfg["web_port"],
        "ssh_port": recv_port(),
        # Windows 用内置 SFTP 接收端（设置里打开），Linux 用 sshd；对外语义统一
        "allow_receive": (bool(serve_cfg()["enabled"]) if IS_WIN else cfg["allow_receive"]),
        "recv_supported": True,
        "sshd_running": (serve_running() if IS_WIN else sshd_running()),
        "pubkey": pubkey(),
        "peers": cfg["peers"],
        "tasks": cfg["tasks"],
        "incoming": cfg.get("incoming", []),
        "status": state,
        "notify": cfg.get("notify", {}),
        "channel_types": CHANNEL_TYPES,
        "ui_browse": bool(cfg.get("ui_browse", True)),
        "auth": {"enabled": bool((cfg.get("auth") or {}).get("enabled")),
                 "user": (cfg.get("auth") or {}).get("user", "admin"),
                 "forced_off": AUTH_DISABLED},
        "startup_sync": bool(cfg.get("startup_sync")),
        "startup_delay": int(cfg.get("startup_delay") or 15),
        "portable_mode": bool(cfg.get("portable_mode")),
        "startup_state": startup_state.get("phase", "idle"),
        "progress_enabled": bool(cfg.get("progress_enabled", True)),
        "index_enabled": bool(cfg.get("index_enabled", True)),
        "index_dir_cache": bool(cfg.get("index_dir_cache", True)),
        "index_cache_min_entries": int(cfg.get("index_cache_min_entries", 50000) or 0),
        "index_peer_refresh_secs": float(cfg.get("index_peer_refresh_secs", 0) or 0),
        "streams": streams_count(),
        "whole_file": bool(cfg.get("whole_file", True)),
        "sock_buf_kb": int(cfg.get("sock_buf_kb", 4096) or 0),
        "rsync_inplace": bool(cfg.get("rsync_inplace", False)),
        "index_full_scan_hours": float(cfg.get("index_full_scan_hours", 6) or 6),
        "ui_diag": bool(cfg.get("ui_diag", True)),
        "console_local_only": bool(cfg.get("console_local_only", True)),
        "public_console_allowed": ALLOW_PUBLIC_CONSOLE,
        "pair_rotate": bool(cfg.get("pair_rotate", True)),
        "max_parallel": max_parallel(),
        "bw_profile": cfg.get("bw_profile") or "1000m",
        "relay": {"dir": str((cfg.get("relay") or {}).get("dir") or ""),
                  "effective_dir": str(relay_root()),
                  "keep_failed": relay_keep_failed()},
        "autostart": (plat.autostart_get()[1] if plat and hasattr(plat, "autostart_get") else False),
        "autostart_available": (plat.autostart_get()[0] if plat and hasattr(plat, "autostart_get") else False),
        "preflight": (cfg.get("preflight") or "warn"),
        "selfcheck": SELFTEST,
        "update": {**UPDATE_INFO, "enabled": bool(cfg.get("update_check", True))},
        "retry_enabled": bool(cfg.get("retry_enabled")),
        "retry_times": retry_cfg()[0],
        "retry_delay": retry_cfg()[1],
        "data_dir": str(DATA_DIR),
        "config_dir": str(CONFIG_DIR),
        "browse_roots": [str(r) for r in _browse_roots()],
        "browse_extra": list(cfg.get("browse_extra") or []),
        "is_win": IS_WIN,
        # 模块（1.1.0）
        "modules": {k: module_on(k) for k in MODULE_ORDER},
        "module_meta": {k: {"label": MODULES[k]["label"], "icon": MODULES[k]["icon"],
                            "desc": MODULES[k]["desc"], "always": bool(MODULES[k].get("always", False))}
                        for k in MODULE_ORDER},
        "module_order": MODULE_ORDER,
        "module_stats": module_stats(),
        "purposes": PURPOSES,
        "src_kinds": SRC_KINDS,
        "triggers": TRIGGERS,
        "onboarded": bool(cfg.get("onboarded")),
        "agent": {"online": agent_online(), "enabled": bool((cfg.get("agent") or {}).get("enabled", True)),
                  "host": agent_seen.get("host", ""), "platform": agent_seen.get("platform", ""),
                  "last_seen": agent_seen.get("last_seen", 0)},
        "agent_volumes": agent_volumes,
        "volumes": agent_volumes if agent_online() else local_volumes,
        "volumes_from": "agent" if agent_online() else "local",
        "cloud": _cloud_status() if module_on("cloud") else {"installed": False, "remotes": []},
        "webdav": ({"items": dav_public(),
                    "installed": bool(cloud_mod is not None and cloud_mod.bin_path())}
                   if module_on("webdav") else {"items": [], "installed": False}),
        "mobile": ({"on": True, **mobile_conf(), "recent": mobile_recent(3)}
                   if module_on("mobile") else {"on": False}),
    }


class _TaskSaver:
    """把 /api/tasks/save 的老逻辑原样搬出来复用，send_json 直接返回结果。"""
    @staticmethod
    def send_json(data, code=200):
        return data


def api_task_save(task):
    """保存/修改一个同步任务（总舵下发也走这里，保证校验只有一套）。"""
    self = _TaskSaver()
    t = task or {}
    kind = t.get("src_kind") or ("ssh" if t.get("peer_id") else "local")
    if kind == "webdav" and t.get("direction") == "pull":
        # 只有「拉回来」时源才是 WebDAV 上的路径；传上去的源是本机目录，别覆盖
        _ent0 = dav_find(t.get("dav_id"))
        if _ent0:
            t["src"] = _ent0.get("remote", "") + ":" + str(t.get("dav_path") or "").lstrip("/")
    # 拉取（网盘 / WebDAV）时本机这一侧是"目标"，界面上源目录框是藏起来的，
    # 这里再要求 src 必填就自相矛盾了：报错还让用户写「网盘名:目录」，可那个输入框根本不存在。
    _pull_style = (t.get("direction") == "pull" and kind in ("cloud", "webdav"))
    if t.get("direction") == "both" and kind in ("cloud", "webdav"):
        _pull_style = False     # 双向时本机目录是必填的（就是那一侧的本地路径）
    if (t.get("dst_kind") or "") == "removable":
        _pull_style = True      # 本机这一侧是块盘，盘上的路径由卷算出来，不用填 src
    if kind not in ("removable", "webdav") and not _pull_style and not t.get("src"):
        if kind == "cloud":
            return self.send_json({"ok": False,
                                   "error": "双向要填本机这一侧的目录；只是一趟拉回来的话，填网盘和网盘上的目录就行"})
        if kind == "webdav":
            return self.send_json({"ok": False,
                                   "error": "双向要填本机这一侧的目录；只是一趟拉回来的话，填服务器和目录就行"})
        return self.send_json({"ok": False, "error": "同步目录必须填"})
    if kind == "removable" and not t.get("volume_key"):
        return self.send_json({"ok": False, "error": "要选一个卷（插着的盘）"})
    if kind not in SRC_KINDS:
        return self.send_json({"ok": False, "error": "未知的来源类型"})
    if not SRC_KINDS[kind]["ready"]:
        return self.send_json({"ok": False,
                               "error": f"「{SRC_KINDS[kind]['label']}」这类来源还没上线，等下一个版本"})
    if kind == "cloud":
        if not module_on("cloud"):
            return self.send_json({"ok": False, "error": "先到设置里把「网盘」模块打开"})
        if not (t.get("cloud_remote") or "").strip():
            return self.send_json({"ok": False, "error": "要选一个网盘（远端）"})
        if t.get("direction") not in ("push", "pull", "both"):
            return self.send_json({"ok": False, "error": "网盘支持「传到网盘」「从网盘拉回来」和「双向」"})
        if t.get("direction") == "pull" and not (t.get("dst") or "").strip():
            return self.send_json({"ok": False, "error": "从网盘拉取要填本机目标目录"})
        if t.get("direction") == "both" and not (t.get("src") or "").strip():
            return self.send_json({"ok": False, "error": "网盘双向要填本机这一侧的目录"})
        if (t.get("direction") == "push") and not (t.get("src") or "").strip() \
                and (t.get("dst_kind") or "") not in ("cloud", "webdav"):
            return self.send_json({"ok": False, "error": "传到网盘要填本机源目录"})
    if kind == "webdav":
        if not module_on("webdav"):
            return self.send_json({"ok": False, "error": "先到设置里把「WebDAV」模块打开"})
        if not (t.get("dav_id") or "").strip():
            return self.send_json({"ok": False, "error": "要选一台 WebDAV 服务器"})
        if not dav_find((t.get("dav_id") or "").strip()):
            return self.send_json({"ok": False, "error": "选的那台 WebDAV 不在了，去设置里看一眼"})
        if t.get("direction") not in ("push", "pull", "both"):
            return self.send_json({"ok": False, "error": "WebDAV 只支持「传上去」「拉回来」或「双向」"})
        if t.get("direction") == "pull" and not (t.get("dst") or "").strip():
            return self.send_json({"ok": False, "error": "从 WebDAV 拉取要填本机目标目录"})
        if t.get("direction") == "both" and not (t.get("src") or "").strip():
            return self.send_json({"ok": False, "error": "WebDAV 双向要填本机这一侧的目录"})
        if t.get("direction") == "push" and not (t.get("src") or "").strip() \
                and (t.get("dst_kind") or "") not in ("cloud", "webdav"):
            return self.send_json({"ok": False, "error": "传到 WebDAV 要填本机源目录"})
    if kind == "removable" and not module_on("removable"):
        return self.send_json({"ok": False, "error": "先到设置里把「可移动介质」模块打开"})
    if kind == "ssh" and not t.get("peer_id"):
        return self.send_json({"ok": False, "error": "选了「另一台设备」就必须指定目标设备"})
    if kind == "ssh" and t.get("direction") == "pull" and not (t.get("dst") or "").strip():
        return self.send_json({"ok": False,
                               "error": "从对端拉取要填本机目标目录：源目录填对端路径，目标目录填拉回本机放在哪"})
    _dk = (t.get("dst_kind") or "").strip()
    if _dk == "removable":
        if not module_on("removable"):
            return self.send_json({"ok": False, "error": "先到设置里把「可移动介质」模块打开"})
        if not (t.get("dst_vol_key") or "").strip():
            return self.send_json({"ok": False, "error": "目标选了 U 盘，得先挑是哪一块盘"})
        if not volume_mount(t.get("dst_vol_key")):
            return self.send_json({"ok": False, "error": "这块盘现在没插着：插上再保存，不然目标盘选不准"})
    if _dk in ("cloud", "webdav"):
        if not module_on(_dk):
            return self.send_json({"ok": False, "error": "先去设置里把「%s」模块打开" % ("网盘" if _dk == "cloud" else "WebDAV")})
        if _dk == "cloud" and not (t.get("dst_cloud_remote") or "").strip():
            return self.send_json({"ok": False, "error": "要选一个目标网盘"})
        if _dk == "webdav" and not dav_find((t.get("dst_dav_id") or "").strip()):
            return self.send_json({"ok": False, "error": "目标 WebDAV 不在了，去设置里看一眼"})
        if kind == "ssh":
            # alpha53：对端 → 网盘/WebDAV 走本机中转，不再拦着了
            if not t.get("peer_id"):
                return self.send_json({"ok": False, "error": "要先选一台对端设备"})
            if not (t.get("src") or "").strip():
                return self.send_json({"ok": False, "error": "要填对端上的源目录"})
    if _dk == "peer" and kind in ("cloud", "webdav"):
        # alpha53：网盘/WebDAV → 对端 走本机中转
        if not t.get("peer_id"):
            return self.send_json({"ok": False, "error": "要先选一台对端设备"})
        if not (t.get("dst") or "").strip():
            return self.send_json({"ok": False, "error": "要填对端上的目标目录"})
        t["direction"] = "pull"
    if kind == "local" and _dk not in ("cloud", "webdav", "removable"):
        if not (t.get("dst") or "").strip():
            return self.send_json({"ok": False, "error": "本机内部同步要填目标目录"})
        if (t.get("dst") or "").rstrip("/") == t["src"].rstrip("/"):
            return self.send_json({"ok": False, "error": "源目录和目标目录不能是同一个"})
    if _dk == "removable":
        _mpd0 = volume_mount(t.get("dst_vol_key"))
        _subd0 = (t.get("dst_vol_sub") or "").strip("/")
        if _mpd0:
            t["dst"] = os.path.join(_mpd0, _subd0) if _subd0 else _mpd0
        else:
            t["dst"] = "U盘:" + (_subd0 or "/")
    trigger = t.get("trigger") if t.get("trigger") in TRIGGERS else "interval"
    if trigger == "attach" and kind != "removable":
        trigger = "interval"
    with cfg_lock:
        _exist_ids = {x.get("id") for x in (cfg.get("tasks") or [])}
        if t.get("id") and t["id"] in _exist_ids:
            old = next((x for x in cfg["tasks"] if x["id"] == t["id"]), None)
            if not old:
                return self.send_json({"ok": False, "error": "任务不存在"})
            old.update({k: t[k] for k in ("name", "src", "dst", "peer_id", "direction", "interval",
                                          "dst_kind", "dst_cloud_remote", "dst_cloud_path",
                                          "dst_dav_id", "dst_dav_path", "dst_vol_key", "dst_vol_sub",
                                          "excludes", "delete", "enabled", "bwlimit", "extra",
                                          "keep_versions", "keep_days", "skip_temp", "temp_patterns", "skip_sysjunk", "resume",
                                          "dav_id", "dav_path",
                                          "compress", "progress", "hist_files", "checksum")
                        if k in t})
            if "window_from" in t or "window_to" in t:
                old["window_from"] = _hhmm(t.get("window_from"))
                old["window_to"] = _hhmm(t.get("window_to"))
            if "both_policy" in t:
                _bp = t.get("both_policy")
                old["both_policy"] = _bp if _bp in ("newer", "local", "remote") else "newer"
            if "conflict_check" in t:
                old["conflict_check"] = bool(t.get("conflict_check"))
            if "extra_targets" in t:
                old["extra_targets"] = _clean_extra_targets(t.get("extra_targets"))
            old["src_kind"] = kind
            old["trigger"] = trigger
            old["desired"] = "running" if old.get("enabled") else "paused"
            if kind == "cloud":
                old["cloud_remote"] = (t.get("cloud_remote") or "").strip()
                old["cloud_path"] = (t.get("cloud_path") or "").strip().strip("/")
                old["peer_id"] = t.get("peer_id", "") if _dk == "peer" else ""
                old["volume_key"] = ""
                old["src_sub"] = ""
            if kind == "webdav":
                old["dav_id"] = (t.get("dav_id") or "").strip()
                old["dav_path"] = (t.get("dav_path") or "").strip().strip("/")
                old["peer_id"] = t.get("peer_id", "") if _dk == "peer" else ""
                old["volume_key"] = ""
                old["src_sub"] = ""
                if old.get("direction") not in DIRECTIONS:
                    old["direction"] = "push"
                if old["direction"] == "pull":
                    # 拉取时「源」就是那台 WebDAV 上的路径，后端自己拼，别让前端拼错
                    _e = dav_find(old["dav_id"]) or {}
                    old["src"] = (_e.get("remote", "") + ":" + old["dav_path"]) if _e else ""
            if kind == "removable":
                old["volume_key"] = t.get("volume_key") or ""
                old["src_sub"] = (t.get("src_sub") or "").strip("/")
                # 盘也能双向：盘里删不了，但两边新增/更新的可以互相补
                if (t.get("direction") or "") not in ("push", "pull", "both"):
                    old["direction"] = old.get("direction") or "push"
                # U 盘也可以搬到对端：只有目标不是对端时才清 peer_id
                if (t.get("dst_kind") or "") != "peer":
                    old["peer_id"] = ""
                old["src"] = ""
            if old.get("direction") not in DIRECTIONS:
                old["direction"] = "push"
            if old["direction"] == "both":
                old["delete"] = False
            old["src_remote"] = bool(t.get("src_remote")) if kind in ("ssh", "peer") else False
            task = old
        else:
            _src = t.get("src") or "/" if kind == "removable" else t.get("src") or ""
            task = {
                "id": (t["id"] if (t.get("id") and t["id"] not in _exist_ids) else new_id("t")),
                "name": t.get("name") or "未命名任务",
                "src": _src, "dst": (t.get("dst") or ("" if kind in ("cloud", "webdav") else _src)),
                "peer_id": (t.get("peer_id", "") if (_dk == "peer" or kind not in
                                                           ("removable", "cloud", "webdav")) else ""),
                "src_kind": kind, "trigger": trigger,
                "volume_key": t.get("volume_key") if kind == "removable" else "",
                "src_sub": (t.get("src_sub") or "").strip("/") if kind == "removable" else "",
                "cloud_remote": (t.get("cloud_remote") or "").strip() if kind == "cloud" else "",
                "cloud_path": (t.get("cloud_path") or "").strip().strip("/") if kind == "cloud" else "",
                "dav_id": (t.get("dav_id") or "").strip() if kind == "webdav" else "",
                "dav_path": (t.get("dav_path") or "").strip().strip("/") if kind == "webdav" else "",
                "dst_kind": (t.get("dst_kind") or "").strip() if (t.get("dst_kind") or "").strip() in ("local", "peer", "cloud", "webdav", "removable") else "",
                "dst_vol_key": (t.get("dst_vol_key") or "").strip() if (t.get("dst_kind") or "") == "removable" else "",
                "dst_vol_sub": (t.get("dst_vol_sub") or "").strip("/") if (t.get("dst_kind") or "") == "removable" else "",
                "dst_cloud_remote": (t.get("dst_cloud_remote") or "").strip(),
                "dst_cloud_path": (t.get("dst_cloud_path") or "").strip().strip("/"),
                "dst_dav_id": (t.get("dst_dav_id") or "").strip(),
                "dst_dav_path": (t.get("dst_dav_path") or "").strip().strip("/"),
                "direction": t.get("direction") if t.get("direction") in DIRECTIONS else "push",
                # 源在对端（「从另一台设备来」）：双向时命令方向要反过来拼
                "src_remote": bool(t.get("src_remote")) if kind in ("ssh", "peer") else False,
                "interval": int(t.get("interval") or 300), "excludes": t.get("excludes", ""),
                "delete": bool(t.get("delete")), "enabled": bool(t.get("enabled", True)),
                "keep_versions": bool(t.get("keep_versions")),
                "skip_temp": bool(t.get("skip_temp", DEFAULT_SKIP_TEMP)),
                "skip_sysjunk": bool(t.get("skip_sysjunk", DEFAULT_SKIP_SYSJUNK)),
                # 新任务默认开断点续传：真机实测拔网线/掉 WiFi 后能接着传，
                # 关着就要从 0 重来（5GB 场景白等 7 分钟）
                "resume": bool(t.get("resume", True)),
                "checksum": bool(t.get("checksum")),
                "compress": t.get("compress") if t.get("compress") in ("on", "smart") else "",
                "progress": t.get("progress") if t.get("progress") in ("on", "off") else "",
                "temp_patterns": t.get("temp_patterns", ""),
                "keep_days": int(t.get("keep_days") or ARCHIVE_KEEP_DAYS),
                "bwlimit": t.get("bwlimit", ""), "extra": t.get("extra", ""),
                "hist_files": bool(t.get("hist_files")),
                "window_from": _hhmm(t.get("window_from")),
                "window_to": _hhmm(t.get("window_to")),
                "both_policy": (t.get("both_policy") if t.get("both_policy") in ("newer", "local", "remote") else "newer"),
                "conflict_check": bool(t.get("conflict_check", True)),
                "extra_targets": _clean_extra_targets(t.get("extra_targets")),
                "desired": "running" if bool(t.get("enabled", True)) else "paused",
                "last_run": 0, "last_result": "", "last_files": 0, "last_size": "0",
            }
            if task["direction"] == "both":
                task["delete"] = False
            if kind == "webdav" and task["direction"] == "pull":
                _e = dav_find(task["dav_id"]) or {}
                if _e:
                    task["src"] = _e.get("remote", "") + ":" + task["dav_path"]
            cfg["tasks"].append(task)
        save_config()
    return self.send_json({"ok": True, "task": task})


class Handler(BaseHTTPRequestHandler):
    server_version = "syncark/" + APP_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- helpers
    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, ctype="text/html; charset=utf-8"):
        if not path.exists():
            return self.send_json({"ok": False, "error": "not found"}, 404)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def cookie_token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == AUTH_COOKIE:
                return v
        return ""

    def logged_in(self):
        if not auth_on():
            return True
        tok = self.cookie_token()
        exp = _sessions().get(tok)
        return bool(exp and exp > time.time())

    def console_blocked(self, p):
        """公网防护：默认只让内网/VPN 来源打开控制台。"""
        if not cfg.get("console_local_only", True) or ALLOW_PUBLIC_CONSOLE:
            return False
        if p in PUBLIC_OK_PATHS:
            return False
        # 手机上传页与上传接口：自带令牌校验，不走控制台那套登录，
        # 否则手机从公网/隧道进来会被「只允许内网」挡在门外。
        if p in ("/m", "/m/") or p.startswith("/api/m/"):
            return False
        return not is_local_source(self.client_address[0])

    def deny_public(self, p):
        if p.startswith("/api/"):
            return self.send_json({"ok": False,
                                   "error": "控制台只允许内网或 VPN 访问（公网上会明文传密码）"}, 403)
        body = ("""<!doctype html><html lang=zh><meta charset=utf-8><title>同舟 SyncArk</title>"""
                """<style>body{font-family:-apple-system,"PingFang SC",system-ui,sans-serif;background:#f6f7f9;"""
                """margin:0;height:100vh;display:flex;align-items:center;justify-content:center;color:#25303f}"""
                """div{background:#fff;padding:34px 38px;border-radius:14px;box-shadow:0 8px 30px rgba(20,30,50,.08);"""
                """max-width:460px;line-height:1.75}h3{margin:0 0 12px;font-size:17px}p{margin:0 0 10px;color:#5b6b80;"""
                """font-size:14px}code{background:#f2f4f7;padding:1px 5px;border-radius:4px}</style>"""
                """<div><h3>控制台只对内网开放</h3>"""
                """<p>这个访问来自公网地址。为了避免密码和登录状态在公网上明文传输，默认拒绝打开控制台。</p>"""
                """<p>请改用局域网 IP，或者先连上 Tailscale / WireGuard 之类的隧道再访问。</p>"""
                """<p>确实要开在公网，去设置里关掉「只允许内网访问控制台」，或给容器加环境变量 """
                """<code>ALLOW_PUBLIC_CONSOLE=1</code>。</p></div></html>""")
        raw = body.encode()
        self.send_response(403)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def guard(self, p):
        """未登录时拦下除登录接口和静态页以外的所有请求。返回 True 表示已拦截。"""
        if self.logged_in():
            return False
        if p in ("/", "/index.html", "/api/login", "/api/login_info"):
            return False
        if p.startswith("/api/agent/"):
            return False      # 主机代理是机器对机器，走自己的 token，见 agent_ok()
        self.send_json({"ok": False, "error": "请先登录", "auth_required": True,
                        "node_name": cfg["node_name"]}, 401)
        return True

    def set_cookie(self, tok, days=AUTH_DAYS):
        self.send_header("Set-Cookie",
                         f"{AUTH_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={int(days*86400)}")

    def h_cloud_status(self):
        if not module_on("cloud"):
            return self.send_json({"ok": False, "error": "网盘模块还没打开"})
        st = _cloud_status()
        st["ok"] = True
        return self.send_json(st)

    def h_cloud_ls(self, d):
        if not module_on("cloud"):
            return self.send_json({"ok": False, "error": "网盘模块还没打开"})
        if cloud_mod is None or not cloud_mod.bin_path():
            return self.send_json({"ok": False, "error": "容器里没装 rclone"})
        remote = (d.get("remote") or "").strip()
        if not remote:
            # 没指定远端：把这台机器配了哪些远端返回去，界面拿来当根目录
            st = _cloud_status()
            return self.send_json({"ok": True, "items": [
                {"name": r + ":", "path": r + ":", "is_dir": True, "size": 0, "remote": True}
                for r in (st.get("remotes") or [])], "ledger": True})
        try:
            items = cloud_mod.ls(remote, d.get("path") or "", dirs_only=str(d.get("dirs_only")) in ("1", "true", "True"))
            return self.send_json({"ok": True, "items": items,
                                   "path": cloud_mod.join_remote(remote, d.get("path") or "")})
        except Exception as e:
            return self.send_json({"ok": False, "error": cloud_mod.friendly(e) if cloud_mod else str(e),
                                   "items": []})

    def h_cloud_providers(self):
        global _PROVIDERS_CACHE
        if _PROVIDERS_CACHE is None:
            try:
                _PROVIDERS_CACHE = cloud_mod.providers()
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e), "items": []})
        # WebDAV 已经独立成一条途径（1.3.4），网盘这边不再列它，免得同一个东西配两遍。
        # 老的 webdav 远端还在 rclone.conf 里，任务照旧能用。
        items = [x for x in _PROVIDERS_CACHE
                 if str(x.get("name") or x.get("Name") or "").lower() != "webdav"]
        return self.send_json({"ok": True, "items": items})

    def h_cloud_remotes(self):
        try:
            items = cloud_mod.remotes_detail()
            # 已经被 WebDAV 途径认领的远端，在网盘面板里不再重复出现
            claimed = {e.get("remote") for e in dav_entries()}
            items = [it for it in items if it.get("name") not in claimed]
            for it in items:
                t = _CLOUD_TEST.get(it["name"])
                it["test"] = t or None
            return self.send_json({"ok": True, "items": items})
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e), "items": []})

    def h_cloud_remote_save(self, d):
        name = (d.get("name") or "").strip()
        rtype = (d.get("type") or "").strip()
        opts = d.get("options") or {}
        if not isinstance(opts, dict):
            opts = {}
        try:
            if d.get("update"):
                cloud_mod.update_remote(name, opts)
            else:
                if not rtype:
                    return self.send_json({"ok": False, "error": "先选一个网盘类型"})
                cloud_mod.create_remote(name, rtype, opts)
            log_line("system", f"[网盘] 存了远端 {name}（{rtype or '更新'}），参数按敏感处理不落日志")
            # 存完立刻试连一次：能连上才算配对了，连不上把原因说清楚
            t = cloud_mod.test_remote(name, d.get("path") or "")
            # 读通了还不够：只读的网盘当不了目标，早点告诉用户，别等任务跑失败
            if t.get("ok"):
                w = cloud_mod.probe_write(name, d.get("path") or "")
                t.update({"writable": w["writable"], "write_error": w["error"]})
                log_line("system", f"[网盘] 写权限自检 {name}：" + ("可写" if w["writable"] else ("只读，" + w["error"])))
            _CLOUD_TEST[name] = dict(t, at=int(time.time()))
            _save_probe()
            log_line("system", f"[网盘] 试连 {name}：" + ("通，看到 %d 个目录" % t["count"] if t["ok"] else ("不通，" + t["error"])))
            return self.send_json({"ok": True, "name": name, "test": t,
                                   "remotes": cloud_mod.list_remotes()})
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)})

    def h_cloud_test(self, d):
        name = (d.get("name") or "").strip().rstrip(":")
        if not name:
            return self.send_json({"ok": False, "error": "没指定网盘"})
        if not module_on("cloud"):
            return self.send_json({"ok": False, "error": "网盘模块还没打开"})
        t = cloud_mod.test_remote(name, d.get("path") or "")
        if t.get("ok"):
            w = cloud_mod.probe_write(name, d.get("path") or "")
            t.update({"writable": w["writable"], "write_error": w["error"]})
        _CLOUD_TEST[name] = dict(t, at=int(time.time()))
        _save_probe()
        log_line("system", f"[网盘] 试连 {name}：" + ("通，看到 %d 个目录" % t["count"] if t["ok"] else ("不通，" + t["error"])))
        return self.send_json(dict(t, name=name))

    def h_cloud_remote_del(self, d):
        name = (d.get("name") or "").strip()
        try:
            cloud_mod.delete_remote(name)
            _CLOUD_TEST.pop(name, None)
            _save_probe()
            log_line("system", f"[网盘] 删了远端 {name}，配置文件里对应的节已移除")
            return self.send_json({"ok": True, "remotes": cloud_mod.list_remotes()})
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)})

    # ---------- WebDAV 途径（和网盘分开的一套接口）----------
    def h_dav_list(self):
        return self.send_json({"ok": True, "items": dav_public(),
                               "installed": bool(cloud_mod and cloud_mod.bin_path()),
                               "version": ((cloud_mod.status() or {}).get("version", "")
                                           if cloud_mod and cloud_mod.bin_path() else "")})

    def h_dav_save(self, d):
        if not module_on("webdav"):
            return self.send_json({"ok": False, "error": "先到设置里把「WebDAV」模块打开"})
        did = (d.get("id") or "").strip()
        name = (d.get("name") or "").strip()[:40]
        url = (d.get("url") or "").strip()
        user = (d.get("user") or "").strip()
        pw = d.get("pass") or ""
        if not url:
            return self.send_json({"ok": False, "error": "要填地址，例如 http://192.168.1.10:5005/dav"})
        if not url.lower().startswith(("http://", "https://")):
            return self.send_json({"ok": False, "error": "地址要以 http:// 或 https:// 开头"})
        with cfg_lock:
            ent = dav_find(did)
            if did and not ent:
                return self.send_json({"ok": False, "error": "这台 WebDAV 已经不在了，刷新一下"})
            fresh = False
            if not ent:
                ent = {"id": new_id("d"), "name": name or url, "remote": "", "migrated": False}
                dav_entries().append(ent)
                fresh = True
            ent.update({"name": name or ent.get("name") or url, "url": url, "user": user,
                        "skip_verify": bool(d.get("skip_verify")), "migrated": False})
            try:
                dav_apply(ent, pw)
            except Exception as e:
                if fresh:
                    dav_entries().remove(ent)
                return self.send_json({"ok": False, "error": str(e)})
            save_config()
            name_shown = ent.get("name")
            remote = ent.get("remote")
        log_line("system", f"[WebDAV] 存了「{name_shown}」（{url}），密码按敏感处理不落日志")
        t = cloud_mod.test_remote(remote, d.get("path") or "")
        if t.get("ok"):
            w = cloud_mod.probe_write(remote, d.get("path") or "")
            t.update({"writable": w["writable"], "write_error": w["error"]})
            log_line("system", f"[WebDAV] 试连「{name_shown}」：通，{t['count']} 个目录，"
                               + ("可写" if w["writable"] else ("只读：" + w["error"])))
        else:
            log_line("system", f"[WebDAV] 试连「{name_shown}」不通：{t.get('error')}")
        _CLOUD_TEST[remote] = dict(t, at=int(time.time()))
        _save_probe()
        return self.send_json({"ok": True, "test": t, "items": dav_public()})

    def h_dav_del(self, d):
        did = (d.get("id") or "").strip()
        with cfg_lock:
            ent = dav_find(did)
            if not ent:
                return self.send_json({"ok": False, "error": "这台 WebDAV 已经不在了"})
            # 被任务占着就先不让删，免得任务跑起来找不到目标
            used = [t.get("name") or t.get("id") for t in cfg.get("tasks", [])
                    if (t.get("src_kind") == "webdav" and t.get("dav_id") == did)]
            if used:
                return self.send_json({"ok": False,
                                       "error": "还有任务在用这台：" + "、".join(used) + "，先改掉那些任务"})
            dav_entries().remove(ent)
            dav_drop_remote(ent)
            save_config()
            nm = ent.get("name")
        _CLOUD_TEST.pop(ent.get("remote") or "", None)
        _save_probe()
        log_line("system", f"[WebDAV] 删了「{nm}」，rclone 配置里对应的节也摘掉了")
        return self.send_json({"ok": True, "items": dav_public()})

    # ---- 手机上传（1.5.0）
    def h_m_info(self, d):
        if not module_on("mobile"):
            return self.send_json({"ok": False, "error": "这台机器还没打开「手机接入」模块"}, 403)
        c = mobile_conf()
        dirs = [{"path": c["inbox"], "label": "收件箱", "free": _free_bytes_local(c["inbox"])}]
        for x in c["dirs"]:
            dirs.append({"path": x, "label": os.path.basename(x.rstrip("/")) or x,
                         "free": _free_bytes_local(x)})
        return self.send_json({
            "ok": True, "node_name": cfg.get("node_name") or "", "version": APP_VERSION,
            "dirs": dirs, "max_mb": MOBILE_MAX_MB, "now": time.time(),
            "recent": mobile_recent(), "keep_days": c["keep_days"],
        })

    def h_m_upload(self, d):
        if not module_on("mobile"):
            return self.send_json({"ok": False, "error": "「手机接入」模块没开"}, 403)
        if not mobile_token_ok(d.get("t") or self.headers.get("X-M-Token")):
            return self.send_json({"ok": False, "error": "链接里的令牌不对或已经换了，回电脑上重新扫码"}, 403)
        c = mobile_conf()
        target = (d.get("dir") or c["inbox"]).strip()
        if not mobile_dir_ok(target):
            return self.send_json({"ok": False, "error": "这个目录不在允许上传的范围里"}, 403)
        name = mobile_safe_name(d.get("name"))
        if not name:
            return self.send_json({"ok": False, "error": "文件名不对或者没带文件名"}, 400)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        limit = MOBILE_MAX_MB * 1024 * 1024
        if length <= 0:
            return self.send_json({"ok": False, "error": "文件是空的"}, 400)
        if length > limit:
            return self.send_json({"ok": False, "error": f"单个文件超过 {MOBILE_MAX_MB} MB 上限"}, 413)
        try:
            os.makedirs(target, exist_ok=True)
        except Exception as e:
            return self.send_json({"ok": False, "error": f"建不了目录：{e}"}, 500)
        final = mobile_free_name(target, name)
        tmp = os.path.join(target, "." + final + ".part")
        got = 0
        try:
            with open(tmp, "wb") as f:
                while got < length:
                    chunk = self.rfile.read(min(1024 * 1024, length - got))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
            if got != length:
                raise RuntimeError(f"只收到 {got} / {length} 字节")
            os.replace(tmp, os.path.join(target, final))
        except Exception as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return self.send_json({"ok": False, "error": f"存不下：{e}"}, 500)
        log_line("system", f"[手机] 收到 {final} → {target}（{fmt_bytes(got)}）")
        try:
            inbox_kick()
        except Exception as e:
            log_line("system", f"[手机] 自动触发没成：{e}")
        return self.send_json({"ok": True, "name": final, "dir": target, "size": got})

    def h_m_qr(self, d):
        """把上传链接画成二维码。只在控制台里用，需要登录。"""
        u = (d.get("u") or "").strip()[:600]
        if not u:
            return self.send_json({"ok": False, "error": "没给要编码的地址"}, 400)
        try:
            svg = qr_svg(u)
        except Exception as e:
            return self.send_json({"ok": False, "error": f"二维码画不出来：{e}"}, 500)
        raw = svg.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def h_dav_test(self, d):
        did = (d.get("id") or "").strip()
        ent = dav_find(did)
        if not ent:
            return self.send_json({"ok": False, "error": "这台 WebDAV 已经不在了"})
        t = cloud_mod.test_remote(ent["remote"], d.get("path") or "")
        if t.get("ok"):
            w = cloud_mod.probe_write(ent["remote"], d.get("path") or "")
            # 只填了地址、没指定目录时，很多 NAS（群晖、部分 Alist）压根不许往 WebDAV 根目录写，
            # 探针会返回 405，用户看到"只读"就以为账号没权限。这里换成一句人话。
            if (not w["writable"]) and not (d.get("path") or "").strip("/"):
                t.update({"writable": False,
                          "write_error": "根目录一般不接受直写（群晖、OpenList 都这样），不是账号问题；"
                                         "OpenList 的地址要写成 /dav/存储名，再去「用户 → 权限」打开 WebDAV 写入；"
                                         "建任务时指定一个子目录（例如 test/backup）也能正常同步"})
            else:
                t.update({"writable": w["writable"], "write_error": w["error"]})
        try:
            t["skew"] = dav_clock_offset(ent)
        except Exception:
            t["skew"] = None
        _CLOUD_TEST[ent["remote"]] = dict(t, at=int(time.time()))
        _save_probe()
        log_line("system", f"[WebDAV] 试连「{ent.get('name')}」："
                           + (f"通，{t['count']} 个目录，" + ("可写" if t.get("writable") else "只读")
                              if t.get("ok") else ("不通，" + str(t.get("error")))))
        return self.send_json(dict(t, id=did, name=ent.get("name")))

    def h_cloud_about(self, d):
        try:
            remote = (d.get("remote") or "").strip()
            return self.send_json({"ok": True, "about": cloud_mod.about(remote) if cloud_mod else {}})
        except Exception as e:
            return self.send_json({"ok": False, "error": str(e)})

    def handle_agent_report(self, d):
        """代理报一次快照：更新卷列表、记日志、按需触发"插上就跑"的任务。"""
        global agent_volumes
        vols = [v for v in (d.get("volumes") or []) if isinstance(v, dict)]
        events = [e for e in (d.get("events") or []) if isinstance(e, dict)]
        agent_seen.update({"host": str(d.get("host") or "")[:80],
                           "platform": str(d.get("platform") or "")[:40],
                           "last_seen": time.time()})
        ag = cfg.setdefault("agent", {})
        ag["host"] = agent_seen["host"]
        ag["platform"] = agent_seen["platform"]
        ag["last_seen"] = agent_seen["last_seen"]
        agent_volumes = vols
        triggered = []
        for ev in events:
            v = ev.get("volume") or {}
            label = v.get("label") or v.get("name") or "未命名卷"
            mp = v.get("mountpoint") or ""
            if ev.get("event") == "add":
                log_line("system", f"检测到接入：{label} → {mp}")
                triggered += fire_attach(v)
            elif ev.get("event") == "remove":
                log_line("system", f"设备已移除：{label}（原挂载点 {mp}）")
        try:
            save_config()
        except Exception:
            pass
        return self.send_json({"ok": True, "triggered": triggered, "volumes": len(vols)})

    def agent_ok(self):
        """主机代理的鉴权：请求头里带 token，和配置里的一致才放行。"""
        tok = self.headers.get("X-SyncArk-Token") or ""
        want = ((cfg.get("agent") or {}).get("token") or "")
        return bool(want) and secrets.compare_digest(tok, want)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw.decode() or "{}")
        except Exception:
            return {}

    # -- routes
    def do_GET(self):
        p, _, qs = self.path.partition("?")
        d = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items() if v}
        if self.console_blocked(p):
            return self.deny_public(p)
        # ---- 手机上传：/m 是页面，/api/m/info 用链接里的令牌，不需要登录
        #      （必须放在 guard 之前，手机端没有控制台的登录态）
        if p in ("/m", "/m/"):
            return self.send_file(WEB_ROOT / "m.html", "text/html; charset=utf-8")
        # ---- 主机探针：一键安装脚本和两个小文件，公开可取（不含令牌，令牌由控制台命令带）
        if p in ("/agent/install.sh", "/agent/syncark-agent.py", "/agent/volumes.py"):
            name = p.rsplit("/", 1)[-1]
            ctype = ("text/x-shellscript; charset=utf-8" if name.endswith(".sh")
                     else "text/x-python; charset=utf-8")
            return self.send_file(WEB_ROOT.parent / "agent" / name, ctype)
        if p == "/api/m/info":
            if not mobile_token_ok(d.get("t") or self.headers.get("X-M-Token")):
                return self.send_json({"ok": False, "error": "链接里的令牌不对或已经换了，回电脑上重新扫码"}, 403)
            return self.h_m_info(d)
        if self.guard(p):
            return
        if p == "/api/firewall":
            if d.get("action") == "open":
                o, msg = firewall_open()
                return self.send_json({"ok": True, "opened": o, "msg": msg,
                                       "rule": firewall_rule_exists(refresh=True)})
            return self.send_json({"ok": True, "rule": firewall_rule_exists()})
        if p == "/api/login_info":
            return self.send_json({"auth": auth_on(), "user": (cfg.get("auth") or {}).get("user", "admin"),
                                   "node_name": cfg["node_name"], "version": APP_VERSION})
        if p in ("/", "/index.html"):
            return self.send_file(WEB_ROOT / "index.html")
        if p == "/manifest.webmanifest":
            return self.send_file(WEB_ROOT / "manifest.webmanifest", "application/manifest+json; charset=utf-8")
        if p == "/m/manifest.webmanifest":
            return self.send_file(WEB_ROOT / "m.webmanifest", "application/manifest+json; charset=utf-8")
        if p == "/sw.js":
            return self.send_file(WEB_ROOT / "sw.js", "application/javascript; charset=utf-8")
        if p in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"):
            return self.send_file(WEB_ROOT / p.lstrip("/"), "image/png")
        if p == "/api/federation":
            return self.send_json(federation_payload())
        if p == "/api/hub/status":
            return self.send_json(hub_status_payload())
        if p == "/api/m/qr.svg":
            return self.h_m_qr(d)
        if p == "/api/info":
            return self.send_json({
                "node_name": cfg["node_name"], "ssh_port": recv_port(),
                "web_port": cfg["web_port"], "version": APP_VERSION,
                # Windows 当接收端只有内置 SFTP，没有 shell：对端据此别去跑 test/du/mkdir
                "shell": not IS_WIN,
                "os": "windows" if IS_WIN else "linux",
            })
        if p == "/api/agent/ping":
            # 代理自检用，不需要 token，只回版本，不泄露任何配置
            return self.send_json({"ok": True, "name": "syncark", "version": APP_VERSION,
                                   "node_name": cfg["node_name"]})

        if p == "/api/agent/token":
            ag = cfg.get("agent") or {}
            return self.send_json({"ok": True, "enabled": bool(ag.get("enabled", True)),
                                   "token": ag.get("token", ""),
                                   "host": agent_seen.get("host", ""),
                                   "platform": agent_seen.get("platform", ""),
                                   "last_seen": agent_seen.get("last_seen", 0),
                                   "volumes": agent_volumes})

        if p == "/api/index/head":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            path = (qs.get("path") or [""])[0]
            if not path:
                return self.send_json({"ok": False, "error": "path 必填"})
            return self.send_json(index_db().head(os.path.abspath(path).rstrip("/") or "/"))

        if p == "/api/index/delta":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            path = (qs.get("path") or [""])[0]
            if not path:
                return self.send_json({"ok": False, "error": "path 必填"})
            try:
                since = int((qs.get("since") or ["0"])[0])
                limit = min(20000, int((qs.get("limit") or ["5000"])[0]))
            except Exception:
                since, limit = 0, 5000
            cursor = (qs.get("cursor") or [""])[0]
            return self.send_json(index_db().delta(os.path.abspath(path).rstrip("/") or "/",
                                                   since=since, limit=limit, cursor=cursor))

        if p == "/api/index/status":
            idx = index_db()
            rows = idx.db.execute("SELECT * FROM trees ORDER BY scanned_at DESC").fetchall()
            return self.send_json({"ok": True, "enabled": index_on(),
                                   "trees": [dict(r) for r in rows]})

        if p == "/api/index/scan":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            path = (qs.get("path") or [""])[0]
            if not path:
                return self.send_json({"ok": False, "error": "path 必填"})
            try:
                st = index_db().scan(os.path.abspath(path).rstrip("/") or "/",
                                     device=cfg.get("node_id") or "")
                return self.send_json({"ok": True, "stats": st})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/volumes":
            if not module_on("removable"):
                return self.send_json({"ok": False, "error": "可移动介质模块还没打开", "volumes": []})
            if _list_volumes is None:
                return self.send_json({"ok": False, "error": "这台机器上认不出卷（缺 lsblk）", "volumes": []})
            try:
                return self.send_json({"ok": True, "ready": False,
                                       "volumes": volumes_now()})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e), "volumes": []})

        if p == "/api/cloud/status":
            return self.h_cloud_status()

        if p == "/api/cloud/ls":
            return self.h_cloud_ls(d)

        if p == "/api/cloud/about":
            return self.h_cloud_about(d)

        if p == "/api/cloud/providers":
            return self.h_cloud_providers()

        if p == "/api/cloud/remotes":
            return self.h_cloud_remotes()

        if p == "/api/cloud/test":
            return self.h_cloud_test(d)

        if p == "/api/webdav/list":
            return self.h_dav_list()

        if p == "/api/system":
            return self.send_json(system_info())

        if p == "/api/state":
            return self.send_json(snapshot())
        if p == "/api/browse":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            m = re.search(r"path=([^&]*)", qs)
            raw = urllib.parse.unquote(m.group(1)) if m else ""
            pm = re.search(r"peer=([^&]+)", qs)
            pid = urllib.parse.unquote(pm.group(1)) if pm else ""
            hidden = bool(re.search(r"hidden=1", qs))
            try:
                if pid:
                    return self.send_json(browse_remote(peer_by_id(pid), raw, hidden))
                return self.send_json(browse_list(raw, hidden))
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/config/export":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            pm = re.search(r"pass=([^&]*)", qs)
            pw = urllib.parse.unquote(pm.group(1)) if pm else ""
            try:
                body, ext = _cfg_bundle(pw)
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
            fn = f"syncark-backup-{time.strftime('%Y%m%d-%H%M')}.{ext}"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{fn}"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if p == "/api/history":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            tid = re.search(r"task=([^&]+)", qs)
            tid = urllib.parse.unquote(tid.group(1)) if tid else ""
            lm = re.search(r"limit=(\d+)", qs)
            lim = int(lm.group(1)) if lm else 60
            if not tid:
                return self.send_json({"ok": True, "task": "", "name": "全部任务",
                                       "hist_files": True, "entries": history_all(lim)})
            task = next((t for t in cfg.get("tasks", []) if t.get("id") == tid), None)
            return self.send_json({"ok": True, "task": tid, "name": (task or {}).get("name", ""),
                                   "hist_files": bool((task or {}).get("hist_files")),
                                   "entries": history_read(tid, lim)})

        if p == "/api/history/export":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            tid = re.search(r"task=([^&]+)", qs)
            tid = urllib.parse.unquote(tid.group(1)) if tid else ""
            task = next((t for t in cfg.get("tasks", []) if t.get("id") == tid), None)
            lines = [f"# 同舟 SyncArk 任务历史 · {cfg.get('node_name')} · {time.strftime('%Y-%m-%d %H:%M')}",
                     f"# 任务：{(task or {}).get('name', tid) or tid}"]
            for e in history_read(tid, 200):
                lines.append("")
                lines.append(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(e.get('t0') or 0))} "
                             f"{'成功' if e.get('ok') else '失败'} · {e.get('files', 0)} 个文件 / {e.get('size', '0')}"
                             f" · 用时 {e.get('dur', 0)}s" + (f" · 退出码 {e.get('code')}" if e.get('code') else ""))
                if e.get("error"):
                    lines.append(f"  错误：{e['error']}")
                for it in (e.get("items") or []):
                    lines.append(f"  {it.get('op', '')}  {it.get('path', '')}")
                if e.get("items_total", 0) > len(e.get("items") or []):
                    lines.append(f"  …另有 {e['items_total'] - len(e.get('items') or [])} 个未列出")
            body = ("\n".join(lines) + "\n").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition",
                             f'attachment; filename="syncark-history-{re.sub(r"[^A-Za-z0-9_.-]", "_", tid)}.txt"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if p == "/api/diagnose":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            m = re.search(r"task=([^&]+)", qs)
            try:
                return self.send_json(diagnose_task(urllib.parse.unquote(m.group(1)) if m else ""))
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e), "steps": []})

        if p == "/api/logs":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            m = re.search(r"task=([^&]+)", qs)
            tid = urllib.parse.unquote(m.group(1)) if m else "system"
            ml = re.search(r"limit=(\d+)", qs)
            limit = max(50, min(4000, int(ml.group(1)))) if ml else 800
            if tid == "__all__":
                merged = []
                for k, buf in task_logs.items():
                    merged.extend(list(buf))
                # 每行自带 [MM-DD HH:MM:SS] 前缀，直接按时间串排序就是时间序
                merged.sort(key=lambda x: x[:15])
                return self.send_json({"task": tid, "lines": merged[-limit:]})
            return self.send_json({"task": tid, "lines": list(task_logs.get(tid, []))[-limit:]})

        if p == "/api/logs/export":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            m = re.search(r"task=([^&]+)", qs)
            tid = urllib.parse.unquote(m.group(1)) if m else "system"
            if tid == "__all__":
                merged = []
                for k, buf in task_logs.items():
                    merged.extend(list(buf))
                merged.sort(key=lambda x: x[:15])
                text = "\n".join(merged)
            else:
                path = LOG_DIR / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', str(tid))}.log"
                text = path.read_text("utf-8", "ignore") if path.exists() else "\n".join(task_logs.get(tid, []))
            body = (text or "暂无日志").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition",
                             f'attachment; filename="syncark-log-{re.sub(r"[^A-Za-z0-9_.-]", "_", tid)}.txt"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self.send_json({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        _p = self.path.split("?")[0]
        if _p == "/api/system":
            return self.send_json(system_info())
        if _p == "/api/m/upload":
            qs = self.path.partition("?")[2]
            dd = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items() if v}
            return self.h_m_upload(dd)
        if _p in ("/api/cloud/status", "/api/cloud/ls", "/api/cloud/about", "/api/cloud/providers",
                  "/api/cloud/remotes", "/api/cloud/remote/save", "/api/cloud/remote/del",
                  "/api/cloud/test", "/api/webdav/list", "/api/webdav/save",
                  "/api/webdav/del", "/api/webdav/test"):
            if self.guard(_p):
                return
            try:
                dd = self.body() or {}
                if not isinstance(dd, dict):
                    dd = {}
            except Exception:
                dd = {}
            qs = self.path.partition("?")[2]
            dd = {**{k: v[0] for k, v in urllib.parse.parse_qs(qs).items() if v}, **(dd or {})}
            if _p == "/api/cloud/status":
                return self.h_cloud_status()
            if _p == "/api/cloud/ls":
                return self.h_cloud_ls(dd)
            if _p == "/api/cloud/providers":
                return self.h_cloud_providers()
            if _p == "/api/cloud/remotes":
                return self.h_cloud_remotes()
            if _p == "/api/cloud/remote/save":
                return self.h_cloud_remote_save(dd)
            if _p == "/api/cloud/remote/del":
                return self.h_cloud_remote_del(dd)
            if _p == "/api/cloud/test":
                return self.h_cloud_test(dd)
            if _p == "/api/webdav/list":
                return self.h_dav_list()
            if _p == "/api/webdav/save":
                return self.h_dav_save(dd)
            if _p == "/api/webdav/del":
                return self.h_dav_del(dd)
            if _p == "/api/webdav/test":
                return self.h_dav_test(dd)
            return self.h_cloud_about(dd)
        p = self.path.split("?")[0]
        d = self.body()
        if self.console_blocked(p):
            return self.deny_public(p)
        if self.guard(p):
            return

        if p == "/api/hub/join":
            url = str(d.get("url") or "").strip()
            code = str(d.get("code") or "").strip()
            if not url or not code:
                return self.send_json({"ok": False, "error": "总舵地址和入网码都要填"})
            if not re.match(r"^https?://", url):
                url = "http://" + url
            if hub_mod is None:
                return self.send_json({"ok": False, "error": "这个版本没带总舵客户端"})
            platform = "windows" if IS_WIN else ("macos" if (plat and getattr(plat, "IS_MAC", False)) else "linux")
            tok, hub_name, err = hub_mod.join(url, code, cfg.get("node_id") or "",
                                              cfg.get("node_name") or "", platform, APP_VERSION)
            if err:
                return self.send_json({"ok": False, "error": err})
            with cfg_lock:
                h = cfg.setdefault("hub", {})
                h.update({"url": url.rstrip("/"), "token": tok, "joined_at": time.time(),
                          "local_override": False})
                save_config()
            log_line("system", f"已加入总舵 {hub_name}（{url}），当前托管级别 {cfg['hub'].get('mode') or 'L0'}")
            return self.send_json({"ok": True, "hub_name": hub_name, "mode": cfg["hub"].get("mode") or "L0"})

        if p == "/api/hub/leave":
            with cfg_lock:
                cfg["hub"] = {"url": "", "token": "", "mode": "L0", "group": "",
                              "local_override": False, "joined_at": 0}
                save_config()
            log_line("system", "已断开总舵连接，本机任务照常跑")
            return self.send_json({"ok": True})

        if p == "/api/hub/mode":
            mode = str(d.get("mode") or "").upper()
            if mode not in ("L0", "L1", "L2"):
                return self.send_json({"ok": False, "error": "托管级别只能是 L0 / L1 / L2"})
            with cfg_lock:
                cfg.setdefault("hub", {})["mode"] = mode
                save_config()
            log_line("system", f"托管级别改为 {mode}（这个只能在本机改）")
            return self.send_json({"ok": True, "mode": mode})

        if p == "/api/hub/override":
            on = bool(d.get("on"))
            with cfg_lock:
                cfg.setdefault("hub", {})["local_override"] = on
                save_config()
            log_line("system", "已按下本地接管（紧急停止），暂停接受总舵下发" if on
                     else "已解除本地接管，恢复接受总舵下发")
            return self.send_json({"ok": True, "local_override": on})

        if p == "/api/agent/report":
            if not self.agent_ok():
                return self.send_json({"ok": False, "error": "token 不对"}, 401)
            if not ((cfg.get("agent") or {}).get("enabled", True)):
                return self.send_json({"ok": False, "error": "这台机器上的代理上报没打开"}, 403)
            return self.handle_agent_report(d)

        if p == "/api/login":
            ip = self.client_address[0]
            if throttle_blocked(ip):
                return self.send_json({"ok": False, "error": "尝试次数太多，请 10 分钟后再试"})
            time.sleep(0.4)  # 拖慢暴力尝试
            if not auth_on():
                return self.send_json({"ok": True})
            if not check_password(str(d.get("user", "")).strip(), str(d.get("password", ""))):
                throttle_fail(ip, "登录")
                log_line("system", f"登录失败：来自 {ip}")
                return self.send_json({"ok": False, "error": "用户名或密码不对"})
            throttle_ok(ip)
            tok = new_session(30 if d.get("remember", True) else 1)
            log_line("system", f"登录成功：来自 {self.client_address[0]}")
            body = json.dumps({"ok": True}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.set_cookie(tok, 30 if d.get("remember", True) else 1)
            self.end_headers()
            self.wfile.write(body)
            return

        if p == "/api/logout":
            drop_session(self.cookie_token())
            body = json.dumps({"ok": True}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", f"{AUTH_COOKIE}=; Path=/; Max-Age=0")
            self.end_headers()
            self.wfile.write(body)
            return

        if p == "/api/auth/save":
            pw = str(d.get("password") or "")
            want = bool(d.get("enabled"))
            with cfg_lock:
                a = cfg.setdefault("auth", {})
                if d.get("user"):
                    a["user"] = str(d["user"]).strip() or "admin"
                if pw:
                    if len(pw) < 4:
                        return self.send_json({"ok": False, "error": "密码太短，至少 4 位"})
                    a["salt"], a["hash"] = _pw_hash(pw)
                    a["sessions"] = {}   # 改密码后旧登录全部失效
                if want and not a.get("hash"):
                    return self.send_json({"ok": False, "error": "先填一个密码再打开登录保护"})
                a["enabled"] = want
                save_config()
            log_line("system", "登录保护已" + ("开启" if want else "关闭"))
            if want and pw:
                tok = new_session()
                body = json.dumps({"ok": True}, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.set_cookie(tok)
                self.end_headers()
                self.wfile.write(body)
                return
            return self.send_json({"ok": True})

        if p == "/api/pair_request":
            ip = self.client_address[0]
            if throttle_blocked(ip):
                return self.send_json({"ok": False, "error": "配对尝试太频繁，请 10 分钟后再试"})
            if str(d.get("code", "")).strip() != cfg["pair_code"]:
                throttle_fail(ip, "配对")
                return self.send_json({"ok": False, "error": "配对码不正确"})
            throttle_ok(ip)
            newkey = str(d.get("pubkey", "")).strip()
            try:
                add_authorized_key(newkey)
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
            name = d.get("from_name") or "未命名设备"
            with cfg_lock:
                # 按「公钥」去重，不按设备名去重。
                # 同一台机器上可能同时跑着两个实例（正式安装版 + 测试版/绿色版），
                # 它们的节点名都是主机名，所以名字会撞。以前按名字去重会把先配对的
                # 那把公钥从 authorized_keys 删掉 —— 表现是那台一直连不上，本机日志
                # 每 20 秒刷一条「拒绝未授权的公钥」。名字只用来显示，不去重。
                inc = list(cfg.get("incoming") or [])
                same = next((i for i in inc if i.get("key") == newkey), None)
                if same:
                    same["name"] = name
                    same["at"] = time.time()
                    same["host"] = self.client_address[0]
                else:
                    inc.append({"name": name, "at": time.time(), "key": newkey,
                                "host": self.client_address[0]})
                if len(inc) > 50:                      # 兜个上限，避免无脑堆积
                    inc = inc[-50:]
                cfg["incoming"] = inc
                rotated = False
                if cfg.get("pair_rotate", True):
                    cfg["pair_code"] = new_pair_code()
                    rotated = True
                save_config()
            log_line("system", f"{name} 已配对进来，现在可以把数据推给本机了")
            # 别人配对进来时接收端还没起（常见：先开了「允许接收」，但当时没有
            # 任何公钥，服务按设计拒启；配完对又得手动重启一次才发现能收）。这里
            # 直接补起，配对完就能收，不用重启。
            # 1.6.3 起这段和「我主动配别人」共用同一个 auto_serve()。
            auto_serve(f"{name} 配对进来")
            if rotated:
                log_line("system", f"配对码已自动换成新的（概览页可看），旧码立即失效")
            # 1.6.3：把本机公钥一起回给发起方，让一次配对就打通双向
            # （老版本不认这个字段，忽略即可）
            return self.send_json({"ok": True, "node_name": cfg["node_name"],
                                   "ssh_port": recv_port(), "pubkey": pubkey(),
                                   "os": "windows" if IS_WIN else "linux"})

        if p == "/api/pair":
            try:
                peer = pair_with(d.get("host", "").strip(), d.get("code", ""), int(d.get("web_port") or WEB_PORT))
                return self.send_json({"ok": True, "peer": peer})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/discover":
            try:
                return self.send_json({"ok": True, "nodes": discover(int(d.get("web_port") or WEB_PORT))})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/diagnose":
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            m = re.search(r"task=([^&]+)", qs)
            try:
                return self.send_json(diagnose_task(urllib.parse.unquote(m.group(1)) if m else ""))
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e), "steps": []})

        if p == "/api/ssh_health":
            return self.send_json(ssh_health())

        if p == "/api/ssh_health_fix":
            return self.send_json(ssh_health_fix())

        if p == "/api/keys/fps":
            fps = authorized_fingerprints()
            return self.send_json({"ok": True, "keys": fps, "count": len(fps)})

        if p == "/api/digest/preview":
            try:
                return self.send_json({"ok": True, "text": build_digest()})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/config/import":
            import base64
            data = str(d.get("data") or "")
            if not data:
                return self.send_json({"ok": False, "error": "没收到文件内容"})
            try:
                blob = base64.b64decode(data, validate=False)
                info = _cfg_restore(blob, str(d.get("pass") or ""))
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
            log_line("system", f"配置已从备份包还原：{info.get('tasks')} 个任务、{info.get('peers')} 台设备"
                               f"（旧配置留了 {info.get('backup')}）")
            return self.send_json({"ok": True, **info})

        if p == "/api/update/check":
            return self.send_json({"ok": True, "update": check_update(True)})

        if p == "/api/selfcheck":
            try:
                return self.send_json(selfcheck())
            except Exception as e:
                return self.send_json({"ok": False, "items": [], "error": str(e)})

        if p == "/api/keys/apply":
            ok = apply_authorized_keys()
            return self.send_json({"ok": ok, "error": "" if ok else "没有可用的公钥文件"})

        if p == "/api/peers/fix_remote":
            try:
                return self.send_json(fix_remote_sshd(d.get("id", "")))
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/peers/repair":
            try:
                return self.send_json(repair_peer(d.get("id", ""), d.get("code", "")))
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/peers/forget_host":
            return self.send_json(forget_host(d.get("id", "")))

        if p == "/api/peers/add_manual":
            host = str(d.get("host") or "").strip()
            if not host:
                return self.send_json({"ok": False, "error": "对端地址必须填"})
            web_port = int(d.get("web_port") or WEB_PORT)
            # 先问对端一句：拿它的名字和接收端口（Win 默认 19723、Linux 默认 19722，不一样，别让用户自己猜）
            disc = {}
            try:
                disc = http_json(f"http://{host}:{web_port}/api/info", timeout=4) or {}
            except Exception:
                disc = {}
            try:
                port = int(d.get("port") or disc.get("ssh_port") or SSH_PORT)
            except Exception:
                port = SSH_PORT
            name = (str(d.get("name") or "").strip()[:40]
                    or str(disc.get("node_name") or "").strip()[:40] or host)
            with cfg_lock:
                old = next((x for x in cfg.get("peers", []) if x.get("host") == host), None)
                if old and not old.get("manual"):
                    return self.send_json({"ok": False,
                                           "error": f"这个地址上已经有「{old.get('name')}」了，不用再加。"
                                                    f"要是它换了端口，先删掉它再重新添加"})
                peer = {"id": (old or {}).get("id") or new_id("p"), "name": name, "host": host,
                        "port": port, "web_port": web_port, "online": False, "checked": 0,
                        "manual": True}
                cfg["peers"] = [x for x in cfg.get("peers", []) if x.get("host") != host]
                cfg["peers"].append(peer)
                save_config()
            if disc and not d.get("port"):
                log_line("system", f"手动添加设备 {name}（{host}:{port}），端口是从对端问到的")
            else:
                log_line("system", f"手动添加设备 {name}（{host}:{port}），没有联系上对端，先当作离线")
            return self.send_json({"ok": True, "peer": peer, "found": bool(disc)})

        if p == "/api/keys/trust":
            key = str(d.get("key") or "").strip()
            try:
                add_authorized_key(key)
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
            fp = key_fingerprint(key)
            name = str(d.get("name") or "").strip()[:40] or f"手动信任 {fp[:16]}"
            with cfg_lock:
                cfg["incoming"] = [i for i in cfg.get("incoming", []) if i.get("key") != key]
                cfg["incoming"].append({"name": name, "at": time.time(), "key": key, "manual": True})
                save_config()
            log_line("system", f"手动信任了一个公钥（{name}）：{fp}")
            return self.send_json({"ok": True, "fp": fp})

        if p == "/api/peers/delete":
            keys = []
            gone = None
            with cfg_lock:
                gone = next((x for x in cfg["peers"] if x["id"] == d.get("id")), None)
                cfg["peers"] = [x for x in cfg["peers"] if x["id"] != d.get("id")]
                cfg["tasks"] = [t for t in cfg["tasks"] if t["peer_id"] != d.get("id")]
                # 解除配对要真把对方放进来的路子堵上：对端记录里存过公钥就按公钥删，
                # 没存（老记录）就按 host / 名字把 incoming 里对应这台机器的公钥一起摘掉。
                if gone:
                    if gone.get("pubkey"):
                        keys.append(gone["pubkey"])
                    gh = (gone.get("host") or "").strip()
                    gn = (gone.get("name") or "").strip()
                    for i in cfg.get("incoming") or []:
                        hit = ((gh and (i.get("host") or "").strip() == gh)
                               or (gn and (i.get("name") or "").strip() == gn))
                        if hit and i.get("key"):
                            keys.append(i["key"])
                    keys = list(dict.fromkeys(keys))
                    if keys:
                        cfg["incoming"] = [i for i in (cfg.get("incoming") or [])
                                           if i.get("key") not in keys]
                save_config()
            removed = False
            for k in keys if gone else []:
                try:
                    removed = remove_authorized_key(k) or removed
                except Exception:
                    pass
            if gone:
                log_line("system", f"已解除与 {gone.get('name')} 的配对"
                                    + (f"，并摘掉了它 {len(keys)} 把公钥" if keys else "，它没留公钥"))
            return self.send_json({"ok": True, "key_removed": removed, "keys_removed": len(keys)})

        if p == "/api/incoming/delete":
            name = str(d.get("name") or "").strip()
            key = str(d.get("key") or "").strip()
            with cfg_lock:
                inc = list(cfg.get("incoming") or [])
                if key:
                    # 同名设备可能有多把公钥（同一台机器的多个实例），按公钥精确删
                    ents = [i for i in inc if i.get("key") == key]
                    inc = [i for i in inc if i.get("key") != key]
                else:
                    ents = [i for i in inc if i.get("name") == name]
                    inc = [i for i in inc if i.get("name") != name]
                cfg["incoming"] = inc
                save_config()
            removed = False
            for e in ents:
                try:
                    removed = remove_authorized_key(e.get("key", "")) or removed
                except Exception:
                    pass
            if ents:
                log_line("system", f"已移除允许推送的设备 {name}"
                                    + ("，它的公钥也一并删掉了" if removed else "（没找到对应公钥，可能已经不是最新）"))
            return self.send_json({"ok": bool(ents), "key_removed": removed,
                                   "error": "" if ents else "没有这台设备"})

        if p == "/api/tasks/save":
            return self.send_json(api_task_save(d.get("task") or {}))

        if p == "/api/m/token/reset":
            with cfg_lock:
                cfg.setdefault("mobile", {})["token"] = secrets.token_urlsafe(12)
                save_config()
            log_line("system", "[手机] 上传令牌已重置，旧链接立刻失效")
            return self.send_json({"ok": True, "mobile": mobile_conf()})

        if p == "/api/tasks/duplicate":
            with cfg_lock:
                src_task = next((x for x in cfg["tasks"] if x["id"] == d.get("id")), None)
                if not src_task:
                    return self.send_json({"ok": False, "error": "任务不存在"})
                n = _task_clean_copy(src_task)
                n["id"] = new_id("t")
                n["name"] = (src_task.get("name") or "任务") + " 副本"
                n["paused"] = True          # 复制出来先停着，别跟原任务抢带宽
                cfg["tasks"].append(n)
                save_config()
            log_line("system", f"已复制任务：{src_task.get('name')} → {n['name']}（处于暂停状态）")
            return self.send_json({"ok": True, "task": n})

        if p == "/api/tasks/export":
            with cfg_lock:
                items = [_task_clean_copy(t) for t in cfg["tasks"]]
            return self.send_json({"ok": True, "version": APP_VERSION,
                                   "exported": time.strftime("%Y-%m-%d %H:%M:%S"),
                                   "node": cfg.get("node_name"), "tasks": items})

        if p == "/api/tasks/import":
            incoming = d.get("tasks")
            if isinstance(incoming, dict):
                incoming = incoming.get("tasks")
            if not isinstance(incoming, list) or not incoming:
                return self.send_json({"ok": False, "error": "这份文件里没有任务列表"})
            added, skipped = [], []
            with cfg_lock:
                _names = set((t.get("name") or "") for t in cfg["tasks"])
                for raw in incoming[:200]:
                    if not isinstance(raw, dict):
                        skipped.append({"name": "", "reason": "不是一条任务"})
                        continue
                    name = (raw.get("name") or "").strip() or "导入的任务"
                    if not (raw.get("src") or raw.get("cloud_remote") or raw.get("dav_id")):
                        skipped.append({"name": name, "reason": "缺少源目录或远端"})
                        continue
                    # 重名的自动加后缀，否则界面上两个同名任务分不清哪个是哪个
                    nm, k = name, 2
                    while nm in _names:
                        nm = f"{name}（导入）" if k == 2 else f"{name}（导入{k}）"
                        k += 1
                    _names.add(nm)
                    n = _task_clean_copy(raw)
                    n["id"] = new_id("t")
                    n["name"] = nm
                    n["paused"] = True      # 导入的先停着，确认路径对得上再开
                    if (n.get("direction") or "push") not in DIRECTIONS:
                        n["direction"] = "push"
                    cfg["tasks"].append(n)
                    added.append({"id": n["id"], "name": n["name"]})
                if added:
                    save_config()
            log_line("system", f"导入任务：新增 {len(added)} 条，跳过 {len(skipped)} 条")
            return self.send_json({"ok": True, "added": len(added), "tasks": added, "skipped": skipped})

        if p == "/api/tasks/pause":
            with cfg_lock:
                t = next((x for x in cfg["tasks"] if x["id"] == d.get("id")), None)
                if not t:
                    return self.send_json({"ok": False, "error": "任务不存在"})
                t["paused"] = bool(d.get("paused"))
                t["desired"] = "paused" if t["paused"] else "running"
                if d.get("paused"):
                    retry_state.pop(d.get("id"), None)   # 手动暂停就别偷偷重试了
                save_config()
            still = bool(running.get(d.get("id")))
            log_line(d.get("id"), ("已暂停调度；当前这一轮还在跑，跑完就不再自动跑了" if still else "已暂停调度")
                     if d.get("paused") else "已恢复调度")
            return self.send_json({"ok": True, "paused": t["paused"], "running_now": still})

        if p == "/api/tasks/cancel":
            tid = d.get("id", "")
            proc = running_procs.get(tid)
            if not proc:
                # 内置同步引擎（SFTP，Windows↔Windows 默认）不拉起外部进程，
                # 靠 cancel_requested 让传输循环自己收尾。
                if running.get(tid) or tid in pending_start:
                    cancel_requested.add(tid)
                    retry_state.pop(tid, None)
                    log_line(tid, "收到停止指令，正在中断本轮（内置引擎）")
                    return self.send_json({"ok": True})
                return self.send_json({"ok": False, "error": "这个任务当前没在跑"})
            cancel_requested.add(tid)
            retry_state.pop(tid, None)
            try:
                proc.kill()
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
            log_line(tid, "收到停止指令，正在中断本轮")
            return self.send_json({"ok": True})

        if p == "/api/tasks/delete":
            tid = d.get("id", "")
            # 正在跑的任务得先掐掉。不然任务从列表里消失了、rsync 还在往目标盘写，
            # 用户以为删干净了，回头改目录或清数据就跟它撞上。
            proc = running_procs.get(tid)
            if proc:
                cancel_requested.add(tid)
                try:
                    proc.kill()
                except Exception:
                    pass
            retry_state.pop(tid, None)
            task_status.pop(tid, None)
            deleted_tids.add(tid)
            with cfg_lock:
                cfg["tasks"] = [t for t in cfg["tasks"] if t["id"] != tid]
                save_config()
            # 日志和历史跟着任务一起清，列表里都没这个任务了，留着只占地方
            for suffix in (".log", ".log.1"):
                try:
                    (LOG_DIR / f"{tid}{suffix}").unlink()
                except Exception:
                    pass
            try:
                history_path(tid).unlink()
            except Exception:
                pass
            task_logs.pop(tid, None)
            log_line("system", f"任务已删除，这一轮如果还在跑已经中断（{tid}）" if proc else f"任务已删除（{tid}）")
            return self.send_json({"ok": True})

        if p == "/api/tasks/run":
            tid = d.get("id")
            # 页面上的按钮如果指向一个已删除/不存在的任务，不校验就会一路走到底：
            # run_task 抛异常被 daemon 线程静默吞掉，接口照样回 ok，前端弹「已开始同步」，
            # 实际什么都没跑，用户只能干瞪着一个不动的任务（真机上踩过）。
            _known = {t.get("id") for t in (cfg.get("tasks") or [])}
            if not tid or tid not in _known:
                return self.send_json({"ok": False, "error": "找不到这个任务（可能已经被删了），刷新页面再来一次"})
            if running.get(tid) or tid in pending_start:
                return self.send_json({"ok": False, "error": "这一轮还没跑完，等它结束"})
            if start_task_async(tid, manual=True):
                return self.send_json({"ok": True})
            # 并发满了：排队，别让用户看到一个「失败」
            pos = queue_run_when_free(tid, manual=True)
            return self.send_json({"ok": True, "queued": True, "ahead": pos,
                                   "note": f"现在有 {running_count()} 个任务在跑，这一轮已排队（第 {pos} 个），"
                                           f"前面的跑完会自动开始"})

        if p == "/api/settings":
            browse_extra_bad = []
            with cfg_lock:
                if d.get("bw_profile") in ("100m", "1000m", "2500m", "10g"):
                    cfg["bw_profile"] = d["bw_profile"]
                if "autostart" in d:
                    want_auto = bool(d["autostart"])
                    ok_auto = plat.autostart_set(want_auto) if (plat and hasattr(plat, "autostart_set")) else False
                    if not ok_auto:
                        log_line("system", "开机自启只在 Windows 安装版里可用（源码运行时跳过）")
                if isinstance(d.get("mobile"), dict) and "auto" in d["mobile"]:
                    cfg.setdefault("mobile", {})["auto"] = bool(d["mobile"]["auto"])
                if isinstance(d.get("mobile"), dict) and "keep_days" in d["mobile"]:
                    try:
                        cfg.setdefault("mobile", {})["keep_days"] = max(0, min(3650, int(d["mobile"]["keep_days"] or 0)))
                    except Exception:
                        pass
                if isinstance(d.get("mobile"), dict) and isinstance(d["mobile"].get("dirs"), list):
                    clean, seen = [], set()
                    for x in d["mobile"]["dirs"]:
                        x = str(x or "").strip().rstrip("/")
                        if not x.startswith("/") or not os.path.isdir(x) or x in seen:
                            continue
                        seen.add(x)
                        clean.append(x)
                        if len(clean) >= 10:
                            break
                    cfg.setdefault("mobile", {})["dirs"] = clean
                if d.get("node_name"):
                    cfg["node_name"] = str(d["node_name"])[:40]
                if "allow_receive" in d:
                    want = bool(d["allow_receive"])
                    if IS_WIN:
                        s = cfg.setdefault("serve", {})
                        if want != bool(s.get("enabled")):
                            s["enabled"] = want
                            ok = sftpd_ctl("start" if want else "stop")
                            if want:
                                # 每次打开都对一遍规则：端口换过（SERVE_PORT 改过 / 被占用
                                # 自动换）时旧规则还留着旧端口，界面显示"已放行"但外面进不来。
                                fw_ok, fw_msg = firewall_recv_open()
                                if not fw_ok:
                                    log_line("system", f"接收端口没放行：{fw_msg}")
                            if want and not ok:
                                # 起不来（没配过对 / 端口被占）就别显示"已开启"，免得对方一直连不上
                                s["enabled"] = False
                                return self.send_json({"ok": False,
                                                       "error": "接收端没起来：先完成一次配对，或检查端口 " +
                                                                str(serve_cfg()["port"]) + " 是否被占用"})
                    elif want != cfg["allow_receive"]:
                        cfg["allow_receive"] = want
                        sshd_ctl("start" if want else "stop")
                if d.get("pair_code"):
                    cfg["pair_code"] = re.sub(r"\D", "", str(d["pair_code"]))[:8] or cfg["pair_code"]
                if isinstance(d.get("notify"), dict):
                    n = cfg.setdefault("notify", {})
                    nn = d["notify"]
                    if "enabled" in nn:
                        n["enabled"] = bool(nn["enabled"])
                    if "webhook" in nn:
                        n["webhook"] = str(nn["webhook"]).strip()[:500]
                    if nn.get("on") in ("fail", "all"):
                        n["on"] = nn["on"]
                    if "offline_enabled" in nn:
                        n["offline_enabled"] = bool(nn["offline_enabled"])
                    if "on_start" in nn:
                        n["on_start"] = bool(nn["on_start"])
                    if "skip_empty" in nn:
                        n["skip_empty"] = bool(nn["skip_empty"])
                    if "recover" in nn:
                        n["recover"] = bool(nn["recover"])
                    if "fail_threshold" in nn:
                        try:
                            n["fail_threshold"] = max(1, min(50, int(nn["fail_threshold"] or 3)))
                        except Exception:
                            pass
                    if "done_enabled" in nn:
                        n["done_enabled"] = bool(nn["done_enabled"])
                    if "done_idle_min" in nn:
                        try:
                            n["done_idle_min"] = max(1, min(240, int(nn["done_idle_min"] or 3)))
                        except Exception:
                            pass
                    if "offline_hours" in nn:
                        try:
                            n["offline_hours"] = max(1, min(720, int(nn["offline_hours"] or 24)))
                        except Exception:
                            pass
                    if nn.get("format") in ("text", "markdown"):
                        n["format"] = nn["format"]
                    if isinstance(nn.get("digest"), dict):
                        g = n.setdefault("digest", {"enabled": False, "at": "09:00", "last_sent": ""})
                        dg = nn["digest"]
                        if "enabled" in dg:
                            g["enabled"] = bool(dg["enabled"])
                        if "at" in dg:
                            g["at"] = _hhmm(dg["at"]) or "09:00"
                if "startup_sync" in d:
                    cfg["startup_sync"] = bool(d["startup_sync"])
                if "startup_delay" in d:
                    try:
                        cfg["startup_delay"] = max(0, min(600, int(d["startup_delay"] or 15)))
                    except Exception:
                        pass
                if "portable_mode" in d:
                    cfg["portable_mode"] = bool(d["portable_mode"])
                if "ui_browse" in d:
                    cfg["ui_browse"] = bool(d["ui_browse"])
                if "ui_diag" in d:
                    cfg["ui_diag"] = bool(d["ui_diag"])
                if "progress_enabled" in d:
                    cfg["progress_enabled"] = bool(d["progress_enabled"])
                if "index_enabled" in d:
                    cfg["index_enabled"] = bool(d["index_enabled"])
                if "index_dir_cache" in d:
                    cfg["index_dir_cache"] = bool(d["index_dir_cache"])
                if "index_cache_min_entries" in d:
                    try:
                        cfg["index_cache_min_entries"] = max(0, int(d["index_cache_min_entries"]))
                    except Exception:
                        pass
                if "rsync_inplace" in d:
                    cfg["rsync_inplace"] = bool(d["rsync_inplace"])
                if "sock_buf_kb" in d:
                    try:
                        cfg["sock_buf_kb"] = max(0, int(d["sock_buf_kb"]))
                    except Exception:
                        pass
                if "whole_file" in d:
                    cfg["whole_file"] = bool(d["whole_file"])
                if "streams" in d:
                    try:
                        cfg["streams"] = max(0, min(6, int(d["streams"])))   # 0 = 自动
                    except Exception:
                        pass
                if "index_peer_refresh_secs" in d:
                    try:
                        cfg["index_peer_refresh_secs"] = max(0.0, float(d["index_peer_refresh_secs"]))
                    except Exception:
                        pass
                if "index_full_scan_hours" in d:
                    try:
                        cfg["index_full_scan_hours"] = max(0.0, float(d["index_full_scan_hours"]))
                    except Exception:
                        pass
                if isinstance(d.get("relay"), dict):
                    r = cfg.setdefault("relay", {})
                    if "dir" in d["relay"]:
                        r["dir"] = str(d["relay"].get("dir") or "").strip()
                    if "keep_failed" in d["relay"]:
                        r["keep_failed"] = bool(d["relay"].get("keep_failed"))
                if "console_local_only" in d:
                    cfg["console_local_only"] = bool(d["console_local_only"])
                if "pair_rotate" in d:
                    cfg["pair_rotate"] = bool(d["pair_rotate"])
                if "preflight" in d:
                    v = str(d.get("preflight") or "").strip().lower()
                    if v in ("off", "warn", "strict"):
                        cfg["preflight"] = v
                if "update_check" in d:
                    cfg["update_check"] = bool(d["update_check"])
                if "retry_enabled" in d:
                    cfg["retry_enabled"] = bool(d["retry_enabled"])
                if "retry_times" in d:
                    try:
                        cfg["retry_times"] = max(1, min(10, int(d["retry_times"] or 3)))
                    except Exception:
                        pass
                if "retry_delay" in d:
                    try:
                        cfg["retry_delay"] = max(5, min(3600, int(d["retry_delay"] or 60)))
                    except Exception:
                        pass
                if "browse_extra" in d:
                    raw = d.get("browse_extra")
                    if isinstance(raw, str):
                        raw = re.split(r"[\n;]+", raw)
                    items, bad = [], []
                    for it in (raw or []):
                        t = str(it or "").strip().strip('"')
                        if not t:
                            continue
                        try:
                            pp = Path(t).expanduser()
                            if not pp.is_dir():
                                bad.append(t)
                                continue
                            v = str(pp.resolve())
                        except Exception:
                            bad.append(t)
                            continue
                        if v not in items:
                            items.append(v)
                    cfg["browse_extra"] = items[:12]
                    browse_extra_bad = bad
                if "max_parallel" in d:
                    try:
                        cfg["max_parallel"] = max(1, min(10, int(d["max_parallel"] or 1)))
                    except Exception:
                        pass
                if isinstance(d.get("modules"), dict):
                    m = cfg.setdefault("modules", {})
                    for k, v in d["modules"].items():
                        if k in MODULES and not MODULES[k].get("always"):
                            m[k] = bool(v)
                if "onboarded" in d:
                    cfg["onboarded"] = bool(d["onboarded"])
                if d.get("new_pair_code"):
                    cfg["pair_code"] = "".join(secrets.choice("0123456789") for _ in range(6))
                save_config()
            _resp = {"ok": True, "state": snapshot()}
            if browse_extra_bad:
                _resp["browse_bad"] = browse_extra_bad
            return self.send_json(_resp)

        if p == "/api/browse/mkdir":
            try:
                if d.get("peer"):
                    p_ = Path(d.get("path", "") or "/") / str(d.get("name", "")).strip()
                    mkdir_remote(peer_by_id(d["peer"]), str(p_))
                    return self.send_json({"ok": True, "path": str(p_)})
                return self.send_json(browse_mkdir(d.get("path", ""), d.get("name", "")))
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        if p == "/api/agent/token":
            ag = cfg.setdefault("agent", {})
            if d.get("regenerate"):
                ag["token"] = secrets.token_hex(16)
                save_config()
                log_line("system", "主机代理的 token 已重新生成，旧 token 立即失效")
                return self.send_json({"ok": True, "token": ag["token"]})
            if "enabled" in d:
                ag["enabled"] = bool(d["enabled"])
                save_config()
            return self.send_json({"ok": True, "token": ag.get("token", ""),
                                   "enabled": bool(ag.get("enabled", True))})

        if p == "/api/history/clear":
            return self.send_json({"ok": history_clear(d.get("task", ""))})

        if p == "/api/logs/clear":
            tid = str(d.get("task") or "system")
            if tid == "__all__":
                task_logs.clear()
                try:
                    for f in LOG_DIR.glob("*.log"):
                        f.unlink()
                except Exception:
                    pass
                return self.send_json({"ok": True})
            task_logs.pop(tid, None)
            try:
                f = LOG_DIR / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', tid)}.log"
                if f.exists():
                    f.unlink()
            except Exception:
                pass
            return self.send_json({"ok": True})

        if p in ("/api/selfcheck/run", "/api/tasks/selfcheck"):
            # 名字容易和上面「环境自检」撞车：那个查挂载和权限，这个查任务路径
            try:
                r = run_selfcheck()
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
            return self.send_json({"ok": True, "selfcheck": r})

        if p == "/api/notify/channel/save":
            ch = d.get("channel") or {}
            ch["type"] = ch.get("type") if ch.get("type") in CHANNEL_TYPES else "generic"
            ch["params"] = ch.get("params") or {}
            if ch["params"].get("format") not in ("text", "markdown"):
                ch["params"].pop("format", None)
            with cfg_lock:
                n = cfg.setdefault("notify", {})
                chans = [x for x in (n.get("channels") or []) if x.get("id") != ch.get("id")]
                if not ch.get("id"):
                    ch["id"] = new_id("ch")
                ch.setdefault("name", CHANNEL_TYPES[ch["type"]]["label"])
                ch.setdefault("enabled", True)
                chans.append(ch)
                n["channels"] = chans
                n.pop("webhook", None)
                save_config()
            log_line("system", f"通知渠道已保存：{ch.get('name')}")
            return self.send_json({"ok": True, "channel": ch})

        if p == "/api/notify/channel/delete":
            with cfg_lock:
                n = cfg.setdefault("notify", {})
                n["channels"] = [x for x in (n.get("channels") or []) if x.get("id") != d.get("id")]
                save_config()
            return self.send_json({"ok": True})

        if p == "/api/notify/channel/test":
            ch = d.get("channel") or {}
            if ch.get("id"):
                ch = next((x for x in (cfg.get("notify", {}).get("channels") or [])
                           if x.get("id") == ch["id"]), ch)
            try:
                ok, err = send_to_channel(ch, "这是一条 同舟 SyncArk 测试消息，收到就说明这条通道通了。", "同舟 SyncArk 测试")
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})
            return self.send_json({"ok": ok, "error": err})

        if p == "/api/notify/test":
            text = f"🔔 同舟 SyncArk 测试消息\n设备：{cfg['node_name']}\n收到说明这条通道可用。"
            chans = notify_channels()
            if not chans:
                return self.send_json({"ok": False, "error": "还没有配置任何渠道"})
            results = []
            for ch in chans:
                ok, err = send_to_channel(ch, text, "同舟 SyncArk 测试")
                results.append({"name": ch.get("name") or ch.get("type"), "ok": ok, "error": err})
            return self.send_json({"ok": all(r["ok"] for r in results), "results": results,
                                   "error": "" if all(r["ok"] for r in results) else "有渠道没发出去"})

        if p == "/api/keys/regenerate":
            try:
                for f in (KEY_FILE, KEYS_DIR / "id_ed25519.pub"):
                    if f.exists():
                        f.unlink()
                ensure_keypair()
                return self.send_json({"ok": True, "pubkey": pubkey()})
            except Exception as e:
                return self.send_json({"ok": False, "error": str(e)})

        return self.send_json({"ok": False, "error": "not found"}, 404)


def recover_interrupted():
    """上次进程是被硬停的（断电、docker restart、OOM）：把那些跑到一半的任务标出来。

    不这么做的话，界面上还挂着"上次成功"，其实这一轮根本没跑完，
    以为数据已经到齐了才最要命。
    """
    hit = 0
    with cfg_lock:
        for t in cfg.get("tasks") or []:
            if t.pop("running_since", None):
                t["last_result"] = "interrupted"
                t["last_error"] = "上次没跑完：程序在同步中途重启或断电了，可以再跑一次"
                hit += 1
        if hit:
            save_config()
    if hit:
        log_line("system", f"发现 {hit} 个任务上次是被中途打断的，已标记成「未跑完」")


class Srv(ThreadingHTTPServer):
    """跳过 socket.getfqdn —— 打包后没带 encodings.idna 时它会让启动直接崩。

    http.server.HTTPServer.server_bind 会拿监听地址去反查主机名，内网里 DNS
    一抽风就抛 `LookupError: unknown encoding: idna`，进程连端口都没起来（用户看到
    的就是「装完打不开」）。server_name 只用于回写响应头，给个固定值即可。
    """
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "syncark"
        self.server_port = self.server_address[1]


def main():
    load_config()
    if effective_role() == "hub" or "--hub" in _sys.argv[1:]:
        # 总舵：独立入口，不加载同步引擎（不建任务调度、不开 sshd、不碰 /data）
        try:
            from hub.hubapp import main as hub_main
        except Exception as e:
            print(f"总舵入口加载失败：{e}", flush=True)
            return
        return hub_main()
    if "--probe-volumes" in _sys.argv[1:]:
        # 给上层进程当"另一双眼睛"用：把卷列表写进指定文件再退出。
        # 走文件而不是 stdout——Windows 打包成无控制台程序后，stdout 是空的，
        # 上层根本抓不到（alpha32 第一次就栽在这）。
        argv = _sys.argv[1:]
        out = ""
        i = argv.index("--probe-volumes")
        if len(argv) > i + 1:
            out = argv[i + 1]
        try:
            vols = _list_volumes() if _list_volumes else []
        except Exception:
            vols = []
        text = json.dumps({"volumes": vols}, ensure_ascii=False)
        if out:
            try:
                with open(out, "w", encoding="utf-8") as f:
                    f.write(text)
            except Exception:
                pass
        else:
            print(text)
        return
    load_config()
    try:
        recover_interrupted()
    except Exception as e:
        log_line("system", f"检查未完成任务时出错：{e}")
    _load_probe()
    ensure_keypair()
    try:
        dav_migrate()
    except Exception as e:
        log_line("system", f"[WebDAV] 迁移旧配置时出错：{e}")
    KNOWN_HOSTS.parent.mkdir(parents=True, exist_ok=True)
    KNOWN_HOSTS.touch()
    ensure_sync_account()
    apply_authorized_keys()
    # Windows：上次开着接收端的，启动就接着监听；起不来只记日志，不拦主服务
    if IS_WIN and serve_cfg()["enabled"]:
        sftpd_ctl("start")
    if not ssh_dir_mounted():
        log_line("system", f"⚠ {SSH_DIR} 没有挂到宿主机：公钥只存在容器里，重建就没了，"
                           "配对会显示成功但同步一直报「密钥被拒」。" + ssh_dir_mount_fix())
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=monitor_loop, daemon=True).start()
    threading.Thread(target=startup_kick, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(3), run_selfcheck()), daemon=True).start()
    threading.Thread(target=digest_loop, daemon=True).start()
    threading.Thread(target=mobile_clean_loop, daemon=True).start()
    threading.Thread(target=update_loop, daemon=True).start()
    threading.Thread(target=done_loop, daemon=True).start()
    if hub_mod is not None:
        try:
            hub_mod.start(lambda: cfg, federation_payload, log_line, apply_hub_action)
        except Exception as e:
            log_line("system", f"总舵客户端没起来：{e}")
    print(f"同舟 SyncArk {APP_VERSION} 启动：http://{local_ip()}:{WEB_PORT}", flush=True)
    Srv(("0.0.0.0", WEB_PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()