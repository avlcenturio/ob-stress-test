"""Integration mode: tests the financial institution's side of its integration with the platform in scope.

For Ozone, that is the bank's Ozone Connect implementation. The tool calls it the way the Ozone platform does:
  - authentication as configured on the platform: none, JWT auth (a signed JWT in Authorization, optional
    x-cert-dn), or an OAuth2 client-credentials token (client_secret_basic, private_key_jwt or tls_client_auth);
    mTLS with the client certificate chosen for Ozone Connect; custom headers (e.g. an API key) on every call;
  - the o3-* context headers Ozone sends (provider, calling TPP, API URI and operation, consent, interaction IDs,
    the PSU's identifiers Base64-encoded as JSON);
  - payments wrapped the way Ozone forwards them (paymentType, the TPP's original request and headers, the TPP).
No consents are needed: the context comes from the test profile's test data.
"""
import base64
import json
import random
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests

import ob_core as core

# Ozone Connect specifications (vendored in specs/ozone-connect/obie; see specs/README.md)
OC_SPECS = {
    "AIS": {"file": "specs/ozone-connect/obie/oc-obie-api-spec-ais-2025.50.yaml", "release": "2025.50",
            "title": "Ozone Connect · UK OBIE account information"},
    "PIS": {"file": "specs/ozone-connect/obie/oc-obie-api-spec-pis-2025.29.0.yaml", "release": "2025.29.0",
            "title": "Ozone Connect · UK OBIE payment initiation"},
}
def obie_version(t):
    """The UK Open Banking version the bank implements (tenant profile, Supported APIs): "3.1" or "4.0"."""
    return "4.0" if str(t.get("version") or "").startswith("4") else "3.1"


def obie_uri(t, area):
    """What the TPP called, as Ozone passes it in o3-api-uri: the version is only visible here."""
    return f"/open-banking/v{obie_version(t)}/{'aisp' if area == 'AIS' else 'pisp'}"


OBIE_URI = {"AIS": "/open-banking/v3.1/aisp", "PIS": "/open-banking/v3.1/pisp"}   # kept for older callers


def base_paths(t):
    norm = lambda p: ("/" + p.strip("/")) if (p or "").strip("/") else ""
    return {"AIS": norm(t.get("oc_ais_path")), "PIS": norm(t.get("oc_pis_path"))}


def custom_headers(t):
    out = {}
    for line in (t.get("oc_headers") or "").splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


class OcAuth:
    """The Authorization header (and extras) for Ozone Connect calls, per the tenant's configuration."""

    def __init__(self, t):
        self.t = t
        self.kind = t.get("oc_auth") or "None"
        self._token, self._lock = None, threading.Lock()
        self.cert = core.oc_client_cert(t)        # the client certificate chosen on the Integration step
        self.verify = core.oc_verify(t)            # the Ozone Connect server's TLS check

    def _key(self):
        p = core.fpath(self.t.get("oc_jwt_key"))
        with open(p, "rb") as fh:
            return fh.read()

    def _jwt(self, overrides=None, key=None):
        import jwt
        t, now = self.t, int(time.time())
        alg = t.get("oc_jwt_alg") or "PS256"
        claims = {**json.loads(t.get("oc_jwt_claims") or "{}"), "iss": t.get("oc_jwt_iss", ""),
                  "sub": t.get("oc_jwt_sub", ""), "aud": t.get("oc_jwt_aud", ""),
                  "exp": now + int(float(t.get("oc_jwt_validity") or 10)), "iat": now, "nbf": now,
                  "jti": str(uuid.uuid4())}
        claims.update(overrides or {})
        headers = {"typ": "JOSE", "cty": "json"}
        if t.get("oc_jwt_kid"):
            headers["kid"] = t["oc_jwt_kid"]
        if alg == "none":
            return jwt.encode(claims, None, algorithm="none", headers=headers)
        if key is None:
            key = (t.get("oc_jwt_secret") or "").encode() if alg == "HS256" else self._key()
        return jwt.encode(claims, key, algorithm=alg, headers=headers)

    def _token_endpoint(self):
        url = self.t.get("oc_token_url") or ""
        if url.rstrip("/").endswith("openid-configuration"):
            r = requests.get(url, cert=self.cert, verify=self.verify, timeout=20)
            r.raise_for_status()
            return r.json()["token_endpoint"]
        return url

    def _client_credentials(self):
        import jwt
        t = self.t
        with self._lock:
            if self._token and self._token[1] - 30 > time.time():
                return self._token[0]
            endpoint = self._token_endpoint()
            data, auth = {"grant_type": "client_credentials"}, None
            if t.get("oc_scope"):
                data["scope"] = t["oc_scope"]
            method = t.get("oc_token_auth") or "client_secret_basic"
            if method == "client_secret_basic":
                auth = (t.get("oc_client_id", ""), t.get("oc_client_secret", ""))
            else:
                data["client_id"] = t.get("oc_client_id", "")
            if method == "private_key_jwt":
                now = int(time.time())
                data["client_assertion_type"] = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
                data["client_assertion"] = jwt.encode(
                    {"iss": t.get("oc_client_id"), "sub": t.get("oc_client_id"), "aud": endpoint, "iat": now,
                     "exp": now + 300, "jti": str(uuid.uuid4())}, self._key(), algorithm=t.get("oc_jwt_alg") or "PS256",
                    headers={"kid": t.get("oc_jwt_kid", "")} if t.get("oc_jwt_kid") else None)
            r = requests.post(endpoint, data=data, auth=auth, cert=self.cert, verify=self.verify, timeout=30,
                              headers={"Accept": "application/json"})
            if r.status_code != 200:
                raise core.FlowError(f"Ozone Connect token endpoint returned {r.status_code}: {r.text[:200]}")
            body = r.json()
            self._token = (body["access_token"], time.time() + int(body.get("expires_in", 300)))
            return self._token[0]

    def headers(self):
        h = custom_headers(self.t)
        if self.kind == "JWT auth":
            h["Authorization"] = f"Bearer {self._jwt()}"
            if self.t.get("oc_cert_dn"):
                h["x-cert-dn"] = self.t["oc_cert_dn"]
        elif self.kind == "OAuth2 client credentials":
            h["Authorization"] = f"Bearer {self._client_credentials()}"
        return h


class Runtime:
    """Everything a run in Integration mode needs: auth, headers, test data and the per-endpoint calls."""

    def __init__(self, run):
        self.t = run
        self.host = (run.get("oc_base_uri") or "").rstrip("/")
        self.paths = base_paths(run)
        self.auth = OcAuth(run)
        self.accounts = core.oc_account_ids(run)
        self.psu = base64.b64encode(json.dumps(json.loads(run.get("oc_psu") or "{}"), separators=(",", ":"))
                                    .encode()).decode()
        self.ids = {"transactions": {}, "statements": {}, "payments": []}
        self.version = obie_version(run)

    # ---------------------------------------------------------------- headers ----
    def o3_headers(self, method, area, obie_path):
        t, iid = self.t, str(uuid.uuid4())
        h = {"o3-aspsp-id": t.get("oc_aspsp_id", ""), "o3-provider-id": t.get("oc_aspsp_id", ""),
             "o3-caller-org-id": t.get("oc_org_id", ""), "o3-caller-client-id": t.get("oc_client_id_tpp", ""),
             "o3-caller-software-statement-id": t.get("oc_ss_id", ""),
             "o3-api-uri": obie_uri(t, area) + obie_path, "o3-api-operation": f"{method} {obie_path.split('?')[0]}",
             "o3-consent-id": t.get("oc_consent_id") or f"attest-{uuid.uuid4().hex[:12]}",
             "o3-caller-interaction-id": iid, "o3-ozone-interaction-id": iid, "o3-psu-identifier": self.psu,
             "operation": f"{method} {obie_path.split('?')[0]}", "Accept": "application/json"}
        if t.get("oc_api_version"):
            h["o3-caller-api-version"] = t["oc_api_version"]
        return {**h, **self.auth.headers()}

    # ------------------------------------------------------------------ calls ----
    def call(self, user, method, area, rel, name, params=None, body=None, expect=(200,), obie_path=None):
        if method not in ("GET", "HEAD", "OPTIONS"):
            user.wait_for_measurement()
        headers = self.o3_headers(method, area, obie_path or rel)
        data = None
        if body is not None:
            data = core.body_bytes(body)
            headers["Content-Type"] = "application/json"
        with user.client.request(method, self.paths[area] + rel, params=params, data=data, headers=headers,
                                 name=name, catch_response=True) as r:
            if r.status_code not in expect:
                r.failure(f"{r.status_code}: {r.text[:300]}")
                return None
            if not r.content:
                return {}
            try:
                return r.json()
            except ValueError:
                r.failure("Response is not JSON")
                return None

    def account(self):
        return random.choice(self.accounts)

    def initiation(self, amount=None):
        t, v4 = self.t, self.version == "4.0"
        ini = {"InstructionIdentification": f"ATT{uuid.uuid4().hex[:20]}", "EndToEndIdentification": f"E2E{uuid.uuid4().hex[:20]}",
               "InstructedAmount": {"Amount": amount or t.get("oc_amount") or "1.00", "Currency": t.get("oc_currency") or "GBP"},
               "DebtorAccount": {"SchemeName": "UK.OBIE.SortCodeAccountNumber",
                                 "Identification": t.get("oc_debtor_account") or self.accounts[0]},
               "CreditorAccount": {"SchemeName": t.get("oc_creditor_scheme") or "UK.OBIE.SortCodeAccountNumber",
                                   "Identification": t.get("oc_creditor_id") or "",
                                   "Name": t.get("oc_creditor_name") or "Attestation Payee"}}
        # v4.0: RemittanceInformation.Unstructured is an array and Reference moved under Structured/Reference
        ini["RemittanceInformation"] = ({"Unstructured": ["Ozone Attestation"]} if v4
                                        else {"Reference": "ATTESTATION", "Unstructured": "Ozone Attestation"})
        return ini

    def risk(self):
        return {"PaymentContextCode": "TransferToThirdParty" if self.version == "4.0" else "PartyToParty"}

    def tpp(self):
        t = self.t
        return {"clientId": t.get("oc_client_id_tpp", ""), "orgId": t.get("oc_org_id", ""),
                "softwareStatementId": t.get("oc_ss_id", ""), "directoryRecord": ""}

    def payment_body(self, initiation=None, consent_id=None):
        t = self.t
        return {"requestUrl": f"https://ozone.invalid{obie_uri(t, 'PIS')}/domestic-payments", "paymentType": "domestic-payment",
                "request": {"Data": {"ConsentId": consent_id or t.get("oc_consent_id") or f"pdc-attest-{uuid.uuid4().hex[:12]}",
                                     "Initiation": initiation or self.initiation()}, "Risk": self.risk()},
                "requestHeaders": {"x-fapi-interaction-id": str(uuid.uuid4()), "x-idempotency-key": uuid.uuid4().hex,
                                   "content-type": "application/json"},
                "tpp": self.tpp()}

    def consent_body(self, initiation=None, consent_id=None):
        """POST /payment-consent/action/validate: the consent as Consent Manager holds it (ConsentGetResponse)."""
        t, cid = self.t, consent_id or f"pdc-attest-{uuid.uuid4().hex[:12]}"
        ini = initiation or self.initiation()
        req = {"Data": {"Initiation": ini}, "Risk": self.risk()}
        return {"id": cid, "consentType": "domestic-payment-consents", "request": req,
                "requestHeaders": {"x-fapi-interaction-id": str(uuid.uuid4()), "x-idempotency-key": uuid.uuid4().hex,
                                   "content-type": "application/json"},
                "consentBody": {"Data": {"ConsentId": cid, "Status": "AWAU" if self.version == "4.0" else "AwaitingAuthorisation",
                                         "CreationDateTime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                                         "Initiation": ini}, "Risk": self.risk()},
                "tpp": self.tpp()}

    def tasks(self, role, eps, weights):
        """Locust task functions for the ticked Ozone Connect endpoints of one area, by weight."""
        days = int(float(self.t.get("oc_tx_days") or 90))
        window = lambda: {"fromBookingDateTime": (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "toBookingDateTime": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        ids = self.ids

        def per_account(kind, params=None):
            def task(user):
                acc = self.account()
                self.call(user, "GET", "AIS", f"/accounts/{acc}/{kind}", f"GET /accounts/[id]/{kind}",
                          params=params() if callable(params) else params, obie_path=f"/accounts/{acc}/{kind}")
            return task

        def accounts(user):
            self.call(user, "GET", "AIS", "/accounts", "GET /accounts", params={"accountIds": ",".join(self.accounts)})

        def account(user):
            acc = self.account()
            self.call(user, "GET", "AIS", f"/accounts/{acc}", "GET /accounts/[id]", obie_path=f"/accounts/{acc}")

        def transactions(user):
            acc = self.account()
            res = self.call(user, "GET", "AIS", f"/accounts/{acc}/transactions", "GET /accounts/[id]/transactions",
                            params=window(), obie_path=f"/accounts/{acc}/transactions")
            pages = ((res or {}).get("meta") or {}).get("totalPages") or 1
            found = [x.get("transactionId") for x in (res or {}).get("data") or [] if x.get("transactionId")]
            if found:
                ids["transactions"][acc] = found[:20]
            if pages and int(pages) > 1:   # paging: one later page as well
                p = random.randint(2, int(pages))
                self.call(user, "GET", "AIS", f"/accounts/{acc}/transactions", "GET /accounts/[id]/transactions?page",
                          params={**window(), "page": p}, obie_path=f"/accounts/{acc}/transactions")

        def transaction(user):
            known = [(a, x) for a, xs in ids["transactions"].items() for x in xs]
            if not known:
                return transactions(user)
            acc, tid = random.choice(known)
            self.call(user, "GET", "AIS", f"/accounts/{acc}/transactions/{tid}", "GET /accounts/[id]/transactions/[id]",
                      obie_path=f"/accounts/{acc}/transactions/{tid}")

        def statements(user):
            acc = self.account()
            res = self.call(user, "GET", "AIS", f"/accounts/{acc}/statements", "GET /accounts/[id]/statements",
                            obie_path=f"/accounts/{acc}/statements")
            found = [x.get("statementId") for x in (res or {}).get("data") or [] if x.get("statementId")]
            if found:
                ids["statements"][acc] = found[:12]

        def statement(user, sub=""):
            known = [(a, x) for a, xs in ids["statements"].items() for x in xs]
            if not known:
                return statements(user)
            acc, sid = random.choice(known)
            self.call(user, "GET", "AIS", f"/accounts/{acc}/statements/{sid}{sub}",
                      f"GET /accounts/[id]/statements/[id]{sub}", obie_path=f"/accounts/{acc}/statements/{sid}{sub}")

        def bulk(kind, params=None):
            def task(user):
                self.call(user, "GET", "AIS", f"/{kind}", f"GET /{kind}", params=params() if callable(params) else params)
            return task

        def payment(user):
            res = self.call(user, "POST", "PIS", "/payments", "POST /payments", body=self.payment_body(),
                            expect=(200, 201), obie_path="/domestic-payments")
            pid = ((res or {}).get("data") or {}).get("id")
            if pid:
                ids["payments"].append(pid)
                del ids["payments"][:-200]

        def payment_get(user, sub=""):
            if not ids["payments"]:
                return payment(user)
            pid = random.choice(ids["payments"])
            self.call(user, "GET", "PIS", f"/payments/{pid}{sub}", f"GET /payments/[id]{sub}",
                      obie_path=f"/domestic-payments/{pid}" + ("/payment-details" if sub else ""))

        def consent_validate(user):
            self.call(user, "POST", "PIS", "/payment-consent/action/validate", "POST /payment-consent/action/validate",
                      body=self.consent_body(),
                      expect=(200, 201, 204), obie_path="/domestic-payment-consents")

        fns = {"oc-accounts": accounts, "oc-account": account, "oc-transactions": transactions,
               "oc-transaction": transaction, "oc-statements": statements, "oc-statement": statement,
               "oc-statement-transactions": lambda u: statement(u, "/transactions"),
               "oc-payment": payment, "oc-payment-get": payment_get,
               "oc-payment-details": lambda u: payment_get(u, "/details"), "oc-consent-validate": consent_validate}
        for k in ("balances", "beneficiaries", "direct-debits", "standing-orders", "scheduled-payments", "offers", "customer"):
            fns[f"oc-{k}"] = per_account(k)
        for k in ("balances", "beneficiaries", "direct-debits", "standing-orders", "scheduled-payments", "offers"):
            fns[f"oc-bulk-{k}"] = bulk(k)
        fns["oc-bulk-transactions"] = bulk("transactions", window)
        fns["oc-customer-all"] = bulk("customer")
        fns["oc-products"] = bulk("products")
        out = []
        for e in core.ENDPOINTS[role]:
            if e.get("mode") == "Integration" and e["key"] in eps and e["key"] in fns:
                out += [fns[e["key"]]] * int((weights or {}).get(e["key"], e["weight"]))
        return out


def schema_checker(run, areas):
    import attest_schema
    t = run
    paths = base_paths(t)
    specs = {a: {**OC_SPECS[a], "url": ""} for a in areas}
    return attest_schema.SchemaChecker.for_specs(specs, {a: paths[a] for a in areas},
                                                 standard="Ozone Connect (UK OBIE)")


def test_connection(t):
    """Reach the bank's Ozone Connect: TLS, authentication and a first call."""
    out = []
    try:
        auth = OcAuth(t)
        h = auth.headers()
        out.append((True, f"Ozone Connect authentication: {auth.kind}" + (" · Authorization header built" if "Authorization" in h else "")
                    + (" · client certificate presented" if auth.cert else " · no client certificate")))
    except Exception as e:  # noqa: BLE001
        return [(False, f"Authentication could not be set up: {e}")]
    rt_headers = {"o3-aspsp-id": t.get("oc_aspsp_id", ""), "o3-api-uri": obie_uri(t, "AIS") + "/accounts",
                  "o3-api-operation": "GET /accounts", "o3-ozone-interaction-id": str(uuid.uuid4()),
                  "o3-psu-identifier": base64.b64encode(b'{"userId":"connection-test"}').decode(), **h}
    url = (t.get("oc_base_uri") or "").rstrip("/") + base_paths(t)["AIS"] + "/accounts"
    try:
        r = requests.get(url, params={"accountIds": "connection-test"}, headers=rt_headers, cert=auth.cert,
                         verify=auth.verify, timeout=20)
        if r.status_code in (401, 403):
            out.append((False, f"Ozone Connect reached ({url}) but it refused the authentication: HTTP {r.status_code}"))
        else:
            out.append((True, f"Ozone Connect reached: GET {url} returned HTTP {r.status_code}"
                              + (" (expected for a test customer that doesn't exist)" if r.status_code in (400, 404) else "")))
    except requests.exceptions.SSLError as e:
        out.append((False, f"TLS problem reaching Ozone Connect: {str(e)[:200]}. Check TLS certificate verification under Ozone Connect certificates."))
    except requests.RequestException as e:
        out.append((False, f"Ozone Connect not reachable at {url}: {str(e)[:200]}"))
    for line in core.other_urls(t):
        try:
            r = requests.get(line["url"], timeout=10, verify=auth.verify)
            out.append((True, f"{line['label']}: {line['url']} answered HTTP {r.status_code}"))
        except requests.RequestException as e:
            out.append((False, f"{line['label']}: {line['url']} not reachable ({str(e)[:120]})"))
    return out
