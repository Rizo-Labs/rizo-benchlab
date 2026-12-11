// Hardware inventory with per-fact provenance. Nothing is guessed: unavailable facts are shown as unavailable.
import {html, join, setHTML, $} from "../lib/dom.js";
import {fullWhen, ago} from "../lib/format.js";
import {icon} from "../ui/icons.js";
import {pageHead, skeleton, prov, seg, bindSeg, empty, status} from "../ui/components.js";

const PROV = [
  {k: "verified", d: "Read directly from the operating system."},
  {k: "hypervisor", d: "Reported by the hypervisor to this guest; may not match the physical machine."},
  {k: "inferred", d: "Derived by BenchLab from other facts; the derivation is noted."},
  {k: "unavailable", d: "Not exposed to this system."},
];
const SECTION_ICON = {System: "server", CPU: "cpu", Memory: "memory", Storage: "disk", "Power & temperature": "thermo", GPU: "bolt"};

export default {
  title: "Hardware",
  async mount(root, params, ctx) {
    setHTML(root, skeleton());
    const hosts = (await ctx.api("/hosts")).filter(h => h.inventory_at);
    const st = {filter: "all"};
    let d;
    const load = async id => { d = await ctx.api(`/inventory${id ? `?host_id=${id}` : ""}`); };
    await load(Number(params) || null);
    const paint = () => {
      if (!d.inventory) {
        setHTML(root, html`<div class="page hardware">${pageHead({title: "Hardware"})}${empty({glyph: "server", title: "No inventory yet", body: "Hosts report their hardware inventory when the agent enrols.", action: html`<a class="btn primary" href="#/hosts">${icon("plus")}Add a host</a>`})}</div>`);
        return;
      }
      const {host, inventory: inv} = d, s = inv.summary || {};
      const facts = inv.sections.flatMap(x => x.facts);
      const counts = Object.fromEntries(PROV.map(p => [p.k, facts.filter(f => f.source === p.k).length]));
      setHTML(root, html`<div class="page hardware">
        ${pageHead({title: "Hardware", sub: html`Inventory of <b>${host.name}</b>, collected ${fullWhen(inv.collected_at)} (${ago(inv.collected_at)}).`,
          actions: html`<label class="field inline"><span class="sr-only">Host</span><select id="hw-host">${join(hosts, h => html`<option value="${h.id}" ${h.id === host.id ? "selected" : ""}>${h.display_name}</option>`)}</select></label>
            <a class="btn" href="#/hosts/${host.id}">${icon("server")}Host details</a>`})}
        <p class="xsmall ink-3">${status(host.state, {compact: true})} Collected by the agent’s root inventory service at enrolment and every 6 hours (and on agent start). Changes are logged on the host page.</p>
        <section class="panel hw-hero reveal">
          <div class="hw-id"><span class="hw-ic">${icon("server")}</span><div><div class="eyebrow">${inv.virtualised ? `Virtual machine · ${s.virt}` : "Physical host"}</div><h2>${s.cpu || "Unknown CPU"}</h2>
            <div class="hw-specs"><span><b class="mono">${s.threads ?? "—"}</b> logical CPUs</span><span><b class="mono">${s.ram_kib ? (s.ram_kib / 1048576).toFixed(1) : "—"}</b> GiB memory</span><span>${host.name}</span></div></div></div>
          ${inv.virtualised ? html`<div class="callout info compact">${icon("info")}<div>This is a guest. CPU topology, cache sizes and memory are what the hypervisor presents; benchmark results describe this VM’s share of the host, not the bare-metal machine.</div></div>` : ""}
        </section>
        <div class="hw-legend toolbar">
          ${seg([{value: "all", label: "All", count: facts.length}, ...PROV.map(p => ({value: p.k, label: p.k[0].toUpperCase() + p.k.slice(1), count: counts[p.k]}))], st.filter, {label: "Filter by provenance", name: "prov"})}
          <details class="disclosure inline"><summary>${icon("info")}What provenance means</summary><div class="d-body"><ul class="prov-legend">${join(PROV, p => html`<li>${prov(p.k)}<span>${p.d}</span></li>`)}</ul></div></details>
        </div>
        <div class="hw-grid">${join(inv.sections, sec => { const fs = sec.facts.filter(f => st.filter === "all" || f.source === st.filter); if (!fs.length) return "";
          return html`<section class="panel hw-sec reveal"><div class="panel-head"><h3>${icon(SECTION_ICON[sec.title] || "info")}${sec.title}</h3><span class="tag mono">${fs.length}</span></div>
            <dl class="kv hw-kv">${join(fs, f => html`<dt>${f.label}</dt><dd><span class="${f.source === "unavailable" ? "ink-4" : ""}">${f.value}</span>${f.note ? html`<span class="note">${f.note}</span>` : ""}</dd><dd class="pv">${prov(f.source)}</dd>`)}</dl></section>`; })}</div></div>`);
      bindSeg(root, "prov", v => { st.filter = v; paint(); });
      $("#hw-host", root).addEventListener("change", e => { location.hash = `#/hardware/${e.target.value}`; });
    };
    paint();
    return {update: async p => { await load(Number(p) || null); paint(); }};
  },
};
