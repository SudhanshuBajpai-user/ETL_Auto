from datetime import datetime, timezone
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core import config
from backend.app.database.connection import get_db
from backend.app.database.models import UploadRecord, User, UserSession
from backend.app.services.auth_service import get_jwt_session_and_user
from backend.app.services.file_services import UploadError, validate_upload_id
from backend.app.services.security import constant_time_equals


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    raw_access = request.cookies.get(config.ACCESS_COOKIE_NAME)
    if not raw_access:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    found = await get_jwt_session_and_user(db, raw_access)
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token.",
        )

    session_row, user = found
    request.state.session = session_row
    request.state.user = user
    return user


async def require_csrf(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> User:
    """Validate X-CSRF-Token header against the server-side session token."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return current_user

    session_row: UserSession | None = getattr(request.state, "session", None)
    if session_row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    header_token = request.headers.get("X-CSRF-Token")
    if not constant_time_equals(header_token, session_row.csrf_token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token.",
        )
    return current_user


async def verify_upload_ownership(
    db: AsyncSession,
    upload_id: str,
    user_id: UUID,
    now_utc: datetime | None = None,
) -> UploadRecord:
    """Enforce that an upload exists, belongs to user_id, and has not expired."""
    try:
        validated_id = validate_upload_id(upload_id)
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    result = await db.execute(
        select(UploadRecord).where(UploadRecord.upload_id == UUID(validated_id))
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Upload '{validated_id}' was not found.",
        )

    if record.user_id != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this dataset.",
        )

    now = now_utc or datetime.now(timezone.utc)
    if record.status == "expired" or record.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This upload has expired and is no longer available.",
        )

    return record
