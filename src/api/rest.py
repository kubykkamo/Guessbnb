"""The REST half: three endpoints, one query each, no auth on the public one.

Its own file because `main.py` ends with the static-files mount, which has to stay last or `/` swallows
every route registered after it; `include_router` before the mounts makes that ordering explicit.

The leaderboard has no rank column and no re-ranking — the ordering returned IS the ranking. Rows are
shaped to `{username, global_score}` here: a public list of strangers is not where an account's subject
claim belongs.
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

    Guests are absent because they have no `users` row. Ties are unordered: the index is
    `(global_score DESC)` and the query adds no second key, and every candidate tiebreak — who
    registered first, who scored first — is a rule nobody asked for.
    """
    players = await user_repository.list_users(request.app.state.conn, limit=limit, offset=0)
    return {"leaderboard": [{"username": u.username, "global_score": u.global_score}
                            for u in players]}
