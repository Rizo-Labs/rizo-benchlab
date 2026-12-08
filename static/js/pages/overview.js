// Overview: the estate at a glance (hosts, state, regressions), then one host's headline figures and history.
import {html, join, setHTML, on, $, $$} from "../lib/dom.js";
import {metricValue, ago, when, duration, num, pct, plural, clock} from "../lib/format.js";
import {HEADLINES, TRENDS, latestWithPrior, delta, history, compat, cv, stats, deriveInsights, SERIES, runDuration, testsDone, ACTIVE, CATS} from "../lib/metrics.js";
import {activityChanged} from "../lib/store.js";
import {serverNow} from "../lib/api.js";
import {countUp} from "../lib/motion.js";
import {icon} from "../ui/icons.js";
import {status, deltaTag, sparkline, empty, tabs, bindTabs, skeleton, stagger} from "../ui/components.js";
import {makeChart, axisNum, legend, bindLegend} from "../ui/charts.js";

export default {
  title: "Overview",
  async mount(root, _params, ctx) {
    setHTML(root, skeleton());
    let [dash, runs] = await Promise.all([ctx.api("/dashboard"), ctx.api("/runs?limit=1000")]);
    const latestHost = () => [...runs].sort((a, b) => b.id - a.id).find(r => ["done", "partial"].includes(r.status))?.host_id ?? dash.hosts.find(h => h.uid)?.id ?? null;
    const state = {tab: "cpu", charts: {}, host: latestHost()};
    let inv = null;
    const loadInv = async () => { inv = state.host ? await ctx.api(`/inventory?host_id=${state.host}`).catch(() => null) : null; };
    await loadInv();
    // Readouts, trends, observations and repeatability are per host: results from different machines are not a time series.
    const view = () => runs.filter(r => r.host_id === state.host);

    const paint = () => {
      if (!runs.length && !dash.agents_total) return paintEmpty();
      setHTML(root, html`<div class="page overview">
        ${estateHead(dash)}
        <section class="section reveal"><div class="section-head"><span class="eyebrow">Estate</span><h2>Hosts</h2><span class="rule"></span><a class="btn sm ghost" href="#/hosts">Manage hosts ${icon("chev-right")}</a></div>
          <div class="host-tiles" id="ov-hosts"></div></section>
        <div class="host-scope reveal"><span class="eyebrow">Showing</span><select class="input sm" id="ov-host" aria-label="Host for headline figures and history">${join(dash.hosts, h => html`<option value="${h.id}" ${h.id === state.host ? "selected" : ""}>${h.display_name}${h.kind === "legacy" ? " (imported history)" : ""}</option>`)}</select>
          <span class="xsmall ink-3" id="ov-host-spec"></span></div>
        <section class="readouts reveal" id="ov-readouts" aria-label="Latest headline measurements"></section>
        <div class="grid ov-main">
          <section class="panel reveal" aria-labelledby="trend-h">
            <div class="panel-head"><div><h2 id="trend-h">Performance history</h2><div class="meta">Each point is a completed run. Dashed segments join runs whose parameters differ.</div></div></div>
            <div class="panel-body">${tabs(Object.entries(CATS).map(([k, c]) => ({value: k, label: c.label, icon: c.icon})), state.tab, {name: "trend", label: "Metric category"})}
              <div id="panel-trend" role="tabpanel" aria-labelledby="tab-trend-${state.tab}" class="trend-grid"></div></div>
          </section>
          <section class="panel reveal" aria-labelledby="ins-h">
            <div class="panel-head"><div><h2 id="ins-h">Observations</h2><div class="meta">Regressions across the estate, then this host’s stored measurements</div></div></div>
            <div class="panel-body"><div class="insights" id="ov-insights"></div></div>
          </section>
        </div>
        <div class="grid ov-lower">
          <section class="panel reveal" aria-labelledby="act-h">
            <div class="panel-head"><div><h2 id="act-h">Estate activity</h2><div class="meta" id="ov-counts"></div></div>
              <a class="btn sm ghost" href="#/results">All results ${icon("chev-right")}</a></div>
            <div id="ov-live"></div>
            <div class="table-wrap" id="ov-activity"></div>
          </section>
          <section class="panel reveal" aria-labelledby="rep-h">
            <div class="panel-head"><div><h2 id="rep-h">Repeatability</h2><div class="meta">Spread across comparable runs (same host, parameters and tool version)</div></div></div>
            <div class="table-wrap" id="ov-repeat"></div>
          </section>
        </div></div>`);
      stagger(root);
      bindTabs(root, "trend", v => { state.tab = v; paintTrends(true); });
      $("#ov-host", root)?.addEventListener("change", async e => { state.host = Number(e.target.value); await loadInv(); paintHostScoped(true); });
      on(root, "click", "[data-href]", (e, n) => { if (!e.target.closest("a,button")) location.hash = n.dataset.href; });
      on(root, "keydown", "[data-href]", (e, n) => { if (e.key === "Enter" && e.target === n) location.hash = n.dataset.href; });
      paintHosts(); paintHostScoped(true); paintActivity();
    };
    const paintHostScoped = first => {
      const h = dash.hosts.find(x => x.id === state.host), sm = inv?.inventory?.summary || h?.summary;
      const spec = $("#ov-host-spec", root);
      if (spec) setHTML(spec, sm ? html`${sm.cpu} · ${sm.threads} logical CPUs · ${(sm.ram_kib / 1048576).toFixed(1)} GiB · ${sm.virt || h?.classification} · <a href="#/hosts/${state.host}">details</a>` : "");
      paintReadouts(first); paintTrends(false); paintInsights(); paintRepeat();
    };
    const latestOf = (hid, def) => { const lp = latestWithPrior(runs.filter(r => r.host_id === hid), def); return lp.latest; };
    const paintHosts = () => {
      const box = $("#ov-hosts", root);
      if (!box) return;
      const hs = dash.hosts.filter(h => h.uid);
      if (!hs.length) { setHTML(box, html`<div class="callout info">${icon("info")}<div>No agents enrolled yet. <a href="#/hosts">Add a host</a> to generate its one-time install command.</div></div>`); return; }
      const lamp = st => st === "idle" ? "ok" : st === "busy" ? "live" : ["offline", "unavailable"].includes(st) ? "warn" : st === "revoked" ? "crit" : "off";
      setHTML(box, join(hs, h => {
        const single = latestOf(h.id, HEADLINES[0]), multi = latestOf(h.id, HEADLINES[1]);
        const running = (activity_state()?.running || []).find(r => r.host_id === h.id);
        return html`<a class="host-tile ${h.id === state.host ? "current" : ""}" href="#/hosts/${h.id}">
          <div class="ht-head"><span class="lamp ${lamp(h.state)}"></span><b>${h.display_name}</b><span class="tag">${h.classification}</span>${h.limits?.production ? html`<span class="tag warn">prod</span>` : ""}</div>
          <div class="xsmall ink-3 truncate">${h.summary ? `${h.summary.cpu} · ${h.summary.threads} vCPU` : "inventory pending"}</div>
          <div class="ht-figs"><span><span class="xsmall ink-3">1T</span> <b class="mono">${single ? metricValue(single.value, "events/s") : "—"}</b></span>
            <span><span class="xsmall ink-3">MT</span> <b class="mono">${multi ? metricValue(multi.value, "events/s") : "—"}</b></span></div>
          <div class="xsmall ${h.state === "idle" ? "ink-3" : ""}">${running ? html`running <span class="mono">#${running.id}</span>` : h.state}${h.last_seen ? html` · seen ${ago(h.last_seen, serverNow())}` : ""}${(h.agent_version && h.agent_current && h.agent_version !== h.agent_current) ? html` · <span class="warn-ink">agent outdated</span>` : ""}</div></a>`;
      }));
    };
    let lastActivity = null;
    const activity_state = () => lastActivity;

    const paintEmpty = () => setHTML(root, html`<div class="page">${estateHead(dash)}
      <section class="panel">${empty({glyph: "flask", title: "No measurements yet",
        body: "Enrol a host first: Hosts → Add host generates a one-time install command for the agent. Then queue the quick profile from Run. Every figure is stored with its exact command line and an immutable configuration snapshot.",
        action: html`<div class="row" style="justify-content:center"><a class="btn primary" href="#/hosts">${icon("server")}Add a host</a><a class="btn" href="#/runner">Configure a run</a></div>`})}</section></div>`);

    /* ---- readouts */
    const paintReadouts = first => {
      const box = $("#ov-readouts", root);
      if (!box) return;
      if (first) setHTML(box, join(HEADLINES, def => html`<div class="readout" data-ro="${def.id}" tabindex="-1"></div>`));
      for (const def of HEADLINES) {
        const node = box.querySelector(`[data-ro="${def.id}"]`), lp = latestWithPrior(view(), def);
        if (!lp.latest) {
          node.className = "readout"; node.removeAttribute("data-href"); node.tabIndex = -1;
          setHTML(node, html`<div class="r-label">${icon(def.icon)}${def.label}</div><div class="r-value none">Not measured</div>
            <div class="r-meta">No completed run includes <span class="mono">${def.test}</span>.</div><div class="r-spark"></div>
            <div class="r-foot"><a href="#/runner">Run a profile with ${CATS[def.cat].label.toLowerCase()} tests</a></div>`);
          continue;
        }
        const r = lp.latest.run, d = lp.prior ? delta(lp.prior.value, lp.latest.value, def.hib) : null;
        const comp = lp.comparable.map(p => p.value);
        const prevIdx = lp.prior ? lp.comparable.findIndex(p => p.run.id === lp.prior.run.id) : null;
        const existing = node.querySelector(".v");
        node.className = "readout link"; node.dataset.href = `#/results/${r.id}`; node.tabIndex = 0;
        node.setAttribute("aria-label", `${def.long}: ${metricValue(lp.latest.value, def.unit)} ${def.unit}, run ${r.id}`);
        const meta = lp.prior ? deltaTag(d, {vs: `#${lp.prior.run.id}`})
          : lp.history.length > 1 ? html`<span class="ink-3" title="${lp.reasons.join("; ")}">${icon("info")} no comparable earlier run</span>`
          : html`<span class="ink-3">first measurement</span>`;
        if (existing && !first) {
          countUp(existing, lp.latest.value, v => metricValue(v, def.unit));
          setHTML(node.querySelector(".r-meta"), meta);
          setHTML(node.querySelector(".r-spark"), sparkline(comp, {prev: prevIdx}));
          setHTML(node.querySelector(".r-foot"), foot(def, r));
        } else {
          setHTML(node, html`<div class="r-label">${icon(def.icon)}${def.label}</div>
            <div class="r-value value-in"><span class="v" data-v="${lp.latest.value}">${metricValue(lp.latest.value, def.unit)}</span><span class="unit">${def.unit}</span></div>
            <div class="r-meta">${meta}</div><div class="r-spark" title="${comp.length} comparable run${comp.length === 1 ? "" : "s"}">${sparkline(comp, {prev: prevIdx})}</div>
            <div class="r-foot">${foot(def, r)}</div>`);
        }
      }
    };
    const foot = (def, r) => html`<span class="mono">#${r.id}</span> · ${ago(r.finished, serverNow())} · ${def.how(r)}`;

    /* ---- trends: small multiples, one y-axis each */
    const paintTrends = animate => {
      const pane = $("#panel-trend", root);
      if (!pane) return;
      pane.setAttribute("aria-labelledby", `tab-trend-${state.tab}`);
      Object.values(state.charts).forEach(c => c.destroy()); state.charts = {};
      const groups = TRENDS[state.tab];
      setHTML(pane, join(groups, (g, gi) => {
        const pts = g.series.map(s => history(view(), s));
        const has = pts.some(p => p.length);
        return html`<figure class="trend-cell">
          <figcaption class="row between"><span class="tc-title">${g.title}</span><span class="unit">${g.unit}${g.series[0].hib ? " · higher is better" : " · lower is better"}</span></figcaption>
          ${g.series.length > 1 ? legend(g.series.map((s, i) => ({label: s.label, color: SERIES[i], line: true}))) : ""}
          ${has ? html`<div class="chart-box short"><canvas data-trend="${gi}" aria-label="${g.title} by run"></canvas></div>`
            : html`<div class="trend-empty">${icon("info")}No ${g.title.toLowerCase()} measurements yet</div>`}</figure>`;
      }));
      groups.forEach((g, gi) => {
        const canvas = pane.querySelector(`[data-trend="${gi}"]`);
        if (!canvas) return;
        const hs = g.series.map(s => history(view(), s));
        const ids = [...new Set(hs.flat().map(p => p.run.id))].sort((a, b) => a - b);
        const byId = Object.fromEntries(hs.flat().map(p => [p.run.id, p.run]));
        const datasets = g.series.map((s, i) => {
          const m = new Map(hs[i].map(p => [p.run.id, p.value]));
          return {label: s.label, key: s.id, data: ids.map(id => m.get(id) ?? null), borderColor: SERIES[i], pointBackgroundColor: SERIES[i], backgroundColor: SERIES[i],
            segment: {borderDash: c => compat(byId[ids[c.p0DataIndex]], byId[ids[c.p1DataIndex]], s).ok ? undefined : [4, 4]}, spanGaps: false};
        });
        const chart = makeChart(canvas, {type: "line", data: {labels: ids.map(id => `#${id}`), datasets},
          options: {animation: animate ? undefined : false, layout: {padding: {top: 6, right: 6}},
            scales: {x: {grid: {display: false}, ticks: {maxRotation: 0, autoSkipPadding: 12, font: {family: "Plex Mono", size: 11}}},
              y: {beginAtZero: false, grace: "12%", ticks: {callback: axisNum, maxTicksLimit: 5}}},
            plugins: {bl: {title: items => { const r = byId[ids[items[0].dataIndex]]; return `Run #${r.id} · ${when(r.finished)}`; },
              value: dp => `${metricValue(dp.parsed.y, g.unit)} ${g.unit}`,
              footer: items => {
                const i = items[0].dataIndex, r = byId[ids[i]], prev = i > 0 ? byId[ids[i - 1]] : null;
                const c = prev ? compat(prev, r, g.series[0]) : null;
                return `${r.profile} · ${r.config.duration} s samples${c && !c.ok ? ` · not comparable with #${prev.id}: ${c.reasons.join("; ")}` : ""}`;
              }}}}, aria: `${g.title} across ${ids.length} runs`}, null);
        state.charts[gi] = chart;
        const fig = canvas.closest(".trend-cell");
        if (fig.querySelector(".legend")) bindLegend(fig, chart);
      });
    };
    ctx.cleanup(() => Object.values(state.charts).forEach(c => c.destroy()));

    /* ---- insights */
    const paintInsights = () => {
      const box = $("#ov-insights", root);
      if (!box) return;
      const regs = (dash.regressions || []).map(r => ({sev: "warn", icon: "trend-down", title: `${r.host}: ${r.label} regressed ${pct(Math.abs(r.change_pct))}`,
        body: `Run #${r.run_id} measured ${metricValue(r.value, r.unit)} ${r.unit} against a median of ${metricValue(r.baseline_median, r.unit)} over ${plural(r.baseline_runs.length, "comparable run")} (band ±${num(r.band_pct, 1)}%).${r.config_changes?.length ? ` Configuration changed: ${r.config_changes.slice(0, 3).map(c => c.key || c.field || c.label || JSON.stringify(c)).join(", ")}.` : ""}`,
        href: `#/compare/${r.baseline_runs[0]},${r.run_id}`}));
      const items = regs.concat(deriveInsights(view(), inv?.inventory));
      const order = {crit: 0, warn: 1, good: 2, info: 3};
      items.sort((a, b) => order[a.sev] - order[b.sev]);
      setHTML(box, items.length ? join(items.slice(0, 7), it => html`<article class="insight ${it.sev}">
          <span class="i-ic">${icon(it.icon)}</span><div class="i-title">${it.title}</div>
          <div class="i-body">${it.body}</div>
          ${it.href || it.meta?.length ? html`<div class="i-meta">${(it.meta || []).map(m => html`<span class="mono">${m}</span>`)}${it.href ? html`<a href="${it.href}">Open ${icon("chev-right")}</a>` : ""}</div>` : ""}
        </article>`)
        : html`<p class="ink-3 small">Nothing notable: no failures, contention flags or out-of-band changes in the stored runs.</p>`);
    };

    /* ---- activity */
    const paintActivity = () => {
      const c = dash.counts || {}, n = Object.values(c).reduce((a, b) => a + b, 0);
      const parts = [["done", "completed"], ["partial", "partial"], ["failed", "failed"], ["cancelled", "cancelled"], ["interrupted", "interrupted"]].filter(([k]) => c[k]);
      setHTML($("#ov-counts", root), html`${plural(n, "run")} stored${parts.length ? " · " : ""}${parts.map(([k, l]) => `${c[k]} ${l}`).join(" · ")}`);
      const recent = [...runs].sort((a, b) => b.id - a.id).slice(0, 8);
      setHTML($("#ov-activity", root), html`<table class="table"><thead><tr><th>Status</th><th>Run</th><th>Host</th><th>Profile</th><th>Tests</th><th class="num">Duration</th><th class="num">Finished</th></tr></thead><tbody>
        ${join(recent, r => html`<tr class="clickable" data-href="#/results/${r.id}" tabindex="0">
          <td>${status(r.status, {compact: true})}</td>
          <td><span class="mono ink-3">#${r.id}</span> ${r.label || html`<span class="ink-3">unlabelled</span>`}</td>
          <td>${r.host}</td><td>${r.profile}</td>
          <td><div class="mini-track" title="${testsDone(r)} of ${r.tests.length} tests completed">${trackHTML(r, true)}</div><span class="xsmall ink-3 mono">${testsDone(r)}/${r.tests.length}</span></td>
          <td class="num">${ACTIVE.includes(r.status) ? "—" : duration(runDuration(r))}</td>
          <td class="num ink-3" title="${when(r.finished || r.created)}">${ago(r.finished || r.created, serverNow())}</td></tr>`)}</tbody></table>`);
    };
    const paintLive = s => {
      const box = $("#ov-live", root);
      if (!box) return;
      const rs = s?.running || [];
      if (!rs.length) { setHTML(box, ""); return; }
      setHTML(box, join(rs, r => {
        const done = r.tests.filter(t => !["queued", "running"].includes(t.status)).length;
        const cur = r.tests.find(t => t.status === "running");
        return html`<a class="live-strip" href="#/runner/${r.id}">
        <span class="lamp live"></span><span><b>Run <span class="mono">#${r.id}</span></b> <span class="ink-2">on ${r.host}</span> ${r.label ? html`· ${r.label}` : ""} <span class="ink-3">· ${r.profile}</span></span>
        <span class="ls-track">${trackHTML(r, true)}</span>
        <span class="mono xsmall ink-2">${done}/${r.tests.length}</span><span class="mono" data-elapsed="${r.started || ""}">${clock(serverNow() - (r.started || serverNow()))}</span>
        <span class="xsmall ink-3 truncate">${cur ? cur.title : r.status === "dispatched" ? "dispatched" : "starting"}</span>${icon("chev-right")}</a>`; }));
    };
    ctx.every(() => $$("[data-elapsed]", root).forEach(n => { if (n.dataset.elapsed) n.textContent = clock(serverNow() - Number(n.dataset.elapsed)); }), 1000);

    /* ---- repeatability */
    const paintRepeat = () => {
      const rows = HEADLINES.map(def => {
        const lp = latestWithPrior(view(), def);
        return {def, s: lp.latest ? stats(lp.comparable.map(p => p.value)) : null};
      });
      setHTML($("#ov-repeat", root), html`<table class="table"><thead><tr><th>Metric</th><th class="num">Runs</th><th class="num">Mean</th><th class="num">Range</th><th class="num">CV</th></tr></thead><tbody>
        ${join(rows, ({def, s}) => html`<tr><td>${def.long}<span class="sub">${def.unit}</span></td>
          <td class="num">${s ? s.n : "0"}</td><td class="num">${s ? metricValue(s.mean, def.unit) : "—"}</td>
          <td class="num">${s && s.n > 1 ? html`${metricValue(s.min, def.unit)}–${metricValue(s.max, def.unit)}` : "—"}</td>
          <td class="num">${s?.cv != null ? html`<span class="cv ${s.cv > 5 ? "high" : ""}">${pct(s.cv)}</span>` : html`<span class="ink-3" title="Needs at least 3 comparable runs">n &lt; 3</span>`}</td></tr>`)}</tbody></table>`);
    };

    paint();
    ctx.onActivity((cur, prev) => {
      lastActivity = cur;
      paintLive(cur);
      if (activityChanged(cur, prev)) refresh();
    });
    const refresh = async () => {
      try {
        const [d2, r2] = await Promise.all([ctx.api("/dashboard"), ctx.api("/runs?limit=1000")]);
        const wasEmpty = !runs.length && !dash.agents_total;
        dash = d2; runs = r2;
        if (wasEmpty || !$("#ov-hosts", root)) { paint(); return; }
        paintHosts(); paintHostScoped(false); paintActivity();
      } catch (e) { if (e.name !== "AbortError") console.warn(e); }
    };
    return {};
  },
};

function estateHead(dash) {
  const hs = dash.host_states || {}, n = dash.agents_total || 0;
  const part = (k, label, cls) => hs[k] ? html`<span class="${cls || ""}">${hs[k]} ${label}</span>` : "";
  return html`<header class="ov-head reveal">
    <div class="ph-text"><span class="eyebrow">Benchmark estate</span>
      <h1>${n ? plural(n, "enrolled host") : "No hosts enrolled"}</h1>
      <p class="ov-spec">${part("idle", "idle")}${part("busy", "running", "live-ink")}${part("offline", "offline", "warn-ink")}${part("unavailable", "unavailable", "warn-ink")}${part("disabled", "disabled")}${part("revoked", "revoked", "crit-ink")}${part("legacy", "imported (history only)")}
        <span class="ink-3">BenchLab ${dash.version}</span></p></div>
    <div class="ph-actions"><a class="btn" href="#/hosts">${icon("server")}Hosts</a><a class="btn" href="#/compare">${icon("compare")}Compare runs</a><a class="btn primary" href="#/runner">${icon("play")}New run</a></div></header>`;
}

export function trackHTML(r, thin = false) {
  const total = r.tests.reduce((a, t) => a + (t.est_s || 1), 0) || 1;
  return html`<div class="track${thin ? " thin" : ""}" role="presentation">${join(r.tests, t => html`<span class="seg-t ${t.status}" style="--w:${((t.est_s || 1) / total * 100).toFixed(2)}"></span>`)}</div>`;
}
