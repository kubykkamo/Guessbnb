# F3 — the game starts ticking, step by step

Broken out of [backend_roadmap.md](backend_roadmap.md) F3 (#L196–204). Same rules as
[f2_steps.md](f2_steps.md): one step = one new idea = one commit, and every step ends with
something you can check by eye.

**Mandated files (#L198):** `src/game/room.py`, `src/game/selection.py`,
`src/models/listing_public.py`, `tests/test_game_flow.py`, `tests/test_no_price_leak.py`.
**Change (#L199):** `src/repositories/listing_repository.py` — add `draw_listings`, leave the
existing functions alone.

---

## The decision that had to come first, and did

**The timer is `loop.call_at`.** Decided 2026-12-01, recorded on the F3 card (#L201) and in
*Decisions still owed* #1. Consequences, because they are binding for every step below:

- **Nothing else may mint `DeadlineReached`.** Not `wait_for`, not a `create_task(sleep())`, not a
  heartbeat. Two mechanisms producing the same message is the double-evaluation bug the roadmap
  named, and it is invisible until a round pays out twice.
- #L52–61's sketch (`wait_for(queue.get(), timeout)` → `except TimeoutError`) is superseded **on
  that point only**. Its actual idea — *the deadline is a message in the queue, not a callback* —
  is what F3 is built on, and `call_at` serves it better: a round advanced early by `next_round`
  cancels one handle, where `wait_for` would need re-arming on every message.
- `state.py` is already written for this: `_open_round` sets `deadline_ms`, `_deadline()` handles
  the message, `round_token` rejects a stale one (state.py #L163, #L219). The room does not know
  or care how the message arrives. That is the seam F3 slots into.

**Also decided 2026-12-01, so step 1 can be written once:** **no wildcard round** (#L157, decision
#L305). `draw_listings` draws uniformly inside `PRICE_BAND` and `selection.py` holds no weighting.
That is a decision, not a gap: the docx never mentions castles, and putting the wildcard in later
is one function in `selection.py` rather than a change of shape.

---

## Part 0 — what already exists, because it is more than it feels like

F1 built the whole game **without a socket**, and `tests/test_state.py` proves it: a full game
reaches `GAME_OVER`, a deadline that fires twice evaluates once, a stale `round` token is
discarded, guard precedence is pinned. So F3 is not "write the game". F3 is four things:

| | state of things |
|---|---|
| the state machine | done — `Room.handle()`, phases, tokens, scoring |
| the SQL that finds listings + photos in one statement | **missing entirely** (#L156), and it is the hard half of `selection.py` |
| `ListingPublic`, the type that cannot carry a price | **missing** (#L155) — `round_started.listing` is a bare `dict` today (protocol.py #L101), which accepts anything |
| the clock | `ROUND_SECONDS` / `REVEAL_SECONDS` are in `config.py`, `deadline_ms` is computed, and **nothing ever reads it** — no timer exists, and `FakeClock` never needed one |
| the four commands on the wire | `start_game`, `submit_guess`, `next_round` reach ws.py and get `NOT_YET` from the catch-all |
| the six events in the codec | `game_started`, `round_started`, `guess_ack`, `guess_count`, `round_ended`, `game_finished` are all defined in `protocol.py` and have no producer |

Read that as: most of F3 is a wire between a machine that works and a database that hasn't been
asked yet. Which is why the two risks are SQL (#L204's query budget) and leakage (#L198), not
asyncio.

## Part 0b — the two APIs you will type

```python
loop = asyncio.get_running_loop()
handle = loop.call_at(when, callback, *args)   # when = loop.time() + seconds, MONOTONIC seconds
handle.cancel()                                # returns False if it already fired
```

`loop.time()` is **monotonic seconds**, not epoch milliseconds. `room.deadline_ms` is epoch ms from
`clock.now()`. The conversion is the trap in step 3: schedule from *remaining*, never from the
absolute `deadline_ms`.

```sql
-- listings with exactly one photo each, n of them, in one statement (#L204)
WITH ranked AS (
    SELECT l.*, p.id AS photo_id, p.image_url,
           ROW_NUMBER() OVER (PARTITION BY l.id ORDER BY p.id) AS rn
    FROM listings l JOIN photos p ON p.listing_id = l.id
    WHERE l.city = ? AND l.price BETWEEN ? AND ?
      AND l.id NOT IN (SELECT listing_id FROM games...)   -- no, see step 1: exclusion is in Python
)
SELECT * FROM ranked WHERE rn = 1 ORDER BY RANDOM() LIMIT ?
```

The shape is the point: `ROW_NUMBER() OVER (PARTITION BY listing_id)` picks one photo per listing
*before* the random limit, so `LIMIT n` counts listings. `ORDER BY RANDOM() LIMIT n` on a join
counts photos, which is why the roadmap says that query is wrong (#L204).

---

## Step 0 — `ListingPublic`, the type that cannot carry a price

**Add:** `src/models/listing_public.py`. Inherit per #L155 (`ListingPublic(ListingCreate)` without
`price`), and **round `latitude`/`longitude` to 3 decimals** — `ListingCreate` carries them exact,
so the obvious "minus price" version ships a coordinate accurate enough to pin the listing on the
Leaflet map, and a local player reads the price off the map (#L29).

**New idea:** a *read model*. The filter lives in the type, not at the socket — which is why
`model_dump()` becomes safe to call anywhere. Filtering dicts at the socket layer is what #L155
rejects, and F2 already learned the lesson in one place (`_snapshot`); this generalises it.

**Check:** construct one from a `Listing` that has a price and assert `not hasattr(pub, "price")`,
plus a lat/lng that arrives as `50.0874654` and leaves as `50.087`.
**Done when:** that test passes and `models/__init__.py`'s `__all__` mentions it (#L245).
**Commit:** `feat: F3/0 ListingPublic`

## Step 1 — `draw_listings`: the whole game in one statement

**Change:** `src/repositories/listing_repository.py` — add `draw_listings(conn, city, count,
price_band)` (#L156); existing functions untouched. **Add:** `src/game/selection.py` holding the
draw policy (which band, no repeats) — the card puts it here, not in the repository, because "n
random listings for one game" is a rule about the game, not about the table.

Two rules decided now: listings for the **entire game** are drawn at `start_game`, never per round
(#L156), and no listing repeats within a game (#L204) — with `count = rounds_total` from the draw
itself, non-repetition is free as long as nobody re-draws, so say it in the docstring instead of
writing a set to protect a rule you could just not break.

**New idea:** the query budget is a design constraint, not a test (#L204). `SELECT COUNT(*)`-style
assertions come in step 8; write this as if each query cost money, because the acceptance says the
whole game may spend two.

**Check:** against the live DB (`data/` is gitignored, so for *manual* poking only — no test may
touch it, #L260): five Prague listings, each with exactly one `image_url`, all prices inside
500–20 000, and no price in the returned public objects.
**Done when:** one SQL statement per game draw, verified by logging `conn` calls or by counting in
step 8.
**Commit:** `feat: F3/1 the batch draw`

> **Done 2026-12-01, and it moved the state.** `draw_listings` returns
> `(Listing, list[Photo])` pairs — one statement, photos attached — and `selection.py` adds the
> policy on top: uniform inside `PRICE_BAND`, and a refusal rather than a padded draw when the city
> cannot supply `rounds`. Carrying those pairs to `start_game` turned out to need `state.py`
> changes this card never listed (see the roadmap's #L199): F1's three-field `Listing` cannot feed
> `round_started`, and `_open_round` had been emitting `[]` for the gallery. Covered by
> `tests/test_draw_listings.py` (11) and
> `test_a_round_carries_its_listing_and_its_gallery`. What is *not* done: the refusal is a bare
> `ValueError`, which nothing can catch narrowly — see step 4.

## Step 2 — move the room loop into `src/game/room.py` (no new behaviour)

**Add:** `src/game/room.py`, and this is the card's `room.py` (#L198): the actor that owns a
room's queue, its task and — from step 3 — its timer handle. Move `room_loop` and `_SystemClock`
out of `ws.py`; `_SystemClock`'s own docstring already says it moves here in F3.

`ws.py` then does one thing with rooms: `queue.put_nowait(cmd)`. The `_send_to_room` guard you
already have becomes the only room knowledge the socket side keeps. `RoomSupervisor` is F4's and
will land in this same file — name that in the module docstring so the file's shape is not
redesigned in two weeks.

**New idea:** the actor is a *thing*, not a function in the endpoint's file. Cheap here precisely
because it changes no behaviour.

**Check:** `pytest -q` — **all 48 tests still green, not one changed.** That suite is the net for
this step and the only reason the move is safe.
**Done when:** `grep -n "room_loop\|_SystemClock" src/api/ws.py` is empty and the F2 tests pass.
**Commit:** `refactor: F3/2 the room actor`

## Step 3 — the deadline becomes a message

**Change:** `src/game/room.py`. When the actor sees an event list containing `RoundStarted` or
`RoundEnded`, it (re)schedules `DeadlineReached(token)` — `call_at(loop.time() + seconds_left,
queue.put_nowait, DeadlineReached(token))`, keeping the handle; when a round leaves the phase that
had a deadline, it cancels the handle. `seconds_left` comes from
`(event.deadline_ms - clock.now()) / 1000`, never from `deadline_ms` directly (Part 0b).

**New idea:** the timer is a *producer of commands*, and it has no authority. It pushes a message
into the same queue a guess arrives on, and `handle()` throws it away if the token is stale — which
is why `cancel()` returning `False` is a non-event. The token is the guarantee, the handle is an
optimisation.

**Check:** no sockets. In a REPL or a throwaway script: a `Room` with a real `_SystemClock`,
`rounds=3`, feed it `StartGame(listings=<a few fake Listings>)`, and watch `round_ended` arrive
~30 s later with nobody guessing, **exactly once** (print every event; count them). Then the same
with `next_round` sent at second 3 and confirm no second evaluation 27 s later.
**Done when:** the two prints above show one evaluation each. Use a monkeypatched small
`ROUND_SECONDS` for the version you keep — see trap 8.
**Commit:** `feat: F3/3 the deadline is a message`

## Step 4 — `start_game` on the wire

**Change:** `src/api/ws.py` — a real `case CmdStartGame` instead of `NOT_YET`, host-guarded by
`state.py` (do not re-check it here), calling `draw_listings` through `selection.py`, then the
`room_loop`/`_wire` mapping for `GameStarted` and `RoundStarted`. `RoundStarted` now arrives with
`(listing, photos)` already paired by the draw, and this is the one place the secret is dropped:
`ListingPublic(**listing.model_dump(exclude={"price"}))`. It is a standalone model, not
`ListingCreate` minus `price` as #L155 worded it, and it *keeps* `id` — so the whole listing dumps
in and only the price is named away. Each `Photo` becomes `{"image_url": ..., "display_order": ...}`,
which is what tells the client which picture is the cover. `select_game_listings`'s `ValueError` also needs a home here:
a named `NotEnoughListings` so `ws.py` answers `error[NOT_ENOUGH_LISTINGS]` and keeps the socket
open, instead of a raise escaping `read()` and killing the connection mid-request.

**New idea:** `round_started` is the first frame in the project that carries a secret's *neighbour*.
Everything before it was rosters and settings. From here, `_wire` is a redaction boundary in earnest,
and `test_no_price_leak.py` (step 8) is what keeps it one.

**Check:** two browser tabs (Part T), host presses start. Both see `game_started` then
`round_started`, same `listing.id`, same `deadline_ms`, `round` token identical on both — and
`JSON.stringify` of the frame contains no `price`.
**Done when:** that works in a browser console, before anything is automated.
**Commit:** `feat: F3/4 start_game on the wire`

## Step 5 — `submit_guess`, and a round that closes on two causes

**Change:** `ws.py` — `case CmdSubmitGuess`; `_wire` for `GuessAck` (to the guesser only, it is a
receipt) and `GuessCount` (to the room). state.py already closes the round when `_waiting()` comes
back empty, and `_waiting()` counts **connected players without a guess**.

**New idea:** two independent causes, one evaluation. The last guess and the deadline both arrive
as messages; whichever is processed second finds the phase moved and does nothing. If you feel the
urge to add a lock or a `round_over` flag, stop — that instinct is the double-evaluation bug
looking for a home.

**Check:** two tabs, host guesses → the peer sees `guess_count{n:1,of:2}` and no value (#L127).
Peer guesses → `round_ended` arrives immediately, long before the timer, with both results.
Then: guess again *after* `round_ended` → `error[STALE_ROUND]` (or whatever state.py names it),
scores unchanged.
**Done when:** a round ends both ways and evaluates once, watched live.
**Commit:** `feat: F3/5 guesses close the round`

## Step 6 — `REVEALING`, `next_round`, and a game that finishes by itself

**Change:** `ws.py` — `case CmdNextRound`; `_wire` for `RoundEnded` and `GameFinished`. state.py
already sets a `REVEAL_SECONDS` deadline on entering `REVEALING` (#L90: *"`REVEALING` closes itself,
so the game doesn't get stuck waiting for the host"*), so step 3's handle covers it — `next_round`
only *shortens* it.

**New idea:** none, deliberately — this step is the reward for the shape. If it feels like it needs
a new idea, something upstream is wrong.

**Check:** the demo at #L203, and it is now reachable: five rounds, round 1 closing in ~4 s because
everyone guessed, round 2 running the full 30 s, evaluation switching on its own, `game_finished`
arriving with nobody clicking anything.
**Done when:** you can start a game and walk away from the keyboard until it ends.
**Commit:** `feat: F3/6 the game plays itself`

## Step 7 — `scripts/play_demo.py`, the manual acceptance for every phase after this

The roadmap assigns it to F3 (#L267) — *"serves as manual acceptance for every subsequent phase —
named by no `Add:` list ever written, so it belongs to F3, the first phase with something worth
driving end to end."*

A script, not a test: connect N clients to a running server, create/join/start, guess with a
deliberate spread, print every event with its `seq`, exit non-zero if the game never reaches
`game_finished`. You already have every piece — it is the harness from devlog `2026-11-30-01`
turned the right way round. **New idea:** a demo you run is worth more than a demo you remember
how to build, and F4/F5/F6 will each be accepted by running it.

**Check:** `python scripts/play_demo.py --players 3 --rounds 3` against a hand-started server.
**Commit:** `feat: F3/7 the demo script`

## Step 8 — the two tests the card mandates

**Add:** `tests/test_game_flow.py`, `tests/test_no_price_leak.py`.

1. **The query budget.** A counting wrapper around the connection — `class CountingConn` with
   `__getattr__` forwarding and an `execute` that increments — handed to the app, then one whole
   game, then `assert counter.n == 2` (#L204). Expect a surprise: the card says two, and whatever
   your second query is, you either justify it or kill it. Do not "fix" the number to match the
   card without knowing what the two are.
2. **No listing repeats within a game**, over several games and cities.
3. **A late guess is rejected** — the wire-level twin of what `test_state.py` proves in the
   abstract, i.e. through `ws.py` and `protocol.py`, because that path is new.
4. **`test_no_price_leak.py`**, which is why #L198 moved it up from F4: *"the first price crosses a
   socket in this phase, and `round_started.listing` is typed as a bare `dict` in `protocol.py`,
   which accepts anything."* Build one game's worth of **every** outbound event through `_wire` and
   assert on the encoded strings — reuse `wsclient.assert_no_price_leak`'s key walk, which already
   refuses `price`, `draw`, `listing`, `answer`, `correct` at any depth. A dict-typed field is the
   one place a Pydantic schema cannot help you, so the test is the schema.

**Done when:** `pytest -q` covers all four and the whole suite is green.
**Commit:** `test: F3/8 the query budget and the price wall`

---

## Part T — how to poke it by hand

Server first, **without `--reload`** (it wipes in-memory rooms mid-round — and with them your
timers):

```
.venv/Scripts/python.exe -m uvicorn src.api.main:app --port 8000
```

Two browser tabs, F12, the f2_steps.md Part T snippet in each — one creates, one joins with the
room code. To start a game from a console (there is no UI yet, and this is the whole reason
`play_demo.py` exists):

```js
ws.send(JSON.stringify({t: "set_settings", seq: 0, data: {city: "Prague", rounds: 3}}));
ws.send(JSON.stringify({t: "start_game", seq: 0, data: {}}));
ws.send(JSON.stringify({t: "submit_guess", seq: 0, data: {round: 1, price: 4200}}));
//  ^ "round" is the round TOKEN from round_started.round, not the round number. They are equal
//    only in round 1, which makes every bug here look fine exactly once.
```

`console.table` on `JSON.parse(e.data).data` is the fastest way to see what you are actually
sending. And when in doubt, read the server's `<<` line: it prints the raw frame.

---

## Traps, already on the register

1. **`loop.call_at` speaks monotonic seconds; `deadline_ms` is epoch ms.** Schedule from
   `deadline_ms - clock.now()` converted to seconds, and the unit bug becomes a round that ends in
   1970 or in 2140 rather than in 30 s. #measured-class
2. **`handle.cancel()` returns `False` when the timer already fired.** That is not a bug and not
   something to retry — the `round_token` check inside `handle()` is what makes a late
   `DeadlineReached` harmless. Never rely on cancel alone, and never add a second guard.
3. **One mechanism only.** If you ever type `wait_for` in the room loop, stop (#L201).
4. **`round_started.listing` is a `dict`** (protocol.py #L101). Pydantic will ship a `price` in it
   without a word. Step 8's leak test is the only thing standing between `model_dump()` of the
   wrong model and a graded demo that leaks the answer.
5. **Photos in a second query kills the budget** (#L204), and per-round photos kills it five times
   over. One windowed statement.
6. **`guess_count.of` counts connected players, not seats** (#L73) — `_waiting()` already gets this
   right; the mistake is computing `of` in `ws.py` from `len(room.players)` instead of from the
   event. This is the same distinction that made `4004` wrong last week (devlog `2026-11-30-01`).
7. **`round` means the token, not the round number.** `round_no` and `round` are both in
   `RoundStartedPayload` and they differ from round 2 onward. A client (or a test) that sends
   `round_no` will work exactly once.
8. **F1's tests do not cover the timer at all** — they call `room.handle(cmd)` with a `FakeClock`
   and never enter a loop, so `call_at` has zero coverage until you write some. Patch
   `src.game.state.ROUND_SECONDS` (it is imported by name, so patch it *there*) to 1 s, or set
   `deadline_ms` by hand; a test that really waits 30 s is a test nobody runs twice.
9. **The 48 F2 tests are your net, and two of them are load-bearing in a new way:** the bus is
   room-scoped and `write()` hangs up on `room_closed`, so `close_room` mid-game (which now exists)
   must still hit exactly one room. Re-run them after every step, not just after step 2.
10. **`--reload` and timers do not coexist.** Every save cancels every deadline in every room, mid
    round, and the room just sits there. Run the server plainly while working on steps 3–6.

## Rules for the whole phase

- One step = one new idea = one commit. Two new ideas means split the step.
- `print()` at the top of the actor showing every command it takes and every event it emits, with
  the token. Timing bugs are ordering bugs.
- Game logic stays in `state.py`. `room.py` schedules and delivers; `ws.py` routes and redacts. If
  an `if room.phase is ...` appears outside `state.py`, it is a bug regardless of whether it works.
- Never `asyncio.gather` across game logic (#L48). `call_at` is not a gather and stays legal.
- Hand-build every outbound snapshot; every listing that leaves the process leaves as
  `ListingPublic`.
- Decide the wildcard-round question before step 1, not inside it.

## F3 acceptance, verbatim from #L204

- [ ] **total SQL queries for the whole game = 2** (assert via a counting wrapper around the
      connection) — *"Read the budget as a design constraint, not a test: photos live in their own
      table, so calling `list_photos` per round breaks it immediately — `draw_listings` has to
      return listings with their photos in one statement (a `ROW_NUMBER() OVER (PARTITION BY
      listing_id)` window query, not `ORDER BY RANDOM() LIMIT n`). `selection.py` is half SQL, and
      that is where this phase is hard."*
- [ ] no listing repeats within a game
- [ ] late guess is rejected
- [ ] demo (#L203): *"a five-round game where round 1 closes after ~4s because everyone submitted,
      round 2 runs the full 30s, evaluation switches automatically, and final standings appear
      without clicking"*

## Language: English, project-wide

Decided 2026-12-01, and #L248 of the roadmap now says so. `listing_public.py`, `room.py`,
`selection.py` and both test files are written in English, like F2's modules. Existing Czech
comments elsewhere are translated when a file is opened for another reason, not in a sweep —
a churn-only diff is its own kind of noise.
