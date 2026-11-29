"""FAPI security conformance (E2E): the financial institution's authorisation server and APIs against
FAPI 1.0 Advanced (Final), with the UK Open Banking profile on top. Modelled on the OpenID Foundation conformance
suite's "FAPI1-Advanced-Final" test plan with fapi_profile "openbanking_uk".

  Discovery       the published OpenID configuration: algorithms, response types, client authentication,
                  certificate-bound tokens, UK acr values; TLS version and cipher suites.
  Authorisation   signed request objects with one thing wrong at a time (signature, algorithm, exp, nbf, aud,
                  redirect_uri, response_type, nonce, scope, openbanking_intent_id, client_id): each must be refused.
                  Judged through Ozone headless (Heimdall GET /auth) when the tenant has it; otherwise only an
                  immediate refusal can be seen, and the rest is skipped.
  Code flow       with Ozone headless: a full authorisation, the ID token (signature, iss, aud, nonce, s_hash,
                  c_hash, openbanking_intent_id, acr), the token response, code reuse and a wrong redirect_uri.
  Token endpoint  client authentication required; unsupported grant types refused.
  Resource server x-fapi-interaction-id played back or generated, x-fapi-auth-date and customer IP accepted,
                  tokens refused in the query string and without the client certificate, JSON content type.

A failed MUST fails the test; SHOULD is a warning; MAY is reported only.
"""
import base64
import hashlib
import json
import secrets
import socket
import ssl
import time
import urllib.parse
import uuid

import requests

import attest_e2e
import attest_functional as af
import ob_core as core
from attest_functional import Case, Outcome, judge, skip

STANDARD = "FAPI 1.0 Advanced (Final) · UK Open Banking profile"
P1, P2, UK = "FAPI 1.0 Part 1", "FAPI 1.0 Part 2", "UK OB security profile"
UK_ACR = ("urn:openbanking:psd2:sca", "urn:openbanking:psd2:ca")
FAPI_ALGS = ("PS256", "ES256")
FAPI_TLS12_CIPHERS = {"ECDHE-RSA-AES128-GCM-SHA256", "ECDHE-RSA-AES256-GCM-SHA384", "DHE-RSA-AES128-GCM-SHA256",
                      "DHE-RSA-AES256-GCM-SHA384"}
DROP = object()   # claim to remove from the request object


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def half_hash(value):
    return _b64(hashlib.sha256(value.encode()).digest()[:16])


class Ctx(attest_e2e.Ctx):
    """The E2E context plus what FAPI needs: discovery, request objects, headless authorisation."""

    def __init__(self, run, pid, areas, options):
        super().__init__(run, pid, areas, options)
        self.headless = core.headless(run)
        self.issuer = run.get("issuer") or ""
        self.redirect = run.get("redirect_uri") or ""
        self.client_id = run.get("client_id") or ""

    # ------------------------------------------------------------ discovery ----
    def discovery(self):
        if "disc" not in self.cache:
            url = self.t.get("well_known") or (self.issuer.rstrip("/") + "/.well-known/openid-configuration" if self.issuer else "")
            if not url:
                self.cache["disc"] = (None, None)
            else:
                c = af.Call("GET", url, None, {"Accept": "application/json"}, None)
                try:
                    r = requests.get(url, timeout=20, verify=self.auth.verify)
                    c = af.Call("GET", url, None, {"Accept": "application/json"}, None, resp=r)
                except requests.RequestException as e:
                    c = af.Call("GET", url, None, {}, None, error=e)
                j = c.json() if c.resp is not None else None
                self.cache["disc"] = (j if isinstance(j, dict) else None, c)
            self.calls += 1
        return self.cache["disc"]

    # ------------------------------------------------------- request objects ----
    def consent(self, fresh=False):
        """An AIS consent (created with a client-credentials token) for authorisation requests."""
        if fresh or "consent" not in self.cache:
            c = self.call("POST", "AIS", "/account-access-consents", token=self.cc("AIS"),
                          body=core.account_consent_body(self.t))
            cid = (c.data() or {}).get("ConsentId")
            if not cid:
                raise skip("An account access consent could not be created for the authorisation request.", [c])
            if fresh:
                return cid
            self.cache["consent"] = cid
        return self.cache["consent"]

    def request(self, consent_id, claims=None, alg="PS256", key=None, query=None, kid=None):
        """Query parameters of an authorisation request: a signed request object plus the same values outside it.
        claims: overrides (DROP removes a claim); query: overrides of the outer parameters (DROP removes)."""
        import jwt
        state, nonce, now = secrets.token_urlsafe(16), secrets.token_urlsafe(16), int(time.time())
        intent = {"openbanking_intent_id": {"value": consent_id, "essential": True}}
        acr = {"essential": True, "values": list(UK_ACR)}
        body = {"iss": self.client_id, "aud": self.issuer, "client_id": self.client_id, "response_type": "code id_token",
                "redirect_uri": self.redirect, "scope": "openid accounts", "state": state, "nonce": nonce,
                "max_age": 86400, "iat": now, "nbf": now, "exp": now + 300, "jti": str(uuid.uuid4()),
                "claims": {"userinfo": intent, "id_token": {**intent, "acr": acr}}}
        for k, v in (claims or {}).items():
            if k == "intent":
                for part in ("userinfo", "id_token"):
                    if v is DROP:
                        body["claims"][part].pop("openbanking_intent_id", None)
                    else:
                        body["claims"][part]["openbanking_intent_id"] = {"value": v, "essential": True}
            elif v is DROP:
                body.pop(k, None)
            else:
                body[k] = v
        if alg == "none":
            request = jwt.encode(body, None, algorithm="none")
        else:
            if key is None:
                path = core.fpath(self.t.get("signing_key"))
                if not path:
                    raise skip("The tenant profile has no signing key (Certificates), so request objects can't be signed.")
                with open(path, "rb") as fh:
                    key = fh.read()
            request = jwt.encode(body, key, algorithm=alg, headers={"kid": kid or self.t.get("signing_kid", ""), "typ": "JWT"})
        q = {"client_id": self.client_id, "response_type": "code id_token", "scope": "openid accounts",
             "redirect_uri": self.redirect, "state": state, "nonce": nonce, "request": request}
        for k, v in (query or {}).items():
            if v is DROP:
                q.pop(k, None)
            else:
                q[k] = v
        return q, {"state": state, "nonce": nonce, "consent_id": consent_id}

    # ---------------------------------------------------------------- probe ----
    def probe(self, q):
        """Send an authorisation request and classify the answer:
        accepted | refused_redirect (error sent to the redirect URI) | refused (error, no redirect) | unclear."""
        qs = urllib.parse.urlencode(q, quote_via=urllib.parse.quote)
        self.calls += 1
        if self.headless:
            url = self.t["hh_url"].rstrip("/") + "/auth?" + qs
            r = core._hh_call(self.t, "GET", url)
            c = af.Call("GET", url.split("?")[0] + "?…", None, {}, None, resp=r)
            if r.status_code == 200:
                iid = ((r.json() if r.headers.get("content-type", "").startswith("application/json") else {})
                       .get("interaction") or {}).get("interactionId")
                if iid:   # leave nothing open
                    try:
                        core._hh_call(self.t, "POST", f"{self.t['hh_url'].rstrip('/')}/auth/{iid}/doFail",
                                      data={"error": "access_denied", "error_description": "attestation test"})
                    except core.FlowError:
                        pass
                return "accepted", "the authorisation server started the journey (HTTP 200, interaction created)", c
            return self._classify(r, c)
        ep = self.t.get("auth_endpoint") or ""
        if not ep:
            raise skip("No authorisation endpoint in the tenant profile.")
        url = ep + ("&" if "?" in ep else "?") + qs
        try:
            r = self.session.get(url, allow_redirects=False, timeout=20)
        except requests.RequestException as e:
            return "unclear", f"no response ({e})", af.Call("GET", ep, None, {}, None, error=e)
        c = af.Call("GET", ep + "?…", None, {}, None, resp=r)
        kind, text, c = self._classify(r, c)
        if kind == "accepted":   # a sign-in page doesn't tell whether the request would be refused later
            return "unclear", text, c
        return kind, text, c

    def _classify(self, r, c):
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("Location", "")
            p = urllib.parse.urlsplit(loc)
            params = {**dict(urllib.parse.parse_qsl(p.query)), **dict(urllib.parse.parse_qsl(p.fragment))}
            if params.get("error"):
                to = "the registered redirect URI" if loc.startswith(self.redirect) else urllib.parse.urlunsplit(p[:3] + ("", ""))
                return ("refused_redirect", f"redirected to {to} with error={params['error']}"
                        + (f" ({params.get('error_description', '')[:120]})" if params.get("error_description") else ""), c)
            return "accepted", f"HTTP {r.status_code} to {urllib.parse.urlunsplit(p[:3] + ('', ''))}", c
        if 400 <= r.status_code < 500:
            try:
                j = r.json()
                detail = j.get("error_description") or j.get("error") or ""
            except ValueError:
                detail = ""
            return "refused", f"HTTP {r.status_code}" + (f": {str(detail)[:160]}" if detail else ""), c
        if r.status_code == 200:
            return "accepted", "HTTP 200 (the journey started)", c
        return "unclear", f"HTTP {r.status_code}", c

    # ----------------------------------------------------------- code flow ----
    def flow(self, key="flow", query=None):
        """A full headless authorisation with this tool's request object: returns the redirect parameters."""
        if key in self.cache:
            return self.cache[key]
        if not self.headless:
            raise skip("Needs Ozone headless (Tenant profile → Basics → Consent authorisation) to complete an "
                       "authorisation without a browser.")
        cid = self.consent(fresh=True)
        q, sent = self.request(cid, query=query)
        hh, cm = self.t["hh_url"].rstrip("/"), self.t["cm_url"].rstrip("/")
        r = core._hh_call(self.t, "GET", hh + "/auth?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote))
        calls = [af.Call("GET", hh + "/auth?…", None, {}, None, resp=r)]
        if r.status_code != 200:
            raise Outcome("fail?", "HTTP 200 from GET /auth (journey started)", f"HTTP {r.status_code}", calls)
        iid = (r.json().get("interaction") or {}).get("interactionId")
        accounts = [a.strip() for a in (self.t.get("psu_account_ids") or "").split(",") if a.strip()]
        status = "AUTH" if self.version == "4.0" else "Authorised"
        pr = core._hh_call(self.t, "PATCH", f"{cm}/consents/{cid}", headers={"Content-Type": "application/json"},
                           json={"psuIdentifiers": {"userId": (self.t.get("psu_user_id") or "").strip()},
                                 "accountIds": accounts, "consentBody.Data.Status": status})
        calls.append(af.Call("PATCH", f"{cm}/consents/{cid}", None, {}, None, resp=pr))
        if pr.status_code not in (200, 204):
            raise Outcome("error", "", f"Consent Manager refused the authorisation: HTTP {pr.status_code}", calls)
        cr = core._hh_call(self.t, "POST", f"{hh}/auth/{iid}/doConfirm", data={})
        calls.append(af.Call("POST", f"{hh}/auth/{iid}/doConfirm", None, {}, None, resp=cr))
        loc = cr.headers.get("Location", "")
        p = urllib.parse.urlsplit(loc)
        params = {**dict(urllib.parse.parse_qsl(p.query)), **dict(urllib.parse.parse_qsl(p.fragment))}
        self.calls += 3
        out = {"location": loc, "params": params, "sent": sent, "calls": calls, "in_fragment": bool(p.fragment)}
        self.cache[key] = out
        return out

    def exchange(self, code, redirect_uri=None):
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri or self.redirect}
        return self.token_call(data)

    def token_call(self, data, client_auth=True):
        """POST to the token endpoint, with or without this client's authentication."""
        ep = self.t.get("token_endpoint") or ""
        if not ep:
            raise skip("No token endpoint in the tenant profile.")
        cid, method = self.client_id, self.t.get("client_auth") or "tls_client_auth"
        data, auth, cert = {**data, "client_id": cid}, None, None
        if client_auth:
            cert = self.auth.cert
            if method == "client_secret_basic" and self.t.get("client_secret"):
                auth = (cid, self.t["client_secret"]); data.pop("client_id")
            elif method == "client_secret_post" and self.t.get("client_secret"):
                data["client_secret"] = self.t["client_secret"]
        self.calls += 1
        try:
            r = requests.post(ep, data=data, auth=auth, cert=cert, verify=self.auth.verify, timeout=20,
                              headers={"Accept": "application/json"})
            return af.Call("POST", ep, None, {"Content-Type": "application/x-www-form-urlencoded"},
                           {k: ("•••" if k in ("code", "client_secret", "refresh_token") else v) for k, v in data.items()}, resp=r)
        except requests.RequestException as e:
            return af.Call("POST", ep, None, {}, None, error=e)

    def jwks(self):
        if "jwks" not in self.cache:
            disc, _ = self.discovery()
            url = (disc or {}).get("jwks_uri")
            keys, err = [], "no jwks_uri in the OpenID configuration" if not url else ""
            if url:
                try:
                    r = requests.get(url, timeout=20, verify=self.auth.verify)
                    self.calls += 1
                    keys = r.json().get("keys") or [] if r.status_code == 200 else []
                    err = "" if keys else f"HTTP {r.status_code} with no keys"
                except (requests.RequestException, ValueError) as e:
                    err = f"{type(e).__name__}: {str(e)[:160]}"
            self.cache["jwks"] = keys
            self.cache["jwks_error"] = f"{url or ''} → {err}" if err else ""
        return self.cache["jwks"]

    def load_token(self):
        """An access token for an authorised account consent: the code flow's, else the profile's load consent."""
        if self.headless:
            try:
                tok = self.cache.get("token_response") or _token_response(self)
                if tok.get("access_token"):
                    return tok["access_token"]
            except Outcome:
                pass
        if self.ais_full:
            return self.token(self.ais_full[-1])
        raise skip("No authorised account access consent: add one (AIS tokens) or use Ozone headless.")


# ------------------------------------------------------------------ catalogue ----
def catalogue(ctx):
    cases = []

    def add(cid, title, kind, group, ep, level, fn, reqs=(), why=""):
        c = Case(cid, title, kind, group, ep, cid.split(":")[0], list(reqs), level, fn, why)
        cases.append(c)

    neg = ctx.options.get("negative", True)
    # discovery and TLS
    d = "GET /.well-known/openid-configuration"
    add("fapi-disc:published", "The OpenID configuration is published and lists the authorisation, token and JWKS endpoints",
        "positive", "Discovery", d, "must", _disc_published(), [P1 + " §5.2.2", "OpenID Discovery"])
    add("fapi-disc:response-type", "response_types_supported includes \"code id_token\"", "positive", "Discovery", d, "must",
        _disc_has("response_types_supported", "code id_token"), [P2 + " §5.2.2"],
        why="Without JARM, FAPI 1.0 Advanced requires the hybrid flow (code id_token). UK OB doesn't use JARM.")
    add("fapi-disc:request-alg", "Request objects: only PS256 or ES256 (no none, no RS256)", "positive", "Discovery", d, "must",
        _disc_algs("request_object_signing_alg_values_supported"), [P2 + " §8.6"])
    add("fapi-disc:id-token-alg", "ID tokens: signed with PS256 or ES256", "positive", "Discovery", d, "must",
        _disc_algs("id_token_signing_alg_values_supported"), [P2 + " §8.6"])
    add("fapi-disc:client-auth", "Client authentication: only tls_client_auth, self_signed_tls_client_auth or private_key_jwt",
        "positive", "Discovery", d, "must", _disc_client_auth(), [P2 + " §5.2.2"],
        why="Shared secrets (client_secret_basic / client_secret_post) aren't allowed for FAPI confidential clients.")
    add("fapi-disc:bound-tokens", "tls_client_certificate_bound_access_tokens is true", "positive", "Discovery", d, "must",
        _disc_flag("tls_client_certificate_bound_access_tokens"), [P2 + " §5.2.2", "RFC 8705"],
        why="Access tokens must be sender-constrained: bound to the client's certificate.")
    add("fapi-disc:request-param", "request_parameter_supported is true (request objects by value)", "positive", "Discovery",
        d, "should", _disc_flag("request_parameter_supported", default=False), [P2 + " §5.2.2"])
    add("fapi-disc:claims-param", "claims_parameter_supported is true (openbanking_intent_id is requested as a claim)",
        "positive", "Discovery", d, "should", _disc_flag("claims_parameter_supported", default=False), [UK])
    add("fapi-disc:uk-acr", "acr_values_supported includes urn:openbanking:psd2:sca", "positive", "Discovery", d, "should",
        _disc_has("acr_values_supported", UK_ACR[0]), [UK])
    add("fapi-disc:scopes", "scopes_supported includes openid and the scopes of the tested APIs", "positive", "Discovery", d,
        "should", _disc_scopes(), [UK])
    add("fapi-tls:https", "All published endpoints use HTTPS", "positive", "Transport", d, "must", _https_only(),
        [P1 + " §7.1", P2 + " §8.5"])
    add("fapi-tls:version", "TLS 1.2 or later with a FAPI-approved cipher suite", "positive", "Transport", "TLS handshake",
        "must", _tls_version(), [P2 + " §8.5"])
    if neg:
        add("fapi-tls:old-tls", "TLS 1.1 and older are refused", "negative", "Transport", "TLS handshake", "must", _tls_old(),
            [P2 + " §8.5"])

    # authorisation requests
    a = "GET /authorize"
    why_probe = ("Judged through Ozone headless when the tenant has it. Without it, only an immediate refusal is visible; "
                 "if the bank's sign-in page opens, the case is skipped.")
    add("fapi-auth:valid", "A correctly signed request object is accepted", "positive", "Authorisation", a, "must",
        _auth_valid(), [P2 + " §5.2.2"], why=why_probe)
    if neg:
        bad = [
            ("unsigned", "An unsigned request object (alg none) is refused", {"alg": "none"}, [P2 + " §5.2.2", P2 + " §8.6"]),
            ("bad-signature", "A request object signed with the wrong key is refused", {"wrong_key": True}, [P2 + " §5.2.2"]),
            ("rs256", "A request object signed with RS256 is refused", {"alg": "RS256", "wrong_key": False}, [P2 + " §8.6"]),
            ("no-exp", "A request object without exp is refused", {"claims": {"exp": DROP}}, [P2 + " §5.2.2"]),
            ("expired", "An expired request object is refused", {"claims": {"exp": int(time.time()) - 600,
                                                                            "nbf": int(time.time()) - 900}}, [P2 + " §5.2.2"]),
            ("no-nbf", "A request object without nbf is refused", {"claims": {"nbf": DROP}}, [P2 + " §5.2.2", UK]),
            ("long-lived", "A request object valid for more than 60 minutes after nbf is refused",
             {"claims": {"exp": int(time.time()) + 7200}}, [P2 + " §5.2.2"]),
            ("old-nbf", "A request object with nbf more than 60 minutes in the past is refused",
             {"claims": {"nbf": int(time.time()) - 7200, "exp": int(time.time()) + 60}}, [P2 + " §5.2.2"]),
            ("wrong-aud", "A request object for another audience is refused", {"claims": {"aud": "https://attestation.invalid"}},
             [P2 + " §5.2.2"]),
            ("response-type-code", "response_type code without JARM is refused", {"claims": {"response_type": "code"},
                                                                                 "query": {"response_type": "code"}}, [P2 + " §5.2.2"]),
            ("no-nonce", "A request without nonce is refused", {"claims": {"nonce": DROP}, "query": {"nonce": DROP}},
             [P1 + " §5.2.2.2"]),
            ("no-openid", "A request without the openid scope is refused", {"claims": {"scope": "accounts"},
                                                                            "query": {"scope": "accounts"}}, [P2 + " §5.2.2"]),
            ("client-mismatch", "A client_id outside the request object that differs from the one inside is refused",
             {"query": {"client_id": "attestation-other-client"}}, [P2 + " §5.2.2"]),
            ("unknown-intent", "An unknown openbanking_intent_id is refused", {"claims": {"intent": "attest-unknown-" + uuid.uuid4().hex[:8]}},
             [UK]),
            ("no-intent", "A request without openbanking_intent_id is refused", {"claims": {"intent": DROP}}, [UK]),
        ]
        for key, title, variant, reqs in bad:
            add(f"fapi-auth:{key}", title, "negative", "Authorisation", a, "must", _auth_refused(variant), reqs, why=why_probe)
        add("fapi-auth:outer-redirect", "A different redirect_uri outside the request object is refused or ignored",
            "negative", "Authorisation", a, "must", _auth_outer_redirect(), [P2 + " §5.2.2"],
            why="FAPI: only the parameters inside the signed request object may be used. Refusing the request or "
                "redirecting to the request object's redirect_uri both pass.")
        add("fapi-auth:bad-redirect", "An unregistered redirect_uri is refused without redirecting to it", "negative",
            "Authorisation", a, "must", _auth_bad_redirect(), [P1 + " §5.2.2"], why=why_probe)

    # full code flow (Ozone headless)
    why_flow = "Needs Ozone headless: the tool completes a real authorisation as the test PSU."
    add("fapi-flow:redirect", "The authorisation returns code, id_token and state in the URL fragment", "positive", "Code flow",
        "doConfirm → redirect", "must", _flow_redirect(), [P2 + " §5.2.2", "OIDC hybrid flow"], why=why_flow)
    add("fapi-flow:id-token-signature", "The ID token is signed with PS256 or ES256 by a key from the JWKS", "positive",
        "Code flow", "ID token", "must", _idt_signature(), [P2 + " §8.6"], why=why_flow)
    add("fapi-flow:id-token-claims", "The ID token has the right iss, aud, nonce and a valid exp/iat", "positive", "Code flow",
        "ID token", "must", _idt_claims(), ["OIDC Core §3.3.2.11"], why=why_flow)
    add("fapi-flow:s-hash", "The ID token carries s_hash matching the state", "positive", "Code flow", "ID token", "must",
        _idt_hash("s_hash", "state"), [P2 + " §5.2.2.1"], why=why_flow)
    add("fapi-flow:c-hash", "The ID token carries c_hash matching the code", "positive", "Code flow", "ID token", "must",
        _idt_hash("c_hash", "code"), ["OIDC Core §3.3.2.11"], why=why_flow)
    add("fapi-flow:intent-id", "The ID token carries openbanking_intent_id with the consent ID", "positive", "Code flow",
        "ID token", "must", _idt_intent(), [UK], why=why_flow)
    add("fapi-flow:acr", "The ID token's acr is a UK Open Banking value", "positive", "Code flow", "ID token", "should",
        _idt_acr(), [UK], why=why_flow)
    add("fapi-flow:token", "The code is exchanged for a Bearer access token with expires_in", "positive", "Code flow",
        "POST /token", "must", _token_ok(), [P1 + " §5.2.2"], why=why_flow)
    add("fapi-flow:token-works", "The access token reads the accounts", "positive", "Code flow", "GET /accounts", "must",
        _token_works(), [UK], why=why_flow)
    if neg:
        add("fapi-flow:code-reuse", "Using the same code twice is refused (invalid_grant)", "negative", "Code flow",
            "POST /token", "must", _code_reuse(), ["RFC 6749 §4.1.2", P1 + " §5.2.2"], why=why_flow)
        add("fapi-flow:wrong-redirect", "Exchanging a code with a different redirect_uri is refused", "negative", "Code flow",
            "POST /token", "must", _code_wrong_redirect(), ["RFC 6749 §4.1.3"], why=why_flow)
    add("fapi-flow:refresh", "The refresh token gives a new access token", "positive", "Code flow", "POST /token", "should",
        _refresh(), ["RFC 6749 §6"], why=why_flow)

    # token endpoint
    t = "POST /token"
    if neg:
        add("fapi-token:no-client-auth", "A token request without client authentication is refused", "negative", "Token endpoint",
            t, "must", _token_no_auth(), [P2 + " §5.2.2"])
        add("fapi-token:bad-grant", "An unsupported grant type is refused", "negative", "Token endpoint", t, "should",
            _token_bad_grant(), ["RFC 6749 §5.2"])

    # resource server
    r = "GET /accounts"
    add("fapi-rs:interaction-id", "x-fapi-interaction-id sent by the client is played back", "positive", "Resource server", r,
        "must", _rs_interaction(sent=True), [P1 + " §6.2.1"])
    add("fapi-rs:interaction-id-new", "Without x-fapi-interaction-id, the response carries a new UUID", "positive",
        "Resource server", r, "must", _rs_interaction(sent=False), [P1 + " §6.2.1"])
    add("fapi-rs:auth-date", "x-fapi-auth-date and x-fapi-customer-ip-address are accepted", "positive", "Resource server", r,
        "must", _rs_fapi_headers(), [P1 + " §6.2.2"])
    add("fapi-rs:content-type", "Responses are application/json", "positive", "Resource server", r, "must", _rs_content_type(),
        [P1 + " §6.2.1"])
    if neg:
        add("fapi-rs:token-in-query", "An access token in the query string is refused", "negative", "Resource server", r,
            "must", _rs_token_query(), [P1 + " §6.2.1"])
        add("fapi-rs:no-cert", "The access token is refused without the client certificate (sender-constrained)", "negative",
            "Resource server", r, "must", _rs_no_cert(), [P2 + " §6.2.1", "RFC 8705"])
    return cases


# --------------------------------------------------------------- discovery ----
def _disc(ctx):
    d, c = ctx.discovery()
    if d is None:
        if c is None:
            raise skip("No OpenID discovery URL in the tenant profile.")
        raise Outcome("fail?", "HTTP 200 with a JSON OpenID configuration", af.got(c), [c])
    return d, c


def _disc_published():
    def run(ctx):
        d, c = _disc(ctx)
        missing = [k for k in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri") if not d.get(k)]
        return judge(not missing, "must", "issuer, authorization_endpoint, token_endpoint and jwks_uri",
                     "missing: " + ", ".join(missing) if missing else "all present", [c])
    return run


def _disc_has(field, value):
    def run(ctx):
        d, c = _disc(ctx)
        have = d.get(field) or []
        return Outcome("passed" if value in have else "fail?", f"{field} includes {value!r}", f"{field}: {have}", [c])
    return run


def _disc_algs(field):
    def run(ctx):
        d, c = _disc(ctx)
        have = d.get(field)
        if not have:
            return Outcome("fail?", f"{field} lists PS256 or ES256 only", f"{field} not published", [c])
        bad = [a for a in have if a not in FAPI_ALGS]
        ok = any(a in FAPI_ALGS for a in have) and not bad
        return Outcome("passed" if ok else "fail?", f"{field}: PS256 and/or ES256 only", f"{field}: {have}", [c])
    return run


def _disc_client_auth():
    def run(ctx):
        d, c = _disc(ctx)
        have = d.get("token_endpoint_auth_methods_supported") or []
        allowed = {"tls_client_auth", "self_signed_tls_client_auth", "private_key_jwt"}
        bad = [m for m in have if m not in allowed]
        ok = bool(have) and not bad
        own = ctx.t.get("client_auth")
        note = f"; this tenant's client uses {own}, which FAPI doesn't allow" if own and own not in allowed else ""
        return Outcome("passed" if ok and not note else "fail?", "only " + ", ".join(sorted(allowed)),
                       f"token_endpoint_auth_methods_supported: {have}{note}", [c])
    return run


def _disc_flag(field, default=None):
    def run(ctx):
        d, c = _disc(ctx)
        v = d.get(field, default)
        return Outcome("passed" if v is True else "fail?", f"{field}: true", f"{field}: {json.dumps(v)}", [c])
    return run


def _disc_scopes():
    def run(ctx):
        d, c = _disc(ctx)
        have = d.get("scopes_supported") or []
        want = ["openid"] + [core.SCOPE[a] for a in ctx.areas]
        missing = [s for s in want if s not in have]
        return Outcome("passed" if not missing else "fail?", "scopes_supported includes " + ", ".join(want),
                       "missing: " + ", ".join(missing) if missing else f"scopes_supported: {have}", [c])
    return run


def _endpoints(ctx, with_jwks=True):
    d, _ = ctx.discovery()
    urls = {k: v for k, v in (d or {}).items() if k.endswith("_endpoint") or k == "issuer" or (with_jwks and k == "jwks_uri")}
    urls.update({"resource server": ctx.host})
    return {k: v for k, v in urls.items() if isinstance(v, str) and v}


def _https_only():
    def run(ctx):
        urls = _endpoints(ctx)
        plain = [f"{k} ({v})" for k, v in urls.items() if not v.lower().startswith("https://")]
        return judge(not plain, "must", "https:// for every endpoint", "not HTTPS: " + "; ".join(plain[:6]) if plain else
                     f"{len(urls)} endpoints, all HTTPS")
    return run


def _hosts(ctx):
    """HTTPS hosts of the authorisation server and APIs (not a JWKS hosted elsewhere, e.g. the OB directory)."""
    out = {}
    for v in _endpoints(ctx, with_jwks=False).values():
        p = urllib.parse.urlsplit(v)
        if p.scheme == "https" and p.hostname:
            out[(p.hostname, p.port or 443)] = v
    return out


def _handshake(host, port, ctx, maximum=None):
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE   # only the protocol and cipher are judged here
    if ctx.auth.cert:
        context.load_cert_chain(*ctx.auth.cert)
    if maximum:
        context.minimum_version = ssl.TLSVersion.MINIMUM_SUPPORTED
        context.maximum_version = maximum
        context.set_ciphers("ALL:@SECLEVEL=0")
    with socket.create_connection((host, port), timeout=10) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls:
            return tls.version(), (tls.cipher() or ("",))[0]


def _tls_version():
    def run(ctx):
        hosts = _hosts(ctx)
        if not hosts:
            return skip("No HTTPS endpoints to check.")
        problems, seen = [], []
        for (host, port) in hosts:
            try:
                version, cipher = _handshake(host, port, ctx)
            except (OSError, ssl.SSLError) as e:
                problems.append(f"{host}:{port}: handshake failed ({e})")
                continue
            seen.append(f"{host}:{port} {version} {cipher}")
            if version not in ("TLSv1.2", "TLSv1.3"):
                problems.append(f"{host}:{port} negotiated {version}")
            elif version == "TLSv1.2" and cipher not in FAPI_TLS12_CIPHERS:
                problems.append(f"{host}:{port} chose {cipher}, not a FAPI TLS 1.2 cipher suite")
        return judge(not problems, "must", "TLS 1.2+ (TLS 1.2 with ECDHE/DHE-RSA AES-GCM)", "; ".join(problems or seen))
    return run


def _tls_old():
    def run(ctx):
        hosts = _hosts(ctx)
        if not hosts:
            return skip("No HTTPS endpoints to check.")
        accepted = []
        for (host, port) in hosts:
            try:
                version, _ = _handshake(host, port, ctx, maximum=ssl.TLSVersion.TLSv1_1)
                accepted.append(f"{host}:{port} accepted {version}")
            except ValueError:
                return skip("This machine's TLS library can't offer TLS 1.1, so the check can't run.")
            except (OSError, ssl.SSLError):
                pass
        return judge(not accepted, "must", "TLS 1.1 handshakes fail", "; ".join(accepted) or "refused on every host")
    return run


# ----------------------------------------------------------- authorisation ----
def _wrong_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _probe_variant(ctx, variant, consent_id=None):
    cid = consent_id or ctx.consent()
    q, _ = ctx.request(cid, claims=variant.get("claims"), alg=variant.get("alg", "PS256"),
                       key=_wrong_key() if variant.get("wrong_key") else None, query=variant.get("query"))
    return ctx.probe(q)


def _auth_valid():
    def run(ctx):
        kind, text, c = _probe_variant(ctx, {})
        if kind == "unclear":
            return skip("The authorisation page opened; without Ozone headless the tool can't follow the journey. " + text, [c])
        return judge(kind == "accepted", "must", "the journey starts (no error)", text, [c])
    return run


def _auth_refused(variant):
    def run(ctx):
        kind, text, c = _probe_variant(ctx, variant)
        if kind == "unclear":
            return skip("The authorisation page opened, so the refusal (if any) would come after sign-in. Use Ozone "
                        "headless to judge this case. " + text, [c])
        return judge(kind in ("refused", "refused_redirect"), "must", "refused: an error, not the start of the journey",
                     text, [c])
    return run


def _auth_outer_redirect():
    def run(ctx):
        outer = {"redirect_uri": "https://attestation.invalid/elsewhere"}
        kind, text, c = _probe_variant(ctx, {"query": outer})
        if kind == "unclear":
            return skip("The authorisation page opened. Use Ozone headless to judge this case. " + text, [c])
        if kind in ("refused", "refused_redirect"):
            if "attestation.invalid" in (c.resp.headers.get("Location", "") if c.resp is not None else ""):
                return Outcome("fail?", "refused or ignored", "the error was sent to the outside redirect_uri", [c])
            return Outcome("passed", "refused or ignored", "refused: " + text, [c])
        f = ctx.flow(key="flow-outer", query=outer)   # accepted: where does the code go?
        loc = f["location"]
        ok = loc.startswith(ctx.redirect) and "attestation.invalid" not in loc
        return judge(ok, "must", "the code goes to the request object's redirect_uri",
                     "the code went to " + urllib.parse.urlunsplit(urllib.parse.urlsplit(loc)[:3] + ("", "")), [c, *f["calls"]])
    return run


def _auth_bad_redirect():
    def run(ctx):
        q, _ = ctx.request(ctx.consent(), claims={"redirect_uri": "https://attestation.invalid/cb"},
                           query={"redirect_uri": "https://attestation.invalid/cb"})
        kind, text, c = ctx.probe(q)
        if kind == "unclear":
            return skip("The authorisation page opened. Use Ozone headless to judge this case. " + text, [c])
        if kind == "refused_redirect" and "attestation.invalid" in (c.resp.headers.get("Location", "") if c.resp is not None else ""):
            return Outcome("fail?", "an error shown without redirecting", "redirected to the unregistered URI: " + text, [c])
        return judge(kind in ("refused", "refused_redirect"), "must", "an error shown without redirecting to the unregistered URI",
                     text, [c])
    return run


# --------------------------------------------------------------- code flow ----
def _flow_redirect():
    def run(ctx):
        f = ctx.flow()
        p, problems = f["params"], []
        if p.get("error"):
            return Outcome("fail?", "code, id_token and state", f"error={p['error']} {p.get('error_description', '')}", f["calls"])
        if not f["location"].startswith(ctx.redirect):
            problems.append("redirected somewhere other than the registered redirect URI")
        for k in ("code", "id_token", "state"):
            if not p.get(k):
                problems.append(f"no {k}")
        if p.get("state") and p["state"] != f["sent"]["state"]:
            problems.append("state differs from the one sent")
        if not f["in_fragment"]:
            problems.append("parameters in the query string instead of the fragment")
        return judge(not problems, "must", "redirect URI#code=…&id_token=…&state=(as sent)",
                     "; ".join(problems) or "code, id_token and state returned in the fragment", f["calls"])
    return run


def _id_token(ctx):
    f = ctx.flow()
    tok = f["params"].get("id_token")
    if not tok:
        raise Outcome("fail?", "an id_token in the redirect", "no id_token", f["calls"])
    import jwt
    header = jwt.get_unverified_header(tok)
    claims = jwt.decode(tok, options={"verify_signature": False})
    return f, tok, header, claims


def _idt_signature():
    def run(ctx):
        import jwt
        f, tok, header, _ = _id_token(ctx)
        alg = header.get("alg")
        if alg not in FAPI_ALGS:
            return Outcome("fail?", "alg PS256 or ES256", f"alg {alg}", f["calls"])
        keys = ctx.jwks()
        if not keys:
            return Outcome("fail?", "the ID token's signing key in the published JWKS",
                           "the JWKS couldn't be read: " + ctx.cache.get("jwks_error", ""), f["calls"])
        key = next((k for k in keys if k.get("kid") == header.get("kid")), None) or (keys[0] if len(keys) == 1 else None)
        if not key:
            return Outcome("fail?", "the signing key in the published JWKS", f"no key with kid {header.get('kid')!r} in the JWKS", f["calls"])
        try:
            jwt.decode(tok, jwt.PyJWK(key).key, algorithms=[alg], options={"verify_aud": False, "verify_exp": False})
        except jwt.InvalidTokenError as e:
            return Outcome("fail?", "a valid signature", f"signature check failed: {e}", f["calls"])
        return Outcome("passed", "alg PS256/ES256, valid signature", f"alg {alg}, kid {header.get('kid')}, signature valid", f["calls"])
    return run


def _idt_claims():
    def run(ctx):
        f, _, _, cl = _id_token(ctx)
        now, problems = time.time(), []
        if cl.get("iss") != ctx.issuer:
            problems.append(f"iss {cl.get('iss')!r} instead of {ctx.issuer!r}")
        aud = cl.get("aud")
        if ctx.client_id not in (aud if isinstance(aud, list) else [aud]):
            problems.append(f"aud {aud!r} doesn't contain the client ID")
        if cl.get("nonce") != f["sent"]["nonce"]:
            problems.append("nonce differs from the one sent")
        if not isinstance(cl.get("exp"), (int, float)) or cl["exp"] < now:
            problems.append(f"exp {cl.get('exp')!r} missing or in the past")
        if not isinstance(cl.get("iat"), (int, float)) or abs(cl["iat"] - now) > 600:
            problems.append(f"iat {cl.get('iat')!r} missing or far from now")
        if not cl.get("sub"):
            problems.append("no sub")
        return judge(not problems, "must", "iss = issuer, aud ∋ client ID, nonce as sent, exp/iat valid, sub present",
                     "; ".join(problems) or "all as expected", f["calls"])
    return run


def _idt_hash(claim, param):
    def run(ctx):
        f, _, _, cl = _id_token(ctx)
        value = f["params"].get(param)
        if not value:
            return skip(f"No {param} in the redirect.")
        want = half_hash(value)
        return judge(cl.get(claim) == want, "must", f"{claim} = {want}", f"{claim} = {cl.get(claim)!r}", f["calls"])
    return run


def _idt_intent():
    def run(ctx):
        f, _, _, cl = _id_token(ctx)
        got_v = cl.get("openbanking_intent_id")
        want = f["sent"]["consent_id"]
        return judge(got_v == want, "must", f"openbanking_intent_id = {want}", f"openbanking_intent_id = {got_v!r}", f["calls"])
    return run


def _idt_acr():
    def run(ctx):
        f, _, _, cl = _id_token(ctx)
        return judge(cl.get("acr") in UK_ACR, "should", " or ".join(UK_ACR), f"acr = {cl.get('acr')!r}", f["calls"])
    return run


def _token_response(ctx):
    if "token_response" in ctx.cache:
        return ctx.cache["token_response"]
    f = ctx.flow()
    code = f["params"].get("code")
    if not code:
        raise Outcome("fail?", "a code to exchange", "no code in the redirect", f["calls"])
    c = ctx.exchange(code)
    j = c.json() if c.resp is not None else None
    ctx.cache["token_call"] = c
    ctx.cache["token_response"] = j if isinstance(j, dict) and c.status == 200 else {}
    return ctx.cache["token_response"]


def _token_ok():
    def run(ctx):
        tok = _token_response(ctx)
        c = ctx.cache["token_call"]
        if c.status != 200:
            return Outcome("fail?", "HTTP 200 with an access token", af.got(c), [c])
        problems = []
        if str(tok.get("token_type", "")).lower() != "bearer":
            problems.append(f"token_type {tok.get('token_type')!r}")
        if not tok.get("access_token"):
            problems.append("no access_token")
        if not isinstance(tok.get("expires_in"), (int, float)):
            problems.append("no expires_in")
        return judge(not problems, "must", "token_type Bearer, access_token, expires_in", "; ".join(problems) or
                     f"Bearer token, expires in {tok.get('expires_in')} s" + (", refresh token issued" if tok.get("refresh_token") else ""), [c])
    return run


def _token_works():
    def run(ctx):
        tok = _token_response(ctx)
        if not tok.get("access_token"):
            return skip("No access token from the code exchange.")
        c = ctx.call("GET", "AIS", "/accounts", token=tok["access_token"])
        return judge(c.status == 200, "must", "HTTP 200", attest_e2e.got_ob(c), [c])
    return run


def _code_reuse():
    def run(ctx):
        _token_response(ctx)
        code = ctx.flow()["params"].get("code")
        c = ctx.exchange(code)
        err = (c.json() or {}).get("error") if c.resp is not None and isinstance(c.json(), dict) else None
        return judge(c.status in (400, 401) and err in (None, "invalid_grant"), "must", "HTTP 400 invalid_grant",
                     f"HTTP {c.status}" + (f" {err}" if err else ""), [c])
    return run


def _code_wrong_redirect():
    def run(ctx):
        f = ctx.flow(key="flow2")
        code = f["params"].get("code")
        if not code:
            return skip("The second authorisation returned no code.", f["calls"])
        c = ctx.exchange(code, redirect_uri=ctx.redirect.rstrip("/") + "/other")
        return judge(c.status in (400, 401), "must", "HTTP 400 invalid_grant", af.got(c), [c])
    return run


def _refresh():
    def run(ctx):
        tok = _token_response(ctx)
        if not tok.get("refresh_token"):
            return Outcome("info", "a refresh token", "no refresh token was issued")
        c = ctx.token_call({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
        j = c.json() if c.resp is not None else None
        if isinstance(j, dict) and j.get("access_token"):   # the old token may be revoked by the rotation
            tok.update({k: j[k] for k in ("access_token", "refresh_token", "expires_in") if j.get(k)})
        return judge(c.status == 200 and isinstance(j, dict) and j.get("access_token"), "should", "HTTP 200 with a new access token",
                     af.got(c), [c])
    return run


# ----------------------------------------------------------- token endpoint ----
def _token_no_auth():
    def run(ctx):
        c = ctx.token_call({"grant_type": "client_credentials", "scope": "accounts"}, client_auth=False)
        return judge(c.status in (400, 401), "must", "HTTP 400 or 401 (invalid_client)", af.got(c), [c])
    return run


def _token_bad_grant():
    def run(ctx):
        c = ctx.token_call({"grant_type": "password", "username": "attest", "password": "attest"})
        err = (c.json() or {}).get("error") if c.resp is not None and isinstance(c.json(), dict) else None
        return judge(c.status == 400 and err in ("unsupported_grant_type", "unauthorized_client", "invalid_grant", "invalid_request"),
                     "should", "HTTP 400 unsupported_grant_type", f"HTTP {c.status}" + (f" {err}" if err else ""), [c])
    return run


# ---------------------------------------------------------- resource server ----
def _rs_interaction(sent):
    def run(ctx):
        token = ctx.load_token()
        iid = str(uuid.uuid4())
        c = ctx.call("GET", "AIS", "/accounts", token=token, headers={"x-fapi-interaction-id": iid} if sent else None,
                     drop=() if sent else ("x-fapi-interaction-id",))
        back = c.resp.headers.get("x-fapi-interaction-id") if c.resp is not None else None
        if sent:
            return judge(back == iid, "must", f"x-fapi-interaction-id: {iid}", f"x-fapi-interaction-id: {back or '(missing)'}", [c])
        try:
            ok = back is not None and uuid.UUID(back) is not None
        except ValueError:
            ok = False
        return judge(ok, "must", "an x-fapi-interaction-id UUID in the response", f"x-fapi-interaction-id: {back or '(missing)'}", [c])
    return run


def _rs_fapi_headers():
    def run(ctx):
        from email.utils import formatdate
        c = ctx.call("GET", "AIS", "/accounts", token=ctx.load_token(),
                     headers={"x-fapi-auth-date": formatdate(time.time() - 3600, usegmt=True),
                              "x-fapi-customer-ip-address": "198.51.100.7"})
        return judge(c.status == 200, "must", "HTTP 200", attest_e2e.got_ob(c), [c])
    return run


def _rs_content_type():
    def run(ctx):
        c = ctx.call("GET", "AIS", "/accounts", token=ctx.load_token())
        ct = c.resp.headers.get("Content-Type", "") if c.resp is not None else ""
        return judge(ct.lower().startswith("application/json"), "must", "Content-Type: application/json", f"Content-Type: {ct or '(missing)'}", [c])
    return run


def _rs_token_query():
    def run(ctx):
        token = ctx.load_token()
        c = ctx.call("GET", "AIS", "/accounts", token=None, params={"access_token": token})
        return judge(c.status in (400, 401, 403), "must", "HTTP 401 (tokens are only accepted in the Authorization header)",
                     attest_e2e.got_ob(c), [c])
    return run


def _rs_no_cert():
    def run(ctx):
        if not ctx.auth.cert:
            return skip("The tenant profile has no transport certificate, so there's no certificate to leave out.")
        token = ctx.load_token()
        s = requests.Session()
        s.verify = ctx.auth.verify
        url = ctx.host + core.api_path(ctx.t, "AIS") + "/accounts"
        h = core.api_headers(ctx.t, token)
        try:
            r = s.get(url, headers=h, timeout=20)
            c = attest_e2e.Call("GET", url, None, h, None, resp=r)
        except requests.RequestException as e:
            return Outcome("passed", "refused without the client certificate", f"the TLS connection was refused ({str(e)[:120]})")
        ctx.calls += 1
        return judge(c.status in (401, 403), "must", "HTTP 401 or 403 (token bound to the client certificate)",
                     attest_e2e.got_ob(c), [c])
    return run


# ------------------------------------------------------------------- runner ----
class FapiRun(af.FunctionalRun):
    scope, standard = "E2E", STANDARD

    def __init__(self, run, pid, areas, options):
        ctx = Ctx(run, pid, [a for a in areas if a in ("AIS", "PIS", "CoF")] or ["AIS"], options)
        super().__init__(run, areas, [], options, ctx=ctx, cases=catalogue(ctx))

    def specs(self):
        return {}

    def result(self):
        return {**super().result(), "suite": "fapi", "headless": self.ctx.headless}

    def save(self, prefix):
        with open(f"{prefix}_fapi.json", "w") as fh:
            json.dump(self.result(), fh, indent=1, default=str)


def load_result(prefix):
    try:
        with open(f"{prefix}_fapi.json") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None
