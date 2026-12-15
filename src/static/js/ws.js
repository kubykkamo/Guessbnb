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

}

// One line per event, for the log panel — the client's twin of the seq column play_demo.py prints.
// `listing` prints its KEY COUNT, not its values: seeing the keys is how you notice a price in
// there, and printing the values would be the leak this is checking for.
export function brief(frame) {
  const data = frame.data ?? {};
  switch (frame.t) {
    case "room_joined":     return `room ${data.room_state?.code} · you are ${data.you?.role}`;
    case "player_joined":
    case "player_left":
    case "player_reconnected":
                           return String(data.display_name ?? data.player_id ?? "");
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

// F5's second read. Fails soft by contract: a player who finished a game should still see their own
// standings if the board is unreachable, so the caller renders the error into the list, not the page.
export async function globalLeaderboard(limit = 10, fetchImpl = fetch) {
  const response = await fetchImpl(`/api/leaderboard?limit=${limit}`);
  if (!response.ok) throw new Error(`/api/leaderboard answered ${response.status}`);
  return (await response.json()).leaderboard ?? [];
}

// F6's account, kept across tabs — `{ token, username }`, and absent means guest. localStorage rather
// than sessionStorage because "log in once, open a second tab, still counted" is the point of an account.
const ACCOUNT_KEY = "guessbnb.account";

export function readAccount() {
  try {
    return JSON.parse(localStorage.getItem(ACCOUNT_KEY)) ?? null;
  } catch {
    return null;                              // a hand-edited value is no account
  }
}

export function saveAccount(session) { localStorage.setItem(ACCOUNT_KEY, JSON.stringify(session)); }
export function clearAccount() { localStorage.removeItem(ACCOUNT_KEY); }
export function readToken() { return readAccount()?.token ?? null; }

// /api/login and /api/register, which answer with our own HS256 token.
//
// What a failure says. A rejected body is 422 with `detail` as a LIST of pydantic problems — machine
// readable, and no sentence a player can act on, so a six-character password used to print
// "/api/login answered 422" at someone who had done nothing wrong but type too briefly. The limits come
// out of `ctx`, which is what the server just reported, rather than being copied into this file and left
// to drift from `src/config.py`. A string `detail` is already a sentence written for a human
// (`401 "Wrong username or password."`, `409 "That username is taken."`) and is shown exactly as it
// arrived — which also keeps the login answer deliberately vague, as the endpoint intends.
//
// Exported because there is no JS test runner: `node -e "import(...)"` can print every branch of this
// wording, which is the only way to check a sentence without opening a browser.
const FIELD_NAMES = { username: "username", password: "password" };

export function authProblem(detail, status) {
  if (typeof detail === "string" && detail.trim()) return detail.trim();

  if (Array.isArray(detail)) {
    const problem = detail.find((p) => Array.isArray(p?.loc) && p.loc.length > 1) ?? detail[0] ?? {};
    const field = FIELD_NAMES[problem?.loc?.[1]] ?? null;
    const limit = problem?.ctx ?? {};
    if (problem?.type === "missing") return "Both a username and a password, please.";
    if (field === "password") {
      if (limit.min_length) return `That password is too short — it needs at least ${limit.min_length} characters.`;
      if (limit.max_length) return `That password is too long — ${limit.max_length} characters at most.`;
      return "That password doesn't look right. Try a different one.";
    }
    if (field === "username") {
      if (limit.max_length) return `Usernames are at most ${limit.max_length} characters — pick a shorter one.`;
      return "Pick a username first.";
    }
    return "That didn't look right. Check the username and password and try again.";
  }

  // No usable detail: a 500 is the server's problem, anything else is nobody's fault worth naming.
  // The status stays out of the player's way either way; `guess.js`'s log is where a code belongs.
  if (status >= 500) return "The server couldn't take that. Try again in a moment.";
  return "The server didn't accept that. Try again.";
}

export async function signIn(path, body, fetchImpl = fetch) {
  let response;
  try {
    response = await fetchImpl(path, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
  } catch {
    // fetch rejects rather than resolving: "Failed to fetch" in Chrome, "Load failed" in Safari, and
    // the player has no way to know from either that the answer is `uvicorn src.api.main:app`.
    throw new Error("Can't reach the server. Is it running on this port?");
  }
  if (!response.ok) {
    throw new Error(authProblem((await response.json().catch(() => ({})))?.detail, response.status));
  }
  return response.json();
}

// The seat this browser was handed, kept for F4's `resume`. Written on every `room_joined` and read
// when a socket opens, which is what turns a reload from "you are locked out of your own game"
// (roadmap #L307) into a rejoin of the seat you already had.
//
// The key lives here and nowhere else, because three files would otherwise have to agree on a string
// — landing.js clears it, room.js reads it, this file writes it.
//
// It is a session and not a preference: `sessionStorage` survives a reload and dies with the tab, so
// closing the tab is a goodbye and reloading is not. Nothing sensitive in it — a seat id and a room
// code, both already on screen — but since F4 a seat id is what a `resume` is accepted on, so it is a
// bearer value: whoever holds it can sit in that seat. `ResumePayload.token` exists and is NOT compared
// against the seat, so there is no second factor to hold. Said here rather than left as a ticket id
// because it is the one security property of the client that a reader cannot check from the code they
// are looking at — the matching note is in README under "Limitations".

const YOU_KEY = "guessbnb.you";

export function rememberYou(playerId, code) {
  try { sessionStorage.setItem(YOU_KEY, JSON.stringify({ playerId, code })); } catch { /* private mode */ }
}

export function readYou() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(YOU_KEY) ?? "null");
    return saved?.playerId ? saved : null;
  } catch {
    return null;              // private mode, or a value another tab half-wrote
  }
}

// A deliberate visit to the landing page means a NEW seat, and this is the only thing that makes
// that true: sessionStorage outlives the game, so without it "Create room" ten minutes after a game
// would `resume` back into the old room instead of making a new one.
export function forgetYou() {
  try { sessionStorage.removeItem(YOU_KEY); } catch { /* private mode */ }
}
