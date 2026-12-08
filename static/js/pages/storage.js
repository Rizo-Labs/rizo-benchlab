// Storage: fio sequential throughput, random IOPS, mixed 70/30 and QD1 latency percentiles, with the fio parameters
// read back from each run's recorded command lines so that differing configurations are visible, not assumed.
import {html, join, setHTML, $} from "../lib/dom.js";
import {metricValue, num, plural, mb} from "../lib/format.js";
import {testOf, metric, fioArgs} from "../lib/metrics.js";
import {icon} from "../ui/icons.js";
import {empty, skeleton} from "../ui/components.js";
import {makeChart, chartCard, bindChartCard, legend, bindLegend, axisNum, logTicks} from "../ui/charts.js";
import {analysisHead, eligible, initialIds, runSelector, diffWarnings, ColorSlots} from "./analysis-common.js";

const STO_TESTS = ["sto.seq", "sto.rand", "sto.mixed", "sto.latency"];
const GROUPS = [
  {id: "sto-seq", title: "Sequential throughput", meta: "1 MiB blocks, QD16, direct I/O", unit: "MiB/s", test: "sto.seq", keys: [["read_mib", "Read"], ["write_mib", "Write"]]},
  {id: "sto-rand", title: "Random 4K IOPS", meta: "4 KiB blocks, QD32, direct I/O", unit: "IOPS", test: "sto.rand", keys: [["read_iops", "Read"], ["write_iops", "Write"]]},
  {id: "sto-mixed", title: "Mixed 70/30 random", meta: "70% read / 30% write, 4 KiB", unit: "IOPS", test: "sto.mixed", keys: [["read_iops", "Read"], ["write_iops", "Write"], ["total_iops", "Total"]]},
];
const FIO_KEYS = [["rw", "Pattern"], ["bs", "Block"], ["iodepth", "Queue depth"], ["numjobs", "Jobs"], ["ioengine", "Engine"], ["direct", "Direct I/O"], ["size", "File"], ["runtime", "Seconds"], ["rwmixread", "Read mix %"]];

export default {
  title: "Storage",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const runs = await ctx.api("/runs?limit=500");
    const pool = eligible(runs, STO_TESTS);
    const slots = new ColorSlots();
    const st = {ids: initialIds(params, pool, []), details: new Map()};
    slots.keep(st.ids);
    setHTML(root, html`<div class="page analysis storage">
      ${analysisHead("storage", {title: "Storage", sub: "fio against a disposable file in the BenchLab scratch directory, with direct I/O to bypass the guest page cache. Parameters below are read from the recorded command lines."})}
      <div id="sel"></div><div id="warn"></div><div id="body"></div></div>`);
    if (!pool.length) {
      setHTML($("#body", root), empty({glyph: "disk", title: "No storage results yet", body: "Storage tests run in the quick (random IOPS only), standard and thorough profiles.", action: html`<a class="btn primary" href="#/runner/profile:standard">${icon("play", "fill")}Run the standard profile</a>`}));
      return;
    }
    const selector = runSelector($("#sel", root), {pool, slots, getIds: () => st.ids, describe: r => `${mb(r.config.storage_mb)} file`,
      onChange: ids => { st.ids = ids; slots.keep(ids); history.replaceState(null, "", `#/storage/${ids.join(",")}`); load(); }});
    const load = async () => {
      selector.paint();
      const need = st.ids.filter(id => !st.details.has(id));
      if (need.length) { setHTML($("#body", root), skeleton("chart")); (await Promise.all(need.map(id => ctx.api(`/runs/${id}`)))).forEach(r => st.details.set(r.id, r)); }
      render();
    };

    const render = () => {
      const sel = st.ids.map(id => st.details.get(id)).filter(Boolean);
      const fio = fioContext(sel);
      const fioDiffers = fio.some(t => t.differs.length);
      setHTML($("#warn", root), html`${diffWarnings(sel, {keys: ["storage_mb", "duration"], tools: ["fio"], slots})}
        ${fioDiffers ? html`<div class="callout warn">${icon("alert")}<div><strong>fio parameters differ between runs</strong> in ${join(fio.filter(t => t.differs.length), t => html`<span class="mono">${t.test}</span> (${t.differs.map(k => FIO_KEYS.find(f => f[0] === k)?.[1] || k).join(", ")}) `)}— see the fio context table.</div></div>` : ""}`);
      const groups = GROUPS.filter(g => sel.some(r => g.keys.some(([k]) => metric(r, g.test, k) != null)));
      const lat = sel.map(r => ({r, c: slots.get(r.id), p: testOf(r, "sto.latency")?.series?.percentiles?.points})).filter(x => x.p?.length);
      setHTML($("#body", root), html`
        <div class="grid cols-3 sto-grid">${join(groups, g => html`<div id="box-${g.id}"></div>`)}</div>
        ${lat.length ? html`<div class="grid cols-2" style="margin-top:var(--sp-5)"><div id="box-lat-r"></div><div id="box-lat-w"></div></div>` : html`<div class="callout info" style="margin-top:var(--sp-5)">${icon("info")}<div>None of the selected runs include the QD1 latency test (standard and thorough profiles).</div></div>`}
        <section class="panel" style="margin-top:var(--sp-5)"><div class="panel-head"><div class="grow"><h3>fio context</h3><div class="meta">Parsed from the exact command lines each run executed${sel.length > 1 ? "; differing values are highlighted" : ""}.</div></div></div>
          <div class="table-wrap"><table class="table dense fio-table"><thead><tr><th>Test</th><th>Job</th>${sel.length > 1 ? html`<th>Run</th>` : ""}${join(FIO_KEYS, ([, l]) => html`<th>${l}</th>`)}</tr></thead>
          <tbody>${join(fio, t => join(t.jobs, (j, ji) => join(j.perRun, (pr, ri) => html`<tr class="${ri === 0 && ji === 0 ? "first" : ""}">
            ${ji === 0 && ri === 0 ? html`<td rowspan="${t.jobs.reduce((a, x) => a + x.perRun.length, 0)}" class="mono">${t.test}</td>` : ""}
            ${ri === 0 ? html`<td rowspan="${j.perRun.length}" class="mono xsmall">${j.name || "—"}</td>` : ""}
            ${sel.length > 1 ? html`<td><span class="swatch" style="--c:${slots.get(pr.id)}"></span> <span class="mono">#${pr.id}</span></td>` : ""}
            ${join(FIO_KEYS, ([k]) => html`<td class="mono xsmall${t.differs.includes(k) ? " differs" : ""}">${pr.a?.[k] ?? html`<span class="ink-4">—</span>`}</td>`)}</tr>`)))}</tbody></table></div>
          <div class="panel-foot xsmall ink-3">${icon("info")} The test file lives on the filesystem holding BenchLab’s scratch directory, is created fresh per test and is deleted afterwards. Results describe that filesystem as seen by this guest, including any virtual-disk caching on the host.</div></section>
        <section class="panel" style="margin-top:var(--sp-5)"><div class="panel-head"><h3>All storage metrics</h3>${sel.length > 1 ? html`<a class="btn ghost sm" href="#/compare/${sel.map(r => r.id).join(",")}">${icon("compare")}Compare with deltas</a>` : ""}</div>
          <div class="table-wrap"><table class="table dense"><thead><tr><th>Test</th><th>Metric</th><th>Unit</th>${join(sel, r => html`<th class="num"><span class="swatch" style="--c:${slots.get(r.id)}"></span> <span class="mono">#${r.id}</span></th>`)}</tr></thead>
          <tbody>${join(metricRows(sel), m => html`<tr><td class="mono xsmall ink-3">${m.test}</td><td>${m.label} <span class="dir" title="${m.hib ? "Higher is better" : "Lower is better"}">${m.hib ? icon("arrow-up") : html`<span class="flip">${icon("arrow-up")}</span>`}</span></td><td class="ink-3 xsmall">${m.unit}</td>
            ${join(sel, r => html`<td class="num mono">${m.values[r.id] != null ? metricValue(m.values[r.id], m.unit) : html`<span class="ink-4">—</span>`}</td>`)}</tr>`)}</tbody></table></div></section>`);
      groups.forEach(g => paintGroup(g, sel));
      if (lat.length) { paintLat("lat-r", "QD1 random read latency", "read_us", lat); paintLat("lat-w", "QD1 random write latency", "write_us", lat); }
    };

    const paintGroup = (g, sel) => {
      const box = $(`#box-${g.id}`, root), withData = sel.filter(r => g.keys.some(([k]) => metric(r, g.test, k) != null));
      setHTML(box, chartCard({id: g.id, title: g.title, meta: g.meta, legendHtml: withData.length > 1 ? legend(withData.map((r, i) => ({label: `#${r.id}`, color: slots.get(r.id), index: i}))) : ""}));
      const ch = makeChart($(`#${g.id}`, root), {type: "bar", aria: `${g.title} for ${plural(withData.length, "run")}`,
        data: {labels: g.keys.map(([, l]) => l), datasets: withData.map(r => ({label: `#${r.id}`, backgroundColor: slots.get(r.id), data: g.keys.map(([k]) => metric(r, g.test, k))}))},
        options: {scales: {y: {beginAtZero: true, title: {display: true, text: g.unit}, ticks: {callback: axisNum}}, x: {grid: {display: false}}},
          plugins: {bl: {value: dp => dp.raw == null ? "not measured" : metricValue(dp.raw, g.unit), label: dp => `${dp.dataset.label} ${g.unit}`, skip: dp => dp.raw == null,
            footer: items => { const r = withData[items[0].datasetIndex]; return r ? `${mb(r.config.storage_mb)} file · ${r.config.duration} s` : ""; }}}}}, ctx);
      if (withData.length > 1) bindLegend(box, ch);
      bindChartCard(box, g.id, () => ch, {xLabel: "Direction", unit: g.unit});
    };

    const paintLat = (id, title, key, lat) => {
      const box = $(`#box-${id}`, root), ys = lat.flatMap(x => x.p.map(q => q[key])).filter(v => v > 0);
      setHTML(box, chartCard({id, title, meta: "µs at each completion-latency percentile · log scale · 4 KiB, QD1",
        legendHtml: lat.length > 1 ? legend(lat.map((x, i) => ({label: `#${x.r.id}`, color: x.c, line: true, index: i}))) : ""}));
      const ch = makeChart($(`#${id}`, root), {type: "line", aria: `${title} percentiles`,
        data: {labels: lat[0].p.map(q => q.x), datasets: lat.map(x => ({label: `#${x.r.id}`, borderColor: x.c, backgroundColor: x.c, data: x.p.map(q => q[key])}))},
        options: {scales: {y: {type: "logarithmic", title: {display: true, text: "µs (log)"}, afterBuildTicks: a => { a.ticks = logTicks(Math.min(...ys) * 0.8, Math.max(...ys) * 1.2).map(v => ({value: v})); }, ticks: {callback: v => num(v)}}, x: {title: {display: true, text: "percentile"}}},
          plugins: {bl: {title: items => `${items[0].label} completion latency`, value: dp => `${metricValue(dp.parsed.y, "µs")} µs`, label: dp => dp.dataset.label}}}}, ctx);
      if (lat.length > 1) bindLegend(box, ch);
      bindChartCard(box, id, () => ch, {xLabel: "Percentile", unit: "µs"});
    };

    await load();
    return {update(p) { const ids = p.split(",").map(Number).filter(n => pool.some(r => r.id === n)); if (ids.length && ids.join() !== st.ids.join()) { st.ids = ids; slots.keep(ids); load(); } }};
  },
};

/** Per test: each fio job (by --name) with the arguments each selected run actually used. */
function fioContext(sel) {
  const tests = STO_TESTS.filter(t => sel.some(r => testOf(r, t)?.commands?.length));
  return tests.map(test => {
    const names = [];
    sel.forEach(r => (testOf(r, test)?.commands || []).forEach(c => { const n = fioArgs(c).name; if (!names.includes(n)) names.push(n); }));
    const jobs = names.map(name => ({name, perRun: sel.filter(r => testOf(r, test)).map(r => {
      const cmd = (testOf(r, test)?.commands || []).find(c => fioArgs(c).name === name);
      if (!cmd) return {id: r.id, a: null};
      const a = fioArgs(cmd);
      a.numjobs = (cmd.match(/--numjobs=(\S+)/) || [])[1];
      if (a.direct === "1") a.direct = "yes"; else if (a.direct === "0") a.direct = "no";
      return {id: r.id, a};
    })}));
    const differs = FIO_KEYS.map(([k]) => k).filter(k => jobs.some(j => new Set(j.perRun.map(p => p.a?.[k] ?? "—")).size > 1));
    return {test, jobs, differs};
  });
}
function metricRows(sel) {
  const rows = new Map();
  for (const r of sel) for (const test of STO_TESTS) {
    const t = testOf(r, test);
    if (t?.status !== "done") continue;
    for (const m of t.metrics || []) {
      const k = `${test}::${m.key}`;
      if (!rows.has(k)) rows.set(k, {test, label: m.label, unit: m.unit, hib: m.hib, values: {}});
      rows.get(k).values[r.id] = m.value;
    }
  }
  return [...rows.values()];
}
