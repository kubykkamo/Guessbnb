// The guess: a slider and a number field, one integer between them, sent with the round's token.
//
// Two faces for one value because the two input problems are different: dragging is how you dial in
// "somewhere around nine thousand" without looking at a keypad, and typing is how you enter 8940
// exactly. Keeping them in sync is the whole module; the wire is one command.

import { $, banner, czk } from "./ui.js";

// The slider's DEFAULT span, mirroring PRICE_BAND in src/config.py. It is a copy, and it is allowed
// to be stale, because it is not a validator: SubmitGuessPayload.price is `ge=1` with NO upper bound
// on purpose (a wildcard round #L157 may draw above the band), so this range only decides how far
// the thumb travels before somebody types. If the band moves, the worst case here is a slider that
// starts too narrow and stretches on the first bigger number. One /api/config endpoint would delete
// the copy — that is a backend addition, and inventing it client-side is not this file's call.
const SLIDER = { min: 500, max: 20000, step: 50 };

let socket = null;
let token = null;      // the round TOKEN from round_started, never round_no (#L7)
let sent = false;      // this round's guess has gone out — the double-tap guard
let pending = false;   // …and has not been answered yet, in either direction. See awaiting().

const price = () => Math.round(Number($("guessPrice").value) || 0);

function paint() {
  const value = price();
  $("rangeNote").textContent = value > Number($("guessRange").max)
    ? `${czk(value)} CZK is past the slider's usual end. The server accepts any whole number above ` +
      `zero, so the slider grew to fit it.`
    : `Drag or type. Listings are drawn between ${czk(SLIDER.min)} and ${czk(SLIDER.max)} CZK, ` +
      `but a guess may be any whole number above zero.`;
}

// Typing 45 000 must neither be refused nor clipped to the slider's end: the track grows to fit the
// number, because the number is the authoritative half of the pair.
function stretch() {
  const range = $("guessRange");
  const wanted = Math.max(SLIDER.max, price());
  if (Number(range.max) !== wanted) range.max = String(wanted);
}

function fromSlider() {
  $("guessPrice").value = $("guessRange").value;
  paint();
}

function fromNumber() {
  stretch();
  const range = $("guessRange");
  range.value = String(Math.min(Math.max(price(), Number(range.min)), Number(range.max)));
  paint();
}

function locked(isLocked) {
  for (const id of ["guessRange", "guessPrice", "submitGuess"]) $(id).disabled = isLocked;
  $("guessCard").classList.toggle("submitted", isLocked);
}

function submit() {
  if (sent) return;                       // one guess per round; a second send is a double-tap
  const value = price();
  if (!Number.isFinite(value) || value < 1) {
    banner("A guess is a whole number of CZK, at least 1.");
    return;
  }
  if (token === null) {
    banner("No round is open yet.");
    return;
  }
  try {
    socket.send("submit_guess", { round: token, price: value });
  } catch (error) {
    banner(error.message);                // socket not open: nothing was claimed, stay editable
    return;
  }
  sent = true;
  pending = true;
  locked(true);
  $("guessState").textContent = "sent — waiting for the rest of the room";
}

export function initGuess(theSocket) {
  socket = theSocket;
  const range = $("guessRange");
  range.min = String(SLIDER.min);
  range.max = String(SLIDER.max);
  range.step = String(SLIDER.step);
  range.value = String(SLIDER.min);       // overridable: the number field below decides on a new round
  $("guessPrice").min = "1";              // deliberately no max — see SLIDER above
  range.oninput = fromSlider;
  $("guessPrice").oninput = fromNumber;
  $("submitGuess").onclick = submit;
  $("guessPrice").addEventListener("keydown", (event) => { if (event.key === "Enter") submit(); });
  paint();
}

export function openRound(roundToken) {
  token = roundToken;
  sent = false;
  pending = false;
  locked(false);
  $("guessState").textContent = "";
  // The typed number deliberately SURVIVES into the new round — a player walking the same city
  // usually revises rather than starts from nothing — but the field is enabled again and the "sent"
  // state is gone, so nothing looks submitted that is not.
  paint();
}

export function markAcked() {
  pending = false;      // answered: `sent` stays true, so a second press is still a double-tap
  $("guessState").textContent = "accepted — waiting for the rest of the room";
}

/**
 * Is a guess in flight that no frame has answered yet?
 *
 * room.js asks this before it lets an `error` frame unlock the form. Without the question, every
 * refusal the room makes — a `NOT_HOST` from Start game, a too-early `restart_game` — was treated as a
 * refusal OF THE GUESS, so a guess the server had already accepted got unlocked with "you can try
 * again", inviting exactly the second guess `sent` exists to prevent. `sent` cannot answer this: it is
 * deliberately still true after an ack.
 */
export function awaiting() {
  return pending;
}

export function count(data) {
  // `of` is CONNECTED players, so this can fall while you wait; the round closes when it hits zero
  // waiting, not when the numbers here look complete.
  if (sent) $("guessState").textContent = `sent — ${data.n}/${data.of} in`;
}

export function refused(code) {
  if (!sent) return;
  // A refusal leaves the seat and the socket alone (every refusal in protocol.py is an event, not a
  // close), so the only correct reaction is to undo the optimistic lock and say why.
  sent = false;
  pending = false;
  locked(false);
  $("guessState").textContent = `refused (${code}) — you can try again`;
}
