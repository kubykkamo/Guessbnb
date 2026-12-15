"""Game constants. The only place where the rules change - see docs/backend_roadmap.md."""

import os

ROOM_CODE_LENGTH = 6      # wireframes show 5, RoomCode in the ERD says 6 -> 6, the constant is one line
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # without I, O, 0, 1 - so the code can be copied from speech
ROUNDS_RANGE = (3, 10)    # range from the wireframe, default 5 according to Sequential.drawio
MAX_PLAYERS = 10          # Connected players (3 / 10) from the wireframe
ROUND_SECONDS = 30    # the loop in Sequential.drawio
REVEAL_SECONDS = 8        # the mock writes "Next round in 5…", we keep 8 s to read the results
PRICE_BAND = (500, 20_000)   # CZK/night - the lower bound cuts trips, the upper castles for 1.1 mil.
ROOM_GRACE_SECONDS = 90      # F4: how long a room with NO connected player is left alive before the
                             # supervisor reaps it. #L75 says "kills actors without players after a
                             # TTL" and gives no number -> picked. It is the window a disconnected
                             # player has to `resume`, so it has to outlast a phone reloading on a
                             # train; 90 s does, and an abandoned room still is not resident for long.
# HS256 key for our own tokens (D-027). Set GUESSBNB_SECRET anywhere it matters; the fallback is for
# local runs only — with it, anyone who reads this file can mint a token for any account on this host.
JWT_SECRET = os.environ.get("GUESSBNB_SECRET", "dev-secret-not-for-production-change-this")
JWT_TTL_SECONDS = 60 * 60 * 12   # a session lasts half a day, then /api/login again.
PBKDF2_ITERATIONS = 240_000      # ~100 ms per login on one core; the brute-force cost that is free.
USERNAME_MAX = 24                # One name, one length. `game/protocol.py` puts it on the wire,
                                 # `api/rest.py` on the account, and index.html declares it as the
                                 # inputs' maxlength — which tests/test_client_limits.py keeps honest,
                                 # because a form that stops at 24 while the API allows 32 truncates
                                 # what a player typed with no message at all.
PASSWORD_MIN = 8
ROOM_SWEEP_SECONDS = 5       # F4: how often the supervisor looks. Picked. Costs one pass over the
                             # room registry every five seconds and decides how late a reap lands
                             # (worst case GRACE + SWEEP), so it is latency, never correctness.
