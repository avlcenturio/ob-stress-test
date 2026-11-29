"""Schema conformance suite: checks API responses against the official UK Open Banking OpenAPI specifications.

The specifications are the ones published by Open Banking Limited (github.com/OpenBankingUK/read-write-api-specs),
vendored under specs/obie/<release>/. Validation itself is done by Schemathesis: status code documented, content type,
required headers and the JSON body against the response schema (types, formats, enumerations, required fields).

Used in two ways:
  - during a run, on the responses the test already receives (after each request's timer has stopped, so response
    times are not affected): every response at first, then a sample;
  - from the report, which reads the saved results (run_schema.json) and adds the Schema conformance section.
"""
import json
import os
import re
import threading
import time
from functools import lru_cache

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SPECS_DIR = os.path.join(HERE, "specs", "obie")

# UK Open Banking version in the tenant profile -> release of the specification used
SPEC_RELEASES = {"3.1": "3.1.11", "4.0": "4.0.1-Update-1"}
SPEC_FILES = {"AIS": "account-info-openapi.yaml", "PIS": "payment-initiation-openapi.yaml",
              "CoF": "confirmation-funds-openapi.yaml"}
SPEC_TITLES = {"AIS": "Account and Transaction API", "PIS": "Payment Initiation API",
               "CoF": "Confirmation of Funds API"}

# Sampling during a run: every response for the first FULL_PER_ENDPOINT of each endpoint, then one in EVERY_NTH.
FULL_PER_ENDPOINT = 25
EVERY_NTH = 20
MAX_EXAMPLES = 3          # examples kept per distinct issue

SEVERITY = {  # how an issue counts towards the verdict
    "Response violates schema": "fail",
    "Undocumented HTTP status code": "fail",
    "Undocumented Content-Type": "fail",
    "Missing Content-Type header": "fail",
    "Missing required header": "fail",
    "Response header does not conform to the schema": "warn",
    "JSON deserialization error": "fail",
}


def spec_release(version):
    return SPEC_RELEASES.get(str(version or "3.1"), SPEC_RELEASES["3.1"])


def spec_source(version, area):
    rel = spec_release(version)
    return {"release": rel, "file": f"specs/obie/{rel}/{SPEC_FILES[area]}", "title": SPEC_TITLES[area],
            "url": f"https://github.com/OpenBankingUK/read-write-api-specs/blob/v{rel}/dist/openapi/{SPEC_FILES[area]}"}


@lru_cache
def _consent_spec(version, area):
    with open(os.path.join(SPECS_DIR, spec_release(version), SPEC_FILES[area]), encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _request_schema(spec, path):
    return spec["paths"][path]["post"]["requestBody"]["content"]["application/json"]["schema"]


def ais_permissions(version):
    spec = _consent_spec(version, "AIS")
    schema = _request_schema(spec, "/account-access-consents")
    node = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return node["properties"]["Data"]["properties"]["Permissions"]["items"]["enum"]


def consent_json_example(version, area, path, defaults):
    """Expand the vendored request schema with optional leaf values left unset."""
    spec = _consent_spec(version, area)
    schemas = spec["components"]["schemas"]

    def expand(node, supplied=None, refs=()):
        ref = node.get("$ref")
        if ref:
            name = ref.rsplit("/", 1)[-1]
            return supplied if name in refs else expand(schemas[name], supplied, (*refs, name))
        parts = node.get("allOf", [])
        variants = node.get("oneOf") or node.get("anyOf") or []
        if variants:
            parts = [*parts, variants[0]]
        if parts:
            merged = {}
            for part in parts:
                value = expand(part, supplied, refs)
                if isinstance(value, dict):
                    merged.update(value)
            if merged:
                return merged
        properties = node.get("properties", {})
        if properties or isinstance(supplied, dict):
            values = supplied if isinstance(supplied, dict) else {}
            result = {key: expand(field, values.get(key), refs) for key, field in properties.items()
                      if not field.get("readOnly")}
            result.update({key: value for key, value in values.items() if key not in properties})
            return result if result or supplied is not None else None
        if node.get("type") == "array" and node.get("items"):
            if isinstance(supplied, list):
                return [expand(node["items"], value, refs) for value in supplied]
            item = expand(node["items"], refs=refs)
            return [item] if isinstance(item, dict) else None
        return supplied

    return expand(_request_schema(spec, path), defaults)


def _template_regex(template):
    """Path template -> regex. Accepts OpenAPI {param} and Express-style :param segments, and a trailing slash."""
    t = template.rstrip("/") or "/"
    rx = re.escape(t)
    rx = re.sub(r"\\\{[^}]+\\\}", r"[^/]+", rx)
    rx = re.sub(r":[A-Za-z_][A-Za-z0-9_]*", r"[^/]+", rx)
    return re.compile("^" + rx + "/?$")


class SchemaChecker:
    """Validates responses for one UK OB version. Specs are loaded on first use (a few seconds each)."""

    def __init__(self, version, api_paths):
        self.version = str(version or "3.1")
        self.api_paths = api_paths            # area -> "/open-banking/v3.1/aisp" etc.
        self._schemas, self._routes = {}, {}
        self._lock = threading.Lock()
        self.release = spec_release(self.version)
        self.standard = "UK Open Banking"
        self.sources = {a: spec_source(self.version, a) for a in api_paths}

    @classmethod
    def for_specs(cls, specs, api_paths, standard):
        """Any specifications: specs = {area: {"file", "release", "title", "url"}} (file relative to this folder)."""
        c = cls("3.1", api_paths)
        c.sources, c.standard = specs, standard
        c.release = " / ".join(dict.fromkeys(s["release"] for s in specs.values()))
        return c

    def title(self, area):
        return self.sources.get(area, {}).get("title") or SPEC_TITLES.get(area, area)

    def _load(self, area):
        with self._lock:
            if area in self._schemas:
                return
            import schemathesis
            path = os.path.join(HERE, self.sources[area]["file"])
            schema = schemathesis.openapi.from_path(path)
            routes = []
            for template, methods in (schema.raw_schema.get("paths") or {}).items():
                for method in methods:
                    if method.lower() in ("get", "post", "put", "patch", "delete"):
                        routes.append((method.upper(), _template_regex(template), template))
            # most specific first: literal paths before templated ones of the same length
            routes.sort(key=lambda r: (-r[2].count("/"), r[2].count("{")))
            self._schemas[area], self._routes[area] = schema, routes

    def areas_of(self, path):
        """Every area whose base path the request path is under (AIS and PIS may share one)."""
        out = []
        for area, prefix in sorted(self.api_paths.items(), key=lambda kv: -len(kv[1])):
            if path.startswith(prefix + "/") or path == prefix:
                out.append((area, path[len(prefix):] or "/"))
        return out

    def area_of(self, path):
        found = self.areas_of(path)
        return found[0] if found else (None, None)

    def operation(self, method, path):
        """(area, template) for a request path, or (area, None) when no spec defines it."""
        candidates = self.areas_of(path.split("?")[0])
        if not candidates:
            return None, None
        for area, rel in candidates:
            self._load(area)
            for m, rx, template in self._routes[area]:
                if m == method.upper() and rx.match(rel):
                    return area, template
        return candidates[0][0], None

    def check(self, method, path, response):
        """Validate one requests.Response. Returns (area, template, issues)."""
        area, template = self.operation(method, path)
        if not area:
            return None, None, []
        if template is None:
            return area, None, [{"title": "Endpoint not in the specification", "severity": "warn",
                                 "message": f"{method} {path.split('?')[0]} is not defined in the "
                                            f"{self.title(area)} specification.",
                                 "where": "", "spec": ""}]
        op = self._schemas[area][template][method.upper()]
        try:
            op.validate_response(_as_schemathesis(response))
            return area, template, []
        except BaseException as group:  # noqa: BLE001 - Schemathesis raises a FailureGroup (BaseExceptionGroup)
            failures = getattr(group, "exceptions", None)
            if failures is None:
                if isinstance(group, (KeyboardInterrupt, SystemExit)):
                    raise
                failures = [group]
            return area, template, [_describe(f) for f in failures]


def _as_schemathesis(r):
    """A Schemathesis Response from a requests.Response, using its ordinary headers (not the low-level raw ones)."""
    from schemathesis.core.transport import Response
    headers = {}
    for k, v in (getattr(r, "headers", None) or {}).items():
        headers.setdefault(k.lower(), []).append(v)
    elapsed = getattr(r, "elapsed", None)
    return Response(status_code=r.status_code, headers=headers, content=r.content, request=r.request,
                    elapsed=elapsed.total_seconds() if elapsed else 0.0, message=getattr(r, "reason", "") or "",
                    encoding=getattr(r, "encoding", None), http_version="1.1", verify=True)


def _describe(f):
    title = getattr(f, "title", None) or type(f).__name__
    message = getattr(f, "validation_message", None) or str(getattr(f, "message", "") or f).split("\n\n")[0]
    where = "/".join("*" if isinstance(p, int) else str(p) for p in (getattr(f, "instance_path", None) or []))
    spec = ""
    m = re.search(r"Schema at (/[^\s:]+)", str(getattr(f, "message", "") or ""))
    if m:
        spec = "#" + m.group(1)
    value = getattr(f, "instance", None)
    rule = getattr(f, "schema", None)
    if isinstance(rule, dict) and isinstance(rule.get("enum"), list) and len(rule["enum"]) <= 15:
        message = message.split(" is not one of ")[0] + " is not in the code list. Allowed: " + ", ".join(map(str, rule["enum"])) + "."
    return {"title": title, "severity": SEVERITY.get(title, "fail"), "message": message.strip(),
            "where": where, "spec": spec,
            "value": None if value is None or isinstance(value, (dict, list)) else str(value)[:120]}


def response_preview(response):
    """Show the JSON structure without storing customer data or arbitrary response text."""
    content = getattr(response, "content", b"")
    if not content:
        return None, "Empty response body"
    if len(content) > 128 * 1024:
        return None, "Body exceeds the preview size limit"
    try:
        body = response.json()
    except ValueError:
        return None, "Non-JSON body"
    except RecursionError:
        return None, "JSON body exceeds the preview depth limit"
    remaining = 60
    fields = {"status", "code", "errorcode", "paymentstatus", "consentstatus", "statusreasoncode"}

    def preview(value, field="", depth=0):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 7:
            return "…"
        if isinstance(value, dict):
            return {key: preview(item, key, depth + 1) for key, item in list(value.items())[:12]}
        if isinstance(value, list):
            return [preview(item, field, depth + 1) for item in value[:3]]
        if value is None:
            return None
        if field.lower() in fields and isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", value):
            return value
        return "[redacted]"

    preview_text = json.dumps(preview(body), ensure_ascii=False, indent=2)
    return preview_text[:4000] + ("…" if len(preview_text) > 4000 else ""), None


def response_sample(response, status, result, issues, elapsed_ms):
    headers = getattr(response, "headers", {}) or {}
    request_headers = getattr(getattr(response, "request", None), "headers", {}) or {}
    preview, body_note = response_preview(response)
    return {"status": status, "result": result, "recorded": time.time(), "elapsed_ms": elapsed_ms,
            "interaction_id": headers.get("x-fapi-interaction-id") or request_headers.get("x-fapi-interaction-id"),
            "headers": {key: headers[key] for key in ("Content-Type", "Content-Length", "Retry-After") if key in headers},
            "body_preview": preview, "body_note": body_note,
            "findings": list(dict.fromkeys(i["title"] for i in issues))[:6]}


class SchemaRecorder:
    """Collects results per endpoint during a run and writes run_schema.json."""

    def __init__(self, checker, mode="sampled", areas=(), exclude=()):
        self.checker, self.mode, self.areas = checker, mode, list(areas)
        ex = set(exclude or ())   # from the test profile: "schema-check:<title>" and "schema-ep:<METHOD> <path>"
        self.skip_checks = {k[len("schema-check:"):] for k in ex if k.startswith("schema-check:")}
        self.skip_endpoints = {k[len("schema-ep:"):] for k in ex if k.startswith("schema-ep:")}
        self.seen, self.endpoints = {}, {}
        self.started, self.errors = time.time(), []

    def wanted(self, name):
        n = self.seen.get(name, 0) + 1
        self.seen[name] = n
        return self.mode == "every" or n <= FULL_PER_ENDPOINT or n % EVERY_NTH == 0

    def record(self, method, path, response, name=None, elapsed_ms=None):
        key = name or f"{method} {path.split('?')[0]}"
        if not self.wanted(key):
            return
        try:
            area, template, issues = self.checker.check(method, path, response)
        except Exception as e:  # noqa: BLE001 - never let validation break the run
            if len(self.errors) < 20:
                self.errors.append(f"{method} {path}: {e}")
            return
        if not area:
            return
        ep_key = f"{method.upper()} {template or path.split('?')[0]}"
        if ep_key in self.skip_endpoints:
            return
        issues = [i for i in issues if i["title"] not in self.skip_checks]
        ep = self.endpoints.setdefault(ep_key, {"area": area, "method": method.upper(),
                                                "path": template or path.split("?")[0], "in_spec": template is not None,
                                                "validated": 0, "passed": 0, "statuses": {}, "issues": {}, "samples": []})
        ep["validated"] += 1
        status = str(getattr(response, "status_code", ""))
        ep["statuses"][status] = ep["statuses"].get(status, 0) + 1
        failed = any(i["severity"] == "fail" for i in issues)
        if not failed:
            ep["passed"] += 1
        result = "Failed" if failed else "Passed"
        retained = [sample for sample in ep["samples"] if sample["result"] == result]
        if len(retained) < MAX_EXAMPLES and (failed or not any(sample["status"] == status for sample in retained)):
            ep["samples"].append(response_sample(response, status, result, issues, elapsed_ms))
        for i in issues:
            k = "|".join([i["title"], i["where"], i["spec"], re.sub(r'"[^"]*"', '"…"', i["message"])[:200]])
            rec = ep["issues"].setdefault(k, {**{x: i[x] for x in ("title", "severity", "message", "where", "spec")},
                                              "count": 0, "examples": []})
            rec["count"] += 1
            if len(rec["examples"]) < MAX_EXAMPLES:
                h = getattr(response, "headers", {}) or {}
                req_h = getattr(getattr(response, "request", None), "headers", {}) or {}
                rec["examples"].append({"status": status, "path": path.split("?")[0], "value": i.get("value"),
                                        "interaction_id": h.get("x-fapi-interaction-id") or req_h.get("x-fapi-interaction-id")})

    def result(self):
        eps = []
        for k, ep in sorted(self.endpoints.items(), key=lambda kv: (kv[1]["area"], kv[1]["path"], kv[1]["method"])):
            issues = sorted(ep["issues"].values(), key=lambda i: (i["severity"] != "fail", -i["count"]))
            eps.append({**ep, "issues": issues, "failed": ep["validated"] - ep["passed"]})
        validated = sum(e["validated"] for e in eps)
        failed = sum(e["failed"] for e in eps)
        sources = {a: self.checker.sources[a] for a in self.areas if a in self.checker.sources}
        return {"suite": "schema", "version": self.checker.version, "release": self.checker.release,
                "standard": self.checker.standard,
                "mode": self.mode, "sampling": {"full_per_endpoint": FULL_PER_ENDPOINT, "every_nth": EVERY_NTH},
                "specs": sources, "validated": validated, "failed": failed,
                "endpoints": eps, "errors": self.errors, "started": self.started, "ended": time.time()}

    def save(self, prefix):
        with open(f"{prefix}_schema.json", "w") as fh:
            json.dump(self.result(), fh, indent=2, default=str)


def load_result(prefix):
    try:
        with open(f"{prefix}_schema.json") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _std(result):
    return f"{result.get('standard') or 'UK Open Banking'} v{result['release']}"


def assess(result):
    """Verdict for the Schema conformance suite."""
    if not result or not result.get("validated"):
        return {"status": "not-assessed", "text": "No responses were validated."}
    failing = [e for e in result["endpoints"] if e["failed"]]
    warn = [e for e in result["endpoints"] if not e["failed"] and e["issues"]]
    if failing:
        n = sum(e["failed"] for e in failing)
        return {"status": "failed",
                "text": f"{n} of {result['validated']} validated responses don't conform to the "
                        f"{_std(result)} specification, on {len(failing)} of {len(result['endpoints'])} endpoints."}
    text = (f"All {result['validated']} validated responses conform to the {_std(result)} "
            f"specification, across {len(result['endpoints'])} endpoints.")
    if warn:
        text += f" {len(warn)} endpoint{'s' if len(warn) != 1 else ''} with warnings."
    return {"status": "passed", "text": text}
