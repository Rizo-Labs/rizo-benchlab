// Safe-by-default HTML templating and small DOM helpers.
// Every interpolation in html`` is escaped unless explicitly wrapped in raw(); nested html`` results pass through.
const ESC = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "\x27": "&#39;"};
export const esc = s => String(s ?? "").replace(/[&<>"\x27]/g, c => ESC[c]);

export class Raw { constructor(s) { this.s = s; } toString() { return this.s; } }
export const raw = s => new Raw(String(s ?? ""));
const val = v => (v == null || v === false) ? "" : v instanceof Raw ? v.s : Array.isArray(v) ? v.map(val).join("") : esc(v);
export function html(strings, ...vals) {
  let out = strings[0];
  for (let i = 0; i < vals.length; i++) out += val(vals[i]) + strings[i + 1];
  return new Raw(out);
}
export const join = (items, fn, sep = "") => raw(items.map((x, i) => val(fn(x, i))).join(sep));


export const $ = (s, r = document) => r.querySelector(s);
export const $$ = (s, r = document) => [...r.querySelectorAll(s)];
export function setHTML(node, h) { node.innerHTML = h instanceof Raw ? h.s : String(h ?? ""); return node; }
export function el(h) { const t = document.createElement("template"); t.innerHTML = (h instanceof Raw ? h.s : String(h)).trim(); return t.content.firstElementChild; }

/** Delegated event listener; returns an unsubscribe function. */
export function on(root, type, selector, fn, opts) {
  const handler = e => { const t = e.target.closest?.(selector); if (t && root.contains(t)) fn(e, t); };
  root.addEventListener(type, handler, opts);
  return () => root.removeEventListener(type, handler, opts);
}
export function debounce(fn, ms = 200) { let t; const d = (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; d.cancel = () => clearTimeout(t); return d; }
let _uid = 0;
export const uid = (p = "u") => `${p}${++_uid}`;
export function download(filename, text, type = "text/csv") {
  const url = URL.createObjectURL(new Blob([text], {type}));
  const a = Object.assign(document.createElement("a"), {href: url, download: filename});
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}
export function csv(rows) {
  // Neutralise spreadsheet formula injection in free-text cells (labels, notes); numbers pass through untouched.
  const cell = v => { let s = v == null ? "" : String(v); if (typeof v === "string" && /^[=+\-@\t\r]/.test(s) && !/^[-+]?\d/.test(s)) s = `'${s}`; return /[",\n]/.test(s) ? `"${s.replace(/"/g, "\"\"")}"` : s; };

  return rows.map(r => r.map(cell).join(",")).join("\n") + "\n";
}
