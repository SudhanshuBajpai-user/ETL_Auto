import asyncio
import io
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.app.core import config
from backend.app.database.base import Base
from backend.app.database.connection import DATABASE_URL, get_db
from backend.app.database.models import UploadRecord, User
from backend.app.main import app
from backend.app.services import auth_service, retention_service, security

pytestmark = pytest.mark.real_auth


def test_config_upload_limit_is_200_mib():
    assert config.MAX_UPLOAD_SIZE_MB == 200
    assert config.MAX_UPLOAD_SIZE_BYTES == 200 * 1024 * 1024
    # XLSX ZIP protections remain independent
    assert config.MAX_XLSX_MEMBERS == 10000
    assert config.MAX_XLSX_COMPRESSION_RATIO == 100.0


def test_password_hashing_and_email_validation():
    h = security.hash_password("StrongPass123")
    assert h.startswith("scrypt$")
    assert "StrongPass123" not in h
    assert security.verify_password("StrongPass123", h) is True
    assert security.verify_password("WrongPass123", h) is False
    assert security.normalize_email("  Alice@Example.COM ") == "alice@example.com"
    with pytest.raises(ValueError):
        security.validate_password("short1")
    with pytest.raises(ValueError):
        security.validate_password("alllettersonly")


def test_quota_window_uses_asia_kolkata():
    before_midnight_ist = datetime(2026, 12, 31, 18, 29, 0, tzinfo=timezone.utc)
    d1, r1 = auth_service.get_quota_window(before_midnight_ist)
    assert d1.isoformat() == "2026-12-31"
    after_midnight_ist = datetime(2026, 12, 31, 18, 31, 0, tzinfo=timezone.utc)
    d2, r2 = auth_service.get_quota_window(after_midnight_ist)
    assert d2.isoformat() == "2027-01-01"
    assert r2 > r1


def test_real_pg_auth_ownership_csrf_quota_and_expiry(tmp_path, monkeypatch):
    """Full end-to-end integration test against live PostgreSQL using one event loop."""
    from sqlalchemy.pool import NullPool

    security.auth_rate_limiter.reset()
    uploads_dir = tmp_path / "uploads"
    processed_dir = tmp_path / "processed"
    reports_dir = tmp_path / "reports"
    for d in (uploads_dir, processed_dir, reports_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)

    # Use a NullPool engine so TestClient + asyncio.run never collide on pooled connections.
    test_engine = create_async_engine(DATABASE_URL, poolclass=NullPool, echo=False)
    TestSession = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)

    async def _test_get_db():
        async with TestSession() as session:
            yield session

    async def _test_init_pg():
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr("backend.app.main.initialize_pg_schema", _test_init_pg)
    monkeypatch.setattr("backend.app.database.connection.SessionLocal", TestSession)
    app.dependency_overrides[get_db] = _test_get_db

    tag = uuid4().hex[:8]
    email_a = f"user_a_{tag}@example.com"
    email_b = f"user_b_{tag}@example.com"
    password = "TestPassword99"

    try:
        with TestClient(app) as client:
            # 1. Unauthenticated requests rejected with 401
            assert client.get("/api/v1/auth/me").status_code == 401
            assert client.post(
                "/api/v1/uploads",
                files={"file": ("a.csv", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
            ).status_code == 401

            # 2. Register User A (normalized email) and reject duplicate
            r_reg_a = client.post(
                "/api/v1/auth/register",
                json={"email": f"  {email_a.upper()}  ", "password": password},
            )
            assert r_reg_a.status_code == 201, r_reg_a.text
            assert r_reg_a.json()["user"]["email"] == email_a
            assert "password_hash" not in r_reg_a.text
            cookie_a = r_reg_a.cookies[config.ACCESS_COOKIE_NAME]
            csrf_a = r_reg_a.json()["csrf_token"]

            assert client.post(
                "/api/v1/auth/register",
                json={"email": email_a, "password": password},
            ).status_code == 409

            # 3. Wrong password rejected
            assert client.post(
                "/api/v1/auth/login",
                json={"email": email_a, "password": "WrongPassword1"},
            ).status_code == 401

            # 4. Register User B
            r_reg_b = client.post(
                "/api/v1/auth/register",
                json={"email": email_b, "password": password},
            )
            assert r_reg_b.status_code == 201, r_reg_b.text
            cookie_b = r_reg_b.cookies[config.ACCESS_COOKIE_NAME]
            csrf_b = r_reg_b.json()["csrf_token"]

            headers_a = {
                "Cookie": f"{config.ACCESS_COOKIE_NAME}={cookie_a}",
                "X-CSRF-Token": csrf_a,
            }
            headers_b = {
                "Cookie": f"{config.ACCESS_COOKIE_NAME}={cookie_b}",
                "X-CSRF-Token": csrf_b,
            }

            # 5. CSRF protection blocks state-changing POST without X-CSRF-Token
            r_no_csrf = client.post(
                "/api/v1/uploads",
                headers={"Cookie": f"{config.ACCESS_COOKIE_NAME}={cookie_a}"},
                files={"file": ("a.csv", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
            )
            assert r_no_csrf.status_code == 403

            # 6. Failed upload (unsupported extension) does NOT consume quota
            r_bad_ext = client.post(
                "/api/v1/uploads",
                headers=headers_a,
                files={"file": ("bad.exe", io.BytesIO(b"nope"), "application/octet-stream")},
            )
            assert r_bad_ext.status_code == 415
            assert client.get("/api/v1/auth/quota", headers=headers_a).json()["used"] == 0

            # 7. Upload 5 files (all succeed), 6th rejected with HTTP 429
            upload_ids = []
            for i in range(5):
                r_up = client.post(
                    "/api/v1/uploads",
                    headers=headers_a,
                    files={"file": (f"f{i}.csv", io.BytesIO(b"x,y\n1,2\n"), "text/csv")},
                )
                assert r_up.status_code == 200, r_up.text
                upload_ids.append(r_up.json()["upload_id"])

            r_6th = client.post(
                "/api/v1/uploads",
                headers=headers_a,
                files={"file": ("f6.csv", io.BytesIO(b"x,y\n1,2\n"), "text/csv")},
            )
            assert r_6th.status_code == 429
            q6 = r_6th.json()
            assert q6["error_code"] == "DAILY_QUOTA_EXCEEDED"
            assert q6["daily_limit"] == 5
            assert q6["used"] == 5
            assert q6["remaining"] == 0
            assert "resets_at" in q6

            # 8. Cross-user access control: User B cannot read User A's dataset or exports
            uid0 = upload_ids[0]
            assert client.get(f"/api/v1/uploads/{uid0}/workspace", headers=headers_a).status_code == 200
            assert client.get(f"/api/v1/uploads/{uid0}/workspace", headers=headers_b).status_code == 403
            assert client.get(f"/api/v1/uploads/{uid0}/preview", headers=headers_b).status_code == 403
            assert client.get(f"/api/v1/uploads/{uid0}/exports/cleaned", headers=headers_b).status_code == 403
            assert client.post(
                f"/api/v1/uploads/{uid0}/analysis-jobs",
                headers=headers_b,
                json={},
            ).status_code == 403

            # 9. Simulate 24-hour expiration on uid0 -> immediately 410 Gone
            async def _expire_one(uid: str):
                async with TestSession() as db:
                    rec = (
                        await db.execute(select(UploadRecord).where(UploadRecord.upload_id == UUID(uid)))
                    ).scalar_one()
                    rec.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                    await db.commit()

            asyncio.run(_expire_one(uid0))
            assert client.get(f"/api/v1/uploads/{uid0}/workspace", headers=headers_a).status_code == 410

            # Run expiry cleanup cycle -> deletes uid0 files, preserves uid1
            uid1 = upload_ids[1]
            outcome = asyncio.run(retention_service.run_expiry_cleanup_cycle())
            assert uid0 in outcome["cleaned"]
            assert not (uploads_dir / uid0).exists()
            assert (uploads_dir / uid1).exists()
            assert client.get(f"/api/v1/uploads/{uid1}/workspace", headers=headers_a).status_code == 200

            # 10. Logout invalidates server-side session
            r_out = client.post("/api/v1/auth/logout", headers=headers_a)
            assert r_out.status_code == 200
            assert client.get("/api/v1/auth/me", headers=headers_a).status_code == 401
    finally:
        app.dependency_overrides.pop(get_db, None)

        async def _cleanup():
            async with TestSession() as db:
                for email in (email_a, email_b):
                    res = await db.execute(select(User).where(User.email == email))
                    u = res.scalar_one_or_none()
                    if u is not None:
                        await db.delete(u)
                await db.commit()
            await test_engine.dispose()

        asyncio.run(_cleanup())
