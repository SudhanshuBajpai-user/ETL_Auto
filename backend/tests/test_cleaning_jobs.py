import io
import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import openpyxl
import pytest
from fastapi.testclient import TestClient

from backend.app.core import config
from backend.app.main import app
from backend.app.services import cleaning_manifest, cleaning_service, job_store
from backend.app.services.job_worker import JobWorker


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    uploads_dir = tmp_path / "uploads"
    processed_dir = tmp_path / "processed"
    reports_dir = tmp_path / "reports"
    for d in (uploads_dir, processed_dir, reports_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)
    return {"uploads": uploads_dir, "processed": processed_dir, "reports": reports_dir}


def _upload_csv(client: TestClient, name: str = "sample.csv", content: str | None = None) -> str:
    csv_text = content or (
        "name,age,salary\n"
        "Alice,30,50000\n"
        "Bob,,60000\n"
        "Charlie,40,70000\n"
        "Alice,30,50000\n"
    )
    resp = client.post(
        "/api/v1/uploads",
        files={"file": (name, io.BytesIO(csv_text.encode("utf-8")), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["upload_id"]


def _upload_xlsx(client: TestClient, name: str = "book.xlsx") -> str:
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "SheetA"
    ws1.append(["name", "age"])
    ws1.append(["Alice", 30])
    ws1.append(["Bob", None])
    ws1.append(["Charlie", 40])
    ws2 = wb.create_sheet(title="SheetB")
    ws2.append(["city", "score"])
    ws2.append(["NYC", 10])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    resp = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                name,
                buf,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["upload_id"]


def _run_sync_analysis(client: TestClient, upload_id: str, body: dict | None = None) -> dict:
    resp = client.post(f"/api/v1/uploads/{upload_id}/analyze", json=body or {})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _find_missing_rec_id(analysis: dict) -> str:
    for rec in analysis.get("recommendations", []):
        if rec.get("issue") == "missing_values" and rec.get("suggested_action") == "fill_missing":
            return rec["id"]
    raise AssertionError(f"No missing_values recommendation found in {analysis.get('recommendations')}")


def _wait_for_terminal(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/api/v1/jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        if data["status"] in ("succeeded", "failed"):
            return data
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for job {job_id}")


def test_submission_validation_and_persistence(isolated_storage, monkeypatch):
    monkeypatch.setattr("backend.app.api.routes.dataset.notify_new_job", lambda: None)
    client = TestClient(app)

    # Invalid upload ID
    r_bad_id = client.post(
        "/api/v1/uploads/not-a-uuid/cleaning-jobs",
        json={"approved_recommendation_ids": ["REC-001"]},
    )
    assert r_bad_id.status_code == 400

    # Missing prior analysis
    uid = _upload_csv(client)
    r_no_analysis = client.post(
        f"/api/v1/uploads/{uid}/cleaning-jobs",
        json={"approved_recommendation_ids": ["REC-001"]},
    )
    assert r_no_analysis.status_code == 404

    analysis = _run_sync_analysis(client, uid)
    rec_id = _find_missing_rec_id(analysis)

    # Invalid CleanRequest (empty request)
    r_empty = client.post(f"/api/v1/uploads/{uid}/cleaning-jobs", json={})
    assert r_empty.status_code == 422

    # Valid submission returns 202 and persists complete payload
    payload = {
        "approved_recommendation_ids": [rec_id],
        "cleaning_choices": [{"recommendation_id": rec_id, "strategy": "median"}],
    }
    r_sub = client.post(f"/api/v1/uploads/{uid}/cleaning-jobs", json=payload)
    assert r_sub.status_code == 202, r_sub.text
    body = r_sub.json()
    assert body["job_type"] == "cleaning"
    assert body["status"] == "queued"
    assert body["result_available"] is False

    stored = job_store.get_job(body["job_id"])
    assert stored is not None
    assert stored["request_payload"]["approved_recommendation_ids"] == [rec_id]
    assert stored["request_payload"]["cleaning_choices"] == [
        {"recommendation_id": rec_id, "strategy": "median"}
    ]

    # Duplicate active cleaning job returns 409
    r_dup = client.post(f"/api/v1/uploads/{uid}/cleaning-jobs", json=payload)
    assert r_dup.status_code == 409

    # XLSX worksheet mismatch rejected
    xuid = _upload_xlsx(client)
    x_analysis = _run_sync_analysis(client, xuid, {"sheet_name": "SheetA"})
    x_rec = _find_missing_rec_id(x_analysis)
    r_sheet = client.post(
        f"/api/v1/uploads/{xuid}/cleaning-jobs",
        json={"approved_recommendation_ids": [x_rec], "sheet_name": "SheetB"},
    )
    assert r_sheet.status_code == 400


def test_cross_operation_exclusivity_and_independent_uploads(isolated_storage, monkeypatch):
    monkeypatch.setattr("backend.app.api.routes.dataset.notify_new_job", lambda: None)
    client = TestClient(app)

    uid1 = _upload_csv(client, "one.csv")
    uid2 = _upload_csv(client, "two.csv")
    a1 = _run_sync_analysis(client, uid1)
    a2 = _run_sync_analysis(client, uid2)
    r1 = _find_missing_rec_id(a1)
    r2 = _find_missing_rec_id(a2)

    # Queue async analysis for uid1 -> blocks async cleaning & sync cleaning & sync analysis
    j_an = client.post(f"/api/v1/uploads/{uid1}/analysis-jobs", json={})
    assert j_an.status_code == 202
    assert client.post(
        f"/api/v1/uploads/{uid1}/cleaning-jobs",
        json={"approved_recommendation_ids": [r1]},
    ).status_code == 409
    assert client.post(
        f"/api/v1/uploads/{uid1}/clean",
        json={"approved_recommendation_ids": [r1]},
    ).status_code == 409
    assert client.post(f"/api/v1/uploads/{uid1}/analyze", json={}).status_code == 409

    # Independent upload uid2 can still queue cleaning
    j_cl2 = client.post(
        f"/api/v1/uploads/{uid2}/cleaning-jobs",
        json={"approved_recommendation_ids": [r2]},
    )
    assert j_cl2.status_code == 202

    # Finish j_an then test active cleaning blocking analysis
    job_store.mark_job_failed(j_an.json()["job_id"], "Cancelled in test", 500)
    j_cl1 = client.post(
        f"/api/v1/uploads/{uid1}/cleaning-jobs",
        json={"approved_recommendation_ids": [r1]},
    )
    assert j_cl1.status_code == 202
    assert client.post(f"/api/v1/uploads/{uid1}/analysis-jobs", json={}).status_code == 409
    assert client.post(f"/api/v1/uploads/{uid1}/analyze", json={}).status_code == 409
    assert client.post(
        f"/api/v1/uploads/{uid1}/cleaning-jobs",
        json={"approved_recommendation_ids": [r1]},
    ).status_code == 409
    assert client.post(
        f"/api/v1/uploads/{uid1}/clean",
        json={"approved_recommendation_ids": [r1]},
    ).status_code == 409

    # Synchronous reservation blocks async submission
    job_store.mark_job_failed(j_cl1.json()["job_id"], "Done", 500)
    res = job_store.reserve_running_job(upload_id=uid1, job_type="cleaning")
    try:
        assert client.post(f"/api/v1/uploads/{uid1}/analysis-jobs", json={}).status_code == 409
        assert client.post(
            f"/api/v1/uploads/{uid1}/cleaning-jobs",
            json={"approved_recommendation_ids": [r1]},
        ).status_code == 409
    finally:
        job_store.mark_job_failed(res["job_id"], "Released", 500)


def test_async_cleaning_end_to_end_and_comparison(isolated_storage):
    with TestClient(app) as client:
        uid = _upload_csv(client)
        analysis = _run_sync_analysis(client, uid)
        rec_id = _find_missing_rec_id(analysis)

        r_sub = client.post(
            f"/api/v1/uploads/{uid}/cleaning-jobs",
            json={
                "approved_recommendation_ids": [rec_id],
                "cleaning_choices": [{"recommendation_id": rec_id, "strategy": "median"}],
            },
        )
        assert r_sub.status_code == 202, r_sub.text
        job_id = r_sub.json()["job_id"]

        # Unfinished job cannot retrieve result yet
        status_data = _wait_for_terminal(client, job_id)
        assert status_data["status"] == "succeeded", status_data
        assert status_data["result_available"] is True

        res_resp = client.get(f"/api/v1/jobs/{job_id}/result")
        assert res_resp.status_code == 200, res_resp.text
        result = res_resp.json()
        assert result["upload_id"] == uid
        assert result["original_filename"] == "sample.csv"
        assert result["cleaned_filename"] == "cleaned.csv"
        assert result["original_records"] == 4
        assert result["cleaned_records"] == 4
        assert result["comparison_status"] == "completed"
        assert isinstance(result["comparison"], dict)

        # Manifest points to this complete generation
        manifest = cleaning_manifest.read_cleaning_manifest(uid)
        assert manifest is not None
        assert manifest["job_id"] == job_id

        # Exports & comparison endpoint serve the published generation
        assert client.get(f"/api/v1/uploads/{uid}/exports/cleaned").status_code == 200
        assert client.get(f"/api/v1/uploads/{uid}/cleaning-comparison").status_code == 200

        # No leftover staging directories
        assert not (isolated_storage["processed"] / uid / "staging" / job_id).exists()
        assert not (isolated_storage["reports"] / uid / "staging" / job_id).exists()


def test_comparison_failure_does_not_fail_cleaning_job(isolated_storage):
    with patch(
        "backend.app.services.cleaning_service.build_cleaning_comparison",
        side_effect=RuntimeError("Simulated comparison boom"),
    ):
        with TestClient(app) as client:
            uid = _upload_csv(client)
            analysis = _run_sync_analysis(client, uid)
            rec_id = _find_missing_rec_id(analysis)

            r_sub = client.post(
                f"/api/v1/uploads/{uid}/cleaning-jobs",
                json={"approved_recommendation_ids": [rec_id]},
            )
            assert r_sub.status_code == 202
            job_id = r_sub.json()["job_id"]

            status_data = _wait_for_terminal(client, job_id)
            assert status_data["status"] == "succeeded"
            assert status_data["result_available"] is True

            result = client.get(f"/api/v1/jobs/{job_id}/result").json()
            assert result["comparison_status"] == "failed"
            assert result["comparison"] is None
            assert "Simulated comparison boom" in (result["comparison_error"] or "")

            # Latest manifest has no comparison_path -> comparison endpoint returns 404
            assert client.get(f"/api/v1/uploads/{uid}/cleaning-comparison").status_code == 404
            # Cleaned dataset export still works!
            assert client.get(f"/api/v1/uploads/{uid}/exports/cleaned").status_code == 200


def test_failed_and_interrupted_cleaning_preserve_previous_generation(isolated_storage):
    with TestClient(app) as client:
        uid = _upload_csv(client)
        analysis = _run_sync_analysis(client, uid)
        rec_id = _find_missing_rec_id(analysis)

        # First successful generation
        r1 = client.post(
            f"/api/v1/uploads/{uid}/cleaning-jobs",
            json={"approved_recommendation_ids": [rec_id]},
        )
        assert r1.status_code == 202
        job1_id = r1.json()["job_id"]
        assert _wait_for_terminal(client, job1_id)["status"] == "succeeded"
        original_manifest = cleaning_manifest.read_cleaning_manifest(uid)
        assert original_manifest["job_id"] == job1_id
        original_export_bytes = client.get(f"/api/v1/uploads/{uid}/exports/cleaned").content

        # Second job fails during publication -> previous generation stays intact
        with patch(
            "backend.app.services.cleaning_service.publish_cleaning_manifest",
            side_effect=RuntimeError("Simulated crash before manifest rename"),
        ):
            r2 = client.post(
                f"/api/v1/uploads/{uid}/cleaning-jobs",
                json={"approved_recommendation_ids": [rec_id]},
            )
            assert r2.status_code == 202
            job2_id = r2.json()["job_id"]
            st2 = _wait_for_terminal(client, job2_id)
            assert st2["status"] == "failed"
            assert st2["result_available"] is False
            assert client.get(f"/api/v1/jobs/{job2_id}/result").status_code == 409

        # Previous generation and export are untouched
        after_manifest = cleaning_manifest.read_cleaning_manifest(uid)
        assert after_manifest["job_id"] == job1_id
        assert client.get(f"/api/v1/uploads/{uid}/exports/cleaned").content == original_export_bytes

        # Worker continues processing subsequent jobs after failure
        r3 = client.post(
            f"/api/v1/uploads/{uid}/cleaning-jobs",
            json={"approved_recommendation_ids": [rec_id]},
        )
        assert r3.status_code == 202
        job3_id = r3.json()["job_id"]
        assert _wait_for_terminal(client, job3_id)["status"] == "succeeded"
        assert cleaning_manifest.read_cleaning_manifest(uid)["job_id"] == job3_id


def test_result_endpoint_verifies_job_id_and_rejects_traversal(isolated_storage):
    client = TestClient(app)
    uid = _upload_csv(client)
    analysis = _run_sync_analysis(client, uid)
    rec_id = _find_missing_rec_id(analysis)

    # Run a valid cleaning job via sync endpoint
    assert client.post(
        f"/api/v1/uploads/{uid}/clean",
        json={"approved_recommendation_ids": [rec_id]},
    ).status_code == 200
    jobs = job_store.list_jobs_for_upload(uid)
    clean_job = next(j for j in jobs if j["job_type"] == "cleaning")

    # Tampered traversal result_path must fail result_available check
    bad_job = job_store.create_job(upload_id=uid, job_type="cleaning", request_payload={})
    claimed = job_store.claim_next_job(supported_types={"cleaning"})
    assert claimed["job_id"] == bad_job["job_id"]
    job_store.mark_job_succeeded(bad_job["job_id"], result_path="../../etc/passwd")
    assert client.get(f"/api/v1/jobs/{bad_job['job_id']}").json()["result_available"] is False
    assert client.get(f"/api/v1/jobs/{bad_job['job_id']}/result").status_code == 404

    # Mismatched job_id inside metadata file must fail result_available check
    fake_job = job_store.create_job(upload_id=uid, job_type="cleaning", request_payload={})
    claimed2 = job_store.claim_next_job(supported_types={"cleaning"})
    assert claimed2["job_id"] == fake_job["job_id"]
    job_store.mark_job_succeeded(
        fake_job["job_id"],
        result_path=f"reports/{uid}/generations/{clean_job['job_id']}/cleaning.json",
    )
    assert client.get(f"/api/v1/jobs/{fake_job['job_id']}").json()["result_available"] is False
    assert client.get(f"/api/v1/jobs/{fake_job['job_id']}/result").status_code == 404

    # Analysis job cannot use /jobs/{id}/result for cleaning results
    an_job = next(j for j in jobs if j["job_type"] == "analysis")
    assert client.get(f"/api/v1/jobs/{an_job['job_id']}/result").status_code == 400


def test_migration_rejects_conflicting_active_jobs_safely(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy_jobs.db"
    monkeypatch.setattr(config, "JOBS_DB_PATH", db_path)

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE jobs (
            job_id TEXT PRIMARY KEY,
            upload_id TEXT NOT NULL,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL,
            request_payload TEXT NOT NULL,
            error_message TEXT,
            error_code INTEGER,
            result_path TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT,
            updated_at TEXT NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX idx_jobs_active_upload_type
        ON jobs (upload_id, job_type)
        WHERE status IN ('queued', 'running');
        """
    )
    now = "2026-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO jobs VALUES ('j1', 'u1', 'analysis', 'queued', '{}', NULL, NULL, NULL, ?, NULL, NULL, ?, 0);",
        (now, now),
    )
    conn.execute(
        "INSERT INTO jobs VALUES ('j2', 'u1', 'cleaning', 'running', '{}', NULL, NULL, NULL, ?, ?, NULL, ?, 1);",
        (now, now, now),
    )
    conn.commit()
    conn.close()

    with pytest.raises(RuntimeError, match="conflicting active jobs"):
        job_store.initialize_database()

    # Verify no rows were silently deleted
    conn = sqlite3.connect(str(db_path))
    count = conn.execute("SELECT COUNT(*) FROM jobs;").fetchone()[0]
    conn.close()
    assert count == 2
