# Guessbnb

A multiplayer price-guessing game. The server shows a listing — photos, neighbourhood, map pin — and withholds its price. Players submit a price, the closest wins. A round ends when every connected player has guessed or the timer expires. Rooms are joined with a six-character code, a game is 3–10 rounds, and finished games are written to a global scoreboard.

FastAPI and one WebSocket per player on the back; vanilla ES modules and [Leaflet](https://leafletjs.com/) on the front; SQLite for storage. Round timing is decided by the server, never by a client.

```
                    one browser tab ──┐
                                      ├─ /ws ── RoomActor (one per room: own queue, own timer)
                    another tab ──────┘            │
                                                   ├─ Room       state machine, no I/O
                                                   ├─ Bus        fan-out to the room's sockets
                                                   └─ SQLite     draw at game start, results at game end
```

## Requirements

Python 3.11. No build step and no Node.js: the client is served exactly as written. Node is used by CI only, to syntax-check the client files.

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate                # Windows
source .venv/bin/activate             # macOS / Linux

pip install -r requirements-dev.txt   # the app plus pytest; requirements.txt alone is enough to serve
python scripts/seed.py                # populate the database
```

`scripts/seed.py` writes 12 listings per city — Prague, Berlin, London, New York — each with three pictures, into `data/guessbnb.db`. The directory is gitignored and the app creates an empty database on first start, so without seeding the app still runs, `/api/cities` returns `[]`, and `start_game` answers `NOT_ENOUGH_LISTINGS`. Options: `--per-city N`, `--db PATH`, `--force`, `--wipe-demo`; `--help` for the rest.

The seeded rows are synthetic: hand-written listings for real neighbourhoods, prices jittered inside the price band, coordinates offset by about 100 m, pictures cycling through four SVGs in `src/static/demo/`. The dataset they stand in for is described under *Where the data comes from*.

## Run

```bash
python -m uvicorn src.api.main:app --port 8000
```

Then open **<http://127.0.0.1:8000/>**. **Play solo** runs a whole game against the server's own seat. Two tabs in one browser, the second joining by room code, exercise the multiplayer paths: a seat appears, a guess moves the counter, one player leaving does not freeze the round.

Rooms live in process memory, so `--reload` discards every open room on each file save; its deadline goes with the room and the round stops mid-play.

| Command | Effect |
|---|---|
| `python -m uvicorn src.api.main:app --port 8000` | serve the app and the client |
| `python -m pytest -q` | the whole test suite |
| `python scripts/play_demo.py --players 2 --rounds 3` | play a real game against a running server, printing every frame each seat receives |
| `python scripts/seed.py --wipe-demo` | remove the seeded rows |
| `rm -rf data/ && python scripts/seed.py` | start over from an empty database |

The schema is `CREATE TABLE IF NOT EXISTS` (`src/repositories/schema.py`): a new column does not reach an existing database, so the file is deleted rather than migrated.

## Tests

```bash
python -m pytest -q
```

| Checkout | Result |
|---|---|
| Seeded | **145 passed** |
| Fresh clone, unseeded | **137 passed, 8 skipped** |

The eight skips are in `tests/test_game_flow.py`: those tests draw three listings from one city, and an empty database cannot supply them, so each skips with the server's own `NOT_ENOUGH_LISTINGS` message.

Two fixtures reach the server and they are not interchangeable. `client` runs the app in-process — one socket, but a test can read and set `app.state`. `live` starts a real uvicorn in a subprocess on a free port — two sockets, so fan-out is directly observable, and there is no in-process door to poke.

## Docker

```bash
docker build -t guessbnb .
docker run --rm --name guessbnb -p 8000:8000 -v guessbnb-data:/app/data guessbnb
docker exec guessbnb python scripts/seed.py     # a fresh volume is empty, like a fresh clone
```

Then open **<http://127.0.0.1:8000/>**. For anything beyond a local run, pass `-e GUESSBNB_SECRET=...`.

- The image's `CMD` fixes `--workers 1`. `app.state.rooms` is a dict inside one process, so a second worker is a second registry: a player who created a room on one is told `NO_ROOM` by the other. Running more than one process needs room state shared between them, which this application does not do.
- `data/` and `.env` are excluded by `.dockerignore`; the database arrives as a volume and the secret as an environment variable.
- Use a named volume. The container runs as uid 1000, and a bind mount's permissions depend on the engine — Docker Desktop for Windows creates a missing host directory writable, a root-run Linux daemon creates it root-owned. A named volume is initialised from the image's own `/app/data`, ownership included.
- `docker stop` sends SIGTERM to uvicorn as PID 1 and exits 0; see *Limitations* for what it does not send.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `GUESSBNB_SECRET` | a string literal in `src/config.py` | HS256 signing key. While the fallback is in use, anyone who can read `src/config.py` can mint a token for any account on that host. The value is not required at startup. |

Game rules are constants in `src/config.py`:

| Constant | Value | |
|---|---|---|
| `ROOM_CODE_LENGTH` | 6 | alphabet excludes look-alike characters |
| `ROUNDS_RANGE` | 3–10 | default 5 |
| `MAX_PLAYERS` | 10 | connected players, not seats ever held |
| `ROUND_SECONDS` | 30 | guessing time per round |
| `REVEAL_SECONDS` | 8 | results before the next round opens |
| `PRICE_BAND` | 500–20 000 CZK | listings are drawn from inside it |
| `ROOM_GRACE_SECONDS` | 90 | a room with no connected player is reaped after this |

## Layout

| Path | Responsibility |
|---|---|
| `src/game/state.py` | `Room`: commands in, events out. No socket, database or clock access, so it is testable without a server. |
| `src/game/room.py` | `RoomActor` — one queue, one task, one deadline handle per room — and `RoomSupervisor`, which reaps rooms nobody is connected to. |
| `src/game/protocol.py` | Every inbound command and outbound event as pydantic models. The wire format is defined here. |
| `src/api/ws.py` | `/ws`: which socket a frame arrived on, which sockets the answer belongs to, and the outbound snapshot. No game logic. |
| `src/api/rest.py` | `/api/register`, `/api/login`, `/api/leaderboard`. |
| `src/api/auth.py` | PBKDF2 hashing and HS256 tokens, issued and verified in this repository. |
| `src/game/scoring.py` | The points formula. |
| `src/repositories/` | `aiosqlite` SQL, one module per table, no ORM. |
| `src/static/js/` | `ws.js` reads the wire; `ui.js`, `screens.js`, `lobby.js`, `guess.js` render; `room.js` decides what is visible. |
| `etl/` | `scraper.py` — the pipeline that built the dataset — and its documentation. Nothing under `src/` imports it, and it is not in the Docker image. |
| `docs/` | The six diagrams, and `backend_roadmap.md`, which records the design decisions and their line-level consequences. The assignment brief itself is course material and not published; *What the assignment asked for* summarises it. |

Two invariants carry the game's fairness:

- A round is drawn once at game start, in a single SQL statement including its photos. `ListingPublic` is the only shape a listing takes on the wire and it has no `price` field. Coordinates are rounded to three decimals (≈110 m) at the same point, and map zoom is capped, because a precise pin is a price hint.
- `loop.call_at` in `RoomActor` is the only source of `DeadlineReached`. A deadline carries the round it belongs to and `Room` discards a stale one, so a round advanced early cannot pay out twice.

## What the assignment asked for

The brief itself is course material, so it is not published here. These are the parts of it that shaped the code — a design is only legible against the constraints it was handed, and the reasoning behind every one of these decisions is dated and argued in `docs/backend_roadmap.md`.

**Functional.** Guests and accounts alike may start a single- or multiplayer game; a guest may log in or register; anyone may open the global leaderboard. In the lobby the host copies a room code to share, everyone else joins by typing it, the host picks the city and the number of rounds, a guest chooses a temporary display name, a player may leave, the host may close the room, and the host starts the game — which locks the lobby and opens round one. A round draws a listing matching the filter and shows the whole room its photos and attributes; players submit a price; the round ends and scores **when every player has guessed or the timer expires**; the outcome — real price, opponents' guesses, points for accuracy — goes to everyone and the running totals update. An unexpected disconnect must not freeze the game for the others. After the last round everyone sees the final standings, logged-in players' results are written and their cumulative score re-ranked, and the host may play again, which moves room and players back to the lobby. An ETL script for importing and refreshing the datasets is itself a deliverable.

**Non-functional.** Synchronisation asynchronous and real-time over WebSockets, minimal latency. **No user passwords stored locally**, and access to protected endpoints authorised exclusively by JWT. Python with FastAPI on the back, vanilla JS with Leaflet on the front. SQLite with asynchronous access (`aiosqlite`, WAL) so the event loop is never blocked. Thousands of photographs kept off the application server and out of the database, distributed from S3-compatible object storage. Fully containerised with Docker. Responsive, fully playable on a touchscreen phone.

**Roles.** *Guest* — anonymous, a temporary name, results thrown away on leaving. *User* — authenticated, scores persisted, ranked globally. *Host* — a temporary per-room role held by either, entitled to set the parameters, start, close and restart. That list is closed: transferring the host role is not in it, which is why this application has no host transfer.

What those sentences bought, specifically:

| the sentence | what it became |
|---|---|
| round ends when all have guessed **or** the timer expires | one authoritative clock: `loop.call_at` in `RoomActor` is the only source of a deadline, and both round events carry it on the wire so no client counts its own |
| a disconnect must not freeze the game | `_waiting()` counts connected players only, so a ghost seat never blocks a round; it stays in the roster and scores 0 for the rounds it misses |
| no local passwords, JWT exclusively | the identity boundary in `src/api/auth.py`, which survived the later replacement of the provider untouched — only the external tenant went away |
| photographs served from object storage | `photos.image_url` is only ever forwarded. The application reads, resizes and stores no image |
| Docker is mandatory | `--workers 1`, and with it the honest ceiling of this design: room state is a dict inside one process (see *Docker*) |
| nothing about rate limits, Origin checks, host transfer or replaying missed events | none of them built. *Scope cuts* in `docs/backend_roadmap.md` is the record of exactly that argument |

## Differences from the brief

Both are recorded with their reasoning in `docs/backend_roadmap.md`, whose final section also lists the lines of the brief the finished application contradicts.

1. **Scoring.** The brief specifies a formula whose error term is bounded below by 100 %. The implementation uses `round(100 * exp(-2.3 * |guess - real| / real))`. It returns 100 for an exact guess and reaches 0 past roughly a 230 % error; `tests/test_scoring.py` states the curve's behaviour at the edges, including that a 1 CZK guess outscores a guess four times the true price.
2. **Accounts.** The brief names Auth0. The implementation has no external provider: registration and login are in `src/api/rest.py`, PBKDF2 hashes the password, and a self-issued HS256 JWT carries the subject. `alg` is pinned and `exp` required on decode; no password is stored.

## Limitations

- SIGTERM runs the lifespan shutdown and exits 0, but does not send `room_closed` to connected players; clients fall back to their generic close handler. The event type exists in `protocol.py` and nothing emits it.
- `resume` reattaches a seat from its id alone. The id is a uuid4 the client keeps; `ResumePayload.token` is parsed and never compared against the seat.
- `/api/login` has no rate limiting. The per-attempt cost is one PBKDF2 derivation, and an unknown username costs the same as a wrong password because a dummy hash is verified in its place.
- Map tiles come from OpenStreetMap's public tile server, whose usage policy excludes production and heavy traffic. `src/static/js/screens.js` names the alternatives and where to set them.

## Where the data comes from

The game is played on real listings, and the dataset does not come with the repository.

- `etl/scraper.py` is the pipeline that built it: read a third-party CSV of public listings, pull each listing's gallery off Airbnb, upload the pictures to a Cloudflare R2 bucket, write the `listings` and `photos` rows. It is here as the thing it is — one pass, random over the whole file, interruptible and resumable, with a dry run that touches neither database nor bucket — and [etl/scraper.md](etl/scraper.md) documents it end to end.
- **Neither the CSV nor the bucket is included.** The listing rows are someone else's published data, the photographs belong to the hosts who took them, and reading listing pages that way is against Airbnb's terms of use. The CSV is also tens of megabytes, which git would hold forever. So the repository carries the pipeline and not the produce, and the last section of `etl/scraper.md` states the limits this was run under.
- A checkout with no data still runs and still tests. `scripts/seed.py` writes synthetic listings — hand-written text for real neighbourhoods, prices jittered inside `PRICE_BAND`, coordinates offset by about 100 m, and four hand-drawn SVGs in `src/static/demo/` standing in for photographs. That is what CI seeds and what the suite runs against; neither the image nor the tests reach the network.

## Third-party code

Leaflet 1.9.4 is vendored in `src/static/js/` under the BSD-2-Clause licence, whose unmodified text is at `src/static/js/leaflet-LICENSE`. Its control images are in `src/static/css/images/`, the location `leaflet.css` expects relative to itself. Map tiles and their attribution are OpenStreetMap contributors.

The four hand-drawn SVGs in `src/static/demo/` are mine, under no licence but generous: they exist so that the gallery, the map and the whole test suite work with no network access. Everything said about the real dataset above applies to the photographs it holds, not to this repository.

## Licence

The code in this repository — `src/`, `etl/`, `scripts/`, `tests/` — is MIT, in [LICENSE](LICENSE). The four demo SVGs are MIT with it.

Two things are deliberately not MIT, because you cannot licence what is not yours: the vendored Leaflet stays BSD-2-Clause with its text at `src/static/js/leaflet-LICENSE`, and the listing data and photographs described under *Where the data comes from* are not in this repository at all. A clone of this project therefore ships no dataset, and no permission granted here is a permission to redistribute anybody's listings.
