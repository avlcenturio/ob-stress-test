/* An optional, browser-session guide over the existing Attestation forms. */
(() => {
  const {h} = UI;
  const key = "ozone-attestation-guide";
  let state = {};
  try { state = JSON.parse(sessionStorage.getItem(key) || "{}") || {}; } catch {}
  let scene, panel, highlighted, ring, tipIndex = 0, tick, reportShown = false;
  const save = changes => {
    state = {...state, ...changes};
    try { sessionStorage.setItem(key, JSON.stringify(state)); } catch {}
  };

  const DEMO_TENANT = "guide-demo-tenant", DEMO_PROFILE = "guide-demo-profile", DEMO_RUN = "guide-demo-run";
  const emptyTokens = {AIS: [], PIS: [], CoF: [], pending: []};
  const demo = () => state.mode === "tour";
  const tenantDefaults = {name: "Demo Bank", version: "4.0", setup_scope: "E2E", test_ais: "Yes", test_pis: "No", test_cof: "No",
    rs_host: "https://api.demo-bank.invalid", well_known: "https://auth.demo-bank.invalid/.well-known/openid-configuration",
    issuer: "https://auth.demo-bank.invalid", auth_endpoint: "https://auth.demo-bank.invalid/authorize",
    token_endpoint: "https://auth.demo-bank.invalid/token", client_id: "demo-attestation", client_secret: "demo-only",
    ais_endpoints: "accounts,balances"};
  const profileDefaults = {name: "Demo AIS performance test", tenant: DEMO_TENANT, test_scope: "E2E", run_ais: "Yes",
    ais_tests: "accounts,balances", suite_performance: "Yes", suite_schema: "Yes", suite_functional: "Yes",
    users: "4", spawn_rate: "2", user_tps: "2", load_warmup_s: "5", run_time: "1m", benchmark_avg_ms: "750",
    benchmark_5xx_pct: "0.5", ais_source: "Manual tokens",
    manual_tokens: {AIS: [{role: "load", access_token: "demo-token", consent_id: ""}]}};
  const response = (data, status = 200) => new Response(JSON.stringify(data), {status, headers: {"Content-Type": "application/json"}});
  const tenantValues = () => ({...tenantDefaults, ...state.tenantValues});
  const profileValues = () => ({...profileDefaults, ...state.profileValues});
  const tenantRow = () => ({id: DEMO_TENANT, name: tenantValues().name, version: "4.0", standard_label: "UK Open Banking - 4.0.1",
    scopes: ["E2E"], areas: ["AIS"], complete: true, issues: [], profiles: state.profile ? 1 : 0, rs_host: tenantValues().rs_host});
  const tenantPayload = () => ({ok: true, id: DEMO_TENANT, values: tenantValues(), scopes: ["E2E"],
    issues: [], files: {}, credentials: {}, tokens: emptyTokens});
  const profilePayload = () => ({ok: true, id: DEMO_PROFILE, values: profileValues(), issues: [], fixes: [], tokens: emptyTokens,
    manual_rows: {AIS: [], PIS: [], CoF: []}, token_requirements: [], functional_needs: [],
    tenant: {...tenantRow(), redirect_uri: tenantValues().redirect_uri, supported: {AIS: ["accounts", "balances"], PIS: [], CoF: []}}});
  const profileRow = () => ({...profileValues(), id: DEMO_PROFILE, name: profileValues().name, mode: "E2E",
    tenant_name: tenantValues().name, version: "4.0", rs_host: tenantValues().rs_host, areas: ["AIS"], ready: true,
    tests: {AIS: 2}, suites: ["Performance", "Schema conformance", "Functional conformance"], runs: [], issues: [], fixes: []});

  function demoDashboard() {
    const started = state.started || Math.floor(Date.now() / 1000) - 60;
    const names = ["GET /accounts", "GET /balances"], count = 480;
    const summary = {verdict: "Passed", verdict_text: "The simulated run met its performance, schema, and functional checks."};
    return {ok: true, state: "finished", run_id: DEMO_RUN, started, ended: started + 60, duration_s: 60, record: {summary},
      profile: {id: DEMO_PROFILE, name: profileValues().name, tenant: tenantValues().name, mode: "E2E", areas: ["AIS"], suites: ["performance", "schema", "functional"]},
      total: {rps: 8, peak_rps: 8.4}, users: 4, benchmark_rps: 8,
      benchmarks: {avg_ms: 750, error_pct: 0.5},
      endpoints: names.map((name, i) => ({name, method: "GET", requests: count / 2, avg_ms: 95 + i * 35, p95_ms: 160 + i * 25, http_4xx: 0, http_5xx: 0, rps: 4})),
      traffic: {requests: count, http_4xx: 0, http_5xx: 0,
        history: Array.from({length: 60}, (_, i) => [started + i, null, 110, 0, 0])},
      timing: {
        history: Array.from({length: 60}, (_, i) => [started + i, i % 5 === 0 ? 3 + Math.sin(i) : null, 85 + Math.sin(i) * 6]),
        split: Object.fromEntries(names.map((name, i) => [name,
          {setup: 2, network: 3, server: 82 + 35 * i, download: 8, total: 95 + 35 * i}])),
      },
      history: Array.from({length: 60}, (_, i) => [started + i, Math.min(4, 2 + i * 2), 8 + Math.sin(i) / 3, 0,
        95 + Math.sin(i) * 15, 155 + Math.sin(i) * 18, 190 + Math.sin(i) * 22]),
      schema: {standard: "UK Open Banking", validated: 60, failed: 0, endpoints: names.map(name =>
        ({method: "GET", path: name.slice(4), area: "AIS", validated: 30, passed: 30, failed: 0, statuses: {200: 30}, issues: []}))},
      functional: {scope: "E2E", total: 2, done: 2, counts: {passed: 2}, running: false, results: [
        {title: "Read accounts with authorised consent", kind: "positive", endpoint: "GET /accounts", status: "passed", expected: "HTTP 200", actual: "HTTP 200"},
        {title: "Reject access without consent", kind: "negative", endpoint: "GET /accounts", status: "passed", expected: "HTTP 403", actual: "HTTP 403"},
      ]},
      errors: [], notices: ["Simulated results. No requests were sent to a financial institution."]};
  }

  async function guideFetch(path, options = {}) {
    if (!demo()) {
      const result = await fetch(path, options);
      if (result.status === 401) {
        location.href = "/ob-login?next=" + encodeURIComponent(location.pathname + location.search + location.hash);
      }
      return result;
    }
    const method = options.method || "GET";
    if (method === "GET" && ["/ob-tenants/api/meta", "/ob-profiles/api/meta"].includes(path)) {
      const metadata = await (await fetch(path, options)).json();
      return response({...metadata, tenants: [tenantRow()]});
    }
    if (path === "/ob-tenants/api/discover" && method === "POST") {
      return response({ok: true, found: {issuer: tenantDefaults.issuer, authorization_endpoint: tenantDefaults.auth_endpoint,
        token_endpoint: tenantDefaults.token_endpoint, token_endpoint_auth_methods_supported: ["client_secret_basic"],
        fetched: new Date().toISOString()}, fill: {issuer: tenantDefaults.issuer, auth_endpoint: tenantDefaults.auth_endpoint,
        token_endpoint: tenantDefaults.token_endpoint, response_type: "code"}});
    }
    if (path.startsWith(`/ob-tenants/api/tenants/${DEMO_TENANT}/test?`) && method === "POST") {
      return response({ok: true, results: [{ok: true, message: "Simulated connection check passed. No network request was sent."}]});
    }
    if (path === "/ob-tenants/api/tenants" && method === "GET") return response({ok: true, tenants: state.tenant ? [tenantRow()] : []});
    if (path === "/ob-profiles/api/profiles" && method === "GET") return response({ok: true, profiles: state.profile ? [profileRow()] : []});
    if (["/ob-tenants/api/tenants", "/ob-tenants/api/tenants/" + DEMO_TENANT].includes(path)) {
      if (["POST", "PUT"].includes(method)) {
        const {values, discovery} = JSON.parse(options.body);
        save({tenantValues: {...values, discovery}});
      }
      if (["GET", "POST", "PUT"].includes(method)) return response(tenantPayload());
    }
    if (["/ob-profiles/api/profiles", "/ob-profiles/api/profiles/" + DEMO_PROFILE].includes(path)) {
      if (["POST", "PUT"].includes(method)) save({profileValues: JSON.parse(options.body).values});
      if (["GET", "POST", "PUT"].includes(method)) return response(profilePayload());
    }
    if (path === "/ob-run/api/runs") return response({ok: true, runs: []});
    if (path.startsWith("/ob-run/api/status")) {
      const now = Math.floor(Date.now() / 1000);
      const d = demoDashboard();
      return response(state.started ? {...d, now, state: "stopped"} : {ok: true, state: "ready", now, history: []});
    }
    if (path === "/swarm" && method === "POST") {
      save({started: Math.floor(Date.now() / 1000), completion: "run"});
      return response({success: true});
    }
    if (path === `/ob-runs/${DEMO_RUN}/dashboard`) return response(demoDashboard());
    if (path.endsWith("/tokens") && method === "GET") return response({ok: true, tokens: emptyTokens});
    return response({ok: false, error: "This action is unavailable in practice mode."}, 403);
  }

  const content = {
    tenants: {
      list: ["Tenant profiles", "A tenant profile describes the institution, its connection settings, and the APIs it supports. Test profiles reuse this setup."],
      basics: ["Tenant basics", "Name the tenant, select its OB standard, and enable E2E, Ozone Connect, or both. Enable every connection you want this tenant to support."],
      connections: ["Connections", "Enter the target URLs and credentials issued for this environment. For E2E, use discovery to fill published endpoints. For Ozone Connect, use the institution’s integration URLs and agreed authentication."],
      certificates: ["Certificates", "Set TLS verification independently for each connection. Upload the matching certificate and private key when client TLS is required. Use the tool’s credentials when the institution needs to trust this tool."],
      apis: ["Supported APIs", "Enable the API areas and tick the endpoints the institution supports. If both connections are enabled, review each tab. A test profile can select only from the endpoints you enable here."],
      review: ["Review the tenant", "Resolve the readiness issues before finishing. Use the connection checks after the URLs, credentials and certificates are in place."],
    },
    profiles: {
      list: ["Test profiles", "Create a test profile against your tenant. The test profile defines the connection, API coverage, suites, and data for a run."],
      profile: ["Test profile basics", "Name the profile, select its tenant, and choose E2E or Ozone Connect. Each test profile runs in one mode."],
      scope: ["API scope", "Select the API areas and endpoints to exercise. A weight controls how often an endpoint is called. Realistic uses the preset weights. Bland starts each adjustable endpoint at one."],
      tests: ["Test suites", "Tick a suite’s checkbox in its tab to enable it, and select the tab to see its settings. Your choices determine which test data and consents are required."],
      AIS: ["AIS tokens", "Paste access tokens you already have, or create consents and approve them by browser redirect or Ozone headless. Each consent has a purpose: “All: …” serves every test, “Functional: …” only the functional cases. Client-credentials tokens are obtained automatically."],
      PIS: ["PIS tokens", "Use a consent for the correct payment type and purpose. A payment submission uses its consent once; funds checks and functional cases have their own purposes. Client-credentials tokens are obtained automatically."],
      CoF: ["CoF tokens", "Paste the access token and consent ID of an authorised confirmation-of-funds consent, or create one and approve it. Make sure it covers the account being checked."],
      ocdata: ["Ozone Connect test data", "Supply test customer and account identifiers, caller details, and payment data where applicable. The runner sends these as Ozone Connect request headers and bodies."],
      review: ["Review the test profile", "Resolve any missing settings, test data, or approvals. Review the target and scope, then finish the profile when it is ready."],
    },
    run: {
      entry: ["Start with a tenant profile", "Open Tenant profiles from the navigation bar before setting up a test."],
      setup: ["Choose and run a test", "Select the ready test profile you just created. Review the target, scope, load settings and any payment submissions in the preview. Press Run when you intend to send requests."],
      dashboard: ["Read the results", "Follow progress here. Use the result tabs to review load benchmarks, schema evidence and functional cases. Open an endpoint for details, or generate the report after the run finishes."],
    },
  };
  const fieldHelp = {
    issuer: "The issuer identifies the authorisation server. Use the exact issuer from its discovery document.",
    auth_endpoint: "The browser opens this URL to ask the user to approve a consent. Use the authorisation endpoint from discovery.",
    token_endpoint: "The runner uses this URL to exchange an authorisation code and obtain tokens. Use the token endpoint from discovery.",
    client_id: "Use the client ID registered with the institution for this E2E environment.",
    client_secret: "Use the secret from the same client registration when the selected authentication method requires it.",
    mtls_key: "Upload the private key matching your E2E transport certificate.",
    signing_kid: "Use the key ID registered for your payment-signing certificate or public key.",
    oc_jwt_alg: "Choose the JWT signing algorithm agreed with the institution for this connection.",
    oc_jwt_iss: "Use the JWT issuer expected by the institution for this tool.",
    oc_jwt_sub: "Use the JWT subject registered for this connection.",
    oc_jwt_aud: "Use the audience the institution expects in JWTs sent to this target.",
    oc_jwt_validity: "Set the token lifetime in seconds according to the institution’s integration settings.",
    oc_jwt_kid: "Use the ID of the signing key the institution uses to verify this JWT.",
    oc_jwt_secret: "For HS256, use the shared signing secret agreed with the institution.",
    oc_token_url: "Use the token endpoint that issues the client-credentials access token for Ozone Connect.",
    oc_client_id: "Use the client ID registered for the Ozone Connect token endpoint.",
    oc_token_auth: "Select the client authentication method configured for this registration.",
    oc_client_secret: "Use the registered client secret for client_secret_basic.",
    oc_mtls_key: "Upload the private key matching the Ozone Connect client TLS certificate.",
    test_scope: "Choose the tenant connection this profile will exercise. Use a separate test profile to run against the other connection.",
    ais_source: "Choose Paste tokens to enter tokens you already have, Browser redirect to approve consents at the institution, or Ozone headless to approve them automatically.",
    pis_source: "Choose Paste tokens to enter existing tokens and consent IDs, Browser redirect to approve payment consents at the institution, or Ozone headless to approve them automatically.",
    cof_source: "Choose Paste tokens to enter a token and consent ID, or create a funds-confirmation consent and approve it by browser redirect or Ozone headless.",
    aisp_token: "Paste an access token issued for the selected account-access permissions.",
    consent_days: "Use a consent lifetime that covers the planned run.",
    amount: "Enter the amount for the test payment in the selected currency.",
    currency: "Use the ISO currency code supported for this test payment.",
    creditor_name: "Enter the name of the test payee.",
    creditor_id: "Use the test payee’s account identifier in the selected scheme.",
    creditor_scheme: "Choose the identifier scheme that matches the test payee account.",
    intl_currency: "Use the instructed currency for the international test payment.",
    intl_creditor_name: "Enter the name of the international test payee.",
    intl_creditor_id: "Use the international test payee’s identifier in the selected scheme.",
    intl_creditor_scheme: "Choose the scheme that matches the international test payee identifier.",
    file_transactions: "Set how many test payment instructions the file contains.",
    cof_consent_id: "Enter the ID of the approved confirmation-of-funds consent for the supplied token.",
    cof_amount: "Set the test amount the institution should check for available funds.",
    cof_currency: "Use the currency of the test funds request.",
    debtor_id: "Use the test payer account identifier in the selected scheme.",
    debtor_scheme: "Use the scheme that matches the test payer account identifier.",
    oc_amount: "Set the amount passed in the Ozone Connect test payment request.",
    oc_currency: "Use the currency passed in the test payment request.",
    oc_creditor_name: "Set the name of the test payee in the Ozone Connect payment request.",
    oc_creditor_id: "Use the test payee identifier in the selected scheme.",
    oc_creditor_scheme: "Use the scheme that matches the test payee identifier.",
  };
  const topics = {
    "run.entry": [
      ['header.top a[href="/ob-tenants"]', "Open Tenant profiles", "Choose Tenant profiles under Setup. This is where you set up the financial institution and the APIs it supports. Next tip can open it for you."],
    ],
    "tenants.list": [
      [".phead-actions .primary", "Click New tenant profile", "Start a tenant profile for the institution and environment you want to test. The practice form comes with fictional example values."],
    ],
    "tenants.basics": [
      ['.mode-options:has([name="auth-methods"])', "Choose how consents are authorised", "Paste tokens lets test profiles use tokens you already have. Browser redirect sends you to the institution to approve consents. Ozone headless approves them automatically. Test profiles can use any method you tick here."],
      [".mode-options", "Choose the testing modes", "E2E uses the institution’s published Open Banking APIs. Ozone Connect exercises the institution’s integration through the Ozone contract. Choose both if you need both kinds of test."],
      ["#fetchTenantDiscovery", "Fetch the discovery document", "Click Fetch discovery to populate published endpoints and authentication choices. The guide uses a simulated discovery response. You can also enter these settings manually under Connections."],
    ],
    "tenants.apis": [
      [".area-tabs", "Enable the supported API areas", "AIS is account information, PIS is payment initiation, and CoF is confirmation of funds. Tick the areas supported in this environment; open a tab to choose its endpoints."],
      [".mode-tabs", "Review the APIs for each connection", "When both modes are enabled, use the E2E and Ozone Connect tabs to configure support separately."],
      [".eplist", "Select the supported endpoints", "Tick the endpoints the institution offers. A test profile can choose from this list later."],
    ],
    "tenants.connections": [
      [".conn-tabs", "Review each connection", "Each enabled connection has its own tab: End-to-end, Ozone headless and Ozone Connect."],
      [".conn-panel", "Check the connection settings", "For End-to-end, compare the discovery values and target URLs with your client registration. For Ozone Connect, use the institution’s integration URL, API paths and agreed authentication."],
    ],
    "tenants.certificates": [
      [".conn-tabs", "Certificates per connection", "Each enabled connection has its own tab: End-to-end, Ozone headless and Ozone Connect."],
      [".conn-panel", "Check the certificates", "Upload the matching certificate and private key for mutual TLS when required and set server verification for the target environment. For Ozone Connect, register the tool’s client certificate or public signing key with the institution if required."],
    ],
    "tenants.review": [
      [".readiness", "Check tenant readiness", "Use the Fix links to open a missing setting. Review the enabled connections and API areas before finishing."],
      ['[id^="testConnection-"]', "Test the connection", "Run the connection check for each enabled mode. The practice check shows what a result looks like without contacting an institution."],
      [".wfoot .primary", "Finish tenant setup", "Save the tenant after checking its settings. In this tour, it stays in this browser session."],
    ],
    "tenants.openProfiles": [
      ['header.top a[href="/ob-profiles"]', "Open Test profiles", "Choose Test profiles under Setup to open the list. The next tip will show where to create a profile for the demo tenant."],
    ],
    "profiles.list": [
      [".phead-actions .primary", "Click New test profile", "Create a reusable configuration for one connection and test scope. The demo tenant is already available to select."],
    ],
    "profiles.scope": [
      [".area-tabs", "Choose the areas to test", "Tick an area’s checkbox to include it; select its tab to choose endpoints. The tenant determines which areas are available."],
      [".weight-presets .seg", "Choose a weight preset", "Realistic starts from the suggested endpoint weights. Bland sets adjustable endpoints to equal weights. You can change individual weights afterwards."],
      [".ep input[type=checkbox]", "Choose the endpoints to call", "Select the endpoints this profile will exercise. The other tenant-supported endpoints remain available to other profiles."],
      ['input[aria-label^="Weight of"]', "Adjust an endpoint weight", "A higher weight sends more of that endpoint’s requests relative to the others in its API area."],
    ],
    "profiles.tests": [
      ["#profile-suite_performance", "Enable the Performance suite", "Measure throughput, latency, and server error rate against the benchmarks set in this tab."],
      ["#profile-suite_schema", "Enable the Schema conformance suite", "Compare responses with the API specification. Use the sampling option below to choose how many responses to validate."],
      ["#profile-suite_functional", "Enable the Functional conformance suite", "Check behaviour and business rules. These cases run before the recorded load phase."],
      [".suite-load-settings", "Configure the load traffic", "Set concurrency, ramp-up, request rate, warm-up and duration. Performance and schema conformance use the same traffic, so these fields appear once."],
      [".subchecks", "Choose the additional functional cases", "Enable negative, business logic, or optional cases required for your assessment. Some cases need specific consents or test data."],
    ],
    "profiles.AIS": [
      [".token-source", "Choose how to supply AIS tokens", "Paste tokens you already have, use Browser redirect to approve consents at the institution, or Ozone headless to approve them automatically. The practice tour uses a fictional token."],
      ['.setup-block[data-setup$="-consent"]', "Review AIS consent setup", "Open the block to set permissions and expiry, or the optional consent request JSON. Its header summarises the current choices, so you can check them with the block closed."],
      ['.setup-block[data-setup$="-request"]', "Review AIS request setup", "Settings the load uses when it calls the APIs, such as the transactions date window."],
      [".consent-flow, .manual-token-list, #add-manual-token", "Review the account-access tokens", "Each row has a purpose: “All: Data access” serves every test; “Functional: …” rows serve only the functional cases. With Browser redirect or Ozone headless, create the consents in the table, one at a time or with Create all, and approve them."],
    ],
    "profiles.PIS": [
      [".token-source", "Choose how to supply PIS tokens", "Paste existing tokens and consent IDs, or create payment consents and approve them by browser redirect or Ozone headless."],
      ['.setup-block[data-setup$="-consent"]', "Review PIS consent setup", "The payment the consents are created for: amount, currency and payee. Open the block to change it; the header shows the current values."],
      ['.setup-block[data-setup$="-request"]', "Review PIS request setup", "Other payment data the load sends, such as references and international or file payment details."],
      [".consent-flow, .manual-token-list, #add-manual-token", "Choose payment consent purposes", "Required consents appear in the table first. A payment submission uses its consent once. For “All: Payment already made”, enter the payment ID: the tests only read that payment; for other purposes the field stays inactive."],
    ],
    "profiles.CoF": [
      [".token-source", "Choose how to supply CoF tokens", "Paste the token and consent ID of an authorised confirmation-of-funds consent, or create one and approve it."],
      ['.setup-block[data-setup$="-consent"]', "Review CoF consent setup", "The account the confirmation-of-funds consent covers. Open the block to change it."],
      ['.setup-block[data-setup$="-request"]', "Review CoF request setup", "The data the funds checks send, such as the amount and currency. Open the block to change it."],
    ],
    "profiles.review": [
      [".profile-readiness", "Check run readiness", "Use the Fix links to resolve blockers. Review which API areas, suites and test data this profile will use."],
      [".review", "Review the test scope and load settings", "Confirm the tenant, target connection, selected suites and timing before saving."],
      [".wfoot .primary", "Finish the test profile", "Save the test configuration and continue to Run a test."],
    ],
    "run.setup": [
      ['.pick input[name="profile"]', "Select the demo test profile", "Select the ready profile. Next tip can select it for you and open the preview."],
      ["#summary", "Review the run preview", "Confirm the destination, test suites and load settings. For a real test, review any payment submissions before proceeding."],
      [".run-settings", "Check the run settings", "Use Adjust to switch tests or API areas on or off and move the load sliders for this run only: the test profile stays as saved. Renew tokens lets you refresh consent tokens before starting."],
      ["#summary button.big", "Start the simulated test", "Click Run to open the simulated results. Next tip can start it for you."],
    ],
    "run.dashboard": [
      ["#lvFailureOverview", "Compare results against targets", "Compare the measured values and targets. A missed check shows which benchmark was exceeded."],
      ["#chRps", "Review throughput", "Compare requests per second with concurrent users. Hover to follow the same timestamp on the other time-series charts."],
      ["#chRt", "Compare average endpoint times", "Endpoints are ranked slowest first. Scroll to see more, or use the expand icon for a wider view."],
      ["#chPercentiles", "Review response time percentiles", "p50 is the median. p95 and p99 show how slow the longest responses were."],
      ["#chHttp", "Check HTTP error and failure rates", "5xx measures server errors. 4xx is shown separately. The 5xx benchmark applies to server errors."],
      ["#epSec", "Inspect the endpoint table", "Compare request counts, average response times and p95 for each endpoint."],
      ["#lvErrSec", "Inspect request errors and failures", "Here you can inspect groups of errors and failures. This demo has none."],
      ["#result-schema", "Inspect schema conformance", "Expand an endpoint to see its validation results and any recorded response evidence."],
      ["#result-functional", "Review the functional test cases", "Review test case outcomes. Use All to see the passing cases and open evidence where available."],
      ["#resultTabs", "Generate a demo report", "Generate the sample report here. On a real run, Results offers a PDF report and the run data as CSV files."],
    ],
  };

  function removeHighlight() {
    if (highlighted) highlighted.classList.remove("guide-highlight");
    highlighted = null;
    ring?.remove();
    ring = null;
  }

  // The part of the highlighted element that is actually visible: option groups and tab bars span the full width
  // while their options sit on the left, so the frame and the arrow use the union of the visible items.
  function visibleRect(node) {
    if (node.matches("h2, h3, h4")) {   // a heading: just its text
      const range = document.createRange();
      range.selectNodeContents(node);
      return range.getBoundingClientRect();
    }
    const items = node.matches(".scope, .area-tabs, .tabs, .subchecks") ? [...node.children]
      : node.matches("fieldset") ? [...node.children].flatMap(child => child.matches(".scope") ? [...child.children] : [child]) : null;
    const rects = (items || []).map(item => item.getBoundingClientRect()).filter(r => r.width && r.height);
    if (!rects.length) return node.getBoundingClientRect();
    const left = Math.min(...rects.map(r => r.left)), top = Math.min(...rects.map(r => r.top));
    const right = Math.max(...rects.map(r => r.right)), bottom = Math.max(...rects.map(r => r.bottom));
    return {left, top, right, bottom, width: right - left, height: bottom - top};
  }

  function placeRing(target) {
    if (!ring) return;
    const pad = highlighted.matches("input, select, textarea, button, a") ? 3 : 5;
    const headerBottom = highlighted.closest("header.top") ? 0 : document.querySelector("header.top")?.getBoundingClientRect().bottom || 0;
    ring.hidden = target.bottom < headerBottom || target.top > innerHeight;   // not over the sticky header
    Object.assign(ring.style, {left: target.left - pad + "px", top: target.top - pad + "px",
      width: target.width + pad * 2 + "px", height: target.height + pad * 2 + "px"});
  }

  let positionFrame;
  function positionGuide() {
    if (!panel || !highlighted?.isConnected) return;
    const target = visibleRect(highlighted);
    placeRing(target);
    const headerBottom = document.querySelector("header.top")?.getBoundingClientRect().bottom || 0;
    const minTop = Math.max(12, headerBottom + 12), margin = 12, gap = 16;
    const headerTarget = highlighted.closest("header.top");
    if (target.bottom <= (headerTarget ? 0 : minTop) || target.top >= innerHeight) {
      delete panel.dataset.point;
      panel.style.removeProperty("left");
      panel.style.removeProperty("top");
      panel.style.removeProperty("bottom");
      return;
    }

    const {width, height} = panel.getBoundingClientRect();
    const center = Math.max(margin, Math.min(target.left + target.width / 2, innerWidth - margin));
    const left = Math.max(margin, Math.min(center - width / 2, innerWidth - width - margin));
    const below = Math.max(minTop, target.bottom + gap), above = target.top - gap - height;
    const fitsBelow = below + height <= innerHeight - margin;
    const fitsAbove = above >= minTop;

    if (fitsBelow || fitsAbove) {
      panel.dataset.point = fitsBelow ? "up" : "down";
      panel.style.top = (fitsBelow ? below : above) + "px";
    } else {
      delete panel.dataset.point;
      panel.style.top = Math.max(minTop, innerHeight - height - margin) + "px";
    }
    panel.style.bottom = "auto";
    panel.style.left = left + "px";
    panel.style.setProperty("--guide-pointer-x", Math.max(19, Math.min(center - left, width - 19)) + "px");
  }

  function queuePosition() {
    cancelAnimationFrame(positionFrame);
    positionFrame = requestAnimationFrame(() => {
      positionGuide();
      positionTopicMenu();
    });
  }

  function close() {
    const wasDemo = demo();
    save({mode: "closed", tenant: null, profile: null, tenantValues: null, profileValues: null, started: null, completion: null, transition: null});
    if (wasDemo) {
      removeHighlight();
      panel?.remove();
      location.href = "/ob-run?guide=done";
      return;
    }
    render();
    document.querySelector(".guide-launch")?.focus();
  }

  function begin() {
    save({mode: "tour", tenant: null, profile: null, tenantValues: null, profileValues: null, started: null, completion: null, transition: null});
    location.href = "/ob-run?guide=start";
  }

  function open() {
    if (!demo()) save({mode: "offer"});
    if (!panel || !demo()) render();
    panel?.querySelector("h2")?.focus();
  }

  const stages = [
    ["tenants", "Tenant setup"],
    ["profiles", "Test profile setup"],
    ["setup", "Run a test"],
    ["dashboard", "Review results"],
  ];

  const openingTestProfiles = () => scene.page === "tenants" && scene.step === "list" && state.transition === "profiles";

  function currentStage() {
    if (openingTestProfiles()) return "profiles";
    return scene.step === "entry" ? "tenants" : scene.page === "run" ? scene.step : scene.page;
  }

  function jump(stage) {
    if (!demo()) return;
    save({completion: null, transition: null});
    if (stage === "tenants") {
      location.href = "/ob-tenants?guide=tenant";
    } else if (stage === "profiles") {
      save({tenant: DEMO_TENANT});
      location.href = "/ob-profiles?guide=profile";
    } else {
      save({tenant: DEMO_TENANT, profile: DEMO_PROFILE});
      location.href = stage === "setup" ? "/ob-run?guide=run#" + DEMO_PROFILE : "/ob-run/" + DEMO_RUN + "?guide=results";
    }
  }

  function positionTopicMenu() {
    const menu = panel?.querySelector(".guide-topic-menu:popover-open");
    if (!menu) return;
    const trigger = panel.querySelector(".guide-topic-trigger").getBoundingClientRect();
    const below = innerHeight - trigger.bottom - 12, above = trigger.top - 12;
    const useAbove = below < Math.min(220, menu.scrollHeight) && above > below;
    menu.style.maxHeight = Math.max(56, useAbove ? above : below) + "px";
    menu.style.left = Math.max(12, Math.min(trigger.left, innerWidth - menu.offsetWidth - 12)) + "px";
    menu.style.top = (useAbove ? trigger.top - menu.offsetHeight - 5 : trigger.bottom + 5) + "px";
  }

  function guideTopics(tips) {
    const current = currentStage(), index = stages.findIndex(([id]) => id === current);
    const title = `Topic: ${stages[index][1]} · ${index + 1} of ${stages.length}`;
    const trigger = h("button", {class: "guide-topic-trigger", type: "button", popovertarget: "guideTopicMenu",
      "aria-label": "Choose tour topic", title: "Choose tour topic"});
    const item = (label, action, active) => h("button", {type: "button", "aria-current": active ? "true" : null, onclick: action}, label);
    const menu = h("div", {class: "guide-topic-menu", id: "guideTopicMenu", popover: "auto", "aria-label": "Tour topics"},
      h("div", {class: "guide-topic-group"}, "Tour sections"),
      stages.map(([id, label]) => item(label, () => {
        if (current === id) menu.hidePopover();
        else jump(id);
      }, current === id)),
      tips.length > 1 ? [h("div", {class: "guide-topic-group"}, "Tips in this section"),
        tips.map(([, label], i) => item(label, () => { tipIndex = i; render(true); }, i === tipIndex))] : "");
    menu.addEventListener("toggle", positionTopicMenu);
    return h("div", {class: "guide-topics"}, h("span", {class: "guide-topic-title"}, title), trigger, menu);
  }

  function selectDemoProfile() {
    if (!demo()) return;
    const radio = document.querySelector(`input[name="profile"][value="${DEMO_PROFILE}"]`);
    if (radio && !radio.checked) radio.click();
  }

  function endOfTopic() {
    const {page, step} = scene;
    if (step === "entry") return () => document.querySelector('header.top a[href="/ob-tenants"]')?.click();
    if (openingTestProfiles()) return () => document.querySelector('header.top a[href="/ob-profiles"]')?.click();
    if (step === "list") return () => document.querySelector(".phead-actions .primary")?.click();
    if (page === "run") {
      if (step === "dashboard") return reportShown ? close : showDemoReport;
      return () => {
        selectDemoProfile();
        if (demo()) document.querySelector("#summary button.primary")?.click();
      };
    }
    if (step === "review" && scene.issues) return null;
    const next = document.querySelector(".wfoot .primary");
    return next ? () => next.click() : null;
  }

  function previousTopic() {
    const previous = document.querySelector(".wfoot button:not(.primary)");
    if (previous) return () => previous.click();
    const index = stages.findIndex(([id]) => id === currentStage());
    if (index > 0) return () => jump(stages[index - 1][0]);
    return null;
  }

  function fieldInstruction(field) {
    const {guideKey: key, guideLabel: label} = field.dataset;
    if (key === "name") return scene.page === "tenants" ? "Enter the tenant name" : "Enter the test profile name";
    if (key === "version") return "Select the OB standard";
    if (key === "tenant") return "Select a tenant";
    const control = field.querySelector("input,select,textarea");
    const verb = control?.type === "file" ? "Upload" : control?.matches("select, input[type=checkbox], input[type=radio]") ? "Select" : "Enter";
    return `${verb} ${label}`;
  }

  function showDemoReport() {
    const d = demoDashboard();
    const dialog = h("dialog", {class: "guide-report", "aria-labelledby": "guide-report-title"},
      h("h2", {id: "guide-report-title"}, "Demo attestation report"),
      h("p", {}, "Simulated results for Demo Bank. No requests were sent."),
      h("dl", {},
        h("dt", {}, "Performance"), h("dd", {}, `${d.total.rps} req/s · 0% 5xx · 0 slow endpoints`),
        h("dt", {}, "Schema conformance"), h("dd", {}, `${d.schema.validated} responses passed`),
        h("dt", {}, "Functional conformance"), h("dd", {}, `${d.functional.total} cases passed`)),
      h("button", {type: "button", onclick: () => dialog.close()}, "Close"));
    dialog.addEventListener("close", () => {
      dialog.remove();
      reportShown = true;
      render(true);
    }, {once: true});
    document.body.append(dialog);
    dialog.showModal();
  }

  function render(move = false) {
    if (!scene) return;
    const hadFocus = panel?.contains(document.activeElement);
    removeHighlight();
    panel?.remove();
    panel = null;
    if (state.mode === "closed") return;

    const offering = state.mode === "offer", intro = state.mode === "intro";
    const completion = demo() && (
      scene.page === "tenants" && scene.step === "list" && state.completion === "tenant"
        ? ["Demo tenant created", "Use the demo tenant to set up a test profile.", () => {
          save({completion: null, transition: "profiles"});
          tipIndex = 0;
          render(true);
        }]
        : scene.page === "profiles" && scene.step === "list" && state.completion === "profile"
          ? ["Demo test profile created", "Open Run a test to review and start the simulation.", () => jump("setup")]
          : scene.page === "run" && scene.step === "dashboard" && state.completion === "run"
            ? ["Demo test complete", "Review the charts, conformance results, and sample report.", () => {
              save({completion: null});
              render(true);
            }] : null);
    // "Open Run a test": point at the button instead of floating in the middle.
    const completionTarget = completion && scene.page === "profiles" ? document.querySelector("header.top .runbtn") : null;
    const title = offering ? "First time here?" : intro ? "What is Ozone Attestation?" :
      completion ? completion[0] : content[scene.page][scene.step][0];
    panel = h("aside", {class: "guide-panel", "aria-labelledby": "guide-title", "data-mode": state.mode,
      "data-centered": intro || completion && !completionTarget ? "" : null});
    const header = h("div", {class: "guide-top"},
      h("button", {class: "guide-close", type: "button", "aria-label": demo() ? "End tour" : "Close guide", onclick: close}, "×"));
    panel.append(header, h("h2", {id: "guide-title", tabindex: "-1"}, title));

    if (offering) {
      header.prepend(h("span", {}, "Quick tour"));
      panel.append(h("p", {}, "Learn how to set up a tenant, run a test, and read the results."),
        h("div", {class: "guide-actions"}, h("button", {type: "button", class: "primary", onclick: () => {
          save({mode: "intro"});
          render(true);
        }}, "Start tour")));
    } else if (intro) {
      header.prepend(h("span", {}, "Tour introduction"));
      panel.append(h("p", {}, "Ozone Attestation tests Open Banking APIs for performance, schema conformance, and functional behaviour. Set up a tenant and a test profile, then review the results and export evidence."),
        h("p", {class: "guide-notice"}, "Practice mode · no profiles, consents, or test runs are created."),
        h("div", {class: "guide-actions"}, h("button", {type: "button", class: "primary", onclick: begin}, "Begin tour")));
    } else if (completion) {
      header.prepend(h("span", {}, "Topic complete"));
      panel.append(h("p", {}, completion[1]),
        h("div", {class: "guide-actions"},
          h("button", {type: "button", class: "primary", onclick: completion[2]}, "Go to next topic")));
      if (completionTarget) {
        highlighted = completionTarget;
        highlighted.classList.add("guide-highlight");
        ring = h("div", {class: "guide-ring", "aria-hidden": "true"});
        document.body.append(ring);
      }
    } else {
      const main = document.querySelector("#main");
      const dashboard = scene.page === "run" && scene.step === "dashboard";
      const testTabs = scene.page === "profiles" && scene.step === "tests";
      const available = node => node.getClientRects().length || (testTabs && node.closest(".suite-config"));
      const overview = [null, "", content[scene.page][scene.step][1]];
      const topic = openingTestProfiles() ? "tenants.openProfiles" : scene.page + "." + scene.step;
      const extras = (topics[topic] || []).map(([selector, label, text]) =>
        [[...document.querySelectorAll(selector)].find(node => dashboard || available(node)), label, text]).filter(([target]) => target);
      const fields = [...main.querySelectorAll("[data-guide-key]")].filter(available).map(field =>
        [field, fieldInstruction(field), field.dataset.guideHint || fieldHelp[field.dataset.guideKey]])
        .filter(([, , text]) => text);
      const forward = main.querySelector(".wfoot .primary");
      if (forward && !extras.some(([element]) => element === forward)) {
        const nextSection = forward.textContent.replace(/\s*→$/, "");
        extras.push([forward, "Continue to " + nextSection,
          "Review this page’s settings, then click the highlighted button or choose Next tip."]);
      }
      const focusTopics = [...fields, ...extras];
      if (!dashboard) focusTopics.sort(([a], [b]) =>
        a === b ? 0 : a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
      const all = focusTopics.length ? focusTopics : [overview];
      tipIndex = Math.min(tipIndex, all.length - 1);
      let [anchor, label, text] = all[tipIndex];
      if (testTabs && anchor) {
        const tab = anchor.dataset.guideSuiteTab || anchor.closest(".suite-config")?.getAttribute("aria-labelledby");
        if (tab) document.getElementById(tab)?.click();
      }
      if (dashboard && anchor) {
        const section = anchor.closest('[role="tabpanel"]');
        if (section?.hidden) document.getElementById(section.getAttribute("aria-labelledby"))?.click();
        if (anchor.matches("details")) anchor.open = true;
        if (anchor.id === "result-functional") anchor.querySelector(".fgroup button:nth-child(2)")?.click();
        if (anchor.id === "result-schema") {
          const endpoint = anchor.querySelector(".schema-endpoint");
          if (endpoint) endpoint.open = true;
        }
      }
      if (anchor?.closest(".workspace-nav")) {
        const nav = anchor.closest(".workspace-nav");
        const menu = [...nav.querySelectorAll(".header-menu")].find(item =>
          item.offsetWidth && item.querySelector('a[href="' + anchor.getAttribute("href") + '"]'));
        if (menu) {
          menu.open = true;
          anchor = menu.querySelector('a[href="' + anchor.getAttribute("href") + '"]');
        }
      }
      highlighted = anchor?.matches("[data-guide-key]") ? anchor.querySelector("input,select,textarea") || anchor : anchor;
      if (highlighted?.matches("input[type=checkbox], input[type=radio]")) {
        const group = anchor.matches("[data-guide-key]") && anchor.querySelectorAll("input[type=radio]").length > 1
          ? highlighted.closest(".scope, [role=radiogroup]") : null;
        highlighted = group || highlighted.closest(".area-tab, label") || highlighted;
      }
      if (dashboard && anchor) {
        highlighted = anchor.matches("details") ? anchor.querySelector("summary") :
          anchor.querySelector(".schema-endpoint>summary, .result-counts, h2") || anchor;
      }
      if (highlighted) {
        highlighted.classList.add("guide-highlight");
        ring = h("div", {class: "guide-ring", "aria-hidden": "true"});
        document.body.append(ring);
      }
      header.prepend(guideTopics(all));
      if (label) panel.querySelector("h2").replaceChildren(h("span", {class: "guide-to-do"}, "To do: "), label);
      panel.append(h("p", {}, text));
      if (scene.issues && scene.step === "review") {
        panel.append(h("p", {class: "guide-notice"}, `Resolve ${scene.issues} setup issue${scene.issues === 1 ? "" : "s"} before continuing.`));
      }
      const last = tipIndex === all.length - 1;
      const next = last ? endOfTopic() : () => {
        if (scene.page === "run" && scene.step === "setup") selectDemoProfile();
        tipIndex++;
        render(true);
      };
      const previous = tipIndex > 0 ? () => { tipIndex--; render(true); } : previousTopic();
      if (last && dashboard && next) panel.append(h("p", {class: "guide-notice"},
        reportShown ? "Select Next tip to finish the tour." : "Select Next tip to generate the demo report."));
      if (last && scene.page === "run" && scene.step === "setup") {
        panel.append(h("p", {class: "guide-notice"}, "Select Next tip to start the simulated test."));
      }
      panel.append(h("div", {class: "guide-actions"},
        h("button", {type: "button", disabled: !previous, onclick: () => previous?.()}, "Previous tip"),
        h("button", {type: "button", class: "primary", disabled: !next, onclick: () => next?.()}, "Next tip")));
    }

    panel.addEventListener("keydown", event => {
      if (event.key === "Escape" && !panel.querySelector(".guide-topic-menu:popover-open")) { event.stopPropagation(); close(); }
    });
    const interior = h("div", {class: "guide-panel-body"}, [...panel.childNodes]);
    panel.append(interior);
    document.body.append(panel);
    if (move || hadFocus || completion) panel.querySelector("h2").focus({preventScroll: true});
    if (highlighted && !highlighted.closest("header.top") && (move || !hadFocus)) {
      const rect = highlighted.getBoundingClientRect();
      const headerBottom = document.querySelector("header.top")?.getBoundingClientRect().bottom || 0;
      if (rect.top < headerBottom + 18 || rect.top > innerHeight * 0.7) {
        highlighted.scrollIntoView({block: "center",
          behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth"});
      }
    }
    positionGuide();
  }

  function show(page, step, issues = 0) {
    if (demo() && page === "profiles" && state.transition === "profiles") save({transition: null});
    if (demo() && page === "run" && step === "setup" && !state.tenant && !state.profile) step = "entry";
    if (scene?.page !== page || scene?.step !== step) {
      tipIndex = 0;
      reportShown = false;
    }
    if (scene?.page === page && scene.step === step && scene.issues === issues &&
        (state.mode === "closed" || panel?.isConnected) && (!highlighted || highlighted.isConnected)) return;
    scene = {page, step, issues};
    if (!state.mode) save({mode: "offer"});
    cancelAnimationFrame(tick);
    tick = requestAnimationFrame(() => render());
  }

  addEventListener("resize", queuePosition);
  document.addEventListener("scroll", queuePosition, {capture: true, passive: true});
  window.OBGuide = {show, open, fetch: guideFetch, get demo() { return demo(); },
    demoDefaults(kind) { return demo() ? (kind === "tenant" ? tenantDefaults : profileDefaults) : {}; }, get tenant() { return state.mode === "tour" ? state.tenant : null; },
    completed(kind, id) { if (demo()) save({[kind]: id, completion: kind}); }};
})();
