import itertools
from pprint import pprint
from src.game.state import SubmitGuess, RoundEnded, RoundStarted, StartGame, DeadlineReached, \
    GameFinished, Phase, SetSettings, NextRound, \
    LobbyUpdated, PeerLeft, PeerReconnected, PlayerLeft, RestartGame
from src.models import Listing, Photo

_ids = itertools.count(1)


def drawn_listing(price, city="Brno", photos=2):
    """One flat the way `start_game` now takes it: `(Listing, [Photo])`.

    F1 built `Listing(id, city, price)` by hand and that was enough to score a round. It is not
    enough to *show* one — `round_started` carries a whole listing plus its gallery (#L118) — so the
    room holds the real model and the tests build a whole one. Everything but the price below is
    filler, and filler worth having: it is what proves the pair arrives intact on both sides.
    """
    n = next(_ids)
    listing = Listing(id=n, external_id=f"test-{n}", city=city, country="Czechia",
                      name=f"flat {n}", property_type="Entire rental unit",
                      room_type="Entire home/apt", accommodates=2, price=price)
    gallery = [Photo(id=1000 + n, listing_id=n, image_url=f"https://r2.test/{n}/{i}.jpg",
                     display_order=i) for i in range(1, photos + 1)]
    return listing, gallery


async def test_two_players_submit_ends_round(room_with_two_players):
    room = room_with_two_players

    dummy_listings = [drawn_listing(1700, "Brno")]

    await room.handle(StartGame(player_id="p1", listings=dummy_listings))

    token = room.round_token

    events_p1 = await room.handle(SubmitGuess(player_id="p1", round=token, price=1800))

    events_p2 = await room.handle(SubmitGuess(player_id="p2", round=token, price=2000))

    assert isinstance(events_p2[-1], RoundEnded)

    # print("--- P1 EVENTS ---")
    # pprint(events_p1)
    # print ("--- P2 EVENTS ---")
    # pprint(events_p2)
    round_ended = events_p2[-1]
    # print("--- RESULT EVENT ---")
    # pprint(round_ended)
    # print("--- RESULTS ---")
    # pprint(round_ended.results)


    assert len(round_ended.results) == 2

async def test_only_one_of_two_submits_round_ends(room_with_two_players):
    room = room_with_two_players

    # two listings, so the reveal timer at the end can open round 2 instead of
    # running out of drawn ones
    dummy_listings = [drawn_listing(1700, "Brno"),
                      drawn_listing(2400, "Brno")]

    await room.handle(StartGame(player_id="p1", listings=dummy_listings))

    token = room.round_token

    await room.handle(SubmitGuess(player_id="p1", round=token, price=1800))

    room.clock.advance(30)                                    # ROUND_SECONDS

    events = await room.handle(DeadlineReached(token=token))

    assert isinstance(events[-1], RoundEnded)

    # takes the result of the player who never guessed
    p2_result = next(r for r in events[-1].results if r["player_id"] == "p2")

    assert p2_result["points"] == 0                           # no guess = 0 points (#L151)

    # "EVALUATES EXACTLY ONCE" (#L181) - nothing that arrives after the evaluation may
    # score the round again, neither the guess that lost the race nor the reveal timer.
    late_guess = await room.handle(SubmitGuess(player_id="p2", round=token, price=9999))
    reveal_timer = await room.handle(DeadlineReached(token=token))

    assert late_guess[-1].code == "INVALID_STATE"             # we are in REVEALING already
    assert isinstance(reveal_timer[-1], RoundStarted)         # the timer opened round 2...
    assert len([e for e in events + late_guess + reveal_timer
                if isinstance(e, RoundEnded)]) == 1           # ...without scoring round 1 twice
    assert room.players["p2"].score == 0                      # and scored nothing for him

async def test_old_guess_doesnt_change_score_stale_round(room_with_two_players):
    room = room_with_two_players

    dummy_listings = [drawn_listing(1700, "Brno"),
                      drawn_listing(2400, "Brno")]

    await room.handle(StartGame(player_id="p1", listings=dummy_listings))

    round1_token = room.round_token

    # reach round 2 the way the game really does, so the guess carries a token
    # round 2 genuinely rejects instead of one we invented for the test
    await room.handle(SubmitGuess(player_id="p1", round=round1_token, price=1700))
    room.clock.advance(30)
    await room.handle(DeadlineReached(token=round1_token))     # round 1 evaluated, REVEALING
    await room.handle(DeadlineReached(token=room.round_token)) # reveal timer -> round 2 opens

    assert room.round_no == 2
    assert room.round_token != round1_token                    # a real new token, not a fake one

    scores_before = {p.player_id: p.score for p in room.players.values()}
    guesses_before = dict(room.guesses)

    events = await room.handle(SubmitGuess(player_id="p2", round=round1_token, price=1700))

    assert events[-1].code == "STALE_ROUND"
    assert {p.player_id: p.score for p in room.players.values()} == scores_before
    assert room.guesses == guesses_before                      # nothing was stored either (#L182)

async def test_second_start_equals_invalid_state(room_with_two_players):
    room = room_with_two_players

    dummy_listings = [drawn_listing(1700, "Brno")]

    await room.handle(StartGame(player_id="p1", listings=dummy_listings))

    event2 = await room.handle(StartGame(player_id="p1", listings=dummy_listings))

    assert event2[-1].code == "INVALID_STATE"

async def test_guess_at_deadline_instant_evaluates_once(room_with_two_players):
    room = room_with_two_players

    dummy_listings = [drawn_listing(1700, "Brno"),
                          drawn_listing(2400, "Brno")]
    
    await room.handle(StartGame(player_id="p1", listings=dummy_listings))

    token = room.round_token

    await room.handle(SubmitGuess(player_id="p1", round=token, price=1800))

    room.clock.advance(30)
    
    events_p2 = await room.handle(SubmitGuess(player_id="p2", round=token, price=2000))

    events_p3 = await room.handle(DeadlineReached(token=token))

    assert isinstance(events_p2[-1], RoundEnded)
    p2_result = next(r for r in events_p2[-1].results if r["player_id"] == "p2")
    assert p2_result["points"] == 67
    
        # evaluated exactly once (#L181) - the timer that lost the race must not score it again
    assert len([e for e in events_p2 + events_p3 if isinstance(e, RoundEnded)]) == 1
    assert room.players["p2"].score == 67  

    # pprint(events_p2)


# --- three more from the list: arrange + act are yours, the asserts are fixed.
# Names the asserts expect you to bind: room, events, scores_before, in_lobby,
# in_round, ghost. Until you fill them in each of these fails with NameError -
# that red is the hole, not a bug.


async def test_full_game_reaches_game_over(room_with_two_players):
    """_advance()'s finish branch has never run in a test - nothing here proves a game
    can end. Play at least two rounds, so REVEALING -> ROUND_OPEN is walked and not
    just the last hop.
    """
    room = room_with_two_players

    dummy_listings = [drawn_listing(1700, "Brno"),
                              drawn_listing(2400, "Brno"),
                              drawn_listing(2100, "Brno")]

    await room.handle(SetSettings(player_id="p1", city="Brno", rounds=3))

    await room.handle(StartGame(player_id="p1", listings=dummy_listings))




    await room.handle(SubmitGuess(player_id="p1", round=room.round_token, price=1800))
    await room.handle(SubmitGuess(player_id="p2", round=room.round_token, price=2000))

    await room.handle(NextRound("p1"))

   

    await room.handle(SubmitGuess(player_id="p1", round=room.round_token, price=1900))
    await room.handle(SubmitGuess(player_id="p2", round=room.round_token, price=2100))

    await room.handle(NextRound("p1"))


    await room.handle(SubmitGuess(player_id="p1", round=room.round_token, price=1500))
    await room.handle(SubmitGuess(player_id="p2", round=room.round_token, price=1400))

    events = await room.handle(NextRound("p1"))

    # ARRANGE - settings (host only, LOBBY), a draw big enough for the round count, start
    # ACT     - play every round to the very end; bind the events of the LAST handle()
    #           call to `events`
    # pprint(events)

    assert isinstance(events[-1], GameFinished)
    assert room.phase is Phase.GAME_OVER
    assert room.round_no == room.rounds_total        # all of them really played
    assert room.round_no >= 2                        # more than one round, on purpose
    assert events[-1].persisted is False             # F5 is what flips this
    assert len(events[-1].standings) == 2
    assert all(s["score"] == room.players[s["player_id"]].score
               for s in events[-1].standings)        # standings agree with the seats
    assert [s["score"] for s in events[-1].standings] == sorted(
        (s["score"] for s in events[-1].standings), reverse=True)   # ranked

    #MUTATION - name the one line in state.py that, changed, turns this red.


async def test_stale_deadline_is_discarded(room_with_two_players):
    """#L65 - a timer carrying an old round's token is discarded rather than answered.
    Get into round 2 the way the game really does; P-021 forbids assigning a token by
    hand.
    """
    room = room_with_two_players


    # ARRANGE - reach round 2 for real, then remember the scores in `scores_before`

    token = room.round_token
    
    dummy_listings = [drawn_listing(1700, "Brno"),
                                  drawn_listing(2400, "Brno"),
                                  drawn_listing(2100, "Brno")]
    
    await room.handle(StartGame(player_id="p1", listings=dummy_listings))
    round1_token = room.round_token  # až po startu 1. kola

    await room.handle(SubmitGuess(player_id="p1", round=round1_token, price=1900))
    await room.handle(SubmitGuess(player_id="p2", round=round1_token, price=2100))
    await room.handle(NextRound(player_id="p1"))  # teď jsi reálně ve 2. kole

    scores_before = {p.player_id: p.score for p in room.players.values()}
    events = await room.handle(DeadlineReached(round1_token))
    pprint(events)
    
    


    # ACT     - send the DEADLINE of round 1 and bind its events to `events`

    assert events == []                              # not [Error(...)], not [RoundEnded]
    assert room.round_no == 2
    assert room.round_token == 2                     # a counter: once per round opened
    assert {p.player_id: p.score for p in room.players.values()} == scores_before

    # MUTATION - name the one line in state.py that, changed, turns this red.


async def test_guard_precedence(room_with_two_players):
    """Which guard wins when two conditions are bad at once. P-023: 5f476bb changed
    this order silently and no test protested - one test, because the matrix is the
    thing that regressed, not the individual codes.
    """
    room = room_with_two_players
    dummy_listings = [drawn_listing(1700, "Brno"),
                                      drawn_listing(2400, "Brno"),
                                      drawn_listing(2100, "Brno")]

    # ACT 1 - p2 (seated, not host) sends set_settings while still in LOBBY -> `in_lobby`
    in_lobby = await room.handle(SetSettings(player_id="p2", city="Brno",  rounds=3))
    # ACT 2 - start the game, then send that same command again in ROUND_OPEN -> `in_round`
    await room.handle(StartGame(player_id="p1", listings=dummy_listings))
    in_round = await room.handle(SetSettings(player_id="p2", city="Brno", rounds=3))
    # ACT 3 - a player_id nobody has ever seated guesses in ROUND_OPEN       -> `ghost`
    ghost = await room.handle(SubmitGuess(player_id="aaa", round=room.round_token, price=2000))
    assert in_lobby[-1].code == "NOT_HOST"           # phase passed, the host check stopped it
    assert in_round[-1].code == "INVALID_STATE"      # phase is checked FIRST for this command...
    assert ghost[-1].code == "NOT_SEATED"            # ...but the player is checked first for that one
    assert room.phase is Phase.ROUND_OPEN            # none of the three moved the machine
    assert room.players["p2"].score == 0

    # MUTATION - name the one line in state.py that, changed, turns this red.


async def test_a_round_carries_its_listing_and_its_gallery(room_with_two_players):
    """Why the draw is a list of PAIRS and not two parallel lists.

    Until 2026-12-01 `_open_round` emitted a literal `[]` where the photos go, and nothing noticed
    because no test looked. A listing and its gallery travel together or they arrive mismatched:
    round 2 showing round 1's bathroom is not a crash, it is a wrong game.
    """
    room = room_with_two_players
    draw = [drawn_listing(1700, photos=3), drawn_listing(2400, photos=1)]

    events = await room.handle(StartGame(player_id="p1", listings=draw))

    started = events[-1]
    assert isinstance(started, RoundStarted)
    assert started.listing is draw[0][0], "round 1 was dealt a listing nobody drew"
    assert started.photos == draw[0][1], "the gallery did not travel with its listing"
    assert [p.display_order for p in started.photos] == [1, 2, 3]
    assert room.photos is started.photos                       # the room knows the current round's

    await room.handle(SubmitGuess(player_id="p1", round=room.round_token, price=1700))
    await room.handle(SubmitGuess(player_id="p2", round=room.round_token, price=1700))
    second = (await room.handle(NextRound(player_id="p1")))[-1]

    assert isinstance(second, RoundStarted) and second.round_no == 2
    assert second.listing is draw[1][0] and len(second.photos) == 1, "round 2 inherited round 1's flat"

    # The price is in the state and stays there: scoring needs it, and `ListingPublic` is what
    # removes it on the way to a socket (step 0). A test that asserts the secret EXISTS is as
    # important as the one that asserts it is absent, or someone "fixes" this by dropping it here.
    assert started.listing.price == 1700


# --- F5 step 2: what the room has to remember after a game ------------------------------
#
# `restart_game` is a transition F1 never built and #L104 says was called three names in three places
# until the roadmap noticed. Everything below reaches GAME_OVER through the front door rather than by
# assigning `phase`, for P-021's reason and a second one: a room teleported into GAME_OVER proves
# nothing about the state a restart has to LEAVE behind.

async def to_game_over(room, prices=(1700,)):
    """A short game, played properly: every round guessed by both seats, the reveal skipped with
    `next_round` rather than waited out. Returns the events of the last handle()."""
    await room.handle(SetSettings(player_id="p1", city="Brno", rounds=len(prices)))
    await room.handle(StartGame(player_id="p1",
                                listings=[drawn_listing(p, "Brno") for p in prices]))
    events: list = []
    for _round in prices:
        await room.handle(SubmitGuess(player_id="p1", round=room.round_token, price=1800))
        await room.handle(SubmitGuess(player_id="p2", round=room.round_token, price=2000))
        events = await room.handle(NextRound(player_id="p1"))
    return events


async def test_restart_game_returns_the_whole_room_to_the_lobby(room_with_two_players):
    """#L223: "`restart_game` returns the whole room to the lobby with the same players", which is the
    docx's *"místnost i hráči budou přesunuti zpět do Lobby"*. Same seats, same settings, scores zero.
    """
    room = room_with_two_players
    await to_game_over(room, prices=(1700, 2400))
    assert room.game_no == 1, "one game has been played"
    assert sum(p.score for p in room.players.values()) > 0

    events = await room.handle(RestartGame(player_id="p1"))

    assert room.phase is Phase.LOBBY
    assert list(room.players) == ["p1", "p2"], "the same seats, not a new room"
    assert room.players["p1"].is_host, "the host is still the host — they are the one who asked"
    assert (room.city, room.rounds_total) == ("Brno", 2), "settings kept, per #L221"
    assert [p.score for p in room.players.values()] == [0, 0], "the scores are the game's, not the room's"
    assert (room.round_no, room.draw, room.deadline_ms) == (0, [], None)
    assert isinstance(events[-1], LobbyUpdated), "one lobby_updated, not a new frame (#L221 has no new frame)"
    assert [p.score for p in events[-1].players] == [0, 0], "the frame says what the room now is"


async def test_restart_game_needs_the_end_of_a_game_and_the_host(room_with_two_players):
    """The transition is state-conditional, like `start_game` (#L76's "double `start_game`" bullet seen
    from the other end), and it is a host's right — #L286's list of Host's rights ends with restart."""
    room = room_with_two_players

    assert (await room.handle(RestartGame(player_id="p1")))[0].code == "INVALID_STATE"

    await to_game_over(room)

    assert (await room.handle(RestartGame(player_id="p2")))[0].code == "NOT_HOST"
    assert room.phase is Phase.GAME_OVER, "a refusal must not have moved the room"

    await room.handle(RestartGame(player_id="p1"))
    assert (await room.handle(RestartGame(player_id="p1")))[0].code == "INVALID_STATE", \
        "a room already back in the lobby does not restart twice"


async def test_a_guess_held_over_from_the_last_game_does_not_score_in_the_new_one(
        room_with_two_players):
    """The reason `_restart_game` rewinds `round_no` and does NOT rewind `round_token`.

    Both games' first round are "round 1", so a rewound token would make game 1's frame valid currency
    in game 2: a client still holding it would score a guess it never made in this game, and the guard
    that exists to stop exactly that (#L171) would wave it through. Monotonic for the life of the room
    is what the field is FOR, and this is the only transition that tempts anyone to undo it.
    """
    room = room_with_two_players
    await to_game_over(room)
    old_token = room.round_token

    await room.handle(RestartGame(player_id="p1"))
    await room.handle(StartGame(player_id="p1", listings=[drawn_listing(1700, "Brno")]))

    assert room.round_no == 1, "the round number starts over — it counts the game being played"
    assert room.round_token > old_token, "the token does not — it counts the room"

    events = await room.handle(SubmitGuess(player_id="p1", round=old_token, price=1800))

    assert events[0].code == "STALE_ROUND"
    assert room.players["p1"].score == 0 and room.guesses == {}, "state untouched, as F1's bullet says"


async def test_game_no_counts_the_games_this_room_plays(room_with_two_players):
    """Half of `game_result`'s key, and the reason it lives on the room instead of being read back with
    `MAX(game_no) + 1`: derived at write time, a retry of a written game lands on the NEXT number and
    inserts the same scores a second time. The room knows which game it is on.
    """
    room = room_with_two_players
    assert room.game_no == 0, "a room in the lobby has played nothing"

    await to_game_over(room)
    assert room.game_no == 1

    await room.handle(RestartGame(player_id="p1"))
    assert room.game_no == 1, "a restart does not retire a game number, it only returns to the lobby"

    await room.handle(StartGame(player_id="p1", listings=[drawn_listing(1700, "Brno")]))
    assert room.game_no == 2, "and the next game cannot share game 1's key"


# --- the crown: who loses it, and who only stops being able to use it -------------------

async def test_a_host_who_leaves_leaves_the_room_hostless(room_with_two_players):
    """#L223's fourth bullet starts here, and #L286 says what hostless means: *"host commands answer
    NOT_HOST, the timer advances the room anyway"*. `leave_room` is a decision to stop being in the
    room, so the crown goes with the player — and nobody inherits it, because host transfer is cut.
    """
    room = room_with_two_players
    await room.handle(StartGame(player_id="p1", listings=[drawn_listing(1700, "Brno")]))

    events = await room.handle(PeerLeft(player_id="p1", deliberate=True))

    assert isinstance(events[0], PlayerLeft)
    assert room.players["p1"].is_host is False
    assert room.players["p2"].is_host is False, "the crown is left behind, not passed on"
    assert list(room.players) == ["p1", "p2"], "the seat stays: F4 keeps ghosts in the roster (#L73)"

    # Asked in a phase that ALLOWS the command: `handle()` checks the phase before the person, so asked
    # mid-round this would answer INVALID_STATE and prove nothing about the crown (Q-003 is about that
    # order). REVEALING is the one phase `next_round` is legal in (#L106), so that is where NOT_HOST is
    # reachable at all.
    await room.handle(SubmitGuess(player_id="p2", round=room.round_token, price=1700))
    assert room.phase is Phase.REVEALING
    assert (await room.handle(NextRound(player_id="p2")))[0].code == "NOT_HOST"


async def test_a_vanished_host_keeps_the_crown(room_with_two_players):
    """The difference between a tab closing and a player pressing leave, which is `PeerLeft.deliberate`.

    The endpoint's `finally` sends `PeerLeft` with the default `False`, and F4 gives that player
    `ROOM_GRACE_SECONDS` to `resume` into the same seat — so a train going through a tunnel must not
    hand the room's rights to a stranger, and the room must not be hostless while they are on the
    platform. The seat is marked disconnected; the crown stays where it was, and stays there through
    the return.
    """
    room = room_with_two_players
    await room.handle(StartGame(player_id="p1", listings=[drawn_listing(1700, "Brno")]))

    await room.handle(PeerLeft(player_id="p1"))                 # deliberate defaults to False

    assert room.players["p1"].connected is False
    assert room.players["p1"].is_host is True, "a crash is not a resignation"

    await room.handle(PeerReconnected(player_id="p1"))
    assert room.players["p1"].is_host is True, "and the rejoin lands in the seat they left"


async def test_a_hostless_room_plays_on_to_its_end(room_with_two_players):
    """#L223 in full: *"host leaves mid-game and the game plays on hostless until the timer or
    `close_room` ends it"*. No new mechanism buys this — `_waiting()` counts connected players only and
    `REVEALING` closes itself (#L90) — which is precisely why host transfer could be cut (#L286) and
    why this test is about proving the claim rather than making it true.
    """
    room = room_with_two_players
    await room.handle(SetSettings(player_id="p1", city="Brno", rounds=1))
    await room.handle(StartGame(player_id="p1", listings=[drawn_listing(1700, "Brno")]))

    await room.handle(PeerLeft(player_id="p1", deliberate=True))
    assert room.phase is Phase.ROUND_OPEN, "the round did not notice, and must not"

    events = await room.handle(SubmitGuess(player_id="p2", round=room.round_token, price=1700))
    assert isinstance(events[-1], RoundEnded), "one connected guess is everyone connected"

    room.clock.advance(8)                                        # REVEAL_SECONDS
    events = await room.handle(DeadlineReached(token=room.round_token))

    assert isinstance(events[-1], GameFinished) and room.phase is Phase.GAME_OVER
    ghost = next(s for s in events[-1].standings if s["player_id"] == "p1")
    assert ghost["score"] == 0, "the departed is still in the results, with the 0 they earned"
    assert (await room.handle(RestartGame(player_id="p2")))[0].code == "NOT_HOST", \
        "and nobody may restart it — that room ends here, on the timer or on `close_room`"


