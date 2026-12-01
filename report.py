#!/usr/bin/env python3
"""
Build a stress-test report from Locust CSV output.

Run Locust with --csv, e.g.
    locust -f locustfile.py --headless -u 300 -r 5 -t 30m --csv results/run1
then
    python report.py results/run1 --env "Sandbox" --p95-ms 1000 --max-error-pct 1

Reads   <prefix>_stats.csv, <prefix>_stats_history.csv,
        <prefix>_failures.csv, <prefix>_exceptions.csv
Writes  <prefix>_report.html (self-contained) and <prefix>_summary.md
"""
import argparse
import base64
import csv
import html
import io
import os
import re
import sys
from datetime import datetime, timezone

import attest_fapi
import attest_functional
import attest_schema
from ob_core import THROUGHPUT_TOLERANCE, median_rtt, profile_benchmark_limits, time_split

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

# ------------------------------------------------------------- parsing ----

def num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_stats(prefix):
    rows = read_csv(f"{prefix}_stats.csv")
    if not rows:
        sys.exit(f"Missing or empty {prefix}_stats.csv - did you run Locust with --csv {prefix}?")
    endpoints, total = [], None
    for r in rows:
        count = int(num(r.get("Request Count")) or 0)
        fails = int(num(r.get("Failure Count")) or 0)
        e = {
            "method": r.get("Type", ""), "name": r.get("Name", ""),
            "count": count, "fails": fails,
            "err_pct": 100.0 * fails / count if count else 0.0,
            "avg": num(r.get("Average Response Time")), "min": num(r.get("Min Response Time")),
            "max": num(r.get("Max Response Time")), "rps": num(r.get("Requests/s")),
            "p50": num(r.get("50%")), "p90": num(r.get("90%")),
            "p95": num(r.get("95%")), "p99": num(r.get("99%")),
        }
        if e["name"] == "Aggregated":
            total = e
        else:
            endpoints.append(e)
    return endpoints, total


def load_history(prefix):
    hist = []
    for r in read_csv(f"{prefix}_stats_history.csv"):
        if r.get("Name") != "Aggregated":
            continue
        ts = num(r.get("Timestamp"))
        if ts is None:
            continue
        rps, fps = num(r.get("Requests/s")) or 0.0, num(r.get("Failures/s")) or 0.0
        hist.append({
            "ts": ts, "users": num(r.get("User Count")) or 0, "rps": rps, "fps": fps,
            "err_pct": 100.0 * fps / rps if rps else 0.0,
            "p50": num(r.get("50%")), "p95": num(r.get("95%")), "p99": num(r.get("99%")),
        })
    hist.sort(key=lambda h: h["ts"])
    return hist


# ------------------------------------------------------------- analysis ----

def find_breaking_point(hist, p95_slo, err_slo, sustain_s=30, warmup_s=60, key="p95"):
    """First moment the SLO is breached continuously for `sustain_s` seconds,
    ignoring the first `warmup_s` seconds (connection set-up, cold caches)."""
    if not hist:
        return None, []
    start_after = hist[0]["ts"] + warmup_s
    streak_start, reasons_seen = None, set()
    for h in hist:
        if h["ts"] < start_after or h["rps"] <= 0:
            streak_start, reasons_seen = None, set()
            continue
        reasons = set()
        if h[key] is not None and h[key] > p95_slo:
            reasons.add("latency")
        if h["err_pct"] > err_slo:
            reasons.add("errors")
        if reasons:
            if streak_start is None:
                streak_start = h
            reasons_seen |= reasons
            if h["ts"] - streak_start["ts"] >= sustain_s:
                return streak_start, sorted(reasons_seen)
        else:
            streak_start, reasons_seen = None, set()
    return None, []


def endpoint_ok(e, args):
    ok = (e["p95"] or 0) <= args.p95_ms and e["err_pct"] <= args.max_error_pct
    if args.p99_ms:
        ok = ok and (e["p99"] or 0) <= args.p99_ms
    return ok


def observations(endpoints, total, hist, args, bp):
    notes = []
    busy = [e for e in endpoints if e["count"] and e["method"] not in ("AUTH", "CONFIG")
            and not e["name"].endswith("(token expired)")]
    if busy:
        slow = max(busy, key=lambda e: e["p95"] or 0)
        notes.append(f"Slowest endpoint was {label(slow)} "
                     f"with a p95 of {fmt_ms(slow['p95'])}.")
        worst = max(busy, key=lambda e: e["err_pct"])
        if worst["fails"]:
            notes.append(f"Most failures came from {label(worst)}: "
                         f"{worst['fails']:,} of {worst['count']:,} requests ({worst['err_pct']:.2f}%).")
        token = [e for e in busy if "/token" in e["name"]]
        if token and (token[0]["p95"] or 0) > args.p95_ms:
            notes.append("The token endpoint was over the latency target, so the authorization "
                         "server is a likely bottleneck, not just the resource server.")
    if hist:
        peak = max(hist, key=lambda h: h["rps"])
        max_users = max(h["users"] for h in hist)
        later = [h for h in hist if h["ts"] > peak["ts"] and h["users"] > peak["users"]]
        if later and max(h["rps"] for h in later) < peak["rps"] * 1.05:
            notes.append(f"Throughput levelled off at about {peak['rps']:.0f} requests/s with "
                         f"{peak['users']:.0f} users. Adding users up to {max_users:.0f} did not "
                         "increase it, which points to saturation.")
    if bp:
        notes.append(f"The breaking point was reached at {bp['users']:.0f} concurrent users. "
                     "Treat roughly 70% of that as safe sustained capacity.")
    if total and total["max"] and total["p99"] and total["max"] > 10 * total["p99"]:
        notes.append(f"Maximum response time ({fmt_ms(total['max'])}) was over 10× the p99, "
                     "so a few outliers (timeouts or retries) are worth checking in server logs "
                     "via x-fapi-interaction-id.")
    return notes


# ------------------------------------------------------------- charts ----

try:  # brand colours (brand/brand.json), if the brand module is next to this script
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import ob_brand
    BRAND = ob_brand.load()
    BRAND_LOGO = ob_brand.logo_data_uri(BRAND, on_dark=True)  # the report header bar is navy
except Exception:  # noqa: BLE001
    BRAND, BRAND_LOGO = {"name": "", "product": "", "navy": "#0B1E3F", "accent": "#3D5AFE",
                         "accent_on_dark": "#8C9EFF", "font": "system-ui, sans-serif"}, None

# Charts are drawn with placeholder colours that to_svg() swaps for the app's theme variables, so the same SVG
# follows the light and dark theme: --s1..--s5 series, --bad for limits and failures, --muted text, --grid lines.
C_S1, C_S2, C_S3, C_S4, C_S5, C_BAD, INK, GRID = ("#010101", "#020202", "#030303", "#040404", "#080808",
                                                  "#050505", "#060606", "#070707")
SVG_VARS = {C_S1: "var(--s1)", C_S2: "var(--s2)", C_S3: "var(--s3)", C_S4: "var(--s4)", C_S5: "var(--s5)",
            C_BAD: "var(--bad)", INK: "var(--muted)", GRID: "var(--grid)"}
C_P50, C_P95, C_P99 = C_S2, C_S1, C_S3
C_RPS, C_USERS = C_S1, C_S2

plt.rcParams.update({
    "svg.fonttype": "none", "font.family": "sans-serif", "font.size": 10,
    "text.color": INK, "axes.labelcolor": INK, "xtick.color": INK, "ytick.color": INK,
    "axes.edgecolor": GRID, "axes.grid": True, "grid.color": GRID, "grid.alpha": 0.8,
    "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False,
})


def to_svg(fig):
    buf = io.StringIO()
    fig.savefig(buf, format="svg", transparent=True, bbox_inches="tight")
    plt.close(fig)
    svg = buf.getvalue()
    svg = svg[svg.index("<svg"):]
    for colour, var in SVG_VARS.items():
        svg = svg.replace(colour, var)
    return svg.replace("<svg", '<svg role="img" class="chart"', 1)


def elapsed_min(hist):
    t0 = hist[0]["ts"]
    return [(h["ts"] - t0) / 60 for h in hist]


def mark_bp(ax, hist, bp):
    if bp:
        x = (bp["ts"] - hist[0]["ts"]) / 60
        ax.axvline(x, color=C_BAD, lw=1, ls=":")
        ax.annotate("degradation point", (x, 0), xycoords=("data", "axes fraction"),
                    xytext=(4, 4), textcoords="offset points", color=C_BAD, fontsize=9)


def chart_throughput(hist, bp, target=None):
    x = elapsed_min(hist)
    fig, ax = plt.subplots(figsize=(9, 3.2))
    ax.plot(x, [h["rps"] for h in hist], color=C_RPS, lw=1.8, label="Requests/s")
    if target:
        ax.axhline(target["value"], color=C_BAD, lw=1, ls="--",
                   label=f"Target {target['value']:g} req/s ({target['factor']:g} × peak {target['peak']:g} req/s)")
    ax.set_ylabel("Requests/s")
    ax.set_xlabel("Minutes into test")
    ax.set_ylim(bottom=0)
    ax2 = ax.twinx()
    ax2.plot(x, [h["users"] for h in hist], color=C_USERS, lw=1.2, ls="--", label="Users")
    ax2.set_ylabel("Concurrent users")
    ax2.set_ylim(bottom=0)
    ax2.grid(False)
    ax2.spines["right"].set_visible(True)
    mark_bp(ax, hist, bp)
    lines = [l for l in ax.get_lines() if not l.get_label().startswith("_")] + ax2.get_lines()
    ax.legend(lines, [l.get_label() for l in lines], loc="lower left", bbox_to_anchor=(0, 1.0), ncol=3)
    return to_svg(fig)


def chart_latency(hist, bp, slo=None):
    """Rolling percentiles across all endpoints (informational)."""
    x = elapsed_min(hist)
    fig, ax = plt.subplots(figsize=(9, 3.2))
    for key, color, lab in (("p50", C_P50, "p50"), ("p95", C_P95, "p95"), ("p99", C_P99, "p99")):
        ax.plot(x, [h[key] for h in hist], color=color, lw=1.6, label=lab)
    if slo:
        ax.axhline(slo, color=C_BAD, lw=1, ls="--", label=f"Benchmark ({slo:g} ms, average)")
    mark_bp(ax, hist, bp)
    ax.set_ylabel("Response time (ms)")
    ax.set_xlabel("Minutes into test")
    ax.set_ylim(bottom=0)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=4)
    return to_svg(fig)


def chart_errors(hist, bp, slo):
    """All errors together: used for runs recorded before errors were split by type."""
    x = elapsed_min(hist)
    fig, ax = plt.subplots(figsize=(9, 2.6))
    ax.fill_between(x, [h["err_pct"] for h in hist], color=C_BAD, alpha=0.25, lw=0)
    ax.plot(x, [h["err_pct"] for h in hist], color=C_BAD, lw=1.4, label="All errors, incl. 4xx (% of requests)")
    mark_bp(ax, hist, bp)
    ax.set_ylabel("% of requests")
    ax.set_xlabel("Minutes into test")
    ax.set_ylim(bottom=0)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0))
    return to_svg(fig)


def chart_endpoints(endpoints, slo):
    eps = sorted([e for e in endpoints if e["count"]], key=lambda e: e["avg"] or 0)
    fig, ax = plt.subplots(figsize=(9, 0.42 * len(eps) + 1.1))
    labels = [label(e) for e in eps]
    vals = [e["avg"] or 0 for e in eps]
    ax.barh(labels, vals, color=[C_BAD if v > slo else C_P95 for v in vals], height=0.6)
    ax.axvline(slo, color=C_BAD, lw=1, ls="--", label=f"Benchmark {slo:g} ms (average)")
    for y, v in enumerate(vals):
        ax.annotate(f"{v:,.0f} ms", (v, y), xytext=(4, 0), textcoords="offset points", va="center", fontsize=8.5)
    ax.set_xlim(0, max(vals + [slo]) * 1.12)
    ax.set_xlabel("Average response time (ms)")
    ax.grid(axis="y", visible=False)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0))
    return to_svg(fig)


# ---------------------------------------------------------- run timeline ----
# Written by the load test (run_timeline.json): per second the API requests, errors by status code and
# per-endpoint count and total response time.

def load_timeline(prefix):
    path = f"{prefix}_timeline.json"
    if not os.path.exists(path):
        return None
    try:
        import json
        with open(path) as fh:
            data = json.load(fh)
    except ValueError:
        return None
    secs = data.get("secs") or []
    if not secs:
        return None
    t0, t1 = secs[0][0], secs[-1][0]
    span = list(range(t0, t1 + 1))
    by = {s[0]: s for s in secs}
    n = [by[s][1] if s in by else 0 for s in span]
    codes = sorted({c for s in secs for c in s[2]})
    err = {c: [by[s][2].get(c, 0) if s in by else 0 for s in span] for c in codes}
    names = sorted({k for s in secs for k in s[3]})
    ep = {k: ([by[s][3].get(k, [0, 0])[0] if s in by else 0 for s in span],
              [by[s][3].get(k, [0, 0])[1] if s in by else 0 for s in span]) for k in names}
    wait_n = [by[s][4][0] if s in by and len(by[s]) > 4 else 0 for s in span]
    wait_ms = [by[s][4][1] if s in by and len(by[s]) > 4 else 0 for s in span]
    rtt = [x for x in (data.get("rtt") or []) if x[1] is not None]
    return {"t0": t0, "ts": span, "n": n, "err": err, "ep": ep, "errors": data.get("errors") or {},
            "phases": data.get("phases") or {}, "rtt": rtt, "wait_n": wait_n, "wait_ms": wait_ms,
            "notices": data.get("notices") or []}


def _window(values, w=10):
    """Sum over the last w seconds (inclusive)."""
    out, acc = [], 0.0
    for i, v in enumerate(values):
        acc += v
        if i >= w:
            acc -= values[i - w]
        out.append(acc)
    return out


def is_5xx(code):
    return code.isdigit() and code.startswith("5")


def code_label(code):
    if code == "no reply":
        return "No reply / timeout"
    try:
        from http import HTTPStatus
        return f"{code} {HTTPStatus(int(code)).phrase}"
    except (ValueError, KeyError):
        return code


def tl_pct(tl, codes, w=10):
    """Rolling share (%) of requests that ended with one of these codes."""
    n = _window(tl["n"], w)
    hits = _window([sum(tl["err"][c][i] for c in codes if c in tl["err"]) for i in range(len(tl["n"]))], w)
    return [100.0 * h / t if t else 0.0 for h, t in zip(hits, n)]


def tl_avg(tl, name, w=10):
    cnt, ms = tl["ep"][name]
    c, m = _window(cnt, w), _window(ms, w)
    return [mm / cc if cc else None for cc, mm in zip(c, m)]


def chart_avg_over_time(tl, slo, bp_ts=None, top=4):
    x = [(s - tl["t0"]) / 60 for s in tl["ts"]]
    overall = {k: (sum(tl["ep"][k][1]) / max(1, sum(tl["ep"][k][0]))) for k in tl["ep"]}
    ranked = sorted(overall, key=lambda k: -overall[k])
    colours = [C_S1, C_S3, C_S4, C_S5]
    fig, ax = plt.subplots(figsize=(9, 3.6))
    for name, col in zip(ranked[:top], colours):
        cnt, ms = tl["ep"][name]
        calls = [i for i, c in enumerate(cnt) if c]
        if len(calls) * 5 < len(x):
            # Called less than once every 5 s (payments, for example): a 10 s average would draw short, broken
            # dashes, so show each second with calls as a dot, joined by a thin dotted line.
            ax.plot([x[i] for i in calls], [ms[i] / cnt[i] for i in calls], color=col, lw=0.9, ls=":", marker="o",
                    ms=4, label=f"{name} (each call)")
        else:
            ax.plot(x, tl_avg(tl, name), color=col, lw=1.5, label=name)
    rest = ranked[top:]
    if rest:
        series = [tl_avg(tl, k) for k in rest]
        mean = []
        for i in range(len(x)):
            vals = [s[i] for s in series if s[i] is not None]
            mean.append(sum(vals) / len(vals) if vals else None)
        ax.plot(x, mean, color=C_S2, lw=1.3, label=f"others ({len(rest)}, mean)")
    ax.axhline(slo, color=C_BAD, lw=1, ls="--", label=f"Benchmark {slo:g} ms")
    if bp_ts:
        bx = (bp_ts - tl["t0"]) / 60
        ax.axvline(bx, color=C_BAD, lw=1, ls=":")
        ax.annotate("degradation point", (bx, 0), xycoords=("data", "axes fraction"), xytext=(4, 4),
                    textcoords="offset points", color=C_BAD, fontsize=9)
    ax.set_ylabel("Average response (ms)")
    ax.set_xlabel("Minutes into test")
    ax.set_ylim(bottom=0)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=3, fontsize=8.5)
    return to_svg(fig)


def chart_5xx(tl, slo):
    x = [(s - tl["t0"]) / 60 for s in tl["ts"]]
    pct = tl_pct(tl, [c for c in tl["err"] if is_5xx(c)])
    fig, ax = plt.subplots(figsize=(9, 2.6))
    ax.plot(x, pct, color=C_BAD, lw=1.8, label="5xx responses (% of requests)")
    ax.axhline(slo, color=C_BAD, lw=1, ls="--", label=f"Benchmark {slo:g}%")
    ax.set_ylim(0, max([slo * 2] + [p * 1.15 for p in pct]))
    ax.set_ylabel("% of requests")
    ax.set_xlabel("Minutes into test")
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2)
    return to_svg(fig)


def chart_other_errors(tl):
    others = [c for c in tl["err"] if not is_5xx(c)]
    if not others:
        return None
    order = sorted(others, key=lambda c: -sum(tl["err"][c]))
    palette = [C_S2, C_S1, C_S3, C_S4, C_S5]
    x = [(s - tl["t0"]) / 60 for s in tl["ts"]]
    fig, ax = plt.subplots(figsize=(9, 3.2))
    for c, col in zip(order, palette * 3):
        ax.plot(x, tl_pct(tl, [c]), color=col, lw=1.5, label=code_label(c))
    ax.set_ylabel("% of requests")
    ax.set_xlabel("Minutes into test")
    ax.set_ylim(bottom=0)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=3, fontsize=8.5)
    return to_svg(fig)


def chart_time_split(split, slo):
    names = sorted(split, key=lambda k: split[k]["total"])
    parts = [("setup", "Connection setup (TCP + TLS)", C_S4), ("network", "Network round trip", C_S2),
             ("server", "Server processing (estimated)", C_S1), ("download", "Download", C_S3)]
    fig, ax = plt.subplots(figsize=(9, 0.42 * len(names) + 1.3))
    left = [0.0] * len(names)
    labels = list(names)                     # with the method: GET and POST of a resource stay apart
    for key, lab, col in parts:
        vals = [split[k][key] for k in names]
        ax.barh(labels, vals, left=left, color=col, height=0.6, label=lab)
        left = [a + b for a, b in zip(left, vals)]
    for y, k in enumerate(names):
        ax.annotate(f"{split[k]['total']:,.0f} ms", (left[y], y), xytext=(4, 0), textcoords="offset points",
                    va="center", fontsize=8.5)
    ax.axvline(slo, color=C_BAD, lw=1, ls="--")
    ax.set_xlim(0, max(left + [slo]) * 1.15)
    ax.set_xlabel("Average per request (ms)")
    ax.grid(axis="y", visible=False)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, fontsize=8.5)
    return to_svg(fig)


def chart_network(tl):
    x = [(s - tl["t0"]) / 60 for s in tl["ts"]]
    wn, wm = _window(tl["wait_n"]), _window(tl["wait_ms"])
    wait = [m / n if n else None for n, m in zip(wn, wm)]
    fig, ax = plt.subplots(figsize=(9, 3.0))
    ax.plot(x, wait, color=C_P95, lw=1.6, label="Waiting for the first byte (all endpoints, 10 s average)")
    rx = [(s - tl["t0"]) / 60 for s, _ in tl["rtt"]]
    ax.plot(rx, [v for _, v in tl["rtt"]], color=C_P50, lw=1.4, marker="o", ms=2.5,
            label="Network round trip (TCP connect)")
    ax.set_ylabel("ms")
    ax.set_xlabel("Minutes into test")
    ax.set_ylim(bottom=0)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, fontsize=8.5)
    return to_svg(fig)


def degradation_from_timeline(tl, hist, args):
    """First moment an endpoint's 10 s average or the 5xx share stayed over the benchmark for --sustain seconds."""
    start = args.warmup
    series = [tl_avg(tl, k) for k in tl["ep"]]
    p5 = tl_pct(tl, [c for c in tl["err"] if is_5xx(c)])
    run = 0
    for i in range(len(tl["ts"])):
        bad = (any(s[i] is not None and s[i] > args.avg_ms for s in series) or p5[i] > args.max_5xx_pct)
        run = run + 1 if (bad and i >= start) else 0
        if run >= args.sustain:
            ts = tl["ts"][i - args.sustain + 1]
            users = next((h["users"] for h in hist if h["ts"] >= ts), hist[-1]["users"] if hist else 0)
            return {"ts": ts, "users": users}
    return None


def label(e):
    """Endpoint label; avoids 'GET GET /x' when the request name already has the method."""
    name, method = e.get("name") or e.get("Name", ""), e.get("method") or e.get("Method", "")
    return name if name.upper().startswith(method.upper() + " ") else f"{method} {name}".strip()


def fmt_ms_fine(v):
    """Like fmt_ms, but keeps one decimal under 10 ms (network round trips can be well under 1 ms)."""
    if v is None:
        return "–"
    return f"{v:.1f} ms" if v < 10 else fmt_ms(v)


def fmt_ms(v):
    if v is None:
        return "–"
    return f"{v / 1000:.2f} s" if v >= 10000 else f"{v:,.0f} ms"


def fmt_time(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def fmt_duration(sec):
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h} h {m} min" if h else f"{m} min {s} s"


# Open Banking Limited (OBL) Operational Guidelines v4.0.1 (March 2026), recommended benchmarks:
#   performance   average TTLB of 750 ms per response (AIS: per page of up to 100 records; PIS: per endpoint; CBPII: per response)
#   error rate    5xx responses / all requests, average 0.5% across all endpoints (4xx are attributable to the TPP)
OBL_REF = "OBL Operational Guidelines v4.0.1, Availability and performance"
NO_REPLY = re.compile(r"Timeout|timed out|ConnectionError|Connection aborted|RemoteDisconnected|ConnectionRefused|"
                      r"ConnectTimeout|ReadTimeout|Max retries", re.I)
STATUS = re.compile(r"(?<![0-9])([1-5][0-9][0-9])(?![0-9])\s*:")


def area_of(e):
    n = e["name"].lower()
    if "domestic-payment" in n:
        return "PIS"
    if "funds-confirmation" in n:
        return "CoF"
    return "AIS"


def is_api(e):
    return e["method"] not in ("AUTH", "CONFIG") and not e["name"].endswith(("(token expired)", "(token renewed)"))


def classify_failures(failures):
    """Per endpoint: number of 5xx responses and of requests that got no reply."""
    out = {}
    for f in failures:
        key = (f.get("Method", ""), f.get("Name", ""))
        n = int(num(f.get("Occurrences")) or 0)
        err = f.get("Error") or ""
        m = STATUS.search(err)
        c = out.setdefault(key, {"5xx": 0, "no_reply": 0, "4xx": 0})
        if m and m.group(1).startswith("5"):
            c["5xx"] += n
        elif m and m.group(1).startswith("4"):
            c["4xx"] += n
        elif NO_REPLY.search(err):
            c["no_reply"] += n
    return out


def sustained_throughput(hist):
    """Average requests per second once all users are running (the ramp-up doesn't count)."""
    if not hist:
        return None, 0
    peak = max(h["users"] for h in hist)
    first = next(i for i, h in enumerate(hist) if h["users"] == peak)
    window = [h["rps"] for h in hist[first + 3:] if h["users"] == peak] or [h["rps"] for h in hist[first:]]
    return (sum(window) / len(window) if window else None), peak


def throughput_target(run_ctx):
    peak = (run_ctx or {}).get("peak_rps")
    if not peak:
        return None
    factor = (run_ctx or {}).get("stress_factor") or 2.0
    return {"peak": peak, "factor": factor, "value": round(peak * factor, 2)}


def obl_assessment(endpoints, total, hist, failures, args, run_ctx=None, timeline=None):
    kinds = classify_failures(failures)
    api = [e for e in endpoints if is_api(e) and e["count"]]
    statuses = (timeline or {}).get("errors") or {}
    for e in endpoints:
        k = kinds.get((e["method"], e["name"]), {"5xx": 0, "no_reply": 0, "4xx": 0})
        e["n5xx"], e["no_reply"], e["n4xx"] = k["5xx"], k["no_reply"], k["4xx"]
        if timeline and is_api(e):
            e["n5xx"] = sum(detail["endpoints"].get(e["name"], 0) for code, detail in statuses.items()
                            if len(code) == 3 and code.startswith("5"))
            e["n4xx"] = sum(detail["endpoints"].get(e["name"], 0) for code, detail in statuses.items()
                            if len(code) == 3 and code.startswith("4"))
        e["pct5xx"] = 100.0 * e["n5xx"] / e["count"] if e["count"] else 0.0
        e["area"] = area_of(e) if is_api(e) else ("Token" if e["method"] == "AUTH" else "Settings")
        e["ok"] = (not is_api(e)) or ((e["avg"] or 0) <= args.avg_ms and e["pct5xx"] <= args.max_5xx_pct)
    n5xx = sum(e["n5xx"] for e in api)
    no_reply = sum(e["no_reply"] for e in api)
    requests_ = sum(e["count"] for e in api) or 1
    pct5xx = 100.0 * n5xx / requests_
    slow = sorted([e for e in api if (e["avg"] or 0) > args.avg_ms], key=lambda e: -(e["avg"] or 0))
    worst = max(api, key=lambda e: e["avg"] or 0, default=None)
    sustained, peak_users = sustained_throughput(hist)
    target = throughput_target(run_ctx)
    if target and sustained is not None:
        t_ok = sustained >= target["value"] * THROUGHPUT_TOLERANCE      # within 2%: smoothing of the per-second measurement
        t_check = {"name": "Throughput and users", "ok": t_ok,
                   "target": f"≥ {target['factor']:g} × peak-hour requests per second of the existing digital channel "
                             f"({target['peak']:g} req/s × {target['factor']:g} = {target['value']:g} req/s)",
                   "measured": f"{sustained:,.1f} req/s sustained with {peak_users:,.0f} concurrent users"}
    else:
        t_check = {"name": "Throughput and users", "ok": None, "na": "Not assessed",
                   "na_reason": "no peak-hour usage in the test profile, so there is no target",
                   "target": "≥ 2 × peak-hour requests per second of the existing digital channel",
                   "measured": (f"{sustained:,.1f} req/s sustained with {peak_users:,.0f} concurrent users; "
                                if sustained is not None else "") +
                               "no target: peak-hour usage isn’t set in the test profile"}
    checks = [
        t_check,
        {"name": "Performance", "target": f"average ≤ {args.avg_ms:g} ms per endpoint response", "ok": not slow,
         "measured": (f"slowest endpoint averages {fmt_ms(worst['avg'])} ({label(worst)})" if worst else "no API calls")
         + (f"; {len(slow)} endpoint(s) over" if slow else "")},
        {"name": "Error rate", "target": f"≤ {args.max_5xx_pct:g}% 5xx responses", "ok": pct5xx <= args.max_5xx_pct,
         "measured": f"{pct5xx:.2f}% ({n5xx:,} of {requests_:,} requests)"
         + (f"; {no_reply:,} got no reply" if no_reply else "")},
    ]
    findings = []
    if t_check["ok"] is False:
        findings.append(f"Throughput: {sustained:,.1f} req/s sustained against a target of {target['value']:g} req/s "
                        f"({target['factor']:g} × peak {target['peak']:g} req/s). Add users or raise the requests per "
                        "second per user, or check whether the financial institution limited the rate.")
    for e in slow:
        findings.append(f"Performance: {label(e)} averaged {fmt_ms(e['avg'])} against {args.avg_ms:g} ms "
                        f"(p95 {fmt_ms(e['p95'])}, {e['count']:,} requests).")
    if not checks[2]["ok"]:
        for e in sorted([e for e in api if e["n5xx"]], key=lambda e: -e["n5xx"])[:5]:
            findings.append(f"Error rate: {label(e)} returned {e['n5xx']:,} 5xx response{'s' if e['n5xx'] != 1 else ''} "
                            f"({e['pct5xx']:.2f}%).")
    return {"checks": checks, "findings": findings, "passed": all(c["ok"] for c in checks if c["ok"] is not None),
            "pct5xx": pct5xx, "worst": worst, "sustained": sustained, "peak_users": peak_users, "target": target,
            "requests": requests_, "n4xx": sum(e["n4xx"] for e in api), "no_reply": no_reply}


def verdict_text(assess, total, hist, bp, args):
    peak_users = assess.get("peak_users") or max((h["users"] for h in hist), default=0)
    c = {x["name"]: x for x in assess["checks"]}
    if assess["passed"]:
        parts = []
        if c["Throughput and users"]["ok"]:
            parts.append(f"throughput ({assess['sustained']:,.1f} req/s sustained against a "
                         f"{assess['target']['value']:g} req/s target)")
        parts.append(f"performance (every endpoint averages within {args.avg_ms:g} ms)")
        parts.append(f"error rate ({assess['pct5xx']:.2f}% 5xx)")
        listed = ", ".join(parts[:-1]) + " and " + parts[-1]
        return ("Passed", f"Meets the benchmarks for {listed}, with up to {peak_users:.0f} concurrent users.")
    missed = [x["name"].lower() for x in assess["checks"] if x["ok"] is False]
    listed = missed[0] if len(missed) == 1 else ", ".join(missed[:-1]) + " and " + missed[-1]
    return ("Failed", "Misses the benchmark for " + listed +
            f", with up to {peak_users:.0f} concurrent users. See What we found.")


def errors_by_type(tl, failures, hist, api_requests):
    """One row per error type: counts towards the benchmark, count, share, where and when, example message."""
    rows = []
    t0 = hist[0]["ts"] if hist else None

    def when(first, last):
        if t0 is None or first is None:
            return ""
        users = next((h["users"] for h in hist if h["ts"] >= first), None)
        f, l = (first - t0) / 60, (last - t0) / 60
        span = f"at {f:.1f} min" if abs(l - f) < 0.1 else f"{f:.1f}–{l:.1f} min"
        return span + (f" (from ≈ {users:.0f} users)" if users else "")
    if tl and tl.get("errors"):
        for code, e in tl["errors"].items():
            eps = sorted(e["endpoints"].items(), key=lambda kv: -kv[1])
            where = ", ".join(k.split(" ", 1)[-1] for k, _ in eps[:3]) + (f" +{len(eps) - 3} more" if len(eps) > 3 else "")
            rows.append({"code": code, "count": e["count"], "where": where, "when": when(e["first"], e["last"]),
                         "example": e.get("example", "")})
    else:   # older runs: from the failures table, without timings
        groups = {}
        for f in failures:
            m = STATUS.search(f.get("Error") or "")
            code = m.group(1) if m else ("no reply" if NO_REPLY.search(f.get("Error") or "") else "other")
            g = groups.setdefault(code, {"code": code, "count": 0, "eps": {}, "example": ""})
            n = int(num(f.get("Occurrences")) or 0)
            g["count"] += n
            g["eps"][f.get("Name", "")] = g["eps"].get(f.get("Name", ""), 0) + n
            g["example"] = g["example"] or re.sub(r"^\w+\((['\"])(.*)\1\)$", r"\2", f.get("Error") or "")[:240]
        for g in groups.values():
            eps = sorted(g["eps"].items(), key=lambda kv: -kv[1])
            rows.append({"code": g["code"], "count": g["count"], "when": "",
                         "where": ", ".join(k.split(" ", 1)[-1] for k, _ in eps[:3]) + (f" +{len(eps) - 3} more" if len(eps) > 3 else ""),
                         "example": g["example"]})
    if not any(is_5xx(r["code"]) for r in rows):
        rows.append({"code": "5xx", "count": 0, "where": "–", "when": "", "example": "–"})
    for r in rows:
        r["counts"] = is_5xx(r["code"]) or r["code"] == "5xx"
        r["share"] = 100.0 * r["count"] / api_requests if api_requests else 0.0
        r["label"] = "5xx" if r["code"] == "5xx" else code_label(r["code"])
    rows.sort(key=lambda r: (not r["counts"], -r["count"]))
    return rows


CSS = r"""
html[data-theme]{--s4:var(--lav-400);--s5:var(--muted)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.55 var(--font);font-variant-numeric:tabular-nums}
a{color:var(--accent-text)}
header.top{background:var(--header-surface);box-shadow:0 1px 0 var(--line)}
header.top .bar{max-width:1240px;margin:0 auto;padding:12px 20px;display:flex;align-items:center;gap:12px}
header.top .ozone-logo{width:132px}
header.top .name{font-weight:700;font-size:18px;color:var(--ink);padding-left:12px;border-left:1px solid var(--line)}
main{max-width:1240px;margin:0 auto;padding:22px 20px 60px}
.titlebar{display:flex;gap:16px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;margin:0 0 16px}
h1{font-size:clamp(21px,2.6vw,26px);margin:0 0 4px}
.sub{color:var(--muted);margin:0}
button.pdf{font:600 13.5px var(--font);height:36px;padding:0 14px;border-radius:8px;border:1px solid var(--action-fill);
  background:var(--action-fill);color:var(--action-ink);cursor:pointer;flex:none}
button.pdf:hover{filter:brightness(1.06)}
/* Sections: collapsible cards like the app's result panels; the note stays visible when a card is closed. */
details.card{background:var(--card);border:1px solid var(--line);border-top:3px solid var(--panel-edge);border-radius:12px;margin:0 0 18px}
details.card>summary{list-style:none;cursor:pointer;display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;padding:13px 16px}
details.card>summary::-webkit-details-marker{display:none}
details.card>summary::before{content:"▸";color:var(--muted);font-size:12px;transition:transform .15s}
details.card[open]>summary::before{transform:rotate(90deg)}
details.card[open]>summary{border-bottom:1px solid var(--line)}
details.card>summary h2{font-size:15px;margin:0}
details.card>summary small{color:var(--muted);font-size:13px}
.card-body{padding:14px 16px}
.card-body>:first-child{margin-top:0}
.card-body>:last-child{margin-bottom:0}
h3{font-size:13px;margin:22px 0 6px}
p.note{color:var(--muted);margin:0 0 12px}
.chart{display:block;max-width:100%;height:auto;margin:8px auto 12px}
/* Overview: verdict badge, one summary line, then the key figures. */
.vrow{display:flex;gap:8px 12px;align-items:center;flex-wrap:wrap}
.vbadge{display:inline-flex;align-items:center;gap:7px;font-weight:700;font-size:14px;border-radius:9px;padding:5px 12px;color:var(--status-on-fill)}
.vbadge.pass{background:var(--ok)} .vbadge.fail{background:var(--bad)}
.vlead{color:var(--muted);font-size:13px}
ul.vlines{list-style:none;margin:10px 0 0;padding:0}
ul.vlines li{margin:4px 0;line-height:1.45}
ul.vlines b{font-weight:600} ul.vlines .sep{color:var(--muted);padding:0 4px}
ul.vlines li.na{color:var(--muted)} ul.vlines li.na b{color:var(--ink)}
ul.vlines a{white-space:nowrap;margin-left:8px;font-weight:600;text-decoration:none}
ul.vlines a:hover{text-decoration:underline}
dl.facts{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:14px 24px;margin:16px 0 0;padding-top:14px;border-top:1px solid var(--line)}
dl.facts dt{color:var(--muted);font-size:12.5px} dl.facts dd{margin:2px 0 0;font-size:16px;font-weight:600}
.callout{background:color-mix(in srgb,var(--orange) 13%,transparent);color:var(--notice-ink);
  border:1px solid color-mix(in srgb,var(--orange) 42%,transparent);border-radius:8px;padding:10px 14px;margin:14px 0 0}
.callout b{color:inherit}
details.ctx{margin:14px 0 0}
details.ctx>summary{cursor:pointer;list-style:none;color:var(--accent-text);font-size:13px;display:inline-block}
details.ctx>summary::-webkit-details-marker{display:none}
details.ctx>summary::before{content:"▸";display:inline-block;width:1em;color:var(--muted);transition:transform .15s}
details.ctx[open]>summary::before{transform:rotate(90deg)}
details.ctx>summary .std{color:var(--muted)}
details.ctx[open]>.details{margin-top:8px}
.scroll table thead th,table thead th{background:var(--table-heading-surface);color:var(--muted);font-weight:600;font-size:12.5px}
footer{margin-top:24px;color:var(--muted);font-size:12px}
@media print{
  /* Paper: no card chrome, a coloured rule per section, tables that wrap to the page and break between rows. */
  body{font-size:11px;background:var(--white)}
  button.pdf{display:none}
  header.top,.vbadge,.callout,.fst,.ok,.bad{-webkit-print-color-adjust:exact;print-color-adjust:exact}
  header.top{box-shadow:none;border-bottom:1px solid var(--line);background:none}
  header.top .bar,main{max-width:none;padding-left:0;padding-right:0}
  main{padding-top:12px}
  details.card{border:0;border-top:2px solid var(--panel-edge);border-radius:0;background:none;margin:0 0 16px}
  details.card>summary{padding:8px 0;break-after:avoid}
  details.card>summary::before,details.ctx>summary::before{display:none}
  .card-body{padding:8px 0 0}
  details::details-content{content-visibility:visible;display:block}   /* closed sections still print */
  .scroll{overflow:visible}
  table{font-size:10px;break-inside:auto}
  thead{display:table-header-group}
  tr,.issue,svg.chart,dl.facts{break-inside:avoid}
  th,td{padding:5px 6px} th{white-space:normal!important}
  td.l,td.err{white-space:normal!important;overflow-wrap:anywhere}
  td.err{min-width:0!important;max-width:none!important}
  table.ftable{table-layout:fixed}
  table.bench.ftable th:nth-child(1){width:9%} table.bench.ftable th:nth-child(2){width:37%}
  table.bench.ftable th:nth-child(3){width:10%} table.bench.ftable th:nth-child(4){width:20%} table.bench.ftable th:nth-child(5){width:24%}
  table.ftable td{overflow-wrap:anywhere}  table.ftable td:nth-child(1),table.ftable td:nth-child(3){overflow-wrap:normal}
  table.bench{table-layout:auto}
  .fev pre{font-size:8.5px;max-height:160px}
  h2,h3,p.note{break-after:avoid}
  dl.facts dd{font-size:13px}
}
@page{size:A4;margin:14mm 12mm}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.92rem}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--muted);font-weight:500}
th:first-child,td:first-child{text-align:left}
td.err{white-space:normal;text-align:left;max-width:520px;font-family:ui-monospace,Consolas,monospace;font-size:.82rem}
.ok{color:var(--ok);font-weight:600} .bad{color:var(--bad);font-weight:600} .na{color:var(--muted);font-weight:600}
ul.obs{padding-left:20px;max-width:75ch} ul.obs li{margin-bottom:8px}
.details{border:1px solid var(--line);border-radius:10px;padding:14px 18px;margin:0 0 24px}
dl.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px 24px;margin:0 0 12px}
dl.meta dt{color:var(--muted);font-size:.8rem} dl.meta dd{margin:2px 0 0;font-weight:600}
table.bench{table-layout:fixed}
table.ftable{table-layout:auto} table.ftable td{vertical-align:top}
.fst{font-weight:700} .fst.failed,.fst.error{color:var(--bad)} .fst.warning{color:var(--warn)} .fst.passed{color:var(--ok)}
.fmeta{font:.78rem ui-monospace,Consolas,monospace;color:var(--muted);margin-top:2px} .freq{border:1px solid var(--line);border-radius:4px;padding:0 4px;color:var(--ink)}
.flevel{font-size:.7rem;letter-spacing:.04em}
.fev{margin-top:6px;font-size:.8rem} .fev code{font-size:.78rem;word-break:break-all}
.fev pre{margin:4px 0 0;max-height:220px;overflow:auto;font-size:.75rem;white-space:pre-wrap;word-break:break-all;background:color-mix(in srgb,var(--ink) 5%,transparent);padding:6px 8px;border-radius:4px}
td.l,th.l{text-align:left!important;white-space:normal!important}
td.err{white-space:normal!important;min-width:220px;max-width:340px;color:var(--muted);font-size:.85rem;font-family:ui-monospace,Consolas,monospace;overflow-wrap:anywhere}
.na{color:var(--muted);font-weight:600}
table.bench th,table.bench td{text-align:left!important;white-space:normal!important;vertical-align:top}
table.bench th:nth-child(1){width:18%} table.bench th:nth-child(2){width:30%} table.bench th:nth-child(4){width:14%}
table.urls{width:100%;border-collapse:collapse;font-size:.88rem;table-layout:fixed}
.issue{border:1px solid var(--line);border-left:4px solid var(--bad);border-radius:6px;padding:12px 16px;margin:0 0 12px;break-inside:avoid}
.issue.warn{border-left-color:var(--muted)}
.issue p{margin:6px 0} .issue .ihead{display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}
.issue .ihead b{min-width:0;overflow-wrap:anywhere}
.issue .cnt{margin-left:auto;color:var(--muted);font-size:.9rem}
.issue .where,.issue ul.ex{color:var(--muted);font-size:.88rem} .issue ul.ex{margin:4px 0 0;padding-left:18px}
.issue code,ul.obs code{font-family:ui-monospace,Consolas,monospace;font-size:.85em;overflow-wrap:anywhere}
main a{color:var(--accent-text)}
table.urls caption{text-align:left;color:var(--muted);font-size:.8rem;padding:4px 0 6px}
table.urls th{text-align:left!important;font-weight:500;color:var(--muted);width:24%;padding:6px 12px 6px 0;vertical-align:top;border-top:1px solid var(--line);white-space:normal!important}
table.urls td{text-align:left;white-space:normal!important;word-break:break-all;padding:6px 0;border-top:1px solid var(--line);font-family:ui-monospace,Consolas,monospace;font-size:.82rem;overflow-wrap:anywhere}
table.urls a{color:inherit;text-decoration:none}
@media (max-width:640px){table.urls th{width:auto;display:block;border-top:1px solid var(--line);padding-bottom:0}
table.urls td{display:block;border-top:0}}
"""


DESIGN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "brand", "design")


def _design_file(name, binary=False):
    try:
        with open(os.path.join(DESIGN_DIR, name), "rb" if binary else "r") as fh:
            return fh.read()
    except OSError:
        return b"" if binary else ""


def _data_uri(name, mime):
    raw = _design_file(name, binary=True)
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}" if raw else ""


def theme_css():
    """The app's design tokens and theme layer, with Poppins embedded so the file (and its PDF) works on its own."""
    fonts = "".join(f"@font-face{{font-family:Poppins;src:url({_data_uri(f'Poppins-{w}.woff2', 'font/woff2')}) "
                    f"format(\"woff2\");font-weight:{n};font-display:swap}}"
                    for w, n in (("Regular", 400), ("SemiBold", 600), ("Bold", 700)) if _design_file(f"Poppins-{w}.woff2", True))
    app = re.sub(r"@font-face\{[^}]*\}\s*", "", _design_file("attestation.css"))
    return fonts + _design_file("tokens.css") + app


LOGO_LIGHT = _data_uri("logo-horizontal-full-colour.svg", "image/svg+xml")
LOGO_DARK = _data_uri("logo-horizontal-white.svg", "image/svg+xml")
APP_HEADER = ('<header class="top"><div class="bar">'
              + (f'<img class="ozone-logo ozone-logo-light" src="{LOGO_LIGHT}" alt="Ozone API">' if LOGO_LIGHT else "")
              + (f'<img class="ozone-logo ozone-logo-inverse" src="{LOGO_DARK}" alt="">' if LOGO_DARK else "")
              + '<span class="name">Attestation</span></div></header>')
# The app's theme when opened from it (same browser storage); otherwise the system setting. Printing is always light.
THEME_JS = """<script>(function () {
  var t; try { t = localStorage.getItem("ozone-attestation-theme"); } catch (e) {}
  if (t !== "light" && t !== "dark") t = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  document.documentElement.dataset.theme = t;
})();</script>"""


def details_html(ctx):
    """Tested-against block: tenant profile, test profile, standard and every URL from discovery."""
    rc = ctx.get("run_ctx") or {}
    if not rc:
        return ""
    e = html.escape
    mode = {"Integration": f"Integration · {rc.get('platform') or 'Ozone'} Connect ({rc.get('authentication') or 'no authentication'})",
            "E2E": "E2E · as a TPP"}.get(rc.get("mode") or "")
    meta = [("Testing mode", mode), ("Tenant profile", rc.get("tenant")), ("Test profile", rc.get("profile")),
            ("Standard", rc.get("standard")), ("Areas tested", ", ".join(rc.get("areas") or []))]
    meta_html = "".join(f"<div><dt>{e(k)}</dt><dd>{e(v)}</dd></div>" for k, v in meta if v)
    urls = "".join(f"<tr><th>{e(u['label'])}</th><td>{e(u['url'])}</td></tr>" for u in rc.get("urls") or [])
    return (f"<section class=\"details\"><dl class=\"meta\">{meta_html}</dl>"
            + (f"<table class=\"urls\"><caption>Tenant profile URLs</caption><tbody>{urls}</tbody></table>" if urls else "")
            + "</section>")


def context_html(ctx):
    """Run context: a collapsed disclosure in the overview; printing opens it."""
    body = details_html(ctx)
    if not body:
        return ""
    rc = ctx.get("run_ctx") or {}
    e = html.escape
    tag = " · ".join(x for x in (rc.get("mode"), rc.get("standard")) if x)
    return (f"<details class=\"ctx\"><summary><span class=\"lbl\">Run context and tenant URLs</span>"
            + (f"<span class=\"std\"> · {e(tag)}</span>" if tag else "") + f"</summary>{body}</details>")


def verdict_lines(ctx):
    """Summary-level lines under the verdict: each failed test with its scale, then what couldn't be assessed.
    Each line: {"kind": "fail"|"na", "label", "text", "link": (text, anchor) or None}."""
    lines, na = [], []
    for s in ctx["suites"]:
        if s in ("functional", "fapi"):
            a, fr = (ctx["fn_assess"], ctx.get("functional") or {}) if s == "functional" else (ctx["fapi_assess"], ctx.get("fapi") or {})
            if a["status"] == "failed":
                bad = [r for r in fr.get("results", []) if r["status"] in ("failed", "error")]
                ran = sum(1 for r in fr.get("results", []) if r["status"] != "skipped")
                eps = len({r["endpoint"] for r in bad})
                lines.append({"kind": "fail", "label": SUITE_TITLES[s],
                              "text": f"{len(bad)} of {ran} test cases failed, on {eps} endpoint{'s' if eps != 1 else ''}",
                              "link": ("View failed test cases ›", s)})
            elif a["status"] != "passed":
                na.append({"kind": "na", "label": SUITE_TITLES[s], "text": a["text"].rstrip("."), "link": None})
        if s == "schema":
            a, sc = ctx["schema_assess"], ctx.get("schema") or {}
            if a["status"] == "failed":
                eps = sc.get("endpoints") or []
                n_fail = sc.get("failed", sum(x["failed"] for x in eps))
                lines.append({"kind": "fail", "label": SUITE_TITLES[s],
                              "text": f"{n_fail:,} of {sc.get('validated', 0):,} responses failed across "
                                      f"{sum(1 for x in eps if x['failed'])} of {len(eps)} endpoints",
                              "link": ("View schema issues ›", "schema")})
            elif a["status"] != "passed":
                na.append({"kind": "na", "label": SUITE_TITLES[s], "text": a["text"].rstrip("."), "link": None})
        elif s == "performance":
            if ctx["perf_verdict"][0] != "Passed":
                text = re.sub(r"\s*See What we found\.?$", "", ctx["perf_verdict"][1]).rstrip(".")
                lines.append({"kind": "fail", "label": SUITE_TITLES[s], "text": text,
                              "link": ("View benchmarks ›", "benchmarks")})
            for c in ctx["checks"]:   # "Not in scope" is by design, not a gap in this run
                if c["ok"] is None and "scope" not in (c.get("na") or "").lower():
                    na.append({"kind": "na", "label": c["name"],
                               "text": c.get("na_reason") or c.get("measured") or c.get("na") or "",
                               "link": ("View benchmarks ›", "benchmarks")})
    return lines + na


def verdict_html(ctx):
    e = html.escape
    passed = ctx["verdict"][0] == "Passed"
    items = verdict_lines(ctx)
    lis = "".join(
        f"<li class=\"{x['kind']}\">" + ("Not assessed<span class=\"sep\">·</span>" if x["kind"] == "na" else "")
        + f"<b>{e(x['label'])}</b>" + ("<span class=\"sep\">·</span>" if x["kind"] == "fail" else ": ")
        + e(x["text"]) + (f"<a href=\"#{x['link'][1]}\">{e(x['link'][0])}</a>" if x["link"] else "") + "</li>"
        for x in items)
    lead = "" if any(x["kind"] == "fail" for x in items) else f"<span class=\"vlead\">{e(ctx['verdict'][1])}</span>"
    return (f"<div class=\"vrow\"><span class=\"vbadge {'pass' if passed else 'fail'}\"><span aria-hidden=\"true\">"
            f"{'✓' if passed else '✕'}</span>{e(ctx['verdict'][0])}</span>{lead}</div>"
            + (f"<ul class=\"vlines\">{lis}</ul>" if lis else ""))


def card(cid, title, note, body, open_=True):
    """A collapsible section card; its note stays visible in the header when the card is closed."""
    e = html.escape
    return (f"<details class=\"card\" id=\"{e(cid)}\"{' open' if open_ else ''}><summary><h2>{e(title)}</h2>"
            + (f"<small>{e(note)}</small>" if note else "") + f"</summary><div class=\"card-body\">{body}</div></details>")


def card_from(fragment, note, cid=None):
    """Turn a section that starts with its own <h2> into a card."""
    m = re.match(r'\s*<h2(?: id="([^"]*)")?>(.*?)</h2>(.*)\Z', fragment, re.S)
    if not m:
        return fragment
    title = re.sub(r"^\d+\.\s*", "", html.unescape(m.group(2)))
    return card(cid or m.group(1) or re.sub(r"\W+", "-", title.lower()), title, note, m.group(3))


def suite_note(ctx, key):
    """Header note for a functional or FAPI card: how its cases ended."""
    res = (ctx.get(key) or {}).get("results") or []
    count = {}
    for r in res:
        count[r["status"]] = count.get(r["status"], 0) + 1
    bad = count.get("failed", 0) + count.get("error", 0)
    parts = [f"{count.get('passed', 0)} passed", f"{bad} failed" if bad else "",
             f"{count['warning']} warning{'s' if count['warning'] != 1 else ''}" if count.get("warning") else "",
             f"{count['skipped']} skipped" if count.get("skipped") else ""]
    return " · ".join(x for x in parts if x)


def schema_note(ctx):
    sc = ctx.get("schema") or {}
    if not sc.get("validated"):
        return ctx["schema_assess"]["text"].rstrip(".")
    eps = sc.get("endpoints") or []
    return (f"{sc['validated'] - sc.get('failed', 0):,} of {sc['validated']:,} responses conforming · "
            f"{sum(1 for x in eps if x['failed'])} of {len(eps)} endpoints with failures")


PDF_JS = """
<script>
document.getElementById("pdfBtn").addEventListener("click", async function () {
  var run = this.dataset.run;
  if (run && location.protocol.indexOf("http") === 0) {
    try {   // the app renders the PDF when it can; otherwise the browser's own Save as PDF
      var r = await fetch("/ob-runs/" + run + "/report-pdf", {method: "HEAD"});
      if (r.ok) { location.href = "/ob-runs/" + run + "/report-pdf"; return; }
    } catch (e) {}
  }
  window.print();
});
// Times are written in UTC; show them in the reader's time zone, as the app does.
document.querySelectorAll("time[datetime]").forEach(function (t) {
  var d = new Date(t.getAttribute("datetime"));
  if (!isNaN(d)) t.textContent = d.toLocaleString("en-GB", {day: "2-digit", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", timeZoneName: "short"});
});
// A link to a closed section opens it.
function openTarget() {
  var t = location.hash && document.getElementById(decodeURIComponent(location.hash.slice(1)));
  if (t && t.tagName === "DETAILS") t.open = true;
}
addEventListener("hashchange", openTarget);
openTarget();
// Print every section open and in the light theme.
var printTheme;
addEventListener("beforeprint", function () {
  document.querySelectorAll("details").forEach(function (d) { d.dataset.wasOpen = d.open; d.open = true; });
  printTheme = document.documentElement.dataset.theme; document.documentElement.dataset.theme = "light";
});
addEventListener("afterprint", function () {
  document.querySelectorAll("details").forEach(function (d) { d.open = d.dataset.wasOpen === "true"; });
  if (printTheme) document.documentElement.dataset.theme = printTheme;
});
</script>
"""


def _result_cell(c):
    if c["ok"] is None:
        return f"<td class=\"na\">{html.escape(c.get('na', 'Not in scope'))}</td>"
    return f"<td class=\"{'ok' if c['ok'] else 'bad'}\">{'Met' if c['ok'] else 'Not met'}</td>"


BENCH_NOTE = ("Throughput is set from the existing digital channel: the requests per second it handles in its peak "
              "hour, multiplied by 2 to add the stress element. Performance and error rate are the recommended "
              f"benchmarks from the {OBL_REF}; only 5xx responses count as errors, as 4xx are attributable to the "
              "TPP.")


SUITE_TITLES = {"functional": "Functional conformance", "fapi": "FAPI security", "performance": "Performance",
                "schema": "Schema conformance"}
FAPI_NOTE = ("The authorisation server and APIs checked against FAPI 1.0 Advanced (Final) with the UK Open Banking "
             "profile, as in the OpenID Foundation's FAPI1-Advanced-Final test plan (openbanking_uk): published "
             "configuration, TLS, signed request objects with one thing wrong at a time, the code flow and ID token, the "
             "token endpoint and FAPI headers on the APIs. Authorisation checks are judged through Ozone headless when "
             "the tenant has it. A failed MUST fails the test; SHOULD is a warning. These checks show how closely the financial institution follows FAPI; OpenID FAPI certification requires the OpenID Foundation's own conformance suite.")
SCHEMA_NOTE = ("Every validated response is checked against the official UK Open Banking OpenAPI specification "
               "published by Open Banking Limited: the status code must be documented for the endpoint, the content "
               "type must be one the specification allows, required headers must be present, and the JSON body must "
               "match the response schema: required fields, types, formats (dates, URIs, amounts) and code lists "
               "(enumerations). Validation runs after each response has been timed, so it doesn't affect the "
               "performance results.")


SCHEMA_NOTE_OC = ("Integration mode: every validated response from the bank's Ozone Connect implementation is checked "
                  "against the Ozone Connect specification it implements: the status code must be documented for the "
                  "endpoint, the content type must be one the specification allows, and the JSON body must match the "
                  "response schema: required fields, types, formats and code lists. Ozone itself validates these "
                  "responses, so a non-conforming response can fail a TPP's request in production. Validation runs "
                  "after each response has been timed, so it doesn't affect the performance results.")


def suite_rows(ctx):
    """One row per suite in this run: (title, status, text)."""
    rows = []
    for s in ctx["suites"]:
        if s in ("functional", "fapi"):
            a = ctx["fn_assess"] if s == "functional" else ctx["fapi_assess"]
            rows.append((SUITE_TITLES[s], a["status"], a["text"]))
        elif s == "performance":
            rows.append((SUITE_TITLES[s], ctx["perf_verdict"][0].lower(), ctx["perf_verdict"][1]))
        elif s == "schema":
            a = ctx["schema_assess"]
            rows.append((SUITE_TITLES[s], a["status"], a["text"]))
    return rows


def _status_word(status):
    return {"passed": "Passed", "failed": "Failed"}.get(status, "Not assessed")


def schema_html(ctx, number):
    e = html.escape
    sc = ctx.get("schema") or {}
    a = ctx["schema_assess"]
    specs = "".join((f"<li><a href=\"{e(s['url'])}\">{e(s['title'])} v{e(s['release'])}</a> " if s.get("url") else
                     f"<li>{e(s['title'])} v{e(s['release'])} ")
                    + f"<span class=\"note\">({e(s['file'])})</span></li>" for s in (sc.get("specs") or {}).values())
    mode = ("Every response was validated." if sc.get("mode") == "every" else
            f"Sampled: every response for the first {sc.get('sampling', {}).get('full_per_endpoint', 25)} calls of "
            f"each endpoint, then one in {sc.get('sampling', {}).get('every_nth', 20)}.")
    note = SCHEMA_NOTE if not (sc.get("standard") or "").startswith("Ozone Connect") else SCHEMA_NOTE_OC
    parts = [f"<h2 id=\"schema\">{number}. Schema conformance</h2><p class=\"note\">{e(note)}</p>"
             f"<p class=\"note\"><b>Specifications:</b></p><ul class=\"obs\">{specs}</ul>"
             f"<p class=\"note\"><b>Responses validated:</b> {sc.get('validated', 0):,}. {e(mode)}</p>"]
    if not sc.get("validated"):
        parts.append(f"<p class=\"note\">{e(a['text'])}</p>")
        return "".join(parts)
    rows = "".join(
        f"<tr><td class=\"l\">{e(x['area'])}</td><td class=\"l\">{e(x['method'])} {e(x['path'])}</td>"
        f"<td>{x['validated']:,}</td><td>{x['passed']:,}</td>"
        f"<td class=\"l\">{e(', '.join(f'{k}×{v}' for k, v in sorted(x['statuses'].items())))}</td>"
        f"<td class=\"{'bad' if x['failed'] else 'ok'}\">{'Fail' if x['failed'] else ('Pass*' if x['issues'] else 'Pass')}</td></tr>"
        for x in sc["endpoints"])
    parts.append("<h3>Endpoints</h3><div class=\"scroll\"><table><thead><tr><th class=\"l\">Area</th>"
                 "<th class=\"l\">Endpoint</th><th>Validated</th><th>Conforming</th><th class=\"l\">Status codes</th>"
                 f"<th>Result</th></tr></thead><tbody>{rows}</tbody></table></div>"
                 + ("<p class=\"note\">Pass* = conforming, with warnings below.</p>"
                    if any(x["issues"] and not x["failed"] for x in sc["endpoints"]) else ""))
    issues = [(x, i) for x in sc["endpoints"] for i in x["issues"]]
    if issues:
        blocks = []
        for x, i in issues:
            fail = i["severity"] == "fail"
            ex = "".join(
                f"<li>{('value <code>' + e(str(s['value'])) + '</code>') if s.get('value') is not None else e(s.get('path') or '')}"
                f"{(' · interaction <code>' + e(s['interaction_id']) + '</code>') if s.get('interaction_id') else ''}</li>"
                for s in i["examples"])
            blocks.append(
                f"<div class=\"issue {'fail' if fail else 'warn'}\"><div class=\"ihead\"><span class=\"{'bad' if fail else 'na'}\">"
                f"{'Fail' if fail else 'Warning'}</span><b>{e(x['method'])} {e(x['path'])}</b>"
                f"<span class=\"cnt\">{i['count']:,} response{'s' if i['count'] != 1 else ''}</span></div>"
                f"<p><b>{e(i['title'])}:</b> {e(i['message'])}</p>"
                + (f"<p class=\"where\">Field <code>{e(i['where'])}</code>"
                   + (f" · rule <code>{e(i['spec'])}</code>" if i["spec"] else "") + "</p>" if i["where"] or i["spec"] else "")
                + (f"<ul class=\"ex\">{ex}</ul>" if ex else "") + "</div>")
        parts.append("<h3>Issues found</h3><p class=\"note\">Each distinct issue once, with how many validated responses "
                     "had it. <b>Field</b> is where it is in the response body (* = any item of a list); <b>rule</b> is "
                     "where the requirement is defined in the specification. The interaction IDs "
                     "(x-fapi-interaction-id) can be looked up in the financial institution's logs.</p>" + "".join(blocks))
    else:
        parts.append("<p class=\"note\">No issues found.</p>")
    if sc.get("errors"):
        parts.append("<p class=\"note\">Responses that could not be validated: " +
                     e("; ".join(sc["errors"][:5])) + "</p>")
    return "".join(parts)


FN_NOTE = ("Test cases run one at a time against the bank's Ozone Connect, the way the Ozone platform calls it, before "
           "any load. Each case is tied to a numbered requirement of the Ozone Connect specification where one exists, "
           "and to the UK Open Banking code lists of the version under test. A failed MUST requirement fails the test; a "
           "failed SHOULD is a warning; MAY requirements are reported for information only. Positive cases are also "
           "validated against the specification's response schemas.")
FN_NOTE_E2E = ("Test cases run one at a time as a TPP, through the platform, before any load: consents (creation, "
               "read-back, deletion, invalid requests), tokens, permissions, which accounts are visible, date windows and "
               "paging, idempotency, request signing and the payment lifecycle (authorised, submitted, consumed, no second "
               "payment). Positive responses are validated against the UK Open Banking OpenAPI specification of the "
               "version under test. A failed MUST fails the test; a failed SHOULD is a warning; MAY is reported only. "
               "Cases that need a consent authorised in advance are skipped, with the reason, when it isn't there.")
FN_KIND = {"positive": "Positive", "negative": "Negative", "business": "Business logic", "version": "OBIE version"}
FN_WORD = {"failed": "Failed", "error": "Error", "warning": "Warning", "passed": "Passed", "info": "Info", "skipped": "Skipped"}


def functional_html(ctx, key="functional"):
    e = html.escape
    fr = ctx.get(key) or {}
    res = fr.get("results") or []
    c = fr.get("counts") or {}
    kinds = {}
    for r in res:
        k = kinds.setdefault(r["kind"], {})
        k[r["status"]] = k.get(r["status"], 0) + 1
    krows = "".join(f"<tr><td class=\"l\"><b>{e(FN_KIND.get(k, k))}</b></td>"
                    + "".join(f"<td>{v.get(st, 0):,}</td>" for st in ("passed", "failed", "warning", "info", "skipped"))
                    + "</tr>" for k, v in kinds.items())

    def ev_html(r):
        out = []
        for ev in r.get("evidence") or []:
            rq, rs = ev.get("request", {}), ev.get("response", {})
            out.append(f"<div class=\"fev\"><code>{e(rq.get('method', ''))} {e(rq.get('url', ''))}</code>"
                       + (f"<br><code>→ HTTP {rs['status']}</code>" if rs.get("status") is not None else f"<br><code>→ {e(str(rs.get('error', '')))}</code>")
                       + (f"<pre>{e(rs['body'][:1200])}</pre>" if rs.get("body") else "") + "</div>")
        return "".join(out)

    def table(rows, with_ev):
        if not rows:
            return ""
        body = "".join(
            f"<tr class=\"f-{r['status']}\"><td class=\"l\"><span class=\"fst {r['status']}\">{FN_WORD.get(r['status'], r['status'])}</span></td>"
            f"<td class=\"l\">{e(r['title'])}<div class=\"fmeta\">{e(r['endpoint'])}"
            + "".join(f" <span class=\"freq\">{e(q)}</span>" for q in r.get("requirements") or [])
            + f" <span class=\"flevel\">{e(r.get('level', '').upper())}</span></div>"
            + (f"<div class=\"note\">{e(r['why'])}</div>" if r.get("why") and with_ev else "")
            + (ev_html(r) if with_ev else "")
            + f"</td><td class=\"l\">{e(FN_KIND.get(r['kind'], r['kind']))}</td><td class=\"l\">{e(r.get('expected') or '–')}</td>"
            f"<td class=\"l\">{e(r.get('actual') or '–')}</td></tr>" for r in rows)
        return ("<div class=\"scroll\"><table class=\"bench ftable\"><thead><tr><th class=\"l\">Result</th><th class=\"l\">Test case</th>"
                "<th class=\"l\">Kind</th><th class=\"l\">Expected</th><th class=\"l\">Got</th></tr></thead>"
                f"<tbody>{body}</tbody></table></div>")
    problems = [r for r in res if r["status"] in ("failed", "error", "warning")]
    problems.sort(key=lambda r: ["failed", "error", "warning"].index(r["status"]))
    others = [r for r in res if r["status"] in ("info", "skipped")]
    passed = [r for r in res if r["status"] == "passed"]
    specs = "".join(f"<li>{e(sp.get('title', a))} {e(sp.get('release', ''))} <span class=\"note\">({e(sp.get('file', ''))})</span></li>"
                    for a, sp in (fr.get("specs") or {}).items())
    note = FAPI_NOTE if key == "fapi" else FN_NOTE_E2E if fr.get("scope") == "E2E" else FN_NOTE
    head = (f"{e(attest_fapi.STANDARD)}" + ("" if fr.get("headless") else " · without Ozone headless") if key == "fapi"
            else f"UK Open Banking v{e(str(fr.get('obie_version') or '3.1'))}")
    return (f"<h2 id=\"{key}\">{SUITE_TITLES[key]}</h2><p class=\"note\">{e(note)}</p>"
            f"<p class=\"note\">{head} · {len(res):,} {'checks' if key == 'fapi' else 'test cases'} · "
            f"{fr.get('calls', 0):,} calls</p>" + (f"<ul class=\"note\">{specs}</ul>" if specs else "")
            + "<div class=\"scroll\"><table class=\"bench\"><thead><tr><th class=\"l\">Kind</th><th>Passed</th><th>Failed</th>"
              f"<th>Warnings</th><th>Info</th><th>Skipped</th></tr></thead><tbody>{krows}</tbody></table></div>"
            + (f"<h3>Failed cases and warnings ({len(problems)})</h3><p class=\"note\">Each with the request sent and the "
               f"response received.</p>{table(problems, True)}" if problems else "<p>No failed cases and no warnings.</p>")
            + (f"<h3>Informational and skipped ({len(others)})</h3>{table(others, False)}" if others else "")
            + (f"<h3>Passed ({len(passed)})</h3>{table(passed, False)}" if passed else ""))


def functional_md(ctx, key="functional"):
    fr = ctx.get(key) or {}
    res = fr.get("results") or []
    lines = [f"## {SUITE_TITLES[key]}", "", FAPI_NOTE if key == "fapi" else FN_NOTE_E2E if fr.get("scope") == "E2E" else FN_NOTE, "",
             (attest_fapi.STANDARD if key == "fapi" else f"UK Open Banking v{fr.get('obie_version') or '3.1'}") + f" · {len(res)} test cases", ""]
    lines += ["| Result | Test case | Requirement | Expected | Got |", "|---|---|---|---|---|"]
    order = ["failed", "error", "warning", "info", "skipped", "passed"]
    for r in sorted(res, key=lambda r: order.index(r["status"]) if r["status"] in order else 9):
        lines.append(f"| {FN_WORD.get(r['status'], r['status'])} | {r['title']} | {', '.join(r.get('requirements') or []) or '–'} "
                     f"({(r.get('level') or '').upper()}) | {(r.get('expected') or '–').replace('|', '/')} | {(r.get('actual') or '–').replace('|', '/')} |")
    return lines + [""]


def build_html(ctx):
    e = html.escape
    a = ctx["args"]
    split = ctx.get("split") or {}
    run_id = str((ctx.get("run_ctx") or {}).get("run_id", ""))
    charts = ctx["charts"]
    tgt = ctx.get("target")
    rows = "".join(
        f"<tr><td class=\"l\">{e(label(x))}</td><td>{x['count']:,}</td><td>{fmt_ms(x['avg'])}</td>"
        f"<td>{fmt_ms(split[x['name']]['server']) if x['name'] in split else '–'}</td>"
        f"<td>{fmt_ms(x['p95'])}</td><td>{x.get('n5xx', 0):,}</td>"
        f"<td>{x.get('n4xx', 0):,}" + (f" ({100.0 * x.get('n4xx', 0) / x['count']:.1f}%)" if x.get('n4xx') and x['count'] else "") + "</td>"
        f"<td class=\"{'ok' if x['ok'] else 'bad'}\">{('Pass' if x['ok'] else 'Fail') if is_api(x) else '–'}</td></tr>"
        for x in ctx["endpoints"])
    bench = "".join(f"<tr><td>{e(c['name'])}</td><td>{e(c['target'])}</td><td>{e(c['measured'])}</td>{_result_cell(c)}</tr>"
                    for c in ctx["checks"])
    et = "".join(
        f"<tr><td class=\"l\"><b>{e(r['label'])}</b></td><td class=\"l\">{'Yes' if r['counts'] else 'No'}"
        f"</td>"
        f"<td>{r['count']:,}</td><td>{r['share']:.2f}%</td>"
        f"<td class=\"l\">{e(r['where'] or '–')}{('; ' + e(r['when'])) if r['when'] else ''}</td>"
        f"<td class=\"l err\">{e(r['example'] or '–')}</td></tr>" for r in ctx["error_types"])
    facts = "".join(f"<div><dt>{e(k)}</dt><dd>{e(v)}</dd></div>" for k, v in ctx["facts"])
    obs = "".join(f"<li>{e(n)}</li>" for n in ctx["notes"])
    check = {c["name"]: c for c in ctx["checks"]}
    met = [c for c in ctx["checks"] if c["ok"] is not None]

    # Overview: verdict, key figures, run context and anything that needs the reader's attention.
    overview = [verdict_html(ctx), f"<dl class=\"facts\">{facts}</dl>", context_html(ctx)]
    if "performance" in ctx["suites"] and ctx.get("callout"):
        overview.append(f"<div class=\"callout\">{ctx['callout']}</div>")
    if "performance" in ctx["suites"] and ctx.get("run_notes"):
        notes = "".join(f"<li>{e(n)}</li>" for n in ctx["run_notes"])
        overview.append(f"<div class=\"callout\"><b>Notes from the run</b><ul class=\"obs\" style=\"margin:6px 0 0\">"
                        f"{notes}</ul></div>")
    if len(ctx["suites"]) > 1 or ctx["suites"] != ["performance"]:
        rows_s = suite_rows(ctx)
        over_note = f"{ctx['verdict'][0]} · {sum(1 for _, st, _ in rows_s if st == 'passed')} of {len(rows_s)} tests passed"
    else:
        over_note = f"{ctx['verdict'][0]} · {sum(1 for c in met if c['ok'])} of {len(met)} benchmarks met"
    cards = [card("overview", "Overview", over_note, "".join(overview))]

    if len(ctx["suites"]) > 1 or ctx["suites"] != ["performance"]:
        srows = "".join(f"<tr><td class=\"l\"><b>{e(t)}</b></td><td class=\"{'ok' if s == 'passed' else 'bad' if s == 'failed' else 'na'}\">"
                        f"{_status_word(s)}</td><td class=\"l\">{e(x)}</td></tr>" for t, s, x in suite_rows(ctx))
        cards.append(card("summary", "Attestation summary", "The overall result passes only when every test passes",
                          "<div class=\"scroll\"><table class=\"bench\"><thead><tr><th class=\"l\">Test</th><th>Result</th>"
                          f"<th class=\"l\">Summary</th></tr></thead><tbody>{srows}</tbody></table></div>"))
    if "functional" in ctx["suites"]:
        cards.append(card_from(functional_html(ctx), suite_note(ctx, "functional")))
    if "fapi" in ctx["suites"]:
        cards.append(card_from(functional_html(ctx, "fapi"), suite_note(ctx, "fapi")))

    if "performance" in ctx["suites"]:
        bench_note = ("All benchmarks met" if all(c["ok"] for c in met) else
                      ", ".join(c["name"] for c in met if not c["ok"]) + " not met")
        cards.append(card("benchmarks", "Benchmarks", bench_note,
                          f"<p class=\"note\">{e(BENCH_NOTE)}</p><div class=\"scroll\"><table class=\"bench\"><thead><tr>"
                          "<th>Requirement</th><th>Benchmark</th><th>This run</th><th>Result</th></tr></thead>"
                          f"<tbody>{bench}</tbody></table></div>"))
        if obs and ctx["perf_verdict"][0] != "Passed":
            cards.append(card("found", "What we found", f"{len(ctx['notes'])} finding{'s' if len(ctx['notes']) != 1 else ''}",
                              f"<ul class=\"obs\">{obs}</ul>"))
        if charts.get("throughput"):
            tnote = ("Requests per second and concurrent users over the run." +
                     (f" The target line is the peak-hour usage of the existing digital channel ({tgt['peak']:g} req/s) "
                      f"multiplied by {tgt['factor']:g}, the stress element. Sustained throughput is measured once all "
                      "users are running." if tgt else " No throughput target: set the peak-hour usage in the test profile."))
            th = check.get("Throughput and users") or {}
            cards.append(card("throughput", "Throughput and users", th.get("measured", ""),
                              f"<p class=\"note\">{e(tnote)}</p>{charts['throughput']}"))
        bp = ctx.get("bp")
        perf_note = (f"The configured limit is an average of {a.avg_ms:g} ms per endpoint response. " +
                     (f"Degradation point at about {bp['users']:,.0f} concurrent users: from there, an endpoint’s average "
                      f"or the 5xx share stayed over the benchmark for {a.sustain} seconds or more." if bp else
                      f"No degradation point: no endpoint’s average stayed above {a.avg_ms:g} ms for {a.sustain} "
                      "seconds or more."))
        perf = [f"<p class=\"note\">{e(perf_note)}</p>"]
        if charts.get("avg_time"):
            perf.append("<h3>Average response time per endpoint over time</h3><p class=\"note\">10-second rolling "
                        "average. The slowest four endpoints are shown separately; the rest as their mean. Endpoints "
                        "called less than once every 5 seconds, such as payment submissions, show each call as a dot.</p>"
                        + charts["avg_time"])
        if charts.get("split"):   # one chart: each bar is the endpoint's average, split into where the time went
            perf.append("<h3>Average response time per endpoint</h3><p class=\"note\">Over the whole run, slowest first, "
                        "against the benchmark (dashed line). Each bar is split into where the time goes: "
                        "<b>connection setup</b> is paid only when a new connection is opened (TCP and TLS handshake), so "
                        "it is spread over all requests; <b>network round trip</b> is the measured time to reach the "
                        "resource server and back; <b>server processing</b> is the rest of the wait for the first byte, an "
                        "estimate of the financial institution’s own time; <b>download</b> is receiving the response body, "
                        "which grows with response size.</p>" + charts["split"])
        else:
            perf.append("<h3>Average response time per endpoint</h3><p class=\"note\">Over the whole run, slowest first, "
                        f"against the benchmark.</p>{charts['endpoints']}")
        if charts.get("network"):
            perf.append("<h3>Network latency over time</h3><p class=\"note\">The network round trip is measured every "
                        "5 seconds by opening a TCP connection to the resource server. If both lines rise together, the "
                        "network slowed down; if only the wait for the first byte rises, the server did. A TCP connect "
                        "also includes the server accepting the connection, so it can rise briefly when many connections "
                        "open at once, for example at the start of a run.</p>" + charts["network"])
        if charts.get("latency"):
            perf.append("<h3>Response time percentiles</h3><p class=\"note\">For engineers: p50, p95 and p99 across all "
                        "endpoints. Informational only; Locust rounds these (10 ms steps between 100 ms and 1 s).</p>"
                        + charts["latency"])
        pc = check.get("Performance") or {}
        cards.append(card("performance", "Performance", pc.get("measured", ""), "".join(perf)))

        errs = ["<p class=\"note\">Only 5xx responses count towards the benchmark. Other errors are shown separately "
                "so their cause is visible.</p>"]
        if charts.get("e5xx"):
            errs.append(f"<h3>5xx errors</h3>{charts['e5xx']}")
            errs.append("<h3>Other errors</h3><p class=\"note\">Every error that isn’t a 5xx, by type: 4xx responses, "
                        "which OBL attributes to the TPP, and requests that got no reply. Shown so their cause is "
                        "visible; they don’t count towards the error rate benchmark.</p>"
                        + (charts.get("eother") or "<p class=\"note\">No other errors in this run.</p>"))
        elif charts.get("errors"):
            errs.append("<h3>All errors</h3><p class=\"note\">This run was recorded before errors were split by type, "
                        "so 5xx and other errors are shown together here; the error rate benchmark above counts 5xx "
                        "only.</p>" + charts["errors"])
        errs.append("<h3>Errors by type</h3><p class=\"note\">Every error the financial institution returned, grouped by "
                    "type, with where and when it happened and an example message.</p>"
                    "<div class=\"scroll\"><table><thead><tr><th class=\"l\">Type</th><th class=\"l\">Counts towards "
                    "benchmark</th><th>Requests</th><th>Share</th><th class=\"l\">Where / when</th><th class=\"l\">"
                    f"Example message</th></tr></thead><tbody>{et}</tbody></table></div>")
        ec = check.get("Error rate") or {}
        other = sum(r["count"] for r in ctx["error_types"] if not r["counts"])
        enote = ec.get("measured", "") + (f" · {other:,} other errors" if other else "")
        cards.append(card("errors", "Error rate", enote, "".join(errs)))

        api_eps = [x for x in ctx["endpoints"] if is_api(x)]
        failing = sum(1 for x in api_eps if not x["ok"])
        cards.append(card("endpoints", "Endpoints summary",
                          f"{len(api_eps)} endpoints · " + (f"{failing} failing" if failing else "all pass"),
                          f"<p class=\"note\">Sorted by average response time. An endpoint passes when its average is "
                          f"≤ {a.avg_ms:g} ms and 5xx ≤ {a.max_5xx_pct:g}%. Token and settings lines are shown for "
                          "information only.</p><div class=\"scroll\"><table><thead><tr><th class=\"l\">Endpoint</th>"
                          "<th>Requests</th><th>Average</th><th>Server (est.)</th><th>p95</th><th>5xx</th><th>4xx</th>"
                          f"<th>Status</th></tr></thead><tbody>{rows}</tbody></table></div>"))
    if "schema" in ctx["suites"]:
        cards.append(card_from(schema_html(ctx, 0), schema_note(ctx)))

    source = os.path.basename(ctx["prefix"]) + ("_*.csv" if "performance" in ctx["suites"] else "_*")
    page = (f"<!doctype html><html lang=\"en\" data-theme=\"light\"><head><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"><title>{e(ctx['title'])}</title>"
            f"{THEME_JS}<style>{theme_css()}{CSS}</style></head><body>{APP_HEADER}<main>"
            f"<div class=\"titlebar\"><div><h1>{e(ctx['title'])}</h1><p class=\"sub\">{e(ctx['subtitle'])}</p></div>"
            f"<button class=\"pdf\" type=\"button\" id=\"pdfBtn\" data-run=\"{e(run_id)}\">Download PDF</button></div>"
            + "".join(cards)
            + f"<footer>Generated {e(fmt_time(datetime.now(timezone.utc).timestamp()))} from {e(source)}</footer>"
            f"</main>{PDF_JS}</body></html>")
    # Every "dd Mon YYYY, HH:MM UTC" becomes a <time> the page shows in the reader's time zone.
    return re.sub(r"\b(\d{2} \w{3} \d{4}, \d{2}:\d{2}) UTC",
                  lambda m: f"<time datetime=\"{datetime.strptime(m.group(1), '%d %b %Y, %H:%M').strftime('%Y-%m-%dT%H:%M:00Z')}\">"
                            f"{m.group(0)}</time>", page)


def build_md(ctx):
    a = ctx["args"]
    lines = [f"# {ctx['title']}", "", f"**{ctx['verdict'][0]}.** {ctx['verdict'][1]}", ""]
    vl = verdict_lines(ctx)
    if vl:
        anchors = {"schema": "schema-conformance", "benchmarks": "benchmarks", "functional": "functional-conformance",
                   "fapi": "fapi-security"}
        lines += [(f"- ❌ **{x['label']}** · {x['text']}" if x["kind"] == "fail" else
                   f"- ➖ Not assessed · **{x['label']}**: {x['text']}")
                  + (f" ([{x['link'][0].rstrip(' ›')}](#{anchors[x['link'][1]]}))" if x["link"] else "")
                  for x in vl] + [""]
    if ctx.get("api_requests"):
        lines += [f"5xx rate: {ctx['pct5xx']:.2f}% (operational metric"
                  + ("; the OBL error rate benchmark is part of Performance)" if "performance" in ctx["suites"]
                     else ", separate from the verdict)"), ""]
    lines += [f"- {k}: {v}" for k, v in ctx["facts"]] + [""]
    if ctx.get("callout_text"):
        lines += [f"> {ctx['callout_text']}", ""]
    if ctx["suites"] != ["performance"]:
        lines += ["## Attestation summary", "", "| Test | Result | Summary |", "|---|---|---|"]
        lines += [f"| {t} | {'✅ ' if s == 'passed' else '❌ ' if s == 'failed' else '➖ '}{_status_word(s)} | {x} |"
                  for t, s, x in suite_rows(ctx)] + [""]
    if "schema" in ctx["suites"]:
        sc = ctx.get("schema") or {}
        lines += ["## Schema conformance", "", f"Responses validated: {sc.get('validated', 0):,}", ""]
        for x in sc.get("endpoints", []):
            lines += [f"- {'❌' if x['failed'] else '✅'} {x['method']} {x['path']}: {x['passed']:,}/{x['validated']:,} conforming"]
            lines += [f"  - {i['title']} at `{i['where'] or '-'}`: {i['message'].splitlines()[0]} ({i['count']:,}×)"
                      for i in x["issues"]]
        lines += [""]
    if "functional" in ctx["suites"]:
        lines += functional_md(ctx)
    if "fapi" in ctx["suites"]:
        lines += functional_md(ctx, "fapi")
    if "performance" not in ctx["suites"]:
        return "\n".join(lines) + "\n"
    lines += ["## Benchmarks", "", BENCH_NOTE, "", "| Requirement | Benchmark | This run | Result |", "|---|---|---|---|"]
    lines += [f"| {c['name']} | {c['target']} | {c['measured']} | "
              f"{'➖ ' + c.get('na', 'Not in scope') if c['ok'] is None else '✅ Met' if c['ok'] else '❌ Not met'} |"
              for c in ctx["checks"]]
    lines += [""]
    if ctx["notes"] and ctx["perf_verdict"][0] != "Passed":
        lines += ["## What we found", ""] + [f"- {n}" for n in ctx["notes"]] + [""]
    split = ctx.get("split") or {}
    if split:
        lines += ["## Where the time goes (average per request)", "",
                  "| Endpoint | Connection setup | Network | Server (est.) | Download | Total | New connections |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        lines += [f"| {k} | {fmt_ms_fine(v['setup'])} | {fmt_ms_fine(v['network'])} | {fmt_ms_fine(v['server'])} | "
                  f"{fmt_ms_fine(v['download'])} | {fmt_ms_fine(v['total'])} | {v['new_conns']:,} |"
                  for k, v in sorted(split.items(), key=lambda kv: -kv[1]["total"])]
        lines += [""]
    lines += ["## Errors by type", "", "| Type | Counts towards benchmark | Requests | Share | Where / when |",
              "|---|---|---:|---:|---|"]
    lines += [f"| {r['label']} | {'Yes' if r['counts'] else 'No'} | {r['count']:,} | {r['share']:.2f}% | "
              f"{r['where'] or '–'}{('; ' + r['when']) if r['when'] else ''} |" for r in ctx["error_types"]]
    lines += ["", f"## Endpoints summary (average ≤ {a.avg_ms:g} ms, 5xx ≤ {a.max_5xx_pct:g}%)", "",
              "| Endpoint | Requests | Average | p95 | 5xx | 4xx | Status |",
              "|---|---:|---:|---:|---:|---:|---|"]
    lines += [f"| {label(x)} | {x['count']:,} | {fmt_ms(x['avg'])} | {fmt_ms(x['p95'])} | {x.get('n5xx', 0):,} | "
              f"{x.get('n4xx', 0):,} | {('✅' if x['ok'] else '❌') if is_api(x) else '–'} |" for x in ctx["endpoints"]]
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------- main ----

def main():
    p = argparse.ArgumentParser(description="Generate a stress-test report from Locust CSV output.")
    p.add_argument("prefix", help="the value you passed to locust --csv, e.g. results/run1")
    p.add_argument("--title", default=None, help="report title (default: Ozone Attestation report, or the stress test "
                                                "title when only performance is included)")
    p.add_argument("--context", help="run details JSON (default: context.json next to the CSVs)")
    p.add_argument("--env", default=os.getenv("OB_ENV_NAME", ""), help="environment label, e.g. Sandbox")
    p.add_argument("--target", default=os.getenv("OB_BASE_URL", ""), help="API base URL tested")
    p.add_argument("--avg-ms", type=float, help="Maximum average response per endpoint in ms (default from the saved profile or 750 ms)")
    p.add_argument("--max-5xx-pct", type=float, help="Maximum 5xx rate (default from the saved profile or 0.5%%)")
    p.add_argument("--sustain", type=int, default=30,
                   help="seconds the target must be missed continuously to call a breaking point (default 30)")
    p.add_argument("--warmup", type=int, default=60,
                   help="seconds at the start to ignore for the breaking point (default 60)")
    p.add_argument("--out", help="output HTML path (default <prefix>_report.html)")
    args = p.parse_args()

    endpoints, total = load_stats(args.prefix)
    hist = load_history(args.prefix)
    failures = read_csv(f"{args.prefix}_failures.csv")
    exceptions = read_csv(f"{args.prefix}_exceptions.csv")

    ctx_path = args.context or os.path.join(os.path.dirname(os.path.abspath(args.prefix)), "context.json")
    run_ctx = {}
    if os.path.exists(ctx_path):
        try:
            import json
            with open(ctx_path) as fh:
                run_ctx = json.load(fh)
        except ValueError:
            run_ctx = {}
    limits = profile_benchmark_limits(run_ctx)
    if args.avg_ms is None:
        args.avg_ms = limits["benchmark_avg_ms"]
    if args.max_5xx_pct is None:
        args.max_5xx_pct = limits["benchmark_5xx_pct"]
    tl = load_timeline(args.prefix)
    assess = obl_assessment(endpoints, total, hist, failures, args, run_ctx, tl)
    endpoints.sort(key=lambda e: (not is_api(e), -(e["avg"] or 0)))
    failures.sort(key=lambda f: num(f.get("Occurrences")) or 0, reverse=True)
    # degradation point: same rules as the verdict (endpoint average over the benchmark, or 5xx over the configured limit)
    if tl and hist:
        bp = degradation_from_timeline(tl, hist, args)
    else:
        bp, _ = find_breaking_point(hist, args.avg_ms, args.max_5xx_pct, args.sustain, args.warmup, key="p50")
    target = assess["target"]

    facts = []
    if hist:
        facts += [("Started", fmt_time(hist[0]["ts"])),
                  ("Duration", fmt_duration(hist[-1]["ts"] - hist[0]["ts"])),
                  ("Peak users", f"{assess['peak_users']:,.0f}")]
        if assess["sustained"] is not None:
            facts.append(("Sustained throughput", f"{assess['sustained']:,.1f} req/s"))
    if target:
        facts.append(("Throughput target", f"{target['value']:g} req/s"))
    split = time_split(tl)
    rtt = median_rtt(tl)
    facts += [("Total requests", f"{total['count']:,}"),
              ("Average response", fmt_ms(total["avg"])),
              ] + ([("Network round trip (median)", fmt_ms_fine(rtt))] if rtt is not None else []) + [
              ("5xx error rate", f"{assess['pct5xx']:.2f}%")]
    if bp:
        facts.append(("Degradation point", f"{bp['users']:,.0f} users"))
    if exceptions:
        facts.append(("Script exceptions", f"{sum(int(num(x.get('Count')) or 0) for x in exceptions):,}"))

    error_types = errors_by_type(tl, failures, hist, assess["requests"])
    other = [r for r in error_types if not r["counts"] and r["count"]]
    other_share = sum(r["share"] for r in other)
    callout = callout_text = ""
    if other_share >= 1.0:
        top = max(other, key=lambda r: r["count"])
        callout_text = (f"Not counted towards the verdict: {other_share:.1f}% of requests got an error other than 5xx, "
                        f"mostly {top['label']}" + (f", {top['when']}" if top["when"] else "") + ". See Error rate.")
        callout = (f"<b>Not counted towards the verdict:</b> {other_share:.1f}% of requests got an error other than 5xx, "
                   f"mostly <b>{html.escape(top['label'])}</b>" + (f", {html.escape(top['when'])}" if top["when"] else "")
                   + ". See <a href=\"#errors\">Error rate</a>.")

    charts = {"endpoints": chart_endpoints([e for e in endpoints if is_api(e)], args.avg_ms)}
    if len(hist) > 1:
        charts.update(throughput=chart_throughput(hist, bp, target), latency=chart_latency(hist, bp))
        if tl:
            if split:
                charts["split"] = chart_time_split(split, args.avg_ms)
            if tl["rtt"]:
                charts["network"] = chart_network(tl)
            charts.update(avg_time=chart_avg_over_time(tl, args.avg_ms, bp["ts"] if bp else None),
                          e5xx=chart_5xx(tl, args.max_5xx_pct), eother=chart_other_errors(tl))
        else:
            charts.update(errors=chart_errors(hist, bp, args.max_5xx_pct))
    else:
        print("Note: no usable _stats_history.csv, so time-series charts are skipped.")

    suites = ["performance"]
    try:
        import json as _json
        with open(f"{args.prefix}_suites.json") as fh:
            suites = _json.load(fh).get("suites") or suites
    except (OSError, ValueError):
        pass
    schema = attest_schema.load_result(args.prefix)
    if schema and "schema" not in suites:
        suites.append("schema")
    schema_assess = attest_schema.assess(schema)
    functional = attest_functional.load_result(args.prefix)
    if functional and "functional" not in suites:
        suites.insert(0, "functional")
    if not functional and "functional" in suites:
        functional = {"results": []}
    fn_assess = attest_functional.assess(functional)
    fapi = attest_fapi.load_result(args.prefix)
    if fapi and "fapi" not in suites:
        suites.insert(1 if "functional" in suites else 0, "fapi")
    if not fapi and "fapi" in suites:
        fapi = {"results": []}
    fapi_assess = attest_functional.assess(fapi)
    perf_verdict = verdict_text(assess, total, hist, bp, args)
    if suites == ["performance"]:
        verdict = perf_verdict
        title = args.title or "Open Banking API Stress Test"
    else:
        statuses = [perf_verdict[0].lower() if s == "performance" else fn_assess["status"] if s == "functional"
                    else fapi_assess["status"] if s == "fapi" else schema_assess["status"] for s in suites]
        n_fail = sum(1 for s in statuses if s == "failed")
        names = [SUITE_TITLES[s] for s in suites]
        if n_fail:
            failed = [SUITE_TITLES[s] for s, st in zip(suites, statuses) if st == "failed"]
            verdict = ("Failed", f"{n_fail} of {len(suites)} tests failed: {', '.join(failed)}. See the attestation "
                                 "summary and the sections below.")
        elif all(s == "passed" for s in statuses):
            verdict = ("Passed", f"All {len(suites)} tests passed: {', '.join(names)}.")
        else:
            verdict = ("Failed", "Not every test could be assessed; see the attestation summary.")
        title = args.title or "Ozone Attestation report"

    conf = functional if functional and functional.get("results") else fapi   # conformance-only runs: their facts
    ctx = {
        "args": args, "prefix": args.prefix, "title": title,
        "suites": suites, "schema": schema, "schema_assess": schema_assess, "perf_verdict": perf_verdict,
        "functional": functional, "fn_assess": fn_assess, "fapi": fapi, "fapi_assess": fapi_assess,
        "subtitle": (" · ".join(x for x in (run_ctx.get("tenant"), run_ctx.get("profile")) if x) if run_ctx else
                     " – ".join(x for x in (args.env, args.target) if x) or "Locust run"),
        "run_ctx": run_ctx, "target": target, "bp": bp,
        "verdict": verdict, "checks": assess["checks"],
        "facts": facts if any(x in suites for x in ("performance", "schema")) or not conf or not conf.get("results")
                 else [("Started", fmt_time(conf.get("started") or 0)),
                       ("Duration", fmt_duration(((fapi or {}).get("ended") or conf.get("ended") or 0) - (conf.get("started") or 0))),
                       ("Test cases", f"{sum(len((r or {}).get('results') or []) for r in (functional, fapi)):,}"),
                       ("API calls" if conf.get("scope") == "E2E" else "Calls to Ozone Connect",
                        f"{sum((r or {}).get('calls', 0) for r in (functional, fapi)):,}"),
                       ("UK Open Banking version", f"v{conf.get('obie_version') or '3.1'}")], "notes": assess["findings"] + ([f"Performance started to degrade at about {bp['users']:,.0f} concurrent users."] if bp else []),
        "endpoints": endpoints, "failures": failures, "charts": charts, "error_types": error_types,
        "callout": callout, "callout_text": callout_text, "split": split,
        "run_notes": [m for _, m in ((tl or {}).get("notices") or [])],
        "pct5xx": assess["pct5xx"], "api_requests": sum(e["count"] for e in endpoints if is_api(e)),
    }
    out_html = args.out or f"{args.prefix}_report.html"
    out_md = os.path.splitext(out_html)[0].removesuffix("_report") + "_summary.md"
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(build_html(ctx))
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(build_md(ctx))
    print(f"{ctx['verdict'][0]}: {ctx['verdict'][1]}\nReport:  {out_html}\nSummary: {out_md}")
    sys.exit(0 if ctx["verdict"][0] == "Passed" else 1)


if __name__ == "__main__":
    main()
