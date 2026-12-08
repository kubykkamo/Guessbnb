# F5 — the game ends, the score survives, and the room can start again

Broken out of [backend_roadmap.md](backend_roadmap.md) F5 (#L216–223). Same rules as
[f2_steps.md](f2_steps.md) and [f3_steps.md](f3_steps.md): one step = one new idea = one commit, and
every step ends with something you can check by eye.

**Add (#L218):** `src/repositories/game_result_repository.py`, `tests/test_persistence.py`.
**Change (#L219):** `src/repositories/{schema,user_repository}.py`, `src/game/state.py`,
`src/api/{ws,rest}.py`.

---

## The one deviation, stated before any code

**One table, not the two #L218 names.** `game_result` holds one row per scored player per game, with
`room_code`, `game_no`, `user_id`, `display_name`, `score`, `city`, `rounds`, `created_at`. There is
no `game_result_player` and no header row per game.

- **Why:** `docs/ERD.drawio` has three entities — users, listings, photos — and neither of the
  roadmap's two tables is among them. What `Guessbnb.docx` asks for is *"uloží výsledky přihlášených
  uživatelů … a přepočítá jejich umístění v globálním žebříčku"*, which is one row per scored player
  plus `users.global_score`. Nothing asks for a row per game.
- **What the header row was buying, and where it went instead:** the idempotency key #L223 demands
  ("repeated write of the same game changes nothing") is now `UNIQUE (room_code, game_no, user_id)`,
  and `city` / `rounds` are repeated per row rather than normalised away. Ten rows a game.
- **Cost:** nothing is lost that #L223 asks for. `game_no` is what makes a retry of the same game
  land on the same key rather than on the next number, which is why it lives on the `Room` and is not
  read back with `MAX(game_no) + 1` at write time.

Recorded as `D-025`, annotated on the F5 card rather than quietly rewritten.

## Also decided before any code

**The identity seam arrives in F5, the verification stays in F6** (decided 8 Dec, when F5 was started
and found to be unprovable without it, `D-026`). #L221's *"a logged-in guest mid-game receives
`token_refresh` and their seat is upgraded"* has a precondition nothing in the tree can satisfy: the
token checking was F6's, no token existed in any frame, so every seat was a guest and the write of the
result would persist nobody — an empty leaderboard and a `persisted` that can never be true. So
`src/api/auth.py`, F6's file, is created now with the seam it will grow: `resolve_user(conn, token)`
maps a dev token to a `users` row and verifies nothing. F6 grows the body to verify a JWT **we signed
ourselves** — the provider was dropped on 8 Dec, see `D-027` and the roadmap's *Own login* — and is not
expected to touch a caller. `config.DEV_AUTH` is the toggle #L230 asks for, and turning it off turns the
seam off with it.

`add_global_score` goes where #L221 puts it — `user_repository.py`, one row, the literal
`UPDATE users SET global_score = global_score + ?` — and not into a batched `UPDATE … FROM` in the
game repository. It does not commit, which is the one exception this module's
"every write ends with `commit()`" line carries, because #L221 asks for the game's queries to land in
a single commit and a bump that commits on its own would split a half-written game across two.

---

## Step 1 — `game_result`, one table, and the bump

The table, `record_game`, `add_global_score`, and the repository's own tests — the acceptance bullets
that need no socket: the exact integer sum, the idempotent rewrite, the guest who is not persisted.
Three statements for a game with accounts in it, zero for a game of guests, one commit either way.

## Step 2 — what the room has to remember

`state.py`, whole: `Player.user_id` (the seat's account, `None` for a guest), `Room.game_no` (which
game this room is playing, and half of the idempotency key), `RestartGame` → `GAME_OVER → LOBBY` with
players and settings kept and scores zeroed, and `PeerLeft.deliberate` — a host who leaves leaves the
room hostless, a host whose socket vanished does not, because F4 gives them 90 s to come back into
that seat. State-level tests only, no socket, because `handle()` is a function.

## Step 3 — a dev token makes a seat an account

`resolve_user`, `get_user_by_auth0_id`, `DEV_AUTH`. Seating reads a token on `create_room` /
`join_room`; `token_refresh` upgrades a seat mid-game **through the room's queue**, because #L191 is
the rule this project has now paid twice — the endpoint does not write room state.

## Step 4 — the write of the result

`publish` sees `GameFinished`, writes, and puts the truth into the frame it was about to send: the
write happens before the frame leaves, so `persisted` is a fact rather than a hope (#L255). This is
the step that breaks `test_game_flow.py`'s provisional `persisted is False` — that assertion's own
docstring says a failure here is the news that the write exists, so it is updated, not edited.

## Step 5 — `restart_game` reaches the wire

The payload exists (step 2's protocol note explains why it is a line #L98–109 does not have); what is
missing is `CmdRestartGame` in the union and a `case` in `read()`. Without these the docx's *"spustit
hru znovu"* is a transition nobody can ask for.

## Step 6 — `GET /api/leaderboard`

`src/api/rest.py`, `list_users` reused rather than a second read written (#L297: *"one `GET` and one
`SELECT … ORDER BY global_score`"*), and the ordering is the ranking — no rank column, no re-ranking.
`auth0_id` stays in the repository; a public endpoint does not get to leak it.

## Step 7 — the client's last two stubs

*Play again* and the global leaderboard, which `room.html` currently declines to render *"as a button
that does nothing"*. One click handler, one `fetch`, one list.

## Step 8 — the acceptance list, read line by line

#L223's six bullets, each traced to the test that holds it, and the two that need writing — a game
that plays on hostless to its end, and `close_room` disconnecting everyone. Then the paperwork the
roadmap asks an finished phase to leave behind: the card annotated with the one-table amendment,
`D-025`/`D-026`, `OPEN.md`, and `play_demo.py` given a token so the leaderboard fills on a real run.

---

## What is deliberately not here

- **Any verification at all** — F6's, and after `D-027` it is a signature of our own making: HS256, one
  secret, `algorithms` pinned, `exp` required, plus `POST /api/register` and `POST /api/login`. No JWKS,
  no `kid` rotation, no `aud` argument — those were questions about somebody else's token.
  `resolve_user` verifies nothing today; that sentence is in its docstring, not just here.
- **A second table.** See the deviation above.
- **`resume` upgrading identity.** #L221 mandates the upgrade for `token_refresh` only; a resume
  carrying a token is F6's to look at, once there is something to check.
- **Durable retries for a failed write.** Risk #L255 stands as written: `persisted: false` declares
  it, the points are not kept anywhere else. The outbox table that would fix it violates the
  *"game only in RAM"* rule.
