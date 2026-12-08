// Shared pieces of the Analysis section (CPU scaling, Memory, Storage): section tabs, the multi-run selector with
// stable per-run colours, and parameter-difference warnings. Pages fetch full run details (/runs/:id) so that
// series, recorded commands and environment come from exactly one source.
import {html, join, setHTML, on, el} from "../lib/dom.js";
import {COMPLETE, ColorSlots, PARAM_LABEL, fmtParam, toolVersion} from "../lib/metrics.js";
import {ago, when} from "../lib/format.js";
import {icon} from "../ui/icons.js";
import {pageHead, basis} from "../ui/components.js";
import {openPopover} from "../ui/popover.js";
import {toast} from "../ui/toast.js";

export const MAX_RUNS = 8;
const SECTIONS = [
  {id: "cpu", label: "CPU scaling", icon: "scaling"},
  {id: "memory", label: "Memory", icon: "memory"},
  {id: "storage", label: "Storage", icon: "disk"},
];

export function analysisHead(active, {title, sub, actions}) {
  return html`${pageHead({title, sub, actions, crumbs: html`<span>Analysis</span>`})}
    <nav class="subnav" aria-label="Analysis sections">${join(SECTIONS, s => html`<a href="#/${s.id}" ${s.id === active ? html`aria-current="page"` : ""}>${icon(s.icon)}${s.label}</a>`)}</nav>`;
}

/** Runs whose test `ids` (any of) completed. */
export const eligible = (runs, ids) => runs.filter(r => COMPLETE.includes(r.status) && r.tests.some(t => ids.includes(t.test_id) && t.status === "done")).sort((a, b) => b.id - a.id);

/** Initial selection: explicit ids, else the latest eligible run plus up to two earlier ones measured with the same key parameters. */
export function initialIds(params, pool, sameKeys) {
  const ids = (params || "").split(",").map(Number).filter(n => pool.some(r => r.id === n)).slice(0, MAX_RUNS);
  if (ids.length) return ids;
  if (!pool.length) return [];
  const latest = pool[0];
  const peers = pool.slice(1).filter(r => r.host === latest.host && sameKeys.every(k => r.config[k] === latest.config[k])).slice(0, 2);
  return [latest, ...peers].map(r => r.id).sort((a, b) => a - b);
}

/** Multi-run selector. onChange(ids) is called after add/remove; colours stay attached to runs. */
export function runSelector(root, {pool, slots, getIds, onChange, describe = r => r.profile}) {
  const paint = () => {
    const ids = getIds();
    setHTML(root, html`<div class="picked" aria-label="Selected runs">
      ${join(ids, id => { const r = pool.find(x => x.id === id); if (!r) return "";
        return html`<div class="pick-chip" style="--c:${slots.get(id)}"><span class="swatch" style="--c:${slots.get(id)}"></span>
          <a class="pc-main" href="#/results/${id}" title="Open run #${id} in Results"><span class="mono">#${id}</span> <span class="truncate">${r.label || r.profile}</span></a>
          <span class="pc-meta xsmall ink-3">${describe(r)} · ${ago(r.finished)}</span>
          ${ids.length > 1 ? html`<button type="button" class="pc-x" data-remove="${id}" aria-label="Remove run ${id}">${icon("x")}</button>` : ""}</div>`; })}
      ${ids.length < MAX_RUNS && pool.length > ids.length ? html`<button class="pick-add" data-add aria-haspopup="menu">${icon("plus")}Add run</button>` : ""}
      ${pool.length <= 1 ? html`<span class="xsmall ink-3">Only one run contains this test so far. Run it again to compare.</span>` : ""}</div>`);
  };
  on(root, "click", "[data-remove]", (e, b) => { onChange(getIds().filter(x => x !== Number(b.dataset.remove))); });
  on(root, "click", "[data-add]", (e, b) => {
    const ids = getIds(), avail = pool.filter(r => !ids.includes(r.id));
    const menu = el(html`<div role="menu" aria-label="Add a run" class="run-menu">${join(avail, r => html`<button role="menuitem" class="menu-item" data-pick="${r.id}">
      <span class="mono">#${r.id}</span><span class="grow truncate">${r.label || r.profile}</span><span class="xsmall ink-3">${describe(r)} · ${when(r.finished)}</span></button>`)}</div>`);
    const p = openPopover(b, menu, {align: "start", width: "min(26rem, calc(100vw - 16px))"});
    on(menu, "click", "[data-pick]", (ev, it) => {
      p.close();
      if (getIds().length >= MAX_RUNS) { toast(`Up to ${MAX_RUNS} runs at once`, {kind: "info"}); return; }
      onChange([...getIds(), Number(it.dataset.pick)].sort((a, c) => a - c));
    });
  });
  return {paint};
}

/** Callout listing parameter, host and tool-version differences among the selected runs that matter for `keys`/`tools`. */
export function diffWarnings(runs, {keys = [], tools = [], soft = ["duration"], slots}) {
  if (runs.length < 2) return "";
  const items = [];
  if (new Set(runs.map(r => r.host)).size > 1) items.push({label: "Host", values: runs.map(r => [r.id, r.host])});
  for (const k of keys) if (new Set(runs.map(r => r.config[k])).size > 1) items.push({label: PARAM_LABEL[k], values: runs.map(r => [r.id, fmtParam(k, r.config[k])]), soft: soft.includes(k)});
  for (const t of tools) {
    const vs = runs.map(r => toolVersion(r, t));
    if (vs.some(Boolean) && new Set(vs.map(v => v || "not recorded")).size > 1) items.push({label: `${t} version`, values: runs.map((r, i) => [r.id, vs[i] || "not recorded"])});
  }
  if (new Set(runs.map(r => r.source || "local")).size > 1) items.push({label: "Source", values: runs.map(r => [r.id, r.source || "local"])});
  if (!items.length) return html`<div class="callout ok compact">${icon("check-circle")}<div>Selected runs share host, parameters and tool versions — directly comparable.</div></div>`;
  const hard = items.filter(i => !i.soft);
  return html`<div class="callout ${hard.length ? "warn" : "info"} diff-warn" role="note">${icon(hard.length ? "alert" : "info")}<div>
    <strong>${hard.length ? "These runs were not measured under identical conditions" : "Sample duration differs"}</strong>
    <div class="dw-grid">${join(items, it => html`<div class="dw-row"><span class="eyebrow">${it.label}${it.soft ? html` <span class="ink-4">(noise only)</span>` : ""}</span>
      ${join(it.values, ([id, v]) => html`<span class="dw-v"><span class="swatch" style="--c:${slots.get(id)}"></span><span class="mono">#${id}</span> ${v}</span>`)}</div>`)}</div>
    ${hard.length ? html`<div class="xsmall">Differences between these curves may reflect configuration rather than hardware.</div>` : ""}</div></div>`;
}

export const sourceTag = r => (r.source || "local") === "local" ? basis("measured", "measured") : basis("submitted", "submitted");
export {ColorSlots};
