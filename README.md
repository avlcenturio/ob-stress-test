# Ozone Attestation

Evidence that a financial institution's UK Open Banking APIs (v3.1 and v4.0) are ready to go live. Describe each
financial institution once, define reusable test profiles, generate tokens through the real consent flow, choose the
tests to include, and get one **Ozone Attestation report** with a verdict per test, all from the browser.

Two **testing scopes**, chosen per test profile (a tenant profile can be set up for one or both):

| Scope | What is tested | How |
|---|---|---|
| **E2E** | The public UK Open Banking APIs, end to end (TPP → platform → bank) | As a TPP: real consents approved at the bank, tokens, OBIE calls |
| **Integration** | The financial institution's side of its integration with the platform. For Ozone: the bank's **Ozone Connect** implementation | Called directly, the way the Ozone platform calls it: same authentication, `o3-*` headers and payment envelopes; no consents needed |

| Test | What it checks | Judged against |
|---|---|---|
| **Performance** | Throughput, response times and error rate under load (built on [Locust](https://locust.io)) | Open Banking Limited (OBL) Operational Guidelines benchmarks |
| **Schema conformance** | Every response's status code, content type, headers and JSON body (types, formats, code lists, required fields) | The official UK Open Banking OpenAPI specifications, validated with [Schemathesis](https://schemathesis.readthedocs.io) |

The report is readiness evidence. It complements, and doesn't replace, official certification such as OBL's
Functional Conformance Suite or the OpenID Foundation's FAPI conformance tests.

- **Tenant profiles:** each financial institution in scope, set up from its OpenID discovery document
- **Test profiles:** load, the APIs to call and their weights, tokens and test data, per test scenario
- **Consent flow built in:** create consents, approve them in the browser, tokens are captured and renewed automatically
- **AIS, PIS and CoF:** account information, domestic payments and confirmation of funds
- **Tests to include:** performance, schema conformance, or both, per test profile
- **Reports:** an attestation summary with a verdict per test; OBL benchmarks, charts, per-endpoint results; schema issues with the field, the rule in the specification and example interaction IDs; PDF download
- **Run history:** every run is kept under its test profile, with summary and downloads
- **Runs anywhere:** Python on your machine, or a Docker image for a laptop or a server (login + HTTPS)

---

## Contents

- [Quick start](#quick-start)
- [How it works](#how-it-works)
- [Tenant profiles](#tenant-profiles)
- [Test profiles](#test-profiles)
- [Running a test](#running-a-test)
- [Reports and the Passed/Failed verdict](#reports-and-the-passedfailed-verdict)
- [Console runs, smoke tests and agents](#console-runs-smoke-tests-and-agents)
- [Deployment](#deployment)
- [Configuration reference](#configuration-reference)
- [Project structure](#project-structure)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Third-party software](#third-party-software)

---

## Quick start

### With Docker (recommended)

```bash
docker compose up -d --build
```

Open **http://localhost:8089**. By default it is reachable from your own machine only.

### With Python

Requires Python 3.10 or newer.

```bash
./setup.sh                          # creates .venv and installs everything
source .venv/bin/activate
locust -f locustfile.py
```

Open **http://localhost:8089**. For one-click PDF reports also run
`pip install playwright && playwright install --with-deps chromium`.

### First steps

1. **Tenant profiles → New tenant profile:** enter the financial institution's discovery URL and follow the steps.
2. **Test profiles → New test profile:** choose the tenant profile, the APIs, the load and how tokens are supplied.
3. **Run a test** (the home page, or **Run** on a test profile): choose the test profile and press **Start**.
4. Follow the run live; when it ends, open the report from the result (or later from **Test profiles → Runs**).

---

## How it works

```
Tenant profile  ──►  Test profile  ──►  Run  ──►  Report
(the financial        (what to test,       (Locust)    (OBL benchmarks,
 institution)          how hard, tokens)                 charts, PDF)
```

| | Holds | Changes |
|---|---|---|
| **Tenant profile** | URLs, client registration, certificates, supported APIs and standard version | Rarely: set up once per financial institution |
| **Test profile** | Load, APIs to call and their weights, tokens, test data | Often: one per test scenario |
| **Run** | Results, summary and reports of one test | Every time you press Start |

---

## Tenant profiles

Open **Tenant profiles** in the header, or `/ob-tenants`. A tenant profile describes a financial
institution in scope of the stress testing. **New tenant profile** walks through:

| Step | What you set |
|---|---|
| **1. Tenant** | Name and OpenID discovery URL. *Fetch discovery document* fills in everything the financial institution publishes; if its server uses self-signed certificates, you're offered *Accept self-signed certificates and retry* |
| **2. URLs** | Resource server (suggested), issuer, authorisation and token endpoints, client ID, client authentication, redirect URL, response type |
| **3. Certificates** | TLS certificate verification (and CA file), transport certificate and key (mTLS), signing key and key ID, signature issuer. Checked on upload: format, expiry, key matches certificate |
| **4. Supported APIs** | AIS, PIS and/or CoF, and the UK Open Banking version (3.1 or 4.0) |
| **5. AIS / PIS / CoF APIs** | The endpoints this financial institution supports |
| **6. Review and save** | Summary, anything still missing, *Test connection* |

**TLS certificate verification:** *Verify against trusted CAs* (default), *Accept self-signed
certificates* (for servers whose certificates can't be traced to a publicly trusted root CA) or
*Verify with a custom CA file*.

**Client authentication** at the token endpoint:

| Method | Needs |
|---|---|
| `tls_client_auth` | Client ID + transport certificate |
| `client_secret_basic` | Client ID + client secret, sent as `Authorization: Basic base64(client_id:client_secret)` |
| `client_secret_post` | Client ID + client secret in the request body |

**Redirect URL:** defaults to this app's own address (`…/ob-callback`), so consent approvals are
captured automatically. It must be registered for your client at the financial institution.

Tenant profiles can be exported and imported as YAML, optionally including tokens and certificates.

---

## Test profiles

Open **Test profiles** in the header, or `/ob-profiles`. A test profile runs against one tenant
profile and holds everything that changes from test to test.

| Step | What you set |
|---|---|
| **1. Profile** | Name and tenant profile |
| **Tests** | Which tests to include: Performance and/or Schema conformance, and for schema conformance which responses to validate (see [Schema conformance](#schema-conformance)) |
| **2. Scope** | The areas to test (only those the tenant profile supports) and, for each, the APIs to call with their weights |
| **3. Load** | Users, ramp up, requests per second per user (the total is shown live), run time (e.g. 10m, 1h30m; empty = until Stop), payment submissions (at the start or spread), peak-hour requests per second of the existing digital channel and the stress factor (the throughput target is shown live), mix of users between areas |
| **4. AIS / PIS / CoF tokens** | How tokens are supplied, plus the test data |
| **5. Review and save** | Summary and anything still missing |

### Supplying tokens

- **Paste tokens:** use tokens you already have; consent steps are skipped.
- **Consent flow:** the test data (permissions, payment details) appears first, because consents
  are built from it. Then:
  1. **Create** one or more consents.
  2. Click **Authorise ↗**, log in as the test user and approve.
  3. The financial institution redirects back to this app and the consent turns **Ready** by itself.
     If the redirect doesn't arrive, use **Didn't come back?** and paste the redirect URL or
     just the authorisation code.

Tokens are renewed with the refresh token when they expire, also during a run. Each authorised
payment consent is used for exactly one payment.

### Payments (PIS)

All UK Open Banking payment types except VRP: domestic, domestic scheduled, domestic standing
orders, international, international scheduled, international standing orders and file payments.

- **Submitting a payment happens exactly once per authorised consent** (that's how payment consents
  work), so it has no weight. *Load → Payment submissions* chooses when:
  - **At the start, as fast as possible** (default, for stress tests): all payments are submitted
    first, then the full load goes to the other endpoints.
  - **Spread over the run time** (for long runs): evenly over the run (over the first minute if no
    run time is set).

  The start page summary shows what will happen, e.g. *3 submissions at the start*. Funds checks only
  work before a consent's payment is submitted, so with *At the start* they stop almost immediately.
- **Everything else is repeatable and shares the remaining requests per second by weight:** creating
  consents, reading consents and payment files, funds checks (until the consent's payment is
  submitted), reading payments and standing orders, payment details and report files.
- Calls that can't run yet (e.g. reading payments before the first submission) give their share to
  the others; if nothing can run, the test records a notice explaining why instead of going quiet.
- **Consents and their purpose:** in *PIS tokens*, choose the payment type and what each consent is
  for next to *Create*: **payment** (submitted once) or **funds checks** (kept for funds checks, never
  submitted); the purpose can be changed per consent later. When a payment type has both funds checks
  and submission ticked, the profile needs **at least 2 consents: 1 for funds checks and 1 for
  payment**, so funds checks keep running for the whole test. Pasted consents use lines of
  `ConsentId,AccessToken,type,purpose` (type and purpose optional: domestic, payment).
- Consents created in the tool keep their payment details, so a payment is submitted without reading
  the consent first. Pasted consents need that read; it shows as
  *GET …-consents/[id] (read before submitting)*.
- Notices about the run (e.g. calls that can't run yet) appear on the live Run page and under
  *Notes from the run* in the report, not as failed requests.
- **Request templates:** each payment type has an editable JSON template for its consent request,
  pre-filled for UK OB v3.1 or v4.0, with placeholders such as `{{Amount}}`, `{{CreditorId}}`,
  `{{ExecutionDateTime}}`, `{{Frequency}}` and `{{IntlCurrency}}`. Edit one only if your financial
  institution needs something different (e.g. its supported standing order frequency codes).
- **File payments:** Open Banking JSON (`UK.OBIE.PaymentInitiation.3.1`) or ISO 20022 pain.001
  (`UK.OBIE.pain.001.001.08`); the file is generated and uploaded when the consent is created, with
  its hash, number of transactions and control sum calculated automatically.

### Run history

Each profile card shows its latest run. **Runs** lists every run of the profile, newest first, with
a summary (duration, users, requests, requests per second, errors, p95, Passed/Failed) and downloads
for the **Report**, **Summary** and **CSV** data.

---

## Running a test

**Run a test** (http://localhost:8089, the home page) lists the test profiles by tenant profile. Choose one
and press **Start**; profiles that aren't ready say why, with a link to fix them. Everything comes from
the profile: scope, tests, users, ramp up, requests per second per user, run time, throughput target and
host, shown as a summary next to **Start**.

While it runs, the same page shows the run live: users, requests per second, requests, failures,
response time (p95 and average) and, with schema conformance, how many responses conform; charts of
throughput and response time; every endpoint with its numbers; and the most frequent failures. The test
stops by itself after the profile's run time (or runs until **Stop** if the run time is empty). When it
ends the report is built and the page shows the verdict with **Open the report**, **PDF**, **Summary**
and **Data (CSV)**, plus the recent runs of every profile.

Locust's own page is still available at http://localhost:8089/?locust=1 if you need its raw charts.

### Functional conformance (E2E scope)

The same option on an E2E test profile runs test cases as a TPP through the platform, against the UK Open Banking
specification of the tenant profile's version (v4.0 by default):

- **Consents:** creation (201, awaiting authorisation, permissions or initiation as requested), read-back, deletion,
  unknown consents; invalid permissions, no permissions, transactions permissions without credits/debits, past
  expiry, invalid amount, missing creditor; no token, invalid token, client-credentials token on account data.
- **Accounts:** reads with an authorised consent (schema-validated), only the consented accounts, accounts outside
  the consent refused, date windows, Links.Next paging without repeats, Links.Self and Meta, `x-fapi-interaction-id`
  played back.
- **Permissions and lifecycle:** a consent with only ReadAccountsBasic can't read balances or transactions and gets
  accounts without identification; a deleted consent's token is refused.
- **Payments:** idempotency (same key and body → same consent; same key, other body → refused), missing
  `x-idempotency-key`, missing or wrong `x-jws-signature`; with an authorised consent: status authorised, a payment
  that differs from its consent refused, submission (201), replay with the same key, read-back, consent consumed,
  second payment refused.

Some cases need consents authorised in advance. On the AIS and PIS token steps, create them with a purpose:
**Functional: limited permissions**, **Functional: to revoke** (used up by each run) and, for PIS, **Functional tests**
(used up by each run). The Tests step lists what is still missing; without them those cases are skipped, with the
reason. Functional consents are never used by the load.

### Functional conformance (Integration scope)

Tick **Functional conformance** on a test profile's **Tests** step (Integration scope). Before any load, the tool runs
test cases one at a time against the bank's Ozone Connect, the way the Ozone platform calls it:

- **Positive:** every ticked endpoint answers with its documented success response, validated against the schema.
- **Negative:** missing or unknown `o3-aspsp-id`, missing `o3-psu-identifier`, missing `accountIds`, no authentication,
  a JWT signed with another key, expired or for another audience, unknown account / transaction / payment IDs,
  invalid `fromBookingDateTime` / `toBookingDateTime` / `balanceType`, malformed payment and consent bodies; each must
  be refused with the right status and an `Error` body.
- **Business logic:** only the requested accounts come back, one unknown account doesn't stop the others, unknown
  accounts give an empty list, balance-type / status / credit-debit filters, date windows, paging (no repeats, totals
  add up), single records match the lists, statement transactions fall inside the statement period, payment ids are
  unique, a payment reads back with the same id and end-to-end id.
- **OBIE version:** for UK Open Banking v4.0 tenants (Supported APIs → version), `o3-api-uri` carries
  `/open-banking/v4.0/…`, payment bodies use the v4.0 format, and responses must use the v4.0 code lists the
  specification gives per field (account subtype, balance type, transaction status, direct-debit and standing-order
  status, ISO 20022 payment status).

Cases are generated from the numbered requirements in the vendored Ozone Connect specification (e.g. `ACC-010-020`),
with their level: a failed **MUST** fails the test, **SHOULD** is a warning, **MAY** is reported only. Options: negative
cases, business logic and optional requirements can be switched off. The dashboard shows progress and every result
with the request and response; the report adds a *Functional conformance* section. The load (if included) starts
after the cases, and its run time counts from then.

### Navigating the app

Every page has the same header: **Run a test**, **Test profiles** and **Tenant profiles**. Lists show one compact
row per profile with its readiness and last outcome, one main action (**Run**, **Fix profile** or **Edit**) and a
**•••** menu for the rest. **Fix profile** opens the exact step that needs attention; after saving you go back to
**Run a test** with the same profile selected. Editors have step tabs (test profile: Basics, Tests, API scope,
Load, tokens or Test data, Review; tenant profile: Basics, Connections, Certificates, Supported APIs, Review) and one
**Save** control. Run histories use the same columns everywhere; *Failed requests* counts every failed request
(HTTP errors, timeouts, connection failures), while the report's *5xx rate* counts server errors only.


**Without the web UI:**

```bash
locust -f locustfile.py --headless -u 20 -r 2 -t 10m --ob-profile "Peak AIS"
# with Docker:
docker compose run --rm ob-stress-test --headless -u 20 -r 2 -t 10m --ob-profile "Peak AIS"
```

Users, ramp up and run time come from the profile; `-u`, `-r` and `-t` on the command line override them, and `--ob-user-tps` overrides the requests per second per user.

**Choosing the numbers:** a single user waits for each response before sending the next request, so
it can manage at most about `1000 / average response time (ms)` requests per second. For more load,
add users rather than raising the per-user rate.

---

## Reports and the Passed/Failed verdict

Every run is saved to `results/<date_time>/`. Reports are available from **Download Data** (current
run) and **Test profiles → Runs** (every run). **Download PDF** at the top of the report downloads
an A4 PDF when Playwright is installed (always in the Docker image); otherwise it opens the
browser's print dialog, where *Save as PDF* gives the same result.

The report contains:

- The tenant profile, test profile, standard, areas tested and every URL from the discovery document
- The verdict and key figures, plus a note when many requests got errors other than 5xx (e.g. 429 rate limiting)
- **Benchmarks:** throughput and users, performance, error rate, availability
- *What we found*: only when the run fails, naming what failed and where
- **1. Throughput and users:** requests per second and users, with the throughput target line
- **2. Performance:** average response time per endpoint over time, average per endpoint, where the time goes (connection setup, network, server, download), network latency over time, percentiles (for engineers)
- **3. Error rate:** 5xx errors against the benchmark, all other errors by type, and the errors-by-type table
- **4. Endpoints summary:** requests, average, p95, 5xx and 4xx per endpoint

### Schema conformance

When a test profile includes **Schema conformance**, the responses the run receives are validated against the official
UK Open Banking OpenAPI specification for the tenant profile's version (v3.1 → 3.1.11, v4.0 → 4.0.1 Update 1; the
files are in [`specs/`](specs/README.md), unchanged from Open Banking Limited's repository). For each response:

- the **status code** must be documented for that endpoint;
- the **content type** must be one the specification allows, and required **headers** must be present;
- the **JSON body** must match the response schema: required fields, types, formats (dates, URIs, amounts),
  maximum lengths and **code lists** (e.g. `AccountSubType`, `CardSchemeName`).

Validation runs after each response has been timed, so it doesn't affect the performance results. *Responses to
validate* sets how many: **Every response** (best for short conformance runs) or **Sampled** (every response for the
first 25 calls of each endpoint, then one in 20; suits long or heavy runs).

The report's **Schema conformance** section lists every endpoint called with how many responses conformed, then each
distinct issue once: the rule broken, the field in the response (`Data/Account/*/Description`), where the rule is
defined in the specification, how many responses had it, and example `x-fapi-interaction-id`s the financial institution
can look up. The test passes when every validated response conforms. Results are saved as `run_schema.json` beside
the run's other files.

To cover every endpoint, tick the APIs to call in *Scope* and run long enough for each to be called (the report shows
any that weren't). Run with a single process (the default); validation results aren't collected from distributed workers.

### Integration scope (Ozone Connect)

On the tenant profile's **URLs** step, tick **Integration testing**. That adds the **Integration** step, which holds how
to reach the bank's side, and an **Ozone Connect APIs** list next to the TPP APIs on the AIS and PIS steps. A test
profile then chooses its **Testing scope** (E2E or Integration) on its first step; a tenant set up for only the
integration needs no discovery document.

| Setting | |
|---|---|
| Platform in scope | Ozone |
| Ozone Connect base URL, AIS and PIS base paths | e.g. `https://ozone-connect.bank.example` + `/obie` |
| Provider ID | Sent as `o3-aspsp-id` / `o3-provider-id` |
| Authentication | As the platform supports: **None**; **JWT auth** (signed JWT in `Authorization`: PS256/RS256/ES256/HS256/none, iss, sub, aud, validity, kid, extra claims, optional `x-cert-dn`); **OAuth2 client credentials** (token endpoint or discovery URL, `client_secret_basic`, `private_key_jwt` or `tls_client_auth`, scope) |
| Client certificate (mTLS) | **Generated by this tool** (default: a key pair and self-signed certificate made for the tenant profile), **Uploaded**, **Same as the transport certificate**, or **None**. Works with any authentication |
| Ozone Connect server certificate | TLS check for the Ozone Connect server, separate from the public APIs' setting |
| Custom headers | Sent with every call, e.g. an API key (stored as a secret) |
| Other URLs in scope | Anything else that is part of the integration, `Label \| URL` per line; checked by *Test connection* and listed in the report |

**This tool's credentials** (on the same step) shows what the bank sets up on its Ozone Connect side so it accepts
the calls, with downloads: the client certificate (PEM) and its details (subject, issuer, validity, SHA-256
fingerprint), a signing request (CSR) for the bank's CA to issue its own certificate (upload that back to replace the
self-signed one), the JWT signature verification key as JWKS or PEM (generate a key here or upload one), and a
plain-text set-up sheet with all of it. Private keys are never downloadable.

The AIS and PIS steps then list the Ozone Connect endpoints (accounts, per-account data, transactions with paging and single
transactions, statements, bulk endpoints, customer, products; payments, payment status and details, payment-consent
validation). In the test profile, a **Test data** step replaces the token steps: the customer (PSU identifiers, sent
Base64-encoded in `o3-psu-identifier`), the account IDs, the calling TPP's IDs, an optional consent ID, the transaction
window and the payment details. Every call carries the `o3-*` headers Ozone sends; payments are wrapped the way Ozone
forwards them (`paymentType`, the TPP's original request and headers, the TPP).

Performance and schema conformance work the same way in both modes; in Integration mode schema conformance checks
the Ozone Connect specification (see [`specs/`](specs/README.md)). Running both modes against the same bank shows how
much time the platform adds, and whether data that conforms to Ozone Connect still conforms to the public standard.

### How response times are measured

Each response time runs from sending the request until the last byte of the response arrives, as seen
from the machine running the test. The report splits it per request:

| Part | Measured how |
|---|---|
| **Connection setup** | DNS, TCP and TLS (mTLS) handshake, timed whenever a new connection is opened; reused connections skip it |
| **Network round trip** | A TCP connect to the resource server every 5 seconds during the run |
| **Server processing (estimated)** | Time until the first byte of the response, minus the network round trip |
| **Download** | From the first byte until the last byte of the response body |

The financial institution's exact internal time can only come from its side (some APIs return a
`Server-Timing` header; each request also carries an `x-fapi-interaction-id` it can look up).

### Open Banking benchmarks

From the OBL Operational Guidelines v4.0.1, *Availability and performance*:

| Requirement | Benchmark | In the stress test report |
|---|---|---|
| **Throughput and users** | ≥ peak-hour requests per second of the existing digital channel × stress factor (2) | Sustained requests per second once all users are running; *Not assessed* if no peak-hour figure is set |
| **Performance** | Average response ≤ 750 ms per endpoint (AIS: per page of up to 100 records) | Every API endpoint's average must meet it |
| **Error rate** | ≤ 0.5% 5xx responses | 5xx only; 4xx are attributable to the TPP |
| **Availability** | 99.5% uptime per quarter | **Not in scope.** Availability is measured over a longer period and belongs in a dedicated availability report covering at least three months |

A run **passes** when throughput (if a target is set), performance and error rate are all met. The throughput target is the busiest hour of the existing digital channel (PSU interface) multiplied by the stress factor, 2 by default, to add the stress element; within 2% counts as met. Token renewals and settings lines
are shown in the tables but don't count towards the verdict. Percentiles (median, p95, p99) are
shown for information; Locust approximates them by rounding to 10 ms between 100 ms and 1 s, and to
100 ms above 1 s.

**Report from the command line:**

```bash
python report.py results/2026-11-13_101500/run
python report.py results/2026-11-13_101500/run --avg-ms 750 --max-5xx-pct 0.5
```

---

## Console runs, smoke tests and agents

**Console.** `attest.py` runs test profiles without the browser, using the same data folder (in Docker: `/data`).
Runs appear in Recent runs like any other, labelled with where they came from.

```bash
python attest.py list                                    # test profiles and whether they're ready
python attest.py run   --profile "Load test"             # as configured; exit 0 passed, 1 failed, 2 error
python attest.py smoke --profile "Load test" --duration 30s --users 2 --junit smoke.xml   # a short check, e.g. in CI
```

**Smoke test after a redeployment.** Set `OB_SMOKE_PROFILE` on the container: once the app is up it runs a short test
of that profile (`OB_SMOKE_DURATION`, default 30s; `OB_SMOKE_USERS`, default 2) and keeps the result in Recent runs
and `/data/last-smoke.json`. `OB_MODE=smoke` runs only the smoke test and exits with its result (for pipelines).

**Agents.** One app can be the central place for setups and results, with agents running the tests elsewhere: on
another server, network or closer to the financial institution. On the **Agents** page, an admin adds an agent and
gets its token (shown once) and start command. The agent is the same image in agent mode:

```bash
docker run -d --restart unless-stopped -e OB_MODE=agent \
  -e OB_AGENT_SERVER=https://attestation.example.com -e OB_AGENT_TOKEN=oba_… -e OB_AGENT_NAME=bank-dmz-01 \
  -e OB_SMOKE_PROFILE="Load test" -v attestation-agent:/data <image>
# or: python attest.py agent --server https://attestation.example.com --token oba_… --name bank-dmz-01
```

The agent only connects out. It polls the central app, runs the test profiles sent to it (full run or smoke test)
in a throwaway folder, sends the results back, and deletes the folder, which held the profile's secrets. With
`OB_SMOKE_PROFILE` (or a start-up profile set on its card) it asks for a smoke test each time it starts. Consents the
run used up or tokens it renewed are merged back into the central app. Use the central app's HTTPS address: jobs
carry the tenant's certificates and secrets. Calls made by an agent's run are in its own request log, not the central one.

So there are two ways to install: **all-in-one** (the web app runs tests itself, the default) or **central + agents**
(the web app for setups and results, agents for the runs). Both can be combined.

## Deployment

### Local Docker

```bash
docker compose up -d --build          # start (data is kept in the ob-data volume)
docker compose logs -f ob-stress-test # follow the log
docker compose down                   # stop; data is kept
```

### Server: login and HTTPS

1. Put the server's TLS certificate and key in `tls/server.pem` and `tls/server.key`.
2. Create `.env` (see `.env.example`):
   ```
   OB_BIND=0.0.0.0
   OB_WEB_USER=admin
   OB_WEB_PASSWORD=<a strong password>
   ```
3. Start:
   ```bash
   docker compose -f docker-compose.yml -f docker-compose.server.yml up -d --build
   ```
4. Open `https://<server>:8089`. For automatic consent capture, set the tenant profile's redirect
   URL to `https://<server>:8089/ob-callback` and register it with the financial institution.

### From Docker Hub with GitHub Actions

`.github/workflows/docker-publish.yml` builds the image for x86 and ARM and pushes it to Docker Hub:

| Event | Image tags |
|---|---|
| Push to `main` | `:main` |
| Tag `v1.2.3` | `:1.2.3`, `:1.2`, `:latest`, then deploys to the server if switched on |

**Repository settings** (*Settings → Secrets and variables → Actions*):

| Name | Type | Value |
|---|---|---|
| `DOCKERHUB_REPO` | variable | e.g. `yourname/ob-stress-test` |
| `DOCKERHUB_USERNAME` | secret | Docker Hub user |
| `DOCKERHUB_TOKEN` | secret | Docker Hub access token (read & write) |
| `DEPLOY_ENABLED` | variable | `true` to deploy version tags |
| `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_SSH_KEY`, `DEPLOY_PATH` | secrets | Server address, SSH user and key, and the folder with `docker-compose.deploy.yml` |

**On the server**, a folder with `docker-compose.deploy.yml`, `.env` (`OB_IMAGE`, `OB_WEB_USER`,
`OB_WEB_PASSWORD`) and `tls/` is enough; no source code is needed.

**Release:** `git tag v1.0.0 && git push --tags`. Add required reviewers to the `production`
environment to approve each deployment.

### Moving an image without a registry

```bash
docker save ob-stress-test | gzip > ob-stress-test.tar.gz
docker load < ob-stress-test.tar.gz      # on the server
```

Apple Silicon builds ARM images; for an x86 server use
`docker buildx build --platform linux/amd64 -t ob-stress-test --load .`

### Moving existing data into Docker

```bash
docker compose cp ob_tenants.json ob-stress-test:/data/
docker compose cp ob_profiles.json ob-stress-test:/data/
docker compose cp ob_tokens.json ob-stress-test:/data/
docker compose cp certs ob-stress-test:/data/
docker compose restart
```

Certificate paths are resolved inside the data folder automatically.

---

## Configuration reference

### Environment variables

| Variable | Used by | Purpose |
|---|---|---|
| `OB_WEB_USER`, `OB_WEB_PASSWORD` | app | Single administrator credentials. The local loopback launch and local Compose default to `admin` / `oxygen`. Set both explicitly on a server. `/ob-health` stays open. |
| `OB_BIND` | compose | Address the port binds to: `127.0.0.1` (default, this machine only) or `0.0.0.0` |
| `OB_IMAGE` | `docker-compose.deploy.yml` | Image to run, e.g. `yourname/ob-stress-test:1.2.3` |
| `OB_HEALTH_SCHEME` | health check | `https` when Locust serves HTTPS (set by the server compose files) |
| `OB_PROFILE` | headless runs | Test profile to run, same as `--ob-profile` |
| `OB_USER_TPS` | headless runs | Requests per second per user, same as `--ob-user-tps` |

### Command-line options

| Option | |
|---|---|
| `--ob-profile NAME` | Test profile to run (name or id); default: the first ready profile |
| `--ob-user-tps N` | Requests per second per user; overrides the profile |
| `--tls-cert`, `--tls-key` | Serve the web UI over HTTPS (Locust options) |

### Data files

All in the working folder (`/data` in Docker), private and ignored by git:

| File / folder | Contents |
|---|---|
| `ob_tenants.json` | Tenant profiles |
| `ob_profiles.json` | Test profiles |
| `ob_tokens.json` | Tokens and pending consents, per test profile |
| `certs/<tenant>/` | Uploaded certificates and keys |
| `results/<date_time>/` | One folder per run: CSVs, `context.json`, `run.json`, reports |

---

## Project structure

| File | Purpose |
|---|---|
| `locustfile.py` | The load test: users, tasks, token renewal, run recording, report links |
| `ob_core.py` | Tenant profiles, test profiles, certificates, discovery, consent flow, token store, run history |
| `ob_web.py` | Web routes for the Tenant profiles, Test profiles and Run pages, consent callback and downloads |
| `ob_brand.py` | Branding, and the style layer over Locust's own page (/?locust=1) |
| `ob_tenants.html`, `ob_profiles.html`, `ob_run.html`, `ob_callback.html` | The pages (Run a test: start, live view, result) |
| `ob_ui.js`, `ob_ui.css` | Shared page pieces: app header, page header, menus, run history table |
| `report.py` | The Ozone Attestation report (HTML and Markdown): attestation summary, performance and schema conformance |
| `attest_functional.py` | Functional conformance: the Integration test-case catalogue and the runner |
| `attest_e2e.py` | Functional conformance: the E2E test-case catalogue (consents, permissions, lifecycle, payments) |
| `attest_schema.py` | Schema conformance: validates responses against the official specifications (Schemathesis) |
| `attest_integration.py` | Integration mode: Ozone Connect authentication, `o3-*` headers, the calls and the connection test |
| `specs/` | The official UK Open Banking OpenAPI specifications used for schema conformance ([details](specs/README.md)) |
| `brand/` | `brand.json` (name, colours, font) and the logos |
| `Dockerfile`, `docker-compose*.yml`, `healthcheck.py` | Docker image and deployment |
| `.github/workflows/docker-publish.yml` | Build, publish to Docker Hub and deploy |
| `exemption_report.py`, `exemption_config.yaml` | Optional PSD2 fallback exemption report (command line only) |
| `examples/`, `example-report.html` | Sample run data and a sample report |

### Branding

`brand/brand.json` sets the name, colours and font used on every page and in the reports.
`brand/logo.svg` is used on light backgrounds, `brand/logo_on_dark.svg` on the navy headers.

---

## Security

- **The web UI holds tokens and keys.** Keep it on `127.0.0.1` locally; on a server use the login
  (`OB_WEB_USER` / `OB_WEB_PASSWORD`) and HTTPS.
- **Data stays out of git and out of the image.** `.gitignore` and `.dockerignore` exclude tokens,
  profiles, certificates, keys and results.
- **Exports with secrets** (*Include tokens and certificate/key files*) are complete copies: treat
  them like passwords.
- **Accept self-signed certificates** only for environments you control.

---

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| *The server's certificate couldn't be verified* | Self-signed certificates: set *TLS certificate verification* to *Accept self-signed certificates*, or upload the CA file |
| `401: token expired or invalid` | Paste fresh tokens, or authorise a new consent; consent-flow tokens renew automatically while their refresh token is valid |
| `invalid_client` at the token endpoint | Wrong client ID, secret or authentication method (Tenant profile → URLs), or the transport certificate isn't the registered one |
| A consent stays *Waiting for approval* | The redirect URL isn't this app's `/ob-callback` or isn't registered: use *Didn't come back?* and paste the redirect URL or code |
| A test profile shows *Not ready to run* | Hover over it, or open *Review and save*: it lists exactly what is missing |
| Download PDF opens the print dialog | Playwright isn't installed: choose *Save as PDF*, or install Playwright (it's included in the Docker image) |
| Requests per second stay below users × rate | Responses are too slow for the per-user rate: add users, or the financial institution is slowing down under load |

---

## Third-party software

Load generation uses [Locust](https://locust.io), MIT licence, copyright (c) 2009–2026 Carl
Byström, Jonatan Heyman and Lars Holmberg. Its licence text ships with the installed package; keep
it with any copy of this tool you distribute.

Schema conformance uses [Schemathesis](https://schemathesis.readthedocs.io), MIT licence. The UK Open Banking
OpenAPI specifications in `specs/` are published by Open Banking Limited under its
[open licence](https://www.openbanking.org.uk/open-licence).
