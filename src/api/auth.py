"""Identity: the seam F5 needs, without the verification F6 puts behind it.

#L221 asks that *"a logged-in guest mid-game receives `token_refresh` and their seat is upgraded so the
whole game is saved"*. Nothing in the tree could satisfy that sentence before this file existed: F6 owns
the token checking (#L31's `DEV_AUTH` row, #L230), so no frame carried an identity, every seat was a
guest, and `record_game` persisted nobody — an F5 whose acceptance can never be observed is worse than
an F5 that is not finished, because it looks done. (`D-026`.)

So this file is the seam and not the feature. **`resolve_user` verifies nothing.** A dev token is a
string of the form `dev:<name>` and whoever sends one is that account, which is exactly the `DEV_AUTH`
stub #L31 decided on and exactly what `config.DEV_AUTH` switches off. F6 grows the body: verify a JWT
**we signed ourselves** — HS256, one secret from the environment, `algorithms=["HS256"]` pinned so
`alg: none` cannot arrive, `exp` required — and read the account from `sub`. The provider was dropped on
8 Dec (`D-027`, roadmap *Own login*), which is why there is no JWKS to fetch and no `kid` to rotate
here, and why this file is the one F6 edits rather than one it deletes: the three call sites in `ws.py`
are expected to survive the change untouched.

The boundary that keeps this honest is the same one the scope cuts kept (#L296): persistence and the
leaderboard are keyed to `users.auth0_id`, so an account is a row in `users` and nothing a socket
asserts about itself.

One import breaks the project's habit on purpose: `from src import config` and `config.DEV_AUTH` at
call time, not `from src.config import DEV_AUTH`. A name imported at module load is frozen at whatever
it was when the file was read, and a toggle a test cannot flip is a toggle whose OFF path is untested.
"""

from src import config
from src.models import User, UserCreate
from src.repositories import user_repository

DEV_PREFIX = "dev:"
DEV_NAME_MAX = 24          # the wire's own limit on a display name (`CreateRoomPayload`), so one
                           # number governs both — `UserCreate` allows 30 and would be a second story


async def resolve_user(conn, token: str | None) -> User | None:
    """Token -> a `users` row, or None for a guest. Creates the row the first time it sees an account.

    Returns None rather than raising for every kind of "I cannot honour this", because the three cases
    mean different things to the three callers: joining without a token is a guest (normal), joining
    with one this build cannot read is also a guest (and the seat says so in the roster), while
    `token_refresh` asks explicitly and therefore answers `INVALID_TOKEN` — that decision belongs to the
    caller, which is the only one who knows whether somebody pressed something.
    """
    if not token or not config.DEV_AUTH or not token.startswith(DEV_PREFIX):
        return None

    name = token[len(DEV_PREFIX):].strip()
    if not 1 <= len(name) <= DEV_NAME_MAX:
        return None                                  # empty, whitespace, or longer than the wire allows

    auth0_id = f"dev|{name}"                         # the shape a real subject claim has, so the column
                                                     # does not change shape when F6 arrives
    if (existing := await user_repository.get_user_by_auth0_id(conn, auth0_id)) is not None:
        return existing

    # First sight of this account. `create_user` commits — deliberately not the single-commit rule
    # #L221 asks of the game's write: an account appearing is its own unit of work, and it happens when
    # somebody joins, long before anybody knows what game it will end up in. The username is the token's
    # own name rather than a display name, because risk #L256 is real (nothing makes `users.username`
    # unique or moderate it) and this is the only name this build has any right to store.
    return await user_repository.create_user(conn, UserCreate(auth0_id=auth0_id, username=name))
