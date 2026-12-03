// The wire, and nothing else. One socket, one room, one page — see room.html's header for why the
// page may not be replaced mid-game.
//
// Envelope is {"t", "seq", "data"} (#L94). Outbound `seq` is 0 and ignored: the counter is
// outbound-only and minted per ROOM by _next_seq, so a client that numbered its own commands would
// be inventing a protocol field. Inbound `seq` is the room's monotonic event number and is the thing
// the event log shows — it is what makes "did I see that frame" answerable instead of arguable.

export class RoomSocket {
  constructor({ onFrame, onOpen, onClose }) {
    this.onFrame = onFrame;
    this.onOpen = onOpen ?? (() => {});
    this.onClose = onClose ?? (() => {});
    this.handlers = new Map();       // event type -> fn(data, frame)
    this.ws = null;
  }

  on(type, handler) {
    this.handlers.set(type, handler);
    return this;
  }

  open() {
    // Same origin, so no URL to configure and no CORS to get wrong: the app serves the pages, the
    // assets and /ws from one port.
    const url = `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`;
    this.ws = new WebSocket(url);
    this.ws.addEventListener("open", () => this.onOpen());
    this.ws.addEventListener("close", (event) => this.onClose(event));
    this.ws.addEventListener("error", () => this.onClose({ reason: "error", code: null }));
    this.ws.addEventListener("message", (event) => {
      let frame;
      try {
        frame = JSON.parse(event.data);
      } catch {
        return;                     // not JSON, so not ours; the server never sends anything else
      }
      this.onFrame?.(frame);
      const handler = this.handlers.get(frame.t);
      if (handler) handler(frame.data ?? {}, frame);
    });
    return this;
  }

  send(t, data = {}) {
    if (this.ws?.readyState !== WebSocket.OPEN) {
      // Loud, because the quiet alternative is a button that appears to do nothing.
      throw new Error(`cannot send ${t}: socket is ${this.ws?.readyState ?? "absent"}`);
    }
    this.ws.send(JSON.stringify({ t, seq: 0, data }));
  }

  close() { this.ws?.close(); }
}

// One line per event, for the log panel — the client's twin of the seq column play_demo.py prints.
// `listing` prints its KEY COUNT, not its values: seeing the keys is how you notice a price in
// there, and printing the values would be the leak this is checking for.
export function brief(frame) {
  const data = frame.data ?? {};
  switch (frame.t) {
    case "room_joined":     return `room ${data.room_state?.code} · you are ${data.you?.role}`;
    case "player_joined":
    case "player_left":     return String(data.display_name ?? data.player_id ?? "");
    case "lobby_updated":   return `${data.players?.length ?? "?"} seated · ${JSON.stringify(data.settings)}`;
    case "game_started":    return `${data.rounds_total} rounds in ${data.city}`;
    case "round_started":   return `round ${data.round_no}/${data.rounds_total} token ${data.round} · ` +
                                  `${data.listing?.name} [${Object.keys(data.listing ?? {}).length} keys]`;
    case "guess_ack":       return `round ${data.round_no} accepted`;
    case "guess_count":     return `${data.n}/${data.of} in — values not sent`;
    case "round_ended":     return `answer ${data.actual_price} · ` +
                                  (data.results ?? []).map((r) => `${r.display_name} +${r.points}`).join(", ");
    case "game_finished":   return (data.standings ?? []).map((s) => `${s.display_name} ${s.score}`).join(" | ") +
                                  ` · persisted=${data.persisted}`;
    case "error":           return `${data.code}: ${data.message}`;
    default:                return JSON.stringify(data).slice(0, 120);
  }
}

// The city list comes from the server rather than from a literal in this file: main.py's
// /api/cities is the same list `select_game_listings` will accept, and a hardcoded copy is how a
// lobby offers a city that then refuses the game.
export async function knownCities(fetchImpl = fetch) {
  const response = await fetchImpl("/api/cities");
  if (!response.ok) throw new Error(`/api/cities answered ${response.status}`);
  return (await response.json()).cities ?? [];
}

// F4 groundwork, and deliberately half a mechanism: the id is WRITTEN here and read nowhere, because
// `resume` is NOT_YET and writing the reader before the command exists would invent an API. When F4
// lands, the rejoin is `resume { player_id }` with this value, and the alternative it replaces is a
// reload that locks a player out of their own game (roadmap #L307). Nothing sensitive: a seat id and
// a room code, both already on screen.
export function rememberYou(playerId, code) {
  try { sessionStorage.setItem("guessbnb.you", JSON.stringify({ playerId, code })); } catch { /* private mode */ }
}
