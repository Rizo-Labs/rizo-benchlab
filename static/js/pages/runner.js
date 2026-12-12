// Run: choose host → profile → tests → parameters → review → run → observe → analyse.
// Progress shown here is only what the backend reports: per-test status, recorded timestamps and the engine's own
// duration estimates (always labelled as estimates). Nothing animates as complete before the server says so.
import {html, join, setHTML, on, $, $$, debounce, el} from "../lib/dom.js";
import {api, serverNow} from "../lib/api.js";
import {getCatalogue, activity} from "../lib/store.js";
import {metricValue, approxDuration, duration, clock, when, bytesGB, int, plural, mb} from "../lib/format.js";
import {RUN_CATS as CATS, HEADLINES, delta, valueOf, compat, TERMINAL, ACTIVE} from "../lib/metrics.js";
import {localTransition, flash, reduced} from "../lib/motion.js";
import {icon} from "../ui/icons.js";
import {status, pageHead, deltaTag, skeleton} from "../ui/components.js";
import {confirmDialog, openDialog} from "../ui/dialog.js";
import {toast} from "../ui/toast.js";
import {trackHTML} from "./overview.js";

const STEP = (n, title, sub, body, extra = "") => html`<section class="step reveal" style="--i:${n}">
  <div class="step-n" aria-hidden="true">${String(n).padStart(2, "0")}</div>
  <div class="step-body"><div class="step-head"><h2>${title}</h2>${sub ? html`<p>${sub}</p>` : ""}${extra}</div>${body}</div></section>`;

export default {
  title: "Run",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const [cat, profiles, allHosts] = await Promise.all([getCatalogue(), ctx.api("/profiles"), ctx.api("/hosts")]);
    const L = cat.limits;
    const hosts = allHosts.filter(h => h.uid && !h.removed);
    const RUNNABLE = ["idle", "busy", "offline", "unavailable"];
    const byId = Object.fromEntries(cat.tests.map(t => [t.id, t]));
    const st = {
      profiles, profile: null, cfg: null, label: "", est: null, estSeq: 0, submitting: false,
      focus: null, run: null, cancelReq: new Set(), lastStatuses: {}, runs: null, dismissed: new Set(),
      sel: new Set(), mode: "sequential", maxPar: 2, confirmSat: false, confirmProd: false, preset: "custom", threadsSet: false,
    };
    const preHost = params.startsWith("host:") ? Number(params.slice(5)) : null;
    if (preHost && hosts.some(h => h.id === preHost)) st.sel.add(preHost);
    else if (hosts.filter(h => RUNNABLE.includes(h.state)).length === 1) st.sel.add(hosts.find(h => RUNNABLE.includes(h.state)).id);
    const selHosts = () => hosts.filter(h => st.sel.has(h.id));
    // A test is offered when at least one chosen host can run it. Tests a host cannot run (platform, agent version or
    // its local policy) are never dropped silently: they are listed per host with the server's reason, and each run
    // records them as skipped.
    const runsOn = (h, id) => h.limits?.tests ? h.limits.tests.includes(id) : !id.startsWith("mac.");
    const whyNot = (h, id) => h.limits?.unavailable?.[id] || `not available on ${h.platform || "this host"}`;
    const testAvailable = test => selHosts().length ? selHosts().some(h => runsOn(h, test.id)) : !test.id.startsWith("mac.");
    const skipsFor = h => st.cfg.tests.filter(id => byId[id] && !runsOn(h, id)).map(id => ({id, why: whyNot(h, id)}));
    const nowhere = () => selHosts().length ? st.cfg.tests.filter(id => byId[id] && !selHosts().some(h => runsOn(h, id))) : [];
    // Worker ceiling: the smallest permitted maximum across the chosen hosts (the server re-validates per host).
    const ncpuOf = () => { const v = selHosts().map(h => h.limits?.max_workers || 1); return v.length ? Math.max(1, Math.min(...v)) : 1; };
    const pick = name => profiles.find(p => p.name === name);
    const pre = params.startsWith("profile:") ? params.slice(8) : null;
    const defaultProfile = () => selHosts().length && selHosts().every(h => h.platform === "macos") && pick("macos-bounded")
      ? "macos-bounded" : pick("standard") ? "standard" : profiles[0].name;
    st.profile = pre && pick(pre) ? pre : defaultProfile();
    const fitThreads = () => {
      // Default to one worker fewer than the smallest host (never saturating by default); the user may raise it and confirm.
      const n = ncpuOf(), logicals = selHosts().map(h => h.limits?.logical_cpus || n);
      const cap = Math.min(n, ...logicals.map(l => l > 1 ? l - 1 : 1));
      // Until the user sets a worker count, refit from the profile on every target change: the value fitted while no
      // host was selected (1) must not stick once hosts are chosen.
      const want = st.threadsSet ? st.cfg.max_threads : (pick(st.profile)?.config?.max_threads || cap);
      st.cfg.max_threads = Math.max(1, Math.min(want, n));
    };
    const fitTests = () => { st.cfg.tests = st.cfg.tests.filter(id => byId[id]); };
    st.cfg = structuredClone(pick(st.profile).config);
    fitThreads(); fitTests();
    st.focus = /^\d+$/.test(params) ? Number(params) : null;

    setHTML(root, html`<div class="page runner">
      ${pageHead({title: "Run benchmarks", sub: "Fixed, validated workloads only. Jobs are leased to each host’s agent, checked again against that host’s local safety policy, and run one at a time per physical machine. Nothing runs until you queue it."})}
      <div id="live-slot"></div>
      <div class="composer">
        <div class="composer-main">
          ${STEP(1, "Target hosts", "One host, several, or a whole group. Guests of the same physical machine never run at the same time.", html`<div id="targets"></div>`, html`<span class="step-aside" id="targets-count"></span>`)}
          ${STEP(2, "Profile", "A starting point. Adjusting tests or parameters makes it a custom run; save it as a profile to reuse it.", html`<div class="profiles" role="radiogroup" aria-label="Benchmark profile" id="profiles"></div>`)}
          ${STEP(3, "Tests", null, html`<div id="tests" class="test-groups"></div>`, html`<span class="step-aside" id="tests-count"></span>`)}
          ${STEP(4, "Parameters", "Applied to every selected test. Limits are enforced by the server.", html`<div id="params"></div>`)}
        </div>
        <aside class="composer-side"><div class="panel review" id="review" aria-live="polite"></div></aside>
      </div>
      <div id="queue-slot"></div></div>`);

    /* ------------------------------------------------------------ composer: target hosts */
    // Detected hardware and the ceiling a benchmark may use are shown apart; the ceiling names what holds it down.
    const topoText = t => t?.logical_cpus ? `${t.sockets ? `${t.sockets} socket${t.sockets > 1 ? "s" : ""} · ` : ""}${t.physical_cores ? `${t.physical_cores} cores · ` : ""}${t.logical_cpus} logical${t.numa_nodes > 1 ? ` · ${t.numa_nodes} NUMA` : ""}` : "topology pending";
    const capWhy = lim => (lim.limited_by || []).map(x => `${x.source}: ${x.max_workers} (${x.how})`).join("; ");
    const hostCaps = h => {
      const lim = h.limits || {}, t = lim.topology || {}, capped = t.logical_cpus && lim.max_workers < t.logical_cpus;
      const sto = (lim.categories || []).includes("storage");
      return html`<span class="cap-detected mono" title="Detected by the agent">${t.logical_cpus ?? "?"}T</span>
        <span class="cap-allowed mono${capped ? " warn-ink" : ""}" title="${capped ? `Limited: ${capWhy(lim)}` : "Every logical CPU is permitted"}">${capped ? icon("lock") : ""}≤${lim.max_workers ?? "?"}</span>
        <span class="cap-sto${sto ? "" : " ink-4"}" title="${sto ? "Storage tests permitted on named scratch directories" : `Storage disabled: ${(lim.storage_blocked_by || []).join(", ")}`}">${icon("disk")}${sto ? "" : "off"}</span>`;
    };
    const groups = [...new Set(hosts.map(h => h.group).filter(Boolean))].sort();
    const lampFor = s => s === "idle" ? "ok" : s === "busy" ? "live" : s === "offline" || s === "unavailable" ? "warn" : "off";
    const paintTargets = () => {
      const box = $("#targets", root);
      if (!hosts.length) {
        setHTML(box, html`<div class="callout info">${icon("info")}<div><strong>No enrolled hosts yet.</strong> Add one from <a href="#/hosts">Hosts</a>: it generates a one-time install command for the agent.</div></div>`);
        return;
      }
      setHTML(box, html`${groups.length ? html`<div class="chips" role="group" aria-label="Select a group">${join(groups, g => html`<button type="button" class="chip" data-group="${g}">${icon("layers")}${g} <span class="mono ink-3">${hosts.filter(h => h.group === g).length}</span></button>`)}</div>` : ""}
        <div class="host-pick" role="group" aria-label="Target hosts">${join(hosts, h => {
          const ok = RUNNABLE.includes(h.state), lim = h.limits || {};
          return html`<label class="hp-row${ok ? "" : " disabled"}"><span class="check"><input type="checkbox" value="${h.id}" ${st.sel.has(h.id) ? "checked" : ""} ${ok ? "" : "disabled"}></span>
            <span class="lamp ${lampFor(h.state)}" title="${h.state}"></span>
            <span class="hp-main"><b>${h.display_name}</b>${h.group ? html` <span class="tag">${h.group}</span>` : ""}${lim.production ? html` <span class="tag warn">production</span>` : ""}
              <span class="xsmall ink-3">${h.summary ? `${h.summary.cpu} · ${topoText(lim.topology)}` : "inventory pending"} · ${h.classification}${h.platform === "windows" ? " · Windows" : h.platform === "macos" ? " · macOS" : ""}${Object.values(h.limits?.unavailable || {}).some(w => /agent/.test(w)) ? html` · <span class="warn-ink">agent upgrade adds tests</span>` : ""}${h.parent_id ? ` on ${hosts.find(x => x.id === h.parent_id)?.display_name || "host #" + h.parent_id}` : ""}</span></span>
            <span class="hp-lim xsmall">${hostCaps(h)}</span>
            <span class="hp-state xsmall">${h.state}</span></label>`; })}</div>
        <div class="mode-row ${st.sel.size > 1 ? "" : "inactive"}">
          <div class="seg" role="group" aria-label="Execution mode" data-seg="mode"><span class="seg-thumb" aria-hidden="true"></span>
            <button type="button" data-value="sequential" aria-pressed="${st.mode === "sequential"}">${icon("list")}Sequential</button>
            <button type="button" data-value="parallel" aria-pressed="${st.mode === "parallel"}">${icon("layers")}Controlled parallel</button></div>
          <label class="field inline ${st.mode === "parallel" ? "" : "inactive"}"><span class="label">At most</span><input class="input sm" type="number" id="maxpar" min="1" max="16" value="${st.maxPar}" style="width:4.5rem"><span class="ink-3 xsmall">hosts at once</span></label>
          <span class="xsmall ink-3">${st.mode === "sequential" ? "Hosts run one after another in the order shown." : "Different physical machines run together; guests of one machine still take turns."}</span></div>
        ${capNotes()}`);
      setHTML($("#targets-count", root), html`<span class="mono">${st.sel.size}</span> of ${hosts.length} selected`);
      requestAnimationFrame(() => { const b = box.querySelector("[data-seg=mode]"); if (b) { const t = b.querySelector(".seg-thumb"), a = b.querySelector("[aria-pressed=true]"); if (t && a) { t.style.width = a.offsetWidth + "px"; t.style.transform = `translateX(${a.offsetLeft}px)`; } } });
    };
    const capNotes = () => {
      const notes = selHosts().filter(h => (h.limits?.limited_by || []).length || (h.limits?.storage_blocked_by || []).length);
      if (!notes.length) return "";
      return html`<div class="callout info compact cap-notes">${icon("info")}<div class="xsmall">${join(notes, h => { const l = h.limits;
        return html`<div><b>${h.display_name}</b>: ${(l.limited_by || []).length ? html`benchmarks may use ${l.max_workers} of ${l.topology?.logical_cpus} detected logical CPUs (${capWhy(l)}).` : ""}
          ${(l.storage_blocked_by || []).length ? html` Storage tests are off (${l.storage_blocked_by.join(", ")}).` : ""}
          ${l.policy_generation < 2 && l.policy_class === "physical" ? html` This is the agent’s generation-1 <i>physical</i> default; upgrading the agent to 2.4 replaces an unedited default with one that allows every CPU and storage, each confirmed per run.` : ""}</div>`; })}</div></div>`;
    };
    on($("#targets", root), "change", "input[type=checkbox]", (e, cb) => {
      cb.checked ? st.sel.add(Number(cb.value)) : st.sel.delete(Number(cb.value));
      targetsChanged();
    });
    on($("#targets", root), "click", "[data-group]", (e, b) => {
      const ids = hosts.filter(h => h.group === b.dataset.group && RUNNABLE.includes(h.state)).map(h => h.id);
      const all = ids.every(id => st.sel.has(id));
      ids.forEach(id => all ? st.sel.delete(id) : st.sel.add(id));
      targetsChanged();
    });
    on($("#targets", root), "click", "[data-seg=mode] button", (e, b) => { st.mode = b.dataset.value; paintTargets(); });
    on($("#targets", root), "input", "#maxpar", (e, i) => { const v = Number(i.value); if (Number.isInteger(v) && v >= 1 && v <= 16) st.maxPar = v; });

    /* ------------------------------------------------------------ composer: profiles */
    const ORDER = ["quick", "standard", "thorough", "cpu-only", "memory-only", "storage-only"];
    const ordered = () => st.profiles.filter(p => p.config.tests.some(id => byId[id] && testAvailable(byId[id])))
      .sort((a, b) => (a.builtin === b.builtin ? 0 : a.builtin ? -1 : 1) || ((ORDER.indexOf(a.name) + 1 || 99) - (ORDER.indexOf(b.name) + 1 || 99)) || a.name.localeCompare(b.name));
    const paintProfiles = () => setHTML($("#profiles", root), join(ordered(), p => html`<button type="button" role="radio" class="profile" data-p="${p.name}" aria-checked="${p.name === st.profile}" tabindex="${p.name === st.profile ? 0 : -1}">
        <span class="pr-name">${p.name}${p.builtin ? "" : html` <span class="tag">custom</span>`}</span>
        <span class="pr-desc">${p.description || "Saved profile"}</span>
        <span class="pr-meta mono">${plural(p.config.tests.length, "test")} · ${approxDuration(p.estimated_seconds)}</span></button>`));
    on($("#profiles", root), "click", "[role=radio]", (e, b) => selectProfile(b.dataset.p));
    $("#profiles", root).addEventListener("keydown", e => {
      const list = $$("[role=radio]", $("#profiles", root)), i = list.indexOf(document.activeElement);
      if (i < 0 || !["ArrowRight", "ArrowLeft", "ArrowDown", "ArrowUp"].includes(e.key)) return;
      e.preventDefault();
      const n = list[(i + (["ArrowRight", "ArrowDown"].includes(e.key) ? 1 : -1) + list.length) % list.length];
      n.focus(); selectProfile(n.dataset.p);
    });
    const selectProfile = name => {
      st.profile = name; st.cfg = structuredClone(pick(name).config); st.threadsSet = false; fitThreads(); fitTests();
      $$("[role=radio]", $("#profiles", root)).forEach(b => { const on_ = b.dataset.p === name; b.setAttribute("aria-checked", String(on_)); b.tabIndex = on_ ? 0 : -1; });
      paintTests(); paintParams(); changed();
    };
    const targetsChanged = () => {
      st.confirmSat = false; st.confirmProd = false;
      const defaults = defaultProfile();
      if (defaults !== st.profile && [st.profile, defaults].includes("macos-bounded")) {
        st.profile = defaults;
        st.cfg = structuredClone(pick(defaults).config);
      }
      fitThreads(); fitTests(); paintTargets(); paintProfiles(); paintTests(); paintParams(); changed();
    };

    /* ------------------------------------------------------------ composer: tests */
    const estFor = id => st.est?.valid ? st.est.tests.find(t => t.id === id)?.est_s : null;
    const paintTests = () => {
      const sel = new Set(st.cfg.tests);
      setHTML($("#tests", root), html`${join(Object.keys(CATS), c => {
        const ts = cat.tests.filter(t => t.category === c && testAvailable(t)), n = ts.filter(t => sel.has(t.id)).length;
        // a selected test no chosen host can run stays visible (and can be unticked) instead of hiding in the config
        const shown = cat.tests.filter(t => t.category === c && (testAvailable(t) || sel.has(t.id)));
        if (!shown.length) return "";
        return html`<fieldset class="test-group" data-cat="${c}"><legend class="sr-only">${CATS[c].label} tests</legend>
          <div class="tg-head"><span class="tg-title">${icon(CATS[c].icon)}${CATS[c].label}</span><span class="tg-count mono" data-count="${c}">${n}/${ts.length}</span><span class="grow"></span>
            <label class="check xsmall"><input type="checkbox" data-all="${c}" ${n === ts.length ? "checked" : ""}>All ${CATS[c].label}</label></div>
          <div class="test-list">${join(shown, t => html`<label class="test-row"><span class="check"><input type="checkbox" value="${t.id}" ${sel.has(t.id) ? "checked" : ""}></span>
            <span class="tr-main"><span class="tr-title">${t.title}</span><span class="tr-desc">${t.description}</span></span>
            ${(() => { const off = selHosts().filter(h => !runsOn(h, t.id)); return off.length ? html`<span class="tag warn" title="${off.map(h => `${h.display_name}: ${whyNot(h, t.id)}`).join("\n")}">skipped on ${off.length === 1 ? off[0].display_name : `${off.length} hosts`}</span>` : ""; })()}
            <span class="tr-tool tag mono">${t.tool}</span><span class="tr-est mono" data-est="${t.id}">${sel.has(t.id) && estFor(t.id) ? approxDuration(estFor(t.id)) : ""}</span></label>`)}</div></fieldset>`;
      })}<div id="skip-slot">${skipNotice()}</div>`);
      $$("[data-all]", root).forEach(cb => { const c = cb.dataset.all, ts = cat.tests.filter(t => t.category === c && testAvailable(t)), n = ts.filter(t => sel.has(t.id)).length; cb.indeterminate = n > 0 && n < ts.length; });
      updateTestCount();
    };
    const skipNotice = () => {
      const rows = selHosts().map(h => ({h, s: skipsFor(h)})).filter(x => x.s.length);
      if (!rows.length) return "";
      const gone = nowhere();
      const byReason = s => Object.entries(s.reduce((a, x) => ((a[x.why] ||= []).push(byId[x.id].title), a), {}));
      return html`<div class="callout warn compact skip-notice" role="note" aria-live="polite">${icon("info")}<div class="xsmall">
        <b>Not run on every host.</b> These selected tests are skipped where listed; each run records them as skipped with the reason.
        ${join(rows, x => html`<div><b>${x.h.display_name}</b>${x.h.platform ? html` <span class="ink-3">(${x.h.platform}${x.h.agent_version ? `, agent ${x.h.agent_version}` : ""})</span>` : ""}:
          ${join(byReason(x.s), ([why, titles]) => html`${titles.join(", ")} <span class="ink-3">— ${why}</span>`, "; ")}</div>`)}
        ${gone.length ? html`<div><button type="button" class="linkbtn" data-drop-nowhere>Remove the ${plural(gone.length, "test")} no chosen host can run</button></div>` : ""}</div></div>`;
    };
    on($("#tests", root), "click", "[data-drop-nowhere]", () => { const g = new Set(nowhere()); st.cfg.tests = st.cfg.tests.filter(id => !g.has(id)); paintTests(); paintParams(false); changed(); });
    const updateTestCount = () => setHTML($("#tests-count", root), html`<span class="mono">${st.cfg.tests.filter(id => testAvailable(byId[id])).length}</span> of ${cat.tests.filter(testAvailable).length} selected${nowhere().length ? html` <span class="warn-ink">+${nowhere().length} not runnable here</span>` : ""}`);
    on($("#tests", root), "change", "input[type=checkbox]", (e, cb) => {
      if (cb.dataset.all) {
        const ids = cat.tests.filter(t => t.category === cb.dataset.all && testAvailable(t)).map(t => t.id);
        const set = new Set(st.cfg.tests);
        ids.forEach(id => cb.checked ? set.add(id) : set.delete(id));
        st.cfg.tests = cat.tests.map(t => t.id).filter(id => set.has(id));
        paintTests();
      } else {
        const set = new Set(st.cfg.tests);
        cb.checked ? set.add(cb.value) : set.delete(cb.value);
        st.cfg.tests = cat.tests.map(t => t.id).filter(id => set.has(id));
        const c = byId[cb.value].category, ts = cat.tests.filter(t => t.category === c && testAvailable(t)), n = ts.filter(t => set.has(t.id)).length;
        if (!testAvailable(byId[cb.value])) paintTests();   // unticked where nothing can run it: the row goes
        else {
          $(`[data-count="${c}"]`, root).textContent = `${n}/${ts.length}`;
          const all = $(`[data-all="${c}"]`, root); all.checked = n === ts.length; all.indeterminate = n > 0 && n < ts.length;
          updateTestCount();
          setHTML($("#skip-slot", root), skipNotice());
        }
      }
      paintParams(false); changed();
    });

    /* ------------------------------------------------------------ composer: parameters */
    const P = [
      {k: "duration", label: "Sample duration", unit: "s", min: L.duration[0], max: L.duration[1], step: 1, ticks: [1, 15, 30, 45, 60],
        hint: "Seconds per measurement sample. Longer samples reduce run-to-run noise; total time scales roughly linearly.", show: () => true},
      {k: "max_threads", label: "Maximum workers", unit: "threads", min: 1, get max() { return ncpuOf(); }, step: 1,
        get hint() { return `Worker count for multi-thread tests and the top of the scaling ladder (1, 2, 4 … max, plus the physical-core and per-socket counts). The chosen hosts permit up to ${ncpuOf()}; using every logical CPU needs explicit confirmation. Presets apply per host.`; },
        show: () => st.cfg.tests.some(t => !["mem.latency", "sto.seq", "sto.rand", "sto.mixed", "sto.latency", "cpu.int_single"].includes(t))},
      {k: "storage_mb", label: "Storage test file", unit: "MB", min: L.storage_mb[0], max: L.storage_mb[1], step: 64, ticks: [64, 1024, 2048], adv: true,
        hint: "Size of the disposable scratch file. Larger files write more data. The agent removes the file after each test.", show: () => st.cfg.tests.some(t => t.startsWith("sto.") || t === "mac.storage.native")},
      {k: "mem_mb", label: "Largest memory working set", unit: "MB", min: L.mem_mb[0], max: L.mem_mb[1], step: 16, ticks: [16, 512, 1024, 4096], adv: true,
        hint: "Upper bound of the pointer-chase latency sweep (16 KiB → this size). Larger sets reach further into DRAM.", show: () => st.cfg.tests.includes("mem.latency")},
      {k: "stream_mb", label: "STREAM working set", unit: "MB", min: L.stream_mb[0], max: Math.min(L.stream_mb[1], 32768), step: 96, ticks: [0, 3072, 12288], adv: true,
        hint: "Total of the three arrays. 0 = automatic: each array ≥4× the physical cache bound and ≥256 MiB, within the host’s memory reserve. Set explicitly to test specific sizes.", show: () => st.cfg.tests.some(t => ["mem.stream", "mem.stream_scaling", "mem.numa"].includes(t))},
      {k: "repeats", label: "Repeated trials", unit: "×", min: L.repeats[0], max: L.repeats[1], step: 1, ticks: [1, 5, 10], adv: true,
        hint: "Independent STREAM-style processes per measurement; the headline is the median and the spread is reported. Needs agent 2.1.0 or later when above 1.", show: () => st.cfg.tests.some(t => ["mem.stream", "mem.stream_scaling", "mem.numa"].includes(t))},
      {k: "gpu_device", label: "GPU device", unit: "index", min: L.gpu_device[0], max: L.gpu_device[1], step: 1, ticks: [-1, 0, L.gpu_device[1]], adv: true,
        hint: "−1 = automatic: the first hardware GPU, preferring one with its own memory. Otherwise the compute device index shown on the host’s Hardware page, for machines with more than one GPU. Needs agent 2.7.0 or later.", show: () => st.cfg.tests.some(t => t.startsWith("gpu."))},
    ];
    // Thread presets resolve per host on the server, so "all logical CPUs" means 36 on one machine and 80 on another.
    const PRESETS = [{value: "single", label: "1 thread"}, {value: "physical", label: "Physical cores"}, {value: "logical", label: "All logical"}, {value: "custom", label: "Custom"}];
    const presetCount = k => { const v = selHosts().map(h => h.limits?.presets?.[k]?.threads).filter(Boolean); return v.length && new Set(v).size === 1 ? v[0] : v.length ? "per host" : null; };
    const presetRow = () => html`<div class="preset-row" role="group" aria-label="Worker preset">${join(PRESETS, x => { const n = x.value === "custom" ? null : presetCount(x.value);
      const blocked = x.value !== "custom" && selHosts().some(h => h.limits?.presets?.[x.value] && !h.limits.presets[x.value].allowed);
      return html`<button type="button" class="chip${st.preset === x.value ? " on" : ""}" data-preset="${x.value}" aria-pressed="${st.preset === x.value}" title="${blocked ? "Above the permitted ceiling on at least one host" : ""}">${x.label}${n != null ? html` <span class="mono ink-3">${n}</span>` : ""}${blocked ? icon("lock") : ""}</button>`; })}</div>`;
    const applyPreset = () => {
      if (st.preset === "custom") return;
      const v = selHosts().map(h => h.limits?.presets?.[st.preset]?.threads).filter(Boolean);
      if (v.length) st.cfg.max_threads = Math.max(1, Math.min(...v, ncpuOf()));
    };
    const paramRow = p => {
      const v = st.cfg[p.k], active = p.show();
      return html`<div class="param${active ? "" : " inactive"}" data-param="${p.k}">
        <div class="field"><label class="label" for="pr-${p.k}">${p.label}<span class="ink-3 mono">${p.min}–${int(p.max)} ${p.unit}</span></label>
          <div class="range"><input type="range" id="pr-${p.k}" min="${p.min}" max="${p.max}" step="${p.step}" value="${v}" data-k="${p.k}" aria-describedby="hint-${p.k}" style="--pct:${(v - p.min) / (p.max - p.min) * 100}%">
            <div class="input-affix"><input class="input has-right" type="number" min="${p.min}" max="${p.max}" step="${p.step === 1 ? 1 : 1}" value="${v}" data-k="${p.k}" aria-label="${p.label} (${p.unit})"><span class="affix right">${p.unit}</span></div></div>
          <p class="hint" id="hint-${p.k}">${active ? p.hint : html`Not used by the selected tests.`}</p>${p.k === "max_threads" ? presetRow() : ""}</div></div>`;
    };
    const paintParams = (full = true) => {
      const box = $("#params", root);
      if (full || !box.firstChild) {
        setHTML(box, html`<div class="params">${join(P.filter(p => !p.adv), paramRow)}</div>
          <div id="sto-panel"></div>
          <details class="disclosure adv" ${P.some(p => p.adv && p.show()) ? "open" : ""}><summary>${icon("chev-right", "chev")}Advanced: storage, memory and GPU device</summary>
            <div class="d-body params">${join(P.filter(p => p.adv), paramRow)}</div></details>`);
        paintStorage();
      } else {
        for (const p of P) {
          const row = box.querySelector(`[data-param="${p.k}"]`), act = p.show();
          if (row.classList.contains("inactive") === act) { row.classList.toggle("inactive", !act); setHTML(row.querySelector(".hint"), act ? p.hint : "Not used by the selected tests."); }
        }
        paintStorage();
      }
    };
    /* ------------------------------------------------------------ composer: storage target and parameters */
    const hasStorage = () => st.cfg.tests.some(t => t.startsWith("sto."));
    const scratchNames = () => { const hs = selHosts(); if (!hs.length) return ["default"]; return hs.map(h => h.limits?.scratch || ["default"]).reduce((a, b) => a.filter(x => b.includes(x))); };
    const BS_SEQ = [0, 64, 128, 256, 512, 1024, 2048, 4096], BS_RAND = [0, 4, 8, 16, 32, 64, 128, 1024], QD = [0, 1, 2, 4, 8, 16, 32, 64, 128, 256];
    const kibName = k => k >= 1024 ? `${k / 1024} MiB` : `${k} KiB`;
    const opt = (list, cur, dflt, fmt) => join(list, v => html`<option value="${v}" ${Number(cur || 0) === v ? "selected" : ""}>${v ? fmt(v) : `Default (${dflt})`}</option>`);
    const paintStorage = () => {
      const box = $("#sto-panel", root);
      if (!box) return;
      if (!hasStorage()) { setHTML(box, ""); return; }
      const names = scratchNames(), hs = selHosts();
      if (!names.includes(st.cfg.scratch || "default")) st.cfg.scratch = names[0] || "default";
      const old = hs.filter(h => h.limits && !h.limits.storage_params);
      const off = hs.filter(h => h.limits && !(h.limits.categories || []).includes("storage"));
      const stoMax = Math.min(...hs.map(h => h.limits?.max_storage_mb || L.storage_mb[1]), L.storage_mb[1]);
      setHTML(box, html`<fieldset class="sto-panel panel-inset"><legend>${icon("disk")}Storage target and parameters</legend>
        ${off.length ? html`<div class="callout warn compact">${icon("alert")}<div class="xsmall">Storage tests are disabled on ${join(off, h => html`<b>${h.display_name}</b> (${(h.limits.storage_blocked_by || []).join(", ")})`, ", ")}.</div></div>` : ""}
        <div class="sto-grid">
          <label class="field"><span class="label">Target directory</span><select class="select" data-sto="scratch">${join(names, n => html`<option value="${n}" ${n === (st.cfg.scratch || "default") ? "selected" : ""}>${n}</option>`)}</select></label>
          <label class="field"><span class="label">Test file <span class="ink-3 mono">≤${mb(stoMax)}</span></span><input class="input" type="number" min="${L.storage_mb[0]}" max="${stoMax}" step="64" value="${st.cfg.storage_mb}" data-sto="storage_mb"></label>
          <label class="field"><span class="label">Sequential block</span><select class="select" data-sto="sto_seq_bs_kib">${opt(BS_SEQ, st.cfg.sto_seq_bs_kib, "1 MiB", kibName)}</select></label>
          <label class="field"><span class="label">Random block</span><select class="select" data-sto="sto_rand_bs_kib">${opt(BS_RAND, st.cfg.sto_rand_bs_kib, "4 KiB", kibName)}</select></label>
          <label class="field"><span class="label">Queue depth</span><select class="select" data-sto="sto_qd">${opt(QD, st.cfg.sto_qd, "seq 16 · random 32", v => `QD${v}`)}</select></label>
          <label class="field"><span class="label">Jobs <span class="ink-3 mono">1–${Math.min(64, ncpuOf())}</span></span><input class="input" type="number" min="1" max="${Math.min(64, ncpuOf())}" step="1" value="${st.cfg.sto_jobs || 1}" data-sto="sto_jobs"></label>
        </div>
        <ul class="sto-targets plain xsmall">${join(hs, h => { const t = (h.limits?.scratch_targets || []).find(x => x.name === (st.cfg.scratch || "default"));
          return html`<li><b>${h.display_name}</b> ${t ? html`<span class="mono">${t.path || "?"}</span> · ${t.fs || "filesystem unknown"} · ${t.free_bytes != null ? `${bytesGB(t.free_bytes)} free of ${bytesGB(t.total_bytes)}` : "free space not reported"}${t.error ? html` · <span class="crit-ink">${t.error}</span>` : ""}` : html`<span class="ink-3">not defined on this host</span>`}${h.limits?.production ? html` <span class="tag warn">production</span>` : ""}</li>`; })}</ul>
        <p class="hint">Each test writes one disposable file inside the target directory with direct I/O and deletes it afterwards; it never touches an existing file or a raw device. Target directories are defined in each host’s local policy (<span class="mono">[scratch]</span>). The QD1 latency test is always 4 KiB, QD1, one job.${old.length ? html` <span class="warn-ink">Block size, queue depth, jobs and files above 8 GiB need agent 2.4.0 (${join(old, h => h.display_name, ", ")} ${old.length > 1 ? "run" : "runs"} an older agent).</span>` : ""}</p>
      </fieldset>`);
    };
    on($("#params", root), "change", "[data-sto]", (e, inp) => {
      const k = inp.dataset.sto;
      st.cfg[k] = k === "scratch" ? inp.value : Number(inp.value);
      changed();
    });
    on($("#params", root), "click", "[data-preset]", (e, b) => {
      st.preset = b.dataset.preset; st.threadsSet = true; applyPreset(); st.confirmSat = false;
      paintParams(); changed();
    });
    on($("#params", root), "input", "input[data-k]", (e, inp) => {
      const p = P.find(x => x.k === inp.dataset.k), raw = inp.value === "" ? NaN : Number(inp.value);
      const row = inp.closest(".param");
      if (inp.type === "range") { row.querySelector("input[type=number]").value = raw; }
      else if (Number.isFinite(raw) && raw >= p.min && raw <= p.max) { const r = row.querySelector("input[type=range]"); r.value = raw; }
      const rng = row.querySelector("input[type=range]"); rng.style.setProperty("--pct", `${(rng.value - p.min) / (p.max - p.min) * 100}%`);
      st.cfg[p.k] = Number.isFinite(raw) ? raw : st.cfg[p.k];
      if (p.k === "max_threads") st.threadsSet = true;
      if (p.k === "max_threads" && st.preset !== "custom") { st.preset = "custom"; $$("[data-preset]", root).forEach(b => { const on_ = b.dataset.preset === "custom"; b.classList.toggle("on", on_); b.setAttribute("aria-pressed", String(on_)); }); }
      const bad = !Number.isFinite(raw) || raw < p.min || raw > p.max || !Number.isInteger(raw);
      row.querySelector("input[type=number]").setAttribute("aria-invalid", String(bad));
      if (bad) st.cfg[p.k] = raw;
      changed();
    });

    /* ------------------------------------------------------------ review panel (server-validated estimate) */
    const isModified = () => JSON.stringify({...pick(st.profile).config, tests: [...pick(st.profile).config.tests].sort()}) !== JSON.stringify({...st.cfg, tests: [...st.cfg.tests].sort()});
    const estimate = debounce(async () => {
      const seq = ++st.estSeq;
      if (!st.cfg.tests.length) { st.est = {valid: false, error: "Select at least one test."}; paintReview(); return; }
      if (!st.sel.size) { st.est = {valid: false, error: "Choose at least one target host."}; paintReview(); return; }
      try {
        const r = await ctx.api("/estimate", {method: "POST", body: {config: st.cfg, host_ids: [...st.sel], confirm_saturation: st.confirmSat,
          confirm_production: st.confirmProd, thread_preset: st.preset === "custom" ? null : st.preset, skip_unavailable: true}});
        if (seq !== st.estSeq) return;
        st.est = r;
      } catch (e) { if (e.name === "AbortError") return; st.est = {valid: false, error: e.message}; }
      paintReview();
      $$("[data-est]", root).forEach(n => { const v = st.cfg.tests.includes(n.dataset.est) ? estFor(n.dataset.est) : null; n.textContent = v ? approxDuration(v) : ""; });
    }, 180);
    const changed = () => { $("#review", root)?.classList.add("pending"); estimate(); };

    const paintReview = () => {
      const box = $("#review", root), e = st.est, mod = isModified();
      box.classList.remove("pending");
      const cats = Object.keys(CATS).map(c => ({c, tests: e?.valid ? e.tests.filter(t => t.category === c) : st.cfg.tests.filter(t => byId[t].category === c).map(id => ({id}))})).filter(x => x.tests.length);
      const total = e?.valid ? e.total_s : null;
      const q = e?.queue || null;
      const hostRows = e?.hosts || [];
      const needSat = hostRows.some(h => h.saturating || /confirm full-host saturation/.test(h.error || ""));
      const needProd = hostRows.some(h => h.production_storage || h.needs_production_confirm);
      const hasMem = st.cfg.tests.some(t => t.startsWith("mem.")), hasCpu = st.cfg.tests.some(t => t.startsWith("cpu."));
      const hasSto = st.cfg.tests.some(t => t.startsWith("sto."));
      const canRun = e?.valid && q && q.active + st.sel.size <= q.limit && !st.submitting && (!needSat || st.confirmSat) && (!needProd || st.confirmProd);
      const seqTotal = st.mode === "sequential" ? hostRows.reduce((a, h) => a + (h.total_s || 0), 0) : total;
      setHTML(box, html`<div class="panel-head"><div><h2>Run plan</h2><div class="meta">${mod ? html`Custom — modified from <b>${st.profile}</b> · <button class="linkbtn" data-reset>Reset</button>` : html`Profile <b>${st.profile}</b>`}</div></div></div>
        <div class="panel-body review-body">
          <div class="rv-big"><div><span class="eyebrow">Estimated duration${st.sel.size > 1 ? (st.mode === "sequential" ? " (all hosts, in turn)" : " (longest host)") : ""}</span><div class="rv-dur mono">${seqTotal != null ? approxDuration(seqTotal) : "—"}</div></div>
            <div><span class="eyebrow">Tests × hosts</span><div class="rv-dur mono">${(() => { const n = hostRows.filter(h => h.ok).map(h => h.config.tests.length);
              return n.length && n.length === hostRows.length && new Set(n).size > 1 ? `${n.reduce((a, b) => a + b, 0)} total` : `${n[0] ?? st.cfg.tests.length}×${st.sel.size}`; })()}</div></div></div>
          ${total ? html`<div class="cat-bar" role="img" aria-label="Estimated time by category">${join(cats, x => { const s_ = x.tests.reduce((a, t) => a + (t.est_s || 0), 0); return html`<span class="cb-${x.c}" style="flex:${Math.max(s_, 1)}" title="${CATS[x.c].label}: ${approxDuration(s_)}"></span>`; })}</div>
            <div class="cat-legend">${join(cats, x => { const s_ = x.tests.reduce((a, t) => a + (t.est_s || 0), 0); return html`<span><i class="cb-${x.c}"></i>${CATS[x.c].label} <span class="mono ink-3">${x.tests.length} · ${approxDuration(s_)}</span></span>`; })}</div>` : ""}
          ${hostRows.length ? html`<ul class="rv-hosts">${join(hostRows, h => html`<li class="${h.ok ? "" : "bad"}"><span class="lamp ${h.ok ? "ok" : "crit"}"></span><b>${h.name}</b>
              <span class="xsmall ink-3">${h.ok ? html`${approxDuration(h.total_s)} · ${plural(h.config.tests.length, "test")}${h.config.skipped ? html` <span class="warn-ink">(${Object.keys(h.config.skipped).length} skipped)</span>` : ""} · ${h.config.max_threads} of ${h.limits?.topology?.logical_cpus ?? "?"} logical CPUs${h.queue_ahead ? ` · ${h.queue_ahead} ahead` : ""}${h.state !== "idle" ? ` · ${h.state}` : ""}${h.storage ? html` · <span class="mono">${h.storage.path || h.storage.name}</span> (${h.storage.filesystem}, ${bytesGB(h.storage.free_bytes)} free)` : ""}` : h.error}</span></li>`)}</ul>` : ""}
          <ul class="impact">
            ${hasCpu ? html`<li>${icon("cpu")}<div><b>CPU</b> up to ${plural(st.cfg.max_threads, "worker")} per host fully loaded during multi-thread tests.</div></li>` : ""}
            ${hasMem ? html`<li>${icon("memory")}<div><b>Memory</b> STREAM-style tests size arrays to ≥4× the host’s physical cache bound (virtual cache reports are not trusted), within its free-memory reserve${st.cfg.tests.includes("mem.latency") ? html`; latency sweep up to ${mb(st.cfg.mem_mb)}` : ""}.</div></li>` : ""}
            ${hasSto ? html`<li>${icon("disk")}<div><b>Storage</b> writes a disposable ${mb(st.cfg.storage_mb)} file per storage test inside the <b>${st.cfg.scratch || "default"}</b> scratch directory${(st.cfg.sto_jobs || 1) > 1 ? ` with ${st.cfg.sto_jobs} jobs` : ""}; never a raw device, never an existing file.</div></li>` : ""}
            <li>${icon("clock")}<div><b>Queue</b> ${!q ? "—" : q.active + st.sel.size > q.limit ? html`<span class="crit-ink">full (${q.limit} active runs)</span>` : q.active ? `${plural(q.active, "run")} already active or waiting across the estate` : "nothing else waiting"}.</div></li>
          </ul>
          ${needSat ? html`<label class="callout warn sat-confirm">${icon("alert")}<div><strong>Full-host saturation</strong><div class="xsmall">${st.cfg.max_threads} workers occupies every logical CPU on at least one host. Hosts whose local policy forbids it will refuse regardless.</div>
            <span class="check"><input type="checkbox" id="confirm-sat" ${st.confirmSat ? "checked" : ""}> I confirm saturating these hosts</span></div></label>` : ""}
          ${needProd ? html`<label class="callout warn sat-confirm">${icon("alert")}<div><strong>Benchmarking production storage</strong><div class="xsmall">Storage tests will write and delete disposable files on the target filesystem of ${join(hostRows.filter(h => h.production_storage || h.needs_production_confirm), h => html`<b>${h.name}</b>`, ", ")} while it serves live workloads. Expect higher I/O latency for guests on that storage during the test. No existing data or raw device is touched.</div>
            <span class="check"><input type="checkbox" id="confirm-prod" ${st.confirmProd ? "checked" : ""}> I confirm benchmarking production storage</span></div></label>` : ""}
          ${e && !e.valid && !hostRows.every(h => h.ok || /confirm full-host saturation|confirm benchmarking production storage/.test(h.error || "")) ? html`<div class="callout crit" role="alert">${icon("alert")}<div>${e.error}</div></div>` : ""}
          <div class="field"><label class="label" for="run-label">Label <span class="ink-3">optional</span></label><input class="input" id="run-label" maxlength="80" placeholder="e.g. after BIOS update" value="${st.label}"></div>
          <button class="btn primary lg rv-go" id="start" ${canRun ? "" : "disabled"}>${icon("play", "fill")}${st.submitting ? "Queuing…" : q?.active ? "Queue run" : "Start run"}</button>
          <button class="btn ghost sm" id="save-profile" ${e?.valid ? "" : "disabled"}>${icon("plus")}Save as profile…</button>
        </div>`);
      $("#run-label", box).addEventListener("input", ev => { st.label = ev.target.value; });
      $("#confirm-sat", box)?.addEventListener("change", ev => { st.confirmSat = ev.target.checked; changed(); });
      $("#confirm-prod", box)?.addEventListener("change", ev => { st.confirmProd = ev.target.checked; changed(); });
      box.querySelector("[data-reset]")?.addEventListener("click", () => selectProfile(st.profile));
      $("#start", box).addEventListener("click", start);
      $("#save-profile", box).addEventListener("click", saveProfile);
    };

    const start = async () => {
      if (st.submitting) return;
      st.submitting = true; paintReview();
      try {
        const r = await api("/runs", {method: "POST", body: {profile: st.profile, label: st.label, overrides: st.cfg, host_ids: [...st.sel],
          mode: st.mode, max_parallel: st.maxPar, confirm_saturation: st.confirmSat, confirm_production: st.confirmProd,
          thread_preset: st.preset === "custom" ? null : st.preset, skip_unavailable: true}});
        toast(r.ids.length > 1 ? `${r.ids.length} runs queued (campaign #${r.campaign_id})` : `Run #${r.id} queued`,
          {sub: `${plural(st.cfg.tests.length, "test")} per host · ${st.mode}`});
        st.label = ""; st.focus = r.id; st.dismissed.delete(r.id);
        history.replaceState(null, "", `#/runner/${r.id}`);
        await activity.refresh();
        await refreshFocus();
        $("#live-slot", root)?.scrollIntoView({behavior: reduced() ? "auto" : "smooth", block: "start"});
      } catch (e) { toast("Couldn’t queue the run", {kind: "error", sub: e.message}); }
      finally { st.submitting = false; estimate(); }
    };

    const saveProfile = () => {
      const dlg = openDialog({title: "Save as profile", sub: "Stores the current tests and parameters under a new name. Built-in profiles can’t be overwritten.",
        body: html`<form id="pf" class="stack"><div class="field"><label class="label" for="pf-name">Name</label><input class="input" id="pf-name" name="name" required maxlength="40" pattern="[A-Za-z0-9 ._\\-]+" placeholder="e.g. nightly-cpu"><span class="hint">Letters, numbers, spaces, dot, underscore and hyphen.</span></div>
          <div class="field"><label class="label" for="pf-desc">Description <span class="ink-3">optional</span></label><input class="input" id="pf-desc" name="description" maxlength="200"></div>
          <div class="xsmall ink-3 mono">${plural(st.cfg.tests.length, "test")} · ${st.cfg.duration} s samples · ${st.cfg.max_threads} threads · ${st.cfg.storage_mb} MB file · ${st.cfg.mem_mb} MB set</div>
          <div class="error" id="pf-err" role="alert"></div></form>`,
        foot: html`<button class="btn ghost" data-cancel>Cancel</button><button class="btn primary" data-ok>Save profile</button>`});
      dlg.foot.querySelector("[data-cancel]").onclick = () => dlg.close();
      const submit = async ev => {
        ev?.preventDefault();
        const f = dlg.body.querySelector("#pf");
        if (!f.reportValidity()) return;
        try {
          const p = await api("/profiles", {method: "PUT", body: {name: f.elements.namedItem("name").value.trim(), description: f.elements.namedItem("description").value, config: st.cfg}});
          st.profiles = await api("/profiles"); st.profile = p.name; st.cfg = structuredClone(p.config);
          dlg.close(); paintProfiles(); paintTests(); paintParams(); changed();
          toast(`Profile “${p.name}” saved`);
        } catch (e) { dlg.body.querySelector("#pf-err").textContent = e.message; }
      };
      dlg.foot.querySelector("[data-ok]").onclick = submit;
      dlg.body.querySelector("#pf").addEventListener("submit", submit);
    };

    /* ------------------------------------------------------------ live execution view */
    const pickFocus = s => {
      if (st.focus && !st.dismissed.has(st.focus)) return st.focus;
      const r = s?.running?.[0] || s?.queued?.[0];
      return r ? r.id : null;
    };
    let pollTimer = null, inflight = false;
    const refreshFocus = async () => {
      clearTimeout(pollTimer);
      const id = pickFocus(activity.state);
      if (!id) { st.run = null; paintLive(); return; }
      if (inflight) return;
      inflight = true;
      try {
        const r = await ctx.api(`/runs/${id}`);
        const prev = st.run;
        st.run = r; if (!st.focus) st.focus = r.id;
        if (TERMINAL.includes(r.status) && (!prev || prev.id !== r.id || !TERMINAL.includes(prev.status))) {
          st.runs = await ctx.api("/runs?limit=500").catch(() => null);
          if (prev && prev.id === r.id) localTransition(() => paintLive(), $("#live-slot", root)); else paintLive();
        } else paintLive();
      } catch (e) {
        if (e.name === "AbortError") return;
        if (e.status === 404) { st.focus = null; st.run = null; paintLive(); }
      } finally {
        inflight = false;
        if (ctx.alive && st.run && ACTIVE.includes(st.run.status)) pollTimer = setTimeout(refreshFocus, st.run.status === "running" ? 1000 : 2000);
      }
    };
    ctx.cleanup(() => clearTimeout(pollTimer));

    const paintLive = () => {
      const slot = $("#live-slot", root), r = st.run;
      if (!slot) return;
      if (!r) {
        setHTML(slot, html`<div class="idle-line"><span class="lamp"></span><span>No benchmark is running.</span><span class="ink-3">Configure a run below; it starts as soon as you queue it.</span></div>`);
        return;
      }
      if (TERMINAL.includes(r.status)) return paintComplete(slot, r);
      const now = serverNow(), cancelling = st.cancelReq.has(r.id) && r.status === "running";
      const doneN = r.tests.filter(t => TERMINAL.includes(t.status) || t.status === "timeout").length;
      const failedN = r.tests.filter(t => ["failed", "timeout"].includes(t.status)).length;
      const cur = r.tests.find(t => t.status === "running");
      const curEl = cur?.started ? now - cur.started : 0;
      const remaining = r.tests.filter(t => t.status === "queued").reduce((a, t) => a + (t.est_s || 0), 0) + (cur ? Math.max(0, (cur.est_s || 0) - curEl) : 0);
      const over = cur && cur.est_s && curEl > cur.est_s * 1.25;
      const qpos = r.status === "queued" ? (activity.state?.queued || []).findIndex(x => x.id === r.id) : -1;
      const existing = slot.querySelector(`.live-panel[data-run="${r.id}"]`);
      const head = html`<div class="live-head">
          <div class="lh-id">${status(cancelling ? "cancelling" : r.status)}<h2>Run <span class="mono">#${r.id}</span>${r.label ? html` <span class="lh-label">${r.label}</span>` : ""}</h2>
            <div class="meta"><a href="#/hosts/${r.host_id}">${r.host}</a> · ${r.profile} · ${plural(r.tests.length, "test")} · ${r.started ? html`started ${when(r.started, {seconds: true})}` : r.status === "dispatched" ? "sent to the agent, waiting for it to start" : qpos >= 0 ? `position ${qpos + 1} in the estate queue` : "waiting to start"}</div></div>
          <div class="lh-clocks">
            <div class="clock"><span class="eyebrow">Elapsed</span><span class="c-big mono" data-elapsed="${r.started || ""}">${r.started ? clock(now - r.started) : "--:--"}</span></div>
            <div class="clock"><span class="eyebrow">Remaining <span class="ink-4">(estimate)</span></span><span class="c-sm mono">${r.status === "running" ? (over ? "longer than estimated" : approxDuration(remaining)) : approxDuration(r.tests.reduce((a, t) => a + (t.est_s || 0), 0))}</span></div>
            <div class="clock"><span class="eyebrow">Tests</span><span class="c-sm mono">${doneN}/${r.tests.length}${failedN ? html` <span class="crit-ink">· ${failedN} failed</span>` : ""}</span></div>
            <button class="btn danger" data-cancel="${r.id}" ${cancelling ? "disabled" : ""}>${icon("stop")}${cancelling ? "Cancelling…" : r.status === "queued" ? "Remove from queue" : "Cancel run"}</button></div></div>`;
      const nowLine = r.status === "running"
        ? html`<span class="lamp live"></span><span class="mono truncate" title="${r.current_step || ""}">${cancelling ? "stopping the current tool process group…" : r.current_step || "preparing…"}</span>`
        : html`<span class="lamp warn"></span><span class="ink-2">${r.status === "dispatched" ? "Dispatched — the agent is checking the job against its local policy." : "Queued — waits for its host (one job per physical machine, campaign order respected)."}</span>`;
      const body = html`<div class="live-track">${trackHTML(r)}</div>
        <div class="live-now">${nowLine}</div>
        <ol class="live-tests">${join(r.tests, t => testRow(t, now))}</ol>`;
      if (!existing) {
        setHTML(slot, html`<section class="panel live-panel reveal" data-run="${r.id}" aria-label="Run ${r.id} progress"><div class="live-h">${head}</div><div class="live-b">${body}</div></section>`);
      } else {
        setHTML(existing.querySelector(".live-h"), head);
        // update rows in place so finished tests get a gentle confirmation, not a full redraw
        const rows = existing.querySelectorAll(".live-tests > li");
        setHTML(existing.querySelector(".live-track"), trackHTML(r));
        setHTML(existing.querySelector(".live-now"), nowLine);
        r.tests.forEach((t, i) => {
          const before = st.lastStatuses[`${r.id}:${t.id}`];
          if (rows[i] && (before !== t.status || t.status === "running")) {
            const fresh = el(testRow(t, now));
            rows[i].replaceWith(fresh);
            if (before && before !== t.status && TERMINAL.concat(["timeout"]).includes(t.status)) { fresh.classList.add("just-done"); flash(fresh); }
          }
        });
      }
      r.tests.forEach(t => { st.lastStatuses[`${r.id}:${t.id}`] = t.status; });
    };
    const testRow = (t, now) => {
      const m = (t.metrics || []).filter(x => x.unit !== "threads").slice(0, 2);
      const el_ = t.status === "running" && t.started ? now - t.started : null;
      const took = t.started && t.finished ? t.finished - t.started : null;
      return html`<li class="lt-row s-${t.status}">
        <span class="lt-status">${status(t.status, {compact: true})}</span>
        <span class="lt-title">${t.title}<span class="mono xsmall ink-3"> ${t.test_id}</span></span>
        <span class="lt-time mono xsmall">${el_ != null ? html`<span data-elapsed="${t.started}">${clock(el_)}</span> <span class="ink-4">/ ${approxDuration(t.est_s)}</span>` : took != null ? duration(took) : t.status === "queued" ? html`<span class="ink-4">${approxDuration(t.est_s)}</span>` : ""}</span>
        <span class="lt-result">${t.status === "done" ? join(m, x => html`<span class="lt-metric"><b class="mono">${metricValue(x.value, x.unit)}</b><span class="unit">${x.unit}</span><span class="xsmall ink-3"> ${shortLabel(x.label)}</span></span>`)
          : t.error ? html`<span class="xsmall ${t.status === "skipped" ? "ink-3" : "crit-ink"} truncate" title="${t.error}">${t.error}</span>` : ""}</span></li>`;
    };
    ctx.every(() => $$("[data-elapsed]", root).forEach(n => { if (n.dataset.elapsed) n.textContent = clock(serverNow() - Number(n.dataset.elapsed)); }), 1000);

    const paintComplete = (slot, r) => {
      const failed = r.tests.filter(t => ["failed", "timeout"].includes(t.status));
      const runs = st.runs || [];
      const titleTxt = {done: "completed", partial: `completed with ${plural(failed.length, "failed test")}`, failed: "failed", cancelled: "was cancelled",
        interrupted: "was interrupted", timeout: "timed out", unavailable: "could not run (host unavailable)"}[r.status];
      const heads = HEADLINES.map(def => {
        const v = valueOf(r, def);
        if (v == null) return null;
        const earlier = runs.filter(x => x.id < r.id && ["done", "partial"].includes(x.status)).sort((a, b) => b.id - a.id)
          .find(x => valueOf(x, def) != null && compat(x, r, def).ok);
        return {def, v, prev: earlier, d: earlier ? delta(valueOf(earlier, def), v, def.hib) : null};
      }).filter(Boolean);
      const prevRun = runs.filter(x => x.id < r.id && x.host_id === r.host_id && ["done", "partial"].includes(x.status)).sort((a, b) => b.id - a.id)[0];
      setHTML(slot, html`<section class="panel live-panel complete s-${r.status}" data-run="${r.id}" aria-label="Run ${r.id} summary">
        <div class="cp-head"><span class="cp-ic">${icon({done: "check-circle", partial: "half-circle", failed: "x-circle", cancelled: "slash", interrupted: "power", timeout: "clock", unavailable: "power"}[r.status] || "info")}</span>
          <div class="grow"><h2>Run <span class="mono">#${r.id}</span> ${titleTxt}</h2>
            <div class="meta">${r.host} · ${r.label ? html`${r.label} · ` : ""}${r.profile} · ${r.started && r.finished ? duration(r.finished - r.started) : "—"} · ${r.tests.filter(t => t.status === "done").length}/${r.tests.length} tests completed · finished ${when(r.finished, {seconds: true})}</div></div>
          <button class="btn ghost icon sm" data-dismiss aria-label="Dismiss summary">${icon("x")}</button></div>
        ${heads.length ? html`<div class="cp-metrics">${join(heads, h => html`<div class="cp-m"><span class="xsmall ink-2">${h.def.long}</span>
            <span class="cp-v value-in"><b>${metricValue(h.v, h.def.unit)}</b><span class="unit">${h.def.unit}</span></span>
            <span>${h.prev ? deltaTag(h.d, {vs: `#${h.prev.id}`}) : html`<span class="xsmall ink-3">no comparable earlier run</span>`}</span></div>`)}</div>` : ""}
        ${r.error && !failed.length ? html`<div class="callout warn" style="margin:0 var(--sp-5) var(--sp-4)">${icon("alert")}<div>${r.error}</div></div>` : ""}
        ${failed.length ? html`<div class="callout crit" style="margin:0 var(--sp-5) var(--sp-4)">${icon("alert")}<div><strong>${plural(failed.length, "test")} did not complete</strong><ul>${join(failed, t => html`<li>${t.title}: <span class="mono xsmall">${t.error || t.status}</span></li>`)}</ul></div></div>` : ""}
        <div class="cp-actions"><a class="btn primary" href="#/results/${r.id}">${icon("list")}View full results</a>
          ${prevRun ? html`<a class="btn" href="#/compare/${prevRun.id},${r.id}">${icon("compare")}Compare with #${prevRun.id}</a>` : ""}
          <button class="btn" data-rerun>${icon("rerun")}Run again</button>
          <span class="grow"></span><span class="xsmall ink-3">Run again repeats the exact recorded configuration.</span></div></section>`);
      slot.querySelector("[data-dismiss]").onclick = () => { st.dismissed.add(r.id); st.focus = null; history.replaceState(null, "", "#/runner"); localTransition(() => { st.run = null; refreshFocus(); }, slot); };
      slot.querySelector("[data-rerun]").onclick = async ev => {
        const b = ev.currentTarget; b.classList.add("busy");
        try {
          const n = await api("/runs", {method: "POST", body: {profile: r.profile, label: r.label, overrides: r.config, host_ids: [r.host_id], confirm_saturation: !!r.confirm_saturation}});
          toast(`Run #${n.id} queued`, {sub: `Same configuration as #${r.id}`});
          st.focus = n.id; history.replaceState(null, "", `#/runner/${n.id}`);
          await activity.refresh(); await refreshFocus();
        } catch (e) { toast("Couldn’t queue the run", {kind: "error", sub: e.message}); b.classList.remove("busy"); }
      };
    };

    on(root, "click", "[data-cancel]", async (e, b) => {
      const id = Number(b.dataset.cancel), r = st.run?.id === id ? st.run : null;
      const queued = r?.status === "queued" || (activity.state?.queued || []).some(x => x.id === id);
      const ok = await confirmDialog({title: queued ? `Remove run #${id} from the queue?` : `Cancel run #${id}?`, danger: true, confirm: queued ? "Remove" : "Cancel run", cancel: "Keep running",
        body: queued ? "It hasn’t started; nothing has been measured yet. It will be recorded as cancelled."
          : "The running tool’s whole process group is terminated and its scratch files are removed. Tests that already finished keep their results; the run is recorded as cancelled."});
      if (!ok) return;
      try {
        const res = await api(`/runs/${id}/cancel`, {method: "POST"});
        if (res.status === "cancelling") st.cancelReq.add(id);
        toast(res.status === "cancelling" ? `Cancelling run #${id}…` : `Run #${id} cancelled`, {kind: "info", sub: res.status === "cancelling" ? "Waiting for the engine to confirm." : undefined});
        await activity.refresh(); refreshFocus(); paintQueue(activity.state);
      } catch (er) { toast("Cancel failed", {kind: "error", sub: er.message}); }
    });

    /* ------------------------------------------------------------ queue */
    const paintQueue = s => {
      const slot = $("#queue-slot", root);
      if (!slot) return;
      const others = (s?.queued || []).filter(r => r.id !== st.run?.id);
      setHTML(slot, others.length ? html`<section class="section"><div class="section-head"><span class="eyebrow">Queue</span><h2>Waiting to run</h2><span class="rule"></span></div>
        <div class="panel"><table class="table"><thead><tr><th>Position</th><th>Run</th><th>Host</th><th>Profile</th><th class="num">Tests</th><th class="num">Estimate</th><th></th></tr></thead><tbody>
        ${join(others, (r) => html`<tr><td class="mono">${(s.queued.findIndex(x => x.id === r.id)) + 1}</td><td><a href="#/runner/${r.id}"><span class="mono">#${r.id}</span></a> ${r.label || ""}</td><td>${r.host}</td><td>${r.profile}</td>
          <td class="num">${r.tests.length}</td><td class="num">${approxDuration(r.tests.reduce((a, t) => a + (t.est_s || 0), 0))}</td>
          <td class="num"><button class="btn sm danger" data-cancel="${r.id}">${icon("x")}Remove</button></td></tr>`)}</tbody></table></div></section>` : "");
    };

    paintTargets(); paintProfiles(); paintTests(); paintParams(); paintReview(); estimate();
    ctx.onActivity((cur, prev) => {
      paintQueue(cur);
      const active = cur.running.length + cur.queued.length;
      if (st.est?.valid && st.est.queue && st.est.queue.active !== active) estimate();   // keep "starts immediately / queued behind N" truthful
      const id = pickFocus(cur);
      if (!st.run || id !== st.run.id || (st.run && ACTIVE.includes(st.run.status) && !pollTimer)) refreshFocus();
    });
    await refreshFocus();
    return {
      update(p) {
        if (/^\d+$/.test(p)) { st.focus = Number(p); st.dismissed.delete(st.focus); refreshFocus(); }
        else if (p.startsWith("profile:") && pick(p.slice(8))) selectProfile(p.slice(8));
        else if (p.startsWith("host:")) { const id = Number(p.slice(5)); if (hosts.some(h => h.id === id)) { st.sel = new Set([id]); fitThreads(); paintTargets(); paintParams(); changed(); } }
      },
    };
  },
};

const shortLabel = l => l.replace(/\s*\((?:1 thread|\d+ threads|QD\d+)\)/g, "").replace(/^Random 4K /, "4K ").slice(0, 40);
