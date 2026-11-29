#!/usr/bin/env python3
"""Ozone Attestation from the console.

  attest.py list                                   test profiles in this data folder and whether they're ready
  attest.py run   --profile NAME                   run a test profile as configured; exit 0 passed, 1 failed, 2 error
  attest.py smoke --profile NAME [--duration 30s] [--users 2]
                                                   a short run: e.g. right after a redeployment
  attest.py agent --server URL --token TOKEN [--name NAME] [--smoke-profile NAME]
                                                   run as an agent of a central Ozone Attestation: pick up runs,
                                                   execute them here and send the results back

Common options: --junit FILE (JUnit XML for CI), --json FILE (summary), --quiet.
Runs use the data in the current folder (in Docker: /data), like the web app, and appear in its run history.
"""
import argparse
import glob
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "2.1.0"
TTY = sys.stdout.isatty() and not os.getenv("NO_COLOR")
C = {k: (v if TTY else "") for k, v in {"g": "\033[32m", "r": "\033[31m", "y": "\033[33m", "b": "\033[1m",
                                         "d": "\033[2m", "x": "\033[0m"}.items()}
LOG_LINE = re.compile(r"^\[[^\]]+\] [^/]+/(INFO|WARNING|ERROR)/[\w.]+: (.*)$")


def say(text="", quiet=False):
    if not quiet:
        print(text, flush=True)


# ------------------------------------------------------------------ running ----
def run_profile(profile, *, smoke=False, duration=None, users=None, quiet=False, env_extra=None, workdir=None,
                on_line=None):
    """Run a test profile headless with Locust in `workdir` (default: here). Returns (run_id or None, exit code)."""
    workdir = workdir or os.getcwd()
    before = set(os.listdir(os.path.join(workdir, "results"))) if os.path.isdir(os.path.join(workdir, "results")) else set()
    cmd = [sys.executable, "-m", "locust", "-f", os.path.join(HERE, "locustfile.py"), "--headless", "--only-summary",
           "--ob-profile", profile]
    if smoke or users:
        n = str(users or 2)
        cmd += ["-u", n, "-r", n]
    if smoke or duration:
        cmd += ["-t", duration or "30s"]
    env = {**os.environ, **(env_extra or {})}
    proc = subprocess.Popen(cmd, cwd=workdir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            bufsize=1)

    def forward(sig, _):
        proc.send_signal(sig)
    old = signal.signal(signal.SIGINT, forward) if threading.current_thread() is threading.main_thread() else None
    try:
        for line in proc.stdout:
            m = LOG_LINE.match(line.rstrip())
            if m:
                level, text = m.groups()
                if on_line:
                    on_line(text)
                colour = C["r"] if level == "ERROR" else C["y"] if level == "WARNING" else C["d"]
                say(f"{colour}  {text}{C['x']}", quiet)
            elif line.startswith("Traceback") or line.startswith("ModuleNotFoundError") or line.startswith("locust: error"):
                say(f"{C['r']}  {line.rstrip()}{C['x']}", quiet)
        code = proc.wait()
    finally:
        if old is not None:
            signal.signal(signal.SIGINT, old)
    after = set(os.listdir(os.path.join(workdir, "results"))) if os.path.isdir(os.path.join(workdir, "results")) else set()
    new = sorted(x for x in after - before if os.path.exists(os.path.join(workdir, "results", x, "run.json")))
    return (new[-1] if new else None), code


def summarise(run_id, workdir=None):
    """What a finished run found, from its saved files."""
    d = os.path.join(workdir or os.getcwd(), "results", run_id)
    with open(os.path.join(d, "run.json")) as fh:
        rec = json.load(fh)
    s = rec.get("summary") or {}
    suites = {}
    for key, title in (("functional", "Functional conformance"), ("fapi", "FAPI security")):
        try:
            with open(os.path.join(d, f"run_{key}.json")) as fh:
                r = json.load(fh)
            suites[key] = {"title": title, "counts": r.get("counts") or {}, "results": r.get("results") or []}
        except (OSError, ValueError):
            pass
    try:
        with open(os.path.join(d, "run_schema.json")) as fh:
            sc = json.load(fh)
        suites["schema"] = {"title": "Schema conformance", "validated": sc.get("validated", 0), "failed": sc.get("failed", 0)}
    except (OSError, ValueError):
        pass
    return {"run_id": run_id, "profile": rec.get("profile_name"), "tenant": rec.get("tenant_name"),
            "verdict": s.get("verdict") or "No verdict", "verdict_text": s.get("verdict_text") or "",
            "requests": s.get("requests"), "rps": s.get("rps"), "p95_ms": s.get("p95_ms"), "error_pct": s.get("error_pct"),
            "duration_s": rec.get("elapsed_s") or s.get("duration_s"), "suites": suites}


def print_summary(r, quiet=False):
    ok = r["verdict"] == "Passed"
    mark = f"{C['g']}✔ PASSED{C['x']}" if ok else f"{C['r']}✘ {r['verdict'].upper()}{C['x']}"
    say("", quiet)
    say(f"{C['b']}{mark}{C['b']}  {r['profile']} · {r['tenant']}{C['x']}", quiet)
    if r["verdict_text"]:
        say(f"  {r['verdict_text']}", quiet)
    if r.get("requests"):
        say(f"  Load: {r['requests']:,} requests · {r['rps']} req/s · p95 {r['p95_ms']} ms · {r['error_pct']}% not OK (4xx/5xx)", quiet)
    for key, sx in r["suites"].items():
        if "counts" in sx:
            c = sx["counts"]
            bad = c.get("failed", 0) + c.get("error", 0)
            say(f"  {sx['title']}: {c.get('passed', 0)} passed, {C['r'] if bad else ''}{bad} failed{C['x']}, "
                f"{c.get('warning', 0)} warnings, {c.get('skipped', 0)} skipped", quiet)
            for t in [t for t in sx["results"] if t["status"] in ("failed", "error")][:8]:
                say(f"    {C['r']}✘{C['x']} {t['title']}  {C['d']}{(t.get('actual') or '')[:90]}{C['x']}", quiet)
        else:
            say(f"  {sx['title']}: {sx['validated']:,} responses validated, {sx['failed']:,} failed", quiet)
    say(f"  Run {r['run_id']} · open it in the web app under Run a test → Recent runs", quiet)


def write_junit(path, r):
    from xml.sax.saxutils import escape, quoteattr
    cases = []
    for key, sx in r["suites"].items():
        for t in sx.get("results", []):
            body = ""
            if t["status"] in ("failed", "error"):
                body = f"<failure message={quoteattr((t.get('actual') or '')[:300])}>{escape(t.get('expected') or '')}</failure>"
            elif t["status"] == "skipped":
                body = f"<skipped message={quoteattr((t.get('actual') or '')[:300])}/>"
            cases.append(f"<testcase classname={quoteattr(key + '.' + (t.get('area') or ''))} name={quoteattr(t['title'])}>{body}</testcase>")
        if "validated" in sx:
            body = f"<failure message=\"{sx['failed']} responses failed schema validation\"/>" if sx["failed"] else ""
            cases.append(f"<testcase classname=\"schema\" name=\"Schema conformance\">{body}</testcase>")
    if r.get("requests"):
        body = "" if r["verdict"] == "Passed" or r["suites"] else f"<failure message={quoteattr(r['verdict_text'])}/>"
        cases.append(f"<testcase classname=\"performance\" name=\"Performance\">{body}</testcase>")
    fails = sum("<failure" in c for c in cases)
    with open(path, "w") as fh:
        fh.write(f"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<testsuite name={quoteattr('Ozone Attestation: ' + (r['profile'] or ''))} "
                 f"tests=\"{len(cases)}\" failures=\"{fails}\">\n" + "\n".join(cases) + "\n</testsuite>\n")


def cmd_list(_):
    import ob_core as core
    rows = core.list_profiles()
    if not rows:
        print("No test profiles in this data folder.")
        return 0
    for p in rows:
        state = f"{C['g']}ready{C['x']}" if p.get("ready") else f"{C['y']}not ready{C['x']}"
        print(f"  {p['name']:<40} {p.get('tenant_name') or '':<30} {state}   ({p['id']})")
    return 0


def cmd_run(a, smoke=False):
    import ob_core as core
    try:
        pid = core.resolve_profile(a.profile)
        p = core.get_profile(pid)
    except KeyError as e:
        print(f"{C['r']}{e}{C['x']}", file=sys.stderr)
        return 2
    issues = core.validate_profile(core.get_run(pid))
    if issues:
        print(f"{C['r']}The test profile isn't ready:{C['x']}", file=sys.stderr)
        for i in issues:
            print(f"  - {i}", file=sys.stderr)
        return 2
    say(f"{C['b']}{'Smoke test' if smoke else 'Run'}: {p.get('name')}{C['x']}", a.quiet)
    run_id, code = run_profile(pid, smoke=smoke, duration=a.duration, users=a.users, quiet=a.quiet,
                               env_extra={"OB_STARTED_BY": "console smoke" if smoke else "console",
                                          "OB_STARTED_BY_USER": os.getenv("OB_STARTED_BY_USER", "")})
    if not run_id:
        print(f"{C['r']}The run didn't save any results (exit code {code}).{C['x']}", file=sys.stderr)
        return 2
    r = summarise(run_id)
    print_summary(r, a.quiet)
    if a.json:
        with open(a.json, "w") as fh:
            json.dump(r, fh, indent=2, default=str)
    if a.junit:
        write_junit(a.junit, r)
    return 0 if r["verdict"] == "Passed" else 1


# -------------------------------------------------------------------- agent ----
class Central:
    """The central Ozone Attestation this agent works for."""

    def __init__(self, server, token, verify=True):
        import requests
        self.base = server.rstrip("/") + "/ob-agents/api/agent"
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json",
                               "User-Agent": f"ozone-attestation-agent/{VERSION}"})
        self.s.verify = verify

    def post(self, path, **kw):
        r = self.s.post(self.base + path, timeout=kw.pop("timeout", 30), **kw)
        try:
            j = r.json()
        except ValueError:
            j = {"ok": False, "error": f"HTTP {r.status_code}"}
        if r.status_code >= 400 or not j.get("ok", False):
            raise RuntimeError(j.get("error") or f"HTTP {r.status_code}")
        return j


def _job_env(jobdir):
    return {"OB_TENANTS_FILE": os.path.join(jobdir, "ob_tenants.json"), "OB_TOKENS_FILE": os.path.join(jobdir, "ob_tokens.json"),
            "OB_PROFILES_FILE": os.path.join(jobdir, "ob_profiles.json"), "OB_APP_DB": os.path.join(jobdir, "ob_app.db"),
            "OB_LOGS_DB": os.path.join(jobdir, "ob_logs.db"), "OB_PROFILE": ""}


def cmd_prepare(a):
    """Inside a job folder: import the tenant, profile and tokens the central app sent."""
    import ob_core as core
    with open(a.job) as fh:
        job = json.load(fh)
    tid, _ = core.import_tenant(job["tenant"])
    pid, _ = core.import_profile(job["profile"])
    core.save_profile(pid, {"tenant": tid})
    if job.get("tokens"):
        core.update_tokens(lambda s: s.__setitem__(pid, job["tokens"]))
    print(pid)
    return 0


def run_job(central, job, workroot, quiet):
    jid = job["id"]
    jobdir = tempfile.mkdtemp(prefix=f"job-{jid}-", dir=workroot)
    os.chmod(jobdir, 0o700)
    state = {"line": "Preparing", "last": 0}
    try:
        with open(os.path.join(jobdir, "job.json"), "w") as fh:
            json.dump(job, fh)
        env = {**os.environ, **_job_env(jobdir)}
        prep = subprocess.run([sys.executable, os.path.join(HERE, "attest.py"), "prepare-job", "job.json"], cwd=jobdir,
                              env=env, capture_output=True, text=True)
        if prep.returncode != 0:
            raise RuntimeError("Couldn't set up the run here: " + (prep.stderr or prep.stdout).strip()[-400:])
        pid = prep.stdout.strip().splitlines()[-1]
        central.post(f"/jobs/{jid}/progress", json={"state": "running", "message": "Started"})

        def on_line(text):
            state["line"] = text
            if time.time() - state["last"] > 5:
                state["last"] = time.time()
                try:
                    central.post(f"/jobs/{jid}/progress", json={"state": "running", "message": text[:300]})
                except Exception:  # noqa: BLE001 - progress is best effort
                    pass
        o = job.get("options") or {}
        run_id, code = run_profile(pid, smoke=job.get("kind") == "smoke", duration=o.get("duration"), users=o.get("users"),
                                   quiet=quiet, workdir=jobdir, on_line=on_line,
                                   env_extra={**_job_env(jobdir), "OB_STARTED_BY": "agent",
                                              "OB_STARTED_BY_USER": job.get("created_by") or ""})
        if not run_id:
            raise RuntimeError(f"The run saved no results (exit code {code}). Last message: {state['line']}")
        r = summarise(run_id, jobdir)
        print_summary(r, quiet)
        zpath = os.path.join(jobdir, "result.zip")
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for f in glob.glob(os.path.join(jobdir, "results", run_id, "*")):
                if os.path.isfile(f):
                    z.write(f, os.path.basename(f))
        tokens = {}
        try:
            with open(os.path.join(jobdir, "ob_tokens.json")) as fh:
                tokens = json.load(fh).get(pid) or {}
        except (OSError, ValueError):
            pass
        with open(zpath, "rb") as fh:
            central.post(f"/jobs/{jid}/result", files={"result": ("result.zip", fh, "application/zip")},
                         data={"run_id": run_id, "verdict": r["verdict"], "tokens": json.dumps(tokens)}, timeout=300)
        say(f"{C['g']}Results sent to the central app.{C['x']}", quiet)
    except Exception as e:  # noqa: BLE001
        say(f"{C['r']}Job {jid} failed: {e}{C['x']}", quiet)
        try:
            central.post(f"/jobs/{jid}/progress", json={"state": "failed", "message": str(e)[:500]})
        except Exception:  # noqa: BLE001
            pass
    finally:
        shutil.rmtree(jobdir, ignore_errors=True)   # it held the tenant's secrets


def cmd_agent(a):
    verify = False if a.insecure else (a.ca or True)
    central = Central(a.server, a.token, verify)
    workroot = os.path.abspath(a.workdir or os.path.join(os.getcwd(), "agent-jobs"))
    os.makedirs(workroot, exist_ok=True)
    info = {"version": VERSION, "hostname": socket.gethostname(), "platform": platform.platform(), "name": a.name or ""}
    say(f"{C['b']}Ozone Attestation agent {VERSION}{C['x']} · {info['hostname']} → {a.server}", a.quiet)
    smoke_asked = False
    failures = 0
    stop = {"now": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.__setitem__("now", True))
    while not stop["now"]:
        try:
            j = central.post("/poll", json={**info, "status": "idle"})
            if failures:
                say(f"{C['g']}Connected again.{C['x']}", a.quiet)
            failures = 0
            if a.smoke_profile and not smoke_asked:
                central.post("/smoke", json={"profile": a.smoke_profile})
                smoke_asked = True
                say(f"Smoke test of {a.smoke_profile!r} requested.", a.quiet)
                continue
            job = j.get("job")
            if job:
                say(f"{C['b']}Job {job['id']}: {job.get('kind', 'run')} of {job.get('profile_name')}{C['x']}", a.quiet)
                run_job(central, job, workroot, a.quiet)
                if a.once:
                    return 0
                continue
            if a.once and smoke_asked:
                time.sleep(2)
                continue
        except KeyboardInterrupt:
            return 0
        except Exception as e:  # noqa: BLE001
            failures += 1
            if failures in (1, 5) or failures % 60 == 0:
                say(f"{C['y']}Can't reach the central app: {e}{C['x']}", a.quiet)
        time.sleep(min(5 * (1 + min(failures, 6)), 30) if failures else a.poll)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="attest.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list test profiles")
    for name in ("run", "smoke"):
        sp = sub.add_parser(name, help="run a test profile" if name == "run" else "a short run of a test profile")
        sp.add_argument("--profile", default=os.getenv("OB_SMOKE_PROFILE" if name == "smoke" else "OB_PROFILE", ""),
                        help="test profile name or id")
        sp.add_argument("--duration", default=None, help="run time, e.g. 30s or 2m (smoke default 30s)")
        sp.add_argument("--users", type=int, default=None, help="concurrent users (smoke default 2)")
        sp.add_argument("--junit", help="write JUnit XML here")
        sp.add_argument("--json", help="write the summary as JSON here")
        sp.add_argument("--quiet", action="store_true")
    ag = sub.add_parser("agent", help="work for a central Ozone Attestation")
    ag.add_argument("--server", default=os.getenv("OB_AGENT_SERVER", ""), help="the central app's address")
    ag.add_argument("--token", default=os.getenv("OB_AGENT_TOKEN", ""), help="this agent's token (Agents page)")
    ag.add_argument("--name", default=os.getenv("OB_AGENT_NAME", ""))
    ag.add_argument("--smoke-profile", default=os.getenv("OB_SMOKE_PROFILE", ""),
                    help="ask the central app for a smoke test of this profile when the agent starts")
    ag.add_argument("--workdir", default=os.getenv("OB_AGENT_WORKDIR", ""))
    ag.add_argument("--poll", type=float, default=float(os.getenv("OB_AGENT_POLL", "5")))
    ag.add_argument("--ca", default=os.getenv("OB_AGENT_CA", ""), help="CA file for the central app's certificate")
    ag.add_argument("--insecure", action="store_true", help="don't verify the central app's certificate")
    ag.add_argument("--once", action="store_true", help="exit after one job")
    ag.add_argument("--quiet", action="store_true")
    pj = sub.add_parser("prepare-job")
    pj.add_argument("job")
    a = ap.parse_args(argv)
    sys.path.insert(0, HERE)
    if a.cmd == "list":
        return cmd_list(a)
    if a.cmd in ("run", "smoke"):
        if not a.profile:
            ap.error("--profile is required")
        return cmd_run(a, smoke=a.cmd == "smoke")
    if a.cmd == "agent":
        if not a.server or not a.token:
            ap.error("--server and --token are required (or OB_AGENT_SERVER / OB_AGENT_TOKEN)")
        return cmd_agent(a)
    if a.cmd == "prepare-job":
        return cmd_prepare(a)
    return 2


if __name__ == "__main__":
    sys.exit(main())
