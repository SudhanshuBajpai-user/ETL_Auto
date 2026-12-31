from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from backend.app.api import dependencies
from backend.app.core import config
from backend.app.database.connection import get_db
from backend.app.main import app
from backend.app.services import auth_service, job_store

TEST_USER_ID = UUID("11111111-1111-4111-8111-111111111111")


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_auth: run test against real PostgreSQL auth, sessions, CSRF, quotas, and ownership",
    )


@pytest.fixture(autouse=True)
def isolate_jobs_database(tmp_path, monkeypatch):
    """Ensure every backend test uses an isolated temporary SQLite jobs DB."""
    db_path = tmp_path / "test_jobs.db"
    monkeypatch.setattr(config, "JOBS_DB_PATH", db_path)
    initialize_result = job_store.initialize_database()
    yield db_path


@pytest.fixture(autouse=True)
def mock_auth_for_legacy_tests(request, monkeypatch):
    """Allow existing non-auth tests to run without requiring a live PostgreSQL session.

    Tests marked with @pytest.mark.real_auth bypass this fixture completely and hit
    the real PostgreSQL database, HttpOnly cookies, CSRF checks, quotas, and expiry.
    """
    if request.node.get_closest_marker("real_auth"):
        yield
        return

    fake_user = SimpleNamespace(id=TEST_USER_ID, email="legacy-test@example.com", is_active=True)

    async def _fake_current_user():
        return fake_user

    async def _fake_csrf():
        return fake_user

    async def _fake_db():
        yield None

    async def _fake_verify_ownership(db, upload_id, user_id, now_utc=None):
        from backend.app.services.file_services import UploadError, validate_upload_id
        from fastapi import HTTPException

        try:
            validated_id = validate_upload_id(upload_id)
        except UploadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
        return SimpleNamespace(upload_id=UUID(validated_id), user_id=user_id)

    async def _fake_reserve_quota(db, user_id, now_utc=None):
        return date.today(), {
            "daily_limit": config.DAILY_UPLOAD_LIMIT,
            "used": 1,
            "remaining": config.DAILY_UPLOAD_LIMIT - 1,
            "quota_date": date.today().isoformat(),
            "resets_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        }

    async def _fake_release_quota(db, user_id, quota_date):
        return None

    async def _fake_record_upload(**kwargs):
        return SimpleNamespace(**kwargs)

    async def _fake_init_pg():
        return None

    app.dependency_overrides[dependencies.get_current_user] = _fake_current_user
    app.dependency_overrides[dependencies.require_csrf] = _fake_csrf
    app.dependency_overrides[get_db] = _fake_db
    monkeypatch.setattr("backend.app.api.routes.dataset.verify_upload_ownership", _fake_verify_ownership)
    monkeypatch.setattr("backend.app.api.routes.dataset.reserve_upload_quota", _fake_reserve_quota)
    monkeypatch.setattr("backend.app.api.routes.dataset.release_upload_quota", _fake_release_quota)
    monkeypatch.setattr("backend.app.api.routes.dataset.record_upload_in_db", _fake_record_upload)
    monkeypatch.setattr("backend.app.main.initialize_pg_schema", _fake_init_pg)

    try:
        yield
    finally:
        app.dependency_overrides.pop(dependencies.get_current_user, None)
        app.dependency_overrides.pop(dependencies.require_csrf, None)
        app.dependency_overrides.pop(get_db, None)
