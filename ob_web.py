"""Routes for the Tenants page, served by Locust's own web server."""
import csv
import io
import json
import os
import time

from flask import Response, g, jsonify, request

import attest_e2e
import attest_schema
import attest_catalogue
import ob_agents
import ob_compare
import ob_core as core
import ob_logs
import ob_users

HERE = os.path.dirname(os.path.abspath(__file__))


def conformance_csv(directory):
    """Build flat result tables and keep structured evidence in JSON-valued columns."""
    def read(name):
        try:
            with open(os.path.join(directory, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def table(columns, rows):
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            values = {}
            for key in columns:
                value = row.get(key)
                if isinstance(value, (list, dict)):
                    value = json.dumps(value, ensure_ascii=False)
                if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
                values[key] = value
            writer.writerow(values)
        return output.getvalue()

    schema = read("run_schema.json")
    if schema is not None:
        endpoints = schema.get("endpoints") or []
        yield "schema_results.csv", table(
            ("area", "method", "path", "in_spec", "validated", "passed", "failed", "statuses", "samples"), endpoints)
        yield "schema_findings.csv", table(
            ("area", "method", "path", "severity", "title", "message", "where", "spec", "count", "examples"),
            ({**{key: endpoint.get(key) for key in ("area", "method", "path")}, **issue}
             for endpoint in endpoints for issue in endpoint.get("issues") or []))
        yield "schema_summary.csv", table(
            ("standard", "version", "mode", "validated", "failed", "sampling", "errors"), [schema])
    functional = read("run_functional.json")
    if functional is not None:
        yield "functional_results.csv", table(
            ("id", "title", "kind", "area", "endpoint", "requirements", "level", "status", "expected",
             "actual", "why", "evidence"), functional.get("results") or [])
        yield "functional_summary.csv", table(
            ("standard", "version", "scope", "total", "done", "counts"), [functional])


def register(app, environment, run_state=None):
    def page(name):
        with open(os.path.join(HERE, name), encoding="utf-8") as fh:
            return Response(fh.read(), mimetype="text/html")

    def ok(**kw):
        return jsonify({"ok": True, **kw})

    def fail(msg, status=400):
        return jsonify({"ok": False, "error": str(msg)}), status

    def tenant_payload(tid):
        t = core.get_tenant(tid)
        return {"id": tid, "values": t, "files": core.file_status(t), "scopes": core.tenant_scopes(t),
                "issues": core.validate_tenant({**t, "_id": tid}), "credentials": core.oc_credentials(t)}

    @app.before_request
    def ob_home():
        """Our own Run page replaces Locust's start page and dashboard (Locust's stays at /?locust=1)."""
        if request.path == "/" and request.method == "GET" and "locust" not in request.args:
            return Response("", status=302, headers={"Location": "/ob-run"})
        return None

    @app.route("/ob-ui/<name>")
    def ob_ui_file(name):
        files = {"ui.js": ("ob_ui.js", "text/javascript"), "ui.css": ("ob_ui.css", "text/css"),
                 "guide.js": ("ob_guide.js", "text/javascript")}
        if name not in files:
            return Response("", status=404)
        with open(os.path.join(HERE, files[name][0]), encoding="utf-8") as fh:
            return Response(fh.read(), mimetype=files[name][1], headers={"Cache-Control": "no-cache"})

    @app.route("/ob-run/<run_id>")
    def ob_run_dashboard_page(run_id):
        return page("ob_run.html")

    @app.route("/ob-runs/<run_id>/dashboard")
    def ob_run_dashboard(run_id):
        try:
            return jsonify(core.run_dashboard(run_id))
        except KeyError:
            return fail("Unknown run", 404)

    @app.route("/ob-run")
    def ob_run_page():
        return page("ob_run.html")

    @app.route("/ob-tenants")
    def ob_tenants_page():
        return page("ob_tenants.html")

    @app.route("/ob-settings")  # old address
    def ob_settings_redirect():
        return Response("", status=302, headers={"Location": "/ob-tenants"})

    @app.route("/ob-callback")
    def ob_callback_page():
        return page("ob_callback.html")

    @app.route("/ob-tenants/api/meta")
    def ob_meta():
        web_host = getattr(environment.parsed_options, "web_host", "") if environment.parsed_options else ""
        return ok(schema=core.SCHEMA, steps=core.STEPS, endpoints=core.ENDPOINTS, areas=core.AREAS,
                  integration_areas=core.INTEGRATION_AREAS,
                  open_to_network=web_host in ("", "*", "0.0.0.0", "::"),
                  callback=request.host_url.rstrip("/") + "/ob-callback")

    # ------------------------------------------------------------------- audit ----
    import re as _re
    from flask import has_request_context

    ob_logs.user_context = lambda: (getattr(g, "user", None) or {}) if has_request_context() else {}
    T, P_ = "Tenant profile", "Test profile"
    # (method, path pattern, action, target type); action None = not audited (read-only helpers)
    AUDIT = [
        ("POST", r"/ob-tenants/api/tenants", "Tenant created", T),
        ("PUT", r"/ob-tenants/api/tenants/(?P<id>[^/]+)", "Tenant updated", T),
        ("DELETE", r"/ob-tenants/api/tenants/(?P<id>[^/]+)", "Tenant deleted", T),
        ("POST", r"/ob-tenants/api/discover", "Discovery fetched", T),
        ("POST", r"/ob-tenants/api/tenants/(?P<id>[^/]+)/upload/(?P<key>[^/]+)", "File uploaded", T),
        ("POST", r"/ob-tenants/api/tenants/(?P<id>[^/]+)/oc-generate/(?P<key>[^/]+)", "Credentials generated", T),
        ("POST", r"/ob-tenants/api/tenants/(?P<id>[^/]+)/test", "Connection tested", T),
        ("POST", r"/ob-tenants/api/import", "Tenant imported", T),
        ("GET", r"/ob-tenants/api/tenants/(?P<id>[^/]+)/export", "Tenant exported", T),
        ("POST", r"/ob-(?:tenants|profiles|settings)/api/complete", "Consent authorised (browser redirect)", "Consent"),
        ("POST", r"/ob-profiles/api/profiles", "Test profile created", P_),
        ("PUT", r"/ob-profiles/api/profiles/(?P<id>[^/]+)", "Test profile updated", P_),
        ("DELETE", r"/ob-profiles/api/profiles/(?P<id>[^/]+)", "Test profile deleted", P_),
        ("POST", r"/ob-profiles/api/import", "Test profile imported", P_),
        ("GET", r"/ob-profiles/api/profiles/(?P<id>[^/]+)/export", "Test profile exported", P_),
        ("POST", r"/ob-profiles/api/profiles/(?P<id>[^/]+)/consents", "Consents created", P_),
        ("POST", r"/ob-profiles/api/profiles/(?P<id>[^/]+)/headless", "Consent authorised (Ozone headless)", P_),
        ("POST", r"/ob-profiles/api/profiles/(?P<id>[^/]+)/tokens", "tokens", P_),
        ("POST", r"/ob-profiles/api/profiles/(?P<id>[^/]+)/consent-json", None, P_),
        ("POST", r"/ob-users/api/users", "User added", "User"),
        ("PUT", r"/ob-users/api/users/(?P<id>[^/]+)", "User updated", "User"),
        ("DELETE", r"/ob-users/api/users/(?P<id>[^/]+)", "User deleted", "User"),
        ("POST", r"/ob-users/api/users/(?P<id>[^/]+)/invite", "Invitation sent", "User"),
        ("PUT", r"/ob-users/api/email", "Email settings changed", "Settings"),
        ("POST", r"/ob-users/api/email/test", "Test email sent", "Settings"),
        ("PUT", r"/ob-logs/api/settings", "Log settings changed", "Settings"),
        ("DELETE", r"/ob-runs/(?P<id>[^/]+)", "Run deleted", "Run"),
        ("POST", r"/swarm", "Run started", "Run"),
        ("POST", r"/ob-agents/api/agents", "Agent added", "Agent"),
        ("PUT", r"/ob-agents/api/agents/(?P<id>[^/]+)", "Agent updated", "Agent"),
        ("DELETE", r"/ob-agents/api/agents/(?P<id>[^/]+)", "Agent deleted", "Agent"),
        ("POST", r"/ob-agents/api/jobs", "Run sent to an agent", "Agent"),
        ("POST", r"/ob-agents/api/jobs/(?P<id>[^/]+)/cancel", "Agent run cancelled", "Agent"),
        ("POST", r"/stop", "Run stopped", "Run"),
    ]
    AUDIT = [(m, _re.compile("^" + p + "$"), a, t) for m, p, a, t in AUDIT]

    def _rule():
        for m, rx, action, target in AUDIT:
            if request.method == m and (hit := rx.match(request.path)):
                return action, target, hit.groupdict()
        return None

    def _snapshot(target, tid):
        try:
            if target == T:
                return core.get_tenant(tid)
            if target == P_:
                return core.get_profile(tid)
            if target == "User":
                return ob_users.public(ob_users.get_user(tid))
        except Exception:  # noqa: BLE001
            return None

    def _diff(before, after, target):
        secret = (core.SECRET_KEYS | set(core.FILE_KEYS)) if target == T else core.PROFILE_SECRETS if target == P_ else set()
        out = {}
        for k in sorted(set(before or {}) | set(after or {})):
            a, b = (before or {}).get(k), (after or {}).get(k)
            if a == b or k in ("discovery", "updated", "created", "manual_tokens", "weights") and target != "User":
                continue
            if k in secret or "secret" in k or "password" in k or "token" in k:
                out[k] = "changed"
            else:
                short = lambda v: (json.dumps(v, default=str) if not isinstance(v, str) else v)[:200]
                out[k] = {"from": short(a), "to": short(b)}
        if target in (T, P_) and before and after:
            for k in ("manual_tokens", "weights"):
                if before.get(k) != after.get(k):
                    out[k] = "changed"
        return out

    @app.before_request
    def audit_before():
        r = _rule()
        if r and r[0] and request.method in ("PUT", "DELETE") and r[2].get("id"):
            g.audit_before = _snapshot(r[1], r[2]["id"])

    @app.after_request
    def audit_after(response):
        try:
            r = _rule()
            if not r or not r[0] or not getattr(g, "user", None):
                return response
            action, target, groups = r
            if request.method == "GET" and response.status_code == 200:
                if "export" in request.path and request.args.get("secrets") == "1":
                    action += " with secrets"
            elif request.method == "GET":
                return response
            body = request.get_json(silent=True) or {}
            reply = response.get_json(silent=True) if response.mimetype == "application/json" else None
            tid = groups.get("id") or (reply or {}).get("id") or ""
            details, name = {}, ""
            if action == "tokens":
                action = ("Payment submitted now" if body.get("submit_now") else "Payment ID recorded" if body.get("payment_id")
                          else "Consent purpose changed" if body.get("role") else "Token removed")
                details = {k: body.get(k) for k in ("area", "consent_id", "role", "payment_id") if body.get(k)}
            elif action == "Consents created":
                details = {k: body.get(k) for k in ("area", "count", "ptype", "role") if body.get(k)}
                details["consent_ids"] = [c.get("consent_id") for c in (reply or {}).get("created", [])]
            elif action.startswith("Consent authorised"):
                res = (reply or {}).get("result") or {}
                details = {k: res.get(k) for k in ("area", "consent_id") if res.get(k)}
                tid = tid or res.get("profile", "")
            elif action in ("File uploaded", "Credentials generated"):
                details = {"what": groups.get("key")}
            elif action == "Run started":
                rs = run_state or {}
                details = {k: request.form.get(k) for k in ("user_count", "spawn_rate", "run_time", "ob_profile", "ob_user_tps")
                           if request.form.get(k)}
                fresh = rs.get("dir") and rs.get("started") and time.time() - rs["started"] < 5
                tid = os.path.basename(rs["dir"]) if fresh else ""   # otherwise the run fills it in when it starts
                if run_state is not None and response.status_code < 400:
                    run_state["started_by"] = g.user.get("email") or g.user.get("name") or ""
                name = details.get("ob_profile", "")
            elif action == "Run stopped":
                rs = run_state or {}
                tid = os.path.basename(rs.get("dir") or "") if rs.get("dir") else ""
            elif action in ("Discovery fetched",):
                details = {"url": body.get("url") or body.get("well_known")}
            elif action in ("User added",):
                details = {k: body.get(k) for k in ("email", "role", "valid_from", "valid_until", "invite") if body.get(k) is not None}
                tid = ((reply or {}).get("user") or {}).get("id", "")
                name = body.get("email", "")
            elif action == "Log settings changed" or action == "Email settings changed":
                details = {k: ("changed" if "password" in k else v) for k, v in body.items()}
            if request.method in ("PUT", "DELETE") and target in (T, P_, "User"):
                before = getattr(g, "audit_before", None)
                after = None if request.method == "DELETE" else _snapshot(target, tid)
                if request.method == "PUT":
                    details = {**details, "changes": _diff(before, after, target)}
                name = name or ((after or before or {}).get("name") or (after or before or {}).get("email") or "")
            elif target in (T, P_) and tid and not name:
                snap = _snapshot(target, tid)
                name = (snap or {}).get("name", "")
            if not name and target in (T, P_) and isinstance(body.get("values"), dict):
                name = body["values"].get("name", "")
            failed = response.status_code >= 400 or (reply is not None and reply.get("ok") is False)
            if failed:
                details["error"] = (reply or {}).get("error") or response.status
            ob_logs.audit(action, user=g.user, target_type=target, target_id=tid, target_name=name,
                          outcome="failed" if failed else "ok", details=details,
                          ip=request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip(),
                          user_agent=request.headers.get("User-Agent", ""), method=request.method, path=request.path,
                          status=response.status_code)
        except Exception:  # noqa: BLE001  never break a page because of the audit log
            pass
        return response

    # ------------------------------------------------------------------ agents ----
    ob_agents.init()

    def agents_payload():
        agents, jobs = ob_agents.list_agents()
        profiles = [{"id": p["id"], "name": p["name"], "tenant": p.get("tenant_name"), "ready": p.get("ready")}
                    for p in core.list_profiles()]
        return {"agents": agents, "jobs": jobs, "profiles": profiles, "admin": is_admin(),
                "server": request.host_url.rstrip("/"), "online_s": ob_agents.ONLINE_S}

    def who_name():
        u = getattr(g, "user", None) or {}
        return u.get("email") or u.get("name") or ""

    @app.route("/ob-agents")
    def ob_agents_page():
        return page("ob_agents.html")

    @app.route("/ob-agents/api/agents", methods=["GET", "POST"])
    def ob_agents_list():
        if request.method == "POST":
            if not is_admin():
                return fail("Only admins can add agents.", 403)
            body = request.get_json(force=True) or {}
            try:
                aid, token = ob_agents.create_agent(body.get("name"), who_name(), body.get("smoke_profile") or "")
            except ValueError as e:
                return fail(e)
            return ok(id=aid, token=token, **agents_payload())
        return ok(**agents_payload())

    @app.route("/ob-agents/api/agents/<aid>", methods=["PUT", "DELETE"])
    def ob_agents_one(aid):
        if not is_admin():
            return fail("Only admins can change agents.", 403)
        try:
            if request.method == "DELETE":
                ob_agents.delete_agent(aid)
                return ok(**agents_payload())
            token = ob_agents.update_agent(aid, request.get_json(force=True) or {})
        except ValueError as e:
            return fail(e)
        return ok(token=token, **agents_payload())

    @app.route("/ob-agents/api/jobs", methods=["POST"])
    def ob_agents_queue():
        body = request.get_json(force=True) or {}
        opts = {k: body[k] for k in ("duration", "users") if body.get(k)}
        try:
            jid = ob_agents.queue_job(body.get("agent_id", ""), body.get("profile_id", ""), who_name(),
                                      "smoke" if body.get("kind") == "smoke" else "run", opts)
        except (ValueError, KeyError) as e:
            return fail(str(e).strip("'\""))
        return ok(id=jid, **agents_payload())

    @app.route("/ob-agents/api/jobs/<jid>/cancel", methods=["POST"])
    def ob_agents_cancel(jid):
        ob_agents.cancel_job(jid)
        return ok(**agents_payload())

    # Called by the agents themselves, with their token (no browser session).
    def agent_auth():
        h = request.headers.get("Authorization", "")
        return ob_agents.agent_for_token(h[7:].strip() if h.lower().startswith("bearer ") else "")

    def agent_audit(agent, action, **kw):
        ob_logs.audit(action, user={"id": "agent:" + agent["id"], "email": "agent " + agent["name"], "role": "agent"},
                      target_type="Agent", target_id=agent["id"], target_name=agent["name"],
                      ip=request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip(),
                      user_agent=request.headers.get("User-Agent", ""), method=request.method, path=request.path, **kw)

    @app.route("/ob-agents/api/agent/poll", methods=["POST"])
    def ob_agent_poll():
        agent = agent_auth()
        if not agent:
            return fail("Unknown agent token.", 401)
        job = ob_agents.poll(agent, request.get_json(force=True) or {})
        if job:
            agent_audit(agent, "Agent picked up a run", details={"job": job["id"], "profile": job["profile_name"], "kind": job["kind"]})
        return ok(job=job)

    @app.route("/ob-agents/api/agent/smoke", methods=["POST"])
    def ob_agent_smoke():
        agent = agent_auth()
        if not agent:
            return fail("Unknown agent token.", 401)
        try:
            jid = ob_agents.smoke_request(agent, (request.get_json(force=True) or {}).get("profile", ""))
        except (ValueError, KeyError) as e:
            return fail(str(e).strip("'\""))
        agent_audit(agent, "Agent asked for a smoke test", details={"job": jid})
        return ok(id=jid)

    @app.route("/ob-agents/api/agent/jobs/<jid>/progress", methods=["POST"])
    def ob_agent_progress(jid):
        agent = agent_auth()
        if not agent:
            return fail("Unknown agent token.", 401)
        body = request.get_json(force=True) or {}
        try:
            ob_agents.progress(agent, jid, body.get("state", "running"), body.get("message", ""))
        except ValueError as e:
            return fail(e)
        if body.get("state") == "failed":
            agent_audit(agent, "Agent run failed", outcome="failed", details={"job": jid, "error": body.get("message", "")[:300]})
        return ok()

    @app.route("/ob-agents/api/agent/jobs/<jid>/result", methods=["POST"])
    def ob_agent_result(jid):
        agent = agent_auth()
        if not agent:
            return fail("Unknown agent token.", 401)
        f = request.files.get("result")
        if f is None:
            return fail("No result file.")
        try:
            rid = ob_agents.accept_result(agent, jid, f.stream, request.form.get("run_id", ""), request.form.get("verdict", ""),
                                          request.form.get("tokens", "{}"))
        except (ValueError, KeyError, OSError) as e:
            ob_agents.progress(agent, jid, "failed", f"Results rejected: {e}")
            return fail(f"Results rejected: {e}")
        agent_audit(agent, "Agent sent results", details={"job": jid, "run": rid, "verdict": request.form.get("verdict", "")})
        return ok(run_id=rid)

    # ----------------------------------------------------------------- compare ----
    @app.route("/ob-compare")
    def ob_compare_page():
        return page("ob_compare.html")

    @app.route("/ob-compare/api/runs")
    def ob_compare_runs():
        return ok(runs=ob_compare.picker_runs())

    def _tolerance():
        try:
            return max(0.0, min(float(request.args.get("tol", 5)), 50.0))
        except ValueError:
            return 5.0

    @app.route("/ob-compare/api/compare")
    def ob_compare_api():
        run = (request.args.get("run") or "").strip()
        if not run:
            return fail("Choose the run to compare.")
        try:
            return ok(**ob_compare.compare(request.args.get("base", ""), run, _tolerance()))
        except (KeyError, ValueError) as e:
            return fail(str(e).strip("'\""), 404)

    @app.route("/ob-compare/api/trend")
    def ob_compare_trend():
        pid = request.args.get("profile", "")
        try:
            n = max(2, min(int(request.args.get("n", 10)), 50))
            w = max(1, min(int(request.args.get("window", 5)), 20))
        except ValueError:
            n, w = 10, 5
        return ok(**ob_compare.trend(pid, request.args.get("run") or None, n, w, _tolerance()))

    # -------------------------------------------------------------------- logs ----
    def is_admin():
        return (getattr(g, "user", None) or {}).get("role") == "admin"

    def log_filters():
        return {k: v for k, v in request.args.items() if v not in ("", None)}

    @app.route("/ob-logs")
    def ob_logs_page():
        return page("ob_logs.html")

    @app.route("/ob-logs/api/meta")
    def ob_logs_meta():
        f = ob_logs.facets()
        if not is_admin():
            f = {k: v for k, v in f.items() if not k.startswith("audit_")}
        return ok(facets=f, stats=ob_logs.stats(), settings=ob_logs.settings(), admin=is_admin())

    @app.route("/ob-logs/api/audit")
    def ob_logs_audit():
        if not is_admin():
            return fail("Only admins can see the audit log.", 403)
        rows = ob_logs.query_audit(log_filters(), limit=min(int(request.args.get("limit", 100)), 500),
                                   before_id=request.args.get("before"))
        return ok(rows=rows)

    @app.route("/ob-logs/api/requests")
    def ob_logs_requests():
        rows = ob_logs.query_requests(log_filters(), limit=min(int(request.args.get("limit", 100)), 500),
                                      before_id=request.args.get("before"))
        return ok(rows=rows)

    @app.route("/ob-logs/api/requests/<int:rid>")
    def ob_logs_request(rid):
        r = ob_logs.get_request(rid)
        return ok(row=r) if r else fail("Not found.", 404)

    @app.route("/ob-logs/api/export")
    def ob_logs_export():
        kind, fmt = request.args.get("kind", "requests"), request.args.get("format", "csv")
        f = {k: v for k, v in log_filters().items() if k not in ("kind", "format")}
        if kind == "audit":
            if not is_admin():
                return fail("Only admins can export the audit log.", 403)
            rows = ob_logs.query_audit(f, limit=50000)
        else:
            rows = ob_logs.query_requests(f, limit=20000, full=fmt == "jsonl")
        name = f"ozone-attestation-{kind}-{time.strftime('%Y%m%d-%H%M%S')}"
        ob_logs.audit(f"{'Audit' if kind == 'audit' else 'Request'} log exported", user=g.user, target_type="Log",
                      details={"format": fmt, "rows": len(rows), "filters": f}, method="GET", path=request.path, status=200)
        if fmt == "jsonl":
            text = "\n".join(json.dumps(r, default=str, ensure_ascii=False) for r in rows) + "\n"
            return Response(text, mimetype="application/x-ndjson",
                            headers={"Content-Disposition": f'attachment; filename="{name}.jsonl"'})
        buf = io.StringIO()
        if rows:
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
            w.writeheader()
            for r in rows:
                w.writerow({k: (json.dumps(v, default=str) if isinstance(v, (dict, list)) else
                                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v)) if k == "ts" else v)
                            for k, v in r.items()})
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})

    @app.route("/ob-logs/api/settings", methods=["PUT"])
    def ob_logs_settings():
        if not is_admin():
            return fail("Only admins can change log settings.", 403)
        try:
            s = ob_logs.save_settings(request.get_json(force=True) or {})
        except ValueError as e:
            return fail(e)
        return ok(settings=s)

    @app.route("/ob-tenants/api/tenants", methods=["GET", "POST"])
    def ob_tenant_list():
        if request.method == "POST":  # create
            body = request.get_json(force=True) or {}
            tid, _ = core.save_tenant(None, {**body.get("values", {}),
                                             **({"discovery": body["discovery"]} if "discovery" in body else {})})
            core.ensure_oc_cert(tid)
            return ok(**tenant_payload(tid))
        return ok(tenants=core.list_tenants())

    @app.route("/ob-tenants/api/tenants/<tid>", methods=["GET", "PUT", "DELETE"])
    def ob_tenant(tid):
        try:
            if request.method == "DELETE":
                core.delete_tenant(tid)
                return ok(tenants=core.list_tenants())
            if request.method == "PUT":
                body = request.get_json(force=True) or {}
                core.save_tenant(tid, {**body.get("values", {}),
                                       **({"complete": body["complete"]} if "complete" in body else {}),
                                       **({"discovery": body["discovery"]} if "discovery" in body else {})})
                core.ensure_oc_cert(tid)
            return ok(**tenant_payload(tid))
        except KeyError as e:
            return fail(e, 404)

    @app.route("/ob-tenants/api/discover", methods=["POST"])
    def ob_discover():
        body = request.get_json(force=True) or {}
        try:
            found, fill = core.fetch_discovery(body.get("url", ""), body.get("ca_check", "Yes"), body.get("ca_file", ""))
        except ValueError as e:
            return fail(e)
        return ok(found=found, fill=fill)

    @app.route("/ob-tenants/api/tenants/<tid>/upload/<key>", methods=["POST"])
    def ob_upload(tid, key):
        f = request.files.get("file")
        if not f:
            return fail("No file received")
        try:
            info = core.save_upload(tid, key, f.read())
        except ValueError as e:
            return fail(e)
        return ok(info=info, **tenant_payload(tid))

    @app.route("/ob-tenants/api/tenants/<tid>/oc-generate/<what>", methods=["POST"])
    def ob_oc_generate(tid, what):
        try:
            message = core.oc_generate(tid, what)
        except (ValueError, KeyError) as e:
            return fail(e)
        return ok(message=message, **tenant_payload(tid))

    @app.route("/ob-tenants/api/tenants/<tid>/oc-download/<kind>")
    def ob_oc_download(tid, kind):
        try:
            name, mime, content = core.oc_download(core.get_tenant(tid), kind)
        except (ValueError, KeyError) as e:
            return fail(e, 404)
        return Response(content, mimetype=mime, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.route("/ob-tenants/api/tenants/<tid>/test", methods=["POST"])
    def ob_test(tid):
        try:
            return ok(results=[{"ok": a, "message": b} for a, b in core.test_connection(tid, request.args.get("scope"))])
        except KeyError as e:
            return fail(e, 404)
        except ValueError as e:
            return fail(e, 400)

    @app.route("/ob-tenants/api/tenants/<tid>/export")
    def ob_export(tid):
        secrets_ = request.args.get("secrets") == "1"
        name = core.slug(core.get_tenant(tid).get("name")) + ("-with-secrets" if secrets_ else "") + ".yaml"
        return Response(core.export_tenant(tid, secrets_), mimetype="application/x-yaml",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.route("/ob-tenants/api/import", methods=["POST"])
    def ob_import():
        try:
            tid, notes = core.import_tenant((request.get_json(force=True) or {}).get("text", ""))
        except Exception as e:  # noqa: BLE001
            return fail(f"Could not read that config: {e}")
        return ok(notes=notes, **tenant_payload(tid))

    # ------------------------------------------------- authorisation callback ----
    @app.route("/ob-tenants/api/complete", methods=["POST"])
    def ob_complete():
        body = request.get_json(force=True) or {}
        try:
            result = core.complete_authorisation(body.get("url") or body.get("code", ""), body.get("state"))
        except Exception as e:  # noqa: BLE001
            return fail(e)
        return ok(result=result, tokens=core.token_overview(result["profile"]))

    @app.route("/ob-profiles/api/complete", methods=["POST"])
    def ob_profile_complete():
        return ob_complete()

    @app.route("/ob-settings/api/complete", methods=["POST"])  # older callback pages
    def ob_complete_old():
        return ob_complete()

    # ----------------------------------------------------------- test profiles ----
    def profile_payload(pid):
        p = core.get_profile(pid)
        run = None
        try:
            run = core.get_run(pid)
            issues = core.validate_profile(run)
        except KeyError as e:
            issues = [str(e).strip("'\"")]
        requirements = core.token_requirements(run) if run else []
        tenant_ids = {x["id"] for x in core.list_tenants()}
        t = core.get_tenant(p["tenant"]) if p.get("tenant") in tenant_ids else None
        return {"id": pid, "values": p, "tokens": core.token_overview(pid), "issues": issues,
                "fixes": core.issue_fixes(issues),
                "token_requirements": requirements,
                "manual_rows": {a: core.manual_rows(p, a, pid) for a in core.AREAS},
                "functional_needs": attest_e2e.needs(run, requirements) if run and requirements else [],
                "tenant": ({"id": p["tenant"], "name": t.get("name"), "rs_host": t.get("rs_host"), "version": t.get("version"),
                            "scopes": core.tenant_scopes(t), "oc_base_uri": t.get("oc_base_uri", ""),
                            "redirect_uri": t.get("redirect_uri", ""),
                            "headless": core.headless(t), "auth_methods": core.auth_methods(t),
                            "areas": [a for a in core.AREAS if t.get("test_" + a.lower()) == "Yes"],
                            "supported": {a: [k for k in (t.get(a.lower() + "_endpoints") or "").split(",") if k]
                                          for a in core.AREAS}} if t else None)}

    # ------------------------------------------------------------------- users (admin only) ----
    def me():
        return getattr(g, "user", None) or {}

    def users_payload():
        return {"users": ob_users.list_users(), "email": ob_users.smtp_settings(), "roles": list(ob_users.ROLES),
                "tls_modes": list(ob_users.SMTP_TLS), "me": {k: me().get(k) for k in ("id", "email", "role", "builtin")}}

    def sign_in_url():
        return request.host_url.rstrip("/") + "/ob-login"

    def invite(u):
        until = ""
        if u.get("valid_until"):
            import datetime
            until = " until " + datetime.datetime.fromtimestamp(u["valid_until"]).strftime("%d %b %Y %H:%M")
        ob_users.send_mail(u["email"], "You have access to Ozone Attestation",
                           f"Hello{(' ' + u['name']) if u.get('name') else ''},\n\nYou've been given "
                           f"{'admin' if u['role'] == 'admin' else 'user'} access to Ozone Attestation{until}.\n\n"
                           f"Sign in at {sign_in_url()} with this email address. We'll email you a one-time code "
                           "each time you sign in.\n")

    @app.route("/ob-users")
    def ob_users_page():
        return page("ob_users.html")

    @app.route("/ob-users/api/users")
    def ob_users_list():
        return ok(**users_payload())

    @app.route("/ob-users/api/users", methods=["POST"])
    def ob_users_create():
        body = request.get_json(force=True) or {}
        try:
            u = ob_users.create_user(body, by=me().get("email") or me().get("name") or "")
        except ob_users.UserError as e:
            return fail(e)
        note = ""
        if body.get("invite"):
            try:
                invite(u)
                note = f"Invitation sent to {u['email']}."
            except ob_users.UserError as e:
                note = f"User added, but the invitation wasn't sent: {e}"
        return ok(user=u, note=note, **users_payload())

    @app.route("/ob-users/api/users/<uid>", methods=["PUT", "DELETE"])
    def ob_users_one(uid):
        try:
            if request.method == "DELETE":
                u = ob_users.delete_user(uid, me().get("id"))
            else:
                u = ob_users.update_user(uid, request.get_json(force=True) or {}, me().get("id"))
        except ob_users.UserError as e:
            return fail(e)
        return ok(user=u, **users_payload())

    @app.route("/ob-users/api/users/<uid>/invite", methods=["POST"])
    def ob_users_invite(uid):
        u = ob_users.get_user(uid)
        if not u:
            return fail("Unknown user.", 404)
        try:
            invite(u)
        except ob_users.UserError as e:
            return fail(e)
        return ok(note=f"Invitation sent to {u['email']}.")

    @app.route("/ob-users/api/email", methods=["PUT"])
    def ob_users_email():
        try:
            ob_users.save_smtp(request.get_json(force=True) or {})
        except ob_users.UserError as e:
            return fail(e)
        return ok(**users_payload())

    @app.route("/ob-users/api/email/test", methods=["POST"])
    def ob_users_email_test():
        to = ((request.get_json(force=True) or {}).get("to") or me().get("email") or "").strip()
        if not ob_users.EMAIL_RE.match(to):
            return fail("Enter the address to send the test email to.")
        try:
            ob_users.send_mail(to, "Ozone Attestation test email",
                               "Email from Ozone Attestation works. Sign-in codes will arrive like this.\n")
        except ob_users.UserError as e:
            return fail(e)
        return ok(note=f"Test email sent to {to}.")

    @app.route("/ob-profiles")
    def ob_profiles_page():
        return page("ob_profiles.html")

    @app.route("/ob-profiles/api/meta")
    def ob_profiles_meta():
        return ok(schema=core.PROFILE_SCHEMA, steps=core.PROFILE_STEPS, endpoints=core.ENDPOINTS, areas=core.AREAS,
                  integration_areas=core.INTEGRATION_AREAS,
                  tenants=core.list_tenants(), callback=request.host_url.rstrip("/") + "/ob-callback",
                  templates=core.standard_templates(), payment_types=core.PAYMENT_TYPES,
                  ais_permissions={version: attest_schema.ais_permissions(version) for version in ("3.1", "4.0")})

    def _profile_body():
        body = request.get_json(force=True) or {}
        return {**body.get("values", {}), **({"weights": body["weights"]} if "weights" in body else {})}

    @app.route("/ob-profiles/api/profiles", methods=["GET", "POST"])
    def ob_profile_list():
        if request.method == "POST":
            pid, _ = core.save_profile(None, _profile_body())
            return ok(**profile_payload(pid))
        return ok(profiles=core.list_profiles())

    @app.route("/ob-profiles/api/profiles/<pid>", methods=["GET", "PUT", "DELETE"])
    def ob_profile(pid):
        try:
            if request.method == "DELETE":
                core.delete_profile(pid)
                return ok(profiles=core.list_profiles())
            if request.method == "PUT":
                core.save_profile(pid, _profile_body())
            return ok(**profile_payload(pid))
        except KeyError as e:
            return fail(e, 404)

    @app.route("/ob-profiles/api/profiles/<pid>/consents", methods=["POST"])
    def ob_profile_consents(pid):
        body = request.get_json(force=True) or {}
        try:
            created = core.create_consents(pid, body.get("area", "AIS"), body.get("count", 1), body.get("ptype"),
                                           body.get("role") or "payment")
        except Exception as e:  # noqa: BLE001
            return fail(e)
        return ok(created=created, tokens=core.token_overview(pid))

    @app.route("/ob-profiles/api/profiles/<pid>/catalogue")
    def ob_profile_catalogue(pid):
        try:
            return ok(**attest_catalogue.catalogue(core.get_run(pid), pid))
        except KeyError as e:
            return fail(str(e).strip("'\""), 404)

    @app.route("/ob-profiles/api/profiles/<pid>/headless", methods=["POST"])
    def ob_profile_headless(pid):
        body = request.get_json(force=True) or {}
        try:
            result = core.headless_authorise(pid, body.get("state", ""))
        except Exception as e:  # noqa: BLE001
            return fail(e)
        return ok(result=result, tokens=core.token_overview(pid))

    @app.route("/ob-profiles/api/profiles/<pid>/consent-json", methods=["POST"])
    def ob_profile_consent_json(pid):
        body = request.get_json(force=True) or {}
        area, payment_type = body.get("area"), body.get("payment_type", "domestic")
        if area not in ("AIS", "PIS", "CoF") or (area == "PIS" and payment_type not in core.PAYMENT_TYPES):
            return fail("Choose an AIS, PIS or CoF consent type.")
        try:
            run = core.get_run(pid)
            run.update({k: v for k, v in body.get("values", {}).items() if core.PROFILE_FIELDS.get(k, {}).get("testdata")})
            run.update(ais_use_json="No", pis_use_json="No", cof_use_json="No")
            if area == "AIS":
                path, defaults = "/account-access-consents", core.account_consent_body(run, template=True)
            elif area == "CoF":
                path, defaults = "/funds-confirmation-consents", core.cof_consent_body(run)
            else:
                path = "/" + core.PAYMENT_TYPES[payment_type]["consent"]
                defaults, _ = core.payment_consent_body_for(run, payment_type)
            return ok(body=attest_schema.consent_json_example(run["version"], area, path, core.consent_json_defaults(defaults)))
        except (KeyError, ValueError, TypeError, core.FlowError) as e:
            return fail(e)

    @app.route("/ob-profiles/api/profiles/<pid>/tokens", methods=["GET", "POST"])
    def ob_profile_tokens(pid):
        if request.method == "POST":
            body = request.get_json(force=True) or {}
            if body.get("renew"):   # Run preview: renew tokens that expire soon, before starting
                try:
                    ids = body.get("consent_ids")
                    res = core.renew_tokens(pid, consent_ids=set(map(str, ids)) if isinstance(ids, list) else None)
                except (KeyError, ValueError, core.FlowError) as e:
                    return fail(e)
                return ok(tokens=core.token_overview(pid), renewed=res["renewed"],
                          failed=[{"area": a.upper(), "consent_id": c, "error": err[:200]} for a, c, err in res["failed"]],
                          stuck=len(res["stuck"]))
            try:
                if body.get("submit_now"):
                    core.submit_payment_now(pid, body.get("consent_id"))
                elif "payment_id" in body:
                    core.mark_paid(pid, body.get("consent_id"), body["payment_id"], body.get("access_token", ""))
                elif body.get("role"):
                    core.set_consent_role(pid, body.get("consent_id"), body["role"])
                else:
                    core.remove_tokens(pid, body.get("area"), body.get("consent_id"))
            except (ValueError, core.FlowError) as e:
                return fail(e)
        return ok(tokens=core.token_overview(pid))

    @app.route("/ob-profiles/api/profiles/<pid>/export")
    def ob_profile_export(pid):
        secrets_ = request.args.get("secrets") == "1"
        name = core.slug(core.get_profile(pid).get("name")) + ("-with-secrets" if secrets_ else "") + ".yaml"
        return Response(core.export_profile(pid, secrets_), mimetype="application/x-yaml",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.route("/ob-profiles/api/import", methods=["POST"])
    def ob_profile_import():
        try:
            pid, notes = core.import_profile((request.get_json(force=True) or {}).get("text", ""))
        except Exception as e:  # noqa: BLE001
            return fail(f"Could not read that profile: {e}")
        return ok(notes=notes, **profile_payload(pid))


    # ------------------------------------------------------------- run history ----
    import importlib.util
    import subprocess
    import sys
    import zipfile
    from flask import send_file

    exemption_config = os.getenv("OB_EXEMPTION_CONFIG", os.path.join(os.getcwd(), "exemption_config.yaml"))
    has_pdf = importlib.util.find_spec("playwright") is not None

    @app.route("/ob-profiles/api/profiles/<pid>/runs")
    def ob_profile_runs(pid):
        return ok(runs=core.list_runs(pid, with_kpis=True), has_pdf=has_pdf)

    @app.route("/ob-runs/<run_id>/<kind>")
    def ob_run_file(run_id, kind):
        try:
            d = core.run_dir(run_id)
        except KeyError:
            return Response("Unknown run", status=404, mimetype="text/plain")
        prefix = os.path.join(d, "run")
        info = {}
        try:
            info = json.load(open(os.path.join(d, "run.json")))
        except Exception:  # noqa: BLE001
            pass
        label = " – ".join(x for x in (info.get("tenant_name"), info.get("profile_name")) if x)
        if kind == "csv":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                generated = dict(conformance_csv(d))
                for f in sorted(os.listdir(d)):
                    if f.endswith(".csv") and f not in generated:
                        z.write(os.path.join(d, f), f)
                for name, contents in generated.items():
                    z.writestr(name, contents)
            buf.seek(0)
            return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"run-{run_id}-data.zip")
        if kind in ("report", "summary"):
            out = f"{prefix}_report.html" if kind == "report" else f"{prefix}_summary.md"
            if not os.path.exists(out):
                subprocess.run([sys.executable, os.path.join(HERE, "report.py"), prefix, "--env", label or run_id],
                               cwd=HERE, capture_output=True, text=True)
        elif kind in ("exemption", "exemption-pdf"):
            if not os.path.exists(exemption_config):
                return Response(f"Exemption config not found: {exemption_config}", mimetype="text/plain")
            out = f"{prefix}_exemption_report." + ("pdf" if kind == "exemption-pdf" else "html")
            if not os.path.exists(out):
                cmd = [sys.executable, os.path.join(HERE, "exemption_report.py"), prefix, "--config", exemption_config]
                if kind == "exemption-pdf":
                    cmd.append("--pdf")
                subprocess.run(cmd, cwd=HERE, capture_output=True, text=True)
        else:
            return Response("Unknown report", status=404, mimetype="text/plain")
        if not os.path.exists(out):
            return Response("The report could not be created for this run.", mimetype="text/plain")
        return send_file(out, as_attachment=kind in ("summary", "exemption-pdf"),
                         download_name=f"run-{run_id}-{os.path.basename(out)[4:]}")

    @app.route("/ob-runs/<run_id>/report-pdf", methods=["GET", "HEAD"])
    def ob_run_pdf(run_id):
        if not has_pdf:
            return Response("PDF rendering needs Playwright: pip install playwright && playwright install chromium",
                            status=501, mimetype="text/plain")
        try:
            d = core.run_dir(run_id)
        except KeyError:
            return Response("Unknown run", status=404, mimetype="text/plain")
        if request.method == "HEAD":
            return Response("", status=200)
        prefix = os.path.join(d, "run")
        html_path, pdf_path = f"{prefix}_report.html", f"{prefix}_report.pdf"
        live = not os.path.exists(os.path.join(d, "run.json"))   # still running: rebuild from the latest numbers
        if live or not os.path.exists(html_path):
            subprocess.run([sys.executable, os.path.join(HERE, "report.py"), prefix], cwd=HERE, capture_output=True, text=True)
        if live or not os.path.exists(pdf_path) or os.path.getmtime(pdf_path) < os.path.getmtime(html_path):
            script = ("import sys\nfrom playwright.sync_api import sync_playwright\n"
                      "with sync_playwright() as p:\n"
                      "    b = p.chromium.launch(); pg = b.new_page(); pg.goto('file://' + sys.argv[1])\n"
                      "    pg.emulate_media(media='print')\n"
                      "    pg.pdf(path=sys.argv[2], format='A4', print_background=True,\n"
                      "           margin={'top': '14mm', 'bottom': '14mm', 'left': '12mm', 'right': '12mm'})\n"
                      "    b.close()\n")
            proc = subprocess.run([sys.executable, "-c", script, html_path, pdf_path], capture_output=True, text=True,
                                  timeout=120)
            if proc.returncode != 0 or not os.path.exists(pdf_path):
                return Response("The PDF could not be created: " + (proc.stderr or "")[-300:], status=500,
                                mimetype="text/plain")
        return send_file(pdf_path, mimetype="application/pdf", as_attachment=True,
                         download_name=f"open-banking-api-stress-test-{run_id}.pdf")

    @app.route("/ob-runs/<run_id>", methods=["DELETE"])
    def ob_run_delete(run_id):
        try:
            core.delete_run(run_id)
        except KeyError as e:
            return fail(e, 404)
        except ValueError as e:
            return fail(e, 409)
        return ok()
