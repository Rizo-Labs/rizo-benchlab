// Browser rendering benchmark engine: fixed WebGL2, Canvas 2D and WebGPU workloads measured in this browser.
// No dependencies and no page markup: the GPU page supplies a stage element and receives results in the shape the
// server stores (test_id, status, metrics, series, params, notes). Rendering is measured here; native compute is the
// agent's gpu.* tests. The two are never combined.
//
// Method notes that apply to every test:
//  * Browsers draw asynchronously. An off-screen batch is only "finished" once a one-pixel read-back returns, so every
//    timed WebGL batch ends with one. WebGPU work is timed to queue.onSubmittedWorkDone().
//  * On-screen drawing is capped by the display's refresh rate, so the pacing test reports smoothness (frame-interval
//    percentiles, late frames) and the largest scene held at the refresh rate, never a "frames per second" throughput.
//  * Batches are calibrated to about 150 ms and two warm-up batches are discarded. Figures are medians over batches.
export const WEBBENCH_VERSION = "benchlab-web 1";
const SOFT = ["llvmpipe", "softpipe", "swiftshader", "swrast", "software", "basic render", "pocl", "lavapipe", "warp"];
const W = 1920, H = 1080, ITEMS = 1 << 20;
export const softwareReason = (...names) => { const t = names.filter(n => typeof n === "string").join(" ").toLowerCase(); return SOFT.find(s => t.includes(s)) || ""; };

class Skip extends Error {}
const now = () => performance.now();
const tick = () => new Promise(r => setTimeout(r, 0));
const frame = signal => new Promise((resolve, reject) => {
  let id;
  const cleanup = () => { cancelAnimationFrame(id); document.removeEventListener("visibilitychange", visibility); signal?.removeEventListener("abort", abort); };
  const abort = () => { cleanup(); reject(new DOMException("cancelled", "AbortError")); };
  const visibility = () => { if (document.visibilityState !== "visible") { cleanup(); reject(new Error("the tab must stay visible during the on-screen test")); } };
  if (signal?.aborted) return abort();
  if (document.visibilityState !== "visible") return visibility();
  document.addEventListener("visibilitychange", visibility);
  signal?.addEventListener("abort", abort, {once: true});
  id = requestAnimationFrame(t => { cleanup(); resolve(t); });
});
const metric = (key, label, value, unit, hib = true) => ({key, label, value: Number(value.toPrecision(7)), unit, hib});
const sorted = a => [...a].sort((x, y) => x - y);
const quantile = (a, q) => { const s = sorted(a); if (!s.length) return NaN; const i = (s.length - 1) * q, lo = Math.floor(i), hi = Math.ceil(i); return s[lo] + (s[hi] - s[lo]) * (i - lo); };
const median = a => quantile(a, 0.5);
const cv = a => { const m = a.reduce((x, y) => x + y, 0) / a.length; return m > 0 ? Math.sqrt(a.reduce((x, y) => x + (y - m) ** 2, 0) / a.length) / m : 0; };

function browserName(ua) {
  const m = ua.match(/(Edg|OPR|Firefox|Chrome|Version)\/(\d+)/) || [];
  const name = {Edg: "Edge", OPR: "Opera", Firefox: "Firefox", Chrome: "Chrome", Version: /Safari/.test(ua) ? "Safari" : "Browser"}[m[1]] || "Browser";
  return m[2] ? `${name} ${m[2]}` : name;
}
function osName(ua) {
  return /Windows NT/.test(ua) ? "Windows" : /Android/.test(ua) ? "Android" : /iPhone|iPad/.test(ua) ? "iOS" : /Mac OS X/.test(ua) ? "macOS" : /CrOS/.test(ua) ? "ChromeOS" : /Linux/.test(ua) ? "Linux" : "";
}

function glContext(canvas, powerPreference, extra = {}) {
  const attrs = {alpha: false, antialias: false, depth: false, stencil: false, preserveDrawingBuffer: false, desynchronized: false, ...extra};
  if (powerPreference && powerPreference !== "default") attrs.powerPreference = powerPreference;
  return canvas.getContext("webgl2", attrs);
}
const lose = gl => { try { gl?.getExtension("WEBGL_lose_context")?.loseContext(); } catch {} };

/** What this browser will draw with. Nothing is benchmarked here. */
export async function detect(powerPreference = "default") {
  const ua = navigator.userAgent;
  const env = {user_agent: ua, browser: browserName(ua), os: osName(ua), hardware_concurrency: navigator.hardwareConcurrency || null,
    device_memory_gb: navigator.deviceMemory || null, secure_context: !!window.isSecureContext,
    screen: {width: screen.width, height: screen.height, dpr: window.devicePixelRatio || 1},
    webgl: {available: false}, webgpu: {available: false, reason: ""}};
  const gl = glContext(document.createElement("canvas"), powerPreference);
  if (gl) {
    const ext = gl.getExtension("WEBGL_debug_renderer_info");
    const strict = glContext(document.createElement("canvas"), powerPreference, {failIfMajorPerformanceCaveat: true});
    env.webgl = {available: true, version: gl.getParameter(gl.VERSION), shading: gl.getParameter(gl.SHADING_LANGUAGE_VERSION),
      vendor: String(ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR)),
      renderer: String(ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER)),
      masked: !ext, max_texture: gl.getParameter(gl.MAX_TEXTURE_SIZE), major_performance_caveat: !strict};
    lose(strict); lose(gl);
  }
  if (!navigator.gpu) env.webgpu.reason = window.isSecureContext ? "this browser has no WebGPU" : "WebGPU needs a secure context (HTTPS or localhost)";
  else {
    try {
      const adapter = await navigator.gpu.requestAdapter(powerPreference === "default" ? {} : {powerPreference});
      if (!adapter) env.webgpu.reason = "the browser offers WebGPU but no adapter";
      else {
        const info = adapter.info || (adapter.requestAdapterInfo ? await adapter.requestAdapterInfo() : {});
        env.webgpu = {available: true, reason: "", vendor: info.vendor || "", architecture: info.architecture || "", device: info.device || "",
          description: info.description || "", fallback: !!(adapter.isFallbackAdapter ?? info.isFallbackAdapter)};
      }
    } catch (e) { env.webgpu.reason = `WebGPU adapter request failed: ${e.message}`; }
  }
  env.software_reason = env.webgl.available ? softwareReason(env.webgl.renderer, env.webgl.vendor) || (env.webgl.major_performance_caveat ? "the browser reports a major performance caveat" : "") : "";
  env.software_rendering = !!env.software_reason;
  return env;
}

/* ------------------------------------------------------------------ WebGL2 scene */
const VS = `#version 300 es
precision highp float;
uniform float uTime; uniform vec2 uSize; uniform float uFull;
out vec2 vUv; out vec4 vCol;
float h(uint n) { n = (n ^ 61u) ^ (n >> 16u); n *= 9u; n ^= n >> 4u; n *= 0x27d4eb2du; n ^= n >> 15u; return float(n & 0xffffu) / 65535.0; }
void main() {
  uint id = uint(gl_InstanceID);
  vec2 c = vec2(float(gl_VertexID & 1), float((gl_VertexID >> 1) & 1));
  vec2 p;
  if (float(gl_InstanceID) < uFull) p = c * 2.0 - 1.0;
  else {
    float s = mix(uSize.x, uSize.y, h(id * 3u + 2u));
    vec2 ctr = vec2(h(id * 3u), h(id * 3u + 1u)) * 2.0 - 1.0;
    ctr += 0.04 * vec2(sin(uTime + float(id)), cos(uTime * 0.7 + float(id)));
    p = ctr + (c * 2.0 - 1.0) * s;
  }
  vUv = c;
  vCol = vec4(h(id * 7u + 3u), h(id * 7u + 4u), h(id * 7u + 5u), 0.35);
  gl_Position = vec4(p, 0.0, 1.0);
}`;
const FS = `#version 300 es
precision mediump float;
in vec2 vUv; in vec4 vCol; out vec4 o;
void main() {
  float e = smoothstep(0.0, 0.08, min(min(vUv.x, 1.0 - vUv.x), min(vUv.y, 1.0 - vUv.y)));
  float g = 0.75 + 0.25 * sin(vUv.x * 12.0) * cos(vUv.y * 9.0);
  o = vec4(vCol.rgb * g, vCol.a * e);
}`;
// name: [full-screen layers, quads, min half-size, max half-size] in clip units (the viewport is 2 x 2)
const WORK = {fill: [8, 0, 0, 0], geometry: [0, 200000, 0.0015, 0.0015], scene: [3, 2500, 0.02, 0.09]};

function program(gl, vs, fs) {
  const p = gl.createProgram();
  for (const [type, src] of [[gl.VERTEX_SHADER, vs], [gl.FRAGMENT_SHADER, fs]]) {
    const s = gl.createShader(type);
    gl.shaderSource(s, src); gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error("shader compile failed: " + gl.getShaderInfoLog(s));
    gl.attachShader(p, s);
  }
  gl.linkProgram(p);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error("shader link failed: " + gl.getProgramInfoLog(p));
  return p;
}

class Scene {
  constructor(canvas, powerPreference) {
    this.canvas = canvas;
    this.lost = false;
    canvas.addEventListener("webglcontextlost", e => { e.preventDefault(); this.lost = true; });
    const gl = this.gl = glContext(canvas, powerPreference);
    if (!gl) throw new Skip("WebGL2 is not available in this browser");
    this.p = program(gl, VS, FS);
    this.u = Object.fromEntries(["uTime", "uSize", "uFull"].map(n => [n, gl.getUniformLocation(this.p, n)]));
    this.vao = gl.createVertexArray();
    gl.enable(gl.BLEND); gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    gl.clearColor(0.05, 0.06, 0.08, 1);
    this.px = new Uint8Array(4);
    this.t = 0;
  }
  offscreen() {
    const gl = this.gl;
    this.tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, this.tex);
    gl.texStorage2D(gl.TEXTURE_2D, 1, gl.RGBA8, W, H);
    this.fbo = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, this.fbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, this.tex, 0);
    if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) throw new Error("the off-screen render target is incomplete");
    gl.viewport(0, 0, W, H);
    return this;
  }
  check() { if (this.lost || this.gl.isContextLost()) throw new Error("the browser lost the WebGL context during the test"); }
  draw(full, quads, lo, hi) {
    const gl = this.gl;
    gl.useProgram(this.p); gl.bindVertexArray(this.vao);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.uniform1f(this.u.uTime, this.t += 0.016); gl.uniform2f(this.u.uSize, lo, hi); gl.uniform1f(this.u.uFull, full);
    gl.drawArraysInstanced(gl.TRIANGLE_STRIP, 0, 4, full + quads);
  }
  /** n frames of a workload, finished by a one-pixel read-back; returns milliseconds. */
  batch(work, n) {
    const t0 = now();
    for (let i = 0; i < n; i++) this.draw(...work);
    this.gl.readPixels(0, 0, 1, 1, this.gl.RGBA, this.gl.UNSIGNED_BYTE, this.px);
    return now() - t0;
  }
  destroy() { lose(this.gl); this.canvas.width = this.canvas.height = 1; }
}

/** Calibrate a batch to ~150 ms, discard two, then run for `seconds`. run(n) returns ms; yields {rates (per second), n, ends}. */
async function timed(run, seconds, signal, onWindow) {
  let n = 1, dt = await run(1);
  while (dt < 50 && n < (1 << 20)) { n *= dt < 5 ? 8 : 2; dt = await run(n); }
  n = Math.max(1, Math.round(n * 150 / Math.max(dt, 0.05)));
  await run(n); await run(n);
  const rates = [], ends = [], t0 = now();
  do {
    dt = await run(n);
    rates.push(n * 1000 / dt); ends.push((now() - t0) / 1000);
    onWindow?.(ends.at(-1));
    await tick();
    if (signal?.aborted) throw new DOMException("cancelled", "AbortError");
  } while (ends.at(-1) < seconds && rates.length < 20000);
  return {rates, ends, n};
}

/* ------------------------------------------------------------------ tests */
async function throughput(c) {
  const s = new Scene(document.createElement("canvas"), c.powerPreference).offscreen();
  try {
    const out = {};
    for (const k of ["fill", "geometry", "scene"]) {
      c.status(`off-screen ${k}`);
      out[k] = await timed(async n => { s.check(); return s.batch(WORK[k], n); }, c.duration, c.signal);
    }
    const fps = k => median(out[k].rates);
    return {metrics: [
      metric("fill_mpx_s", "Blended fill rate", fps("fill") * WORK.fill[0] * W * H / 1e6, "Mpx/s"),
      metric("geom_mtri_s", "Small-triangle rate", fps("geometry") * WORK.geometry[1] * 2 / 1e6, "Mtri/s"),
      metric("scene_fps", "Dashboard scene, 1080p off-screen", fps("scene"), "frames/s"),
      metric("fill_cv", "Fill run-to-run variation", cv(out.fill.rates) * 100, "%", false),
      metric("scene_cv", "Scene run-to-run variation", cv(out.scene.rates) * 100, "%", false)],
      params: {target: `${W}x${H} RGBA8 off-screen`, method: "batches of about 150 ms, each completed by a one-pixel read-back; median over batches",
        fill: "8 blended full-screen layers", geometry: "200,000 two-triangle quads about 3 px across", scene: "3 full-screen layers and 2,500 translucent quads",
        frames_per_batch: {fill: out.fill.n, geometry: out.geometry.n, scene: out.scene.n},
        batches: {fill: out.fill.rates.length, geometry: out.geometry.rates.length, scene: out.scene.rates.length}}};
  } finally { s.destroy(); }
}

async function sustained(c) {
  const seconds = 60, win = 2;
  const s = new Scene(document.createElement("canvas"), c.powerPreference).offscreen();
  try {
    const r = await timed(async n => { s.check(); return s.batch(WORK.fill, n); }, seconds, c.signal, t => c.status(`sustained fill, ${Math.min(seconds, Math.round(t))} of ${seconds} s`));
    const pts = [];
    for (let edge = win, i = 0; edge <= seconds + 1e-9; edge += win) {
      const v = [];
      while (i < r.rates.length && r.ends[i] <= edge) v.push(r.rates[i++]);
      if (v.length) pts.push({x: edge, mpx_s: v.reduce((a, b) => a + b, 0) / v.length * WORK.fill[0] * W * H / 1e6});
    }
    if (pts.length < 5) throw new Error("too few sustained windows were measured");
    const k = Math.max(1, Math.floor(pts.length / 5)), v = pts.map(p => p.mpx_s);
    const start = median(v.slice(0, k)), end = median(v.slice(-k)), ratio = end / start * 100;
    return {series: {sustained: {x: "seconds", points: pts}},
      metrics: [metric("sustained_mpx_s", `Fill rate at the end of ${seconds} s`, end, "Mpx/s"),
        metric("sustained_ratio", "Sustained ÷ starting fill rate", ratio, "%"),
        metric("sustained_lowest", "Lowest window ÷ starting fill rate", Math.min(...v) / start * 100, "%")],
      notes: ratio < 90 ? [`Fill rate fell to ${ratio.toFixed(0)} % of its starting level over ${seconds} s: thermal or power limiting, or other work on the GPU`] : [],
      params: {seconds, window_s: win, start_mpx_s: start, target: `${W}x${H} RGBA8 off-screen`, temperature: "not available to a web page"}};
  } finally { s.destroy(); }
}

async function rafIntervals(seconds, each, c) {
  const out = [];
  let last = await frame(c.signal);
  const end = last + seconds * 1000;
  for (;;) {
    each?.();
    const t = await frame(c.signal);
    if (document.visibilityState !== "visible") throw new Error("the tab must stay visible during the on-screen test");
    if (c.signal?.aborted) throw new DOMException("cancelled", "AbortError");
    out.push(t - last); last = t;
    if (t >= end || t - (end - seconds * 1000) > seconds * 4000 + 4000) break;
  }
  return out;
}

async function pacing(c) {
  if (document.visibilityState !== "visible") throw new Skip("the tab is not visible");
  const canvas = document.createElement("canvas");
  canvas.width = 1280; canvas.height = 720;
  canvas.style.cssText = "width:100%;height:auto;display:block;border-radius:8px";
  c.stage.replaceChildren(canvas);
  const s = new Scene(canvas, c.powerPreference);
  try {
    c.status("measuring the display refresh rate");
    s.gl.viewport(0, 0, 1280, 720);
    await rafIntervals(0.3, null, c);
    const idle = await rafIntervals(1, () => { s.gl.clear(s.gl.COLOR_BUFFER_BIT); }, c);
    const refresh = median(idle);
    c.status("frame pacing, fixed scene");
    const scene = [2, 1500, 0.02, 0.09];
    await rafIntervals(1, () => { s.check(); s.draw(...scene); }, c);
    const iv = await rafIntervals(c.duration, () => { s.check(); s.draw(...scene); }, c);
    const late = iv.filter(x => x > 1.5 * refresh).length / iv.length * 100;
    const ladder = [];
    let capacity = 0;
    for (const quads of [1000, 4000, 16000, 64000, 256000]) {
      c.status(`load ladder, ${quads.toLocaleString()} quads`);
      await rafIntervals(0.3, () => { s.check(); s.draw(2, quads, 0.02, 0.09); }, c);
      const l = await rafIntervals(1.5, () => { s.check(); s.draw(2, quads, 0.02, 0.09); }, c);
      const fps = 1000 * l.length / l.reduce((a, b) => a + b, 0);
      ladder.push({x: quads, fps, p95_ms: quantile(l, 0.95)});
      if (fps >= 0.95 * 1000 / refresh) capacity = quads;
      if (fps < 0.5 * 1000 / refresh) break;                      // far below the refresh rate: larger scenes add nothing
    }
    const step = Math.max(1, Math.ceil(iv.length / 600));
    const rect = canvas.getBoundingClientRect();
    return {series: {ladder: {x: "quads", points: ladder}, frames: {x: "frame", points: iv.filter((_, i) => i % step === 0).map((ms, i) => ({x: i * step, ms: Number(ms.toFixed(2))}))}},
      metrics: [metric("refresh_hz", "Display refresh rate (detected)", 1000 / refresh, "Hz"),
        metric("frame_p50_ms", "Frame interval, median", median(iv), "ms", false),
        metric("frame_p95_ms", "Frame interval, 95th percentile", quantile(iv, 0.95), "ms", false),
        metric("frame_p99_ms", "Frame interval, 99th percentile", quantile(iv, 0.99), "ms", false),
        metric("late_pct", "Frames later than 1.5 refresh intervals", late, "%", false),
        metric("capacity_quads", "Largest scene held at the refresh rate", capacity, "quads")],
      notes: capacity >= 256000 ? ["The largest ladder step was still drawn at the refresh rate: this device is above what the ladder can separate"] : [],
      params: {canvas: "1280x720 backing store", shown_css_px: `${Math.round(rect.width)}x${Math.round(rect.height)}`, dpr: window.devicePixelRatio || 1,
        scene: "2 full-screen layers and 1,500 translucent quads", frames: iv.length, ladder_rule: "held = at least 95 % of the refresh rate over 1.5 s",
        method: "requestAnimationFrame intervals; the refresh rate is taken from an idle loop first"}};
  } finally { s.destroy(); c.stage.replaceChildren(); }
}

function chartScene(g, w, h, t) {
  g.fillStyle = "#0c0f14"; g.fillRect(0, 0, w, h);
  g.strokeStyle = "#1d232c"; g.lineWidth = 1; g.beginPath();
  for (let i = 0; i <= 20; i++) { g.moveTo(i * w / 20, 0); g.lineTo(i * w / 20, h); }
  for (let i = 0; i <= 12; i++) { g.moveTo(0, i * h / 12); g.lineTo(w, i * h / 12); }
  g.stroke();
  const grad = g.createLinearGradient(0, 0, 0, h);
  grad.addColorStop(0, "rgba(57,135,229,0.45)"); grad.addColorStop(1, "rgba(57,135,229,0)");
  for (let k = 0; k < 2; k++) {
    g.beginPath(); g.moveTo(0, h);
    for (let i = 0; i <= 300; i++) g.lineTo(i * w / 300, h * (0.55 + 0.2 * Math.sin(i * 0.05 + t + k) + 0.1 * Math.sin(i * 0.31 + k)));
    g.lineTo(w, h); g.closePath(); g.fillStyle = grad; g.fill();
  }
  g.lineWidth = 2; g.lineJoin = "round";
  for (let k = 0; k < 6; k++) {
    g.strokeStyle = ["#3987e5", "#d95926", "#199e70", "#c98500", "#d55181", "#9085e9"][k];
    g.beginPath();
    for (let i = 0; i <= 600; i++) { const y = h * (0.15 + 0.11 * k + 0.05 * Math.sin(i * 0.04 + t * (1 + k * 0.2)) + 0.02 * Math.sin(i * 0.7 + k)); i ? g.lineTo(i * w / 600, y) : g.moveTo(0, y); }
    g.stroke();
  }
  g.fillStyle = "rgba(25,158,112,0.7)";
  for (let i = 0; i < 200; i++) { const bh = h * 0.12 * (0.5 + 0.5 * Math.sin(i * 0.3 + t)); g.fillRect(i * w / 200, h - bh, w / 260, bh); }
  g.fillStyle = "#8a94a3"; g.font = "12px sans-serif";
  for (let i = 0; i < 40; i++) g.fillText((1000 + i * 37 + Math.floor(t * 10) % 97).toString(), 8 + (i % 10) * w / 10, 14 + Math.floor(i / 10) * h / 4);
}

async function canvas2d(c) {
  if (document.visibilityState !== "visible") throw new Skip("the tab is not visible");
  const canvas = document.createElement("canvas");
  canvas.width = 1280; canvas.height = 720;
  canvas.style.cssText = "width:100%;height:auto;display:block;border-radius:8px";
  c.stage.replaceChildren(canvas);
  const g = canvas.getContext("2d", {alpha: false});
  if (!g) throw new Skip("Canvas 2D is not available");
  try {
    const refresh = median(await rafIntervals(0.6, null, c));
    let k = 1, t = 0;
    const draw = () => { for (let i = 0; i < k; i++) chartScene(g, 1280, 720, t += 0.016); };
    // Raise the redraws per frame until the browser can no longer present at the refresh rate, then measure there:
    // presentation is throttled by the real drawing work, so redraws x frames is the sustained rate. No read-back is
    // used: frequent read-backs make browsers move a canvas to CPU drawing, which would change what is measured.
    let saturated = false;
    for (; k <= 512; k *= 2) {
      c.status(`Canvas 2D, ${k} chart redraw${k > 1 ? "s" : ""} per frame`);
      const iv = await rafIntervals(0.5, draw, c);
      if (1000 * iv.length / iv.reduce((a, b) => a + b, 0) < 0.9 * 1000 / refresh) { saturated = true; break; }
    }
    if (!saturated) k = 512;
    const iv = await rafIntervals(c.duration, draw, c);
    const rate = k * 1000 * iv.length / iv.reduce((a, b) => a + b, 0);
    return {metrics: [metric("c2d_redraws_s", "Canvas 2D chart redraws", rate, "redraws/s"),
      metric("c2d_per_frame", "Redraws per frame at saturation", k, "redraws")],
      notes: saturated ? [] : ["512 redraws per frame were still presented at the refresh rate: the figure is a lower bound"],
      params: {canvas: "1280x720", scene: "grid, 2 gradient areas, 6 polylines of 600 points, 200 bars, 40 labels", frames: iv.length,
        refresh_hz: Number((1000 / refresh).toFixed(2)),
        method: "redraws per frame doubled until presentation falls below 90 % of the refresh rate, then redraws x frames over the sample; includes the page's own drawing calls"}};
  } finally { canvas.width = canvas.height = 1; c.stage.replaceChildren(); }
}

async function transfer(c) {
  const s = new Scene(document.createElement("canvas"), c.powerPreference).offscreen();
  const gl = s.gl, side = 2048;
  try {
    const src = new Uint8Array(side * side * 4);
    for (let i = 0, x = 0x2545f491; i < src.length; i += 4) { x ^= x << 13; x ^= x >>> 17; x ^= x << 5; src[i] = x; src[i + 1] = x >>> 8; src[i + 2] = x >>> 16; src[i + 3] = 255; }
    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texStorage2D(gl.TEXTURE_2D, 1, gl.RGBA8, side, side);
    const rfbo = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, rfbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
    const px = new Uint8Array(4);
    c.status("texture upload");
    const up = await timed(async n => {
      s.check();
      const t0 = now();
      for (let i = 0; i < n; i++) gl.texSubImage2D(gl.TEXTURE_2D, 0, 0, 0, side, side, gl.RGBA, gl.UNSIGNED_BYTE, src);
      gl.readPixels(side - 1, side - 1, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px);      // from the texture itself: the upload must have landed
      return now() - t0;
    }, Math.max(1, c.duration / 2), c.signal);
    const at = (side * side - 1) * 4;
    if (px[0] !== src[at] || px[1] !== src[at + 1] || px[2] !== src[at + 2]) throw new Error("the uploaded texture read back with different pixels");
    c.status("frame read-back");
    const big = new Uint8Array(side * side * 4);
    const down = await timed(async n => {
      s.check();
      const t0 = now();
      for (let i = 0; i < n; i++) gl.readPixels(0, 0, side, side, gl.RGBA, gl.UNSIGNED_BYTE, big);
      return now() - t0;
    }, Math.max(1, c.duration / 2), c.signal);
    for (const i of [0, 4 * 12345, at]) if (big[i] !== src[i] || big[i + 1] !== src[i + 1] || big[i + 2] !== src[i + 2]) throw new Error("the frame read back with different pixels");
    const mb = side * side * 4 / 1e6;
    return {metrics: [metric("tex_upload_mbs", "Texture upload (page to GPU)", median(up.rates) * mb, "MB/s"),
      metric("readback_mbs", "Frame read-back (GPU to page)", median(down.rates) * mb, "MB/s")],
      params: {size: `${side}x${side} RGBA8 (${mb.toFixed(1)} MB)`, method: "texSubImage2D and readPixels; median over batches; pixels verified", uploads_per_batch: up.n, readbacks_per_batch: down.n}};
  } finally { s.destroy(); }
}

/* ------------------------------------------------------------------ WebGPU */
const WGSL = `
struct P { iters: u32, seed: u32, a: f32, b: f32 };
@group(0) @binding(0) var<storage, read_write> o: array<u32>;
@group(0) @binding(1) var<uniform> p: P;
@compute @workgroup_size(256) fn k_int(@builtin(global_invocation_id) gid: vec3<u32>) {
  let g = gid.x;
  var x = (g * 2654435761u + p.seed) | 1u;
  for (var i = 0u; i < p.iters; i++) { x ^= x << 13u; x ^= x >> 17u; x ^= x << 5u; }
  o[g] = x;
}
@compute @workgroup_size(256) fn k_fp(@builtin(global_invocation_id) gid: vec3<u32>) {
  let g = gid.x;
  let s = f32(g & 1023u) * 0.0009765625;
  var x0 = s; var x1 = s + 0.25; var x2 = s + 0.5; var x3 = s + 0.75;
  for (var i = 0u; i < p.iters; i++) { x0 = x0 * p.a + p.b; x1 = x1 * p.a + p.b; x2 = x2 * p.a + p.b; x3 = x3 * p.a + p.b; }
  o[g] = bitcast<u32>(x0 + x1 + x2 + x3);
}`;

async function gpuDevice(c) {
  if (!navigator.gpu) throw new Skip(window.isSecureContext ? "WebGPU is not available in this browser" : "WebGPU needs a secure context (HTTPS or localhost)");
  const adapter = await navigator.gpu.requestAdapter(c.powerPreference === "default" ? {} : {powerPreference: c.powerPreference});
  if (!adapter) throw new Skip("the browser offers WebGPU but no adapter");
  const device = await adapter.requestDevice();
  let lost = null;
  device.lost.then(i => { lost = i.message || "device lost"; });
  return {device, check() { if (lost) throw new Error(`the browser lost the WebGPU device: ${lost}`); }};
}

async function readWords(device, buf, indices) {
  const rb = device.createBuffer({size: indices.length * 4, usage: GPUBufferUsage.MAP_READ | GPUBufferUsage.COPY_DST});
  const enc = device.createCommandEncoder();
  indices.forEach((ix, i) => enc.copyBufferToBuffer(buf, ix * 4, rb, i * 4, 4));
  device.queue.submit([enc.finish()]);
  await rb.mapAsync(GPUMapMode.READ);
  const out = new Uint32Array(rb.getMappedRange().slice(0));
  rb.unmap(); rb.destroy();
  return out;
}

async function gpuCompute(c) {
  const {device, check} = await gpuDevice(c);
  try {
    const mod = device.createShaderModule({code: WGSL});
    const out = device.createBuffer({size: ITEMS * 4, usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC});
    const ub = device.createBuffer({size: 16, usage: GPUBufferUsage.UNIFORM | GPUBufferUsage.COPY_DST});
    const seed = 0x9e3779b9, picks = Array.from({length: 16}, (_, i) => Math.floor((ITEMS - 1) / 15) * i);
    const res = {};
    for (const [key, entry, perIter] of [["int", "k_int", 1], ["fp", "k_fp", 8]]) {
      c.status(`WebGPU ${key === "int" ? "integer" : "FP32"} kernel`);
      const pipe = await device.createComputePipelineAsync({layout: "auto", compute: {module: mod, entryPoint: entry}});
      const bind = device.createBindGroup({layout: pipe.getBindGroupLayout(0), entries: [{binding: 0, resource: {buffer: out}}, {binding: 1, resource: {buffer: ub}}]});
      let iters = 0;
      const r = await timed(async n => {
        check();
        iters = n;
        const u = new DataView(new ArrayBuffer(16));
        u.setUint32(0, n, true); u.setUint32(4, seed, true); u.setFloat32(8, 0.5, true); u.setFloat32(12, 1.0, true);
        device.queue.writeBuffer(ub, 0, u.buffer);
        const enc = device.createCommandEncoder(), pass = enc.beginComputePass();
        pass.setPipeline(pipe); pass.setBindGroup(0, bind); pass.dispatchWorkgroups(ITEMS / 256); pass.end();
        const t0 = now();
        device.queue.submit([enc.finish()]);
        await device.queue.onSubmittedWorkDone();
        return now() - t0;
      }, c.duration, c.signal);
      const got = await readWords(device, out, picks);
      if (key === "int") {
        picks.forEach((g, i) => { let x = ((Math.imul(g, 2654435761) + seed) | 1) >>> 0; for (let k = 0; k < iters; k++) { x ^= x << 13; x >>>= 0; x ^= x >>> 17; x ^= x << 5; x >>>= 0; } if (x !== got[i]) throw new Error("the WebGPU integer kernel returned wrong results"); });
      } else if (new Float32Array(got.buffer).some(v => !(Math.abs(v - 8) < 1e-3))) throw new Error("the WebGPU FP32 kernel returned wrong results");
      // timed() calibrates "n" as the rounds per dispatch here, so a rate is dispatches of n rounds per second
      res[key] = {rate: median(r.rates) * ITEMS * perIter, cv: cv(r.rates), iters: r.n, samples: r.rates.length};
    }
    return {metrics: [metric("wgpu_int_ops", "WebGPU integer ops/s (xorshift32)", res.int.rate, "ops/s"),
      metric("wgpu_fp_flops", "WebGPU FP32 multiply-add FLOP/s", res.fp.rate, "FLOP/s"),
      metric("wgpu_int_cv", "Integer run-to-run variation", res.int.cv * 100, "%", false),
      metric("wgpu_fp_cv", "FP32 run-to-run variation", res.fp.cv * 100, "%", false)],
      params: {items: ITEMS, int_iters: res.int.iters, fp_iters: res.fp.iters, int_samples: res.int.samples, fp_samples: res.fp.samples,
        method: "the native gpu.compute kernels as WGSL compute shaders; rounds calibrated to about 150 ms per dispatch; timed to onSubmittedWorkDone; results verified"}};
  } finally { device.destroy(); }
}

async function gpuMemory(c) {
  const {device, check} = await gpuDevice(c);
  const bytes = Math.min(64 << 20, device.limits.maxBufferSize || (64 << 20));
  try {
    const a = device.createBuffer({size: bytes, usage: GPUBufferUsage.COPY_SRC | GPUBufferUsage.COPY_DST});
    const b = device.createBuffer({size: bytes, usage: GPUBufferUsage.COPY_SRC | GPUBufferUsage.COPY_DST});
    const rb = device.createBuffer({size: bytes, usage: GPUBufferUsage.MAP_READ | GPUBufferUsage.COPY_DST});
    const src = new Uint8Array(bytes);
    for (let i = 0, x = 0x2545f491; i < bytes; i += 4) { x ^= x << 13; x ^= x >>> 17; x ^= x << 5; src[i] = x; src[i + 1] = x >>> 8; src[i + 2] = x >>> 16; src[i + 3] = x >>> 24; }
    const per = Math.max(1, c.duration / 3);
    c.status("WebGPU upload");
    const up = await timed(async n => {
      check();
      const t0 = now();
      for (let i = 0; i < n; i++) device.queue.writeBuffer(a, 0, src);
      await device.queue.onSubmittedWorkDone();
      return now() - t0;
    }, per, c.signal);
    c.status("WebGPU buffer copy");
    const cp = await timed(async n => {
      check();
      const enc = device.createCommandEncoder();
      for (let i = 0; i < n; i++) enc.copyBufferToBuffer(a, 0, b, 0, bytes);
      const t0 = now();
      device.queue.submit([enc.finish()]);
      await device.queue.onSubmittedWorkDone();
      return now() - t0;
    }, per, c.signal);
    c.status("WebGPU read-back");
    let last = null;
    const down = await timed(async n => {
      check();
      const t0 = now();
      for (let i = 0; i < n; i++) {
        const enc = device.createCommandEncoder();
        enc.copyBufferToBuffer(b, 0, rb, 0, bytes);
        device.queue.submit([enc.finish()]);
        await rb.mapAsync(GPUMapMode.READ);
        last = new Uint8Array(rb.getMappedRange().slice(0));
        rb.unmap();
      }
      return now() - t0;
    }, per, c.signal);
    for (const i of [0, 4099, bytes - 1]) if (last[i] !== src[i]) throw new Error("WebGPU read back different bytes from those written");
    const mb = bytes / 1e6;
    return {metrics: [metric("wgpu_copy_mbs", "WebGPU buffer copy on the device", median(cp.rates) * 2 * mb, "MB/s"),
      metric("wgpu_h2d_mbs", "WebGPU upload (page to GPU)", median(up.rates) * mb, "MB/s"),
      metric("wgpu_d2h_mbs", "WebGPU read-back (GPU to page)", median(down.rates) * mb, "MB/s")],
      params: {buffer_bytes: bytes, method: "copyBufferToBuffer (bytes read plus written), writeBuffer, and copy to a mapped buffer then into page memory; median over batches; bytes verified"}};
  } finally { device.destroy(); }
}

export const TESTS = [
  {id: "web.render.pacing", fn: pacing, onscreen: true},
  {id: "web.render.throughput", fn: throughput},
  {id: "web.canvas2d", fn: canvas2d, onscreen: true},
  {id: "web.transfer", fn: transfer},
  {id: "web.gpu.compute", fn: gpuCompute},
  {id: "web.gpu.memory", fn: gpuMemory},
  {id: "web.render.sustained", fn: sustained, long: true},
];

/** Run the chosen tests in order. Returns the list the server stores; a test that cannot run here is "skipped" with its
 *  reason, one that breaks is "failed", and neither stops the rest. Throws only when cancelled. */
export async function run({tests, duration = 5, powerPreference = "default", stage, signal, onStatus = () => {}, onTest = () => {}}) {
  const out = [];
  for (const t of TESTS.filter(t => tests.includes(t.id))) {
    const rec = {test_id: t.id, status: "done", started: Date.now() / 1000, finished: null, metrics: null, series: null, params: {}, notes: [], error: null};
    onTest(t.id, "running");
    try {
      const r = await t.fn({duration, powerPreference, stage, signal, status: m => onStatus(t.id, m)});
      if (r.metrics.some(m => !Number.isFinite(m.value))) throw new Error("the test produced a value that is not a number");
      Object.assign(rec, {metrics: r.metrics, series: r.series || null, params: r.params || {}, notes: r.notes || []});
    } catch (e) {
      if (e.name === "AbortError") throw e;
      rec.status = e instanceof Skip ? "skipped" : "failed";
      rec.error = String(e.message || e).slice(0, 400);
    }
    rec.finished = Date.now() / 1000;
    out.push(rec);
    onTest(t.id, rec.status, rec);
    await tick();
  }
  return out;
}
