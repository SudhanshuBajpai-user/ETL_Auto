import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.core import config
from backend.app.main import app
from backend.app.services import job_store
from backend.app.services.job_worker import JobWorker


@pytest.fixture
def client(tmp_path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    processed_dir = tmp_path / "processed"
    reports_dir = tmp_path / "reports"
    upload_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)

    return TestClient(app)


def _upload_csv(client: TestClient, filename: str = "data.csv", content: bytes = b"name,age\nAlice,20\nBob,25\nAlice,20\n") -> str:
    res = client.post(
        "/api/v1/uploads",
        files={"file": (filename, content, "text/csv")},
    )
    assert res.status_code == 200, res.text
    return res.json()["upload_id"]


def _wait_job(client: TestClient, job_id: str, expected: set[str], timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/v1/jobs/{job_id}")
        assert res.status_code == 200, res.text
        body = res.json()
        if body["status"] in expected:
            return body
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not reach {expected} within {timeout}s")


def test_submit_job_status_and_validation(client):
    upload_id = _upload_csv(client)

    # Invalid upload ID & missing upload
    assert client.post("/api/v1/uploads/not-a-uuid/analysis-jobs").status_code == 400
    assert client.post(f"/api/v1/uploads/{uuid4()}/analysis-jobs").status_code == 404

    # Invalid request config rejected before enqueueing
    assert client.post(
        f"/api/v1/uploads/{upload_id}/analysis-jobs",
        json={"outlier_config": {"iqr_multiplier": -1}},
    ).status_code == 422

    # Valid submission returns 202 and persists payload
    sub = client.post(
        f"/api/v1/uploads/{upload_id}/analysis-jobs",
        json={
            "duplicate_keys": ["name"],
            "outlier_config": {"iqr_multiplier": 2.0},
        },
    )
    assert sub.status_code == 202, sub.text
    sbody = sub.json()
    assert sbody["status"] == "queued"
    assert sbody["upload_id"] == upload_id
    assert sbody["job_type"] == "analysis"
    assert sbody["result_available"] is False
    job_id = sbody["job_id"]

    # Stored payload matches submitted configuration
    stored = job_store.get_job(job_id)
    assert stored["request_payload"]["duplicate_keys"] == ["name"]
    assert stored["request_payload"]["outlier_config"]["iqr_multiplier"] == 2.0

    # Status endpoint does not leak request_payload or absolute paths
    status_res = client.get(f"/api/v1/jobs/{job_id}")
    assert status_res.status_code == 200
    status_body = status_res.json()
    assert "request_payload" not in status_body
    assert "result_path" not in status_body
    assert status_body["status"] == "queued"
    assert status_body["result_available"] is False

    # Unknown & invalid job ID
    assert client.get(f"/api/v1/jobs/{uuid4()}").status_code == 404
    assert client.get("/api/v1/jobs/not-a-uuid").status_code == 400


def test_concurrency_guards_async_and_sync(client):
    u1 = _upload_csv(client, "u1.csv")
    u2 = _upload_csv(client, "u2.csv")

    # 1. Queue async job for u1
    j1 = client.post(f"/api/v1/uploads/{u1}/analysis-jobs")
    assert j1.status_code == 202

    # 2. Second async submission for u1 -> 409
    assert client.post(f"/api/v1/uploads/{u1}/analysis-jobs").status_code == 409

    # 3. Sync analysis for u1 while async job is queued -> 409
    assert client.post(f"/api/v1/uploads/{u1}/analyze").status_code == 409

    # 4. Separate upload u2 remains independently enqueueable -> 202
    assert client.post(f"/api/v1/uploads/{u2}/analysis-jobs").status_code == 202

    # 5. Simulate active sync reservation on u3 -> async submission returns 409
    u3 = _upload_csv(client, "u3.csv")
    res_job = job_store.reserve_running_job(u3, job_type="analysis")
    assert res_job["status"] == "running"
    assert client.post(f"/api/v1/uploads/{u3}/analysis-jobs").status_code == 409
    assert client.post(f"/api/v1/uploads/{u3}/analyze").status_code == 409


def test_async_end_to_end_submit_worker_execute_and_get_analysis(client):
    upload_id = _upload_csv(client, "students.csv")

    # No analysis yet -> 404
    assert client.get(f"/api/v1/uploads/{upload_id}/analysis").status_code == 404

    worker = JobWorker(poll_interval=0.05)
    worker.start()
    try:
        sub = client.post(
            f"/api/v1/uploads/{upload_id}/analysis-jobs",
            json={"duplicate_keys": ["name", "age"]},
        )
        assert sub.status_code == 202
        job_id = sub.json()["job_id"]

        final = _wait_job(client, job_id, {"succeeded", "failed"})
        assert final["status"] == "succeeded", final
        assert final["result_available"] is True
        assert final["error_message"] is None

        # Fetch completed analysis via GET endpoint
        ana_res = client.get(f"/api/v1/uploads/{upload_id}/analysis")
        assert ana_res.status_code == 200, ana_res.text
        ana = ana_res.json()
        assert ana["upload_id"] == upload_id
        assert ana["dataset"]["filename"] == "students.csv"
        assert ana["duplicates"]["duplicate_count"] == 1
        assert "profiling" in ana["quality_report"]
        assert "recommendations" in ana["quality_report"]
        assert len(ana["eda"]["figure_ids"]) > 0
        assert ana["eda"]["figures"] == {}

        # Separate figure endpoint still works
        fid = ana["eda"]["figure_ids"][0]
        assert client.get(f"/api/v1/uploads/{upload_id}/figures/{fid}").status_code == 200
    finally:
        worker.stop(timeout=5.0)


def test_failed_async_job_never_reports_result_available(client):
    upload_id = _upload_csv(client, "bad.csv", b"a,b\n1,2,3\n")
    # Seed a prior valid analysis.json to prove failed new job never claims it as its own result
    report_dir = config.REPORTS_DIR / upload_id
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "analysis.json").write_text('{"upload_id":"x","eda":{}}', encoding="utf-8")

    worker = JobWorker(poll_interval=0.05)
    worker.start()
    try:
        sub = client.post(f"/api/v1/uploads/{upload_id}/analysis-jobs")
        assert sub.status_code == 202
        final = _wait_job(client, sub.json()["job_id"], {"succeeded", "failed"})
        assert final["status"] == "failed"
        assert final["result_available"] is False
        assert final["error_code"] == 400
    finally:
        worker.stop(timeout=5.0)


def test_corrupted_saved_analysis_returns_500_and_legacy_works(client):
    upload_id = _upload_csv(client)
    report_dir = config.REPORTS_DIR / upload_id
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "analysis.json").write_text("{corrupt", encoding="utf-8")
    assert client.get(f"/api/v1/uploads/{upload_id}/analysis").status_code == 500

    legacy_id = _upload_csv(client, "legacy.csv")
    leg_dir = config.REPORTS_DIR / legacy_id
    leg_dir.mkdir(parents=True, exist_ok=True)
    legacy = {
        "upload_id": legacy_id,
        "dataset": {"filename": "legacy.csv", "total_records": 3, "columns": ["name", "age"]},
        "schema": {"name": {"type": "string"}, "age": {"type": "integer"}},
        "validation": {"valid_count": 3, "invalid_count": 0, "invalid_records_preview": []},
        "profiling": {"total_records": 3, "columns": {}},
        "duplicates": {"duplicate_count": 0, "status": "completed"},
        "eda": {
            "statistics": {},
            "correlations": {},
            "chart_recommendations": [],
            "figures": {"histogram__age": {"data": [], "layout": {}}},
        },
        "recommendations": [],
        "quality_report": {"report_version": "1.0", "summary": {}},
    }
    (leg_dir / "analysis.json").write_text(json.dumps(legacy), encoding="utf-8")
    res = client.get(f"/api/v1/uploads/{legacy_id}/analysis")
    assert res.status_code == 200
    assert res.json()["eda"]["figure_ids"] == ["histogram__age"]
    assert res.json()["eda"]["figures"] == {}
