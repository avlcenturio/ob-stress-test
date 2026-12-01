"""
Tenants for the Open Banking stress test: settings, certificates, discovery, tokens and the
consent authorisation flow (AIS, PIS and CoF). Shared by locustfile.py and ob_web.py.

Files, all in the folder Locust is started from:
  ob_tenants.json        every tenant's settings
  ob_tokens.json         tokens and pending authorisations, per tenant
  certs/<tenant-id>/     uploaded certificates and keys
"""
import base64
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from collections import deque
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

import requests
import yaml

WORKDIR = os.getcwd()
TENANTS_FILE = os.getenv("OB_TENANTS_FILE", os.path.join(WORKDIR, "ob_tenants.json"))
TOKENS_FILE = os.getenv("OB_TOKENS_FILE", os.path.join(WORKDIR, "ob_tokens.json"))
LEGACY_SETTINGS = os.path.join(WORKDIR, "ob_settings.json")
CERTS_DIR = os.path.join(WORKDIR, "certs")
AREAS = ["AIS", "PIS", "CoF"]
SOURCES = ["Manual tokens", "Consent flow"]
CA_CHOICES = ["Verify against trusted CAs", "Accept self-signed certificates", "Verify with a custom CA file"]
CA_LEGACY = {"Yes": CA_CHOICES[0], "No (sandbox only)": CA_CHOICES[1], "Use CA file": CA_CHOICES[2]}
_lock = threading.RLock()

# ---------------------------------------------------------------- endpoints ----
# key, method, path, group, description, weight, ticked by default, needs (key it depends on)
E = lambda key, method, path, group, desc="", weight=1, on=True, needs=None, once=False: dict(
    key=key, method=method, path=path, group=group, desc=desc, weight=weight, on=on, needs=needs, once=once)

# UK Open Banking payment types (VRP not included). Keys in the PIS catalogue are "<type>:<call>".
PAYMENT_TYPES = {
    "domestic": {"label": "Domestic payments", "short": "Domestic", "consent": "domestic-payment-consents",
                 "payment": "domestic-payments", "id": "DomesticPaymentId", "funds": True},
    "domestic-scheduled": {"label": "Domestic scheduled payments", "short": "Domestic scheduled",
                           "consent": "domestic-scheduled-payment-consents", "payment": "domestic-scheduled-payments",
                           "id": "DomesticScheduledPaymentId", "funds": False},
    "domestic-standing-order": {"label": "Domestic standing orders", "short": "Domestic standing order",
                                "consent": "domestic-standing-order-consents", "payment": "domestic-standing-orders",
                                "id": "DomesticStandingOrderId", "funds": False},
    "international": {"label": "International payments", "short": "International",
                      "consent": "international-payment-consents", "payment": "international-payments",
                      "id": "InternationalPaymentId", "funds": True},
    "international-scheduled": {"label": "International scheduled payments", "short": "International scheduled",
                                "consent": "international-scheduled-payment-consents",
                                "payment": "international-scheduled-payments",
                                "id": "InternationalScheduledPaymentId", "funds": True},
    "international-standing-order": {"label": "International standing orders",
                                     "short": "International standing order",
                                     "consent": "international-standing-order-consents",
                                     "payment": "international-standing-orders",
                                     "id": "InternationalStandingOrderPaymentId", "funds": False},
    "file": {"label": "File payments", "short": "File", "consent": "file-payment-consents",
             "payment": "file-payments", "id": "FilePaymentId", "funds": False, "file": True},
}
PIS_LEGACY = {"consent-create": "domestic:consent-create", "consent-get": "domestic:consent-get",
              "funds-check": "domestic:funds-check", "payment-create": "domestic:submit",
              "payment-get": "domestic:payment-get"}


def _pis_catalogue():
    out = []
    for t, p in PAYMENT_TYPES.items():
        g, on = p["label"], t == "domestic"
        out.append(E(f"{t}:consent-create", "POST", f"/{p['consent']}", g, "Create a consent (not authorised)", 1, on))
        out.append(E(f"{t}:consent-get", "GET", f"/{p['consent']}/{{ConsentId}}", g, "Read a consent", 3, on))
        if p["funds"]:
            out.append(E(f"{t}:funds-check", "GET", f"/{p['consent']}/{{ConsentId}}/funds-confirmation", g,
                         "Funds check, until the consent is used for its payment", 2, on))
        if p.get("file"):
            out.append(E(f"{t}:file-get", "GET", f"/{p['consent']}/{{ConsentId}}/file", g, "Read the uploaded file", 1, on))
        out.append(E(f"{t}:submit", "POST", f"/{p['payment']}", g, "Submit the payment: once per authorised consent",
                     0, on, once=True))
        out.append(E(f"{t}:payment-get", "GET", f"/{p['payment']}/{{{p['id']}}}", g, "Read a submitted payment", 3, on))
        out.append(E(f"{t}:payment-details", "GET", f"/{p['payment']}/{{{p['id']}}}/payment-details", g,
                     "Payment details", 1, on))
        if p.get("file"):
            out.append(E(f"{t}:report-file", "GET", f"/{p['payment']}/{{{p['id']}}}/report-file", g, "Report file", 1, on))
    return out


def migrate_pis_keys(csv):
    """Endpoint lists saved before payment types existed used plain keys for domestic payments."""
    keys = [PIS_LEGACY.get(k, k) for k in (csv or "").split(",") if k]
    return ",".join(dict.fromkeys(keys))

ENDPOINTS = {
    "AIS": [
        E("accounts", "GET", "/accounts", "Accounts", "Lists the accounts; always called once per user to find account IDs", 2),
        E("account", "GET", "/accounts/{AccountId}", "Accounts", "One account", 2),
        *[E(k, "GET", f"/accounts/{{AccountId}}/{k}", "Per account", "", w) for k, w in
          [("balances", 5), ("transactions", 5), ("beneficiaries", 1), ("direct-debits", 1), ("standing-orders", 1),
           ("scheduled-payments", 1), ("statements", 1), ("product", 1), ("offers", 1), ("party", 1), ("parties", 1)]],
        *[E("bulk-" + k, "GET", f"/{k}", "Bulk (all accounts in one call)", "Optional in the standard", 1, False) for k in
          ["balances", "transactions", "beneficiaries", "direct-debits", "standing-orders", "scheduled-payments",
           "statements", "products", "offers", "party"]],
        E("consent-create", "POST", "/account-access-consents", "Consents (client credentials)", "Create a consent", 1, False),
        E("consent-get", "GET", "/account-access-consents/{ConsentId}", "Consents (client credentials)",
          "Read back a consent created above", 1, False, "consent-create"),
        E("consent-delete", "DELETE", "/account-access-consents/{ConsentId}", "Consents (client credentials)",
          "Delete a consent created above", 1, False, "consent-create"),
    ],
    "PIS": _pis_catalogue(),
    "CoF": [
        E("consent-create", "POST", "/funds-confirmation-consents", "CoF consents (client credentials)", "Create a consent", 1),
        E("consent-get", "GET", "/funds-confirmation-consents/{ConsentId}", "CoF consents (client credentials)",
          "Read back a consent created above", 1, True, "consent-create"),
        E("consent-delete", "DELETE", "/funds-confirmation-consents/{ConsentId}", "CoF consents (client credentials)",
          "Delete a consent created above", 1, False, "consent-create"),
        E("confirm", "POST", "/funds-confirmations", "Confirmations (authorised consent)", "Is the amount available?", 5),
    ],
}
MODES = ["E2E", "Integration"]
for _a in ENDPOINTS:                       # everything above: the public UK Open Banking APIs (E2E mode)
    for _e in ENDPOINTS[_a]:
        _e.setdefault("mode", "E2E")

# Integration mode: the bank's Ozone Connect endpoints, called the way the Ozone platform calls them.
# Paths are relative to the tenant's Ozone Connect AIS / PIS base path. Keys start with "oc-".
OC = lambda key, method, path, group, desc="", weight=1, on=True, needs=None: {
    **E(key, method, path, group, desc, weight, on, needs), "mode": "Integration"}
ENDPOINTS["AIS"] += [
    OC("oc-accounts", "GET", "/accounts", "Ozone Connect · accounts", "The test data's accounts (accountIds query)", 2),
    OC("oc-account", "GET", "/accounts/{accountId}", "Ozone Connect · accounts", "One account", 2),
    *[OC(f"oc-{k}", "GET", f"/accounts/{{accountId}}/{k}", "Ozone Connect · per account", "", w) for k, w in
      [("balances", 5), ("transactions", 5), ("beneficiaries", 1), ("direct-debits", 1), ("standing-orders", 1),
       ("scheduled-payments", 1), ("offers", 1), ("customer", 1), ("statements", 1)]],
    OC("oc-transaction", "GET", "/accounts/{accountId}/transactions/{transactionId}", "Ozone Connect · per account",
       "One transaction, from the transactions list", 1, True, "oc-transactions"),
    OC("oc-statement", "GET", "/accounts/{accountId}/statements/{statementId}", "Ozone Connect · per account",
       "One statement, from the statements list", 1, True, "oc-statements"),
    OC("oc-statement-transactions", "GET", "/accounts/{accountId}/statements/{statementId}/transactions",
       "Ozone Connect · per account", "A statement's transactions", 1, False, "oc-statements"),
    *[OC(f"oc-bulk-{k}", "GET", f"/{k}", "Ozone Connect · bulk (all accounts)", "Optional", 1, False) for k in
      ["balances", "transactions", "beneficiaries", "direct-debits", "standing-orders", "scheduled-payments", "offers"]],
    OC("oc-customer-all", "GET", "/customer", "Ozone Connect · customer and products", "The customer (PSU)", 1, False),
    OC("oc-products", "GET", "/products", "Ozone Connect · customer and products", "Products", 1, False),
]
ENDPOINTS["PIS"] += [
    OC("oc-payment", "POST", "/payments", "Ozone Connect · payments", "Initiate a domestic payment (from the test data)", 1),
    OC("oc-payment-get", "GET", "/payments/{paymentId}", "Ozone Connect · payments", "Read a payment created above", 3,
       True, "oc-payment"),
    OC("oc-payment-details", "GET", "/payments/{paymentId}/details", "Ozone Connect · payments",
       "Payment details", 1, True, "oc-payment"),
    OC("oc-consent-validate", "POST", "/payment-consent/action/validate", "Ozone Connect · payment consents",
       "Validate a payment consent (optional in Ozone Connect)", 1, False),
]
INTEGRATION_AREAS = ["AIS", "PIS"]         # Ozone Connect has no CoF endpoints for UK OBIE

API_SEGMENT = {"AIS": "aisp", "PIS": "pisp", "CoF": "cbpii"}
ENDPOINTS_ORDER = {a: [e["key"] for e in ENDPOINTS[a]] for a in ENDPOINTS}
SCOPE = {"AIS": "accounts", "PIS": "payments", "CoF": "fundsconfirmations"}
KIND = {"ais": "AIS", "pis": "PIS", "cof": "CoF"}


def default_endpoints(area, mode="E2E"):
    return ",".join(e["key"] for e in ENDPOINTS[area] if e["on"] and e.get("mode", "E2E") == mode)


def oc_enabled(t):
    """Integration testing is switched on for this tenant profile (older profiles: testing mode Integration)."""
    t = t or {}
    if t.get("setup_scope") in ("E2E", "Integration", "Both"):
        return t["setup_scope"] in ("Integration", "Both")
    return t.get("oc_enabled") == "Yes"


def tenant_scopes(t):
    """The testing scopes a tenant profile is set up for: E2E (the public APIs, as a TPP) and/or Integration
    (the financial institution's integration with the platform). A test profile picks one of them."""
    t = t or {}
    explicit = t.get("setup_scope")
    if explicit in ("E2E", "Integration", "Both"):
        return list(MODES) if explicit == "Both" else [explicit]
    out = []
    if t.get("rs_host") or t.get("well_known") or not oc_enabled(t):
        out.append("E2E")
    if oc_enabled(t):
        out.append("Integration")
    return out


def tenant_mode(run):
    """The testing scope of a run (set from its test profile)."""
    return "Integration" if (run or {}).get("mode") == "Integration" else "E2E"


def is_oc_key(key):
    return str(key).startswith("oc-")


def keys_for(scope, keys):
    """The endpoint keys that belong to a testing scope."""
    want = scope == "Integration"
    return [k for k in keys if k and is_oc_key(k) == want]


# ------------------------------------------------------------------- schema ----
# Fields grouped by wizard step. kind: text | secret | choice | file | textarea | number | check | source | endpoints
F = lambda key, step, kind, label, default="", hint="", **extra: dict(
    key=key, step=step, kind=kind, label=label, default=default, hint=hint, **extra)
MANUAL, FLOW = "Manual tokens", "Consent flow"

STEPS = [
    {"id": "tenant", "title": "Tenant", "intro": "Create the tenant profile for the financial institution in scope of the "
                                                  "attestation. Start with its OpenID discovery document: everything the "
                                                  "financial institution publishes there is picked up automatically, and "
                                                  "the following steps build on it. Set it up once; test profiles reuse it."},
    {"id": "addresses", "title": "URLs", "intro": "Pre-filled from the discovery document. Change anything that "
                                                   "doesn't match your environment. Tick Integration testing to also "
                                                   "test the financial institution's integration with the platform."},
    {"id": "integration", "title": "Integration", "when": {"oc_enabled": "Yes"},
     "intro": "Everything needed to test the financial institution's integration with the platform in scope. For Ozone, "
              "that is the bank's Ozone Connect implementation: this tool calls it the way the Ozone platform does, with "
              "the same headers and authentication. Give the bank this tool's certificate and public key so it can "
              "accept the calls, and add any other URLs that are part of the integration."},
    {"id": "certificates", "title": "Certificates", "intro": "How the financial institution's server certificates are "
                                                              "checked, and your own certificates and keys. Uploaded "
                                                              "files are checked straight away and stored for this "
                                                              "tenant profile only."},
    {"id": "capabilities", "title": "Supported APIs", "intro": "The API areas this financial institution offers and the "
                                                                "version of the UK Open Banking standard it implements."},
    {"id": "AIS", "title": "AIS APIs", "intro": "The account information endpoints this financial institution supports.", "area": "AIS"},
    {"id": "PIS", "title": "PIS APIs", "intro": "The payment initiation endpoints this financial institution supports.", "area": "PIS"},
    {"id": "CoF", "title": "CoF APIs", "intro": "The confirmation of funds endpoints this financial institution supports.", "area": "CoF"},
    {"id": "review", "title": "Review", "intro": "Check the tenant, then save it. You can come back and edit it at any time."},
]

SCHEMA = [
    F("name", "tenant", "text", "Tenant name", "", "For your reference, e.g. financial institution and environment."),
    F("setup_scope", "tenant", "scope", "Testing mode", ""),
    F("auth_methods", "tenant", "scope", "Consent authorisation", "tokens,redirect"),
    F("well_known", "tenant", "text", "OpenID discovery URL", os.getenv("OB_WELL_KNOWN", ""),
      "Ends in /.well-known/openid-configuration. Leave empty if only the integration is tested.", wide=True),

    # Integration mode: the platform in scope and how to reach the bank's side of the integration
    F("platform", "integration", "choice", "Platform in scope", "Ozone", "The platform the financial institution "
      "integrates with.", choices=["Ozone"]),
    F("oc_base_uri", "integration", "text", "Ozone Connect base URL", "", "The bank's Ozone Connect server, e.g. "
      "https://ozone-connect.bank.example", wide=True),
    F("oc_ais_path", "integration", "text", "AIS base path", "", "Added to the base URL for account information, "
      "e.g. /obie or /open-banking/ais (empty: none)."),
    F("oc_pis_path", "integration", "text", "PIS base path", "", "Added to the base URL for payment initiation."),
    F("oc_spec", "integration", "choice", "Ozone Connect specification", "UK OBIE · AIS 2025.50 · PIS 2025.29.0",
      "What responses are checked against in Schema conformance.", choices=["UK OBIE · AIS 2025.50 · PIS 2025.29.0"]),
    F("oc_aspsp_id", "integration", "text", "Provider ID (o3-aspsp-id)", "", "The financial institution's ID in Ozone, "
      "sent as o3-aspsp-id and o3-provider-id."),
    F("oc_auth", "integration", "choice", "Authentication", "None",
      "How Ozone authenticates to Ozone Connect, as configured on the platform: None, a signed JWT in the "
      "Authorization header (JWT auth), or an OAuth2 client-credentials token. The client certificate (mTLS) below "
      "works with any of these.", choices=["None", "JWT auth", "OAuth2 client credentials"]),
    F("oc_jwt_alg", "integration", "choice", "JWT algorithm", "PS256", "",
      choices=["PS256", "RS256", "ES256", "HS256", "none"], show={"oc_auth": "JWT auth"}),
    F("oc_jwt_iss", "integration", "text", "JWT issuer (iss)", "", "", show={"oc_auth": "JWT auth"}),
    F("oc_jwt_sub", "integration", "text", "JWT subject (sub)", "", "", show={"oc_auth": "JWT auth"}),
    F("oc_jwt_aud", "integration", "text", "JWT audience (aud)", "", "", show={"oc_auth": "JWT auth"}),
    F("oc_jwt_validity", "integration", "number", "JWT validity (seconds)", "10", "", show={"oc_auth": "JWT auth"}),
    F("oc_jwt_kid", "integration", "text", "Key ID (kid)", "", "",
      show={"oc_auth": ["JWT auth", "OAuth2 client credentials"]}),
    F("oc_jwt_key", "integration", "file", "Signing key (PEM)", "", "Private key for JWT auth (PS/RS/ES) or for "
      "private_key_jwt client authentication. Upload one, or generate it here and give the bank the public key.",
      generate="key", show={"oc_auth": ["JWT auth", "OAuth2 client credentials"]}),
    F("oc_jwt_secret", "integration", "secret", "Shared secret (HS256)", "", "",
      show={"oc_auth": "JWT auth", "oc_jwt_alg": "HS256"}),
    F("oc_jwt_claims", "integration", "textarea", "Extra JWT claims (JSON)", "", 'Optional, e.g. {"scope": "accounts"}.',
      show={"oc_auth": "JWT auth"}),
    F("oc_cert_dn", "integration", "text", "Emulated certificate DN (x-cert-dn)", "", "Optional: sent as x-cert-dn, "
      "as Ozone does when emulating its client certificate, e.g. O=OpenBanking,OU=0015800001041RHAAY.",
      show={"oc_auth": "JWT auth"}),
    F("oc_token_url", "integration", "text", "Token endpoint (or discovery URL)", "", "", wide=True,
      show={"oc_auth": "OAuth2 client credentials"}),
    F("oc_client_id", "integration", "text", "Client ID", "", "", show={"oc_auth": "OAuth2 client credentials"}),
    F("oc_token_auth", "integration", "choice", "Client authentication", "client_secret_basic", "",
      choices=["client_secret_basic", "private_key_jwt", "tls_client_auth"], show={"oc_auth": "OAuth2 client credentials"}),
    F("oc_client_secret", "integration", "secret", "Client secret", "", "",
      show={"oc_auth": "OAuth2 client credentials", "oc_token_auth": "client_secret_basic"}),
    F("oc_scope", "integration", "text", "Scope", "", "Optional.", show={"oc_auth": "OAuth2 client credentials"}),
    F("oc_mtls", "integration", "choice", "Client certificate (mTLS)", "Generated by this tool",
      "The certificate this tool presents to Ozone Connect. Generated: a key pair and certificate made for this "
      "tenant profile; download the certificate (or a signing request for the bank's CA) below and set it up on the "
      "Ozone Connect side. Uploaded: your own. Same as the transport certificate: the one under Certificates.",
      choices=["Generated by this tool", "Uploaded", "Same as the transport certificate", "None"]),
    F("oc_mtls_cert", "integration", "file", "Client certificate", "", "PEM. With a generated key, upload the "
      "certificate the bank's CA issued from the signing request to replace the self-signed one.",
      show={"oc_mtls": ["Generated by this tool", "Uploaded"]}),
    F("oc_mtls_key", "integration", "file", "Client key", "", "", show={"oc_mtls": "Uploaded"}),
    F("oc_ca_check", "integration", "choice", "TLS certificate verification", CA_CHOICES[0],
      "How this tool verifies TLS certificates when connecting to Ozone Connect.", choices=CA_CHOICES),
    F("oc_ca_file", "integration", "file", "Ozone Connect CA file", "", "The CA chain of the Ozone Connect server (PEM).",
      show={"oc_ca_check": CA_CHOICES[2]}),
    F("oc_headers", "integration", "textarea", "Custom headers", "", "Sent with every call, one per line as "
      "Name: value (e.g. an API key: x-api-key: …). Stored as a secret.", wide=True),
    F("other_urls", "integration", "textarea", "Other URLs in scope", "", "Anything else that is part of the "
      "integration (e.g. the bank's authorisation page, a notification endpoint), one per line as Label | URL. "
      "Shown in the report.", wide=True),

    F("rs_host", "addresses", "text", "Resource server", os.getenv("OB_RS_HOST", ""),
      "Base URL of the financial institution's APIs. Not in the discovery document: suggested from its address.",
      wide=True, origin="suggested"),
    F("issuer", "addresses", "text", "Issuer", "", "", origin="discovery"),
    F("auth_endpoint", "addresses", "text", "Authorisation endpoint", "", "", origin="discovery"),
    F("token_endpoint", "addresses", "text", "Token endpoint", "", "", origin="discovery"),
    F("client_id", "addresses", "text", "Client ID", os.getenv("OB_CLIENT_ID", "")),
    F("client_auth", "addresses", "choice", "Client authentication", "tls_client_auth",
      "How the token endpoint identifies your client. Picked from the discovery document; "
      "client_secret_basic sends Authorization: Basic base64(client ID:secret).",
      choices=["tls_client_auth", "client_secret_basic", "client_secret_post"]),
    F("client_secret", "addresses", "secret", "Client secret", os.getenv("OB_CLIENT_SECRET", ""),
      "", show={"client_auth": ["client_secret_basic", "client_secret_post"]}),
    F("redirect_uri", "addresses", "text", "Redirect URL", os.getenv("OB_REDIRECT_URI", ""),
      "Where the financial institution sends the user back after approving a consent. Keep this app's own address "
      "(…/ob-callback) to capture approvals automatically; it must be registered for your client.", wide=True),
    F("response_type", "addresses", "choice", "Response type", "code id_token", choices=["code id_token", "code"]),
    F("hh_url", "addresses", "text", "FI-facing authorisation server URL", "", "The authorisation server the "
      "financial institution calls during the consent journey, e.g. https://hh-pub.<environment>. /auth is added to it.", wide=True, show={"auth_methods": "has:headless"}),
    F("cm_url", "addresses", "text", "FI-facing Consent Manager URL", "", "The Consent Manager the financial institution "
      "calls, including its version, "
      "e.g. https://cm-pub.<environment>/v2025.26. /consents/{consentId} is added to it.", wide=True,
      show={"auth_methods": "has:headless"}),
    F("psu_user_id", "addresses", "text", "PSU user ID", "", "The test PSU that authorises the consents, sent as "
      "psuIdentifiers.userId. Keep it the same for the same PSU.", show={"auth_methods": "has:headless"}),
    F("psu_account_ids", "addresses", "text", "Account IDs", "", "The PSU's internal account IDs, comma-separated, "
      "sent as accountIds. AIS consents get all of them. Payment and funds confirmation consents get the first one "
      "(the debtor account).", show={"auth_methods": "has:headless"}),
    F("hh_mtls", "addresses", "choice", "Client certificate (mTLS)", "Same as the transport certificate",
      "The certificate presented to the FI-facing authorisation server and Consent Manager (the financial "
      "institution's client certificate for Ozone). "
      "Server certificates are checked as set under TLS certificate verification (Certificates).",
      choices=["Same as the transport certificate", "Uploaded", "None"], show={"auth_methods": "has:headless"}),
    F("hh_mtls_cert", "addresses", "file", "Client certificate", "", "PEM.",
      show={"auth_methods": "has:headless", "hh_mtls": "Uploaded"}),
    F("hh_mtls_key", "addresses", "file", "Client key", "",
      "", show={"auth_methods": "has:headless", "hh_mtls": "Uploaded"}),
    F("hh_headers", "addresses", "textarea", "Extra headers", "", "Sent with every FI-facing authorisation server and "
      "Consent Manager call, one per line as Name: value (e.g. Authorization: Bearer …). Stored as a secret.", wide=True,
      show={"auth_methods": "has:headless"}),
    F("sign_auth_requests", "addresses", "check", "Sign authorisation requests", "Yes",
      "Yes: the request object is signed with the tenant’s signing key (PS256), as FAPI requires. No: it is sent "
      "unsigned (alg none, ending in a dot), for servers registered to accept that. Applies to Browser redirect "
      "and Ozone headless; FAPI security checks always sign."),
    F("sign_payments", "addresses", "check", "Sign payment requests", "No",
      "Sign end-to-end payment requests with the tenant’s signing key (x-jws-signature)."),
    F("oc_enabled", "addresses", "check", "Integration testing", "No",
      "Also test the financial institution's integration with the platform (for Ozone: its Ozone Connect "
      "implementation). Adds the Integration settings below and the Ozone Connect APIs."),

    F("ca_check", "certificates", "choice", "TLS certificate verification", CA_CHOICES[0],
      "How this tool checks the financial institution's server certificates. Choose 'Accept self-signed "
      "certificates' when they can't be traced to a publicly trusted root CA.", choices=CA_CHOICES),
    F("ca_file", "certificates", "file", "CA file", "", "The financial institution's CA chain (PEM).",
      show={"ca_check": CA_CHOICES[2]}),
    F("mtls_cert", "certificates", "file", "Transport certificate", "", "PEM. Leave empty if the financial institution doesn't use mTLS."),
    F("mtls_key", "certificates", "file", "Transport key", ""),
    F("signing_key", "certificates", "file", "Signing key", "", "Signs request objects and payment requests."),
    F("signing_kid", "certificates", "text", "Signing key ID (kid)", os.getenv("OB_SIGNING_KID", "")),
    F("jws_iss", "certificates", "text", "Signature issuer", os.getenv("OB_JWS_ISS", ""),
      "<org-id>/<software-statement-id>; only for signed payment requests."),

    F("test_ais", "capabilities", "check", "AIS", "Yes", "Account information: accounts, balances, transactions…"),
    F("test_pis", "capabilities", "check", "PIS", "No", "Payment initiation: domestic payment consents and payments"),
    F("test_cof", "capabilities", "check", "CoF", "No", "Confirmation of funds for card-based payment instrument issuers"),
    F("version", "capabilities", "choice", "OB standard", os.getenv("OB_VERSION", "4.0"),
      "Sets the API paths and payload formats. Standards marked WIP are unavailable.",
      choices=["3.1", "4.0"], choice_labels={"3.1": "UK Open Banking - 3.1.11", "4.0": "UK Open Banking - 4.0.1"},
      upcoming_choices=["EU Berlin Group - 1.3.12", "KSA standard", "Bahrain standard", "CDR standard"]),


    F("ais_endpoints", "AIS", "endpoints", "Supported APIs", default_endpoints("AIS")),

    F("pis_endpoints", "PIS", "endpoints", "Supported APIs", default_endpoints("PIS")),

    F("cof_endpoints", "CoF", "endpoints", "Supported APIs", default_endpoints("CoF")),
]
FIELDS = {f["key"]: f for f in SCHEMA}
SECRET_KEYS = {k for k, f in FIELDS.items() if f["kind"] == "secret"} | {"aisp_more_tokens", "pisp_authorised", "oc_headers", "hh_headers"}
FILE_KEYS = [k for k, f in FIELDS.items() if f["kind"] == "file"]
PRIVATE_KEY_FILES = ("mtls_key", "signing_key", "oc_jwt_key", "oc_mtls_key", "hh_mtls_key")


def fpath(p):
    """Where a stored certificate/key path is on this machine. New uploads are stored relative to the data
    folder (certs/<tenant>/...), so the data can move between machines and into Docker; older absolute
    paths are looked up again under this data folder's certs/."""
    if not p:
        return p
    if not os.path.isabs(p):
        return os.path.join(WORKDIR, p)
    if "/certs/" in p:  # prefer this data folder's copy (data moved between machines or into Docker)
        alt = os.path.join(CERTS_DIR, *p.split("/certs/", 1)[1].split("/"))
        if os.path.exists(alt):
            return alt
    return p


def _write_private(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(text)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def slug(name):
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s[:40] or "tenant"


# ------------------------------------------------------------------ tenants ----
def _load_all():
    if os.path.exists(TENANTS_FILE):
        with open(TENANTS_FILE) as fh:
            return json.load(fh)
    data = {"tenants": {}}
    if os.path.exists(LEGACY_SETTINGS):  # one-off migration from the single-settings version
        try:
            with open(LEGACY_SETTINGS) as fh:
                data["tenants"]["default"] = _from_legacy(json.load(fh))
        except Exception:  # noqa: BLE001
            pass
    return data


def _save_all(data):
    with _lock:
        _write_private(TENANTS_FILE, json.dumps(data, indent=2))


def _from_legacy(old):
    t = new_tenant_values("Default")
    t.update({k: v for k, v in old.items() if k in FIELDS})
    scope = old.get("scope", "AIS only")
    t["test_ais"] = "Yes" if scope != "PIS only" else "No"
    t["test_pis"] = "Yes" if scope != "AIS only" else "No"
    mode = old.get("token_mode", MANUAL)
    t["ais_source"] = t["pis_source"] = mode if mode in SOURCES else MANUAL
    if old.get("ca_check"):
        t["ca_check"] = ca_mode(old["ca_check"])
    t["complete"] = True
    return t


def new_tenant_values(name=""):
    return {**{k: f["default"] for k, f in FIELDS.items()}, "name": name, "complete": False, "discovery": {}}


def list_tenants():
    data, out = _load_all(), []
    for tid, t in data["tenants"].items():
        areas = [a for a in AREAS if t.get("test_" + a.lower()) == "Yes"]
        full = {**_migrate_tenant(t), "_id": tid}
        issues = validate_tenant(full)
        version = full["version"]
        out.append({"id": tid, "name": t.get("name") or tid, "rs_host": t.get("rs_host", ""), "areas": areas,
                    "complete": bool(t.get("complete")) and not issues, "issues": issues,
                    "profiles": len([p for p in _load_profiles()["profiles"].values() if p.get("tenant") == tid]),
                    "apis": {a: len([k for k in (t.get(a.lower() + "_endpoints") or "").split(",") if k]) for a in areas},
                    "version": version, "scopes": tenant_scopes(full),
                    "standard_label": FIELDS["version"]["choice_labels"].get(version, ""),
                    "integration": oc_enabled(full), "oc_base_uri": t.get("oc_base_uri", ""),
                    })
    return sorted(out, key=lambda x: x["name"].lower())


def _migrate_tenant(raw):
    t = {**new_tenant_values(), **raw}
    t["sign_payments"] = "Yes" if t.get("sign_payments") == "Yes" else "No"
    t["sign_auth_requests"] = "No" if t.get("sign_auth_requests") == "No" else "Yes"
    if "oc_enabled" not in raw and raw.get("mode") == "Integration":   # older profiles: testing mode on the tenant
        t["oc_enabled"] = "Yes"
    if "oc_ca_check" not in raw and raw.get("oc_base_uri"):
        t["oc_ca_check"] = ca_mode(raw.get("ca_check"))
        t["oc_ca_file"] = raw.get("ca_file", "")
    if "oc_mtls" not in raw and raw.get("oc_base_uri"):
        t["oc_mtls"] = "Same as the transport certificate" if raw.get("mtls_cert") else "None"
    if not raw.get("auth_methods"):   # before the three-way choice: paste and redirect, plus headless if it was picked
        t["auth_methods"] = ",".join(auth_methods({"auth_method": raw.get("auth_method")}))
    t.pop("mode", None)
    t.pop("auth_method", None)
    return t


def get_tenant(tid):
    t = _load_all()["tenants"].get(tid)
    if t is None:
        raise KeyError(f"Unknown tenant: {tid}")
    t = _migrate_tenant(t)
    t["ca_check"] = ca_mode(t.get("ca_check"))
    t["pis_endpoints"] = migrate_pis_keys(t.get("pis_endpoints"))
    return t


def save_tenant(tid, values):
    """Create (tid=None) or update a tenant. Returns (tid, values)."""
    data = _load_all()
    clean = {k: ("" if v is None else str(v)) for k, v in values.items() if k in FIELDS}
    if not tid:
        base = slug(clean.get("name"))
        tid, n = base, 2
        while tid in data["tenants"]:
            tid, n = f"{base}-{n}", n + 1
        current = new_tenant_values()
    else:
        current = {**new_tenant_values(), **data["tenants"].get(tid, {})}
    current.update(clean)
    if "complete" in values:
        current["complete"] = bool(values["complete"])
    if isinstance(values.get("discovery"), dict):
        current["discovery"] = values["discovery"]
    data["tenants"][tid] = current
    _save_all(data)
    return tid, current


def delete_tenant(tid):
    for p in [pid for pid, p in _load_profiles()["profiles"].items() if p.get("tenant") == tid]:
        delete_profile(p)
    data = _load_all()
    data["tenants"].pop(tid, None)
    _save_all(data)


def resolve_tenant(name_or_id=None):
    """Pick a tenant by id or name; with nothing given, the only (or first complete) tenant."""
    tenants = list_tenants()
    if name_or_id:
        for t in tenants:
            if name_or_id in (t["id"], t["name"]):
                return t["id"]
        raise KeyError(f"No tenant called '{name_or_id}'. Saved tenants: {', '.join(t['name'] for t in tenants) or 'none'}")
    complete = [t for t in tenants if t["complete"]] or tenants
    if not complete:
        raise KeyError("No tenant profiles yet: open Tenant profiles and create one.")
    return complete[0]["id"]


def validate_tenant(t, scope=None):
    """Problems with the tenant itself (what the financial institution is), as human-readable messages.
    scope: only what a test in that testing scope (E2E or Integration) needs; None: every scope the tenant has."""
    scopes = [scope] if scope else tenant_scopes(t)
    issues = []
    if "E2E" in scopes:
        issues += validate_e2e(t)
    if "Integration" in scopes:
        issues += [i for i in validate_integration(t) if i not in issues]
    return issues


def validate_e2e(t):
    issues = []
    if not t.get("rs_host"):
        issues.append("Resource server is empty (Connections).")
    areas = [a for a in AREAS if t.get("test_" + a.lower()) == "Yes"]
    if not areas:
        issues.append("No area selected (Supported APIs).")
    for a in areas:
        if not keys_for("E2E", (t.get(a.lower() + "_endpoints") or "").split(",")):
            issues.append(f"{a}: no supported APIs ticked.")
    if t.get("client_auth") in ("client_secret_basic", "client_secret_post") and not t.get("client_secret"):
        issues.append("Client secret is empty (Connections).")
    if ca_mode(t.get("ca_check")) == CA_CHOICES[2] and not t.get("ca_file"):
        issues.append("CA file not uploaded (Certificates).")
    if "PIS" in areas and t.get("sign_payments") == "Yes" and not t.get("signing_key"):
        issues.append("Payment signing needs a signing key (Certificates).")
    if needs_authorise_endpoint(t) and not t.get("auth_endpoint"):
        issues.append("Authorisation endpoint is empty (Connections). Needed for Browser redirect and Ozone headless.")
    if headless(t):
        for k in ("hh_url", "cm_url", "psu_user_id", "psu_account_ids"):
            if not (t.get(k) or "").strip():
                issues.append(f"Ozone headless: {FIELDS[k]['label']} is empty (Connections).")
        if t.get("hh_mtls") == "Uploaded" and not (t.get("hh_mtls_cert") and t.get("hh_mtls_key")):
            issues.append("Ozone headless: upload the client certificate and key (Certificates).")
    return issues


def validate_integration(t):
    issues = []
    if not oc_enabled(t):
        return ["Integration testing isn't switched on (Connections)."]
    if not (t.get("oc_base_uri") or "").startswith(("http://", "https://")):
        issues.append("Ozone Connect base URL is empty or not a URL (Integration).")
    if not t.get("oc_aspsp_id"):
        issues.append("Provider ID (o3-aspsp-id) is empty (Integration).")
    auth = t.get("oc_auth") or "None"
    if auth == "JWT auth":
        alg = t.get("oc_jwt_alg") or "PS256"
        if alg == "HS256" and not t.get("oc_jwt_secret"):
            issues.append("JWT auth with HS256 needs the shared secret (Integration).")
        if alg not in ("HS256", "none") and not t.get("oc_jwt_key"):
            issues.append(f"JWT auth with {alg} needs the signing key (Integration).")
    if auth == "OAuth2 client credentials":
        if not t.get("oc_token_url") or not t.get("oc_client_id"):
            issues.append("OAuth2 needs the token endpoint and the client ID (Integration).")
        m = t.get("oc_token_auth") or "client_secret_basic"
        if m == "client_secret_basic" and not t.get("oc_client_secret"):
            issues.append("OAuth2 client_secret_basic needs the client secret (Integration).")
        if m == "private_key_jwt" and not t.get("oc_jwt_key"):
            issues.append("OAuth2 private_key_jwt needs the signing key (Integration).")
        if m == "tls_client_auth" and not (t.get("mtls_cert") and t.get("mtls_key")):
            issues.append("OAuth2 tls_client_auth needs the transport certificate and key (Certificates).")
    mtls = t.get("oc_mtls") or "None"
    if mtls in ("Generated by this tool", "Uploaded") and not (t.get("oc_mtls_cert") and t.get("oc_mtls_key")):
        issues.append("Client certificate (mTLS) not set: " + ("generate it" if mtls.startswith("Generated")
                                                              else "upload the certificate and key") + " (Integration).")
    if ca_mode(t.get("oc_ca_check")) == CA_CHOICES[2] and not t.get("oc_ca_file"):
        issues.append("Ozone Connect CA file not uploaded (Integration).")
    if mtls == "Same as the transport certificate" and not (t.get("mtls_cert") and t.get("mtls_key")):
        issues.append("Client certificate (mTLS): the transport certificate and key aren't uploaded (Certificates).")
    for line in (t.get("oc_headers") or "").splitlines():
        if line.strip() and ":" not in line:
            issues.append("A custom header isn't in Name: value format (Integration).")
    if t.get("oc_jwt_claims"):
        try:
            if not isinstance(json.loads(t["oc_jwt_claims"]), dict):
                raise ValueError
        except ValueError:
            issues.append("Extra JWT claims must be a JSON object (Integration).")
    areas = [a for a in INTEGRATION_AREAS if t.get("test_" + a.lower()) == "Yes"]
    if not areas:
        issues.append("No AIS or PIS area selected (Supported APIs).")
    for a in areas:
        if not keys_for("Integration", (t.get(a.lower() + "_endpoints") or "").split(",")):
            issues.append(f"{a}: no Ozone Connect APIs ticked.")
    return issues


def other_urls(t):
    out = []
    for line in (t.get("other_urls") or "").splitlines():
        if not line.strip():
            continue
        label, _, url = line.partition("|") if "|" in line else ("Other URL", "", line)
        out.append({"label": label.strip() or "Other URL", "url": url.strip()})
    return out


# --------------------------------------------------------- import / export ----
def export_tenant(tid, include_secrets):
    t = get_tenant(tid)
    out = {"_about": "Open Banking stress test tenant. Import it on the Tenants page.", "name": t.get("name")}
    for step in STEPS:
        sec = {}
        for f in SCHEMA:
            if f["step"] != step["id"] or f["key"] == "name":
                continue
            v = t.get(f["key"], "")
            if f["key"] in SECRET_KEYS and not include_secrets:
                v = ""
            if f["kind"] == "file" and v:
                v = os.path.basename(v)
            sec[f["key"]] = v
        if sec:
            out[step["title"]] = sec
    if include_secrets:
        files = {}
        for k in FILE_KEYS:
            p = fpath(t.get(k))
            if p and os.path.exists(p):
                with open(p) as fh:
                    files[k] = {"name": os.path.basename(p), "pem": fh.read()}
        if files:
            out["files"] = files
    return yaml.safe_dump(out, sort_keys=False, allow_unicode=True, width=120)


def import_tenant(text, tid=None):
    """Create a new tenant (or update tid) from an exported YAML/JSON. Returns (tid, notes)."""
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError("The config must be a YAML or JSON object.")
    flat = {}
    for k, v in data.items():
        if isinstance(v, dict) and k != "files":
            flat.update({kk: vv for kk, vv in v.items() if kk in FIELDS and kk not in FILE_KEYS})
        elif k in FIELDS and k not in FILE_KEYS:
            flat[k] = v
    flat = {k: v for k, v in flat.items() if v is not None}
    tid, _ = save_tenant(tid, flat)
    notes = []
    for k, f in (data.get("files") or {}).items():
        if k in FILE_KEYS and isinstance(f, dict) and f.get("pem"):
            info = save_upload(tid, k, f["pem"].encode())
            notes.append(f"{FIELDS[k]['label']}: {info['summary']}")
    return tid, notes


# ------------------------------------------------------------- certificates ----
def describe_file(key, path):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    if not path:
        return {"ok": None, "summary": "Not uploaded"}
    path = fpath(path)
    if not os.path.exists(path):
        return {"ok": False, "summary": f"File not found: {path}. Upload it again."}
    try:
        data = open(path, "rb").read()
    except OSError as e:
        return {"ok": False, "summary": f"Can't read the file ({e.strerror}). Upload it again."}
    try:
        if key in PRIVATE_KEY_FILES:
            if b"ENCRYPTED" in data:
                return {"ok": False, "summary": "Key is password-protected; remove the password first."}
            k = serialization.load_pem_private_key(data, None)
            size = getattr(k, "key_size", None) or getattr(getattr(k, "curve", None), "key_size", None)
            return {"ok": True, "summary": f"Private key ({size}-bit)" if size else "Private key"}
        certs = x509.load_pem_x509_certificates(data)
        c = certs[0]
        exp = c.not_valid_after_utc
        days = (exp - datetime.now(timezone.utc)).days
        summary = f"{len(certs)} certificate(s) · {c.subject.rfc4514_string()[:70]} · expires {exp:%d %b %Y}"
        if days < 0:
            return {"ok": False, "summary": summary + " (EXPIRED)"}
        return {"ok": True, "summary": summary + (f" ({days} days left)" if days < 30 else "")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "summary": f"Not a readable PEM file: {str(e)[:120]}"}


def cert_key_match(cert_path, key_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    try:
        c = x509.load_pem_x509_certificates(open(fpath(cert_path), "rb").read())[0]
        k = serialization.load_pem_private_key(open(fpath(key_path), "rb").read(), None)
        fmt = (serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        return c.public_key().public_bytes(*fmt) == k.public_key().public_bytes(*fmt)
    except Exception:  # noqa: BLE001
        return None


def save_upload(tid, key, content: bytes):
    if key not in FILE_KEYS:
        raise ValueError("Unknown file slot")
    if b"-----BEGIN" not in content:
        raise ValueError("Please upload a PEM file (text starting with -----BEGIN). "
                         "Convert .p12/.pfx/.cer files with openssl first.")
    ext = ".key" if key in PRIVATE_KEY_FILES else ".pem"
    rel = os.path.join("certs", tid, f"{key}{ext}")
    with _lock:
        _write_private(os.path.join(WORKDIR, rel), content.decode())
    save_tenant(tid, {key: rel})
    info = describe_file(key, rel)
    info["path"] = rel
    return info


def file_status(t):
    out = {k: {**describe_file(k, t.get(k)), "path": t.get(k, "")} for k in FILE_KEYS}
    if t.get("mtls_cert") and t.get("mtls_key"):
        m = cert_key_match(t["mtls_cert"], t["mtls_key"])
        if m is False:
            out["mtls_key"].update(ok=False, summary=out["mtls_key"]["summary"] + " · does NOT match the certificate")
        elif m:
            out["mtls_key"]["summary"] += " · matches the certificate"
    if t.get("oc_mtls_cert") and t.get("oc_mtls_key"):
        m = cert_key_match(t["oc_mtls_cert"], t["oc_mtls_key"])
        if m is False:
            out["oc_mtls_cert"].update(ok=False, summary=out["oc_mtls_cert"]["summary"] + " · does NOT match the key")
    return out


# ------------------------------------------------ the tool's Ozone Connect credentials ----
# What the bank sets up on its Ozone Connect side so it accepts this tool's calls: the client certificate (mTLS)
# and, for JWT auth or private_key_jwt, the public key that verifies the tool's signatures. Private keys never
# leave this machine; only certificates, signing requests and public keys can be downloaded.
OC_CERT_DAYS = 365


def _b64u(n_or_bytes):
    import base64
    b = n_or_bytes if isinstance(n_or_bytes, bytes) else n_or_bytes.to_bytes((n_or_bytes.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def public_jwk(public_key):
    """JWK (no kid) and its RFC 7638 thumbprint for an RSA or EC public key."""
    import hashlib
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    if isinstance(public_key, rsa.RSAPublicKey):
        n = public_key.public_numbers()
        jwk = {"e": _b64u(n.e), "kty": "RSA", "n": _b64u(n.n)}
    elif isinstance(public_key, ec.EllipticCurvePublicKey):
        n, size = public_key.public_numbers(), (public_key.curve.key_size + 7) // 8
        jwk = {"crv": {256: "P-256", 384: "P-384", 521: "P-521"}[public_key.curve.key_size], "kty": "EC",
               "x": _b64u(n.x.to_bytes(size, "big")), "y": _b64u(n.y.to_bytes(size, "big"))}
    else:
        raise ValueError("Only RSA and EC keys are supported.")
    thumb = _b64u(hashlib.sha256(json.dumps(jwk, separators=(",", ":"), sort_keys=True).encode()).digest())
    return jwk, thumb


def _oc_subject(t):
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Ozone Attestation"),
                      x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, (t.get("name") or "tenant")[:64]),
                      x509.NameAttribute(NameOID.COMMON_NAME, ("ozone-attestation-" + slug(t.get("name")))[:64])])


def oc_generate(tid, what):
    """Generate the tool's client certificate ('cert') or JWT signing key ('key') for this tenant profile."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    t = get_tenant(tid)
    pem_key = lambda k: k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode()
    if what == "cert":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = datetime.now(timezone.utc)
        subject = _oc_subject(t)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=OC_CERT_DAYS))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True, content_commitment=False,
                                             data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                             crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
                .sign(key, hashes.SHA256()))
        rel_key, rel_cert = os.path.join("certs", tid, "oc_mtls_key.key"), os.path.join("certs", tid, "oc_mtls_cert.pem")
        with _lock:
            _write_private(os.path.join(WORKDIR, rel_key), pem_key(key))
            _write_private(os.path.join(WORKDIR, rel_cert), cert.public_bytes(serialization.Encoding.PEM).decode())
        save_tenant(tid, {"oc_mtls_key": rel_key, "oc_mtls_cert": rel_cert, "oc_mtls": "Generated by this tool"})
        return "A new client certificate was generated. Give the bank the certificate (or the signing request)."
    if what == "key":
        alg = t.get("oc_jwt_alg") or "PS256"
        if alg in ("HS256", "none"):
            raise ValueError(f"{alg} doesn't use a key pair. Choose PS256, RS256 or ES256 first.")
        key = ec.generate_private_key(ec.SECP256R1()) if alg == "ES256" else \
            rsa.generate_private_key(public_exponent=65537, key_size=2048)
        rel = os.path.join("certs", tid, "oc_jwt_key.key")
        with _lock:
            _write_private(os.path.join(WORKDIR, rel), pem_key(key))
        _, thumb = public_jwk(key.public_key())
        save_tenant(tid, {"oc_jwt_key": rel, "oc_jwt_kid": thumb})
        return f"A new {alg} signing key was generated (kid {thumb}). Give the bank the public key (JWKS or PEM)."
    raise ValueError("Unknown credential")


def ensure_oc_cert(tid):
    """With integration testing on and a generated certificate chosen, make one the first time."""
    t = get_tenant(tid)
    if oc_enabled(t) and (t.get("oc_mtls") or "") == "Generated by this tool" and not t.get("oc_mtls_key"):
        oc_generate(tid, "cert")


def _oc_cert_paths(t):
    mode = t.get("oc_mtls") or "None"
    if mode == "Same as the transport certificate":
        return t.get("mtls_cert"), t.get("mtls_key")
    if mode in ("Generated by this tool", "Uploaded"):
        return t.get("oc_mtls_cert"), t.get("oc_mtls_key")
    return None, None


def oc_verify(t):
    """requests' verify= for the Ozone Connect server."""
    return _verify({"ca_check": t.get("oc_ca_check"), "ca_file": t.get("oc_ca_file")})


def oc_client_cert(t):
    """(cert, key) file paths for requests' cert= when calling Ozone Connect, or None."""
    c, k = _oc_cert_paths(t)
    return (fpath(c), fpath(k)) if c and k and os.path.exists(fpath(c)) and os.path.exists(fpath(k)) else None


def _jwt_public(t):
    from cryptography.hazmat.primitives import serialization
    p = fpath(t.get("oc_jwt_key"))
    if not p or not os.path.exists(p):
        return None
    try:
        return serialization.load_pem_private_key(open(p, "rb").read(), None).public_key()
    except Exception:  # noqa: BLE001
        return None


def oc_credentials(t):
    """What to give the bank, as shown on the Integration step and in the setup sheet."""
    import hashlib
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    out = {"mtls": t.get("oc_mtls") or "None", "cert": None, "key": None}
    c, k = _oc_cert_paths(t)
    if c and os.path.exists(fpath(c)):
        try:
            cert = x509.load_pem_x509_certificates(open(fpath(c), "rb").read())[0]
            der = cert.public_bytes(serialization.Encoding.DER)
            out["cert"] = {
                "subject": cert.subject.rfc4514_string(), "issuer": cert.issuer.rfc4514_string(),
                "self_signed": cert.subject == cert.issuer, "serial": format(cert.serial_number, "X"),
                "not_before": cert.not_valid_before_utc.strftime("%d %b %Y"),
                "not_after": cert.not_valid_after_utc.strftime("%d %b %Y"),
                "sha256": ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest()),
                "can_csr": bool(k and os.path.exists(fpath(k))) and out["mtls"] != "Same as the transport certificate"}
        except Exception as e:  # noqa: BLE001
            out["cert"] = {"error": f"Can't read the certificate: {str(e)[:100]}"}
    if (t.get("oc_auth") == "JWT auth" and (t.get("oc_jwt_alg") or "PS256") not in ("HS256", "none")) or \
            (t.get("oc_auth") == "OAuth2 client credentials" and t.get("oc_token_auth") == "private_key_jwt"):
        pub = _jwt_public(t)
        out["key"] = {"needed": True, "alg": t.get("oc_jwt_alg") or "PS256", "kid": t.get("oc_jwt_kid", "")}
        if pub is not None:
            jwk, thumb = public_jwk(pub)
            out["key"].update(kty=jwk["kty"], thumbprint=thumb,
                              size=getattr(pub, "key_size", None) or pub.curve.key_size)
    out["jwt"] = ({"iss": t.get("oc_jwt_iss", ""), "sub": t.get("oc_jwt_sub", ""), "aud": t.get("oc_jwt_aud", ""),
                   "alg": t.get("oc_jwt_alg") or "PS256", "cert_dn": t.get("oc_cert_dn", "")}
                  if t.get("oc_auth") == "JWT auth" else None)
    return out


def oc_download(t, kind):
    """(filename, mimetype, content) of a public credential. Private keys are never offered."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    base = "ozone-attestation-" + slug(t.get("name"))
    c, k = _oc_cert_paths(t)
    if kind == "cert":
        if not c or not os.path.exists(fpath(c)):
            raise ValueError("No client certificate yet.")
        return base + "-client-cert.pem", "application/x-pem-file", open(fpath(c)).read()
    if kind == "csr":
        if not k or not os.path.exists(fpath(k)):
            raise ValueError("No client key yet: generate the certificate first.")
        key = serialization.load_pem_private_key(open(fpath(k), "rb").read(), None)
        csr = x509.CertificateSigningRequestBuilder().subject_name(_oc_subject(t)).sign(key, hashes.SHA256())
        return base + "-client.csr", "application/pkcs10", csr.public_bytes(serialization.Encoding.PEM).decode()
    pub = _jwt_public(t)
    if kind in ("public-key", "jwks"):
        if pub is None:
            raise ValueError("No signing key yet.")
        if kind == "public-key":
            return base + "-signing-public.pem", "application/x-pem-file", pub.public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        jwk, thumb = public_jwk(pub)
        jwk = {**jwk, "kid": t.get("oc_jwt_kid") or thumb, "use": "sig", "alg": t.get("oc_jwt_alg") or "PS256"}
        return base + "-jwks.json", "application/json", json.dumps({"keys": [jwk]}, indent=2)
    if kind == "setup":
        return base + "-ozone-connect-setup.txt", "text/plain", oc_setup_sheet(t)
    raise ValueError("Unknown download")


def oc_setup_sheet(t):
    """Plain-text sheet for the bank: how this tool calls its Ozone Connect and what to set up to accept it."""
    cr = oc_credentials(t)
    L = [f"Ozone Attestation · Ozone Connect set-up for {t.get('name')}",
         f"Generated {datetime.now(timezone.utc):%d %b %Y %H:%M} UTC", "",
         "This tool calls your Ozone Connect the way the Ozone platform does. To accept its calls in the test",
         "environment, set up the following on the Ozone Connect side.", "",
         f"Ozone Connect base URL : {t.get('oc_base_uri') or '(not set)'}",
         f"AIS base path          : {t.get('oc_ais_path') or '(none)'}",
         f"PIS base path          : {t.get('oc_pis_path') or '(none)'}",
         f"Provider (o3-aspsp-id) : {t.get('oc_aspsp_id') or '(not set)'}", "",
         "1. Client certificate (mTLS)"]
    if cr["cert"] and not cr["cert"].get("error"):
        x = cr["cert"]
        L += [f"   Source      : {cr['mtls']}", f"   Subject     : {x['subject']}", f"   Issuer      : {x['issuer']}"
              + (" (self-signed: trust this certificate itself)" if x["self_signed"] else ""),
              f"   Serial      : {x['serial']}", f"   Valid       : {x['not_before']} to {x['not_after']}",
              f"   SHA-256     : {x['sha256']}",
              "   File        : the client certificate (PEM) downloaded with this sheet"
              + (" or, to issue one from your CA, the signing request (CSR)" if x.get("can_csr") else "")]
    else:
        L += ["   None: this tool doesn't present a client certificate." if cr["mtls"] == "None"
              else "   Not set yet."]
    L += ["", f"2. Authentication: {t.get('oc_auth') or 'None'}"]
    if cr["jwt"]:
        j = cr["jwt"]
        L += [f"   A JWT in Authorization: Bearer <jwt>, alg {j['alg']}, iss {j['iss'] or '-'}, sub {j['sub'] or '-'}, "
              f"aud {j['aud'] or '-'}, valid {t.get('oc_jwt_validity') or 10} s."]
        if j["cert_dn"]:
            L += [f"   x-cert-dn: {j['cert_dn']}"]
    if t.get("oc_auth") == "OAuth2 client credentials":
        L += [f"   Client-credentials token from {t.get('oc_token_url') or '(not set)'}, client ID "
              f"{t.get('oc_client_id') or '(not set)'}, client authentication {t.get('oc_token_auth')}."]
    if cr["key"]:
        k = cr["key"]
        L += [f"   Signature verification key: {k['alg']}, kid {k['kid'] or '(none)'}"
              + (f", {k.get('kty')} {k.get('size')}-bit, JWK thumbprint {k.get('thumbprint')}" if k.get("thumbprint")
                 else " (not generated or uploaded yet)"),
              "   File: the JWKS (or public key PEM) downloaded with this sheet"]
    hdrs = [ln.split(":", 1)[0].strip() for ln in (t.get("oc_headers") or "").splitlines() if ":" in ln]
    L += ["", "3. Custom headers sent with every call: " + (", ".join(hdrs) if hdrs else "none") +
          (" (values agreed separately)" if hdrs else ""), "",
          "4. Context headers: o3-aspsp-id, o3-provider-id, o3-caller-org-id, o3-caller-client-id,",
          "   o3-caller-software-statement-id, o3-api-uri, o3-api-operation, o3-consent-id, o3-caller-interaction-id,",
          "   o3-ozone-interaction-id, o3-psu-identifier (Base64 JSON), o3-caller-api-version.", ""]
    others = other_urls(t)
    if others:
        L += ["Other URLs in scope:"] + [f"   {u['label']}: {u['url']}" for u in others] + [""]
    L += ["Private keys stay with Ozone Attestation and are never shared."]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- discovery ----
def ca_mode(value):
    return CA_LEGACY.get(value, value) if value else CA_CHOICES[0]


def _verify(t):
    mode = ca_mode(t.get("ca_check"))
    if mode == CA_CHOICES[1]:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        return False
    if mode == CA_CHOICES[2] and t.get("ca_file"):
        return fpath(t["ca_file"])
    return True


def suggest_api_host(discovery_url):
    """API hosts aren't published in discovery; suggest rs1.<rest of the discovery host>."""
    import ipaddress
    host = urllib.parse.urlsplit(discovery_url).hostname or ""
    try:
        ipaddress.ip_address(host)
        return ""  # an IP address has no prefix to swap
    except ValueError:
        pass
    parts = host.split(".")
    if len(parts) > 2:
        return "https://" + ".".join(["rs1"] + parts[1:])
    return ""


def fetch_discovery(url, ca_check="", ca_file=""):
    if not url:
        raise ValueError("Enter the discovery URL first.")
    try:
        r = requests.get(url, verify=_verify({"ca_check": ca_check, "ca_file": ca_file}), timeout=20,
                         headers={"Accept": "application/json"})
    except requests.exceptions.SSLError as e:
        raise ValueError(f"The server's certificate couldn't be verified ({str(e)[:120]}). If the financial institution "
                         "uses self-signed certificates, set 'TLS certificate verification' to 'Accept self-signed "
                         "certificates' (Certificates step), or upload its CA file there.")
    except requests.RequestException as e:
        raise ValueError(f"Could not reach the discovery URL: {str(e)[:160]}")
    if r.status_code != 200:
        raise ValueError(f"The discovery URL returned {r.status_code}.")
    try:
        d = r.json()
    except ValueError:
        raise ValueError("The discovery URL didn't return JSON. Check it ends in /.well-known/openid-configuration.")
    aliases = d.get("mtls_endpoint_aliases") or {}
    found = {
        "issuer": d.get("issuer", ""),
        "authorization_endpoint": d.get("authorization_endpoint", ""),
        "token_endpoint": aliases.get("token_endpoint") or d.get("token_endpoint", ""),
        "token_endpoint_mtls_alias": bool(aliases.get("token_endpoint")),
        "pushed_authorization_request_endpoint": aliases.get("pushed_authorization_request_endpoint")
        or d.get("pushed_authorization_request_endpoint", ""),
        "jwks_uri": d.get("jwks_uri", ""),
        "token_endpoint_auth_methods_supported": d.get("token_endpoint_auth_methods_supported", []),
        "response_types_supported": d.get("response_types_supported", []),
        "request_object_signing_alg_values_supported": d.get("request_object_signing_alg_values_supported", []),
        "scopes_supported": d.get("scopes_supported", []),
        "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    fill = {"issuer": found["issuer"], "auth_endpoint": found["authorization_endpoint"],
            "token_endpoint": found["token_endpoint"], "rs_host": suggest_api_host(url)}
    methods = found["token_endpoint_auth_methods_supported"]
    for m in ("tls_client_auth", "client_secret_basic", "client_secret_post"):
        if m in methods:
            fill["client_auth"] = m
            break
    rt = found["response_types_supported"]
    if rt:
        fill["response_type"] = "code id_token" if "code id_token" in rt else ("code" if "code" in rt else "")
    return found, {k: v for k, v in fill.items() if v}


# -------------------------------------------------------------- token store ----
def load_tokens():
    if os.path.exists(TOKENS_FILE):
        with open(TOKENS_FILE) as fh:
            data = json.load(fh)
        if "ais" in data or "pending" in data:  # migrate the single-settings layout
            data = {"default": {"ais": data.get("ais", []), "pis": data.get("pis", []), "cof": [],
                                "pending": data.get("pending", {})}}
        return data
    return {}


def save_tokens(t):
    with _lock:
        _write_private(TOKENS_FILE, json.dumps(t, indent=2))


def update_tokens(fn):
    with _lock:
        t = load_tokens()
        fn(t)
        save_tokens(t)
        return t


def tenant_tokens(tid):
    t = load_tokens().get(tid, {})
    return {"ais": t.get("ais", []), "pis": t.get("pis", []), "cof": t.get("cof", []), "pending": t.get("pending", {})}


def _tok(t, tid):
    b = t.setdefault(tid, {})
    for k in ("ais", "pis", "cof"):
        b.setdefault(k, [])
    b.setdefault("pending", {})
    return b


# ------------------------------------------------------------- consent flow ----
class FlowError(Exception):
    pass


class AuthClient:
    """Authorisation server calls for one tenant, authenticating with the transport certificate."""

    def __init__(self, t):
        self.t = t
        self._cc = {}

    @property
    def cert(self):
        c, k = self.t.get("mtls_cert"), self.t.get("mtls_key")
        return (fpath(c), fpath(k)) if c and k else None

    @property
    def verify(self):
        return _verify(self.t)

    def endpoints(self, for_consent=False):
        d = {"issuer": self.t.get("issuer"), "authorization_endpoint": self.t.get("auth_endpoint"),
             "token_endpoint": self.t.get("token_endpoint")}
        needed = d if for_consent else {"token_endpoint": d["token_endpoint"]}
        missing = [k for k, v in needed.items() if not v]
        if missing:
            raise FlowError("Missing " + ", ".join(m.replace("_", " ") for m in missing) +
                            " (Connections). Fetch the discovery document or fill them in.")
        return d

    def _token_request(self, data):
        cid, method = self.t.get("client_id"), self.t.get("client_auth") or "tls_client_auth"
        if not cid:
            raise FlowError("Client ID is empty (Connections).")
        auth, data = None, {**data, "client_id": cid}
        if method == "tls_client_auth":
            if not self.cert:
                raise FlowError("tls_client_auth needs the transport certificate and key (Certificates).")
        else:
            if not self.t.get("client_secret"):
                raise FlowError(f"{method} needs the client secret (Connections).")
            if method == "client_secret_basic":
                # Authorization: Basic base64(client_id ":" client_secret), sent exactly as issued
                auth = (cid, self.t["client_secret"])
                data.pop("client_id")
            else:
                data["client_secret"] = self.t["client_secret"]
        try:
            r = requests.post(self.endpoints()["token_endpoint"], data=data, auth=auth, cert=self.cert,
                              verify=self.verify, timeout=30, headers={"Accept": "application/json"})
        except requests.RequestException as e:
            raise FlowError(f"Token endpoint not reachable: {e}")
        if r.status_code != 200:
            raise FlowError(f"Token endpoint returned {r.status_code}: {r.text[:300]}")
        body = r.json()
        body["expires_at"] = time.time() + int(body.get("expires_in", 300))
        return body

    def client_credentials(self, scope):
        with _lock:
            t = self._cc.get(scope)
            if t and t["expires_at"] - 30 > time.time():
                return t["access_token"]
            t = self._token_request({"grant_type": "client_credentials", "scope": scope})
            self._cc[scope] = t
            return t["access_token"]

    def exchange_code(self, code):
        return self._token_request({"grant_type": "authorization_code", "code": code,
                                    "redirect_uri": self.t.get("redirect_uri", "")})

    def refresh(self, refresh_token):
        return self._token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def authorise_url(self, consent_id, area):
        import jwt  # PyJWT
        signed = self.t.get("sign_auth_requests") != "No"
        key_path = fpath(self.t.get("signing_key"))
        if signed and (not key_path or not os.path.exists(key_path)):
            raise FlowError("The signing key is needed to sign the request object (Certificates), or set "
                            "Sign authorisation requests to No (Connections → Signing).")
        d = self.endpoints(for_consent=True)
        state, nonce = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
        scope = "openid " + SCOPE[area]
        intent = {"openbanking_intent_id": {"value": consent_id, "essential": True}}
        acr = {"essential": True, "values": ["urn:openbanking:psd2:sca", "urn:openbanking:psd2:ca"]}
        now = int(time.time())
        claims = {"iss": self.t["client_id"], "aud": d["issuer"], "client_id": self.t["client_id"],
                  "response_type": self.t.get("response_type") or "code id_token",
                  "redirect_uri": self.t.get("redirect_uri", ""), "scope": scope, "state": state, "nonce": nonce,
                  "max_age": 86400, "iat": now, "nbf": now, "exp": now + 3600, "jti": str(uuid.uuid4()),
                  "claims": {"userinfo": intent, "id_token": {**intent, "acr": acr}}}
        if signed:
            with open(key_path, "rb") as fh:
                request = jwt.encode(claims, fh.read(), algorithm="PS256",
                                     headers={"kid": self.t.get("signing_kid", ""), "typ": "JWT"})
            q = {"client_id": self.t["client_id"], "response_type": claims["response_type"], "scope": scope,
                 "redirect_uri": claims["redirect_uri"], "state": state, "nonce": nonce, "request": request}
        else:
            # Unsigned, in the minimal form banks' own test links use: alg none, an empty signature, the
            # consent in the ID token claims only, and just client_id, response_type, scope and request in the URL.
            claims = {"aud": d["issuer"], "exp": now + 500, "iss": self.t["client_id"], "scope": scope,
                      "redirect_uri": self.t.get("redirect_uri", ""), "response_type": claims["response_type"],
                      "client_id": self.t["client_id"], "nonce": nonce, "state": state, "nbf": now,
                      "claims": {"id_token": intent}}
            b64 = lambda o: base64.urlsafe_b64encode(json.dumps(o, separators=(",", ":")).encode()).rstrip(b"=").decode()
            request = b64({"alg": "none"}) + "." + b64(claims) + "."
            q = {"client_id": self.t["client_id"], "response_type": claims["response_type"], "scope": scope,
                 "request": request}
        ep = d["authorization_endpoint"]
        return ep + ("&" if "?" in ep else "?") + urllib.parse.urlencode(q, quote_via=urllib.parse.quote), state, nonce


def api_path(t, area):
    return f"/open-banking/v{t.get('version', '3.1')}/{API_SEGMENT[area]}"


def api_headers(t, token, extra=None):
    h = {"Authorization": f"Bearer {token}", "Accept": "application/json", "x-fapi-interaction-id": str(uuid.uuid4())}
    h.update(extra or {})
    return h


def ais_consent_expiration(settings, *, allow_incomplete=False):
    legacy_days = settings.get("consent_days")
    ongoing = profile_ais_consent_defaults(settings)["ais_ongoing_consent"]
    if ongoing == "Yes":
        return None
    value = settings.get("ais_expiration_date")
    now = datetime.now(timezone.utc)
    try:
        if value:
            selected = date.fromisoformat(value)
            if selected.isoformat() != value or selected < now.date():
                raise ValueError
            expires = datetime(selected.year, selected.month, selected.day, 23, 59, 59, tzinfo=timezone.utc)
        elif legacy_days:
            expires = now + timedelta(days=int(float(legacy_days)))
            if expires <= now:
                raise ValueError
        else:
            raise ValueError
    except (ValueError, OverflowError):
        if allow_incomplete:
            return None
        raise FlowError("AIS: choose an expiration date today or later, or select Ongoing consent.") from None
    return expires.isoformat(timespec="seconds")


def account_consent_body(t, *, template=False):
    import attest_schema
    json_override = t.get("ais_use_json") == "Yes" and bool(t.get("ais_consent_json"))
    allow_incomplete = template or json_override
    if profile_ais_consent_defaults(t)["ais_all_permissions"] == "Yes":
        perms = attest_schema.ais_permissions(t.get("version") or "3.1")
    else:
        perms = [p.strip() for p in (t.get("aisp_permissions") or "").replace("\n", ",").split(",") if p.strip()]
    if not perms and not allow_incomplete:
        raise FlowError("AIS: select at least one consent permission.")
    data = {"Permissions": list(dict.fromkeys(perms))}
    expiry = ais_consent_expiration(t, allow_incomplete=allow_incomplete)
    if expiry:
        data["ExpirationDateTime"] = expiry
    return apply_consent_json(t, "AIS", {"Data": data, "Risk": {}})


def _domestic_body(t):
    v4, ref = t.get("version") == "4.0", "LOADTEST"
    remittance = ({"Structured": [{"CreditorReferenceInformation": {"Reference": ref}}],
                   "Unstructured": ["Locust stress test"]} if v4 else {"Reference": ref, "Unstructured": "Locust stress test"})
    sid = lambda p: f"{p}{uuid.uuid4().hex[:30]}"[:35]
    return {"Data": {"Initiation": {
        "InstructionIdentification": sid("LT"), "EndToEndIdentification": sid("E2E"),
        "InstructedAmount": {"Amount": t.get("amount") or "1.00", "Currency": t.get("currency") or "GBP"},
        "CreditorAccount": {"SchemeName": t.get("creditor_scheme"), "Identification": t.get("creditor_id"),
                            "Name": t.get("creditor_name")},
        "RemittanceInformation": remittance}}, "Risk": json.loads(t.get("risk") or "{}")}


def cof_consent_body(t):
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")
    return apply_consent_json(t, "CoF", {"Data": {"ExpirationDateTime": expiry, "DebtorAccount": {
        "SchemeName": t.get("debtor_scheme"), "Identification": t.get("debtor_id"), "Name": t.get("debtor_name")}}})


def funds_confirmation_body(t, consent_id):
    return {"Data": {"ConsentId": consent_id, "Reference": f"LT{uuid.uuid4().hex[:12]}",
                     "InstructedAmount": {"Amount": t.get("cof_amount") or "10.00", "Currency": t.get("cof_currency") or "GBP"}}}


def body_bytes(body):
    """Request bodies are sent as compact JSON, exactly the bytes that are signed. Compact (no spaces) because some
    platforms verify x-jws-signature against a re-serialised body rather than the raw bytes."""
    return json.dumps(body, separators=(",", ":")).encode()


def jws_signature(t, body: bytes):
    """Detached JWS per OB v3.1.4+ / v4.0 (no b64 claim): header..signature"""
    if t.get("sign_payments") != "Yes" or not t.get("signing_key"):
        return None
    import jwt
    headers = {"kid": t.get("signing_kid", ""), "typ": "JOSE", "cty": "application/json",
               "http://openbanking.org.uk/iat": int(time.time()), "http://openbanking.org.uk/iss": t.get("jws_iss", ""),
               "http://openbanking.org.uk/tan": "openbanking.org.uk",
               "crit": ["http://openbanking.org.uk/iat", "http://openbanking.org.uk/iss", "http://openbanking.org.uk/tan"]}
    with open(fpath(t["signing_key"]), "rb") as fh:
        head, _, sig = jwt.api_jws.encode(body, fh.read(), algorithm="PS256", headers=headers).split(".")
    return f"{head}..{sig}"


# Data templates per payment type and version: the "Data" object of the consent request, with placeholders.
# Editable per test profile (test data), because financial institutions differ in the details they accept.
_REM3 = '{"Reference": "{{Reference}}", "Unstructured": "Locust stress test"}'
_REM4 = '{"Structured": [{"CreditorReferenceInformation": {"Reference": "{{Reference}}"}}], "Unstructured": ["Locust stress test"]}'
_CRED = '{"SchemeName": "{{CreditorScheme}}", "Identification": "{{CreditorId}}", "Name": "{{CreditorName}}"}'
_ICRED = '{"SchemeName": "{{IntlCreditorScheme}}", "Identification": "{{IntlCreditorId}}", "Name": "{{IntlCreditorName}}"}'
_IDS = '"InstructionIdentification": "{{InstructionIdentification}}", "EndToEndIdentification": "{{EndToEndIdentification}}"'


def _tpl(v4, kind):
    rem = _REM4 if v4 else _REM3
    amt = '{"Amount": "{{Amount}}", "Currency": "{{Currency}}"}'
    iamt = '{"Amount": "{{Amount}}", "Currency": "{{IntlCurrency}}"}'
    freq = ('"MandateRelatedInformation": {"Frequency": {"Type": "{{Frequency}}", "CountPerPeriod": 1, "PointInTime": "01"}}'
            if v4 else '"Frequency": "{{Frequency}}", "Reference": "{{Reference}}", "NumberOfPayments": "1"')
    rem_so = f', "RemittanceInformation": {rem}' if v4 else ""
    t = {
        "domestic": f'{{"Initiation": {{{_IDS}, "InstructedAmount": {amt}, "CreditorAccount": {_CRED}, '
                    f'"RemittanceInformation": {rem}}}}}',
        "domestic-scheduled": f'{{"Permission": "Create", "Initiation": {{{_IDS}, "RequestedExecutionDateTime": '
                              f'"{{{{ExecutionDateTime}}}}", "InstructedAmount": {amt}, "CreditorAccount": {_CRED}, '
                              f'"RemittanceInformation": {rem}}}}}',
        "domestic-standing-order": f'{{"Permission": "Create", "Initiation": {{{freq}, "FirstPaymentDateTime": '
                                   f'"{{{{FirstPaymentDateTime}}}}", "FirstPaymentAmount": {amt}, '
                                   f'"CreditorAccount": {_CRED}{rem_so}}}}}',
        "international": f'{{"Initiation": {{{_IDS}, "CurrencyOfTransfer": "{{{{IntlCurrency}}}}", '
                         f'"InstructedAmount": {iamt}, "CreditorAccount": {_ICRED}, "RemittanceInformation": {rem}}}}}',
        "international-scheduled": f'{{"Permission": "Create", "Initiation": {{{_IDS}, "RequestedExecutionDateTime": '
                                   f'"{{{{ExecutionDateTime}}}}", "CurrencyOfTransfer": "{{{{IntlCurrency}}}}", '
                                   f'"InstructedAmount": {iamt}, "CreditorAccount": {_ICRED}, '
                                   f'"RemittanceInformation": {rem}}}}}',
        "international-standing-order": f'{{"Permission": "Create", "Initiation": {{{freq}, "FirstPaymentDateTime": '
                                        f'"{{{{FirstPaymentDateTime}}}}", "CurrencyOfTransfer": "{{{{IntlCurrency}}}}", '
                                        f'"InstructedAmount": {iamt}, "CreditorAccount": {_ICRED}{rem_so}}}}}',
        "file": '{"Initiation": {"FileType": "{{FileType}}", "FileHash": "{{FileHash}}", '
                '"NumberOfTransactions": "{{NumberOfTransactions}}", "ControlSum": "{{ControlSum}}"}}',
    }
    return json.dumps(json.loads(t[kind]), indent=2)


def standard_templates():
    return {k: {"3.1": _tpl(False, k), "4.0": _tpl(True, k)} for k in PAYMENT_TYPES}


def _fill(template, values):
    out = template
    for k, v in values.items():
        token = "{{" + k + "}}"
        if k in ("ControlSum",):        # a number in the request: the quoted placeholder becomes a bare number
            out = out.replace(f'"{token}"', str(v))
        out = out.replace(token, json.dumps(str(v))[1:-1])
    return out


def payment_file(t):
    """A payment file with a few domestic payments, its content type and its totals."""
    n = max(1, min(int(float(t.get("file_transactions") or 3)), 500))
    amount = float(t.get("amount") or "1.00")
    sid = lambda p: f"{p}{uuid.uuid4().hex[:30]}"[:35]
    ftype = t.get("file_type") or "UK.OBIE.PaymentInitiation.3.1"
    if "pain.001" in ftype:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        txs = "".join(
            f"<CdtTrfTxInf><PmtId><InstrId>{sid('LT')}</InstrId><EndToEndId>{sid('E2E')}</EndToEndId></PmtId>"
            f"<Amt><InstdAmt Ccy=\"{t.get('currency') or 'GBP'}\">{amount:.2f}</InstdAmt></Amt>"
            f"<Cdtr><Nm>{t.get('creditor_name')}</Nm></Cdtr><CdtrAcct><Id><Othr><Id>{t.get('creditor_id')}</Id></Othr>"
            f"</Id></CdtrAcct></CdtTrfTxInf>" for _ in range(n))
        body = (f'<?xml version="1.0" encoding="UTF-8"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:pain.001.001.08">'
                f"<CstmrCdtTrfInitn><GrpHdr><MsgId>{sid('MSG')}</MsgId><CreDtTm>{now}</CreDtTm><NbOfTxs>{n}</NbOfTxs>"
                f"<CtrlSum>{amount * n:.2f}</CtrlSum><InitgPty><Nm>Load test</Nm></InitgPty></GrpHdr>"
                f"<PmtInf><PmtInfId>{sid('PMT')}</PmtInfId><PmtMtd>TRF</PmtMtd>{txs}</PmtInf></CstmrCdtTrfInitn></Document>")
        content, ctype = body.encode(), "text/xml"
    else:
        rem = (json.loads(_REM4.replace("{{Reference}}", "LOADTEST")) if t.get("version") == "4.0"
               else json.loads(_REM3.replace("{{Reference}}", "LOADTEST")))
        payments = [{"InstructionIdentification": sid("LT"), "EndToEndIdentification": sid("E2E"),
                     "InstructedAmount": {"Amount": f"{amount:.2f}", "Currency": t.get("currency") or "GBP"},
                     "CreditorAccount": {"SchemeName": t.get("creditor_scheme"), "Identification": t.get("creditor_id"),
                                         "Name": t.get("creditor_name")},
                     "RemittanceInformation": rem} for _ in range(n)]
        content, ctype = json.dumps({"Data": {"DomesticPayments": payments}}).encode(), "application/json"
    import base64
    import hashlib
    return {"content": content, "type": ctype, "file_type": ftype, "count": n, "control_sum": round(amount * n, 2),
            "hash": base64.b64encode(hashlib.sha256(content).digest()).decode()}


def payment_consent_body_for(t, ptype):
    """Consent request for a payment type, from the profile's template (or the standard one)."""
    if ptype == "domestic" and not (t.get("tpl_domestic") or "").strip():
        return apply_consent_json(t, "PIS", _domestic_body(t), ptype), None
    v4 = t.get("version") == "4.0"
    template = (t.get("tpl_" + ptype.replace("-", "_")) or "").strip() or _tpl(v4, ptype)
    sid = lambda p: f"{p}{uuid.uuid4().hex[:30]}"[:35]
    when = (datetime.now(timezone.utc) + timedelta(days=int(float(t.get("exec_days") or 2)))).replace(
        hour=9, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    values = {"InstructionIdentification": sid("LT"), "EndToEndIdentification": sid("E2E"),
              "Amount": t.get("amount") or "1.00", "Currency": t.get("currency") or "GBP",
              "CreditorScheme": t.get("creditor_scheme"), "CreditorId": t.get("creditor_id"),
              "CreditorName": t.get("creditor_name"), "Reference": "LOADTEST",
              "ExecutionDateTime": when, "FirstPaymentDateTime": when,
              "Frequency": (t.get("so_frequency") or "").strip() or ("MNTH" if v4 else "EvryWorkgDay"),
              "IntlCurrency": t.get("intl_currency") or "EUR", "IntlCreditorScheme": t.get("intl_creditor_scheme"),
              "IntlCreditorId": t.get("intl_creditor_id"), "IntlCreditorName": t.get("intl_creditor_name")}
    f = None
    if PAYMENT_TYPES[ptype].get("file"):
        f = payment_file(t)
        values.update(FileType=f["file_type"], FileHash=f["hash"], NumberOfTransactions=str(f["count"]),
                      ControlSum=f["control_sum"])
    try:
        data = json.loads(_fill(template, values))
    except ValueError as e:
        raise FlowError(f"The {PAYMENT_TYPES[ptype]['short']} template isn't valid JSON after filling in: {e}")
    return apply_consent_json(t, "PIS", {"Data": data, "Risk": json.loads(t.get("risk") or "{}")}, ptype), f


def payment_consent_body(t):
    return payment_consent_body_for(t, "domestic")[0]


GENERATED_CONSENT_FIELDS = {
    "InstructionIdentification", "EndToEndIdentification", "ExpirationDateTime",
    "RequestedExecutionDateTime", "FirstPaymentDateTime", "FileHash", "FileType",
    "NumberOfTransactions", "ControlSum",
}
GENERATED_VALUE = "{{generated}}"


def consent_json_defaults(body):
    if isinstance(body, list):
        return [consent_json_defaults(value) for value in body]
    if not isinstance(body, dict):
        return body
    return {key: GENERATED_VALUE if key in GENERATED_CONSENT_FIELDS else consent_json_defaults(value)
            for key, value in body.items()}


def apply_consent_json(t, area, defaults, ptype=None):
    prefix = area.lower()
    raw = t.get(prefix + "_consent_json")
    if t.get(prefix + "_use_json") != "Yes" or not raw:
        return defaults
    try:
        body = json.loads(raw)
        if ptype:
            body = body.get(ptype)
            if body is None:
                return defaults
        if not isinstance(body, dict) or not isinstance(body.get("Data"), dict):
            raise ValueError("The body must contain a Data object.")
    except (AttributeError, ValueError) as e:
        raise FlowError(f"Invalid {area} consent JSON: {e}") from e

    def materialize(value, generated):
        if value == GENERATED_VALUE:
            return generated
        if isinstance(value, dict):
            source = generated if isinstance(generated, dict) else {}
            fields = {key: materialize(child, source.get(key)) for key, child in value.items()}
            return {key: child for key, child in fields.items() if child is not None} or ({} if not value else None)
        if isinstance(value, list):
            source = generated if isinstance(generated, list) else []
            items = [materialize(item, source[i] if i < len(source) else None) for i, item in enumerate(value)]
            return [item for item in items if item is not None] or ([] if not value else None)
        return value

    result = materialize(body, defaults) or {}
    result.setdefault("Data", {})
    if area != "CoF":                  # funds-confirmation consents have no Risk block
        result.setdefault("Risk", {})
    return result


CONSENT_RESOURCE = {"AIS": ("account-access-consents", account_consent_body, False),
                    "PIS": ("domestic-payment-consents", payment_consent_body, True),
                    "CoF": ("funds-confirmation-consents", cof_consent_body, False)}


def test_connection(tid, scope=None):
    t = get_tenant(tid)
    scopes = tenant_scopes(t)
    if scope:
        if scope not in scopes:
            raise ValueError("This testing mode is not enabled for the tenant.")
        scopes = [scope]
    files = file_status(t)
    if scopes == ["E2E"]:
        files = {k: st for k, st in files.items() if not k.startswith("oc_")}
    elif scopes == ["Integration"]:
        shared = set()
        if t.get("oc_mtls") == "Same as the transport certificate" or (
                t.get("oc_auth") == "OAuth2 client credentials" and t.get("oc_token_auth") == "tls_client_auth"):
            shared.update(("mtls_cert", "mtls_key"))
        files = {k: st for k, st in files.items() if k.startswith("oc_") or k in shared}
    out = [(st["ok"], f"{FIELDS[k]['label']}: {st['summary']}") for k, st in files.items() if st["ok"] is not None]
    if "Integration" in scopes:
        import attest_integration
        out += attest_integration.test_connection(t)
        if scopes == ["Integration"]:
            return out + [(False, i) for i in validate_integration(t)]
    if t.get("well_known"):
        try:
            found, _ = fetch_discovery(t["well_known"], t.get("ca_check", ""), t.get("ca_file", ""))
            out.append((True, f"Discovery document read · issuer {found['issuer']}"))
        except ValueError as e:
            out.append((False, str(e)))
    flow_areas = [a for a in AREAS if t.get("test_" + a.lower()) == "Yes"]
    if flow_areas and t.get("client_id") and t.get("token_endpoint"):
        auth = AuthClient(t)
        for a in flow_areas:
            try:
                auth.client_credentials(SCOPE[a])
                out.append((True, f"Client-credentials token for '{SCOPE[a]}' obtained"))
            except FlowError as e:
                out.append((False, str(e)))
                break
    for issue in validate_tenant({**t, "_id": tid}, scope):
        out.append((False, issue))
    return out


# ============================================================== test profiles ====
# A test profile belongs to one tenant and holds what changes from test to test: load, which of the
# tenant's APIs to call (and how often), tokens, and test data. Stored in ob_profiles.json; tokens per
# profile in ob_tokens.json.
PROFILES_FILE = os.getenv("OB_PROFILES_FILE", os.path.join(WORKDIR, "ob_profiles.json"))

PROFILE_STEPS = [
    {"id": "profile", "title": "Basics", "intro": "Name the test profile, choose the tenant profile it runs against "
                                                    "and the testing scope: end to end (E2E) or the integration."},
    {"id": "scope", "title": "API scope", "intro": "Choose the areas this test covers and, for each, which of the "
                                                "tenant profile's supported APIs in the testing scope to call and how often."},
    {"id": "tests", "title": "Tests", "intro": "Select and configure the suites to run. Functional checks run first. "
                                                "Performance and schema conformance use the same load traffic."},
    {"id": "AIS", "title": "AIS tokens", "intro": "How this test gets its account information tokens.", "area": "AIS", "modes": ["E2E"]},
    {"id": "PIS", "title": "PIS tokens", "intro": "How this test gets its payment initiation tokens.", "area": "PIS", "modes": ["E2E"]},
    {"id": "CoF", "title": "CoF tokens", "intro": "How this test gets its confirmation of funds tokens.", "area": "CoF", "modes": ["E2E"]},
    {"id": "ocdata", "title": "Test data", "modes": ["Integration"],
     "intro": "What the calls to Ozone Connect carry: the customer (PSU), the accounts, the calling TPP and the payment. "
              "No consents are needed: Ozone Connect receives this context in its headers and bodies, as from Ozone."},
    {"id": "review", "title": "Review", "intro": "Check the profile, then save it. Run it from Run a test."},
]

BENCHMARK_AVG_MS = 750
BENCHMARK_5XX_PCT = 0.5

PROFILE_SCHEMA = [
    F("name", "profile", "text", "Profile name", "", "e.g. AIS soak test, or Peak load 200 users."),
    F("tenant", "profile", "tenant", "Tenant profile", "", "The financial institution this test profile runs against."),
    F("test_scope", "profile", "scope", "Testing scope", "E2E", "", choices=MODES,
      descriptions={"E2E": "The public Open Banking APIs end to end, as a TPP calls them: through the platform to the "
                           "bank, with consents approved by the customer.",
                    "Integration": "The bank's integration with the platform, called directly the way the platform "
                                   "calls it (for Ozone: its Ozone Connect implementation). No consents needed."}),

    F("suite_performance", "tests", "check", "Performance", "Yes",
      "Throughput, response times and 5xx error rate, judged against the benchmarks set in the Performance section."),
    F("suite_schema", "tests", "check", "Schema conformance", "No",
      "Responses checked against the API specifications: the official UK Open Banking OpenAPI specifications (E2E) "
      "or the Ozone Connect specifications (Integration). Types, formats, code lists, required fields, status codes, "
      "content types."),
    F("suite_functional", "tests", "check", "Functional conformance", "No",
      "Test cases run one at a time before any load: positive, negative and business logic. E2E: consents, tokens, "
      "permissions, consent lifecycle and payments against the UK Open Banking specification. Integration: each "
      "numbered requirement of the Ozone Connect specification, plus the v4.0 code lists."),
    F("suite_fapi", "tests", "check", "FAPI security", "No",
      "The authorisation server and APIs against FAPI 1.0 Advanced (Final) with the UK Open Banking profile, as in the "
      "OpenID Foundation's FAPI1-Advanced-Final tests (openbanking_uk): discovery, TLS, signed request objects, the "
      "code flow and ID token, the token endpoint and FAPI headers. Runs before any load. Authorisation cases are "
      "judged fully with Ozone headless (tenant profile).", modes=["E2E"]),
    F("test_exclusions", "tests", "exclusions", "Excluded from scope", "[]",
      "Functional cases, FAPI checks and schema items left out of this profile's runs (JSON list of keys)."),
    F("func_negative", "tests", "check", "Negative cases", "Yes", "Requests the bank must refuse.",
      show={"suite_functional": "Yes"}, sub=True),
    F("func_business", "tests", "check", "Business logic", "Yes", "Filters, date windows, paging, consistency.",
      show={"suite_functional": "Yes"}, sub=True),
    F("func_optional", "tests", "check", "Optional requirements", "Yes",
      "Report what the bank does where the specification says it may (never fails the test).",
      show={"suite_functional": "Yes"}, sub=True),
    F("functional_delay_s", "tests", "number", "Conformance start delay (s)", "0",
      "Wait this many seconds before the first functional or FAPI check. Conformance checks run before load.",
      step_size=1),
    F("schema_mode", "tests", "choice", "Responses to validate", "Sampled",
      "Sampled: every response for the first 25 calls of each endpoint, then one in 20 (suits long or heavy runs). "
      "Every response: all of them (best for short conformance runs). Validation happens after each response is "
      "timed, so it doesn't affect the performance results.",
      choices=["Sampled", "Every response"], show={"suite_schema": "Yes"}),

    F("run_ais", "scope", "check", "AIS", "Yes", "Account information"),
    F("run_pis", "scope", "check", "PIS", "No", "Payment initiation"),
    F("run_cof", "scope", "check", "CoF", "No", "Confirmation of funds"),

    F("users", "load", "number", "Concurrent users", "20", "Simulated users running at the same time."),
    F("spawn_rate", "load", "number", "Ramp up (users/s)", "2", "Users started per second, e.g. 2 = 20 users running after 10 s."),
    F("user_tps", "load", "number", "Requests/s per user", os.getenv("OB_USER_TPS", "2"),
      "0 = random 1–3 s pauses between requests."),
    F("run_time", "load", "text", "Duration", "10m",
      "e.g. 30s, 10m, 1h30m. Empty = until you press Stop."),
    F("load_warmup_s", "load", "number", "Warm-up (seconds)", "0",
      "Users ramp up and make read requests during warm-up. Load results, schema checks and write requests "
      "start after warm-up. Duration measures the recorded phase only.", step_size=1),
    F("pis_submit_mode", "load", "choice", "Payment submissions", "At the start, as fast as possible",
      "Each authorised payment consent is submitted once. At the start: all payments first, then the full load goes "
      "to the other endpoints (stress tests). Spread: evenly over the run time (long runs).",
      choices=["At the start, as fast as possible", "Spread over the run time"], show_pis=True),
    F("peak_rps", "load", "number", "Peak-hour requests per second in the existing digital channel", "",
      "Optional. How many requests per second the existing digital channel (PSU interface) handles in its busiest "
      "hour. With the stress factor it sets the throughput target the report checks."),
    F("stress_factor", "load", "number", "Stress factor", "2",
      "Throughput target = peak-hour requests per second × stress factor. 2 adds the stress element."),
    F("benchmark_avg_ms", "load", "number", "Max average per endpoint (ms)", str(BENCHMARK_AVG_MS),
      "Each endpoint’s average response time must be at or below this limit. Blank uses 750 ms."),
    F("benchmark_5xx_pct", "load", "number", "Max 5xx error rate (%)", str(BENCHMARK_5XX_PCT),
      "Maximum share of API requests that can return HTTP 5xx. Enter 0 to allow no 5xx responses. Blank uses 0.5%.", max_value=100),
    F("mix_ais", "load", "number", "AIS share of users (%)", "60", show_multi=True),
    F("mix_pis", "load", "number", "PIS share of users (%)", "30", show_multi=True),
    F("mix_cof", "load", "number", "CoF share of users (%)", "10", show_multi=True),

    F("ais_tests", "AIS", "tests", "APIs to call", "", area_tests="AIS"),
    F("ais_source", "AIS", "source", "Token source", MANUAL, choices=SOURCES),
    F("ais_flow_auth", "AIS", "source", "Consent authorisation", "", choices=["redirect", "headless"]),
    F("ais_use_json", "AIS", "check", "Use consent data JSON", "No"),
    F("ais_consent_json", "AIS", "textarea", "Consent request body", ""),
    F("aisp_token", "AIS", "secret", "Access token", os.getenv("OB_AISP_TOKEN", ""), show={"ais_source": MANUAL}),
    F("aisp_more_tokens", "AIS", "textarea", "More access tokens", "", "Optional, one per line. Users take tokens in turn.",
      show={"ais_source": MANUAL}),
    F("ais_all_permissions", "AIS", "check", "All permissions", "Yes"),
    F("aisp_permissions", "AIS", "textarea", "Consent permissions", "", "Used when creating consents.", wide=True, testdata=True, data_for=['consent-create']),
    F("ais_ongoing_consent", "AIS", "check", "Ongoing consent", "Yes"),
    F("ais_expiration_date", "AIS", "date", "Expiration date", "", "The consent expires at the end of the selected date in UTC."),
    F("consent_days", "AIS", "number", "Consent valid for (days)", ""),
    F("ais_tx_90_days", "AIS", "check", "Retrieve only the last 90 days of transactions", "No",
      "Adds fromBookingDateTime to transaction calls: 89 days ago, a day inside the 90-day limit after which banks ask for re-authentication."),

    F("pis_tests", "PIS", "tests", "APIs to call", "", area_tests="PIS"),
    F("pis_source", "PIS", "source", "Token source", MANUAL, choices=SOURCES),
    F("pis_flow_auth", "PIS", "source", "Consent authorisation", "", choices=["redirect", "headless"]),
    F("pis_use_json", "PIS", "check", "Use consent data JSON", "No"),
    F("pis_consent_json", "PIS", "textarea", "Consent request bodies by payment type", ""),
    F("pisp_authorised", "PIS", "textarea", "Authorised payment consents", "",
      "Lines of ConsentId,AccessToken,type,purpose. Type is optional (domestic if left out): domestic, "
      "domestic-scheduled, domestic-standing-order, international, international-scheduled, "
      "international-standing-order or file. Purpose is optional: payment (submitted once, the default) or checks "
      "(kept for funds checks, never submitted).", show={"pis_source": MANUAL}),
    F("amount", "PIS", "text", "Amount", os.getenv("OB_PAYMENT_AMOUNT", "1.00"), testdata=True, data_for=["*:consent-create", "*:submit"]),
    F("currency", "PIS", "text", "Currency", os.getenv("OB_PAYMENT_CURRENCY", "GBP"), testdata=True, data_for=["*:consent-create", "*:submit"]),
    F("creditor_name", "PIS", "text", "Payee name", os.getenv("OB_CREDITOR_NAME", "Load Test Payee"), testdata=True, data_for=["*:consent-create", "*:submit"]),
    F("creditor_id", "PIS", "text", "Payee account", os.getenv("OB_CREDITOR_ID", "08080021325698"), testdata=True, data_for=["*:consent-create", "*:submit"]),
    F("creditor_scheme", "PIS", "text", "Payee account scheme", os.getenv("OB_CREDITOR_SCHEME", "UK.OBIE.SortCodeAccountNumber"), testdata=True, data_for=["*:consent-create", "*:submit"]),
    F("risk", "PIS", "textarea", "Risk block (JSON)", os.getenv("OB_PAYMENT_RISK", "{}"), 'e.g. {"PaymentContextCode":"PartyToParty"}', testdata=True, data_for=["*:consent-create", "*:submit"]),
    F("exec_days", "PIS", "number", "Execution date: days from today", "2",
      "For scheduled payments and the first payment of standing orders.", testdata=True,
      data_for=["domestic-scheduled:*", "international-scheduled:*", "domestic-standing-order:*",
                "international-standing-order:*"]),
    F("so_frequency", "PIS", "text", "Standing order frequency", "",
      "Empty = standard (v3.1: EvryWorkgDay, v4.0: MNTH). Use a value your financial institution supports.",
      testdata=True, data_for=["domestic-standing-order:*", "international-standing-order:*"]),
    F("intl_currency", "PIS", "text", "International: currency of transfer", "EUR", testdata=True,
      data_for=["international:*", "international-scheduled:*", "international-standing-order:*"]),
    F("intl_creditor_name", "PIS", "text", "International: payee name", "Load Test Payee EU", testdata=True,
      data_for=["international:*", "international-scheduled:*", "international-standing-order:*"]),
    F("intl_creditor_id", "PIS", "text", "International: payee account", "DE89370400440532013000", testdata=True,
      data_for=["international:*", "international-scheduled:*", "international-standing-order:*"]),
    F("intl_creditor_scheme", "PIS", "text", "International: payee account scheme", "UK.OBIE.IBAN", testdata=True,
      data_for=["international:*", "international-scheduled:*", "international-standing-order:*"]),
    F("file_type", "PIS", "choice", "File payments: file type", "UK.OBIE.PaymentInitiation.3.1",
      "The format your financial institution accepts.", choices=["UK.OBIE.PaymentInitiation.3.1",
                                                                 "UK.OBIE.pain.001.001.08"],
      testdata=True, data_for=["file:*"]),
    F("file_transactions", "PIS", "number", "File payments: payments per file", "3", testdata=True,
      data_for=["file:*"]),
    F("tpl_domestic", "PIS", "template", "Domestic: request template (JSON)", "",
      "Empty = the standard template for your UK Open Banking version. Edit only if your financial institution "
      "needs something different.", testdata=True, data_for=["domestic:*"], wide=True),
    F("tpl_domestic_scheduled", "PIS", "template", "Domestic scheduled: request template (JSON)", "",
      "Empty = the standard template for your UK Open Banking version. Edit only if your financial institution "
      "needs something different.", testdata=True, data_for=["domestic-scheduled:*"], wide=True),
    F("tpl_domestic_standing_order", "PIS", "template", "Domestic standing order: request template (JSON)", "",
      "Empty = the standard template for your UK Open Banking version. Edit only if your financial institution "
      "needs something different.", testdata=True, data_for=["domestic-standing-order:*"], wide=True),
    F("tpl_international", "PIS", "template", "International: request template (JSON)", "",
      "Empty = the standard template for your UK Open Banking version. Edit only if your financial institution "
      "needs something different.", testdata=True, data_for=["international:*"], wide=True),
    F("tpl_international_scheduled", "PIS", "template", "International scheduled: request template (JSON)", "",
      "Empty = the standard template for your UK Open Banking version. Edit only if your financial institution "
      "needs something different.", testdata=True, data_for=["international-scheduled:*"], wide=True),
    F("tpl_international_standing_order", "PIS", "template", "International standing order: request template (JSON)", "",
      "Empty = the standard template for your UK Open Banking version. Edit only if your financial institution "
      "needs something different.", testdata=True, data_for=["international-standing-order:*"], wide=True),
    F("tpl_file", "PIS", "template", "File: request template (JSON)", "",
      "Empty = the standard template for your UK Open Banking version. Edit only if your financial institution "
      "needs something different.", testdata=True, data_for=["file:*"], wide=True),

    F("cof_tests", "CoF", "tests", "APIs to call", "", area_tests="CoF"),
    F("cof_source", "CoF", "source", "Token source", MANUAL, choices=SOURCES),
    F("cof_flow_auth", "CoF", "source", "Consent authorisation", "", choices=["redirect", "headless"]),
    F("cof_token", "CoF", "secret", "Access token", "", "From an authorised funds-confirmation consent.",
      show={"cof_source": MANUAL}),
    F("cof_consent_id", "CoF", "text", "Consent ID of that token", "", "", show={"cof_source": MANUAL}),
    F("cof_amount", "CoF", "text", "Amount to confirm", "10.00", testdata=True, data_for=['confirm']),
    F("cof_currency", "CoF", "text", "Currency", "GBP", testdata=True, data_for=['confirm']),
    F("debtor_name", "CoF", "text", "Debtor name", "Load Test Debtor", "Used when creating CoF consents.", testdata=True, data_for=['consent-create']),
    F("debtor_id", "CoF", "text", "Debtor account", "08080021325698", testdata=True, data_for=['consent-create']),
    F("debtor_scheme", "CoF", "text", "Debtor account scheme", "UK.OBIE.SortCodeAccountNumber", testdata=True, data_for=['consent-create']),
    F("cof_use_json", "CoF", "check", "Use consent data JSON", "No"),
    F("cof_consent_json", "CoF", "textarea", "Consent request body", ""),

    # Integration mode (Ozone Connect) test data
    F("oc_psu", "ocdata", "textarea", "Customer (PSU identifier, JSON)", '{"userId": "demo-customer-001"}',
      "Sent Base64-encoded in o3-psu-identifier, exactly as Ozone sends the PSU's identifiers."),
    F("oc_account_ids", "ocdata", "textarea", "Account IDs", "", "The customer's account IDs at the bank, separated by "
      "commas or new lines. Sent as accountIds and used for the per-account calls."),
    F("oc_consent_id", "ocdata", "text", "Consent ID (o3-consent-id)", "", "Optional: sent as o3-consent-id. Empty: a "
      "new ID per call."),
    F("oc_tx_days", "ocdata", "number", "Transactions: days of history to ask for", "90",
      "fromBookingDateTime/toBookingDateTime on transaction calls, as date-times like Ozone sends them."),
    F("oc_org_id", "ocdata", "text", "Calling TPP: organisation ID", "0015800001ATTESTAA",
      "o3-caller-org-id and, for payments, tpp.orgId."),
    F("oc_client_id_tpp", "ocdata", "text", "Calling TPP: client ID", "ozone-attestation", "o3-caller-client-id."),
    F("oc_ss_id", "ocdata", "text", "Calling TPP: software statement ID", "OzoneAttestationTool01",
      "o3-caller-software-statement-id."),
    F("oc_api_version", "ocdata", "text", "Caller API version (o3-caller-api-version)", "3.1.11", "Optional."),
    F("oc_debtor_account", "ocdata", "text", "Payments: debtor account ID", "", "The account payments are made from "
      "(empty: the first account ID)."),
    F("oc_amount", "ocdata", "text", "Payments: amount", "1.00"),
    F("oc_currency", "ocdata", "text", "Payments: currency", "GBP"),
    F("oc_creditor_name", "ocdata", "text", "Payments: payee name", "Attestation Payee"),
    F("oc_creditor_id", "ocdata", "text", "Payments: payee account", "60161331926819"),
    F("oc_creditor_scheme", "ocdata", "text", "Payments: payee account scheme", "UK.OBIE.SortCodeAccountNumber"),
]
PROFILE_FIELDS = {f["key"]: f for f in PROFILE_SCHEMA}
PROFILE_SECRETS = {k for k, f in PROFILE_FIELDS.items() if f["kind"] == "secret"} | {"aisp_more_tokens", "pisp_authorised"}
LEGACY_TEST_KEYS = [k for k in PROFILE_FIELDS if k not in ("name", "tenant", "ais_tests", "pis_tests", "cof_tests",
                                                           "run_ais", "run_pis", "run_cof", "users", "spawn_rate")]


def default_weights(area):
    return {e["key"]: e["weight"] for e in ENDPOINTS[area]}


def new_profile_values(name="", tenant=""):
    v = {k: f["default"] for k, f in PROFILE_FIELDS.items()}
    v.update(name=name, tenant=tenant, weights={a: default_weights(a) for a in AREAS})
    return v


def _load_profiles():
    if os.path.exists(PROFILES_FILE):
        with open(PROFILES_FILE) as fh:
            return json.load(fh)
    return _migrate_profiles()


def _save_profiles(data):
    with _lock:
        _write_private(PROFILES_FILE, json.dumps(data, indent=2))


def _migrate_profiles():
    """First run with profiles: each tenant's old test settings and tokens become '<tenant> – default'."""
    data = {"profiles": {}}
    raw = _load_all()["tenants"]
    store = load_tokens()
    for tid, t in raw.items():
        if not any(k in t for k in ("ais_source", "pis_source", "cof_source", "aisp_token", "user_tps")) and tid not in store:
            continue
        pid = f"{tid}-default"
        p = new_profile_values(f"{t.get('name') or tid} – default", tid)
        legacy = {k: t[k] for k in LEGACY_TEST_KEYS if k in t}
        p.update(legacy, **profile_ais_consent_defaults(legacy))
        for a in AREAS:
            supported = t.get(a.lower() + "_endpoints") or ""
            p[a.lower() + "_tests"] = supported
            p["run_" + a.lower()] = t.get("test_" + a.lower(), "No")
        data["profiles"][pid] = p
        if tid in store:
            store[pid] = store.pop(tid)
    if data["profiles"]:
        _save_profiles(data)
        save_tokens(store)
    return data


def pis_consents(p, pid):
    """[(ptype, role)] for the profile's authorised payment consents."""
    if p.get("pis_source") == FLOW:
        return [(e.get("ptype", "domestic"), e.get("role", "payment"))
                for e in tenant_tokens(pid)["pis"] if usable_consent(e)]
    return [(e["ptype"], e["role"]) for e in manual_entries(p, "PIS", pid)]


ID_LINE = re.compile(r"[\s,;]+")


def pis_paid(p, pid=None):
    """[(ptype, payment_id, consent_id)] for consents whose payment was sent outside the tool (marked with a payment ID).
    They are never submitted or funds-checked; the load reads their payments and consents."""
    pid = pid or p.get("_id")
    rows = tenant_tokens(pid)["pis"] if p.get("pis_source") == FLOW else manual_rows(p, "PIS", pid)
    return [(e.get("ptype", "domestic"), e["payment_id"], e.get("consent_id", "")) for e in rows if e.get("payment_id")]


def _pis_submits(p, pid):
    """How many authorised payment consents this profile will submit (each once)."""
    ticked = {k.split(":")[0] for k in migrate_pis_keys(p.get("pis_tests")).split(",") if k.endswith(":submit")}
    return sum(1 for t, role in pis_consents(p, pid) if t in ticked and role == "payment")


def list_profiles():
    tenants = {t["id"]: t for t in list_tenants()}
    runs_by_profile = {}
    for r in list_runs():
        runs_by_profile.setdefault(r.get("profile_id"), []).append(r)
    out = []
    for pid, p in _load_profiles()["profiles"].items():
        t = tenants.get(p.get("tenant"), {})
        run = None
        try:
            run = get_run(pid)
            issues = validate_profile(run)
        except KeyError as e:
            issues = [str(e).strip("'\"")]
        areas = [a for a in AREAS if p.get("run_" + a.lower()) == "Yes" and a in t.get("areas", [])]
        tk = load_tokens().get(pid, {})
        tmode = run["mode"] if run else profile_scope(p)
        if tmode == "Integration":
            areas = [a for a in areas if a in INTEGRATION_AREAS]
        out.append({"id": pid, "name": p.get("name") or pid, "tenant": p.get("tenant"), "tenant_name": t.get("name", "(deleted)"),
                    "rs_host": t.get("oc_base_uri", "") if tmode == "Integration" else t.get("rs_host", ""),
                    "version": t.get("version", ""), "mode": tmode, "areas": areas,
                    "users": p.get("users", "20"), "spawn_rate": p.get("spawn_rate", "2"), "user_tps": p.get("user_tps", "2"),
                    "run_time": p.get("run_time", ""), "peak_rps": p.get("peak_rps", ""),
                    "load_warmup_s": p.get("load_warmup_s", "0"), "functional_delay_s": p.get("functional_delay_s", "0"),
                    "pis_submit_mode": p.get("pis_submit_mode") or "At the start, as fast as possible",
                    "pis_submits": _pis_submits(p, pid) if "PIS" in areas else 0,
                    "stress_factor": p.get("stress_factor", "2"), **profile_benchmark_limits(p),
                    "suites": [n for k, n in (("suite_functional", "Functional conformance"), ("suite_fapi", "FAPI security"),
                                              ("suite_performance", "Performance"), ("suite_schema", "Schema conformance"))
                               if p.get(k, "Yes" if k == "suite_performance" else "No") == "Yes"],
                    "issues": issues, "ready": not issues, "fixes": issue_fixes(issues),
                    "tokens": {a: len(tk.get(a.lower(), [])) for a in AREAS},
                    "sources": {a: p.get(a.lower() + "_source", MANUAL) for a in AREAS},
                    "tests": {a: len(list(filter(None, (run.get(a.lower() + "_endpoints") or "").split(","))))
                              if run else 0 for a in areas},
                    "runs": runs_by_profile.get(pid, [])[:1], "run_count": len(runs_by_profile.get(pid, []))})
    return sorted(out, key=lambda x: (x["tenant_name"].lower(), x["name"].lower()))


LEGACY_AIS_PERMISSIONS = frozenset("""
    ReadAccountsDetail ReadBalances ReadBeneficiariesDetail ReadDirectDebits ReadOffers ReadParty ReadPartyPSU
    ReadProducts ReadScheduledPaymentsDetail ReadStandingOrdersDetail ReadStatementsDetail ReadTransactionsCredits
    ReadTransactionsDebits ReadTransactionsDetail
""".split())


TX_RECENT_DAYS = 90
TX_RECENT_MARGIN = timedelta(days=1)   # exactly 90 days ago is already past the limit when the bank checks it


def ais_tx_params(t):
    """fromBookingDateTime for transaction calls when the profile limits them to the last 90 days, else {}."""
    if (t.get("ais_tx_90_days") or "No") != "Yes":
        return {}
    since = datetime.now(timezone.utc) - timedelta(days=TX_RECENT_DAYS) + TX_RECENT_MARGIN
    return {"fromBookingDateTime": since.strftime("%Y-%m-%dT%H:%M:%S")}


def profile_ais_consent_defaults(saved):
    permissions = {p.strip() for p in (saved.get("aisp_permissions") or "").replace("\n", ",").split(",") if p.strip()}
    legacy_days = str(saved.get("consent_days") or "").strip()
    limited = bool(saved.get("ais_expiration_date")) or legacy_days not in ("", "30", "30.0")
    return {
        "ais_all_permissions": saved.get("ais_all_permissions", "Yes" if not permissions or permissions == LEGACY_AIS_PERMISSIONS else "No"),
        "ais_ongoing_consent": saved.get("ais_ongoing_consent", "No" if limited else "Yes"),
    }


def get_profile(pid):
    p = _load_profiles()["profiles"].get(pid)
    if p is None:
        raise KeyError(f"Unknown test profile: {pid}")
    v = {**new_profile_values(), **p, **profile_ais_consent_defaults(p)}
    saved = {a: dict((p.get("weights") or {}).get(a, {})) for a in AREAS}
    saved["PIS"] = {PIS_LEGACY.get(k, k): w for k, w in saved["PIS"].items()}
    v["weights"] = {a: {**default_weights(a), **saved[a]} for a in AREAS}
    v["pis_tests"] = migrate_pis_keys(v.get("pis_tests"))
    if "test_scope" not in p:
        raw = _load_all()["tenants"].get(p.get("tenant")) or {}
        v["test_scope"] = "Integration" if raw.get("mode") == "Integration" else "E2E"
    return v


def profile_scope(p):
    return "Integration" if (p or {}).get("test_scope") == "Integration" else "E2E"


def save_profile(pid, values):
    data = _load_profiles()
    clean = {k: ("" if v is None else str(v)) for k, v in values.items() if k in PROFILE_FIELDS}
    if not pid:
        base = slug(clean.get("name") or "profile")
        pid, n = base, 2
        while pid in data["profiles"]:
            pid, n = f"{base}-{n}", n + 1
        current = {**new_profile_values(), **profile_ais_consent_defaults(clean)}
    else:
        existing = data["profiles"].get(pid, {})
        current = {**new_profile_values(), **existing, **profile_ais_consent_defaults(existing)}
    current.update(clean)
    if isinstance(values.get("manual_tokens"), dict):
        for area, rows in values["manual_tokens"].items():
            if area not in AREAS or not isinstance(rows, list):
                continue
            current.setdefault("manual_tokens", {})[area] = [
                manual_row(area, row) for row in rows if isinstance(row, dict)
            ]
            for key in LEGACY_MANUAL_FIELDS[area]:
                current[key] = ""
    if isinstance(values.get("weights"), dict):
        current["weights"] = {a: {k: max(0, int(float(w))) for k, w in (values["weights"].get(a) or {}).items()}
                              for a in AREAS}
    data["profiles"][pid] = current
    _save_profiles(data)
    return pid, get_profile(pid)


def delete_profile(pid):
    data = _load_profiles()
    data["profiles"].pop(pid, None)
    _save_profiles(data)
    update_tokens(lambda t: t.pop(pid, None))


def resolve_profile(name_or_id=None):
    profiles = list_profiles()
    if name_or_id:
        for p in profiles:
            if name_or_id in (p["id"], p["name"]):
                return p["id"]
        raise KeyError(f"No test profile called '{name_or_id}'. Saved profiles: "
                       f"{', '.join(p['name'] for p in profiles) or 'none'}")
    ready = [p for p in profiles if p["ready"]] or profiles
    if not ready:
        raise KeyError("No test profiles yet: open Test profiles and create one.")
    return ready[0]["id"]


def get_run(pid, overrides=None):
    """Everything a test needs: the tenant's stable configuration with the profile on top
    (and any one-off overrides for this run on top of that, see run_overrides)."""
    p = get_profile(pid)
    if overrides:
        p = {**p, **{k: v for k, v in overrides.items() if k in OVERRIDE_KEYS}}
    if not p.get("tenant"):
        raise KeyError("No tenant profile chosen for this test profile.")
    t = get_tenant(p["tenant"])
    run = {**t, **{k: v for k, v in p.items() if k not in ("name", "tenant")},
           "_id": pid, "profile_name": p.get("name"), "tenant_id": p["tenant"], "tenant_name": t.get("name"),
           "name": f"{t.get('name')} · {p.get('name')}"}
    run["mode"] = profile_scope(p)
    run["sign_payments"] = t["sign_payments"]
    for a in AREAS:   # only the token methods the tenant allows
        m = area_auth(run, a)
        run[a.lower() + "_source"] = MANUAL if m == "tokens" else FLOW
        run[a.lower() + "_flow_auth"] = "" if m == "tokens" else m
    for a in AREAS:
        supported = set(keys_for(run["mode"], (t.get(a.lower() + "_endpoints") or "").split(",")))
        chosen = [k for k in (p.get(a.lower() + "_tests") or "").split(",") if k in supported]
        on = p.get("run_" + a.lower()) == "Yes" and t.get("test_" + a.lower()) == "Yes"
        if run["mode"] == "Integration" and a not in INTEGRATION_AREAS:
            on = False
        run["test_" + a.lower()] = "Yes" if on else "No"
        run[a.lower() + "_endpoints"] = ",".join(chosen)   # what the test calls
    if overrides:
        run["_overrides"] = override_changes(get_profile(pid), overrides)
    return run


# One-off changes for a single run from the Run preview: the saved profile stays as it is.
OVERRIDE_SUITES = (("suite_functional", "Functional conformance"), ("suite_fapi", "FAPI security"),
                   ("suite_performance", "Performance"), ("suite_schema", "Schema conformance"))
OVERRIDE_LOAD = (("users", "Users"), ("user_tps", "Requests per second per user"), ("run_time", "Duration"),
                 ("spawn_rate", "Ramp-up (users/s)"), ("load_warmup_s", "Warm-up (s)"))
OVERRIDE_KEYS = {k for k, _ in OVERRIDE_SUITES + OVERRIDE_LOAD} | {"run_" + a.lower() for a in AREAS}


def run_overrides(pid, raw):
    """Checks one-off changes for a run and returns only the ones that differ from the profile.
    Areas can only be switched off: an area that isn't in the profile has no endpoints or tokens set up."""
    p, out = get_profile(pid), {}
    raw = raw if isinstance(raw, dict) else {}

    def number(key, label, lo, hi, whole):
        v = raw.get(key)
        if v is None or str(v).strip() == "":
            return
        try:
            n = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{label}: enter a number.") from None
        if not lo <= n <= hi:
            raise ValueError(f"{label} must be between {lo:g} and {hi:g}.")
        out[key] = str(int(n)) if whole else f"{n:g}"
    number("users", "Users", 1, 10000, True)
    number("spawn_rate", "Ramp-up", 0.1, 1000, False)
    number("user_tps", "Requests per second per user", 0, 1000, False)
    if raw.get("load_warmup_s") not in (None, ""):
        try:
            out["load_warmup_s"] = str(phase_delay_seconds(raw["load_warmup_s"]))
        except ValueError as e:
            raise ValueError(f"Warm-up: {e}") from None
    if raw.get("run_time") not in (None, ""):
        run_time_seconds(raw["run_time"])
        out["run_time"] = str(raw["run_time"]).strip()
    for key, _ in OVERRIDE_SUITES:
        if key in raw:
            out[key] = "Yes" if raw[key] in (True, "Yes", "yes", "1", 1) else "No"
    for a in AREAS:
        key = "run_" + a.lower()
        if key in raw and not raw[key] and p.get(key) == "Yes":
            out[key] = "No"
    default = {"suite_performance": "Yes", "users": "20", "spawn_rate": "2", "user_tps": "2", "load_warmup_s": "0"}
    same = lambda k, v: str(p.get(k, default.get(k, "No" if k.startswith("suite_") else ""))).strip() == v
    out = {k: v for k, v in out.items() if not same(k, v)}
    if out and all(p.get("run_" + a.lower()) != "Yes" or out.get("run_" + a.lower()) == "No" for a in AREAS):
        raise ValueError("Keep at least one API area in this run.")
    return out


def override_changes(p, overrides):
    """[{label, from, to}] for the run's dashboard and report."""
    labels = dict(OVERRIDE_SUITES + OVERRIDE_LOAD) | {"run_" + a.lower(): a for a in AREAS}
    toggles = {k for k, _ in OVERRIDE_SUITES} | {"run_" + a.lower() for a in AREAS}
    shown = lambda k, v: ("On" if v == "Yes" else "Off") if k in toggles else (v or "–")
    return [{"key": k, "label": labels[k], "from": shown(k, p.get(k, "Yes" if k == "suite_performance" else "")),
             "to": shown(k, v)} for k, v in overrides.items() if k in labels]


def renew_tokens(pid, within=300, consent_ids=None):
    """Renews consent tokens that have expired or expire within `within` seconds (or exactly the ones in
    `consent_ids`, whatever their expiry), using their refresh tokens.
    Returns {"renewed": n, "failed": [(area, consent_id, error)], "stuck": [(area, entry)]} where stuck
    tokens have no refresh token or couldn't be renewed (authorise a new consent for those)."""
    auth = AuthClient(get_run(pid))
    soon = time.time() + within
    out = {"renewed": 0, "failed": [], "stuck": []}
    for area, entries in tenant_tokens(pid).items():
        if area == "pending":
            continue
        for e in entries:
            if e.get("payment_id"):
                continue
            if consent_ids is not None:
                if e.get("consent_id") not in consent_ids:
                    continue
            elif (e.get("expires_at") or 0) > soon:
                continue
            if not e.get("refresh_token"):
                out["stuck"].append((area, e))
                continue
            try:
                tok = auth.refresh(e["refresh_token"])
            except Exception as err:  # noqa: BLE001 - report and carry on with the others
                out["failed"].append((area, e.get("consent_id"), str(err)))
                out["stuck"].append((area, e))
                continue

            def put(store, area=area, cid=e.get("consent_id"), tok=tok, old=e):
                for x in _tok(store, pid)[area]:
                    if x.get("consent_id") == cid:
                        x.update(access_token=tok["access_token"], expires_at=tok["expires_at"],
                                 refresh_token=tok.get("refresh_token") or old["refresh_token"])
            update_tokens(put)
            out["renewed"] += 1
    return out


RUN_TIME = re.compile(r"^\s*(\d+\s*$|(\d+h)?\s*(\d+m)?\s*(\d+s)?\s*$)", re.I)


def run_time_seconds(text):
    """'1h30m' -> 5400, '90' -> 90, '' -> None. Raises ValueError for anything else."""
    text = (text or "").strip().lower()
    if not text:
        return None
    if not RUN_TIME.match(text) or not re.search(r"\d", text):
        raise ValueError(f"Run time '{text}' isn't valid: use e.g. 30s, 10m or 1h30m (Tests).")
    if text.isdigit():
        return int(text)
    total = 0
    for value, unit in re.findall(r"(\d+)([hms])", text):
        total += int(value) * {"h": 3600, "m": 60, "s": 1}[unit]
    return total


def phase_delay_seconds(value):
    text = str(value if value is not None else "").strip()
    if not text:
        return 0
    if not re.fullmatch(r"[0-9]+", text) or len(text.lstrip("0")) > 8:
        raise ValueError("Use a whole number of seconds, zero or greater.")
    return int(text.lstrip("0") or "0")


PROFILE_BENCHMARKS = (
    ("benchmark_avg_ms", BENCHMARK_AVG_MS, None, "Max average per endpoint must be greater than 0 ms (Tests)."),
    ("benchmark_5xx_pct", BENCHMARK_5XX_PCT, 100, "Max 5xx error rate must be between 0 and 100% (Tests)."),
)


def benchmark_value(value, default, maximum):
    if value is None or str(value).strip() == "":
        return default
    number = float(value)
    if not math.isfinite(number) or number < 0 or (number <= 0 if maximum is None else number > maximum):
        raise ValueError("Benchmark is out of range")
    return number


def profile_benchmark_limits(profile):
    """Resolve configured benchmark limits for a run or display the defaults for drafts."""
    limits = {}
    for field, default, maximum, _ in PROFILE_BENCHMARKS:
        try:
            limits[field] = benchmark_value(profile.get(field), default, maximum)
        except ValueError:
            limits[field] = default
    return limits


def validate_profile(run):
    """Everything still missing before this profile can run, tenant problems included."""
    t = get_tenant(run["tenant_id"])
    scope = tenant_mode(run)
    if scope not in tenant_scopes(t):
        mode = "Ozone Connect integration" if scope == "Integration" else "End-to-end"
        return [f"The tenant profile needs {mode} enabled in Basics."]
    issues = [f"Tenant profile: {i}" for i in validate_tenant(t, scope)]
    try:
        run_time_seconds(run.get("run_time"))
    except ValueError as e:
        issues.append(str(e))
    areas = [a for a in AREAS if run.get("test_" + a.lower()) == "Yes"]
    if not areas:
        issues.append("No area selected that the tenant profile supports (API scope).")
    functional = run.get("suite_functional") == "Yes" or (run.get("suite_fapi") == "Yes" and run.get("mode") != "Integration")
    load = run.get("suite_performance", "Yes") == "Yes" or run.get("suite_schema") == "Yes"
    for active, field, label in ((load, "load_warmup_s", "Warm-up (Tests)"),
                                 (functional, "functional_delay_s", "Conformance start delay (Tests)")):
        if active:
            try:
                phase_delay_seconds(run.get(field))
            except ValueError as e:
                issues.append(f"{label}: {e}")
    if run.get("suite_performance", "Yes") == "Yes":
        for field, default, maximum, message in PROFILE_BENCHMARKS:
            try:
                benchmark_value(run.get(field), default, maximum)
            except ValueError:
                issues.append(message)
    if run.get("suite_performance", "Yes") != "Yes" and run.get("suite_schema") != "Yes" and not functional:
        issues.append("No test included (Tests): include Functional conformance, FAPI security, Performance or Schema conformance.")
    if run.get("mode") == "Integration":
        for a in areas:
            if not [k for k in run.get(a.lower() + "_endpoints", "").split(",") if k.startswith("oc-")]:
                issues.append(f"{a}: no Ozone Connect APIs ticked (API scope).")
        try:
            if not isinstance(json.loads(run.get("oc_psu") or ""), dict):
                raise ValueError
        except ValueError:
            issues.append("Test data: the customer (PSU identifier) must be a JSON object, e.g. {\"userId\": \"…\"}.")
        if not oc_account_ids(run):
            issues.append("Test data: no account IDs.")
        return issues
    for a in areas:
        if not run.get(a.lower() + "_endpoints"):
            issues.append(f"{a}: no APIs ticked.")
    if "AIS" in areas and "consent-create" in run.get("ais_endpoints", "").split(","):
        try:
            account_consent_body(run)
        except FlowError as e:
            issues.append(str(e))
    if functional and run.get("suite_performance", "Yes") != "Yes" and run.get("suite_schema") != "Yes":
        return issues   # functional conformance only: cases without the consents they need are skipped, with the reason
    toks = load_tokens().get(run["_id"], {})
    if "AIS" in areas:
        if run.get("ais_source") == MANUAL and not any(e["role"] == "load" for e in manual_entries(run, "AIS")):
            issues.append("AIS: no access token.")
        if run.get("ais_source") == FLOW and not any((e.get("role") or "load") == "load" and usable_consent(e)
                                                     for e in toks.get("ais", [])):
            issues.append("AIS: no authorised consent yet.")
    if "PIS" in areas:
        keys = set((run.get("pis_endpoints") or "").split(","))
        have = pis_consents(run, run["_id"])
        for ptype, info in PAYMENT_TYPES.items():
            checks = f"{ptype}:funds-check" in keys
            submit = f"{ptype}:submit" in keys
            n_pay = sum(1 for t, r in have if t == ptype and r == "payment")
            n_chk = sum(1 for t, r in have if t == ptype and r == "checks")
            name = info["short"]
            if checks and submit and (n_pay < 1 or n_chk < 1):
                issues.append(f"PIS {name}: funds checks and payments are both ticked, so at least 2 consents are needed: "
                              f"1 for funds checks and 1 for payment (you have {n_chk} for funds checks, {n_pay} for "
                              "payment).")
            elif submit and not checks and n_pay < 1:
                issues.append(f"PIS {name}: payment submission is ticked but there's no consent for payment.")
            reads = [k for k in keys if k.startswith(ptype + ":") and k.split(":")[1] in
                     ("payment-get", "payment-details", "report-file")]
            if reads and not submit and not any(t == ptype for t, _, _ in pis_paid(run, run["_id"])):
                issues.append(f"PIS {name}: payment reads are ticked but payment submission isn't, so make the payment "
                              "first (PIS tokens → ••• → Submit payment now, or Paste payment ID), or tick the "
                              "submission.")
            if checks and not submit and n_pay + n_chk < 1:
                issues.append(f"PIS {name}: funds checks are ticked but there's no authorised consent.")
    if "CoF" in areas:
        eps = run.get("cof_endpoints", "").split(",")
        if "confirm" in eps and run.get("cof_source") == MANUAL and not manual_entries(run, "CoF"):
            issues.append("CoF: confirmations need an access token and its consent ID.")
        if "confirm" in eps and run.get("cof_source") == FLOW and not any(usable_consent(e) for e in toks.get("cof", [])):
            issues.append("CoF: no authorised consent yet.")
    return issues


def issue_step(issue):
    """The editor step that fixes a readiness issue ("tenant" = the tenant profile)."""
    i = issue or ""
    if i.startswith("Tenant profile:") or i.startswith("The tenant profile"):
        return "tenant"
    if "(Tests)" in i or "(Load)" in i:
        return "tests"
    if "(API scope)" in i or i.endswith("no APIs ticked."):
        return "scope"
    if i.startswith("Test data"):
        return "ocdata"
    for a in AREAS:
        if i.startswith(a + ":") or i.startswith(a + " "):
            return a
    return "review"


def issue_fixes(issues):
    return [{"text": i, "step": issue_step(i)} for i in issues]


def oc_account_ids(run):
    return [x.strip() for x in re.split(r"[,\s]+", run.get("oc_account_ids") or "") if x.strip()]


def export_profile(pid, include_secrets):
    p = get_profile(pid)
    out = {"_about": "Open Banking stress test profile. Import it on the Test profiles page.",
           "name": p.get("name"), "tenant": get_tenant(p["tenant"]).get("name") if p.get("tenant") else ""}
    for step in PROFILE_STEPS:
        sec = {}
        for f in PROFILE_SCHEMA:
            editor_step = "tests" if f["step"] == "load" else f["step"]
            if editor_step != step["id"] or f["key"] in ("name", "tenant"):
                continue
            v = p.get(f["key"], "")
            sec[f["key"]] = "" if f["key"] in PROFILE_SECRETS and not include_secrets else v
        if step.get("area"):
            sec["weights"] = p["weights"][step["area"]]
        if sec:
            out[step["title"]] = sec
    if include_secrets and p.get("manual_tokens"):
        out["manual_tokens"] = p["manual_tokens"]
    return yaml.safe_dump(out, sort_keys=False, allow_unicode=True, width=120)


def import_profile(text):
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        raise ValueError("The profile must be a YAML or JSON object.")
    flat, weights = {"name": data.get("name", "")}, {}
    for title, sec in data.items():
        if isinstance(sec, dict):
            area = next((s["area"] for s in PROFILE_STEPS if s["title"] == title and s.get("area")), None)
            if area and isinstance(sec.get("weights"), dict):
                weights[area] = sec["weights"]
            flat.update({k: v for k, v in sec.items() if k in PROFILE_FIELDS})
    tname = data.get("tenant") or ""
    try:
        flat["tenant"] = resolve_tenant(tname) if tname else ""
    except KeyError:
        flat["tenant"] = ""
    if isinstance(data.get("manual_tokens"), dict):
        flat["manual_tokens"] = data["manual_tokens"]
    pid, _ = save_profile(None, {**flat, "weights": weights} if weights else flat)
    return pid, ([] if flat["tenant"] else [f"Tenant '{tname}' not found: choose one on the Profile step."])


# ------------------------------------------------------------ profile tokens ----
def tenant_tokens(pid):  # kept name: tokens now belong to a test profile
    t = load_tokens().get(pid, {})
    return {"ais": t.get("ais", []), "pis": t.get("pis", []), "cof": t.get("cof", []), "pending": t.get("pending", {})}


PIS_ROLES = ("payment", "checks", "func", "manual")   # submitted once as a payment / kept for funds checks / functional tests
AIS_ROLES = ("load", "func-limited", "func-revoke")   # the load / functional: limited permissions / functional: revoked
FUNC_ROLES = ("func", "func-limited", "func-revoke")
LIMITED_PERMISSIONS = ["ReadAccountsBasic"]
LEGACY_MANUAL_FIELDS = {"AIS": ("aisp_token", "aisp_more_tokens"), "PIS": ("pisp_authorised",),
                        "CoF": ("cof_token", "cof_consent_id")}


def manual_row(area, row):
    """Normalise a pasted token without trusting client-reported approval or usage."""
    roles = PIS_ROLES if area == "PIS" else AIS_ROLES if area == "AIS" else ("load",)
    role = row.get("role") or roles[0]
    if area == "PIS" and str(row.get("payment_id") or "").strip():
        role = "manual"
    ptype = str(row.get("ptype") or "domestic")
    return {"access_token": str(row.get("access_token") or "").strip(),
            "consent_id": str(row.get("consent_id") or "").strip(),
            "role": role if role in roles else roles[0],
            **({"ptype": ptype if ptype in PAYMENT_TYPES else "domestic",
                "payment_id": str(row.get("payment_id") or "").strip()} if area == "PIS" else {})}


def manual_rows(p, area, pid=None):
    """Editable pasted tokens, with a fallback for legacy multiline profiles."""
    saved = (p.get("manual_tokens") or {}).get(area)
    if saved is not None:
        rows = [manual_row(area, row) for row in saved]
    elif area == "AIS":
        tokens = [p.get("aisp_token", ""), *(p.get("aisp_more_tokens") or "").splitlines()]
        rows = [manual_row(area, {"access_token": line}) for line in tokens if line.strip()]
    elif area == "CoF":
        row = manual_row(area, {"access_token": p.get("cof_token"), "consent_id": p.get("cof_consent_id")})
        rows = [row] if row["access_token"] or row["consent_id"] else []
    else:
        rows = []
        for line in (p.get("pisp_authorised") or "").splitlines():
            parts = [x.strip() for x in line.split(",")]
            if len(parts) < 2:
                continue
            consent, token, ptype, role = (parts + [""] * 4)[:4]
            if role.lower().startswith("check"):
                role = "checks"
            rows.append(manual_row(area, {"consent_id": consent, "access_token": token, "ptype": ptype, "role": role}))
    used = load_tokens().get(pid or p.get("_id"), {}).get("used_consents", {}).get(area.lower(), [])
    return [{**row, "used": row["consent_id"] in used} for row in rows]


def usable_consent(entry):
    """A consent the tool can still use with its token. A consent paid outside the tool (payment_id) is used up."""
    expires = entry.get("expires_at")
    return (bool(entry.get("access_token")) and not entry.get("used") and not entry.get("payment_id")
            and (expires is None or expires > time.time() or bool(entry.get("refresh_token"))))


def manual_entries(p, area, pid=None):
    return [e for e in manual_rows(p, area, pid) if usable_consent(e)
            and (e["consent_id"] or (area == "AIS" and e["role"] != "func-revoke"))]


def functional_entries(run, area, flows):
    source = {"AIS": "ais_source", "PIS": "pis_source"}[area]
    pasted = manual_entries(run, area) if run.get(source) == MANUAL else []
    return [e for e in [*flows, *pasted] if usable_consent(e)]


def mark_consent_used(store, pid, area, consent_id):
    b = _tok(store, pid)
    used = b.setdefault("used_consents", {}).setdefault(area, [])
    if consent_id not in used:
        used.append(consent_id)
    for entry in b[area]:
        if entry.get("consent_id") == consent_id:
            entry["used"] = True


def token_requirements(run):
    """Consent slots for the active modes, areas and endpoint selections."""
    if tenant_mode(run) != "E2E":
        return []
    functional = run.get("suite_functional") == "Yes"
    load = run.get("suite_performance", "Yes") == "Yes" or run.get("suite_schema") == "Yes"
    out = []

    def add(area, role, label, ptype=None, func=False, alternate=None):
        out.append(dict(area=area, role=role, label=label, ptype=ptype, functional=func, alternate=alternate))

    if run.get("test_ais") == "Yes":
        if functional or load:
            add("AIS", "load", "All: Data access", func=functional)
        if functional:
            add("AIS", "func-limited", "Functional: Limited permissions", func=True)
            add("AIS", "func-revoke", "Functional: Consent revoke", func=True)
    if run.get("test_pis") == "Yes":
        if functional:
            add("PIS", "func", "Functional: Domestic payment", "domestic", func=True)
        if load:
            keys = set(run.get("pis_endpoints", "").split(","))
            for payment_type, spec in PAYMENT_TYPES.items():
                payment = f"{payment_type}:submit" in keys
                if payment:
                    add("PIS", "payment", spec["short"] + ": payment submission", payment_type)
                if f"{payment_type}:funds-check" in keys:
                    add("PIS", "checks", spec["short"] + ": funds checks", payment_type,
                        alternate=None if payment else "payment")
                reads = any(f"{payment_type}:{what}" in keys for what in ("payment-get", "payment-details", "report-file"))
                if reads and not payment:   # the payment is sent outside the tool; the load reads it
                    add("PIS", "manual", spec["short"] + ": payment already made", payment_type)
    if load and run.get("test_cof") == "Yes" and "confirm" in run.get("cof_endpoints", "").split(","):
        add("CoF", "load", "All: Funds confirmation")
    return out


def create_consents(pid, area, count, ptype=None, role="payment"):
    """Create consents with a client-credentials token and return their authorisation links.
    For PIS, ptype is the payment type; file payments also get their payment file uploaded."""
    run = get_run(pid)
    host = (run.get("rs_host") or "").rstrip("/")
    if not host:
        raise FlowError("The tenant profile has no resource server URL (Tenant profiles → URLs).")
    auth = AuthClient(run)
    cc = auth.client_credentials(SCOPE[area])
    resource, body_fn, sign = CONSENT_RESOURCE[area]
    if area == "PIS":
        ptype = ptype if ptype in PAYMENT_TYPES else "domestic"
        resource = PAYMENT_TYPES[ptype]["consent"]
    created = []
    for _ in range(max(1, min(int(count), 200))):
        file = None
        if area == "PIS":
            body, file = payment_consent_body_for(run, ptype)
        else:
            body = body_fn(run)
            if area == "AIS" and role == "func-limited":   # functional: a consent without balances or transactions
                body["Data"]["Permissions"] = list(LIMITED_PERMISSIONS)
        data = body_bytes(body)
        extra = {"Content-Type": "application/json", "x-idempotency-key": uuid.uuid4().hex}
        if sign and (sig := jws_signature(run, data)):
            extra["x-jws-signature"] = sig
        base = f"{host}{api_path(run, area)}/{resource}"
        r = requests.post(base, data=data, headers=api_headers(run, cc, extra), cert=auth.cert, verify=auth.verify,
                          timeout=30)
        if r.status_code != 201:
            raise FlowError(f"Creating the consent failed ({r.status_code}): {r.text[:300]}")
        consent_id = r.json()["Data"]["ConsentId"]
        if file:   # file payments: upload the payment file before the PSU authorises
            fx = {"Content-Type": file["type"], "x-idempotency-key": uuid.uuid4().hex}
            if (sig := jws_signature(run, file["content"])):
                fx["x-jws-signature"] = sig
            fr = requests.post(f"{base}/{consent_id}/file", data=file["content"], headers=api_headers(run, cc, fx),
                               cert=auth.cert, verify=auth.verify, timeout=60)
            if fr.status_code not in (200, 201, 204):
                raise FlowError(f"Uploading the payment file failed ({fr.status_code}): {fr.text[:300]}")
        link, state, nonce = auth.authorise_url(consent_id, area)
        extra_info = {}
        if area == "PIS":   # kept so the payment can be submitted without reading the consent back
            extra_info = {"ptype": ptype, "role": role if role in PIS_ROLES else "payment",
                          "initiation": body["Data"].get("Initiation"), "risk": body.get("Risk", {})}
        elif area == "AIS" and role in AIS_ROLES and role != "load":
            extra_info = {"role": role, "permissions": body["Data"]["Permissions"]}
        update_tokens(lambda s: _tok(s, pid)["pending"].__setitem__(state, {
            "area": area, "consent_id": consent_id, "nonce": nonce, "created": time.time(), "url": link,
            **extra_info}))
        created.append({"consent_id": consent_id, "state": state, "url": link, **({"ptype": ptype} if ptype else {})})
    return created


def complete_authorisation(redirected_url, state_hint=None):
    """Swap the code from the redirect for tokens and store them with the right test profile.
    Accepts the full redirect URL, or just the authorisation code together with the consent's state."""
    text = (redirected_url or "").strip()
    if text and "://" not in text and "code=" not in text:
        params = {"code": text, "state": state_hint}
    else:
        parsed = urllib.parse.urlsplit(text)
        params = dict(urllib.parse.parse_qsl(parsed.query))
        params.update(dict(urllib.parse.parse_qsl(parsed.fragment)))
        if state_hint and not params.get("state"):
            params["state"] = state_hint
    if "error" in params:
        raise FlowError(f"The financial institution returned an error: {params['error']} {params.get('error_description', '')}")
    code, state = params.get("code"), params.get("state")
    if not code:
        raise FlowError("No authorisation code found in that address. Paste the full URL after the redirect.")
    store = load_tokens()
    match = [(pid, s["pending"][state]) for pid, s in store.items() if state and state in s.get("pending", {})]
    if not match:
        pend = [(pid, k, v) for pid, s in store.items() for k, v in s.get("pending", {}).items()]
        if not state and len(pend) == 1:
            pid, state, p = pend[0]
            match = [(pid, p)]
        else:
            raise FlowError("This authorisation doesn't match a pending consent (unknown state). "
                            "It may have been completed already.")
    pid, p = match[0]
    tok = AuthClient(get_run(pid)).exchange_code(code)
    entry = {"consent_id": p["consent_id"], "access_token": tok["access_token"],
             **{k: p[k] for k in ("ptype", "role", "initiation", "risk") if p.get(k) is not None},
             "refresh_token": tok.get("refresh_token", ""), "expires_at": tok["expires_at"], "created": p.get("created") or time.time()}
    area = p.get("area") or KIND.get(p.get("kind", "ais"), "AIS")

    def put(s):
        b = _tok(s, pid)
        b["pending"].pop(state, None)
        b[area.lower()].append(entry)
    update_tokens(put)
    return {"profile": pid, "area": area, "consent_id": p["consent_id"], "refresh": bool(entry["refresh_token"]),
            "expires_in": int(tok["expires_at"] - time.time())}


AUTH_METHODS = {"tokens": "Paste tokens", "redirect": "Browser redirect", "headless": "Ozone headless"}


def auth_methods(t):
    """How the tenant's consents get tokens: pasted, approved in a browser, or authorised headlessly by this tool."""
    t = t or {}
    raw = t.get("auth_methods")
    if raw is None or raw == "":
        on = ["tokens", "redirect"] + (["headless"] if t.get("auth_method") == "Headless" else [])
    else:
        on = [m for m in str(raw).split(",") if m in AUTH_METHODS]
    return on or ["tokens"]


def headless(t):
    return "headless" in auth_methods(t)


def needs_authorise_endpoint(t):
    return "redirect" in auth_methods(t) or "headless" in auth_methods(t)


def area_auth(run, area):
    """The method a test profile area uses: tokens, redirect or headless, limited to what the tenant allows."""
    allowed = auth_methods(run)
    src = run.get(area.lower() + "_source") or MANUAL
    flow = run.get(area.lower() + "_flow_auth") or ""
    want = "tokens" if src == MANUAL else (flow if flow in ("redirect", "headless") else "redirect")
    if want == "redirect" and want not in allowed and "headless" in allowed and src != MANUAL and not flow:
        want = "headless"
    return want if want in allowed else allowed[0]


def _custom_headers(text):
    out = {}
    for line in (text or "").splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            k, v = line.split(":", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def _hh_call(t, method, url, **kw):
    """One call to Headless Heimdall or Consent Manager, as the bank makes it."""
    mode = t.get("hh_mtls") or "Same as the transport certificate"
    pair = {"Uploaded": ("hh_mtls_cert", "hh_mtls_key"), "None": (None, None)}.get(mode, ("mtls_cert", "mtls_key"))
    cert = (fpath(t[pair[0]]), fpath(t[pair[1]])) if pair[0] and t.get(pair[0]) and t.get(pair[1]) else None
    headers = {"Accept": "application/json", "x-fapi-interaction-id": str(uuid.uuid4()),
               **kw.pop("headers", {}), **_custom_headers(t.get("hh_headers"))}
    try:
        return requests.request(method, url, headers=headers, cert=cert, verify=_verify(t), timeout=30,
                                allow_redirects=False, **kw)
    except requests.RequestException as e:
        raise FlowError(f"{urllib.parse.urlsplit(url).netloc} not reachable: {e}")


def _error_text(r):
    try:
        j = r.json()
        msg = j.get("error_description") or j.get("errorMessage") or j.get("error") or j.get("errorCode")
        if msg:
            return str(msg)[:300]
    except ValueError:
        pass
    return (r.text or "")[:300] or "no details"


def headless_authorise(pid, state):
    """Authorise a pending consent without a browser: the tool plays the bank's side of the journey.
    1. GET {hh}/auth with the authorisation request's query parameters, exactly as the TPP sent them.
    2. PATCH {cm}/consents/{consentId}: Status authorised, the test PSU and its accounts.
    3. POST {hh}/auth/{interactionId}/doConfirm: Heimdall redirects to the TPP with the code.
    4. The code is swapped for tokens like a browser redirect."""
    t = get_run(pid)
    if not headless(t):
        raise FlowError("Ozone headless is not enabled for this tenant (Tenant profiles → Basics → Consent authorisation).")
    missing = [FIELDS[k]["label"] for k in ("hh_url", "cm_url", "psu_user_id", "psu_account_ids")
               if not (t.get(k) or "").strip()]
    if missing:
        raise FlowError("Ozone headless needs " + ", ".join(missing) + " (Tenant profiles → Connections).")
    p = tenant_tokens(pid).get("pending", {}).get(state)
    if not p:
        raise FlowError("That consent is no longer waiting for approval. It may have been authorised already.")
    hh, cm = t["hh_url"].rstrip("/"), t["cm_url"].rstrip("/")
    query = urllib.parse.urlsplit(p.get("url", "")).query
    if not query:
        raise FlowError("The consent has no stored authorisation request. Delete it and create a new one.")
    r = _hh_call(t, "GET", f"{hh}/auth?{query}")
    if r.status_code in (301, 302, 303, 307):
        loc = r.headers.get("Location", "")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).query))
        q.update(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(loc).fragment)))
        raise FlowError("The authorisation server rejected the authorisation request: " +
                        (f"{q.get('error', '')} {q.get('error_description', '')}".strip() or f"redirected to {loc[:200]}"))
    if r.status_code != 200:
        raise FlowError(f"Authorisation server GET /auth returned {r.status_code}: {_error_text(r)}")
    try:
        interaction = r.json()["interaction"]
        iid = interaction["interactionId"]
    except (ValueError, KeyError, TypeError):
        raise FlowError("Authorisation server GET /auth returned no interaction ID: " + (r.text or "")[:300])
    consent_ids = interaction.get("consentIdsList") or [interaction.get("consentId") or p["consent_id"]]
    accounts = [a.strip() for a in (t.get("psu_account_ids") or "").split(",") if a.strip()]
    area = p.get("area") or KIND.get(p.get("kind", "ais"), "AIS")
    if area != "AIS":
        accounts = accounts[:1]   # payments and funds confirmation: exactly one account
    status = "AUTH" if str(t.get("version", "")).startswith("4") else "Authorised"
    body = {"psuIdentifiers": {"userId": t["psu_user_id"].strip()}, "accountIds": accounts,
            "consentBody.Data.Status": status}

    def fail(reason):   # leave no interaction hanging; the TPP gets access_denied
        try:
            _hh_call(t, "POST", f"{hh}/auth/{iid}/doFail",
                     data={"error": "access_denied", "error_description": reason[:200]})
        except FlowError:
            pass
        raise FlowError(reason)

    for cid in consent_ids:
        pr = _hh_call(t, "PATCH", f"{cm}/consents/{urllib.parse.quote(str(cid), safe='')}", json=body,
                      headers={"Content-Type": "application/json"})
        if pr.status_code not in (200, 204):
            fail(f"Consent Manager PATCH /consents/{cid} returned {pr.status_code}: {_error_text(pr)}")
    cr = _hh_call(t, "POST", f"{hh}/auth/{iid}/doConfirm", data={})
    loc = cr.headers.get("Location", "")
    if cr.status_code not in (301, 302, 303, 307) or not loc:
        raise FlowError(f"Authorisation server doConfirm returned {cr.status_code} without a redirect: {_error_text(cr)}")
    result = complete_authorisation(loc, state)
    result["headless"] = True
    return result


def token_overview(pid):
    t, now = tenant_tokens(pid), time.time()
    view = lambda e, d="payment": {"consent_id": e["consent_id"], "expires_in": int(e.get("expires_at", 0) - now),
                                   "refresh": bool(e.get("refresh_token")), "ptype": e.get("ptype", "domestic"),
                                   "role": "manual" if e.get("payment_id") else e.get("role", d),
                                   "used": bool(e.get("used")), "created": e.get("created"),
                                   **({"payment_id": e["payment_id"]} if e.get("payment_id") else {})}
    return {"AIS": [view(e, "load") for e in t["ais"]], "PIS": [view(e) for e in t["pis"]], "CoF": [view(e, "load") for e in t["cof"]],
            "pending": [{"state": k, "area": v.get("area") or KIND.get(v.get("kind", "ais"), "AIS"),
                         "consent_id": v["consent_id"], "url": v["url"], "ptype": v.get("ptype", ""), "created": v.get("created"),
                         "role": v.get("role", "")}
                        for k, v in t["pending"].items()]}


def set_consent_role(pid, consent_id, role):
    if role not in PIS_ROLES and role not in AIS_ROLES:
        raise ValueError("Unknown purpose")
    def put(s):
        b = _tok(s, pid)
        area = "PIS" if role in PIS_ROLES else "AIS"
        # Authorised consents and ones still waiting for approval can both change purpose.
        for e in [*b[area.lower()], *(v for v in b["pending"].values() if (v.get("area") or KIND.get(v.get("kind", "ais"), "AIS")) == area)]:
            if e["consent_id"] == consent_id:
                if e.get("payment_id"):
                    raise ValueError("This consent's payment is already made. Delete the row to start again.")
                if role == "func" and e.get("ptype", "domestic") != "domestic":
                    raise ValueError("Functional tests need a domestic payment consent.")
                e["role"] = role
    update_tokens(put)


def mark_paid(pid, consent_id, payment_id, access_token=""):
    """Record that a PIS consent's payment was sent outside the tool. A pending consent becomes an authorised entry
    (authorised manually); its access token is optional, as payment and consent reads use client credentials."""
    payment_id, access_token = (payment_id or "").strip(), (access_token or "").strip()
    if not payment_id:
        raise ValueError("Enter the payment ID.")

    def put(s):
        b = _tok(s, pid)
        for e in b["pis"]:
            if e["consent_id"] == consent_id:
                if e.get("payment_id"):
                    raise ValueError("This consent's payment is already recorded. Delete the row to start again.")
                if e.get("used"):
                    raise ValueError("This consent was already used for a payment.")
                e["payment_id"], e["role"] = payment_id, "manual"
                if access_token:
                    e["access_token"] = access_token
                return
        for state, v in list(b["pending"].items()):
            if v["consent_id"] == consent_id and (v.get("area") or KIND.get(v.get("kind", "ais"), "AIS")) == "PIS":
                b["pending"].pop(state)
                b["pis"].append({"consent_id": consent_id, "access_token": access_token, "payment_id": payment_id,
                                 "ptype": v.get("ptype", "domestic"), "role": "manual",
                                 **{k: v[k] for k in ("initiation", "risk") if v.get(k) is not None},
                                 "created": v.get("created") or time.time()})
                return
        raise ValueError("That consent isn't in this profile any more.")
    update_tokens(put)


def submit_payment_now(pid, consent_id):
    """Submit an authorised payment consent's payment now, outside a test, and record the payment ID.
    The consent then has the "payment already made" purpose: tests read the payment and never submit it again."""
    run = get_run(pid)
    host = (run.get("rs_host") or "").rstrip("/")
    if not host:
        raise FlowError("The tenant profile has no resource server URL (Tenant profiles → URLs).")
    entry = next((dict(e) for e in tenant_tokens(pid)["pis"] if e["consent_id"] == consent_id), None)
    if not entry:
        raise ValueError("That consent isn't authorised in this profile.")
    if entry.get("payment_id"):
        raise ValueError("This consent's payment is already recorded. Delete the row to start again.")
    if entry.get("used"):
        raise ValueError("This consent was already used for a payment.")
    if not entry.get("access_token"):
        raise ValueError("This consent has no access token, so the tool can't submit its payment.")
    ptype = entry.get("ptype", "domestic")
    spec = PAYMENT_TYPES[ptype]
    auth = AuthClient(run)
    if entry.get("expires_at", 1e18) - 10 < time.time():
        if not entry.get("refresh_token"):
            raise FlowError("The consent's access token has expired and can't be renewed. Authorise a new consent.")
        tok = auth.refresh(entry["refresh_token"])
        entry.update(access_token=tok["access_token"], expires_at=tok["expires_at"],
                     refresh_token=tok.get("refresh_token") or entry["refresh_token"])
    base = f"{host}{api_path(run, 'PIS')}"
    if entry.get("initiation"):     # created by this tool: payment details were kept with the consent
        initiation, risk = entry["initiation"], entry.get("risk", {})
    else:                           # read the payment details back from the financial institution
        cc = auth.client_credentials(SCOPE["PIS"])
        r = requests.get(f"{base}/{spec['consent']}/{consent_id}", headers=api_headers(run, cc, {}),
                         cert=auth.cert, verify=auth.verify, timeout=30)
        if r.status_code != 200 or "Initiation" not in r.json().get("Data", {}):
            raise FlowError(f"Reading the consent failed ({r.status_code}): {r.text[:300]}")
        initiation, risk = r.json()["Data"]["Initiation"], r.json().get("Risk", {})
    data = body_bytes({"Data": {"ConsentId": consent_id, "Initiation": initiation}, "Risk": risk})
    extra = {"Content-Type": "application/json", "x-idempotency-key": uuid.uuid4().hex}
    if (sig := jws_signature(run, data)):
        extra["x-jws-signature"] = sig
    r = requests.post(f"{base}/{spec['payment']}", data=data, headers=api_headers(run, entry["access_token"], extra),
                      cert=auth.cert, verify=auth.verify, timeout=30)
    if r.status_code != 201:
        raise FlowError(f"Submitting the payment failed ({r.status_code}): {r.text[:300]}")
    payment_id = r.json().get("Data", {}).get(spec["id"])
    if not payment_id:
        raise FlowError(f"The payment was accepted but the response has no {spec['id']}.")

    def put(s):
        for e in _tok(s, pid)["pis"]:
            if e["consent_id"] == consent_id:
                e.update(payment_id=payment_id, role="manual", access_token=entry["access_token"],
                         expires_at=entry.get("expires_at"), refresh_token=entry.get("refresh_token", ""))
    update_tokens(put)
    return payment_id


def remove_tokens(pid, area, consent_id=None):
    def rm(s):
        b = _tok(s, pid)
        if area == "pending":
            b["pending"] = {k: v for k, v in b["pending"].items() if consent_id and v["consent_id"] != consent_id}
        else:
            b[area.lower()] = [e for e in b[area.lower()] if consent_id and e["consent_id"] != consent_id]
    update_tokens(rm)


# ================================================================= run history ====
# Each test run is saved in results/<date_time>/ (CSVs + reports). run.json links it to its test profile.
RESULTS_DIR = os.path.join(WORKDIR, "results")
RUN_ID = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{6}$")


def run_dir(run_id):
    if not RUN_ID.match(run_id or ""):
        raise KeyError("Unknown run")
    d = os.path.join(RESULTS_DIR, run_id)
    if not os.path.isdir(d):
        raise KeyError("Unknown run")
    return d


def record_run(run_id, info):
    """Called when a run ends: store which profile it belongs to, plus its summary."""
    d = os.path.join(RESULTS_DIR, run_id)
    os.makedirs(d, exist_ok=True)
    data = {**info, "summary": summarize_run(d)}
    with open(os.path.join(d, "run.json"), "w") as fh:
        json.dump(data, fh, indent=2)
    return data


def summarize_run(d):
    """A very general summary from the run's CSVs and the quick report's verdict."""
    import csv
    s = {}
    try:
        with open(os.path.join(d, "run_stats.csv"), newline="") as fh:
            agg = next((r for r in csv.DictReader(fh) if r.get("Name") == "Aggregated"), None)
        if agg:
            def num(k):
                try:
                    return float(agg.get(k) or 0)
                except ValueError:      # "N/A" when there were no requests
                    return 0.0
            s.update(requests=int(num("Request Count")), failures=int(num("Failure Count")),
                     avg_ms=round(num("Average Response Time")), p95_ms=round(num("95%")), rps=round(num("Requests/s"), 1))
            s["error_pct"] = round(100 * s["failures"] / s["requests"], 2) if s["requests"] else 0
        with open(os.path.join(d, "run_stats_history.csv"), newline="") as fh:
            hist = [r for r in csv.DictReader(fh)]
        if hist:
            ts = [float(r["Timestamp"]) for r in hist if r.get("Timestamp")]
            s.update(started=min(ts), ended=max(ts), duration_s=int(max(ts) - min(ts)),
                     peak_users=int(max(float(r.get("User Count") or 0) for r in hist)),
                     peak_rps=round(max(float(r.get("Requests/s") or 0) for r in hist), 1))
    except FileNotFoundError:
        pass
    try:
        with open(os.path.join(d, "run_fapi.json")) as fh:
            fa = json.load(fh)
        s["fapi"] = {**(fa.get("counts") or {}), "total": len(fa.get("results") or [])}
        if fa.get("started") and not s.get("started"):
            s.update(started=fa["started"], ended=fa.get("ended") or fa["started"],
                     duration_s=int((fa.get("ended") or fa["started"]) - fa["started"]))
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(d, "run_functional.json")) as fh:
            fr = json.load(fh)
        s["functional"] = {**(fr.get("counts") or {}), "total": len(fr.get("results") or [])}
        if fr.get("started") and not s.get("started"):
            s.update(started=fr["started"], ended=fr.get("ended") or fr["started"],
                     duration_s=int((fr.get("ended") or fr["started"]) - fr["started"]))
    except (OSError, ValueError):
        pass
    md = os.path.join(d, "run_summary.md")
    if os.path.exists(md):
        m = re.search(r"\*\*(Passed|Failed)\.\*\*\s*(.+)", open(md, encoding="utf-8").read())
        if m:
            s.update(verdict=m.group(1), verdict_text=m.group(2).strip())
    return s


def list_runs(pid=None, *, with_kpis=False, limit=None):
    out = []
    if not os.path.isdir(RESULTS_DIR):
        return out
    for name in sorted(os.listdir(RESULTS_DIR), reverse=True):
        f = os.path.join(RESULTS_DIR, name, "run.json")
        if RUN_ID.match(name) and os.path.exists(f):
            try:
                with open(f) as record:
                    data = json.load(record)
                    revision = os.fstat(record.fileno()).st_mtime_ns
            except (OSError, ValueError):
                continue
            if pid is None or data.get("profile_id") == pid:
                try:
                    files = set(os.listdir(os.path.join(RESULTS_DIR, name)))
                    kpis = saved_run_kpis(name, revision) if with_kpis else None
                except (FileNotFoundError, KeyError):
                    continue
                row = {"id": name, **data, "has": {"report": "run_report.html" in files,
                                                  "exemption": "run_exemption_report.html" in files}}
                if with_kpis:
                    row["kpis"] = kpis
                out.append(row)
                if limit is not None and len(out) >= limit:
                    break
    return out


THROUGHPUT_TOLERANCE = 0.98
HTTP_FAILURE_STATUS = re.compile(r"\b([45][0-9]{2})\s*:")


def dashboard_benchmarks(suites, context):
    if "performance" not in suites:
        return {}
    peak = context.get("peak_rps")
    factor = context.get("stress_factor") or 2.0
    limits = profile_benchmark_limits(context)
    return {"avg_ms": limits["benchmark_avg_ms"], "error_pct": limits["benchmark_5xx_pct"],
            "rps": round(peak * factor, 2) if peak else None, "rps_tolerance": THROUGHPUT_TOLERANCE}


def dashboard_traffic(endpoints, failures, seconds, status_counts, history_limit=None, include_history=True):
    """Summarize API traffic and preserve the distinction between 4xx and 5xx."""
    api = [e for e in endpoints if e["method"] not in ("AUTH", "CONFIG")
           and not e["name"].endswith(("(token expired)", "(token renewed)"))]
    by_status = {"4": {}, "5": {}}
    api_names = {e["name"] for e in api}
    for failure in failures:
        match = HTTP_FAILURE_STATUS.search(failure["error"])
        failure["status"] = match.group(1) if match else None
        if (not seconds and match and failure["name"] in api_names
                and failure["method"] not in ("AUTH", "CONFIG")):
            counts = by_status[match.group(1)[0]]
            name = failure["name"]
            counts[name] = counts.get(name, 0) + failure["count"]
    for code, detail in status_counts.items():
        if len(code) == 3 and code.isdigit() and code[0] in by_status:
            counts = by_status[code[0]]
            for name, count in detail["endpoints"].items():
                counts[name] = counts.get(name, 0) + count
    for e in api:
        e["http_4xx"] = by_status["4"].get(e["name"], 0)
        e["http_5xx"] = by_status["5"].get(e["name"], 0)

    history = []
    samples = seconds[-history_limit:] if history_limit else seconds
    for ts, count, codes, timings, *_ in (samples if include_history else ()):
        if not count:
            continue
        ms = sum(v[1] for v in timings.values())
        rates = [100 * sum(n for code, n in codes.items() if len(code) == 3 and code.startswith(k)) / count
                 for k in ("5", "4")]
        history.append([ts, None, round(ms / count, 2) if timings else None, *rates, timings])

    requests = sum(e["requests"] for e in api)
    avg = sum((e["avg_ms"] or 0) * e["requests"] for e in api) / requests if requests else None
    return {"requests": requests, "avg_ms": avg, "http_4xx": sum(by_status["4"].values()),
            "http_5xx": sum(by_status["5"].values()), "history": history}


def median_rtt(tl):
    vals = sorted(value for _, value in ((tl or {}).get("rtt") or []) if value is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2


def time_split(tl):
    """Per endpoint, average milliseconds per request: connection setup, network, server (estimated), download."""
    rtt = median_rtt(tl) or 0.0
    out = {}
    for name, p in (tl or {}).get("phases", {}).items():
        n = p.get("n") or 0
        if not n:
            continue
        setup = (p["tcp_ms"] + p["tls_ms"]) / n
        wait = p["wait_ms"] / n
        network = min(rtt, wait)
        out[name] = {"setup": setup, "network": network, "server": max(0.0, wait - network),
                     "download": p["dl_ms"] / n, "total": p["total_ms"] / n, "n": n, "new_conns": p["conn_n"],
                     "tcp": p["tcp_ms"] / max(1, p["conn_n"]), "tls": p["tls_ms"] / max(1, p["conn_n"])}
    return out


def dashboard_timing(timeline, *, history_limit=None):
    """TCP probe samples and a request-weighted rolling wait for the first byte."""
    seconds = timeline.get("secs") or []
    probes = {ts: ms for ts, ms in timeline.get("rtt") or [] if ms is not None}
    waits = {}
    samples = deque()
    count, total = 0, 0.0
    for row in seconds:
        ts = row[0]
        while samples and samples[0][0] <= ts - 10:
            _, n, ms = samples.popleft()
            count, total = count - n, total - ms
        if len(row) > 4 and row[4][0]:
            n, ms = row[4]
            samples.append((ts, n, ms))
            count, total = count + n, total + ms
        if count:
            waits[ts] = round(max(0.0, total / count), 2)
    history = [[ts, probes.get(ts), waits.get(ts)] for ts in sorted(probes.keys() | waits.keys())]
    return {"history": history[-history_limit:] if history_limit else history, "split": time_split(timeline)}


def run_dashboard(run_id, *, include_history=True):
    """A finished run in the same shape as the live status, rebuilt from its saved files."""
    import csv
    d = run_dir(run_id)
    p = lambda name: os.path.join(d, name)

    def load(name, default):
        try:
            with open(p(name)) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return default

    def rows(name):
        try:
            with open(p(name), newline="") as fh:
                return list(csv.DictReader(fh))
        except OSError:
            return []
    num = lambda v: float(v) if v not in (None, "", "N/A") else None
    rec, ctx = load("run.json", {}), load("context.json", {})
    s = rec.get("summary") or summarize_run(d)
    stats = rows("run_stats.csv")
    eps = [{"method": r["Type"], "name": r["Name"], "requests": int(num(r["Request Count"]) or 0),
            "failures": int(num(r["Failure Count"]) or 0), "avg_ms": num(r["Average Response Time"]),
            "p95_ms": round(num(r["95%"]) or 0), "rps": round(num(r["Requests/s"]) or 0, 2)}
           for r in stats if r.get("Name") != "Aggregated"]
    agg = next((r for r in stats if r.get("Name") == "Aggregated"), {})
    errors = sorted(({"method": r["Method"], "name": r["Name"], "error": r["Error"][:400],
                      "count": int(num(r["Occurrences"]) or 0)} for r in rows("run_failures.csv")), key=lambda x: -x["count"])
    hist = [[int(num(r["Timestamp"])), int(num(r["User Count"]) or 0), num(r["Requests/s"]) or 0, num(r["Failures/s"]) or 0,
             num(r["50%"]), num(r["95%"]), num(r.get("99%"))] for r in rows("run_stats_history.csv") if r.get("Timestamp")]
    schema = load("run_schema.json", None)
    suites = load("run_suites.json", None)
    if isinstance(suites, dict):
        suites = suites.get("suites")
    tl = load("run_timeline.json", {})
    functional = load("run_functional.json", None)
    if functional:
        functional["running"] = False
    fapi = load("run_fapi.json", None)
    if fapi:
        fapi["running"] = False
    if not suites:
        suites = (["performance"] if stats and not schema else []) + (
            ["schema"] if schema else []) + (["functional"] if functional else []) + (["fapi"] if fapi else [])
        suites = suites or ["performance"]
    traffic = dashboard_traffic(eps, errors, tl.get("secs") or [], tl.get("errors") or {}, include_history=include_history)
    benchmarks = dashboard_benchmarks(suites, ctx)
    sustained = None
    if hist:
        peak = max(row[1] for row in hist)
        first = next(i for i, row in enumerate(hist) if row[1] == peak)
        window = [row[2] for row in hist[first + 3:] if row[1] == peak] or [row[2] for row in hist[first:]]
        sustained = sum(window) / len(window)
    return {"ok": True, "state": "finished", "run_id": run_id, "record": rec, "functional": functional, "fapi": fapi,
            "started": s.get("started"), "ended": s.get("ended"), "duration_s": s.get("duration_s"),
            "profile": {"id": rec.get("profile_id"), "name": rec.get("profile_name") or ctx.get("profile"),
                        "tenant": rec.get("tenant_name") or ctx.get("tenant"), "mode": ctx.get("mode") or "E2E",
                        "areas": rec.get("areas") or ctx.get("areas") or [], "suites": suites or ["performance"],
                        "standard": ctx.get("standard"), "changes": ctx.get("changes") or []},
            "traffic": traffic, "benchmarks": benchmarks, "benchmark_rps": sustained,
            "timing": dashboard_timing(tl) if include_history else None,
            "warmup": tl.get("warmup") if include_history else None,
            "users": s.get("peak_users"), "user_tps": rec.get("user_tps"),
            "total": {"requests": s.get("requests", 0), "failures": s.get("failures", 0), "rps": s.get("rps", 0),
                      "peak_rps": s.get("peak_rps"), "avg_ms": s.get("avg_ms"), "p95_ms": s.get("p95_ms"),
                      "fail_per_s": round(num(agg.get("Failures/s")) or 0, 2)},
            "endpoints": sorted(eps, key=lambda x: x["name"]), "errors": errors[:15], "schema": schema,
            "slow": (tl.get("slow") or [])[:15], "slow_ms": tl.get("slow_ms"),
            "notices": [n[1] for n in tl.get("notices", [])][-10:], "history": hist if include_history else [],
            "has_report": os.path.exists(p("run_report.html"))}


@lru_cache(maxsize=256)
def saved_run_kpis(run_id, revision):
    """Cache compact KPIs from the saved dashboard, keyed by the run record's revision."""
    dash = run_dashboard(run_id, include_history=False)
    traffic, bench = dash["traffic"], dash["benchmarks"]
    requests = traffic["requests"]
    error_rate = 100 * traffic["http_5xx"] / requests if requests else None
    rps = dash["benchmark_rps"] if bench.get("rps") is not None else dash["total"]["rps"]
    slow = None
    if bench.get("avg_ms") is not None and requests:
        slow = sum(e.get("http_4xx") is not None and e["requests"] > 0 and
                   e["avg_ms"] is not None and e["avg_ms"] > bench["avg_ms"] for e in dash["endpoints"])

    schema, functional = dash["schema"], dash["functional"]
    conformance = {}
    if schema:
        total, failed = schema.get("validated", 0), schema.get("failed", 0)
        conformance["schema"] = {"total": total, "passed": total - failed, "failed": failed}
    if functional:
        counts = functional.get("counts") or {}
        conformance["functional"] = {"total": functional.get("total", 0), "passed": counts.get("passed", 0),
                                     "failed": counts.get("failed", 0) + counts.get("error", 0)}
    fapi = dash.get("fapi")
    if fapi:
        counts = fapi.get("counts") or {}
        conformance["fapi"] = {"total": fapi.get("total", 0), "passed": counts.get("passed", 0),
                               "failed": counts.get("failed", 0) + counts.get("error", 0)}
    return {"rps": round(rps, 2) if requests and rps is not None else None,
            "rps_below_target": rps is not None and bool(bench.get("rps")) and rps < bench["rps"] * THROUGHPUT_TOLERANCE,
            "error_rate": error_rate, "error_rate_above_target": error_rate is not None and
            bench.get("error_pct") is not None and error_rate > bench["error_pct"],
            "slow_endpoints": slow, "conformance": conformance}


def delete_run(run_id):
    import shutil
    directory = run_dir(run_id)
    if not os.path.isfile(os.path.join(directory, "run.json")):
        raise ValueError("Only saved runs can be deleted.")
    shutil.rmtree(directory)


def run_context(run, run_id):
    """Details for the report header: tenant profile, test profile, standard and every known URL."""
    def _num(v):
        try:
            return float(v) if v is not None and str(v).strip() else None
        except ValueError:
            return None
    if tenant_mode(run) == "Integration":
        oc = (run.get("oc_base_uri") or "").rstrip("/")
        norm = lambda p: ("/" + p.strip("/")) if (p or "").strip("/") else ""
        urls = [("Ozone Connect base URL", oc),
                ("Ozone Connect AIS", oc + norm(run.get("oc_ais_path")) if run.get("test_ais") == "Yes" else ""),
                ("Ozone Connect PIS", oc + norm(run.get("oc_pis_path")) if run.get("test_pis") == "Yes" else "")]
        urls += [(u["label"], u["url"]) for u in other_urls(run)]
        return {"run_id": run_id, "tenant": run.get("tenant_name"), "profile": run.get("profile_name"),
                "mode": "Integration", "platform": run.get("platform") or "Ozone",
                "authentication": run.get("oc_auth") or "None",
                "peak_rps": _num(run.get("peak_rps")), "stress_factor": _num(run.get("stress_factor")) or 2.0,
                **profile_benchmark_limits(run),
                "standard": f"Ozone Connect · {run.get('oc_spec') or 'UK OBIE'}",
                "areas": [a for a in INTEGRATION_AREAS if run.get("test_" + a.lower()) == "Yes"],
                "urls": [{"label": k, "url": v} for k, v in urls if v], "changes": run.get("_overrides") or []}
    d = run.get("discovery") or {}
    urls = [("Discovery document", run.get("well_known")),
            ("Issuer", run.get("issuer") or d.get("issuer")),
            ("Authorisation endpoint", run.get("auth_endpoint") or d.get("authorization_endpoint")),
            ("Token endpoint", run.get("token_endpoint") or d.get("token_endpoint")),
            ("Pushed authorisation (PAR) endpoint", d.get("pushed_authorization_request_endpoint")),
            ("Keys (JWKS)", d.get("jwks_uri")),
            ("Resource server", run.get("rs_host"))]
    return {"run_id": run_id, "tenant": run.get("tenant_name"), "profile": run.get("profile_name"), "mode": "E2E",
            "peak_rps": _num(run.get("peak_rps")), "stress_factor": _num(run.get("stress_factor")) or 2.0,
            **profile_benchmark_limits(run),
            "standard": f"UK Open Banking v{run.get('version', '')}",
            "areas": [a for a in AREAS if run.get("test_" + a.lower()) == "Yes"],
            "urls": [{"label": k, "url": v} for k, v in urls if v], "changes": run.get("_overrides") or []}
