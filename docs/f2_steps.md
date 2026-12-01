# F2 — transport and lobby, step by step

Broken out of [backend_roadmap.md](backend_roadmap.md) F2 (#L187–194). Written for
someone who has never driven a socket before, so each step introduces **exactly one
new idea** and ends with something you can check by eye.

Mandated files (#L189): `src/api/ws.py`, `src/game/bus.py`, `src/game/protocol.py`,
`tests/test_ws_lobby.py`.

**The game does not exist in F2.** `start_game`, `submit_guess`, `next_round` and
`resume` are not in the F2 command list (#L191). The actor loop with `loop.call_at`
and the deadline is **F3** (#L201). `ListingPublic` and `draw_listings` are F3.
Reconnect, grace period, host transfer and the room TTL are F4. If a step below
starts needing any of those, the step is too big.

---

## Part 0 — what a WebSocket actually is

HTTP is: ask → answer → connection finished. A WebSocket is one HTTP request that the
server answers with *"switching protocols"* instead of a body. After that the
connection **stops being HTTP** and becomes a two-way pipe of messages that stays open
until either side closes it. One socket = one client = one request that never ends.

Four consequences, all of them contradicting a REST habit:

1. **No status codes.** To say "room full" you *close the socket with a number*. That
   is why #L129 defines `4003 / 4004 / 4008` as close codes and not HTTP codes.
2. **The server speaks unasked.** `player_joined` arrives because someone else did
   something. Nobody requested it.
3. **A client can vanish silently.** `WebSocketDisconnect` is the only notice you get.
4. **Nothing decodes for you.** You send `str`, you receive `str`. JSON is entirely
   your business — which is why `protocol.py` is a separate file.

---

## Part 0b — the API you will type

Verified against what is installed here (starlette 1.10.0, fastapi 0.162.0):

| you want | call |
|---|---|
| take the upgrade | `await ws.accept()` |
| one message | `await ws.receive_text()` / `await ws.receive_json()` |
| one message back | `await ws.send_text(s)` / `await ws.send_json(obj)` |
| hang up, with a reason | `await ws.close(code=4004, reason="room full")` |
| notice the client left | `except WebSocketDisconnect:` — the instance carries `.code` and `.reason` |
| reach the app's stuff | `ws.app.state.rooms`, `ws.app.state.conn` — the lifespan in `main.py` fills both |

Two gotchas:

- `WebSocket` has **no `iterate_text()`** in this Starlette version and no `async for`.
  The loop is `while True: msg = await ws.receive_text()`, wrapped in
  `try/except WebSocketDisconnect`.
- An endpoint is `async def ws_endpoint(ws: WebSocket)` decorated with
  `@app.websocket("/ws")`. It is *not* a function returning a response.

---

## Step 0 — move the echo inside the app

The standalone server in `src/api/ws.py` (`websockets.serve` + `asyncio.run`) does two
things F2 cannot use:

- it is a **second server**, so it has no `app.state` and therefore cannot reach the
  room registry or the DB connection the lifespan already opened;
- `websockets` is in `requirements-dev.txt`, not `requirements.txt` — serving with it
  would mean promoting a dev dependency to runtime, which #L164 does not ask for.

Keep the code, change the host. `async for message in websocket` becomes
`while True: await ws.receive_text()`. Delete the `asyncio.run(main())` line before you
import this module anywhere — it would try to bind port 8000 at import time.

**New idea:** a FastAPI websocket endpoint is a *long-running request handler*, not a
route that returns something.

**Check:** `uvicorn src.api.main:app --reload`, then the browser console snippet in
Part T. **Done when:** the console echo works through the app, on the same server as
`/healthz`. **Commit:** `feat: F2/0 echo endpoint inside the app`

---

## Step 1 — `protocol.py`, with no socket anywhere

The envelope `{"t": str, "seq": int, "data": {...}}` (#L94). Pydantic discriminated
union on `t`. Inbound: `create_room`, `join_room`, `set_settings`, `leave_room`,
`close_room`. Outbound you need now: `room_joined`, `lobby_updated`, `player_joined`,
`player_left`, `room_closed`, `error`. Two functions: `decode(raw: str)` and
`encode(msg) -> str`. Every field gets `Field(..., ge=/le=/max_length=, description=)`
per #L248.

**New idea:** the wire models are **different types** from the dataclasses in
`state.py`. The mapping between them lives in `ws.py`, which is what keeps game logic
from ever seeing a socket (#L24). `state.py` does not import this file.

**Check:** a `test_protocol.py` that runs with no server up. **Done when:** garbage
input → `error`, unknown `t` → `error`, over-long `code` → `error`, and one clean
round-trip. **Commit:** `feat: F2/1 wire envelope`

---

## Step 2 — create and join, one client only

`create_room`: build a code from `ROOM_CODE_LENGTH` and `CODE_ALPHABET` (#L37), **retry
on collision**, make a `Room`, put it in `app.state.rooms`, seat a `Player`, reply
`room_joined`. `join_room`: look up by code, refuse unless `phase is LOBBY`, seat,
reply.

**New idea:** per-connection state. The socket *is* the session, so the task has to
remember which `player_id` it owns.

**Deliberately broken on purpose:** this step must not fan out. Two tabs, same code —
neither sees the other. If that fails, step 2 is correct; step 3 is the fix.

**Commit:** `feat: F2/2 create_room and join_room`

---

## Step 3 — the write side: one queue per connection — **DONE 2026-11-29**, devlog `2026-11-29-03`. Registry is flat, so `broadcast` is process-wide, and the newcomer also receives its own `player_joined` — both deferred on purpose, marked in `bus.py`'s docstring; they go together when registration becomes room-scoped. **SUPERSEDED 2026-11-30:** the deferral's premise was *"step 3's check needs exactly one room"*, and `close_room` expired it — `write()` obeys `room_closed` by hanging up, so a process-wide broadcast let one host disconnect every client in the process (measured, devlog `2026-11-30-01`). The registry is now `(room_code, player_id) -> queue` and both deferred halves went together, as this note predicted.

Keep a registry of `player_id -> asyncio.Queue` in `bus.py`, **not** in `Room`. After
`handle()` returns its list of events, `encode()` each one and `put_nowait` it onto the
queue of every seated player. The connection grows a **second task** whose whole job is:

```
while True: ws.send_text(await q.get())
```

**New idea, and it is the big one of the phase:** one loop cannot read and write at the
same time. One connection = **two tasks**. Inside the endpoint:
`await asyncio.gather(read(), write())` — and that is the only `gather` allowed, never
one across game logic (#L48).

**Done when:** tab A prints `player_joined` the moment tab B connects (acceptance
bullet 1). **Commit:** `feat: F2/3 fan-out bus`

---

## Step 4 — the read side: one queue for the room — **DONE 2026-11-29**, devlog `2026-11-29-04`. Proven against a real `uvicorn`, not `TestClient`: two nested `websocket_connect`
contexts run on **separate event loops**, and `put_nowait` on one loop cannot wake a waiter parked on another, so cross-socket fan-out reads as a hang there. Any F2 test that
asserts "A sees B" needs one loop: a real server, or `TestClient` with a single socket per test.

Until now the connection task called `room.handle()` itself. With two connections that
is two callers touching state, which breaks the one-task rule (#L48). Add a room
command queue and one task per room that drains it, calls `handle()`, and hands the
events to the fan-out from step 3.

**New idea:** `await q.get()` as a permanent wait, and the loop shape of #L52–61 —
copied **without** the `wait_for(timeout)` arm and without `DeadlineReached`. A lobby
has no clock. That arm is F3's whole contribution.

**Done when:** two tabs, host sends `set_settings`, both tabs update.
**Commit:** `feat: F2/4 one task per room`

---

## Step 5 — leaving, dying, close codes — **DONE 2026-11-30**, devlog `2026-11-30-01`. Two deviations recorded there. (1) The endpoint uses `asyncio.wait({read_task, write_task}, return_when=FIRST_COMPLETED)` + `task.result()`, not the `gather` below: `gather` waits for **both**, and a dead `read` left `write` parked on `queue.get()` holding a dead socket. #L48 bans gathering *across game logic*; these are still one connection's two halves. (2) `MAX_PLAYERS` counts *connected* players, not seats — with no TTL reaping until F4, counting seats made a churned room permanently unjoinable. The close-on-`room_closed` inside `write()` is also why the flat bus had to go: see step 3's superseded note.

`WebSocketDisconnect` in a `finally:` → set `connected = False`, **leave the player in
the roster** (#L73), broadcast `player_left`. Wire `leave_room` and `close_room`.
Refusals: room full → `await ws.close(code=4004, ...)` *before* seating anyone;
`MAX_PLAYERS` (#L40) finally gets a user.

**New idea:** `accept()` and `close()` are separate calls — you may accept a socket and
immediately close it with a reason, which is the only way to tell a client *why*.

**Done when:** closing a tab makes the other tab print `player_left` (acceptance
bullet 2). **Commit:** `feat: F2/5 disconnect and close codes`

---

## Step 6 — `test_ws_lobby.py` — **DONE 2026-12-01** (every bullet covered except the by-hand demo, bullet 6), devlog `2026-12-01-01`. Three things this step added that the plan did not foresee. (1) **Two fixtures, not one:** `TestClient` in-process (one socket at a time — two overlapping contexts do not just ignore each other, exiting the second tears the first down) and a real `uvicorn` subprocess for anything with concurrent sockets, which is what the "check fan-out by hand" advice below became. `soak.py` was cut on 29 Nov, so that fixture is now the only concurrent-test infrastructure the project has. (2) **The `4003` paradox is retired** by forcing `room.phase` from inside the test — `TestClient` shares the app object, so the guard is testable even though nothing can reach `ROUND_OPEN` through the wire yet. (3) **`4004` is untestable in-process**, because it counts *connected* players and every closed `TestClient` socket leaves a `connected=False` ghost.

Use Starlette's `TestClient`: `with client.websocket_connect("/ws") as ws:` gives
`send_json` / `receive_json` and needs no event-loop ceremony. (`httpx` is already a
runtime dependency.) Two things to know first:

- `receive_json()` **blocks**. A test asserting "A sees B join" needs a second thread or
  a real server. For F2 the honest answer is: check fan-out by hand with two tabs, which
  is exactly what the demo at #L193 is for. Real concurrent tests arrive in F4 with
  `resume` and `scripts/soak.py`.
- **The 4003 paradox.** #L194 wants "joining an already running room gets `4003`", but
  `start_game` is not an F2 command, so in F2 no room can leave `LOBBY` by itself. Either
  drive the room into `ROUND_OPEN` inside the test, or leave that guard proven at Room
  level until F3. Decide before writing the test, not during.

**Done when:** the four acceptance bullets at #L194 are each covered or explicitly
deferred in writing. **Commit:** `test: F2/6 lobby over the wire`

---

## Part T — how to poke it by hand

Browser, any page, F12 console. No tool to install:

```js
const ws = new WebSocket("ws://127.0.0.1:8000/ws");
ws.onmessage = e => console.log("got", e.data);
ws.onclose   = e => console.log("closed", e.code, e.reason);
ws.onopen    = () => ws.send(JSON.stringify({t: "create_room", seq: 0,
                                             data: {display_name: "me"}}));
```

Two tabs open at once is the lobby test. `websockets` in Python is for later phases.

---

## Traps, already on the register

1. **`price` leaks in F2, not F3.** No `round_started` is sent in a lobby, but
   `room_joined` carries a `room_state` snapshot (#L115). Build that by hand — a
   `vars(room)` ships `draw` and `listing`, prices included (`Q-005`).
2. **Start the `seq` counter now.** Nothing reads it until `resume` in F4, and F4's
   acceptance is "0 duplicate `seq`, 0 gaps" (#L214), which is only cheap if the
   counter exists from the first event.
3. **Room codes need collision handling**, which `CODE_ALPHABET` says nothing about
   (`Q-010`).
4. **`RoomSupervisor` was promised on `app.state` in F0** (#L166) and is not there. For
   F2 a plain dict plus explicit `close_room` is enough — say so in the docstring so it
   reads as a decision and not an oversight. Idle cleanup is F4.

---

## Rules for the whole phase

- One step = one new idea = one commit. Two new ideas means split the step.
- `print()` at the top of each task showing what it received. Socket bugs are ordering
  bugs, and printing is how you see ordering.
- Never `asyncio.gather` across game logic (#L48).
- Hand-build every outbound snapshot. Never `vars(room)`.
- `--reload` wipes in-memory rooms on every save. That is the durability rule (#L27)
  showing up in your dev loop, not a bug.

## F2 acceptance, verbatim from #L194

- [x] host sees `player_joined` — proven 2026-11-29 over two sockets: A received
      `player_joined guest` at `seq 4` without asking, same number on both sockets, room
      stream 1..4 with no gap and no duplicate
- [x] closing a connection yields `player_left` — proven 2026-11-30 against a live `uvicorn`: the
      peer received `player_left` at `seq 5` after the other socket closed, with the player still
      in the roster at `connected: false` (#L73). The same event arrives for a `leave_room`, whose
      own socket then closes `1000 'left room'`
- [x] `set_settings` from host changes city and rounds — `lobby_updated` seq 5 reached both
      sockets; the host's next change arrived as seq 6, so the stream stayed unbroken
- [x] `set_settings` from non-host … returns `error` without crashing the game — the guest got
      `error[NOT_HOST]` at `seq 0` on **their own socket only**, the host got nothing, and the
      room answered the next host command normally. **The `or from host in ROUND_OPEN` half is
      deferred with the 4003 paradox below**: no F2 command can leave `LOBBY`, so that half is
      proven at `Room` level (`_require_phase`) until F3 makes the phase reachable.
- [x] joining an already running room gets `4003` — `test_joining_a_running_room_is_refused_with_4003`:
      the phase is forced from inside the test, the socket is accepted and then hung up on with
      `4003 / "room already running"`, and the roster still holds only the host — refused **before**
      seating anyone, the same rule `4004` obeys
- [ ] demo: two clients see each other in the same lobby via room code — **owed by hand**, and only
      by hand: `test_two_lobbies_do_not_share_a_roster` and
      `test_closing_a_connection_announces_player_left` prove the server agreed with itself, which
      is not the same claim as a person watching two lobbies agree. Part T has the console snippet;
      start the server without `--reload`, two tabs, one room code
