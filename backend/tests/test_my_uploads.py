import asyncio
import io
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.app.core import config
from backend.app.database.base import Base
from backend.app.database.connection import DATABASE_URL, get_db
from backend.app.database.init_db import migrate_user_sessions_for_jwt
from backend.app.database.models import DailyUploadQuota, UploadRecord, User
from backend.app.main import app
from backend.app.services import retention_service, security

pytestmark = pytest.mark.real_auth


def test_my_uploads_list_pagination_isolation_preview_and_expiry_deletion(tmp_path, monkeypatch):
    security.auth_rate_limiter.reset()
    uploads_dir = tmp_path / "uploads"
    processed_dir = tmp_path / "processed"
    reports_dir = tmp_path / "reports"
    for d in (uploads_dir, processed_dir, reports_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)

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
    monkeypatch.setattr("backend.app.database.connection.SessionLocal", TestSession)
    app.dependency_overrides[get_db] = _test_get_db

    tag = uuid4().hex[:8]
    email_a = f"myup_a_{tag}@example.com"
    email_b = f"myup_b_{tag}@example.com"
    password = "MyUploadsPass1"

    try:
        with TestClient(app) as client:
            # Unauthenticated list rejected
            assert client.get("/api/v1/uploads").status_code == 401

            ra = client.post("/api/v1/auth/register", json={"email": email_a, "password": password})
            assert ra.status_code == 201
            ha = {
                "Cookie": f"{config.ACCESS_COOKIE_NAME}={ra.cookies[config.ACCESS_COOKIE_NAME]}",
                "X-CSRF-Token": ra.json()["csrf_token"],
            }
            user_a_id = UUID(ra.json()["user"]["id"])

            rb = client.post("/api/v1/auth/register", json={"email": email_b, "password": password})
            assert rb.status_code == 201
            hb = {
                "Cookie": f"{config.ACCESS_COOKIE_NAME}={rb.cookies[config.ACCESS_COOKIE_NAME]}",
                "X-CSRF-Token": rb.json()["csrf_token"],
            }

            # Empty list initially
            r_empty = client.get("/api/v1/uploads", headers=ha)
            assert r_empty.status_code == 200
            assert r_empty.json() == {"items": [], "total": 0, "limit": 20, "offset": 0}

            # Upload 3 files for User A and 1 file for User B
            uids_a = []
            for i in range(3):
                ru = client.post(
                    "/api/v1/uploads",
                    headers=ha,
                    files={"file": (f"a_{i}.csv", io.BytesIO(b"col1,col2\n1,2\n"), "text/csv")},
                )
                assert ru.status_code == 200
                uids_a.append(ru.json()["upload_id"])

            ru_b = client.post(
                "/api/v1/uploads",
                headers=hb,
                files={"file": ("b_secret.csv", io.BytesIO(b"s1,s2\n9,9\n"), "text/csv")},
            )
            assert ru_b.status_code == 200
            uid_b = ru_b.json()["upload_id"]

            # User A sees only their 3 uploads; pagination works strictly within owner scope
            r_p1 = client.get("/api/v1/uploads?limit=2&offset=0", headers=ha)
            assert r_p1.status_code == 200
            assert r_p1.json()["total"] == 3
            assert len(r_p1.json()["items"]) == 2
            assert all("b_secret" not in item["filename"] for item in r_p1.json()["items"])
            assert "password" not in r_p1.text and str(uploads_dir) not in r_p1.text

            r_p2 = client.get("/api/v1/uploads?limit=2&offset=2", headers=ha)
            assert r_p2.status_code == 200
            assert r_p2.json()["total"] == 3
            assert len(r_p2.json()["items"]) == 1

            # Cross-user detail & preview rejected
            assert client.get(f"/api/v1/uploads/{uid_b}", headers=ha).status_code == 403
            assert client.get(f"/api/v1/uploads/{uid_b}/preview", headers=ha).status_code == 403
            assert client.get(f"/api/v1/uploads/{uids_a[0]}", headers=ha).status_code == 200
            assert client.get(f"/api/v1/uploads/{uids_a[0]}/preview", headers=ha).status_code == 200

            # Expire User A's first upload -> immediately hidden from list and preview returns 410
            exp_uid = uids_a[0]

            async def _expire():
                async with TestSession() as db:
                    rec = (
                        await db.execute(select(UploadRecord).where(UploadRecord.upload_id == UUID(exp_uid)))
                    ).scalar_one()
                    rec.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
                    await db.commit()

            asyncio.run(_expire())

            r_after_exp = client.get("/api/v1/uploads", headers=ha)
            assert r_after_exp.json()["total"] == 2
            assert all(item["upload_id"] != exp_uid for item in r_after_exp.json()["items"])
            assert client.get(f"/api/v1/uploads/{exp_uid}/preview", headers=ha).status_code == 410

            # Periodic cleanup deletes storage files AND removes DB upload record while preserving quota!
            outcome = asyncio.run(retention_service.run_expiry_cleanup_cycle())
            assert exp_uid in outcome["cleaned"]
            assert not (uploads_dir / exp_uid).exists()

            async def _check_deleted_and_quota():
                async with TestSession() as db:
                    gone = (
                        await db.execute(select(UploadRecord).where(UploadRecord.upload_id == UUID(exp_uid)))
                    ).scalar_one_or_none()
                    assert gone is None
                    quota_row = (
                        await db.execute(select(DailyUploadQuota).where(DailyUploadQuota.user_id == user_a_id))
                    ).scalar_one()
                    assert quota_row.uploads_count == 3

            asyncio.run(_check_deleted_and_quota())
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
