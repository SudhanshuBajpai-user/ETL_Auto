import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.app.core import config
from backend.app.database.base import Base
from backend.app.database.connection import DATABASE_URL, get_db
from backend.app.database.init_db import migrate_user_sessions_for_jwt
from backend.app.database.models import User, UserSession
from backend.app.main import app
from backend.app.services import security

pytestmark = pytest.mark.real_auth


def test_jwt_validation_rules():
    uid = str(uuid4())
    sid = str(uuid4())
    fid = str(uuid4())
    now = datetime.now(timezone.utc)

    # 1. Valid access JWT
    access, jti, _exp = security.create_access_jwt(uid, sid, now_utc=now)
    payload = security.decode_jwt(access, expected_type="access")
    assert payload["sub"] == uid
    assert payload["sid"] == sid
    assert payload["jti"] == jti
    assert payload["typ"] == "access"
    assert payload["iss"] == config.JWT_ISSUER
    assert payload["aud"] == config.JWT_AUDIENCE

    # 2. Refresh JWT rejected when access is expected
    refresh, _rjti, _rexp = security.create_refresh_jwt(uid, sid, fid, now_utc=now)
    with pytest.raises(security.JWTValidationError):
        security.decode_jwt(refresh, expected_type="access")

    # 3. Access JWT rejected when refresh is expected
    with pytest.raises(security.JWTValidationError):
        security.decode_jwt(access, expected_type="refresh")

    # 4. Expired access JWT rejected
    expired_token, _, _ = security.create_access_jwt(
        uid,
        sid,
        now_utc=now - timedelta(minutes=config.ACCESS_TOKEN_EXPIRE_MINUTES + 5),
    )
    with pytest.raises(security.JWTValidationError, match="expired"):
        security.decode_jwt(expired_token, expected_type="access")

    # 5. Invalid signature rejected
    wrong_sig = jwt.encode(
        payload,
        "different-secret-key-at-least-32-characters-long",
        algorithm=config.JWT_ALGORITHM,
    )
    with pytest.raises(security.JWTValidationError):
        security.decode_jwt(wrong_sig, expected_type="access")

    # 6. Wrong issuer / wrong audience rejected
    bad_iss = jwt.encode({**payload, "iss": "wrong-issuer"}, config.JWT_SECRET_KEY, algorithm=config.JWT_ALGORITHM)
    with pytest.raises(security.JWTValidationError):
        security.decode_jwt(bad_iss, expected_type="access")

    bad_aud = jwt.encode({**payload, "aud": "wrong-audience"}, config.JWT_SECRET_KEY, algorithm=config.JWT_ALGORITHM)
    with pytest.raises(security.JWTValidationError):
        security.decode_jwt(bad_aud, expected_type="access")

    # 7. Missing required claim rejected
    missing_sid = {k: v for k, v in payload.items() if k != "sid"}
    bad_claims = jwt.encode(missing_sid, config.JWT_SECRET_KEY, algorithm=config.JWT_ALGORITHM)
    with pytest.raises(security.JWTValidationError):
        security.decode_jwt(bad_claims, expected_type="access")


def test_real_pg_jwt_rotation_reuse_detection_and_revocation(monkeypatch):
    security.auth_rate_limiter.reset()
    test_engine = create_async_engine(DATABASE_URL, poolclass=NullPool, echo=False)
    TestSession = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    async def _test_get_db():
        async with TestSession() as session:
            yield session

    async def _test_init_pg():
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await migrate_user_sessions_for_jwt(conn)

    monkeypatch.setattr("backend.app.main.initialize_pg_schema", _test_init_pg)
    app.dependency_overrides[get_db] = _test_get_db

    tag = uuid4().hex[:8]
    email = f"jwt_{tag}@example.com"
    password = "JwtPassword99"

    try:
        with TestClient(app) as client:
            r_reg = client.post(
                "/api/v1/auth/register",
                json={"email": email, "password": password},
            )
            assert r_reg.status_code == 201, r_reg.text
            # JWTs must NEVER be returned in JSON response bodies.
            assert "access_token" not in r_reg.json()
            assert "refresh_token" not in r_reg.json()

            access_1 = r_reg.cookies[config.ACCESS_COOKIE_NAME]
            refresh_1 = r_reg.cookies[config.REFRESH_COOKIE_NAME]
            csrf = r_reg.cookies[config.CSRF_COOKIE_NAME]

            # Refresh JWT cannot authenticate normal protected endpoints
            assert client.get(
                "/api/v1/auth/me",
                headers={"Cookie": f"{config.ACCESS_COOKIE_NAME}={refresh_1}"},
            ).status_code == 401

            # Refresh without CSRF header rejected (403)
            assert client.post(
                "/api/v1/auth/refresh",
                headers={"Cookie": f"{config.REFRESH_COOKIE_NAME}={refresh_1}; {config.CSRF_COOKIE_NAME}={csrf}"},
            ).status_code == 403

            # Valid refresh rotates both tokens
            r_ref = client.post(
                "/api/v1/auth/refresh",
                headers={
                    "Cookie": f"{config.REFRESH_COOKIE_NAME}={refresh_1}; {config.CSRF_COOKIE_NAME}={csrf}",
                    "X-CSRF-Token": csrf,
                },
            )
            assert r_ref.status_code == 200, r_ref.text
            access_2 = r_ref.cookies[config.ACCESS_COOKIE_NAME]
            refresh_2 = r_ref.cookies[config.REFRESH_COOKIE_NAME]
            assert refresh_2 != refresh_1
            assert access_2 != access_1

            # New access JWT works on /me
            assert client.get(
                "/api/v1/auth/me",
                headers={"Cookie": f"{config.ACCESS_COOKIE_NAME}={access_2}"},
            ).status_code == 200

            # Reusing old refresh_1 triggers reuse detection and revokes the entire token family!
            r_reuse = client.post(
                "/api/v1/auth/refresh",
                headers={
                    "Cookie": f"{config.REFRESH_COOKIE_NAME}={refresh_1}; {config.CSRF_COOKIE_NAME}={csrf}",
                    "X-CSRF-Token": csrf,
                },
            )
            assert r_reuse.status_code == 401
            assert "reuse" in r_reuse.json()["detail"].lower()

            # Even the newer access_2 AND refresh_2 are now immediately revoked!
            assert client.get(
                "/api/v1/auth/me",
                headers={"Cookie": f"{config.ACCESS_COOKIE_NAME}={access_2}"},
            ).status_code == 401
            assert client.post(
                "/api/v1/auth/refresh",
                headers={
                    "Cookie": f"{config.REFRESH_COOKIE_NAME}={refresh_2}; {config.CSRF_COOKIE_NAME}={csrf}",
                    "X-CSRF-Token": csrf,
                },
            ).status_code == 401

            # Verify plaintext JWTs are NOT stored in PostgreSQL
            async def _check_db():
                async with TestSession() as db:
                    rows = (
                        await db.execute(
                            select(UserSession).join(User, User.id == UserSession.user_id).where(User.email == email)
                        )
                    ).scalars().all()
                    assert len(rows) == 1
                    assert rows[0].token_hash != refresh_2
                    assert rows[0].token_hash != refresh_1
                    assert rows[0].revoked_at is not None

            asyncio.run(_check_db())

            # Fresh login + logout immediately revokes access JWT
            r_login = client.post("/api/v1/auth/login", json={"email": email, "password": password})
            assert r_login.status_code == 200
            access_3 = r_login.cookies[config.ACCESS_COOKIE_NAME]
            csrf_3 = r_login.cookies[config.CSRF_COOKIE_NAME]
            # Verify metadata endpoint is no longer public
            assert client.post(
                "/api/v1/datasets/metadata",
                headers={"Cookie": ""},
                json={"dataset_name": "Test"},
            ).status_code == 401
            assert client.post(
                "/api/v1/datasets/metadata",
                headers={"Cookie": f"{config.ACCESS_COOKIE_NAME}={access_3}"},
                json={"dataset_name": "Test"},
            ).status_code == 403

            r_logout = client.post(
                "/api/v1/auth/logout",
                headers={
                    "Cookie": f"{config.ACCESS_COOKIE_NAME}={access_3}",
                    "X-CSRF-Token": csrf_3,
                },
            )
            assert r_logout.status_code == 200
            set_cookies = r_logout.headers.get_list("set-cookie")
            cleared_names = " ".join(set_cookies)
            assert config.ACCESS_COOKIE_NAME in cleared_names
            assert config.REFRESH_COOKIE_NAME in cleared_names
            assert config.CSRF_COOKIE_NAME in cleared_names
            assert "Path=/api/v1/auth" in cleared_names

            assert client.get(
                "/api/v1/auth/me",
                headers={"Cookie": f"{config.ACCESS_COOKIE_NAME}={access_3}"},
            ).status_code == 401
    finally:
        app.dependency_overrides.pop(get_db, None)

        async def _cleanup():
            async with TestSession() as db:
                res = await db.execute(select(User).where(User.email == email))
                u = res.scalar_one_or_none()
                if u is not None:
                    await db.delete(u)
                await db.commit()
            await test_engine.dispose()

        asyncio.run(_cleanup())
