// Results: searchable, filterable, sortable, groupable run history with a detail view (split pane on wide screens),
// per-test raw metrics, methodology, recorded commands and tool versions, comparison shortcuts and CSV export.
import {html, join, setHTML, on, $, $$, debounce, download, csv} from "../lib/dom.js";
import {api} from "../lib/api.js";
import {activity} from "../lib/store.js";
import {metricValue, duration, when, ago, date, plural, fullWhen, num} from "../lib/format.js";
import {ALL_CATS as CATS, GPU_PARAM_LABEL, HEADLINES, TERMINAL, ACTIVE, COMPLETE, STATUS_LABEL, PARAM_LABEL, fmtParam, valueOf, compat, delta, runDuration, testsDone} from "../lib/metrics.js";
import {localTransition, reduced} from "../lib/motion.js";
import {icon} from "../ui/icons.js";
import {status, pageHead, deltaTag, skeleton, empty, kv, bindSeg} from "../ui/components.js";
import {confirmDialog} from "../ui/dialog.js";
import {toast} from "../ui/toast.js";
import {trackHTML} from "./overview.js";

const MAX_CMP = 8;
const FILTERS = [
  {value: "all", label: "All"}, {value: "complete", label: "Completed"},
  {value: "issues", label: "Issues"}, {value: "active", label: "Active"},
];
const match = (r, f) => f === "all" || (f === "complete" ? COMPLETE.includes(r.status) : f === "active" ? ACTIVE.includes(r.status)
  : ["partial", "failed", "cancelled", "interrupted"].includes(r.status));
const SORTS = {
  newest: {label: "Newest first", fn: (a, b) => b.id - a.id},
  oldest: {label: "Oldest first", fn: (a, b) => a.id - b.id},
  cpu_multi: {label: "CPU multi-thread", metric: HEADLINES[1]},
  cpu_single: {label: "CPU single-thread", metric: HEADLINES[0]},
  mem_bw: {label: "Memory bandwidth", metric: HEADLINES[2]},
  sto_iops: {label: "Storage 4K IOPS", metric: HEADLINES[3]},
  duration: {label: "Duration", fn: (a, b) => (runDuration(b) ?? -1) - (runDuration(a) ?? -1)},
};
const selected = new Set();   // survives navigation within the session, like the original UI

export default {
  title: "Results",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    let runs = await ctx.api("/runs?limit=500");
    const st = {q: "", filter: "all", profile: "", host: "", sort: "newest", group: "none", openId: /^\d+$/.test(params) ? Number(params) : null, detail: null};
    for (const id of [...selected]) if (!runs.some(r => r.id === id)) selected.delete(id);

    setHTML(root, html`<div class="page results">
      ${pageHead({title: "Results", sub: html`<span id="res-sub"></span>`,
        actions: html`<button class="btn" id="export" data-tip="Every metric of the shown runs, one row per metric">${icon("download")}CSV</button><button class="btn" id="export-json">${icon("download")}JSON</button><a class="btn primary" href="#/runner">${icon("play", "fill")}New run</a>`})}
      <div class="toolbar res-toolbar" role="search">
        <div class="input-affix search"><span class="affix left">${icon("search")}</span><input class="input has-left" id="q" type="search" placeholder="Search runs, labels, profiles, #id" aria-label="Search runs"></div>
        <div class="seg" role="group" aria-label="Status filter" data-seg="filter"><span class="seg-thumb"></span>${join(FILTERS, f => html`<button type="button" data-value="${f.value}" aria-pressed="${f.value === "all"}">${f.label} <span class="count" data-count="${f.value}"></span></button>`)}</div>
        <label class="select-wrap"><span class="sr-only">Host</span><select class="select" id="host"></select></label>
        <label class="select-wrap"><span class="sr-only">Profile</span><select class="select" id="profile"></select></label>
        <label class="select-wrap"><span class="sr-only">Sort</span><select class="select" id="sort">${join(Object.entries(SORTS), ([k, s]) => html`<option value="${k}">${s.label}</option>`)}</select></label>
        <label class="select-wrap"><span class="sr-only">Group</span><select class="select" id="group"><option value="none">No grouping</option><option value="host">Group by host</option><option value="profile">Group by profile</option><option value="day">Group by day</option><option value="status">Group by status</option></select></label>
      </div>
      <div class="res-layout" id="layout">
        <div class="res-list panel" id="list"></div>
        <div class="res-detail" id="detail" aria-live="polite"></div>
      </div>
      <div class="cmpbar" id="cmpbar" hidden></div></div>`);

    const profiles = [...new Set(runs.map(r => r.profile).filter(Boolean))].sort();
    setHTML($("#profile", root), html`<option value="">All profiles</option>${join(profiles, p => html`<option>${p}</option>`)}`);
    const hostNames = [...new Set(runs.map(r => r.host).filter(Boolean))].sort();
    setHTML($("#host", root), html`<option value="">All hosts</option>${join(hostNames, h => html`<option>${h}</option>`)}`);
    const segCtl = bindSeg(root, "filter", v => { st.filter = v; paintList(); });

    /* ------------------------------------------------------------ list */
    const visible = () => {
      const q = st.q.trim().toLowerCase();
      let list = runs.filter(r => match(r, st.filter) && (!st.profile || r.profile === st.profile) && (!st.host || r.host === st.host) &&
        (!q || `#${r.id} ${r.label} ${r.profile} ${r.status} ${STATUS_LABEL[r.status] || ""} ${r.host || ""}`.toLowerCase().includes(q.replace(/^#?(\d+)$/, "#$1"))));
      const s = SORTS[st.sort];
      if (s.metric) list = list.slice().sort((a, b) => (valueOf(b, s.metric) ?? -Infinity) - (valueOf(a, s.metric) ?? -Infinity));
      else list = list.slice().sort(s.fn);
      return list;
    };
    const groupKey = r => st.group === "host" ? r.host || "unknown host" : st.group === "profile" ? r.profile || "custom" : st.group === "status" ? STATUS_LABEL[r.status] || r.status : st.group === "day" ? date(r.finished || r.created) : "";
    const row = r => {
      const m = HEADLINES.map(h => valueOf(r, h));
      return html`<tr class="clickable" data-id="${r.id}" aria-selected="${r.id === st.openId}" tabindex="0">
        <td class="cell-check"><label class="check" title="Select for comparison"><input type="checkbox" data-sel="${r.id}" ${selected.has(r.id) ? "checked" : ""} ${COMPLETE.includes(r.status) ? "" : "disabled"} aria-label="Select run ${r.id} for comparison"></label></td>
        <td class="cell-run"><span class="mono">#${r.id}</span> <span class="run-name">${r.label || ""}</span><div class="sub">${r.host ? html`<span class="host-name">${r.host}</span>${r.host_removed ? html` <span class="ink-4">(removed)</span>` : ""} · ` : ""}${r.profile}${r.source && r.source !== "local" ? html` · <span class="basis submitted">${r.source}</span>` : ""}</div></td>
        <td>${status(r.status)}</td>
        <td class="num col-m">${m[1] != null ? metricValue(m[1], "events/s") : html`<span class="ink-4">—</span>`}</td>
        <td class="num col-m col-hide-md">${m[0] != null ? metricValue(m[0], "events/s") : html`<span class="ink-4">—</span>`}</td>
        <td class="num col-m col-hide-md">${m[2] != null ? metricValue(m[2], "MiB/s") : html`<span class="ink-4">—</span>`}</td>
        <td class="num col-m col-hide-sm">${m[3] != null ? metricValue(m[3], "IOPS") : html`<span class="ink-4">—</span>`}</td>
        <td class="col-hide-sm"><div class="tests-cell">${trackHTML(r, true)}<span class="mono xsmall ink-3">${testsDone(r)}/${r.tests.length}</span></div></td>
        <td class="num mono col-hide-sm">${runDuration(r) != null ? duration(runDuration(r)) : r.status === "running" ? "running" : "—"}</td>
        <td class="col-when"><span title="${fullWhen(r.finished || r.created)}">${ago(r.finished || r.created)}</span></td></tr>`;
    };
    const paintList = () => {
      const list = visible(), all = runs.length;
      for (const f of FILTERS) { const n = runs.filter(r => match(r, f.value)).length; const c = root.querySelector(`[data-count="${f.value}"]`); if (c) c.textContent = n; }
      setHTML($("#res-sub", root), html`${plural(all, "run")} stored · ${runs.filter(r => COMPLETE.includes(r.status)).length} completed${list.length !== all ? html` · <b>${list.length}</b> shown` : ""}`);
      if (!all) {
        setHTML($("#list", root), empty({title: "No runs yet", body: "Results appear here as soon as a benchmark finishes. A quick run takes about two minutes.", action: html`<a class="btn primary" href="#/runner/profile:quick">${icon("play", "fill")}Start a quick run</a>`}));
        return;
      }
      let body;
      if (!list.length) body = html`<tr><td colspan="10">${empty({compact: true, glyph: "search", title: "No runs match", body: "Try a different search or filter.", action: html`<button class="btn sm" data-clear>Clear filters</button>`})}</td></tr>`;
      else if (st.group === "none") body = join(list, row);
      else {
        const groups = new Map(); list.forEach(r => { const k = groupKey(r); if (!groups.has(k)) groups.set(k, []); groups.get(k).push(r); });
        body = join([...groups], ([k, rs]) => html`<tr class="group"><td colspan="10"><span>${k}</span> <span class="ink-3 mono">${rs.length}</span></td></tr>${join(rs, row)}`);
      }
      setHTML($("#list", root), html`<div class="table-wrap"><table class="table res-table"><caption class="sr-only">Benchmark runs</caption><thead><tr>
        <th class="cell-check"><span class="sr-only">Select</span></th><th>Run</th><th>Status</th>
        <th class="num col-m" title="sysbench cpu, all threads">CPU multi <span class="unit">ev/s</span></th><th class="num col-m col-hide-md">CPU single <span class="unit">ev/s</span></th>
        <th class="num col-m col-hide-md">Mem read <span class="unit">MiB/s</span></th><th class="num col-m col-hide-sm">4K read <span class="unit">IOPS</span></th>
        <th class="col-hide-sm">Tests</th><th class="num col-hide-sm">Duration</th><th>Finished</th></tr></thead><tbody>${body}</tbody></table></div>`);
    };
    const paintBar = () => {
      const bar = $("#cmpbar", root), ids = [...selected].sort((a, b) => a - b);
      bar.hidden = !ids.length;
      if (!ids.length) return;
      setHTML(bar, html`<div class="cb-inner"><span class="cb-count"><b class="mono">${ids.length}</b> selected</span>
        <span class="cb-chips">${join(ids, id => html`<span class="chip mono">#${id}<button type="button" data-unsel="${id}" aria-label="Remove run ${id} from selection">${icon("x")}</button></span>`)}</span>
        <span class="grow"></span><button class="btn ghost sm" data-clearsel>Clear</button>
        <a class="btn primary sm${ids.length < 2 ? " disabled" : ""}" id="cmp" href="${ids.length >= 2 ? `#/compare/${ids.join(",")}` : "#/results"}" aria-disabled="${ids.length < 2}">${icon("compare")}Compare ${ids.length >= 2 ? ids.length : ""} runs</a>
        <a class="btn sm${ids.length < 2 ? " disabled" : ""}" href="${ids.length >= 2 ? `#/cpu/${ids.join(",")}` : "#/results"}" aria-disabled="${ids.length < 2}">${icon("scaling")}Scaling</a></div>`);
    };

    on($("#list", root), "click", "[data-sel]", (e, cb) => {
      e.stopPropagation();
      const id = Number(cb.dataset.sel);
      if (cb.checked) { if (selected.size >= MAX_CMP) { cb.checked = false; toast(`Compare up to ${MAX_CMP} runs at once`, {kind: "info"}); return; } selected.add(id); }
      else selected.delete(id);
      paintBar();
    });
    on($("#list", root), "click", ".cell-check", e => e.stopPropagation());
    on($("#list", root), "click", "tr.clickable", (e, tr) => openRun(Number(tr.dataset.id)));
    on($("#list", root), "keydown", "tr.clickable", (e, tr) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openRun(Number(tr.dataset.id)); }
      else if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); const rows = $$("tr.clickable", root), i = rows.indexOf(tr); rows[Math.max(0, Math.min(rows.length - 1, i + (e.key === "ArrowDown" ? 1 : -1)))]?.focus(); }
    });
    on($("#list", root), "click", "[data-clear]", () => { st.q = ""; $("#q", root).value = ""; st.profile = ""; $("#profile", root).value = ""; st.host = ""; $("#host", root).value = ""; st.filter = "all"; segCtl?.set("all"); paintList(); });
    on($("#cmpbar", root), "click", "[data-unsel]", (e, b) => { selected.delete(Number(b.dataset.unsel)); paintBar(); const cb = root.querySelector(`[data-sel="${b.dataset.unsel}"]`); if (cb) cb.checked = false; });
    on($("#cmpbar", root), "click", "[data-clearsel]", () => { selected.clear(); paintBar(); $$("[data-sel]", root).forEach(c => { c.checked = false; }); });
    on($("#cmpbar", root), "click", "a[aria-disabled=true]", e => e.preventDefault());
    $("#q", root).addEventListener("input", debounce(e => { st.q = e.target.value; paintList(); }, 120));
    $("#profile", root).addEventListener("change", e => { st.profile = e.target.value; paintList(); });
    $("#host", root).addEventListener("change", e => { st.host = e.target.value; paintList(); });
    $("#sort", root).addEventListener("change", e => { st.sort = e.target.value; paintList(); });
    $("#group", root).addEventListener("change", e => { st.group = e.target.value; paintList(); });
    // Server-side export: every metric with units, direction, host, configuration and tool versions; CSV cells are
    // neutralised against spreadsheet formula injection on the server.
    const exportRuns = fmt => {
      const ids = visible().filter(r => COMPLETE.includes(r.status)).map(r => r.id).slice(0, 500);
      if (!ids.length) { toast("Nothing to export", {kind: "info", sub: "Only completed or partial runs are exported."}); return; }
      const a = document.createElement("a");
      a.href = `/api/export?ids=${ids.join(",")}&format=${fmt}`; a.download = `benchlab-runs-${new Date().toISOString().slice(0, 10)}.${fmt}`;
      document.body.appendChild(a); a.click(); a.remove();
      toast(`Exporting ${plural(ids.length, "run")} as ${fmt.toUpperCase()}`, {kind: "info"});
    };
    $("#export", root).addEventListener("click", () => exportRuns("csv"));
    $("#export-json", root).addEventListener("click", () => exportRuns("json"));

    /* ------------------------------------------------------------ detail */
    const openRun = id => {
      if (st.openId === id && st.detail) return;
      history.replaceState(null, "", `#/results/${id}`);
      st.openId = id; loadDetail(true);
    };
    const closeRun = () => {
      const id = st.openId;
      st.openId = null; st.detail = null; history.replaceState(null, "", "#/results");
      localTransition(() => { $("#layout", root).classList.remove("has-detail"); setHTML($("#detail", root), ""); }, $("#layout", root));
      $$("tr.clickable", root).forEach(tr => tr.setAttribute("aria-selected", "false"));
      root.querySelector(`tr[data-id="${id}"]`)?.focus();
    };
    const loadDetail = async (animate) => {
      const id = st.openId, box = $("#detail", root);
      $("#layout", root).classList.add("has-detail");
      $$("tr.clickable", root).forEach(tr => tr.setAttribute("aria-selected", String(Number(tr.dataset.id) === id)));
      if (animate) setHTML(box, html`<div class="panel detail-panel"><div class="panel-body">${skeleton("table")}</div></div>`);
      try {
        const r = await ctx.api(`/runs/${id}`);
        if (st.openId !== id) return;
        st.detail = r;
        const paint = () => setHTML(box, detailHTML(r, runs));
        animate ? localTransition(paint, box) : paint();
        if (animate) { if (matchMedia("(max-width: 1499px)").matches) box.scrollIntoView({behavior: reduced() ? "auto" : "smooth", block: "start"}); box.querySelector(".detail-panel")?.focus({preventScroll: true}); }
      } catch (e) {
        if (e.name === "AbortError") return;
        setHTML(box, html`<div class="panel detail-panel"><div class="panel-body">${e.status === 404 ? empty({compact: true, glyph: "search", title: `Run #${id} doesn’t exist`, body: "It may have been deleted."}) : html`<div class="callout crit">${icon("alert")}<div>${e.message}</div></div>`}</div></div>`);
      }
    };
    on($("#detail", root), "click", "[data-close-detail]", closeRun);
    on($("#detail", root), "click", "[data-del]", async (e, b) => {
      const id = Number(b.dataset.del);
      if (!await confirmDialog({title: `Delete run #${id}?`, danger: true, confirm: "Delete run", body: "Its results, recorded commands and metrics are removed permanently. Candidates linked to it lose their performance figures. This can’t be undone."})) return;
      try {
        await api(`/runs/${id}`, {method: "DELETE"});
        selected.delete(id); runs = runs.filter(r => r.id !== id);
        toast(`Run #${id} deleted`, {kind: "info"});
        closeRun(); paintList(); paintBar();
      } catch (er) { toast("Delete failed", {kind: "error", sub: er.message}); }
    });
    on($("#detail", root), "click", "[data-cancel]", async (e, b) => {
      const id = Number(b.dataset.cancel);
      if (!await confirmDialog({title: `Cancel run #${id}?`, danger: true, confirm: "Cancel run", cancel: "Keep running", body: "The current tool process group is terminated and its scratch files removed. Finished tests keep their results."})) return;
      try { const res = await api(`/runs/${id}/cancel`, {method: "POST"}); toast(res.status === "cancelling" ? `Cancelling run #${id}…` : `Run #${id} cancelled`, {kind: "info"}); activity.refresh(); }
      catch (er) { toast("Cancel failed", {kind: "error", sub: er.message}); }
    });
    on($("#detail", root), "click", "[data-rerun]", async (e, b) => {
      const r = st.detail; if (!r) return;
      b.classList.add("busy");
      try {
        const n = await api("/runs", {method: "POST", body: {profile: r.profile, label: r.label, overrides: r.config, host_ids: [r.host_id], confirm_saturation: !!r.confirm_saturation, confirm_production: !!r.confirm_production}});
        toast(`Run #${n.id} queued`, {sub: `Same configuration as #${r.id}`, action: {label: "Watch", onClick: () => { location.hash = `#/runner/${n.id}`; }}});
        activity.refresh();
      } catch (er) { toast("Couldn’t queue the run", {kind: "error", sub: er.message}); }
      finally { b.classList.remove("busy"); }
    });
    on($("#detail", root), "click", "[data-copy]", async (e, b) => {
      try { await navigator.clipboard.writeText(b.dataset.copy); toast("Command copied", {kind: "info"}); }
      catch { toast("Copy isn’t available here", {kind: "error", sub: "Select the text and copy it manually."}); }
    });
    on($("#detail", root), "keydown", ".detail-panel", e => { if (e.key === "Escape") closeRun(); });
    on($("#detail", root), "click", "[data-open-run]", (e, b) => { e.preventDefault(); openRun(Number(b.dataset.openRun)); });
    on($("#detail", root), "click", "[data-jump]", (e, b) => {
      const sec = $(`#dp-${b.dataset.jump}`, root);
      if (!sec) return;
      if (sec.tagName === "DETAILS") sec.open = true;
      sec.scrollIntoView({behavior: reduced() ? "auto" : "smooth", block: "start"});
    });
    on($("#detail", root), "click", "[data-fold]", (e, b) => { const open = b.dataset.fold === "open"; $$(".dp-cat", root).forEach(d => { d.open = open; }); });
    on($("#detail", root), "submit", "[data-mem-form]", async (e, f) => {
      e.preventDefault();
      const d = new FormData(f), n = k => d.get(k) ? Number(d.get(k)) : null;
      const body = {dimms: d.get("dimms") || "", channels: n("channels"), mt_s: n("mt_s"), notes: d.get("notes") || "", source: "owner", clear: e.submitter?.value === "clear"};
      try { await api(`/runs/${f.dataset.memForm}/annotation`, {method: "PUT", body}); toast(body.clear ? "Memory configuration removed" : "Memory configuration saved", {kind: "info", sub: "Annotation only: measured values are unchanged"}); loadDetail(false); }
      catch (er) { toast("Couldn’t save the memory configuration", {kind: "error", sub: er.message}); }
    });
    on($("#detail", root), "submit", "[data-power-form]", async (e, f) => {
      e.preventDefault();
      const d = new FormData(f), body = {load_w: Number(d.get("load_w")), notes: d.get("notes") || ""};
      if (d.get("idle_w")) body.idle_w = Number(d.get("idle_w"));
      try { await api(`/runs/${f.dataset.powerForm}/power`, {method: "PUT", body}); toast("Power reading saved", {kind: "info", sub: "Basis: measured (wall meter)"}); loadDetail(false); }
      catch (er) { toast("Couldn’t save the reading", {kind: "error", sub: er.message}); }
    });

    /* ------------------------------------------------------------ live refresh */
    ctx.onActivity(async (cur, prev) => {
      const changed = JSON.stringify([cur.running.map(r => [r.id, r.tests.map(t => t.status)]), cur.queued.map(r => r.id), cur.latest_terminal, cur.total_runs])
        !== JSON.stringify(prev ? [prev.running.map(r => [r.id, r.tests.map(t => t.status)]), prev.queued.map(r => r.id), prev.latest_terminal, prev.total_runs] : null);
      if (!prev || !changed) return;
      try { runs = await ctx.api("/runs?limit=500"); } catch { return; }
      paintList();
      if (st.openId && st.detail && (ACTIVE.includes(st.detail.status) || !runs.some(r => r.id === st.openId))) loadDetail(false);
    });

    paintList(); paintBar();
    if (st.openId) loadDetail(true);
    return {update(p) { const id = /^\d+$/.test(p) ? Number(p) : null; if (id && id !== st.openId) { st.openId = id; loadDetail(true); } else if (!id && st.openId) closeRun(); }};
  },
};

const iso = ts => ts ? new Date(ts * 1000).toISOString() : "";

/* ------------------------------------------------------------------ detail rendering */
function detailHTML(r, runs) {
  const active = ACTIVE.includes(r.status);
  const earlier = runs.filter(x => x.id < r.id && COMPLETE.includes(x.status)).sort((a, b) => b.id - a.id);
  const heads = HEADLINES.map(def => {
    const v = valueOf(r, def);
    if (v == null) return null;
    const prev = earlier.find(x => valueOf(x, def) != null && compat(x, r, def).ok);
    return {def, v, prev, d: prev ? delta(valueOf(prev, def), v, def.hib) : null};
  }).filter(Boolean);
  const cats = Object.keys(CATS).map(c => ({c, tests: r.tests.filter(t => t.category === c)})).filter(x => x.tests.length);
  const tv = r.env?.tool_versions || {};
  const prevAny = earlier[0];
  // Same-host neighbours for quick navigation through a machine's history (completed and partial runs only).
  const sameHost = runs.filter(x => x.host_id === r.host_id && COMPLETE.includes(x.status)).sort((a, b) => a.id - b.id);
  const prevHost = [...sameHost].reverse().find(x => x.id < r.id), nextHost = sameHost.find(x => x.id > r.id);
  const snap = r.snapshot?.summary || {};
  const thr = r.config?.max_threads, logical = snap.threads;
  const jumps = [...cats.map(x => [x.c, CATS[x.c].label]), ...(r.tests.some(t => t.category === "memory") ? [["memcfg", "Memory config"]] : []), ["power", "Power"], ["method", "Method"]];
  return html`<article class="panel detail-panel reveal" tabindex="-1" aria-label="Run ${r.id} details">
    <div class="dp-head">
      <div class="grow"><div class="row" style="gap:var(--sp-3)">${status(r.status)}${r.source && r.source !== "local" ? html`<span class="basis submitted">${r.source}</span>` : ""}</div>
        <h2>Run <span class="mono">#${r.id}</span>${r.label ? html` <span class="lh-label">${r.label}</span>` : ""}</h2>
        <div class="meta">${r.profile} · ${r.host || "local"} · ${r.started ? fullWhen(r.started) : `queued ${fullWhen(r.created)}`}${runDuration(r) != null ? ` · ${duration(runDuration(r))}` : ""} · ${testsDone(r)}/${r.tests.length} tests${thr ? ` · ${thr}${logical ? ` of ${logical}` : ""} threads` : ""}</div>
        ${snap.cpu ? html`<div class="meta xsmall">${snap.cpu}${snap.sockets ? ` · ${snap.sockets} socket${snap.sockets > 1 ? "s" : ""}` : ""}${snap.physical_cores ? ` · ${snap.physical_cores} cores` : ""}${snap.ram_kib ? ` · ${num(snap.ram_kib / 1048576, 0)} GiB` : ""}</div>` : ""}</div>
      <button class="btn ghost icon sm dp-close" data-close-detail aria-label="Close run details">${icon("x")}</button></div>
    <nav class="dp-nav" aria-label="Run navigation">
      <button class="btn ghost sm dp-back" data-close-detail>${icon("arrow-left")}All runs</button>
      ${prevHost ? html`<a class="btn ghost sm" href="#/results/${prevHost.id}" data-open-run="${prevHost.id}" title="Previous run on ${r.host}">${icon("chev-left")}#${prevHost.id}</a>` : ""}
      ${nextHost ? html`<a class="btn ghost sm" href="#/results/${nextHost.id}" data-open-run="${nextHost.id}" title="Next run on ${r.host}">#${nextHost.id}${icon("chev-right")}</a>` : ""}
      <span class="xsmall ink-3">${sameHost.length > 1 ? `${sameHost.findIndex(x => x.id === r.id) + 1 || "–"} of ${sameHost.length} on this host` : ""}</span></nav>
    <div class="dp-actions">
      ${active ? html`<a class="btn primary sm" href="#/runner/${r.id}">${icon("activity")}Watch live</a><button class="btn danger sm" data-cancel="${r.id}">${icon("stop")}Cancel</button>` : ""}
      ${!active && prevHost ? html`<a class="btn sm" href="#/compare/${prevHost.id},${r.id}">${icon("compare")}Compare with #${prevHost.id}</a>` : !active && prevAny ? html`<a class="btn sm" href="#/compare/${prevAny.id},${r.id}">${icon("compare")}Compare with #${prevAny.id}</a>` : ""}
      ${!active && r.source !== "browser" ? html`<button class="btn sm" data-rerun>${icon("rerun")}Run again</button>` : ""}
      ${r.source === "browser" ? html`<a class="btn sm" href="#/gpu">${icon("activity")}Measure again on the GPU page</a>` : ""}
      <a class="btn ghost sm" href="/api/runs/${r.id}" target="_blank" rel="noopener">${icon("external")}JSON</a>
      <span class="grow"></span>
      ${TERMINAL.includes(r.status) ? html`<button class="btn ghost danger sm" data-del="${r.id}">${icon("trash")}Delete</button>` : ""}</div>
    ${r.error ? html`<div class="callout crit dp-pad">${icon("alert")}<div><strong>Run error</strong><div class="mono xsmall">${r.error}</div></div></div>` : ""}
    ${heads.length ? html`<div class="dp-heads">${join(heads, h => html`<div class="dp-h"><span class="xsmall ink-2">${h.def.long}</span>
      <span class="dp-v"><b class="mono">${metricValue(h.v, h.def.unit)}</b><span class="unit">${h.def.unit}</span></span>
      ${h.prev ? deltaTag(h.d, {vs: `#${h.prev.id}`}) : html`<span class="xsmall ink-3">no comparable earlier run</span>`}</div>`)}</div>` : ""}
    <div class="dp-jump" role="navigation" aria-label="Jump to section">${join(jumps, ([k, l]) => html`<button type="button" class="chip" data-jump="${k}">${l}</button>`)}
      <span class="grow"></span><button type="button" class="linkbtn xsmall" data-fold="close">Collapse all</button><button type="button" class="linkbtn xsmall" data-fold="open">Expand all</button></div>
    <div class="dp-body">
      ${join(cats, x => html`<details class="dp-cat" id="dp-${x.c}" open><summary class="dp-cat-h">${icon("chev-right", "chev")}${icon(CATS[x.c].icon)}${CATS[x.c].label}<span class="ink-3 mono xsmall">${x.tests.filter(t => t.status === "done").length}/${x.tests.length}</span></summary>
        ${join(x.tests, t => testBlock(t, r.assessment))}</details>`)}
      ${memorySection(r)}
      ${powerSection(r)}
      <details class="dp-cat" id="dp-method"><summary class="dp-cat-h">${icon("chev-right", "chev")}${icon("flask")}Method &amp; environment</summary>
        <div class="dp-env">
          <div>${kv([["Profile", r.profile], ...(r.source === "browser" ? [["Sample duration", `${r.config.duration} s`], ["GPU preference", r.config.power_preference || "default"]]
              : Object.keys(PARAM_LABEL).map(k => [PARAM_LABEL[k], fmtParam(k, r.config[k])])),
            ...(r.tests.some(t => t.category === "gpu") ? [[GPU_PARAM_LABEL.gpu_device, fmtParam("gpu_device", r.config.gpu_device)]] : []), ["Host", r.host || "—"], ["Source", r.source || "local"],
            ["Created", fullWhen(r.created)], ["Started", fullWhen(r.started)], ["Finished", fullWhen(r.finished)]])}</div>
          <div>${kv([...Object.entries(tv).map(([k, v]) => [k, html`<span class="mono xsmall">${v}</span>`]),
            r.env?.loadavg ? ["Load at start", html`<span class="mono">${r.env.loadavg.map(v => num(v, 2)).join(" · ")}</span>`, "1, 5 and 15 minute averages before the first test"] : null,
            r.env?.mem_available_kib ? ["Memory available", `${num(r.env.mem_available_kib / 1048576, 1)} GiB`] : null,
            r.env?.agent_version ? ["Agent", html`<span class="mono">${r.env.agent_version}</span>`] : null,
            r.env?.benchlab_version ? ["BenchLab", r.env.benchlab_version] : null,
            ...browserRows(r.env?.browser)])}</div></div></details>
    </div></article>`;
}

/** What a browser-measured run drew with: reported by the page, with the software verdict recomputed by the server. */
function browserRows(b) {
  if (!b) return [];
  const gl = b.webgl || {}, wg = b.webgpu || {};
  return [["Reported by", "the browser (not an agent)"], ["Browser", `${b.browser || "—"}${b.os ? ` on ${b.os}` : ""}`],
    ["WebGL renderer", html`<span class="mono xsmall">${gl.renderer || "—"}</span>`, gl.masked ? "the browser hides the real renderer name" : ""],
    ["WebGL", html`<span class="mono xsmall">${gl.version || "not available"}</span>`],
    ["Rendering", b.software_rendering ? html`<span class="tag warn">software</span> ${b.software_reason}` : "hardware accelerated"],
    ["WebGPU", wg.available ? html`<span class="mono xsmall">${[wg.vendor, wg.architecture, wg.device, wg.description].filter(Boolean).join(" · ") || "adapter"}</span>${wg.software ? html` <span class="tag warn">software</span>` : ""}` : (wg.reason || "not available")],
    b.screen?.width ? ["Screen", `${b.screen.width}×${b.screen.height} at ${b.screen.dpr}×`] : null];
}

/** Power recorded for a run, each reading with its basis; wall-meter entry for completed runs. */
const POWER_SRC = {wall: ["Wall meter", "measured", "whole system"], redfish: ["iDRAC / Redfish", "measured", "whole chassis"],
  rapl: ["RAPL", "measured-partial", "CPU package + DRAM counters only"]};
function powerSection(r) {
  const p = r.power || {};
  const rows = Object.entries(POWER_SRC).filter(([k]) => p[k]).map(([k, [label, kind, scope]]) => {
    const v = p[k], w = v.load_w ?? v.avg_w;
    return html`<li><b>${label}</b> <span class="mono">${num(w, 0)} W</span>${v.idle_w != null ? html` <span class="xsmall ink-3">(idle ${num(v.idle_w, 0)} W)</span>` : ""}
      <span class="basis ${kind === "measured" ? "measured" : "estimated"}">${kind}</span> <span class="xsmall ink-3">${scope}${v.shared ? " · shared with other guests on the machine" : ""}${v.notes ? ` · ${v.notes}` : ""}</span></li>`;
  });
  const canEnter = COMPLETE.includes(r.status);
  return html`<details class="dp-cat" id="dp-power" open><summary class="dp-cat-h">${icon("chev-right", "chev")}${icon("bolt")}Power</summary>
    ${rows.length ? html`<ul class="plain">${join(rows, x => x)}</ul>` : html`<p class="xsmall ink-3"><span class="basis unmeasured">unavailable</span> No power telemetry was recorded for this run.</p>`}
    ${canEnter ? html`<details class="disclosure"><summary>${icon("edit")}${p.wall ? "Update" : "Enter"} a wall-meter reading</summary><div class="d-body">
      <form class="form-grid" data-power-form="${r.id}">
        <label class="field"><span>Average watts under load</span><input class="input" name="load_w" type="number" min="0" max="20000" step="any" required value="${p.wall?.load_w ?? ""}"></label>
        <label class="field"><span>Idle watts <span class="ink-4">(optional)</span></span><input class="input" name="idle_w" type="number" min="0" max="20000" step="any" value="${p.wall?.idle_w ?? ""}"></label>
        <label class="field wide"><span>Notes <span class="ink-4">(meter, what was plugged in)</span></span><input class="input" name="notes" maxlength="300" value="${p.wall?.notes ?? ""}"></label>
        <div><button class="btn primary sm" type="submit">Save reading</button></div></form>
      <p class="xsmall ink-3">A whole-system reading measured at the plug during this run. It is what perf/W and running cost use in Procurement.</p></div></details>` : ""}</details>`;
}

/** Memory-result qualification (server-computed from what was recorded) and the owner-supplied memory configuration. */
const FLAG_ICON = {crit: "alert", warn: "alert", info: "info"};
const flagsHTML = flags => join(flags, f => html`<div class="callout ${f.level} compact">${icon(FLAG_ICON[f.level] || "info")}<div class="xsmall">${f.text}</div></div>`);
function memorySection(r) {
  if (!r.tests.some(t => t.category === "memory")) return "";
  const a = r.assessment || {}, mem = r.hw_annotation?.memory || {}, runWide = (a.flags || []).filter(f => !f.test);
  const canEnter = COMPLETE.includes(r.status);
  return html`<details class="dp-cat" id="dp-memcfg"><summary class="dp-cat-h">${icon("chev-right", "chev")}${icon("memory")}Memory configuration &amp; qualification${a.annotation_label ? html`<span class="ink-3 xsmall dp-sum-note">${a.annotation_label}</span>` : ""}</summary>
    <ul class="plain">
      <li><b>Physical memory</b> ${a.annotation_label ? html`${a.annotation_label} <span class="basis measured">${mem.source || "owner"}</span>` : html`<span class="ink-3">not recorded (a guest cannot see DIMM population or speed)</span>`}</li>
      ${a.theoretical_mbs ? html`<li><b>Theoretical DRAM peak</b> <span class="mono">${metricValue(a.theoretical_mbs, "MB/s")}</span> MB/s <span class="xsmall ink-3">channels × MT/s × 8 bytes</span></li>` : ""}
      ${a.cache_bound_bytes ? html`<li><b>Cache bound</b> <span class="mono">${num(a.cache_bound_bytes / 1048576, 0)}</span> MiB <span class="xsmall ink-3">${a.cache_bound_basis}</span></li>` : ""}
      ${Object.keys(a.classification || {}).length ? html`<li><b>Classification</b> ${join(Object.entries(a.classification), ([k, v]) => html`<span class="tag mono">${k}: ${v}</span> `)}</li>` : ""}
    </ul>
    ${flagsHTML(runWide)}
    ${canEnter ? html`<details class="disclosure"><summary>${icon("edit")}${a.annotation_label ? "Edit" : "Record"} the physical memory configuration</summary><div class="d-body">
      <form class="form-grid" data-mem-form="${r.id}">
        <label class="field wide"><span>DIMMs <span class="ink-4">(count, size, part, ranks, rating)</span></span><input class="input" name="dimms" maxlength="300" value="${mem.dimms ?? ""}"></label>
        <label class="field"><span>Populated channels</span><input class="input" name="channels" type="number" min="1" max="64" step="1" value="${mem.channels ?? ""}"></label>
        <label class="field"><span>Configured speed <span class="ink-4">(MT/s)</span></span><input class="input" name="mt_s" type="number" min="400" max="12800" step="1" value="${mem.mt_s ?? ""}"></label>
        <label class="field wide"><span>Notes</span><input class="input" name="notes" maxlength="300" value="${mem.notes ?? ""}"></label>
        <div><button class="btn primary sm" type="submit" value="save">Save configuration</button>${a.annotation_label ? html` <button class="btn ghost sm" type="submit" value="clear">Remove</button>` : ""}</div></form>
      <p class="xsmall ink-3">Recorded as an annotation of this run. It qualifies the results (theoretical peak, plausibility); it never changes them.</p></div></details>` : ""}</details>`;
}

// cpu.native (agent >= 2.6.1): one row per worker, so an imbalance can be traced to the CPUs (and nodes) it came from
const SLOW = 0.9;
function workersTable(t) {
  const w = t.series?.workers?.points;
  if (!w || w.length < 2) return "";
  const med = k => { const v = w.map(p => p[k]).filter(Number.isFinite).sort((a, b) => a - b); return v[Math.floor(v.length / 2)]; };
  const mi = med("int_ops"), mf = med("fp_flops");
  const slow = w.filter(p => p.int_ops < SLOW * mi || p.fp_flops < SLOW * mf).length;
  const cell = (v, m, unit) => html`<td class="num mono${v < SLOW * m ? " warn-ink" : ""}">${metricValue(v, unit)}</td><td class="num mono${v < SLOW * m ? " warn-ink" : " ink-3"}">${num(v / m * 100, 0)} %</td>`;
  return html`<details class="disclosure workers"><summary>${icon("chev-right", "chev")}Per-worker rates <span class="ink-3 xsmall">(${plural(w.length, "worker")}${slow ? `; ${slow} below ${SLOW * 100} % of the median` : ""})</span></summary>
    <div class="d-body"><table class="table dense"><thead><tr><th class="num">Worker</th><th class="num">CPU</th><th class="num">Node</th><th class="num">Integer ops/s</th><th class="num">of median</th><th class="num">FP64 FLOP/s</th><th class="num">of median</th></tr></thead><tbody>
      ${join(w, p => html`<tr><td class="num mono">${p.x}</td><td class="num mono">${p.cpu >= 0 ? p.cpu : "—"}</td><td class="num mono">${p.node >= 0 ? p.node : "—"}</td>${cell(p.int_ops, mi, "ops/s")}${cell(p.fp_flops, mf, "FLOP/s")}</tr>`)}</tbody></table>
    <p class="xsmall ink-3">Each worker is timed on its own clock; the aggregate is the sum of these rates. Worker order is the placement order: one CPU per physical core first, nodes alternating, SMT siblings last.</p></div></details>`;
}

function testBlock(t, assessment) {
  const m = (t.metrics || []);
  const fl = (assessment?.flags || []).filter(f => f.test === t.test_id), cls = assessment?.classification?.[t.test_id];
  const worst = fl.some(f => f.level === "crit") ? "crit" : fl.some(f => f.level === "warn") ? "warn" : null;
  const took = t.started && t.finished ? t.finished - t.started : null;
  const top = m.filter(x => x.unit !== "threads").slice(0, 2);
  return html`<details class="disclosure test-block s-${t.status}" ${["failed", "timeout"].includes(t.status) ? "open" : ""}>
    <summary>${icon("chev-right", "chev")}<span class="tb-title">${t.title}<span class="mono xsmall ink-3"> ${t.test_id}${t.workload_v > 1 ? ` v${t.workload_v}` : ""}</span>${cls ? html` <span class="tag ${worst ? `${worst}-ink` : ""}" title="Memory-result qualification">${cls}</span>` : ""}</span>
      <span class="tb-top">${t.status === "done" ? join(top, x => html`<span class="tb-m"><b class="mono">${metricValue(x.value, x.unit)}</b> <span class="unit">${x.unit}</span></span>`) : ""}</span>
      ${status(t.status, {compact: true})}</summary>
    <div class="d-body">
      ${t.error ? html`<div class="callout ${t.status === "skipped" ? "info" : "crit"}">${icon(t.status === "skipped" ? "info" : "alert")}<div class="mono xsmall">${t.error}</div></div>` : ""}
      ${flagsHTML(fl)}
      ${(t.notes || []).length ? html`<ul class="plain xsmall ink-2">${join(t.notes, n => html`<li>${icon("info")} ${n}</li>`)}</ul>` : ""}
      ${m.length ? html`<table class="table dense metric-table"><thead><tr><th>Metric</th><th class="num">Value</th><th>Unit</th><th>Direction</th></tr></thead><tbody>
        ${join(m, x => html`<tr><td>${x.label}</td><td class="num mono">${metricValue(x.value, x.unit)}</td><td class="ink-3">${x.unit}</td><td class="xsmall ink-3">${x.hib ? html`${icon("arrow-up")}higher is better` : html`<span class="flip">${icon("arrow-up")}</span>lower is better`}</td></tr>`)}</tbody></table>` : ""}
      ${workersTable(t)}
      <p class="xsmall ink-2 tb-desc">${t.description || ""}</p>
      <div class="tb-meta xsmall ink-3"><span>Tool <b class="ink-2">${t.tool}</b></span>${Object.entries(t.params || {}).map(([k, v]) => html`<span>${k.replace(/_/g, " ")} <b class="ink-2 mono">${typeof v === "object" ? JSON.stringify(v) : v}</b></span>`)}${took != null ? html`<span>Took <b class="ink-2 mono">${duration(took)}</b></span>` : ""}${t.est_s ? html`<span>Estimate <b class="ink-2 mono">${duration(t.est_s)}</b></span>` : ""}</div>
      ${(t.commands || []).length ? html`<div class="cmds"><div class="eyebrow">Recorded commands <span class="ink-4">(${t.commands.length})</span></div>${join(t.commands, c => html`<div class="code-row"><code class="code">${c}</code><button class="btn ghost icon sm" data-copy="${c}" aria-label="Copy command">${icon("copy")}</button></div>`)}</div>` : ""}
    </div></details>`;
}
