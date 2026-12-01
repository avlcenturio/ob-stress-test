"""Audit log and request log for Ozone Attestation.

  ob_logs.db   SQLite, next to the other data files (in Docker: /data), readable by its owner only.

Audit log: who did what in the app (sign-ins, tenant and profile changes, consents, runs, users, exports).
Request log: every HTTP call this tool makes to the financial institution or the platform, with headers and bodies.
Secrets are masked before anything is stored. During load phases only failures, calls slower than the profile's
response-time benchmark, the first calls of each endpoint and a sample of the rest are kept; everything else (set-up calls, consents, functional tests) is kept.
"""
import json
import os
import queue
import re
import sqlite3
import threading
import time
import urllib.parse

DB_FILE = os.getenv("OB_LOGS_DB", os.path.join(os.getcwd(), "ob_logs.db"))
BODY_LIMIT = 16 * 1024
DEFAULTS = {"sample_percent": "1", "first_per_endpoint": "3", "request_days": "14", "audit_days": "365",
            "max_per_second": "50"}
SECRET_HEADERS = {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key"}
SECRET_FIELDS = re.compile(r"^(access_token|refresh_token|id_token|client_secret|password|code|client_assertion|"
                           r"assertion|code_verifier|smtp_password|secret|private_key|token)$", re.I)
MASK = "•••"
_q = queue.Queue(maxsize=20000)
_settings = {}
_settings_at = 0
_counts = {}          # (run_id, endpoint key) -> kept successes, for "first N per endpoint"
_second = [0, 0]      # [epoch second, kept in it]
_writer = None
_lock = threading.Lock()
run_context = lambda: {}    # set by the locustfile: {"run_id", "profile_id", "profile_name", "phase", "user"}
user_context = lambda: {}   # set by the web app: the signed-in user for calls made while handling a page request


def _db():
    new = not os.path.exists(DB_FILE)
    con = sqlite3.connect(DB_FILE, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    if new:
        try:
            os.chmod(DB_FILE, 0o600)
        except OSError:
            pass
    return con


def init():
    with _db() as con:
        con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS audit (
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, user_id TEXT, user_email TEXT, role TEXT,
          action TEXT NOT NULL, target_type TEXT, target_id TEXT, target_name TEXT, outcome TEXT, details TEXT,
          ip TEXT, user_agent TEXT, method TEXT, path TEXT, status INTEGER);
        CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
        CREATE TABLE IF NOT EXISTS requests (
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, run_id TEXT, profile_id TEXT, profile_name TEXT,
          phase TEXT, user_email TEXT, source TEXT, method TEXT, url TEXT, host TEXT, path TEXT, status INTEGER,
          duration_ms REAL, ok INTEGER, error TEXT, kept TEXT, interaction_id TEXT,
          req_headers TEXT, req_body TEXT, resp_headers TEXT, resp_body TEXT);
        CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);
        CREATE INDEX IF NOT EXISTS requests_run ON requests(run_id);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        """)
    _start_writer()
    prune()


# --------------------------------------------------------------- settings ----
def settings():
    global _settings, _settings_at
    if time.time() - _settings_at > 10:
        try:
            with _db() as con:
                stored = {r["key"]: r["value"] for r in con.execute("SELECT * FROM settings")}
        except sqlite3.Error:
            stored = {}
        _settings, _settings_at = {**DEFAULTS, **stored}, time.time()
    return dict(_settings)


def save_settings(values):
    global _settings_at
    clean = {}
    limits = {"sample_percent": (0, 100), "first_per_endpoint": (0, 1000), "request_days": (1, 3650),
              "audit_days": (7, 3650), "max_per_second": (1, 10000)}
    for k, (lo, hi) in limits.items():
        if k in values and values[k] not in (None, ""):
            try:
                v = float(values[k])
            except (TypeError, ValueError):
                raise ValueError(f"{k.replace('_', ' ')} must be a number.")
            if not lo <= v <= hi:
                raise ValueError(f"{k.replace('_', ' ')} must be between {lo} and {hi}.")
            clean[k] = str(int(v) if k != "sample_percent" else v)
    with _db() as con:
        for k, v in clean.items():
            con.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    _settings_at = 0
    return settings()


# ---------------------------------------------------------------- masking ----
def _mask_value(v):
    s = str(v)
    return MASK if len(s) <= 8 else MASK + s[-4:]


def mask_headers(h):
    out = {}
    for k, v in (h or {}).items():
        if k.lower() in SECRET_HEADERS:
            scheme = str(v).split(" ", 1)
            out[k] = (scheme[0] + " " + _mask_value(scheme[1])) if len(scheme) == 2 and scheme[0].lower() in (
                "bearer", "basic") else _mask_value(v)
        else:
            out[k] = str(v)
    return out


def _mask_obj(o):
    if isinstance(o, dict):
        return {k: (_mask_value(v) if SECRET_FIELDS.match(str(k)) and isinstance(v, (str, int)) and v != "changed"
                    else _mask_obj(v))
                for k, v in o.items()}
    if isinstance(o, list):
        return [_mask_obj(x) for x in o]
    return o


def mask_body(body, content_type=""):
    """Text of a request or response body with secrets masked, cut to BODY_LIMIT."""
    if body is None or body == b"" or body == "":
        return ""
    if isinstance(body, bytes):
        if "json" not in content_type and "form" not in content_type and "text" not in content_type \
                and "xml" not in content_type and content_type:
            return f"[{len(body)} bytes, {content_type}]"
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError:
            return f"[{len(body)} bytes of binary data]"
    elif not isinstance(body, str):
        return f"[{type(body).__name__} body]"
    text = body
    stripped = text.lstrip()
    if stripped[:1] in "{[":
        try:
            text = json.dumps(_mask_obj(json.loads(text)), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    elif "=" in text and ("form" in content_type or re.match(r"^[\w.\-]+=", stripped)):
        pairs = urllib.parse.parse_qsl(text, keep_blank_values=True)
        if pairs:
            text = "&".join(f"{k}={_mask_value(v) if SECRET_FIELDS.match(k) else v}" for k, v in pairs)
    if len(text) > BODY_LIMIT:
        text = text[:BODY_LIMIT] + f"\n… cut ({len(text) - BODY_LIMIT} more characters)"
    return text


def mask_url(url):
    p = urllib.parse.urlsplit(url)
    if not p.query:
        return url
    q = "&".join(f"{k}={_mask_value(v) if SECRET_FIELDS.match(k) else v}"
                 for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True))
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, q, p.fragment))


# ------------------------------------------------------------------ audit ----
def audit(action, *, user=None, target_type="", target_id="", target_name="", outcome="ok", details=None,
          ip="", user_agent="", method="", path="", status=None):
    user = user or {}
    row = (time.time(), user.get("id"), user.get("email") or user.get("name") or "", user.get("role") or "", action,
           target_type, target_id, target_name, outcome, json.dumps(_mask_obj(details or {}), default=str), ip,
           (user_agent or "")[:300], method, path, status)
    try:
        with _db() as con:
            con.execute("INSERT INTO audit (ts, user_id, user_email, role, action, target_type, target_id, target_name, "
                        "outcome, details, ip, user_agent, method, path, status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
    except sqlite3.Error:
        pass


def attach_run(run_id, window=60):
    """Give the latest "Run started" entry its run ID (the run gets its ID just after the start request is logged)."""
    try:
        with _db() as con:
            con.execute("UPDATE audit SET target_id=? WHERE id=(SELECT id FROM audit WHERE action='Run started' AND "
                        "(target_id IS NULL OR target_id='') AND ts > ? ORDER BY id DESC LIMIT 1)",
                        (run_id, time.time() - window))
    except sqlite3.Error:
        pass


# --------------------------------------------------------------- requests ----
_ID = re.compile(r"(?<=/)([0-9a-f]{8}-[0-9a-f-]{27,}|[a-z]{2,6}-[0-9a-z-]{20,}|[0-9]{3,}|[A-Za-z0-9_-]{24,})(?=/|$)")


def endpoint_key(method, path):
    return method + " " + _ID.sub("{id}", path or "/")


def _keep(entry, ctx):
    """Why this call is stored, or None to drop it."""
    if not entry["ok"]:
        return "failure"
    slow_ms = ctx.get("slow_ms")
    if slow_ms and entry.get("duration_ms", 0) > slow_ms:
        return "slow"
    if ctx.get("phase") not in ("load", "warmup"):
        return "all"
    s = settings()
    key = (ctx.get("run_id"), endpoint_key(entry["method"], entry["path"]))
    with _lock:
        n = _counts.get(key, 0)
        if n < int(float(s["first_per_endpoint"])):
            _counts[key] = n + 1
            return "first"
    import random
    if random.random() * 100 < float(s["sample_percent"]):
        return "sample"
    return None


def record_request(method, url, status, duration_ms, req_headers, req_body, resp_headers, resp_body, error=""):
    """Called for every outgoing call. Cheap when the call is dropped."""
    try:
        ctx = run_context() or {}
    except Exception:  # noqa: BLE001
        ctx = {}
    try:
        u = user_context() or {}
    except Exception:  # noqa: BLE001
        u = {}
    p = urllib.parse.urlsplit(url)
    entry = {"method": method, "path": p.path, "ok": bool(status) and status < 400 and not error,
             "duration_ms": duration_ms or 0}
    kept = _keep(entry, ctx if not u else {})
    if not kept:
        return
    now = time.time()
    with _lock:
        if _second[0] != int(now):
            _second[0], _second[1] = int(now), 0
        _second[1] += 1
        if kept not in ("failure", "slow") and _second[1] > int(float(settings()["max_per_second"])):
            return
    req_ct = (req_headers or {}).get("Content-Type") or (req_headers or {}).get("content-type") or ""
    resp_ct = (resp_headers or {}).get("Content-Type") or (resp_headers or {}).get("content-type") or ""
    iid = (req_headers or {}).get("x-fapi-interaction-id") or (resp_headers or {}).get("x-fapi-interaction-id") or ""
    row = (now, ctx.get("run_id") if not u else None, ctx.get("profile_id") if not u else None,
           ctx.get("profile_name") if not u else None, ("app" if u else ctx.get("phase") or "run"),
           u.get("email") or u.get("name") or ctx.get("user") or "", "app" if u else "run",
           method, mask_url(url), p.netloc, p.path, status, round(duration_ms or 0, 1), int(entry["ok"]),
           (error or "")[:500], kept, iid,
           json.dumps(mask_headers(req_headers)), mask_body(req_body, req_ct.lower()),
           json.dumps(mask_headers(resp_headers)), mask_body(resp_body, resp_ct.lower()))
    try:
        if kept in ("failure", "slow"):
            _q.put(row, timeout=2)   # never drop these: wait for the writer to catch up
        else:
            _q.put_nowait(row)
    except queue.Full:
        pass


def _flush(rows):
    with _db() as con:
        con.executemany("INSERT INTO requests (ts, run_id, profile_id, profile_name, phase, user_email, source, method, "
                        "url, host, path, status, duration_ms, ok, error, kept, interaction_id, req_headers, req_body, "
                        "resp_headers, resp_body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)


def _writer_loop():
    last_prune = time.time()
    while True:
        rows = []
        try:
            rows.append(_q.get(timeout=1))
            while len(rows) < 500:
                rows.append(_q.get_nowait())
        except queue.Empty:
            pass
        if rows:
            try:
                _flush(rows)
            except sqlite3.Error:
                pass
        if time.time() - last_prune > 3600:
            prune()
            last_prune = time.time()


def _start_writer():
    global _writer
    if _writer is None:
        _writer = threading.Thread(target=_writer_loop, name="ob-logs-writer", daemon=True)
        _writer.start()


def flush_now(timeout=5):
    """Wait until queued request entries are written (tests and run ends)."""
    end = time.time() + timeout
    while not _q.empty() and time.time() < end:
        time.sleep(0.05)
    time.sleep(0.05)


def reset_run_counts(run_id=None):
    with _lock:
        for k in [k for k in _counts if run_id is None or k[0] == run_id]:
            _counts.pop(k, None)


def prune():
    s = settings()
    now = time.time()
    try:
        with _db() as con:
            con.execute("DELETE FROM requests WHERE ts < ?", (now - float(s["request_days"]) * 86400,))
            con.execute("DELETE FROM audit WHERE ts < ?", (now - float(s["audit_days"]) * 86400,))
    except sqlite3.Error:
        pass


def install_requests_hook():
    """Record every call made through `requests` (locust's HttpSession, the functional suites, set-up calls)."""
    import requests
    if getattr(requests.Session.send, "_ob_logged", False):
        return
    original = requests.Session.send

    def send(self, request, **kwargs):
        start = time.perf_counter()
        try:
            resp = original(self, request, **kwargs)
        except Exception as e:
            try:
                record_request(request.method, request.url, None, (time.perf_counter() - start) * 1000,
                               dict(request.headers), request.body, {}, None, error=f"{type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001
                pass
            raise
        try:
            body = None if kwargs.get("stream") else resp.content
            record_request(request.method, request.url, resp.status_code, (time.perf_counter() - start) * 1000,
                           dict(request.headers), request.body, dict(resp.headers), body)
        except Exception:  # noqa: BLE001
            pass
        return resp
    send._ob_logged = True
    requests.Session.send = send


# ---------------------------------------------------------------- queries ----
def _range(f, where, args):
    if f.get("from"):
        where.append("ts >= ?"); args.append(float(f["from"]))
    if f.get("to"):
        where.append("ts < ?"); args.append(float(f["to"]))


def query_audit(f, limit=100, before_id=None):
    where, args = [], []
    _range(f, where, args)
    for k in ("user_email", "action", "target_type", "outcome"):
        if f.get(k):
            where.append(f"{k} = ?"); args.append(f[k])
    if f.get("q"):
        where.append("(action LIKE ? OR target_name LIKE ? OR target_id LIKE ? OR details LIKE ? OR user_email LIKE ?)")
        args += [f"%{f['q']}%"] * 5
    if before_id:
        where.append("id < ?"); args.append(int(before_id))
    sql = "SELECT * FROM audit" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    with _db() as con:
        rows = [dict(r) for r in con.execute(sql, args + [int(limit)])]
    for r in rows:
        r["details"] = json.loads(r["details"] or "{}")
    return rows


STATUS_CLASSES = {"2xx": "status BETWEEN 200 AND 299", "3xx": "status BETWEEN 300 AND 399",
                  "4xx": "status BETWEEN 400 AND 499", "5xx": "status >= 500", "error": "status IS NULL",
                  "failed": "ok = 0"}


def query_requests(f, limit=100, before_id=None, full=False):
    where, args = [], []
    _range(f, where, args)
    for k in ("run_id", "profile_id", "method", "host", "user_email", "source", "kept", "phase"):
        if f.get(k):
            where.append(f"{k} = ?"); args.append(f[k])
    if f.get("status") in STATUS_CLASSES:
        where.append(STATUS_CLASSES[f["status"]])
    elif f.get("status"):
        try:
            where.append("status = ?"); args.append(int(f["status"]))
        except ValueError:
            pass
    if f.get("path"):
        where.append("path LIKE ?"); args.append(f"%{f['path']}%")
    endpoint = f.get("endpoint")
    if endpoint:
        # Logs include the tenant's API prefix and concrete resource identifiers.
        pattern = re.compile("/".join("[^/]+" if part == "[id]" else re.escape(part)
                                      for part in endpoint.rstrip("/").split("/")) + "/?$")
        where.append("matches_endpoint(path)")
    # time taken, in ms: gt / lt / eq / between
    try:
        a = float(f["dur"]) if f.get("dur") not in (None, "") else None
        b = float(f["dur2"]) if f.get("dur2") not in (None, "") else None
    except ValueError:
        a = b = None
    op = f.get("dur_op")
    if a is not None:
        if op == "gt":
            where.append("duration_ms > ?"); args.append(a)
        elif op == "lt":
            where.append("duration_ms < ?"); args.append(a)
        elif op == "eq":
            where.append("duration_ms >= ? AND duration_ms < ?"); args += [a - 0.5, a + 0.5]
        elif op == "between" and b is not None:
            where.append("duration_ms BETWEEN ? AND ?"); args += [min(a, b), max(a, b)]
    if f.get("q"):
        where.append("(url LIKE ? OR req_body LIKE ? OR resp_body LIKE ? OR error LIKE ? OR interaction_id LIKE ?)")
        args += [f"%{f['q']}%"] * 5
    if before_id:
        where.append("id < ?"); args.append(int(before_id))
    cols = "*" if full else ("id, ts, run_id, profile_id, profile_name, phase, user_email, source, method, url, host, "
                             "path, status, duration_ms, ok, error, kept, interaction_id")
    sql = f"SELECT {cols} FROM requests" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
    with _db() as con:
        if endpoint:
            con.create_function("matches_endpoint", 1, lambda path: bool(pattern.search(path or "")))
        return [dict(r) for r in con.execute(sql, args + [int(limit)])]


def get_request(rid):
    with _db() as con:
        r = con.execute("SELECT * FROM requests WHERE id = ?", (int(rid),)).fetchone()
    if not r:
        return None
    r = dict(r)
    for k in ("req_headers", "resp_headers"):
        r[k] = json.loads(r[k] or "{}")
    return r


def facets():
    """Values for the filter drop-downs."""
    with _db() as con:
        one = lambda sql: [r[0] for r in con.execute(sql) if r[0] not in (None, "")]
        return {"audit_users": one("SELECT DISTINCT user_email FROM audit ORDER BY 1"),
                "audit_actions": one("SELECT DISTINCT action FROM audit ORDER BY 1"),
                "audit_targets": one("SELECT DISTINCT target_type FROM audit ORDER BY 1"),
                "hosts": one("SELECT DISTINCT host FROM requests ORDER BY 1"),
                "runs": [dict(r) for r in con.execute(
                    "SELECT run_id, MAX(profile_name) AS profile_name, MIN(ts) AS ts, COUNT(*) AS n FROM requests "
                    "WHERE run_id IS NOT NULL GROUP BY run_id ORDER BY MIN(ts) DESC LIMIT 100")],
                "request_users": one("SELECT DISTINCT user_email FROM requests ORDER BY 1"),
                "methods": one("SELECT DISTINCT method FROM requests ORDER BY 1")}


def stats():
    with _db() as con:
        a = con.execute("SELECT COUNT(*), MIN(ts) FROM audit").fetchone()
        r = con.execute("SELECT COUNT(*), MIN(ts) FROM requests").fetchone()
    size = os.path.getsize(DB_FILE) if os.path.exists(DB_FILE) else 0
    return {"audit": a[0], "audit_since": a[1], "requests": r[0], "requests_since": r[1], "bytes": size}
