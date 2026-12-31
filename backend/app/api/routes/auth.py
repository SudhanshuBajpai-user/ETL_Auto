from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.dependencies import get_current_user, require_csrf
from backend.app.core import config
from backend.app.database.connection import get_db
from backend.app.database.models import User, UserSession
from backend.app.services.auth_service import (
    AuthError,
    authenticate_user,
    create_jwt_session,
    get_quota_status,
    register_user,
    revoke_jwt_session,
    rotate_refresh_session,
    serialize_user,
)
from backend.app.services.security import auth_rate_limiter, constant_time_equals

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class AuthCredentialsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _enforce_rate_limit(request: Request, action: str) -> None:
    allowed, retry_after = auth_rate_limiter.check(f"{action}:{_client_ip(request)}")
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many authentication attempts. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


def _set_jwt_cookies(
    response: Response,
    access_jwt: str,
    refresh_jwt: str,
    csrf_token: str,
) -> None:
    access_max_age = config.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    refresh_max_age = config.REFRESH_TOKEN_EXPIRE_DAYS * 86400

    response.set_cookie(
        key=config.ACCESS_COOKIE_NAME,
        value=access_jwt,
        httponly=True,
        secure=config.IS_PRODUCTION,
        samesite="lax",
        path="/",
        max_age=access_max_age,
    )
    response.set_cookie(
        key=config.REFRESH_COOKIE_NAME,
        value=refresh_jwt,
        httponly=True,
        secure=config.IS_PRODUCTION,
        samesite="lax",
        path="/api/v1/auth",
        max_age=refresh_max_age,
    )
    response.set_cookie(
        key=config.CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        secure=config.IS_PRODUCTION,
        samesite="lax",
        path="/",
        max_age=refresh_max_age,
    )


def _clear_jwt_cookies(response: Response) -> None:
    response.delete_cookie(
        key=config.ACCESS_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=config.IS_PRODUCTION,
        samesite="lax",
    )
    response.delete_cookie(
        key=config.REFRESH_COOKIE_NAME,
        path="/api/v1/auth",
        httponly=True,
        secure=config.IS_PRODUCTION,
        samesite="lax",
    )
    response.delete_cookie(
        key=config.CSRF_COOKIE_NAME,
        path="/",
        httponly=False,
        secure=config.IS_PRODUCTION,
        samesite="lax",
    )


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    payload: AuthCredentialsRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _enforce_rate_limit(request, "register")
    try:
        user = await register_user(db, payload.email, payload.password)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    _session, access_jwt, refresh_jwt, csrf_token = await create_jwt_session(db, user.id)
    _set_jwt_cookies(response, access_jwt, refresh_jwt, csrf_token)
    quota = await get_quota_status(db, user.id)
    return {
        "user": serialize_user(user),
        "csrf_token": csrf_token,
        "quota": quota,
    }


@router.post("/login")
async def login(
    payload: AuthCredentialsRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _enforce_rate_limit(request, "login")
    try:
        user = await authenticate_user(db, payload.email, payload.password)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    _session, access_jwt, refresh_jwt, csrf_token = await create_jwt_session(db, user.id)
    _set_jwt_cookies(response, access_jwt, refresh_jwt, csrf_token)
    quota = await get_quota_status(db, user.id)
    return {
        "user": serialize_user(user),
        "csrf_token": csrf_token,
        "quota": quota,
    }


@router.post("/refresh")
async def refresh(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _enforce_rate_limit(request, "refresh")

    csrf_cookie = request.cookies.get(config.CSRF_COOKIE_NAME)
    csrf_header = request.headers.get("X-CSRF-Token")
    if not constant_time_equals(csrf_header, csrf_cookie):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing CSRF token.",
        )

    raw_refresh = request.cookies.get(config.REFRESH_COOKIE_NAME)
    try:
        session_row, user, new_access, new_refresh, csrf_token = await rotate_refresh_session(
            db, raw_refresh, expected_csrf_token=csrf_header
        )
    except AuthError as exc:
        if exc.status_code != 403:
            _clear_jwt_cookies(response)
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    _set_jwt_cookies(response, new_access, new_refresh, csrf_token)
    quota = await get_quota_status(db, user.id)
    return {
        "user": serialize_user(user),
        "csrf_token": csrf_token,
        "quota": quota,
    }


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    _user: User = Depends(require_csrf),
):
    session_row: UserSession = request.state.session
    await revoke_jwt_session(db, session_row.id)
    _clear_jwt_cookies(response)
    return {"message": "Logged out successfully."}


@router.get("/me")
async def get_me(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session_row: UserSession = request.state.session
    quota = await get_quota_status(db, current_user.id)
    return {
        "user": serialize_user(current_user),
        "csrf_token": session_row.csrf_token,
        "quota": quota,
    }


@router.get("/quota")
async def get_quota(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return await get_quota_status(db, current_user.id)
