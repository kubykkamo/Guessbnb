"""USERS table. F6 (D-027): accounts are ours, so a password hash is a column again."""

from datetime import datetime

from pydantic import BaseModel, Field


class UserCreate(BaseModel):
    auth0_id: str = Field(..., min_length=1, max_length=128,
                          description="Subject claim; ours is local:<username>")
    # 30 here, 24 on the register endpoint (`api/rest.py`, from config.USERNAME_MAX). Only this module
    # and the tests build a UserCreate — no wire model uses it — so 24 is the limit a player can actually
    # hit. Left alone rather than quietly aligned, because changing a bound is a behaviour change and the
    # two numbers agreeing is not worth a surprise in a test that seeds a long name.
    username: str = Field(..., min_length=1, max_length=30, description="Display name, and the login handle")


class User(UserCreate):
    id: int
    global_score: int = Field(0, ge=0, description="Cumulative points across finished games")
    created_at: datetime
    # NULL for a row that cannot log in. Never sent out of rest.py — the leaderboard shapes its own body.
    password_hash: str | None = None
