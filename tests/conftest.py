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
from src.game.state import Player, Room

REPO_ROOT = Path(__file__).resolve().parents[1]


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