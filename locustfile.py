"""
Ozone Attestation: performance (Locust) and schema conformance tests for UK Open Banking Read/Write APIs
(v3.1 and v4.0): AIS, PIS and CoF.

Tenants (stable bank configuration):   http://localhost:8089/ob-tenants
Test profiles (load, APIs, tokens):     http://localhost:8089/ob-profiles
Run a test (choose the test profile, Start, follow it live): http://localhost:8089/ob-run
Headless:  locust -f locustfile.py --headless -u 20 -r 2 -t 10m --ob-profile "Peak AIS"
"""
import collections
import itertools
import json
import re
import logging
import os
import random
import threading
import time
import uuid
from datetime import datetime
from urllib.parse import urlencode

from locust import HttpUser, between, constant_throughput, events
from locust.stats import bucket_response_time, calculate_response_time_percentile

import attest_catalogue
import attest_e2e
import attest_fapi
import attest_functional
import attest_integration
import attest_schema
import ob_brand
import ob_core as core
import ob_logs
import ob_web

log = logging.getLogger("openbanking")
ob_logs.init()
ob_logs.install_requests_hook()   # every outgoing call: kept or sampled into the request log
MANUAL, FLOW = core.MANUAL, core.FLOW


# ------------------------------------------------------------- launch options ----
@events.init_command_line_parser.add_listener
def add_options(parser):
    # Shown on Locust's start page by ob_brand (tenant dropdown and rate field), so not in "Custom parameters"
    parser.add_argument("--ob-profile", dest="ob_profile", env_var="OB_PROFILE", default=os.getenv("OB_PROFILE", ""),
                        help="Test profile name or id (default: the first ready profile)", include_in_web_ui=False)
    parser.add_argument("--ob-user-tps", dest="ob_user_tps", env_var="OB_USER_TPS", default=os.getenv("OB_USER_TPS", ""),
                        help="Requests per second per user (default: the tenant's)", include_in_web_ui=False)


@events.init.add_listener
def headless_profile_settings(environment, **_):
    """Headless runs: users, ramp up and run time come from the test profile unless given on the command line."""
    o = environment.parsed_options
    if not o or not getattr(o, "headless", False) or getattr(o, "worker", False):
        return
    try:
        pid = core.resolve_profile((getattr(o, "ob_profile", "") or "").strip() or None)
        p = core.get_profile(pid)
    except KeyError:
        return
    if o.num_users is None and p.get("users"):
        o.num_users = int(float(p["users"]))
    if o.spawn_rate is None and p.get("spawn_rate"):
        o.spawn_rate = float(p["spawn_rate"])
    if not o.run_time:
        try:
            o.run_time = core.run_time_seconds(p.get("run_time"))
        except ValueError as e:
            log.warning("%s Running until stopped.", e)
    if getattr(environment, "runner", None) is not None and not getattr(o, "master", False):
        if p.get("suite_functional") == "Yes" or p.get("suite_fapi") == "Yes" or profile_warmup(p):
            run["deferred_run_time"], o.run_time = o.run_time, None


def profile_warmup(profile):
    if profile.get("suite_performance", "Yes") == "Yes" or profile.get("suite_schema") == "Yes":
        return core.phase_delay_seconds(profile.get("load_warmup_s"))
    return 0


@events.init.add_listener
def add_pages(environment, **_):
    if environment.web_ui is None:
        return
    app = environment.web_ui.app
    _protect(app, environment.web_ui)
    ob_web.register(app, environment, run_state=run)
    ob_brand.register(app)

    @app.before_request
    def start_from_profile():
        """Start: users, ramp up, requests per second, run time and host all come from the chosen test profile."""
        from flask import jsonify, request
        from werkzeug.datastructures import ImmutableMultiDict
        if request.path != "/swarm" or request.method != "POST" or not request.form.get("ob_profile"):
            return None
        fresh_start = request.form.get("ob_start") == "1"
        if fresh_start:
            runner = environment.runner
            pending = (getattr(environment.web_ui, "_swarm_greenlet", None),
                       getattr(runner, "spawning_greenlet", None))
            if (run.get("finishing") or (runner and runner.state in ("spawning", "running", "cleanup", "stopping"))
                    or any(g is not None and not g.dead for g in pending)):
                return jsonify(success=False, message="A test is already running or preparing its report."), 409
        pid = request.form["ob_profile"]
        try:
            overrides = run.get("overrides") or {}
            if fresh_start:   # one-off changes from the Run preview, for this run only
                overrides = core.run_overrides(pid, json.loads(request.form.get("ob_overrides") or "{}"))
            p = {**core.get_profile(pid), **overrides}
            run_cfg = core.get_run(pid, overrides)
        except KeyError:
            if fresh_start:
                return jsonify(success=False, message="The test profile is unavailable."), 404
            return None
        except ValueError as e:
            return jsonify(success=False, message=str(e)), 400
        if fresh_start:
            issues = core.validate_profile(run_cfg)
            if issues:
                return jsonify(success=False, message=" ".join(issues)), 400
        if fresh_start:
            run["overrides"] = overrides
        form = [(k, v) for k, v in request.form.items(multi=True)
                if k not in ("user_count", "spawn_rate", "run_time", "host", "ob_user_tps", "ob_start", "ob_overrides")]
        form += [("user_count", str(int(float(p.get("users") or 1)))), ("spawn_rate", str(p.get("spawn_rate") or 1)),
                 ("host", run_cfg.get("rs_host", "")), ("ob_user_tps", str(p.get("user_tps") or ""))]
        run["deferred_run_time"] = None
        if environment.parsed_options is not None:
            environment.parsed_options.run_time = None
        duration = (p.get("run_time") or "").strip()
        if duration:
            if p.get("suite_functional") == "Yes" or p.get("suite_fapi") == "Yes" or profile_warmup(p):
                try:
                    run["deferred_run_time"] = core.run_time_seconds(duration)
                except ValueError as e:
                    return jsonify(success=False, message=str(e)), 400
            else:
                form.append(("run_time", duration))
        request.form = ImmutableMultiDict(form)   # what Locust's start handler reads
        return None

    @app.before_request
    def live_rate_change():
        """Edit during a run: apply a new requests-per-second value straight away."""
        from flask import request
        if request.path == "/swarm" and request.method == "POST" and cfg.ready:
            tps = (request.form.get("ob_user_tps") or "").strip()
            if tps:
                try:
                    set_rate(float(tps))
                except ValueError:
                    pass


def _protect(app, web_ui):
    """Sign-in for the web UI and API: users with email codes (admin or user role), plus the installation
    administrator from OB_WEB_USER / OB_WEB_PASSWORD as a password sign-in. Users pages are admin-only."""
    import hmac
    import secrets
    from datetime import timedelta
    from pathlib import Path
    from urllib.parse import unquote, urlsplit

    from flask import g, redirect, render_template_string, request, session, url_for

    import ob_users

    ob_users.init()
    user, password = os.getenv("OB_WEB_USER"), os.getenv("OB_WEB_PASSWORD")
    loopback = ("127.0.0.1", "::1", "localhost")
    if not user and not password and (web_ui.host in loopback or os.getenv("OB_BIND") in loopback):
        user, password = "admin", "oxygen"
    configured = bool(user and password)
    app.config.update(
        SECRET_KEY=os.getenv("OB_WEB_SESSION_SECRET") or secrets.token_hex(32),
        SESSION_COOKIE_NAME="ozone_attestation_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(web_ui.tls_cert),
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )
    credential_marker = hmac.new(
        app.secret_key.encode(), (str(user) + "\0" + str(password)).encode(), "sha256"
    ).hexdigest()
    env_admin = {"id": ob_users.ENV_ADMIN, "email": "", "name": user or "Administrator", "role": "admin",
                 "valid_until": None, "builtin": True}

    def matches(username, secret):
        return configured and hmac.compare_digest((username or "").encode(), user.encode()) and (
            hmac.compare_digest((secret or "").encode(), password.encode()))

    def current_user():
        if configured and hmac.compare_digest(session.get("administrator", ""), credential_marker):
            return env_admin
        if session.get("uid"):
            u = ob_users.session_ok(session["uid"], session.get("ver"))
            if u:
                return {**ob_users.public(u), "builtin": False}
            session.clear()
        return None

    def destination(value):
        decoded = unquote(value)
        if not decoded.startswith("/") or decoded.startswith("//") or "\\" in decoded or any(ord(c) < 32 for c in decoded):
            return "/ob-run"
        if decoded.split("?", 1)[0] in ("/ob-login", "/ob-logout"):
            return "/ob-run"
        return value

    def who():
        return {"ip": request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip(),
                "user_agent": request.headers.get("User-Agent", ""), "method": request.method, "path": request.path}

    def start_session(**values):
        session.clear()
        session.permanent = True
        session.update(values)

    @app.route("/ob-health")
    def ob_health():
        return {"ok": True}

    @app.route("/ob-login", methods=["GET", "POST"])
    def ob_login():
        target = destination(request.values.get("next") or "/ob-run")
        if current_user():
            return redirect(target)
        step = "password" if request.values.get("admin") else "email"
        error, note, status = "", "", 200
        email = (request.values.get("email") or session.get("otp_email") or "").strip()
        action = request.form.get("action") if request.method == "POST" else None
        if action == "password":
            step = "password"
            if not configured:
                error, status = "No administrator password is set (OB_WEB_USER and OB_WEB_PASSWORD).", 503
            elif matches(request.form.get("username"), request.form.get("password")):
                start_session(administrator=credential_marker)
                ob_logs.audit("Signed in", user=env_admin, details={"method": "administrator password"}, **who())
                return redirect(target, code=303)
            else:
                error, status = "The username or password is incorrect.", 401
                ob_logs.audit("Sign-in failed", user={"email": request.form.get("username") or ""}, outcome="failed",
                              details={"method": "administrator password"}, **who())
        elif action == "send":
            if not ob_users.EMAIL_RE.match(email):
                error, status = "Enter a valid email address.", 400
            elif not ob_users.email_ready():
                error, status = "Email sign-in isn't set up yet. Ask an administrator.", 503
            else:
                try:
                    ob_users.request_code(email)   # same answer whether or not the address has access
                except ob_users.UserError as e:
                    error, status = str(e), 502
                ob_logs.audit("Sign-in code requested", user={"email": email}, outcome="failed" if error else "ok",
                              details={"error": error} if error else {}, **who())
                if not error:
                    session["otp_email"] = email
                    return redirect(url_for("ob_login", step="code", next=target), code=303)
        elif action == "verify":
            step = "code"
            u = ob_users.verify_code(email, request.form.get("code"))
            if u:
                start_session(uid=u["id"], ver=u["session_version"])
                ob_logs.audit("Signed in", user=u, details={"method": "email code"}, **who())
                return redirect(target, code=303)
            error, status = "That code is wrong or has expired. Check it, or send a new one.", 401
            ob_logs.audit("Sign-in failed", user={"email": email}, outcome="failed", details={"method": "email code"},
                          **who())
        if request.args.get("step") == "code" and session.get("otp_email"):
            step = "code"
        template = Path(__file__).with_name("ob_login.html").read_text(encoding="utf-8")
        return render_template_string(template, error=error, note=note, target=target, configured=configured,
                                      step=step, email=email), status, {"Cache-Control": "no-store"}

    @app.route("/ob-logout", methods=["POST"])
    def ob_logout():
        u = current_user()
        if u:
            ob_logs.audit("Signed out", user=u, **who())
        session.clear()
        return redirect(url_for("ob_login"), code=303)

    @app.route("/ob-api/me")
    def ob_me():
        u = g.user
        return {"ok": True, "user": {k: u.get(k) for k in ("id", "email", "name", "role", "valid_until", "builtin")}}

    @app.before_request
    def require_login():
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            site = request.headers.get("Sec-Fetch-Site")
            origin = request.headers.get("Origin")
            if site in ("same-site", "cross-site") or (not site and origin and urlsplit(origin).netloc != request.host):
                return {"ok": False, "error": "Use Attestation from its own page."}, 403
        if (request.path in ("/ob-health", "/ob-login", "/ob-brand/theme.css", "/ob-brand/mark")
                or request.path.startswith("/ob-brand/design/")):
            return None
        if request.path.startswith("/ob-agents/api/agent/"):
            return None   # agents authenticate with their own token in these routes
        auth = request.authorization
        g.user = current_user()
        if not g.user and auth and auth.type == "basic" and matches(auth.username, auth.password):
            g.user = env_admin
        if g.user:
            if (request.path == "/ob-users" or request.path.startswith("/ob-users/")) and g.user["role"] != "admin":
                if "/api/" in request.path:
                    return {"ok": False, "error": "Only admins can manage users."}, 403
                return redirect("/ob-run")
            return None
        if request.method in ("GET", "HEAD") and "/api/" not in request.path and (
                request.path in ("/", "/ob-run", "/ob-profiles", "/ob-tenants", "/ob-users") or
                request.accept_mimetypes.best == "text/html"):
            return redirect(url_for("ob_login", next=request.full_path.rstrip("?")))
        return {"ok": False, "error": "Sign in to Ozone Attestation."}, 401

    @app.after_request
    def prevent_private_caching(response):
        if response.mimetype in ("text/html", "application/json") and request.path != "/ob-health":
            response.headers["Cache-Control"] = "no-store"
        return response


# ------------------------------------------------------------- live settings ----
class Cfg:
    ready = False
    error = None
    fapi = None


cfg = Cfg()
_lock = threading.Lock()


def set_rate(tps):
    cfg.tps = tps
    cfg.wait = constant_throughput(tps) if tps > 0 else between(1, 3)
    log.info("Requests per second per user: %s", tps if tps > 0 else "random 1-3 s pauses")


def configure(environment):
    o = environment.parsed_options
    pid = core.resolve_profile((getattr(o, "ob_profile", "") or "").strip() or None)
    t = core.get_run(pid, run.get("overrides") if not getattr(o, "headless", False) else None)
    issues = core.validate_profile(t)
    if issues:
        raise ValueError(f"Test profile '{t.get('name')}' isn't ready: " + " ".join(issues))
    c = Cfg()
    c.tid, c.t = pid, t   # tokens are stored per test profile
    c.weights = t.get("weights") or {}
    c.mode = t.get("mode") or "E2E"
    if c.mode == "Integration":
        return configure_integration(environment, c, t)
    c.host = t["rs_host"].rstrip("/")
    c.areas = [a for a in core.AREAS if t.get("test_" + a.lower()) == "Yes"]
    c.paths = {a: core.api_path(t, a) for a in core.AREAS}
    c.eps = {a: set(filter(None, (t.get(a.lower() + "_endpoints") or "").split(","))) for a in core.AREAS}
    mix = {"AIS": t.get("mix_ais"), "PIS": t.get("mix_pis"), "CoF": t.get("mix_cof")}
    c.mix = {a: max(float(mix[a] or 0), 0.0) for a in c.areas} if len(c.areas) > 1 else {c.areas[0]: 1.0}
    if not any(c.mix.values()):
        c.mix = {a: 1.0 for a in c.areas}
    c._rr = {a: 0.0 for a in c.mix}
    c.auth = core.AuthClient(t)
    c.cert, c.verify = c.auth.cert, c.auth.verify
    store = core.tenant_tokens(pid)
    c.flow = {a: t.get(a.lower() + "_source") == FLOW for a in core.AREAS}
    # AIS
    if c.flow["AIS"]:
        c.ais_entries = [e for e in store["ais"] if (e.get("role") or "load") == "load" and core.usable_consent(e)]
    else:
        c.ais_entries = [e for e in core.manual_entries(t, "AIS") if e["role"] == "load"]
    c.ais_cycle = itertools.cycle(c.ais_entries or [None])
    # PIS: each authorised consent is submitted as a payment exactly once; reads are repeatable
    if c.flow["PIS"]:
        pis_entries = [dict(e) for e in store["pis"] if e.get("role") not in (*core.FUNC_ROLES, "manual")
                       and core.usable_consent(e)]
    else:
        pis_entries = [e for e in core.manual_entries(t, "PIS") if e["role"] not in ("func", "manual")]
    for e in pis_entries:
        e.setdefault("ptype", "domestic")
        e.setdefault("role", "payment")
    pis_keys = set(c.eps.get("PIS", []))
    c.pis_types = sorted({k.split(":")[0] for k in pis_keys})
    c.pis = {"to_submit": collections.deque(e for e in pis_entries
                                            if e["role"] == "payment" and f"{e['ptype']}:submit" in pis_keys),
             "authorised": [e for e in pis_entries if e["ptype"] in c.pis_types],
             "used": set(), "payments": [], "pasted_consents": [], "created": collections.deque(maxlen=500),
             "notices": set()}
    once = {e["key"] for e in core.ENDPOINTS["PIS"] if e.get("once")}
    weights = (t.get("weights") or {}).get("PIS", {})
    c.pis_actions = [(k, int(weights.get(k, next(e["weight"] for e in core.ENDPOINTS["PIS"] if e["key"] == k))))
                     for k in core.ENDPOINTS_ORDER["PIS"] if k in pis_keys and k not in once]
    c.pis_actions = [(k, w) for k, w in c.pis_actions if w > 0]
    n = len(c.pis["to_submit"])
    run_s = getattr(environment.parsed_options, "run_time", None) if environment.parsed_options else None
    run_s = run.get("deferred_run_time") or run_s
    window = (run_s * 0.9) if run_s else 60.0       # spread over the run (or the first minute)
    c.pis["asap"] = (t.get("pis_submit_mode") or "At the start").startswith("At the start")
    c.pis["interval"] = window / n if n else None
    # Consents whose payment was sent outside the tool: their payments and consents are read as the load
    for ptype, payment_id, consent_id in core.pis_paid(t, pid):
        if ptype in c.pis_types:
            c.pis["payments"].append((ptype, payment_id))
            if consent_id:
                c.pis["pasted_consents"].append((ptype, consent_id))
    for ptype in c.pis_types:      # reads of payments that this run never submits
        reads = [k for k in pis_keys if k.startswith(ptype + ":") and k.split(":")[1] in
                 ("payment-get", "payment-details", "report-file")]
        if reads and f"{ptype}:submit" not in pis_keys:
            if any(pt == ptype for pt, _ in c.pis["payments"]):
                continue
            c.pis["notices_due"] = c.pis.get("notices_due", []) + [
                f"PIS: {core.PAYMENT_TYPES[ptype]['short']} payment reads are ticked but payment submission isn't, so "
                "there are no payments to read. Make the payment first (PIS tokens → ••• → Submit "
                "payment now, or Paste payment ID), tick the submission, or untick the reads."]
    c.pis["next_due"] = time.time() + (c.pis["interval"] / 2 if n else 0)
    # CoF: authorised consents are reusable
    if c.flow["CoF"]:
        c.cof_entries = [e for e in store["cof"] if core.usable_consent(e)]
    else:
        c.cof_entries = core.manual_entries(t, "CoF")
    c.cof_cycle = itertools.cycle(c.cof_entries or [None])
    tps_raw = (getattr(o, "ob_user_tps", "") or "").strip() or t.get("user_tps") or "0"
    # Attestation suites in this run
    c.suites = [s for s, on in (("performance", t.get("suite_performance", "Yes") == "Yes"),
                                ("schema", t.get("suite_schema") == "Yes")) if on]
    c.schema = None
    if "schema" in c.suites:
        mode = "every" if (t.get("schema_mode") or "").startswith("Every") else "sampled"
        c.schema = attest_schema.SchemaRecorder(attest_schema.SchemaChecker(t.get("version"), c.paths), mode, c.areas,
                                                exclude=attest_catalogue.exclusions(t))
    c.functional = None
    if t.get("suite_functional") == "Yes":
        c.suites.insert(0, "functional")
        c.functional = attest_e2e.E2ERun(t, pid, c.areas, {
            "negative": t.get("func_negative", "Yes") == "Yes", "business": t.get("func_business", "Yes") == "Yes",
            "optional": t.get("func_optional", "Yes") == "Yes",
            "exclude": attest_catalogue.suite_exclusions(t, "functional")})
    c.fapi = None
    if t.get("suite_fapi") == "Yes":
        c.suites.insert(0, "fapi")
        c.fapi = attest_fapi.FapiRun(t, pid, c.areas, {"negative": True,
                                                       "exclude": attest_catalogue.suite_exclusions(t, "fapi")})
    c.load = any(x in c.suites for x in ("performance", "schema"))
    c.ready = True
    return c, float(tps_raw)


def configure_integration(environment, c, t):
    """Integration mode: the bank's Ozone Connect, called directly the way Ozone calls it."""
    o = environment.parsed_options
    c.integration = attest_integration.Runtime(t)
    c.host = c.integration.host
    c.areas = [a for a in core.INTEGRATION_AREAS if t.get("test_" + a.lower()) == "Yes"]
    c.eps = {a: set(filter(None, (t.get(a.lower() + "_endpoints") or "").split(","))) for a in core.AREAS}
    mix = {"AIS": t.get("mix_ais"), "PIS": t.get("mix_pis")}
    c.mix = {a: max(float(mix[a] or 0), 0.0) for a in c.areas} if len(c.areas) > 1 else {c.areas[0]: 1.0}
    if not any(c.mix.values()):
        c.mix = {a: 1.0 for a in c.areas}
    c._rr = {a: 0.0 for a in c.mix}
    c.cert, c.verify = c.integration.auth.cert, c.integration.auth.verify
    c.paths = {a: c.integration.paths[a] for a in c.areas}
    c.suites = [s for s, on in (("performance", t.get("suite_performance", "Yes") == "Yes"),
                                ("schema", t.get("suite_schema") == "Yes")) if on]
    c.schema = None
    if "schema" in c.suites:
        mode = "every" if (t.get("schema_mode") or "").startswith("Every") else "sampled"
        c.schema = attest_schema.SchemaRecorder(attest_integration.schema_checker(t, c.areas), mode, c.areas,
                                                exclude=attest_catalogue.exclusions(t))
    c.functional, c.fapi = None, None
    if t.get("suite_functional") == "Yes":
        c.suites.insert(0, "functional")
        eps = [k for a in c.areas for k in c.eps.get(a, ()) if k.startswith("oc-")]
        c.functional = attest_functional.FunctionalRun(t, c.areas, eps, {
            "negative": t.get("func_negative", "Yes") == "Yes", "business": t.get("func_business", "Yes") == "Yes",
            "optional": t.get("func_optional", "Yes") == "Yes",
            "exclude": attest_catalogue.suite_exclusions(t, "functional")})
    c.load = any(x in c.suites for x in ("performance", "schema"))
    tps_raw = (getattr(o, "ob_user_tps", "") or "").strip() or t.get("user_tps") or "0"
    c.ready = True
    return c, float(tps_raw)


@events.request.add_listener
def validate_schema(request_type, name, response=None, response_time=None, **_):
    """Schema conformance: runs after Locust has timed the request, so response times are not affected."""
    rec = getattr(cfg, "schema", None)
    if rec is None or response is None or request_type not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return
    req = getattr(response, "request", None)
    if req is None or getattr(response, "status_code", 0) in (0, None):
        return
    rec.record(request_type, req.path_url, response, name, elapsed_ms=response_time)


@events.test_start.add_listener
def on_test_start(environment, **_):
    global cfg
    try:
        cfg, tps = configure(environment)
        cfg.warmup_s = profile_warmup(cfg.t)
        cfg.functional_delay_s = (core.phase_delay_seconds(cfg.t.get("functional_delay_s"))
                                  if cfg.functional is not None else 0)
        cfg.measurement_started = None
        cfg.measurement_ready = gevent.event.Event() if cfg.warmup_s else None
        if (cfg.warmup_s or cfg.functional_delay_s) and not isinstance(environment.runner, LocalRunner):
            raise ValueError("Warm-up and functional start delays require a local Locust runner.")
        set_rate(tps)
        if environment.host != cfg.host:
            environment.host = cfg.host
        log.info("Test profile '%s' | %s | UK OB v%s | API %s | mix %s", cfg.t.get("name"), ", ".join(cfg.areas),
                 cfg.t.get("version"), cfg.host, {a: round(w, 2) for a, w in cfg.mix.items()})
    except Exception as e:  # noqa: BLE001
        cfg = Cfg()
        cfg.error = str(e)
        log.error("Settings problem: %s", e)


def next_role():
    """Smooth weighted round-robin: users follow the tenant's AIS/PIS/CoF mix evenly."""
    with _lock:
        total = sum(cfg.mix.values())
        for a, w in cfg.mix.items():
            cfg._rr[a] += w
        role = max(cfg._rr, key=cfg._rr.get)
        cfg._rr[role] -= total
        return role


def report_config_problem(user, message):
    user.environment.events.request.fire(request_type="CONFIG", name=message, response_time=0,
                                         response_length=0, exception=Exception(message), context={})
    log.error(message)
    user.disabled = True


def refresh_entry(entry, failed_token, kind):
    """Renew a user token with its refresh token (consent flow). Returns the token to use, or None."""
    if not entry.get("refresh_token"):
        return None
    with _lock:
        if entry["access_token"] != failed_token:
            return entry["access_token"]  # another user already renewed it
        if entry.get("_renew_failed") == failed_token:
            return None  # already tried for this token: don't hammer the token endpoint
        started = time.perf_counter()
        try:
            t = cfg.auth.refresh(entry["refresh_token"])
            events.request.fire(request_type="AUTH", name="Token renewal (refresh_token)",
                                response_time=(time.perf_counter() - started) * 1000, response_length=0,
                                exception=None, context={})
        except core.FlowError as e:
            events.request.fire(request_type="AUTH", name="Token renewal (refresh_token)",
                                response_time=(time.perf_counter() - started) * 1000, response_length=0,
                                exception=e, context={})
            entry["_renew_failed"] = failed_token
            log.error("Token renewal failed for %s consent %s: %s. Authorise a new consent on the Tenants page.",
                      kind.upper(), entry.get("consent_id"), e)
            return None
        entry.update(access_token=t["access_token"], refresh_token=t.get("refresh_token") or entry["refresh_token"],
                     expires_at=t["expires_at"])
        if kind in ("ais", "cof"):
            def persist(store):
                for e in core._tok(store, cfg.tid)[kind]:
                    if e["consent_id"] == entry["consent_id"]:
                        e.update(access_token=entry["access_token"], refresh_token=entry["refresh_token"],
                                 expires_at=entry["expires_at"])
            core.update_tokens(persist)
        log.info("Renewed token for %s consent %s", kind.upper(), entry.get("consent_id"))
        return entry["access_token"]


def _idle(user):
    pass


class MeasuredRequests:
    """Forward only HTTP requests that began during the measured load phase."""
    def __init__(self, event, config):
        self.event = event
        self.config = config

    def fire(self, **request):
        started = self.config.measurement_started
        if started is not None and request["start_time"] >= started:
            self.event.fire(**request)
        else:
            conns = _conn_log.pop(gevent.getcurrent(), [])
            if is_api_request(request["request_type"], request["name"]):
                record_live_completion(request.get("exception") is not None)
                if started is None and run.get("phase") == "warmup":
                    record_warmup_response(request.get("response"), request["response_time"], conns, request["start_time"])


class OpenBankingUser(HttpUser):
    """One simulated TPP user; becomes an AIS, PIS or CoF user following the tenant's mix."""
    tasks = [_idle]
    disabled = False

    def wait_time(self):
        if self.disabled or not cfg.ready:
            return 3600
        return cfg.wait(self)

    def on_start(self):
        self.entry, self.account_ids, self.role, self.created = None, [], None, collections.deque(maxlen=50)
        if cfg.error:
            return report_config_problem(self, f"Settings problem: {cfg.error}")
        self.client.base_url = cfg.host
        if cfg.warmup_s:
            self.client.request_event = MeasuredRequests(self.client.request_event, cfg)
        self.client.cert, self.client.verify = cfg.cert, cfg.verify
        self.role = next_role()
        done = getattr(cfg, "func_done", None)
        if done is not None:
            done.wait()                     # functional cases first, then the load
        if not getattr(cfg, "load", True):
            self.disabled = True            # functional conformance only: no load
            self.tasks = [lambda u: None]
            return
        if getattr(cfg, "integration", None) is not None:
            self.tasks = cfg.integration.tasks(self.role, cfg.eps[self.role], cfg.weights.get(self.role))
            if not self.tasks:
                return report_config_problem(self, f"{self.role}: no Ozone Connect APIs with a weight above 0")
            return
        cls, eps = type(self), cfg.eps[self.role]
        wt = lambda key, default: int((cfg.weights.get(self.role) or {}).get(key, default))
        tasks = []
        if self.role == "AIS":
            with _lock:
                self.entry = next(cfg.ais_cycle)
            self.load_accounts()
            for e in core.ENDPOINTS["AIS"]:
                if e["key"] not in eps:
                    continue
                fn = {"accounts": cls.ais_accounts, "consent-create": cls.ais_consent_create,
                      "consent-get": cls.ais_consent_get, "consent-delete": cls.ais_consent_delete}.get(e["key"])
                if fn is None:
                    fn = (lambda key: (lambda u: u.ais_resource(key)))(e["key"])
                tasks += [fn] * wt(e["key"], e["weight"])
        elif self.role == "PIS":
            tasks = [cls.pis_tick]       # one-time submissions when due, otherwise a weighted repeatable call
        else:
            with _lock:
                self.entry = next(cfg.cof_cycle)
            fns = {"consent-create": cls.cof_consent_create, "consent-get": cls.cof_consent_get,
                   "consent-delete": cls.cof_consent_delete, "confirm": cls.cof_confirm}
            for e in core.ENDPOINTS["CoF"]:
                if e["key"] in eps:
                    tasks += [fns[e["key"]]] * wt(e["key"], e["weight"])
        if not tasks:
            return report_config_problem(self, f"{self.role}: no APIs with a weight above 0 in this test profile")
        self.tasks = tasks

    # --------------------------------------------------------------- helpers ----
    def wait_for_measurement(self):
        ready = getattr(cfg, "measurement_ready", None)
        if ready is not None:
            ready.wait()

    @staticmethod
    def headers(token, extra=None):
        return {k: v for k, v in core.api_headers(cfg.t, token, extra).items() if v}

    @staticmethod
    def token_expired(r):
        """401, or a 403 whose error says the token expired (Ozone answers an expired token with 403
        UK.OBIE.Header.Invalid "token_expired")."""
        if r.status_code == 401:
            return True
        return r.status_code == 403 and bool(re.search(r"token[ _]?(has )?expired|expired[ _]token", r.text[:600], re.I))

    def call(self, method, path, token, name, body=None, expect=(200,), sign=False, renew=None, raw=False,
             file=None):
        """One request; `renew` gets a fresh token after an expired-token answer (one retry). raw: don't expect JSON back.
        file: {"content": bytes, "type": content type} to send a payment file instead of JSON."""
        if method not in ("GET", "HEAD", "OPTIONS"):
            self.wait_for_measurement()
        extra, data = {}, None
        if body is not None or file is not None:
            data = file["content"] if file is not None else core.body_bytes(body)
            extra = {"Content-Type": file["type"] if file is not None else "application/json",
                     "x-idempotency-key": uuid.uuid4().hex}
            if sign and (sig := core.jws_signature(cfg.t, data)):
                extra["x-jws-signature"] = sig
        for attempt in (1, 2):
            expired = False
            with self.client.request(method, path, data=data, headers=self.headers(token, extra),
                                     name=name, catch_response=True) as r:
                if attempt == 1 and renew and self.token_expired(r):
                    # timed separately: renew after this request's timer stops, then retry
                    expired = True
                    r.success()
                    r.request_meta["name"] = name + " (token expired)"
                if expired:
                    pass
                elif r.status_code == 401:
                    r.failure("401: token expired or invalid")
                    return None
                elif r.status_code not in expect:
                    r.failure(f"{r.status_code}: {r.text[:300]}")
                    return None
                elif not r.content:
                    return {}
                elif raw:
                    return {"_raw": len(r.content)}
                else:
                    try:
                        return r.json()
                    except ValueError:
                        r.failure("Response is not JSON")
                        return None
            if expired:
                new = renew()
                if not new:
                    self.environment.events.request.fire(
                        request_type="AUTH", name=name + " (token could not be renewed)", response_time=0,
                        response_length=0, exception=Exception("401 and the token could not be renewed"), context={})
                    return None
                token = new

    def cc_call(self, area, method, path, name, body=None, expect=(200,), sign=False, raw=False, file=None):
        """Call with a client-credentials token, fetched from the tenant's token endpoint and renewed by the tool."""
        try:
            token = cfg.auth.client_credentials(core.SCOPE[area])
        except core.FlowError as e:
            self.environment.events.request.fire(request_type="AUTH", name=f"client credentials ({core.SCOPE[area]})",
                                                 response_time=0, response_length=0, exception=e, context={})
            return None
        if not token:
            self.environment.events.request.fire(request_type="CONFIG", name=f"{area}: client-credentials token is empty",
                                                 response_time=0, response_length=0,
                                                 exception=Exception("Add it on the Tenants page"), context={})
            return None

        def renew():
            cfg.auth._cc.pop(core.SCOPE[area], None)
            return cfg.auth.client_credentials(core.SCOPE[area])
        return self.call(method, f"{cfg.paths[area]}{path}", token, name, body, expect, sign, renew, raw, file)

    def user_call(self, area, kind, method, path, name, body=None, expect=(200,), sign=False):
        if not self.entry:
            return None
        token = self.entry["access_token"]
        renew = (lambda: refresh_entry(self.entry, token, kind)) if cfg.flow[area] else None
        return self.call(method, f"{cfg.paths[area]}{path}", token, name, body, expect, sign, renew)

    # ------------------------------------------------------------------- AIS ----
    def load_accounts(self):
        body = self.user_call("AIS", "ais", "GET", "/accounts", "GET /accounts")
        if body:
            self.account_ids = [a["AccountId"] for a in body.get("Data", {}).get("Account", [])]

    def ais_accounts(self):
        self.load_accounts()

    def ais_resource(self, key):
        if key.startswith("bulk-"):
            ep = key[5:]
            return self.user_call("AIS", "ais", "GET", f"/{ep}" + self.tx_query(ep), f"GET /{ep}")
        if not self.account_ids:
            return
        acc = random.choice(self.account_ids)
        if key == "account":
            return self.user_call("AIS", "ais", "GET", f"/accounts/{acc}", "GET /accounts/[id]")
        return self.user_call("AIS", "ais", "GET", f"/accounts/{acc}/{key}" + self.tx_query(key), f"GET /accounts/[id]/{key}")

    @staticmethod
    def tx_query(resource):
        params = core.ais_tx_params(cfg.t) if resource == "transactions" else {}
        return "?" + urlencode(params) if params else ""

    def _consent_create(self, area, resource, body, sign=False):
        res = self.cc_call(area, "POST", f"/{resource}", f"POST /{resource}", body, expect=(201,), sign=sign)
        cid = (res or {}).get("Data", {}).get("ConsentId")
        if cid:
            self.created.append(cid)

    def _consent_get(self, area, resource):
        if self.created:
            self.cc_call(area, "GET", f"/{resource}/{self.created[-1]}", f"GET /{resource}/[id]")

    def _consent_delete(self, area, resource):
        if self.created:
            cid = self.created.popleft()
            self.cc_call(area, "DELETE", f"/{resource}/{cid}", f"DELETE /{resource}/[id]", expect=(204, 200))

    def ais_consent_create(self):
        self._consent_create("AIS", "account-access-consents", core.account_consent_body(cfg.t))

    def ais_consent_get(self):
        self._consent_get("AIS", "account-access-consents")

    def ais_consent_delete(self):
        self._consent_delete("AIS", "account-access-consents")

    # ------------------------------------------------------------------- PIS ----
    def pis_notice(self, message):
        """Tell the user once why PIS has nothing to do, instead of going quiet."""
        if message in cfg.pis["notices"]:
            return
        cfg.pis["notices"].add(message)
        timeline.setdefault("notices", []).append([int(time.time()), message])
        log.warning(message)      # shown in Locust's Logs tab and in the report's notes

    def pis_tick(self):
        P = cfg.pis
        for message in P.pop("notices_due", []):
            self.pis_notice(message)
        item = None
        with _lock:
            measuring = not cfg.warmup_s or cfg.measurement_started is not None
            if measuring and P["to_submit"] and P["asap"]:            # stress: all payments first, as fast as the load allows
                item = P["to_submit"].popleft()
            elif measuring and P["to_submit"] and P["interval"] and time.time() >= P["next_due"]:
                item = P["to_submit"].popleft()
                P["next_due"] += P["interval"]
        if item:
            return self.pis_submit(item)
        ready = [(k, w) for k, w in cfg.pis_actions if self.pis_can(k)]
        if not ready:
            if not measuring:
                self.wait_for_measurement()
                return
            if P["to_submit"]:
                self.pis_notice("PIS: waiting for the next payment submission; none of the ticked repeatable calls can "
                                "run before payments exist. Tick consent reads or funds checks to keep the load going.")
            elif not cfg.pis_actions:
                self.pis_notice(f"PIS: all {len(P['authorised'])} authorised payment consents have been submitted and no "
                                "repeatable calls are ticked. Authorise more consents or tick repeatable calls.")
            else:
                self.pis_notice("PIS: none of the ticked calls can run: they need authorised consents or submitted "
                                "payments. Authorise consents in the test profile (PIS tokens).")
            gevent.sleep(0.5)
            return None
        key = random.choices([k for k, _ in ready], [w for _, w in ready])[0]
        return self.pis_do(key)

    def _pis_unused(self, ptype):
        """Consents a funds check may use: those kept for checks, and payment consents not submitted yet."""
        return [e for e in cfg.pis["authorised"] if e["ptype"] == ptype and e["consent_id"] not in cfg.pis["used"]]

    def _pis_consents(self, ptype):
        return ([e["consent_id"] for e in cfg.pis["authorised"] if e["ptype"] == ptype] +
                [cid for t, cid in cfg.pis["created"] if t == ptype] +
                [cid for t, cid in cfg.pis["pasted_consents"] if t == ptype])

    def pis_can(self, key):
        ptype, what = key.split(":", 1)
        if what == "consent-create":
            return True
        if what in ("consent-get", "file-get"):
            return bool(self._pis_consents(ptype))
        if what == "funds-check":
            return bool(self._pis_unused(ptype))
        if what in ("payment-get", "payment-details", "report-file"):
            return any(t == ptype for t, _ in cfg.pis["payments"])
        return False

    def pis_do(self, key):
        ptype, what = key.split(":", 1)
        p = core.PAYMENT_TYPES[ptype]
        if what == "consent-create":
            body, file = core.payment_consent_body_for(cfg.t, ptype)
            res = self.cc_call("PIS", "POST", f"/{p['consent']}", f"POST /{p['consent']}", body, expect=(201,), sign=True)
            cid = (res or {}).get("Data", {}).get("ConsentId")
            if cid and file:
                self.cc_call("PIS", "POST", f"/{p['consent']}/{cid}/file", f"POST /{p['consent']}/[id]/file",
                             expect=(200, 201, 204), sign=True, raw=True, file=file)
            if cid:
                cfg.pis["created"].append((ptype, cid))
        elif what == "consent-get":
            cid = random.choice(self._pis_consents(ptype))
            self.cc_call("PIS", "GET", f"/{p['consent']}/{cid}", f"GET /{p['consent']}/[id]")
        elif what == "file-get":
            cid = random.choice(self._pis_consents(ptype))
            self.cc_call("PIS", "GET", f"/{p['consent']}/{cid}/file", f"GET /{p['consent']}/[id]/file", raw=True)
        elif what == "funds-check":
            e = random.choice(self._pis_unused(ptype))
            renew = (lambda: refresh_entry(e, e["access_token"], "pis")) if cfg.flow["PIS"] else None
            self.call("GET", f"{cfg.paths['PIS']}/{p['consent']}/{e['consent_id']}/funds-confirmation", e["access_token"],
                      f"GET /{p['consent']}/[id]/funds-confirmation", renew=renew)
        else:
            pid = random.choice([i for t, i in cfg.pis["payments"] if t == ptype])
            suffix = {"payment-get": "", "payment-details": "/payment-details", "report-file": "/report-file"}[what]
            self.cc_call("PIS", "GET", f"/{p['payment']}/{pid}{suffix}", f"GET /{p['payment']}/[id]{suffix}",
                         raw=(what == "report-file"))

    def pis_submit(self, item):
        """Submit one authorised consent as its payment: the only call that uses the consent up."""
        ptype, cid = item["ptype"], item["consent_id"]
        p = core.PAYMENT_TYPES[ptype]
        cfg.pis["used"].add(cid)
        def consume(store):
            core.mark_consent_used(store, cfg.tid, "pis", cid)
            if cfg.flow["PIS"]:
                bucket = core._tok(store, cfg.tid)
                bucket["pis"] = [e for e in bucket["pis"] if e["consent_id"] != cid]

        core.update_tokens(consume)
        if cfg.flow["PIS"]:
            if item.get("expires_at", 1e18) - 10 < time.time():
                refresh_entry(item, item["access_token"], "pis")
        renew = (lambda: refresh_entry(item, item["access_token"], "pis")) if cfg.flow["PIS"] else None
        if item.get("initiation"):     # created by this tool: payment details were kept with the consent
            initiation, risk = item["initiation"], item.get("risk", {})
        else:                          # pasted consent: the details have to be read from the financial institution
            consent = self.cc_call("PIS", "GET", f"/{p['consent']}/{cid}", f"GET /{p['consent']}/[id] (read before submitting)")
            if not consent or "Initiation" not in consent.get("Data", {}):
                return None
            initiation, risk = consent["Data"]["Initiation"], consent.get("Risk", {})
        body = {"Data": {"ConsentId": cid, "Initiation": initiation}, "Risk": risk}
        res = self.call("POST", f"{cfg.paths['PIS']}/{p['payment']}", item["access_token"], f"POST /{p['payment']}",
                        body, expect=(201,), sign=True, renew=renew)
        pid = (res or {}).get("Data", {}).get(p["id"])
        if pid:
            cfg.pis["payments"].append((ptype, pid))

    # ------------------------------------------------------------------- CoF ----
    def cof_consent_create(self):
        self._consent_create("CoF", "funds-confirmation-consents", core.cof_consent_body(cfg.t))

    def cof_consent_get(self):
        self._consent_get("CoF", "funds-confirmation-consents")

    def cof_consent_delete(self):
        self._consent_delete("CoF", "funds-confirmation-consents")

    def cof_confirm(self):
        if not self.entry:
            return
        self.user_call("CoF", "cof", "POST", "/funds-confirmations", "POST /funds-confirmations",
                       core.funds_confirmation_body(cfg.t, self.entry["consent_id"]), expect=(201, 200))


# ------------------------------------------------------ reports in the web UI ----
# Every run is saved to results/<date_time>/ when it ends, with the quick report.
# The Download Data tab gets links to the quick report, summary and exemption report.
import csv as _csv
import importlib.util
import subprocess
import sys

import gevent
import gevent.event
from flask import Response, send_file
from locust.runners import LocalRunner, WorkerRunner
from locust.stats import PERCENTILES_TO_REPORT, StatsCSV

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(os.getcwd(), "results")
EXEMPTION_CONFIG = os.getenv("OB_EXEMPTION_CONFIG", os.path.join(os.getcwd(), "exemption_config.yaml"))
HAS_PDF = importlib.util.find_spec("playwright") is not None
run = {"dir": None, "history": [], "sampler": None}


def _log_context():
    """What the request log stores with calls made by a run."""
    if not run.get("dir") or not run.get("started") or run.get("ended"):
        return {}
    return {"run_id": os.path.basename(run["dir"]), "profile_id": getattr(cfg, "tid", None),
            "profile_name": (getattr(cfg, "t", None) or {}).get("profile_name"), "phase": run.get("phase") or "run",
            "user": run.get("started_by") or "", "slow_ms": _slow_ms()}


def slow_calls(limit=15):
    """Endpoints with successful calls slower than the response-time benchmark, most often first."""
    return sorted(timeline.get("slow", {}).values(), key=lambda x: -x["count"])[:limit]


def _slow_ms():
    """Calls slower than the profile's response-time benchmark are always logged."""
    t = getattr(cfg, "t", None) or {}
    if run.get("slow_ms_for") is not t:
        try:
            run["slow_ms"] = float(core.profile_benchmark_limits(t)["benchmark_avg_ms"])
        except Exception:  # noqa: BLE001
            run["slow_ms"] = float(core.BENCHMARK_AVG_MS)
        run["slow_ms_for"] = t
    return run["slow_ms"]


ob_logs.run_context = _log_context
# Per-second detail for the report: requests, errors by status code and per-endpoint timings (API calls only)
timeline = {"secs": {}, "errors": {}, "phases": {}, "rtt": [], "slow": {}}

# Connection setup (DNS + TCP, then TLS) is timed inside urllib3 and attributed to the request that opened it.
_conn_log = {}   # greenlet -> [(started_epoch, tcp_ms, tls_ms), ...]


def _patch_connection_timing():
    try:
        import urllib3.connection as uc
    except ImportError:
        return
    if getattr(uc.HTTPSConnection, "_ob_timed", False) or not hasattr(uc.HTTPConnection, "_new_conn"):
        return
    orig_new, orig_connect = uc.HTTPConnection._new_conn, uc.HTTPSConnection.connect

    def new_conn(self):
        t = time.perf_counter()
        try:
            return orig_new(self)
        finally:
            self._ob_tcp_ms = (time.perf_counter() - t) * 1000

    def connect(self):
        started, t = time.time(), time.perf_counter()
        self._ob_tcp_ms = None
        result = orig_connect(self)
        total = (time.perf_counter() - t) * 1000
        tcp = self._ob_tcp_ms if self._ob_tcp_ms is not None else total
        _conn_log.setdefault(gevent.getcurrent(), []).append((started, tcp, max(0.0, total - tcp)))
        return result
    uc.HTTPConnection._new_conn, uc.HTTPSConnection.connect = new_conn, connect
    uc.HTTPSConnection._ob_timed = True


_patch_connection_timing()


def _error_message(exception):
    text = str(exception)
    m = re.match(r"^\w+\((['\"])(.*)\1\)$", text, re.S)   # CatchResponseError('503: ...') -> 503: ...
    return (m.group(2) if m else text)[:240]


LIVE_RPS_WINDOW = 3
_live_completions = collections.deque()


def is_api_request(request_type, name):
    return request_type not in ("AUTH", "CONFIG") and not name.endswith(("(token expired)", "(token renewed)"))


def prune_live_completions(bucket):
    while _live_completions and _live_completions[0][0] <= bucket - LIVE_RPS_WINDOW * 10:
        _live_completions.popleft()


def record_live_completion(failed=False):
    bucket = int(time.time() * 10)
    prune_live_completions(bucket)
    if _live_completions and _live_completions[-1][0] == bucket:
        _live_completions[-1][1] += 1
        _live_completions[-1][2] += int(failed)
    else:
        _live_completions.append([bucket, 1, int(failed)])


def live_rps(now, failures=False):
    """API requests (or failures) completed per second over the last LIVE_RPS_WINDOW seconds: the live
    counter and the throughput chart both show this, so they always agree."""
    started = run.get("warmup_started") or run.get("load_started")
    if started is None:
        return 0.0
    prune_live_completions(int(now * 10))
    elapsed = min(LIVE_RPS_WINDOW, max(1, now - started))
    return round(sum(row[2 if failures else 1] for row in _live_completions) / elapsed, 2)


def warmup_second():
    return run["warmup_samples"].setdefault(int(time.time()), {
        "users": None, "n": 0, "codes": {}, "latency": collections.Counter(), "wait_n": 0, "wait_ms": 0.0,
    })


def record_warmup_response(response, response_time, conns, start_time):
    sample = warmup_second()
    sample["n"] += 1
    sample["latency"][bucket_response_time(response_time)] += 1
    code = getattr(response, "status_code", 0) or 0
    if 400 <= code <= 599:
        code = str(code)
        sample["codes"][code] = sample["codes"].get(code, 0) + 1
    elapsed = getattr(response, "elapsed", None)
    if code and elapsed is not None:
        setup = sum(tcp + tls for ts, tcp, tls in conns if ts >= start_time - 0.05)
        sample["wait_ms"] += max(0.0, elapsed.total_seconds() * 1000 - setup)
        sample["wait_n"] += 1


def _sample_warmup(environment):
    while True:
        warmup_second()["users"] = environment.runner.user_count
        gevent.sleep(1)


def warmup_dashboard(now):
    started = run.get("warmup_started")
    if started is None:
        return None
    end = run.get("warmup_ended") or min(now, run.get("phase_deadline") or now)
    requests, http, seconds = [], [], []
    users = 0
    rolling = collections.deque()
    histogram = collections.Counter()
    for sec, sample in sorted(run["warmup_samples"].items()):
        if sec >= end:
            break
        if sample["users"] is not None:
            users = sample["users"]
        ts = max(started, sec)
        count, codes = sample["n"], sample["codes"]
        while rolling and rolling[0][0] <= sec - 10:
            _, old = rolling.popleft()
            histogram.subtract(old)
        rolling.append((sec, sample["latency"]))
        histogram.update(sample["latency"])
        active = +histogram
        total = sum(active.values())
        percentiles = [calculate_response_time_percentile(active, total, p) if total else None
                       for p in (0.5, 0.95, 0.99)]
        # The first and last buckets may cover a fraction of a second.
        span = min(end, sec + 1) - ts
        rate = round(count / span, 2) if span >= 0.25 and (count or sec + 1 <= end) else None
        requests.append([ts, users, rate, None, *percentiles])
        if count:
            rates = [100 * sum(n for code, n in codes.items() if code.startswith(prefix)) / count
                     for prefix in ("5", "4")]
            http.append([ts, None, None, *rates])
        seconds.append([ts, count, codes, {}, [sample["wait_n"], sample["wait_ms"]]])
    timing = core.dashboard_timing({"secs": seconds, "rtt": [
        [max(started, ts), ms] for ts, ms in run["warmup_rtt"] if ts < end]})
    return {"start": started, "end": end, "requests": requests, "http": http, "network": timing["history"]}


@events.request.add_listener
def record_timeline(request_type, name, response_time, response_length, response=None, context=None,
                    exception=None, **_):
    conns = _conn_log.pop(gevent.getcurrent(), [])
    if not run["dir"] or not is_api_request(request_type, name):
        return
    record_live_completion(exception is not None)
    sec = int(time.time())
    b = timeline["secs"].setdefault(sec, {"n": 0, "codes": {}, "ep": {}})
    b["n"] += 1
    ep = b["ep"].setdefault(name, [0, 0.0])
    ep[0] += 1
    ep[1] += float(response_time or 0)
    _record_phases(name, response_time, response, exception, conns, _.get("start_time"))
    code = int(getattr(response, "status_code", 0) or 0)
    if exception is not None or 400 <= code <= 599:
        key = str(code) if code else "no reply"
        b["codes"][key] = b["codes"].get(key, 0) + 1
        e = timeline["errors"].setdefault(key, {"count": 0, "first": sec, "last": sec, "endpoints": {},
                                                "example": _error_message(exception) if exception is not None else f"HTTP {code}"})
        e["count"] += 1
        e["last"] = sec
        e["endpoints"][name] = e["endpoints"].get(name, 0) + 1
    elif response_time and response_time > _slow_ms():
        s = timeline["slow"].setdefault(f"{request_type} {name}", {"method": request_type, "name": name, "count": 0,
                                                                   "max_ms": 0.0, "first": sec, "last": sec})
        s["count"] += 1
        s["last"] = sec
        s["max_ms"] = max(s["max_ms"], round(float(response_time), 1))


def _record_phases(name, response_time, response, exception, conns, start_time):
    """Split one response time: connection setup, waiting for the first byte, download."""
    elapsed = getattr(response, "elapsed", None)
    if response is None or elapsed is None or not getattr(response, "status_code", 0):
        return   # no reply: nothing to split
    mine = [c for c in conns if start_time is None or c[0] >= start_time - 0.05]
    tcp = sum(c[1] for c in mine)
    tls = sum(c[2] for c in mine)
    to_headers = elapsed.total_seconds() * 1000          # connection setup + sending + waiting for the first byte
    wait = max(0.0, to_headers - tcp - tls)
    download = max(0.0, float(response_time or 0) - to_headers)
    p = timeline["phases"].setdefault(name, {"n": 0, "conn_n": 0, "tcp_ms": 0.0, "tls_ms": 0.0, "wait_ms": 0.0,
                                            "dl_ms": 0.0, "total_ms": 0.0})
    p["n"] += 1
    p["conn_n"] += len(mine)
    p["tcp_ms"] += tcp
    p["tls_ms"] += tls
    p["wait_ms"] += wait
    p["dl_ms"] += download
    p["total_ms"] += float(response_time or 0)
    b = timeline["secs"].get(int(time.time()))
    if b is not None:
        b["w"] = b.get("w", 0.0) + wait
        b["wn"] = b.get("wn", 0) + 1


def _probe_network(host_url, every=5, samples=None):
    """Network round trip to the resource server: time to open a TCP connection, every few seconds."""
    import socket
    from urllib.parse import urlsplit
    u = urlsplit(host_url or "")
    if not u.hostname:
        return
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        ip = socket.getaddrinfo(u.hostname, port, proto=socket.IPPROTO_TCP)[0][4][0]
    except OSError:
        return
    if samples is None:
        samples = timeline["rtt"]
    while True:
        t = time.perf_counter()
        try:
            s = socket.create_connection((ip, port), timeout=5)
            ms = (time.perf_counter() - t) * 1000
            s.close()
        except OSError:
            ms = None
        samples.append([int(time.time()), None if ms is None else round(ms, 2)])
        gevent.sleep(every)


def _write_timeline(prefix):
    secs = [[s, b["n"], b["codes"], {k: [v[0], round(v[1], 1)] for k, v in b["ep"].items()},
             [b.get("wn", 0), round(b.get("w", 0.0), 1)]]
            for s, b in sorted(timeline["secs"].items())]
    phases = {k: {f: (round(v, 1) if isinstance(v, float) else v) for f, v in p.items()}
              for k, p in timeline["phases"].items()}
    with open(f"{prefix}_timeline.json", "w") as fh:
        json.dump({"version": 2, "secs": secs, "errors": timeline["errors"], "phases": phases,
                   "rtt": timeline["rtt"], "notices": timeline.get("notices", []),
                   "slow": slow_calls(), "slow_ms": _slow_ms(),
                   "warmup": warmup_dashboard(time.time())}, fh, separators=(",", ":"))


def _is_worker(environment):
    return isinstance(environment.runner, WorkerRunner)


def wall_rate(entry, per_sec):
    """Locust's current_rps / current_fail_per_sec, but over the 10 s before *now* (ending 2 s ago, like Locust).
    Locust anchors that window to the last completed request, so when responses stop arriving (a slow or
    stalled server) it keeps repeating the old rate; this one falls to what is really completing."""
    now = int(time.time())
    start = max(now - 12, int(entry.stats.start_time or 0))
    secs = range(start, now - 2)
    return sum(per_sec.get(t, 0) for t in secs) / len(secs) if len(secs) > 0 else 0.0


def _sample(environment):
    """One aggregated row per second: users, req/s, failures/s and rolling percentiles."""
    total = environment.stats.total
    while True:
        def pct(p):
            v = total.get_current_response_time_percentile(p) if total.use_response_times_cache else None
            return v if v is not None else (total.get_response_time_percentile(p) if total.num_requests else "")
        run["history"].append([int(time.time()), environment.runner.user_count, "", "Aggregated",
                               live_rps(time.time()), live_rps(time.time(), failures=True),
                               pct(0.5), pct(0.95), pct(0.99)])
        gevent.sleep(1)


def _snapshot(environment):
    """Write the current numbers as Locust-format CSVs into this run's folder; return the prefix."""
    if not run["dir"]:
        return None
    os.makedirs(run["dir"], exist_ok=True)
    prefix = os.path.join(run["dir"], "run")
    writer = StatsCSV(environment, PERCENTILES_TO_REPORT)
    for suffix, fn in (("stats", writer.requests_csv), ("failures", writer.failures_csv),
                       ("exceptions", writer.exceptions_csv)):
        with open(f"{prefix}_{suffix}.csv", "w", newline="") as fh:
            fn(_csv.writer(fh))
    with open(f"{prefix}_stats_history.csv", "w", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow(["Timestamp", "User Count", "Type", "Name", "Requests/s", "Failures/s", "50%", "95%", "99%"])
        w.writerows(run["history"])
    _write_timeline(prefix)
    if cfg.ready and getattr(cfg, "schema", None) is not None:
        cfg.schema.save(prefix)
    if cfg.ready and getattr(cfg, "functional", None) is not None:
        cfg.functional.save(prefix)
    if cfg.ready and getattr(cfg, "fapi", None) is not None:
        cfg.fapi.save(prefix)
    with open(f"{prefix}_suites.json", "w") as fh:
        json.dump({"suites": getattr(cfg, "suites", ["performance"]) if cfg.ready else ["performance"]}, fh)
    return prefix


def _label(environment):
    if not cfg.ready:
        return environment.host or ""
    return f"{cfg.t.get('name')} – UK OB v{cfg.t.get('version')} – {cfg.host}"


def _build(environment, kind):
    """Create the requested report from the latest numbers. Returns (path, error)."""
    prefix = _snapshot(environment)
    if not prefix:
        return None, "No test has been run yet. Start a test first."
    if kind in ("report", "summary"):
        cmd = [sys.executable, os.path.join(HERE, "report.py"), prefix, "--env", _label(environment)]
        out = f"{prefix}_report.html" if kind == "report" else f"{prefix}_summary.md"
    else:
        if not os.path.exists(EXEMPTION_CONFIG):
            return None, f"Exemption config not found: {EXEMPTION_CONFIG}. Copy exemption_config.yaml there."
        cmd = [sys.executable, os.path.join(HERE, "exemption_report.py"), prefix, "--config", EXEMPTION_CONFIG]
        if kind == "exemption-pdf":
            cmd.append("--pdf")
        out = f"{prefix}_exemption_report." + ("pdf" if kind == "exemption-pdf" else "html")
    proc = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True)  # exit code 1 = failed verdict, still fine
    if not os.path.exists(out) or os.path.getmtime(out) < time.time() - 120:
        return None, f"Report could not be created:\n{proc.stdout}\n{proc.stderr}"
    return out, None


@events.init.add_listener
def add_report_links(environment, **_):
    if environment.web_ui is None:
        return
    app = environment.web_ui.app

    @app.route("/ob-reports/<kind>")
    def ob_report(kind):
        if kind not in ("report", "summary", "exemption", "exemption-pdf"):
            return Response("Unknown report", status=404, mimetype="text/plain")
        path, error = _build(environment, kind)
        if error:
            return Response(error, status=200, mimetype="text/plain")
        return send_file(path, as_attachment=kind in ("summary", "exemption-pdf"),
                         download_name=os.path.basename(path))

    links = [{"href": "/ob-reports/report", "title": "Ozone Attestation report (HTML)"},
             {"href": "/ob-reports/summary", "title": "Open Banking summary (Markdown)"}]
    environment.web_ui.template_args["extendedCsvFiles"] = links


@events.init.add_listener
def add_run_status(environment, **_):
    """Live numbers for the Run page (our own start page and dashboard instead of Locust's)."""
    if environment.web_ui is None:
        return
    from flask import request
    app = environment.web_ui.app

    def pct(e, p):
        return round(e.get_response_time_percentile(p) or 0) if e.num_requests else None

    @app.route("/ob-run/api/status")
    def ob_run_status():
        r, st = environment.runner, environment.stats
        since = float(request.args.get("since") or 0)
        tot = st.total
        rid = os.path.basename(run["dir"]) if run["dir"] else None
        record = None
        if rid and os.path.exists(os.path.join(run["dir"], "run.json")):
            try:
                with open(os.path.join(run["dir"], "run.json")) as fh:
                    record = json.load(fh)
            except (OSError, ValueError):
                record = {}
        schema = cfg.schema.result() if cfg.ready and getattr(cfg, "schema", None) is not None else None
        endpoints = sorted(({"method": e.method, "name": e.name, "requests": e.num_requests,
                             "failures": e.num_failures,
                             "avg_ms": e.avg_response_time if e.num_requests else None,
                             "p95_ms": pct(e, 0.95), "rps": round(wall_rate(e, e.num_reqs_per_sec), 2)}
                            for e in st.entries.values()), key=lambda x: x["name"])
        errors = sorted(({"method": e.method, "name": e.name, "error": str(e.error)[:400], "count": e.occurrences}
                         for e in st.errors.values()), key=lambda x: -x["count"])
        seconds = [(sec, b["n"], b["codes"], b["ep"], [b.get("wn", 0), b.get("w", 0.0)])
                   for sec, b in sorted(timeline["secs"].items())]
        # First load: the whole run. Later polls: the last 15 minutes, merged into what the page already has.
        limit = 900 if since else None
        traffic = core.dashboard_traffic(endpoints, errors, seconds, timeline["errors"], history_limit=limit)
        timing = core.dashboard_timing({
            "secs": seconds[-910:] if since else seconds,
            "phases": timeline["phases"], "rtt": timeline["rtt"],
        }, history_limit=limit)
        benchmarks = core.dashboard_benchmarks(cfg.suites, core.run_context(cfg.t, rid)) if cfg.ready else {}
        cur95 = tot.get_current_response_time_percentile(0.95) if tot.use_response_times_cache else None
        now = time.time()
        ramp_end = run.get("ramp_ended")
        measured_since = run.get("load_started")
        steady_since = max(ramp_end or 0, measured_since or 0)
        # Keep the benchmark on measured traffic and let Locust fill its initial sampling window.
        benchmark_ready = measured_since is not None and now - steady_since >= LIVE_RPS_WINDOW
        return {
            "ok": True, "state": r.state if r else "missing", "run_id": rid, "record": record,
            "started": run.get("started"),
            "run_time": run.get("deferred_run_time") or getattr(environment.parsed_options, "run_time", None) or None,
            "load_started": run.get("load_started"), "phase": run.get("phase"),
            "phase_deadline": run.get("phase_deadline"),
            "phase_timing": {"warmup_started": run.get("warmup_started"), "warmup_s": getattr(cfg, "warmup_s", 0),
                             "functional_wait_s": getattr(cfg, "functional_delay_s", 0)},
            "warmup": warmup_dashboard(now),
            "functional": _functional_status(),
            "fapi": _functional_status("fapi"),
            "now": now, "live_rps": live_rps(now),
            "profile": ({"id": cfg.tid, "name": cfg.t.get("profile_name") or cfg.t.get("name"),
                         "tenant": cfg.t.get("tenant_name"), "mode": cfg.mode, "areas": cfg.areas,
                         "suites": cfg.suites, "host": cfg.host, "changes": cfg.t.get("_overrides") or []}
                        if cfg.ready else None),
            "error": cfg.error,
            "users": r.user_count if r else 0, "target_users": getattr(r, "target_user_count", None),
            "user_tps": getattr(cfg, "tps", None),
            "total": {"requests": tot.num_requests, "failures": tot.num_failures,
                      "rps": round(wall_rate(tot, tot.num_reqs_per_sec), 2),
                      "fail_per_s": round(wall_rate(tot, tot.num_fail_per_sec), 2),
                      "avg_ms": round(tot.avg_response_time) if tot.num_requests else None,
                      "p95_ms": round(cur95) if cur95 is not None else pct(tot, 0.95)},
            "endpoints": endpoints, "errors": errors[:15], "slow": slow_calls(), "slow_ms": _slow_ms(),
            "traffic": traffic, "benchmarks": benchmarks, "timing": timing,
            "benchmark_rps": wall_rate(tot, tot.num_reqs_per_sec) if benchmark_ready and r and r.state == "running" and traffic["requests"] else None,
            "schema": schema,
            "notices": [n[1] for n in timeline.get("notices", [])][-10:],
            "history": [[h[0], h[1], h[4], h[5], *[v if v != "" else None for v in h[6:9]]]
                        for h in run["history"] if h[0] > since][-900 if since else 0:],
        }

    def _functional_status(which="functional"):
        fr = getattr(cfg, which, None) if cfg.ready else None
        if fr is None:
            return None
        keep = ("id", "title", "kind", "area", "endpoint", "requirements", "level", "status", "expected", "actual", "why")
        return {**fr.summary(), "running": fr.ended is None and fr.started is not None,
                "started": fr.started, "ended": fr.ended,
                "results": [{k: r[k] for k in keep if k in r} for r in fr.results]}

    @app.route("/ob-run/api/runs")
    def ob_run_recent():
        return {"ok": True, "runs": core.list_runs(with_kpis=True, limit=8)}


@events.test_start.add_listener
def start_run_record(environment, **_):
    if _is_worker(environment):
        return
    run["started"] = time.time()
    run["ended"] = None
    run["dir"] = os.path.join(RESULTS, datetime.now().strftime("%Y-%m-%d_%H%M%S"))
    ob_logs.reset_run_counts()
    ob_logs.attach_run(os.path.basename(run["dir"]))
    run["history"] = []
    timeline["secs"], timeline["errors"], timeline["phases"], timeline["rtt"] = {}, {}, {}, []
    timeline["slow"] = {}
    timeline["notices"] = []
    _conn_log.clear()
    _live_completions.clear()
    if cfg.ready:
        try:
            os.makedirs(run["dir"], exist_ok=True)
            with open(os.path.join(run["dir"], "context.json"), "w") as fh:
                json.dump(core.run_context(cfg.t, os.path.basename(run["dir"])), fh, indent=2)
        except OSError as e:
            log.warning("Could not save the run context: %s", e)
    run.update(load_started=None, warmup_started=None, warmup_ended=None, warmup_samples={}, warmup_rtt=[],
               ramp_ended=None, phase=None, phase_deadline=None, phase_task=None)
    cfg.func_done = None
    if not cfg.ready:
        return
    if cfg.functional is not None or getattr(cfg, "fapi", None) is not None:
        cfg.func_done = gevent.event.Event()
        run["phase"] = "functional"
        if cfg.functional_delay_s:
            run["phase_deadline"] = time.time() + cfg.functional_delay_s
        run["phase_task"] = gevent.spawn_later(cfg.functional_delay_s, _run_functional, environment)
    else:
        _start_load(environment)


@events.spawning_complete.add_listener
def record_ramp_end(**_):
    if run.get("started") is not None and run.get("ramp_ended") is None:
        run["ramp_ended"] = time.time()


def _start_load(environment):
    if cfg.warmup_s:
        run["phase"] = "warmup"
        run["warmup_started"] = time.time()
        run["phase_deadline"] = run["warmup_started"] + cfg.warmup_s
        run["warmup_sampler"] = gevent.spawn(_sample_warmup, environment)
        run["warmup_probe"] = gevent.spawn(_probe_network, cfg.host, samples=run["warmup_rtt"])
        run["phase_task"] = gevent.spawn_later(cfg.warmup_s, _start_measurement, environment)
    else:
        _start_measurement(environment)


def _finish_warmup(ended):
    if run.get("warmup_started") is not None and run.get("warmup_ended") is None:
        run["warmup_ended"] = ended
    for key in ("warmup_sampler", "warmup_probe"):
        task = run.pop(key, None)
        if task is not None:
            task.kill(block=False)


def _start_measurement(environment):
    if cfg.warmup_s:
        environment.stats.clear_all()
    started = time.time()
    _finish_warmup(started)
    cfg.measurement_started = started
    run.update(load_started=started, phase="load", phase_deadline=None)
    if hasattr(cfg, "pis") and cfg.pis["interval"]:
        cfg.pis["next_due"] = started + cfg.pis["interval"] / 2
    run["sampler"] = gevent.spawn(_sample, environment)
    run["probe"] = gevent.spawn(_probe_network, cfg.host)
    if cfg.measurement_ready is not None:
        cfg.measurement_ready.set()
    if run.get("deferred_run_time"):
        run["stop_timer"] = gevent.spawn_later(run["deferred_run_time"], _stop_scheduled_run, environment)


def _stop_scheduled_run(environment):
    if getattr(environment.parsed_options, "headless", False):
        environment.runner.quit()
    else:
        environment.runner.stop()


def _run_functional(environment):
    """Run functional cases, then release users into the load phase."""
    run["phase_deadline"] = None
    stopped = False
    for name, fr in (("Functional conformance", cfg.functional), ("FAPI security", getattr(cfg, "fapi", None))):
        if fr is None or stopped:
            continue
        try:
            fr.execute()
        except Exception as e:  # noqa: BLE001
            log.error("%s stopped: %s", name, e)
        finally:
            try:
                if run["dir"]:
                    os.makedirs(run["dir"], exist_ok=True)
                    fr.save(os.path.join(run["dir"], "run"))
            except OSError as e:
                log.warning("Could not save the %s results: %s", name, e)
        stopped = fr.stop_flag.is_set()
    if stopped:
        return
    if cfg.load:
        _start_load(environment)
        cfg.func_done.set()
    else:
        cfg.func_done.set()
        run["stop_timer"] = gevent.spawn_later(0.5, _stop_scheduled_run, environment)


@events.test_stopping.add_listener
def cancel_pending_run_phases(environment, **_):
    if _is_worker(environment):
        return
    for fr in ((getattr(cfg, "functional", None), getattr(cfg, "fapi", None)) if cfg.ready else ()):
        if fr is not None:
            fr.stop_flag.set()
    phase_task = run.pop("phase_task", None)
    if phase_task is not None and phase_task is not gevent.getcurrent() and run.get("phase_deadline") is not None:
        phase_task.kill(block=False)
    run["phase_deadline"] = None
    stop_timer = run.pop("stop_timer", None)
    if stop_timer is not None and stop_timer is not gevent.getcurrent():
        stop_timer.kill(block=False)


@events.test_stop.add_listener
def finish_run_record(environment, **_):
    if _is_worker(environment) or not run["dir"]:
        return
    finished_at = time.time()
    run["ended"] = finished_at
    _finish_warmup(finished_at)
    elapsed = finished_at - run["started"]
    if cfg.ready and cfg.warmup_s and cfg.measurement_started is None:
        environment.stats.clear_all()
    if run["sampler"]:
        run["sampler"].kill(block=False)
        run["sampler"] = None
    if run.get("probe"):
        run["probe"].kill(block=False)
        run["probe"] = None
    run["finishing"] = True
    try:
        path, error = _build(environment, "report")
        if cfg.ready:
            core.record_run(os.path.basename(run["dir"]), {
                "profile_id": cfg.tid, "profile_name": cfg.t.get("profile_name"), "tenant_name": cfg.t.get("tenant_name"),
                "areas": cfg.areas, "started_at": run["started"], "finished_at": finished_at,
                "elapsed_s": elapsed, "user_tps": getattr(cfg, "tps", None),
                "started_by": os.getenv("OB_STARTED_BY") or ("web" if environment.web_ui else "headless"),
                "started_by_user": run.get("started_by") or os.getenv("OB_STARTED_BY_USER", "")})
        log.info("Run saved to %s%s", run["dir"], "" if not error else f" (report not created: {error.splitlines()[0]})")
    finally:
        run["finishing"] = False
