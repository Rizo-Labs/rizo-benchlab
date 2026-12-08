// Hosts: the estate inventory. List with search / filter / grouping, Add Host (single-use enrolment command), and a
// per-host detail view with lifecycle actions. Every destructive action is confirmed and soft: removing a host keeps
// all of its benchmark history; revoking only invalidates the agent credential.
import {html, join, setHTML, $, on, debounce} from "../lib/dom.js";
import {api} from "../lib/api.js";
import {ago, fullWhen, when, plural} from "../lib/format.js";
import {icon} from "../ui/icons.js";
import {pageHead, skeleton, empty, status, seg, bindSeg, kv} from "../ui/components.js";
import {openDialog, confirmDialog} from "../ui/dialog.js";
import {toast} from "../ui/toast.js";

const CLASS_LABEL = {physical: "Physical", vm: "Virtual machine", container: "Container", standalone: "Standalone", unknown: "Unknown"};
const FILTERS = [
  {value: "all", label: "All"}, {value: "online", label: "Online", test: h => ["idle", "busy"].includes(h.state)},
  {value: "attention", label: "Needs attention", test: h => ["offline", "unavailable", "revoked", "pending"].includes(h.state) || h.duplicate_machine || outdated(h)},
  {value: "disabled", label: "Disabled", test: h => h.state === "disabled"},
];
const outdated = h => h.agent_version && h.agent_current && h.agent_version !== h.agent_current;
const lamp = s => ["idle", "busy"].includes(s) ? "ok" : ["offline", "unavailable", "revoked"].includes(s) ? "crit" : "off";
const llc = s => s?.llc_bytes_total ? `${+(s.llc_bytes_total / 1048576).toFixed(1)} MiB total` : "—";
const ram = s => s?.ram_kib ? `${(s.ram_kib / 1048576).toFixed(s.ram_kib > 10 * 1048576 ? 0 : 1)} GiB` : "—";

async function copy(text, what = "Command") {
  try { await navigator.clipboard.writeText(text); toast(`${what} copied`, {kind: "info"}); }
  catch { toast("Copy isn’t available here", {kind: "error", sub: "Select the text and copy it manually."}); }
}
const codeBlock = (text, label) => html`<div class="code-row block"><pre class="code wrap">${text}</pre>
  <button class="btn ghost icon sm" data-copy-text="${text}" aria-label="Copy ${label}">${icon("copy")}</button></div>`;

/** Add Host / re-enrol dialog. The token is shown exactly once, inside the command. */
export async function addHostDialog({hosts = [], host = null, onDone} = {}) {
  const parents = hosts.filter(h => ["physical", "standalone"].includes(h.classification) && !h.parent_id && (!host || h.id !== host.id));
  const dlg = openDialog({wide: true, title: host ? `Re-enrol ${host.display_name}` : "Add a host",
    sub: "Creates a single-use, time-limited enrolment command. Installing the agent never starts a benchmark.",
    body: html`<form id="tok-form" class="form-grid">
      ${host ? "" : html`<label class="field"><span>Name <span class="ink-4">(optional; defaults to the hostname)</span></span><input class="input" name="name" maxlength="64" autocomplete="off"></label>`}
      <label class="field"><span>Platform</span><select class="select" name="platform" ${host?.uid ? "disabled" : ""}>
        ${join([["linux", "Linux (Debian/Ubuntu, systemd)"], ["windows", "Windows (native agent)"], ["macos", "macOS (Apple Silicon)"]], ([v, l]) => html`<option value="${v}" ${(host?.platform || "linux") === v ? "selected" : ""}>${l}</option>`)}</select>
        <span class="hint">Windows and macOS agents run native workloads only; tests a platform cannot run are refused when queued.</span></label>
      <label class="field"><span>Classification</span><select class="select" name="classification">
        ${join(["vm", "container", "physical", "standalone"], c => html`<option value="${c}" ${(host?.classification || "vm") === c ? "selected" : ""}>${CLASS_LABEL[c]}</option>`)}</select>
        <span class="hint">Physical hosts get the conservative production policy: no saturation, no storage tests until enabled locally.</span></label>
      ${host ? "" : html`<label class="field"><span>Group</span><input class="input" name="group" maxlength="40" autocomplete="off" list="grp-list"><datalist id="grp-list">${join([...new Set(hosts.map(h => h.group).filter(Boolean))], g => html`<option value="${g}">`)}</datalist></label>
      <label class="field"><span>Runs on physical host</span><select class="select" name="parent_id"><option value="">— none / not known —</option>${join(parents, p => html`<option value="${p.id}">${p.display_name}</option>`)}</select>
        <span class="hint">Guests of the same machine never benchmark at the same time.</span></label>`}
      <label class="field"><span>Valid for</span><select class="select" name="minutes">${join([[15, "15 minutes"], [60, "1 hour"], [240, "4 hours"], [1440, "24 hours"]], ([v, l]) => html`<option value="${v}" ${v === 60 ? "selected" : ""}>${l}</option>`)}</select></label>
      <label class="check" data-system-trust><input type="checkbox" name="system_trust"> <span>Target already trusts the Rizo root CA (omit the embedded certificate)</span></label>
    </form><div id="tok-out"></div>`,
    foot: html`<button class="btn ghost" data-cancel>Close</button><button class="btn primary" data-create>${icon("key")}Create enrolment command</button>`});
  dlg.foot.querySelector("[data-cancel]").onclick = () => dlg.close();
  const form = $("#tok-form", dlg.body);
  const updatePlatform = () => {
    const mac = form.elements.platform.value === "macos";
    $("[data-system-trust]", form).hidden = mac;
    form.elements.system_trust.disabled = mac;
    if (!host) form.elements.classification.value = mac || form.elements.platform.value === "windows" ? "standalone" : "vm";
    // Windows runs natively: there is no container classification for it.
    [...form.elements.classification.options].forEach(o => { if (o.value === "container") o.disabled = form.elements.platform.value === "windows"; });
  };
  form.elements.platform.addEventListener("change", updatePlatform);
  updatePlatform();
  on(dlg.body, "click", "[data-copy-text]", (e, b) => copy(b.dataset.copyText));
  dlg.foot.querySelector("[data-create]").onclick = async e => {
    const b = e.currentTarget, f = new FormData($("#tok-form", dlg.body));
    const body = {platform: form.elements.platform.value, classification: f.get("classification"),
      minutes: Number(f.get("minutes")), system_trust: f.get("system_trust") === "on"};
    if (host) Object.assign(body, {host_id: host.id, name: host.name});
    else Object.assign(body, {name: (f.get("name") || "").trim(), group: (f.get("group") || "").trim(), parent_id: f.get("parent_id") ? Number(f.get("parent_id")) : null});
    b.disabled = true; b.classList.add("busy");
    try {
      const r = await api("/enroll-tokens", {method: "POST", body});
      $("#tok-form", dlg.body).hidden = true; b.hidden = true;
      const win = r.platform === "windows", mac = r.platform === "macos";
      setHTML($("#tok-out", dlg.body), html`<div class="callout warn compact">${icon("key")}<div><strong>Shown once.</strong> Single use, expires ${fullWhen(r.expires)}. ${win ? "Paste into Windows PowerShell opened with Run as administrator." : `Run as an administrator on ${mac ? "the Apple Silicon Mac" : "the Debian or Ubuntu target"}.`}</div></div>
        <div class="eyebrow">Install command</div>${codeBlock(r.command, "install command")}
        <details class="disclosure"><summary>${icon("info")}Upgrade and uninstall</summary><div class="d-body">
          <div class="eyebrow">Upgrade an installed agent</div>${codeBlock(r.upgrade_command, "upgrade command")}
          <div class="eyebrow">Uninstall the agent</div>${codeBlock(r.uninstall_command, "uninstall command")}</div></details>
        <p class="xsmall ink-3">The installer verifies the server certificate and bundle checksum, writes the local safety policy${win ? html` (<span class="mono">C:\\ProgramData\\RizoBench\\etc\\policy.conf</span>)` : ""} and enrols. The host appears here after its first heartbeat.</p>`);
      onDone?.();
    } catch (er) { toast("Could not create enrolment command", {kind: "error", sub: er.message}); b.disabled = false; b.classList.remove("busy"); }
  };
  return dlg.result;
}

function editDialog(h, hosts, onSaved) {
  const sp = h.server_policy || {};
  const parents = hosts.filter(p => ["physical", "standalone"].includes(p.classification) && !p.parent_id && p.id !== h.id);
  const dlg = openDialog({title: `Edit ${h.display_name}`, sub: "Server-side limits can only narrow the host’s local policy, never widen it.",
    body: html`<form id="ed" class="form-grid">
      <label class="field"><span>Display name</span><input class="input" name="display_name" required maxlength="64" value="${h.display_name}"></label>
      <label class="field"><span>Classification</span><select class="select" name="classification">${join(Object.keys(CLASS_LABEL), c => html`<option value="${c}" ${h.classification === c ? "selected" : ""}>${CLASS_LABEL[c]}</option>`)}</select></label>
      <label class="field"><span>Site</span><input class="input" name="site" maxlength="40" value="${h.site}"></label>
      <label class="field"><span>Group</span><input class="input" name="group" maxlength="40" value="${h.group}"></label>
      <label class="field"><span>Runs on physical host</span><select class="select" name="parent_id"><option value="">— none —</option>${join(parents, p => html`<option value="${p.id}" ${h.parent_id === p.id ? "selected" : ""}>${p.display_name}</option>`)}</select></label>
      <label class="field"><span>Max worker threads <span class="ink-4">(blank = host policy)</span></span><input class="input" name="max_workers" type="number" min="1" max="4096" value="${sp.max_workers ?? ""}"></label>
      <label class="check"><input type="checkbox" name="allow_saturation" ${sp.allow_saturation !== false ? "checked" : ""}> <span>Allow all-core saturation (if the host also permits it)</span></label>
      <label class="check"><input type="checkbox" name="allow_storage" ${sp.allow_storage !== false ? "checked" : ""}> <span>Allow storage tests (if the host also permits them)</span></label>
      <label class="field"><span>Redfish endpoint key <span class="ink-4">(optional, from the server’s redfish.json)</span></span><input class="input" name="redfish_key" maxlength="40" pattern="[A-Za-z0-9_.\\-]*" value="${h.redfish_key || ""}"></label>
      <label class="field wide"><span>Notes</span><textarea class="input" name="notes" maxlength="1000" rows="3">${h.notes}</textarea></label></form>`,
    foot: html`<button class="btn ghost" data-cancel>Cancel</button><button class="btn primary" data-save>Save</button>`});
  dlg.foot.querySelector("[data-cancel]").onclick = () => dlg.close();
  dlg.foot.querySelector("[data-save]").onclick = async () => {
    const form = $("#ed", dlg.body); if (!form.reportValidity()) return;
    const f = new FormData(form);
    const body = {display_name: f.get("display_name").trim(), classification: f.get("classification"), site: f.get("site"), group: f.get("group"),
      parent_id: f.get("parent_id") ? Number(f.get("parent_id")) : null, notes: f.get("notes"), redfish_key: f.get("redfish_key") || "",
      max_workers: f.get("max_workers") ? Number(f.get("max_workers")) : null, allow_saturation: f.get("allow_saturation") === "on", allow_storage: f.get("allow_storage") === "on"};
    try { await api(`/hosts/${h.id}`, {method: "PUT", body}); dlg.close(); toast("Host updated", {kind: "info"}); onSaved(); }
    catch (er) { toast("Could not save", {kind: "error", sub: er.message}); }
  };
}

const ACTIONS = {
  disable: {label: "Disable", icon: "slash", confirm: h => `No new runs will be dispatched to ${h.display_name}. The agent stays enrolled and keeps reporting.`},
  enable: {label: "Enable", icon: "play"},
  rotate: {label: "Rotate credential", icon: "key", confirm: h => `A new credential is delivered to ${h.display_name} on its next request; the old one stops working as soon as the agent uses the new one.`},
  revoke: {label: "Revoke agent", icon: "shield", danger: true, confirm: h => `Invalidates the agent credential immediately. Any active run is cancelled and the agent stops itself. Benchmark history is kept; re-enrol with a new command.`},
  remove: {label: "Remove", icon: "trash", danger: true, method: "DELETE", path: h => `/hosts/${h.id}`, confirm: h => `Hides ${h.display_name} from the estate and revokes its credential. All of its runs remain in Results and can be restored with the host.`},
  restore: {label: "Restore", icon: "rerun"},
};

async function act(kind, h, after) {
  const a = ACTIONS[kind];
  if (a.confirm && !(await confirmDialog({title: `${a.label}: ${h.display_name}?`, body: a.confirm(h), confirm: a.label, danger: !!a.danger}))) return;
  try { await api(a.path ? a.path(h) : `/hosts/${h.id}/${kind}`, {method: a.method || "POST"}); toast(`${a.label}: done`, {kind: "info", sub: h.display_name}); after(); }
  catch (er) { toast(`${a.label} failed`, {kind: "error", sub: er.message}); }
}

function actionButtons(h) {
  const list = h.removed ? ["restore"] : [h.enabled ? "disable" : "enable", ...(h.uid && !h.revoked ? ["rotate", "revoke"] : []), "remove"];
  return html`${h.kind !== "legacy" && !h.removed ? html`<button class="btn" data-reenrol>${icon("terminal")}${h.uid ? "Re-enrol / reinstall" : "Enrolment command"}</button>` : ""}
    <button class="btn" data-edit>${icon("edit")}Edit</button>
    ${join(list, k => html`<button class="btn${ACTIONS[k].danger ? " danger" : ""}" data-act="${k}">${icon(ACTIONS[k].icon)}${ACTIONS[k].label}</button>`)}`;
}

export default {
  title: "Hosts",
  async mount(root, params, ctx) {
    const st = {q: "", filter: "all", group: true, removed: false, hosts: []};
    let stopPoll = () => {};
    const load = async () => { st.hosts = await ctx.api(`/hosts${st.removed ? "?include_removed=true" : ""}`); };

    const list = async () => {
      setHTML(root, skeleton());
      await load();
      setHTML(root, html`<div class="page hosts">
        ${pageHead({title: "Hosts", sub: "Every machine with a BenchLab agent. Agents only poll outbound over HTTPS; nothing runs until you start a run.",
          actions: html`<button class="btn primary" id="add">${icon("plus")}Add host</button>`})}
        <div class="toolbar"><label class="input-affix search"><span class="sr-only">Search hosts</span><span class="affix left">${icon("search")}</span><input class="input has-left" id="q" type="search" placeholder="Name, CPU, group, site…" value="${st.q}"></label>
          <div id="filters"></div>
          <label class="check"><input type="checkbox" id="grp" ${st.group ? "checked" : ""}> <span>Group by physical host</span></label>
          <label class="check"><input type="checkbox" id="rm" ${st.removed ? "checked" : ""}> <span>Show removed</span></label></div>
        <div id="host-list"></div></div>`);
      $("#add", root).onclick = () => addHostDialog({hosts: st.hosts, onDone: () => load().then(paint)});
      $("#q", root).addEventListener("input", debounce(e => { st.q = e.target.value.trim().toLowerCase(); paint(); }, 120));
      $("#grp", root).onchange = e => { st.group = e.target.checked; paint(); };
      $("#rm", root).onchange = async e => { st.removed = e.target.checked; await load(); paint(); };
      on($("#host-list", root), "click", "[data-href]", (e, row) => { if (!e.target.closest("a,button")) location.hash = row.dataset.href; });
      paint();
      stopPoll = ctx.every(async () => { if (document.hidden) return; try { await load(); paint(); } catch {} }, 15000);
    };

    const paint = () => {
      const match = h => !st.q || [h.display_name, h.name, h.group, h.site, h.summary?.cpu, h.classification].some(v => (v || "").toLowerCase().includes(st.q));
      const f = FILTERS.find(x => x.value === st.filter);
      const shown = st.hosts.filter(h => match(h) && (!f.test || f.test(h)));
      setHTML($("#filters", root), seg(FILTERS.map(x => ({value: x.value, label: x.label, count: st.hosts.filter(h => !x.test || x.test(h)).length})), st.filter, {label: "Filter hosts", name: "hf"}));
      bindSeg(root, "hf", v => { st.filter = v; paint(); });
      const box = $("#host-list", root);
      if (!st.hosts.length) {
        setHTML(box, empty({glyph: "server", title: "No hosts yet", body: "Add a host to get a one-line install command for its agent.", action: html`<button class="btn primary" data-add2>${icon("plus")}Add host</button>`}));
        box.querySelector("[data-add2]").onclick = () => $("#add", root).click();
        return;
      }
      let groups;
      if (st.group) {
        const byId = new Map(shown.map(h => [h.id, h]));
        const roots = shown.filter(h => !h.parent_id || !byId.has(h.parent_id));
        groups = roots.filter(r => !r.parent_id).map(r => ({head: r, rows: [r, ...shown.filter(g => g.parent_id === r.id)]}));
        const orphans = roots.filter(r => r.parent_id);
        if (orphans.length) groups.push({title: "Guests (physical host filtered out)", rows: orphans});
      } else groups = [{rows: shown}];
      setHTML(box, shown.length ? html`<div class="panel"><div class="table-wrap"><table class="table hosts-table"><thead><tr><th>Host</th><th>State</th><th class="col-hide-sm">Class</th><th class="col-hide-md">CPU</th><th class="num">Threads</th><th class="num col-hide-sm">Memory</th><th class="col-hide-md">Agent</th><th class="col-hide-sm">Last seen</th><th class="num col-hide-sm">Runs</th></tr></thead>
        ${join(groups, g => html`<tbody class="${g.rows.length > 1 && st.group ? "host-group" : ""}">${g.title ? html`<tr class="group-row"><td colspan="9" class="eyebrow">${g.title}</td></tr>` : ""}
          ${join(g.rows, h => html`<tr data-href="#/hosts/${h.id}" class="clickable${h.parent_id && st.group && g.head ? " guest" : ""}">
            <td><span class="lamp ${lamp(h.state)}"></span><a href="#/hosts/${h.id}"><b>${h.display_name}</b></a>
              ${h.group ? html` <span class="tag">${h.group}</span>` : ""}${h.duplicate_machine ? html` <span class="tag warn" title="Another enrolled record reports the same machine">duplicate?</span>` : ""}</td>
            <td>${status(h.state, {compact: true})}${h.active_run ? html` <a class="xsmall mono" href="#/runner/${h.active_run.id}">#${h.active_run.id}</a>` : ""}</td>
            <td class="col-hide-sm">${CLASS_LABEL[h.classification] || h.classification}${h.platform === "windows" ? html` <span class="tag">Windows</span>` : ""}</td><td class="truncate col-hide-md" title="${h.summary?.cpu || ""}">${h.summary?.cpu || "—"}</td>
            <td class="num mono">${h.summary?.threads ?? "—"}</td><td class="num mono col-hide-sm">${ram(h.summary)}</td>
            <td class="mono xsmall col-hide-md">${h.agent_version || (h.kind === "legacy" ? "local" : "—")}${outdated(h) ? html` <span class="tag warn">update</span>` : ""}</td>
            <td class="col-hide-sm" title="${fullWhen(h.last_seen)}">${h.last_seen ? ago(h.last_seen) : "never"}</td><td class="num mono col-hide-sm">${h.runs}</td></tr>`)}</tbody>`)}</table></div></div>`
        : empty({compact: true, glyph: "search", title: "No hosts match", body: "Clear the search or choose another filter."}));
    };

    const detail = async id => {
      setHTML(root, skeleton());
      const [h, all] = await Promise.all([ctx.api(`/hosts/${id}`), ctx.api("/hosts?include_removed=true")]);
      st.hosts = all;
      const s = h.summary || {}, pol = h.policy || {}, lim = h.limits || {};
      const parent = all.find(x => x.id === h.parent_id);
      setHTML(root, html`<div class="page host-detail">
        ${pageHead({title: h.display_name, crumbs: html`<a href="#/hosts">Hosts</a>`,
          sub: html`${status(h.state)} · ${CLASS_LABEL[h.classification] || h.classification}${parent ? html` on <a href="#/hosts/${parent.id}">${parent.display_name}</a>` : ""} · last seen ${h.last_seen ? ago(h.last_seen) : "never"}`,
          actions: html`${h.state === "idle" ? html`<a class="btn primary" href="#/runner/host:${h.id}">${icon("play", "fill")}Run on this host</a>` : ""}`})}
        ${h.rotation_pending ? html`<div class="callout info compact">${icon("key")}<div>A new credential (generation ${(h.credential_generation || 0) + 1}) is waiting to be collected by the agent.</div></div>` : ""}
        ${h.duplicate_machine ? html`<div class="callout warn compact">${icon("alert")}<div>Another active host record reports the same machine identity. Remove the stale one so its guests are not double-scheduled.</div></div>` : ""}
        ${h.removed ? html`<div class="callout warn compact">${icon("trash")}<div>Removed ${fullWhen(h.removed)}. Its ${plural(h.runs, "completed run")} remain in Results.</div></div>` : ""}
        <div class="toolbar actions-row">${actionButtons(h)}</div>
        <div class="grid cols-main-side">
          <div class="stack">
            <section class="panel"><div class="panel-head"><h3>${icon("server")}System</h3><a class="btn ghost sm" href="#/hardware/${h.id}">Full inventory${icon("external")}</a></div><div class="panel-body">
              ${kv([["CPU", s.cpu || "—"], ["Logical CPUs", s.threads ?? "—"], ["Physical cores", s.physical_cores ?? "—"], ["Sockets / NUMA nodes", `${s.sockets ?? "—"} / ${s.numa_nodes ?? "—"}`],
                ["Memory", ram(s)], ["Last-level cache", llc(s)], ["Virtualisation", s.virt || (s.container ? `container (${s.container})` : "none detected")],
                ["OS / kernel", `${s.os || "—"} · ${s.kernel || "—"}`], ["Inventory collected", h.inventory_at ? `${fullWhen(h.inventory_at)} (${ago(h.inventory_at)})` : "—"]])}</div></section>
            <section class="panel"><div class="panel-head"><h3>${icon("list")}Recent runs</h3></div>
              ${(h.recent_runs || []).length ? html`<table class="table"><thead><tr><th>Run</th><th>Profile</th><th>Status</th><th>Created</th></tr></thead><tbody>
                ${join(h.recent_runs, r => html`<tr><td><a class="mono" href="#/results/${r.id}">#${r.id}</a> ${r.label || ""}</td><td>${r.profile}</td><td>${status(r.status, {compact: true})}</td><td>${when(r.created)}</td></tr>`)}</tbody></table>`
                : html`<div class="panel-body">${empty({compact: true, glyph: "flask", title: "No runs on this host yet"})}</div>`}</section>
            <section class="panel"><div class="panel-head"><h3>${icon("activity")}Configuration changes</h3><span class="tag mono">${(h.changes || []).length}</span></div><div class="panel-body">
              ${(h.changes || []).length ? html`<ul class="change-list">${join(h.changes, c => html`<li><span class="xsmall ink-3">${when(c.at)}</span> ${join(Object.entries(c.diff || {}), ([k, v]) => html`<span class="chg"><b>${k}</b> <span class="mono ink-3">${String(v?.from ?? "—")}</span> → <span class="mono">${String(v?.to ?? "—")}</span></span>`, " · ")}</li>`)}</ul>`
                : html`<p class="xsmall ink-3">No hardware or OS changes recorded since enrolment. Changes in CPU, memory, kernel or topology are logged here and make earlier results non-comparable.</p>`}</div></section>
          </div>
          <aside class="stack">
            <section class="panel"><div class="panel-head"><h3>${icon("shield")}Effective limits</h3></div><div class="panel-body">
              ${kv([["Max worker threads", lim.max_workers ?? "—"], ["All-core saturation", lim.allow_saturation ? "permitted" : "not permitted"], ["Categories", (lim.categories || []).join(", ") || "—"], ["Storage tests", (lim.categories || []).includes("storage") ? "permitted" : "not permitted"],
                ["Max storage file", lim.max_storage_mb ? `${lim.max_storage_mb} MB` : "—"], ["Max memory set", lim.max_mem_mb ? `${lim.max_mem_mb} MB` : "—"], ["Max job length", lim.max_job_seconds ? `${Math.round(lim.max_job_seconds / 60)} min` : "—"]])}
              <p class="xsmall ink-3">The narrower of the host’s local <span class="mono">policy.conf</span> and the server settings. The agent re-checks every job against its local policy.</p></div></section>
            <section class="panel"><div class="panel-head"><h3>${icon("key")}Agent</h3></div><div class="panel-body">
              ${kv([["Agent version", h.agent_version ? `${h.agent_version}${outdated(h) ? ` (current ${h.agent_current})` : ""}` : "—"], ["Enrolled", h.enrolled ? fullWhen(h.enrolled) : "—"],
                ["Credential generation", h.credential_generation ?? "—"], ["Local classification", pol.classification || "—"], ["Production policy", pol.production ? "yes" : "no"],
                ["Scratch", pol.scratch ? Object.values(pol.scratch).join(", ") : "—"], ["Revoked", h.revoked ? fullWhen(h.revoked) : "no"]])}</div></section>
            ${(h.guests || []).length ? html`<section class="panel"><div class="panel-head"><h3>${icon("layers")}Guests</h3></div><div class="panel-body"><ul class="plain">${join(h.guests, g => html`<li><a href="#/hosts/${g.id}">${g.name}</a> <span class="xsmall ink-3">${CLASS_LABEL[g.classification] || ""}</span></li>`)}</ul></div></section>` : ""}
            ${h.notes ? html`<section class="panel"><div class="panel-head"><h3>Notes</h3></div><div class="panel-body"><p class="pre-wrap">${h.notes}</p></div></section>` : ""}
          </aside></div></div>`);
      const again = () => detail(id);
      $("[data-edit]", root).onclick = () => editDialog(h, all, again);
      $("[data-reenrol]", root)?.addEventListener("click", () => addHostDialog({hosts: all, host: h, onDone: again}));
      on($(".host-detail", root), "click", "[data-act]", (e, b) => act(b.dataset.act, h, b.dataset.act === "remove" ? () => { location.hash = "#/hosts"; } : again));
    };

    const show = p => { stopPoll(); const id = Number((p || "").split("/")[0]); return id ? detail(id) : list(); };
    await show(params);
    return {update: p => show(p)};
  },
};
