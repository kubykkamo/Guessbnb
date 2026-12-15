# Guessbnb

A multiplayer guessing game: the server shows a real-looking listing — photos, neighbourhood, a map pin —
and hides its price. Everyone submits a price, the closest wins, and the round closes when every
connected player has guessed or the timer runs out. Rooms are joined by a six-character code, a game is
3–10 rounds, and finished games are written to a global scoreboard.

FastAPI on the back, one WebSocket per player, vanilla ES modules and [Leaflet](https://leafletjs.com/)
on the front, SQLite for storage. The server is the only clock: no client decides when a round ends.

```
                    one browser tab ──┐
                                      ├─ /ws ── RoomActor (one per room, own queue, own timer)
                    another tab ──────┘            │
                                                   ├─ Room         pure state machine, no I/O
                                                   ├─ Bus          fan-out to the right sockets
                                                   └─ SQLite       draw at start, results at the end
```

---

## Getting it running

Python **3.11**. Everything below is from the repository root.

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # macOS / Linux

pip install -r requirements-dev.txt    # the app plus pytest — do this unless you only want to serve
python scripts/seed.py                 # give the database something to play with  <-- required
python -m uvicorn src.api.main:app --port 8000
```

Open **<http://127.0.0.1:8000/>**. "Play solo" is the fastest look at a full game; two tabs in one
browser, joining by the room code, shows the multiplayer parts (a seat appears, a guess moves the
counter, one player leaving does not freeze the round).

**Seed before you play.** A fresh clone has no `data/` directory — it is gitignored — and the app's own
bootstrap creates an *empty* database. Everything starts without complaint, `/api/cities` answers `[]`,
and `start_game` refuses with `NOT_ENOUGH_LISTINGS`. `scripts/seed.py` writes 12 synthetic listings per
city into Prague, Berlin, London and New York, three pictures each. `--help` covers `--per-city`,
`--force` and `--wipe-demo`.

**Do not run with `--reload`.** `--reload` tears down the process on every saved file, and rooms live in
RAM — so every save cancels every deadline in every room mid-round. It is the first thing to try and the
one thing that makes the game look broken when it is not.

| Command | What it does |
|---|---|
| `python -m uvicorn src.api.main:app --port 8000` | serve the app and the client |
| `python -m pytest -q` | the whole test suite |
| `python scripts/play_demo.py --players 2 --rounds 3` | drive a real game against a running server, printing every frame each seat receives |
| `python scripts/seed.py --wipe-demo` | remove the seeded rows again |

### Tests

`python -m pytest -q` → **141 passed** on a seeded checkout. Two fixtures reach the server and they are
not interchangeable: `client` runs the app in-process (one socket, but the test can poke `app.state`),
`live` starts a real uvicorn in a subprocess on a free port (two sockets, so fan-out is genuinely
observable). `live` is why eight tests need a database with listings in it — on an unseeded clone those
eight **skip with a named reason** instead of failing, and the run reads `133 passed, 8 skipped`. Either
number is a pass; the difference is only whether eight of them had anything to draw.

### Docker

```bash
docker build -t guessbnb .
docker run --rm --name guessbnb -p 8000:8000 -v guessbnb-data:/app/data guessbnb
docker exec guessbnb python scripts/seed.py     # the volume starts empty, exactly like a fresh clone
```

Then open **<http://127.0.0.1:8000/>** — the same game, served from the container. Set
`-e GUESSBNB_SECRET=...` for anything that is not a local demo.

One container, `--workers 1` written into the image rather than left to whoever runs it: `app.state.rooms`
is an ordinary dict in this process, so a second worker means a second registry and a player is told
`NO_ROOM` for a room that exists on the other one. `data/` and `.env` are excluded from the image by
`.dockerignore`, so the database arrives as a volume and the secret as an environment variable.

**Why a named volume.** The image runs as an unprivileged user (`uid 1000`), and a bind mount
(`-v "$PWD/data:/app/data"`) puts the host filesystem's permissions between that user and its own
database. Here it worked — Docker Desktop for Windows created the missing `data/` writable and a
registration landed in it — but a Linux engine runs the daemon as root and would create that directory
root-owned, which uid 1000 cannot write into. A named volume is initialised from the image's own
`/app/data`, ownership included, so the command above does not depend on which engine is underneath.
Checked: a container seeded through `guessbnb-data` was removed, and a fresh one on the same volume still
found its database.

### Configuration

| Variable | Default | Notes |
|---|---|---|
| `GUESSBNB_SECRET` | a hardcoded dev string | HS256 signing key. Anything beyond a throwaway local run should set it — with the fallback in place, anyone who can read `src/config.py` can mint a token for any account on that host. A missing value is currently a warning-by-comment, not a startup error; see *Known gaps*. |

Game rules live in one file: `src/config.py` — code length and alphabet, round and reveal seconds, the
price band, max players, the room's grace window. Changing a rule means changing one constant.

Reset completely from everything: `rm -rf data/ && python scripts/seed.py`. The schema is
`CREATE TABLE IF NOT EXISTS` (`src/repositories/schema.py`), so an added column does not reach an
existing database — delete the file rather than migrating by hand.

---

## How it is put together

| Path | Responsibility |
|---|---|
| `src/game/state.py` | `Room` — the state machine. Commands in, events out. Never touches a socket, the database or a real clock, which is why it is testable without a server. |
| `src/game/room.py` | `RoomActor` (one queue, one task, one deadline handle per room) and `RoomSupervisor` (reaps rooms nobody is connected to). |
| `src/game/protocol.py` | Every inbound command and outbound event, as pydantic models. The wire is defined here and nowhere else. |
| `src/api/ws.py` | `/ws`. Which socket a frame arrived on, which sockets the answer belongs to, and the outbound snapshot. No game logic. |
| `src/api/auth.py` | PBKDF2 verifiers and our own HS256 tokens. No external provider. |
| `src/game/scoring.py` | The points formula, and the deviation from the brief it encodes. |
| `src/repositories/` | Raw `aiosqlite` SQL, one module per table, no ORM. |
| `src/static/js/` | `ws.js` reads the wire, `ui.js`/`screens.js`/`lobby.js`/`guess.js` render, `room.js` is the only file that decides what is visible. |
| `docs/` | The assignment brief, the diagrams, and `backend_roadmap.md` — the design record, including what was cut and why. |

A round is drawn once when the game starts (one SQL statement for the whole game, including photos) and
`ListingPublic` is the only shape a listing ever takes on the wire — it has no `price` field, so a price
leak has to be written rather than forgotten. Coordinates are rounded to three decimals (~110 m) in the
same place, and the map's zoom is capped, because a precise pin is a price hint.

---

## Two deliberate deviations from the brief

Both are argued at length in `docs/backend_roadmap.md` rather than hidden here.

1. **Scoring.** The brief's formula makes the dominant strategy "always guess the minimum", because the
   error is bounded below by 100 %. The shipped curve is `round(100 * exp(-2.3 * |guess - real| / real))`.
   `tests/test_scoring.py` documents what the replacement does *and* does not fix: it underflows to 0
   past roughly a 230 % error, and a 1 CZK guess still beats a guess that is four times too high.
2. **Accounts.** The brief names Auth0. There is no external provider: registration and login are ours,
   PBKDF2 for the verifier, HS256 for the token, `alg` pinned and `exp` required on decode. What was
   kept is the boundary the brief actually cares about — a JWT arrives, it maps to a user row, no
   password is stored in SQLite.

## Known gaps

Named here because a reader will find them otherwise.

- **No `SIGTERM` handler yet.** `docker stop` shuts the process down cleanly (the supervisor and every
  room task are stopped in the lifespan shutdown), but it does not broadcast `room_closed` with a
  `server_shutdown` reason to players still connected. The event exists in `protocol.py`; nothing sends
  it. Roadmap #L232's unfinished bullet.
- **`GUESSBNB_SECRET` is not enforced at startup.** See the table above.
- **`resume` reattaches a seat from its id alone.** The id is a `uuid4` the client keeps, not a
  credential — `ResumePayload.token` is accepted and never compared to the seat. The file says so at
  the point where it would matter.
- **No rate limiting on `/api/login`.** The only brute-force cost is the key derivation itself, plus a
  dummy hash so a wrong username costs what a wrong password costs.
- **Map tiles come from OpenStreetMap's public server**, which its usage policy rules out for real
  traffic. Fine for development; `src/static/js/screens.js` explains what to swap and where.

## Third-party code

Leaflet 1.9.4 is vendored in `src/static/js/` (no CDN, no build step) under the BSD-2-Clause licence,
whose unmodified text is kept beside it at `src/static/js/leaflet-LICENSE`. Its control images are under
`src/static/css/images/`, positioned there because `leaflet.css` references them relative to itself.
Map tiles and attribution are OpenStreetMap contributors.

The listing photos a *seeded* database serves are four hand-drawn SVGs in `src/static/demo/`. The real
dataset those rows stand in for — 2,000 listings, ~12,800 photos — was built by an ETL script kept
outside this repository, uploading to an R2 bucket; `photos.image_url` in the development database points
at that bucket, and nothing in the image or the test suite depends on it.
