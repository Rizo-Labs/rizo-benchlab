// Reusable view components. Each returns safe HTML (html``); behaviour is bound with the bind* helpers.
import {html, raw, join, on, $$} from "../lib/dom.js";
import {icon} from "./icons.js";
import {STATUS_LABEL} from "../lib/metrics.js";
import {signedPct} from "../lib/format.js";
import {slideTo} from "../lib/motion.js";

const STATUS_ICON = {done: "check-circle", partial: "half-circle", failed: "x-circle", timeout: "clock", interrupted: "power",
  cancelled: "slash", queued: "queued", running: "spinner", cancelling: "spinner", dispatched: "spinner", unavailable: "power", skipped: "minus",
  idle: "check-circle", busy: "spinner", offline: "power", revoked: "slash", disabled: "slash", pending: "queued", removed: "slash", legacy: "info", browser: "activity"};
export function status(s, {compact = false, label} = {}) {
  return html`<span class="status s-${s}${compact ? " compact" : ""}">${icon(STATUS_ICON[s] || "info")}<span>${label || STATUS_LABEL[s] || s}</span></span>`;
}
export function pageHead({title, sub, actions, crumbs}) {
  return html`<header class="page-head">
    <div class="ph-text">${crumbs ? html`<nav class="crumbs" aria-label="Breadcrumb">${crumbs}</nav>` : ""}
      <h1>${title}</h1>${sub ? html`<p class="ph-sub">${sub}</p>` : ""}</div>
    ${actions ? html`<div class="ph-actions">${actions}</div>` : ""}</header>`;
}
export function sectionHead(title, {eyebrow, right, id} = {}) {
  return html`<div class="section-head">${eyebrow ? html`<span class="eyebrow">${eyebrow}</span>` : ""}<h2${id ? raw(` id="${id}"`) : ""}>${title}</h2><span class="rule"></span>${right || ""}</div>`;
}
export function empty({glyph = "flask", title, body, action, compact = false}) {
  return html`<div class="empty${compact ? " compact" : ""}"><div class="glyph">${icon(glyph)}</div><h3>${title}</h3>${body ? html`<p>${body}</p>` : ""}${action || ""}</div>`;
}
export function errorBlock(err, retry = true) {
  return html`<div class="callout crit" role="alert">${icon("alert")}<div><strong>Couldn’t load this view.</strong><div>${err?.message || String(err)}</div></div>${retry ? html`<button class="btn sm" data-action="retry">${icon("refresh")}Retry</button>` : ""}</div>`;
}
/** Delta against a baseline. Arrow = direction of the value; icon colour + word = better/worse for this metric. */
export function deltaTag(d, {words = true, vs} = {}) {
  if (!d) return html`<span class="delta same">${icon("minus")}<span class="word">no comparable value</span></span>`;
  const arrow = Math.abs(d.pct) < 0.05 ? "minus" : d.pct > 0 ? "tri-up" : "tri-down";
  const word = d.dir === "same" ? "about the same" : d.dir;
  return html`<span class="delta ${d.dir}" title="${d.dir === "same" ? "Within ±1%" : d.dir === "better" ? "Better for this metric" : "Worse for this metric"}">${icon(arrow)}${signedPct(d.pct)}${words ? html` <span class="word">${word}${vs ? ` vs ${vs}` : ""}</span>` : ""}</span>`;
}
export function basis(kind, label) { return html`<span class="basis ${kind}">${label || kind}</span>`; }
export function prov(source) { return html`<span class="prov p-${source}">${source}</span>`; }
export const runRef = r => html`<span class="mono ink-3">#${r.id}</span>`;

/** Tiny SVG sparkline; highlights the latest point and (optionally) the comparison point. */
export function sparkline(values, {w = 160, h = 34, prev = null} = {}) {
  const v = values.filter(x => Number.isFinite(x));
  if (v.length < 2) return raw(`<svg class="spark" viewBox="0 0 ${w} ${h}" aria-hidden="true"></svg>`);
  const lo = Math.min(...v), hi = Math.max(...v), pad = (hi - lo) * 0.15 || Math.abs(hi) * 0.05 || 1;
  const x = i => 4 + i * (w - 8) / (v.length - 1), y = val => h - 4 - (val - (lo - pad)) / ((hi + pad) - (lo - pad)) * (h - 8);
  const pts = v.map((val, i) => `${x(i).toFixed(1)},${y(val).toFixed(1)}`);
  const area = `M${pts[0]} L${pts.join(" L")} L${x(v.length - 1).toFixed(1)},${h} L${x(0).toFixed(1)},${h} Z`;
  const pi = prev != null && prev >= 0 && prev < v.length - 1 ? prev : null;
  return raw(`<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true"><path class="area" d="${area}"/><path class="line" d="M${pts.join(" L")}" vector-effect="non-scaling-stroke"/>${pi != null ? `<circle class="prev" cx="${x(pi)}" cy="${y(v[pi])}" r="2.5"/>` : ""}<circle cx="${x(v.length - 1)}" cy="${y(v[v.length - 1])}" r="3"/></svg>`);
}

/** Segmented control. items: [{value, label, count?}] */
export function seg(items, active, {label = "", name = ""} = {}) {
  return html`<div class="seg" role="group" aria-label="${label}" data-seg="${name}"><span class="seg-thumb" aria-hidden="true"></span>${join(items, i =>
    html`<button type="button" data-value="${i.value}" aria-pressed="${String(i.value) === String(active)}">${i.icon ? icon(i.icon) : ""}${i.label}${i.count != null ? html` <span class="count">${i.count}</span>` : ""}</button>`)}</div>`;
}
export function bindSeg(root, name, onChange) {
  const box = root.querySelector(`[data-seg="${name}"]`);
  if (!box) return;
  const thumb = box.querySelector(".seg-thumb");
  const place = animate => slideTo(thumb, box.querySelector("[aria-pressed=true]"), {animate});
  requestAnimationFrame(() => place(false));
  on(box, "click", "button", (e, b) => {
    if (b.getAttribute("aria-pressed") === "true") return;
    box.querySelectorAll("button").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
    place(true); onChange(b.dataset.value);
  });
  return {set(v) { box.querySelectorAll("button").forEach(x => x.setAttribute("aria-pressed", String(x.dataset.value === String(v)))); place(true); }, place};
}

/** ARIA tabs with a sliding ink bar. items: [{value,label,icon?}] */
export function tabs(items, active, {name, label}) {
  return html`<div class="tabs" role="tablist" aria-label="${label}" data-tabs="${name}">${join(items, i =>
    html`<button type="button" role="tab" id="tab-${name}-${i.value}" aria-controls="panel-${name}" data-value="${i.value}" aria-selected="${i.value === active}" tabindex="${i.value === active ? 0 : -1}">${i.icon ? icon(i.icon) : ""}${i.label}${i.count != null ? html` <span class="tag mono">${i.count}</span>` : ""}</button>`)}<span class="tab-ink" aria-hidden="true"></span></div>`;
}
export function bindTabs(root, name, onChange) {
  const box = root.querySelector(`[data-tabs="${name}"]`);
  if (!box) return;
  const ink = box.querySelector(".tab-ink");
  const btns = () => [...box.querySelectorAll("[role=tab]")];
  const place = animate => slideTo(ink, box.querySelector("[aria-selected=true]"), {animate});
  requestAnimationFrame(() => place(false));
  const select = (b, focus) => {
    btns().forEach(x => { const s = x === b; x.setAttribute("aria-selected", String(s)); x.tabIndex = s ? 0 : -1; });
    if (focus) b.focus();
    place(true); onChange(b.dataset.value);
  };
  on(box, "click", "[role=tab]", (e, b) => { if (b.getAttribute("aria-selected") !== "true") select(b); });
  box.addEventListener("keydown", e => {
    const list = btns(), i = list.indexOf(document.activeElement);
    if (i < 0) return;
    const n = e.key === "ArrowRight" ? (i + 1) % list.length : e.key === "ArrowLeft" ? (i - 1 + list.length) % list.length : e.key === "Home" ? 0 : e.key === "End" ? list.length - 1 : -1;
    if (n >= 0) { e.preventDefault(); select(list[n], true); }
  });
  return {place};
}
export function skeleton(kind = "page") {
  if (kind === "table") return html`<div class="skel-stack">${join([1, 2, 3, 4, 5, 6], () => html`<div class="skel line"></div>`)}</div>`;
  if (kind === "chart") return html`<div class="skel block" style="min-height:260px"></div>`;
  return html`<div class="page" aria-busy="true"><div class="skel-stack"><div class="skel title"></div><div class="skel line" style="width:30%"></div></div>
    <div class="skel block" style="min-height:140px"></div><div class="grid cols-2"><div class="skel block" style="min-height:300px"></div><div class="skel block" style="min-height:300px"></div></div></div>`;
}
export function kv(rows) {
  return html`<dl class="kv">${join(rows.filter(Boolean), r => html`<dt>${r[0]}</dt><dd>${r[1]}${r[2] ? html`<span class="note">${r[2]}</span>` : ""}</dd>`)}</dl>`;
}
export const kbdHint = k => html`<kbd class="tag mono">${k}</kbd>`;
export function stagger(root, sel = ".reveal") { $$(sel, root).forEach((n, i) => n.style.setProperty("--i", i)); }
