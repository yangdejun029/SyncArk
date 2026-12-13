"""总舵的数据库：只用标准库 sqlite3，一个文件，好备份。

设计原则：总舵不存任何私钥；密码类字段只写不读（这里只存 hash 或密文）。
"""
import hashlib
import os
import secrets
import sqlite3
import time
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
DB_FILE = Path(os.environ.get("HUB_DB", str(CONFIG_DIR / "hub.db")))

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
  node_id      TEXT PRIMARY KEY,
  name         TEXT,
  platform     TEXT,
  version      TEXT,
  ip           TEXT,
  grp          TEXT,
  mode         TEXT DEFAULT 'L0',
  local_override INTEGER DEFAULT 0,
  last_seen    REAL DEFAULT 0,
  uptime       INTEGER DEFAULT 0,
  state_json   TEXT DEFAULT '{}',
  created      REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS task_defs (
  node_id   TEXT,
  task_id   TEXT,
  rev       INTEGER DEFAULT 1,
  body_json TEXT,
  deleted   INTEGER DEFAULT 0,
  updated   REAL DEFAULT 0,
  PRIMARY KEY (node_id, task_id)
);
CREATE TABLE IF NOT EXISTS task_revs (
  node_id   TEXT,
  task_id   TEXT,
  rev       INTEGER,
  body_json TEXT,
  ts        REAL,
  PRIMARY KEY (node_id, task_id, rev)
);
CREATE TABLE IF NOT EXISTS actions (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  node_id   TEXT,
  kind      TEXT,
  payload   TEXT,
  state     TEXT DEFAULT 'pending',
  created   REAL,
  result    TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  actor   TEXT,
  ip      TEXT,
  action  TEXT,
  node_id TEXT,
  detail  TEXT,
  ts      REAL
);
CREATE TABLE IF NOT EXISTS sessions (
  token   TEXT PRIMARY KEY,
  expires REAL,
  ip      TEXT
);
CREATE TABLE IF NOT EXISTS join_codes (
  code    TEXT PRIMARY KEY,
  expires REAL,
  used    INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ships_token (
  node_id    TEXT PRIMARY KEY,
  token_hash TEXT,
  joined_at  REAL,
  last_ip    TEXT
);
CREATE INDEX IF NOT EXISTS idx_actions_node ON actions(node_id, state);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
"""


def connect():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(DB_FILE), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init():
    con = connect()
    try:
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()


def now():
    return time.time()


def sha256(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def new_token(n=32):
    return secrets.token_urlsafe(n)


def audit(actor, ip, action, node_id="", detail=""):
    con = connect()
    try:
        con.execute("INSERT INTO audit(actor,ip,action,node_id,detail,ts) VALUES(?,?,?,?,?,?)",
                    (actor or "", ip or "", action, node_id or "", detail or "", now()))
        con.commit()
    finally:
        con.close()


def device_by_token(token):
    """按船令牌找设备。库里只存 sha256，与明文比对一次即可。"""
    if not token:
        return None
    h = sha256(token)
    con = connect()
    try:
        row = con.execute("SELECT * FROM ships_token WHERE token_hash=?", (h,)).fetchone()
        if not row:
            return None
        dev = con.execute("SELECT * FROM devices WHERE node_id=?", (row["node_id"],)).fetchone()
        return dev
    finally:
        con.close()


def upsert_device(payload, ip=""):
    con = connect()
    try:
        node_id = payload.get("node_id") or ""
        if not node_id:
            return None
        old = con.execute("SELECT * FROM devices WHERE node_id=?", (node_id,)).fetchone()
        con.execute("""INSERT INTO devices(node_id,name,platform,version,ip,grp,mode,local_override,
                       last_seen,uptime,state_json,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(node_id) DO UPDATE SET
                         name=excluded.name, platform=excluded.platform, version=excluded.version,
                         ip=excluded.ip, mode=excluded.mode, local_override=excluded.local_override,
                         last_seen=excluded.last_seen, uptime=excluded.uptime,
                         state_json=excluded.state_json""",
                    (node_id, payload.get("node_name") or node_id, payload.get("platform") or "",
                     payload.get("version") or "", ip or payload.get("ip") or "",
                     (old["grp"] if old else "") or "",
                     (old["mode"] if old else "") or payload.get("mode") or "L0",
                     1 if payload.get("local_override") else 0, now(),
                     int(payload.get("uptime") or 0), __import__("json").dumps(payload, ensure_ascii=False),
                     now()))
        con.commit()
        return con.execute("SELECT * FROM devices WHERE node_id=?", (node_id,)).fetchone()
    finally:
        con.close()