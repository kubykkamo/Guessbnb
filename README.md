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

The seeded rows are synthetic: hand-written listings for real neighbourhoods, prices jittered inside the price band, coordinates offset by about 100 m, pictures cycling through four SVGs in `src/static/demo/`. The dataset they stand in for is described under *Third-party code*.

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
| Seeded | **144 passed** |
| Fresh clone, unseeded | **136 passed, 8 skipped** |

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
| `docs/` | The assignment brief, the diagrams, and `backend_roadmap.md`, which records the design decisions and their line-level consequences. |

Two invariants carry the game's fairness:

- A round is drawn once at game start, in a single SQL statement including its photos. `ListingPublic` is the only shape a listing takes on the wire and it has no `price` field. Coordinates are rounded to three decimals (≈110 m) at the same point, and map zoom is capped, because a precise pin is a price hint.
- `loop.call_at` in `RoomActor` is the only source of `DeadlineReached`. A deadline carries the round it belongs to and `Room` discards a stale one, so a round advanced early cannot pay out twice.

## Differences from the brief

Both are recorded with their reasoning in `docs/backend_roadmap.md`, whose final section also lists the lines of that document the finished application contradicts.

1. **Scoring.** The brief specifies a formula whose error term is bounded below by 100 %. The implementation uses `round(100 * exp(-2.3 * |guess - real| / real))`. It returns 100 for an exact guess and reaches 0 past roughly a 230 % error; `tests/test_scoring.py` states the curve's behaviour at the edges, including that a 1 CZK guess outscores a guess four times the true price.
2. **Accounts.** The brief names Auth0. The implementation has no external provider: registration and login are in `src/api/rest.py`, PBKDF2 hashes the password, and a self-issued HS256 JWT carries the subject. `alg` is pinned and `exp` required on decode; no password is stored.

## Limitations

- SIGTERM runs the lifespan shutdown and exits 0, but does not send `room_closed` to connected players; clients fall back to their generic close handler. The event type exists in `protocol.py` and nothing emits it.
- `resume` reattaches a seat from its id alone. The id is a uuid4 the client keeps; `ResumePayload.token` is parsed and never compared against the seat.
- `/api/login` has no rate limiting. The per-attempt cost is one PBKDF2 derivation, and an unknown username costs the same as a wrong password because a dummy hash is verified in its place.
- Map tiles come from OpenStreetMap's public tile server, whose usage policy excludes production and heavy traffic. `src/static/js/screens.js` names the alternatives and where to set them.

## Third-party code

Leaflet 1.9.4 is vendored in `src/static/js/` under the BSD-2-Clause licence, whose unmodified text is at `src/static/js/leaflet-LICENSE`. Its control images are in `src/static/css/images/`, the location `leaflet.css` expects relative to itself. Map tiles and their attribution are OpenStreetMap contributors.

The pictures a seeded database serves are four hand-drawn SVGs in `src/static/demo/`, so the gallery works with no network access. The development database's 2,000 listings and ~12,800 photos came from an ETL script kept outside this repository, which uploaded to an R2 bucket; `photos.image_url` in that database points at the bucket. Neither the image nor the test suite depends on it.
