# Guessbnb — development diary

Main page of the diary. It serves two purposes:

1. **Backwards** it holds the already-made history (28 Oct – 5 Nov 2026,
   21 commits) — what was done, what broke, why it was decided this way.
2. **Forwards** it is the place you append to after every finished step.
   The shape copes with days piling up: one file per day, three registers that
   cut across days.

## How to read it and how to write it

| File | What it is | When it changes |
|---|---|---|
| `development_history.md` *(this one)* | contents, timeline, phase status, things that span across days | when a day file appears or a phase moves on |
| [devlog/TEMPLATE.md](devlog/TEMPLATE.md) | entry template | almost never |
| [devlog/](devlog/) `YYYY-MM-DD-*.md` | **entries**, one file per working day | after every finished step |
| [devlog/DECISIONS.md](devlog/DECISIONS.md) | register of decisions `D-###` | when a decision with consequences is made |
| [devlog/PROBLEMS.md](devlog/PROBLEMS.md) | register of problems `P-###`: symptom → cause → fix → lesson | when something cost you more than 10 minutes |
| [devlog/OPEN.md](devlog/OPEN.md) | open questions `Q-###`, risks, debt | when something is unclear or deliberately postponed |

Rules that keep the diary readable in half a year:

- **An entry does not belong in the commit message.** A commit carries *what*,
  the diary carries *why* and *what you tried first*.
- **IDs are anchors.** Cite `D-014`, `P-007`, `Q-003` in code and in test
  comments too. A number is never reused or renamed, you only add a line with
  the new status.
- **Never invent an intention you cannot see in the code.** Where an entry
  cannot follow from the diff, it says `fill in`, or the line is left out.
- **An entry is short.** 8–15 lines per step; depth belongs in the diff and in
  the code.
- **A new day = a new file.** Old days are not rewritten or merged, at most you
  add a "follows up on" line.

Start a new day with `./docs/devlog/new-entry.sh "one-line summary"` and pick
the blocks you need from the template.

## Timeline

| Day | File | Commits | Phase | Substance |
|---|---|---|---|---|
| **28 Oct** | [2026-10-28-data-layer.md](devlog/2026-10-28-data-layer.md) | `8163565` | base | models, repositories, DDL, 7 design documents |
| **31 Oct** | [2026-10-31-schema-etl-plan.md](devlog/2026-10-31-schema-etl-plan.md) | `4732f98` `83ff6e4` `5c4bc65` `a43ef62` | ETL | +8 columns, scraper Airbnb → R2 → SQLite, roadmap F0–F6 |
| **2 Nov** | [2026-11-02-f0-api-skeleton.md](devlog/2026-11-02-f0-api-skeleton.md) | `5860849` `eeebd83` `67bd9bb` `fbfff76` `ed4e739` | **F0** | config, FastAPI, `/healthz`, `/api/cities`, English comments |
| **3 Nov** | [2026-11-03-scoring.md](devlog/2026-11-03-scoring.md) | `fe12d6d` | F1 | exponential points + first 12 tests, skeleton of `state.py` |
| **4 Nov** | [2026-11-04-state-machine.md](devlog/2026-11-04-state-machine.md) | `8c8d100` `58714fa` `7e363b8` | F1 | `Room.handle()`, `Clock`, first test of the machine |
| **5 Nov** | [2026-11-05-f1-tests.md](devlog/2026-11-05-f1-tests.md) | `80d1530` `9bfee1f` `bb948a9` `94740bc` `5f476bb` `a1accfb` `7064d4a` | F1 | acceptance tests T2–T4, pytest from the root, two refactors, one fix |
| **4 Dec** | [2026-12-04.md](devlog/2026-12-04.md) | not committed | **F4** | `PeerReconnected`, `resume` → snapshot, `RoomSupervisor` at last; one grace number, not two (`D-023`, `D-024`) |

## Architecture today

```text
src/api/main.py      ──> src/repositories/{db, listing_repository}
src/repositories/*   ──> src/models                        (no classes)
scraper.py           ──> src.models, DB_PATH, SCHEMA       (own sync sqlite3 + requests + boto3)
src/game/state.py    ──> src/config, src/game/scoring
tests/*              ──> src/game/state                    (pytest, FakeClock)
```

Conventions that survived all 21 commits: repositories without classes and
`conn` as the first parameter, `SELECT *` + `Model(**dict(row))`, DDL only in
[`schema.py`](../src/repositories/schema.py), `data/` outside git, tests on
`:memory:`, game state outside the DB.

What the target design ([Component.drawio](Component.drawio)) still does not
have: `ws.py`, `bus.py`, `protocol.py`, `room.py`, `selection.py`,
`ListingPublic`, `draw_listings`, result tables, Auth0, Docker.

## Phase status

| Phase | Content | Status |
|---|---|---|
| F0 | skeleton: config, FastAPI, `/healthz`, `/api/cities` | ✅ done (I did not start the app) |
| F1 | `scoring`, `state`, tests, `pytest.ini` | 🟡 4 of 6 acceptance criteria |
| F2 | WS transport, lobby, `InProcessBus` | ⬜ |
| F3 | `draw_listings` draw, `ListingPublic` | ⬜ |
| F4 | disconnect, `resume` → snapshot, `RoomSupervisor` + TTL | ✅ as **reduced** 2026-11-29 (#L206): replay buffer, host transfer and soak all cut |
| F5 | `game_result`, `global_score`, leaderboard | ⬜ |
| F6 | Auth0, Docker, `SIGTERM` | ⬜ |

Missing from F1: a property test on `scoring`, the guess/deadline same-ms race,
`seed_listings` in the sense of the roadmap. Details in the
[3.–5. Nov entries](devlog/2026-11-05-f1-tests.md).

## Worth remembering (the most valuable lines of the diary)

- Points are `round(100 · exp(-2.3 · |guess−real| / real))`, **not** what the
  assignment says. Reason and consequences: [`D-011`](devlog/DECISIONS.md).
- `uvicorn --workers 1` is a ceiling, not a preference: room registries live in
  the RAM of the process.
- A deadline is a message in the queue, not a callback; `round_token` discards
  stale messages.
- Comments are in English since [`ed4e739`](devlog/2026-11-02-f0-api-skeleton.md),
  even though the [roadmap](backend_roadmap.md) (line 248) claims the opposite —
  the roadmap was never updated.
- Tests at `HEAD`: `python -m pytest -q` → **16 passed** (verified on `7064d4a`).

## How to walk through the history

```bash
git log --reverse --pretty='%h %ad %s' --date=short   # the timeline
git log -p -- src/game/state.py                       # evolution of the machine
git show 7064d4a                                      # how the tests matured
python -m pytest -q                                   # 16 passed
```

Recommended order for a newcomer: [roadmap](backend_roadmap.md) →
the diary from [28 Oct](devlog/2026-10-28-data-layer.md) →
[src/game/state.py](../src/game/state.py) →
[tests/test_state.py](../tests/test_state.py) →
[scraper.py](../scraper.py).
