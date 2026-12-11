// GPU: measure this browser's rendering, and compare devices. Rendering (measured in a browser) and compute (measured
// natively by the agent) are different workloads on different software stacks; they are shown side by side and never
// combined into one figure.
import {html, join, setHTML, $, $$, on} from "../lib/dom.js";
import {metricValue, ago, fullWhen, approxDuration} from "../lib/format.js";
import {icon} from "../ui/icons.js";
import {pageHead, skeleton, kv, empty} from "../ui/components.js";
import {toast} from "../ui/toast.js";
import {getCatalogue} from "../lib/store.js";
import {metric, GPU_COMPUTE, GPU_RENDER, GPU_WEBGPU, STATUS_LABEL} from "../lib/metrics.js";
import {detect, run as runBench, TESTS as WEB_TESTS} from "../lib/webbench.js";

const PREFS = [["default", "Browser default"], ["high-performance", "High performance (discrete GPU)"], ["low-power", "Low power (integrated GPU)"]];
// Rates in the billions and trillions are shown with SI prefixes here (G = 10^9, T = 10^12); the Results page keeps every digit.
const big = (v, unit) => ["ops/s", "FLOP/s"].includes(unit) && Math.abs(v) >= 1e6 ? (v >= 1e12 ? `${(v / 1e12).toFixed(2)} T` : v >= 1e9 ? `${(v / 1e9).toFixed(2)} G` : `${(v / 1e6).toFixed(1)} M`) : metricValue(v, unit);
const val = (run, def) => { const v = metric(run, def.test, def.key(run)); return v == null ? html`<span class="ink-4">—</span>` : html`<span class="mono">${big(v, def.unit)}</span>`; };
const head = defs => join(defs, d => html`<th class="num" title="${d.test}">${d.label}<div class="xsmall ink-3">${d.unit}</div></th>`);

export default {
  title: "GPU",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const [cat, hosts] = await Promise.all([getCatalogue(), ctx.api("/hosts")]);
    const titles = Object.fromEntries((cat.browser_tests || []).map(t => [t.id, t]));
    const st = {pref: "default", duration: 5, sustained: false, host: "", device: "", label: "", running: false, ac: null, env: null,
      results: null, saved: null, progress: {}, msg: ""};
    try { Object.assign(st, JSON.parse(localStorage.getItem("benchlab.gpu") || "{}")); } catch {}
    const remember = () => { try { localStorage.setItem("benchlab.gpu", JSON.stringify({pref: st.pref, duration: st.duration, host: st.host, device: st.device})); } catch {} };
    const chosen = () => WEB_TESTS.filter(t => !t.long || st.sustained).map(t => t.id);
    const estimate = () => chosen().reduce((a, id) => a + ({"web.render.pacing": st.duration + 14, "web.render.throughput": 3 * (st.duration + 2), "web.render.sustained": 62,
      "web.gpu.compute": 2 * (st.duration + 2)}[id] ?? st.duration + 3), 0);
    let devices = {render: [], compute: []};

    async function loadDevices() {
      const runs = await ctx.api("/runs?limit=400");
      const done = runs.filter(r => ["done", "partial"].includes(r.status));
      const latest = pred => { const m = new Map(); for (const r of done) if (pred(r) && !m.has(r.host_id)) m.set(r.host_id, r); return [...m.values()]; };
      const render = latest(r => r.source === "browser");
      const compute = await Promise.all(latest(r => r.tests.some(t => t.category === "gpu" && t.status === "done")).map(r => ctx.api(`/runs/${r.id}`)));
      devices = {render, compute};
    }

    const envPanel = () => {
      const e = st.env;
      if (!e) return html`<p class="ink-3">Detecting what this browser draws with…</p>`;
      const gl = e.webgl, wg = e.webgpu;
      return html`${e.software_rendering ? html`<div class="callout warn">${icon("alert")}<div><strong>This browser is drawing in software (${e.software_reason}).</strong>
          Results here would measure the CPU, not a GPU. Check that hardware acceleration is enabled in the browser and that the graphics driver is in use.</div></div>` : ""}
        ${!gl.available ? html`<div class="callout crit">${icon("alert")}<div><strong>WebGL2 is not available in this browser.</strong> The rendering tests cannot run.</div></div>` : ""}
        ${kv([["Renderer", html`<b>${gl.renderer || "—"}</b>`, gl.masked ? "this browser hides the real renderer name" : ""],
          ["Graphics API", html`<span class="mono xsmall">${gl.version || "WebGL2 unavailable"}</span>`],
          ["Acceleration", e.software_rendering ? html`<span class="tag warn">software</span>` : gl.available ? html`<span class="tag">undetermined</span>` : "—"],
          ["WebGPU", wg.available ? html`<span class="mono xsmall">${[wg.vendor, wg.architecture, wg.device, wg.description].filter(Boolean).join(" · ") || "adapter available"}</span>${wg.fallback ? html` <span class="tag warn">software fallback</span>` : ""}` : html`<span class="ink-3">${wg.reason}</span>`],
          ["Browser", `${e.browser}${e.os ? ` on ${e.os}` : ""}`],
          ["Screen", `${e.screen.width}×${e.screen.height} at ${e.screen.dpr}× · ${e.hardware_concurrency ?? "?"} logical CPUs`]])}`;
    };

    const progressList = () => html`<ol class="plain gpu-steps">${join(chosen(), id => { const p = st.progress[id] || {};
      return html`<li class="row" style="gap:var(--sp-3)"><span class="status s-${p.status || "queued"} compact">${icon(p.status === "done" ? "check-circle" : p.status === "running" ? "spinner" : p.status === "failed" ? "x-circle" : p.status === "skipped" ? "minus" : "queued")}</span>
        <span class="grow">${titles[id]?.title || id}${p.error ? html`<div class="xsmall ink-3">${p.error}</div>` : p.status === "running" && st.msg ? html`<div class="xsmall ink-3">${st.msg}</div>` : ""}</span>
        <span class="xsmall ink-3">${STATUS_LABEL[p.status] || ""}</span></li>`; })}</ol>`;

    const resultPanel = () => !st.results ? "" : html`<section class="panel reveal"><div class="panel-head"><div class="grow"><h3>This measurement</h3>
        <div class="meta">${st.saved ? html`Saved as <a href="#/results/${st.saved.id}">run #${st.saved.id}</a>${st.saved.host_created ? " on a new browser-only device" : ""}.` : "Not saved."}</div></div></div>
      <div class="table-wrap"><table class="table"><thead><tr><th>Test</th><th>Metric</th><th class="num">Value</th></tr></thead><tbody>
      ${join(st.results, t => t.status !== "done" ? html`<tr><td>${titles[t.test_id]?.title || t.test_id}</td><td colspan="2" class="ink-3">${STATUS_LABEL[t.status] || t.status}: ${t.error || ""}</td></tr>`
        : join(t.metrics, (m, i) => html`<tr>${i === 0 ? html`<td rowspan="${t.metrics.length}">${titles[t.test_id]?.title || t.test_id}${join(t.notes || [], n => html`<div class="xsmall warn-ink">${n}</div>`)}</td>` : ""}
          <td>${m.label}</td><td class="num"><span class="mono">${big(m.value, m.unit)}</span> <span class="xsmall ink-3">${m.unit}</span></td></tr>`))}</tbody></table></div></section>`;

    const deviceTables = () => html`
      <section class="panel reveal"><div class="panel-head"><div class="grow"><h3>${icon("activity")}Rendering by device</h3>
        <div class="meta">The latest browser measurement of each device. Reported by the browser on that device; refresh-capped figures describe smoothness, off-screen figures describe throughput.</div></div></div>
        ${devices.render.length ? html`<div class="table-wrap"><table class="table"><thead><tr><th>Device</th>${head(GPU_RENDER)}</tr></thead><tbody>
          ${join(devices.render, r => { const b = r.env?.browser || {}; return html`<tr><td><a href="#/results/${r.id}"><b>${r.host}</b></a>
            <div class="xsmall ink-3">${b.webgl?.renderer || "renderer not reported"}</div>
            <div class="xsmall ink-3">${b.browser || ""}${b.os ? ` · ${b.os}` : ""} · ${ago(r.finished)}${b.software_rendering ? html` · <span class="tag warn">software rendering</span>` : ""}</div></td>
            ${join(GPU_RENDER, d => html`<td class="num">${val(r, d)}</td>`)}</tr>`; })}</tbody></table></div>
          ${devices.render.some(r => r.tests.some(t => t.test_id.startsWith("web.gpu.") && t.status === "done")) ? html`<div class="table-wrap"><table class="table"><thead><tr><th>Device (WebGPU compute in the browser)</th>${head(GPU_WEBGPU)}</tr></thead><tbody>
            ${join(devices.render.filter(r => r.tests.some(t => t.test_id.startsWith("web.gpu.") && t.status === "done")), r => html`<tr><td><b>${r.host}</b><div class="xsmall ink-3">${[r.env?.browser?.webgpu?.vendor, r.env?.browser?.webgpu?.architecture, r.env?.browser?.webgpu?.description].filter(Boolean).join(" · ")}</div></td>${join(GPU_WEBGPU, d => html`<td class="num">${val(r, d)}</td>`)}</tr>`)}</tbody></table></div>` : ""}`
          : empty({glyph: "activity", compact: true, title: "No browser measurements yet", body: "Open this page on the device you want to judge and run the measurement above."})}</section>
      <section class="panel reveal"><div class="panel-head"><div class="grow"><h3>${icon("bolt")}Native compute by device</h3>
        <div class="meta">The latest <span class="mono">gpu.*</span> results from each host’s agent (OpenCL). Compare only like with like: the driver and OpenCL platform are part of the result.</div></div>
        <a class="btn sm" href="#/runner/profile:gpu-compute">${icon("play")}Run gpu-compute</a></div>
        ${devices.compute.length ? html`<div class="table-wrap"><table class="table"><thead><tr><th>Host and device</th>${head(GPU_COMPUTE)}</tr></thead><tbody>
          ${join(devices.compute, r => { const p = r.tests.find(t => t.category === "gpu" && t.status === "done")?.params || {}; return html`<tr><td><a href="#/results/${r.id}"><b>${r.host}</b></a>
            <div class="xsmall ink-3">${p.device || "device not recorded"}${p.software ? html` <span class="tag warn">software device</span>` : ""}${p.unified_memory ? " · shares host memory" : ""}</div>
            <div class="xsmall ink-3">${[p.platform, p.driver && `driver ${p.driver}`, p.device_version].filter(Boolean).join(" · ")} · ${ago(r.finished)}</div></td>
            ${join(GPU_COMPUTE, d => html`<td class="num">${val(r, d)}</td>`)}</tr>`; })}</tbody></table></div>`
          : empty({glyph: "bolt", compact: true, title: "No native GPU results yet", body: "Hosts whose agent has GPU access and whose policy allows the gpu category can run the gpu-compute profile."})}</section>`;

    const paint = () => {
      const agentHosts = hosts.filter(h => !h.removed);
      setHTML(root, html`<div class="page gpu">
        ${pageHead({title: "GPU", sub: "Rendering is measured in the browser of the device you are judging. Compute is measured natively by the agent. They are different workloads and are never combined into one score."})}
        <section class="panel reveal"><div class="panel-head"><div class="grow"><h3>${icon("activity")}Measure this browser</h3>
          <div class="meta">Runs on the device showing this page, with the GPU and driver its browser uses. Keep this tab visible and leave the device alone while it runs.</div></div></div>
          <div class="gpu-grid">
            <div id="gpu-env">${envPanel()}</div>
            <form id="gpu-form" class="form-grid">
              <label class="field wide"><span class="label">This device is</span><select class="input" name="host" ${st.running ? "disabled" : ""}>
                <option value="">A device without an agent (name it below)</option>
                ${join(agentHosts, h => html`<option value="${h.id}" ${String(h.id) === String(st.host) ? "selected" : ""}>${h.display_name}${h.kind === "browser" ? " (browser only)" : ""}</option>`)}</select></label>
              <label class="field wide" id="gpu-dev" ${st.host ? "hidden" : ""}><span class="label">Device name</span><input class="input" name="device" maxlength="60" placeholder="e.g. Wyse 5070 wall panel" value="${st.device}" ${st.running ? "disabled" : ""}></label>
              <label class="field"><span class="label">GPU preference</span><select class="input" name="pref" ${st.running ? "disabled" : ""}>${join(PREFS, ([v, l]) => html`<option value="${v}" ${v === st.pref ? "selected" : ""}>${l}</option>`)}</select>
                <span class="hint">A request to the browser on machines with two GPUs. The renderer actually used is recorded.</span></label>
              <label class="field"><span class="label">Sample duration</span><select class="input" name="duration" ${st.running ? "disabled" : ""}>${join([3, 5, 10, 20], d => html`<option value="${d}" ${d === st.duration ? "selected" : ""}>${d} s per sample</option>`)}</select></label>
              <label class="field wide"><span class="label">Label <span class="ink-4">(optional)</span></span><input class="input" name="label" maxlength="80" value="${st.label}" ${st.running ? "disabled" : ""}></label>
              <label class="check wide"><input type="checkbox" name="sustained" ${st.sustained ? "checked" : ""} ${st.running ? "disabled" : ""}>Include the 60-second sustained test (thermal and power limiting)</label>
              <div class="row wide" style="gap:var(--sp-3)">
                ${st.running ? html`<button type="button" class="btn danger" data-cancel>${icon("stop")}Cancel</button>` : html`<button type="submit" class="btn primary" ${st.env?.webgl?.available ? "" : "disabled"}>${icon("play", "fill")}Measure and save</button>`}
                <span class="xsmall ink-3">${approxDuration(estimate())} · ${chosen().length} tests</span></div>
            </form>
          </div>
          <div id="gpu-stage" class="gpu-stage"></div>
          <div id="gpu-progress">${st.running || st.results ? progressList() : ""}</div>
        </section>
        <div id="gpu-result">${resultPanel()}</div>
        <div id="gpu-devices">${deviceTables()}</div></div>`);
    };

    const readForm = () => { const f = $("#gpu-form", root); if (!f) return;
      st.host = f.host.value; st.device = f.device.value.trim(); st.pref = f.pref.value; st.duration = Number(f.duration.value); st.label = f.label.value.trim(); st.sustained = f.sustained.checked; };
    on(root, "change", "#gpu-form", async e => {
      readForm(); remember();
      $("#gpu-dev", root).hidden = !!st.host;
      if (e.target.name === "pref") { st.env = await detect(st.pref); setHTML($("#gpu-env", root), envPanel()); }
      if (["duration", "sustained"].includes(e.target.name)) paint();
    });
    on(root, "click", "[data-cancel]", () => st.ac?.abort());
    on(root, "submit", "#gpu-form", async e => {
      e.preventDefault();
      readForm(); remember();
      if (!st.host && st.device.length < 2) { toast("Name this device or choose a host", {kind: "error"}); return; }
      st.running = true; st.results = null; st.saved = null; st.progress = {}; st.msg = ""; st.ac = new AbortController();
      paint();
      const stage = $("#gpu-stage", root);
      const repaint = () => { const n = $("#gpu-progress", root); if (n) setHTML(n, progressList()); };
      try {
        st.env = await detect(st.pref);
        const tests = await runBench({tests: chosen(), duration: st.duration, powerPreference: st.pref, stage, signal: st.ac.signal,
          onStatus: (id, m) => { st.msg = m; repaint(); },
          onTest: (id, status, rec) => { st.progress[id] = {status, error: rec?.error}; st.msg = ""; repaint(); }});
        st.results = tests;
        st.saved = await ctx.api("/browser-runs", {method: "POST", body: {host_id: st.host ? Number(st.host) : null, device_name: st.host ? null : st.device,
          label: st.label, duration: st.duration, power_preference: st.pref, env: st.env, tests}});
        toast(`Saved as run #${st.saved.id}`, {kind: "ok"});
        await loadDevices();
      } catch (err) {
        if (err.name === "AbortError") toast("Measurement cancelled", {kind: "info"});
        else toast("The measurement could not be completed", {kind: "error", sub: err.message, timeout: 0});
      }
      st.running = false; st.ac = null;
      if (ctx.alive) paint();
    });
    ctx.cleanup(() => st.ac?.abort());

    await loadDevices();
    paint();
    detect(st.pref).then(env => { st.env = env; if (ctx.alive && !st.running) paint(); });
    return {};
  },
};
