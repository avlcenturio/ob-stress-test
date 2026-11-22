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
    const brand = h("a", {class: "brand", href: "/ob-run"}, h("span", {class: "name", id: "brandMark"}, "Ozone API"),
      h("span", {class: "sep"}), h("span", {class: "page"}, "Ozone Attestation"));
    const nav = h("nav", {class: "appnav", "aria-label": "Main"}, NAV.map(([id, href, label]) =>
      h("a", {href, class: id === active ? "on" : "", "aria-current": id === active ? "page" : null}, label)));
    box.replaceChildren(h("div", {class: "bar"}, brand, nav));
    fetch("/ob-brand/info").then(r => r.json()).then(b => {
      const mark = document.getElementById("brandMark"); mark.textContent = b.name;
      if (b.logo) { mark.before(h("img", {src: "/ob-brand/logo?on=dark", alt: b.name_with_logo ? "" : b.name})); if (!b.name_with_logo) mark.remove(); }
    }).catch(() => {});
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
    d.addEventListener("toggle", () => { if (d.open) document.querySelectorAll("details.menu[open]").forEach(o => o !== d && o.removeAttribute("open")); });
    return d;
  }
  document.addEventListener("click", e => document.querySelectorAll("details.menu[open]").forEach(d => { if (!d.contains(e.target)) d.removeAttribute("open"); }));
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
  const FAILED_HELP = "Share of requests that failed for any reason: HTTP errors (4xx and 5xx), timeouts and connection failures. " +
    "The report's 5xx rate counts server errors only.";

  /* Run history: the same columns on Run a test and on a profile's Runs page. */
  function runTable(runs, {withProfile = false, onDelete = null} = {}) {
    const head = ["Started", withProfile ? "Test profile" : null, "Verdict", "Requests", "Failed requests", "p95", "Duration", ""].filter(x => x !== null);
    const table = h("table", {class: "runs"}, h("thead", {}, h("tr", {}, head.map(t => t === "Failed requests"
      ? h("th", {class: "n", title: FAILED_HELP}, "Failed requests ", h("span", {class: "help", "aria-label": FAILED_HELP}, "?"))
      : h("th", {class: ["Requests", "p95", "Duration"].includes(t) ? "n" : ""}, t)))));
    const body = h("tbody");
    runs.forEach(r => {
      const s = r.summary || {};
      const detail = h("tr", {class: "rdetail", hidden: true}, h("td", {colspan: head.length},
        [`${num(s.peak_users)} users`, `${dur(s.duration_s)}`, `${s.rps ?? "–"} req/s average`, `${s.peak_rps ?? "–"} req/s peak`,
         `average ${s.avg_ms != null ? num(s.avg_ms) + " ms" : "–"}`, `started ${r.started_by === "headless" ? "from the command line" : "from the web"}`].join(" · ")));
      const tog = h("button", {class: "rowtog", type: "button", "aria-expanded": "false", title: "Show details",
        onclick: () => { detail.hidden = !detail.hidden; tog.setAttribute("aria-expanded", String(!detail.hidden)); }}, when(s.started));
      const name = r.profile_name || r.profile_id || "";
      body.append(h("tr", {},
        h("td", {}, tog),
        withProfile ? h("td", {}, h("div", {class: "pn"}, name), h("div", {class: "sub"}, r.tenant_name || "")) : null,
        h("td", {}, verdict(s)),
        h("td", {class: "n"}, num(s.requests)),
        h("td", {class: "n" + (s.error_pct > 0 ? " badtxt" : "")}, s.error_pct != null ? s.error_pct + "%" : "–"),
        h("td", {class: "n"}, s.p95_ms != null ? num(s.p95_ms) + " ms" : "–"),
        h("td", {class: "n"}, dur(s.duration_s)),
        h("td", {class: "acts"}, h("a", {class: "link", href: `/ob-runs/${r.id}/report`, target: "_blank", rel: "noopener",
            "aria-label": `View report of the run on ${when(s.started)}`}, "View report"),
          menu([{label: "Download PDF", href: `/ob-runs/${r.id}/report-pdf`},
                {label: "Summary (Markdown)", href: `/ob-runs/${r.id}/summary`},
                {label: "Data (CSV)", href: `/ob-runs/${r.id}/csv`},
                onDelete ? {label: "Delete run", danger: true, onclick: () => onDelete(r)} : null],
               {name: `More actions for the run on ${when(s.started)}`}))), detail);
    });
    table.append(body);
    return h("div", {class: "scroll"}, table);
  }

  window.UI = {h, header, pageHead, menu, when, dur, num, verdict, runTable, FAILED_HELP};
})();
