"""Users, roles and one-time-code sign-in for Ozone Attestation.

  ob_app.db   SQLite: users, one-time codes, app settings (SMTP). Lives in the working directory next to the
              other data files (in Docker: /data) and is readable by its owner only.

Roles: admin (everything, including Users) and user (everything except Users).
Each user can have an access period (valid from / until); outside it, sign-in is refused and open sessions end.
The administrator from OB_WEB_USER / OB_WEB_PASSWORD keeps working as a break-glass sign-in with a password.
"""
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
import uuid
from email.message import EmailMessage

DB_FILE = os.getenv("OB_APP_DB", os.path.join(os.getcwd(), "ob_app.db"))
ROLES = ("admin", "user")
ENV_ADMIN = "env-admin"
CODE_TTL = 10 * 60          # a code is valid for 10 minutes
CODE_ATTEMPTS = 5           # wrong guesses before a code is void
RESEND_GAP = 30             # seconds between codes for one address
CODES_PER_HOUR = 6
SMTP_KEYS = ("smtp_host", "smtp_port", "smtp_tls", "smtp_user", "smtp_password", "smtp_from")
SMTP_TLS = ("STARTTLS", "SSL/TLS", "None")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_lock = threading.Lock()
_pepper = None


class UserError(ValueError):
    pass


def _db():
    new = not os.path.exists(DB_FILE)
    con = sqlite3.connect(DB_FILE, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    if new:
        try:
            os.chmod(DB_FILE, 0o600)
        except OSError:
            pass
    return con


def init():
    with _lock, _db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
          id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL COLLATE NOCASE, name TEXT DEFAULT '',
          role TEXT NOT NULL DEFAULT 'user', valid_from REAL, valid_until REAL, disabled INTEGER DEFAULT 0,
          created REAL, created_by TEXT DEFAULT '', last_login REAL, session_version INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS otp (
          email TEXT NOT NULL COLLATE NOCASE, code_hash TEXT NOT NULL, created REAL, expires REAL, attempts INTEGER DEFAULT 0,
          used INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS otp_email ON otp(email);
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        """)


def _secret():
    """A per-installation key for hashing one-time codes, kept in the settings table."""
    global _pepper
    if _pepper:
        return _pepper
    with _db() as con:
        row = con.execute("SELECT value FROM settings WHERE key='otp_pepper'").fetchone()
        if not row:
            con.execute("INSERT OR IGNORE INTO settings VALUES ('otp_pepper', ?)", (secrets.token_hex(32),))
            row = con.execute("SELECT value FROM settings WHERE key='otp_pepper'").fetchone()
    _pepper = row["value"].encode()
    return _pepper


def _code_hash(email, code):
    return hmac.new(_secret(), f"{email.lower()}\0{code}".encode(), hashlib.sha256).hexdigest()


# ----------------------------------------------------------------- users ----
def _row(r):
    return dict(r) if r else None


def status(u, now=None):
    """active | disabled | not_yet | expired"""
    now = now or time.time()
    if u.get("disabled"):
        return "disabled"
    if u.get("valid_from") and now < u["valid_from"]:
        return "not_yet"
    if u.get("valid_until") and now >= u["valid_until"]:
        return "expired"
    return "active"


def public(u):
    if not u:
        return None
    return {k: u.get(k) for k in ("id", "email", "name", "role", "valid_from", "valid_until", "disabled", "created",
                                  "created_by", "last_login")} | {"status": status(u)}


def list_users():
    with _db() as con:
        return [public(dict(r)) for r in con.execute("SELECT * FROM users ORDER BY email")]


def get_user(uid):
    with _db() as con:
        return _row(con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())


def find_user(email):
    with _db() as con:
        return _row(con.execute("SELECT * FROM users WHERE email=?", ((email or "").strip(),)).fetchone())


def _period(values):
    out = {}
    for k in ("valid_from", "valid_until"):
        v = values.get(k)
        out[k] = float(v) if v not in (None, "") else None
    if out["valid_from"] and out["valid_until"] and out["valid_until"] <= out["valid_from"]:
        raise UserError("The access end must be after its start.")
    return out


def admins_left(con, excluding=None):
    rows = con.execute("SELECT * FROM users WHERE role='admin' AND id != ?", (excluding or "",)).fetchall()
    return sum(1 for r in rows if status(dict(r)) == "active")


def create_user(values, by=""):
    email = (values.get("email") or "").strip()
    if not EMAIL_RE.match(email):
        raise UserError("Enter a valid email address.")
    role = values.get("role") or "user"
    if role not in ROLES:
        raise UserError("Choose admin or user.")
    period = _period(values)
    uid = uuid.uuid4().hex[:12]
    with _lock, _db() as con:
        if con.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise UserError("A user with that email already exists.")
        con.execute("INSERT INTO users (id, email, name, role, valid_from, valid_until, disabled, created, created_by) "
                    "VALUES (?,?,?,?,?,?,0,?,?)", (uid, email, (values.get("name") or "").strip(), role,
                                                    period["valid_from"], period["valid_until"], time.time(), by))
    return public(get_user(uid))


def update_user(uid, values, by_uid=""):
    u = get_user(uid)
    if not u:
        raise UserError("Unknown user.")
    new = dict(u)
    if "name" in values:
        new["name"] = (values.get("name") or "").strip()
    if "role" in values:
        if values["role"] not in ROLES:
            raise UserError("Choose admin or user.")
        new["role"] = values["role"]
    if "valid_from" in values or "valid_until" in values:
        new.update(_period({**u, **values}))
    if "disabled" in values:
        new["disabled"] = 1 if values["disabled"] in (True, 1, "1", "true", "Yes") else 0
    with _lock, _db() as con:
        if u["role"] == "admin" and status(u) == "active" and (new["role"] != "admin" or status(new) != "active") \
                and admins_left(con, uid) == 0:
            raise UserError("Keep at least one active admin. Add another admin first.")
        if uid == by_uid and (new["role"] != "admin" or status(new) != "active"):
            raise UserError("You can't remove your own admin access. Ask another admin.")
        bump = any(new[k] != u[k] for k in ("role", "disabled", "valid_from", "valid_until"))
        con.execute("UPDATE users SET name=?, role=?, valid_from=?, valid_until=?, disabled=?, "
                    "session_version=session_version+? WHERE id=?",
                    (new["name"], new["role"], new["valid_from"], new["valid_until"], new["disabled"], int(bump), uid))
    return public(get_user(uid))


def delete_user(uid, by_uid=""):
    u = get_user(uid)
    if not u:
        raise UserError("Unknown user.")
    if uid == by_uid:
        raise UserError("You can't delete your own account.")
    with _lock, _db() as con:
        if u["role"] == "admin" and status(u) == "active" and admins_left(con, uid) == 0:
            raise UserError("Keep at least one active admin.")
        con.execute("DELETE FROM users WHERE id=?", (uid,))
        con.execute("DELETE FROM otp WHERE email=?", (u["email"],))
    return public(u)


def session_ok(uid, version):
    """The signed-in user, or None when the account was removed, changed, disabled or is outside its period."""
    u = get_user(uid)
    if not u or u["session_version"] != version or status(u) != "active":
        return None
    return u


# --------------------------------------------------------- one-time codes ----
def request_code(email):
    """Send a sign-in code. Returns (sent, reason). Never says whether the address has an account."""
    email = (email or "").strip()
    u = find_user(email)
    if not u or status(u) != "active":
        return False, "no_access"
    now = time.time()
    with _lock, _db() as con:
        recent = con.execute("SELECT created FROM otp WHERE email=? AND created > ? ORDER BY created DESC",
                             (email, now - 3600)).fetchall()
        if recent and now - recent[0]["created"] < RESEND_GAP:
            return False, "too_soon"
        if len(recent) >= CODES_PER_HOUR:
            return False, "too_many"
        code = f"{secrets.randbelow(1_000_000):06d}"
        con.execute("UPDATE otp SET used=1 WHERE email=?", (email,))
        con.execute("INSERT INTO otp (email, code_hash, created, expires) VALUES (?,?,?,?)",
                    (email, _code_hash(email, code), now, now + CODE_TTL))
        con.execute("DELETE FROM otp WHERE expires < ?", (now - 86400,))
    send_mail(u["email"], "Your Ozone Attestation sign-in code",
              f"Your sign-in code is {code}\n\nIt works once and expires in {CODE_TTL // 60} minutes.\n"
              "If you didn't try to sign in, ignore this email.")
    return True, "sent"


def verify_code(email, code):
    """The user for a correct, unexpired code (which is then used up), else None."""
    email, code = (email or "").strip(), re.sub(r"\s", "", code or "")
    now = time.time()
    with _lock, _db() as con:
        row = con.execute("SELECT rowid, * FROM otp WHERE email=? AND used=0 AND expires > ? ORDER BY created DESC",
                          (email, now)).fetchone()
        if not row or row["attempts"] >= CODE_ATTEMPTS:
            return None
        if not hmac.compare_digest(row["code_hash"], _code_hash(email, code)):
            con.execute("UPDATE otp SET attempts=attempts+1 WHERE rowid=?", (row["rowid"],))
            return None
        con.execute("UPDATE otp SET used=1 WHERE rowid=?", (row["rowid"],))
    u = find_user(email)
    if not u or status(u) != "active":
        return None
    with _db() as con:
        con.execute("UPDATE users SET last_login=? WHERE id=?", (now, u["id"]))
    return u


# ------------------------------------------------------------------ email ----
def smtp_settings(include_secret=False):
    with _db() as con:
        stored = {r["key"]: r["value"] for r in con.execute("SELECT * FROM settings WHERE key LIKE 'smtp_%'")}
    env = {"smtp_host": os.getenv("OB_SMTP_HOST", ""), "smtp_port": os.getenv("OB_SMTP_PORT", ""),
           "smtp_tls": os.getenv("OB_SMTP_TLS", ""), "smtp_user": os.getenv("OB_SMTP_USER", ""),
           "smtp_password": os.getenv("OB_SMTP_PASSWORD", ""), "smtp_from": os.getenv("OB_SMTP_FROM", "")}
    s = {k: stored.get(k) or env.get(k) or "" for k in SMTP_KEYS}
    s["smtp_tls"] = s["smtp_tls"] if s["smtp_tls"] in SMTP_TLS else "STARTTLS"
    s["smtp_port"] = s["smtp_port"] or {"STARTTLS": "587", "SSL/TLS": "465", "None": "25"}[s["smtp_tls"]]
    if not include_secret:
        s["smtp_password_set"] = bool(s.pop("smtp_password"))
    return s


def save_smtp(values):
    with _lock, _db() as con:
        for k in SMTP_KEYS:
            if k not in values:
                continue
            v = str(values[k] or "").strip()
            if k == "smtp_password" and v == "":
                continue        # empty password field: keep the stored one
            if k == "smtp_tls" and v not in SMTP_TLS:
                raise UserError("Choose STARTTLS, SSL/TLS or None.")
            con.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
        if values.get("smtp_password_clear"):
            con.execute("DELETE FROM settings WHERE key='smtp_password'")
    return smtp_settings()


def email_ready():
    s = smtp_settings()
    return bool(s["smtp_host"] and s["smtp_from"])


def send_mail(to, subject, body):
    s = smtp_settings(include_secret=True)
    if not (s["smtp_host"] and s["smtp_from"]):
        raise UserError("Email isn't set up yet. An admin can set it up under Users → Email.")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s["smtp_from"], to, subject
    msg.set_content(body)
    port = int(s["smtp_port"])
    try:
        if s["smtp_tls"] == "SSL/TLS":
            server = smtplib.SMTP_SSL(s["smtp_host"], port, timeout=20, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(s["smtp_host"], port, timeout=20)
            if s["smtp_tls"] == "STARTTLS":
                server.starttls(context=ssl.create_default_context())
        with server:
            if s["smtp_user"]:
                server.login(s["smtp_user"], s["smtp_password"])
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        raise UserError(f"Couldn't send the email: {e}")
