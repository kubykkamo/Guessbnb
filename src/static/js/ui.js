// Small DOM helpers, a banner, the event log, and the one clock the client trusts.
//
// Kept free of protocol knowledge on purpose: nothing in here imports a frame type, so a screen can
// be rendered in a test or a console by handing it a plain object.

import { brief } from "./ws.js";

export const $ = (id) => document.getElementById(id);

export function panel(name) {
  document.body.dataset.section = name;
  for (const section of document.querySelectorAll("[data-panel]")) {
    section.hidden = section.dataset.panel !== name;
  }
}

// Errors are text, in the page, and the socket stays open. That is a protocol property, not a
// style choice: every refusal in protocol.py is an `error` EVENT with the connection left alive, so
// a client that navigated or reloaded on one would throw away a seat it still holds. A spinner here
// would be worse — the roadmap names it as the one wrong answer (#L307).
export function banner(message) {
  const box = $("banner");
  box.textContent = message ?? "";
  box.hidden = !message;
}

export function logFrame(frame) {
  const list = $("frameLog");
  const row = document.createElement("li");
  row.textContent = `${String(frame.seq ?? 0).padStart(3, " ")}  ${frame.t}  ${brief(frame)}`;
  list.append(row);
  $("frameCount").textContent = String(list.children.length);
}

export const czk = (value) =>
  new Intl.NumberFormat("cs-CZ", { maximumFractionDigits: 0 }).format(value);

// The countdown reads REMAINING, never the deadline. `deadline_ms` is epoch ms on the SERVER's
// clock; subtracting it from Date.now() on a machine with skew would show a round as over before it
// began, and "the round ended and I never saw it" is the failure a client must not produce. The
// offset between the two clocks is measured once, at receipt, and from then on only elapsed time
// (monotonic, unaffected by the user's clock changing) is used.
export function countdown(deadlineMs, element, onDone) {
  const remainingMs = deadlineMs - Date.now();
  const startedAt = performance.now();
  clearInterval(countdown._timer);

  const tick = () => {
    const leftMs = remainingMs - (performance.now() - startedAt);
    if (leftMs <= 0) {
      clearInterval(countdown._timer);
      element.textContent = "closed";
      onDone?.();
      return;
    }
    element.textContent = `${(leftMs / 1000).toFixed(leftMs < 5000 ? 1 : 0)} s remaining...`;
  };
  countdown._timer = setInterval(tick, 100);
  tick();
}

export function facts(targetId, entries) {
  const list = $(targetId);
  list.replaceChildren();
  for (const [label, value] of entries) {
    if (value === null || value === undefined || value === "") continue;
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    dd.textContent = String(value);
    list.append(dt, dd);
  }
}
