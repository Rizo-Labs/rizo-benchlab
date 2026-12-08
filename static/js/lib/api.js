// API client: same-origin cookie session + CSRF header, normalised errors, server-clock offset.
export class ApiError extends Error { constructor(status, message) { super(message); this.status = status; } }
let authLost = () => {};
export const setAuthLostHandler = fn => { authLost = fn; };
let offset = 0;                                   // server_time - client time, seconds
export const serverNow = () => Date.now() / 1000 + offset;

function detailText(j, r) {
  const d = j?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) return d.map(x => `${(x.loc || []).filter(p => p !== "body").join(".") || "value"}: ${x.msg}`).join("; ");
  return r.statusText || `Request failed (${r.status})`;
}

export async function api(path, {method = "GET", body, signal} = {}) {
  const headers = {"X-Requested-With": "benchlab"};
  const init = {method, headers, credentials: "same-origin", signal, cache: "no-store"};
  if (body !== undefined) { headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
  let r;
  try { r = await fetch("/api" + path, init); }
  catch (e) { if (e.name === "AbortError") throw e; throw new ApiError(0, "The BenchLab service is unreachable. Check the network or service status."); }
  if (r.status === 401 && !path.startsWith("/auth/login")) { authLost(); throw new ApiError(401, "Your session has ended. Sign in again."); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new ApiError(r.status, detailText(j, r));
  if (j && typeof j.server_time === "number") offset = j.server_time - Date.now() / 1000;
  return j;
}
export const isAbort = e => e?.name === "AbortError";
