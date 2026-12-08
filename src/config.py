"""Game constants. The only place where the rules change - see docs/backend_roadmap.md."""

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
DEV_AUTH = True          # F5: the identity seam (api/auth.py) accepts "dev:<name>" tokens and verifies
                         # NOTHING. It exists because #L221 asks for a logged-in guest to be upgraded
                         # mid-game while #L168 leaves the token checking to F6, and a phase cannot be
                         # accepted against an empty leaderboard. False means no identity at all: every
                         # seat is a guest and nothing is persisted. #L230 is where this toggle earns
                         # its keep. Read as `config.DEV_AUTH` — imported by name it could not be
                         # flipped by a test, and a toggle nobody can switch off is not a toggle.
ROOM_SWEEP_SECONDS = 5       # F4: how often the supervisor looks. Picked. Costs one pass over the
                             # room registry every five seconds and decides how late a reap lands
                             # (worst case GRACE + SWEEP), so it is latency, never correctness.
