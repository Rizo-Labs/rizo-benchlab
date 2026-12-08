// Settings: benchmark profiles (editor validated by the server's estimate endpoint), account password,
// server status and safety limits, and agent management (bundle, upgrades, enrolment tokens, audit log).
import {html, join, setHTML, on, $, debounce} from "../lib/dom.js";
import {api} from "../lib/api.js";
import {getCatalogue} from "../lib/store.js";
import {approxDuration, plural, fullWhen, num} from "../lib/format.js";
import {CATS, PARAM_LABEL, fmtParam} from "../lib/metrics.js";
import {icon} from "../ui/icons.js";
import {pageHead, skeleton, tabs, bindTabs, kv, empty} from "../ui/components.js";
import {openDialog, confirmDialog} from "../ui/dialog.js";
import {toast} from "../ui/toast.js";

const TABS = [{value: "profiles", label: "Profiles", icon: "layers"}, {value: "account", label: "Account", icon: "user"},
  {value: "tools", label: "Server & limits", icon: "shield"}, {value: "hosts", label: "Agents", icon: "server"}];

export default {
  title: "Settings",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const [cat, me] = await Promise.all([getCatalogue(), ctx.api("/auth/me")]);
    let tab = TABS.some(t => t.value === params) ? params : "profiles";
    setHTML(root, html`<div class="page settings">
      ${pageHead({title: "Settings", sub: "Benchmark profiles, your account, server limits and agent management."})}
      ${tabs(TABS, tab, {name: "set", label: "Settings sections"})}
      <div id="panel-set" role="tabpanel" aria-labelledby="tab-set-${tab}" class="tabpanel"></div></div>`);
    const host = $("#panel-set", root);
    let panel = null;   // fresh element per tab so delegated listeners never accumulate
    const show = async t => {
      tab = t; history.replaceState(null, "", `#/settings/${t}`);
      host.setAttribute("aria-labelledby", `tab-set-${t}`);
      panel = document.createElement("div"); host.replaceChildren(panel);
      setHTML(panel, skeleton("table"));
      try { await ({profiles, account, tools, hosts})[t](); }
      catch (e) { if (e.name !== "AbortError") setHTML(panel, html`<div class="callout crit">${icon("alert")}<div>${e.message}</div></div>`); }
    };
    bindTabs(root, "set", show);

    /* ------------------------------------------------------------ profiles */
    const profiles = async () => {
      const list = await ctx.api("/profiles");
      setHTML(panel, html`<section class="panel reveal"><div class="panel-head"><div class="grow"><h3>Benchmark profiles</h3><div class="meta">Built-in profiles are read-only. Custom profiles can be edited, duplicated and deleted.</div></div>
          <button class="btn primary sm" data-new>${icon("plus")}New profile</button></div>
        <div class="table-wrap"><table class="table"><thead><tr><th>Profile</th><th class="num">Tests</th>${join(Object.keys(PARAM_LABEL), k => html`<th class="num col-hide-sm">${PARAM_LABEL[k]}</th>`)}<th class="num">Estimate</th><th><span class="sr-only">Actions</span></th></tr></thead>
        <tbody>${join(list, p => html`<tr><td><b>${p.name}</b> ${p.builtin ? html`<span class="tag">built-in</span>` : html`<span class="tag accent">custom</span>`}<div class="sub">${p.description || ""}</div>
            <div class="cat-pills">${join(Object.keys(CATS), c => { const n = p.config.tests.filter(t => t.startsWith(c === "memory" ? "mem." : c === "storage" ? "sto." : "cpu.")).length; return n ? html`<span class="pill">${icon(CATS[c].icon)}${n}</span>` : ""; })}</div></td>
          <td class="num mono">${p.config.tests.length}</td>${join(Object.keys(PARAM_LABEL), k => html`<td class="num mono col-hide-sm">${fmtParam(k, p.config[k])}</td>`)}<td class="num mono">${approxDuration(p.estimated_seconds)}</td>
          <td class="actions"><a class="btn ghost sm" href="#/runner/profile:${encodeURIComponent(p.name)}">${icon("play")}Run</a>
            <button class="btn ghost icon sm" data-dup="${p.name}" aria-label="Duplicate ${p.name}" data-tip="Duplicate">${icon("copy")}</button>
            ${p.builtin ? "" : html`<button class="btn ghost icon sm" data-edit="${p.name}" aria-label="Edit ${p.name}" data-tip="Edit">${icon("edit")}</button><button class="btn ghost icon sm danger" data-delp="${p.name}" aria-label="Delete ${p.name}" data-tip="Delete">${icon("trash")}</button>`}</td></tr>`)}</tbody></table></div></section>`);
      const find = n => list.find(p => p.name === n);
      on(panel, "click", "[data-new]", () => profileEditor(list, {name: "", description: "", config: structuredClone(find("standard")?.config || list[0].config)}, false));
      on(panel, "click", "[data-dup]", (e, b) => { const p = find(b.dataset.dup); profileEditor(list, {name: `${p.name}-copy`.slice(0, 40), description: p.description, config: structuredClone(p.config)}, false); });
      on(panel, "click", "[data-edit]", (e, b) => profileEditor(list, structuredClone(find(b.dataset.edit)), true));
      on(panel, "click", "[data-delp]", async (e, b) => {
        const n = b.dataset.delp;
        if (!await confirmDialog({title: `Delete profile “${n}”?`, danger: true, confirm: "Delete profile", body: "Runs already recorded with this profile keep their exact configuration."})) return;
        try { await api(`/profiles/${encodeURIComponent(n)}`, {method: "DELETE"}); toast(`Profile “${n}” deleted`, {kind: "info"}); show("profiles"); }
        catch (er) { toast("Couldn’t delete the profile", {kind: "error", sub: er.message}); }
      });
    };

    const profileEditor = (list, p, editing) => {
      const L = cat.limits, cfg = p.config;
      const dlg = openDialog({title: editing ? `Edit “${p.name}”` : "New profile", sub: "Every value is validated by the server against the engine’s safety limits.", wide: true,
        body: html`<form id="pe" class="pe-form" novalidate>
          <div class="pe-top"><div class="field"><label class="label" for="pe-name">Name</label><input class="input" id="pe-name" name="name" required maxlength="40" pattern="[A-Za-z0-9 ._\\-]+" value="${p.name}" ${editing ? "readonly" : ""}><span class="hint">${editing ? "Saving under the same name replaces this profile." : "Letters, numbers, spaces, dot, underscore, hyphen."}</span></div>
            <div class="field"><label class="label" for="pe-desc">Description</label><input class="input" id="pe-desc" name="description" maxlength="200" value="${p.description || ""}"></div></div>
          <div class="pe-body">
            <fieldset class="pe-tests"><legend class="label">Tests</legend>${join(Object.keys(CATS), c => html`<div class="pe-cat"><div class="eyebrow">${CATS[c].label}</div>
              ${join(cat.tests.filter(t => t.category === c), t => html`<label class="check"><input type="checkbox" name="tests" value="${t.id}" ${cfg.tests.includes(t.id) ? "checked" : ""}>${t.title}</label>`)}</div>`)}</fieldset>
            <div class="pe-params">
              ${join([["duration", "Sample duration", "s", L.duration], ["max_threads", "Maximum threads", "threads", L.max_threads], ["storage_mb", "Storage test file", "MB", L.storage_mb], ["mem_mb", "Largest memory set", "MB", L.mem_mb]],
                ([k, l, u, [lo, hi]]) => html`<div class="field"><label class="label" for="pe-${k}">${l} <span class="ink-3 mono">${lo}–${hi}</span></label><div class="input-affix"><input class="input mono has-right" id="pe-${k}" name="${k}" type="number" min="${lo}" max="${hi}" step="1" value="${cfg[k]}"><span class="affix right">${u}</span></div></div>`)}
              <div class="pe-est" id="pe-est" aria-live="polite"></div></div></div>
          <div class="error" id="pe-err" role="alert"></div></form>`,
        foot: html`<button class="btn ghost" data-cancel>Cancel</button><button class="btn primary" data-ok>Save profile</button>`});
      const f = dlg.body.querySelector("#pe"), est = dlg.body.querySelector("#pe-est"), err = dlg.body.querySelector("#pe-err");
      const read = () => ({duration: Number(f.elements.namedItem("duration").value), max_threads: Number(f.elements.namedItem("max_threads").value),
        storage_mb: Number(f.elements.namedItem("storage_mb").value), mem_mb: Number(f.elements.namedItem("mem_mb").value),
        tests: cat.tests.map(t => t.id).filter(id => f.querySelector(`[name=tests][value="${id}"]`).checked)});
      let seq = 0, valid = false;
      const check = debounce(async () => {
        const my = ++seq, c = read();
        if (!c.tests.length) { valid = false; setHTML(est, html`<span class="crit-ink">${icon("alert")}Select at least one test.</span>`); return; }
        try {
          const r = await api("/estimate", {method: "POST", body: {config: c}});
          if (my !== seq) return;
          valid = r.valid;
          setHTML(est, r.valid ? html`<span class="eyebrow">Estimated duration</span><b class="mono">${approxDuration(r.total_s)}</b><span class="xsmall ink-3">${plural(c.tests.length, "test")} · engine estimate</span>`
            : html`<span class="crit-ink">${icon("alert")}${r.error}</span>`);
        } catch (er) { if (my === seq) { valid = false; setHTML(est, html`<span class="crit-ink">${icon("alert")}${er.message}</span>`); } }
      }, 200);
      f.addEventListener("input", check); f.addEventListener("change", check); check();
      dlg.foot.querySelector("[data-cancel]").onclick = () => dlg.close();
      const save = async ev => {
        ev?.preventDefault();
        const name = f.elements.namedItem("name").value.trim();
        if (!name || !f.elements.namedItem("name").checkValidity()) { err.textContent = "Enter a valid name: letters, numbers, spaces, dot, underscore or hyphen."; return; }
        if (!editing && list.some(x => x.name === name)) {
          const ex = list.find(x => x.name === name);
          if (ex.builtin) { err.textContent = "That’s a built-in profile name. Choose another."; return; }
          if (!await confirmDialog({title: `Replace “${name}”?`, body: "A custom profile with this name already exists.", confirm: "Replace", danger: true})) return;
        }
        try {
          await api("/profiles", {method: "PUT", body: {name, description: f.elements.namedItem("description").value, config: read()}});
          dlg.close(); toast(`Profile “${name}” saved`); show("profiles");
        } catch (er) { err.textContent = er.message; }
      };
      dlg.foot.querySelector("[data-ok]").onclick = save;
      f.addEventListener("submit", save);
    };

    /* ------------------------------------------------------------ account */
    const account = async () => {
      setHTML(panel, html`<div class="grid cols-2"><section class="panel reveal"><div class="panel-head"><h3>Change password</h3></div>
        <form id="pw" class="panel-body stack" novalidate>
          <input type="text" name="username" autocomplete="username" value="${me.username}" hidden>
          <div class="field"><label class="label" for="pw-cur">Current password</label><input class="input" id="pw-cur" name="current" type="password" autocomplete="current-password" required></div>
          <div class="field"><label class="label" for="pw-new">New password</label><input class="input" id="pw-new" name="new" type="password" autocomplete="new-password" minlength="12" required aria-describedby="pw-hint"><span class="hint" id="pw-hint">At least 12 characters. The server applies the full policy.</span></div>
          <div class="field"><label class="label" for="pw-rep">Repeat new password</label><input class="input" id="pw-rep" name="repeat" type="password" autocomplete="new-password" required></div>
          <div class="error" id="pw-err" role="alert"></div>
          <div><button class="btn primary" type="submit">Change password</button></div></form></section>
        <section class="panel reveal"><div class="panel-head"><h3>Session</h3></div><div class="panel-body">${kv([["Signed in as", html`<b>${me.username}</b>`], ["Session", "Server-side, expires after inactivity"], ["Sign-in protection", "Repeated failures are rate-limited"]])}</div></section></div>`);
      const f = $("#pw", panel), err = $("#pw-err", panel);
      f.addEventListener("submit", async e => {
        e.preventDefault(); err.textContent = "";
        const cur = f.elements.namedItem("current").value, nw = f.elements.namedItem("new").value, rep = f.elements.namedItem("repeat").value;
        if (!cur || !nw) { err.textContent = "Fill in both passwords."; return; }
        if (nw.length < 12) { err.textContent = "The new password must be at least 12 characters."; return; }
        if (nw !== rep) { err.textContent = "The new passwords don’t match."; return; }
        try { await api("/auth/password", {method: "POST", body: {current: cur, new: nw}}); f.reset(); toast("Password changed"); }
        catch (er) { err.textContent = er.status === 403 ? "The current password is incorrect." : er.message; }
      });
    };

    /* ------------------------------------------------------------ server & limits */
    const tools = async () => {
      const sys = await ctx.api("/system").catch(() => null);
      const L = cat.limits;
      setHTML(panel, html`<div class="grid cols-2">
        <section class="panel reveal"><div class="panel-head"><h3>Central server</h3><button class="btn ghost sm" data-reload>${icon("refresh")}Refresh</button></div><div class="panel-body">${sys ? kv([
          ["Version", html`<span class="mono">${sys.version}</span>`], ["Database schema", html`<span class="mono">v${sys.schema}</span>`], ["Public URL", html`<span class="mono xsmall">${sys.public_url}</span>`],
          ["Catalogue version", html`<span class="mono">${cat.catalogue_version ?? "—"}</span>`],
          ["Active runs", sys.active_runs.length ? join(sys.active_runs, r => html`<a href="#/runner/${r.id}" class="mono">#${r.id}</a> <span class="xsmall ink-3">${r.status}</span> `) : "none"]]) : html`<p class="ink-3 small">Server status unavailable.</p>`}
          <p class="xsmall ink-3">The server never executes benchmarks. Tool versions are recorded per test, per run, by the agent that ran it (see Results → run → environment).</p></div></section>
        <section class="panel reveal"><div class="panel-head"><h3>Safety limits</h3><span class="xsmall ink-3">checked by the server, re-checked by every agent</span></div><div class="panel-body">${kv([
          ["Sample duration", `${L.duration[0]}–${L.duration[1]} s`], ["Threads", `1–${L.max_threads[1]} (largest enrolled host; each host is limited to its own CPUs and policy)`],
          ["Storage test file", `${L.storage_mb[0]}–${L.storage_mb[1]} MB`, "New scratch file in a directory allowed by the host’s local policy; raw devices, network and RAM-backed filesystems refused; existing files never overwritten"],
          ["Memory working set", `${L.mem_mb[0]}–${L.mem_mb[1]} MB`], ["Concurrency", "One job per physical machine (guests of the same host wait for each other)"],
          ["Failures", "Interrupted, timed-out and lost runs are never re-run automatically"], ["Processes", "Every tool call has a hard timeout and runs in its own process group under the agent’s systemd unit"]])}</div></section></div>`);
      on(panel, "click", "[data-reload]", () => show("tools"));
    };

    /* ------------------------------------------------------------ agents */
    const hosts = async () => {
      const [ad, toks] = await Promise.all([ctx.api("/agent-admin"), ctx.api("/enroll-tokens")]);
      const b = ad.bundle || {}, S = ad.settings;
      const copyBtn = (t, l) => html`<button class="btn ghost icon sm" data-copy-text="${t}" aria-label="Copy ${l}">${icon("copy")}</button>`;
      setHTML(panel, html`<div class="grid cols-2">
        <section class="panel reveal"><div class="panel-head"><h3>${icon("server")}Agent bundle</h3><a class="btn sm" href="#/hosts">${icon("plus")}Add host</a></div><div class="panel-body">
          ${b.version ? kv([["Version", html`<span class="mono">${b.version}</span>`], ["File", html`<span class="mono xsmall">${b.file}</span>`], ["SHA-256", html`<span class="mono xsmall">${b.sha256}</span>`],
            ["Source commit", html`<span class="mono xsmall">${b.commit || "—"}</span>`], ["Built", b.built ? fullWhen(b.built) : "—"]])
            : html`<div class="callout warn compact">${icon("alert")}<div>No agent bundle has been built on this server, so enrolment commands cannot be issued. Run <span class="mono">scripts/build-agent-bundle.sh</span> during deployment.</div></div>`}
          ${kv([["Server URL", html`<span class="mono xsmall">${ad.public_url}</span>`], ["CA for agents", ad.ca_configured ? html`configured · <span class="mono xsmall">${ad.ca_fingerprint}</span>` : "not configured (targets must already trust the server certificate)"]])}
          <div class="eyebrow">Upgrade an agent (run on the host)</div><div class="code-row block"><pre class="code wrap">${ad.upgrade_command}</pre>${copyBtn(ad.upgrade_command, "upgrade command")}</div>
          <div class="eyebrow">Uninstall</div><div class="code-row block"><pre class="code wrap">${ad.uninstall_command}</pre>${copyBtn(ad.uninstall_command, "uninstall command")}</div></div></section>
        <section class="panel reveal"><div class="panel-head"><h3>${icon("refresh")}Outdated agents</h3><span class="tag mono">${ad.outdated.length}</span></div><div class="panel-body">
          ${ad.outdated.length ? html`<ul class="plain">${join(ad.outdated, h => html`<li><a href="#/hosts/${h.id}">${h.name}</a> <span class="mono xsmall ink-3">${h.version || "unknown"} → ${b.version}</span></li>`)}</ul>
            <p class="xsmall ink-3">Agents are never upgraded remotely: run the upgrade command on each host. The installer refuses to upgrade while a job is running.</p>` : html`<p class="xsmall ink-3">Every enrolled agent runs the current bundle.</p>`}
          ${kv([["Offline after", `${S.offline_after_s} s without a heartbeat`], ["Job lease", `${S.lease_s} s, renewed by progress (grace ${S.grace_s} s)`], ["Queued runs on an offline host", `become “host unavailable” after ${Math.round(S.queue_unavailable_s / 60)} min`], ["Enrolment token default", `${S.token_default_min} min, single use`]])}</div></section>
        <section class="panel reveal span-2"><div class="panel-head"><div class="grow"><h3>${icon("key")}Enrolment tokens</h3><div class="meta">Only a hash is stored; the token itself is shown once inside the install command.</div></div></div>
          ${toks.length ? html`<div class="table-wrap"><table class="table dense"><thead><tr><th>#</th><th>Name</th><th>Class</th><th>State</th><th>Created</th><th>Expires</th><th>Used by</th><th></th></tr></thead><tbody>
            ${join(toks, t => html`<tr><td class="mono">${t.id}</td><td>${t.name || html`<span class="ink-4">hostname</span>`}${t.host_id ? html` <span class="xsmall ink-3">(re-enrol host ${t.host_id})</span>` : ""}</td><td>${t.classification}</td>
              <td><span class="tag ${t.state === "active" ? "accent" : ""}">${t.state}</span></td><td>${fullWhen(t.created)} <span class="xsmall ink-3">${t.created_by || ""}</span></td><td>${fullWhen(t.expires)}</td>
              <td class="xsmall">${t.used ? html`${t.used_by || ""} <span class="mono ink-3">${t.used_ip || ""}</span>` : "—"}</td>
              <td>${t.state === "active" ? html`<button class="btn ghost sm danger" data-revoke-tok="${t.id}">Revoke</button>` : ""}</td></tr>`)}</tbody></table></div>`
            : html`<div class="panel-body"><p class="xsmall ink-3">No tokens issued yet.</p></div>`}</section>
        <section class="panel reveal span-2"><div class="panel-head"><h3>${icon("list")}Audit log</h3><span class="xsmall ink-3">latest ${ad.audit.length}</span></div>
          <div class="table-wrap"><table class="table dense"><thead><tr><th>When</th><th>Who</th><th>Action</th><th>Target</th><th>Detail</th></tr></thead><tbody>
            ${join(ad.audit, a => html`<tr><td>${fullWhen(a.at)}</td><td>${a.actor}</td><td class="mono xsmall">${a.action}</td><td class="mono">${a.target ?? ""}</td><td class="mono xsmall truncate" title="${a.detail || ""}">${a.detail || ""}</td></tr>`)}</tbody></table></div></section></div>`);
      on(panel, "click", "[data-copy-text]", async (e, btn) => {
        try { await navigator.clipboard.writeText(btn.dataset.copyText); toast("Command copied", {kind: "info"}); }
        catch { toast("Copy isn’t available here", {kind: "error", sub: "Select the text and copy it manually."}); }
      });
      on(panel, "click", "[data-revoke-tok]", async (e, btn) => {
        if (!(await confirmDialog({title: `Revoke token #${btn.dataset.revokeTok}?`, body: "The install command containing it will stop working. Hosts already enrolled are unaffected.", confirm: "Revoke", danger: true}))) return;
        try { await api(`/enroll-tokens/${btn.dataset.revokeTok}`, {method: "DELETE"}); toast("Token revoked", {kind: "info"}); show("hosts"); }
        catch (er) { toast("Could not revoke", {kind: "error", sub: er.message}); }
      });
    };

    await show(tab);
    return {update(p) { if (TABS.some(t => t.value === p) && p !== tab) { $(`#tab-set-${p}`, root)?.click(); } }};
  },
};
