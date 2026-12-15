"""Lobby and connection-level wire tests.

    client   in-process, one socket, may touch app.state
    live     subprocess uvicorn, many sockets, real fan-out

Read conftest.py's header before adding a test here: using `client` for a two-socket assertion does not
fail, it hangs until the deadline and then looks like a broken bus.

Tests arrange and act and `tests/wsclient.py` holds the asserts, so a failure can say whether the game is
wrong or the reading of it is.
"""
from contextlib import AsyncExitStack

import pytest
from starlette.websockets import WebSocketDisconnect

from src.config import MAX_PLAYERS
from src.game.state import Phase
from tests.wsclient import (assert_no_price_leak, connect, create_room, force_phase, join_room,
                            recv, recv_closed, recv_nothing, recv_type, send)


# --- the 4003 paradox, resolved by forcing the phase -------------------------------

def test_joining_a_running_room_is_refused_with_4003(client):
    """`force_phase` proves the guard rather than the route to it. The guard is real code and the phase is
    a field, so the test moves the field and the socket learns what a running room says to a latecomer;
    the `live` tests reach that same phase by playing.
    """
    # One socket at a time, sequentially. Two overlapping websocket_connect contexts on one
    # TestClient do not merely fail to talk to each other (that is devlog 2026-11-29-04) —
    # tearing the second one down takes the FIRST socket with it, and the test then dies in
    # anyio's ClosedResourceError while unwinding, never reaching its own asserts. Measured
    # 2026-12-01 while writing this test.
    with client.websocket_connect("/ws") as host:
        host.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        code = host.receive_json()["data"]["room_state"]["code"]

    # The host hangs up and the room outlives it, because nothing reaps a room whose last
    # socket left — RoomSupervisor is F4's. When that TTL lands, THIS TEST MUST CHANGE (seat a
    # second player and keep them connected), or it will quietly be pointing at a room that no
    # longer exists and passing on a KeyError-free path to nowhere.
    force_phase(client, code, Phase.ROUND_OPEN)

    with client.websocket_connect("/ws") as late:
        late.send_json({"t": "join_room", "seq": 0,
                        "data": {"code": code, "display_name": "late"}})

        with pytest.raises(WebSocketDisconnect) as refused:
            late.receive_json()

    # accept, then hang up with a reason — there are no status codes on this wire, so a close
    # code is the ONLY way to tell a client why it was turned away (#L129)
    assert refused.value.code == 4003, "a running room must answer 4003, not an error event"
    assert refused.value.reason == "room already running"

    # refused BEFORE seating anyone — the same rule 4004 obeys. State is the honest place to
    # check it: the socket that was turned away cannot be asked anything, by definition.
    roster = client.app.state.rooms[code].players
    assert [p.display_name for p in roster.values()] == ["host"], \
        f"the refused join seated someone: {list(roster)}"


# --- the fixture proving itself, on the acceptance bullet F2 is graded by -----------

async def test_closing_a_connection_announces_player_left(live):
    """Acceptance bullet 2, now a test instead of something I did by hand on 30 Nov. Needs
    `live`, not `client`: the whole bullet is about one socket seeing another socket die.
    """
    async with connect(live) as host, connect(live) as guest:
        code = await create_room(host, "host")
        assert (await join_room(guest, code, "guest"))["t"] == "room_joined"
        assert await recv_type(host) == "player_joined"       # bullet 1, on the way past

        await guest.close()                                   # closing a tab: no leave_room

        left = await recv(host)
        assert left["t"] == "player_left"
        assert left["data"]["display_name"] == "guest"
        assert left["seq"] > 0, "player_left is a room event and must carry a real seq"

        # the peer must still be able to play: a goodbye that kills the room is the failure
        # this bullet exists to catch
        await send(host, "set_settings", city="Prague", rounds=5)
        assert await recv_type(host) == "lobby_updated"


# --- the single-socket checks, all on `client` --------------------------------------
#
# One socket at a time, sequentially, never overlapping — conftest's two-worlds note explains why a
# second overlapping TestClient context tears the first one down. Anything that needs "A sees B" lives
# further down on `live`. The comment above each test says which claim it is the proof for; the ones
# with a `#` note have a trap or a history behind them.

def test_room_joined_snapshot_holds_no_price(client):
    with client.websocket_connect("/ws") as host:
        host.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        msg = host.receive_json()
    assert msg["t"] == "room_joined"
    assert_no_price_leak(msg["data"]["room_state"])


#     * junk frame -> error[BAD_MESSAGE], socket stays open, next command still answered

def test_junk_frame_results_error_then_continues(client):
    with client.websocket_connect("/ws") as user:
        user.send_json("312321321")
        msg1 = user.receive_json()
        user.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        msg2 = user.receive_json()
        
    assert msg1["t"] == "error"
    assert msg1["data"]["code"] == "BAD_MESSAGE"
    assert msg2["t"] == "room_joined"


#     * join_room on an unknown code -> error, and the socket is NOT closed

def test_join_unknown_room_does_not_close_socket(client):
    with client.websocket_connect("/ws") as user:
        user.send_json({"t": "join_room", "seq": 0, "data": {"code": "ABCDEF", "display_name": "guest"}})
        msg = user.receive_json()

        user.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        msg2 = user.receive_json()
    assert msg["t"] == "error"
    assert msg["data"]["code"] == "NO_ROOM"
    assert msg2["t"] == "room_joined"

#     * create_room twice on one socket -> error[ALREADY_SEATED]

def test_create_room_twice_error(client):
    with client.websocket_connect("/ws") as user:
        user.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        user.receive_json()
        user.send_json({"t": "create_room", "seq": 1, "data": {"display_name": "host"}})
        msg = user.receive_json()

    assert msg["t"] == "error"
    assert msg["data"]["code"] == "ALREADY_SEATED"

#     * set_settings x3 -> seq strictly increasing with no gaps   # F4's "0 gaps" starts here

def test_set_settings_3x_seq_increases(client):
    with client.websocket_connect("/ws") as user:
        user.send_json({"t": "create_room", "seq": 0, "data": {"display_name": "host"}})
        user.receive_json()
        user.send_json({"t": "set_settings", "seq": 0, "data": {"city": "Prague", "rounds" : 4}})
        msg1 = user.receive_json()
        user.send_json({"t": "set_settings", "seq": 0, "data": {"city": "Prague", "rounds" : 3}})
        msg2 = user.receive_json()
        user.send_json({"t": "set_settings", "seq": 0, "data": {"city": "Prague", "rounds" : 6}})
        msg3 = user.receive_json()

    seq1 = msg1["seq"]
    seq2 = msg2["seq"]
    seq3 = msg3["seq"]

    assert seq2 == seq1 + 1
    assert seq2 == seq3 - 1


# --- the live half: sockets that are alive at the same moment ---------------------

async def test_full_room_refuses_the_next_player_with_4004(live):
    """Refusing someone is a close, not an error event: a WebSocket has no status codes, so saying "room
    full" means accepting the upgrade and hanging up with a reason. Checked before seating anyone.

    It cannot be written against `client`: MAX_PLAYERS counts connected players, and every socket a
    TestClient test closes leaves a `connected=False` ghost, so an in-process test cannot fill a room.
    """
    async with AsyncExitStack() as seats:
        host = await seats.enter_async_context(connect(live))
        code = await create_room(host, "host")
        for i in range(MAX_PLAYERS - 1):
            guest = await seats.enter_async_context(connect(live))
            await join_room(guest, code, f"p{i}")

        late = await seats.enter_async_context(connect(live))
        await send(late, "join_room", code=code, display_name="one too many")

        assert await recv_closed(late) == (4004, "room full")


async def test_resuming_into_a_full_room_is_refused(live):
    """The 4004 test's twin, with the step that was missing: a ghost seat coming back on `resume`.

    `join_room` caps connected players and `resume` did not, so a churned room could go past
    MAX_PLAYERS once its ghosts returned. That is not cosmetic: `guess_count` is bounded by MAX_PLAYERS,
    and a frame `_wire` cannot build drops the whole event batch it sits in — the round's reveal with
    it — so the room keeps scoring while every player stares at a countdown that never resolves.

    The refusal is an error frame and not a close, because the returning player still holds a seat and
    the socket; that is what `room.js` falls back on. Asserted by reusing the same socket afterwards.
    """
    async with AsyncExitStack() as seats:
        host = await seats.enter_async_context(connect(live))
        code = await create_room(host, "host")
        for _ in range(MAX_PLAYERS - 2):
            guest = await seats.enter_async_context(connect(live))
            await join_room(guest, code, "guest")

        # One seat hangs up, and its `player_id` is the only thing a `resume` will be handed.
        away = await seats.enter_async_context(connect(live))
        ghost = (await join_room(away, code, "away"))["data"]["you"]["player_id"]
        await away.close()

        # The host's `player_left` is the synchronisation: without waiting for it this races the
        # server noticing the death, and a room that is not yet full admits the replacement anyway.
        for _ in range(MAX_PLAYERS):
            frame = await recv(host)
            if frame["t"] == "player_left" and frame["data"]["player_id"] == ghost:
                break
        else:
            raise AssertionError("the departure never reached the host")

        replacement = await seats.enter_async_context(connect(live))
        await join_room(replacement, code, "replacement")      # takes the freed slot, so it is legal

        returner = await seats.enter_async_context(connect(live))
        await send(returner, "resume", player_id=ghost)
        refused = await recv(returner)
        assert refused["t"] == "error", f"`resume` into a full room answered {refused['t']}"
        assert refused["data"]["code"] == "ROOM_FULL", refused["data"]

        await send(returner, "resume", player_id="no-such-seat")
        assert (await recv(returner))["data"]["code"] == "NOT_SEATED", "the socket died on the refusal"


async def test_settings_from_the_host_reach_both_sockets_identically(live):
    """The equal `seq` is the real content of the test, not the city name: one event, one number, two
    sockets. Two sockets reading 5 and 6 would mean the room emitted the event twice.
    """
    async with connect(live) as host, connect(live) as guest:
        code = await create_room(host, "host")
        await join_room(guest, code, "guest")
        await recv(host)                                   # player_joined, bullet 1

        await send(host, "set_settings", city="Prague", rounds=5)
        mine = await recv(host)
        theirs = await recv(guest)

        assert mine["t"] == theirs["t"] == "lobby_updated"
        assert mine["seq"] == theirs["seq"], "fan-out reuses one event; two numbers = two emits"
        assert mine["data"]["settings"]["city"] == "Prague"
        assert mine["data"]["settings"]["rounds"] == 5
        assert [p["display_name"] for p in mine["data"]["players"]] == ["host", "guest"]


async def test_a_refusal_is_private_and_harmless(live):
    """Acceptance bullet 4, both halves. "returns `error` without crashing the game" is two
    claims: the peers see NOTHING (so a refusal cannot be used to spam someone's lobby), and the
    room goes on working afterwards.
    """
    async with connect(live) as host, connect(live) as guest:
        code = await create_room(host, "host")
        await join_room(guest, code, "guest")
        await recv(host)

        await send(guest, "set_settings", city="Brno", rounds=3)

        refused = await recv(guest)
        assert refused["data"]["code"] == "NOT_HOST"
        assert refused["seq"] == 0, "an error is not a room event, so #L94's counter must not move"
        await recv_nothing(host)                           # and the socket stays open: no close

        await send(host, "set_settings", city="Brno", rounds=3)
        assert await recv_type(host) == "lobby_updated"    # the room is still alive
        assert await recv_type(guest) == "lobby_updated"


async def test_leave_room_announces_and_hangs_up(live):
    """The tidy goodbye, as distinct from a vanished tab: the difference is who ends up in the roster.
    `leave_room` drops out of the bus; a dead tab stays seated at `connected=False` until the grace window
    reaps it.
    """
    async with connect(live) as host, connect(live) as guest:
        code = await create_room(host, "host")
        await join_room(guest, code, "guest")
        await recv(host)

        await send(guest, "leave_room")

        assert await recv_closed(guest) == (1000, "left room")
        left = await recv(host)
        assert left["t"] == "player_left"
        assert left["data"]["display_name"] == "guest"


async def test_a_newcomer_is_not_announced_to_itself(live):
    """`broadcast(..., exclude=)` earns its keep here. The failure is invisible in the other tests: a
    client told about its own arrival renders a phantom seat next to itself, and every other test reads
    only the frames it expects.
    """
    async with connect(live) as host, connect(live) as guest:
        code = await create_room(host, "host")             # the creator is its own audience:
        await recv_nothing(host)                           # room_joined already listed them

        await join_room(guest, code, "guest")

        await recv_nothing(guest)                          # nobody announces you to yourself
        assert await recv_type(host) == "player_joined"    # ...but the peer is told


async def test_close_room_ends_one_room_and_no_other(live):
    """The bug measured on 30 Nov, kept dead. The bus used to be process-wide and `write()`
    obeys `room_closed` by hanging up, so one host's close_room disconnected every client in the
    process — including rooms that had nothing to do with it. The neighbour now has to see
    nothing at all, and then still work.
    """
    async with AsyncExitStack() as stack:
        a = await stack.enter_async_context(connect(live))
        code_a = await create_room(a, "hostA")
        ag = await stack.enter_async_context(connect(live))
        await join_room(ag, code_a, "guestA")
        await recv(a)                                      # hostA saw guestA arrive

        b = await stack.enter_async_context(connect(live))
        code_b = await create_room(b, "hostB")
        bg = await stack.enter_async_context(connect(live))
        await join_room(bg, code_b, "guestB")
        await recv(b)

        await send(a, "close_room")

        assert (await recv(ag))["t"] == "room_closed"
        assert await recv_closed(ag) == (1000, "closed_by_host")
        assert (await recv(a))["t"] == "room_closed"       # the host asked for their own end too
        assert await recv_closed(a) == (1000, "closed_by_host")

        await recv_nothing(b)                              # the neighbour heard nothing
        await recv_nothing(bg)

        await send(b, "set_settings", city="Brno", rounds=7)
        mine = await recv(b)
        theirs = await recv(bg)
        assert mine["data"]["settings"]["city"] == "Brno"
        assert [p["display_name"] for p in mine["data"]["players"]] == ["hostB", "guestB"]
        assert theirs["seq"] == mine["seq"]


async def test_two_lobbies_do_not_share_a_roster(live):
    """Same display names on both sides on purpose: a leak cannot hide behind different text, and
    the comparison is on `player_id`, which the server minted and no client supplied.
    """
    async with AsyncExitStack() as stack:
        a1 = await stack.enter_async_context(connect(live))
        code_a = await create_room(a1, "alice")
        a2 = await stack.enter_async_context(connect(live))
        joined_a = await join_room(a2, code_a, "bob")
        await recv(a1)                                     # player_joined: a1 saw bob arrive

        b1 = await stack.enter_async_context(connect(live))
        code_b = await create_room(b1, "alice")
        b2 = await stack.enter_async_context(connect(live))
        joined_b = await join_room(b2, code_b, "bob")
        await recv(b1)                                     # the same, in the other lobby

        ids_a = {p["player_id"] for p in joined_a["data"]["room_state"]["players"]}
        ids_b = {p["player_id"] for p in joined_b["data"]["room_state"]["players"]}
        assert code_a != code_b and not (ids_a & ids_b), "the two rooms share seats somehow"

        await send(a1, "set_settings", city="Prague", rounds=5)
        updated = await recv(a1)
        await recv(a2)                                     # same event, peer's copy

        seen = {p["player_id"] for p in updated["data"]["players"]}
        assert seen == ids_a, f"room A's lobby carried {seen - ids_a} from elsewhere"
        await recv_nothing(b1)
        await recv_nothing(b2)


#   by hand, not here
#     * bullet 6, the two-browser-tab demo at #L193 — a test can prove the server agreed, not
#       that a human saw two lobbies agree.
