// Domain logic: metric lookup, comparability, deltas that respect lower-is-better, repeatability and data-derived insights.
// Nothing here invents a value: every function returns null/"unknown" when the measurement does not exist.
import {num, pct, signedPct, metricValue, plural, duration} from "./format.js";

export const SERIES = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#0ca30c", "#9085e9", "#e66767"];
export const CATS = {cpu: {label: "CPU", icon: "cpu"}, memory: {label: "Memory", icon: "memory"}, storage: {label: "Storage", icon: "disk"}};
// CATS are the categories every agent has always measured (overview, trends and insights are built on them).
// RUN_CATS adds what an agent can also be asked to run; ALL_CATS adds what is measured from a browser instead.
export const RUN_CATS = {...CATS, gpu: {label: "GPU compute", icon: "bolt"}};
export const ALL_CATS = {...RUN_CATS, browser: {label: "Browser rendering", icon: "activity"}};
export const CAT_PREFIX = {cpu: ["cpu.", "mac.cpu", "mac.compress", "mac.crypto"], memory: ["mem."], storage: ["sto.", "mac.storage"], gpu: ["gpu."], browser: ["web."]};
export const TERMINAL = ["done", "partial", "failed", "cancelled", "interrupted", "timeout", "unavailable"];
export const COMPLETE = ["done", "partial"];
export const ACTIVE = ["queued", "dispatched", "running"];
export const STATUS_LABEL = {done: "Completed", partial: "Partial", failed: "Failed", cancelled: "Cancelled", interrupted: "Interrupted",
  running: "Running", queued: "Queued", dispatched: "Dispatched", timeout: "Timed out", cancelling: "Cancelling",
  unavailable: "Host unavailable", skipped: "Skipped", idle: "Online", busy: "Busy", offline: "Offline", revoked: "Revoked",
  disabled: "Disabled", pending: "Awaiting enrolment", removed: "Removed", legacy: "Legacy (local)", browser: "Browser only"};
export const PARAM_LABEL = {duration: "Sample duration", max_threads: "Max threads", storage_mb: "Storage test file", mem_mb: "Memory working set", stream_mb: "STREAM array size", repeats: "Repeated trials"};
export const GPU_PARAM_LABEL = {gpu_device: "GPU device", power_preference: "GPU preference"};
export const fmtParam = (k, v) => k === "gpu_device" ? (v == null || v === -1 ? "automatic" : `index ${v}`) : v == null ? (k === "repeats" ? "1" : "—") : k === "duration" ? `${v} s` : k === "stream_mb" && !v ? "auto" : ["storage_mb", "mem_mb", "stream_mb"].includes(k) ? `${v} MB` : String(v);

export const testOf = (run, id) => run?.tests?.find(t => t.test_id === id);
export function metric(run, testId, key) {
  const t = testOf(run, testId);
  if (!t || t.status !== "done") return null;
  const m = (t.metrics || []).find(m => m.key === key);
  return m && Number.isFinite(m.value) ? m.value : null;
}
export const runTitle = r => r.label ? r.label : `${r.profile || "custom"} run`;
export const isComplete = r => COMPLETE.includes(r.status);
export const testsDone = r => r.tests.filter(t => t.status === "done").length;
export const runDuration = r => r.started && r.finished ? r.finished - r.started : null;
export const toolVersion = (r, tool) => r?.env?.tool_versions?.[tool] || null;

/** Headline metrics. params = config keys that change the measured quantity; tool = whose version must match. */
export const HEADLINES = [
  {id: "cpu_single", label: "Single-thread", long: "CPU single-thread throughput", test: "cpu.int_single", key: () => "eps", unit: "events/s", hib: true,
    cat: "cpu", tool: "sysbench", params: [], icon: "cpu", how: () => "sysbench cpu · prime 20000 · 1 thread"},
  {id: "cpu_multi", label: "Multi-thread", long: "CPU multi-thread throughput", test: "cpu.int_multi", key: () => "eps", unit: "events/s", hib: true,
    cat: "cpu", tool: "sysbench", params: ["max_threads"], icon: "layers", how: r => `sysbench cpu · ${r.config.max_threads} threads`},
  {id: "mem_bw", label: "Cache-resident bandwidth", long: "sysbench memory read bandwidth (cache-resident, not DRAM)", test: "mem.seq", key: r => `read_${r.config.max_threads}`, unit: "MiB/s", hib: true,
    cat: "memory", tool: "sysbench", params: ["max_threads"], icon: "memory", how: r => `sysbench memory · 1 MiB block per thread (cache-resident) · ${r.config.max_threads} threads`},
  {id: "sto_iops", label: "Storage random read", long: "Storage 4K random read IOPS", test: "sto.rand", key: () => "read_iops", unit: "IOPS", hib: true,
    cat: "storage", tool: "fio", params: ["storage_mb"], icon: "disk", how: r => `fio 4 KiB · QD32 · direct I/O · ${r.config.storage_mb} MB file`},
];
HEADLINES.push({id: "mem_triad", label: "DRAM triad", long: "Sustained DRAM bandwidth (STREAM-style triad)", test: "mem.stream", key: () => "triad_mbs", unit: "MB/s", hib: true,
  cat: "memory", tool: "membw", params: ["max_threads", "stream_mb", "repeats"], icon: "memory", how: r => `membw triad · ${r.config.max_threads} threads · arrays ≥4× cache bound`});
// Native kernels (cpubench, Linux/Windows/macOS): placement is part of comparability, like a config parameter.
export const NATIVE_CPU = [
  {id: "ncpu_single", label: "Native integer, 1 worker", long: "Native CPU integer throughput, 1 worker", test: "cpu.native", key: () => "int_single", unit: "ops/s", hib: true,
    cat: "cpu", tool: "cpubench", params: [], icon: "cpu", how: () => "cpubench xorshift64 · 1 worker"},
  {id: "ncpu_multi", label: "Native integer, all workers", long: "Native CPU integer throughput, aggregate", test: "cpu.native", key: () => "int_multi", unit: "ops/s", hib: true,
    cat: "cpu", tool: "cpubench", params: ["max_threads"], icon: "layers", how: r => `cpubench xorshift64 · ${r.config.max_threads} workers`},
  {id: "nfp_multi", label: "Native FP64, all workers", long: "Native FP64 multiply-add throughput, aggregate", test: "cpu.native", key: () => "fp_multi", unit: "FLOP/s", hib: true,
    cat: "cpu", tool: "cpubench", params: ["max_threads"], icon: "layers", how: r => `cpubench FP64 chains · ${r.config.max_threads} workers`},
];
// GPU: compute (native, through the agent) and rendering (measured in a browser) are separate families, never summed.
export const GPU_COMPUTE = [
  {id: "g_fp", label: "FP32 multiply-add", test: "gpu.compute", key: () => "gpu_fp_flops", unit: "FLOP/s", hib: true},
  {id: "g_int", label: "Integer (xorshift32)", test: "gpu.compute", key: () => "gpu_int_ops", unit: "ops/s", hib: true},
  {id: "g_triad", label: "Device memory triad", test: "gpu.memory", key: () => "gpu_triad_mbs", unit: "MB/s", hib: true},
  {id: "g_h2d", label: "Host → device", test: "gpu.memory", key: () => "gpu_h2d_mbs", unit: "MB/s", hib: true},
  {id: "g_d2h", label: "Device → host", test: "gpu.memory", key: () => "gpu_d2h_mbs", unit: "MB/s", hib: true},
  {id: "g_sus", label: "Sustained ÷ start", test: "gpu.sustained", key: () => "gpu_sustained_ratio", unit: "%", hib: true},
];
export const GPU_RENDER = [
  {id: "w_hz", label: "Refresh", test: "web.render.pacing", key: () => "refresh_hz", unit: "Hz", hib: true},
  {id: "w_p95", label: "Frame p95", test: "web.render.pacing", key: () => "frame_p95_ms", unit: "ms", hib: false},
  {id: "w_late", label: "Late frames", test: "web.render.pacing", key: () => "late_pct", unit: "%", hib: false},
  {id: "w_cap", label: "Scene held at refresh", test: "web.render.pacing", key: () => "capacity_quads", unit: "quads", hib: true},
  {id: "w_fill", label: "Fill rate", test: "web.render.throughput", key: () => "fill_mpx_s", unit: "Mpx/s", hib: true},
  {id: "w_geom", label: "Geometry", test: "web.render.throughput", key: () => "geom_mtri_s", unit: "Mtri/s", hib: true},
  {id: "w_scene", label: "Scene 1080p", test: "web.render.throughput", key: () => "scene_fps", unit: "frames/s", hib: true},
  {id: "w_c2d", label: "Canvas 2D", test: "web.canvas2d", key: () => "c2d_redraws_s", unit: "redraws/s", hib: true},
  {id: "w_up", label: "Texture upload", test: "web.transfer", key: () => "tex_upload_mbs", unit: "MB/s", hib: true},
  {id: "w_sus", label: "Sustained ÷ start", test: "web.render.sustained", key: () => "sustained_ratio", unit: "%", hib: true},
];
export const GPU_WEBGPU = [
  {id: "wg_fp", label: "WebGPU FP32", test: "web.gpu.compute", key: () => "wgpu_fp_flops", unit: "FLOP/s", hib: true},
  {id: "wg_int", label: "WebGPU integer", test: "web.gpu.compute", key: () => "wgpu_int_ops", unit: "ops/s", hib: true},
  {id: "wg_copy", label: "WebGPU copy", test: "web.gpu.memory", key: () => "wgpu_copy_mbs", unit: "MB/s", hib: true},
];
export const TRENDS = {
  cpu: [
    {title: "Single-thread throughput", unit: "events/s", series: [HEADLINES[0]]},
    {title: "Multi-thread throughput", unit: "events/s", series: [HEADLINES[1]]},
    {title: "Native integer throughput", unit: "ops/s", series: [NATIVE_CPU[0], NATIVE_CPU[1]]},
    {title: "Native FP64 throughput", unit: "FLOP/s", series: [NATIVE_CPU[2]]},
  ],
  memory: [
    {title: "Sustained DRAM bandwidth (triad)", unit: "MB/s", series: [HEADLINES[4]]},
    {title: "Cache-resident read bandwidth (sysbench)", unit: "MiB/s", series: [HEADLINES[2]]},
    {title: "DRAM-bound latency", unit: "ns", series: [{id: "mem_lat", label: "Largest working set", test: "mem.latency", key: () => "mem_ns", unit: "ns", hib: false, cat: "memory", tool: "memlat", params: ["mem_mb"]}]},
  ],
  storage: [
    {title: "4K random IOPS (QD32)", unit: "IOPS", series: [HEADLINES[3], {id: "sto_wiops", label: "Random write", test: "sto.rand", key: () => "write_iops", unit: "IOPS", hib: true, cat: "storage", tool: "fio", params: ["storage_mb"]}]},
    {title: "Sequential throughput (1 MiB, QD16)", unit: "MiB/s", series: [
      {id: "sto_sr", label: "Sequential read", test: "sto.seq", key: () => "read_mib", unit: "MiB/s", hib: true, cat: "storage", tool: "fio", params: ["storage_mb"]},
      {id: "sto_sw", label: "Sequential write", test: "sto.seq", key: () => "write_mib", unit: "MiB/s", hib: true, cat: "storage", tool: "fio", params: ["storage_mb"]}]},
  ],
};
export const valueOf = (run, def) => metric(run, def.test, def.key(run));

/** Can a and b be compared for def? Returns {ok, reasons[]}; unknown tool versions are a soft warning, not a block. */
export function compat(a, b, def) {
  const reasons = [], soft = [];
  if (a.host && b.host && a.host !== b.host) reasons.push(`different host (${a.host} vs ${b.host})`);
  const wv = r => (r.tests || []).find(t => t.test_id === def.test)?.workload_v || 1;
  if (def.test && wv(a) !== wv(b)) reasons.push(`workload definition changed (v${wv(a)} vs v${wv(b)})`);
  for (const p of def.params || []) if ((a.config[p] ?? (p === "repeats" ? 1 : undefined)) !== (b.config[p] ?? (p === "repeats" ? 1 : undefined))) reasons.push(`${PARAM_LABEL[p].toLowerCase()} differs (${fmtParam(p, a.config[p])} vs ${fmtParam(p, b.config[p])})`);
  if (def.tool) {
    const va = toolVersion(a, def.tool), vb = toolVersion(b, def.tool);
    if (va && vb && va !== vb) reasons.push(`${def.tool} version differs`);
    else if (!va || !vb) soft.push(`${def.tool} version not recorded for both runs`);
  }
  return {ok: reasons.length === 0, reasons, soft};
}

/** Chronological points of def across completed runs. */
export function history(runs, def) {
  return runs.filter(isComplete).sort((a, b) => a.id - b.id)
    .map(run => ({run, value: valueOf(run, def)})).filter(p => p.value != null);
}
/** Latest value and the most recent *comparable* earlier value. */
export function latestWithPrior(runs, def) {
  const h = history(runs, def);
  if (!h.length) return {latest: null, prior: null, history: h, comparable: [], reasons: []};
  const latest = h[h.length - 1];
  const earlier = h.slice(0, -1).reverse();
  const prior = earlier.find(p => compat(p.run, latest.run, def).ok) || null;
  const reasons = !prior && earlier.length ? compat(earlier[0].run, latest.run, def).reasons : [];
  const comparable = h.filter(p => compat(p.run, latest.run, def).ok);
  return {latest, prior, history: h, comparable, reasons};
}

/** Relative change of `value` against `base`, oriented so "better" respects lower-is-better metrics. */
export function delta(base, value, hib, noise = 1) {
  if (base == null || value == null || base === 0) return null;
  const p = (value - base) / Math.abs(base) * 100;
  const dir = Math.abs(p) < noise ? "same" : (hib ? p > 0 : p < 0) ? "better" : "worse";
  return {pct: p, dir, gain: hib ? p : -p};
}
export function cv(values) {
  if (values.length < 3) return null;
  const m = values.reduce((a, b) => a + b, 0) / values.length;
  if (!m) return null;
  const sd = Math.sqrt(values.reduce((a, b) => a + (b - m) ** 2, 0) / (values.length - 1));
  return sd / Math.abs(m) * 100;
}
export function stats(values) {
  if (!values.length) return null;
  const m = values.reduce((a, b) => a + b, 0) / values.length;
  return {n: values.length, mean: m, min: Math.min(...values), max: Math.max(...values), cv: cv(values)};
}

/** Config/tool differences across a set of runs (for compatibility warnings). */
export function configDiffs(runs, keys = ["duration", "max_threads", "storage_mb", "mem_mb"]) {
  return keys.map(k => ({key: k, label: PARAM_LABEL[k], values: runs.map(r => ({id: r.id, v: r.config?.[k]}))}))
    .filter(d => new Set(d.values.map(x => x.v)).size > 1);
}
export function toolDiffs(runs, tools = ["sysbench", "fio", "stress-ng", "openssl", "memlat", "membw", "cpubench"]) {
  return tools.map(t => ({tool: t, values: runs.map(r => ({id: r.id, v: toolVersion(r, t)}))}))
    .filter(d => d.values.some(x => x.v) && new Set(d.values.map(x => x.v || "not recorded")).size > 1);
}
export function hostDiffs(runs) { return new Set(runs.map(r => r.host)).size > 1; }

/** fio parameters as actually recorded in the executed command line. */
export function fioArgs(cmd) {
  const get = k => (cmd.match(new RegExp(`--${k}=(\\S+)`)) || [])[1];
  return {name: get("name"), rw: get("rw"), bs: get("bs"), iodepth: get("iodepth"), ioengine: get("ioengine"), direct: get("direct"),
    size: get("size"), runtime: get("runtime"), rwmixread: get("rwmixread")};
}

/** Stable colour slots: a run keeps its colour while selected, whatever else is added or removed. */
export class ColorSlots {
  constructor() { this.map = new Map(); }
  get(id) {
    if (!this.map.has(id)) { const used = new Set(this.map.values()); let i = 0; while (used.has(i) && i < 7) i++; this.map.set(id, i); }
    return SERIES[this.map.get(id)];
  }
  keep(ids) { for (const k of [...this.map.keys()]) if (!ids.includes(k)) this.map.delete(k); ids.forEach(id => this.get(id)); }
}

/* ------------------------------------------------------------------ insights (observations only, never explanations) */
const NOISE = {cpu: 3, memory: 4, storage: 6};
export function deriveInsights(runs, inventory) {
  const out = [];
  const sorted = [...runs].sort((a, b) => b.id - a.id);
  const terminal = sorted.filter(r => TERMINAL.includes(r.status));
  const latest = terminal[0];
  if (!runs.length) return out;

  // 1. latest run outcome problems
  if (latest && (latest.status === "partial" || latest.status === "failed")) {
    const bad = latest.tests.filter(t => ["failed", "timeout"].includes(t.status));
    out.push({sev: "crit", icon: "x-circle", title: `Run #${latest.id} ${latest.status === "failed" ? "failed" : "completed partially"}`,
      body: `${plural(bad.length, "test")} did not complete: ${bad.map(t => t.title).join(", ")}.`, href: `#/results/${latest.id}`, meta: bad[0]?.error ? [bad[0].error.slice(0, 120)] : []});
  }
  const interrupted = terminal.filter(r => r.status === "interrupted").slice(0, 1)[0];
  if (interrupted && terminal.indexOf(interrupted) < 5)
    out.push({sev: "warn", icon: "power", title: `Run #${interrupted.id} was interrupted`, body: interrupted.error || "The service stopped while it was running; completed tests were kept.", href: `#/results/${interrupted.id}`});

  // 2. headline changes vs the most recent comparable run (beyond a per-category noise band, or 2× observed CV)
  for (const def of HEADLINES) {
    const lp = latestWithPrior(runs, def);
    if (!lp.latest) continue;
    if (lp.prior) {
      const d = delta(lp.prior.value, lp.latest.value, def.hib);
      const spread = cv(lp.comparable.map(p => p.value));
      const band = Math.max(NOISE[def.cat], spread ? 2 * spread : 0);
      if (d && Math.abs(d.pct) >= band)
        out.push({sev: d.dir === "worse" ? "warn" : "good", icon: d.pct > 0 ? "trend-up" : "trend-down",
          title: `${def.long} ${d.dir === "worse" ? "fell" : "rose"} ${signedPct(d.pct)}`,
          body: `Run #${lp.latest.run.id} measured ${metricValue(lp.latest.value, def.unit)} ${def.unit} vs ${metricValue(lp.prior.value, def.unit)} in run #${lp.prior.run.id} with the same parameters. This exceeds the ±${num(band, 1)}% band used for this metric.`,
          href: `#/compare/${lp.prior.run.id},${lp.latest.run.id}`});
    } else if (lp.history.length > 1 && lp.reasons.length) {
      out.push({sev: "info", icon: "info", title: `${def.long}: no comparable earlier run`,
        body: `Run #${lp.latest.run.id} can't be compared with earlier results: ${lp.reasons.join("; ")}.`});
    }
    const s = cv(lp.comparable.map(p => p.value));
    if (s != null && s > 5)
      out.push({sev: "warn", icon: "wave", title: `${def.long} varies by ${pct(s)} (CV)`,
        body: `Across ${lp.comparable.length} comparable runs the coefficient of variation is ${pct(s)}. Consider longer samples (thorough profile) or repeat runs.`});
  }

  // 3. host contention at start (load average recorded by the engine)
  const threads = inventory?.summary?.threads || latest?.config?.max_threads;
  for (const r of sorted.filter(isComplete).slice(0, 3)) {
    const la = r.env?.loadavg?.[0];
    if (threads && la != null && la >= Math.max(1, threads * 0.25))
      out.push({sev: "warn", icon: "activity", title: `Run #${r.id} started under load`,
        body: `1-minute load average was ${num(la, 2)} on ${threads} logical CPUs when it started; other activity may have influenced results. Contention from other guests on the hypervisor is not visible from inside a VM.`, href: `#/results/${r.id}`});
  }

  // 4. scaling efficiency observation
  const sc = sorted.filter(isComplete).find(r => metric(r, "cpu.scaling", "scale_eff") != null);
  if (sc) {
    const eff = metric(sc, "cpu.scaling", "scale_eff");
    if (eff < 75) out.push({sev: "info", icon: "layers", title: `Parallel efficiency ${pct(eff, 0)} at ${sc.config.max_threads} threads`,
      body: `Run #${sc.id}: throughput at maximum workers is ${pct(eff, 0)} of ideal linear scaling from the single-thread rate.`, href: "#/cpu"});
  }

  // 5. coverage gaps
  const lastComplete = sorted.find(isComplete);
  if (lastComplete) {
    const cats = new Set(lastComplete.tests.map(t => t.category));
    const missing = Object.keys(CATS).filter(c => !cats.has(c));
    if (missing.length && missing.length < 3)
      out.push({sev: "info", icon: "layers", title: `Latest run covers ${[...cats].map(c => CATS[c].label).join(" and ")} only`,
        body: `Run #${lastComplete.id} (${lastComplete.profile}) has no ${missing.map(c => CATS[c].label.toLowerCase()).join(" or ")} tests; those figures come from earlier runs.`});
    for (const c of Object.keys(CATS)) if (!runs.some(r => isComplete(r) && r.tests.some(t => t.category === c && t.status === "done")))
      out.push({sev: "info", icon: CATS[c].icon, title: `No ${CATS[c].label.toLowerCase()} measurements yet`, body: `Run a profile that includes ${CATS[c].label.toLowerCase()} tests to populate this.`, href: "#/runner"});
  }

  // 6. hardware facts the platform cannot measure
  const power = inventory?.sections?.find(s => s.title.startsWith("Power"))?.facts?.find(f => f.label === "Power draw");
  if (power && power.source === "unavailable")
    out.push({sev: "info", icon: "bolt", title: "Power draw is not measurable here", body: "No power telemetry reaches this host (typical inside a VM). For performance-per-watt, enter a wall-meter reading on the run, or configure read-only BMC Redfish for its physical host.", href: "#/purchase"});
  return out;
}
