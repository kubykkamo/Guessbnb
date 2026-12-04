// The landing screen's script, loaded by index.html. Out of the HTML because the page is served like
// every other screen now: main.py mounts src/templates at "/" and src/static at "/static", so a copy
// of this screen that opens off disk buys nothing any more — and a module could not load off `file://`
// anyway, which is the honest end of the "self-contained landing page" idea rather than a regression.
//
// It still sends nothing. Both buttons hand off by URL, because opening a socket here just to
// `create_room` and then hang up would seat a player and leave a ghost — and since F4 a ghost is not
// free: it holds its seat, holds a score, and holds the room alive through a whole grace window
// (config.ROOM_GRACE_SECONDS). The socket that does the real work belongs to room.js.
//
// One line here belongs to F4 and to nothing else: a deliberate visit CLEARS the stored seat, in `go`
// below. sessionStorage outlives the game, so without that the "Create room" button ten minutes after
// a game would `resume` into the OLD room — a `new=1` URL carries no code for room.js to compare, and
// it reads any stored seat as "this browser was already seated here". The rule the two screens share:
// ARRIVING here means a new seat, RELOADING the room page means the same seat.

import { forgetYou } from "./ws.js";

const $ = (id) => document.getElementById(id);
const show = (message) => { $("error").textContent = message; $("error").hidden = !message; };

// The notice ships VISIBLE in the markup and this line is the only thing that hides it, which is the
// inversion that keeps the page truthful: if this line ran, the script was served, so the buttons
// work and there is nothing to warn about. If /static is missing, or the page was opened from disk,
// the script never runs and the reader is still told. A page that looks alive and does nothing is the
// one wrong answer the roadmap names (#L307), and a warning that only appears when JavaScript works
// would be exactly that.
$("offline").hidden = true;

// display_name is min_length=1 on the wire, so asking once here beats prompting on both buttons.
// 24 is that same payload's max_length.
const displayName = () => {
  const name = $("name").value.trim();
  if (!name) { show("Pick a name first — the server requires one."); $("name").focus(); return null; }
  if (name.length > 24) { show("24 characters at most."); return null; }
  show("");
  return name;
};

const go = (query) => { forgetYou(); location.href = `/room.html?${query}`; };

$("create").onclick = () => { const name = displayName(); if (name) go(`new=1&name=${encodeURIComponent(name)}`); };
$("solo").onclick   = () => { const name = displayName(); if (name) go(`new=1&solo=1&name=${encodeURIComponent(name)}`); };

$("join").onclick = () => {
  const name = displayName();
  const code = $("code").value.trim().toUpperCase();
  if (!name) return;
  // This is a SHAPE check only, and deliberately looser than the server's: `JoinRoomPayload.code` is
  // exactly ROOM_CODE_LENGTH (6), so anything else the player types is answered by `protocol.py` with
  // BAD_MESSAGE before it ever reaches a room, and a code that does not exist answers `NO_ROOM` —
  // both with the socket left open, so the field can simply be corrected and retried.
  if (!/^[A-Z0-9]{4,8}$/.test(code)) { show("A room code is 4–8 letters or digits."); return; }
  go(`code=${code}&name=${encodeURIComponent(name)}`);
};

for (const id of ["code", "name"]) {
  $(id).addEventListener("keydown", (event) => { if (event.key === "Enter") $("join").click(); });
}
