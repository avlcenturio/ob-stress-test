"""Agents: other Ozone Attestation installs that run tests for this one (the central app).

An agent is registered on the Agents page and gets a token (shown once, stored hashed). It polls the central app,
picks up queued runs, executes them where it is (close to the financial institution, or on another network) and
sends the results back; they appear in Recent runs here with the agent's name.

A job carries what the run needs: the tenant profile and test profile (with their secrets and certificates) and the
test profile's stored tokens. The agent deletes them when the run is done. Tokens the run used up or renewed are
merged back here.

Tables live in ob_app.db (with the users).
"""
import hashlib
import hmac
import io
import json
import os
import secrets
import shutil
import time
import uuid
import zipfile

import ob_core as core
import ob_users

ONLINE_S = 30                    # seen within this many seconds = online
RESULT_LIMIT = 300 * 1024 * 1024  # largest result upload accepted
JOB_STATES = ("queued", "sent", "running", "done", "failed", "cancelled")


def _db():
    return ob_users._db()


def init():
    with _db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
          id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT NOT NULL, created REAL, created_by TEXT,
          last_seen REAL, version TEXT, hostname TEXT, platform TEXT, status TEXT, smoke_profile TEXT DEFAULT '',
          disabled INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS agent_jobs (
          id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, kind TEXT, profile_id TEXT, profile_name TEXT, options TEXT,
          state TEXT, created REAL, created_by TEXT, sent REAL, finished REAL, message TEXT, run_id TEXT, verdict TEXT);
        CREATE INDEX IF NOT EXISTS agent_jobs_agent ON agent_jobs(agent_id, created);
        """)


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _public(a):
    a = dict(a)
    a.pop("token_hash", None)
    a["online"] = bool(a.get("last_seen")) and time.time() - a["last_seen"] < ONLINE_S and not a.get("disabled")
    return a


def list_agents():
    with _db() as con:
        agents = [_public(r) for r in con.execute("SELECT * FROM agents ORDER BY name")]
        jobs = [dict(r) for r in con.execute("SELECT * FROM agent_jobs ORDER BY created DESC LIMIT 100")]
    for j in jobs:
        j["options"] = json.loads(j["options"] or "{}")
    for a in agents:
        a["current"] = next((j for j in jobs if j["agent_id"] == a["id"] and j["state"] in ("sent", "running")), None)
        a["queued"] = sum(1 for j in jobs if j["agent_id"] == a["id"] and j["state"] == "queued")
    return agents, jobs


def create_agent(name, by="", smoke_profile=""):
    name = (name or "").strip()
    if not name:
        raise ValueError("Give the agent a name, e.g. the server or network it runs on.")
    token = "oba_" + secrets.token_urlsafe(32)
    aid = uuid.uuid4().hex[:12]
    with _db() as con:
        if con.execute("SELECT 1 FROM agents WHERE name = ? COLLATE NOCASE", (name,)).fetchone():
            raise ValueError("An agent with that name already exists.")
        con.execute("INSERT INTO agents (id, name, token_hash, created, created_by, status, smoke_profile) VALUES (?,?,?,?,?,?,?)",
                    (aid, name, _hash(token), time.time(), by, "never connected", smoke_profile or ""))
    return aid, token


def update_agent(aid, values):
    with _db() as con:
        a = con.execute("SELECT * FROM agents WHERE id = ?", (aid,)).fetchone()
        if not a:
            raise ValueError("Unknown agent.")
        if "name" in values and values["name"].strip():
            con.execute("UPDATE agents SET name = ? WHERE id = ?", (values["name"].strip(), aid))
        if "smoke_profile" in values:
            con.execute("UPDATE agents SET smoke_profile = ? WHERE id = ?", (values["smoke_profile"] or "", aid))
        if "disabled" in values:
            con.execute("UPDATE agents SET disabled = ? WHERE id = ?", (1 if values["disabled"] else 0, aid))
    token = None
    if values.get("new_token"):
        token = "oba_" + secrets.token_urlsafe(32)
        with _db() as con:
            con.execute("UPDATE agents SET token_hash = ? WHERE id = ?", (_hash(token), aid))
    return token


def delete_agent(aid):
    with _db() as con:
        con.execute("UPDATE agent_jobs SET state = 'cancelled', message = 'Agent deleted' WHERE agent_id = ? AND state IN ('queued','sent','running')", (aid,))
        con.execute("DELETE FROM agents WHERE id = ?", (aid,))


def agent_for_token(token):
    if not token:
        return None
    h = _hash(token)
    with _db() as con:
        for r in con.execute("SELECT * FROM agents WHERE disabled = 0"):
            if hmac.compare_digest(r["token_hash"], h):
                return dict(r)
    return None


# -------------------------------------------------------------------- jobs ----
def queue_job(agent_id, profile_id, by="", kind="run", options=None):
    p = core.get_profile(profile_id)
    run = core.get_run(profile_id)
    issues = core.validate_profile(run)
    if issues:
        raise ValueError("The test profile isn't ready: " + "; ".join(issues[:3]))
    with _db() as con:
        if not con.execute("SELECT 1 FROM agents WHERE id = ? AND disabled = 0", (agent_id,)).fetchone():
            raise ValueError("Unknown or disabled agent.")
        jid = uuid.uuid4().hex[:12]
        con.execute("INSERT INTO agent_jobs (id, agent_id, kind, profile_id, profile_name, options, state, created, created_by) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", (jid, agent_id, kind, profile_id, p.get("name"), json.dumps(options or {}),
                                                   "queued", time.time(), by))
    return jid


def cancel_job(jid):
    with _db() as con:
        con.execute("UPDATE agent_jobs SET state = 'cancelled', finished = ?, message = 'Cancelled' "
                    "WHERE id = ? AND state IN ('queued','sent','running')", (time.time(), jid))


def poll(agent, info):
    """The agent checks in: record what it says, hand it the next queued job (with everything the run needs)."""
    now = time.time()
    with _db() as con:
        con.execute("UPDATE agents SET last_seen = ?, version = ?, hostname = ?, platform = ?, status = ? WHERE id = ?",
                    (now, str(info.get("version", ""))[:40], str(info.get("hostname", ""))[:120],
                     str(info.get("platform", ""))[:160], str(info.get("status", "idle"))[:40], agent["id"]))
        # a job sent long ago without news is treated as lost
        con.execute("UPDATE agent_jobs SET state = 'failed', finished = ?, message = 'The agent stopped reporting' "
                    "WHERE agent_id = ? AND state IN ('sent') AND sent < ?", (now, agent["id"], now - 600))
        row = con.execute("SELECT * FROM agent_jobs WHERE agent_id = ? AND state = 'queued' ORDER BY created LIMIT 1",
                          (agent["id"],)).fetchone()
        if not row:
            return None
        con.execute("UPDATE agent_jobs SET state = 'sent', sent = ?, message = 'Sent to the agent' WHERE id = ? AND state = 'queued'",
                    (now, row["id"]))
    job = dict(row)
    try:
        p = core.get_profile(job["profile_id"])
        return {"id": job["id"], "kind": job["kind"], "profile_name": job["profile_name"], "created_by": job["created_by"],
                "options": json.loads(job["options"] or "{}"),
                "tenant": core.export_tenant(p["tenant"], True), "profile": core.export_profile(job["profile_id"], True),
                "tokens": core.load_tokens().get(job["profile_id"]) or {}}
    except KeyError as e:
        progress(agent, job["id"], "failed", f"The test profile is gone: {e}")
        return None


def progress(agent, jid, state, message=""):
    if state not in ("running", "failed"):
        raise ValueError("Unknown state.")
    with _db() as con:
        n = con.execute("UPDATE agent_jobs SET state = ?, message = ?, finished = CASE WHEN ? = 'failed' THEN ? ELSE finished END "
                        "WHERE id = ? AND agent_id = ? AND state IN ('sent','running')",
                        (state, (message or "")[:500], state, time.time(), jid, agent["id"])).rowcount
        if state == "running":
            con.execute("UPDATE agents SET status = 'running' WHERE id = ?", (agent["id"],))
    return n > 0


def smoke_request(agent, profile):
    pid = core.resolve_profile(profile or agent.get("smoke_profile") or "")
    return queue_job(agent["id"], pid, by=f"agent {agent['name']} after start-up", kind="smoke")


def _merge_tokens(pid, returned):
    """Keep what the agent's run changed: used consents, recorded payments, renewed tokens."""
    if not isinstance(returned, dict):
        return

    def put(store):
        bucket = store.get(pid)
        if not bucket:
            return
        for area in ("ais", "pis", "cof"):
            back = {e.get("consent_id"): e for e in returned.get(area) or [] if isinstance(e, dict) and e.get("consent_id")}
            for e in bucket.get(area) or []:
                r = back.get(e.get("consent_id"))
                if not r:
                    continue
                for k in ("used", "payment_id", "role"):
                    if r.get(k) and not e.get(k):
                        e[k] = r[k]
                if r.get("expires_at", 0) > e.get("expires_at", 0) and r.get("access_token"):
                    e.update({k: r[k] for k in ("access_token", "refresh_token", "expires_at") if r.get(k)})
    core.update_tokens(put)


def accept_result(agent, jid, upload, run_id, verdict, tokens_json):
    """Unpack the agent's run into results/ (under a run ID free here) and finish the job."""
    with _db() as con:
        job = con.execute("SELECT * FROM agent_jobs WHERE id = ? AND agent_id = ?", (jid, agent["id"])).fetchone()
    if not job or job["state"] not in ("sent", "running"):
        raise ValueError("No such job in progress for this agent.")
    data = upload.read(RESULT_LIMIT + 1)
    if len(data) > RESULT_LIMIT:
        raise ValueError("The result is too large.")
    if not core.RUN_ID.match(run_id or ""):
        raise ValueError("Bad run ID.")
    rid, t = run_id, time.mktime(time.strptime(run_id, "%Y-%m-%d_%H%M%S"))
    while os.path.exists(os.path.join(core.RESULTS_DIR, rid)):   # an ID already used here: the next free second
        t += 1
        rid = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(t))
    target = os.path.join(core.RESULTS_DIR, rid)
    tmp = target + ".part"
    os.makedirs(tmp, exist_ok=True)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            total = 0
            for info in z.infolist():
                name = os.path.basename(info.filename)
                if not name or name != info.filename or name.startswith(".") or info.is_dir():
                    continue                         # flat files only: no paths, no hidden files
                total += info.file_size
                if total > RESULT_LIMIT * 4:
                    raise ValueError("The result unpacks too large.")
                with z.open(info) as src, open(os.path.join(tmp, name), "wb") as dst:
                    shutil.copyfileobj(src, dst)
        rec_path = os.path.join(tmp, "run.json")
        if not os.path.exists(rec_path):
            raise ValueError("The result has no run.json.")
        with open(rec_path) as fh:
            rec = json.load(fh)
        p = core.get_profile(job["profile_id"])
        tenant = core.get_tenant(p["tenant"]).get("name") if p.get("tenant") else rec.get("tenant_name")
        rec.update(profile_id=job["profile_id"], profile_name=p.get("name"), tenant_name=tenant,
                   started_by=f"agent {agent['name']}" + (" (smoke)" if job["kind"] == "smoke" else ""),
                   started_by_user=job["created_by"] or "", agent={"id": agent["id"], "name": agent["name"], "job": jid})
        with open(rec_path, "w") as fh:
            json.dump(rec, fh, indent=2)
        os.replace(tmp, target)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    try:
        _merge_tokens(job["profile_id"], json.loads(tokens_json or "{}"))
    except ValueError:
        pass
    with _db() as con:
        con.execute("UPDATE agent_jobs SET state = 'done', finished = ?, run_id = ?, verdict = ?, message = ? WHERE id = ?",
                    (time.time(), rid, (verdict or "")[:40], "Results received", jid))
        con.execute("UPDATE agents SET status = 'idle' WHERE id = ?", (agent["id"],))
    return rid
