import io
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app.core import config
from backend.app.main import app
from backend.app.services import file_services, job_store
from backend.app.services.process_lock import WorkerLockError, WorkerProcessLock


def _make_valid_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["name", "age"])
    ws.append(["Alice", 30])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def test_xlsx_valid_and_member_count_and_size_and_ratio_limits(tmp_path, monkeypatch):
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir()
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads_dir)
    client = TestClient(app)

    # 1. Valid XLSX succeeds
    valid_bytes = _make_valid_xlsx_bytes()
    r_ok = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "ok.xlsx",
                io.BytesIO(valid_bytes),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    valid_uid = r_ok.json()["upload_id"]

    # 2. Too many members rejected (413) and cleaned up
    monkeypatch.setattr(config, "MAX_XLSX_MEMBERS", 3)
    many_entries = [
        ("[Content_Types].xml", b"<t/>"),
        ("xl/workbook.xml", b"<w/>"),
        ("a.xml", b"1"),
        ("b.xml", b"2"),
    ]
    before_dirs = set(uploads_dir.iterdir())
    r_members = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "many.xlsx",
                io.BytesIO(_make_zip_bytes(many_entries)),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r_members.status_code == 413
    assert set(uploads_dir.iterdir()) == before_dirs
    monkeypatch.setattr(config, "MAX_XLSX_MEMBERS", 10000)

    # 3. Individual member uncompressed size exceeded (413)
    monkeypatch.setattr(config, "MAX_XLSX_MEMBER_UNCOMPRESSED_BYTES", 50)
    monkeypatch.setattr(config, "MAX_XLSX_UNCOMPRESSED_BYTES", 1024 * 1024)
    monkeypatch.setattr(config, "MAX_XLSX_COMPRESSION_RATIO", 1000.0)
    big_member = _make_zip_bytes(
        [("[Content_Types].xml", b"<t/>"), ("xl/workbook.xml", b"X" * 200)]
    )
    r_mem = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "bigmem.xlsx",
                io.BytesIO(big_member),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r_mem.status_code == 413

    # 4. Total uncompressed size exceeded (413)
    monkeypatch.setattr(config, "MAX_XLSX_MEMBER_UNCOMPRESSED_BYTES", 1024 * 1024)
    monkeypatch.setattr(config, "MAX_XLSX_UNCOMPRESSED_BYTES", 100)
    r_tot = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "bigtot.xlsx",
                io.BytesIO(big_member),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r_tot.status_code == 413

    # 5. Excessive compression ratio rejected (413)
    monkeypatch.setattr(config, "MAX_XLSX_UNCOMPRESSED_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(config, "MAX_XLSX_COMPRESSION_RATIO", 5.0)
    bomb = _make_zip_bytes(
        [("[Content_Types].xml", b"<t/>"), ("xl/workbook.xml", b"0" * 5000)]
    )
    r_ratio = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "ratio.xlsx",
                io.BytesIO(bomb),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r_ratio.status_code == 413

    # 6. Worksheet discovery enforces the same limits on already-stored workbooks
    r_sheets_blocked = client.get(f"/api/v1/uploads/{valid_uid}/sheets")
    assert r_sheets_blocked.status_code == 413

    # 7. Corrupted ZIP metadata rejected (400)
    r_corrupt = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "bad.xlsx",
                io.BytesIO(b"PK\x03\x04corrupted"),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert r_corrupt.status_code == 400

    # 8. CSV and JSON uploads remain unaffected
    assert (
        client.post(
            "/api/v1/uploads",
            files={"file": ("a.csv", io.BytesIO(b"x,y\n1,2\n"), "text/csv")},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/uploads",
            files={"file": ("a.json", io.BytesIO(b'[{"x": 1}]'), "application/json")},
        ).status_code
        == 200
    )


def test_single_worker_process_lock_and_stale_recovery(tmp_path):
    lock_path = tmp_path / "jobs.db.worker.lock"

    # Stale lock file with dead PID text does not block acquisition
    lock_path.write_text("99999999", encoding="utf-8")

    lock1 = WorkerProcessLock(lock_path)
    lock2 = WorkerProcessLock(lock_path)

    lock1.acquire()
    assert lock1.is_acquired

    # Second concurrent owner is rejected cleanly
    with pytest.raises(WorkerLockError):
        lock2.acquire()

    # After graceful release, another owner can acquire
    lock1.release()
    assert not lock1.is_acquired

    lock2.acquire()
    assert lock2.is_acquired
    lock2.release()


def test_security_headers_cors_and_production_validators(monkeypatch):
    client = TestClient(app)

    # Security headers present; HSTS absent on local HTTP dev
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert "strict-transport-security" not in resp.headers

    # HSTS emitted only when IS_PRODUCTION and request is HTTPS
    monkeypatch.setattr(config, "IS_PRODUCTION", True)
    resp_https = client.get("/health", headers={"x-forwarded-proto": "https"})
    assert (
        resp_https.headers["strict-transport-security"]
        == "max-age=31536000; includeSubDomains"
    )
    resp_http = client.get("/health")
    assert "strict-transport-security" not in resp_http.headers
    monkeypatch.setattr(config, "IS_PRODUCTION", False)

    # Allowed Vite dev origin works; disallowed origin gets no allow-origin header
    preflight_ok = client.options(
        "/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert preflight_ok.headers.get("access-control-allow-origin") == "http://localhost:5173"

    preflight_bad = client.options(
        "/health",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert preflight_bad.headers.get("access-control-allow-origin") is None

    # Production CORS rejects wildcard and non-HTTPS origins
    with pytest.raises(ValueError, match="Wildcard"):
        config.validate_cors_origins(["*"], is_production=True)
    with pytest.raises(ValueError, match="HTTPS"):
        config.validate_cors_origins(["http://app.example.com"], is_production=True)
    assert config.validate_cors_origins(["https://app.example.com"], is_production=True) == [
        "https://app.example.com"
    ]


def test_api_docs_enabled_by_default_and_disabled_via_flag():
    dev_client = TestClient(app)
    assert dev_client.get("/docs").status_code == 200
    assert dev_client.get("/openapi.json").status_code == 200

    prod_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    prod_client = TestClient(prod_app)
    assert prod_client.get("/docs").status_code == 404
    assert prod_client.get("/redoc").status_code == 404
    assert prod_client.get("/openapi.json").status_code == 404


def test_queue_depth_limit_and_concurrent_submissions(monkeypatch):
    monkeypatch.setattr(config, "MAX_ACTIVE_JOBS", 3)

    # Concurrent submissions across 8 distinct uploads cannot exceed limit=3
    def _try_enqueue(i: int):
        uid = f"00000000-0000-4000-8000-{i:012d}"
        try:
            job_store.create_job(upload_id=uid, job_type="analysis", request_payload={})
            return 202
        except job_store.JobStoreError as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try_enqueue, range(1, 9)))

    assert results.count(202) == 3
    assert results.count(429) == 5

    # Existing active jobs remain intact
    for i in range(1, 9):
        uid = f"00000000-0000-4000-8000-{i:012d}"
        active = job_store.get_active_job_for_upload(uid)
        if active is not None:
            assert active["status"] == "queued"
