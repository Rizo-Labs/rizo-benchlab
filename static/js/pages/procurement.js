// Procurement: server purchase evaluation. Every figure is computed by the server (value.evaluate), including the
// live preview while editing. Performance needs a linked measured run; perf/W needs a measured (wall-meter) power figure.
import {html, join, setHTML, on, $, debounce, download, csv} from "../lib/dom.js";
import {api} from "../lib/api.js";
import {gbp, num, int, metricValue, plural, when, setCurrency, currencySymbol, currencyCode} from "../lib/format.js";
import {metric, COMPLETE, SERIES} from "../lib/metrics.js";
import {icon} from "../ui/icons.js";
import {pageHead, empty, skeleton, basis} from "../ui/components.js";
import {openDialog, confirmDialog} from "../ui/dialog.js";
import {toast} from "../ui/toast.js";
import {makeChart, chartCard, bindChartCard, axisNum} from "../ui/charts.js";

const SORTS = {tco3: "3-year cost", price: "Purchase price", ppg: "Performance per unit cost", ppw: "Performance per watt", name: "Name"};
const scoreOf = r => metric(r, "cpu.int_multi", "eps");

export default {
  title: "Procurement",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    let [{settings: S, candidates: C}, runs] = await Promise.all([ctx.api("/candidates"), ctx.api("/runs?limit=500")]);
    const scored = runs.filter(r => COMPLETE.includes(r.status) && scoreOf(r) != null).sort((a, b) => b.id - a.id);
    const st = {sort: "tco3"};
    setCurrency(S.currency);
    const CUR = () => currencySymbol();

    setHTML(root, html`<div class="page procurement">
      ${pageHead({title: "Server procurement", sub: "Evaluate servers on purchase price, running cost and measured performance. Figures are only shown where they can be traced to a benchmark run or a meter reading.",
        actions: html`<button class="btn" id="export">${icon("download")}Export CSV</button><button class="btn primary" id="add">${icon("plus")}Add candidate</button>`})}
      <section class="panel assumptions"><form id="asm" class="asm-form">
        <div class="asm-title"><span class="eyebrow">Assumptions</span><span class="xsmall ink-3">Applied to every candidate</span></div>
        <div class="field"><label class="label" for="kwh">Electricity price</label><div class="input-affix"><span class="affix left">${CUR()}</span><input class="input has-left has-right mono" id="kwh" name="kwh_price" type="number" step="0.001" min="0" max="10" required value="${S.kwh_price}"><span class="affix right">/kWh</span></div></div>
        <div class="field"><label class="label" for="hrs">Running hours per year</label><div class="input-affix"><input class="input has-right mono" id="hrs" name="hours_per_year" type="number" step="1" min="0" max="8784" required value="${S.hours_per_year}"><span class="affix right">h</span></div>
          <div class="presets"><button type="button" class="chip" data-hrs="8760">24/7 · 8760</button><button type="button" class="chip" data-hrs="4380">12 h/day · 4380</button><button type="button" class="chip" data-hrs="2500">Office · 2500</button></div></div>
        <div class="field"><label class="label" for="cur">Currency</label><input class="input mono" id="cur" name="currency" required pattern="[A-Za-z]{3}" maxlength="3" value="${S.currency}" title="ISO 4217 code, e.g. GBP, EUR, USD"></div>
        <div class="asm-formula xsmall ink-3"><b class="ink-2">Total cost of ownership</b> = price + years × (watts ÷ 1000 × hours × price per kWh). Amounts are shown in the currency you choose and never converted. Excludes resale value, tax, cooling, spares and drives.</div>
        <button class="btn" type="submit" id="save-asm" disabled>Save assumptions</button></form></section>
      <div id="summary"></div>
      <div id="table"></div>
      <div class="grid cols-main-side" id="map-row"></div></div>`);

    /* ------------------------------------------------------------ assumptions */
    const asm = $("#asm", root);
    const dirty = () => { $("#save-asm", root).disabled = Number(asm.kwh_price.value) === S.kwh_price && Number(asm.hours_per_year.value) === S.hours_per_year && asm.currency.value.toUpperCase() === S.currency; };
    asm.addEventListener("input", dirty);
    on(asm, "click", "[data-hrs]", (e, b) => { asm.hours_per_year.value = b.dataset.hrs; dirty(); });
    asm.addEventListener("submit", async e => {
      e.preventDefault();
      if (!asm.reportValidity()) return;
      try {
        S = await api("/settings", {method: "PUT", body: {kwh_price: Number(asm.kwh_price.value), hours_per_year: Number(asm.hours_per_year.value), currency: asm.currency.value.toUpperCase()}});
        setCurrency(S.currency); $(".affix.left", asm).textContent = CUR();
        ({candidates: C} = await api("/candidates"));
        dirty(); paint();
        toast("Assumptions saved", {sub: `${CUR()}${S.kwh_price}/kWh · ${int(S.hours_per_year)} h/year — all costs recalculated.`});
      } catch (er) { toast("Couldn’t save assumptions", {kind: "error", sub: er.message}); }
    });

    /* ------------------------------------------------------------ table + summary */
    const sorted = () => {
      const ev = c => c.evaluation, k = st.sort;
      const val = c => k === "tco3" ? ev(c).tco_gbp["3"] : k === "price" ? c.price_gbp : k === "ppg" ? ev(c).perf_per_gbp : k === "ppw" ? ev(c).perf_per_watt : c.name.toLowerCase();
      const dir = k === "ppg" || k === "ppw" ? -1 : 1;
      return C.slice().sort((a, b) => { const va = val(a), vb = val(b); if (va == null && vb == null) return 0; if (va == null) return 1; if (vb == null) return -1; return (va < vb ? -1 : va > vb ? 1 : 0) * dir; });
    };
    const paint = () => {
      const measured = C.filter(c => c.evaluation.score != null), unmeasured = C.length - measured.length;
      const best = (arr, f, min) => arr.filter(c => f(c) != null).sort((a, b) => min ? f(a) - f(b) : f(b) - f(a))[0];
      const bTco = best(C, c => c.evaluation.tco_gbp["3"], true), bPpg = best(measured.filter(c => c.price_gbp > 0), c => c.evaluation.perf_per_gbp), bPpw = best(measured, c => c.evaluation.perf_per_watt);
      setHTML($("#summary", root), C.length ? html`<section class="readouts proc-readouts reveal">
        <div class="readout"><span class="r-label">Candidates</span><span class="r-value mono">${C.length}</span><span class="r-meta">${measured.length} measured · ${unmeasured ? html`<span class="warn-ink">${unmeasured} without benchmark data</span>` : "all measured"}</span></div>
        <div class="readout"><span class="r-label">Lowest 3-year cost</span><span class="r-value mono">${bTco ? gbp(bTco.evaluation.tco_gbp["3"]) : "—"}</span><span class="r-meta truncate">${bTco ? html`${bTco.name} · power ${bTco.watts_kind === "measured" ? "measured" : "estimated"}` : "needs a power figure"}</span></div>
        <div class="readout"><span class="r-label">Best performance per ${CUR()}</span><span class="r-value mono">${bPpg ? num(bPpg.evaluation.perf_per_gbp, 2) : "—"}</span><span class="r-meta truncate">${bPpg ? html`${bPpg.name} · events/s per ${CUR()}` : "needs a linked run and a price"}</span></div>
        <div class="readout"><span class="r-label">Best performance per watt</span><span class="r-value mono">${bPpw ? num(bPpw.evaluation.perf_per_watt, 2) : "—"}</span><span class="r-meta truncate">${bPpw ? html`${bPpw.name} · events/s per W` : "needs a measured wall-power reading"}</span></div></section>` : "");
      setHTML($("#table", root), C.length ? html`<section class="panel"><div class="panel-head"><div class="grow"><h3>Candidates</h3><div class="meta">Score = sysbench CPU events/s with all threads, from the linked run. Costs at ${CUR()}${S.kwh_price}/kWh, ${int(S.hours_per_year)} h/year.</div></div>
          <label class="select-wrap"><span class="sr-only">Sort candidates</span><select class="select sm" id="sort">${join(Object.entries(SORTS), ([k, l]) => html`<option value="${k}" ${k === st.sort ? "selected" : ""}>Sort: ${l}</option>`)}</select></label></div>
        <div class="table-wrap"><table class="table proc-table"><thead><tr><th>Candidate</th><th class="num">Price</th><th class="num">Power</th><th class="num">Energy / yr</th>
          <th class="num col-hide-md">1-year</th><th class="num tco3">3-year cost</th><th class="num col-hide-md">5-year</th><th class="num">Score</th><th class="num">Score / ${CUR()}</th><th class="num col-hide-sm">Score / ${CUR()} (3-yr)</th><th class="num">Score / W</th><th><span class="sr-only">Actions</span></th></tr></thead>
          <tbody>${join(sorted(), c => { const e = c.evaluation; return html`<tr>
            <td class="cand"><b>${c.name}</b><div class="sub">${[c.cpu, c.model, c.cores && `${c.cores}C`, c.threads && `${c.threads}T`, c.ram_gb && `${num(c.ram_gb, 0)} GB`].filter(Boolean).join(" · ") || "No specification entered"}</div>${c.notes ? html`<div class="sub ink-3 truncate" title="${c.notes}">${c.notes}</div>` : ""}</td>
            <td class="num mono">${gbp(c.price_gbp)}</td>
            <td class="num">${powerCell(e)}</td>
            <td class="num mono">${e.annual_cost_gbp == null ? html`<span class="ink-4">—</span>` : html`${gbp(e.annual_cost_gbp)}<div class="sub">${int(e.annual_kwh)} kWh</div>`}</td>
            <td class="num mono col-hide-md">${gbp(e.tco_gbp["1"])}</td><td class="num mono tco3"><b>${gbp(e.tco_gbp["3"])}</b></td><td class="num mono col-hide-md">${gbp(e.tco_gbp["5"])}</td>
            <td class="num">${e.score == null ? html`<span class="basis unmeasured">no benchmark data</span>` : html`<a class="mono" href="#/results/${c.run_id}">${metricValue(e.score, "events/s")}</a><div>${basis("measured", `run #${c.run_id}`)}</div>`}</td>
            <td class="num mono">${e.perf_per_gbp == null ? html`<span class="ink-4" title="${e.score == null ? "No linked run" : "Price is zero"}">—</span>` : num(e.perf_per_gbp, 2)}</td>
            <td class="num mono col-hide-sm">${e.perf_per_gbp_tco == null ? html`<span class="ink-4">—</span>` : num(e.perf_per_gbp_tco, 2)}</td>
            <td class="num">${e.perf_per_watt == null ? html`<span class="xsmall ink-3">${e.perf_per_watt_note || (e.score == null ? "no benchmark data" : "—")}</span>` : html`<span class="mono">${num(e.perf_per_watt, 2)}</span>`}</td>
            <td class="actions"><button class="btn ghost icon sm" data-edit="${c.id}" aria-label="Edit ${c.name}">${icon("edit")}</button><button class="btn ghost icon sm danger" data-del="${c.id}" aria-label="Remove ${c.name}">${icon("trash")}</button></td></tr>`; })}</tbody></table></div>
        <div class="panel-foot xsmall ink-3">${icon("info")} Power basis: <b>measured</b> (wall meter or iDRAC/Redfish, whole system), <b>estimated</b> (entered figure) or <b>unavailable</b>. If no figure is entered, a measured reading recorded on the linked run is used. Score / W is withheld unless power was measured for the whole system; RAPL (CPU package only) is shown separately and never used for perf/W or running cost. Candidates without a linked run stay unmeasured — no score is inferred from CPU model or core count.</div></section>`
        : empty({glyph: "pound", title: "No candidates yet", body: "Add a server you’re considering. Link a benchmark run to get measured performance; add a wall-meter reading to get performance per watt.", action: html`<button class="btn primary" data-add2>${icon("plus")}Add candidate</button>`}));
      $("#sort", root)?.addEventListener("change", e => { st.sort = e.target.value; paint(); });
      paintMap();
    };

    let mapChart = null;
    const paintMap = () => {
      const row = $("#map-row", root);
      mapChart?.destroy(); mapChart = null;
      if (!C.length) { setHTML(row, ""); return; }
      const plotted = C.filter(c => c.evaluation.score != null && c.evaluation.tco_gbp["3"] != null);
      const excluded = C.filter(c => !plotted.includes(c)).map(c => ({c, why: c.evaluation.score == null ? "no linked benchmark run" : "no power figure, so no running cost"}));
      setHTML(row, html`<div>${plotted.length ? chartCard({id: "valuemap", height: "tall", title: "Value map", meta: "Measured performance against 3-year cost of ownership. Up and to the left is better value.",
          note: "Filled points: running cost from measured power. Hollow points: running cost from estimated power."})
          : html`<section class="panel"><div class="panel-head"><h3>Value map</h3></div><div class="panel-body">${empty({compact: true, glyph: "target", title: "Nothing to plot yet", body: "A candidate appears here once it has a linked benchmark run and a power figure."})}</div></section>`}</div>
        <aside class="panel"><div class="panel-head"><h3>Not on the map</h3><span class="tag mono">${excluded.length}</span></div><div class="panel-body">
          ${excluded.length ? html`<ul class="excluded">${join(excluded, x => html`<li><b>${x.c.name}</b><span class="xsmall ink-3">${x.why}</span><button class="linkbtn xsmall" data-edit="${x.c.id}">${x.c.evaluation.score == null ? "Link a run" : "Add power"}</button></li>`)}</ul>`
            : html`<p class="xsmall ink-3">Every candidate has measured performance and a power figure.</p>`}</div></aside>`);
      if (!plotted.length) return;
      const color = c => SERIES[C.indexOf(c) % SERIES.length];
      mapChart = makeChart($("#valuemap", root), {type: "scatter", aria: `Value map of ${plotted.length} candidates: score against three-year cost`,
        data: {datasets: plotted.map(c => ({label: c.name, borderColor: color(c), backgroundColor: c.watts_kind === "measured" ? color(c) : "transparent", pointRadius: 7, pointHoverRadius: 8, pointBorderWidth: 2,
          data: [{x: c.evaluation.tco_gbp["3"], y: c.evaluation.score}]}))},
        plugins: [{id: "labels", afterDatasetsDraw(ch) {
          const g = ch.ctx; g.save(); g.font = "500 12px 'Plex Sans', sans-serif"; g.fillStyle = "#b3bcc8";
          ch.data.datasets.forEach((d, i) => { if (!ch.isDatasetVisible(i)) return; const p = ch.getDatasetMeta(i).data[0]; if (!p) return;
            const t = d.label.length > 28 ? `${d.label.slice(0, 26)}…` : d.label, w = g.measureText(t).width;
            const x = p.x + 12 + w > ch.chartArea.right ? p.x - 12 - w : p.x + 12; g.fillText(t, x, p.y + 4); });
          g.restore(); }}],
        options: {interaction: {mode: "nearest", intersect: true}, scales: {
            x: {beginAtZero: true, suggestedMax: Math.max(500, ...plotted.map(c => c.evaluation.tco_gbp["3"] * 1.15)), title: {display: true, text: `3-year cost of ownership (${CUR()})`}, ticks: {callback: v => gbp(v)}},
            y: {beginAtZero: true, grace: "10%", title: {display: true, text: "score (events/s, all threads)"}, ticks: {callback: axisNum}}},
          plugins: {crosshair: false, bl: {title: items => items[0].dataset.label, value: dp => metricValue(dp.parsed.y, "events/s"), label: () => "events/s (measured)",
            footer: items => { const c = plotted[items[0].datasetIndex]; return `3-year cost ${gbp(c.evaluation.tco_gbp["3"])} · power ${c.watts_kind === "measured" ? "measured" : "estimated"} ${num(c.watts, 0)} W`; }, xText: v => gbp(Number(v))}}}}, ctx);
      bindChartCard(row, "valuemap", () => mapChart, {xLabel: "3-year cost", unit: "events/s"});
    };

    /* ------------------------------------------------------------ add / edit */
    const editor = cand => {
      const c = cand || {name: "", cpu: "", model: "", price_gbp: "", cores: "", threads: "", ram_gb: "", watts: "", watts_kind: "estimated", run_id: "", notes: ""};
      const dlg = openDialog({title: cand ? `Edit ${cand.name}` : "Add candidate", sub: "Figures update live using the same server-side calculation as saved candidates. Nothing is stored until you save.", wide: true,
        body: html`<form id="cf" class="cand-form" novalidate>
          <div class="cf-grid">
            <div class="field span-2"><label class="label" for="cf-name">Name</label><input class="input" id="cf-name" name="name" required maxlength="80" placeholder="e.g. Dell R740 2× Gold 6230" value="${c.name}"></div>
            <div class="field"><label class="label" for="cf-cpu">CPU</label><input class="input" id="cf-cpu" name="cpu" maxlength="80" placeholder="e.g. 2× Xeon Gold 6230" value="${c.cpu || ""}"></div>
            <div class="field"><label class="label" for="cf-model">Server model</label><input class="input" id="cf-model" name="model" maxlength="80" value="${c.model || ""}"></div>
            <div class="field"><label class="label" for="cf-cores">Cores</label><input class="input mono" id="cf-cores" name="cores" type="number" min="1" max="1024" step="1" value="${c.cores ?? ""}"></div>
            <div class="field"><label class="label" for="cf-threads">Threads</label><input class="input mono" id="cf-threads" name="threads" type="number" min="1" max="2048" step="1" value="${c.threads ?? ""}"></div>
            <div class="field"><label class="label" for="cf-ram">RAM</label><div class="input-affix"><input class="input mono has-right" id="cf-ram" name="ram_gb" type="number" min="0" step="any" value="${c.ram_gb ?? ""}"><span class="affix right">GB</span></div></div>
            <div class="field"><label class="label" for="cf-price">Price</label><div class="input-affix"><span class="affix left">${CUR()}</span><input class="input mono has-left" id="cf-price" name="price_gbp" type="number" min="0" max="1000000" step="0.01" required value="${c.price_gbp}"></div></div>
            <div class="field"><label class="label" for="cf-watts">Typical power draw</label><div class="input-affix"><input class="input mono has-right" id="cf-watts" name="watts" type="number" min="0" max="20000" step="any" value="${c.watts ?? ""}"><span class="affix right">W</span></div></div>
            <fieldset class="field"><legend class="label">Power figure is</legend><div class="radio-row">
              <label class="check"><input type="radio" name="watts_kind" value="estimated" ${c.watts_kind !== "measured" ? "checked" : ""}>Estimated</label>
              <label class="check"><input type="radio" name="watts_kind" value="measured" ${c.watts_kind === "measured" ? "checked" : ""}>Measured at the wall</label></div></fieldset>
            <div class="field span-2"><label class="label" for="cf-run">Linked benchmark run</label><select class="select" id="cf-run" name="run_id">
              <option value="">None — no benchmark data</option>${join(scored, r => html`<option value="${r.id}" ${Number(c.run_id) === r.id ? "selected" : ""}>#${r.id} ${r.label || r.profile} · ${metricValue(scoreOf(r), "events/s")} events/s · ${r.host} · ${when(r.finished)}</option>`)}</select>
              <span class="hint">Only runs with a completed multi-thread CPU test can provide a score. Link the run measured on this exact machine.</span></div>
            <div class="field span-2"><label class="label" for="cf-notes">Notes</label><input class="input" id="cf-notes" name="notes" maxlength="500" value="${c.notes || ""}"></div>
          </div>
          <aside class="cf-preview" id="cf-prev" aria-live="polite"></aside>
          <div class="error span-all" id="cf-err" role="alert"></div></form>`,
        foot: html`<button class="btn ghost" data-cancel>Cancel</button><button class="btn primary" data-ok>${cand ? "Save changes" : "Add candidate"}</button>`});
      const f = dlg.body.querySelector("#cf"), prev = dlg.body.querySelector("#cf-prev"), err = dlg.body.querySelector("#cf-err");
      const body = () => {
        const v = k => f.elements.namedItem(k);
        const n = k => v(k).value === "" ? null : Number(v(k).value);
        return {name: v("name").value.trim(), cpu: v("cpu").value, model: v("model").value, price_gbp: n("price_gbp"), cores: n("cores"), threads: n("threads"), ram_gb: n("ram_gb"),
          watts: n("watts"), watts_kind: f.querySelector("[name=watts_kind]:checked").value, run_id: n("run_id"), notes: v("notes").value};
      };
      let seq = 0;
      const preview = debounce(async () => {
        const b = body(), my = ++seq;
        if (b.price_gbp == null) { setHTML(prev, html`<div class="eyebrow">Live evaluation</div><p class="xsmall ink-3">Enter a price to see costs.</p>`); return; }
        try {
          const r = await api("/candidates/preview", {method: "POST", body: {...b, name: b.name || "preview"}});
          if (my !== seq) return;
          const e = r.evaluation;
          setHTML(prev, html`<div class="eyebrow">Live evaluation</div>
            <dl class="kv tight">
              <dt>Energy / year</dt><dd class="mono">${e.annual_cost_gbp == null ? html`<span class="ink-3">needs power</span>` : html`${gbp(e.annual_cost_gbp)} <span class="ink-3 xsmall">${int(e.annual_kwh)} kWh</span>`}</dd>
              <dt>1-year cost</dt><dd class="mono">${gbp(e.tco_gbp["1"])}</dd>
              <dt>3-year cost</dt><dd class="mono"><b>${gbp(e.tco_gbp["3"])}</b></dd>
              <dt>5-year cost</dt><dd class="mono">${gbp(e.tco_gbp["5"])}</dd>
              <dt>Score</dt><dd>${e.score == null ? basis("unmeasured", "no benchmark data") : html`<span class="mono">${metricValue(e.score, "events/s")}</span> ${basis("measured", "measured")}`}</dd>
              <dt>Score / ${CUR()}</dt><dd class="mono">${e.perf_per_gbp == null ? "—" : num(e.perf_per_gbp, 2)}</dd>
              <dt>Score / W</dt><dd>${e.perf_per_watt == null ? html`<span class="xsmall ink-3">${e.perf_per_watt_note || "—"}</span>` : html`<span class="mono">${num(e.perf_per_watt, 2)}</span>`}</dd>
            </dl><p class="xsmall ink-3">At ${CUR()}${r.settings.kwh_price}/kWh and ${int(r.settings.hours_per_year)} h/year.</p>`);
          err.textContent = "";
        } catch (er) { if (my === seq) setHTML(prev, html`<div class="eyebrow">Live evaluation</div><p class="xsmall crit-ink">${er.message}</p>`); }
      }, 220);
      f.addEventListener("input", preview); f.addEventListener("change", preview);
      preview();
      dlg.foot.querySelector("[data-cancel]").onclick = () => dlg.close();
      const save = async ev => {
        ev?.preventDefault();
        const b = body();
        if (!b.name) { err.textContent = "Give the candidate a name."; f.elements.namedItem("name").focus(); return; }
        if (b.price_gbp == null) { err.textContent = "Enter a purchase price (0 is allowed for hardware you already own)."; f.elements.namedItem("price_gbp").focus(); return; }
        if (!f.checkValidity()) { f.reportValidity(); return; }
        try {
          await api(cand ? `/candidates/${cand.id}` : "/candidates", {method: cand ? "PUT" : "POST", body: b});
          ({settings: S, candidates: C} = await api("/candidates"));
          dlg.close(); paint();
          toast(cand ? `Saved ${b.name}` : `Added ${b.name}`, {sub: b.run_id ? `Linked to run #${b.run_id}` : "No benchmark data linked"});
        } catch (er) { err.textContent = er.message; }
      };
      dlg.foot.querySelector("[data-ok]").onclick = save;
      f.addEventListener("submit", save);
    };
    $("#add", root).addEventListener("click", () => editor(null));
    on(root, "click", "[data-add2]", () => editor(null));
    on(root, "click", "[data-edit]", (e, b) => editor(C.find(c => c.id === Number(b.dataset.edit))));
    on(root, "click", "[data-del]", async (e, b) => {
      const c = C.find(x => x.id === Number(b.dataset.del));
      if (!c || !await confirmDialog({title: `Remove ${c.name}?`, danger: true, confirm: "Remove candidate", body: "The candidate and its notes are deleted. Linked benchmark runs are not affected."})) return;
      try { await api(`/candidates/${c.id}`, {method: "DELETE"}); C = C.filter(x => x.id !== c.id); paint(); toast(`Removed ${c.name}`, {kind: "info"}); }
      catch (er) { toast("Couldn’t remove the candidate", {kind: "error", sub: er.message}); }
    });
    $("#export", root).addEventListener("click", () => {
      const rows = [["name", "cpu", "model", "cores", "threads", "ram_gb", "price_gbp", "watts", "watts_basis", "kwh_price", "hours_per_year", "annual_kwh", "annual_cost_gbp", "tco_1y_gbp", "tco_3y_gbp", "tco_5y_gbp", "score_events_s", "score_basis", "linked_run", "score_per_gbp", "score_per_gbp_tco3", "score_per_watt", "notes"]];
      for (const c of sorted()) { const e = c.evaluation; rows.push([c.name, c.cpu, c.model, c.cores, c.threads, c.ram_gb, c.price_gbp, c.watts, e.power_basis, S.kwh_price, S.hours_per_year, e.annual_kwh, e.annual_cost_gbp, e.tco_gbp["1"], e.tco_gbp["3"], e.tco_gbp["5"], e.score, e.score_basis, c.run_id, e.perf_per_gbp, e.perf_per_gbp_tco, e.perf_per_watt ?? e.perf_per_watt_note, c.notes]); }
      download(`benchlab-procurement-${new Date().toISOString().slice(0, 10)}.csv`, csv(rows));
      toast(`Exported ${plural(C.length, "candidate")}`);
    });

    paint();
  },
};

/** Power with its basis. RAPL (package-only) is shown as a separate, partial reading. */
function powerCell(e) {
  const src = {wall: "wall meter", redfish: "iDRAC/Redfish", entered: null}[e.power_source] ?? e.power_source;
  const main = e.power_watts == null ? html`<span class="basis unmeasured">unavailable</span>`
    : html`<span class="mono">${num(e.power_watts, 0)} W</span><div>${basis(e.power_basis === "measured" ? "measured" : "estimated", e.power_basis === "measured" ? `measured${src ? ` · ${src}` : ""}` : "estimate")}</div>`;
  return e.rapl_watts != null ? html`${main}<div class="xsmall ink-3" title="CPU package power from RAPL; excludes memory, drives, fans and PSU losses">RAPL ${num(e.rapl_watts, 0)} W (CPU only)</div>` : main;
}
