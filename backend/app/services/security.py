import base64
import hashlib
import hmac
import re
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

import jwt

from backend.app.core import config

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# Memory-hard password hashing parameters using Python stdlib scrypt.
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SALT_BYTES = 16


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def validate_email(email: str) -> str:
    normalized = normalize_email(email)
    if not normalized or len(normalized) > 254 or not _EMAIL_RE.fullmatch(normalized):
        raise ValueError("Please enter a valid email address.")
    return normalized


def validate_password(password: str) -> str:
    if not isinstance(password, str):
        raise ValueError("Password must be a string.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(password) > 128:
        raise ValueError("Password must be at most 128 characters long.")
    if not any(ch.isalpha() for ch in password) or not any(ch.isdigit() for ch in password):
        raise ValueError("Password must contain at least one letter and one number.")
    return password


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SALT_BYTES)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(derived).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"))
        expected = base64.b64decode(parts[5].encode("ascii"))
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def constant_time_equals(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class JWTValidationError(ValueError):
    """Raised when a JWT fails signature, claim, expiration, or type verification."""


def create_access_jwt(
    user_id: str,
    session_id: str,
    now_utc: datetime | None = None,
) -> tuple[str, str, datetime]:
    """Create a signed access JWT (default 15m). Returns (token, jti, expires_at)."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_at = now + timedelta(minutes=config.ACCESS_TOKEN_EXPIRE_MINUTES)
    jti = str(uuid4())
    claims = {
        "sub": str(user_id),
        "sid": str(session_id),
        "jti": jti,
        "typ": "access",
        "iss": config.JWT_ISSUER,
        "aud": config.JWT_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(claims, config.JWT_SECRET_KEY, algorithm=config.JWT_ALGORITHM)
    return token, jti, expires_at


def create_refresh_jwt(
    user_id: str,
    session_id: str,
    family_id: str,
    now_utc: datetime | None = None,
) -> tuple[str, str, datetime]:
    """Create a signed refresh JWT (default 7d). Returns (token, jti, expires_at)."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_at = now + timedelta(days=config.REFRESH_TOKEN_EXPIRE_DAYS)
    jti = str(uuid4())
    claims = {
        "sub": str(user_id),
        "sid": str(session_id),
        "fid": str(family_id),
        "jti": jti,
        "typ": "refresh",
        "iss": config.JWT_ISSUER,
        "aud": config.JWT_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(claims, config.JWT_SECRET_KEY, algorithm=config.JWT_ALGORITHM)
    return token, jti, expires_at


def decode_jwt(token: str, expected_type: str) -> dict[str, Any]:
    """Strictly verify a JWT using the pinned signing algorithm and required claims."""
    if not token or not isinstance(token, str):
        raise JWTValidationError("Missing token.")

    required_claims = ["sub", "sid", "jti", "typ", "iss", "aud", "iat", "exp"]
    if expected_type == "refresh":
        required_claims.append("fid")

    try:
        payload = jwt.decode(
            token,
            config.JWT_SECRET_KEY,
            algorithms=[config.JWT_ALGORITHM],
            issuer=config.JWT_ISSUER,
            audience=config.JWT_AUDIENCE,
            options={"require": required_claims},
        )
    except jwt.ExpiredSignatureError as exc:
        raise JWTValidationError("Token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise JWTValidationError("Invalid token.") from exc

    if payload.get("typ") != expected_type:
        raise JWTValidationError(f"Expected '{expected_type}' token.")

    return payload


class AuthRateLimiter:
    """Thread-safe sliding-window rate limiter for login and registration attempts."""

    def __init__(self, max_attempts: int | None = None, window_seconds: int | None = None):
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = {}

    def check(self, key: str) -> tuple[bool, int]:
        limit = self._max_attempts if self._max_attempts is not None else config.AUTH_RATE_LIMIT_MAX_ATTEMPTS
        window = self._window_seconds if self._window_seconds is not None else config.AUTH_RATE_LIMIT_WINDOW_SECONDS
        now = time.monotonic()
        cutoff = now - window
        with self._lock:
            dq = self._events.get(key)
            if dq is None:
                dq = deque()
                self._events[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                retry_after = max(1, int(dq[0] + window - now) + 1)
                return False, retry_after
            dq.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


auth_rate_limiter = AuthRateLimiter()
