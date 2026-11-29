"""The detailed list of what a test profile's conformance suites check, and which items are excluded from scope.

Exclusions are stored on the test profile (field test_exclusions, a JSON list) as keys:
  functional:<case id>         a functional conformance case
  fapi:<case id>               a FAPI security check
  schema-check:<issue title>   a kind of schema finding (e.g. "Response header does not conform to the schema")
  schema-ep:<METHOD> <path>    an endpoint whose responses are not schema-validated
Excluded functional and FAPI cases don't run; they're listed in the results as skipped, "excluded from scope".
Excluded schema items don't count towards the verdict.
"""
import json
import os

import yaml

import attest_schema

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_CHECKS = [
    ("Response violates schema", "The JSON body matches the response schema: required fields, types, formats, code lists."),
    ("Undocumented HTTP status code", "The status code is one the specification documents for the endpoint."),
    ("Undocumented Content-Type", "The content type is one the specification allows."),
    ("Missing Content-Type header", "The response has a Content-Type header."),
    ("Missing required header", "Headers the specification marks as required are present."),
    ("Response header does not conform to the schema", "Response headers match their schema (warning only)."),
    ("JSON deserialization error", "The body is valid JSON."),
    ("Endpoint not in the specification", "The endpoint called is in the specification (warning only)."),
]
LEVEL_ORDER = {"must": 0, "should": 1, "may": 2}


def exclusions(run):
    raw = (run or {}).get("test_exclusions") or "[]"
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return set()
    return {str(x) for x in v} if isinstance(v, list) else set()


def suite_exclusions(run, suite):
    prefix = suite + ":"
    return {k[len(prefix):] for k in exclusions(run) if k.startswith(prefix)}


def _cases(head):
    return [{**c.head(), "id": c.id} for c in head]


def functional_cases(run, pid):
    options = {"negative": True, "business": True, "optional": True}   # list everything; the switches are shown too
    areas = [a for a in ("AIS", "PIS", "CoF") if run.get("test_" + a.lower()) == "Yes"]
    if run.get("mode") == "Integration":
        import attest_functional as af
        import ob_core as core
        areas = [a for a in core.INTEGRATION_AREAS if a in areas]
        eps = [k for a in areas for k in (run.get(a.lower() + "_endpoints") or "").split(",") if k.startswith("oc-")]
        ctx = af.Ctx(run, areas, eps, options)
        return _cases(af.catalogue(ctx))
    import attest_e2e
    ctx = attest_e2e.Ctx(run, pid, areas, options)
    return _cases(attest_e2e.catalogue(ctx))


def fapi_cases(run, pid):
    if run.get("mode") == "Integration":
        return []
    import attest_fapi
    areas = [a for a in ("AIS", "PIS", "CoF") if run.get("test_" + a.lower()) == "Yes"] or ["AIS"]
    ctx = attest_fapi.Ctx(run, pid, areas, {"negative": True})
    return _cases(attest_fapi.catalogue(ctx))


_SPEC_CACHE = {}   # file -> (mtime, endpoints): the specifications are large (≈0.5 MB of YAML each)


def _spec_endpoints(path):
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    hit = _SPEC_CACHE.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as fh:
            spec = yaml.load(fh, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    except (OSError, yaml.YAMLError):
        return []
    out = []
    for p, ops in ((spec or {}).get("paths") or {}).items():
        for method, op in (ops or {}).items():
            if method.lower() in ("get", "post", "put", "patch", "delete"):
                out.append({"key": f"{method.upper()} {p}", "method": method.upper(), "path": p,
                            "title": (op or {}).get("summary") or (op or {}).get("operationId") or ""})
    _SPEC_CACHE[path] = (mtime, out)
    return out


def schema_items(run):
    """Kinds of finding, and the specification's endpoints for the profile's areas."""
    areas = [a for a in ("AIS", "PIS", "CoF") if run.get("test_" + a.lower()) == "Yes"]
    if run.get("mode") == "Integration":
        import attest_integration as ai
        import ob_core as core
        areas = [a for a in core.INTEGRATION_AREAS if a in areas]
        sources = ai.schema_checker(run, areas).sources
    else:
        sources = {a: attest_schema.spec_source(run.get("version"), a) for a in areas}
    endpoints = []
    for area, src in sources.items():
        endpoints += [{**e, "area": area} for e in _spec_endpoints(os.path.join(HERE, src["file"]))]
    return {"checks": [{"key": t, "title": t, "description": d} for t, d in SCHEMA_CHECKS],
            "endpoints": endpoints, "specs": {a: s.get("title", a) + " " + s.get("release", "") for a, s in sources.items()}}


def catalogue(run, pid):
    out = {"exclusions": sorted(exclusions(run)), "mode": run.get("mode") or "E2E"}
    for key, fn in (("functional", lambda: functional_cases(run, pid)), ("fapi", lambda: fapi_cases(run, pid)),
                    ("schema", lambda: schema_items(run))):
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001 - one suite's list failing mustn't hide the others
            out[key] = {"error": f"{type(e).__name__}: {e}"}
    return out
