// Number, unit, time and currency formatting (en-GB). One precision rule everywhere:
// >=1000 → integer · 100–999 → 1 dp · 1–99 → 2 dp · <1 → 3 dp. Percentages 1 dp.
const cache = new Map();
const NF = o => { const k = JSON.stringify(o); if (!cache.has(k)) cache.set(k, new Intl.NumberFormat("en-GB", o)); return cache.get(k); };
const finite = v => v != null && Number.isFinite(Number(v));

export function decimalsFor(v) { const a = Math.abs(v); return a >= 1000 ? 0 : a >= 100 ? 1 : a >= 1 ? 2 : a === 0 ? 0 : 3; }
export function num(v, d) { if (!finite(v)) return "—"; const dd = d ?? decimalsFor(v); return NF({minimumFractionDigits: d == null ? 0 : dd, maximumFractionDigits: dd}).format(v); }
export function compact(v) { if (!finite(v)) return "—"; return Math.abs(v) < 10000 ? num(v, Math.abs(v) < 10 ? undefined : 0) : NF({notation: "compact", maximumFractionDigits: 1}).format(v); }
export function int(v) { return finite(v) ? NF({maximumFractionDigits: 0}).format(v) : "—"; }
export function pct(v, d = 1) { return finite(v) ? `${NF({minimumFractionDigits: d, maximumFractionDigits: d}).format(v)}%` : "—"; }
export function signedPct(v, d = 1) { if (!finite(v)) return "—"; const s = NF({minimumFractionDigits: d, maximumFractionDigits: d}).format(Math.abs(v)); return `${v > 0 ? "+" : v < 0 ? "−" : "±"}${s}%`; }

/** Format a measured value for its unit (precision rule + unit-specific cases). */
export function metricValue(v, unit) {
  if (!finite(v)) return "—";
  if (unit === "%") return num(v, 1);
  if (unit === "threads" || unit === "IOPS" || unit === "quads" || unit === "redraws") return int(v);
  return num(v);
}
export const UNIT_LABEL = {"events/s": "events/s", "MiB/s": "MiB/s", "MB/s": "MB/s", IOPS: "IOPS", "µs": "µs", ns: "ns", ms: "ms", "%": "%", threads: "threads", "bogo-ops/s": "bogo-ops/s", "ops/s": "ops/s", "FLOP/s": "FLOP/s", "×": "×"};

/* Procurement currency (ISO 4217), set from the server's settings; amounts are shown as entered, never converted. */
let CURRENCY = "GBP";
export function setCurrency(code) { if (/^[A-Z]{3}$/.test(code || "")) CURRENCY = code; }
export function currencyCode() { return CURRENCY; }
export function currencySymbol() {
  try { return NF({style: "currency", currency: CURRENCY}).formatToParts(0).find(p => p.type === "currency").value; }
  catch { return CURRENCY; }
}
export function gbp(v, {pence = false} = {}) {
  if (!finite(v)) return "—";
  const d = pence || Math.abs(v) < 100 ? 2 : 0;
  return NF({style: "currency", currency: CURRENCY, minimumFractionDigits: d, maximumFractionDigits: d}).format(v);
}
export function bytesGB(b) { return finite(b) ? `${num(b / 1e9, b >= 1e11 ? 0 : 1)} GB` : "—"; }
export function mb(v) { return finite(v) ? (v >= 1024 && v % 1024 === 0 ? `${v / 1024} GiB` : `${int(v)} MB`) : "—"; }
export function kib(v) { return v >= 1048576 ? `${num(v / 1048576, v % 1048576 ? 1 : 0)} GiB` : v >= 1024 ? `${num(v / 1024, v % 1024 ? 1 : 0)} MiB` : `${int(v)} KiB`; }

const D = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short"});
const DY = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short", year: "numeric"});
const T = new Intl.DateTimeFormat("en-GB", {hour: "2-digit", minute: "2-digit"});
const TS = new Intl.DateTimeFormat("en-GB", {hour: "2-digit", minute: "2-digit", second: "2-digit"});
export function date(ts) { if (!ts) return "—"; const d = new Date(ts * 1000); return (d.getFullYear() === new Date().getFullYear() ? D : DY).format(d); }
export function when(ts, {seconds = false} = {}) { if (!ts) return "—"; const d = new Date(ts * 1000); return `${date(ts)}, ${(seconds ? TS : T).format(d)}`; }
export function fullWhen(ts) { return ts ? `${DY.format(new Date(ts * 1000))}, ${TS.format(new Date(ts * 1000))}` : "—"; }
export function ago(ts, now = Date.now() / 1000) {
  if (!ts) return "—";
  const s = Math.max(0, now - ts);
  if (s < 45) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  if (s < 172800) return "yesterday";
  return date(ts);
}
/** Human duration: 42 s · 4 m 02 s · 1 h 03 m */
export function duration(sec) {
  if (!finite(sec)) return "—";
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} m ${String(s % 60).padStart(2, "0")} s`;
  return `${Math.floor(s / 3600)} h ${String(Math.floor(s % 3600 / 60)).padStart(2, "0")} m`;
}
/** Instrument clock: 04:02 · 1:03:20 */
export function clock(sec) {
  if (!finite(sec)) return "--:--";
  const s = Math.max(0, Math.floor(sec)), h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}` : `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}`;
}
export function approxDuration(sec) { if (!finite(sec)) return "—"; return sec < 90 ? `~${Math.max(1, Math.round(sec))} s` : `~${Math.round(sec / 60)} min`; }
export const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
