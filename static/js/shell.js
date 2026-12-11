// Application shell: top navigation, live run indicator, host chip, account menu, mobile sheet.
import {html, setHTML, el, on, $, $$} from "./lib/dom.js";
import {icon, BRAND_MARK} from "./ui/icons.js";
import {slideTo} from "./lib/motion.js";
import {openPopover} from "./ui/popover.js";
import {activity} from "./lib/store.js";
import {serverNow} from "./lib/api.js";
import {clock} from "./lib/format.js";

export const NAV = [
  {id: "dashboard", label: "Overview", icon: "overview", href: "#/dashboard"},
  {id: "hosts", label: "Hosts", icon: "server", href: "#/hosts", match: ["hardware"]},
  {id: "runner", label: "Run", icon: "play", href: "#/runner"},
  {id: "results", label: "Results", icon: "list", href: "#/results"},
  {id: "compare", label: "Compare", icon: "compare", href: "#/compare"},
  {id: "analysis", label: "Analysis", icon: "chart", href: "#/cpu", match: ["cpu", "memory", "storage"]},
  {id: "gpu", label: "GPU", icon: "bolt", href: "#/gpu"},
  {id: "purchase", label: "Procurement", icon: "pound", href: "#/purchase"},
];
const SECONDARY = [
  {id: "settings", label: "Agents & settings", icon: "settings", href: "#/settings"},
];

export function renderShell(root, me, {onLogout}) {
  setHTML(root, html`
  <header class="topbar">
    <a class="brand" href="#/dashboard" aria-label="BenchLab overview">${BRAND_MARK}<span class="word"><small>Rizo</small>BenchLab</span></a>
    <nav class="nav" aria-label="Primary">${NAV.map(n => html`<a href="${n.href}" data-nav="${n.id}">${n.label}</a>`)}<span class="nav-ink" aria-hidden="true"></span></nav>
    <div class="topbar-right">
      <a class="live-ind" href="#/runner" id="live-ind"><span class="lamp"></span><span class="li-label">Estate idle</span></a>
      <a class="host-chip" href="#/hosts" id="host-chip" title="Enrolled hosts">${icon("server")}<span><b>hosts</b></span></a>
      <button class="avatar" id="acct" aria-haspopup="menu" aria-expanded="false" aria-label="Account menu for ${me.username}">${me.username.slice(0, 2)}</button>
      <button class="btn ghost icon menu-btn" id="menu-btn" aria-expanded="false" aria-controls="sheet" aria-label="Open navigation">${icon("menu")}</button>
    </div>
  </header>
  <main id="main" class="app-main" tabindex="-1"></main>`);

  const nav = $(".nav", root), ink = $(".nav-ink", root);
  let currentId = null;
  const place = animate => slideTo(ink, nav.querySelector("[aria-current=page]"), {animate});
  const onResize = () => place(false);
  addEventListener("resize", onResize);
  document.fonts?.ready.then(() => place(false));

  $("#acct", root).addEventListener("click", e => {
    const menu = el(html`<div role="menu" aria-label="Account">
      <div class="menu-label eyebrow">Signed in as ${me.username}</div>
      ${SECONDARY.map(s => html`<a role="menuitem" class="menu-item" href="${s.href}">${icon(s.icon)}${s.label}</a>`)}
      <div class="menu-sep"></div>
      <button role="menuitem" class="menu-item" data-logout>${icon("logout")}Sign out</button></div>`);
    const p = openPopover(e.currentTarget, menu, {align: "end"});
    on(menu, "click", "a", () => p.close(false));
    menu.querySelector("[data-logout]").onclick = () => { p.close(false); onLogout(); };
  });

  let sheet = null;
  const menuBtn = $("#menu-btn", root);
  const closeSheet = () => {
    if (!sheet) return;
    const s = sheet; sheet = null;
    s.classList.add("leaving");
    setTimeout(() => s.remove(), 200);
    menuBtn.setAttribute("aria-expanded", "false");
  };
  menuBtn.addEventListener("click", () => {
    if (sheet) return closeSheet();
    const cur = id => id === currentId ? html` aria-current="page"` : "";
    sheet = el(html`<nav class="sheet" id="sheet" aria-label="Navigation">
      ${NAV.map(n => html`<a href="${n.href}" data-nav="${n.id}"${cur(n.id)}>${icon(n.icon)}${n.label}</a>`)}
      <div class="eyebrow">System</div>
      ${SECONDARY.map(n => html`<a href="${n.href}" data-nav="${n.id}"${cur(n.id)}>${icon(n.icon)}${n.label}</a>`)}
      <a href="#/dashboard" data-logout>${icon("logout")}Sign out (${me.username})</a></nav>`);
    document.body.appendChild(sheet);
    menuBtn.setAttribute("aria-expanded", "true");
    on(sheet, "click", "a", (e, a) => { if (a.hasAttribute("data-logout")) { e.preventDefault(); onLogout(); } closeSheet(); });
    sheet.querySelector("a")?.focus();
  });
  const onKey = e => { if (e.key === "Escape" && sheet) { closeSheet(); menuBtn.focus(); } };
  addEventListener("keydown", onKey);

  // Live indicator: real state only — status from the server, elapsed time against the server clock.
  const live = $("#live-ind", root);
  let tickTimer = null;
  const paint = s => {
    clearInterval(tickTimer);
    const r = s?.running?.[0], q = s?.queued?.length || 0, nRun = s?.running?.length || 0;
    live.classList.toggle("active", !!r);
    const chip = $("#host-chip", root);
    if (s && chip) setHTML(chip, html`${icon("server")}<span><b>${s.hosts_online}/${s.hosts_total}</b><span class="hc-detail ink-3"> hosts online</span></span>`);
    if (nRun > 1) {
      live.href = "#/runner";
      setHTML(live, html`<span class="lamp live"></span><span class="li-label">${nRun} running</span>${q ? html`<span class="li-detail ink-3">+${q} queued</span>` : ""}`);
      live.setAttribute("aria-label", `${nRun} runs in progress across the estate. Open the runner.`);
    } else if (r) {
      const done = r.tests.filter(t => !["queued", "running"].includes(t.status)).length;
      live.href = `#/runner/${r.id}`;
      const draw = () => setHTML(live, html`<span class="lamp live"></span><span class="li-label">${r.status === "dispatched" ? "Dispatching" : "Running"} <span class="mono">#${r.id}</span> <span class="li-detail ink-3">${r.host}</span></span>
        <span class="li-detail mono ink-3">${done}/${r.tests.length}</span><span class="li-sep li-detail"></span><span class="li-time">${clock(serverNow() - (r.started || serverNow()))}</span>${q ? html`<span class="li-detail ink-3">+${q} queued</span>` : ""}`);
      draw();
      tickTimer = setInterval(draw, 1000);
      live.setAttribute("aria-label", `Run ${r.id} running, ${done} of ${r.tests.length} tests complete. Open the runner.`);
    } else if (q) {
      live.href = "#/runner";
      setHTML(live, html`<span class="lamp warn"></span><span class="li-label">${q} queued</span>`);
      live.setAttribute("aria-label", `${q} runs queued. Open the runner.`);
    } else {
      live.href = "#/runner";
      setHTML(live, html`<span class="lamp"></span><span class="li-label">Estate idle</span>`);
      live.setAttribute("aria-label", "No benchmark running. Open the runner.");
    }
  };
  const unsub = activity.subscribe(paint);

  return {
    setActive(page) {
      currentId = NAV.find(n => n.id === page || n.match?.includes(page))?.id || page;
      $$("[data-nav]", root).forEach(a => {
        if (a.dataset.nav === currentId) a.setAttribute("aria-current", "page");
        else a.removeAttribute("aria-current");
      });
      place(true);
      closeSheet();
    },
    setHost() {},
    destroy() {
      unsub(); clearInterval(tickTimer); closeSheet();
      removeEventListener("resize", onResize); removeEventListener("keydown", onKey);
    },
  };
}
