#!/usr/bin/env python3
"""Geely GRIC remote-control bridge (localhost only, stdlib only).

State file: state.json (mode 600) next to this script.
HTTP API (127.0.0.1:8899):
  GET  /health
  GET  /status                 lock + basic info (no auth, localhost only)
  POST /lock, /unlock          lock / unlock (no auth, localhost only)
  --- token protected (X-Auth-Token / Bearer / ?token= / cookie) ---
  GET  /shortcut/status        lock state for shortcuts
  GET  /shortcut/full          full parsed vehicle status (JSON)
  GET  /car                    mobile status page (HTML, sets cookie from ?token=)
  POST /shortcut/lock|unlock   lock / unlock
  POST /shortcut/act           generic action, e.g. {"action":"rapid_heat"}
"""
import base64
import datetime
import hashlib
import hmac
import html
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_TZ_CN = datetime.timezone(datetime.timedelta(hours=8))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("GEELY_TSP_STATE", os.path.join(BASE_DIR, "state.json"))
TOKEN_PATH = os.environ.get("GEELY_TSP_TOKEN_FILE", os.path.join(BASE_DIR, "api_token.txt"))
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("GEELY_TSP_PORT", "8899"))

GRIC_HOST = "https://gric-hf-api.geely.com"
AUTH_HOST = "https://gric-api.geely.com"
REFRESH_PATH = "/ms-midground-user/api/v1.0/user/auth/refresh/token"
CONTROL_PATH = "/ms-remote-control/api/v1.0/remoteControl/control"
RESULT_PATH = "/ms-remote-control/api/v1.0/remoteControl/queryProcessResult"
STATUS_PATH = "/ms-vehicle-status/api/v2.0/vehicle/status/latest"

SERVICE_LOCK = "RDL_2"
SERVICE_UNLOCK = "RDU_2"
DOOR_PARAM = [{"key": "door", "value": "all"}]
REFRESH_MARGIN_SEC = 36 * 3600  # refresh when access token has < 36h left
COOKIE_NAME = "geely_auth"
# 首页（老白菜导航）登录态 cookie：值由 nginx 校验，这里同值放行，方便从首页点进车况页
HOME_COOKIE_NAME = "homepage_auth"
HOME_COOKIE_VALUE = os.environ.get("GEELY_HOME_COOKIE_VALUE", "")  # 可选：与个人导航页共用的 cookie 值；留空则关闭此免登录通道
# ---- daily check-in (签到) ----
APP_HOST = "https://app.geely.com"
TOC_HOST = "https://api-gw-toc.geely.com"
TSP_SESSION_PATH = os.environ.get("GEELY_TSP_SESSION", os.path.join(BASE_DIR, "tsp_session.json"))
SIGN_STATE_PATH = os.environ.get("GEELY_TSP_SIGN_STATE", os.path.join(BASE_DIR, "sign_state.json"))
SIGN_SALT = os.environ.get("GEELY_SIGN_SALT", "")  # x-data-sign 盐值，从官方 App 提取
SIGN_CID = os.environ.get("GEELY_SIGN_CID", "")  # 签到活动 cId，从官方 H5/App 提取
CA_KEY = os.environ.get("GEELY_CA_KEY", "")  # 阿里云 API 网关 x-ca-key
CA_SECRET = os.environ.get("GEELY_CA_SECRET", "")  # 阿里云 API 网关签名密钥
CA_APPCODE = os.environ.get("GEELY_CA_APPCODE", "GEELY_APPCODE_MAIN")

# action -> (serviceId, serviceParameters, command, Chinese label, success msg)
ZAF_COOL = [{"key": "zaf.model", "value": "1"}]
ZAF_HEAT = [{"key": "zaf.model", "value": "2"}]
ACTIONS = {
    "rapid_cool": ("ZAF", ZAF_COOL, "", "极速降温", "极速降温指令已执行"),
    "rapid_heat": ("ZAF", ZAF_HEAT, "", "极速升温", "极速升温指令已执行"),
}

_lock = threading.RLock()       # protects state file + token refresh
_cmd_lock = threading.Lock()    # serializes remote-control commands
_sign_lock = threading.Lock()   # serializes check-in


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load_state():
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_api_token():
    try:
        with open(TOKEN_PATH, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _cookie_token(handler):
    cookie = handler.headers.get("Cookie") or ""
    for part in cookie.split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE_NAME and v:
            return v
    return ""


def request_is_authorized(handler, allow_cookie=False, allow_query=False):
    """Check X-Auth-Token / Authorization: Bearer / cookie / ?token=."""
    expected = load_api_token()
    if not expected:
        return False
    got = handler.headers.get("X-Auth-Token") or ""
    if not got:
        auth = handler.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    if not got and allow_cookie:
        got = _cookie_token(handler)
        if not got:
            cookie = handler.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                k, _, v = part.strip().partition("=")
                if HOME_COOKIE_VALUE and k == HOME_COOKIE_NAME and v == HOME_COOKIE_VALUE:
                    got = expected
                    break
    if not got and allow_query:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        got = (q.get("token") or [""])[0]
    return bool(got) and hmac.compare_digest(got.encode("utf-8"), expected.encode("utf-8"))


def save_state(s):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_PATH)


def jwt_exp(token):
    try:
        seg = token.split(".")[1]
        seg += "=" * (-len(seg) % 4)
        return int(json.loads(base64.urlsafe_b64decode(seg)).get("exp", 0))
    except Exception:
        return 0


def sign_headers(state, method, path, body="", query="", auth=True):
    h = dict(state.get("headers") or {})
    h["x-api-signature-nonce"] = str(uuid.uuid4())
    h["x-api-signature-version"] = "2.1"
    h["x-timestamp"] = str(int(time.time() * 1000))
    if auth and state.get("authorization"):
        h["authorization"] = state["authorization"]
    h = {k: v for k, v in h.items() if v not in (None, "")}
    lines = []
    for name in ("accept-language", "authorization"):
        if h.get(name):
            lines.append("%s:%s" % (name, h[name]))
    for k in sorted(k for k in h if k.startswith("x-") and k != "x-signature" and h[k]):
        lines.append("%s:%s" % (k, h[k]))
    if body:
        lines.append(base64.b64encode(hashlib.md5(body.encode("utf-8")).digest()).decode())
    if query:
        lines.append(query)
    lines.append(method.upper())
    lines.append(path)
    msg = "\n".join(lines)
    secret = state["appSignSecret"]
    h["x-signature"] = base64.b64encode(
        hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    ).decode()
    h["accept"] = "application/json"
    if body:
        h["content-type"] = "application/json; charset=UTF-8"
    return h


def http_json(method, host, path, hdrs, body=""):
    url = host + path
    data = body.encode("utf-8") if body else None
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read().decode("utf-8", "ignore")
            return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "ignore")
    except Exception as e:  # network error
        return 0, json.dumps({"code": "LOCAL_ERR", "msg": str(e)})


def refresh_if_needed(state):
    """Refresh access token if close to expiry. Caller holds _lock."""
    exp = jwt_exp(state.get("authorization", ""))
    if exp and exp - time.time() > REFRESH_MARGIN_SEC:
        return state
    log("access token expiring soon (exp=%s), refreshing" % exp)
    body = json.dumps({"refreshToken": state["refreshToken"]}, separators=(",", ":"))
    h = sign_headers(state, "POST", REFRESH_PATH, body=body, auth=True)
    st, txt = http_json("POST", AUTH_HOST, REFRESH_PATH, h, body)
    try:
        d = json.loads(txt)
    except Exception:
        d = {}
    if st != 200 or d.get("code") != "0":
        log("refresh FAILED http=%s resp=%s" % (st, txt[:300]))
        raise RuntimeError("token refresh failed: http=%s code=%s" % (st, d.get("code")))
    data = d.get("data") or {}
    state["authorization"] = data["accessToken"]
    state["refreshToken"] = data["refreshToken"]
    state["accessExpiresTimestamp"] = data.get("accessExpiresTimestamp")
    state["refreshExpiresTimestamp"] = data.get("refreshExpiresTimestamp")
    state["refreshedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_state(state)
    log("token refreshed OK, new exp=%s" % (data.get("accessExpiresTimestamp")))
    return state


def gric_call(method, path, body_obj=None, query=""):
    with _lock:
        state = load_state()
        state = refresh_if_needed(state)
        body = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")) if body_obj is not None else ""
        h = sign_headers(state, method, path, body=body, query=query, auth=True)
        st, txt = http_json(method, GRIC_HOST, path + (("?" + query) if query else ""), h, body)
    try:
        d = json.loads(txt)
    except Exception:
        d = {"code": "BAD_JSON", "msg": txt[:300]}
    return st, d


def get_status():
    st, d = gric_call("GET", STATUS_PATH, query="target=new")
    data = d.get("data") or {}
    safe = data.get("drivingSafetyStatus") or {}
    central = safe.get("centralLockingStatus")
    ok = st == 200 and d.get("code") == "0" and central is not None
    return {
        "ok": ok,
        "locked": str(central) == "1",
        "centralLockingStatus": central,
        "doors": {
            "driver": safe.get("doorLockStatusDriver"),
            "passenger": safe.get("doorLockStatusPassenger"),
            "driver_rear": safe.get("doorLockStatusDriverRear"),
            "passenger_rear": safe.get("doorLockStatusPassengerRear"),
            "trunk": safe.get("trunkLockStatus"),
        },
        "open": {
            "driver": safe.get("doorOpenStatusDriver"),
        },
        "updateTime": data.get("updateTime"),
        "http": st,
        "code": d.get("code"),
        "msg": d.get("msg"),
    }


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _bool(v):
    return str(v).strip().lower() in ("true", "1")


def get_full_status():
    """Fetch and normalize the full vehicle status snapshot."""
    st, d = gric_call("GET", STATUS_PATH, query="target=new")
    data = d.get("data") or {}
    if st != 200 or d.get("code") != "0" or not data:
        return {"ok": False, "http": st, "code": d.get("code"), "msg": d.get("msg")}
    safe = data.get("drivingSafetyStatus") or {}
    clim = data.get("climateStatus") or {}
    run = data.get("runningStatus") or {}
    maint = data.get("additionalMaintenanceStatus") or {}
    basic = data.get("basic") or {}
    pos = basic.get("position") or {}
    poll = data.get("pollutionStatus") or {}
    upd = int(_num(data.get("updateTime"), 0) or 0)

    def door(open_key, lock_key=None):
        o = safe.get(open_key)
        item = {"open": str(o) == "1", "rawOpen": o}
        if lock_key:
            item["locked"] = str(safe.get(lock_key)) == "1"
            item["rawLock"] = safe.get(lock_key)
        return item

    def tyre(p, t, w):
        return {
            "pressureKpa": _num(maint.get(p)),
            "tempC": _num(maint.get(t)),
            "warn": str(maint.get(w)) == "1",
        }

    central = safe.get("centralLockingStatus")
    return {
        "ok": True,
        "locked": str(central) == "1",
        "centralLockingStatus": central,
        "updateTime": upd,
        "updateTimeText": datetime.datetime.fromtimestamp(
            upd / 1000, _TZ_CN).strftime("%Y-%m-%d %H:%M:%S") if upd else None,
        "ageSec": int(time.time() - upd / 1000) if upd else None,
        "doors": {
            "driver": door("doorOpenStatusDriver", "doorLockStatusDriver"),
            "passenger": door("doorOpenStatusPassenger", "doorLockStatusPassenger"),
            "driver_rear": door("doorOpenStatusDriverRear", "doorLockStatusDriverRear"),
            "passenger_rear": door("doorOpenStatusPassengerRear", "doorLockStatusPassengerRear"),
            "trunk": door("trunkOpenStatus", "trunkLockStatus"),
            "hood": door("engineHoodOpenStatus"),
        },
        "windows": {
            "driver": _num(clim.get("winPosDriver"), 0),
            "passenger": _num(clim.get("winPosPassenger"), 0),
            "driver_rear": _num(clim.get("winPosDriverRear"), 0),
            "passenger_rear": _num(clim.get("winPosPassengerRear"), 0),
            "sunroof": _num(clim.get("sunroofPos"), 0),
            "sunshade": _num(clim.get("curtainPos"), 0),
        },
        "tyres": {
            "fl": tyre("tyreStatusDriver", "tyreTempDriver", "tyrePreWarningDriver"),
            "fr": tyre("tyreStatusPassenger", "tyreTempPassenger", "tyrePreWarningPassenger"),
            "rl": tyre("tyreStatusDriverRear", "tyreTempDriverRear", "tyrePreWarningDriverRear"),
            "rr": tyre("tyreStatusPassengerRear", "tyreTempPassengerRear", "tyrePreWarningPassengerRear"),
        },
        "fuel": {
            "levelPct": _num(run.get("fuelLevelPct")),
            "liters": _num(run.get("fuelLevel")),
            "rangeKm": _num(basic.get("distanceToEmpty")),
            "avgConsumption": _num(run.get("aveFuelConsumption")),
        },
        "battery": {"voltage": _num(maint.get("voltage"))},
        "odometerKm": _num(maint.get("odometer")),
        "climate": {
            "interiorTempC": _num(clim.get("interiorTemp")),
            "airBlowerActive": _bool(clim.get("airBlowerActive")),
            "defrost": _bool(clim.get("defrost")),
            "preClimateActive": _bool(clim.get("preClimateActive")),
            "overHeatProActive": _bool(clim.get("climateOverHeatProActive")),
            "drvHeatLv": int(_num(clim.get("drvHeatLv"), 0) or 0),
            "passHeatLv": int(_num(clim.get("passHeatLv"), 0) or 0),
            "rlHeatLv": int(_num(clim.get("rlHeatLv"), 0) or 0),
            "rrHeatLv": int(_num(clim.get("rrHeatLv"), 0) or 0),
            "drvVentLv": int(_num(clim.get("drvVentDetail"), 0) or 0),
            "passVentLv": int(_num(clim.get("passVentDetail"), 0) or 0),
            "steerWheelHeat": str(clim.get("steerWhlHeatingSts")) == "1",
        },
        "engine": {
            "running": _bool(run.get("engineEnableRunning")),
            "speedKmh": _num(basic.get("speed")),
            "coolantTempC": _num(run.get("engineCoolantTemperature")),
        },
        "position": {
            "lat": _num(pos.get("latitude")),
            "lon": _num(pos.get("longitude")),
        },
        "service": {
            "daysToService": int(_num(maint.get("daysToService"), 0) or 0),
            "distanceToServiceKm": _num(maint.get("distanceToService")),
        },
        "pm25": _num(poll.get("interiorPM25Level")),
        "http": st,
        "code": d.get("code"),
    }


def send_control(service_id, params=None, command="start"):
    with _cmd_lock:
        body = {
            "command": command,
            "serviceId": service_id,
            "setting": {"serviceParameters": params if params is not None else DOOR_PARAM},
        }
        st, d = gric_call("POST", CONTROL_PATH, body)
        if st != 200 or d.get("code") != "0":
            return {"ok": False, "stage": "control", "http": st, "code": d.get("code"), "msg": d.get("msg")}
        sid = (d.get("data") or {}).get("sessionId")
        if not sid:
            return {"ok": False, "stage": "control", "msg": "no sessionId", "http": st}
        log("control accepted service=%s params=%s session=%s" % (service_id, params, sid))
        deadline = time.time() + 35
        last = {}
        while time.time() < deadline:
            time.sleep(1.5)
            st2, r2 = gric_call("GET", RESULT_PATH, query="sessionId=" + sid)
            dd = r2.get("data") or {}
            last = dd
            status = dd.get("status")
            if status == 1:
                log("control DONE service=%s result=%s" % (service_id, dd))
                return {"ok": True, "service": service_id, "sessionId": sid, "result": dd}
            if status == 2:
                log("control FAILED service=%s result=%s" % (service_id, dd))
                return {"ok": False, "service": service_id, "sessionId": sid, "result": dd}
        log("control TIMEOUT service=%s last=%s" % (service_id, last))
        return {"ok": False, "service": service_id, "sessionId": sid, "timeout": True, "result": last}


# ---------------------------------------------------------------------------
# HTML status page helpers
# ---------------------------------------------------------------------------

def _fmt(v, suffix="", nd=1):
    if v is None:
        return "-"
    if isinstance(v, float):
        if abs(v - round(v)) < 1e-6:
            return "%d%s" % (int(round(v)), suffix)
        return ("%%.%df%%s" % nd) % (v, suffix)
    return "%s%s" % (v, suffix)


def _door_text(d, open_text="打开", closed_text="关闭"):
    return '<span class="st %s">%s</span>' % (("bad" if d["open"] else "good"), open_text if d["open"] else closed_text)


def render_car_page(s):
    if not s.get("ok"):
        return ("<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>星越L 车况</title><body style='font-family:system-ui;padding:24px'><h3>获取车况失败</h3><p>%s</p></body></html>"
                % html.escape(str(s.get("msg"))))
    locked = s["locked"]
    doors = s["doors"]
    win = s["windows"]
    tyre = s["tyres"]
    fuel = s["fuel"]
    clim = s["climate"]
    eng = s["engine"]
    svc = s["service"]
    pos = s["position"]
    age = s.get("ageSec") or 0
    age_txt = "刚刚" if age < 90 else ("%d 分钟前" % (age // 60) if age < 3600 else "%d 小时前" % (age // 3600))

    def tcard(name, t):
        p = t["pressureKpa"]
        bar = ("%.2f bar" % (p / 100.0)) if p else "-"
        warn = '<div class="warn">⚠ 胎压异常</div>' if t["warn"] else ""
        return ('<div class="tyre"><div class="tname">%s</div><div class="tval">%s</div><div class="tsub">%s</div>%s</div>'
                % (name, html.escape(bar), html.escape(_fmt(t["tempC"], "°C", 0)), warn))

    door_cells = "".join(
        '<div class="cell"><b>%s</b><div class="v">%s</div></div>' % (label, _door_text(doors[key]))
        for key, label in (("driver", "主驾门"), ("passenger", "副驾门"), ("driver_rear", "左后门"), ("passenger_rear", "右后门"))
    )
    door_cells += '<div class="cell"><b>后备箱</b><div class="v">%s</div></div>' % _door_text(doors["trunk"])
    door_cells += '<div class="cell"><b>引擎盖</b><div class="v">%s</div></div>' % _door_text(doors["hood"], "未关", "关闭")

    def wtext(v):
        return "已关" if not v else ("开 %.0f%%" % v)

    win_cells = "".join(
        '<div class="cell"><b>%s</b><div class="v"><span class="st %s">%s</span></div></div>'
        % (label, ("good" if not win[key] else "warnst"), wtext(win[key]))
        for key, label in (("driver", "主驾车窗"), ("passenger", "副驾车窗"), ("driver_rear", "左后车窗"),
                           ("passenger_rear", "右后车窗"), ("sunroof", "天窗"), ("sunshade", "遮阳帘"))
    )

    heat_txt = "开启" if (clim["airBlowerActive"] or clim["preClimateActive"] or clim["overHeatProActive"]) else "关闭"
    seat = []
    if clim["drvHeatLv"]:
        seat.append("主驾加热 %d 档" % clim["drvHeatLv"])
    if clim["passHeatLv"]:
        seat.append("副驾加热 %d 档" % clim["passHeatLv"])
    if clim["drvVentLv"]:
        seat.append("主驾通风 %d 档" % clim["drvVentLv"])
    if clim["passVentLv"]:
        seat.append("副驾通风 %d 档" % clim["passVentLv"])
    seat_txt = "、".join(seat) if seat else "无"

    amap = ""
    if pos.get("lat") is not None and pos.get("lon") is not None:
        amap = ('<a class="maplink" href="https://uri.amap.com/marker?position=%.6f,%.6f&name=%s" target="_blank" rel="noopener">在地图中查看 ↗</a>'
                % (pos["lon"], pos["lat"], html.escape("星越L")))

    css = """
:root{--bg:#f2f3f7;--card:#fff;--txt:#1b1d22;--sub:#6b7280;--line:#e6e8ee;--good:#15803d;--bad:#b91c1c;--warn:#b45309;--accent:#2563eb}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--txt:#e8eaed;--sub:#9aa3ad;--line:#262b35;--good:#4ade80;--bad:#f87171;--warn:#fbbf24;--accent:#60a5fa}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",system-ui,sans-serif;line-height:1.45}
.wrap{max-width:520px;margin:0 auto;padding:18px 14px 34px}
.head{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:2px 4px 12px}
.title{font-size:20px;font-weight:700;letter-spacing:.3px}
.sub{font-size:12px;color:var(--sub);padding:2px 4px 14px;line-height:1.6}
.pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600}
.pill.ok{background:rgba(21,128,61,.12);color:var(--good)}
.pill.bad{background:rgba(185,28,28,.12);color:var(--bad)}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px}
.stat{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:10px 11px}
.stat .k{font-size:11px;color:var(--sub);margin-bottom:2px}
.stat .v{font-size:18px;font-weight:650;letter-spacing:.2px}
.stat .v small{font-size:11px;font-weight:500;color:var(--sub);margin-left:2px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:13px 13px 11px;margin-bottom:12px}
.card h2{font-size:13px;font-weight:650;color:var(--sub);margin:0 0 9px;letter-spacing:.4px}
.cells{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}
.cell b{display:block;font-size:11px;color:var(--sub);font-weight:500;margin-bottom:2px}
.cell .v{font-size:14px;font-weight:600}
.st.good{color:var(--good)} .st.bad{color:var(--bad)} .st.warnst{color:var(--warn)}
.tyres{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.tyre{border:1px solid var(--line);border-radius:12px;padding:8px 10px}
.tyre .tname{font-size:11px;color:var(--sub)}
.tyre .tval{font-size:17px;font-weight:650}
.tyre .tsub{font-size:11px;color:var(--sub)}
.tyre .warn{font-size:11px;color:var(--warn);margin-top:2px}
.rows{display:flex;flex-direction:column;gap:7px}
.row{display:flex;justify-content:space-between;align-items:center;font-size:14px;gap:10px}
.row .rk{color:var(--sub)}
.maplink{display:inline-block;margin-top:8px;font-size:13px;color:var(--accent);text-decoration:none}
.foot{font-size:11px;color:var(--sub);text-align:center;margin-top:16px;line-height:1.7}
.acts{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.btn{appearance:none;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:2px;min-height:56px;border:1px solid var(--line);background:var(--card);color:var(--txt);border-radius:14px;padding:10px 8px;font-size:14px;font-weight:650;font-family:inherit;cursor:pointer;-webkit-tap-highlight-color:transparent;line-height:1.25;transition:transform .08s ease,background .15s ease}
.btn .bl{display:block;font-size:15px;font-weight:650}
.btn .bs{display:block;font-size:11px;font-weight:500;color:var(--sub)}
.btn:active{transform:scale(.98)}
.btn.pri{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.pri .bs{color:rgba(255,255,255,.8)}
.btn.warn{border-color:rgba(180,83,9,.45);color:var(--warn)}
.btn.warn .bs{color:var(--warn);opacity:.75}
.btn:disabled{opacity:.45;cursor:default}
.btn.full{width:100%;margin-top:10px;flex-direction:row;gap:6px;min-height:50px}
.sign{display:flex;align-items:center;justify-content:space-between;gap:12px}
.sgstate{font-size:16px;font-weight:700}
.sgstate.ok{color:var(--good)}
.sgstate.no{color:var(--txt)}
.sgstate.err{color:var(--warn);font-size:14px}
.sgsub{font-size:12px;color:var(--sub);margin-top:3px;line-height:1.55}
.sgpts{flex:0 0 auto;text-align:right;background:var(--bg);border-radius:12px;padding:8px 12px;min-width:92px}
.sgpts .k{font-size:11px;color:var(--sub)}
.sgpts .v{font-size:19px;font-weight:700;letter-spacing:.2px}
.tip{font-size:11px;color:var(--sub);margin-top:8px;line-height:1.6}
.toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(80px);max-width:88vw;background:#1b1d22;color:#fff;padding:10px 14px;border-radius:12px;font-size:13px;line-height:1.5;box-shadow:0 8px 24px rgba(0,0,0,.25);opacity:0;transition:all .25s ease;z-index:9;pointer-events:none;text-align:center}
.toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
.toast.fail{background:#991b1b}
"""
    page = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>星越L 车况</title>
<style>__CSS__</style></head><body><div class="wrap">
<div class="head"><div class="title">星越L · 车况</div>__LOCKPILL__</div>
<div class="sub">车况更新时间 __UPTIME__（__AGE__）· 数据来自吉利云端</div>
<div class="grid">
<div class="stat"><div class="k">续航</div><div class="v">__RANGE__<small>km</small></div></div>
<div class="stat"><div class="k">油量</div><div class="v">__FUELPCT__<small>%</small></div></div>
<div class="stat"><div class="k">车内温度</div><div class="v">__INTEMP__<small>°C</small></div></div>
<div class="stat"><div class="k">总里程</div><div class="v">__ODO__<small>km</small></div></div>
<div class="stat"><div class="k">平均油耗</div><div class="v">__AVG__<small>L/100km</small></div></div>
<div class="stat"><div class="k">电瓶电压</div><div class="v">__VOLT__<small>V</small></div></div>
</div>
<div class="card"><h2>远程控制</h2>
<div class="acts">
<button class="btn" id="b_lock" data-api="/geely/lock" data-ok="锁车"><span class="bl">锁车</span><span class="bs">立即闭锁</span></button>
<button class="btn warn" id="b_unlock" data-api="/geely/unlock" data-ok="解锁" data-confirm="确定解锁车辆？解锁后约 1 分钟未开门会自动回锁。"><span class="bl">解锁</span><span class="bs">约 1 分钟自动回锁</span></button>
<button class="btn" id="b_heat" data-act="rapid_heat"><span class="bl">极速升温</span><span class="bs">一键暖车</span></button>
<button class="btn" id="b_cool" data-act="rapid_cool"><span class="bl">极速降温</span><span class="bs">一键降温</span></button>
</div>
<div class="tip">指令会真正发送到车辆，执行约需 5～15 秒；极速控温目前会被车端拒绝（待电瓶电量充足后再试）。</div>
</div>
<div class="card"><h2>每日签到</h2>
<div class="sign">
<div class="signmain">
<div class="sgstate __SGCLS__">__SGSTATE__</div>
<div class="sgsub">__SGSUB__</div>
</div>
<div class="sgpts"><div class="k">积分余额</div><div class="v">__POINTS__</div></div>
</div>
__SIGNBTN__
</div>
<div class="card"><h2>车门</h2><div class="cells">__DOORS__</div></div>
<div class="card"><h2>车窗 / 天窗</h2><div class="cells">__WINS__</div></div>
<div class="card"><h2>胎压</h2><div class="tyres">__TFL____TFR____TRL____TRR__</div></div>
<div class="card"><h2>空调与舒适</h2><div class="rows">
<div class="row"><span class="rk">空调</span><span>__HEAT__</span></div>
<div class="row"><span class="rk">前挡除霜</span><span>__DEFROST__</span></div>
<div class="row"><span class="rk">座椅加热 / 通风</span><span>__SEAT__</span></div>
<div class="row"><span class="rk">方向盘加热</span><span>__SWHEAT__</span></div>
</div></div>
<div class="card"><h2>车辆</h2><div class="rows">
<div class="row"><span class="rk">发动机</span><span>__ENG__</span></div>
<div class="row"><span class="rk">油量</span><span>__FUEL__</span></div>
<div class="row"><span class="rk">保养提醒</span><span>__SVC__</span></div>
<div class="row"><span class="rk">位置</span><span>__POS__</span></div>
</div>__AMAP__</div>
<div class="foot">页面每 60 秒自动刷新 · 也可用快捷指令或 Siri 控制</div>
</div>
<div class="toast" id="toast"></div>
<script>
(function(){
  var toast = document.getElementById('toast'), timer = null;
  function show(msg, fail){
    toast.textContent = msg;
    toast.className = 'toast show' + (fail ? ' fail' : '');
    clearTimeout(timer);
    timer = setTimeout(function(){ toast.className = 'toast'; }, fail ? 6000 : 3500);
  }
  var busy = false;
  function setBusy(on){
    busy = on;
    document.querySelectorAll('.btn').forEach(function(b){ b.disabled = on; });
  }
  setInterval(function(){ if (!busy) location.reload(); }, 60000);
  function run(btn){
    if (btn.dataset.confirm && !confirm(btn.dataset.confirm)) return;
    var isAct = !!btn.dataset.act;
    var label = btn.innerHTML;
    setBusy(true); btn.textContent = '执行中…';
    var url = isAct ? '/geely/act' : (btn.dataset.post || btn.dataset.api);
    var opts = { method: 'POST', credentials: 'same-origin', headers: {} };
    if (isAct) { opts.headers['Content-Type'] = 'application/json'; opts.body = JSON.stringify({ action: btn.dataset.act }); }
    fetch(url, opts).then(function(r){ return r.json(); }).then(function(d){
      var ok = !!d.ok;
      show(d.msg || (ok ? '指令已执行' : '执行失败'), !ok);
      btn.innerHTML = label;
      if (ok) { setTimeout(function(){ location.reload(); }, 2200); } else { setBusy(false); }
    }).catch(function(e){
      show('请求失败：' + e, true);
      btn.innerHTML = label; setBusy(false);
    });
  }
  document.querySelectorAll('.btn').forEach(function(b){
    b.addEventListener('click', function(){ run(b); });
  });
})();
</script>
</body></html>"""
    # ---- check-in card state ----
    try:
        sg = sign_status_cached(30)
    except Exception as e:
        sg = {"ok": False, "msg": "查询签到状态出错：%r" % (e,)}
    today_cn = datetime.datetime.now(_TZ_CN).strftime("%Y-%m-%d")
    sg_ok = bool(sg.get("ok"))
    sg_signed = sg_ok and bool(sg.get("toDaySign")) and str(sg.get("lastSignDate") or "").startswith(today_cn)
    days = int(sg.get("continuousSignDay") or 0)
    if sg_signed:
        sg_cls, sg_state = "ok", "今日已签到"
        lt = str(sg.get("lastSignTime") or "")
        hhmm = lt[11:16] if len(lt) >= 16 else ""
        bits = ([("签到时间 " + hhmm)] if hhmm else []) + (["连续 %d 天" % days] if days else [])
        sg_sub = " · ".join(bits) or "今天已完成签到"
        sg_btn = ""
    elif sg_ok:
        sg_cls, sg_state = "no", "今日未签到"
        sg_sub = "每天 00:10 服务器自动签到；现在也可手动签"
        sg_btn = '<button class="btn pri full" id="b_sign" data-post="/geely/sign"><span class="bl">立即签到</span></button>'
    else:
        sg_cls, sg_state = "err", "签到状态暂不可用"
        sg_sub = html.escape(str(sg.get("msg") or "查询签到状态失败"))
        sg_btn = '<button class="btn full" id="b_sign" data-post="/geely/sign"><span class="bl">重试签到</span></button>'
    pts = sg.get("points")
    points_txt = html.escape(str(pts)) if pts not in (None, "") else "-"

    repl = {
        "__CSS__": css,
        "__LOCKPILL__": ('<span class="pill ok">已闭锁</span>' if locked else '<span class="pill bad">已解锁</span>'),
        "__SGCLS__": sg_cls,
        "__SGSTATE__": sg_state,
        "__SGSUB__": sg_sub,
        "__POINTS__": points_txt,
        "__SIGNBTN__": sg_btn,
        "__UPTIME__": html.escape(str(s.get("updateTimeText") or "-")),
        "__AGE__": html.escape(age_txt),
        "__RANGE__": _fmt(fuel["rangeKm"]),
        "__FUELPCT__": _fmt(fuel["levelPct"]),
        "__INTEMP__": _fmt(clim["interiorTempC"]),
        "__ODO__": _fmt(s["odometerKm"], nd=0),
        "__AVG__": _fmt(fuel["avgConsumption"]),
        "__VOLT__": _fmt(s["battery"]["voltage"], nd=2),
        "__DOORS__": door_cells,
        "__WINS__": win_cells,
        "__TFL__": tcard("左前", tyre["fl"]),
        "__TFR__": tcard("右前", tyre["fr"]),
        "__TRL__": tcard("左后", tyre["rl"]),
        "__TRR__": tcard("右后", tyre["rr"]),
        "__HEAT__": heat_txt,
        "__DEFROST__": "开启" if clim["defrost"] else "关闭",
        "__SEAT__": html.escape(seat_txt),
        "__SWHEAT__": "开启" if clim["steerWheelHeat"] else "关闭",
        "__ENG__": ("运行中" if eng["running"] else "熄火"),
        "__FUEL__": html.escape("%s L（%s%%）" % (_fmt(fuel["liters"]), _fmt(fuel["levelPct"]))),
        "__SVC__": html.escape("%d 天后 / %s km" % (svc["daysToService"], _fmt(svc["distanceToServiceKm"], nd=0))),
        "__POS__": html.escape(("%.6f, %.6f" % (pos["lat"], pos["lon"])) if pos.get("lat") is not None else "-"),
        "__AMAP__": amap,
    }
    for k, v in repl.items():
        page = page.replace(k, v)
    return page


def _short_brief(s):
    """One-line Chinese summary of important state for shortcut notifications."""
    if not s.get("ok"):
        return "车况获取失败"
    parts = ["已闭锁" if s["locked"] else "已解锁"]
    fuel = s["fuel"]
    if fuel.get("rangeKm") is not None:
        parts.append("续航 %s km" % _fmt(fuel["rangeKm"]))
    if fuel.get("levelPct") is not None:
        parts.append("油量 %s%%" % _fmt(fuel["levelPct"]))
    t = s["climate"].get("interiorTempC")
    if t is not None:
        parts.append("车内 %s°C" % _fmt(t))
    opened = [n for k, n in (("driver", "主驾门"), ("passenger", "副驾门"), ("driver_rear", "左后门"),
                             ("passenger_rear", "右后门"), ("trunk", "后备箱"), ("hood", "引擎盖")) if s["doors"][k]["open"]]
    if opened:
        parts.append("开启：" + "、".join(opened))
    return "，".join(parts)


# ---------------- daily check-in (吉利吉分签到) ----------------

def _load_tsp_session():
    with open(TSP_SESSION_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _xdata_sign(body):
    """x-data-sign = md5(sorted 'k=v' joined by '&' + salt)."""
    items = []
    for k in sorted(body.keys()):
        v = body[k]
        if v in ("", None):
            continue
        items.append("%s=%s" % (k, v))
    raw = "&".join(items) + SIGN_SALT
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _app_post(path, body, with_sign=True, method="POST"):
    m = _load_tsp_session()
    h = {
        "Host": "app.geely.com",
        "devicesn": str(m.get("deviceSN") or ""),
        "platform": "Android",
        "token": str(m.get("token") or ""),
        "user-agent": "okhttp/4.5.0",
        "accept": "application/json",
    }
    data = None
    if body is not None:
        h["Content-Type"] = "application/json; charset=utf-8"
        if with_sign:
            h["x-data-sign"] = _xdata_sign(body)
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    st, txt = http_json(method, APP_HOST, path, h, data or "")
    try:
        j = json.loads(txt)
    except Exception:
        j = {"code": "bad-json", "message": txt[:200]}
    return j


def sign_status(with_points=True):
    """Read today's check-in state from app.geely.com (read-only)."""
    j = _app_post("/api/v1/userSign/getSignMsg", {})
    if j.get("code") != "success":
        return {"ok": False, "msg": "签到状态查询失败：%s" % (j.get("message") or j.get("code"))}
    d = j.get("data") or {}
    signs = d.get("signUserSign") or []
    last = signs[-1] if signs else {}
    out = {
        "ok": True,
        "toDaySign": bool(d.get("toDaySign")),
        "likedToday": bool(d.get("likedToday")),
        "continuousSignDay": int(d.get("continuousSignDay") or 0),
        "lastSignDate": last.get("signDate"),
        "lastSignTime": last.get("signTime"),
    }
    if with_points:
        try:
            p = _app_post("/api/v1/point/available", None, method="GET")
            if p.get("code") == "success":
                out["points"] = (p.get("data") or {}).get("availablePoint")
        except Exception:
            pass
    return out


_sign_cache = {"t": 0.0, "v": None}


def sign_status_cached(max_age=30):
    c = _sign_cache
    now_t = time.time()
    if c["v"] is not None and (now_t - c["t"]) < max_age:
        return c["v"]
    v = sign_status()
    c["t"], c["v"] = now_t, v
    return v


def invalidate_sign_cache():
    _sign_cache["t"], _sign_cache["v"] = 0.0, None


def _pick_contents():
    j = _app_post("/api/v2/topicContent/queryForSquare", {"pageSize": 10, "pageNum": 1}, with_sign=False)
    lst = ((j.get("data") or {}).get("list") or []) if j.get("code") == "success" else []
    return [str(x.get("id")) for x in lst if x.get("id")]


def _like_content(cid):
    j = _app_post("/api/v2/like/likeOrDisLike", {"sourceType": 1, "sourceId": str(cid)})
    return j.get("code") == "success", j.get("message")


def _toc_sign():
    """POST /api/v1/userSign/sign/risk on the TOC gateway (this also performs the sign)."""
    if not (CA_SECRET and CA_KEY and SIGN_CID and SIGN_SALT):
        return 0, {"code": "config_missing", "message": "缺少签到配置，请设置环境变量 GEELY_CA_KEY / GEELY_CA_SECRET / GEELY_SIGN_CID / GEELY_SIGN_SALT"}
    m = _load_tsp_session()
    gl = str(m.get("glUserId") or "")
    devsn = str(m.get("deviceSN") or "")
    token = str(m.get("token") or "")
    ts = str(int(time.time()))
    body = {"ts": ts, "cId": SIGN_CID}
    bb = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    path = "/api/v1/userSign/sign/risk"
    date = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    md5 = base64.b64encode(hashlib.md5(bb.encode("utf-8")).digest()).decode()
    accept = "application/json; charset=utf-8"
    ct = "application/json; charset=utf-8"
    nonce = str(uuid.uuid4())
    tms = str(int(time.time() * 1000))
    signed = {"gl_user_id": gl, "x-ca-appcode": CA_APPCODE, "x-ca-key": CA_KEY,
              "x-ca-nonce": nonce, "x-ca-timestamp": tms}
    lines = ["POST", accept, md5, ct, date] + ["%s:%s" % (k, signed[k]) for k in sorted(signed)] + [path]
    sig = base64.b64encode(hmac.new(CA_SECRET.encode("utf-8"), "\n".join(lines).encode("utf-8"), hashlib.sha256).digest()).decode()
    secinfo = json.dumps({
        "appVersion": "4.3.5", "platform": "android", "battery": "80", "isCharging": "0",
        "isSetProxy": "false", "isUsbDebug": "false", "isMockLocation": "false", "isRoot": "false",
        "appSignature": "4a25003cfda7f61bc387c182551d5681", "channel": "geely_google_store",
        "screenResolution": "1080x2340", "brand": "google", "model": "sdk_gphone_x86_64",
        "imsi": devsn, "geelyDeviceId": devsn, "os": "android", "osVersion": "11", "androidVersion": "11",
        "networkType": "WIFI", "ip": "10.0.0.12", "wifiName": "", "wifiSignalLevel": "0",
        "isLbsEnabled": "true", "lbsLatitude": "0", "lbsLongitude": "0", "deviceToken": "",
    }, ensure_ascii=False, separators=(",", ":"))
    hdr = {
        "host": "api-gw-toc.geely.com", "accept": accept, "content-type": ct,
        "content-length": str(len(bb.encode("utf-8"))), "content-md5": md5, "cache-control": "no-cache",
        "usetoken": "1", "appversion": "4.3.5", "x-refresh-token": "true", "platform": "Android",
        "user-agent": "ALIYUN-ANDROID-UA", "x-ca-key": CA_KEY, "x-ca-appcode": CA_APPCODE,
        "x-ca-nonce": nonce, "x-ca-timestamp": tms,
        "x-ca-signature-headers": "gl_user_id,x-ca-appcode,x-ca-nonce,x-ca-key,x-ca-timestamp",
        "ca_version": "1", "gl_user_id": gl, "gl_dev_id": devsn, "gl_dev_brand": "google",
        "gl_dev_model": "sdk_gphone_x86_64", "gl_dev_platform": "android", "gl_os_version": "30",
        "gl_app_version": "4.3.5", "gl_app_build": "4350", "devicesn": devsn, "imei": devsn, "os": "11",
        "token": token, "txcookie": str(m.get("txCookie") or ""), "date": date,
        "x-data-sign": _xdata_sign(body), "sweet_security_info": secinfo, "x-ca-signature": sig,
    }
    st, txt = http_json("POST", TOC_HOST, path, hdr, bb)
    try:
        j = json.loads(txt)
    except Exception:
        j = {"code": "bad-json", "message": txt[:200]}
    return st, j


def auto_sign(force=False):
    """Like one piece of content (if needed) then check in. Idempotent per day."""
    with _sign_lock:
        st = sign_status()
        if not st.get("ok"):
            return {"ok": False, "msg": st.get("msg") or "签到状态查询失败", "status": st}
        if st.get("toDaySign") and not force:
            today = datetime.datetime.now(_TZ_CN).strftime("%Y-%m-%d")
            # guard against a stale toDaySign from yesterday right after midnight
            if str(st.get("lastSignDate") or "").startswith(today):
                return {"ok": True, "already": True, "status": st,
                        "msg": "今日已签到（连续 %d 天）" % st.get("continuousSignDay", 0)}
        if not st.get("likedToday"):
            ids = _pick_contents()
            if not ids:
                return {"ok": False, "msg": "获取待点赞内容失败，无法签到", "status": st}
            liked = False
            for cid in ids[:3]:
                _like_content(cid)
                time.sleep(1.5)
                st = sign_status()
                if st.get("ok") and st.get("likedToday"):
                    liked = True
                    log("sign: liked content", cid)
                    break
            if not liked:
                return {"ok": False, "msg": "内容点赞未生效，签到未执行", "status": st}
        http_st, j = _toc_sign()
        log("sign: risk call http=%s resp=%s" % (http_st, json.dumps(j, ensure_ascii=False)[:200]))
        if str(j.get("code")) != "success":
            return {"ok": False, "msg": "签到执行失败：%s" % (j.get("message") or j.get("code") or http_st),
                    "status": st}
        time.sleep(1.5)
        st2 = sign_status()
        if st2.get("ok") and st2.get("toDaySign"):
            return {"ok": True, "status": st2,
                    "msg": "签到成功（连续 %d 天，积分 %s）" % (st2.get("continuousSignDay", 0), st2.get("points", "-"))}
        return {"ok": False, "msg": "签到请求已提交但状态未更新，稍后再查", "status": st2}


def _load_sign_state():
    try:
        with open(SIGN_STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_sign_state(d):
    try:
        tmp = SIGN_STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SIGN_STATE_PATH)
    except Exception as e:
        log("save sign state error:", repr(e))


def _auto_sign_loop():
    """Background worker: check in daily after 00:10 Beijing time; retry up to 5 times."""
    while True:
        time.sleep(90)
        try:
            now = datetime.datetime.now(_TZ_CN)
            today = now.strftime("%Y-%m-%d")
            state = _load_sign_state()
            if state.get("date") == today and (state.get("ok") or int(state.get("attempts") or 0) >= 5):
                continue
            mins = now.hour * 60 + now.minute
            if mins < 10 or mins > 23 * 60 + 40:
                continue
            if state.get("date") == today and time.time() - float(state.get("lastAttempt") or 0) < 1800:
                continue
            res = auto_sign()
            invalidate_sign_cache()
            attempts = int(state.get("attempts") or 0) + 1 if state.get("date") == today else 1
            _save_sign_state({"date": today, "ok": bool(res.get("ok")), "attempts": attempts,
                              "lastAttempt": time.time(), "msg": res.get("msg"),
                              "at": now.strftime("%Y-%m-%d %H:%M:%S")})
            log("auto sign [%s] attempt %d ok=%s msg=%s" % (today, attempts, res.get("ok"), res.get("msg")))
        except Exception as e:
            log("auto sign worker error: %r" % (e,))

class Handler(BaseHTTPRequestHandler):
    server_version = "GeelyTSP/2.0"

    def log_message(self, fmt, *args):  # route through our logger
        log("http %s - %s" % (self.address_string(), fmt % args))

    def _send(self, obj, code=200, extra_headers=None):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, text, code=200, extra_headers=None):
        raw = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _unauthorized(self, html_mode=False):
        if html_mode:
            self._send_html("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                            "<body style='font-family:system-ui;padding:24px'><h3>未授权</h3>"
                            "<p>请使用带 token 的链接打开本页（?token=…）</p></body>", 401)
        else:
            self._send({"ok": False, "msg": "unauthorized"}, 401)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/health":
                self._send({"ok": True, "service": "geely-tsp"})
            elif path == "/status":
                self._send(get_status())
            elif path == "/shortcut/status":
                if not request_is_authorized(self):
                    self._unauthorized()
                    return
                st = get_status()
                msg = "已闭锁" if st.get("locked") else ("已解锁" if st.get("ok") else "状态未知")
                self._send({"ok": st.get("ok"), "locked": st.get("locked"), "msg": msg,
                            "centralLockingStatus": st.get("centralLockingStatus"),
                            "updateTime": st.get("updateTime")})
            elif path == "/shortcut/sign":
                if not request_is_authorized(self, allow_cookie=True, allow_query=True):
                    self._unauthorized()
                    return
                st = sign_status()
                if st.get("ok"):
                    st["msg"] = (("今日已签到（连续 %d 天，积分 %s）" % (st.get("continuousSignDay", 0), st.get("points", "-")))
                                 if st.get("toDaySign") else "今日尚未签到")
                self._send(st)
            elif path == "/shortcut/full":
                if not request_is_authorized(self, allow_cookie=True, allow_query=True):
                    self._unauthorized()
                    return
                s = get_full_status()
                s["brief"] = _short_brief(s)
                self._send(s)
            elif path == "/car":
                token = (qs.get("token") or [""])[0]
                if token:
                    expected = load_api_token()
                    if expected and hmac.compare_digest(token.encode(), expected.encode()):
                        self.send_response(302)
                        self.send_header("Location", "/geely/car")
                        self.send_header("Set-Cookie", "%s=%s; Max-Age=2592000; Path=/; HttpOnly; SameSite=Lax" % (COOKIE_NAME, expected))
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._unauthorized(html_mode=True)
                    return
                if not request_is_authorized(self, allow_cookie=True):
                    self._unauthorized(html_mode=True)
                    return
                if (qs.get("format") or [""])[0] == "json":
                    self._send(get_full_status())
                    return
                self._send_html(render_car_page(get_full_status()))
            else:
                self._send({"ok": False, "msg": "not found"}, 404)
        except Exception as e:
            log("GET %s error: %r" % (path, e))
            if path == "/car":
                self._send_html("<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                                "<body style='font-family:system-ui;padding:24px'><h3>出错了</h3><p>%s</p></body>" % html.escape(str(e)), 500)
            else:
                self._send({"ok": False, "msg": str(e)}, 500)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            if path == "/lock":
                res = send_control(SERVICE_LOCK)
                res["locked"] = True if res.get("ok") else None
                self._send(res)
            elif path == "/unlock":
                res = send_control(SERVICE_UNLOCK)
                res["locked"] = False if res.get("ok") else None
                self._send(res)
            elif path in ("/shortcut/lock", "/shortcut/unlock"):
                if not request_is_authorized(self, allow_cookie=True):
                    self._unauthorized()
                    return
                unlock = path.endswith("/unlock")
                res = send_control(SERVICE_UNLOCK if unlock else SERVICE_LOCK)
                ok = bool(res.get("ok"))
                action = "unlock" if unlock else "lock"
                if ok:
                    msg = "解锁指令已执行（约1分钟未开门会自动回锁）" if unlock else "锁车指令已执行"
                else:
                    msg = res.get("msg") or "车辆未响应，请稍后查看车况"
                self._send({"ok": ok, "action": action, "locked": (not unlock) if ok else None,
                            "msg": msg, "result": res})
            elif path == "/shortcut/sign":
                if not request_is_authorized(self, allow_cookie=True, allow_query=True):
                    self._unauthorized()
                    return
                res = auto_sign()
                invalidate_sign_cache()
                self._send(res)
            elif path == "/shortcut/act":
                if not request_is_authorized(self, allow_cookie=True, allow_query=True):
                    self._unauthorized()
                    return
                body = {}
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        body = {}
                if not isinstance(body, dict):
                    body = {}
                action = body.get("action") or (qs.get("action") or [""])[0]
                action = str(action or "").strip().lower()
                if action not in ACTIONS:
                    self._send({"ok": False, "action": action,
                                "msg": "未知动作：%s（可选：%s）" % (action or "空", "、".join(ACTIONS))})
                    return
                service_id, params, command, label, ok_msg = ACTIONS[action]
                res = send_control(service_id, params, command)
                ok = bool(res.get("ok"))
                if ok:
                    msg = ok_msg
                else:
                    code = res.get("code")
                    r = res.get("result") or {}
                    detail = r.get("description") or res.get("msg") or ""
                    msg = "%s指令执行失败（%s %s）" % (label, code or r.get("descriptionCode") or "", detail)
                    msg = msg.replace("（ ）", "").replace("（  ", "（").strip()
                self._send({"ok": ok, "action": action, "label": label, "msg": msg, "result": res})
            else:
                self._send({"ok": False, "msg": "not found"}, 404)
        except Exception as e:
            log("POST %s error: %r" % (path, e))
            self._send({"ok": False, "msg": str(e)}, 500)


def main():
    log("starting geely-tsp bridge on %s:%s state=%s" % (LISTEN_HOST, LISTEN_PORT, STATE_PATH))
    threading.Thread(target=_auto_sign_loop, daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
