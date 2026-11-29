"""Functional conformance (Integration scope): positive, negative and business-logic test cases against the bank's
Ozone Connect implementation, called directly the way the Ozone platform calls it.

Every case is tied to what it checks:
  - a numbered requirement of the Ozone Connect specification (e.g. ACC-010-020), read from the vendored
    specification together with its level (must / should / may);
  - the specification's response schemas (positive cases are also schema-validated);
  - for UK Open Banking v4.0, the v4.0 code lists the specification names for each field.

Levels decide what a result means: a failed "must" fails the test, a failed "should" is a warning, and "may"
requirements are only reported (informational). Cases run one at a time, before any load, with their own HTTP
session, so they never mix with the performance figures.
"""
import base64
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests
import yaml

import attest_integration as ai
import ob_core as core

HERE = os.path.dirname(os.path.abspath(__file__))
KINDS = {"positive": "Positive", "negative": "Negative", "business": "Business logic", "version": "OBIE version"}
STATUS_ORDER = ["failed", "warning", "error", "passed", "info", "skipped"]

# UK Open Banking v4.0 payment status codes (ISO 20022, ExternalPaymentTransactionStatus1Code in the v4.0.1 spec)
PAYMENT_STATUS_V4 = {"CANC", "RCVD", "ACTC", "PATC", "PDNG", "RJCT", "INFA", "INCO", "ACCP", "ACFC", "ACSP", "ACWC",
                     "ACSC", "ACWP", "ACCC", "BLCK"}


# ----------------------------------------------------------------- the spec ----
_SPEC_CACHE = {}


def _spec(area):
    if area not in _SPEC_CACHE:
        with open(os.path.join(HERE, ai.OC_SPECS[area]["file"]), encoding="utf-8") as fh:
            _SPEC_CACHE[area] = yaml.safe_load(fh)
    return _SPEC_CACHE[area]


def requirements(area="AIS"):
    """{path: [{"id", "level", "where" ("desc" or a status code), "text"}]} from the numbered requirements."""
    key = ("reqs", area)
    if key in _SPEC_CACHE:
        return _SPEC_CACHE[key]
    out = {}
    for path, ops in (_spec(area).get("paths") or {}).items():
        op = ops.get("get") or ops.get("post")
        if not isinstance(op, dict):
            continue
        blocks = [("desc", op.get("description") or "")] + [
            (str(code), r.get("description") or "") for code, r in (op.get("responses") or {}).items() if isinstance(r, dict)]
        found = []
        for where, text in blocks:
            level, cur = "must", None
            for line in text.splitlines():
                if "__may__" in line:
                    level = "may"
                elif "__should__" in line:
                    level = "should"
                elif "__must__" in line:
                    level = "must"
                ids = re.findall(r"[A-Z]{2,5}-\d{3}-\d{3}", line)
                if ids:
                    body = re.sub(r"^[#\s\-]*[A-Z]{2,5}-\d{3}-\d{3}(,\s*[A-Z]{2,5}-\d{3}-\d{3})*:?", "", line.strip()).strip()
                    cur = {"ids": ids, "level": level, "where": where, "text": body}
                    found.append(cur)
                elif cur is not None and line.strip() and not line.strip().startswith("#"):
                    if len(cur["text"]) < 400:
                        cur["text"] = (cur["text"] + " " + line.strip()).strip()
        # the same id described both as behaviour and as a 400 condition is ambiguous in the spec
        seen = {}
        for r in found:
            for i in r["ids"]:
                seen.setdefault(i, set()).add("desc" if r["where"] == "desc" else "error")
        for r in found:
            r["ambiguous"] = any(len(seen[i]) > 1 for i in r["ids"])
            r["text"] = r["text"].replace("``", "`")
        out[path] = found
    _SPEC_CACHE[key] = out
    return out


def find_req(path, pattern, where=None, area="AIS", exclude=None):
    """The first requirement on `path` whose text matches `pattern` (regex), optionally in a given response."""
    for r in requirements(area).get(path, []):
        if where and r["where"] != where:
            continue
        if exclude and re.search(exclude, r["text"], re.I):
            continue
        if re.search(pattern, r["text"], re.I):
            return r
    return None


def version_codes(area="AIS"):
    """{(schema, field): {"4.0": set, "3.1": set}} from the field descriptions that split code lists by version."""
    key = ("codes", area)
    if key in _SPEC_CACHE:
        return _SPEC_CACHE[key]
    schemas = (_spec(area).get("components") or {}).get("schemas") or {}
    out = {}

    def walk(s, owner, field):
        if not isinstance(s, dict):
            return
        desc = s.get("description") or ""
        if s.get("enum") and "version 4.0" in desc:
            sets = {}
            for line in desc.splitlines():
                m = re.search(r"(?:applicable for|for) version (4\.0|3\.1(?:\.\d+)?)", line)
                if m:
                    head = re.split(r"\b(?:are|is) applicable|\benums? (?:are|is)|applicable for", line)[0]
                    codes = {c for c in re.findall(r"\b[A-Za-z][A-Za-z0-9]{1,}\b", head) if c in s["enum"]}
                    if codes:
                        sets["4.0" if m.group(1) == "4.0" else "3.1"] = codes
            if "4.0" in sets:
                out[(owner, field)] = sets
        for k, v in (s.get("properties") or {}).items():
            walk(v, owner, k)
        if "items" in s:
            walk(s["items"], owner, field)
        for k in ("allOf", "oneOf", "anyOf"):
            for x in s.get(k) or []:
                walk(x, owner, field)

    for name, s in schemas.items():
        walk(s, name, name)
    _SPEC_CACHE[key] = out
    return out


# Which coded fields each endpoint returns (schema the code list comes from, field name in the response)
_CODED = {"accounts": [("ObieAccount", "accountSubType")], "balances": [("ObieBalance", "balanceType")],
          "transactions": [("ObieTransaction", "status")], "direct-debits": [("ObieDirectDebitStatusEnum", "directDebitStatusCode")],
          "standing-orders": [("ObieStandingOrder", "standingOrderStatusCode")]}


def field_codes_v4(path):
    """{field: (v4.0 codes, v3.1 codes)} for the coded fields of the records `path` returns."""
    p = path.rstrip("/")
    kind = ("transactions" if "/transactions" in p else "balances" if p.endswith("balances") else
            "direct-debits" if p.endswith("direct-debits") else "standing-orders" if p.endswith("standing-orders") else
            "accounts" if p in ("/accounts", "/accounts/{accountId}") else None)
    codes, out = version_codes("AIS"), {}
    for owner, field in _CODED.get(kind, []):
        sets = next((v for (o, f), v in codes.items() if o == owner and (f == field or f == owner)), None)
        if sets:
            v4 = set(sets["4.0"]) | ({"PDNG", "PNDG"} if field == "status" and owner == "ObieTransaction" else set())
            out[field] = (v4, sets.get("3.1", set()))
    return out


# --------------------------------------------------------------- the client ----
def _redact(h):
    out = {}
    for k, v in h.items():
        if k.lower() == "authorization":
            out[k] = (v.split(" ")[0] + " …redacted") if v else v
        elif k.lower() in ("x-api-key", "apikey", "api-key"):
            out[k] = "…redacted"
        else:
            out[k] = v
    return out


def _cut(text, n=2500):
    text = text or ""
    return text if len(text) <= n else text[:n] + f"… ({len(text) - n} more characters)"


class Call:
    def __init__(self, method, url, params, headers, body, resp=None, error=None, ms=None):
        self.method, self.url, self.params, self.headers, self.body = method, url, params, headers, body
        self.resp, self.error, self.ms = resp, error, ms
        self._json = None

    @property
    def status(self):
        return self.resp.status_code if self.resp is not None else None

    def json(self):
        if self._json is None and self.resp is not None:
            try:
                self._json = self.resp.json()
            except ValueError:
                self._json = False
        return self._json if self._json is not False else None

    def data(self):
        j = self.json()
        return j.get("data") if isinstance(j, dict) else None

    def items(self):
        d = self.data()
        return d if isinstance(d, list) else ([d] if isinstance(d, dict) and d else [])

    def evidence(self):
        q = ("?" + "&".join(f"{k}={v}" for k, v in (self.params or {}).items())) if self.params else ""
        ev = {"request": {"method": self.method, "url": self.url + q, "headers": _redact(self.headers),
                          "body": _cut(json.dumps(self.body, indent=1)) if self.body is not None else None}}
        if self.resp is not None:
            ev["response"] = {"status": self.resp.status_code, "ms": self.ms,
                              "content_type": self.resp.headers.get("content-type", ""), "body": _cut(self.resp.text)}
        else:
            ev["response"] = {"error": str(self.error)[:500]}
        return ev


class Ctx:
    """What the cases share: the bank's Ozone Connect, the test data and what earlier cases discovered."""

    def __init__(self, run, areas, endpoints, options):
        self.t = run
        self.rt = ai.Runtime(run)
        self.version = self.rt.version
        self.areas = areas
        self.endpoints = set(endpoints)
        self.options = options
        self.session = requests.Session()
        self.session.cert, self.session.verify = self.rt.auth.cert, self.rt.auth.verify
        self.accounts = list(self.rt.accounts)
        self.unknown = f"attest-unknown-{uuid.uuid4().hex[:8]}"
        self.cache = {}
        self._checker = None
        self.calls = 0

    def checker(self):
        if self._checker is None:
            self._checker = ai.schema_checker(self.t, self.areas)
        return self._checker

    def call(self, method, area, rel, params=None, body=None, drop=(), headers=None, auth=True, obie_path=None,
             psu=None, timeout=30):
        h = self.rt.o3_headers(method, area, obie_path or rel)
        if not auth:
            h.pop("Authorization", None)
            h.pop("x-cert-dn", None)
        for k in drop:
            h.pop(k, None)
        if psu is not None:
            h["o3-psu-identifier"] = base64.b64encode(json.dumps(psu, separators=(",", ":")).encode()).decode()
        h.update(headers or {})
        data = None
        if body is not None:
            data = core.body_bytes(body)
            h["Content-Type"] = "application/json"
        url = self.rt.host + self.rt.paths[area] + rel
        t0 = time.time()
        self.calls += 1
        try:
            r = self.session.request(method, url, params=params, data=data, headers=h, timeout=timeout)
            return Call(method, url, params, h, body, resp=r, ms=round((time.time() - t0) * 1000))
        except requests.RequestException as e:
            return Call(method, url, params, h, body, error=e)

    def schema_issues(self, call):
        if call.resp is None:
            return []
        path = call.url[len(self.rt.host):]
        try:
            _, _, issues = self.checker().check(call.method, path, call.resp)
        except Exception as e:  # noqa: BLE001
            return [f"schema validation could not run: {e}"]
        return [f"{i['title']}: {i['message']}" + (f" (at {i['where']})" if i.get("where") else "")
                for i in issues if i.get("severity") == "fail"]


# ------------------------------------------------------------------ results ----
class Outcome(Exception):
    """Raised (or returned) by a case: status, expected, actual."""

    def __init__(self, status, expected="", actual="", calls=()):
        super().__init__(actual)
        self.status, self.expected, self.actual, self.calls = status, expected, actual, list(calls)


def judge(ok, level, expected, actual, calls=()):
    """passed, or failed / warning / info depending on the requirement's level."""
    if ok:
        return Outcome("passed", expected, actual, calls)
    return Outcome({"must": "failed", "should": "warning", "may": "info"}.get(level, "failed"), expected, actual, calls)


def skip(reason, calls=()):
    return Outcome("skipped", "", reason, calls)


def got(c):
    if c.resp is None:
        return f"no response ({str(c.error)[:160]})"
    j = c.json()
    detail = ""
    if isinstance(j, dict) and (j.get("errorCode") or j.get("errorMessage")):
        detail = f" · errorCode {j.get('errorCode') or '–'}: {str(j.get('errorMessage') or '')[:140]}"
    return f"HTTP {c.status}{detail}"


def error_body_problem(c):
    """The spec's Error object for 4xx: JSON with errorCode / errorMessage strings."""
    j = c.json()
    if not isinstance(j, dict):
        return "the error response isn't a JSON object"
    for k in ("errorCode", "errorMessage"):
        if k in j and not isinstance(j[k], str):
            return f"{k} isn't a string"
    if not (j.get("errorCode") or j.get("errorMessage")):
        return "the error response has neither errorCode nor errorMessage"
    return None


class Case:
    def __init__(self, cid, title, kind, area, endpoint, key, reqs, level, fn, why=""):
        self.id, self.title, self.kind, self.area, self.endpoint, self.key = cid, title, kind, area, endpoint, key
        self.reqs, self.level, self.fn, self.why = reqs, level, fn, why

    def head(self):
        return {"id": self.id, "title": self.title, "kind": self.kind, "area": self.area, "endpoint": self.endpoint,
                "requirements": self.reqs, "level": self.level, "why": self.why}


# ------------------------------------------------------- endpoint descriptors ----
AIS_OPS = [
    # key, spec path, shape: bulk (accountIds) | single (one account) | item (needs an id) | psu | global
    ("oc-accounts", "/accounts", "bulk"),
    ("oc-account", "/accounts/{accountId}", "single"),
    ("oc-bulk-balances", "/balances", "bulk"),
    ("oc-balances", "/accounts/{accountId}/balances", "single"),
    ("oc-bulk-transactions", "/transactions", "bulk"),
    ("oc-transactions", "/accounts/{accountId}/transactions", "single"),
    ("oc-transaction", "/accounts/{accountId}/transactions/{transactionId}", "item"),
    ("oc-bulk-beneficiaries", "/beneficiaries", "bulk"),
    ("oc-beneficiaries", "/accounts/{accountId}/beneficiaries", "single"),
    ("oc-bulk-direct-debits", "/direct-debits", "bulk"),
    ("oc-direct-debits", "/accounts/{accountId}/direct-debits", "single"),
    ("oc-bulk-standing-orders", "/standing-orders", "bulk"),
    ("oc-standing-orders", "/accounts/{accountId}/standing-orders", "single"),
    ("oc-bulk-scheduled-payments", "/scheduled-payments", "bulk"),
    ("oc-scheduled-payments", "/accounts/{accountId}/scheduled-payments", "single"),
    ("oc-bulk-offers", "/offers", "bulk"),
    ("oc-offers", "/accounts/{accountId}/offers", "single"),
    ("oc-customer", "/accounts/{accountId}/customer", "single"),
    ("oc-customer-all", "/customer", "psu"),
    ("oc-products", "/products", "global"),
    ("oc-statements", "/accounts/{accountId}/statements", "single"),
    ("oc-statement", "/accounts/{accountId}/statements/{statementId}", "item"),
    ("oc-statement-transactions", "/accounts/{accountId}/statements/{statementId}/transactions", "item"),
]
TXN_PATHS = {"/transactions", "/accounts/{accountId}/transactions"}


def _window(days):
    now = datetime.now(timezone.utc)
    return {"fromBookingDateTime": (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "toBookingDateTime": now.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _parse_dt(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def ais_request(ctx, path, shape, acc=None, ids=None):
    """(rel, params, obie_path) for a valid request to `path`, or None when an id isn't available."""
    acc = acc or (ctx.accounts[0] if ctx.accounts else None)
    days = int(float(ctx.t.get("oc_tx_days") or 90))
    params = {}
    if shape == "bulk":
        params["accountIds"] = ",".join(ids if ids is not None else ctx.accounts)
    if path in TXN_PATHS or path.endswith("/transactions") and "statements" not in path:
        params.update(_window(days))
    rel = path.replace("{accountId}", acc or "")
    if "{transactionId}" in rel:
        tid = first_id(ctx, "transaction", acc)
        if not tid:
            return None
        rel = rel.replace("{transactionId}", tid)
    if "{statementId}" in rel:
        sid = first_id(ctx, "statement", acc)
        if not sid:
            return None
        rel = rel.replace("{statementId}", sid)
    return rel, params or None, rel


def first_id(ctx, what, acc):
    key = (what, acc)
    if key not in ctx.cache:
        if what == "transaction":
            c = ctx.call("GET", "AIS", f"/accounts/{acc}/transactions", params=_window(int(float(ctx.t.get("oc_tx_days") or 90))))
            ctx.cache[key] = next((x.get("transactionId") for x in c.items() if x.get("transactionId")), None)
            ctx.cache[("txlist", acc)] = c.items()
        else:
            c = ctx.call("GET", "AIS", f"/accounts/{acc}/statements")
            ctx.cache[key] = next((x.get("statementId") for x in c.items() if x.get("statementId")), None)
            ctx.cache[("stlist", acc)] = c.items()
    return ctx.cache[key]


# ------------------------------------------------------------ the catalogue ----
def catalogue(ctx):
    """Every case that applies to this test profile, in run order."""
    cases = []
    on = lambda key: key in ctx.endpoints
    neg, biz, opt = ctx.options.get("negative", True), ctx.options.get("business", True), ctx.options.get("optional", True)
    v4 = ctx.version == "4.0"
    auth_kind = ctx.rt.auth.kind

    def add(*a, **k):
        cases.append(Case(*a, **k))

    # ---------------------------------------------------------------- AIS ----
    for key, path, shape in AIS_OPS:
        if "AIS" not in ctx.areas or not on(key):
            continue
        ep = f"GET {path}"
        r_ok = find_req(path, r"must return|Retrieves|return all|return the", where="desc")
        add(f"{key}:ok", f"{ep} returns 200 with a response that matches the specification", "positive", "AIS", ep, key,
            r_ok["ids"] if r_ok else [], "must", _positive(path, shape))
        if v4 and field_codes_v4(path):
            add(f"{key}:v4", f"{ep} uses the UK Open Banking v4.0 code lists", "version", "AIS", ep, key, [], "must",
                _v4_codes(path, shape), why="o3-api-uri says /open-banking/v4.0: fields with version-specific code lists "
                                            "must use the v4.0 values (e.g. ITBD, not InterimBooked).")
        if neg:
            r = find_req(path, r"o3-aspsp-id")
            if r:
                add(f"{key}:no-aspsp", f"{ep} without o3-aspsp-id is refused with 400", "negative", "AIS", ep, key,
                    r["ids"], r["level"], _neg(path, shape, drop=["o3-aspsp-id"], expect=(400,)))
                add(f"{key}:bad-aspsp", f"{ep} with an unknown o3-aspsp-id is refused with 400", "negative", "AIS", ep, key,
                    r["ids"], r["level"], _neg(path, shape, headers={"o3-aspsp-id": "attest-unknown-aspsp"}, expect=(400,)))
            r = find_req(path, r"psu-identifier", exclude=r"\bboth\b")
            if r and shape != "global":
                add(f"{key}:no-psu", f"{ep} without o3-psu-identifier is refused with 400", "negative", "AIS", ep, key,
                    r["ids"], r["level"], _neg(path, shape, drop=["o3-psu-identifier"], expect=(400,)))
            if shape == "bulk":
                r = find_req(path, r"accounts?Ids.*(not supplied|not specified)", where="400", exclude=r"\bboth\b")
                if r:
                    add(f"{key}:no-ids", f"{ep} without the accountIds query parameter is refused with 400", "negative",
                        "AIS", ep, key, r["ids"], "may" if r["ambiguous"] else r["level"],
                        _neg(path, shape, no_ids=True, expect=(400,)),
                        why="The specification also says the API may return everything for the PSU in this case, "
                            "so this is informational." if r["ambiguous"] else "")
                r = find_req(path, r"\bboth\b")
                if r:
                    add(f"{key}:no-ids-no-psu", f"{ep} without accountIds and without o3-psu-identifier is refused with 400",
                        "negative", "AIS", ep, key, r["ids"], r["level"],
                        _neg(path, shape, no_ids=True, drop=["o3-psu-identifier"], expect=(400,)))
            if shape in ("single", "item"):
                r = find_req(path, r"does not exist|under a bar")
                add(f"{key}:unknown-account", f"{ep} for an account that doesn't exist is refused with 400", "negative",
                    "AIS", ep, key, r["ids"] if r else [], r["level"] if r else "should",
                    _neg(path, shape, account=ctx.unknown, expect=(400, 404) if not r else (400,)))
            if path in TXN_PATHS:
                for fld, pat in (("fromBookingDateTime", r"fromBookingDateTime.*ISO"), ("toBookingDateTime", r"toBookingDateTime.*ISO")):
                    r = find_req(path, pat, where="400")
                    if r:
                        add(f"{key}:bad-{fld}", f"{ep} with an invalid {fld} is refused with 400", "negative", "AIS", ep,
                            key, r["ids"], r["level"], _neg(path, shape, params={fld: "not-a-date"}, expect=(400,)))
            if "balances" in path:
                r = find_req(path, r"balanceType.*unexpected value", where="400")
                if r:
                    add(f"{key}:bad-balanceType", f"{ep} with an unknown balanceType is refused with 400", "negative",
                        "AIS", ep, key, r["ids"], r["level"], _neg(path, shape, params={"balanceType": "XXXX"}, expect=(400,)))
            r = find_req(path, r"not authorised", where="401")
            if r and auth_kind != "None":
                add(f"{key}:no-auth", f"{ep} without authentication is refused with 401", "negative", "AIS", ep, key,
                    r["ids"], r["level"], _neg(path, shape, auth=False, expect=(401,)))
            if opt:
                r = find_req(path, r"o3-api-uri|mandatory header", where="400")
                if r:
                    add(f"{key}:optional-headers", f"{ep} without o3-api-uri, o3-api-operation or o3-ozone-interaction-id",
                        "negative", "AIS", ep, key, r["ids"], "may", _optional_headers(path, shape),
                        why="The specification lets the bank refuse these with 400 or accept them; the result shows what it does.")
        if biz:
            cases.extend(_ais_business(ctx, key, path, shape))

    # auth checks that need a JWT, once
    if neg and "AIS" in ctx.areas and auth_kind == "JWT auth" and on("oc-accounts"):
        r = find_req("/accounts", r"not authorised", where="401")
        ids = r["ids"] if r else []
        add("auth:jwt-bad-signature", "A JWT signed with a different key is refused with 401", "negative", "AIS",
            "GET /accounts", "oc-accounts", ids, "must", _bad_jwt("signature"))
        add("auth:jwt-expired", "An expired JWT is refused with 401", "negative", "AIS", "GET /accounts", "oc-accounts",
            ids, "must", _bad_jwt("expired"))
        add("auth:jwt-wrong-audience", "A JWT for another audience is refused with 401", "negative", "AIS",
            "GET /accounts", "oc-accounts", ids, "should", _bad_jwt("audience"))

    # ---------------------------------------------------------------- PIS ----
    if "PIS" in ctx.areas:
        cases.extend(_pis_cases(ctx, neg, biz, v4, auth_kind))
    return cases


# --------------------------------------------------------- case builders: AIS ----
def _call_op(ctx, path, shape, acc=None, ids=None, params=None, no_ids=False, remove=(), **kw):
    req = ais_request(ctx, path, shape, acc=acc, ids=ids)
    if req is None:
        raise skip("No id to test with: the list endpoint returned nothing for the test data's first account.")
    rel, base_params, obie = req
    p = dict(base_params or {})
    if no_ids:
        p.pop("accountIds", None)
    for k in remove:
        p.pop(k, None)
    p.update(params or {})
    return ctx.call("GET", "AIS", rel, params=p or None, obie_path=obie, **kw)


def _positive(path, shape):
    def run(ctx):
        if shape in ("bulk", "single", "item") and not ctx.accounts:
            return skip("No account IDs in the test data.")
        c = _call_op(ctx, path, shape)
        if c.status != 200:
            return judge(False, "must", "HTTP 200", got(c), [c])
        issues = ctx.schema_issues(c)
        if issues:
            return judge(False, "must", "a response that matches the Ozone Connect schema",
                         f"{len(issues)} schema problem(s): " + "; ".join(issues[:4]), [c])
        n = len(c.items())
        return judge(True, "must", "HTTP 200, schema-valid", f"HTTP 200, schema-valid, {n} record{'s' if n != 1 else ''}", [c])
    return run


def _v4_codes(path, shape):
    codes = field_codes_v4(path)

    def run(ctx):
        c = _call_op(ctx, path, shape)
        if c.status != 200:
            return skip(f"The endpoint didn't answer 200 ({got(c)}), so there are no values to check.", [c])
        bad, checked = [], 0

        def walk(o, where):
            nonlocal checked
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in codes and isinstance(v, str):
                        checked += 1
                        v4set, v3set = codes[k]
                        if v not in v4set:
                            bad.append(f"{where}{k} = {v}" + (" (a v3.1 code)" if v in v3set else ""))
                    walk(v, f"{where}{k}.")
            elif isinstance(o, list):
                for x in o:
                    walk(x, where)
        walk(c.data(), "")
        if not codes:
            return Outcome("passed", "v4.0 codes", "this endpoint has no fields with version-specific code lists", [c])
        if not checked:
            return skip("No coded values in the response to check.", [c])
        uniq = sorted(set(bad))
        return judge(not bad, "must", "only v4.0 codes in " + ", ".join(sorted({k for k in codes})[:6]) + " …",
                     f"{len(bad)} of {checked} values use other codes: " + "; ".join(uniq[:6]) if bad
                     else f"all {checked} coded values are v4.0 codes", [c])
    return run


def _neg(path, shape, expect=(400,), account=None, **kw):
    def run(ctx):
        if shape in ("bulk", "single", "item") and not ctx.accounts:
            return skip("No account IDs in the test data.")
        if account and shape == "item":
            req = ais_request(ctx, path, shape)
            if req is None:
                return skip("No id to test with.")
            rel = req[0].replace(f"/accounts/{ctx.accounts[0]}", f"/accounts/{account}", 1)
            c = ctx.call("GET", "AIS", rel, params=req[1], obie_path=rel)
        else:
            c = _call_op(ctx, path, shape, acc=account, **kw)
        exp = " or ".join(f"HTTP {s}" for s in expect) + " with an Error body"
        if c.status not in expect:
            return Outcome("fail?", exp, got(c), [c])
        prob = error_body_problem(c)
        if prob:
            return Outcome("fail?", exp, f"HTTP {c.status}, but {prob}", [c])
        return Outcome("passed", exp, got(c), [c])
    return run


def _optional_headers(path, shape):
    def run(ctx):
        rows, calls = [], []
        for h in ("o3-api-uri", "o3-api-operation", "o3-ozone-interaction-id"):
            c = _call_op(ctx, path, shape, drop=[h])
            calls.append(c)
            rows.append(f"without {h}: {'refused (' + got(c) + ')' if c.status == 400 else 'accepted' if c.status == 200 else got(c)}")
        return Outcome("info", "400, or accepted (both allowed)", "; ".join(rows), calls)
    return run


def _bad_jwt(how):
    def run(ctx):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
        auth = ctx.rt.auth
        alg = ctx.t.get("oc_jwt_alg") or "PS256"
        if how == "signature":
            if alg.startswith("ES"):
                k = ec.generate_private_key(ec.SECP256R1())
            else:
                k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            token = auth._jwt(key=b"attestation-wrong-secret" if alg == "HS256" else pem)
        elif how == "expired":
            now = int(time.time())
            token = auth._jwt({"exp": now - 3600, "iat": now - 7200, "nbf": now - 7200})
        else:
            token = auth._jwt({"aud": "https://attestation.invalid/not-this-bank"})
        c = _call_op(ctx, "/accounts", "bulk", headers={"Authorization": f"Bearer {token}"})
        return Outcome("passed" if c.status == 401 else "fail?", "HTTP 401", got(c), [c])
    return run


def _ais_business(ctx, key, path, shape):
    ep, out = f"GET {path}", []

    def add(cid, title, reqs, level, fn, why=""):
        out.append(Case(f"{key}:{cid}", title, "business", "AIS", ep, key, reqs, level, fn, why))

    if shape == "bulk":
        r = find_req(path, r"must return all|must return the|Retrieves all", where="desc")
        add("only-requested", f"{ep} returns data for the requested accounts only", r["ids"] if r else [], "must",
            _only_requested(path, shape, exact=path == "/accounts"))
        r = find_req(path, r"does not exist or cannot be retrieved|continue to return", where="desc")
        if r:
            add("partial-unknown", f"{ep} with one unknown account still returns the others", r["ids"], "must",
                _partial_unknown(path))
        r = find_req(path, r"no accounts are found|empty .data", where="desc")
        if r:
            add("all-unknown", f"{ep} for accounts that don't exist returns 200 with an empty list", r["ids"], "must",
                _all_unknown(path))
    if shape == "single" and path not in ("/accounts/{accountId}/customer",):
        add("own-account", f"{ep} returns data for that account only", [], "must", _own_account(path))
    if "balances" in path:
        r = find_req(path, r"balanceType. is specified", where="desc")
        if r:
            add("filter-balanceType", f"{ep}?balanceType returns only that balance type", r["ids"], "must",
                _filter(path, shape, "balanceType"))
    if path in TXN_PATHS:
        r = find_req(path, r"fromBookingDateTime. query parameter, and ending", where="desc")
        add("date-window", f"{ep} with from/toBookingDateTime returns only transactions inside the window",
            r["ids"] if r else [], "must", _date_window(path, shape))
        r = find_req(path, r"fromBookingDateTime. query parameter, until", where="desc")
        add("date-from", f"{ep} with only fromBookingDateTime returns transactions from that date on",
            r["ids"] if r else [], "must", _date_window(path, shape, only="from"))
        add("filter-status", f"{ep}?status returns only that transaction status", [], "should", _filter(path, shape, "status"),
            why="The status query parameter: if specified, only transactions with that status should be returned.")
        add("filter-creditDebit", f"{ep}?creditDebitIndicator returns only credits (or debits)", [], "should",
            _filter(path, shape, "creditDebitIndicator"),
            why="The creditDebitIndicator query parameter: if specified, only matching transactions should be returned.")
        add("paging", f"{ep} pages are consistent: no repeats between pages, totals add up", [], "must", _paging(path, shape),
            why="Pagination: page=N returns the Nth page; meta.totalPages and meta.totalRecords describe the full set.")
        add("paging-unsupported-or-beyond", f"{ep} with a page beyond the last one", [], "may", _page_beyond(path, shape),
            why="If paging isn't supported and page is given, the bank must return an error; otherwise an empty page is expected.")
    if path == "/accounts/{accountId}/transactions/{transactionId}":
        add("matches-list", f"{ep} returns the same transaction as the transactions list", [], "must", _matches_list("transaction"))
        add("unknown-id", f"{ep} for a transaction that doesn't exist is refused", [], "should", _unknown_item("transaction"))
    if path == "/accounts/{accountId}/statements/{statementId}":
        add("matches-list", f"{ep} returns the statement from the statements list", [], "must", _matches_list("statement"))
    if path == "/accounts/{accountId}/statements/{statementId}/transactions":
        add("in-period", f"{ep} returns transactions inside the statement's period", [], "should", _statement_period())
    if path == "/customer":
        r = find_req(path, r"no customer is found", where="desc")
        if r:
            add("unknown-psu", f"{ep} for a customer that doesn't exist returns 200 with an empty data object", r["ids"],
                "must", _unknown_psu(path))
    return out


def _ids_of(items, path):
    return [x.get("id") if path in ("/accounts", "/accounts/{accountId}") else x.get("accountId") for x in items]


def _only_requested(path, shape, exact=False):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        c = _call_op(ctx, path, shape)
        if c.status != 200:
            return skip(f"The endpoint didn't answer 200 ({got(c)}).", [c])
        got_ids = _ids_of(c.items(), path)
        extra = sorted({str(i) for i in got_ids if i not in ctx.accounts})
        missing = sorted(set(ctx.accounts) - set(got_ids)) if exact else []
        ok = not extra and not missing
        act = (f"{len(c.items())} records for {len(set(got_ids))} account(s)" if ok else
               "; ".join(filter(None, [f"other accounts returned: {', '.join(extra[:5])}" if extra else "",
                                       f"requested accounts missing: {', '.join(missing[:5])}" if missing else ""])))
        return judge(ok, "must", "only (and, for /accounts, all) of the requested accounts: " + ", ".join(ctx.accounts[:5]), act, [c])
    return run


def _partial_unknown(path):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        c = _call_op(ctx, path, "bulk", ids=[ctx.accounts[0], ctx.unknown])
        if c.status != 200:
            return judge(False, "must", "HTTP 200 with the known account's data", got(c), [c])
        ids = set(_ids_of(c.items(), path))
        if ctx.unknown in ids:
            return judge(False, "must", "no data for the unknown account", "data returned for the unknown account id", [c])
        if path == "/accounts" and ctx.accounts[0] not in ids:
            return judge(False, "must", "the known account returned", "the known account is missing", [c])
        return judge(True, "must", "HTTP 200, the known account's data only", f"HTTP 200, {len(c.items())} records", [c])
    return run


def _all_unknown(path):
    def run(ctx):
        c = _call_op(ctx, path, "bulk", ids=[ctx.unknown])
        items = c.data()
        ok = c.status == 200 and isinstance(items, list) and not items
        return judge(ok, "must", "HTTP 200 with \"data\": []",
                     got(c) + ("" if c.status != 200 else f", data has {len(items) if isinstance(items, list) else 'no list'}"
                                                         f"{' records' if isinstance(items, list) else ''}"), [c])
    return run


def _own_account(path):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        acc = ctx.accounts[0]
        c = _call_op(ctx, path, "single", acc=acc)
        if c.status != 200:
            return skip(f"The endpoint didn't answer 200 ({got(c)}).", [c])
        others = sorted({str(i) for i in _ids_of(c.items(), path) if i and i != acc})
        return judge(not others, "must", f"only account {acc}",
                     f"other accounts in the response: {', '.join(others[:5])}" if others else f"{len(c.items())} records, all for {acc}", [c])
    return run


def _filter(path, shape, field):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        base = _call_op(ctx, path, shape)
        if base.status != 200:
            return skip(f"The endpoint didn't answer 200 ({got(base)}).", [base])
        values = [x.get(field) for x in base.items() if x.get(field)]
        if not values:
            return skip(f"No records with {field} to filter on.", [base])
        want = values[0] if field != "creditDebitIndicator" else ("Credit" if "Credit" in values else values[0])
        c = _call_op(ctx, path, shape, params={field: want})
        if c.status != 200:
            return Outcome("fail?", f"HTTP 200 with only {field} = {want}", got(c), [base, c])
        other = [x.get(field) for x in c.items() if x.get(field) != want]
        expected_n = sum(1 for v in values if v == want)
        ok = not other
        act = (f"{len(c.items())} records, all {field} = {want}" if ok
               else f"{len(other)} of {len(c.items())} records have another {field} ({', '.join(sorted(set(map(str, other)))[:4])})")
        if ok and base.json() and not ((base.json().get("meta") or {}).get("totalPages") or 1) > 1 and len(c.items()) < expected_n:
            ok, act = False, f"{len(c.items())} records, but the unfiltered response has {expected_n} with {field} = {want}"
        return Outcome("passed" if ok else "fail?", f"only {field} = {want}", act, [base, c])
    return run


def _date_window(path, shape, only=None):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        now = datetime.now(timezone.utc)
        frm, to = now - timedelta(days=30), now - timedelta(days=7)
        params = {"fromBookingDateTime": frm.strftime("%Y-%m-%dT%H:%M:%SZ")}
        if only != "from":
            params["toBookingDateTime"] = to.strftime("%Y-%m-%dT%H:%M:%SZ")
        else:
            to = None
        c = _call_op(ctx, path, shape, params=params, remove=("toBookingDateTime",) if only == "from" else ())
        if c.status != 200:
            return Outcome("fail?", "HTTP 200", got(c), [c])
        outside = []
        for x in c.items():
            d = _parse_dt(x.get("bookingDateTime"))
            if d and (d < frm or (to and d > to)):
                outside.append(x.get("bookingDateTime"))
        win = f"{frm:%d %b} – {to:%d %b %Y}" if to else f"from {frm:%d %b %Y}"
        return Outcome("passed" if not outside else "fail?", f"bookingDateTime inside {win}",
                       f"{len(c.items())} transactions, all inside" if not outside
                       else f"{len(outside)} of {len(c.items())} outside the window, e.g. {', '.join(map(str, outside[:3]))}", [c])
    return run


def _paging(path, shape):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        first = _call_op(ctx, path, shape)
        if first.status != 200:
            return skip(f"The endpoint didn't answer 200 ({got(first)}).", [first])
        meta = (first.json() or {}).get("meta") or {}
        pages = int(meta.get("totalPages") or 1)
        if pages < 2:
            return skip(f"Only one page for the test data (meta.totalPages = {meta.get('totalPages', 'not given')}).", [first])
        calls, seen, dups, count = [first], set(), [], 0
        for p in range(1, min(pages, 6) + 1):
            c = first if p == 1 else _call_op(ctx, path, shape, params={"page": p})
            if p > 1:
                calls.append(c)
            if c.status != 200:
                return Outcome("fail?", f"page {p} of {pages} returns 200", got(c), calls)
            for x in c.items():
                k = (x.get("accountId"), x.get("transactionId"))
                if k in seen:
                    dups.append(str(x.get("transactionId")))
                seen.add(k)
                count += 1
        problems = []
        if dups:
            problems.append(f"{len(dups)} transactions repeat across pages (e.g. {', '.join(dups[:3])})")
        if pages <= 6 and meta.get("totalRecords") is not None and int(meta["totalRecords"]) != count:
            problems.append(f"meta.totalRecords is {meta['totalRecords']} but the {pages} pages hold {count}")
        return Outcome("passed" if not problems else "fail?", "distinct records on every page; totals add up",
                       "; ".join(problems) or f"{min(pages, 6)} pages checked, {count} distinct transactions", calls)
    return run


def _page_beyond(path, shape):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        c = _call_op(ctx, path, shape, params={"page": 9999})
        items = c.data()
        if c.status == 200 and isinstance(items, list) and not items:
            return Outcome("passed", "an empty page, or an error if paging isn't supported", "HTTP 200 with an empty page", [c])
        if c.status == 400:
            return Outcome("passed", "an empty page, or an error if paging isn't supported", got(c), [c])
        return Outcome("info", "an empty page, or an error if paging isn't supported",
                       got(c) + (f" with {len(items)} records (paging may be ignored)" if isinstance(items, list) else ""), [c])
    return run


def _matches_list(what):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        acc = ctx.accounts[0]
        iid = first_id(ctx, what, acc)
        if not iid:
            return skip(f"No {what}s for the first account.")
        listed = next((x for x in ctx.cache.get(("txlist" if what == "transaction" else "stlist", acc), [])
                       if x.get(f"{what}Id") == iid), {})
        rel = f"/accounts/{acc}/{what}s/{iid}"
        c = ctx.call("GET", "AIS", rel, obie_path=rel)
        if c.status != 200:
            return Outcome("fail?", "HTTP 200", got(c), [c])
        item = next((x for x in c.items() if x.get(f"{what}Id") == iid), None)
        if not item:
            return Outcome("fail?", f"the {what} {iid}", f"the response doesn't contain {what}Id {iid}", [c])
        fields = ["amount", "bookingDateTime", "creditDebitIndicator", "status"] if what == "transaction" else ["startDateTime", "endDateTime", "type"]
        diff = [f for f in fields if f in listed and f in item and listed[f] != item[f]]
        return Outcome("passed" if not diff else "fail?", f"the same {what} as in the list",
                       f"differs from the list in: {', '.join(diff)}" if diff else f"{what} {iid} matches the list entry", [c])
    return run


def _unknown_item(what):
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        rel = f"/accounts/{ctx.accounts[0]}/{what}s/{ctx.unknown}"
        c = ctx.call("GET", "AIS", rel, obie_path=rel)
        ok = c.status in (400, 404)
        return Outcome("passed" if ok else "fail?", "HTTP 400 or 404", got(c), [c])
    return run


def _statement_period():
    def run(ctx):
        if not ctx.accounts:
            return skip("No account IDs in the test data.")
        acc = ctx.accounts[0]
        sid = first_id(ctx, "statement", acc)
        if not sid:
            return skip("No statements for the first account.")
        st = next((x for x in ctx.cache.get(("stlist", acc), []) if x.get("statementId") == sid), {})
        start, end = _parse_dt(st.get("startDateTime")), _parse_dt(st.get("endDateTime"))
        if not (start and end):
            return skip("The statement has no start and end date.")
        rel = f"/accounts/{acc}/statements/{sid}/transactions"
        c = ctx.call("GET", "AIS", rel, obie_path=rel)
        if c.status != 200:
            return Outcome("fail?", "HTTP 200", got(c), [c])
        outside = [x.get("bookingDateTime") for x in c.items()
                   if _parse_dt(x.get("bookingDateTime")) and not (start <= _parse_dt(x.get("bookingDateTime")) <= end)]
        return Outcome("passed" if not outside else "fail?", f"transactions between {start:%d %b} and {end:%d %b %Y}",
                       f"{len(c.items())} transactions, all inside" if not outside else
                       f"{len(outside)} of {len(c.items())} outside the period, e.g. {', '.join(map(str, outside[:3]))}", [c])
    return run


def _unknown_psu(path):
    def run(ctx):
        c = ctx.call("GET", "AIS", path, psu={"userId": ctx.unknown}, obie_path=path)
        d = c.data()
        ok = c.status == 200 and (d is None or d == {} or d == [])
        return Outcome("passed" if ok else "fail?", "HTTP 200 with an empty data object",
                       got(c) + ("" if c.status != 200 else f", data: {json.dumps(d)[:120]}"), [c])
    return run


# --------------------------------------------------------- case builders: PIS ----
def _pis_cases(ctx, neg, biz, v4, auth_kind):
    out, on = [], (lambda k: k in ctx.endpoints)

    def add(cid, title, kind, ep, key, level, fn, why="", reqs=()):
        out.append(Case(cid, title, kind, "PIS", ep, key, list(reqs), level, fn, why))

    if on("oc-consent-validate"):
        ep = "POST /payment-consent/action/validate"
        add("oc-consent-validate:ok", f"{ep} accepts a valid consent: 200 with status valid", "positive", ep,
            "oc-consent-validate", "must", _validate("valid"),
            why="Ozone saves the consent only when the bank answers status valid.")
        if biz:
            add("oc-consent-validate:foreign-debtor", f"{ep} rejects a consent whose debtor account isn't the customer's",
                "business", ep, "oc-consent-validate", "should", _validate("foreign-debtor"),
                why="Typical use: soft validation that the debtor account is one the bank manages for this customer.")
        if neg:
            add("oc-consent-validate:malformed", f"{ep} with a body that isn't a consent is refused with 400", "negative", ep,
                "oc-consent-validate", "should", _validate("malformed"))
    if on("oc-payment"):
        ep = "POST /payments"
        add("oc-payment:ok", f"{ep} creates the payment: 201 with a payment id and a status", "positive", ep, "oc-payment",
            "must", _pay_create(), why="The bank must generate a unique PaymentId that Ozone sends on to the TPP.")
        if v4:
            add("oc-payment:v4", f"{ep} answers with a UK Open Banking v4.0 payment status", "version", ep, "oc-payment",
                "must", _pay_status_v4(), why="v4.0 payment statuses are ISO 20022 codes (e.g. ACSC, PDNG, RJCT).")
        if biz:
            add("oc-payment:unique-ids", f"{ep} gives two payments different ids", "business", ep, "oc-payment", "must",
                _pay_unique())
        if neg:
            add("oc-payment:no-aspsp", f"{ep} without o3-aspsp-id is refused with 400", "negative", ep, "oc-payment",
                "should", _pay_neg(drop=["o3-aspsp-id"]))
            add("oc-payment:malformed", f"{ep} without paymentType and request is refused with 400", "negative", ep,
                "oc-payment", "should", _pay_neg(body={"tpp": {}}))
            if auth_kind != "None":
                add("oc-payment:no-auth", f"{ep} without authentication is refused with 401", "negative", ep, "oc-payment",
                    "must", _pay_neg(auth=False, expect=(401,)))
    if on("oc-payment-get"):
        ep = "GET /payments/{paymentId}"
        add("oc-payment-get:ok", f"{ep} returns the payment created above", "positive", ep, "oc-payment-get", "must",
            _pay_get(""))
        if biz:
            add("oc-payment-get:consistent", f"{ep} returns the same id, end-to-end id and a status at least as far as creation",
                "business", ep, "oc-payment-get", "must", _pay_consistent())
        if neg:
            add("oc-payment-get:unknown", f"{ep} for a payment that doesn't exist is refused", "negative", ep,
                "oc-payment-get", "should", _pay_unknown(""))
    if on("oc-payment-details"):
        ep = "GET /payments/{paymentId}/details"
        add("oc-payment-details:ok", f"{ep} returns the payment's details", "positive", ep, "oc-payment-details", "must",
            _pay_get("/details"))
        if neg:
            add("oc-payment-details:unknown", f"{ep} for a payment that doesn't exist is refused", "negative", ep,
                "oc-payment-details", "should", _pay_unknown("/details"))
    return out


def _validate(how):
    def run(ctx):
        rt = ctx.rt
        if how == "malformed":
            body = {"hello": "this isn't a consent"}
        elif how == "foreign-debtor":
            ini = rt.initiation()
            ini["DebtorAccount"]["Identification"] = "00000099999999"
            body = rt.consent_body(initiation=ini)
        else:
            body = rt.consent_body()
        c = ctx.call("POST", "PIS", "/payment-consent/action/validate", body=body, obie_path="/domestic-payment-consents")
        status = ((c.data() or {}) if isinstance(c.data(), dict) else {}).get("status")
        if how == "valid":
            if c.status != 200:
                return judge(False, "must", "HTTP 200 with status valid", got(c), [c])
            issues = ctx.schema_issues(c)
            ok = status == "valid" and not issues
            return judge(ok, "must", "HTTP 200, status valid, schema-valid",
                         f"HTTP 200, status {status!r}" + (f"; schema: {'; '.join(issues[:3])}" if issues else ""), [c])
        if how == "foreign-debtor":
            ok = (c.status == 200 and status == "invalid") or c.status == 400
            return Outcome("passed" if ok else "fail?", "status invalid (or 400)",
                           f"{got(c)}" + (f", status {status!r}" if c.status == 200 else ""), [c])
        ok = c.status == 400
        return Outcome("passed" if ok else "fail?", "HTTP 400 with an Error body", got(c), [c])
    return run


def _create(ctx):
    body = ctx.rt.payment_body()
    c = ctx.call("POST", "PIS", "/payments", body=body, obie_path="/domestic-payments")
    d = c.data() if isinstance(c.data(), dict) else {}
    if c.status in (200, 201) and d.get("id"):
        ctx.cache.setdefault("payments", []).append({"id": d["id"], "e2e": body["request"]["Data"]["Initiation"]["EndToEndIdentification"],
                                                     "status": d.get("status")})
    return c, d, body


def _payment(ctx):
    if not ctx.cache.get("payments"):
        _create(ctx)
    p = ctx.cache.get("payments") or []
    return p[0] if p else None


def _pay_create():
    def run(ctx):
        c, d, _ = _create(ctx)
        if c.status != 201:
            return judge(False, "must", "HTTP 201", got(c), [c])
        issues = ctx.schema_issues(c)
        ok = bool(d.get("id")) and bool(d.get("status")) and not issues
        return judge(ok, "must", "HTTP 201 with data.id and data.status, schema-valid",
                     f"HTTP 201, id {d.get('id')!r}, status {d.get('status')!r}" + (f"; schema: {'; '.join(issues[:3])}" if issues else ""), [c])
    return run


def _pay_status_v4():
    def run(ctx):
        p = _payment(ctx)
        if not p:
            return skip("No payment could be created.")
        st = p.get("status")
        return judge(st in PAYMENT_STATUS_V4, "must", "an ISO 20022 status (e.g. ACSC, ACSP, PDNG, RJCT)", f"status {st!r}")
    return run


def _pay_unique():
    def run(ctx):
        c1, d1, _ = _create(ctx)
        c2, d2, _ = _create(ctx)
        if not (d1.get("id") and d2.get("id")):
            return skip("Two payments could not be created.", [c1, c2])
        return judge(d1["id"] != d2["id"], "must", "two different payment ids", f"{d1['id']} and {d2['id']}", [c1, c2])
    return run


def _pay_neg(drop=(), body=None, auth=True, expect=(400,)):
    def run(ctx):
        b = body if body is not None else ctx.rt.payment_body()
        c = ctx.call("POST", "PIS", "/payments", body=b, drop=drop, auth=auth, obie_path="/domestic-payments")
        ok = c.status in expect
        return Outcome("passed" if ok else "fail?", " or ".join(f"HTTP {s}" for s in expect), got(c), [c])
    return run


def _pay_get(sub):
    def run(ctx):
        p = _payment(ctx)
        if not p:
            return skip("No payment could be created (POST /payments).")
        rel = f"/payments/{p['id']}{sub}"
        c = ctx.call("GET", "PIS", rel, obie_path=f"/domestic-payments/{p['id']}" + ("/payment-details" if sub else ""))
        if c.status != 200:
            return judge(False, "must", "HTTP 200", got(c), [c])
        issues = ctx.schema_issues(c)
        return judge(not issues, "must", "HTTP 200, schema-valid", "HTTP 200" + (f"; schema: {'; '.join(issues[:3])}" if issues else ", schema-valid"), [c])
    return run


def _pay_consistent():
    order3 = ["Pending", "AcceptedSettlementInProcess", "AcceptedWithoutPosting", "AcceptedSettlementCompleted",
              "AcceptedCreditSettlementCompleted"]

    def run(ctx):
        p = _payment(ctx)
        if not p:
            return skip("No payment could be created.")
        c = ctx.call("GET", "PIS", f"/payments/{p['id']}", obie_path=f"/domestic-payments/{p['id']}")
        d = c.data() if isinstance(c.data(), dict) else {}
        if c.status != 200:
            return Outcome("fail?", "HTTP 200", got(c), [c])
        problems = []
        if d.get("id") != p["id"]:
            problems.append(f"id {d.get('id')!r} instead of {p['id']!r}")
        if d.get("endToEndId") and d["endToEndId"] != p["e2e"]:
            problems.append(f"endToEndId {d['endToEndId']!r} instead of {p['e2e']!r}")
        if p.get("status") in order3 and d.get("status") in order3 and order3.index(d["status"]) < order3.index(p["status"]):
            problems.append(f"status went back from {p['status']} to {d['status']}")
        if d.get("status") in ("Rejected", "RJCT") and p.get("status") not in ("Rejected", "RJCT"):
            problems.append(f"accepted at creation ({p['status']}) but now {d['status']}")
        return Outcome("passed" if not problems else "fail?", "same id and end-to-end id; status not going backwards",
                       "; ".join(problems) or f"id, end-to-end id and status {d.get('status')!r} are consistent", [c])
    return run


def _pay_unknown(sub):
    def run(ctx):
        rel = f"/payments/{ctx.unknown}{sub}"
        c = ctx.call("GET", "PIS", rel, obie_path=f"/domestic-payments/{ctx.unknown}" + ("/payment-details" if sub else ""))
        return Outcome("passed" if c.status in (400, 404) else "fail?", "HTTP 400 or 404 with an Error body", got(c), [c])
    return run


# ------------------------------------------------------------------- runner ----
class FunctionalRun:
    """Runs the catalogue one case at a time; the dashboard reads progress while it runs."""

    scope, standard = "Integration", "Ozone Connect (UK OBIE)"

    def __init__(self, run, areas, endpoints, options, ctx=None, cases=None):
        self.ctx = ctx or Ctx(run, areas, endpoints, options)
        self.cases = cases if cases is not None else catalogue(self.ctx)
        self.results, self.current, self.started, self.ended = [], None, None, None
        self.stop_flag = threading.Event()
        self.version = self.ctx.version

    def execute(self):
        self.started = time.time()
        excluded = set(self.ctx.options.get("exclude") or ())
        for case in self.cases:
            if self.stop_flag.is_set():
                break
            if case.id in excluded:   # out of scope for this test profile: listed, not run
                self.results.append({**case.head(), "status": "skipped", "expected": "",
                                     "actual": "Excluded from scope in the test profile", "ms": 0, "evidence": [],
                                     "excluded": True})
                continue
            self.current = case.title
            t0 = time.time()
            try:
                o = case.fn(self.ctx)
            except Outcome as e:
                o = e
            except Exception as e:  # noqa: BLE001 - a broken case is reported, never stops the run
                o = Outcome("error", "", f"the case could not run: {type(e).__name__}: {e}")
            status = o.status
            if status == "fail?":
                status = {"must": "failed", "should": "warning", "may": "info"}.get(case.level, "failed")
            self.results.append({**case.head(), "status": status, "expected": o.expected, "actual": o.actual,
                                 "ms": round((time.time() - t0) * 1000),
                                 "evidence": [c.evidence() for c in o.calls] if status in ("failed", "warning", "error", "info") else
                                             [c.evidence() for c in o.calls[:1]]})
        self.current, self.ended = None, time.time()
        try:
            self.after()
        except Exception:  # noqa: BLE001
            pass

    def summary(self):
        counts = {s: 0 for s in STATUS_ORDER}
        for r in self.results:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        by_kind = {}
        for r in self.results:
            k = by_kind.setdefault(r["kind"], {s: 0 for s in STATUS_ORDER})
            k[r["status"]] += 1
        return {"total": len(self.cases), "done": len(self.results), "current": self.current, "counts": counts,
                "by_kind": by_kind, "version": self.version, "calls": self.ctx.calls, "scope": self.scope,
                "standard": self.standard}

    def result(self):
        return {"suite": "functional", "scope": self.scope, "standard": self.standard,
                "obie_version": self.version, "specs": self.specs(),
                "started": self.started, "ended": self.ended, **self.summary(), "results": self.results}

    def specs(self):
        return {a: ai.OC_SPECS[a] for a in self.ctx.areas if a in ai.OC_SPECS}

    def after(self):
        """Called once the cases have run (E2E: marks single-use consents as used)."""

    def save(self, prefix):
        with open(f"{prefix}_functional.json", "w") as fh:
            json.dump(self.result(), fh, indent=1, default=str)


def load_result(prefix):
    try:
        with open(f"{prefix}_functional.json") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def assess(result):
    if not result or not result.get("results"):
        return {"status": "not-assessed", "text": "No functional test cases ran."}
    c = result.get("counts") or {}
    total = len(result["results"])
    ran = total - c.get("skipped", 0)
    if c.get("failed") or c.get("error"):
        n = c.get("failed", 0) + c.get("error", 0)
        failed = [r for r in result["results"] if r["status"] in ("failed", "error")]
        eps = len({r["endpoint"] for r in failed})
        return {"status": "failed", "text": f"{n} of {ran} test cases failed, on {eps} endpoint{'s' if eps != 1 else ''}"
                + (f"; {c.get('warning')} warnings" if c.get("warning") else "") + "."}
    text = f"All {c.get('passed', 0)} required test cases passed"
    extra = [f"{c[k]} {w}" for k, w in (("warning", "warnings"), ("info", "informational"), ("skipped", "skipped")) if c.get(k)]
    return {"status": "passed", "text": text + (" (" + ", ".join(extra) + ")" if extra else "") + "."}
