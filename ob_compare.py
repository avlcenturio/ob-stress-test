"""Compare runs: one run against another, or against the average of a profile's earlier runs, and trends over time.

Each metric has a direction (higher or lower is better) and a tolerance: changes inside it count as "same",
so normal run-to-run noise doesn't read as better or worse.
"""
import json
import os
import statistics

import ob_core as core

# key, label, unit, direction (+1 higher is better, -1 lower is better), tolerance kind: rel(ative %) or abs(olute points)
METRICS = [
    ("rps", "Throughput", "req/s", +1, "rel"),
    ("avg_ms", "Average response time", "ms", -1, "rel"),
    ("p95_ms", "95th percentile", "ms", -1, "rel"),
    ("error_pct", "Failed requests", "%", -1, "abs"),
    ("http_5xx_pct", "Server errors (5xx)", "%", -1, "abs"),
    ("functional_pct", "Functional tests passed", "%", +1, "abs"),
    ("fapi_pct", "FAPI checks passed", "%", +1, "abs"),
    ("schema_pct", "Schema conformance", "%", +1, "abs"),
]
ABS_TOLERANCE = 0.5          # percentage points for rates
_cache = {}


def _revision(run_id):
    try:
        return os.stat(os.path.join(core.run_dir(run_id), "run.json")).st_mtime_ns
    except (OSError, KeyError):
        return None


def run_metrics(run_id):
    """Compact numbers for one saved run, cached until its record changes."""
    rev = _revision(run_id)
    if rev is None:
        raise KeyError(f"Unknown run: {run_id}")
    hit = _cache.get(run_id)
    if hit and hit[0] == rev:
        return hit[1]
    dash = core.run_dashboard(run_id, include_history=False)
    with open(os.path.join(core.run_dir(run_id), "run.json")) as fh:
        record = json.load(fh)
    total, traffic = dash.get("total") or {}, dash.get("traffic") or {}
    requests = total.get("requests") or 0
    m = {k: None for k, *_ in METRICS}
    if requests:
        bench_rps = dash.get("benchmark_rps") if (dash.get("benchmarks") or {}).get("rps") is not None else None
        m.update(rps=round(bench_rps if bench_rps is not None else total.get("rps") or 0, 2),
                 avg_ms=round(total.get("avg_ms") or 0, 1), p95_ms=round(total.get("p95_ms") or 0, 1),
                 error_pct=round(100 * (total.get("failures") or 0) / requests, 2),
                 http_5xx_pct=round(100 * (traffic.get("http_5xx") or 0) / requests, 2))
    functional_cases = {}
    fn = dash.get("functional") or {}
    try:
        with open(os.path.join(core.run_dir(run_id), "run_functional.json")) as fh:
            for r in json.load(fh).get("results") or []:
                if r.get("id"):
                    functional_cases[r["id"]] = {"status": r.get("status"), "title": r.get("title") or r["id"],
                                                 "endpoint": r.get("endpoint") or ""}
    except (OSError, ValueError):
        pass
    if fn or functional_cases:
        counts = fn.get("counts") or {}
        tot = fn.get("total") or len(functional_cases)
        passed = counts.get("passed", sum(1 for c in functional_cases.values() if c["status"] == "passed"))
        m["functional_pct"] = round(100 * passed / tot, 2) if tot else None
    fa = dash.get("fapi") or {}
    if fa.get("results"):
        fa_ran = [r for r in fa["results"] if r.get("status") != "skipped"]
        if fa_ran:
            m["fapi_pct"] = round(100 * sum(r.get("status") == "passed" for r in fa_ran) / len(fa_ran), 2)
    fapi_cases = {r["id"]: {"status": r.get("status"), "title": r.get("title") or r["id"], "endpoint": r.get("endpoint") or ""}
                  for r in fa.get("results") or [] if r.get("id") and r.get("status") != "skipped"}
    schema = dash.get("schema") or {}
    if schema.get("validated"):
        m["schema_pct"] = round(100 * (schema["validated"] - schema.get("failed", 0)) / schema["validated"], 2)
    # Schema conformance per endpoint: it passes when every validated response matched the spec.
    schema_cases = {}
    for e in schema.get("endpoints") or []:
        if e.get("validated"):
            name = f"{e.get('method', '')} {e.get('path', '')}".strip()
            schema_cases[name] = {"status": "failed" if e.get("failed") else "passed", "title": name,
                                  "endpoint": f"{e.get('failed') or 0} of {e['validated']} responses failed" if e.get("failed") else ""}
    endpoints = {}
    for e in dash.get("endpoints") or []:
        if not e.get("requests"):
            continue
        endpoints[e["name"]] = {"requests": e["requests"], "avg_ms": round(e.get("avg_ms") or 0, 1),
                                "p95_ms": e.get("p95_ms"), "rps": e.get("rps"),
                                "error_pct": round(100 * (e.get("failures") or 0) / e["requests"], 2)}
    summary = record.get("summary") or {}
    out = {"id": run_id, "profile_id": record.get("profile_id"), "profile_name": record.get("profile_name"),
           "tenant_name": record.get("tenant_name"), "started": summary.get("started") or record.get("started_at"),
           "verdict": summary.get("verdict"), "requests": requests, "metrics": m, "endpoints": endpoints,
           "functional": functional_cases, "fapi": fapi_cases, "schema": schema_cases, "started_by": record.get("started_by_user") or ""}
    _cache[run_id] = (rev, out)
    return out


def _mean(values):
    v = [x for x in values if x is not None]
    return round(statistics.fmean(v), 2) if v else None


def average(runs, label):
    """A baseline made of several runs: mean of each number; a functional case passes if it passed in most runs."""
    m = {k: _mean(r["metrics"][k] for r in runs) for k, *_ in METRICS}
    names = {n for r in runs for n in r["endpoints"]}
    endpoints = {}
    for n in names:
        rows = [r["endpoints"][n] for r in runs if n in r["endpoints"]]
        endpoints[n] = {k: _mean(x.get(k) for x in rows) for k in ("requests", "avg_ms", "p95_ms", "rps", "error_pct")}
    def majority(suite):
        cases = {}
        for cid in {c for r in runs for c in r.get(suite) or {}}:
            seen = [r[suite][cid] for r in runs if cid in (r.get(suite) or {})]
            passed = sum(1 for c in seen if c["status"] == "passed")
            cases[cid] = {**seen[-1], "status": "passed" if passed * 2 > len(seen) else "failed"}
        return cases
    return {"id": None, "label": label, "runs": [r["id"] for r in runs], "metrics": m, "endpoints": endpoints,
            **{suite: majority(suite) for suite in SUITES}, "requests": _mean(r["requests"] for r in runs)}


def verdict(direction, kind, base, value, tolerance_pct):
    """better | worse | same | n/a, and the change."""
    if base is None or value is None:
        return "n/a", None, None
    delta = value - base
    pct = (delta / base * 100) if base else (0.0 if delta == 0 else None)
    if kind == "abs":
        noise = ABS_TOLERANCE
        moved = abs(delta) > noise
    else:
        moved = abs(pct) > tolerance_pct if pct is not None else delta != 0
    if not moved:
        return "same", delta, pct
    return ("better" if delta * direction > 0 else "worse"), delta, pct


SUITES = ("functional", "fapi", "schema")


def case_changes(base, cand):
    """Cases of one suite that started failing, started passing, or failed in both."""
    newly_failing, newly_passing, still_failing = [], [], 0
    for cid, c in cand.items():
        was = (base.get(cid) or {}).get("status")
        if c["status"] != "passed" and was == "passed":
            newly_failing.append({"id": cid, "title": c["title"], "endpoint": c["endpoint"], "status": c["status"]})
        elif c["status"] == "passed" and was and was != "passed":
            newly_passing.append({"id": cid, "title": c["title"], "endpoint": c["endpoint"]})
        elif c["status"] != "passed":
            still_failing += 1
    return {"newly_failing": newly_failing, "newly_passing": newly_passing, "still_failing": still_failing,
            "total": len(cand)}


def compare_pair(base, cand, tolerance_pct):
    metrics = []
    for key, label, unit, direction, kind in METRICS:
        b, v = base["metrics"].get(key), cand["metrics"].get(key)
        if b is None and v is None:
            continue
        ver, delta, pct = verdict(direction, kind, b, v, tolerance_pct)
        metrics.append({"key": key, "label": label, "unit": unit, "direction": direction, "base": b, "value": v,
                        "delta": None if delta is None else round(delta, 2),
                        "delta_pct": None if pct is None else round(pct, 1), "verdict": ver})
    endpoints = []
    for name in sorted(set(base["endpoints"]) | set(cand["endpoints"])):
        b, v = base["endpoints"].get(name), cand["endpoints"].get(name)
        row = {"name": name, "base": b, "value": v}
        if b and v:
            p95 = verdict(-1, "rel", b.get("p95_ms"), v.get("p95_ms"), tolerance_pct)
            err = verdict(-1, "abs", b.get("error_pct"), v.get("error_pct"), tolerance_pct)
            avg = verdict(-1, "rel", b.get("avg_ms"), v.get("avg_ms"), tolerance_pct)
            parts = [p95[0], err[0], avg[0]]
            row.update(p95_pct=None if p95[2] is None else round(p95[2], 1),
                       avg_pct=None if avg[2] is None else round(avg[2], 1),
                       err_delta=None if err[1] is None else round(err[1], 2),
                       verdict="worse" if "worse" in parts else "better" if "better" in parts else "same")
        else:
            row["verdict"] = "added" if v else "removed"
        endpoints.append(row)
    order = {"worse": 0, "added": 1, "removed": 2, "better": 3, "same": 4}
    endpoints.sort(key=lambda r: (order.get(r["verdict"], 5), -(abs(r.get("p95_pct") or 0))))
    suites = {suite: case_changes(base.get(suite) or {}, cand.get(suite) or {}) for suite in SUITES}
    score = {k: sum(1 for m in metrics if m["verdict"] == k) for k in ("better", "worse", "same")}
    if any(s["newly_failing"] for s in suites.values()):
        score["worse"] += 1
    overall = ("mixed" if score["better"] and score["worse"] else "worse" if score["worse"] else
               "better" if score["better"] else "same")
    return {"metrics": metrics, "endpoints": endpoints, "score": score, "verdict": overall, **suites}


def profile_runs(pid, before=None):
    """Saved runs of a profile, oldest first; with `before`, only runs that started before that run."""
    runs = [r for r in core.list_runs(pid)]
    runs.sort(key=lambda r: ((r.get("summary") or {}).get("started") or r.get("started_at") or 0, r["id"]))
    if before:
        ids = [r["id"] for r in runs]
        runs = runs[:ids.index(before)] if before in ids else runs
    return runs


def baseline(spec):
    """run:<id>  or  avg:<profile id>:<n>[:<before run id>]. Returns the baseline and its test profile."""
    kind, _, rest = (spec or "").partition(":")
    if kind == "run":
        m = run_metrics(rest)
        return {**m, "label": _label(m), "runs": [m["id"]]}, m.get("profile_id")
    if kind == "avg":
        parts = rest.split(":")
        pid, n = parts[0], max(1, min(int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 5, 50))
        before = parts[2] if len(parts) > 2 else None
        runs = [run_metrics(r["id"]) for r in profile_runs(pid, before)[-n:]]
        if not runs:
            raise KeyError("That profile has no earlier runs to average.")
        return average(runs, f"Average of {len(runs)} run{'s' if len(runs) != 1 else ''}"), pid
    raise KeyError("Choose a baseline: a run, or the average of earlier runs.")


def _label(m):
    import datetime
    return datetime.datetime.fromtimestamp(m["started"]).strftime("%d %b %Y %H:%M") if m.get("started") else m["id"]


def compare(base_spec, run_id, tolerance_pct=5.0):
    """One run against a baseline from the same test profile."""
    base, base_profile = baseline(base_spec)
    cand = run_metrics(run_id)
    if cand.get("profile_id") != base_profile:
        raise ValueError("Compare runs of the same test profile: the baseline and the run belong to different profiles.")
    if run_id in base["runs"] and len(base["runs"]) == 1:
        raise ValueError("Choose a different run from the baseline.")
    result = {"id": run_id, "label": _label(cand), "started": cand["started"], "started_by": cand["started_by"],
              **compare_pair(base, cand, tolerance_pct)}
    return {"profile_id": base_profile, "profile_name": cand.get("profile_name"), "tenant_name": cand.get("tenant_name"),
            "base": {"label": base["label"], "runs": base["runs"], "metrics": base["metrics"]},
            "tolerance_pct": tolerance_pct, "result": result}


def trend(pid, run_id=None, n=10, window=5, tolerance_pct=5.0):
    """The profile's last n runs (up to run_id) and how the latest compares with the average of the `window` before it."""
    runs = profile_runs(pid)
    if run_id:
        ids = [r["id"] for r in runs]
        if run_id in ids:
            runs = runs[:ids.index(run_id) + 1]
    runs = runs[-n:]
    series = []
    for r in runs:
        try:
            m = run_metrics(r["id"])
        except (KeyError, OSError, ValueError):
            continue
        series.append({"id": m["id"], "started": m["started"], "verdict": m["verdict"], "metrics": m["metrics"]})
    out = {"profile_id": pid, "series": series, "defs": [{"key": k, "label": l, "unit": u, "direction": d}
                                                           for k, l, u, d, _ in METRICS
                                                           if any(s["metrics"].get(k) is not None for s in series)]}
    if len(series) >= 2:
        latest = run_metrics(series[-1]["id"])
        prev = [run_metrics(s["id"]) for s in series[:-1][-window:]]
        cmp = compare_pair(average(prev, ""), latest, tolerance_pct)
        out.update(latest=series[-1]["id"], window=len(prev), baseline=f"avg:{pid}:{len(prev)}:{series[-1]['id']}",
                   changes=cmp["metrics"], **{k: cmp[k] for k in ("score", "verdict")},
                   functional={**cmp["functional"], "newly_failing": cmp["functional"]["newly_failing"] +
                               [{**c, "title": "FAPI: " + c["title"]} for c in cmp["fapi"]["newly_failing"]]})
        out["endpoints_worse"] = [e for e in cmp["endpoints"] if e["verdict"] == "worse"][:5]
    return out


def picker_runs(limit=300):
    rows = []
    for r in core.list_runs(limit=limit):
        s = r.get("summary") or {}
        rows.append({"id": r["id"], "profile_id": r.get("profile_id"), "profile_name": r.get("profile_name"),
                     "tenant_name": r.get("tenant_name"), "started": s.get("started") or r.get("started_at"),
                     "verdict": s.get("verdict"), "requests": s.get("requests"), "rps": s.get("rps"),
                     "p95_ms": s.get("p95_ms"), "functional": s.get("functional")})
    return rows
