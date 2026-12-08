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

from fastapi import APIRouter, Query, Request

from src.repositories import user_repository

router = APIRouter()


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
