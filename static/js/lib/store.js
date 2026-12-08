// Shared state: benchmark catalogue cache and the live activity poller.
// The poller is adaptive (1.5 s while a run is active, 8 s idle), pauses in hidden tabs and never overlaps requests.
import {api} from "./api.js";

let catalogue = null;
export async function getCatalogue(force = false) { if (!catalogue || force) catalogue = await api("/benchmarks"); return catalogue; }


const subs = new Set();
let state = null, timer = null, inflight = null, running = false;

async function tick() {
  if (inflight) return inflight;
  clearTimeout(timer);
  inflight = (async () => {
    try {
      const prev = state;
      state = await api("/activity");
      for (const fn of subs) { try { fn(state, prev); } catch (e) { console.error(e); } }
    } catch (e) {
      if (e.status === 401) { running = false; return; }
    } finally { inflight = null; schedule(); }
  })();
  return inflight;
}
function schedule() {
  clearTimeout(timer);
  if (!running || document.hidden) return;
  const busy = state && (state.running.length || state.queued.length);
  timer = setTimeout(tick, busy ? 1500 : 8000);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden && running) tick(); });

export const activity = {
  get state() { return state; },
  start() { running = true; return tick(); },
  stop() { running = false; clearTimeout(timer); state = null; },
  refresh: () => tick(),
  subscribe(fn) { subs.add(fn); if (state) fn(state, null); return () => subs.delete(fn); },
};
/** True when the set of active runs or the latest finished run changed between two activity snapshots. */
export function activityChanged(cur, prev) {
  if (!prev) return false;
  const key = s => [s.running.map(r => `${r.id}:${r.tests.filter(t => t.status !== "queued" && t.status !== "running").length}`).join(","),
    s.queued.map(r => r.id).join(","), s.latest_terminal?.id, s.latest_terminal?.status, s.total_runs].join("|");
  return key(cur) !== key(prev);
}
