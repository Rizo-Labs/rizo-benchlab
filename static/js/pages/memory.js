// Memory: pointer-chase latency against working-set size (log–log), bandwidth scaling with threads, sequential vs
// random access, and repeatability. Cache-size markers are drawn only on request and always carry their provenance:
// inside a VM the hypervisor-presented cache topology frequently does not match the physical CPU.
import {html, join, setHTML, $} from "../lib/dom.js";
import {metricValue, num, pct, int} from "../lib/format.js";
import {testOf, metric, stats, compat, COMPLETE} from "../lib/metrics.js";
import {icon} from "../ui/icons.js";
import {empty, skeleton, prov} from "../ui/components.js";
import {makeChart, chartCard, bindChartCard, legend, bindLegend, axisNum, kibLabel, logTicks} from "../ui/charts.js";
import {analysisHead, eligible, initialIds, runSelector, diffWarnings, ColorSlots} from "./analysis-common.js";

const MEM_TESTS = ["mem.latency", "mem.scaling", "mem.seq", "mem.rand", "mem.stream", "mem.stream_scaling", "mem.numa"];
const STREAM_K = ["copy", "scale", "add", "triad", "read", "write"];

export default {
  title: "Memory",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const runs = await ctx.api("/runs?limit=500");
    const pool = eligible(runs, MEM_TESTS);
    const ids = initialIds(params, pool, ["max_threads"]);
    // Cache sizes come from the inventory of the host that produced the first selected run (not simply the newest run:
    // a link to another host's run must not draw this host's caches).
    const first = pool.find(r => r.id === ids[0]) || pool[0];
    const inv = first ? await ctx.api(`/inventory?host_id=${first.host_id}`).catch(() => null) : null;
    const slots = new ColorSlots();
    const caches = parseCaches(inv?.inventory);
    const st = {ids, details: new Map(), caches: caches.length > 0 && caches.every(c => c.source === "verified")};
    slots.keep(st.ids);

    setHTML(root, html`<div class="page analysis memory">
      ${analysisHead("memory", {title: "Memory", sub: "Latency by working-set size (dependent pointer chase), sustained DRAM bandwidth (STREAM-style), NUMA locality, and cache-resident bandwidth (sysbench memory)."})}
      <div id="sel"></div><div id="warn"></div><div id="body"></div></div>`);
    if (!pool.length) {
      setHTML($("#body", root), empty({glyph: "memory", title: "No memory results yet", body: "Memory tests are included in every built-in profile except cpu-only.", action: html`<a class="btn primary" href="#/runner/profile:quick">${icon("play", "fill")}Start a quick run</a>`}));
      return;
    }
    const selector = runSelector($("#sel", root), {pool, slots, getIds: () => st.ids, describe: r => `${r.config.mem_mb} MB set · ${r.config.max_threads} threads`,
      onChange: ids => { st.ids = ids; slots.keep(ids); history.replaceState(null, "", `#/memory/${ids.join(",")}`); load(); }});

    const load = async () => {
      selector.paint();
      const need = st.ids.filter(id => !st.details.has(id));
      if (need.length) { setHTML($("#body", root), skeleton("chart")); (await Promise.all(need.map(id => ctx.api(`/runs/${id}`)))).forEach(r => st.details.set(r.id, r)); }
      render();
    };

    const render = () => {
      const sel = st.ids.map(id => st.details.get(id)).filter(Boolean);
      setHTML($("#warn", root), diffWarnings(sel, {keys: ["mem_mb", "max_threads", "duration"], tools: ["memlat", "sysbench"], slots}));
      const lat = sel.map(r => ({r, c: slots.get(r.id), p: testOf(r, "mem.latency")?.series?.latency?.points})).filter(x => x.p?.length);
      const sc = sel.map(r => ({r, c: slots.get(r.id), p: testOf(r, "mem.scaling")?.series?.scaling?.points})).filter(x => x.p?.length);
      const pat = sel.filter(r => ["mem.seq", "mem.rand"].some(t => testOf(r, t)?.status === "done"));
      const cacheSrc = [...new Set(caches.map(c => c.source))];
      setHTML($("#body", root), html`
        <div class="grid cols-main-side">
          <div id="lat-box">${lat.length ? "" : html`<div class="panel"><div class="panel-body">${empty({compact: true, glyph: "memory", title: "No latency sweep in the selected runs", body: "The latency test is in the quick, standard and thorough profiles."})}</div></div>`}</div>
          <aside class="stack">
            <section class="panel"><div class="panel-head"><h3>Latency readouts</h3></div><div class="panel-body readout-list">
              ${lat.length ? join(lat, x => { const l1 = metric(x.r, "mem.latency", "l1_ns"), dr = metric(x.r, "mem.latency", "mem_ns"), last = x.p[x.p.length - 1];
                return html`<div class="rl-row"><div class="rl-h"><span class="swatch" style="--c:${x.c}"></span><b class="mono">#${x.r.id}</b></div>
                  <div class="rl-v"><span class="eyebrow">Smallest set (${kibLabel(x.p[0].x)})</span><b class="mono">${l1 != null ? num(l1) : "—"}</b><span class="unit">ns</span></div>
                  <div class="rl-v"><span class="eyebrow">Largest set (${kibLabel(last.x)})</span><b class="mono">${dr != null ? num(dr) : "—"}</b><span class="unit">ns</span></div>
                  <div class="rl-v"><span class="eyebrow">Ratio</span><b class="mono">${l1 && dr ? `${num(dr / l1, 0)}×` : "—"}</b></div></div>`; }) : html`<p class="xsmall ink-3">No latency data.</p>`}
            </div></section>
            <section class="panel"><div class="panel-head"><h3>Cache markers</h3></div><div class="panel-body stack">
              ${caches.length ? html`<label class="switch"><input type="checkbox" id="cache-toggle" ${st.caches ? "checked" : ""}>Show reported cache sizes</label>
                <ul class="cache-list">${join(caches, c => html`<li><span class="mono">${c.level}</span> <b class="mono">${kibLabel(c.perKiB)}</b>${c.instances > 1 ? html` <span class="xsmall ink-3">per instance (${c.raw})</span>` : ""} ${prov(c.source)}</li>`)}</ul>
                <p class="xsmall ink-3">${cacheSrc.includes("hypervisor") ? "These sizes are what the hypervisor presents to this guest, not a reading of the physical CPU, so markers are off by default. Steps in the measured curve are the only evidence of real cache boundaries." : "Read directly from the operating system."}</p>`
                : html`<p class="xsmall ink-3">The hardware inventory has no cache sizes, so no markers are drawn.</p>`}
            </div></section>
          </aside>
        </div>
        <div id="dram-box" style="margin-top:var(--sp-5)"></div>
        <div class="grid cols-2" style="margin-top:var(--sp-5)">
          <div id="sc-box">${sc.length ? "" : html`<div class="panel"><div class="panel-body">${empty({compact: true, glyph: "layers", title: "No bandwidth scaling sweep", body: "Bandwidth scaling runs in the standard and thorough profiles."})}</div></div>`}</div>
          <div id="pat-box">${pat.length ? "" : html`<div class="panel"><div class="panel-body">${empty({compact: true, glyph: "memory", title: "No access-pattern results", body: "Sequential and random bandwidth tests are not in the selected runs."})}</div></div>`}</div>
        </div>
        <div id="rep-box" style="margin-top:var(--sp-5)"></div>`);
      if (lat.length) paintLatency(lat);
      if (sc.length) paintScaling(sc);
      if (pat.length) paintPatterns(pat);
      paintDram(sel);
      paintRepeat(sel);
      $("#cache-toggle", root)?.addEventListener("change", e => { st.caches = e.target.checked; paintLatency(lat); });
    };

    let latChart = null;
    const paintLatency = lat => {
      const box = $("#lat-box", root);
      latChart?.destroy();
      const xs = [...new Set(lat.flatMap(x => x.p.map(q => q.x)))].sort((a, b) => a - b), ys = lat.flatMap(x => x.p.map(q => q.ns));
      setHTML(box, chartCard({id: "mem-lat", height: "tall", title: "Latency vs working set", meta: "ns per dependent load · log–log · 4 KiB pages",
        legendHtml: legend(lat.map((x, i) => ({label: `#${x.r.id}`, color: x.c, line: true, index: i}))),
        note: st.caches ? "Dashed verticals: cache sizes as reported in the hardware inventory (* = not verified from the physical CPU). Lines join measured points only." : "Each point is a separate measurement at that working-set size; lines join measured points only."}));
      const markers = st.caches ? caches.filter(c => c.perKiB >= xs[0] && c.perKiB <= xs[xs.length - 1]) : [];
      latChart = makeChart($("#mem-lat", root), {type: "line", aria: `Memory latency against working-set size for ${lat.length} runs`, plugins: markers.length ? [cacheMarkers(markers)] : [],
        data: {datasets: lat.map(x => ({label: `#${x.r.id}`, borderColor: x.c, backgroundColor: x.c, data: x.p.map(q => ({x: q.x, y: q.ns}))}))},
        options: {scales: {
            x: {type: "logarithmic", min: xs[0], max: xs[xs.length - 1], title: {display: true, text: "working set (log₂)"}, afterBuildTicks: a => { a.ticks = xs.filter((v, i) => xs.length <= 9 || i % 2 === 0).map(v => ({value: v})); }, ticks: {callback: v => kibLabel(v), maxRotation: 0}},
            y: {type: "logarithmic", title: {display: true, text: "ns per load (log)"}, afterBuildTicks: a => { a.ticks = logTicks(Math.min(...ys) * 0.9, Math.max(...ys) * 1.1).map(v => ({value: v})); }, ticks: {callback: v => num(v)}}},
          plugins: {bl: {title: items => `Working set ${kibLabel(items[0].parsed.x)}`, value: dp => `${num(dp.parsed.y)} ns`, label: dp => dp.dataset.label, xText: kibLabel,
            footer: () => markers.length ? `Markers: ${markers.map(m => `${m.level} ${kibLabel(m.perKiB)} (${m.source})`).join(" · ")}` : ""}}}},
        ctx);
      bindLegend(box, latChart);
      bindChartCard(box, "mem-lat", () => latChart, {xLabel: "Working set", unit: "ns", format: v => v == null ? "—" : num(v)});
    };

    const paintScaling = sc => {
      const box = $("#sc-box", root), xs = [...new Set(sc.flatMap(x => x.p.map(q => q.x)))].sort((a, b) => a - b);
      setHTML(box, chartCard({id: "mem-sc", title: "Cache-resident bandwidth vs threads", meta: "sysbench memory, sequential read, 1 MiB blocks · mostly served from CPU caches, not DRAM", legendHtml: sc.length > 1 ? legend(sc.map((x, i) => ({label: `#${x.r.id}`, color: x.c, line: true, index: i}))) : ""}));
      const ch = makeChart($("#mem-sc", root), {type: "line", aria: "Memory bandwidth against thread count",
        data: {datasets: sc.map(x => ({label: `#${x.r.id}`, borderColor: x.c, backgroundColor: x.c, data: x.p.map(q => ({x: q.x, y: q.mib_s}))}))},
        options: {scales: {x: {type: "linear", min: xs[0], max: xs[xs.length - 1], title: {display: true, text: "threads"}, afterBuildTicks: a => { a.ticks = xs.map(v => ({value: v})); }, ticks: {callback: v => int(v)}},
          y: {beginAtZero: true, title: {display: true, text: "MiB/s"}, ticks: {callback: axisNum}}},
          plugins: {bl: {title: items => `${items[0].parsed.x} threads`, value: dp => metricValue(dp.parsed.y, "MiB/s"), label: dp => `${dp.dataset.label} MiB/s`,
            footer: items => { const p = sc[items[0].datasetIndex]?.p, q = p?.find(z => z.x === items[0].parsed.x); return q?.speedup ? `${num(q.speedup, 2)}× the 1-thread bandwidth` : ""; }}}}}, ctx);
      if (sc.length > 1) bindLegend(box, ch);
      bindChartCard(box, "mem-sc", () => ch, {xLabel: "Threads", unit: "MiB/s"});
    };

    const paintPatterns = runs => {
      const box = $("#pat-box", root);
      const cats = [
        {label: "Seq read · 1T", t: "mem.seq", k: () => "read_1"}, {label: "Seq read · all", t: "mem.seq", k: r => `read_${r.config.max_threads}`},
        {label: "Seq write · 1T", t: "mem.seq", k: () => "write_1"}, {label: "Seq write · all", t: "mem.seq", k: r => `write_${r.config.max_threads}`},
        {label: "Rand read · 1T", t: "mem.rand", k: () => "read_1"}, {label: "Rand read · all", t: "mem.rand", k: r => `read_${r.config.max_threads}`},
        {label: "Rand write · 1T", t: "mem.rand", k: () => "write_1"}, {label: "Rand write · all", t: "mem.rand", k: r => `write_${r.config.max_threads}`},
      ].filter(c => runs.some(r => metric(r, c.t, c.k(r)) != null));
      setHTML(box, chartCard({id: "mem-pat", title: "Sequential vs random (cache-resident)", meta: "sysbench memory · MiB/s · 1 MiB sequential blocks, 4 KiB random blocks · “all” = the run’s maximum threads",
        legendHtml: runs.length > 1 ? legend(runs.map((r, i) => ({label: `#${r.id} (${r.config.max_threads}T)`, color: slots.get(r.id), index: i}))) : ""}));
      const ch = makeChart($("#mem-pat", root), {type: "bar", aria: "Sequential and random memory bandwidth",
        data: {labels: cats.map(c => c.label), datasets: runs.map(r => ({label: `#${r.id}`, backgroundColor: slots.get(r.id), data: cats.map(c => metric(r, c.t, c.k(r)))}))},
        options: {scales: {y: {beginAtZero: true, title: {display: true, text: "MiB/s"}, ticks: {callback: axisNum}}, x: {grid: {display: false}, ticks: {maxRotation: 45, autoSkip: false, font: {size: 11}}}},
          plugins: {bl: {value: dp => dp.raw == null ? "not measured" : metricValue(dp.raw, "MiB/s"), label: dp => `${dp.dataset.label} MiB/s`, skip: dp => dp.raw == null}}}}, ctx);
      if (runs.length > 1) bindLegend(box, ch);
      bindChartCard(box, "mem-pat", () => ch, {xLabel: "Pattern", unit: "MiB/s"});
    };

    // DRAM: STREAM-style kernels sized well beyond the last-level cache, NUMA local vs remote, and cache plateaus
    // inferred from the latency sweep. Each block states what was measured and how.
    const paintDram = sel => {
      const st_ = sel.filter(r => testOf(r, "mem.stream")?.status === "done");
      const nu = sel.filter(r => testOf(r, "mem.numa")?.status === "done");
      const nuSkip = sel.map(r => testOf(r, "mem.numa")).find(t => t?.status === "skipped");
      const pl = sel.map(r => ({r, a: testOf(r, "mem.latency")?.series?.latency?.analysis})).filter(x => x.a?.plateaus?.length);
      const ss = sel.map(r => ({r, c: slots.get(r.id), p: testOf(r, "mem.stream_scaling")?.series?.scaling?.points})).filter(x => x.p?.length);
      if (!st_.length && !nu.length && !pl.length && !ss.length && !nuSkip) {
        setHTML($("#dram-box", root), html`<div class="callout info compact">${icon("info")}<div>None of the selected runs measured DRAM bandwidth. The sysbench memory charts below are cache-resident; add <b>Sustained DRAM bandwidth (STREAM-style)</b> to a run (standard and thorough profiles include it) for main-memory throughput.</div></div>`);
        return;
      }
      setHTML($("#dram-box", root), html`<div class="grid cols-2">
        <section class="panel"><div class="panel-head"><div class="grow"><h3>${icon("memory")}Sustained DRAM bandwidth</h3><div class="meta">STREAM-style kernels · methodology 2: arrays ≥4× the physical cache bound, pinned threads, best repetition per trial and median over trials · MB/s (10⁶ bytes, STREAM byte counting) · each run is classified from what it recorded</div></div></div>
          ${st_.length ? html`<div class="table-wrap"><table class="table dense"><thead><tr><th>Run</th>${join(STREAM_K, k => html`<th class="num">${k[0].toUpperCase() + k.slice(1)}</th>`)}<th class="num">Set</th><th class="num">Threads</th><th>Qualification</th></tr></thead><tbody>
            ${join(st_, r => { const t = testOf(r, "mem.stream"); return html`<tr><td><span class="swatch" style="--c:${slots.get(r.id)}"></span> <a class="mono" href="#/results/${r.id}">#${r.id}</a> <span class="xsmall ink-3">${r.host}</span></td>
              ${join(STREAM_K, k => { const v = metric(r, "mem.stream", `${k}_mbs`); return html`<td class="num mono">${v == null ? "—" : metricValue(v, "MB/s")}</td>`; })}
              <td class="num mono">${t.params?.working_set_mib ? `${int(t.params.working_set_mib)} MiB` : "—"}</td><td class="num mono">${t.params?.threads ?? "—"}</td>
              <td>${qualTag(r, "mem.stream")}</td></tr>`; })}</tbody></table></div>`
            : html`<div class="panel-body"><p class="xsmall ink-3">No STREAM-style result in the selected runs.</p></div>`}
          ${ss.length ? html`<div class="panel-body"><div class="eyebrow">Triad scaling</div><ul class="plain">${join(ss, x => { const pk = metric(x.r, "mem.stream_scaling", "peak_triad"), sat = metric(x.r, "mem.stream_scaling", "sat_threads"), one = metric(x.r, "mem.stream_scaling", "single_triad");
              return html`<li><span class="swatch" style="--c:${x.c}"></span> <span class="mono">#${x.r.id}</span> peak <b class="mono">${metricValue(pk, "MB/s")}</b> MB/s · 1 thread ${metricValue(one, "MB/s")} MB/s · 90% of peak at <b class="mono">${sat ?? "—"}</b> threads ${qualTag(x.r, "mem.stream_scaling")}</li>`; })}</ul></div>` : ""}
          ${memFlags(sel).length ? html`<div class="panel-body stack">${join(memFlags(sel), ({r, f}) => html`<div class="callout ${f.level} compact">${icon(f.level === "info" ? "info" : "alert")}<div class="xsmall"><span class="mono">#${r.id}</span> ${f.text}</div></div>`)}</div>` : ""}
        </section>
        <div class="stack">
          <section class="panel"><div class="panel-head"><h3>${icon("layers")}NUMA locality</h3></div><div class="panel-body">
            ${nu.length ? html`<table class="table dense"><thead><tr><th>Run</th><th class="num">Local triad</th><th class="num">Remote triad</th><th class="num">Remote/local</th><th class="num">Local ns</th><th class="num">Remote ns</th></tr></thead><tbody>
              ${join(nu, r => html`<tr><td class="mono">#${r.id}</td><td class="num mono">${metricValue(metric(r, "mem.numa", "local_triad"), "MB/s")}</td><td class="num mono">${metricValue(metric(r, "mem.numa", "remote_triad"), "MB/s")}</td>
                <td class="num mono">${pct(metric(r, "mem.numa", "remote_bw_ratio"), 0)}</td><td class="num mono">${num(metric(r, "mem.numa", "local_ns"))}</td><td class="num mono">${num(metric(r, "mem.numa", "remote_ns"))}</td></tr>`)}</tbody></table>`
              : html`<p class="xsmall ink-3">${nuSkip ? `Skipped: ${nuSkip.error || "only one NUMA node is visible"}.` : "Not measured in the selected runs."} A guest usually sees a single virtual NUMA node regardless of the physical topology.</p>`}</div></section>
          <section class="panel"><div class="panel-head"><h3>${icon("target")}Cache plateaus <span class="tag">inferred</span></h3></div><div class="panel-body">
            ${pl.length ? html`${join(pl, x => html`<div class="plateaus"><div class="xsmall"><span class="swatch" style="--c:${slots.get(x.r.id)}"></span> <span class="mono">#${x.r.id}</span></div>
              <ol class="plain">${join(x.a.plateaus, (p, i) => html`<li><span class="mono">${kibLabel(p.from_kb)}–${kibLabel(p.to_kb)}</span> ≈ <b class="mono">${num(p.median_ns)}</b> ns <span class="xsmall ink-3">(${i === x.a.plateaus.length - 1 && x.a.plateaus.length > 1 ? "beyond caches / DRAM" : `level ${i + 1}`}, ${p.points} points)</span></li>`)}</ol></div>`)}<p class="xsmall ink-3">${pl[0].a.method}. Boundaries are where the measured curve steps up; they are evidence of the real hierarchy, unlike reported cache sizes inside a VM.</p>`
              : html`<p class="xsmall ink-3">Needs a latency sweep with at least three working-set sizes.</p>`}</div></section>
        </div></div>`);
    };

    // Qualification computed by the server from what each run recorded (benchlab/memassess.py).
    const qualTag = (r, test) => { const c = r.assessment?.classification?.[test]; if (!c) return "";
      const bad = ["implausible", "cache-assisted"].includes(c); return html`<span class="tag ${c === "implausible" ? "crit-ink" : bad ? "warn-ink" : ""}">${c}</span>`; };
    const memFlags = sel => sel.flatMap(r => (r.assessment?.flags || []).filter(f => f.level !== "info" && ["mem.stream", "mem.stream_scaling", "mem.numa"].includes(f.test)).map(f => ({r, f})));

    const paintRepeat = sel => {
      // Repeatability over every completed run measured like the most recent selected one (same host and parameters).
      const ref = sel[sel.length - 1];
      if (!ref) return;
      const defs = [
        {label: "Sequential read, all threads", test: "mem.seq", key: r => `read_${r.config.max_threads}`, unit: "MiB/s", params: ["max_threads"], tool: "sysbench"},
        {label: "Peak read bandwidth (scaling)", test: "mem.scaling", key: () => "peak_bw", unit: "MiB/s", params: ["max_threads"], tool: "sysbench"},
        {label: "DRAM triad (STREAM-style)", test: "mem.stream", key: () => "triad_mbs", unit: "MB/s", params: ["max_threads", "stream_mb", "repeats"], tool: "membw"},
        {label: "Latency, smallest set", test: "mem.latency", key: () => "l1_ns", unit: "ns", params: ["mem_mb"], tool: "memlat"},
        {label: "Latency, largest set", test: "mem.latency", key: () => "mem_ns", unit: "ns", params: ["mem_mb"], tool: "memlat"},
      ];
      const rows = defs.map(d => {
        const comp = runs.filter(r => COMPLETE.includes(r.status) && compat(r, ref, d).ok).map(r => metric(r, d.test, d.key(r))).filter(v => v != null);
        return {d, s: stats(comp)};
      }).filter(x => x.s);
      setHTML($("#rep-box", root), rows.length ? html`<section class="panel"><div class="panel-head"><div class="grow"><h3>Repeatability</h3>
        <div class="meta">All completed runs on ${ref.host} with the same parameters as #${ref.id}. Coefficient of variation needs at least three runs.</div></div></div>
        <div class="table-wrap"><table class="table dense"><thead><tr><th>Metric</th><th class="num">Runs</th><th class="num">Mean</th><th class="num">Min</th><th class="num">Max</th><th class="num">Spread</th><th class="num">CV</th></tr></thead>
        <tbody>${join(rows, ({d, s}) => html`<tr><td>${d.label}</td><td class="num mono">${s.n}</td><td class="num mono">${metricValue(s.mean, d.unit)} <span class="unit">${d.unit}</span></td>
          <td class="num mono">${metricValue(s.min, d.unit)}</td><td class="num mono">${metricValue(s.max, d.unit)}</td><td class="num mono">${s.n > 1 ? pct((s.max - s.min) / s.mean * 100, 1) : "—"}</td>
          <td class="num mono">${s.cv == null ? html`<span class="ink-4" title="Needs 3 or more runs">n &lt; 3</span>` : html`<span class="${s.cv > 5 ? "warn-ink" : ""}">${pct(s.cv, 1)}</span>`}</td></tr>`)}</tbody></table></div></section>` : "");
    };

    await load();
    return {update(p) { const ids = p.split(",").map(Number).filter(n => pool.some(r => r.id === n)); if (ids.length && ids.join() !== st.ids.join()) { st.ids = ids; slots.keep(ids); load(); } }};
  },
};

/** Parse inventory cache facts like "48 MiB (12 instances)" into per-instance KiB, keeping the provenance. */
function parseCaches(inv) {
  const facts = inv?.sections?.flatMap(s => s.facts) || [];
  const mult = {KiB: 1, MiB: 1024, GiB: 1048576, K: 1, M: 1024};
  return facts.filter(f => /^L[123][di]?\s*cache$/i.test(f.label) && f.source !== "unavailable" && !/^L1i/i.test(f.label)).map(f => {
    const m = String(f.value).match(/([\d.]+)\s*(KiB|MiB|GiB|K|M)\b(?:.*?\((\d+)\s*instances?\))?/);
    if (!m) return null;
    const total = Number(m[1]) * mult[m[2]], inst = Number(m[3] || 1);
    return {level: f.label.replace(/\s*cache/i, ""), perKiB: total / inst, instances: inst, raw: String(f.value), source: f.source};
  }).filter(Boolean);
}
/** Vertical dashed markers at reported cache sizes, labelled with level and provenance. */
function cacheMarkers(markers) {
  return {id: "cache-markers", afterDatasetsDraw(chart) {
    const {ctx: g, chartArea: a, scales: {x}} = chart;
    g.save(); g.setLineDash([4, 4]); g.strokeStyle = "rgba(160,170,184,0.55)"; g.fillStyle = "#b3bcc8"; g.font = "500 11px 'Plex Mono', monospace"; g.textAlign = "left";
    markers.forEach(m => {
      const px = x.getPixelForValue(m.perKiB);
      if (px < a.left || px > a.right) return;
      g.beginPath(); g.moveTo(Math.round(px) + 0.5, a.top); g.lineTo(Math.round(px) + 0.5, a.bottom); g.stroke();
      g.fillText(`${m.level}${m.source !== "verified" ? "*" : ""}`, Math.min(px + 4, a.right - 30), a.top + 12);
    });
    g.restore();
  }};
}
