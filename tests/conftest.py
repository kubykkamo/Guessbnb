import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
import aiosqlite
from fastapi.testclient import TestClient
from src.api.main import app
from src.config import PRICE_BAND
from src.game.state import Player, Room
from tests.wsclient import recv          # used by Tap, which F4 moved in from test_game_flow

REPO_ROOT = Path(__file__).resolve().parents[1]


# --- two helpers more than one file needs (F3 step 8) ---------------------------------
#
# `CountingConn` came from `test_draw_listings.py`, whose own note asked for exactly this move
# rather than writing the meter twice. `seed_city` is the coarse version of that file's
# `add_listing`: "make this city big enough to host a game". The fine-grained one stays where the
# gallery-order and photo-folding tests need it, because a fixture nobody can add a photo to is a
# fixture those tests would have to work around.

class CountingConn:
    """Counts SQL statements by standing in front of the connection.

    The query budget (#L204) is a claim about statements, so the only honest meter is one the code
    under test cannot route around. `__getattr__` forwards the rest, which is what keeps the wrapper
    invisible to code that also commits or reads `lastrowid` off a returned cursor — a meter that
    changed how the code behaved would be measuring itself.
    """

    def __init__(self, conn):
        self.conn, self.n = conn, 0

    async def execute(self, *args, **kwargs):
        self.n += 1
        return await self.conn.execute(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.conn, name)


async def seed_city(conn, city: str, n: int, *, first_price: float = 900.0, photos: int = 1) -> None:
    """`n` listings in `city`, every one inside `PRICE_BAND` and each with `photos` pictures.

    Prices step by 100 so two listings can never share one, which is what makes "did the same flat
    come back twice" answerable from the frames alone. `connect(":memory:")` already ran the schema;
    `data/` stays untouched, as #L260 requires.
    """
    lo, _hi = PRICE_BAND
    for i in range(n):
        price = min(first_price + 100 * i, _hi)
        cursor = await conn.execute(
            "INSERT INTO listings (external_id, city, country, name, property_type, room_type,"
            " accommodates, reviews_count, price)"
            " VALUES (?, ?, 'Czechia', ?, 'Entire home', 'Entire home/apt', 2, 0, ?)",
            (f"{city.lower()}-{i}", city, f"{city} flat {i}", price))
        listing_id = cursor.lastrowid
        for order in range(1, photos + 1):
            await conn.execute(
                "INSERT INTO photos (listing_id, image_url, display_order) VALUES (?, ?, ?)",
                (listing_id, f"https://r2.test/{city.lower()}-{i}-{order}.jpg", order))
    await conn.commit()


class Tap:
    """A `live` socket that reads forward to the frame it wants and remembers the rest. Having a
    deadline is the entire reason it exists.

    Moved here from `test_game_flow.py` by F4, which is its second user — the same move
    `CountingConn`'s note above asks for rather than writing the meter twice.

    Reading forward rather than expecting an exact sequence is deliberate: `guess_ack` and
    `guess_count` for one guess are ordered per recipient, not globally, so a test that pinned the
    order would be testing the bus's queueing rather than the game. What is NOT tolerant is the
    absence of the frame — that fails here, naming every frame it did see.

    Which fixture the caller is on is not a preference. A `TestClient` read is a blocking call with
    NO timeout, so when a mutation check neutered `state.py`'s token guard, test_game_flow HUNG for
    ninety seconds instead of failing: a refused guess stops producing frames, and "no frame will
    ever come" is invisible to a reader that has none. `live` + this fail in seconds and name what
    they saw, which is why conftest built that second world at all (devlog `2026-11-29-04`,
    twenty-two minutes of nothing).
    """

    def __init__(self, ws):
        self.ws, self.seen = ws, []

    async def until(self, *wanted, within: float = 6.0) -> dict:
        deadline = time.monotonic() + within
        while True:
            event = await recv(self.ws, timeout=max(0.1, deadline - time.monotonic()))
            self.seen.append(event)
            if event["t"] in wanted:
                return event
            if deadline - time.monotonic() <= 0:
                raise AssertionError(
                    f"none of {wanted} within {within}s; saw {[e['t'] for e in self.seen]}")

    def count(self, kind: str) -> int:
        return sum(1 for event in self.seen if event["t"] == kind)


class StubActor:
    """Just enough of a `RoomActor` for `RoomSupervisor` tests: it records that it was stopped.

    The supervisor's whole job is to reach an actor and stop it, so a fake that cannot answer
    "were you stopped?" would leave the one thing worth asserting unasserted. It has no queue, no
    task and no timer, which is also a statement: the supervisor touches none of those, it calls
    `stop()` and nothing else.
    """

    def __init__(self):
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class FakeClock():
    def __init__(self):
        self._current_time_ms: float = 0.0


    def now(self) -> int:
        return int(self._current_time_ms)

    def advance(self, seconds: float):
        self._current_time_ms += seconds * 1000

@pytest.fixture
def clock():
    return FakeClock()
        
@pytest.fixture
async def seed_listings():
    db = await aiosqlite.connect(":memory:")

    await db.execute("""
    CREATE TABLE LISTINGS (
    id TEXT PRIMARY KEY,
    city TEXT,
    price INTEGER
    );
    """
    )

    await db.execute("INSERT INTO listings VALUES ('1', 'Prague', '2500')")
    await db.execute("INSERT INTO listings VALUES ('2', 'Prague', '2300')")
    await db.commit()

    return db

@pytest.fixture
def room_with_two_players(clock):


    host = Player(player_id="p1", display_name="Pepa", is_host=True, connected=True, score=0)
    guest = Player(player_id="p2", display_name="Franta", is_host=False, connected=True, score=0)

    room = Room(room_code="TEST", clock=clock, players={"p1": host, "p2": guest})

    return room


# --- F2 step 6: two ways to reach a socket -----------------------------------------
#
# `client` and `live` are not interchangeable, and picking wrong looks like a bug in the game:
#
#   client   same process as the app. A test can read and write app.state between frames, which
#            is how a room gets forced out of LOBBY. ONE socket per test — each
#            websocket_connect context runs its own portal on its own event loop, so a
#            put_nowait aimed at a second socket cannot wake it (devlog 2026-11-29-04). A test
#            that needs "A sees B" written against `client` hangs until it times out, and the
#            hang reads exactly like a broken bus. Worse: TWO OVERLAPPING contexts do not just
#            ignore each other — exiting the second one tears the FIRST socket down, so the test
#            dies in anyio's ClosedResourceError on the way out and never runs its asserts
#            (measured 2026-12-01). Sequential sockets are fine: open, close, open the next.
#
#   live     a real uvicorn in a subprocess, driven by `websockets` (dev dependency, already
#            installed). Two sockets, ONE event loop, so fan-out is real. This is the fixture
#            scripts/soak.py was meant to grow into; soak was cut on 2026-11-29, so concurrent
#            coverage rests on this file and nothing else.

@pytest.fixture
def client():
    """The app in this process. Function-scoped on purpose: entering the context manager runs
    lifespan(), so every test gets a fresh bus, a fresh room registry and a fresh seq counter.
    Skipping the `with` leaves app.state empty and the endpoint dies on an AttributeError that
    has nothing to do with what is under test.
    """
    with TestClient(app) as test_client:
        yield test_client


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))       # port 0 = the OS picks one nobody is holding
        return probe.getsockname()[1]


@pytest.fixture(scope="session")
def live():
    """Start one uvicorn for the whole session, yield its ws:// URL, stop it afterwards.

    Session-scoped because a process costs about a second and no test here can see another
    test's rooms anyway — every test creates its own room, and room codes are random.
    `--reload` deliberately absent: it would wipe the in-memory registry on any save.
    """
    port = _free_port()
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.api.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    health = f"http://127.0.0.1:{port}/healthz"
    deadline = time.monotonic() + 25
    try:
        while time.monotonic() < deadline:
            if server.poll() is not None:      # died on import: show the traceback, not a timeout
                raise RuntimeError(
                    f"uvicorn exited with {server.returncode}:\n{server.stdout.read()}")
            try:
                urllib.request.urlopen(health, timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError(f"uvicorn never answered {health}")

        yield f"ws://127.0.0.1:{port}/ws"
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()