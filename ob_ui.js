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
      h("img", {class: "mark", src: "/ob-brand/mark", alt: "", width: 28, height: 28}), h("span", {class: "name"}, "Ozone Attestation"));
    const cfg = h("nav", {class: "cfgnav", "aria-label": "Set-up"},
      h("a", {href: "/ob-profiles", class: active === "profiles" ? "on" : "", "aria-current": active === "profiles" ? "page" : null}, "Test profiles"),
      h("a", {href: "/ob-tenants", class: active === "tenants" ? "on" : "", "aria-current": active === "tenants" ? "page" : null}, "Tenant profiles"));
    const run = h("a", {class: "runbtn" + (active === "run" ? " on" : ""), href: "/ob-run", "aria-current": active === "run" ? "page" : null},
      "Run a test");
    const guide = h("button", {class: "guide-launch", type: "button", onclick: () => window.OBGuide.open()}, window.OBGuide.demo ? "Guide · Practice" : "Guide");
    const signOut = h("form", {class: "sign-out", method: "post", action: "/ob-logout", onsubmit: () => {
      try { sessionStorage.removeItem("ozone-attestation-guide"); } catch {}
    }}, h("button", {type: "submit"}, "Sign out"));
    box.replaceChildren(h("div", {class: "bar"}, h("div", {class: "header-start"}, brand, guide), h("div", {class: "hright"}, cfg, run, signOut)));
    const credit = document.querySelector("footer.credit");
    if (credit) credit.replaceChildren(
      "Load generation by ", h("a", {href: "https://locust.io", target: "_blank", rel: "noopener"}, "Locust"),
      " (MIT licence) · Functional conformance by Ozone Attestation · Schema validation by ",
      h("a", {href: "https://schemathesis.readthedocs.io", target: "_blank", rel: "noopener"}, "Schemathesis"),
      " (MIT licence)");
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
    return [{label: "View report", href: path + "/report", target: "_blank"}, {label: "Data (CSV)", href: path + "/csv"}];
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
      const results = [["schema", "Schema", "responses"], ["functional", "Functional", "cases"]].flatMap(([key, label, unit]) => {
        const result = k.conformance?.[key];
        if (!result) return [];
        return [h("div", {class: "run-suite-result", title: `${num(result.passed)} of ${num(result.total)} ${unit} passed, ${num(result.failed)} failed`},
          h("span", {}, label),
          h("span", {class: result.failed > 0 ? "badtxt" : ""}, result.total > 0 ? `${num(result.passed)}/${num(result.total)} passed` : "No results"))];
      });
      const name = r.profile_name || r.profile_id || "";
      body.append(h("tr", {},
        h("td", {}, when(s.started)),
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

  function fieldInfo(id, label, hint) {
    const tip = h("span", {class: "hint", id: id + "-hint", role: "tooltip"}, hint);
    const close = () => button.setAttribute("aria-expanded", "false");
    const wrap = h("span", {class: "field-info", onmouseleave: () => wrap.removeAttribute("data-dismissed")});
    const button = h("button", {type: "button", "aria-label": "About " + label, "aria-describedby": tip.id, "aria-expanded": "false",
      onclick: () => {
        const opening = button.getAttribute("aria-expanded") !== "true";
        wrap.toggleAttribute("data-dismissed", !opening);
        button.setAttribute("aria-expanded", String(opening));
      },
      onblur: () => { close(); wrap.removeAttribute("data-dismissed"); },
      onkeydown: event => {
        if (event.key === "Escape") { close(); wrap.setAttribute("data-dismissed", ""); }
      }}, "i");
    wrap.append(button, tip);
    return wrap;
  }

  async function startProfile(profileId) {
    const status = await window.OBGuide.fetch("/ob-run/api/status");
    if (!status.ok) throw new Error("Could not check the runner status.");
    const {now} = await status.json();
    if (!Number.isFinite(now)) throw new Error("The runner status was incomplete.");
    const response = await window.OBGuide.fetch("/swarm", {method: "POST",
      body: new URLSearchParams({ob_profile: profileId, ob_start: "1"})});
    const result = await response.json().catch(() => ({}));
    if (!response.ok || !result.success) throw new Error(result.message || "The runner could not start the test.");
    return now;
  }
  async function deleteRun(id) {
    if (!confirm("Delete this run and its reports? This can’t be undone.")) return false;
    const response = await window.OBGuide.fetch("/ob-runs/" + encodeURIComponent(id), {method: "DELETE"});
    const result = await response.json().catch(() => ({}));
    if (!response.ok || !result.ok) throw new Error(result.error || "The run could not be deleted.");
    return true;
  }

  window.UI = {h, fieldInfo, header, pageHead, menu, when, dur, num, verdict, tenantSummary, filterField, runFilters, runTable, runExports, startProfile, deleteRun};
})();
