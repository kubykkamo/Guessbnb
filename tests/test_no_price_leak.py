"""The price wall.

`round_started.listing` is typed as a bare `dict` in `protocol.py`, so a pydantic schema cannot be the
last line of defence for the field that carries the whole read model.

No payloads are hand-written: one real game is driven through `Room.handle()`, and every event it
produced goes through `_wire` and `encode()`. A field added later is therefore walked without this file
being edited, which is the only way a leak test stays true.

Canary prices are chosen so their digits cannot collide with an id, a timestamp or a URL — a substring
search that reports a false positive gets loosened until it finds nothing.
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
    """((event name, payload, encoded frame) for every event that became a frame, and the events that did
    not) — plus the two frames built outside `_wire`, where the first leak lived.

    Unmapped events are returned, not asserted here, because an assert in a fixture helper turns one bug
    into five fixture errors pointing at nothing. `_wire`'s catch-all answers None and `encode(None)`
    raises inside `write()`, so the coverage test is the one that names it.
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

    Frames are built by each test rather than here: a fixture that raises reports one bug as five errors.
    """
    return client.app, game_room, await one_game(game_room)


# --- 1. the claim that everything else rests on: every event became a frame -------------

async def test_every_event_of_a_game_reaches_the_wire(game):
    """Nothing below proves anything about an event `_wire` skipped, so coverage comes first. This fails
    when a state event is renamed sideways and quietly stops being delivered."""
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
    """The key walk is `wsclient`'s, reused unchanged for the whole game. `listing` is exempt at the top
    level of a `round_started` payload and nowhere else — test 3 pins what may be inside it. `draw` is
    never exempt, because `room.draw` holds every priced listing in the game."""
    app, room, events = game
    sent, _unmapped = outbound(app, room, events)

    for kind, payload, _encoded in sent:
        allowed = ("listing",) if kind == "round_started" else ()
        assert_no_price_leak(payload, f"frame[{kind}]", top_level_only=allowed)


# --- 3. the dict-typed hole: a whitelist, because a ban-list cannot describe a shape ----

async def test_the_only_thing_that_leaves_about_a_listing_is_listingpublic(game):
    """`listing` is typed `dict`, so "no price key" only describes this game's fields. Asserting the key
    SET equals `ListingPublic`'s turns the untyped field into a contract: a field added to `Listing`
    cannot arrive here without also being added to `ListingPublic`. Renaming `price` to `cost` trips it,
    and so does dropping a coordinate."""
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
    """Keys are half of it: a price can ride out under a name the key walk has never heard of. So scan
    the encoded frame for the numbers themselves — every round's price and both guesses — refused
    everywhere except in the frame that reveals each one.

    The exemption is read OFF the frame, not granted to an event type. Skipping every `round_ended`
    wholesale was a hole a metre wide: `{"all_prices": [...]}` added to round 1's reveal would sail
    through the key walk (no banned name) and through this walk (the frame was skipped), and the whole
    remaining draw would be public after one round.

    Round 2's `round_started` is the interesting frame: it follows a reveal, so a room that echoed the
    listing it had just scored would still look clean in a one-round test.
    """
    app, room, events = game
    sent, _unmapped = outbound(app, room, events)
    secrets = [json.dumps(value) for value in PRICES + GUESSES]

    for kind, payload, encoded in sent:
        revealed = set()
        if kind == "round_ended":
            # This round's answer, and the guesses this round's own rows publish. Nothing else.
            revealed = {json.dumps(payload["actual_price"])}
            revealed |= {json.dumps(r["guess"]) for r in payload["results"] if r["guess"] is not None}
        for secret in secrets:
            if secret in revealed:
                continue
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
