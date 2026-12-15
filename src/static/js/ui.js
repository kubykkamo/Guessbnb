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
// `wording` is handed in rather than written here, for the same reason nothing in this file imports a
// frame type: the module does not know which screen it is painting, and the two clocks are two
// different sentences — the round says "12.4 s remaining", the reveal says "in 12.4 s". Picking between
// them is the caller's call.
//
// Owning the WHOLE string is the fix for what this used to be: the markup kept a literal
// "remaining..." beside `#countdown` while this function wrote the single word "closed" into it, so an
// expired round displayed "closed remaining..." at 23px bold. A fixed label next to a changing value is
// the bug; one of them has to own the sentence, and a `<strong>` that only ever holds a duration cannot.
//
// `tick` receives a pre-formatted duration ("12.4 s", one decimal under 5 s so the last seconds do not
// appear to freeze) and `closed` is what the element says once the deadline has passed.
export function countdown(deadlineMs, element, { tick, closed }) {
  const remainingMs = deadlineMs - Date.now();
  const startedAt = performance.now();
  clearInterval(countdown._timer);

  const frame = () => {
    const leftMs = remainingMs - (performance.now() - startedAt);
    if (leftMs <= 0) {
      clearInterval(countdown._timer);
      element.textContent = closed;
      return;
    }
    element.textContent = tick(`${(leftMs / 1000).toFixed(leftMs < 5000 ? 1 : 0)} s`);
  };
  countdown._timer = setInterval(frame, 100);
  frame();
}

// The two sentences the global leaderboard says when it has nothing to show, in one place because the
// leaderboard is rendered TWICE — a `<table>` on the landing page (`landing.js`) and an `<ol>` on the
// results screen (`screens.js`), because that is what the two templates have room for. Same endpoint,
// same data, two shapes of markup: sharing the DOM builders would mean forcing one page's element type
// onto the other, so what is shared is the copy. Duplicated verbatim before this, which is how one of
// them gets reworded and the other does not.
export const BOARD_EMPTY = "No accounts yet — guests are never on the board.";
export const boardUnavailable = (message) => `Leaderboard unavailable: ${message}`;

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
