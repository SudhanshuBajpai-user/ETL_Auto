from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core import config
from backend.app.database.models import DailyUploadQuota, UploadRecord, User, UserSession
from backend.app.services.security import (
    JWTValidationError,
    constant_time_equals,
    create_access_jwt,
    create_refresh_jwt,
    decode_jwt,
    generate_token,
    hash_password,
    hash_session_token,
    validate_email,
    validate_password,
    verify_password,
)


class AuthError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class QuotaExceededError(Exception):
    def __init__(
        self,
        message: str,
        daily_limit: int,
        used: int,
        remaining: int,
        resets_at: str,
        quota_date: str,
    ):
        self.message = message
        self.status_code = 429
        self.daily_limit = daily_limit
        self.used = used
        self.remaining = remaining
        self.resets_at = resets_at
        self.quota_date = quota_date
        super().__init__(message)

    def to_payload(self) -> dict[str, Any]:
        return {
            "detail": self.message,
            "error_code": "DAILY_QUOTA_EXCEEDED",
            "daily_limit": self.daily_limit,
            "used": self.used,
            "remaining": self.remaining,
            "quota_date": self.quota_date,
            "resets_at": self.resets_at,
        }


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def get_quota_window(now_utc: datetime | None = None) -> tuple[date, datetime]:
    """Return (quota_date, next_reset_utc) using the configured application timezone."""
    tz = ZoneInfo(config.APP_TIMEZONE)
    current = (now_utc or _utc_now()).astimezone(timezone.utc)
    local_now = current.astimezone(tz)
    quota_date = local_now.date()
    next_local_midnight = datetime.combine(quota_date + timedelta(days=1), time.min, tzinfo=tz)
    return quota_date, next_local_midnight.astimezone(timezone.utc)


def serialize_user(user: User) -> dict[str, Any]:
    return {
        "id": str(user.id),
        "email": user.email,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


async def register_user(db: AsyncSession, email: str, password: str) -> User:
    try:
        clean_email = validate_email(email)
        clean_password = validate_password(password)
    except ValueError as exc:
        raise AuthError(str(exc), 400) from exc

    user = User(
        email=clean_email,
        password_hash=hash_password(clean_password),
        is_active=True,
    )
    db.add(user)
    try:
        await db.commit()
        await db.refresh(user)
    except IntegrityError as exc:
        await db.rollback()
        raise AuthError("An account with this email already exists.", 409) from exc
    return user


async def authenticate_user(db: AsyncSession, email: str, password: str) -> User:
    clean_email = (email or "").strip().lower()
    if not clean_email or not password:
        raise AuthError("Invalid email or password.", 401)

    result = await db.execute(select(User).where(User.email == clean_email))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        raise AuthError("Invalid email or password.", 401)
    return user


async def create_jwt_session(
    db: AsyncSession,
    user_id: UUID,
    now_utc: datetime | None = None,
) -> tuple[UserSession, str, str, str]:
    """Create a JWT-backed session and return (session_row, access_jwt, refresh_jwt, csrf_token)."""
    now = now_utc or _utc_now()
    session_id = uuid4()
    family_id = uuid4()
    csrf_token = generate_token()

    access_jwt, _access_jti, _access_exp = create_access_jwt(
        user_id=str(user_id),
        session_id=str(session_id),
        now_utc=now,
    )
    refresh_jwt, refresh_jti, refresh_exp = create_refresh_jwt(
        user_id=str(user_id),
        session_id=str(session_id),
        family_id=str(family_id),
        now_utc=now,
    )

    session_row = UserSession(
        id=session_id,
        user_id=user_id,
        token_hash=hash_session_token(refresh_jwt),
        csrf_token=csrf_token,
        auth_scheme="jwt",
        family_id=family_id,
        refresh_jti=refresh_jti,
        previous_token_hash=None,
        rotated_at=None,
        last_used_at=now,
        created_at=now,
        expires_at=refresh_exp,
    )
    db.add(session_row)
    await db.commit()
    await db.refresh(session_row)
    return session_row, access_jwt, refresh_jwt, csrf_token


async def get_jwt_session_and_user(
    db: AsyncSession,
    raw_access_jwt: str | None,
    now_utc: datetime | None = None,
) -> tuple[UserSession, User] | None:
    """Validate an access JWT and confirm its backing PostgreSQL session is still active."""
    if not raw_access_jwt:
        return None
    try:
        payload = decode_jwt(raw_access_jwt, expected_type="access")
        user_id = UUID(str(payload["sub"]))
        session_id = UUID(str(payload["sid"]))
    except (JWTValidationError, ValueError):
        return None

    now = now_utc or _utc_now()
    stmt = (
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(
            UserSession.id == session_id,
            UserSession.user_id == user_id,
            UserSession.auth_scheme == "jwt",
        )
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        return None
    session_row, user = row
    if session_row.revoked_at is not None or session_row.expires_at <= now or not user.is_active:
        return None
    return session_row, user


async def rotate_refresh_session(
    db: AsyncSession,
    raw_refresh_jwt: str | None,
    expected_csrf_token: str | None = None,
    now_utc: datetime | None = None,
) -> tuple[UserSession, User, str, str, str]:
    """Validate, rotate, and detect reuse of a refresh JWT inside a locked transaction."""
    if not raw_refresh_jwt:
        raise AuthError("Refresh token required.", 401)
    try:
        payload = decode_jwt(raw_refresh_jwt, expected_type="refresh")
        user_id = UUID(str(payload["sub"]))
        session_id = UUID(str(payload["sid"]))
        family_id = UUID(str(payload["fid"]))
    except (JWTValidationError, ValueError) as exc:
        raise AuthError("Invalid or expired refresh token.", 401) from exc

    now = now_utc or _utc_now()
    incoming_hash = hash_session_token(raw_refresh_jwt)

    row_stmt = (
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(UserSession.id == session_id)
        .with_for_update()
    )
    row = (await db.execute(row_stmt)).first()
    if row is None:
        await db.rollback()
        raise AuthError("Invalid or expired refresh session.", 401)

    session_row, user = row
    if (
        session_row.auth_scheme != "jwt"
        or session_row.user_id != user_id
        or session_row.family_id != family_id
        or session_row.revoked_at is not None
        or session_row.expires_at <= now
        or not user.is_active
    ):
        await db.rollback()
        raise AuthError("Session is invalid, expired, or revoked.", 401)

    if expected_csrf_token is not None and not constant_time_equals(
        expected_csrf_token, session_row.csrf_token
    ):
        await db.rollback()
        raise AuthError("Invalid or missing CSRF token.", 403)

    # Refresh-token reuse detection: verify both full JWT hash and refresh JTI.
    incoming_jti = str(payload["jti"])
    if (
        incoming_hash != session_row.token_hash
        or (session_row.refresh_jti is not None and session_row.refresh_jti != incoming_jti)
    ):
        await db.execute(
            update(UserSession)
            .where(
                UserSession.family_id == family_id,
                UserSession.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        await db.commit()
        raise AuthError("Refresh token reuse detected. Please log in again.", 401)

    new_access_jwt, _new_access_jti, _new_access_exp = create_access_jwt(
        user_id=str(user_id),
        session_id=str(session_id),
        now_utc=now,
    )
    new_refresh_jwt, new_refresh_jti, new_refresh_exp = create_refresh_jwt(
        user_id=str(user_id),
        session_id=str(session_id),
        family_id=str(family_id),
        now_utc=now,
    )

    session_row.previous_token_hash = session_row.token_hash
    session_row.token_hash = hash_session_token(new_refresh_jwt)
    session_row.refresh_jti = new_refresh_jti
    session_row.rotated_at = now
    session_row.last_used_at = now
    session_row.expires_at = new_refresh_exp
    await db.commit()
    await db.refresh(session_row)

    return session_row, user, new_access_jwt, new_refresh_jwt, session_row.csrf_token


async def revoke_jwt_session(
    db: AsyncSession,
    session_id: UUID,
    now_utc: datetime | None = None,
) -> None:
    result = await db.execute(select(UserSession).where(UserSession.id == session_id))
    session_row = result.scalar_one_or_none()
    if session_row is not None and session_row.revoked_at is None:
        session_row.revoked_at = now_utc or _utc_now()
        await db.commit()


async def create_session(
    db: AsyncSession,
    user_id: UUID,
    now_utc: datetime | None = None,
) -> tuple[UserSession, str, str]:
    raw_token = generate_token()
    csrf_token = generate_token()
    now = now_utc or _utc_now()
    expires_at = now + timedelta(hours=config.SESSION_EXPIRY_HOURS)

    session_row = UserSession(
        user_id=user_id,
        token_hash=hash_session_token(raw_token),
        csrf_token=csrf_token,
        created_at=now,
        expires_at=expires_at,
    )
    db.add(session_row)
    await db.commit()
    await db.refresh(session_row)
    return session_row, raw_token, csrf_token


async def get_session_and_user(
    db: AsyncSession,
    raw_token: str | None,
    now_utc: datetime | None = None,
) -> tuple[UserSession, User] | None:
    if not raw_token:
        return None
    token_hash = hash_session_token(raw_token)
    now = now_utc or _utc_now()

    stmt = (
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(UserSession.token_hash == token_hash)
    )
    row = (await db.execute(stmt)).first()
    if row is None:
        return None
    session_row, user = row
    if session_row.revoked_at is not None:
        return None
    if session_row.expires_at <= now:
        return None
    if not user.is_active:
        return None
    return session_row, user


async def revoke_session(
    db: AsyncSession,
    raw_token: str | None,
    now_utc: datetime | None = None,
) -> None:
    if not raw_token:
        return
    token_hash = hash_session_token(raw_token)
    result = await db.execute(select(UserSession).where(UserSession.token_hash == token_hash))
    session_row = result.scalar_one_or_none()
    if session_row is not None and session_row.revoked_at is None:
        session_row.revoked_at = now_utc or _utc_now()
        await db.commit()


async def get_quota_status(
    db: AsyncSession,
    user_id: UUID,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    quota_date, resets_at_utc = get_quota_window(now_utc)
    result = await db.execute(
        select(DailyUploadQuota.uploads_count).where(
            DailyUploadQuota.user_id == user_id,
            DailyUploadQuota.quota_date == quota_date,
        )
    )
    used = int(result.scalar_one_or_none() or 0)
    daily_limit = config.DAILY_UPLOAD_LIMIT
    remaining = max(0, daily_limit - used)
    return {
        "daily_limit": daily_limit,
        "used": used,
        "remaining": remaining,
        "quota_date": quota_date.isoformat(),
        "resets_at": resets_at_utc.isoformat(),
    }


async def reserve_upload_quota(
    db: AsyncSession,
    user_id: UUID,
    now_utc: datetime | None = None,
) -> tuple[date, dict[str, Any]]:
    """Atomically reserve one daily upload slot using INSERT ON CONFLICT + SELECT FOR UPDATE."""
    now = now_utc or _utc_now()
    quota_date, resets_at_utc = get_quota_window(now)
    daily_limit = config.DAILY_UPLOAD_LIMIT

    upsert_stmt = (
        pg_insert(DailyUploadQuota)
        .values(
            user_id=user_id,
            quota_date=quota_date,
            uploads_count=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_daily_upload_quotas_user_date")
    )
    await db.execute(upsert_stmt)

    row_stmt = (
        select(DailyUploadQuota)
        .where(
            DailyUploadQuota.user_id == user_id,
            DailyUploadQuota.quota_date == quota_date,
        )
        .with_for_update()
    )
    quota_row = (await db.execute(row_stmt)).scalar_one()

    if quota_row.uploads_count >= daily_limit:
        used = int(quota_row.uploads_count)
        await db.rollback()
        raise QuotaExceededError(
            message=f"Daily upload limit of {daily_limit} files reached. Quota resets at {resets_at_utc.isoformat()}.",
            daily_limit=daily_limit,
            used=used,
            remaining=0,
            resets_at=resets_at_utc.isoformat(),
            quota_date=quota_date.isoformat(),
        )

    quota_row.uploads_count += 1
    quota_row.updated_at = now
    used = int(quota_row.uploads_count)
    await db.commit()

    return quota_date, {
        "daily_limit": daily_limit,
        "used": used,
        "remaining": max(0, daily_limit - used),
        "quota_date": quota_date.isoformat(),
        "resets_at": resets_at_utc.isoformat(),
    }


async def release_upload_quota(
    db: AsyncSession,
    user_id: UUID,
    quota_date: date,
) -> None:
    """Safely release a previously reserved quota slot when an upload fails."""
    await db.execute(
        text(
            """
            UPDATE daily_upload_quotas
            SET uploads_count = GREATEST(uploads_count - 1, 0),
                updated_at = NOW()
            WHERE user_id = :user_id AND quota_date = :quota_date;
            """
        ),
        {"user_id": user_id, "quota_date": quota_date},
    )
    await db.commit()


async def record_upload_in_db(
    db: AsyncSession,
    upload_id: str,
    user_id: UUID,
    original_filename: str,
    stored_filename: str,
    extension: str,
    size_bytes: int,
    uploaded_at: datetime,
    expires_at: datetime,
) -> UploadRecord:
    record = UploadRecord(
        upload_id=UUID(upload_id),
        user_id=user_id,
        original_filename=original_filename,
        stored_filename=stored_filename,
        extension=extension,
        size_bytes=size_bytes,
        status="uploaded",
        uploaded_at=uploaded_at,
        expires_at=expires_at,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record
