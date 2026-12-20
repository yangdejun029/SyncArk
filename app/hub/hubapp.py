#!/usr/bin/env python3
"""总舵：一个独立的集中管理台。

和船（app.py）是同一个镜像里的两个入口，但总舵不跑同步：
不加载任务调度、不启动 sshd、不挂 /data。它只做设备目录、状态汇聚、
远程下发与审计。
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
import socketserver
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import db

HUB_VERSION = "1.6.11"   # 与 app.py 的 APP_VERSION 同步维护：同一个镜像换 role，版本别各走各的
WEB_DIR = Path(__file__).resolve().parent / "web"
CONFIG_FILE = db.CONFIG_DIR / "hub.json"
PORT = int(os.environ.get("HUB_PORT") or os.environ.get("WEB_PORT") or "18443")
PUBLIC = str(os.environ.get("HUB_PUBLIC") or "").lower() in ("1", "true", "yes")
DOMAIN = (os.environ.get("HUB_DOMAIN") or "").strip()
SESSION_COOKIE = "hub_session"
SESSION_HOURS = 12
STREAM_HOLD = 20          # 长轮询最长挂 20 秒，留 5 秒给代理超时
OFFLINE_AFTER = 90

COND = threading.Condition()
_cfg = {}
_login_fail = {}
_fail_lock = threading.Lock()


# ---------------------------------------------------------------- 配置
def load_cfg():
    global _cfg
    try:
        _cfg = json.loads(CONFIG_FILE.read_text("utf-8"))
    except Exception:
        _cfg = {}
    if not _cfg.get("secret"):
        _cfg["secret"] = db.new_token(32)
    pw = os.environ.get("HUB_ADMIN_PASSWORD") or ""
    if pw:
        if not verify_pw(pw, _cfg.get("password_hash") or ""):
            _cfg["password_hash"] = hash_pw(pw)
    if not _cfg.get("password_hash"):
        pw = secrets.token_urlsafe(9)
        _cfg["password_hash"] = hash_pw(pw)
        _cfg["_generated_password"] = pw
    _cfg.setdefault("created", time.time())
    save_cfg()
    return _cfg


def save_cfg():
    db.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    data = {k: v for k, v in _cfg.items() if not k.startswith("_")}
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    try:
        os.chmod(str(tmp), 0o600)
    except Exception:
        pass
    tmp.replace(CONFIG_FILE)


def hash_pw(pw, salt=None, rounds=200000):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("ascii"), rounds)
    return f"pbkdf2${rounds}${salt}${h.hex()}"


def verify_pw(pw, stored):
    try:
        algo, rounds, salt, hexh = (stored or "").split("$", 3)
        if algo != "pbkdf2":
            return False
        h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt.encode("ascii"), int(rounds))
        return hmac.compare_digest(h.hex(), hexh)
    except Exception:
        return False


def locked(ip):
    with _fail_lock:
        n, ts = _login_fail.get(ip, (0, 0))
        if n >= 5 and time.time() - ts < 600:
            return int(600 - (time.time() - ts))
    return 0


def note_fail(ip):
    with _fail_lock:
        n, ts = _login_fail.get(ip, (0, 0))
        if time.time() - ts > 600:
            n = 0
        _login_fail[ip] = (n + 1, time.time())


def clear_fail(ip):
    with _fail_lock:
        _login_fail.pop(ip, None)


# ---------------------------------------------------------------- 会话
def make_session(ip):
    tok = db.new_token(32)
    con = db.connect()
    try:
        con.execute("INSERT INTO sessions(token,expires,ip) VALUES(?,?,?)",
                    (tok, time.time() + SESSION_HOURS * 3600, ip))
        con.commit()
    finally:
        con.close()
    return tok


def session_ok(tok):
    if not tok:
        return False
    con = db.connect()
    try:
        row = con.execute("SELECT expires FROM sessions WHERE token=?", (tok,)).fetchone()
        return bool(row and row["expires"] > time.time())
    finally:
        con.close()


def drop_session(tok):
    con = db.connect()
    try:
        con.execute("DELETE FROM sessions WHERE token=?", (tok,))
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------- 令牌
def issue_token(node_id):
    tok = db.new_token(32)
    con = db.connect()
    try:
        con.execute("""INSERT INTO ships_token(node_id,token_hash,joined_at) VALUES(?,?,?)
                       ON CONFLICT(node_id) DO UPDATE SET token_hash=excluded.token_hash,
                       joined_at=excluded.joined_at""",
                    (node_id, db.sha256(tok), db.now()))
        con.commit()
    finally:
        con.close()
    return tok


def check_ship_auth(handler, body: bytes):
    """校验船的请求：令牌 + 时间戳 + HMAC，防重放。返回 (node_row, err)。"""
    tok = handler.headers.get("X-Hub-Token") or ""
    ts = handler.headers.get("X-Hub-Ts") or ""
    sign = handler.headers.get("X-Hub-Sign") or ""
    if not tok or not ts:
        return None, "缺少令牌"
    try:
        if abs(time.time() - int(float(ts))) > 300:
            return None, "时间戳超窗（检查两端时钟）"
    except Exception:
        return None, "时间戳格式不对"
    msg = (ts + ".").encode() + (body or b"")
    want = hmac.new(tok.encode(), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, sign):
        return None, "签名不对"
    dev = db.device_by_token(tok)
    if not dev:
        return None, "令牌无效或已被撤销"
    return dev, ""


def new_join_code(minutes=10):
    code = "%06d" % secrets.randbelow(1000000)
    con = db.connect()
    try:
        con.execute("DELETE FROM join_codes WHERE expires < ?", (time.time(),))
        con.execute("INSERT INTO join_codes(code,expires,used) VALUES(?,?,0)",
                    (code, time.time() + minutes * 60))
        con.commit()
    finally:
        con.close()
    return code


# ---------------------------------------------------------------- 设备视图
def device_view(row, now=None):
    now = now or time.time()
    st = {}
    try:
        st = json.loads(row["state_json"] or "{}")
    except Exception:
        st = {}
    tasks = st.get("tasks") or {}
    last = st.get("last") or []
    fails = [x for x in last if x.get("last_result") == "error"]
    return {
        "node_id": row["node_id"],
        "name": row["name"],
        "platform": row["platform"],
        "version": row["version"],
        "ip": row["ip"],
        "group": row["grp"],
        "mode": row["mode"],
        "local_override": bool(row["local_override"]),
        "last_seen": row["last_seen"],
        "online": (now - (row["last_seen"] or 0)) < OFFLINE_AFTER,
        "uptime": row["uptime"],
        "tasks": {"total": tasks.get("total", 0), "running": tasks.get("running", 0),
                  "failed": tasks.get("failed", 0), "ok": tasks.get("ok", 0)},
        "running": [x.get("name") for x in last if x.get("running")],
        "fails": [{"name": x.get("name"), "err": (x.get("last_error") or "")[:60]}
                  for x in fails[:3]],
    }


def ships(now=None):
    con = db.connect()
    try:
        rows = con.execute("SELECT * FROM devices ORDER BY last_seen DESC").fetchall()
        return [device_view(r, now) for r in rows]
    finally:
        con.close()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "syncark-hub/" + HUB_VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- 基础
    def body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        raw = self.rfile.read(n) if n else b""
        try:
            d = json.loads(raw or b"{}")
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def raw_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        return self.rfile.read(n) if n else b""

    def send_json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def send_html(self, path: Path):
        if not path.exists():
            return self.send_json({"ok": False, "error": "page not found"}, 404)
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def ip(self):
        """拿真实客户端 IP。反代（Caddy/nginx）转进来的请求要认 X-Forwarded-For，
        否则审计和登录限流会全部记成 127.0.0.1。只在直连方是内网时采信，防伪造。"""
        peer = self.client_address[0]
        priv = (peer.startswith("127.") or peer.startswith("10.") or peer.startswith("192.168.")
                or peer.startswith("172.16.") or peer.startswith("172.17.") or peer.startswith("172.18.")
                or peer.startswith("172.19.") or peer.startswith("172.2") or peer.startswith("172.30.")
                or peer.startswith("172.31.") or peer == "::1")
        if priv:
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
        return peer

    def cookie(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == SESSION_COOKIE:
                return v
        return ""

    def authed(self):
        return session_ok(self.cookie())

    def need_login(self):
        self.send_json({"ok": False, "error": "请先登录", "login": True}, 401)
        return True

    def same_origin(self):
        """Cookie 是 SameSite=Lax，再补一道 Origin 校验挡跨站写操作。"""
        org = self.headers.get("Origin") or ""
        if not org:
            return True
        host = (self.headers.get("Host") or "").split(":")[0]
        return org.split("//")[-1].split(":")[0] == host

    # -- GET
    def do_GET(self):
        p, _, qs = self.path.partition("?")
        if p in ("/", "/index.html"):
            if not self.authed():
                return self.send_html(WEB_DIR / "login.html")
            return self.send_html(WEB_DIR / "ships.html")
        if p == "/ship":
            if not self.authed():
                return self.send_html(WEB_DIR / "login.html")
            return self.send_html(WEB_DIR / "ship.html")
        if p == "/api/info":
            # 容器 HEALTHCHECK 用的是这个路径，总舵也给一份最小的
            return self.send_json({"ok": True, "role": "hub", "version": HUB_VERSION})
        if p == "/api/health":
            return self.send_json({"ok": True, "app": "syncark-hub", "version": HUB_VERSION,
                                   "public": PUBLIC, "domain": DOMAIN})
        if p == "/api/ships":
            if not self.authed():
                return self.need_login()
            return self.send_json({"ok": True, "ships": ships(), "now": time.time(),
                                   "version": HUB_VERSION})
        if p == "/api/ship":
            if not self.authed():
                return self.need_login()
            d = {k: v[0] for k, v in __import__("urllib.parse").parse.parse_qs(qs).items() if v}
            nid = d.get("id") or ""
            con = db.connect()
            try:
                row = con.execute("SELECT * FROM devices WHERE node_id=?", (nid,)).fetchone()
            finally:
                con.close()
            if not row:
                return self.send_json({"ok": False, "error": "没有这台设备"}, 404)
            view = device_view(row)
            try:
                view["state"] = json.loads(row["state_json"] or "{}")
            except Exception:
                view["state"] = {}
            return self.send_json({"ok": True, "ship": view})
        if p == "/api/node/options":
            if not self.authed():
                return self.need_login()
            d = {k: v[0] for k, v in __import__("urllib.parse").parse.parse_qs(qs).items() if v}
            nid = d.get("node_id") or ""
            con = db.connect()
            try:
                row = con.execute("SELECT state_json FROM devices WHERE node_id=?", (nid,)).fetchone()
            finally:
                con.close()
            if not row:
                return self.send_json({"ok": False, "error": "没有这台设备"}, 404)
            try:
                st = json.loads(row["state_json"] or "{}")
            except Exception:
                st = {}
            return self.send_json({"ok": True, "options": {
                "peers": st.get("peers") or [],
                "davs": st.get("davs") or [],
                "cloud_remotes": st.get("cloud_remotes") or [],
                "modules": st.get("modules") or {},
            }})
        if p == "/api/join-code":
            if not self.authed():
                return self.need_login()
            code = new_join_code()
            db.audit("admin", self.ip(), "join_code")
            return self.send_json({"ok": True, "code": code, "expires_in": 600})
        if p == "/api/actions":
            if not self.authed():
                return self.need_login()
            con = db.connect()
            try:
                rows = con.execute("""SELECT a.id,a.node_id,a.kind,a.state,a.result,a.created,
                                             d.name AS ship_name
                                      FROM actions a LEFT JOIN devices d ON d.node_id=a.node_id
                                      ORDER BY a.id DESC LIMIT 60""").fetchall()
            finally:
                con.close()
            return self.send_json({"ok": True, "items": [dict(r) for r in rows]})
        if p == "/api/audit":
            if not self.authed():
                return self.need_login()
            con = db.connect()
            try:
                rows = con.execute("SELECT * FROM audit ORDER BY ts DESC LIMIT 100").fetchall()
            finally:
                con.close()
            return self.send_json({"ok": True, "items": [dict(r) for r in rows]})
        if p == "/api/hub/stream":
            return self.h_stream(qs)
        return self.send_json({"ok": False, "error": "not found"}, 404)

    # -- POST
    def do_POST(self):
        p = self.path.split("?")[0]
        raw = self.raw_body()
        if p == "/api/login":
            if not self.same_origin():
                return self.send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
            wait = locked(self.ip())
            if wait:
                return self.send_json({"ok": False, "error": f"失败次数太多，请 {wait // 60 + 1} 分钟后再试"}, 429)
            try:
                d = json.loads(raw or b"{}")
            except Exception:
                d = {}
            pw = str(d.get("password") or "")
            if not verify_pw(pw, _cfg.get("password_hash") or ""):
                note_fail(self.ip())
                db.audit("", self.ip(), "login_fail")
                return self.send_json({"ok": False, "error": "密码不对"}, 401)
            clear_fail(self.ip())
            tok = make_session(self.ip())
            db.audit("admin", self.ip(), "login")
            # 只在这一次请求确实是 https 时才加 Secure：家里用 http://局域网IP:18443
            # 登录也要能用，公网走 Caddy 时 X-Forwarded-Proto 一定是 https。
            _https = (self.headers.get("X-Forwarded-Proto") == "https"
                      or str(os.environ.get("HUB_TLS") or "") == "1")
            secure = "; Secure" if _https else ""
            self.send_response(200)
            body = json.dumps({"ok": True}).encode()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie",
                             f"{SESSION_COOKIE}={tok}; Path=/; HttpOnly; SameSite=Lax; "
                             f"Max-Age={SESSION_HOURS * 3600}{secure}")
            self.end_headers()
            self.wfile.write(body)
            return
        if p == "/api/logout":
            drop_session(self.cookie())
            return self.send_json({"ok": True})
        # 船端接口：不靠 cookie，靠令牌 + 签名
        if p == "/api/hub/join":
            return self.h_join(raw)
        if p == "/api/hub/report":
            return self.h_report(raw)
        if p == "/api/hub/result":
            return self.h_result(raw)
        # 管理接口
        if not self.authed():
            return self.need_login()
        if not self.same_origin():
            return self.send_json({"ok": False, "error": "跨站请求被拒绝"}, 403)
        if p == "/api/device/group":
            try:
                d = json.loads(raw or b"{}")
            except Exception:
                d = {}
            con = db.connect()
            try:
                con.execute("UPDATE devices SET grp=? WHERE node_id=?",
                            (str(d.get("group") or ""), str(d.get("node_id") or "")))
                con.commit()
            finally:
                con.close()
            db.audit("admin", self.ip(), "device_group", str(d.get("node_id") or ""),
                     str(d.get("group") or ""))
            return self.send_json({"ok": True})
        if p in ("/api/task/push", "/api/task/delete"):
            try:
                d = json.loads(raw or b"{}")
            except Exception:
                d = {}
            nid = str(d.get("node_id") or "")
            if not nid:
                return self.send_json({"ok": False, "error": "没选中设备"})
            con = db.connect()
            try:
                if not con.execute("SELECT 1 FROM devices WHERE node_id=?", (nid,)).fetchone():
                    return self.send_json({"ok": False, "error": "这台设备已经不在船队里了"})
                if p == "/api/task/delete":
                    tid = str(d.get("task_id") or "")
                    if not tid:
                        return self.send_json({"ok": False, "error": "没指定任务"})
                    con.execute("UPDATE task_defs SET deleted=1, rev=rev+1, updated=? WHERE node_id=? AND task_id=?",
                                (db.now(), nid, tid))
                    con.execute("INSERT INTO actions(node_id,kind,payload,state,created) VALUES(?,?,?,?,?)",
                                (nid, "task_delete", json.dumps({"task_id": tid}), "pending", db.now()))
                    con.commit()
                else:
                    task = d.get("task") or {}
                    name = str(task.get("name") or "").strip()
                    if not name:
                        return self.send_json({"ok": False, "error": "任务名不能空"})
                    src_kind = str(task.get("src_kind") or "local")
                    if src_kind not in ("local", "ssh", "cloud", "webdav", "removable"):
                        return self.send_json({"ok": False, "error": "不认识的来源类型"})
                    if src_kind != "removable" and not str(task.get("src") or "").strip():
                        return self.send_json({"ok": False, "error": "本机目录要填"})
                    if src_kind == "ssh" and not str(task.get("peer_id") or "").strip():
                        return self.send_json({"ok": False, "error": "选了「另一台设备」就要指定哪一台"})
                    tid = str(task.get("id") or ("h" + secrets.token_hex(5)))
                    task["id"] = tid
                    old = con.execute("SELECT rev FROM task_defs WHERE node_id=? AND task_id=?",
                                      (nid, tid)).fetchone()
                    rev = (int(old["rev"]) + 1) if old else 1
                    con.execute("""INSERT INTO task_defs(node_id,task_id,rev,body_json,deleted,updated)
                                   VALUES(?,?,?,?,0,?)
                                   ON CONFLICT(node_id,task_id) DO UPDATE SET
                                     rev=excluded.rev, body_json=excluded.body_json,
                                     deleted=0, updated=excluded.updated""",
                                (nid, tid, rev, json.dumps(task, ensure_ascii=False), db.now()))
                    con.execute("INSERT INTO task_revs(node_id,task_id,rev,body_json,ts) VALUES(?,?,?,?,?)",
                                (nid, tid, rev, json.dumps(task, ensure_ascii=False), db.now()))
                    con.execute("INSERT INTO actions(node_id,kind,payload,state,created) VALUES(?,?,?,?,?)",
                                (nid, "task_save", json.dumps({"task": task}), "pending", db.now()))
                    con.commit()
            finally:
                con.close()
            db.audit("admin", self.ip(), "task_push" if p == "/api/task/push" else "task_delete", nid,
                     str(d.get("task_id") or (d.get("task") or {}).get("id") or ""))
            return self.send_json({"ok": True, "queued": True})

        if p == "/api/device/action":
            try:
                d = json.loads(raw or b"{}")
            except Exception:
                d = {}
            nid = str(d.get("node_id") or "")
            kind = str(d.get("kind") or "")
            tid = str(d.get("task_id") or "")
            if kind not in ("run", "pause", "resume", "cancel"):
                return self.send_json({"ok": False, "error": "不认识的动作"})
            if not nid:
                return self.send_json({"ok": False, "error": "没选中设备"})
            con = db.connect()
            try:
                if not con.execute("SELECT 1 FROM devices WHERE node_id=?", (nid,)).fetchone():
                    return self.send_json({"ok": False, "error": "这台设备已经不在船队里了"})
                con.execute("INSERT INTO actions(node_id,kind,payload,state,created) VALUES(?,?,?,?,?)",
                            (nid, kind, json.dumps({"task_id": tid}), "pending", db.now()))
                con.commit()
            finally:
                con.close()
            db.audit("admin", self.ip(), "action_" + kind, nid, tid)
            return self.send_json({"ok": True})
        if p == "/api/device/remove":
            try:
                d = json.loads(raw or b"{}")
            except Exception:
                d = {}
            nid = str(d.get("node_id") or "")
            con = db.connect()
            try:
                con.execute("DELETE FROM devices WHERE node_id=?", (nid,))
                con.execute("DELETE FROM ships_token WHERE node_id=?", (nid,))
                con.commit()
            finally:
                con.close()
            db.audit("admin", self.ip(), "device_remove", nid)
            return self.send_json({"ok": True})
        return self.send_json({"ok": False, "error": "not found"}, 404)

    # -- 船端
    def h_join(self, raw):
        try:
            d = json.loads(raw or b"{}")
        except Exception:
            return self.send_json({"ok": False, "error": "格式不对"}, 400)
        code = str(d.get("code") or "").strip()
        node_id = str(d.get("node_id") or "").strip()
        if not code or not node_id:
            return self.send_json({"ok": False, "error": "缺少入网码或设备号"}, 400)
        con = db.connect()
        try:
            row = con.execute("SELECT * FROM join_codes WHERE code=?", (code,)).fetchone()
        finally:
            con.close()
        if not row or row["used"] or row["expires"] < time.time():
            return self.send_json({"ok": False, "error": "入网码不对或已过期，回总舵重新生成"}, 403)
        payload = {"node_id": node_id, "node_name": d.get("name") or node_id,
                   "platform": d.get("platform") or "", "version": d.get("version") or "",
                   "ip": self.ip(), "uptime": 0, "mode": d.get("mode") or "L0",
                   "local_override": False, "tasks": {}, "last": []}
        db.upsert_device(payload, self.ip())
        tok = issue_token(node_id)
        con = db.connect()
        try:
            con.execute("UPDATE join_codes SET used=1 WHERE code=?", (code,))
            con.commit()
        finally:
            con.close()
        db.audit("ship", self.ip(), "join", node_id, payload["node_name"])
        return self.send_json({"ok": True, "token": tok, "node_id": node_id,
                               "hub_version": HUB_VERSION,
                               "hub_name": _cfg.get("name") or "总舵"})

    def h_report(self, raw):
        dev, err = check_ship_auth(self, raw)
        if err:
            return self.send_json({"ok": False, "error": err}, 401)
        try:
            d = json.loads(raw or b"{}")
        except Exception:
            return self.send_json({"ok": False, "error": "格式不对"}, 400)
        d["node_id"] = dev["node_id"]
        db.upsert_device(d, self.ip())
        with COND:
            COND.notify_all()
        return self.send_json({"ok": True, "ts": time.time()})

    def h_stream(self, qs):
        dev, err = check_ship_auth(self, b"")
        if err:
            return self.send_json({"ok": False, "error": err}, 401)
        nid = dev["node_id"]
        deadline = time.time() + STREAM_HOLD
        while True:
            con = db.connect()
            try:
                acts = con.execute("""SELECT id,kind,payload FROM actions
                                      WHERE node_id=? AND state='pending' ORDER BY id""",
                                   (nid,)).fetchall()
                rev = con.execute("SELECT COALESCE(MAX(rev),0) AS r FROM task_defs WHERE node_id=?",
                                  (nid,)).fetchone()["r"]
            finally:
                con.close()
            if acts:
                with COND:
                    COND.notify_all()
                return self.send_json({"ok": True, "actions": [dict(a) for a in acts],
                                       "rev": rev, "ts": time.time()})
            if time.time() >= deadline:
                return self.send_json({"ok": True, "actions": [], "rev": rev, "ts": time.time()})
            with COND:
                COND.wait(timeout=min(3, max(0.2, deadline - time.time())))

    def h_result(self, raw):
        dev, err = check_ship_auth(self, raw)
        if err:
            return self.send_json({"ok": False, "error": err}, 401)
        try:
            d = json.loads(raw or b"{}")
        except Exception:
            return self.send_json({"ok": False, "error": "格式不对"}, 400)
        aid = d.get("action_id")
        if aid:
            con = db.connect()
            try:
                con.execute("UPDATE actions SET state=?, result=? WHERE id=? AND node_id=?",
                            ("done" if d.get("ok") else "failed",
                             str(d.get("result") or "")[:500], aid, dev["node_id"]))
                con.commit()
            finally:
                con.close()
        return self.send_json({"ok": True})



class Srv(ThreadingHTTPServer):
    """同 app.py：不反查主机名，避免打包缺 encodings.idna 时起不来。"""
    daemon_threads = True

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = "syncark-hub"
        self.server_port = self.server_address[1]


def main():
    db.init()
    cfg = load_cfg()
    gen = cfg.pop("_generated_password", None)
    print(f"同舟总舵 {HUB_VERSION} 启动：http://0.0.0.0:{PORT}", flush=True)
    if gen:
        print(f"[首次启动] 管理员密码：{gen}（请登录后立刻改掉）", flush=True)
    if PUBLIC and not DOMAIN:
        print("[警告] 开了公网模式但没配 HUB_DOMAIN，证书签不下来", flush=True)
    Srv(("0.0.0.0", PORT), Handler).serve_forever()

if __name__ == "__main__":
    main()
