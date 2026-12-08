// Motion helpers. Everything checks prefers-reduced-motion at call time.
const mq = matchMedia("(prefers-reduced-motion: reduce)");
export const reduced = () => mq.matches;
export const onMotionPref = fn => mq.addEventListener("change", fn);

/** Animate a number between two *measured* values (never from zero on first paint). */
export function countUp(node, to, format, {duration = 600} = {}) {
  const from = node.dataset.v === undefined ? null : Number(node.dataset.v);
  node.dataset.v = to == null ? "" : to;
  cancelAnimationFrame(node._raf);
  if (to == null || !Number.isFinite(to) || from == null || !Number.isFinite(from) || from === to || reduced()) {
    node.textContent = format(to); return;
  }
  const t0 = performance.now();
  const step = now => {
    const p = Math.min(1, (now - t0) / duration), e = 1 - Math.pow(1 - p, 3);
    node.textContent = format(p === 1 ? to : from + (to - from) * e);
    if (p < 1) node._raf = requestAnimationFrame(step);
  };
  node._raf = requestAnimationFrame(step);
}

/** Run a DOM update inside a View Transition when supported (and motion allowed). A newer call supersedes a
 *  running one: the browser skips it and rejects its ready/finished promises, which is expected, so they are
 *  handled here rather than surfacing as unhandled rejections. */
let activeVT = null;
export function transition(update) {
  if (!document.startViewTransition || reduced() || document.hidden) { update(); return null; }
  try {
    activeVT?.skipTransition();
    const vt = document.startViewTransition(update);
    const settle = () => { if (activeVT === vt) activeVT = null; };
    vt.ready.catch(() => {});
    vt.updateCallbackDone.catch(() => {});
    vt.finished.then(settle, settle);
    activeVT = vt;
    return vt;
  } catch { update(); return null; }
}

/** Position a sliding indicator under the active item of a group (nav, tabs, segmented). */
export function slideTo(ink, target, {vertical = false, animate = true} = {}) {
  if (!ink) return;
  if (!target) { ink.style.opacity = "0"; return; }
  const parent = ink.offsetParent || ink.parentElement;
  const pr = parent.getBoundingClientRect(), r = target.getBoundingClientRect();
  if (!animate) ink.style.transition = "none";
  ink.style.opacity = "1";
  ink.style.width = `${r.width}px`;
  ink.style.transform = `translateX(${r.left - pr.left + parent.scrollLeft}px)`;
  if (!animate) { ink.getBoundingClientRect(); ink.style.transition = ""; }
}

/** Swap a region's content with a short fade/rise (no-op motion under reduced motion). */
export function localTransition(update, node) {
  update();
  if (!node || reduced()) return;
  node.classList.remove("swap-in"); void node.offsetWidth; node.classList.add("swap-in");
}
export function flash(node) {
 if (!node || reduced()) return; node.classList.remove("flash"); void node.offsetWidth; node.classList.add("flash"); }
export function shake(node) { if (!node || reduced()) return; node.classList.remove("shake"); void node.offsetWidth; node.classList.add("shake"); }
