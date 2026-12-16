# Guessbnb — Backend Roadmap

The journey from the current state (data layer + ETL only) to a running event-driven WebSocket backend. The phases are sequential, and each ends with something runnable and demonstrable. **Scope revised 2026-11-29 against `Guessbnb.docx` — see the *Scope cuts* section at the end of this file. Removals are annotated where they stand instead of being deleted, and nothing was inserted above that section, because this file is cited by line number from `src/game/protocol.py`, `src/api/ws.py` and the `#L` citations throughout the code.** **Revised again 2026-12-08 — the *Own login* section replaces Auth0 with accounts of our own making. Same discipline: every line it supersedes is annotated where it stands, and nothing was inserted above the sections that predate it.** **2026-12-15: read the FINAL section, *What has changed since these cards were written*, before quoting any line above it against the shipped tree — several statements here predate the finished app, and the file is deliberately not edited in place because line numbers are load-bearing.**

Context: the requirements are the course brief, which is not published in this repository — README's *What the assignment asked for* summarises it, and every `Guessbnb.docx` citation below quotes the document as it was read while this file was being written. Architecture is in `Component.drawio` and `Sequential.drawio` (both diagrams have the raw Mermaid source embedded in the `mermaidData` attribute), alongside `UseCase.drawio` for roles and `Informational.drawio` for screens.

## Current State

The repository only contains the data layer and ETL:

- `src/models/` — pydantic v2 models `Listing`, `Photo`, `User`
- `src/repositories/` — raw async SQL over `aiosqlite`, module-level functions without classes
- `scraper.py` — sync ETL that deliberately bypasses the repository

Missing: entry point, web layer, WebSocket layer, tests, Dockerfile. The live DB has 2,000 listings across four cities and 12,777 photos.

The target architecture isn't a new design — `Component.drawio` maps it out: **FastAPI + WebSocket Manager with in-memory state, SQLite (aiosqlite/WAL), Auth0, Cloudflare R2, all in a single Docker container.** This roadmap just breaks it down into actionable phases.

## Decisions

| Area | Decision | Why |
|---|---|---|
| Scaling | Single process, in-memory room state. No Redis or broker. | `Component.drawio` maps the WS manager inside a single container. |
| | `Bus` abstraction (protocol), no direct calls. | Future switch to Redis pub/sub won't touch game logic. |
| | `uvicorn --workers 1` | More workers = more copies of the room registry = split games. |
| Game loop | Real-time, the server is the single clock. Round ends = all connected players guessed OR timer. | `Guessbnb.docx`: "system detects unexpected disconnects and prevents the game from freezing". |
| Durability | The game lives in RAM, a restart is allowed to kill it. Only the result is saved to `users.global_score`. | `src/models/__init__.py`: "The game itself lives only in RAM." |
| Scoring | `points = round(100 * exp(-2.3 * |guess-real| / real))` | See [Deviation from specs](#deviation-from-specs). |
| Map | `latitude`/`longitude` rounded to 3 decimal places (~100 m), `neighbourhood` is sent. | Exact fix is a price hint that local players could exploit. |
| Solo | Solo = a room where the host is the only player. No bots. | "Everyone submitted" simply narrows down to "you submitted", using the exact same state machine. |
| Auth | ~~`DEV_AUTH` stub first, verifying Auth0 signature later.~~ **Amended 2026-12-08 → *Own login*: `DEV_AUTH` stays as the dev/test toggle, and the signature it defers to is now our own HS256 one. No external provider.** | The original reason — "an Auth0 tenant blocks every phase" — is the reason this amendment deletes: from 8 Dec there is no tenant to wait on. The toggle still earns its keep by being the only way a test can be somebody. |
| Tests | pytest from phase 1, priority is the game actor without a socket and without real clocks. | Race conditions can't be verified manually. |

Constants go to `src/config.py`:

```python
ROOM_CODE_LENGTH = 6      # wireframes show 5, RoomCode in ERD says 6 → 6, a constant is one line
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # excluding I, O, 0, 1
ROUNDS_RANGE = (3, 10)    # wireframe range, default 5 according to Sequential.drawio
MAX_PLAYERS = 10          # Connected players (3 / 10) from wireframes
ROUND_SECONDS = 30        # loop in Sequential.drawio
REVEAL_SECONDS = 8        # mock says "Next round in 5...", keeping 8s for reading
PRICE_BAND = (500, 20_000)
```

## Core: message-based actor

**One `asyncio.Task` per room, one `asyncio.Queue` for commands, the task is the only entity touching the state.** No locks, no shared mutable state, no `asyncio.gather` across game logic.

Most importantly: **the deadline is a message in the queue, not a callback.**

```python
while True:
    timeout = room.deadline - self.clock.now() if room.deadline else None
    try:
        cmd = await asyncio.wait_for(self.queue.get(), timeout)
    except TimeoutError:
        cmd = DeadlineReached(token=room.round_token)   # same path as a submitted guess
    events = await room.handle(cmd)
    await self.emit(events)
```

`handle()` is a pure function `Command -> list[Event]` that validates `room.phase` and `round_token` before computing anything. A round cannot be evaluated twice because a single task evaluates it, one message at a time. The side effect is the most useful part of this entire construct: game logic can be driven by direct `room.handle(cmd)` calls injecting a `FakeClock` — without sockets, without a DB, and without waiting 30 seconds.

The second fail-safe is `round_token`: each `round_started` gets a token, carried by both timers and guesses. A guess or timer carrying an old round's token is discarded, even if it arrives a millisecond after a state switch.

### Races it prevents

| Race | Prevention |
|---|---|
| Timer vs. late guess | Both are messages in the same queue, `handle()` checks `phase` and `round_token`. |
| Guess for an already finished round | `error: STALE_ROUND`, state doesn't change. |
| Disconnect mid-round | `PeerLeft` marks `connected=False` and **leaves the player in the roster** — score and previous guesses remain. The round only waits for connected players. Cleanup happens after a grace period or game end. |
| Reconnect | **Event replay CUT 2026-11-29.** `Guessbnb.docx` asks only that a disconnect not freeze the room — *"Systém detekuje nečekané odpojení hráče a zabrání zamrznutí hry pro ostatní"* — which is about the other players, and never says a lost player comes back. What stays: `resume` reattaches the seat and answers with a full `room_state` snapshot — the fallback this very row described, and `_snapshot()` is already written. The `deque(maxlen=200)` + `last_seq` gap detection is purely additive later. |
| Empty room leaking forever | `RoomSupervisor` kills actors without players after a TTL and on `close_room`. **Owned by F4** — it was promised on `app.state` back in F0 and never landed; F6 also needs it, because `SIGTERM` has to reach every room. |
| Double `start_game` | Transition is state-conditional → `error: INVALID_STATE`. |
| Host leaves mid-game | **CUT 2026-11-29 — host transfer is not in `Guessbnb.docx`.** What the document does require is only that a disconnect must not freeze the room, and that already holds: `_waiting()` waits on connected players, and `REVEALING` closes itself on the timer (#L90) so no host is needed to advance. A hostless room answers `NOT_HOST` to host commands and plays on. |

### Room states

```text
LOBBY ──start_game──> STARTING ──> ROUND_OPEN ──all guesses / timer──> REVEALING
  ^                                                                        |
  |                     round < rounds_total                               |
  └──────────── restart_game <── GAME_OVER <── FINISHING <────────────────┤
                                        ^                                 |
                                        └──── last round ─────────────────┘
```

`start_game` and `set_settings` are only available in `LOBBY` and only for the host. `submit_guess` only in `ROUND_OPEN`. `REVEALING` closes itself after `REVEAL_SECONDS`, so the game doesn't get stuck waiting for the host; `next_round` shortens it on demand. Both `start_game` and `restart_game` work even for a single-player room — that's the entire solo mode.

## Protocol

Envelope: `{"t": "<type>", "seq": <int>, "data": {...}}`. Pydantic discriminated union on `t`, each field with `Field(..., ge=/le=/max_length=, description=)` like the rest of the project. `seq` is a monotonic room event number, used for `resume`. Wire times are epoch ms integers, not ISO strings — so the frontend doesn't have to parse SQLite's `strftime` format.

### Commands client → server

| `t` | Payload | Auth / state |
|---|---|---|
| `create_room` | `{display_name, token?}` | anyone |
| `join_room` | `{code, display_name, token?}` | anyone, `phase == LOBBY` |
| `resume` | `{player_id, token, last_seq}` | player already seated — **kept, reduced 2026-11-29:** reattach + snapshot, no replay. `last_seq` is accepted and ignored until a buffer exists, so the envelope does not change when the buffer arrives |
| `set_settings` | `{city, rounds}` | host, `LOBBY` |
| `start_game` | `{}` | host, `LOBBY` — **and `restart_game` is missing from this table ever since it was written:** host, `GAME_OVER` → `LOBBY` with the same players, mandated by `Guessbnb.docx` ("spustit hru znovu"), lands in F5. Called three names in three places, which is why it kept getting lost. |
| `submit_guess` | `{round, price}` | player, `ROUND_OPEN`, `round == round_token` |
| `next_round` | `{}` | host, `REVEALING` |
| `leave_room` | `{}` | player, any state |
| `close_room` | `{}` | host, any state |
| `token_refresh` | `{token}` | login mid-game |

### Events server → client

| `t` | Payload |
|---|---|
| `room_joined` | `{you: {player_id, role, display_name}, room_state}` |
| `lobby_updated` | `{players[], settings}` |
| `game_started` | `{rounds_total, city}` |
| `round_started` | `{round_no, rounds_total, listing: ListingPublic, photos[], deadline_ms, round}` |
| `guess_ack` | `{round_no}` — just confirmation the guess arrived |
| `guess_count` | `{n, of}` — how many submitted, not the values |
| `round_ended` | `{actual_price, results[], standings[]}` |
| `game_finished` | `{standings[], persisted}` |
| `player_joined` / `player_left` / `player_reconnected` | `{player_id, display_name}` — `player_reconnected` has no producer while replay is cut; it stays in the codec, sharing `PlayerPayload` with the other two |
| `room_closed` | `{reason}` |
| `error` | `{code, message}` |

`guess_count` intentionally omits guess values — otherwise, it would leak where the rest of the room is aiming mid-round.

Close codes: `4003` room already running (client gets a "game in progress" screen, not a kick), `4004` room full, `4008` invalid token.

## Deviation from specs

`Sequential.drawio` and `Guessbnb.docx` dictate `abs/real * 100`. As the formula is written, **this is an error margin in percent, not points** — it grows beyond 100% indefinitely, meaning:

- the least accurate player wins the round and the whole game (guess 30,000 for a 1,000 flat = 2900),
- the dominant strategy is to always guess 1 CZK, because the error is always just under 100%,
- ties are frequent and impossible to break.

Therefore, points are calculated as `round(100 * exp(-2.3 * |guess-real| / real))` — finite within 0–100, monotonically decreasing, never zero, so even a bad guess can be ranked.

| guess | real | displayed error | points |
|---|---|---|---|
| 1000 | 1000 | 0.0 % | 100 |
| 1100 | 1000 | 10.0 % | 79 |
| 1300 | 1000 | 30.0 % | 50 |
| 700 | 1000 | 30.0 % | 50 |
| 2000 | 1000 | 100.0 % | 10 |
| 1 | 1000 | 99.9 % | 10 |

Symmetry is intentional: overvaluing by 30% costs the same as undervaluing by 30%.
`abs/real*100` from the diagram remains as the displayed percentage error, so the mandated calculation is visible in the game — it just doesn't yield the score. No guess = 0 points for the round.

## What is missing in the current code

1. **`price` is a secret.** `Listing` contains it and the model is used everywhere, so any `model_dump()` on the socket leaks the game result. We'll introduce `ListingPublic(ListingCreate)` without `price` — we will not filter dicts at the socket layer. `ListingPublic` must also round `latitude`/`longitude` to 3 decimals (the ~100 m decision above): `ListingCreate` carries them exact, so the obvious `ListingCreate` minus `price` ships a coordinate precise enough to pin the listing on the Leaflet map, and a local player reads the price off the map.
2. **Game core query is missing.** "N random listings in city X, each with a photo" doesn't exist in `listing_repository.py` and `list_listings` has no city filter at all. The SQL only lives as a one-liner in `README.md:200`. We will add `draw_listings(conn, city, count, price_band)`. Listings for the entire game are drawn **once at startup**, not per round.
3. **Price outliers.** The data contains prices over 1,158,408 CZK/night. The `price BETWEEN 500 AND 20_000` band drops 54 out of 2,000 listings, including all castles. If we want an exceptionally luxurious round, the right shape is a weighted draw with a "wildcard round", not removing the band entirely.

## Phases

### F0 — runnable skeleton

**Add:** `requirements-dev.txt`, `src/config.py`, `src/api/{__init__,main}.py`
**Change:** `requirements.txt` (`fastapi`, `uvicorn[standard]`, `httpx`, `PyJWT[crypto]`, `cachetools`; to dev `pytest`, `pytest-asyncio`, `websockets`)

FastAPI app whose lifespan owns `await connect()` from `src/repositories/db.py` on `app.state.conn` — no pool or session factory, `db.py` handles it this way deliberately. Room registries and `RoomSupervisor` on `app.state` as well. `GET /healthz`, `GET /api/cities`.

*Demo:* `uvicorn src.api.main:app --workers 1` → `/healthz` returns 200.
*Acceptance:* `/api/cities` returns Berlin, London, New York, Prague from the live DB.

### F1 — pure actor, no sockets

The riskiest part right away, while it's cheap to rewrite. **No WebSockets.**

**Add:** `src/game/{__init__,state,scoring}.py`, `tests/{conftest,test_state,test_scoring}.py`, `pytest.ini`

`Room` as `@dataclass`, `Phase` enum, `handle(cmd) -> list[Event]`. `FakeClock` with `now()`/`advance()`. Fixture `seed_listings` builds the DB via `db.connect(":memory:")` — `data/` is in `.gitignore`, so tests must never touch the live DB.

*Acceptance:*
- two players submit → round evaluates
- only one submits and `clock.advance(30)` → round evaluates **exactly once** and the other gets 0
- `submit_guess` with an old round's `round` → `STALE_ROUND`, score doesn't change
- second `start_game` → `INVALID_STATE`
- property test on `scoring`: points are always in 0–100 and decrease as deviation increases
- submission + deadline in the exact same ms → round evaluates once

### F2 — transport and lobby

**Add:** `src/api/ws.py`, `src/game/{bus,protocol}.py`, `tests/test_ws_lobby.py`

`/ws` endpoint, envelope codec, connection registries, `InProcessBus` (per-room list of queues, one per connection). `create_room`, `join_room`, `set_settings`, `leave_room`, `close_room`, `lobby_updated`. **Change:** `src/game/state.py` — this phase needs the `PeerLeft` command that the race table (#L73) names and F1 never built; step 5 sends it through the room queue rather than writing `player.connected` from the endpoint. The phase card had no `Change:` line, which is how that nearly got missed.

*Demo:* two `websocat` windows see each other in the same lobby via room code.
*Acceptance:* host sees `player_joined`, closing connection yields `player_left`; `set_settings` from host changes city and rounds; from non-host or from host in `ROUND_OPEN` returns `error` without crashing the game; joining an already running room gets `4003`.

### F3 — orchestrated real-time game — **stepped out 2026-12-01; the step card was retired 2026-12-15 (final section)**

**Add:** `src/game/{room,selection}.py`, `src/models/listing_public.py`, `tests/test_game_flow.py`, `tests/test_no_price_leak.py` *(moved up from F4 — the first price crosses a socket in this phase, and `round_started.listing` is typed as a bare `dict` in `protocol.py`, which accepts anything)*
**Change:** `src/repositories/listing_repository.py` (adding `draw_listings`, existing functions untouched) — **and `src/game/state.py`, added 2026-12-01, which this card never listed: the exact miss #L191 records for F2's `PeerLeft`.** F1's `Listing(id, city, price)` was enough to score a round and cannot feed `round_started`, whose payload is a whole listing plus its photos (#L118); `_open_round` was emitting a literal `[]` for the gallery. The room now holds `src.models.Listing` and `Drawn = (Listing, list[Photo])` travels from `selection.py` through `StartGame` into the event, so one pair becomes one round. Price stays in the state on purpose; `ListingPublic` strips it in `ws.py`.

Actor loop with `loop.call_at` timer and `round_token` **TIMER DECIDED 2026-12-01: `loop.call_at`, argued on the F3 step card (retired 2026-12-15; the reasoning survives in `src/game/room.py`'s module docstring). Nothing else may mint `DeadlineReached` — no `wait_for` in the room loop, because two mechanisms means two things minting it, which is the double-evaluation bug. #L52-61's sketch is superseded on that point only; its idea, a deadline that arrives as a message, is what F3 is built on, and `call_at` serves it better when `next_round` shortens a round. F1's same-millisecond acceptance bullet stays the net.**. `start_game` → `draw_listings`, `round_started` / `submit_guess` / `guess_count` / `round_ended`, `ListingPublic`.

*Demo:* a five-round game where round 1 closes after ~4s because everyone submitted, round 2 runs the full 30s, evaluation switches automatically, and final standings appear without clicking.
*Acceptance:* **total SQL queries for the whole game = 2** (assert via a counting wrapper around the connection), no listing repeats within a game, late guess is rejected. Read the budget as a design constraint, not a test: photos live in their own table, so calling `list_photos` per round breaks it immediately — `draw_listings` has to return listings *with* their photos in one statement (a `ROW_NUMBER() OVER (PARTITION BY listing_id)` window query, not `ORDER BY RANDOM() LIMIT n`). `selection.py` is half SQL, and that is where this phase is hard.

### F4 — chaos resilience — **reduced 2026-11-29** to disconnects, cleanup and a snapshot rejoin; event replay cut

**Add:** `tests/test_disconnect.py` (was `test_resume.py`, renamed because replay is gone) — ~~`scripts/soak.py`~~ **CUT 2026-11-29**, and `test_no_price_leak.py` moved up to F3
**Change:** `src/game/room.py` (`PeerLeft`, grace period, cleanup, and `RoomSupervisor`, which F0 promised and nobody built) — host transfer **CUT 2026-11-29**, event replay **CUT 2026-11-29**

Disconnect does not block the round — the one connection sentence the assignment contains — plus a `resume` that reattaches a seat and answers with `_snapshot(room)`, and `RoomSupervisor` reaping idle rooms. `seq` keeps being minted from the first event: it is free, it is already wired, and it is how a future client will detect that it missed something. Only its consumer is gone.

*Demo:* kill one client mid-round, the game continues without them; they reconnect with the `player_id` the client kept, and `resume` answers with a snapshot of the round in progress.
*Acceptance:* `test_disconnect.py` proves the round evaluates with a ghost seat in the roster, and that `resume` returns the phase, round number and round token the player is actually in. ~~replays a missed range with 0 duplicate `seq` and 0 gaps~~ **cut with the buffer.** ~~RSS growth under ~5 MB per room~~ **cut with soak** — nothing in `requirements*.txt` can read another process's RSS, so the number was never measurable here. (The price-leak test went to F3, where the boundary it guards is created.)

### F5 — game over, results, "Play again"

**Add:** `src/repositories/game_result_repository.py`, `tests/test_persistence.py`
**Change:** `src/repositories/{schema,user_repository}.py`, `src/game/state.py`, `src/api/{ws,rest}.py`

Two new tables (`game_result`, `game_result_player`) — new tables are safe according to the migration policy in `schema.py`, no `ALTER` statements. `record_results` writes multiple queries in a single commit and is idempotent via `(room_code, game_no)`. `add_global_score` uses `UPDATE users SET global_score = global_score + ?` instead of read-modify-write via `update_user`. `GET /api/leaderboard`. A logged-in guest mid-game receives `token_refresh` and their seat is upgraded so the whole game is saved, not just the remainder. `restart_game` also lands here — it is a real `Room` transition (`GAME_OVER` → `LOBBY`, players and settings kept, scores reset) that F1 never built, and `Guessbnb.docx` requires it: *"Po ukončení hry má Host možnost spustit hru znovu (místnost i hráči budou přesunuti zpět do Lobby)."*

*Acceptance:* `global_score` is an exact sum of round points (integer, no drift); repeated write of the same game changes nothing; `restart_game` returns the whole room to the lobby with the same players; host leaves mid-game and the game plays on hostless until the timer or `close_room` ends it *(host transfer cut — see F4)*; host's `close_room` closes the room and disconnects everyone; a host without `auth0_id` doesn't get persisted to the DB.

### F6 — ~~Auth0~~ **our own login** + deployment — **provider replaced 2026-12-08, card rewritten in [Own login](#own-login--2026-12-08-our-own-accounts-not-auth0s)**

**Add:** `src/api/auth.py`, `Dockerfile`, `.dockerignore`, `tests/test_auth.py` — *(2026-12-08: `auth.py` arrived three phases early, in F5/3, as the seam `resolve_user`; this phase replaces its body and nothing else. Nothing new is added by the switch to own accounts, and `PyJWT` was already here for a provider that is no longer being used.)*
**Change:** `src/api/{main,deps,ws}.py`, `requirements.txt`, `README.md` — *(2026-12-08, two more, because a password has to live somewhere: `src/api/rest.py` for `POST /api/register` and `POST /api/login`, and `src/repositories/{schema,user_repository}.py` for the verifier column and the lookup that checks it.)*

~~Auth0 signature verification using `PyJWT[crypto]`, `cachetools.TTLCache` for JWKS (10 min), `kid` rotation without restart, `alg: none` rejected.~~ **Replaced 2026-12-08 → [Own login](#own-login--2026-12-08-our-own-accounts-not-auth0s): we mint and verify the JWT ourselves (`jwt.encode/decode`, HS256, one secret from the environment, `alg` pinned on decode, `exp` required). There is no JWKS to cache and no `kid` to rotate, so `cachetools` leaves `requirements.txt` with the provider that needed it.** `DEV_AUTH` is toggleable and must reject `X-Dev-User` in prod *(this sentence survives the amendment untouched — a dev toggle that cannot be switched off in production is a login bypass, whoever signs the tokens)*. ~~Message rate limiting per connection, `Origin` allowlist~~ **CUT 2026-11-29 — hardening the assignment does not ask for; the identity boundary stays, because persistence and the leaderboard are keyed to it.** *(2026-12-08: the cut stands, but it now has a sharp edge it did not have before — a `POST /api/login` of our own is the one endpoint worth guessing at, and "not asked for" is a weaker answer once we hold the password verifiers. Said in [Own login](#own-login--2026-12-08-our-own-accounts-not-auth0s) rather than quietly dropped.)* `SIGTERM` handler: broadcast `room_closed{server_shutdown}`, one attempt to flush pending results, cancel timers, close connection. `Dockerfile` on python:3.11-slim, non-root user, `--workers 1` directly in `CMD`.

*Acceptance:* ~~real Auth0 token passes, expired token returns an error and `optional_identity` logs a warning~~ **2026-12-08, the three that own login has to answer instead: register then login passes and the token opens a `create_room` as that account; a wrong password and a duplicate username are both refused without saying which half was wrong; a token past its `exp`, one signed with another secret and one carrying `alg: none` are all refused, and `DEV_AUTH=False` refuses a `dev:` token outright.** `docker stop` mid-round delivers `room_closed` to everyone and container exits with 0; `--workers 1` is visible in `docker inspect`; nothing from `data/` is in the image; **no secret from `.env` is in the image either**; `/healthz` is green within 2s of startup.

## What breaks existing conventions

Intentionally, to avoid surprises:

| | |
|---|---|
| `class Room`, `@dataclass`, `enum`, `Protocol` under `src/game/` and `src/api/` | The "no classes" rule only applies to `src/repositories/` — that remains 100% class-free. |
| New directories `src/api/`, `src/game/`, `tests/`, `scripts/` | Maps 1:1 to the two server boxes in `Component.drawio`. |
| `requirements.txt` goes from 4 to ~8 lines, first-time `requirements-dev.txt` and `pytest.ini` | The project currently has no tooling or dev/prod split. |
| `record_results` is not a `create/get/list/update/delete` quintet and batches queries into one commit | Precedent exists: `scraper.py:310` `insert_listing`. Reads remain commit-free. |
| `add_global_score` bypasses `update_user` | Read-modify-write drops concurrent writes. Unacceptable for scores. |
| `ListingPublic` is a read model, not a table row | `models/__init__.py` will adjust `__all__` accordingly. |
| We consciously **are not introducing** a `transaction()` unit-of-work wrapper over existing repositories | A deferred decision, not an oversight. We'll revisit once the game works. |

Intentionally preserved: **English** docstrings and comments project-wide — decided 2026-12-01, superseding the Czech convention this line used to name; existing Czech comments get translated when a file is touched for another reason, not in a sweep, `Field(..., ge=/le=/max_length=, description=)` on every wire model, `conn: aiosqlite.Connection` as the first parameter of all new repository functions, `SELECT *` + `Model(**dict(row))` for reads, migration policy as a document in `schema.py`.

## Risks and open questions

1. **`--workers 1` is a hard ceiling.** The day will come when this runs on a server and someone tries `--workers 4`. Let's document this in README and the `main.py` docstring.
2. **Scoring contradicts the assignment.** `Guessbnb.docx` is the authoritative document and dictates `abs/real*100`. The reasoning for the deviation is detailed above.
3. ~~**Auth0: access token, or ID token?** The plan assumes an API identifier (`https://api.guessbnb.local`) and the SPA sends an `access_token` with an `aud` targeting it. If the SPA lacks a configured audience (default Auth0 SPA behavior), it sends an ID token with `aud = client_id` and every validation will fail. Decide before F6 — it's 10 minutes of work then, but a lost afternoon if found during testing. Only live if real verification is attempted; the `DEV_AUTH` path never looks at `aud`.~~ **RETIRED 2026-12-08 → [Own login](#own-login--2026-12-08-our-own-accounts-not-auth0s). Every clause of this risk is a question about somebody else's token: the audience, the two token kinds, the SPA that forgets to configure one. We sign the token ourselves, so the questions we actually owe are smaller and ours — how long an `exp`, and where the secret lives. The "lost afternoon" was the price of not controlling the issuer; that price is gone.**
4. **No durable write retries.** If the write fails at the end of the game, points are lost (players see them, the leaderboard doesn't). The correct fix is an outbox table, which violates the "game only in RAM" rule. We prioritized the game over the leaderboard; at least `game_finished{persisted: false}` will declare it loudly.
5. **Public leaderboard shows usernames.** `users.username` has no unique index or content moderation — today, two people can be named `You`. ~~The name also comes from an Auth0 claim we don't control.~~ The bare minimum is uniqueness + length constraint, but ~~that's not a task for the backend itself~~ **this stopped being true on 2026-12-08: with accounts of our own the username IS the credential, so a taken name has to be refused by `POST /api/register` and the unique index is a backend requirement, not a courtesy — see [Own login](#own-login--2026-12-08-our-own-accounts-not-auth0s). Content moderation still is not ours, and a leaderboard of names we do not read stays risk 5's honest half.** Guest names are never persisted.
6. **Single shared `aiosqlite` connection serializes DB work for all rooms onto a single thread.** Harmless at 2 queries per game — specifically because of the upfront batch draw. Escape hatch if queries slow down: a second read-only connection just for draws. Do not implement it yet.
7. **`scraper.py` is sync and shares `DB_PATH`** with the API. WAL handles it, but running the ETL during games can trigger `database is locked`. We assume the ETL is run offline — this maps to the Admin role in `UseCase.drawio`.
8. **No lint, type checker, or CI.** Phases only add pytest. `ruff` + `mypy` is cheap, but would flag things in existing repositories (`Listing(**dict(row))` is fundamentally untypable), so omitting them is a conscious standalone decision, not part of a phase.
9. **`data/` is in `.gitignore`** — any future CI must build fixtures via `db.connect(":memory:")`, never against the live DB.

## Verification

In this order, after completing F6 entirely:

1. `pytest` — actor tests (fake clocks, no sockets) fail whenever a round is evaluated twice or a guess is lost. Price-leak test verifies the absence of `price` in all outbound messages.
2. `uvicorn src.api.main:app --workers 1` + two WebSocket clients: create room → join via code → start → 2 rounds → `game_finished`. The script stays in `scripts/play_demo.py` and serves as manual acceptance for every subsequent phase — named by no `Add:` list ever written, so it belongs to F3, the first phase with something worth driving end to end.
3. Query `users.global_score` after the game and **again after a process restart** — the value must survive. This is the entire consequence of the "RAM only for game" rule.
4. `GET /api/leaderboard` matches the DB query and the guest isn't in it.
5. Kill a client mid-round: the game finishes without them; reconnecting with the kept `player_id` returns a snapshot of the round in progress. No missed-event playback — that is cut.
6. ~~`python scripts/soak.py` — 10 rooms × 6 clients, 0 duplicate `seq`~~ → `pytest tests/test_disconnect.py`. Cut with soak, and the `seq` claim it made went with the replay buffer.
7. `docker build` + `docker run` + step 2 inside the container; `docker stop` mid-round.

---

## Scope cuts — 2026-11-29

The yardstick for what may go is `Guessbnb.docx`, because risk 2 above already declares it the authoritative document — not how hard each item feels, and not what the calendar allowed. Anything the document does not name is fair game; anything it names stays, even when it is Docker.

### Cut — the assignment does not ask for any of it

| item | was in | checked against the docx | what stands in its place |
|---|---|---|---|
| `scripts/soak.py` | F4 | absent entirely | `tests/test_disconnect.py` with two or three clients on one loop, which is what a soak was actually proving. (Its "0 duplicate `seq`" claim retired with the replay buffer.) Note *why* a soak was unreliable here: two `TestClient.websocket_connect` contexts run on separate event loops, so cross-socket fan-out cannot be observed in-process at all |
| RSS growth < ~5 MB/room | F4 acceptance | absent | nothing. No dependency in either requirements file can read another process's RSS, so it was never measurable on this machine |
| Host transfer | F4, F5 acceptance | absent. The docx lists Host's rights — set params, start, close, restart — and transferring is not among them | hostless room: host commands answer `NOT_HOST`, the timer advances the room anyway |
| `Origin` allowlist | F6 | absent | nothing |
| per-connection rate limiting | F6 | absent | nothing |
| **event replay** — `deque(maxlen=200)` per room, `last_seq` gap detection, replay loop | F4 | absent. The docx's only connection sentence is *"Systém detekuje nečekané odpojení hráče a zabrání zamrznutí hry pro ostatní"* — about the **other** players not freezing, not about the lost one returning | `resume` → reattach the seat → `_snapshot(room)`, ~2 h instead of ~1.5 days. Additive later: one deque and one loop, no existing shape changes |

### Kept — the assignment names each of these

| item | the docx sentence that forces it | how it stays cheap |
|---|---|---|
| Docker | *"Celá aplikace **musí být plně kontejnerizována** pomocí nástroje Docker"* | ~20 lines on `python:3.11-slim`, `--workers 1` in `CMD`, done last, time-boxed to two hours. It is the cheapest mandated item on the list |
| Auth0 / JWT / no local passwords | three separate sentences, incl. *"autorizován **výhradně** pomocí JWT tokenů přes Auth0"* | the `DEV_AUTH` stub already satisfies the mandated shape — a JWT arrives, `auth0_id` maps the user, no password in SQLite. Cut the tenant (JWKS fetch, `kid` rotation), never the boundary: F5's persistence and the leaderboard are both keyed to identity. **⚠ This row is the one the 2026-12-08 revision overrides, and it is the strongest argument against it: the yardstick this very section chose (*"anything the docx names stays, even when it is Docker — it is the cheapest mandated item on the list"*) points at keeping the provider. What changed is not the argument but the decision, and the decision is the author's — see [Own login](#own-login--2026-12-08-our-own-accounts-not-auth0s), which keeps everything this row says about the boundary and gives up only the tenant.** |
| Leaderboard + saving results | *"Každý hráč si může zobrazit globální žebříček"*, *"uloží výsledky … a přepočítá jejich umístění"* | one `GET` and one `SELECT … ORDER BY global_score`. *"přepočítá umístění"* is read as: the ordering is the ranking — no rank column, no re-ranking |
| `restart_game` | *"Po ukončení hry má Host možnost spustit hru znovu (místnost i hráči budou přesunuti zpět do Lobby)"* | mandatory and, until today, unscheduled. Now F5's, as a real `Room` transition |
| disconnect must not freeze the room | *"Systém detekuje nečekané odpojení hráče a zabrání zamrznutí hry pro ostatní"* | already true via `_waiting()`; F4's `PeerLeft` makes it official. This is the sentence both the host-transfer cut **and the reconnect cut** were measured against — it is the mandate they were mistaken for, and it is not cuttable |
| photos from R2 | *"distribuována přes cloudové S3 kompatibilní úložiště (Cloudflare R2)"* | already satisfied by `etl/scraper.py`'s `put_object` — `photos.image_url` is an R2 URL. The backend only forwards it; no new work in any phase |

### Decisions still owed, each before the phase that needs it

1. **F3's timer — ANSWERED 2026-12-01: `loop.call_at`.** The alternative was `wait_for(queue.get(), timeout)` (#L52-61); the question was whether the room loop gets written twice, and it was not.
2. **The weighted wildcard round — ANSWERED 2026-12-01: not for F3.** Draw uniformly inside `PRICE_BAND`; the docx says nothing about castles, so it was never a requirement. If it is ever wanted it is one function in `selection.py`, which is why saying no costs nothing.
3. **Access token or ID token** (risk 3) — only if real verification is attempted after all.
4. **What the client says when a socket dies with no replay behind it.** With `resume` reduced to a snapshot rejoin, a player who reconnects *without* a kept `player_id` hits `phase != LOBBY` and is refused outright — a hard lockout, not a message. There is no frontend yet, so this is a decision being made now, not a gap left for later: either the client keeps the `player_id` and rejoins, or it shows a plain "you are out of this game" screen. A spinner is the one wrong answer.
5. **`DECISIONS.md` still needs the twin of every cut above**, the way the scoring deviation has one. A cut written only here reads as drift by December.

### A question this revision cannot answer

`Guessbnb.docx` requires a frontend: *"Frontend bude postaven čistě na Vanilla JS (s využitím Leaflet.js pro vykreslování map)"* and responsive down to phones. There is no `.html` and no `.js` in this repository, and the roadmap never mentions the client beyond sending it fields. If that half is someone else's or another deadline, fine — this file is the backend half and the table above is the whole argument. If it is yours and unwritten, the backend cut list is the wrong lever and nothing here changes the plan.

### What it buys

Roughly two and a half days now: a day for soak, host transfer and the two F6 hardening items, plus ~1.5 days for the replay buffer, against about two hours of Docker and ~2 h of snapshot rejoin put back. F4 goes from ~2 days to roughly half a day. Against 8 calendar days for the 7–9 estimated, that is about two days of slack — which is not a luxury, because the frontend the docx demands is still unwritten and unpriced.

The test each of these cuts passed, and the one this section cannot give: a cut is clean when adding it back later is *additive* — the replay buffer needs one deque per room and one loop, and touches nothing that exists. That is why reconnect is here while `ListingPublic`, identity and `restart_game` are above: for those, cutting means rebuilding, and a graded demo of a game that leaks its prices or cannot be restarted does not get the benefit of the doubt.

**On the annotations rather than deletions:** line numbers in this file are cited from `protocol.py`, `ws.py` and the `#L` citations throughout `src/` and `tests/`, so removing a line silently breaks every reference below it. When a phase is finished, leave its annotations and append instead — which is what the final section does. (This sentence used to also send outcomes to `docs/devlog/` and point at `f2_steps.md`. The devlog was never tracked, so a reader cloning the repository could not follow it; the step cards and `development_history.md` were deleted 2026-12-15. Both are explained in that final section.)

---

## Own login — 2026-12-08: our own accounts, not Auth0's

Decided by the author on 8 Dec 2026, while F5 was mid-flight and `src/api/auth.py` was being written.
It supersedes the provider named in the *Decisions* table (#L31), the F6 card (#L225–232), risk 3
(#L254) and one row of the *Kept* table (#L296). Every one of those lines is annotated where it stands —
this section is appended, nothing above it moved, and no line number in this file changed.

**The Docker half of F6 is untouched, and so is everything else in it.** This section replaces one
component: who signs the token, and where a person's credential lives.

### The deviation, written where it can be read to the examiner

`Guessbnb.docx` is the authoritative document — this file said so at #L278 and used it as the yardstick
for every cut it made. It says, in the paragraph headed *Zabezpečení*:

> Autentizace nesmí ukládat hesla uživatelů lokálně. Přístup k chráněným endpointům je autorizován
> výhradně pomocí JWT tokenů přes Auth0.

and in three more places:

> Systém využívá pro bezpečnou registraci, autentizaci a správu identit externí službu Auth0.
> Systém neukládá žádná uživatelská hesla do lokální databáze, mapování uživatelů probíhá na základě
> unikátního Auth0 ID.
> Registrovaný hráč (User): Uživatel autentizovaný přes službu Auth0.

**Own accounts contradict *"výhradně pomocí JWT tokenů přes Auth0"* outright.** That is not arguable and
this section will not pretend otherwise. It is the second deliberate deviation from the docx in this
project, after the scoring formula ([Deviation from specs](#deviation-from-specs)), and it gets a
`DECISIONS.md` entry (`D-027`) for the same reason the scoring one does: a deviation recorded only in
passing reads as drift by the time anybody has to explain it.

The other half of that sentence — *"nesmí ukládat hesla uživatelů lokálně"* — is arguable, and the
reading taken here is the ordinary one: a salted, iterated PBKDF2 verifier is not a password, and
"never store passwords" is the rule that makes **hashing** mandatory rather than the rule that forbids
local accounts. Under the strict reading — no local credential of any kind — this deviates twice. Both
readings are written down so nobody has to guess which one was assumed on 8 Dec. What is not arguable
under either: no plaintext, ever. `hashlib.pbkdf2_hmac("sha256", …)`, a per-account random salt,
`hmac.compare_digest` for the check, and no password in a log line, an error message or a test fixture.

### What the docx demands about auth, and where each demand ends up

| the docx's sentence | own login |
|---|---|
| protected endpoints authorised by JWT | **kept in full.** The token is still a JWT, still `HS256`, still carried exactly where the wire already carries one. Only the issuer changed, which is the cheapest form this deviation could take. |
| *"Platnost přihlašovací relace je časově omezená; po jejím vypršení systém vyžaduje opětovné přihlášení"* | **kept.** `exp` is required and decode refuses a token without it. `token_refresh` (#L109) is already the mid-game re-login, and F5/3 built its seat upgrade — this phase is the first one that can hand it a token that expires. |
| *"Uživatel se může ze systému odhlásit. Po odhlášení již nebude mít přístup k chráněným funkcím"* | **kept, at its word and no more:** a stateless token is logged out by the client discarding it. There is no server session to terminate and no revocation list, so the visible behaviour is satisfied while a reading where logout must kill a stolen token is not. Say it in the write-up instead of letting the word imply more. |
| *"Guest … se může přihlásit k existujícímu účtu nebo registrovat nový"* | **kept, and served better than before:** this sentence mandates a login flow *and* a register flow. Own login implements both (`POST /api/login`, `POST /api/register`); Auth0 would have meant a hosted flow the vanilla client does not have and a tenant to configure for it. |
| *"mapování uživatelů probíhá na základě unikátního Auth0 ID"* | **kept in shape.** Users are still mapped by a unique subject string in `users.auth0_id` — `UNIQUE`, and read by `get_user_by_auth0_id`. Ours is `local:<username>`; an Auth0 subject (`auth0|…`) would fit the same column unchanged. **The column is not renamed:** renaming is the delete-and-rebuild path in `schema.py`'s policy, paid for cosmetics. The name now describes a role — the subject claim — rather than a vendor. |
| *"externí službu Auth0"*, *"výhradně … přes Auth0"* | **deviated**, as argued above. |

### The schema, and the migration it costs

`users` grows **one** column, not two:

```sql
password_hash TEXT   -- "pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>"
```

One column, because algorithm, iteration count and salt are **one fact and have to travel together**: a
row whose `salt` and `iterations` columns disagree with its hash is unreadable and fixable only by hand,
and the self-describing string is what lets the cost parameter go up in two years without a second
migration. The price is that a verifier is an opaque string rather than queryable parts, and nothing
queries them.

Per `schema.py`'s migration policy, a column on an existing table is the documented manual case: one
`ALTER TABLE users ADD COLUMN password_hash TEXT`, nullable, so nothing is backfilled. Checked on 8 Dec:
the live `users` table has **0 rows** — F5 is what first wrote to it and every seat was a guest until
F5/3 — so it is a one-line `ALTER` with no data behind it, or a delete-and-rebuild if the scraper is
being rerun anyway. Risk 5's new requirement goes in the same breath:

```sql
CREATE UNIQUE INDEX IF NOT EXISTS uq_users_username ON users (username COLLATE NOCASE);
```

`NOCASE`, because `You` and `you` must not become two accounts and two leaderboard entries.

### The F6 card, rewritten

**BUILT 2026-12-09, less Docker.** Four deviations, stated here rather than left to the diff:
`DEV_AUTH` is gone outright rather than checked first in `resolve_user` (the instruction was to replace
the seam, and a bypass that runs before verification is not a seam); the secret is `config.JWT_SECRET`
with a dev fallback instead of a fatal lifespan check, because the fallback cannot be reached by a
deploy that sets `GUESSBNB_SECRET` — the check costs nothing to add and is not added yet; `deps.py` did
not appear, because no REST endpoint is protected (the leaderboard is public by #L297) and a dependency
with no caller is a file of ceremony; `cachetools` is still in `requirements.txt` since nothing here
removed it. `tests/test_auth.py` holds 11 tests, including a whole game played on a real token.

**Add:** `Dockerfile`, `.dockerignore`, `tests/test_auth.py` — plus `src/api/auth.py`, which arrived in
F5/3 and whose **body** is what this phase replaces.
**Change:** `src/api/{main,deps,ws,rest}.py`, `src/repositories/{schema,user_repository}.py`,
`requirements.txt`, `README.md`.

1. **`POST /api/register {username, password}`** — length and character checks, then
   `pbkdf2_hmac("sha256", password, 16 random bytes, 240_000)`, then the insert. A taken name **is
   reported as taken**, because a person choosing a name needs to pick another one; that is an
   account-enumeration oracle, and it is the unavoidable price of the register flow the docx mandates.
   Saying so beats pretending the endpoint gives nothing away.
2. **`POST /api/login {username, password}`** — one refusal for "wrong name or password", never saying
   which half, and a name that does not exist still runs a hash against a dummy verifier so the two
   paths take about the same time.
3. **`deps.py`** — `jwt.decode(token, secret, algorithms=["HS256"], require=["exp", "sub"])`. Pinning
   `algorithms` is what makes `alg: none` impossible; there is no JWKS to cache, no `kid` to rotate and
   no `aud` to disagree about, so `cachetools` leaves `requirements.txt` with the provider that needed
   it and `PyJWT` stays without `[crypto]` — HS256 needs no cryptography backend.
4. **`resolve_user(conn, token)` keeps its signature and its callers.** Its body grows, in this order:
   `DEV_AUTH` + `dev:` → that account; else our own signature → `users.id` from `sub`; else None. The
   three call sites from F5/3 — seating on `create_room`/`join_room`, `token_refresh`, and F6's own
   `GET /api/leaderboard` — do not change, which is the entire argument for having built the seam early.
5. **One secret, `GUESSBNB_SECRET`, read at lifespan.** A missing secret is a fatal startup error, not a
   random one: a random per-boot secret invalidates every token on every restart, which will be reported
   as "login is broken" and is a great way to lose an afternoon.
6. `DEV_AUTH` must be `False` outside dev (#L230's sentence, surviving unchanged), and the Docker/SIGTERM
   half of the card is exactly as written.

*Demo:* register, login, and the token opens a game as that account; restart the container with the same
secret and the token still works; restart with a different one and it does not.
*Acceptance:* the three clauses written into #L232, plus the leaderboard showing that account and not the
guest who played beside them.

### What this costs, said before it is discovered

- **`POST /api/login` is the first endpoint in this project worth attacking**, and per-connection rate
  limiting is cut (#L287). PBKDF2 at 240 000 iterations is the mitigation that costs no code (~100 ms per
  attempt on one core), and the single shared `aiosqlite` connection now means a login flood also queues
  the game's two queries — risk 6 (#L257) gains teeth it never had. If one guard is ever added, this is
  where it goes; it is not added now for the reason #L287 gave.
- **`hmac.compare_digest`, not `==`.** A verifier never appears in a log line, an error, or a fixture.
- **Logout is client-side**, and the write-up should say so rather than let the word carry revocation.
- **The signing secret is ours to lose**, and rotating it kills every token in every browser at once.
  Accepted: the alternative is a session table, which is a second store to keep in sync with a game that
  is allowed to live only in RAM.
- **Two new ways to be wrong in review:** a password in the DB in plaintext (never) and a secret
  committed to make the demo easier (the `.dockerignore`/image acceptance line at #L232 is what catches
  it).

### What this revision does not change

The scoring deviation, Docker, the R2 photos, the leaderboard, `restart_game`, the disconnect mandate,
F0–F5 as built, and every cut in the table above except the single row marked ⚠. F5's persistence, seat
upgrade and leaderboard are provider-blind — they ask *which `users` row*, never *who signed this* — so
nothing built before this decision is thrown away by it.

---

## What has changed since these cards were written — 2026-12-15

*Appended, not woven in. Nothing above this line moved, and nothing below it will be inserted above it:
the `#L` citations spread through `src/` and `tests/` count lines in this file, so one inserted line
would silently mispoint hundreds of them. Annotate where it stands, append what is new — the rule this
file set for itself at #L3 and #L320 is the rule this section follows.*

### The four process documents are deleted

`development_history.md`, `f2_steps.md`, `f3_steps.md` and `f5_steps.md` are gone. They were build
scaffolding written for whoever was building — one step, one new idea, one commit — and by December they
contradicted the tree they described rather than merely duplicating it:

- `development_history.md` marked **F2, F3, F5 and F6 as not started**, recorded "Tests at `HEAD`:
  16 passed" where the suite is 145, and every one of its links pointed into `docs/devlog/`, **which was
  never tracked** — so the file was a contents page for a folder a reader could not open.
- `f3_steps.md` claimed `ListingPublic` was missing and that nothing ever read a deadline, and left all
  four of F3's acceptance checkboxes empty three pages after the same file said the work was done.
- `f5_steps.md` named `config.DEV_AUTH` as "the toggle #L230 asks for". There is no `DEV_AUTH` in `src/`.

Deleting them is not hiding the process: the reasoning those cards carried is in the places it governs,
which is where a reader looks. Specifically —

| what the card argued | where it lives now |
|---|---|
| the `loop.call_at` timer, and why nothing else may mint `DeadlineReached` | #L201 above, and `src/game/room.py`'s module docstring |
| one `game_result` table instead of the two the card names | `src/repositories/schema.py`, the comment above `CREATE TABLE game_result` |
| no weighted wildcard round | `src/game/selection.py`'s docstring |
| the two worlds (`client` vs `live`) and why overlapping `TestClient` sockets tear each other down | `tests/conftest.py` and `tests/wsclient.py` headers |
| the traps register (seq ordering, the 4003 paradox, `--reload` wiping rooms) | as comments where each trap bites: `api/ws.py`, `test_ws_lobby.py`, README |
| phase status, test counts, what happened when | this file's phase cards, and `git log` |

### Statements above that the shipped tree contradicts

Read the line, then read this. Line numbers are of THIS file, as of this section being appended.

| line | it says | what is true |
|---|---|---|
| #L9, #L15 | "The repository only contains the data layer and ETL… Missing: entry point, web layer, WebSocket layer, tests, Dockerfile" | It is the state the project STARTED from, stated in the present tense. All six exist now; `docs/development_history.md` used to be the thing that said so, and it is deleted. |
| #L13, #L258, #L300, #L391 | refer to `scraper.py` as part of this repository | Removed from the tree in `658ec12`. The ETL still exists outside the repository — it is the origin of the 2,000-listing development database — but nothing here runs it, and `scripts/seed.py` is now what gives a fresh clone something to play with. |
| #L104 | "`restart_game` is missing from this table ever since it was written" | Implemented: `api/ws.py` `case CmdRestartGame`, state's `_restart_game`, proven in `test_persistence.py`. The command table stayed incomplete and that is now a documentation fact, not a missing feature. |
| #L139 | the shipped scoring curve is "never zero, so even a bad guess can be ranked" | **`tests/test_scoring.py` disproves this.** `exp` underflows: `points(3304, 1000) == 0`, and a 1 CZK guess scores 10 while a guess four times the true price scores 0. The curve is better than the brief's, and the sentence justifying it is too strong. The test is the honest record; the sentence should be read as amended. |
| #L156 | "the SQL only lives as a one-liner in `README.md:200`" | There was no README when that was written and there is one now; `draw_listings` is in `listing_repository.py`. |
| #L204 | "total SQL queries for the whole game = 2 (assert via a counting wrapper)" | The wrapper asserts **1**. The draw is one statement including its photo JOIN, so the budget was met by doing it in one rather than two. Read #L204 as a ceiling on the draw, which is what the card it came from meant. |
| #L221 | "Two new tables (`game_result`, `game_result_player`)" | **One** table. Argued in `schema.py`; the idempotency key `UNIQUE (room_code, game_no, user_id)` does the work the header row was supposed to do. |
| #L259 | "No lint, type checker, or CI." | CI exists (`.github/workflows/ci.yml` and `bitbucket-pipelines.yml`, running `pytest -q` plus `node --check` on every client file). Still no linter or type checker, so that half of the sentence stands. |
| #L296, #L31, #L230, #L232, #L435 | `DEV_AUTH` is a toggle, must be `False` outside dev, and `#L232`'s acceptance refuses a `dev:` token | **There is no `DEV_AUTH`.** #L403 already said so when own-login landed; the other lines were never brought round. What shipped is stricter in one way and looser in another: there is no dev path at all, so no toggle can be left on — and no `GUESSBNB_SECRET` enforcement either, where #L432/#L406 said a missing secret should be fatal and "the check costs nothing to add and is not added yet". It still costs nothing. |
| #L312 | "There is no `.html` and no `.js` in this repository" | Eight `.js`, two `.html`, and the client is the part a marker sees first. `screens.js`/`ui.js`/`lobby.js`/`guess.js`/`room.js`/`ws.js`/`landing.js` plus vendored Leaflet. |
| #L408 | "`cachetools` is still in `requirements.txt` since nothing here removed it" | It is not there. #L230 and #L426 have it right. |

### Also landed on 2026-12-15, after a pass over the whole tree

- **`Dockerfile` and `.dockerignore`.** #L295 called Docker "the cheapest mandated item on the list" and
  it was the only mandated item still missing. `--workers 1` is written into `CMD`, `data/` and `.env` are
  excluded from the image, and the unprivileged user owns `/app/data`. Built and run the same day rather
  than only written: 245 MB, `/` and `/healthz` serve, `/api/cities` goes from `[]` to four cities after
  `docker exec … python scripts/seed.py`, the demo photo is served at 200, **a real WebSocket handshake
  completes** — which is `uvicorn[standard]` earning its keep — `id` inside says `uid=1000(guessbnb)`, and
  `docker stop` gives exit code 0.
- **`README.md`** — install, seed, run, test, Docker, the differences from the brief, and the limitations.
- **`scripts/seed.py`** — 12 synthetic listings per city. A cloned repository had no `data/`, so the app
  booted against an empty database and every game refused with `NOT_ENOUGH_LISTINGS`; the suite noticed
  only by skipping (`137 passed, 8 skipped` unseeded, `145 passed` seeded — the eight skip for a reason
  that names itself, and were never weakened to get there).
- **`uvicorn[standard]`** in `requirements.txt`. Bare uvicorn answers `/healthz` and then refuses every
  `/ws` upgrade; it looked fine only because `requirements-dev.txt` happened to install `websockets`.
- **The hostless host, wired.** #L223's rule was implemented in `state.py` and unit-tested by passing
  `deliberate=True` by hand, while the `leave_room` arm never passed it — so a host who pressed leave
  kept `close_room`/`restart_game`/`next_round` forever and the test stayed green. Fixed, with
  `test_a_host_who_leaves_cannot_start_the_game` driving it over a real socket. The same class of gap
  #L233 already recorded for `RestartGame`; twice is a pattern, and the pattern is a unit test that
  constructs the flag nothing sets.
- **`logging` replaces six `print`s and two `traceback.print_exc()`s**, one of which was printing every
  generated room code to stdout.
- **Dead code removed**: `photo_repository.py` (five functions, no callers), four CRUD functions in
  `listing_repository.py`, `get_user_by_auth0_id`, `update_user`, an unused fixture whose table did not
  match `schema.py`, and the debug scaffolding in `tests/`.

### Still open, said here rather than left to be found

`SIGTERM` does not broadcast `room_closed{server_shutdown}` (the event exists, nothing sends it — #L232's
unfinished bullet); `GUESSBNB_SECRET` is not required at startup; `resume` accepts a seat id without
checking anything else against it, and `ResumePayload.token` is never compared; `/api/login` has no rate
limiting. Each is also in README under *Limitations*, because that is where a reader will be standing.