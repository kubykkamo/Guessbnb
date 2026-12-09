"""The read-only REST half. #L219 names `src/api/rest.py` as F5's, for one endpoint.

Why a file of its own when `main.py` already answers `/healthz` and `/api/cities`: the entry point ends
with the static-files mounts, and they have to stay LAST in that module or `/` swallows every route
registered after it. An endpoint that queries a table does not belong above them by accident, and
`include_router` before the mounts is the one line that makes the ordering explicit instead of inherited.

One endpoint, one query each, no auth — which is not an oversight but the shape the assignment asks for:
*"Každý hráč si může zobrazit globální žebříček"*, and #L297 reads *"přepočítá jejich umístění"* as the
ordering BEING the ranking. No rank column, no re-ranking when a newcomer arrives, nothing to keep in
step. The sort is the feature.

No `auth0_id` and no `id` either. `list_users` is the repository's own read and returns `User` models, so
the shape into `{username, global_score}` happens here: a public list of strangers is not a place to
publish the subject claim that keys their account, and #L256 is already uneasy about what this endpoint
shows.
"""

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from src import config
from src.api.auth import (DUMMY_HASH, SUBJECT_PREFIX, create_token, hash_password,
                          verify_password)
from src.repositories import user_repository

router = APIRouter()


class Credentials(BaseModel):
    username: str = Field(..., min_length=1, max_length=config.USERNAME_MAX)
    password: str = Field(..., min_length=config.PASSWORD_MIN, max_length=128)


@router.post("/api/register", status_code=201)
async def register(body: Credentials, request: Request) -> dict:
    """Username and password in, our own token out. A taken username says so — it is not a secret."""
    username = body.username.strip()
    conn = request.app.state.conn
    if not username:
        raise HTTPException(status_code=422, detail="Username needed.")
    if await user_repository.get_user_by_username(conn, username) is not None:
        raise HTTPException(status_code=409, detail="That username is taken.")
    try:
        user = await user_repository.create_account(
            conn, auth0_id=SUBJECT_PREFIX + username.lower(), username=username,
            password_hash=hash_password(body.password))
    except Exception:                       # the NOCASE UNIQUE index, raced by a concurrent register
        raise HTTPException(status_code=409, detail="That username is taken.") from None
    return {"token": create_token(user), "username": user.username,
            "expires_in": config.JWT_TTL_SECONDS}


@router.post("/api/login")
async def login(body: Credentials, request: Request) -> dict:
    """One answer for every failure: 401 "wrong username or password", so the form cannot enumerate accounts."""
    user = await user_repository.get_user_by_username(request.app.state.conn, body.username)
    # The dummy hash keeps a miss as slow as a hit; without it, "no such user" returns instantly and the
    # response time becomes the account list.
    candidate = user.password_hash if user is not None else DUMMY_HASH
    accepted = verify_password(body.password, candidate)
    if user is None or not accepted:
        raise HTTPException(status_code=401, detail="Wrong username or password.")
    return {"token": create_token(user), "username": user.username,
            "expires_in": config.JWT_TTL_SECONDS}


@router.get("/api/leaderboard")
async def get_leaderboard(request: Request,
                          limit: int = Query(10, ge=1, le=50,
                                             description="How many top accounts to return")) -> dict:
    """The global leaderboard: cumulative points, best first, accounts only.

    Guests are absent because they have no `users` row, which is #L223's "a host without `auth0_id`
    doesn't get persisted to the DB" showing up as a hole in the list rather than as a row of `None`s —
    the reason is the same fact, seen from the other end.

    Ties are not broken. `idx_users_score` is `(global_score DESC)` and the `SELECT` adds no second key,
    so two accounts on 100 come back in an order nothing specifies. `Room._standings()` makes the same
    admission about seat order ("the roadmap does not pick a tiebreak") rather than inventing a rule, and
    a leaderboard has the same excuse in stronger form: every candidate tiebreak — who registered first,
    who scored first — is a policy decision nobody asked for.
    """
    players = await user_repository.list_users(request.app.state.conn, limit=limit, offset=0)
    return {"leaderboard": [{"username": u.username, "global_score": u.global_score}
                            for u in players]}
