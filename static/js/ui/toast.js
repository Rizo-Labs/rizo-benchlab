// Notifications: stacked, polite live region; errors are announced assertively.
import {html, el} from "../lib/dom.js";
import {icon} from "./icons.js";
let box;
export function toast(message, {kind = "ok", sub, action, timeout = 4500} = {}) {
  if (!box) { box = Object.assign(document.createElement("div"), {className: "toasts"}); box.setAttribute("aria-live", "polite"); document.body.appendChild(box); }
  const t = el(html`<div class="toast ${kind}" role="${kind === "error" ? "alert" : "status"}">${icon(kind === "error" ? "alert" : kind === "info" ? "info" : "check-circle")}
    <div><div>${message}</div>${sub ? html`<div class="t-sub">${sub}</div>` : ""}</div>
    <div class="t-act">${action ? html`<button class="btn sm ghost" data-act>${action.label}</button>` : ""}<button class="btn sm ghost icon" data-close aria-label="Dismiss">${icon("x")}</button></div></div>`);
  const close = () => { if (t.classList.contains("leaving")) return; t.classList.add("leaving"); setTimeout(() => t.remove(), 220); };
  t.querySelector("[data-close]").onclick = close;
  if (action) t.querySelector("[data-act]").onclick = () => { action.onClick(); close(); };
  box.appendChild(t);
  let timer = timeout ? setTimeout(close, timeout) : null;
  t.addEventListener("mouseenter", () => clearTimeout(timer));
  t.addEventListener("mouseleave", () => { if (timeout) timer = setTimeout(close, 2000); });
  return close;
}
