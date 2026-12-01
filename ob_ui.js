/* Shared pieces for the Ozone Attestation pages: app header, page header, row menus, run history table, dates. */
(function () {
  const h = (tag, attrs = {}, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === "class") n.className = v; else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else if (v !== false && v != null) n.setAttribute(k, v === true ? "" : v);
    }
    kids.flat(Infinity).forEach(k => n.append(k instanceof Node ? k : document.createTextNode(k ?? "")));
    return n;
  };
  const NAV = [["run", "/ob-run", "Run a test"], ["profiles", "/ob-profiles", "Test profiles"], ["tenants", "/ob-tenants", "Tenant profiles"]];

  /* App header: brand + the same three destinations on every page, the active one marked. */
  function header(active) {
    const box = document.querySelector("header.top");
    const brand = h("a", {class: "brand", href: "/ob-run", "aria-label": "Ozone Attestation: Run a test"},
      h("img", {class: "ozone-logo ozone-logo-light", src: "/ob-brand/design/logo-horizontal-full-colour.svg", alt: ""}),
      h("img", {class: "ozone-logo ozone-logo-inverse", src: "/ob-brand/design/logo-horizontal-white.svg", alt: ""}),
      h("span", {class: "name"}, "Attestation"));
    const link = (key, href, label) => h("a", {href, class: active === key ? "on" : "", "aria-current": active === key ? "page" : null}, label);
    const dropdown = (label, keys, ...items) => h("details", {class: "header-menu"},
      h("summary", {class: keys.includes(active) ? "on" : ""}, label), h("div", {class: "header-pop"}, items));
    const setup = [["tenants", "/ob-tenants", "Tenant profiles"], ["profiles", "/ob-profiles", "Test profiles"], ["agents", "/ob-agents", "Agents"]];
    const results = [["history", "/ob-run?view=history#runHistory", "Recent runs"], ["compare", "/ob-compare", "Compare runs"], ["logs", "/ob-logs", "Logs"]];
    const groups = [["Setup", setup], ["Results", results]];
    const cfg = h("nav", {class: "workspace-nav", "aria-label": "Main navigation"},
      groups.map(([title, items]) => dropdown(title, items.map(item => item[0]), ...items.map(item => link(...item)))));
    const mobile = dropdown("Menu", [], ...groups.flatMap(([title, items]) =>
      [h("strong", {class: "nav-group-title"}, title), ...items.map(item => link(...item))]));
    mobile.classList.add("mobile-menu");
    cfg.append(mobile);
    const run = link("run", "/ob-run", "Run a test");
    run.classList.add("runbtn");
    const guide = h("button", {class: "guide-launch", type: "button", onclick: () => {
      account.open = false;
      window.OBGuide.open();
    }}, window.OBGuide.demo ? "Guide · Practice" : "Guide");
    const signOut = h("form", {class: "sign-out", method: "post", action: "/ob-logout", onsubmit: () => {
      try { sessionStorage.removeItem("ozone-attestation-guide"); } catch {}
    }}, h("button", {type: "submit"}, "Sign out"));
    const initials = h("span", {class: "account-avatar", "aria-hidden": "true"}, "U");
    const accountName = h("span", {class: "account-name"}, "Account");
    const accountItems = h("div", {class: "header-pop account-pop"}, accountName,
      h("div", {class: "appearance-row"}, "Appearance", h("button", {class: "theme-switch", type: "button", "data-theme-switch": true})), guide, signOut);
    const account = h("details", {class: "header-menu account-menu"},
      h("summary", {"aria-label": "Account menu"}, initials), accountItems);
    box.replaceChildren(h("div", {class: "bar"}, h("div", {class: "header-start"}, brand), cfg, run, account));
    box.addEventListener("toggle", event => {
      if (event.target.open) box.querySelectorAll("details.header-menu[open]").forEach(menu => { if (menu !== event.target) menu.open = false; });
    }, true);
    document.addEventListener("click", event => {
      if (box.contains(event.target) || event.target.closest?.(".guide-panel")) return;   // the guide may open a menu to point into it
      box.querySelectorAll("details.header-menu[open]").forEach(menu => { menu.open = false; });
    });
    box.addEventListener("keydown", event => { if (event.key === "Escape") { const menu = event.target.closest("details.header-menu"); if (menu) { menu.open = false; menu.querySelector("summary").focus(); } } });
    window.OzoneTheme?.sync();
    // Who is signed in; admins also get the Users page.
    fetch("/ob-api/me", {headers: {Accept: "application/json"}}).then(r => r.ok ? r.json() : null).then(j => {
      const u = j?.user;
      if (!u) return;
      window.OB_ME = u;
      const name = u.name || u.email || "Account";
      accountName.textContent = u.email || name;
      initials.textContent = name.includes("@") ? name.slice(0, 2).toUpperCase() : name.trim().split(/\s+/).slice(0, 2).map(part => part[0]).join("").toUpperCase();
      account.querySelector("summary").setAttribute("aria-label", "Account menu for " + name);
      if (u.role === "admin") accountItems.insertBefore(link("users", "/ob-users", "Manage users"), accountItems.children[1]);
    }).catch(() => {});
    const credit = document.querySelector("footer.credit");
    if (credit) credit.replaceChildren(
      "Load generation by ", h("a", {href: "https://locust.io", target: "_blank", rel: "noopener"}, "Locust"),
      " (MIT licence) · Functional conformance by Ozone Attestation · Schema validation by ",
      h("a", {href: "https://schemathesis.readthedocs.io", target: "_blank", rel: "noopener"}, "Schemathesis"),
      " (MIT licence) · FAPI security checks follow the OpenID Foundation’s ",
      h("a", {href: "https://openid.net/specs/openid-financial-api-part-2-1_0.html", target: "_blank", rel: "noopener"}, "FAPI 1.0 Advanced"),
      " specification (not an OpenID certification)");
  }

  /* Page header: optional back link, title, optional subtitle, actions on the right. */
  function pageHead({back, title, sub, actions = [], extra}) {
    return h("div", {class: "phead"},
      h("div", {class: "phead-main"},
        back ? (back.href ? h("a", {class: "back", href: back.href}, "‹ " + back.label)
          : h("button", {class: "back", type: "button", onclick: back.onclick}, "‹ " + back.label)) : "",
        h("h1", {}, title), sub ? h("p", {class: "lede"}, sub) : "", extra || ""),
      actions.length ? h("div", {class: "phead-actions"}, actions) : "");
  }

  /* Row menu ("•••" or a labelled button) built on <details>; one open at a time, Escape and outside click close it. */
  function menu(items, {label = "•••", name = "More actions", cls = ""} = {}) {
    const d = h("details", {class: "menu " + cls});
    const s = h("summary", {class: "btn" + (label === "•••" ? " dots" : ""), "aria-label": name, title: name, "aria-haspopup": "menu"}, label);
    const list = h("div", {class: "pop", role: "menu"}, items.filter(Boolean).map(it => it.href
      ? h("a", {role: "menuitem", href: it.href, target: it.target || null, rel: it.target ? "noopener" : null,
               class: it.danger ? "danger" : "", onclick: () => d.removeAttribute("open")}, it.label)
      : h("button", {role: "menuitem", type: "button", class: it.danger ? "danger" : "",
                     onclick: e => { d.removeAttribute("open"); it.onclick(e); }}, it.label)));
    d.append(s, list);
    d.addEventListener("toggle", () => {
      if (!d.open) return;
      document.querySelectorAll("details.menu[open]").forEach(o => o !== d && o.removeAttribute("open"));
      if (d.classList.contains("floating-menu")) positionMenu(d);
    });
    return d;
  }
  function positionMenu(menu) {
    const anchor = menu.querySelector("summary").getBoundingClientRect();
    const pop = menu.querySelector(".pop");
    const height = pop.offsetHeight;
    const below = window.innerHeight - anchor.bottom;
    const top = height + 4 > below && anchor.top > below ? anchor.top - height - 4 : anchor.bottom + 4;
    pop.style.top = Math.max(8, Math.min(top, window.innerHeight - height - 8)) + "px";
    pop.style.left = Math.max(8, Math.min(anchor.right - pop.offsetWidth, window.innerWidth - pop.offsetWidth - 8)) + "px";
  }
  const repositionMenus = () => document.querySelectorAll(".floating-menu[open]").forEach(positionMenu);
  document.addEventListener("scroll", repositionMenus, true);
  window.addEventListener("resize", repositionMenus);
  document.addEventListener("click", e => document.querySelectorAll("details.menu[open], details.date-range[open]")
    .forEach(d => { if (!d.contains(e.target)) d.removeAttribute("open"); }));
  document.addEventListener("keydown", e => { if (e.key === "Escape") document.querySelectorAll("details.menu[open]").forEach(d => { d.removeAttribute("open"); d.querySelector("summary").focus(); }); });

  /* One date format everywhere: 22 Nov, 20:18 (year added when it isn't this year). */
  function when(ts) {
    if (!ts) return "–";
    const d = new Date(ts * 1000), opts = {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false};
    if (d.getFullYear() !== new Date().getFullYear()) opts.year = "numeric";
    return d.toLocaleString("en-GB", opts);
  }
  const dur = s => { if (s == null) return "–"; s = Math.max(0, Math.round(s)); return s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.round(s % 3600 / 60)} min` : s >= 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${s} s`; };
  const num = n => n == null ? "–" : Number(n).toLocaleString("en-GB");
  const verdict = s => s && s.verdict
    ? h("span", {class: "vd " + (s.verdict === "Passed" ? "ok" : "bad"), title: s.verdict_text || ""}, s.verdict)
    : h("span", {class: "vd"}, "No verdict");
  function tenantSummary(tenant) {
    const connections = [["Integration", "OC"], ["E2E", "E2E"]]
      .filter(([scope]) => tenant.scopes.includes(scope)).map(([, label]) => label);
    return [tenant.standard_label || "No OB standard", tenant.areas.join(" + ") || "No API areas",
      connections.length ? `Connections ${connections.join(" + ")}` : "No connections"].join(" · ");
  }

  function runStartDate(run) {
    const started = run.summary?.started;
    const date = new Date(started * 1000);
    if (!started || Number.isNaN(date.getTime())) return (run.id || "").slice(0, 10);
    return [date.getFullYear(), date.getMonth() + 1, date.getDate()]
      .map(part => String(part).padStart(2, "0")).join("-");
  }

  function filterField(label, control, accessibleName = label) {
    control.classList.add("filter-control");
    control.setAttribute("aria-label", accessibleName);
    return h("div", {class: "compact-filter"}, h("label", {for: control.id}, label),
      control.tagName === "SELECT" ? h("div", {class: "filter-select"}, control) : control);
  }

  function runFilters(runs, onChange) {
    const statusOf = run => run.summary?.verdict || "No verdict";
    const statuses = [...new Set(["Passed", "Failed", "No verdict", ...runs.map(statusOf)])];
    const from = h("input", {id: "runFilterFrom", type: "date", oninput: update});
    const to = h("input", {id: "runFilterTo", type: "date", oninput: update});
    const status = h("select", {id: "runFilterStatus", onchange: update}, h("option", {value: ""}, "All"),
      statuses.map(label => h("option", {value: label}, label)));
    const error = h("p", {class: "history-filter-error", role: "status", hidden: true},
      "Start date must be on or before end date.");
    const rangeLabel = h("span", {}, "Any date");
    const trigger = h("summary", {class: "date-range-trigger"}, h("span", {}, "Dates"), rangeLabel);
    const localISO = date => [date.getFullYear(), date.getMonth() + 1, date.getDate()]
      .map(part => String(part).padStart(2, "0")).join("-");
    const prettyDate = date => new Date(date + "T00:00:00").toLocaleDateString("en-GB",
      {day: "numeric", month: "short", year: "numeric"});
    const choose = days => {
      const now = new Date(), start = new Date(now);
      if (days) start.setDate(now.getDate() - days + 1);
      from.value = days ? localISO(start) : "";
      to.value = days ? localISO(now) : "";
      update();
      range.open = false;
      trigger.focus();
    };
    const range = h("details", {class: "date-range"}, trigger,
      h("div", {class: "date-range-picker"},
        h("div", {class: "date-range-presets"}, [[1,"Today"],[7,"Last 7 days"],[30,"Last 30 days"],[0,"Any date"]]
          .map(([days, label]) => h("button", {type: "button", onclick: () => choose(days)}, label))),
        h("div", {class: "date-range-inputs"}, filterField("From", from, "Start date from"), filterField("To", to, "Start date to")),
        error, h("button", {type: "button", onclick: () => { range.open = false; trigger.focus(); }}, "Done")));
    range.addEventListener("keydown", event => {
      if (event.key === "Escape" && range.open) { range.open = false; trigger.focus(); }
    });
    function update() {
      const first = from.value, last = to.value, verdict = status.value;
      rangeLabel.textContent = first && last ? (first === last ? prettyDate(first) : prettyDate(first) + " – " + prettyDate(last))
        : first ? "From " + prettyDate(first) : last ? "To " + prettyDate(last) : "Any date";
      const invalid = Boolean(first && last && first > last);
      error.hidden = !invalid;
      onChange(run => {
        if (invalid || (verdict && statusOf(run) !== verdict)) return false;
        if (!first && !last) return true;
        const day = runStartDate(run);
        return Boolean(day && (!first || day >= first) && (!last || day <= last));
      });
    }
    return h("div", {class: "history-filters"},
      range, filterField("Status", status, "Run status"));
  }

  function runExports(id) {
    const path = "/ob-runs/" + encodeURIComponent(id);
    return [{label: "Report", href: path + "/report", target: "_blank"}, {label: "Data (CSV)", href: path + "/csv"},
      {label: "Request log", href: "/ob-logs?tab=requests&run_id=" + encodeURIComponent(id)}];
  }

  /* Run history: the same columns on Run a test and on a profile's Runs page. */
  function runTable(runs, {withProfile = false, onDelete = null} = {}) {
    const head = ["Started", withProfile ? "Test profile" : null, "Verdict", "Duration", "RPS", "5xx rate", "Slow", "Conformance results", ""]
      .filter(x => x !== null);
    const descriptions = {RPS: "Requests per second. Uses steady-state throughput when a target is configured.",
      "5xx rate": "Share of API requests that returned an HTTP 5xx response.",
      Slow: "Endpoints whose average response time exceeded the benchmark."};
    const table = h("table", {class: "runs"}, h("thead", {}, h("tr", {},
      head.map(t => h("th", {scope: "col", title: descriptions[t] ?? null}, t)))));
    const body = h("tbody");
    runs.forEach(r => {
      const s = r.summary || {}, k = r.kpis || {};
      const results = [["schema", "Schema", "responses"], ["functional", "Functional", "cases"], ["fapi", "FAPI", "checks"]].flatMap(([key, label, unit]) => {
        const result = k.conformance?.[key];
        if (!result) return [];
        return [h("div", {class: "run-suite-result", title: `${num(result.passed)} of ${num(result.total)} ${unit} passed, ${num(result.failed)} failed`},
          h("span", {}, label),
          h("span", {class: result.failed > 0 ? "badtxt" : ""}, result.total > 0 ? `${num(result.passed)}/${num(result.total)} passed` : "No results"))];
      });
      const name = r.profile_name || r.profile_id || "";
      body.append(h("tr", {},
        h("td", {}, when(s.started), r.started_by && !["web", "headless"].includes(r.started_by)
          ? h("div", {class: "sub", style: "color:var(--muted);font-size:12px"}, r.started_by) : ""),
        withProfile ? h("td", {class: "pcol"}, h("div", {class: "pn"}, name), h("div", {class: "sub"}, r.tenant_name || "")) : null,
        h("td", {}, verdict(s)),
        h("td", {class: "n"}, dur(r.elapsed_s ?? s.duration_s)),
        h("td", {class: "n" + (k.rps_below_target ? " badtxt" : "")}, num(k.rps)),
        h("td", {class: "n" + (k.error_rate_above_target ? " badtxt" : "")},
          k.error_rate == null ? "–" : num(Number(k.error_rate.toFixed(2))) + "%"),
        h("td", {class: "n" + (k.slow_endpoints > 0 ? " badtxt" : "")}, num(k.slow_endpoints)),
        h("td", {}, results.length ? results : "–"),
        h("td", {class: "acts"}, h("div", {class: "actsin"}, h("a", {class: "link", href: `/ob-run/${r.id}`,
            "aria-label": `Open the dashboard of the run on ${when(s.started)}`}, "Dashboard"),
          menu([...runExports(r.id),
                onDelete ? {label: "Delete run", danger: true, onclick: () => onDelete(r)} : null],
               {name: `More actions for the run on ${when(s.started)}`, cls: "floating-menu"})))));
    });
    table.append(body);
    return h("div", {class: "scroll"}, table);
  }

  function toast(text, bad = false) {
    const message = h("div", {class: "msg" + (bad ? " bad" : ""), role: bad ? "alert" : "status"},
      h("span", {class: "msg-text"}, text),
      h("button", {type: "button", class: "msg-close", "aria-label": "Dismiss notification", title: "Dismiss", onclick: () => message.remove()}, "×"));
    document.querySelector("#toast").append(message);
    setTimeout(() => message.remove(), bad ? 9000 : 4500);
  }

  let fieldIndex = 0;
  function field(label, control, hint) {
    control.id ||= "ui-field-" + ++fieldIndex;
    if (hint) {
      const describedBy = control.getAttribute("aria-describedby");
      control.setAttribute("aria-describedby", [describedBy, control.id + "-hint"].filter(Boolean).join(" "));
    }
    return h("div", {class: "ui-field"},
      h("div", {class: "field-heading"}, h("label", {for: control.id}, label),
        hint ? fieldInfo(control.id, label, hint) : ""), control);
  }

  function fieldInfo(id, label, hint) {
    const tip = h("span", {class: "hint", id: id + "-hint", role: "tooltip"}, hint);
    const close = () => button.setAttribute("aria-expanded", "false");
    const position = () => {
      const anchor = button.getBoundingClientRect(), width = tip.offsetWidth, height = tip.offsetHeight;
      if (!height) return;
      tip.style.left = Math.max(12, Math.min(anchor.left, innerWidth - width - 12)) + "px";
      tip.style.top = (anchor.bottom + height + 12 < innerHeight ? anchor.bottom : Math.max(8, anchor.top - height)) + "px";
    };
    const wrap = h("span", {class: "field-info", onmouseenter: position,
      onmouseleave: () => wrap.removeAttribute("data-dismissed")});
    const button = h("button", {type: "button", "aria-label": "About " + label, "aria-describedby": tip.id, "aria-expanded": "false",
      onclick: () => {
        const opening = button.getAttribute("aria-expanded") !== "true";
        wrap.toggleAttribute("data-dismissed", !opening);
        button.setAttribute("aria-expanded", String(opening));
        position();
      },
      onfocus: position,
      onblur: () => { close(); wrap.removeAttribute("data-dismissed"); },
      onkeydown: event => {
        if (event.key === "Escape" && tip.offsetHeight) {
          event.preventDefault();
          event.stopPropagation();
          close();
          wrap.setAttribute("data-dismissed", "");
        }
      }}, "i");
    wrap.append(button, tip);
    return wrap;
  }

  /* overrides: one-off changes for this run only (see ob_core.run_overrides); the saved profile stays as it is. */
  async function startProfile(profileId, overrides) {
    const status = await window.OBGuide.fetch("/ob-run/api/status");
    if (!status.ok) throw new Error("Could not check the runner status.");
    const {now} = await status.json();
    if (!Number.isFinite(now)) throw new Error("The runner status was incomplete.");
    const response = await window.OBGuide.fetch("/swarm", {method: "POST",
      body: new URLSearchParams({ob_profile: profileId, ob_start: "1",
        ...(overrides && Object.keys(overrides).length ? {ob_overrides: JSON.stringify(overrides)} : {})})});
    const result = await response.json().catch(() => ({}));
    if (!response.ok || !result.success) throw new Error(result.message || "The runner could not start the test.");
    return now;
  }
  /* Small line of values; the last point is marked. */
  function sparkline(values, {width = 84, height = 22, color = "currentColor"} = {}) {
    const pts = values.map((v, i) => [i, v]).filter(p => p[1] != null);
    const box = h("span", {class: "spark", "aria-hidden": "true"});
    if (pts.length < 2) return box;
    const ys = pts.map(p => p[1]), lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
    const x = i => 2 + (i / Math.max(values.length - 1, 1)) * (width - 4), y = v => height - 3 - ((v - lo) / span) * (height - 6);
    const d = pts.map((p, i) => (i ? "L" : "M") + x(p[0]).toFixed(1) + " " + y(p[1]).toFixed(1)).join(" ");
    const last = pts[pts.length - 1];
    box.innerHTML = `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}"><path d="${d}" fill="none" stroke="${color}" ` +
      `stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" opacity=".85"/><circle cx="${x(last[0]).toFixed(1)}" ` +
      `cy="${y(last[1]).toFixed(1)}" r="2.6" fill="${color}"/></svg>`;
    return box;
  }

  const VERDICT_TEXT = {better: "Better", worse: "Worse", same: "Same", mixed: "Mixed", "n/a": "–"};
  const fmtMetric = (v, unit) => v == null ? "–" : unit === "%" ? `${num(Number(v.toFixed(2)))}%`
    : `${num(Number(v.toFixed(v >= 100 ? 0 : 1)))} ${unit}`;
  function changeText(m) {
    if (m.delta == null) return "–";
    if (m.unit === "%") return (m.delta > 0 ? "+" : m.delta < 0 ? "−" : "±") + Math.abs(m.delta).toFixed(2) + " pts";
    if (m.delta_pct == null) return "new";
    return (m.delta_pct > 0 ? "+" : m.delta_pct < 0 ? "−" : "±") + Math.abs(m.delta_pct).toFixed(1) + "%";
  }
  function deltaPill(m) {
    const arrow = m.delta > 0 ? "▲" : m.delta < 0 ? "▼" : "■";
    return h("span", {class: "delta " + m.verdict, title: VERDICT_TEXT[m.verdict] || ""}, h("span", {"aria-hidden": "true"}, arrow), " ", changeText(m));
  }

  /* Trend panel: keep the summary visible and reveal metric trends on demand. */
  function trendBar({profile, run = null, n = 10, window: win = 4}) {
    const box = h("section", {class: "trend-bar", "aria-labelledby": "trendTitle"},
      h("h2", {id: "trendTitle", class: "trend-title"}, "Comparison with previous runs"),
      h("div", {class: "trend-loading"}, "Loading comparison…"));
    const q = new URLSearchParams({profile, n, window: win});
    if (run) q.set("run", run);
    fetch("/ob-compare/api/trend?" + q, {headers: {Accept: "application/json"}}).then(r => r.json()).then(t => {
      if (!t.ok || t.series.length < 2) {
        box.replaceChildren(h("h2", {id: "trendTitle", class: "trend-title"}, "Comparison with previous runs"),
          h("div", {class: "trend-note"}, t.series?.length === 1 ? "Run this profile again to see how results change." : "No previous runs to compare."));
        return;
      }
      const values = key => t.series.map(s => s.metrics[key]);
      const icon = {better: "↗", worse: "↘", same: "→", mixed: "↕"}[t.verdict];
      const label = {better: "Better", worse: "Worse", same: "Same", mixed: "Mixed results"}[t.verdict];
      const changes = t.changes.filter(m => m.value != null);
      const open = h("button", {type: "button", class: "trend-toggle", "aria-expanded": "false", "aria-controls": "trendDetails"}, "Show results");
      const detail = h("div", {id: "trendDetails", class: "trend-detail", hidden: true},
        h("table", {class: "trend-table"},
          h("thead", {}, h("tr", {}, ["Metric", `Last ${t.series.length} runs`, "This run", `Average of ${t.window} before`, "Change", ""]
            .map(x => h("th", {scope: "col"}, x)))),
          h("tbody", {}, changes.map(m => h("tr", {},
            h("td", {}, m.label, h("small", {}, m.direction > 0 ? "higher is better" : "lower is better")),
            h("td", {}, sparkline(values(m.key), {width: 150, height: 30, color: m.verdict === "worse" ? "var(--bad)" : m.verdict === "better" ? "var(--ok)" : "var(--muted)"})),
            h("td", {class: "n"}, fmtMetric(m.value, m.unit)), h("td", {class: "n"}, fmtMetric(m.base, m.unit)),
            h("td", {}, deltaPill(m)), h("td", {}, h("span", {class: "vchip " + m.verdict}, VERDICT_TEXT[m.verdict])))))),
        t.functional?.newly_failing?.length ? h("div", {class: "trend-list"}, h("h4", {}, "Functional tests that started failing"),
          h("ul", {}, t.functional.newly_failing.map(c => h("li", {}, c.title, c.endpoint ? h("small", {}, " · " + c.endpoint) : "")))) : "",
      );
      open.addEventListener("click", () => {
        const show = detail.hidden; detail.hidden = !show; open.setAttribute("aria-expanded", String(show));
        open.textContent = show ? "Hide results" : "Show results";
        box.classList.toggle("open", show);
      });
      box.replaceChildren(h("h2", {id: "trendTitle", class: "trend-title"}, "Comparison with previous runs"),
        h("div", {class: "trend-summary-row"},
          h("span", {class: "trend-verdict " + t.verdict}, h("span", {class: "trend-icon", "aria-hidden": "true"}, icon), label),
          h("span", {class: "trend-note"}, `${run ? "This run" : "Latest run"} vs average of the ${t.window} before · ` +
            `${t.score.better} better · ${t.score.worse} worse · ${t.score.same} same`), open,
          h("a", {class: "btn", href: "/ob-compare?" + new URLSearchParams({run: t.latest, base: t.baseline})}, "Details")), detail);
    }).catch(() => box.replaceChildren(h("h2", {id: "trendTitle", class: "trend-title"}, "Comparison with previous runs"),
      h("div", {class: "trend-note"}, "Comparison unavailable.")));
    return box;
  }

  // In-app confirmation dialog, in place of the browser's confirm(). Resolves true when confirmed.
  function confirmDialog({title, note = "", confirm = "Confirm", cancel = "Cancel", danger = false}) {
    return new Promise(resolve => {
      const id = "confirm-" + Math.random().toString(36).slice(2);
      const dialog = h("dialog", {class: "stop-dialog", "aria-labelledby": id + "-title", "aria-describedby": note ? id + "-note" : null},
        h("form", {method: "dialog"},
          h("h2", {id: id + "-title"}, title),
          note ? h("p", {id: id + "-note"}, note) : "",
          h("div", {class: "row"},
            h("button", {type: "submit", value: "cancel", autofocus: true}, cancel),
            h("button", {type: "submit", value: "ok", class: danger ? "danger-action" : "primary"}, confirm))));
      dialog.addEventListener("close", () => { resolve(dialog.returnValue === "ok"); dialog.remove(); });
      document.body.append(dialog);
      dialog.showModal();
    });
  }
  async function deleteRun(id) {
    if (!await confirmDialog({title: "Delete this run?", note: "Its reports are deleted too. This can’t be undone.",
      confirm: "Delete run", cancel: "Keep it", danger: true})) return false;
    const response = await window.OBGuide.fetch("/ob-runs/" + encodeURIComponent(id), {method: "DELETE"});
    const result = await response.json().catch(() => ({}));
    if (!response.ok || !result.ok) throw new Error(result.error || "The run could not be deleted.");
    return true;
  }

  window.UI = {h, field, fieldInfo, toast, confirmDialog, trendBar, sparkline, deltaPill, fmtMetric, VERDICT_TEXT, header, pageHead, menu, when, dur, num, verdict, tenantSummary, filterField, runFilters, runTable, runExports, startProfile, deleteRun};
})();
