// The composition root: open one socket, hand the room's identity to the lobby, and move the page's
// `data-section` as the room's phase moves. No other file decides what is visible.
//
// Note what is NOT here: no client-side phase machine. The section shown is whatever the last event
// said, because state.py already owns the phases and a second copy in the browser is a second
// thing to be wrong — the same reason the seat list is replaced by lobby_updated rather than
// appended to optimistically.

import { RoomSocket, forgetYou, globalLeaderboard, readToken, readYou, rememberYou } from "./ws.js";
import { $, banner, countdown, logFrame, panel } from "./ui.js";
import { initLobby } from "./lobby.js";
import * as guess from "./guess.js";
import { guessCount, leaderboardUnavailable, renderLeaderboard, renderResults, renderReveal,
         renderRound, showMap } from "./screens.js";

const params = new URLSearchParams(location.search);
const displayName = (params.get("name") ?? "player").slice(0, 24);
const joinCode = (params.get("code") ?? "").toUpperCase();

// "Solo" is not a mode the server knows. It is this page not waiting for anyone else: one seat is
// everyone the round was waiting for, so Start game works. See index.html for why that is a fact
// about the current guard list rather than a feature anyone specified.
const waitingForNobody = params.has("solo");

// F6: whatever token this browser holds rides along, and `null` is a guest seat. The room is told only
// the resulting integer (ws.py resolves the token), so this is the whole of the client's auth surface.
const opening = joinCode
  ? { t: "join_room", data: { code: joinCode, display_name: displayName, token: readToken() } }
  : { t: "create_room", data: { display_name: displayName, token: readToken() } };

// F4's rejoin, and the reason this page can be reloaded at all. A reload keeps the query string and
// loses the socket, and `join_room` into a room that already left LOBBY is refused with 4003 — so a
// browser that was seated here before asks for THAT seat instead of a new one.
//
// Which stored seat counts as "here": if the URL names a code it must be the same code the seat was
// handed, so a tab pointed at ABC123 cannot resume a seat in XYZ789. A `new=1` URL is looser because
// it is the URL a created room keeps across a reload, and what makes that safe is landing.js clearing
// the seat on every deliberate visit — arrive from the landing page and it is a new seat, reload the
// room and it is the same one.
//
// `let`, because the server may refuse it and this file then falls back (see the `error` handler).
let resuming = null;
const saved = readYou();
if (saved && (!joinCode || saved.code === joinCode)) {
  resuming = { t: "resume", data: { player_id: saved.playerId } };
}

let lobby = null;
let me = null;

const socket = new RoomSocket({
  onFrame: logFrame,

  onOpen: () => {
    banner("");
    const first = resuming ?? opening;
    socket.send(first.t, first.data);
  },

  onClose: (event) => {
    // Honest, and specific about the limit. F4 gave the seat a way back — reload and this page
    // `resume`s — but only while the room is still being kept, which is a grace window that starts
    // when the last connected player went away (config.ROOM_GRACE_SECONDS; deliberately not quoted
    // here, because a second copy of that number on the client is how it stops being true — the same
    // trap guess.js documents for the slider's band).
    banner(`Connection closed${event.code ? ` (${event.code})` : ""}. Reloading this page rejoins ` +
           `the seat you had here while the room is still up — it is cleaned up a minute or two ` +
           `after the last player in it went away. If it is gone, the rejoin is refused and the ` +
           `landing page starts a fresh room.`);
  },
});

socket
  .on("room_joined", (data) => {
    me = data.you;
    $("lost").hidden = true;
    rememberYou(me.player_id, data.room_state.code);      // the seat a later reload will `resume`
    $("roomCode").textContent = data.room_state.code;
    $("lobbyCode").textContent = data.room_state.code;
    $("whoami").textContent = `${me.display_name} · ${me.role}`;
    lobby.identity(me.player_id);
    lobby.seats(data.room_state.players);
    // Two shapes for the same two values, because _snapshot and LobbyUpdatedPayload were written
    // separately: room_state carries city/rounds FLAT, lobby_updated nests them under `settings`.
    // Reading data.room_state.settings here — which is the obvious guess — silently yields
    // undefined, and the joiner then sees the form's defaults (Prague, 5) instead of the room's real
    // settings until the next lobby_updated. Caught by checking every read path against a real frame.
    lobby.settings({ city: data.room_state.city, rounds: data.room_state.rounds });
    panel("lobby");
    if (waitingForNobody) $("waiting").textContent = "Solo game — press Start game.";
    // Nothing here knows about rejoining, and that is the point. A `resume` that lands in a room past
    // LOBBY is followed, on the same socket, by the frame that describes the phase it found — a
    // `round_started` for a round in progress, a `game_finished` for a finished game (ws.py
    // `_rehydrate`) — and the handlers below paint it and move the panel. An earlier version of this
    // handler explained the gap in a stub instead, because the snapshot could not say WHICH flat was
    // being priced; that gap is closed, so the sentence about it went too.
  })

  .on("player_joined", (data) => lobby.player(data))
  .on("player_left", (data) => lobby.drop(data.player_id))

  .on("lobby_updated", (data) => {
    lobby.seats(data.players);
    lobby.settings(data.settings);
    // Back to the lobby only from the results screen, which is what `restart_game` answers with. Any
    // other lobby_updated (a rejoin mid-round broadcasts one) must not yank a player out of a round.
    if (document.body.dataset.section === "results") {
      $("playAgain").disabled = false;
      $("playAgainState").textContent = "back in the lobby";
      lobby.reopen();
      panel("lobby");
    }
  })

  .on("game_started", (data) => {
    $("roundNo").textContent = `${data.rounds_total} rounds · ${data.city}`;
  })

  .on("round_started", (data) => {
    // `data.round` is the round TOKEN, not the round number, and it is the only thing a guess may carry
    // back (#L7): `state.py` throws away any guess whose token is not the live one, which is what stops a
    // guess typed during round 1 landing in round 2 after a slow socket. guess.js holds it and is the
    // only place the number goes out again — which is why it is passed to openRound and not stored here.
    guess.openRound(data.round);
    $("roundNo").textContent = `Round ${data.round_no}/${data.rounds_total}`;
    renderRound(data);            // fill the DOM first…
    panel("round");               // …then make the panel visible…
    showMap();                    // …and only now build the map, which measures its container.
    countdown(data.deadline_ms, $("countdown"),
              { tick: (seconds) => `${seconds} remaining`, closed: "round closed" });
  })

  .on("guess_ack", () => { banner(""); guess.markAcked(); })
  .on("guess_count", (data) => { guessCount(data); guess.count(data); })

  .on("round_ended", (data) => {
    // The reveal's countdown runs INSIDE renderReveal (screens.js), which reads `deadline_ms` off this
    // very frame and hands it to ui.js's countdown with the reveal's own wording. It is not done here
    // because this file does not paint card contents — see the split at the top of screens.js.
    renderReveal(data);
    panel("reveal");
  })

  .on("game_finished", (data) => {
    renderResults(data);
    panel("results");
    $("roundNo").textContent = "game over";
    // Async on purpose: these standings arrived on the socket and are already painted, so a slow or
    // dead /api/leaderboard must not hold the results screen behind it.
    globalLeaderboard().then(renderLeaderboard).catch((error) => leaderboardUnavailable(error.message));
  })

  .on("error", (data) => {
    if (resuming && data.code === "NOT_SEATED") {
      // The seat is gone — the room was reaped after its grace, or sessionStorage is a week old and
      // points at a room nobody has seen since. This is the one refusal the page can settle by
      // itself: forget the seat and ask for what the URL actually asked for, which is what the player
      // pressed. The banner is cleared rather than left standing, because a refusal the client has
      // already acted on is not news to anybody — the frame stays in the event log regardless, since
      // every frame is logged on arrival. And the socket is still open, which is what makes the
      // fallback possible at all: every refusal in protocol.py is an event, not a close.
      resuming = null;
      forgetYou();
      banner("");
      socket.send(opening.t, opening.data);
      return;
    }

    // A join this page was asked for, refused because the room does not exist: this page is about a
    // room nobody is in, so say so where the player typed the code. `replace`, so Back does not walk
    // forward into the same refusal. The landing page refills the boxes from `missing=`.
    if (me === null && joinCode && !resuming && data.code === "NO_ROOM") {
      location.replace(`/?missing=${joinCode}&name=${encodeURIComponent(displayName)}`);
      return;
    }

    banner(`${data.code}: ${data.message}`);
    $("lost").hidden = me !== null;          // refused before seating: there is no room to be in
    // Only a guess still in flight is unlocked by a refusal. This ran unconditionally before, so any
    // unrelated `NOT_HOST` — Start game pressed by a guest, a restart_game that was too early — unlocked
    // a guess the server had ALREADY accepted and said "you can try again", which is an invitation to
    // send the one second guess the client-side guard exists to stop.
    if (guess.awaiting()) guess.refused(data.code);
    // The socket is still open — every refusal in protocol.py is an event, not a close — so the seat
    // is intact and the only thing to undo is the optimistic button.
    if (document.body.dataset.section === "lobby") lobby.reopen();
    if (document.body.dataset.section === "results") $("playAgain").disabled = false;
  });

// A page opened without ?new= and without ?code= cannot know what to ask for; say so instead of
// silently creating a room nobody asked for.
if (!joinCode && !params.has("new")) {
  // Say it and stop. This branch used to call `panel("lobby")` as well, which revealed a fully armed
  // lobby — city dropdown, Copy, Save, Start game — on a page that never opens a socket, so every
  // button answered "cannot send start_game: socket is absent". That is the fake affordance this
  // project calls the one wrong answer three times over (app.css on `.stub`, index.html, ui.js on
  // `banner`), and the `connecting` stub in room.html is the honest version of the same moment: this
  // page has no room to show, so it shows a sentence instead of a room.
  banner("Open this page from the landing screen — it needs a room code or a new-room request.");
} else {
  lobby = initLobby(socket);
  guess.initGuess(socket);

  // F5's "Play again". Optimistic like Start game: the server owns the phase, and a refusal that
  // arrives because the game is not over yet lands in the banner with the button back.
  $("playAgain").onclick = () => {
    $("playAgain").disabled = true;
    $("playAgainState").textContent = "returning to the lobby…";
    try {
      socket.send("restart_game");
    } catch (error) {
      $("playAgain").disabled = false;
      $("playAgainState").textContent = "";
      banner(error.message);
    }
  };

  socket.open();
}
