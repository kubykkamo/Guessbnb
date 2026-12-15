"""The entry point: one process, one DB connection, one room registry, the client's static files.

Run it as `uvicorn src.api.main:app` — see README.md for the rest. What this file owns is the shape of
the running system, and two facts about that shape are load-bearing enough to belong here rather than
only in a table in a doc:

**`--workers 1` is a ceiling, not a preference.** `app.state.rooms`, `.actors` and `.seqs` are ordinary
dicts in this process, and a room lives in RAM (the decision at `models/__init__.py`'s "the game itself
lives only in RAM", and the reason a restart is allowed to kill a game in progress). Start four workers
and you get four independent registries behind one port: the player who created a room on worker 2 is
told `NO_ROOM` by worker 3, and no amount of retrying fixes it. Scale is deliberately not this
project's problem — the roadmap's answer is one container and `Bus` sitting in front of the registry so
a future swap to a shared broker touches game logic nowhere.

**Everything in `lifespan` is per-process, once.** One connection (aiosqlite, WAL), one bus, one
supervisor sweeping every five seconds. `--reload` is not a development convenience here either: it
tears this all down on every save, which cancels every deadline in every room mid-round (README says
the same, because it is the first thing a newcomer does).

Two endpoints are declared here on `app` rather than in `rest.py`, and `rest.py` argues at length for
that file being where endpoints belong: `/healthz` is the readiness gate the `live` test fixture polls
before it will talk to the server, and `/api/cities` is read before a room exists — neither has anything
to do with auth or the game, and both must answer for a process that has not seen a single socket.
"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from src.game.bus import InProcessBus
from src.game.room import RoomSupervisor
from src.repositories import listing_repository
from src.repositories.db import connect


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.conn = await connect()      # one connection for the process; see db.py
    app.state.bus = InProcessBus()
    app.state.rooms = {}
    app.state.seqs = {}   # room_code -> last event number (#L94); see api/ws.py _next_seq
    app.state.actors = {}

    # #L166 asked for this on app.state back in F0 and F1..F3 got by without it. Built AFTER the
    # four registries because it is handed them by reference — it reaps rooms out of them, and it
    # must be looking at the same dicts ws.py writes to, not copies.
    app.state.supervisor = RoomSupervisor(app.state.rooms, app.state.actors,
                                          app.state.seqs, app.state.bus)
    app.state.supervisor.start()

    try:
        yield
    finally:
        # Before the DB: `shutdown` stops the sweep and every room task, and a room task torn down
        # after the connection is closed would be an actor failing on its way out. F6's SIGTERM
        # handler belongs here too, with a `room_closed` for each room (#L75).
        app.state.supervisor.shutdown()
        await app.state.conn.close()


app = FastAPI(title="Guessbnb API", lifespan=lifespan)

from src.api import rest, ws
app.include_router(ws.router)
# Registered here, BEFORE the static mounts at the bottom, because Starlette matches in order and the "/"
# mount answers anything that reaches it. One line that `main.py` is not on #L219's Change list for: the
# card names `src/api/rest.py` as the file to add and never says how its router gets to the app, which is
# the same shape of omission #L191 records for F2's `PeerLeft` — a phase card that lists the destination
# and not the wire to it.
app.include_router(rest.router)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness probe. Deliberately answers without touching the database: it says the process is up
    and serving, which is the question the `live` fixture is asking when it polls this before it will
    open a socket. A DB that is locked or empty still answers 200 — `/api/cities` returning `[]` is how
    that condition is reported, not a failure of liveness."""
    return {"status": "ok"}


@app.get("/api/cities")
async def get_cities(request: Request) -> dict[str, list[str]]:
    """The cities the draw can actually supply, which is exactly the host's choices.

    The lobby fills its dropdown from here rather than from a list typed into the client, because a
    hardcoded copy is how a lobby ends up offering a city where `start_game` then answers
    `NOT_ENOUGH_LISTINGS`. Empty means the database has no listings — a fresh clone that has not been
    seeded (`python scripts/seed.py`, README).
    """
    cities = await listing_repository.list_cities(request.app.state.conn)
    return {"cities": cities}


# ---- the client -------------------------------------------------------------
#
# Two documents in src/templates (index.html, room.html) and their assets in src/static
# (css/ and js/, with Leaflet's own images under css/images/). `html=True` on the "/" mount is what makes `/` mean index.html and
# `/room.html` just work. No Jinja, and that is not laziness — jinja2 is not even installed, and an
# endpoint that could render a listing server-side would be a SECOND path out of the database for a
# price to travel along. ListingPublic on the `round_started` frame is the one redaction boundary
# this project has (#L127), and the client gets nothing that did not cross it. If templates ever
# want real placeholders, `pip install jinja2` and swap the mount for Jinja2Templates.
#
# LAST in the module on purpose: Starlette matches in order, so /ws and /api/... above win and the
# "/" mount only sees what they refused. The price is that an unknown path now answers with
# static-files 404 text rather than FastAPI's JSON 404.
TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# /static is mounted BEFORE the "/" mount, which is not a style choice: a Mount matches by prefix and
# "/" matches everything, so a route registered after it could never be reached. Everything the pages
# reference — app.css, leaflet.css, leaflet.js, the client's ES modules — is served from here.
#
# Leaflet 1.9.4 is vendored rather than CDN'd (BSD-2-Clause, licence kept beside it at
# src/static/js/leaflet-LICENSE): no build step, which is what "čistě na Vanilla JS" implies, and no
# third-party request at page-load time except for the map tiles themselves. Its control images live at
# src/static/css/images/ — under css/, not beside it, because leaflet.css url()s them relative to
# itself and moving them would mean editing a vendored file. Three of the five are never fetched: the
# pin is an L.circleMarker (screens.js explains why), and nothing builds a layers control.
if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="assets")

app.mount("/", StaticFiles(directory=TEMPLATES_DIR, html=True), name="static")