"""The price wall (#L198, moved up from F4 because #L127's first price crosses a socket here).

`round_started.listing` is typed as a bare `dict` in `protocol.py`, which accepts anything, so a
Pydantic schema cannot be the last line of defence: the field that carries the whole read model is
a hole by declaration. This file is the schema.

It does not hand-write payloads, because hand-written payloads test the shapes you remembered.
One real game is driven through `Room.handle()` — settings, a three-round draw, guesses, a late
guess, two deadlines, a departure — and every event the state machine actually produced goes
through `_wire` and `encode()`. Anything a future field adds to an event is walked without this
file being edited, which is the only way a leak test stays true.

Four things are asserted, in four tests: that every event mapped to a frame at all; that no
price-bearing KEY survives; that the one dict-typed field carries exactly `ListingPublic`'s keys
and nothing else; and that no answer or guess VALUE appears in any frame but its own `round_ended`
— with a positive control, because a scan that finds nothing in the reveal either is not a scan.

The canaries below are chosen so their digits cannot collide with an id, a timestamp or a URL:
a substring search that reports a false positive gets "fixed" by loosening it, and then it is gone.
"""

import json

import pytest

from src.api.ws import _joined, _player_joined, _wire
from src.game.protocol import encode
from src.game.state import (DeadlineReached, PeerLeft, Player, Room, SetSettings, StartGame,
                            SubmitGuess)
from src.models import Listing, Photo
from src.models.listing_public import ListingPublic
from tests.wsclient import assert_no_price_leak

# One price per round, and two guesses. `GUESSES[0]` is close enough to PRICES[0] to score, which
# keeps `results` interesting instead of empty.
PRICES = [8123.25, 4711.5, 6001.75]
GUESSES = [8100, 5000]

ROUNDS = 3


def drawn_listings() -> list:
    return [(Listing(id=900 + i,
                     external_id=f"canary-{i}",
                     city="Prague", country="Czechia", neighbourhood="Karlín",
                     latitude=50.087, longitude=14.421,
                     name=f"flat {i}", property_type="Entire home",
                     room_type="Entire home/apt", accommodates=2, reviews_count=7,
                     price=PRICES[i]),
             [Photo(id=500 + i, listing_id=900 + i,
                    image_url=f"https://r2.test/{i}.jpg", display_order=1)])
            for i in range(ROUNDS)]


@pytest.fixture
def game_room(clock):
    """Three seats, so a departure is a real `player_left` and not a phase violation."""
    return Room(room_code="LEAK", clock=clock, players={
        "p1": Player(player_id="p1", display_name="Ada", is_host=True),
        "p2": Player(player_id="p2", display_name="Bo"),
        "p3": Player(player_id="p3", display_name="Cy"),
    })


async def one_game(room: Room) -> list:
    """Every event a game produces, emitted by `state.py` rather than assembled here."""
    events: list = []

    async def go(cmd):
        events.extend(await room.handle(cmd))

    await go(SetSettings(player_id="p1", city="Prague", rounds=ROUNDS))
    await go(PeerLeft(player_id="p3"))                       # LOBBY, so it is a real departure
    await go(StartGame(player_id="p1", listings=drawn_listings()))

    for token in range(1, ROUNDS + 1):
        await go(SubmitGuess(player_id="p1", round=token, price=GUESSES[0]))
        await go(SubmitGuess(player_id="p2", round=token, price=GUESSES[1]))   # the round closes here
        if token == 1:
            await go(SubmitGuess(player_id="p2", round=token, price=GUESSES[1]))   # REVEALING -> Error
        await go(DeadlineReached(token=token))               # the reveal closes itself

    return events


def outbound(app, room: Room, events: list) -> tuple[list, list]:
    """((event name, payload, encoded frame) for every event that became a frame, and the events
    that did not) — plus the two F2 frames built outside `_wire`, which is where trap 1 lived.

    Unmapped events are RETURNED, not asserted here. `_wire`'s catch-all answers None and prints, so
    a mapping that goes missing is both a silent disappearance and a dead socket (`encode(None)`
    raises inside `write()` — step 4's actual failure). It belongs to the coverage test, which names
    it; an assert in a helper called from a fixture turns one bug into five fixture ERRORS that
    point at nothing, which is how the first draft of this file reported it.
    """
    wires, unmapped = [], []
    for event in events:
        wire = _wire(app, room, event)
        (wires if wire is not None else unmapped).append(wire if wire is not None else event)
    wires.append(_joined(app, room, room.players["p1"]))
    wires.append(_player_joined(app, room, room.players["p2"]))
    return [(wire.t, wire.data.model_dump(), encode(wire)) for wire in wires], unmapped


@pytest.fixture
async def game(client, game_room):
    """One booted app — for the real `_next_seq` counter — one room, one finished game's events.

    The frames are built by each test rather than here on purpose: a fixture that raises reports one
    bug as five errors, and five assertions that can each fail on their own is the whole point.
    """
    return client.app, game_room, await one_game(game_room)


# --- 1. the claim that everything else rests on: every event became a frame -------------

async def test_every_event_of_a_game_reaches_the_wire(game):
    """Nothing below proves anything about an event `_wire` skipped, so coverage is asserted first.
    This is the test that fails when a state event is renamed sideways and quietly stops being
    delivered — and, secondarily, when one maps to None and would kill `write()` on the way out."""
    app, room, events = game
    sent, unmapped = outbound(app, room, events)
    kinds = {kind for (kind, _p, _e) in sent}

    assert not unmapped, f"no frame for {[type(e).__name__ for e in unmapped]}"
    assert kinds == {"room_joined", "player_joined", "player_left", "lobby_updated", "game_started",
                     "round_started", "guess_ack", "guess_count", "round_ended", "game_finished",
                     "error"}, f"the game sent {sorted(kinds)}"
    # three rounds' worth, not one round's worth: the leak that matters is round 2 showing round 1
    assert len([1 for (kind, _p, _e) in sent if kind == "round_started"]) == ROUNDS
    assert len([1 for (kind, _p, _e) in sent if kind == "round_ended"]) == ROUNDS


# --- 2. keys: nothing price-shaped survives the redaction at any depth ------------------

async def test_no_frame_carries_a_price_bearing_key(game):
    """The walk is `wsclient`'s, the one F2 wrote for the snapshot, reused unchanged for the whole
    game. `listing` is exempt at the TOP LEVEL of a `round_started` payload and nowhere else — it is
    the sanctioned name for the public read model since step 0, and test 3 pins what may be inside
    it. `draw` is not exempt anywhere: `room.draw` holds every priced listing in the game."""
    app, room, events = game
    sent, _unmapped = outbound(app, room, events)

    for kind, payload, _encoded in sent:
        allowed = ("listing",) if kind == "round_started" else ()
        assert_no_price_leak(payload, f"frame[{kind}]", top_level_only=allowed)


# --- 3. the dict-typed hole: a whitelist, because a ban-list cannot describe a shape ----

async def test_the_only_thing_that_leaves_about_a_listing_is_listingpublic(game):
    """`protocol.py` types `listing` as `dict`, so "no price key" is a statement about this game's
    fields. Asserting the key SET equals `ListingPublic`'s turns the one untyped field into a
    contract: a field added to `Listing` cannot arrive here without also being added to
    `ListingPublic`, which is the review this wall depends on. Renaming `price` to `cost`, `amount`
    or `nightly_rate` trips it; so does dropping a coordinate."""
    app, room, events = game
    sent, _unmapped = outbound(app, room, events)
    public_keys = set(ListingPublic.model_fields)

    assert "price" not in public_keys, "ListingPublic grew a price field; #L127 is now a lie"
    started = [(payload, encoded) for (kind, payload, encoded) in sent if kind == "round_started"]
    assert started, "no round_started to inspect"

    for payload, _encoded in started:
        assert set(payload["listing"]) == public_keys
        assert [set(photo) for photo in payload["photos"]] == [{"image_url", "display_order"}]


# --- 4. values: the answer and the guesses, where they may and may not appear ----------

async def test_no_answer_and_no_guess_value_outside_its_own_reveal(game):
    """Keys are half of it — a price can ride out under a name this walk has never heard of, which
    is precisely what `nightly` does in the mutation check. So scan the ENCODED frame for the numbers
    themselves: every round's price and both guesses, refused everywhere except the `round_ended`
    that reveals them.

    Round 2's `round_started` is the interesting frame here: it follows a reveal, so a room that
    echoed the listing it had just scored would still look clean in a one-round test.
    """
    app, room, events = game
    sent, _unmapped = outbound(app, room, events)
    secrets = [json.dumps(value) for value in PRICES + GUESSES]

    for kind, _payload, encoded in sent:
        if kind == "round_ended":
            continue
        for secret in secrets:
            assert secret not in encoded, f"{secret} leaked in {kind}: {encoded}"


async def test_the_reveal_actually_contains_the_price(game):
    """The positive control. Without it, a walk that silently inspected nothing — a payload that
    stopped being a dict, an `encode()` that returned "" — would pass every assertion above and
    report a clean game. The answer must be findable in exactly the frames that reveal it."""
    app, room, events = game
    sent, _unmapped = outbound(app, room, events)
    reveals = [encoded for (kind, _p, encoded) in sent if kind == "round_ended"]

    assert len(reveals) == ROUNDS
    for price, encoded in zip(PRICES, reveals):
        assert json.dumps(price) in encoded, f"{price} missing from its own round_ended: {encoded}"
