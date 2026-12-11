// CPU scaling: throughput, speed-up and parallel efficiency against thread count for one or more runs, each against
// its own measured 1-thread point. The ideal line is arithmetic (1-thread × n), drawn dashed and never mistaken for data.
import {html, join, setHTML, $} from "../lib/dom.js";
import {compact, metricValue, num, pct, plural, int} from "../lib/format.js";
import {testOf} from "../lib/metrics.js";
import {icon} from "../ui/icons.js";
import {empty, skeleton, seg, bindSeg} from "../ui/components.js";
import {makeChart, chartCard, bindChartCard, legend, bindLegend, axisNum, REF, GRID} from "../ui/charts.js";
import {analysisHead, eligible, initialIds, runSelector, diffWarnings, ColorSlots} from "./analysis-common.js";

const MODES = [{value: "throughput", label: "Throughput"}, {value: "speedup", label: "Speed-up"}, {value: "efficiency", label: "Efficiency"}];
// Two different workloads, never mixed on one chart: sysbench (Linux) and the native integer kernel (Linux, Windows, macOS).
const SOURCES = {
  sysbench: {test: "cpu.scaling", unit: "events/s", short: "ev/s", tool: "sysbench", rate: q => q.eps, label: "sysbench",
    sub: "How throughput grows as worker threads are added (sysbench cpu, prime 20000).", sample: "sysbench sample"},
  native: {test: "cpu.native_scaling", unit: "ops/s", short: "ops/s", tool: "cpubench", rate: q => q.ops, label: "Native",
    sub: "How throughput grows as workers are added (native xorshift64 integer kernel; pinned one per core first, sockets alternating, SMT siblings last; macOS scheduler-managed).", sample: "native kernel sample"},
};

export default {
  title: "CPU scaling",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const runs = await ctx.api("/runs?limit=500");
    const pools = {sysbench: eligible(runs, ["cpu.scaling"]), native: eligible(runs, ["cpu.native_scaling"])};
    const want = (params || "").split(",").map(Number).filter(Boolean);
    const srcKey = (params || "").startsWith("native") || (!pools.sysbench.length && pools.native.length)
      || (want.length && want.every(id => pools.native.some(r => r.id === id)) && !want.some(id => pools.sysbench.some(r => r.id === id)))
      || (pools.native[0] && pools.sysbench[0] && !want.length && pools.native[0].id > pools.sysbench[0].id) ? "native" : "sysbench";
    const SRC = SOURCES[srcKey];
    const pool = pools[srcKey];
    const slots = new ColorSlots();
    const st = {ids: initialIds((params || "").replace(/^native:?/, ""), pool, ["max_threads"]), mode: "throughput", ideal: true, details: new Map()};
    slots.keep(st.ids);
    const other = srcKey === "native" ? "sysbench" : "native";
    const switcher = pools[other].length ? html`<a class="btn ghost sm" href="#/cpu/${other === "native" ? "native" : ""}">${icon("scaling")}Show ${SOURCES[other].label} scaling (${pools[other].length} runs)</a>` : "";

    setHTML(root, html`<div class="page analysis cpu">
      ${analysisHead("cpu", {title: `CPU scaling · ${SRC.label}`, sub: `${SRC.sub} Speed-up and efficiency are relative to each run’s own measured 1-worker point.`})}
      ${switcher ? html`<div class="toolbar">${switcher}</div>` : ""}
      <div id="sel"></div><div id="warn"></div><div id="body"></div></div>`);
    if (!pool.length) {
      setHTML($("#body", root), empty({glyph: "scaling", title: "No scaling data yet", body: "The CPU scaling test is part of the standard, thorough and cpu-only profiles. It measures throughput at 1, 2, 4 … up to the maximum thread count.",
        action: html`<a class="btn primary" href="#/runner/profile:cpu-only">${icon("play", "fill")}Run the CPU profile</a>`}));
      return;
    }
    const selector = runSelector($("#sel", root), {pool, slots, getIds: () => st.ids, describe: r => `${r.config.max_threads} threads · ${r.config.duration} s`,
      onChange: ids => { st.ids = ids; slots.keep(ids); history.replaceState(null, "", `#/cpu/${srcKey === "native" ? "native:" : ""}${ids.join(",")}`); load(); }});

    const load = async () => {
      selector.paint();
      const need = st.ids.filter(id => !st.details.has(id));
      if (need.length) {
        setHTML($("#body", root), skeleton("chart"));
        const got = await Promise.all(need.map(id => ctx.api(`/runs/${id}`)));
        got.forEach(r => st.details.set(r.id, r));
      }
      render();
    };

    const render = () => {
      const sel = st.ids.map(id => st.details.get(id)).filter(Boolean);
      const data = sel.map(r => ({r, c: slots.get(r.id), p: (testOf(r, SRC.test)?.series?.scaling?.points || []).map(q => ({...q, eps: SRC.rate(q)}))})).filter(x => x.p.length);
      setHTML($("#warn", root), diffWarnings(sel, {keys: ["max_threads", "duration"], tools: [SRC.tool], slots}));
      const maxX = Math.max(...data.flatMap(d => d.p.map(q => q.x)));
      const summary = data.map(d => {
        const one = d.p.find(q => q.x === 1), peak = d.p.reduce((a, q) => q.eps > a.eps ? q : a, d.p[0]), last = d.p[d.p.length - 1];
        const knee = d.p.find(q => q.efficiency < 90);
        return {...d, one, peak, last, knee};
      });
      // native ops/s run to ten digits: compact in the KPI card (exact value on hover), full in the table
      const kpi = v => html`<b class="mono" title="${metricValue(v, SRC.unit)} ${SRC.short}">${v >= 1e7 ? compact(v) : metricValue(v, SRC.unit)}</b>`;
      setHTML($("#body", root), html`
        <section class="scale-kpis reveal">${join(summary, s => html`<div class="panel sk" style="--c:${s.c}">
          <div class="sk-head"><span class="swatch" style="--c:${s.c}"></span><b class="mono">#${s.r.id}</b><span class="ink-3 truncate">${s.r.label || s.r.profile}</span></div>
          <div class="sk-grid">
            <div><span class="eyebrow">1 thread</span>${s.one ? kpi(s.one.eps) : html`<b class="mono">—</b>`}<span class="unit">${SRC.short}</span></div>
            <div><span class="eyebrow">Peak</span>${kpi(s.peak.eps)}<span class="unit">${SRC.short} @ ${s.peak.x}T</span></div>
            <div><span class="eyebrow">Speed-up @ ${s.last.x}T</span><b class="mono">${num(s.last.speedup, 2)}×</b><span class="unit">of ${s.last.x}× ideal</span></div>
            <div><span class="eyebrow">Efficiency @ ${s.last.x}T</span><b class="mono">${pct(s.last.efficiency, 0)}</b><span class="unit">${s.knee ? `below 90% from ${s.knee.x}T` : "≥ 90% throughout"}</span></div>
          </div></div>`)}</section>
        <div class="toolbar chart-tools">${seg(MODES, st.mode, {label: "Chart metric", name: "mode"})}
          <label class="switch"><input type="checkbox" id="ideal" ${st.ideal ? "checked" : ""}>Ideal linear scaling</label>
          <span class="grow"></span><span class="xsmall ink-3">${plural(data.length, "run")} · thread ladder 1 → ${maxX}</span></div>
        <div class="grid cols-main-side">
          <div id="main-chart"></div>
          <div id="marg-chart"></div>
        </div>
        <section class="panel" style="margin-top:var(--sp-5)"><div class="panel-head"><div class="grow"><h3>Diminishing returns</h3>
          <div class="meta">Marginal gain = extra ${SRC.unit} per added worker, as a share of the run’s own 1-thread throughput. 100% means each new thread adds as much as the first.</div></div></div>
          <div class="table-wrap"><table class="table dense dr-table"><thead><tr><th>Threads</th>${join(summary, s => html`<th class="num" colspan="4"><span class="swatch" style="--c:${s.c}"></span> <span class="mono">#${s.r.id}</span></th>`)}</tr>
            <tr class="sub-head"><th></th>${join(summary, () => html`<th class="num">${SRC.unit}</th><th class="num">speed-up</th><th class="num">efficiency</th><th class="num">marginal</th>`)}</tr></thead>
            <tbody>${join(threadsOf(data), x => html`<tr><td class="mono">${x}</td>${join(summary, s => { const i = s.p.findIndex(q => q.x === x), q = s.p[i]; if (!q) return html`<td class="num ink-4" colspan="4">not measured</td>`;
              const m = marginal(s.p, i);
              return html`<td class="num mono">${metricValue(q.eps, SRC.unit)}${q.smt_shared_cores ? html` <span class="tag" title="${q.smt_shared_cores} cores ran two workers (SMT siblings)">SMT</span>` : ""}</td><td class="num mono">${num(q.speedup, 2)}×</td><td class="num mono${q.efficiency < 75 ? " crit-ink" : q.efficiency < 90 ? " warn-ink" : ""}">${pct(q.efficiency, 1)}</td><td class="num mono">${m == null ? "—" : pct(m, 0)}</td>`; })}</tr>`)}</tbody></table></div>
          <div class="panel-foot xsmall ink-3">${icon("info")} Each point is one ${sel[0]?.config.duration ?? "—"} s ${SRC.sample}${new Set(sel.map(r => r.config.duration)).size > 1 ? " (durations differ between runs)" : ""}. ${sel.map(r => r.config.max_threads).every(v => v === sel[0].config.max_threads) ? `${sel[0].config.max_threads} logical CPUs were visible to the guest.` : "Runs used different maximum thread counts."} The page reports what was measured; it does not attribute efficiency loss to a cause (SMT sharing, host contention and turbo behaviour can all contribute).</div></section>`);
      bindSeg(root, "mode", v => { st.mode = v; paintMain(data); });
      $("#ideal", root).addEventListener("change", e => { st.ideal = e.target.checked; paintMain(data); });
      paintMain(data); paintMarginal(data);
    };

    let mainChart = null;
    const paintMain = data => {
      const box = $("#main-chart", root);
      mainChart?.destroy();
      const yOf = {throughput: q => q.eps, speedup: q => q.speedup, efficiency: q => q.efficiency}[st.mode];
      const unit = {throughput: SRC.unit, speedup: "×", efficiency: "%"}[st.mode];
      const maxX = Math.max(...data.flatMap(d => d.p.map(q => q.x)));
      const ds = data.map(d => ({label: `#${d.r.id}`, key: d.r.id, borderColor: d.c, backgroundColor: d.c, data: d.p.map(q => ({x: q.x, y: yOf(q)}))}));
      const ideal = [];
      if (st.ideal) {
        if (st.mode === "throughput") data.forEach(d => { const one = d.p.find(q => q.x === 1); if (one) ideal.push({label: `Ideal #${d.r.id}`, key: `i${d.r.id}`, ideal: true, noTable: true, borderColor: d.c + "80", borderDash: [5, 5], borderWidth: 1.5, pointRadius: 0, pointHoverRadius: 0, data: [{x: 1, y: one.eps}, {x: maxX, y: one.eps * maxX}]}); });
        else ideal.push({label: st.mode === "speedup" ? "Ideal (n×)" : "Ideal (100%)", key: "ideal", ideal: true, noTable: true, borderColor: REF, borderDash: [5, 5], borderWidth: 1.5, pointRadius: 0, pointHoverRadius: 0,
          data: st.mode === "speedup" ? [{x: 1, y: 1}, {x: maxX, y: maxX}] : [{x: 1, y: 100}, {x: maxX, y: 100}]});
      }
      const items = ds.map((d, i) => ({label: d.label, color: d.borderColor, line: true, index: i}));
      if (ideal.length) items.push({label: st.mode === "throughput" ? "Ideal (1-thread × n)" : ideal[0].label, color: REF, line: true, dash: true, index: ds.length});
      setHTML(box, chartCard({id: "scale-main", height: "tall", title: {throughput: "Throughput vs threads", speedup: "Speed-up vs threads", efficiency: "Parallel efficiency vs threads"}[st.mode],
        meta: {throughput: `${SRC.unit}, all workers`, speedup: "throughput ÷ 1-thread throughput (same run)", efficiency: "speed-up ÷ thread count"}[st.mode],
        legendHtml: legend(items, {toggle: true})}));
      // ideal datasets for throughput share one legend entry: toggle them together
      const chart = makeChart($("#scale-main", root), {type: "line", aria: `${MODES.find(m => m.value === st.mode).label} against thread count for ${data.length} runs`,
        data: {datasets: [...ds, ...ideal]},
        options: {scales: {x: {type: "linear", min: 1, max: maxX, title: {display: true, text: "threads"}, afterBuildTicks: a => { a.ticks = threadsOf(data).map(v => ({value: v})); }, ticks: {callback: v => int(v)}},
          y: {beginAtZero: st.mode !== "efficiency", min: st.mode === "efficiency" ? Math.max(0, Math.floor(Math.min(...data.flatMap(d => d.p.map(q => q.efficiency))) / 10) * 10 - 10) : undefined,
            max: st.mode === "efficiency" ? 105 : undefined, title: {display: true, text: unit === "×" ? "speed-up (×)" : unit}, ticks: {callback: v => st.mode === "throughput" ? axisNum(v) : st.mode === "speedup" ? `${num(v, v % 1 ? 1 : 0)}×` : `${v}%`}}},
          plugins: {bl: {title: items => `${items[0].parsed.x} threads`, skip: dp => dp.dataset.ideal,
            value: dp => st.mode === "throughput" ? metricValue(dp.parsed.y, SRC.unit) : st.mode === "speedup" ? `${num(dp.parsed.y, 2)}×` : pct(dp.parsed.y, 1),
            label: dp => `${dp.dataset.label}${st.mode === "throughput" ? ` ${SRC.unit}` : ""}`,
            footer: items => { const x = items[0].parsed.x; return st.mode === "throughput" ? `Ideal at ${x} threads = 1-thread × ${x}` : st.mode === "speedup" ? `Ideal ${x}×` : "Ideal 100%"; }}}}}, ctx);
      mainChart = chart;
      box.onclick = e => {   // assigned (not added) so repeated repaints never stack handlers
        const b = e.target.closest(".legend [data-ds]");
        if (!b) return;
        const i = Number(b.dataset.ds), on_ = b.getAttribute("aria-pressed") !== "true";
        b.setAttribute("aria-pressed", String(on_));
        if (i === ds.length) chart.data.datasets.forEach((d, j) => { if (d.ideal) chart.setDatasetVisibility(j, on_); });
        else chart.setDatasetVisibility(i, on_);
        chart.update();
      };
      bindChartCard(box, "scale-main", () => chart, {xLabel: "Threads", unit: unit === "×" ? "speed-up ×" : unit, format: v => v == null ? "—" : st.mode === "throughput" ? metricValue(v, SRC.unit) : num(v, 2)});
    };

    const paintMarginal = data => {
      const box = $("#marg-chart", root), xs = threadsOf(data).slice(1);
      setHTML(box, chartCard({id: "scale-marg", height: "tall", title: "Marginal gain per added thread", meta: "% of the run’s 1-thread throughput (derived from adjacent measured points)",
        legendHtml: data.length > 1 ? legend(data.map((d, i) => ({label: `#${d.r.id}`, color: d.c, index: i}))) : ""}));
      const chart = makeChart($("#scale-marg", root), {type: "bar", aria: "Marginal throughput gain per added thread",
        data: {labels: xs.map(x => `${x}T`), datasets: data.map(d => ({label: `#${d.r.id}`, backgroundColor: d.c, data: xs.map(x => { const i = d.p.findIndex(q => q.x === x); return i > 0 ? marginal(d.p, i) : null; })}))},
        options: {scales: {y: {beginAtZero: true, suggestedMax: 110, title: {display: true, text: "% of 1-thread"}, ticks: {callback: v => `${v}%`}, grid: {color: c => c.tick.value === 100 ? "#3a4350" : GRID}}, x: {grid: {display: false}, title: {display: true, text: "step to thread count"}}},
          plugins: {bl: {title: items => `Step to ${xs[items[0].dataIndex]} threads`, value: dp => dp.raw == null ? "—" : pct(dp.raw, 0), label: dp => `${dp.dataset.label} per added thread`, skip: dp => dp.raw == null}}}}, ctx);
      if (data.length > 1) bindLegend(box, chart);
      bindChartCard(box, "scale-marg", () => chart, {xLabel: "Step", unit: "% of 1-thread", format: v => v == null ? "—" : pct(v, 0)});
    };

    await load();
    return {update(p) { const ids = p.split(",").map(Number).filter(n => pool.some(r => r.id === n)); if (ids.length && ids.join() !== st.ids.join()) { st.ids = ids; slots.keep(ids); load(); } }};
  },
};

const threadsOf = data => [...new Set(data.flatMap(d => d.p.map(q => q.x)))].sort((a, b) => a - b);
/** Extra throughput per added thread between point i-1 and i, as % of the 1-thread throughput. */
function marginal(p, i) {
  if (i <= 0) return null;
  const one = p.find(q => q.x === 1);
  if (!one || !one.eps) return null;
  return (p[i].eps - p[i - 1].eps) / (p[i].x - p[i - 1].x) / one.eps * 100;
}
