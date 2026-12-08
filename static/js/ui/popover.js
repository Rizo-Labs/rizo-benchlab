// Anchored popover (menus, pickers): positioned under its trigger, flips when needed, closes on outside click / Esc.
export function openPopover(anchor, content, {align = "start", onClose, width} = {}) {
  const pop = document.createElement("div");
  pop.className = "popover";
  if (width) pop.style.width = width;
  pop.appendChild(content);
  document.body.appendChild(pop);
  anchor.setAttribute("aria-expanded", "true");
  const place = () => {
    const a = anchor.getBoundingClientRect(), p = pop.getBoundingClientRect(), vw = innerWidth, vh = innerHeight;
    let left = align === "end" ? a.right - p.width : a.left;
    left = Math.max(8, Math.min(left, vw - p.width - 8));
    let top = a.bottom + 6;
    if (top + p.height > vh - 8 && a.top - p.height - 6 > 8) { top = a.top - p.height - 6; pop.style.transformOrigin = "bottom left"; }
    pop.style.left = `${left}px`; pop.style.top = `${top}px`;
  };
  place();
  let closed = false;
  const close = (restore = true) => {
    if (closed) return; closed = true;
    anchor.setAttribute("aria-expanded", "false");
    document.removeEventListener("pointerdown", outside, true); document.removeEventListener("keydown", key, true);
    removeEventListener("resize", place); removeEventListener("scroll", onScroll, true);
    pop.classList.add("leaving"); setTimeout(() => pop.remove(), 130);
    if (restore) anchor.focus();
    onClose?.();
  };
  const outside = e => { if (!pop.contains(e.target) && !anchor.contains(e.target)) close(false); };
  const key = e => {
    if (e.key === "Escape") { e.preventDefault(); close(); }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      const items = [...pop.querySelectorAll(".menu-item, input, button")].filter(x => !x.disabled);
      const i = items.indexOf(document.activeElement);
      if (items.length) { e.preventDefault(); items[(i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus(); }
    }
  };
  const onScroll = e => { if (!pop.contains(e.target)) place(); };
  setTimeout(() => { document.addEventListener("pointerdown", outside, true); }, 0);
  document.addEventListener("keydown", key, true);
  addEventListener("resize", place); addEventListener("scroll", onScroll, true);
  const first = pop.querySelector("[autofocus], input, .menu-item, button");
  first?.focus();
  return {el: pop, close, place};
}
