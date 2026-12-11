// Compare: 2–8 runs against a chosen baseline. Differences are direction-corrected (lower-is-better metrics invert),
// every cell knows whether the two runs were measured under comparable conditions, and nothing is interpolated.
import {html, join, setHTML, on, $, debounce, download, csv} from "../lib/dom.js";
import {getCatalogue} from "../lib/store.js";
import {metricValue, signedPct, when, ago, plural, num, date} from "../lib/format.js";
import {ALL_CATS as CATS, COMPLETE, fmtParam, configDiffs, toolDiffs, ColorSlots, delta, compat} from "../lib/metrics.js";
import {icon} from "../ui/icons.js";
import {status, pageHead, empty, skeleton, deltaTag, basis, seg, bindSeg} from "../ui/components.js";
import {openDialog} from "../ui/dialog.js";
import {toast} from "../ui/toast.js";
import {makeChart, chartCard, bindChartCard, legend, bindLegend, axisNum, GRID, kibLabel, logTicks} from "../ui/charts.js";

const MAX = 8;
const TEST_PARAMS = {"cpu.int_single": [], "mem.latency": ["mem_mb"]};
const paramsFor = test => TEST_PARAMS[test] ?? (test.startsWith("sto.") ? ["storage_mb"] : ["max_threads"]);
const HEADLINE_KEYS = ["cpu.int_single::eps", "cpu.int_multi::eps", "cpu.scaling::scale_eff", "cpu.crypto::aes-256-gcm_1", "cpu.float::multi_ops",
  "cpu.native::int_single", "cpu.native::int_multi", "cpu.native::fp_single", "cpu.native::fp_multi", "cpu.native_scaling::scale_eff", "cpu.native_scaling::smt_gain",
  "mem.latency::mem_ns", "mem.latency::l1_ns", "mem.scaling::peak_bw", "sto.rand::read_iops", "sto.rand::write_iops", "sto.seq::read_mib", "sto.seq::write_mib", "sto.latency::read_p99", "sto.mixed::total_iops"];
const sourceBasis = r => (r.source || "local") === "local" ? basis("measured", "measured locally") : basis("submitted", `submitted · ${r.source}`);

export default {
  title: "Compare",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const [all, cat] = await Promise.all([ctx.api("/runs?limit=500"), getCatalogue()]);
    const done = all.filter(r => COMPLETE.includes(r.status)).sort((a, b) => b.id - a.id);
    const toolOf = Object.fromEntries([...cat.tests, ...(cat.browser_tests || [])].map(t => [t.id, t.tool]));
    const slots = new ColorSlots();
    const st = {ids: [], base: null, data: null, ov: null, view: "headline", hideSame: false, q: "", charts: {},
      combine: localStorage.getItem("benchlab.compare.combine") !== "0", detailOpen: false};
    const parse = p => {
      const [idsPart, basePart] = p.split("/");
      const ids = [...new Set((idsPart || "").split(",").map(Number).filter(n => Number.isInteger(n) && n > 0))].slice(0, MAX);
      const base = Number((basePart || "").replace("base:", "")) || null;
      return {ids, base};
    };
    const writeHash = () => history.replaceState(null, "", st.ids.length ? `#/compare/${st.ids.join(",")}${st.base && st.base !== st.ids[0] ? `/base:${st.base}` : ""}` : "#/compare");

    setHTML(root, html`<div class="page compare">
      ${pageHead({title: "Compare runs", sub: "Choose up to eight completed runs and a baseline. The overview shows the key figures side by side; differences are oriented per metric, so “better” means faster or lower-latency as appropriate.",
        actions: html`<button class="btn" id="export" disabled>${icon("download")}Export CSV</button><button class="btn primary" id="pick">${icon("plus")}Choose runs</button>`})}
      <div id="picked"></div><div id="ov"></div><div id="out"></div></div>`);

    /* ------------------------------------------------------------ run picker */
    const openPicker = () => {
      const sel = new Set(st.ids);
      const dlg = openDialog({title: "Choose runs to compare", sub: `Completed and partial runs only. Pick 2–${MAX}.`, wide: true,
        body: html`<div class="stack"><div class="input-affix"><span class="affix left">${icon("search")}</span><input class="input has-left" id="pk-q" type="search" placeholder="Filter by #id, label or profile" aria-label="Filter runs"></div>
          <div class="pick-list" id="pk-list" role="group" aria-label="Runs"></div></div>`,
        foot: html`<span class="xsmall ink-3 grow" id="pk-n"></span><button class="btn ghost" data-cancel>Cancel</button><button class="btn primary" data-ok>Compare</button>`});
      const paint = () => {
        const q = dlg.body.querySelector("#pk-q").value.trim().toLowerCase();
        const list = done.filter(r => !q || `#${r.id} ${r.label} ${r.profile}`.toLowerCase().includes(q));
        setHTML(dlg.body.querySelector("#pk-list"), list.length ? join(list, r => html`<label class="pick-row${sel.has(r.id) ? " on" : ""}">
          <span class="check"><input type="checkbox" value="${r.id}" ${sel.has(r.id) ? "checked" : ""} ${!sel.has(r.id) && sel.size >= MAX ? "disabled" : ""}></span>
          <span class="mono">#${r.id}</span><span class="grow truncate">${r.label || html`<span class="ink-3">${r.profile} run</span>`}</span>
          <span class="tag">${r.profile}</span>${status(r.status, {compact: true})}<span class="xsmall ink-3 mono pk-when">${when(r.finished)}</span></label>`) : html`<p class="ink-3 small">No runs match.</p>`);
        dlg.body.querySelector("#pk-n").textContent = `${sel.size} selected`;
        dlg.foot.querySelector("[data-ok]").disabled = sel.size < 2;
      };
      dlg.body.querySelector("#pk-q").addEventListener("input", paint);
      on(dlg.body, "change", "input[type=checkbox]", (e, cb) => { cb.checked ? sel.add(Number(cb.value)) : sel.delete(Number(cb.value)); paint(); });
      dlg.foot.querySelector("[data-cancel]").onclick = () => dlg.close();
      dlg.foot.querySelector("[data-ok]").onclick = () => { dlg.close(); setIds([...sel].sort((a, b) => a - b), st.base); };
      paint();
    };
    $("#pick", root).addEventListener("click", openPicker);

    const setIds = (ids, base) => {
      st.ids = ids.filter(id => done.some(r => r.id === id) || all.some(r => r.id === id)).slice(0, MAX);
      st.base = ids.includes(base) ? base : st.ids[0] ?? null;
      slots.keep(st.ids);
      writeHash(); load();
    };

    const paintPicked = () => {
      const box = $("#picked", root);
      if (!st.ids.length) { setHTML(box, ""); return; }
      const runs = st.data?.runs || [];
      setHTML(box, html`<div class="picked" role="radiogroup" aria-label="Baseline run">
        ${join(st.ids, id => { const r = runs.find(x => x.id === id) || all.find(x => x.id === id); if (!r) return ""; const isBase = id === st.base;
          return html`<div class="pick-chip${isBase ? " base" : ""}" style="--c:${slots.get(id)}">
            <span class="swatch" style="--c:${slots.get(id)}"></span>
            <button type="button" role="radio" aria-checked="${isBase}" class="pc-main" data-base="${id}" title="${isBase ? "Baseline" : "Make baseline"}">
              <span class="mono">#${id}</span> <span class="truncate">${r.label || r.profile}</span>${isBase ? html`<span class="tag accent">baseline</span>` : ""}</button>
            <span class="pc-meta xsmall ink-3">${r.profile} · ${ago(r.finished)}</span>
            <button type="button" class="pc-x" data-remove="${id}" aria-label="Remove run ${id}">${icon("x")}</button></div>`; })}
        ${st.ids.length < MAX ? html`<button class="pick-add" id="pick2">${icon("plus")}Add run</button>` : ""}</div>`);
    };
    on($("#picked", root), "click", "[data-base]", (e, b) => { st.base = Number(b.dataset.base); writeHash(); paintPicked(); load(); });
    on($("#picked", root), "click", "[data-remove]", (e, b) => setIds(st.ids.filter(x => x !== Number(b.dataset.remove)), st.base));
    on($("#picked", root), "click", "#pick2", openPicker);

    /* ------------------------------------------------------------ data */
    const load = async () => {
      paintPicked();
      if (st.ids.length < 2) { st.data = null; st.ov = null; setHTML($("#ov", root), ""); $("#export", root).disabled = true; paintEmpty(); return; }
      setHTML($("#out", root), skeleton("chart"));
      try {
        // The server judges comparability against the first id, so the baseline is sent first; columns keep the user's order.
        const order = st.base && st.ids.includes(st.base) ? [st.base, ...st.ids.filter(i => i !== st.base)] : st.ids;
        [st.data, st.ov] = await Promise.all([ctx.api(`/compare?ids=${order.join(",")}`),
          ctx.api(`/compare/overview?ids=${order.join(",")}&combine=${st.combine}`)]);
        const missing = st.ids.filter(id => !st.data.runs.some(r => r.id === id));
        if (missing.length) toast(`Run${missing.length > 1 ? "s" : ""} ${missing.map(i => `#${i}`).join(", ")} not found`, {kind: "info"});
        st.ids = st.ids.filter(id => st.data.runs.some(r => r.id === id)); if (!st.ids.includes(st.base)) st.base = st.ids[0];
        st.data.runs.sort((a, b) => st.ids.indexOf(a.id) - st.ids.indexOf(b.id));
        slots.keep(st.ids); writeHash(); paintPicked();
        $("#export", root).disabled = false;
        paintOverview();
        render();
      } catch (e) { if (e.name !== "AbortError") setHTML($("#out", root), html`<div class="callout crit">${icon("alert")}<div>${e.message}</div></div>`); }
    };
    const paintEmpty = () => {
      // Suggest the two most recent completed runs with identical configuration (a genuinely like-for-like pair).
      let pair = null;
      for (let i = 0; i < done.length && !pair; i++) for (let j = i + 1; j < done.length; j++) {
        const a = done[i], b = done[j];
        if (a.host === b.host && ["duration", "max_threads", "storage_mb", "mem_mb"].every(k => a.config[k] === b.config[k]) && a.tests.some(t => b.tests.some(u => u.test_id === t.test_id))) { pair = [b.id, a.id]; break; }
      }
      setHTML($("#out", root), done.length < 2 ? empty({glyph: "compare", title: "Not enough completed runs", body: "Comparison needs at least two completed runs.", action: html`<a class="btn primary" href="#/runner/profile:quick">${icon("play", "fill")}Start a quick run</a>`})
        : empty({glyph: "compare", title: st.ids.length === 1 ? "Add one more run" : "Pick runs to compare", body: "Select two or more runs. The first becomes the baseline; you can change it at any time.",
          action: html`<div class="row" style="justify-content:center"><button class="btn primary" data-open-picker>${icon("plus")}Choose runs</button>
            ${pair ? html`<button class="btn" data-pair="${pair.join(",")}">Compare latest like-for-like pair (#${pair[0]} · #${pair[1]})</button>` : html`<button class="btn" data-pair="${done[1].id},${done[0].id}">Compare latest two (#${done[1].id} · #${done[0].id})</button>`}</div>`}));
    };
    on($("#out", root), "click", "[data-open-picker]", openPicker);
    on($("#out", root), "click", "[data-pair]", (e, b) => setIds(b.dataset.pair.split(",").map(Number), null));

    /* ------------------------------------------------------------ overview (concise, mobile-first) */
    const SECTIONS = {cpu: {label: "CPU", icon: "cpu"}, memory: {label: "Memory", icon: "memory"}, storage: {label: "Storage", icon: "disk"}, power: {label: "Power", icon: "bolt"}};
    const cpuShort = c => (c || "—").replace(/\(R\)|\(TM\)|CPU|Processor/g, "").replace(/@.*$/, "").replace(/\s+/g, " ").trim();
    const alloc = (c, t) => { const h = c.hardware; return t === 1 ? "single thread" : t === h.logical_cpus ? "all logical CPUs" : t === h.physical_cores ? "all physical cores" : h.logical_cpus ? `${Math.round(t / h.logical_cpus * 100)}% of logical CPUs` : ""; };
    const colName = c => `#${c.ids.join("+")}`;
    const paintOverview = () => {
      const box = $("#ov", root), ov = st.ov;
      if (!ov?.columns?.length) { setHTML(box, ""); return; }
      const cols = ov.columns, n = cols.length, combined = cols.some(c => c.ids.length > 1);
      const sw = c => slots.get(c.ids[0]);
      const colgroup = html`<colgroup><col class="ov-lab">${join(cols, () => html`<col>`)}</colgroup>`;
      const head = html`<thead><tr><th scope="col" class="ov-rowh"><span class="sr-only">Metric</span></th>${join(cols, (c, i) => html`<th scope="col" class="ov-col${i ? "" : " is-base"}" style="--c:${sw(c)}">
        <span class="swatch" style="--c:${sw(c)}"></span><span class="mono">${colName(c)}</span>${i ? html`<button type="button" class="linkbtn xsmall" data-base="${c.ids[0]}" title="Use as baseline">base</button>` : html` <span class="tag accent">baseline</span>`}
        <div class="sub">${c.label || c.profiles.join(" + ")}</div></th>`)}</tr></thead>`;
      const hwRows = [
        ["Host", c => c.host],
        ["Date", c => date(c.first) === date(c.last) ? date(c.last) : `${date(c.first)} – ${date(c.last)}`],
        ["CPU", c => cpuShort(c.hardware.cpu)],
        ["Sockets · cores · threads", c => { const h = c.hardware; return `${h.sockets ?? "?"} · ${h.physical_cores ?? h.vcpu_topology ?? "?"} · ${h.logical_cpus ?? "?"}`; }],
        ["NUMA nodes", c => c.hardware.numa_nodes ?? "—"],
        ["Installed RAM", c => c.hardware.ram_gib ? `${num(c.hardware.ram_gib, 0)} GiB` : "—"],
        ["Memory speed · channels", c => { const m = c.hardware.memory; return m && (m.mt_s || m.channels) ? `${m.mt_s ? `${m.mt_s} MT/s` : "speed ?"} · ${m.channels ? `${m.channels} ch` : "channels ?"}` : html`<span class="ink-4">not recorded</span>`; }],
        ["Benchmark threads", c => c.threads.length ? html`${c.threads.join(" / ")} <span class="xsmall ink-3">${c.threads.length === 1 ? alloc(c, c.threads[0]) : "differs within column"}</span>` : "—"],
        ["Storage target", c => { const s_ = c.hardware.storage; return s_ ? html`<span class="mono">${s_.scratch || "?"}</span> <span class="xsmall ink-3">${s_.filesystem || ""}${s_.file_mb ? ` · ${s_.file_mb} MB file` : ""}</span>` : html`<span class="ink-4">no storage tests</span>`; }],
      ];
      const plain = v => String(v?.s ?? v ?? "");
      const hwTable = html`<table class="ov-table">${colgroup}${head}<tbody>${join(hwRows, ([label, f]) => {
        const vals = cols.map(f), differs = new Set(vals.map(plain)).size > 1;
        return html`<tr class="${differs ? "differs" : ""}"><th scope="row" class="ov-rowh">${label}</th>${join(vals, (v, i) => html`<td data-col="${colName(cols[i])}" style="--c:${sw(cols[i])}">${v}</td>`)}</tr>`; })}</tbody></table>`;
      const cellHTML = (row, c, i) => {
        if (c.value == null) return html`<td data-col="${colName(cols[i])}" style="--c:${sw(cols[i])}"><span class="ink-4">—</span></td>`;
        const b = row.cells[0].value, d = i ? delta(b, c.value, row.hib) : null;
        const why = [...(c.reasons || []), ...(c.context || []).filter(x => !x.startsWith("cross-host"))];
        return html`<td data-col="${colName(cols[i])}" style="--c:${sw(cols[i])}" class="${i && c.comparable === false ? "nc" : ""}"><span class="mono ov-v">${metricValue(c.value, row.unit)}</span>
          ${i && d ? (c.comparable === false ? html`<span class="delta incompatible" title="Not like-for-like: ${why.join("; ")}">≠ ${signedPct(d.pct)}</span>` : deltaTag(d, {words: false})) : ""}
          ${combined && c.run ? html`<span class="ov-src mono">#${c.run}</span>` : ""}</td>`;
      };
      const secTables = join(Object.keys(SECTIONS).filter(k => ov.rows.some(r => r.section === k)), k => {
        const rows = ov.rows.filter(r => r.section === k);
        return html`<details class="ov-sec" open><summary>${icon("chev-right", "chev")}${icon(SECTIONS[k].icon)}<span>${SECTIONS[k].label}</span><span class="ink-3 xsmall mono">${rows.length}</span></summary>
          <table class="ov-table">${colgroup}<tbody>${join(rows, r => html`<tr><th scope="row" class="ov-rowh"><span class="ov-lab-t">${r.label}</span>
            <span class="ov-unit">${r.unit} <span class="dir" title="${r.hib ? "Higher is better" : "Lower is better"}">${r.hib ? "↑" : "↓"}</span></span>
            ${r.note ? html`<span class="ov-note">${r.note}</span>` : ""}</th>${join(r.cells, (c, i) => cellHTML(r, c, i))}</tr>`)}</tbody></table></details>`;
      });
      // Conditions that differ from the baseline, per column (deduplicated across metrics).
      const diffs = cols.slice(1).map((c, j) => ({c, reasons: [...new Set(ov.rows.flatMap(r => r.cells[j + 1]?.comparable === false ? r.cells[j + 1].reasons : []).map(x => /version differs/.test(x) ? x.replace(/ \(.*\)$/s, "") : x))]})).filter(x => x.reasons.length);
      const missing = ["cpu", "memory", "storage", "power"].filter(k => !ov.rows.some(r => r.section === k));
      setHTML(box, html`<section class="panel ov reveal" aria-label="Comparison overview">
        <div class="panel-head"><div class="grow"><h2>Overview</h2><div class="meta">${plural(n, "column")} · ${combined ? "runs of one machine configuration share a column; small #ids show which run each value came from" : "one run per column"} · baseline <b class="mono">${colName(cols[0])}</b></div></div>
          <label class="switch xsmall"><input type="checkbox" id="combine" ${st.combine ? "checked" : ""}>Combine runs of the same configuration</label></div>
        ${diffs.length ? html`<div class="callout warn compact ov-diffs">${icon("alert")}<div class="xsmall"><b>Not like-for-like (marked ≠, still shown):</b>${join(diffs, x => html`<div><span class="swatch" style="--c:${sw(x.c)}"></span><span class="mono">${colName(x.c)}</span> ${x.reasons.slice(0, 4).join("; ")}${x.reasons.length > 4 ? ` +${x.reasons.length - 4} more` : ""}</div>`)}</div></div>` : ""}
        <details class="ov-sec" ${matchMedia("(max-width: 640px)").matches ? "" : "open"}><summary>${icon("chev-right", "chev")}${icon("server")}<span>Hardware and configuration</span></summary>${hwTable}</details>
        ${secTables}
        <p class="xsmall ink-3 ov-foot">${icon("info")} ${(ov.not_recorded || []).join(" ")}${missing.length ? ` No ${missing.join(", ")} results in the selected runs.` : ""} Power is RAPL CPU package + DRAM unless labelled whole-system. DRAM bandwidth is the STREAM-style test only; cache-resident sysbench memory figures are in the detailed comparison.</p>
      </section>`);
      $("#combine", box).addEventListener("change", e => { st.combine = e.target.checked; localStorage.setItem("benchlab.compare.combine", st.combine ? "1" : "0"); load(); });
    };
    on($("#ov", root), "click", "[data-base]", (e, b) => { st.base = Number(b.dataset.base); writeHash(); paintPicked(); load(); });

    /* ------------------------------------------------------------ analysis */
    const analyse = () => {
      const {runs, rows} = st.data, base = runs.find(r => r.id === st.base), others = runs.filter(r => r.id !== st.base);
      const out = rows.filter(r => r.unit !== "threads").map(row => {
        const bv = row.values[String(base.id)];
        const def = {params: paramsFor(row.test), tool: toolOf[row.test]};
        const cells = runs.map(r => {
          const v = row.values[String(r.id)];
          if (r.id === base.id) return {id: r.id, v};
          // Server verdict (workload version, test-specific parameters, fio jobs, tool versions); cross-host is context, not a veto.
          const sid = String(r.id), c = sid in (row.comparable || {}) ? {ok: row.comparable[sid], reasons: row.reasons[sid] || [], soft: row.context[sid] || []} : compat(base, r, def);
          return {id: r.id, v, d: delta(bv, v, row.hib), c};
        });
        return {...row, base: bv, cells};
      });
      const summary = others.map(r => {
        const ds = out.map(x => x.cells.find(c => c.id === r.id)).filter(c => c?.d);
        const comparable = ds.filter(c => c.c.ok);
        const gains = comparable.map(c => c.d.gain).sort((a, b) => a - b);
        return {run: r, better: comparable.filter(c => c.d.dir === "better").length, worse: comparable.filter(c => c.d.dir === "worse").length,
          same: comparable.filter(c => c.d.dir === "same").length, incompatible: ds.length - comparable.length, median: gains.length ? gains[Math.floor(gains.length / 2)] : null};
      });
      return {base, others, rows: out, summary};
    };

    const render = () => {
      const A = analyse(), runs = st.data.runs;
      const cd = configDiffs(runs), td = toolDiffs(runs), hosts = new Set(runs.map(r => r.host)), sources = new Set(runs.map(r => r.source || "local"));
      const tests = new Set(runs.flatMap(r => st.data.rows.filter(x => x.values[String(r.id)] != null).map(x => x.test)));
      const coverage = runs.map(r => ({id: r.id, missing: [...tests].filter(t => !st.data.rows.some(x => x.test === t && x.values[String(r.id)] != null))})).filter(x => x.missing.length);
      const issues = cd.filter(d => d.key !== "duration").length + td.length + (sources.size > 1 ? 1 : 0), cross = hosts.size > 1;
      setHTML($("#out", root), html`<details class="disclosure cmp-detail" id="cmp-detail" ${st.detailOpen ? "open" : ""}>
        <summary>${icon("chev-right", "chev")}<span><b>Detailed comparison</b> <span class="ink-3 xsmall">every metric, conditions, difference chart and scaling overlays</span></span></summary>
        <div class="d-body stack">
        <section class="panel compat ${issues ? "warn" : "ok"} reveal">
          <div class="compat-head">${icon(issues ? "alert" : "check-circle")}<div class="grow"><h2>${issues ? `Conditions differ in ${plural(issues, "way")}` : cross ? "Cross-host comparison, like-for-like workloads" : "Like-for-like comparison"}</h2>
            <p class="small ink-2">${issues ? "Affected metrics are marked ≠ and excluded from the better/worse counts. Values themselves are shown unchanged." : cross ? "Identical parameters and matching tool versions; the runs come from different hosts." : "Same host, identical parameters and matching tool versions across all selected runs."}</p></div></div>
          ${issues || coverage.length || cross || cd.length ? html`<div class="compat-grid">
            ${cross ? html`<div class="cg-item"><span class="eyebrow">Hosts (cross-host comparison)</span>${join(runs, r => html`<span class="cg-v"><span class="swatch" style="--c:${slots.get(r.id)}"></span><span class="mono">#${r.id}</span> ${r.host} <span class="xsmall ink-3">${r.host_class || ""}${r.snapshot_summary?.threads ? ` · ${r.snapshot_summary.threads} CPUs` : ""}</span></span>`)}
              <span class="xsmall ink-3">Values are compared directly. Differences reflect the machines (and, for guests, their allocation), which is the point of a cross-host comparison.</span></div>` : ""}
            ${sources.size > 1 ? html`<div class="cg-item"><span class="eyebrow">Source</span>${join(runs, r => html`<span class="cg-v"><span class="swatch" style="--c:${slots.get(r.id)}"></span><span class="mono">#${r.id}</span> ${sourceBasis(r)}</span>`)}</div>` : ""}
            ${join(cd, d => html`<div class="cg-item"><span class="eyebrow">${d.label}</span>${join(d.values, x => html`<span class="cg-v"><span class="swatch" style="--c:${slots.get(x.id)}"></span><span class="mono">#${x.id}</span> ${fmtParam(d.key, x.v)}</span>`)}
              <span class="xsmall ink-3">${d.key === "duration" ? "Affects run-to-run noise; not treated as incompatible." : `Metrics that depend on it are marked ≠.`}</span></div>`)}
            ${join(td, d => html`<div class="cg-item"><span class="eyebrow">${d.tool} version</span>${join(d.values, x => html`<span class="cg-v"><span class="swatch" style="--c:${slots.get(x.id)}"></span><span class="mono">#${x.id}</span> <span class="mono xsmall">${x.v || "not recorded"}</span></span>`)}</div>`)}
            ${coverage.length ? html`<div class="cg-item"><span class="eyebrow">Coverage</span>${join(coverage, x => html`<span class="cg-v" title="${x.missing.join(", ")}"><span class="swatch" style="--c:${slots.get(x.id)}"></span><span class="mono">#${x.id}</span> lacks ${plural(x.missing.length, "test")} <span class="xsmall ink-3 truncate">${x.missing.slice(0, 3).join(", ")}${x.missing.length > 3 ? ` +${x.missing.length - 3}` : ""}</span></span>`)}
              <span class="xsmall ink-3">Missing tests simply have no values; nothing is filled in.</span></div>` : ""}
          </div>` : ""}</section>

        <section class="cmp-summary reveal">${join(A.summary, s => html`<div class="panel cs-card" style="--c:${slots.get(s.run.id)}">
          <div class="cs-head"><span class="swatch" style="--c:${slots.get(s.run.id)}"></span><b class="mono">#${s.run.id}</b><span class="ink-3">vs baseline</span><b class="mono">#${A.base.id}</b></div>
          <div class="cs-counts"><span class="better">${icon("tri-up")}<b class="mono">${s.better}</b> better</span><span class="worse">${icon("tri-down")}<b class="mono">${s.worse}</b> worse</span><span class="same">${icon("minus")}<b class="mono">${s.same}</b> within ±1%</span></div>
          <div class="xsmall ink-3">${s.median != null ? html`Median difference <b class="ink-2 mono">${signedPct(s.median)}</b> (positive = better)` : "No comparable metrics"}${s.incompatible ? html` · <span class="warn-ink">${s.incompatible} not comparable</span>` : ""}</div></div>`)}</section>

        <div class="cmp-filters toolbar">
          ${seg([{value: "headline", label: "Key metrics"}, ...Object.keys(CATS).map(c => ({value: c, label: CATS[c].label})), {value: "all", label: "All"}], st.view, {label: "Metric set", name: "view"})}
          <div class="input-affix search"><span class="affix left">${icon("search")}</span><input class="input has-left" id="mq" type="search" placeholder="Filter metrics" aria-label="Filter metrics" value="${st.q}"></div>
          <label class="switch"><input type="checkbox" id="hide-same" ${st.hideSame ? "checked" : ""}>Hide differences within ±1%</label>
        </div>
        <div id="cmp-chart"></div>
        <div id="cmp-table"></div>
        <div class="grid cols-2" id="overlays"></div></div></details>`);
      $("#cmp-detail", root).addEventListener("toggle", e => { st.detailOpen = e.target.open; if (st.detailOpen) Object.values(st.charts).forEach(c => { try { c.resize(); } catch {} }); });
      bindSeg(root, "view", v => { st.view = v; paintMetrics(A); });
      $("#mq", root).addEventListener("input", debounce(e => { st.q = e.target.value; paintMetrics(A); }, 120));
      $("#hide-same", root).addEventListener("change", e => { st.hideSame = e.target.checked; paintMetrics(A); });
      paintMetrics(A);
      paintOverlays();
    };

    const filtered = A => {
      const q = st.q.trim().toLowerCase();
      return A.rows.filter(r => (st.view === "all" || (st.view === "headline" ? HEADLINE_KEYS.includes(r.key) : r.category === st.view)) &&
        (!q || `${r.test_title} ${r.label} ${r.test}`.toLowerCase().includes(q)) &&
        (!st.hideSame || r.cells.some(c => c.d && c.d.dir !== "same")));
    };

    const paintMetrics = A => {
      const rows = filtered(A), runs = st.data.runs;
      // ---------------- chart: direction-corrected % difference vs baseline
      const chartRows = rows.filter(r => r.base != null && r.cells.some(c => c.d));
      const box = $("#cmp-chart", root);
      for (const c of Object.values(st.charts)) { try { c.destroy(); } catch {} }
      st.charts = {};
      if (chartRows.length) {
        const h = Math.max(220, Math.min(1400, chartRows.length * (A.others.length * 13 + 14) + 70));
        setHTML(box, chartCard({id: "diff", title: "Difference from baseline", meta: html`Direction-corrected: bars to the right are better for that metric, whichever way its raw value moves. Baseline <b class="mono">#${A.base.id}</b> = 0.`,
          legendHtml: legend(A.others.map((r, i) => ({label: `#${r.id}${r.label ? ` ${r.label}` : ""}`, color: slots.get(r.id), index: i}))),
          note: "Hatched bars are not like-for-like (parameters, host or tool version differ). Hover a bar for the raw values."}));
        box.querySelector(".chart-box").style.height = `${h}px`;
        const labels = chartRows.map(r => shortName(r));
        const chart = makeChart($("#diff", root), {type: "bar", aria: `Percentage difference from run ${A.base.id} for ${chartRows.length} metrics`,
          data: {labels, datasets: A.others.map(r => ({label: `#${r.id}`, key: r.id, borderColor: slots.get(r.id), backgroundColor: chartRows.map(row => { const c = row.cells.find(x => x.id === r.id); return c?.c && !c.c.ok ? hatch(slots.get(r.id)) : slots.get(r.id); }),
            data: chartRows.map(row => row.cells.find(x => x.id === r.id)?.d?.gain ?? null)}))},
          options: {indexAxis: "y", scales: {
              x: {grid: {color: c => c.tick.value === 0 ? "#5d6674" : GRID, lineWidth: c => c.tick.value === 0 ? 1.5 : 1}, ticks: {callback: v => signedPct(v, 0)}, title: {display: true, text: "← worse   % difference from baseline   better →"}},
              y: {grid: {display: false}, ticks: {autoSkip: false, font: {size: 11}}}},
            plugins: {bl: {title: items => chartRows[items[0].dataIndex].test_title + " · " + chartRows[items[0].dataIndex].label,
              value: dp => signedPct(dp.raw), label: dp => { const row = chartRows[dp.dataIndex], c = row.cells.find(x => x.id === dp.dataset.key); return `#${dp.dataset.key}: ${metricValue(c.v, row.unit)} ${row.unit}${c.c && !c.c.ok ? " (≠ " + c.c.reasons.join("; ") + ")" : ""}`; },
              footer: items => { const row = chartRows[items[0].dataIndex]; return `Baseline #${A.base.id}: ${metricValue(row.base, row.unit)} ${row.unit} · ${row.hib ? "higher" : "lower"} is better`; },
              skip: dp => dp.raw == null, xText: x => x}}}}, ctx);
        st.charts.diff = chart;
        bindLegend(box, chart);
        bindChartCard(box, "diff", () => chart, {xLabel: "Metric", format: v => v == null ? "—" : signedPct(v), unit: "% vs baseline"});
      } else setHTML(box, "");

      // ---------------- grouped table
      const groups = new Map();
      rows.forEach(r => { const k = `${r.category}|${r.test_title}`; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(r); });
      setHTML($("#cmp-table", root), rows.length ? html`<section class="panel"><div class="panel-head"><div class="grow"><h3>All values</h3><div class="meta">${plural(rows.length, "metric")} · differences relative to baseline <b class="mono">#${A.base.id}</b></div></div></div>
        <div class="table-wrap"><table class="table cmp-table"><thead><tr><th>Metric</th><th>Unit</th>
          ${join(runs, r => html`<th class="num${r.id === A.base.id ? " is-base" : ""}"><span class="swatch" style="--c:${slots.get(r.id)}"></span> <span class="mono">#${r.id}</span>${r.id === A.base.id ? html` <span class="tag accent">base</span>` : ""}<div class="sub">${r.label || r.profile}</div></th>`)}</tr></thead>
          <tbody>${join([...groups], ([k, rs]) => { const [c, title] = k.split("|"); return html`<tr class="group"><td colspan="${runs.length + 2}">${icon(CATS[c]?.icon || "info")}${title}</td></tr>
            ${join(rs, r => html`<tr><td>${r.label} <span class="dir" title="${r.hib ? "Higher is better" : "Lower is better"}">${r.hib ? icon("arrow-up") : html`<span class="flip">${icon("arrow-up")}</span>`}</span></td><td class="ink-3 xsmall">${r.unit}</td>
              ${join(r.cells, c => html`<td class="num${c.id === A.base.id ? " is-base" : ""}"><span class="mono">${c.v != null ? metricValue(c.v, r.unit) : html`<span class="ink-4">—</span>`}</span>
                ${c.d ? html`<div class="cell-d">${c.c.ok ? deltaTag(c.d, {words: false}) : html`<span class="delta incompatible" title="Not like-for-like: ${c.c.reasons.join("; ")}">≠ ${signedPct(c.d.pct)}</span>`}</div>` : ""}</td>`)}</tr>`)}`; })}</tbody></table></div></section>`
        : empty({compact: true, glyph: "search", title: "No metrics match", body: "Change the metric set or clear the filter."}));
    };

    const paintOverlays = () => {
      const box = $("#overlays", root), runs = st.data.runs, S = st.data.series;
      // sysbench and native scaling are different workloads: never drawn on one chart. Prefer sysbench when present.
      let sc = runs.map(r => ({r, p: S[String(r.id)]?.["cpu.scaling"]?.scaling?.points})).filter(x => x.p), scU = "events/s", scT = "CPU scaling (sysbench)";
      if (!sc.length) { sc = runs.map(r => ({r, p: S[String(r.id)]?.["cpu.native_scaling"]?.scaling?.points?.map(q => ({...q, eps: q.ops}))})).filter(x => x.p); scU = "ops/s"; scT = "CPU scaling (native integer)"; }
      const lat = runs.map(r => ({r, p: S[String(r.id)]?.["mem.latency"]?.latency?.points})).filter(x => x.p);
      if (!sc.length && !lat.length) { setHTML(box, ""); return; }
      setHTML(box, html`
        ${sc.length ? chartCard({id: "ov-sc", title: scT, meta: `Throughput vs threads · ${plural(sc.length, "run")} with the scaling test`, legendHtml: legend(sc.map((x, i) => ({label: `#${x.r.id}`, color: slots.get(x.r.id), line: true, index: i}))),
          actions: html`<a class="btn ghost sm" href="#/cpu/${sc.map(x => x.r.id).join(",")}">${icon("scaling")}Open</a>`}) : ""}
        ${lat.length ? chartCard({id: "ov-lat", title: "Memory latency", meta: "ns per dependent load vs working set (log scales)", legendHtml: legend(lat.map((x, i) => ({label: `#${x.r.id}`, color: slots.get(x.r.id), line: true, index: i}))),
          actions: html`<a class="btn ghost sm" href="#/memory/${lat.map(x => x.r.id).join(",")}">${icon("memory")}Open</a>`}) : ""}`);
      if (sc.length) {
        const ch = makeChart($("#ov-sc", root), {type: "line", aria: "CPU scaling overlay", data: {datasets: sc.map(x => ({label: `#${x.r.id}`, borderColor: slots.get(x.r.id), backgroundColor: slots.get(x.r.id), data: x.p.map(q => ({x: q.x, y: q.eps}))}))},
          options: {parsing: true, scales: {x: {type: "linear", title: {display: true, text: "threads"}, ticks: {stepSize: 1, precision: 0}}, y: {beginAtZero: true, title: {display: true, text: scU}, ticks: {callback: axisNum}}},
            plugins: {bl: {title: items => `${items[0].parsed.x} threads`, value: dp => metricValue(dp.parsed.y, scU), label: dp => `${dp.dataset.label} ${scU}`}}}}, ctx);
        bindLegend(box.querySelector('[data-chart-card="ov-sc"]'), ch);
        bindChartCard(box, "ov-sc", () => ch, {xLabel: "Threads", unit: scU});
      }
      if (lat.length) {
        const xs = lat.flatMap(x => x.p.map(q => q.x)), ys = lat.flatMap(x => x.p.map(q => q.ns));
        const ch = makeChart($("#ov-lat", root), {type: "line", aria: "Memory latency overlay", data: {datasets: lat.map(x => ({label: `#${x.r.id}`, borderColor: slots.get(x.r.id), backgroundColor: slots.get(x.r.id), data: x.p.map(q => ({x: q.x, y: q.ns}))}))},
          options: {scales: {x: {type: "logarithmic", min: Math.min(...xs), max: Math.max(...xs), title: {display: true, text: "working set"}, afterBuildTicks: a => { a.ticks = [...new Set(xs)].filter((v, i) => i % 2 === 0).map(v => ({value: v})); }, ticks: {callback: v => kibLabel(v)}},
            y: {type: "logarithmic", title: {display: true, text: "ns per load"}, afterBuildTicks: a => { a.ticks = logTicks(Math.min(...ys), Math.max(...ys)).map(v => ({value: v})); }, ticks: {callback: v => num(v)}}},
            plugins: {bl: {title: items => kibLabel(items[0].parsed.x), value: dp => `${num(dp.parsed.y)} ns`, label: dp => dp.dataset.label, xText: kibLabel}}}}, ctx);
        bindLegend(box.querySelector('[data-chart-card="ov-lat"]'), ch);
        bindChartCard(box, "ov-lat", () => ch, {xLabel: "Working set", unit: "ns", format: v => v == null ? "—" : num(v)});
      }
    };

    $("#export", root).addEventListener("click", () => {
      if (!st.data) return;
      const A = analyse(), runs = st.data.runs;
      const rows = [["category", "test", "metric", "unit", "higher_is_better", ...runs.map(r => `run_${r.id}${r.id === A.base.id ? "_baseline" : ""}`), ...A.others.map(r => `run_${r.id}_vs_baseline_pct`), ...A.others.map(r => `run_${r.id}_like_for_like`)]];
      for (const r of A.rows) rows.push([r.category, r.test, r.label, r.unit, r.hib, ...r.cells.map(c => c.v ?? ""), ...A.others.map(o => { const c = r.cells.find(x => x.id === o.id); return c?.d ? c.d.pct.toFixed(2) : ""; }), ...A.others.map(o => { const c = r.cells.find(x => x.id === o.id); return c?.c ? (c.c.ok ? "yes" : `no: ${c.c.reasons.join("; ")}`) : ""; })]);
      download(`benchlab-compare-${runs.map(r => r.id).join("-")}.csv`, csv(rows));
      toast("Comparison exported", {sub: "Raw values, % difference vs baseline and comparability per metric."});
    });

    const init = parse(params);
    if (init.ids.length) setIds(init.ids, init.base); else { paintPicked(); paintEmpty(); }
    return {update(p) { const n = parse(p); if (n.ids.join() !== st.ids.join() || (n.base && n.base !== st.base)) setIds(n.ids, n.base); }};
  },
};

function shortName(r) {
  const t = r.test.replace(/^(cpu|mem|sto)\./, "");
  const l = r.label.replace(/\((\d+) (?:threads?|workers?)\)/gi, "$1T").replace(/\s*\([^)]*\)/g, "").replace(/\s+/g, " ").trim();
  const s = `${t} · ${l}`;
  return s.length > 44 ? `${s.slice(0, 42)}…` : s;
}
/** Diagonal hatch fill for not-like-for-like bars (texture as secondary encoding, never colour alone). */
const hatchCache = new Map();
function hatch(color) {
  if (hatchCache.has(color)) return hatchCache.get(color);
  const c = document.createElement("canvas"); c.width = c.height = 8;
  const g = c.getContext("2d");
  g.fillStyle = color; g.globalAlpha = 0.28; g.fillRect(0, 0, 8, 8); g.globalAlpha = 1;
  g.strokeStyle = color; g.lineWidth = 2; g.beginPath(); g.moveTo(-2, 10); g.lineTo(10, -2); g.moveTo(6, 10); g.lineTo(10, 6); g.moveTo(-2, 2); g.lineTo(2, -2); g.stroke();
  const p = g.createPattern(c, "repeat"); hatchCache.set(color, p); return p;
}
