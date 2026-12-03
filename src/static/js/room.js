// The composition root: open one socket, hand the room's identity to the lobby, and move the page's
// `data-section` as the room's phase moves. No other file decides what is visible.
//
// Note what is NOT here: no client-side phase machine. The section shown is whatever the last event
// said, because state.py already owns the phases and a second copy in the browser is a second
// thing to be wrong — the same reason the seat list is replaced by lobby_updated rather than
// appended to optimistically.

import { RoomSocket, rememberYou } from "./ws.js";
import { $, banner, countdown, logFrame, panel } from "./ui.js";
import { initLobby } from "./lobby.js";
import * as guess from "./guess.js";
import { guessCount, renderResults, renderReveal, renderRound, showMap } from "./screens.js";

const params = new URLSearchParams(location.search);
const displayName = (params.get("name") ?? "player").slice(0, 24);
const joinCode = (params.get("code") ?? "").toUpperCase();

// "Solo" is not a mode the server knows. It is this page not waiting for anyone else: one seat is
// everyone the round was waiting for, so Start game works. See index.html for why that is a fact
// about the current guard list rather than a feature anyone specified.
const waitingForNobody = params.has("solo");

const opening = joinCode
  ? { t: "join_room", data: { code: joinCode, display_name: displayName } }
  : { t: "create_room", data: { display_name: displayName } };

let lobby = null;
let me = null;

const socket = new RoomSocket({
  onFrame: logFrame,

  onOpen: () => {
    banner("");
    socket.send(opening.t, opening.data);
  },

  onClose: (event) => {
    // Honest, and specific about what is missing. `resume` is F4; until it exists a reload cannot
    // rejoin a room that left LOBBY, so the client says so instead of reconnecting into a refusal.
    banner(`Connection closed${event.code ? ` (${event.code})` : ""}. Reloading this page will not ` +
           `put you back in — rejoining a running room is refused until F4's resume exists.`);
  },
});

socket
  .on("room_joined", (data) => {
    me = data.you;
    rememberYou(me.player_id, data.room_state.code);      // written today, read by F4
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
  })

  .on("player_joined", (data) => lobby.player(data))
  .on("player_left", (data) => lobby.drop(data.player_id))

  .on("lobby_updated", (data) => {
    lobby.seats(data.players);
    lobby.settings(data.settings);
  })

  .on("game_started", (data) => {
    $("roundNo").textContent = `${data.rounds_total} rounds · ${data.city}`;
  })

  .on("round_started", (data) => {
    // The token is kept only so a later guess can carry it back (#L7). It is not compared to
    // round_no here, because in this implementation the two never differ — see devlog 2026-12-03.
    // The token, not round_no, is what a guess has to carry back (#L7) — guess.js holds it and it
    // is the only place that number goes out.
    guess.openRound(data.round);
    $("roundNo").textContent = `Round ${data.round_no}/${data.rounds_total}`;
    renderRound(data);            // fill the DOM first…
    panel("round");               // …then make the panel visible…
    showMap();                    // …and only now build the map, which measures its container.
    countdown(data.deadline_ms, $("countdown"));
  })

  .on("guess_ack", () => { banner(""); guess.markAcked(); })
  .on("guess_count", (data) => { guessCount(data); guess.count(data); })

  .on("round_ended", (data) => {
    renderReveal(data);
    panel("reveal");
    // No countdown here, on purpose: RoundEndedPayload carries no deadline_ms, so the client cannot
    // know when the next round opens. The server arms one anyway (state.py #L90) and the phase moves
    // on its own — which is exactly the gap noted in ws.py's _wire: the frame says a round ended,
    // not which one or until when.
  })

  .on("game_finished", (data) => {
    renderResults(data);
    panel("results");
    $("roundNo").textContent = "game over";
  })

  .on("error", (data) => {
    banner(`${data.code}: ${data.message}`);
    guess.refused(data.code);
    // The socket is still open — every refusal in protocol.py is an event, not a close — so the seat
    // is intact and the only thing to undo is the optimistic button.
    if (document.body.dataset.section === "lobby") lobby.reopen();
  });

// A page opened without ?new= and without ?code= cannot know what to ask for; say so instead of
// silently creating a room nobody asked for.
if (!joinCode && !params.has("new")) {
  banner("Open this page from the landing screen — it needs a room code or a new-room request.");
  panel("lobby");
} else {
  lobby = initLobby(socket);
  guess.initGuess(socket);
  socket.open();
}
