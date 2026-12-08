// Modal dialogs on the native <dialog> element (focus trap, Esc, inert background) with enter/exit motion.
import {html, el, setHTML} from "../lib/dom.js";
import {icon} from "./icons.js";
import {reduced} from "../lib/motion.js";

export function openDialog({title, sub, body, foot, wide = false, labelledBy, onClose} = {}) {
  const prevFocus = document.activeElement;
  const d = el(html`<dialog class="dialog${wide ? " wide" : ""}" aria-labelledby="dlg-title">
    <div class="d-head"><div><h2 id="dlg-title">${title}</h2>${sub ? html`<p>${sub}</p>` : ""}</div>
      <button class="btn ghost icon sm" data-close aria-label="Close dialog">${icon("x")}</button></div>
    <div class="d-body"></div>${foot !== null ? html`<div class="d-foot"></div>` : ""}</dialog>`);
  if (body) setHTML(d.querySelector(".d-body"), body);
  if (foot) setHTML(d.querySelector(".d-foot"), foot);
  document.body.appendChild(d);
  let resolve; const result = new Promise(r => { resolve = r; });
  let closing = false;
  const close = value => {
    if (closing) return; closing = true;
    let finished = false;
    const done = () => { if (finished) return; finished = true; d.close();
 d.remove(); resolve(value); onClose?.(value); prevFocus?.focus?.(); };
    if (reduced()) return done();
    d.classList.add("closing");
    d.addEventListener("animationend", done, {once: true});
    setTimeout(done, 260);
  };
  d.addEventListener("cancel", e => { e.preventDefault(); close(undefined); });
  d.addEventListener("click", e => { if (e.target === d) close(undefined); });
  d.querySelector("[data-close]").addEventListener("click", () => close(undefined));
  d.showModal();
  const first = d.querySelector("[autofocus], .d-body input:not([type=hidden]), .d-body select, .d-body textarea, .d-foot .btn.primary");
  (first || d.querySelector("[data-close]")).focus();
  return {el: d, body: d.querySelector(".d-body"), foot: d.querySelector(".d-foot"), close, result};
}

export function confirmDialog({title, body, confirm = "Confirm", danger = false, cancel = "Cancel"}) {
  const dlg = openDialog({title, body: html`<div class="ink-2" style="font-size:var(--fs-sm)">${body}</div>`,
    foot: html`<button class="btn ghost" data-no>${cancel}</button><button class="btn ${danger ? "danger solid" : "primary"}" data-yes>${confirm}</button>`});
  dlg.foot.querySelector("[data-no]").onclick = () => dlg.close(false);
  dlg.foot.querySelector("[data-yes]").onclick = () => dlg.close(true);
  dlg.foot.querySelector("[data-yes]").focus();
  return dlg.result.then(v => v === true);
}
