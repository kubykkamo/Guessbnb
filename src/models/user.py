"""USERS table. F6 (D-027): accounts are ours, so a password hash is a column again."""

from datetime import datetime

from pydantic import BaseModel, Field


class UserCreate(BaseModel):
    auth0_id: str = Field(..., min_length=1, max_length=128,
                          description="Subject claim; ours is local:<username>")
    username: str = Field(..., min_length=1, max_length=30, description="Zobrazované jméno")


class User(UserCreate):
    id: int
    global_score: int = Field(0, ge=0, description="Kumulativní skóre")
    created_at: datetime
    # NULL for a row that cannot log in. Never sent out of rest.py — the leaderboard shapes its own body.
    password_hash: str | None = None
