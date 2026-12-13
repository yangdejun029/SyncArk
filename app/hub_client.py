#!/usr/bin/env python3
"""船端的总舵客户端：只出站，不监听。

- 心跳：每 30 秒 POST /api/hub/report，带完整状态
- 长轮询：GET /api/hub/stream 挂 20 秒，有动作立刻醒
- 结果：POST /api/hub/result
- 没配总舵时，这个线程只做一次 5 秒睡眠，几乎零开销

所有网络失败都只写日志、退避重试，绝不阻塞本机任务调度。
"""
import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

REPORT_EVERY = 30
STREAM_HOLD = 25
BACKOFF_MAX = 120

_state = {"last_report": 0, "last_ok": 0, "error": "", "hub_version": "", "applied_rev": 0}
_lock = threading.Lock()


def status():
    with _lock:
        return dict(_state)


def _norm(url):
    return (url or "").strip().rstrip("/")


def _request(url, data=None, headers=None, timeout=30):
    body = None
    hd = {"User-Agent": "SyncArk-node/1"}
    if data is not None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        hd["Content-Type"] = "application/json; charset=utf-8"
    hd.update(headers or {})
    req = urllib.request.Request(url, data=body, headers=hd,
                                 method="POST" if body is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8") or "{}"
    return json.loads(raw)


def _sign(token, body=b""):
    ts = str(int(time.time()))
    msg = (ts + ".").encode() + body
    sig = hmac.new(token.encode(), msg, hashlib.sha256).hexdigest()
    return {"X-Hub-Token": token, "X-Hub-Ts": ts, "X-Hub-Sign": sig}


def join(hub_url, code, node_id, name, platform, version):
    """用入网码换令牌。返回 (token, hub_name, error)。"""
    try:
        d = _request(_norm(hub_url) + "/api/hub/join",
                     {"code": code, "node_id": node_id, "name": name,
                      "platform": platform, "version": version}, timeout=15)
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            d = {"ok": False, "error": f"总舵返回 {e.code}"}
    except Exception as e:
        return "", "", f"连不上总舵：{e}"
    if not d.get("ok"):
        return "", "", d.get("error") or "加入失败"
    return d.get("token") or "", d.get("hub_name") or "总舵", ""


def _report_once(base, token, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hd = {"Content-Type": "application/json; charset=utf-8"}
    hd.update(_sign(token, body))
    req = urllib.request.Request(base + "/api/hub/report", data=body, headers=hd, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _stream_once(base, token, applied_rev):
    q = urllib.parse.urlencode({"rev": applied_rev})
    req = urllib.request.Request(base + "/api/hub/stream?" + q,
                                 headers=_sign(token, b""), method="GET")
    with urllib.request.urlopen(req, timeout=STREAM_HOLD + 10) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _result(base, token, action_id, ok, text):
    body = json.dumps({"action_id": action_id, "ok": ok, "result": text},
                      ensure_ascii=False).encode("utf-8")
    hd = {"Content-Type": "application/json; charset=utf-8"}
    hd.update(_sign(token, body))
    req = urllib.request.Request(base + "/api/hub/result", data=body, headers=hd, method="POST")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def start(get_cfg, payload_fn, log, apply_action=None):
    """起后台线程。get_cfg 返回最新配置（含 hub 块），payload_fn 返回上报内容。"""
    def loop():
        backoff = 5
        while True:
            h = (get_cfg().get("hub") or {})
            base = _norm(h.get("url"))
            token = h.get("token") or ""
            if not base or not token:
                time.sleep(5)
                continue
            try:
                payload = payload_fn()
                payload["mode"] = h.get("mode") or "L0"
                payload["local_override"] = bool(h.get("local_override"))
                payload["group"] = h.get("group") or ""
                _report_once(base, token, payload)
                with _lock:
                    _state["last_report"] = time.time()
                    _state["last_ok"] = time.time()
                    _state["error"] = ""
                backoff = 5
                d = _stream_once(base, token, _state.get("applied_rev") or 0)
                for a in (d.get("actions") or []):
                    ok, text = True, ""
                    try:
                        if apply_action:
                            ok, text = apply_action(a)
                        else:
                            ok, text = False, "这台设备还不支持远程动作"
                    except Exception as e:
                        ok, text = False, str(e)[:200]
                    try:
                        _result(base, token, a.get("id"), ok, text)
                    except Exception:
                        pass
                if d.get("hub_version"):
                    with _lock:
                        _state["hub_version"] = d["hub_version"]
                # 长轮询正常挂 20s；但一有动作就立刻返回，别让循环空转打满总舵
                if d.get("actions"):
                    time.sleep(1)
            except urllib.error.HTTPError as e:
                msg = f"总舵返回 {e.code}"
                if e.code in (401, 403):
                    msg = "总舵不认这个令牌（可能已被撤销），请重新加入"
                with _lock:
                    _state["error"] = msg
                log("system", f"[总舵] {msg}")
                time.sleep(min(backoff, BACKOFF_MAX))
                backoff = min(backoff * 2, BACKOFF_MAX)
            except Exception as e:
                with _lock:
                    _state["error"] = str(e)[:160]
                log("system", f"[总舵] 连不上：{e}")
                time.sleep(min(backoff, BACKOFF_MAX))
                backoff = min(backoff * 2, BACKOFF_MAX)
        # 不可达

    t = threading.Thread(target=loop, daemon=True, name="hub-client")
    t.start()
    return t