"""Functional conformance (E2E scope): positive, negative and business-logic test cases against the UK Open Banking
APIs, called as a TPP through the platform: consents, tokens, permissions, consent lifecycle and payments.

Three kinds of consent are used:
  - consents the tool creates itself during the run with a client-credentials token (never authorised);
  - the test profile's ordinary authorised consents (the ones the load uses);
  - consents authorised in advance for functional testing (Test profile → AIS / PIS tokens, purpose
    "Functional ..."): a limited-permission account consent, an account consent to revoke, and a payment consent.
    The revoke and payment ones are single use: the run marks them as used.

Expectations come from the UK Open Banking Read/Write API specification of the tenant profile's version (the
vendored OpenAPI files validate every positive response) and its rules for consents, permissions, idempotency and
payment lifecycle. A failed MUST fails the test; SHOULD is a warning; MAY is reported only.
"""
import copy
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests

import attest_functional as af
import attest_schema
import ob_core as core
from attest_functional import Case, Outcome, got, judge, skip

STATUS = {"3.1": {"awaiting": "AwaitingAuthorisation", "authorised": "Authorised", "consumed": "Consumed", "revoked": "Revoked"},
          "4.0": {"awaiting": "AWAU", "authorised": "AUTH", "consumed": "COND", "revoked": "CANC"}}
SPEC_NAME = {"3.1": "UK Open Banking Read/Write API v3.1.11", "4.0": "UK Open Banking Read/Write API v4.0.1"}


class Call(af.Call):
    def data(self):
        j = self.json()
        return j.get("Data") if isinstance(j, dict) else None


class Ctx:
    """The platform as a TPP sees it: resource server, authorisation server, the profile's consents."""

    def __init__(self, run, pid, areas, options):
        self.t, self.pid, self.areas, self.options = run, pid, areas, options
        self.version = "4.0" if str(run.get("version") or "").startswith("4") else "3.1"
        self.st = STATUS[self.version]
        self.host = (run.get("rs_host") or "").rstrip("/")
        self.auth = core.AuthClient(run)
        self.session = requests.Session()
        self.session.cert, self.session.verify = self.auth.cert, self.auth.verify
        self.cache, self.calls, self.used = {}, 0, []
        self._checker = None
        store = core.tenant_tokens(pid)
        ais = core.functional_entries(run, "AIS", store["ais"])
        pis = core.functional_entries(run, "PIS", store["pis"])
        self.ais_full = [e for e in ais if (e.get("role") or "load") == "load"]
        self.ais_limited = [e for e in ais if e.get("role") == "func-limited"]
        self.ais_revoke = [e for e in ais if e.get("role") == "func-revoke" and e.get("consent_id")]
        self.pis_func = [e for e in pis if e.get("role") == "func" and e.get("ptype", "domestic") == "domestic"]
        self.unknown = f"attest-unknown-{uuid.uuid4().hex[:8]}"

    # -------------------------------------------------------------- helpers ----
    def checker(self):
        if self._checker is None:
            self._checker = attest_schema.SchemaChecker(self.version, {a: core.api_path(self.t, a) for a in self.areas})
        return self._checker

    def schema_issues(self, c):
        if c.resp is None:
            return []
        path = c.url[len(self.host):]
        try:
            area, template, issues = self.checker().check(c.method, path, c.resp)
        except Exception as e:  # noqa: BLE001
            return [f"schema validation could not run: {e}"]
        return [f"{i['title']}: {i['message']}" + (f" (at {i['where']})" if i.get("where") else "")
                for i in issues if i.get("severity") == "fail"]

    def cc(self, area):
        prefix = {"AIS": "aisp", "PIS": "pisp"}[area]
        if (self.t.get(area.lower() + "_source") == core.MANUAL and self.t.get(prefix + "_cc_token")
                and self.t.get(prefix + "_cc_auto") != "Yes"):
            return self.t[prefix + "_cc_token"].strip()
        return self.auth.client_credentials(core.SCOPE[area])

    def token(self, entry):
        """A usable access token for a stored consent, refreshed when it has expired."""
        if entry.get("expires_at", 0) - 30 > time.time() or not entry.get("refresh_token"):
            return entry["access_token"]
        try:
            tok = self.auth.refresh(entry["refresh_token"])
            entry.update(access_token=tok["access_token"], expires_at=tok["expires_at"],
                         refresh_token=tok.get("refresh_token") or entry["refresh_token"])
        except core.FlowError:
            pass
        return entry["access_token"]

    def call(self, method, area, rel, token=None, body=None, params=None, headers=None, drop=(), sign=False, raw=None,
             idem=True):
        h = core.api_headers(self.t, token) if token else {"Accept": "application/json", "x-fapi-interaction-id": str(uuid.uuid4())}
        if token is None:
            h.pop("Authorization", None)
        data = None
        if body is not None or raw is not None:
            data = raw if raw is not None else core.body_bytes(body)
            h["Content-Type"] = "application/json"
            if idem:
                h["x-idempotency-key"] = uuid.uuid4().hex
            if sign and (sig := core.jws_signature(self.t, data)):
                h["x-jws-signature"] = sig
        h.update(headers or {})
        for k in drop:
            h.pop(k, None)
        url = self.host + core.api_path(self.t, area) + rel
        self.calls += 1
        t0 = time.time()
        try:
            r = self.session.request(method, url, data=data, params=params, headers=h, timeout=30)
            c = Call(method, url, params, h, json.loads(data) if data and raw is None else (data.decode() if data else None),
                     resp=r, ms=round((time.time() - t0) * 1000))
        except requests.RequestException as e:
            c = Call(method, url, params, h, body, error=e)
        return c

    def signing(self):
        return self.t.get("sign_payments") == "Yes" and bool(self.t.get("signing_key"))


def ob_error_problem(c):
    """UK OB error body: OBErrorResponse1 with Code, Message and Errors[] (each with ErrorCode and Message)."""
    j = c.json()
    if not isinstance(j, dict):
        return "the error response isn't a JSON object"
    if not isinstance(j.get("Errors"), list) or not j["Errors"]:
        return "the error response has no Errors array (OBErrorResponse1)"
    if not all(isinstance(e, dict) and e.get("ErrorCode") for e in j["Errors"]):
        return "an entry in Errors has no ErrorCode"
    return None


def expect_error(c, codes, level="must", check_body=True):
    exp = " or ".join(f"HTTP {s}" for s in codes) + (" with an OBErrorResponse1 body" if check_body else "")
    if c.status not in codes:
        return Outcome("fail?", exp, got_ob(c), [c])
    if check_body and c.status not in (401, 406):
        prob = ob_error_problem(c)
        if prob:
            return Outcome("fail?", exp, f"HTTP {c.status}, but {prob}", [c])
    return Outcome("passed", exp, got_ob(c), [c])


def got_ob(c):
    if c.resp is None:
        return f"no response ({str(c.error)[:160]})"
    j = c.json()
    if isinstance(j, dict) and isinstance(j.get("Errors"), list) and j["Errors"]:
        e = j["Errors"][0]
        return f"HTTP {c.status} · {e.get('ErrorCode', '–')}: {str(e.get('Message', ''))[:140]}"
    return f"HTTP {c.status}"


# ----------------------------------------------------------------- catalogue ----
def catalogue(ctx):
    cases, neg, biz, opt = [], ctx.options.get("negative", True), ctx.options.get("business", True), ctx.options.get("optional", True)

    def add(cid, title, kind, area, ep, level, fn, why=""):
        cases.append(Case(cid, title, kind, area, ep, cid.split(":")[0], [], level, fn, why))

    if "AIS" in ctx.areas:
        ep = "POST /account-access-consents"
        add("ais-consent:create", "Creating an account access consent: 201, awaiting authorisation, permissions as requested",
            "positive", "AIS", ep, "must", _ais_consent_create())
        add("ais-consent:get", "Reading the consent back: same ConsentId, status and permissions", "positive", "AIS",
            "GET /account-access-consents/{ConsentId}", "must", _ais_consent_get())
        add("ais-consent:interaction-id", "x-fapi-interaction-id sent by the TPP is played back in the response", "business",
            "AIS", ep, "must", _interaction_id(), why="FAPI / UK OB: the ASPSP must return the x-fapi-interaction-id it received.")
        if neg:
            add("ais-consent:bad-permission", "A consent with an unknown permission is refused with 400", "negative", "AIS", ep,
                "must", _ais_consent_bad({"Permissions": ["ReadEverything"]}))
            add("ais-consent:no-permissions", "A consent with no permissions is refused with 400", "negative", "AIS", ep,
                "must", _ais_consent_bad({"Permissions": []}))
            add("ais-consent:detail-without-credits-debits", "ReadTransactionsDetail without ReadTransactionsCredits or "
                "ReadTransactionsDebits is refused with 400", "negative", "AIS", ep, "should",
                _ais_consent_bad({"Permissions": ["ReadAccountsBasic", "ReadTransactionsDetail"]}),
                why="UK OB permissions: a transactions permission must come with ReadTransactionsCredits and/or ReadTransactionsDebits.")
            add("ais-consent:expired", "A consent with an ExpirationDateTime in the past is refused with 400", "negative", "AIS",
                ep, "should", _ais_consent_bad({"ExpirationDateTime": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")}))
            add("ais-consent:no-token", "Creating a consent without an access token is refused with 401", "negative", "AIS", ep,
                "must", _no_token("POST", "AIS", "/account-access-consents"))
            add("ais-consent:bad-token", "Creating a consent with an invalid access token is refused with 401", "negative",
                "AIS", ep, "must", _bad_token("POST", "AIS", "/account-access-consents"))
            add("ais-consent:unknown", "Reading a consent that doesn't exist is refused", "negative", "AIS",
                "GET /account-access-consents/{ConsentId}", "should", _ais_consent_unknown())
            add("ais:cc-token-on-resource", "A client-credentials token can't read account data (401 or 403)", "negative", "AIS",
                "GET /accounts", "must", _cc_on_resource(),
                why="Account data needs a token the customer authorised; the TPP's own token must be refused.")
        add("ais-consent:delete", "Deleting a consent: 204, then it can't be used", "business", "AIS",
            "DELETE /account-access-consents/{ConsentId}", "must", _ais_consent_delete())
        # with the profile's authorised consent
        add("ais:accounts", "Reading the accounts with an authorised consent: 200, schema-valid", "positive", "AIS",
            "GET /accounts", "must", _ais_read("/accounts"))
        add("ais:balances", "Reading an account's balances: 200, schema-valid", "positive", "AIS",
            "GET /accounts/{AccountId}/balances", "must", _ais_read("/accounts/{id}/balances"))
        add("ais:transactions", "Reading an account's transactions: 200, schema-valid", "positive", "AIS",
            "GET /accounts/{AccountId}/transactions", "must", _ais_read("/accounts/{id}/transactions"))
        if biz:
            add("ais:only-consented-accounts", "Only the accounts the customer selected are visible", "business", "AIS",
                "GET /accounts", "must", _ais_only_consented())
            add("ais:date-window", "Transactions with fromBookingDateTime / toBookingDateTime stay inside the window",
                "business", "AIS", "GET /accounts/{AccountId}/transactions", "must", _ais_window())
            add("ais:paging", "Transaction pages: Links.Next works and pages don't repeat transactions", "business", "AIS",
                "GET /accounts/{AccountId}/transactions", "must", _ais_paging())
            add("ais:self-link", "Responses carry Links.Self and Meta", "business", "AIS", "GET /accounts", "should", _ais_links())
        if neg:
            add("ais:unknown-account", "Reading an account outside the consent is refused", "negative", "AIS",
                "GET /accounts/{AccountId}", "must", _ais_unknown_account())
            add("ais:bad-token", "Reading accounts with an invalid access token is refused with 401", "negative", "AIS",
                "GET /accounts", "must", _bad_token("GET", "AIS", "/accounts"))
            add("ais:no-token", "Reading accounts without an access token is refused with 401", "negative", "AIS",
                "GET /accounts", "must", _no_token("GET", "AIS", "/accounts"))
            if opt:
                add("ais:accept-xml", "Asking for XML (Accept: application/xml) is refused with 406", "negative", "AIS",
                    "GET /accounts", "may", _accept_xml())
        # functional consents authorised in advance
        add("ais-limited:no-balances", "A consent without ReadBalances can't read balances (403)", "business", "AIS",
            "GET /accounts/{AccountId}/balances", "must", _limited("/accounts/{id}/balances"),
            why="Needs a consent with only ReadAccountsBasic: Test profile → AIS tokens → purpose “Functional: limited permissions”.")
        add("ais-limited:no-transactions", "A consent without transactions permissions can't read transactions (403)",
            "business", "AIS", "GET /accounts/{AccountId}/transactions", "must", _limited("/accounts/{id}/transactions"),
            why="Needs a consent with only ReadAccountsBasic (purpose “Functional: limited permissions”).")
        add("ais-limited:basic-only", "With ReadAccountsBasic only, accounts come back without account identification "
            "(no Data.Account[].Account)", "business", "AIS", "GET /accounts", "must", _limited_basic(),
            why="ReadAccountsDetail is what releases the account identification (scheme, number, name).")
        add("ais-revoked:refused", "After the TPP deletes a consent, its access token is refused", "business", "AIS",
            "GET /accounts", "must", _revoked(),
            why="Needs an authorised consent with purpose “Functional: to revoke”; it is deleted during the run (single use).")

    if "PIS" in ctx.areas:
        ep = "POST /domestic-payment-consents"
        add("pis-consent:create", "Creating a domestic payment consent: 201, awaiting authorisation, initiation as requested",
            "positive", "PIS", ep, "must", _pis_consent_create())
        add("pis-consent:idempotent", "The same x-idempotency-key with the same body returns the same consent", "business",
            "PIS", ep, "must", _pis_idempotent(same=True), why="UK OB idempotency: a repeated request must not create a second resource.")
        if neg:
            add("pis-consent:idempotency-other-body", "The same x-idempotency-key with a different body is refused", "negative",
                "PIS", ep, "should", _pis_idempotent(same=False))
            add("pis-consent:no-idempotency-key", "A payment consent without x-idempotency-key is refused with 400",
                "negative", "PIS", ep, "must", _pis_consent_bad(drop_header="x-idempotency-key"))
            if ctx.signing():
                add("pis-consent:no-signature", "A payment consent without x-jws-signature is refused with 400", "negative",
                    "PIS", ep, "must", _pis_consent_bad(drop_header="x-jws-signature"))
                add("pis-consent:bad-signature", "A payment consent whose x-jws-signature doesn't match the body is refused",
                    "negative", "PIS", ep, "must", _pis_consent_bad(tamper=True))
            add("pis-consent:no-creditor", "A payment consent without CreditorAccount is refused with 400", "negative", "PIS",
                ep, "must", _pis_consent_bad(mutate=lambda d: d["Initiation"].pop("CreditorAccount", None)))
            add("pis-consent:bad-amount", "A payment consent with an invalid amount is refused with 400", "negative", "PIS", ep,
                "must", _pis_consent_bad(mutate=lambda d: d["Initiation"]["InstructedAmount"].update(Amount="-1.00")))
            add("pis-consent:no-token", "Creating a payment consent without an access token is refused with 401", "negative",
                "PIS", ep, "must", _no_token("POST", "PIS", "/domestic-payment-consents"))
        # payment lifecycle with a consent authorised in advance
        why = "Needs an authorised domestic payment consent with purpose “Functional tests” (PIS tokens); it is used up by the run."
        add("pis:consent-authorised", "The authorised payment consent reads back as authorised", "positive", "PIS",
            "GET /domestic-payment-consents/{ConsentId}", "must", _pis_consent_status("authorised"), why=why)
        if neg:
            add("pis:mismatch", "Submitting a payment that differs from its consent (amount) is refused with 400", "negative",
                "PIS", "POST /domestic-payments", "must", _pis_submit("mismatch"), why=why)
        add("pis:submit", "Submitting the payment: 201 with a DomesticPaymentId, same ConsentId, schema-valid", "positive",
            "PIS", "POST /domestic-payments", "must", _pis_submit("ok"), why=why)
        if biz:
            add("pis:submit-replay", "Repeating the submission with the same x-idempotency-key returns the same payment",
                "business", "PIS", "POST /domestic-payments", "should", _pis_submit("replay"), why=why)
        add("pis:payment-get", "Reading the payment: 200, same id and consent, schema-valid", "positive", "PIS",
            "GET /domestic-payments/{DomesticPaymentId}", "must", _pis_get(), why=why)
        if biz:
            add("pis:consent-consumed", "After the payment, the consent is consumed", "business", "PIS",
                "GET /domestic-payment-consents/{ConsentId}", "must", _pis_consent_status("consumed"), why=why)
        if neg:
            add("pis:second-submit", "A second payment on the same consent is refused", "negative", "PIS",
                "POST /domestic-payments", "must", _pis_submit("again"), why=why)
    return cases


# ------------------------------------------------------------------ AIS cases ----
def _consent_body(ctx, **over):
    body = core.account_consent_body(ctx.t)
    body["Data"].update(over)
    return body


def _ais_consent_create():
    def run(ctx):
        body = _consent_body(ctx)
        c = ctx.call("POST", "AIS", "/account-access-consents", token=ctx.cc("AIS"), body=body)
        d = c.data() or {}
        if c.status != 201:
            return judge(False, "must", "HTTP 201", got_ob(c), [c])
        ctx.cache["ais_consent"] = d.get("ConsentId")
        problems = []
        if d.get("Status") != ctx.st["awaiting"]:
            problems.append(f"Status {d.get('Status')!r}, expected {ctx.st['awaiting']!r}")
        if sorted(d.get("Permissions") or []) != sorted(body["Data"]["Permissions"]):
            problems.append("Permissions differ from the request")
        problems += ctx.schema_issues(c)[:3]
        return judge(not problems, "must", f"HTTP 201, Status {ctx.st['awaiting']}, permissions as requested, schema-valid",
                     "; ".join(problems) or f"HTTP 201, ConsentId {d.get('ConsentId')}, Status {d.get('Status')}", [c])
    return run


def _ais_consent_get():
    def run(ctx):
        cid = ctx.cache.get("ais_consent")
        if not cid:
            return skip("No consent was created in the previous case.")
        c = ctx.call("GET", "AIS", f"/account-access-consents/{cid}", token=ctx.cc("AIS"))
        d = c.data() or {}
        if c.status != 200:
            return judge(False, "must", "HTTP 200", got_ob(c), [c])
        problems = ([f"ConsentId {d.get('ConsentId')!r}"] if d.get("ConsentId") != cid else []) + \
                   ([f"Status {d.get('Status')!r}"] if d.get("Status") != ctx.st["awaiting"] else []) + ctx.schema_issues(c)[:3]
        return judge(not problems, "must", f"ConsentId {cid}, Status {ctx.st['awaiting']}, schema-valid",
                     "; ".join(problems) or "matches the created consent", [c])
    return run


def _interaction_id():
    def run(ctx):
        iid = str(uuid.uuid4())
        c = ctx.call("POST", "AIS", "/account-access-consents", token=ctx.cc("AIS"), body=_consent_body(ctx),
                     headers={"x-fapi-interaction-id": iid})
        back = c.resp.headers.get("x-fapi-interaction-id") if c.resp is not None else None
        return judge(back == iid, "must", f"x-fapi-interaction-id: {iid}", f"x-fapi-interaction-id: {back or '(missing)'}", [c])
    return run


def _ais_consent_bad(data_over):
    def run(ctx):
        c = ctx.call("POST", "AIS", "/account-access-consents", token=ctx.cc("AIS"), body=_consent_body(ctx, **data_over))
        return expect_error(c, (400,))
    return run


def _no_token(method, area, rel):
    def run(ctx):
        body = _consent_body(ctx) if area == "AIS" and method == "POST" else (core.payment_consent_body(ctx.t) if method == "POST" else None)
        c = ctx.call(method, area, rel, token=None, body=body, sign=area == "PIS")
        return expect_error(c, (401,), check_body=False)
    return run


def _bad_token(method, area, rel):
    def run(ctx):
        body = _consent_body(ctx) if method == "POST" else None
        c = ctx.call(method, area, rel, token="attestation-invalid-" + uuid.uuid4().hex, body=body)
        return expect_error(c, (401,), check_body=False)
    return run


def _ais_consent_unknown():
    def run(ctx):
        c = ctx.call("GET", "AIS", f"/account-access-consents/{ctx.unknown}", token=ctx.cc("AIS"))
        return expect_error(c, (400, 403, 404))
    return run


def _cc_on_resource():
    def run(ctx):
        c = ctx.call("GET", "AIS", "/accounts", token=ctx.cc("AIS"))
        return expect_error(c, (401, 403), check_body=False)
    return run


def _ais_consent_delete():
    def run(ctx):
        c1 = ctx.call("POST", "AIS", "/account-access-consents", token=ctx.cc("AIS"), body=_consent_body(ctx))
        cid = (c1.data() or {}).get("ConsentId")
        if not cid:
            return skip("A consent could not be created.", [c1])
        c2 = ctx.call("DELETE", "AIS", f"/account-access-consents/{cid}", token=ctx.cc("AIS"))
        if c2.status != 204:
            return judge(False, "must", "HTTP 204", got_ob(c2), [c1, c2])
        c3 = ctx.call("GET", "AIS", f"/account-access-consents/{cid}", token=ctx.cc("AIS"))
        st = (c3.data() or {}).get("Status")
        ok = c3.status in (400, 403, 404) or st in (ctx.st["revoked"], "Revoked", "Rejected", "RJCT", "CANC")
        return judge(ok, "must", f"HTTP 204; afterwards the consent is gone or {ctx.st['revoked']}",
                     f"HTTP 204; then {got_ob(c3)}" + (f", Status {st}" if st else ""), [c2, c3])
    return run


def _full(ctx):
    if not ctx.ais_full:
        raise skip("No authorised account access consent in the test profile (AIS tokens).")
    return ctx.ais_full[-1]


def _accounts(ctx, entry):
    key = ("accounts", entry.get("consent_id") or id(entry))
    if key not in ctx.cache:
        c = ctx.call("GET", "AIS", "/accounts", token=ctx.token(entry))
        ctx.cache[key] = (c, [a.get("AccountId") for a in ((c.data() or {}).get("Account") or []) if a.get("AccountId")])
    return ctx.cache[key]


def _ais_read(rel):
    def run(ctx):
        e = _full(ctx)
        c0, ids = _accounts(ctx, e)
        if rel == "/accounts":
            c = c0
        else:
            if not ids:
                return skip("The consent gives access to no accounts.", [c0])
            c = ctx.call("GET", "AIS", rel.replace("{id}", ids[0]), token=ctx.token(e))
        if c.status != 200:
            return judge(False, "must", "HTTP 200", got_ob(c), [c])
        issues = ctx.schema_issues(c)
        return judge(not issues, "must", f"HTTP 200, valid against the {SPEC_NAME[ctx.version]} schema",
                     f"{len(issues)} schema problem(s): " + "; ".join(issues[:4]) if issues else "HTTP 200, schema-valid", [c])
    return run


def _ais_only_consented():
    def run(ctx):
        e = _full(ctx)
        c, ids = _accounts(ctx, e)
        if c.status != 200:
            return skip(f"Accounts couldn't be read ({got_ob(c)}).", [c])
        # every account listed must be readable with this consent, and its own endpoint must name the same account
        bad = []
        for aid in ids[:6]:
            x = ctx.call("GET", "AIS", f"/accounts/{aid}", token=ctx.token(e))
            got_ids = [a.get("AccountId") for a in ((x.data() or {}).get("Account") or [])]
            if x.status != 200 or got_ids != [aid]:
                bad.append(f"{aid}: {got_ob(x)} {got_ids if x.status == 200 else ''}")
        return judge(not bad and bool(ids), "must", "each listed account readable on its own, nothing else returned",
                     "; ".join(bad) or f"{len(ids)} accounts, each readable and consistent", [c])
    return run


def _ais_window():
    def run(ctx):
        e = _full(ctx)
        c0, ids = _accounts(ctx, e)
        if not ids:
            return skip("No accounts.", [c0])
        now = datetime.now(timezone.utc)
        frm, to = now - timedelta(days=30), now - timedelta(days=7)
        c = ctx.call("GET", "AIS", f"/accounts/{ids[0]}/transactions", token=ctx.token(e),
                     params={"fromBookingDateTime": frm.strftime("%Y-%m-%dT%H:%M:%S"), "toBookingDateTime": to.strftime("%Y-%m-%dT%H:%M:%S")})
        if c.status != 200:
            return Outcome("fail?", "HTTP 200", got_ob(c), [c])
        txs = (c.data() or {}).get("Transaction") or []
        outside = [t.get("BookingDateTime") for t in txs if (d := af._parse_dt(t.get("BookingDateTime"))) and
                   (d.replace(tzinfo=d.tzinfo or timezone.utc) < frm or d.replace(tzinfo=d.tzinfo or timezone.utc) > to)]
        return Outcome("passed" if not outside else "fail?", f"BookingDateTime between {frm:%d %b} and {to:%d %b %Y}",
                       f"{len(txs)} transactions, all inside" if not outside else
                       f"{len(outside)} of {len(txs)} outside, e.g. {', '.join(map(str, outside[:3]))}", [c])
    return run


def _ais_paging():
    def run(ctx):
        e = _full(ctx)
        c0, ids = _accounts(ctx, e)
        if not ids:
            return skip("No accounts.", [c0])
        c = ctx.call("GET", "AIS", f"/accounts/{ids[0]}/transactions", token=ctx.token(e))
        if c.status != 200:
            return skip(f"Transactions couldn't be read ({got_ob(c)}).", [c])
        nxt = ((c.json() or {}).get("Links") or {}).get("Next")
        if not nxt:
            return skip("Only one page of transactions (no Links.Next).", [c])
        seen = {t.get("TransactionId") for t in (c.data() or {}).get("Transaction") or []}
        calls, dups, pages = [c], [], 1
        while nxt and pages < 5:
            r = ctx.session.get(nxt, headers=core.api_headers(ctx.t, ctx.token(e)), timeout=30)
            ctx.calls += 1
            x = Call("GET", nxt, None, {}, None, resp=r)
            calls.append(x)
            if x.status != 200:
                return Outcome("fail?", "Links.Next returns 200", f"page {pages + 1}: {got_ob(x)}", calls)
            for t in (x.data() or {}).get("Transaction") or []:
                if t.get("TransactionId") in seen:
                    dups.append(t.get("TransactionId"))
                seen.add(t.get("TransactionId"))
            nxt = ((x.json() or {}).get("Links") or {}).get("Next")
            pages += 1
        return Outcome("passed" if not dups else "fail?", "every Next page loads; no transaction on two pages",
                       f"{len(dups)} repeated, e.g. {', '.join(map(str, dups[:3]))}" if dups else f"{pages} pages, {len(seen)} distinct transactions", calls)
    return run


def _ais_links():
    def run(ctx):
        c, _ = _accounts(ctx, _full(ctx))
        j = c.json() or {}
        ok = bool((j.get("Links") or {}).get("Self")) and isinstance(j.get("Meta"), dict)
        return Outcome("passed" if ok else "fail?", "Links.Self and Meta present",
                       f"Links.Self {'present' if (j.get('Links') or {}).get('Self') else 'missing'}, Meta {'present' if isinstance(j.get('Meta'), dict) else 'missing'}", [c])
    return run


def _ais_unknown_account():
    def run(ctx):
        e = _full(ctx)
        c = ctx.call("GET", "AIS", f"/accounts/{ctx.unknown}/balances", token=ctx.token(e))
        return expect_error(c, (400, 403, 404))
    return run


def _accept_xml():
    def run(ctx):
        c = ctx.call("GET", "AIS", "/accounts", token=ctx.token(_full(ctx)), headers={"Accept": "application/xml"})
        return Outcome("passed" if c.status == 406 else "info", "HTTP 406", got_ob(c), [c])
    return run


def _limited_entry(ctx):
    if not ctx.ais_limited:
        raise skip("No consent with purpose “Functional: limited permissions” (Test profile → AIS tokens).")
    return ctx.ais_limited[-1]


def _limited(rel):
    def run(ctx):
        e = _limited_entry(ctx)
        c0, ids = _accounts(ctx, e)
        if not ids:
            return skip(f"The limited consent shows no accounts ({got_ob(c0)}).", [c0])
        c = ctx.call("GET", "AIS", rel.replace("{id}", ids[0]), token=ctx.token(e))
        return expect_error(c, (403,), check_body=False)
    return run


def _limited_basic():
    def run(ctx):
        e = _limited_entry(ctx)
        c, ids = _accounts(ctx, e)
        if c.status != 200:
            return judge(False, "must", "HTTP 200", got_ob(c), [c])
        leaked = [a.get("AccountId") for a in (c.data() or {}).get("Account") or [] if a.get("Account")]
        return judge(not leaked, "must", "accounts without the Account (identification) block",
                     f"identification returned for {', '.join(map(str, leaked[:4]))}" if leaked else f"{len(ids)} accounts, no identification", [c])
    return run


def _revoked():
    def run(ctx):
        if not ctx.ais_revoke:
            return skip("No consent with purpose “Functional: to revoke” (Test profile → AIS tokens).")
        e = ctx.ais_revoke[-1]
        before = ctx.call("GET", "AIS", "/accounts", token=ctx.token(e))
        d = ctx.call("DELETE", "AIS", f"/account-access-consents/{e['consent_id']}", token=ctx.cc("AIS"))
        ctx.used.append(("ais", e["consent_id"]))
        if d.status != 204:
            return judge(False, "must", "the consent is deleted (204)", got_ob(d), [before, d])
        after = ctx.call("GET", "AIS", "/accounts", token=ctx.token(e))
        ok = after.status in (401, 403)
        return judge(ok, "must", "before: 200; after deleting the consent: 401 or 403",
                     f"before: {got_ob(before)}; after: {got_ob(after)}", [before, d, after])
    return run


# ------------------------------------------------------------------ PIS cases ----
def _pis_consent_create():
    def run(ctx):
        body = core.payment_consent_body(ctx.t)
        c = ctx.call("POST", "PIS", "/domestic-payment-consents", token=ctx.cc("PIS"), body=body, sign=True)
        if c.status != 201:
            return judge(False, "must", "HTTP 201", got_ob(c), [c])
        d = c.data() or {}
        ini, want = d.get("Initiation") or {}, body["Data"]["Initiation"]
        problems = ([f"Status {d.get('Status')!r}, expected {ctx.st['awaiting']!r}"] if d.get("Status") != ctx.st["awaiting"] else [])
        if (ini.get("InstructedAmount") or {}) != want["InstructedAmount"]:
            problems.append(f"InstructedAmount {ini.get('InstructedAmount')} instead of {want['InstructedAmount']}")
        if (ini.get("CreditorAccount") or {}).get("Identification") != want["CreditorAccount"].get("Identification"):
            problems.append("CreditorAccount differs from the request")
        problems += ctx.schema_issues(c)[:3]
        return judge(not problems, "must", f"HTTP 201, Status {ctx.st['awaiting']}, initiation as requested, schema-valid",
                     "; ".join(problems) or f"HTTP 201, ConsentId {d.get('ConsentId')}", [c])
    return run


def _pis_idempotent(same):
    def run(ctx):
        body = core.payment_consent_body(ctx.t)
        key = uuid.uuid4().hex
        c1 = ctx.call("POST", "PIS", "/domestic-payment-consents", token=ctx.cc("PIS"), body=body, sign=True,
                      headers={"x-idempotency-key": key})
        if c1.status != 201:
            return skip(f"The first request didn't create a consent ({got_ob(c1)}).", [c1])
        body2 = body if same else copy.deepcopy(body)
        if not same:
            body2["Data"]["Initiation"]["InstructedAmount"]["Amount"] = "2.22"
        c2 = ctx.call("POST", "PIS", "/domestic-payment-consents", token=ctx.cc("PIS"), body=body2, sign=True,
                      headers={"x-idempotency-key": key})
        id1, id2 = (c1.data() or {}).get("ConsentId"), (c2.data() or {}).get("ConsentId")
        if same:
            ok = c2.status in (200, 201) and id1 == id2
            return judge(ok, "must", f"the same ConsentId ({id1})", f"{got_ob(c2)}, ConsentId {id2}", [c1, c2])
        ok = c2.status == 400 or (c2.status in (200, 201) and id2 == id1 and (c2.data() or {}).get("Initiation", {}).get("InstructedAmount", {}).get("Amount") != "2.22")
        return Outcome("passed" if ok else "fail?", "HTTP 400 (or the original consent, unchanged)",
                       f"{got_ob(c2)}" + (f", ConsentId {id2}" + (" (a new consent)" if id2 != id1 else "") if id2 else ""), [c1, c2])
    return run


def _pis_consent_bad(drop_header=None, mutate=None, tamper=False):
    def run(ctx):
        body = core.payment_consent_body(ctx.t)
        if mutate:
            mutate(body["Data"])
        headers = {}
        if tamper:
            other = core.body_bytes({**body, "Risk": {"PaymentContextCode": "Other"}})
            headers["x-jws-signature"] = core.jws_signature(ctx.t, other)
        c = ctx.call("POST", "PIS", "/domestic-payment-consents", token=ctx.cc("PIS"), body=body, sign=not tamper,
                     headers=headers, drop=[drop_header] if drop_header else ())
        return expect_error(c, (400,) if not tamper else (400, 401, 403))
    return run


def _pis_entry(ctx):
    if not ctx.pis_func:
        raise skip("No authorised domestic payment consent with purpose “Functional tests” (Test profile → PIS tokens).")
    return ctx.pis_func[-1]


def _pis_consent_status(which):
    def run(ctx):
        e = _pis_entry(ctx)
        c = ctx.call("GET", "PIS", f"/domestic-payment-consents/{e['consent_id']}", token=ctx.cc("PIS"))
        st = (c.data() or {}).get("Status")
        if which == "consumed" and not ctx.cache.get("payment_id"):
            return skip("No payment was submitted in this run.", [c])
        want = ctx.st[which]
        issues = ctx.schema_issues(c) if c.status == 200 else []
        return judge(c.status == 200 and st == want and not issues, "must", f"HTTP 200, Status {want}",
                     f"{got_ob(c)}, Status {st!r}" + (f"; schema: {'; '.join(issues[:2])}" if issues else ""), [c])
    return run


def _submission(ctx, e, amount=None):
    ini = copy.deepcopy(e.get("initiation") or {})
    if amount:
        ini.setdefault("InstructedAmount", {})["Amount"] = amount
    return {"Data": {"ConsentId": e["consent_id"], "Initiation": ini}, "Risk": e.get("risk") or {}}


def _pis_submit(how):
    def run(ctx):
        e = _pis_entry(ctx)
        if not e.get("initiation"):
            consent = ctx.call("GET", "PIS", f"/domestic-payment-consents/{e['consent_id']}", token=ctx.cc("PIS"))
            initiation = (consent.data() or {}).get("Initiation")
            if consent.status != 200 or not isinstance(initiation, dict) or not initiation:
                return skip("Could not read the original payment initiation from the consent.", [consent])
            payload = consent.json()
            e.update(initiation=initiation, risk=payload.get("Risk") or {})
        tok = ctx.token(e)
        if how == "mismatch":
            amt = e["initiation"].get("InstructedAmount", {}).get("Amount", "1.00")
            c = ctx.call("POST", "PIS", "/domestic-payments", token=tok, body=_submission(ctx, e, amount="999.99" if amt != "999.99" else "1.11"), sign=True)
            return expect_error(c, (400, 403))
        if how == "ok":
            key = uuid.uuid4().hex
            body = _submission(ctx, e)
            c = ctx.call("POST", "PIS", "/domestic-payments", token=tok, body=body, sign=True, headers={"x-idempotency-key": key})
            ctx.used.append(("pis", e["consent_id"]))
            d = c.data() or {}
            if c.status != 201:
                return judge(False, "must", "HTTP 201", got_ob(c), [c])
            ctx.cache.update(payment_id=d.get("DomesticPaymentId"), submit_key=key, submit_body=body)
            problems = ([] if d.get("DomesticPaymentId") else ["no DomesticPaymentId"]) + \
                       ([f"ConsentId {d.get('ConsentId')!r}"] if d.get("ConsentId") != e["consent_id"] else []) + ctx.schema_issues(c)[:3]
            return judge(not problems, "must", "HTTP 201, DomesticPaymentId, same ConsentId, schema-valid",
                         "; ".join(problems) or f"HTTP 201, DomesticPaymentId {d.get('DomesticPaymentId')}, Status {d.get('Status')}", [c])
        if not ctx.cache.get("payment_id"):
            return skip("No payment was submitted in this run.")
        if how == "replay":
            c = ctx.call("POST", "PIS", "/domestic-payments", token=tok, body=ctx.cache["submit_body"], sign=True,
                         headers={"x-idempotency-key": ctx.cache["submit_key"]})
            pid = (c.data() or {}).get("DomesticPaymentId")
            return Outcome("passed" if c.status in (200, 201) and pid == ctx.cache["payment_id"] else "fail?",
                           f"the same DomesticPaymentId ({ctx.cache['payment_id']})", f"{got_ob(c)}, DomesticPaymentId {pid}", [c])
        c = ctx.call("POST", "PIS", "/domestic-payments", token=tok, body=_submission(ctx, e), sign=True)
        return expect_error(c, (400, 401, 403))
    return run


def _pis_get():
    def run(ctx):
        e = _pis_entry(ctx)
        pid = ctx.cache.get("payment_id")
        if not pid:
            return skip("No payment was submitted in this run.")
        c = ctx.call("GET", "PIS", f"/domestic-payments/{pid}", token=ctx.cc("PIS"))
        d = c.data() or {}
        if c.status != 200:
            return judge(False, "must", "HTTP 200", got_ob(c), [c])
        problems = ([f"DomesticPaymentId {d.get('DomesticPaymentId')!r}"] if d.get("DomesticPaymentId") != pid else []) + \
                   ([f"ConsentId {d.get('ConsentId')!r}"] if d.get("ConsentId") != e["consent_id"] else []) + ctx.schema_issues(c)[:3]
        return judge(not problems, "must", "HTTP 200, same payment and consent, schema-valid",
                     "; ".join(problems) or f"HTTP 200, Status {d.get('Status')}", [c])
    return run


# --------------------------------------------------------------------- runner ----
class E2ERun(af.FunctionalRun):
    scope = "E2E"

    def __init__(self, run, pid, areas, options):
        ctx = Ctx(run, pid, areas, options)
        super().__init__(run, areas, [], options, ctx=ctx, cases=catalogue(ctx))
        self.standard = SPEC_NAME[ctx.version]

    def specs(self):
        return {a: attest_schema.spec_source(self.version, a) for a in self.ctx.areas}

    def after(self):
        """Single-use consents (revoked, payment submitted) are marked as used, so the next run asks for new ones."""
        used = set(self.ctx.used)
        if not used:
            return

        def put(s):
            for area, consent_id in used:
                core.mark_consent_used(s, self.ctx.pid, area, consent_id)
        core.update_tokens(put)


def needs(run, requirements):
    """What the profile still needs for the consent-backed cases: list of (purpose, text)."""
    store = core.tenant_tokens(run["_id"])
    entries = {area: core.functional_entries(run, area, store[area.lower()]) for area in ("AIS", "PIS")}
    return [(r["area"], r["label"]) for r in requirements if r["functional"] and not any(
        (e.get("role") or "load") == r["role"]
        and (not r["ptype"] or e.get("ptype", "domestic") == r["ptype"])
        for e in entries[r["area"]])]
