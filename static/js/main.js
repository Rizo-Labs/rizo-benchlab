// Entry point: authentication, shell, hash router with page lifecycle and view transitions.
import {html, setHTML, $} from "./lib/dom.js";
import {api, setAuthLostHandler, isAbort} from "./lib/api.js";
import {transition, shake} from "./lib/motion.js";
import {activity, getCatalogue, uiStale} from "./lib/store.js";
import {renderShell} from "./shell.js";
import {setupCharts} from "./ui/charts.js";
import {icon, BRAND_MARK} from "./ui/icons.js";
import {errorBlock} from "./ui/components.js";
import {toast} from "./ui/toast.js";

const PAGES = {
  dashboard: () => import("./pages/overview.js"),
  runner: () => import("./pages/runner.js"),
  results: () => import("./pages/results.js"),
  compare: () => import("./pages/compare.js"),
  cpu: () => import("./pages/cpu.js"),
  memory: () => import("./pages/memory.js"),
  storage: () => import("./pages/storage.js"),
  gpu: () => import("./pages/gpu.js"),
  purchase: () => import("./pages/procurement.js"),
  hardware: () => import("./pages/hardware.js"),
  hosts: () => import("./pages/hosts.js"),
  settings: () => import("./pages/settings.js"),
};
const ALIASES = {"": "dashboard", overview: "dashboard", memstorage: "memory", run: "runner", procurement: "purchase"};

const app = $("#app");
let me = null, shell = null, current = null, routeSeq = 0;
setupCharts();

/* ------------------------------------------------------------------ page context: everything a page creates is released on leave */
function makeCtx() {
  const ac = new AbortController(), timers = new Set(), cleanups = [], charts = [];
  return {
    signal: ac.signal, charts,
    api: (path, opts = {}) => api(path, {...opts, signal: ac.signal}),
    every(fn, ms) { const t = setInterval(fn, ms); timers.add(t); return () => { clearInterval(t); timers.delete(t); }; },
    onActivity(fn) { const u = activity.subscribe(fn); cleanups.push(u); return u; },
    cleanup(fn) { cleanups.push(fn); },
    get alive() { return !ac.signal.aborted; },
    destroy() {
      ac.abort(); timers.forEach(clearInterval); charts.forEach(c => { try { c.destroy(); } catch {} });
      cleanups.forEach(f => { try { f(); } catch {} });
    },
  };
}

function parseHash() {
  const [raw = "", ...rest] = location.hash.replace(/^#\/?/, "").split("/");
  const name = ALIASES[raw] ?? raw;
  return {name: PAGES[name] ? name : "dashboard", params: decodeURIComponent(rest.join("/")), known: !!PAGES[name]};
}

async function route() {
  if (!me) return;
  if (uiStale()) { location.reload(); return; }      // BenchLab was redeployed: load the new UI with this navigation
  const seq = ++routeSeq;
  const {name, params} = parseHash();
  shell.setActive(name);
  if (current && current.name === name && current.inst?.update) { current.inst.update(params); return; }
  let mod;
  try { mod = (await PAGES[name]()).default; }
  catch (e) { toast("Couldn’t load that view", {kind: "error", sub: e.message}); return; }
  if (seq !== routeSeq) return;                      // a newer navigation won
  current?.ctx.destroy();
  const ctx = makeCtx(), main = $("#main");
  const entry = {name, ctx, inst: null};
  current = entry;
  document.title = `${mod.title} · BenchLab`;
  const mount = () => {
    // Each page mounts into its own container: delegated listeners a page attaches to its root die with it.
    const host = document.createElement("div");
    host.className = "page-root";
    main.replaceChildren(host);
    let p;
    try { p = mod.mount(host, params, ctx); } catch (e) { p = Promise.reject(e); }
    Promise.resolve(p).then(inst => { if (current === entry) entry.inst = inst || null; })
      .catch(err => {
        if (isAbort(err) || current !== entry || err?.status === 401) return;
        setHTML(host, html`<div class="page">${errorBlock(err)}</div>`);
        host.querySelector("[data-action=retry]")?.addEventListener("click", () => { current = null; route(); });
      });
  };
  const vt = transition(mount);
  if (!vt) { main.classList.remove("page-enter"); void main.offsetWidth; main.classList.add("page-enter"); }
  window.scrollTo({top: 0});
  main.focus({preventScroll: true});
}
addEventListener("hashchange", route);
addEventListener("benchlab:ui-updated", () => toast("BenchLab has been updated", {kind: "info", timeout: 0,
  sub: "This page is still running the previous version. Reload to use the new one; moving to another page reloads it too.",
  action: {label: "Reload", onClick: () => location.reload()}}));
/** Allow pages to navigate programmatically without a duplicate history entry. */
export const go = hash => { if (location.hash === hash) route(); else location.hash = hash; };

/* ------------------------------------------------------------------ authentication */
function showLogin(message) {
  me = null; activity.stop(); current?.ctx.destroy(); current = null; shell?.destroy(); shell = null;
  document.title = "Sign in · BenchLab";
  setHTML(app, html`<div class="login">
    <section class="login-art" aria-hidden="true">
      <div class="graticule"></div>
      <svg class="trace" viewBox="0 0 800 300" preserveAspectRatio="none">
        <path class="t2" d="M0 250 L800 30"/>
        <path class="t1" d="M0 250 L60 205 L120 168 L180 136 L240 112 L300 96 L360 86 L420 80 L480 77 L540 75 L600 74 L660 73.5 L720 73 L800 72.8"/>
      </svg>
      <div class="brand">${BRAND_MARK}<span class="word"><small>Rizo</small>BenchLab</span></div>
      <div class="copy"><h2>Hardware performance laboratory</h2>
        <p>Measure, compare and cost servers with figures you can trace. Every value comes from a recorded tool invocation — command line, version and parameters included.</p></div>
      <div class="specs"><div>CPU<b>sysbench · stress-ng · OpenSSL</b></div><div>Memory<b>STREAM-style · pointer chase</b></div><div>Storage<b>fio, scratch files only</b></div></div>
    </section>
    <section class="login-form-wrap">
      <form class="login-form" id="loginform" novalidate>
        <div><h1>Sign in</h1><p class="sub">Rizo BenchLab · self-hosted benchmarking.</p></div>
        <div class="field"><label class="label" for="u">Username</label><input class="input" id="u" name="username" autocomplete="username" required autofocus></div>
        <div class="field"><label class="label" for="p">Password</label><input class="input" id="p" name="password" type="password" autocomplete="current-password" required></div>
        <div class="setup-note" id="setupnote" hidden></div>
        <div class="err" id="loginerr" role="alert">${message ? html`${icon("alert")}${message}` : ""}</div>
        <button class="btn primary lg" type="submit" id="signin">Sign in</button>
        <p class="foot">Sessions are server-side and expire after inactivity. Repeated failures are rate-limited.</p>
      </form>
    </section></div>`);
  const f = $("#loginform"), err = $("#loginerr"), btn = $("#signin");
  showSetupNote();
  f.addEventListener("submit", async e => {
    e.preventDefault();
    const fd = new FormData(f);
    if (!fd.get("username") || !fd.get("password")) { setHTML(err, html`${icon("alert")}Enter your username and password.`); shake(f); return; }
    btn.classList.add("busy"); btn.textContent = "Signing in…"; setHTML(err, "");
    try {
      me = await api("/auth/login", {method: "POST", body: {username: fd.get("username"), password: fd.get("password")}});
      await startApp();
    } catch (er) {
      btn.classList.remove("busy"); btn.textContent = "Sign in";
      setHTML(err, html`${icon("alert")}${er.status === 401 ? "Incorrect username or password." : er.message}`);
      shake(f); $("#p").select();
    }
  });
  hideBoot();
}
/** First run: no administrator exists yet, so explain how to create one (it is never created from the browser). */
async function showSetupNote() {
  try {
    const h = await (await fetch("/api/health", {cache: "no-store"})).json();
    const note = $("#setupnote");
    if (!note || !h.setup_required) return;
    setHTML(note, html`${icon("info")}<div><b>No administrator account yet.</b> Create one on the server, then sign in:
      <code>docker compose exec benchlab benchlab create-admin</code> (container) or
      <code>sudo benchlab-admin create-admin</code> (native install). The one-time password is written to
      <code>ADMIN-HANDOVER.txt</code> in the data directory.</div>`);
    note.hidden = false;
  } catch {}
}
setAuthLostHandler(() => { if (me) showLogin("Your session has ended. Sign in again."); });

async function logout() {
  try { await api("/auth/logout", {method: "POST"}); } catch {}
  showLogin();
}

async function startApp() {
  shell = renderShell(app, me, {onLogout: logout});
  activity.start();
  getCatalogue().catch(() => {});
  current = null;
  await route();
  hideBoot();
}
function hideBoot() { const b = $("#boot"); if (b) { b.classList.add("done"); setTimeout(() => b.remove(), 400); } }

(async () => {
  try { me = await api("/auth/me"); } catch { me = null; }
  if (me) startApp(); else showLogin();
})();
