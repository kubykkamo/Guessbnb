"""How a test talks to the server. F2 step 6.

Two worlds, because one cannot do the job — see the fixtures in `conftest.py`:

    TestClient   same process as the app, so a test can read and write `app.state` between
                 frames. But ONE socket per test.
    live         a real uvicorn in a subprocess, two sockets, one event loop, real fan-out.

Everything in here takes an explicit deadline. The first time F2's fan-out was ever checked, a
`receive_json()` that never returned sat for twenty-two minutes before anything said so
(devlog `2026-11-29-04`). A test should fail in two seconds and name what it did see, so every
helper below raises `AssertionError` with the received frame in the message rather than
returning `None` and letting the next line confuse the reader.
"""

import asyncio
import contextlib
import json

import websockets

TIMEOUT = 2.0      # a lobby event lands in microseconds; 2 s is already a generous fail
SILENCE = 0.6      # how long "nothing arrives" has to look like nothing before we believe it


# --- the wire ----------------------------------------------------------------------

def frame(t: str, **data) -> str:
    """One envelope, `{"t", "seq", "data"}` (#L94). Inbound `seq` is 0 and ignored: the counter
    is outbound-only, minted per room by `_next_seq`.
    """
    return json.dumps({"t": t, "seq": 0, "data": data})


async def send(ws, t: str, **data) -> None:
    await ws.send(frame(t, **data))


@contextlib.asynccontextmanager
async def connect(url: str):
    """A raw socket to the live server. `ping_interval=None` so the test's own keepalives never
    appear as traffic; `open_timeout` so a server that never started fails here, not later.
    """
    async with websockets.connect(url, open_timeout=TIMEOUT, ping_interval=None) as ws:
        yield ws


# --- arranging, with the one check each cannot do without ---------------------------

async def create_room(ws, display_name: str) -> str:
    """Open a room on this socket and hand back its code.

    No drain afterwards, and that is recent: the creator used to receive its own
    `player_joined`, which every test then had to skip over. Since the bus learned to exclude
    (devlog `2026-11-30-01`) the first event on a fresh socket is `room_joined` and nothing else.
    """
    await send(ws, "create_room", display_name=display_name)
    evt = await recv(ws)
    assert evt["t"] == "room_joined", f"create_room answered {evt['t']} instead of room_joined"
    return evt["data"]["room_state"]["code"]


async def join_room(ws, code: str, display_name: str) -> dict:
    """Seat a second player. Returns the `room_joined` payload; the peer's `player_joined` is
    the test's business, and it arrives on the OTHER socket.
    """
    await send(ws, "join_room", code=code, display_name=display_name)
    return await recv(ws)


def force_phase(client, code: str, phase) -> None:
    """Put a room where no F2 command can take it, so the guard that reads the phase is testable.

    This is the answer to step 6's `4003` paradox: `start_game` is not an F2 command, so a room
    cannot leave `LOBBY` by itself — but `TestClient` shares this process's app object, so the
    test may move the phase by hand and then ask the socket what happens. Reachable ONLY from
    inside the process: against the `live` server there is no such door, which is the honest
    limit of this test — it proves the guard, not the F3 code that will one day set the phase.
    """
    client.app.state.rooms[code].phase = phase


# --- asserting ---------------------------------------------------------------------

async def recv(ws, timeout: float = TIMEOUT) -> dict:
    """The next event as a dict. Fails the test, loudly, if the socket goes quiet or dies."""
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout)
    except asyncio.TimeoutError:
        raise AssertionError(f"nothing arrived within {timeout}s") from None
    except websockets.ConnectionClosed as e:
        code = (e.rcvd.code if e.rcvd else None) or e.code
        raise AssertionError(f"socket closed with {code} before the next event") from None
    return json.loads(raw)


async def recv_type(ws, timeout: float = TIMEOUT) -> str:
    """Just the `t` of the next event, for when the payload is not what is under test."""
    return (await recv(ws, timeout))["t"]


async def recv_nothing(ws, timeout: float = SILENCE) -> None:
    """Assert silence, which three acceptance bullets turn on: a refusal must not reach the
    peers, and a neighbouring room must not receive another room's lobby at all.
    """
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout)
    except asyncio.TimeoutError:
        return
    raise AssertionError(f"expected silence for {timeout}s, received {raw}")


async def recv_closed(ws, timeout: float = TIMEOUT) -> tuple[int, str]:
    """The close code and reason the server sent — the only channel a WebSocket has for a
    refusal with a *why*, since there are no status codes on this wire (#L129).
    """
    try:
        await asyncio.wait_for(ws.recv(), timeout)
    except websockets.ConnectionClosed as e:
        code = (e.rcvd.code if e.rcvd else None) or e.code
        reason = e.rcvd.reason if e.rcvd else ""
        return code, reason
    except asyncio.TimeoutError:
        raise AssertionError(f"socket stayed open for {timeout}s; expected a close") from None
    raise AssertionError("expected the socket to close, and an event arrived instead")


def assert_no_price_leak(snapshot: dict, _path: str = "", *, top_level_only=()) -> None:
    """Walk a `room_state` snapshot and prove no price-bearing key survived the redaction.

    The snapshot is the security boundary of the whole game (#L127, Q-005) and in F2 it leaks on
    the FIRST frame, not in F3: `room_joined` carries `room_state` before any round exists, so a
    `vars(room)` here would ship `draw` and `listing.price` to every client — and that was the first
    trap on the register, because it meant F2 leaked and not only F3. Walking keys rather than
    asserting one shape means the test still holds when
    F3 adds real fields.

    `top_level_only` exempts names, and only as a key of the value handed in — never deeper. It
    exists for one of them: F3 step 0 named the sanctioned public read model's field `listing`, on
    `round_started`, so the name this walk used to refuse is now the name the game is required to
    send. An exemption by NAME is only safe next to a whitelist of SHAPE, which is why
    `test_no_price_leak.py` pairs it with `set(payload["listing"]) == set(ListingPublic.model_fields)`
    — `price` cannot come back inside a key that is allowed, because the keys themselves are pinned.
    """
    banned = {"price", "draw", "listing", "listings", "answer", "correct"}
    if top_level_only:
        # Exempt at THIS level and then consume the exemption, so it cannot travel down with the
        # recursion. Keyed on the argument rather than on `_path` being empty because callers pass a
        # label here for the failure message ("frame[round_started]"), and a label is not a depth.
        banned -= set(top_level_only)
        top_level_only = ()
    if isinstance(snapshot, dict):
        for key, value in snapshot.items():
            assert key not in banned, f"leaked {key!r} at {_path or 'room_state'}: {value!r}"
            assert_no_price_leak(value, f"{_path or 'room_state'}.{key}", top_level_only=top_level_only)
    elif isinstance(snapshot, list):
        for i, item in enumerate(snapshot):
            assert_no_price_leak(item, f"{_path or 'room_state'}[{i}]", top_level_only=top_level_only)
