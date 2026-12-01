"""F2 acceptance, over a real wire. `tests/test_ws_lobby.py`, the fourth mandated file (#L189).

Two fixtures, two jobs — read the header of conftest.py before adding a test here, because
using `client` for a two-socket assertion does not fail, it HANGS until the deadline and then
looks like a broken bus:

    client   in-process, one socket, may touch app.state
    live     subprocess uvicorn, many sockets, real fan-out

The split of labour in this file, as agreed: the test arranges and acts, the helper module
`tests/wsclient.py` asserts. So arrange lines are plain and act lines are one `send`; the
asserts are calls that already know what a correct lobby looks like and fail in two seconds
naming what they saw instead.
"""
from pprint import pprint
import pytest
from starlette.websockets import WebSocketDisconnect

from src.game.state import Phase
from tests.wsclient import (assert_no_price_leak, connect, create_room, force_phase, join_room,
                            recv, recv_closed, recv_nothing, recv_type, send)


# --- the 4003 paradox, resolved by forcing the phase -------------------------------

def test_joining_a_running_room_is_refused_with_4003(client):
    """f2_steps.md step 6's paradox, retired: `start_game` is not an F2 command, so nothing can
    leave LOBBY on its own — but the guard is real code and the phase is a field. `force_phase`
    moves it, and the socket finds out what a running room says to a latecomer.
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


# --- owed, and which fixture each one needs ---------------------------------------
#
# Arrange and act here; the asserts are already written in wsclient.py.
#
#   client (ONE socket at a time; sequentially, never overlapping — see conftest)
#     * room_joined snapshot holds no price          -> assert_no_price_leak(snapshot)
#                                                     # the redaction boundary, trap 1: F2 leaks,
#                                                     # not F3. Highest value test in this file.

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
        pprint(msg)
        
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
#   live (sockets that are alive at the same moment, one loop)
#     * room full -> close 4004. This CANNOT be done with `client` + monkeypatch, however
#       tempting the one-line patch looks: 4004 now counts CONNECTED players (devlog
#       2026-11-30-01), and every socket a TestClient test closes leaves a connected=False
#       ghost behind, so an in-process test can never fill a room. Eleven live sockets it is —
#       and monkeypatch would not reach a subprocess server anyway.
#     * set_settings from the host reaches BOTH sockets with the SAME seq      # bullet 3
#     * set_settings from a non-host -> error[NOT_HOST] on that socket only,
#       peer gets recv_nothing, and the room still answers the host afterwards  # bullet 4
#     * leave_room -> peer sees player_left, leaver's socket closes 1000
#     * close_room by the host -> both sockets get room_closed and close; a room on another
#       code receives recv_nothing and is unaffected                            # devlog -30
#     * two rooms, same player names -> each lobby_updated carries only its own roster
#
#   by hand, not here
#     * bullet 6, the two-browser-tab demo at #L193 — a test can prove the server agreed, not
#       that a human saw two lobbies agree.
