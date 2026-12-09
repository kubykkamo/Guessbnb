"""Our own accounts (D-027): PBKDF2 hashes, HS256 tokens we sign, and the one read the socket makes.

No provider: `algorithms=[ALGORITHM]` is pinned so `alg: none` cannot arrive, and `exp` is required.
Read `config` at call time, never by name, so a test can change the secret and the TTL.
"""

import base64
import binascii
import hashlib
import hmac
import secrets
import time

import jwt

from src import config
from src.models import User
from src.repositories import user_repository

ALGORITHM = "HS256"
PBKDF2_SCHEME = "pbkdf2_sha256"
SUBJECT_PREFIX = "local:"      # what `users.auth0_id` holds now; the column kept its name (D-027)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    """`pbkdf2_sha256$iterations$salt$hash` — self-describing, so the cost can rise without a migration."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, config.PBKDF2_ITERATIONS)
    return f"{PBKDF2_SCHEME}${config.PBKDF2_ITERATIONS}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str | None) -> bool:
    """False for NULL, for a malformed string, and for a wrong password — one answer, three causes."""
    if not stored:
        return False
    try:
        scheme, iterations, salt, digest = stored.split("$")
        check = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
    except (binascii.Error, ValueError):
        return False
    if scheme != PBKDF2_SCHEME:
        return False
    return hmac.compare_digest(_b64(check), digest)


# Verified against when no username matches, so a wrong username costs what a wrong password costs.
# Without it, "no such user" answers ~100 ms sooner than "wrong password" and the latency is a list of
# accounts. Costs one derivation at import; the salt is thrown away.
DUMMY_HASH = hash_password(secrets.token_urlsafe(24))


def create_token(user: User) -> str:
    """`sub` is the user id as a string, which is what JWT's subject claim is defined to be."""
    now = int(time.time())
    return jwt.encode(
        {"sub": str(user.id), "username": user.username, "iat": now,
         "exp": now + config.JWT_TTL_SECONDS},
        config.JWT_SECRET, algorithm=ALGORITHM)


def decode_token(token: str) -> dict | None:
    """Claims, or None. Expired, forged and malformed all mean the same thing to every caller."""
    try:
        return jwt.decode(token, config.JWT_SECRET, algorithms=[ALGORITHM],
                          options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        return None


async def resolve_user(conn, token: str | None) -> User | None:
    """Token -> a `users` row, or None for a guest. Verifies the signature, so it creates nothing."""
    if not token or (claims := decode_token(token)) is None:
        return None
    try:
        user_id = int(claims["sub"])
    except (KeyError, TypeError, ValueError):
        return None
    return await user_repository.get_user(conn, user_id)
