// Chart.js theme + shared behaviour: HTML tooltip (values first), crosshair, HTML legends with toggles,
// a table-view twin for every chart, and animation that respects prefers-reduced-motion.
// Rules (dataviz method): one y-axis per chart, solid hairline grid, 2px lines, >=8px markers with a surface ring,
// bars <=24px with 4px data-end radius, straight segments between measured points (no smoothing implies no fake values).
import {html, join, setHTML, on} from "../lib/dom.js";
import {num, compact, metricValue} from "../lib/format.js";
import {reduced, onMotionPref} from "../lib/motion.js";
import {icon} from "./icons.js";

const C = window.Chart;
export const INK3 = "#8a94a3", GRID = "#1d232c", AXIS = "#29303a", SURFACE = "#12161c", REF = "#6b7686";

export function setupCharts() {
  if (!C) return;
  const d = C.defaults;
  d.font.family = '"Plex Sans", "IBM Plex Sans", system-ui, sans-serif';
  d.font.size = 12; d.color = INK3; d.borderColor = GRID;
  d.maintainAspectRatio = false; d.responsive = true;
  d.animation = reduced() ? false : {duration: 520, easing: "easeOutQuart"};
  d.transitions.active.animation.duration = reduced() ? 0 : 120;
  d.interaction = {mode: "index", intersect: false};
  d.plugins.legend.display = false;
  d.plugins.tooltip.enabled = false;
  d.plugins.tooltip.external = externalTooltip;
  d.elements.line.borderWidth = 2; d.elements.line.tension = 0; d.elements.line.borderCapStyle = "round"; d.elements.line.borderJoinStyle = "round";
  d.elements.point.radius = 4; d.elements.point.hoverRadius = 5.5; d.elements.point.borderWidth = 2; d.elements.point.hoverBorderWidth = 2;
  d.elements.point.borderColor = SURFACE; d.elements.point.hitRadius = 12;
  d.elements.bar.borderRadius = 4; d.elements.bar.borderSkipped = "start";
  d.datasets.bar.maxBarThickness = 24; d.datasets.bar.categoryPercentage = 0.7; d.datasets.bar.barPercentage = 0.85;
  d.scale.grid.color = GRID; d.scale.grid.tickColor = "transparent"; d.scale.border.color = AXIS;
  d.scale.ticks.color = INK3; d.scale.ticks.padding = 6; d.scale.title.color = INK3; d.scale.title.font = {size: 11, weight: "500"};
  C.register(crosshair);
  onMotionPref(() => { d.animation = reduced() ? false : {duration: 520, easing: "easeOutQuart"}; });
}

/** Vertical hairline at the hovered x on line/scatter charts. */
const crosshair = {
  id: "crosshair",
  afterDatasetsDraw(chart, _a, opts) {
    if (opts === false || opts?.enabled === false) return;
    const t = chart.tooltip;
    if (!t || !t.getActiveElements?.().length || !["line", "scatter"].includes(chart.config.type)) return;
    const x = t.getActiveElements()[0].element.x, {top, bottom} = chart.chartArea, c = chart.ctx;
    c.save(); c.strokeStyle = "rgba(232,236,241,0.22)"; c.lineWidth = 1; c.beginPath(); c.moveTo(Math.round(x) + 0.5, top); c.lineTo(Math.round(x) + 0.5, bottom); c.stroke(); c.restore();
  },
};

/** External HTML tooltip. Options under plugins.bl: {title(items), value(dp), label(dp), footer(items)}. Text via textContent. */
function externalTooltip({chart, tooltip}) {
  const box = chart.canvas.parentNode;
  let tip = box.querySelector(".chart-tip");
  if (!tip) { tip = document.createElement("div"); tip.className = "chart-tip"; tip.setAttribute("aria-hidden", "true"); box.appendChild(tip); }
  if (tooltip.opacity === 0 || !tooltip.dataPoints?.length) { tip.classList.remove("show"); return; }
  const o = chart.options.plugins.bl || {};
  tip.replaceChildren();
  const t = document.createElement("div"); t.className = "ct-title";
  t.textContent = o.title ? o.title(tooltip.dataPoints) : tooltip.title?.join(" ") || "";
  tip.appendChild(t);
  for (const dp of tooltip.dataPoints) {
    if (o.skip?.(dp)) continue;
    const row = document.createElement("div"); row.className = "ct-row";
    const key = document.createElement("span"); key.className = "swatch line";
    const isBar = dp.dataset.type === "bar" || chart.config.type === "bar";
    let col = !isBar && typeof dp.dataset.borderColor === "string" ? dp.dataset.borderColor : (Array.isArray(dp.dataset.backgroundColor) ? dp.dataset.backgroundColor[dp.dataIndex] : dp.dataset.backgroundColor);
    if (typeof col !== "string") col = typeof dp.dataset.borderColor === "string" ? dp.dataset.borderColor : "#8a94a3";   // patterns (hatching) fall back to the series colour
    key.style.setProperty("--c", col);

    if (dp.dataset.borderDash?.length) key.style.background = `repeating-linear-gradient(90deg, var(--c) 0 3px, transparent 3px 5px)`;
    const v = document.createElement("span"); v.className = "v"; v.textContent = o.value ? o.value(dp) : num(dp.parsed.y);
    const n = document.createElement("span"); n.className = "n"; n.textContent = o.label ? o.label(dp) : dp.dataset.label || "";
    row.append(key, v, n); tip.appendChild(row);
  }
  const foot = o.footer?.(tooltip.dataPoints);
  if (foot) { const f = document.createElement("div"); f.className = "ct-foot"; f.textContent = foot; tip.appendChild(f); }
  tip.classList.add("show");
  const bw = box.clientWidth, tw = tip.offsetWidth, th = tip.offsetHeight;
  let left = tooltip.caretX + 16; if (left + tw > bw - 4) left = tooltip.caretX - tw - 16; if (left < 4) left = 4;
  let top = tooltip.caretY - th / 2; top = Math.max(4, Math.min(top, box.clientHeight - th - 4));
  tip.style.left = `${left}px`; tip.style.top = `${top}px`;
}

/** Create a chart and register it with the page context for cleanup. */
export function makeChart(canvas, config, ctx) {
  const c = new C(canvas, config);
  ctx?.charts?.push(c);
  canvas.setAttribute("role", "img");
  if (config.aria) canvas.setAttribute("aria-label", config.aria);
  return c;
}
/** Replace data and animate the morph (instead of destroy/recreate). */
export function updateChart(chart, {labels, datasets, options}) {
  if (labels) chart.data.labels = labels;
  if (datasets) {
    const byKey = new Map(chart.data.datasets.map(d => [d.key ?? d.label, d]));
    chart.data.datasets = datasets.map(nd => { const od = byKey.get(nd.key ?? nd.label); return od ? Object.assign(od, nd) : nd; });
  }
  if (options) Object.assign(chart.options, options);
  chart.update();
}

export const axisNum = v => Math.abs(v) >= 10000 ? compact(v) : num(v, Math.abs(v) < 10 && v % 1 ? 1 : 0);

/** HTML legend with dataset toggles. items: [{label, color, line?, dash?, key?}] (index == dataset index). */
export function legend(items, {toggle = true} = {}) {
  return html`<div class="legend" role="group" aria-label="Series">${join(items, (it, i) => toggle
    ? html`<button type="button" data-ds="${it.index ?? items.indexOf(it)}" aria-pressed="true"><span class="swatch${it.line ? " line" : ""}" style="--c:${it.color}${it.dash ? ";background:repeating-linear-gradient(90deg,var(--c) 0 3px,transparent 3px 5px)" : ""}"></span>${it.label}</button>`
    : html`<span class="static"><span class="swatch${it.line ? " line" : ""}" style="--c:${it.color}${it.dash ? ";background:repeating-linear-gradient(90deg,var(--c) 0 3px,transparent 3px 5px)" : ""}"></span>${it.label}</span>`)}</div>`;
}
export function bindLegend(root, chart) {
  on(root, "click", ".legend [data-ds]", (e, b) => {
    const i = Number(b.dataset.ds), vis = chart.isDatasetVisible(i);
    chart.setDatasetVisibility(i, !vis); b.setAttribute("aria-pressed", String(!vis)); chart.update();
  });
}

/** Chart card with a Chart | Table switch; the table is generated from the chart's own data (never a separate source). */
export function chartCard({id, title, meta, legendHtml, height = "", note, actions}) {
  return html`<section class="panel chart-card" data-chart-card="${id}">
    <div class="panel-head"><div class="grow"><h3>${title}</h3>${meta ? html`<div class="meta">${meta}</div>` : ""}</div>
      <div class="row">${actions || ""}<div class="seg view-toggle" role="group" aria-label="View"><span class="seg-thumb"></span>
        <button type="button" data-view="chart" aria-pressed="true" aria-label="Chart view">${icon("chart")}</button>
        <button type="button" data-view="table" aria-pressed="false" aria-label="Table view">${icon("table")}</button></div></div></div>
    <div class="panel-body">${legendHtml ? html`<div style="margin-bottom:var(--sp-3)">${legendHtml}</div>` : ""}
      <div class="chart-box ${height}" data-view-pane="chart"><canvas id="${id}"></canvas></div>
      <div class="table-wrap" data-view-pane="table" hidden></div>
      ${note ? html`<p class="xsmall ink-3" style="margin-top:var(--sp-3)">${note}</p>` : ""}</div></section>`;
}
export function bindChartCard(root, id, getChart, {xLabel = "", format = metricValue, unit = ""} = {}) {
  const card = root.querySelector(`[data-chart-card="${id}"]`);
  if (!card) return;
  const seg = card.querySelector(".view-toggle"), thumb = seg.querySelector(".seg-thumb");
  const place = () => { const b = seg.querySelector("[aria-pressed=true]"); thumb.style.width = `${b.offsetWidth}px`; thumb.style.transform = `translateX(${b.offsetLeft - 3}px)`; };
  requestAnimationFrame(place);
  on(seg, "click", "[data-view]", (e, b) => {
    seg.querySelectorAll("[data-view]").forEach(x => x.setAttribute("aria-pressed", String(x === b))); place();
    const table = b.dataset.view === "table";
    card.querySelector("[data-view-pane=chart]").hidden = table;
    const pane = card.querySelector("[data-view-pane=table]"); pane.hidden = !table;
    if (table) setHTML(pane, chartTable(getChart(), {xLabel, format, unit}));
  });
}
export function chartTable(chart, {xLabel, format, unit}) {
  const ds = chart.data.datasets.filter((d, i) => chart.isDatasetVisible(i) && !d.noTable);
  const xs = chart.data.labels?.length ? chart.data.labels.map(String)
    : [...new Set(ds.flatMap(d => d.data.map(p => p.x)))].sort((a, b) => a - b);
  const valAt = (d, i, x) => chart.data.labels?.length ? (typeof d.data[i] === "object" && d.data[i] ? d.data[i].y : d.data[i]) : d.data.find(p => p.x === x)?.y;
  const fx = chart.options.plugins?.bl?.xText || (x => x);
  return html`<table class="table dense"><thead><tr><th>${xLabel}</th>${join(ds, d => html`<th class="num">${d.label}${unit ? html` <span class="ink-3" style="text-transform:none">(${unit})</span>` : ""}</th>`)}</tr></thead>
    <tbody>${join(xs, (x, i) => html`<tr><td class="mono xsmall">${fx(x)}</td>${join(ds, d => html`<td class="num">${format(valAt(d, i, x))}</td>`)}</tr>`)}</tbody></table>`;
}

/** Log-2 working-set axis ticks (KiB). */
export const kibLabel = v => v >= 1048576 ? `${v / 1048576} GiB` : v >= 1024 ? `${v / 1024} MiB` : `${v} KiB`;
export function powerTicks(values) { return axis => { axis.ticks = values.map(v => ({value: v})); }; }
export function logTicks(min, max) {
  const out = []; for (let e = Math.floor(Math.log10(min)); e <= Math.ceil(Math.log10(max)); e++) for (const m of [1, 2, 5]) { const v = m * 10 ** e; if (v >= min * 0.999 && v <= max * 1.001) out.push(v); }
  return out;
}
