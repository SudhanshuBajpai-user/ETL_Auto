import io
import json
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app.core import config
from backend.app.main import app
from backend.app.services import job_store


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


def _upload_csv(client: TestClient, name: str = "ws.csv") -> str:
    csv_text = (
        "name,age,salary\n"
        "Alice,30,50000\n"
        "Bob,,60000\n"
        "Charlie,40,70000\n"
    )
    resp = client.post(
        "/api/v1/uploads",
        files={"file": (name, io.BytesIO(csv_text.encode("utf-8")), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["upload_id"]


def _wait_for_terminal(client: TestClient, job_id: str, timeout: float = 15.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = client.get(f"/api/v1/jobs/{job_id}").json()
        if data["status"] in ("succeeded", "failed"):
            return data
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for job {job_id}")


def test_workspace_newly_uploaded_and_missing_and_corrupt(isolated_storage):
    client = TestClient(app)

    # Missing upload
    assert client.get("/api/v1/uploads/not-a-uuid/workspace").status_code == 400
    assert (
        client.get("/api/v1/uploads/00000000-0000-4000-8000-000000000000/workspace").status_code
        == 404
    )

    uid = _upload_csv(client)
    resp = client.get(f"/api/v1/uploads/{uid}/workspace")
    assert resp.status_code == 200, resp.text
    ws = resp.json()
    assert ws["upload"]["upload_id"] == uid
    assert ws["upload"]["filename"] == "ws.csv"
    assert ws["upload"]["file_type"] == "csv"
    assert ws["analysis"]["status"] == "none"
    assert ws["analysis"]["has_current"] is False
    assert ws["analysis"]["has_stale"] is False
    assert ws["cleaning"]["available"] is False
    assert ws["active_job"] is None

    # No absolute paths exposed
    serialized = json.dumps(ws)
    assert str(isolated_storage["uploads"]) not in serialized
    assert str(isolated_storage["reports"]) not in serialized

    # Corrupt metadata returns 500
    meta_path = isolated_storage["uploads"] / uid / "metadata.json"
    meta_path.write_text("{broken json", encoding="utf-8")
    assert client.get(f"/api/v1/uploads/{uid}/workspace").status_code == 500


def test_workspace_after_successful_analysis_and_cleaning(isolated_storage):
    with TestClient(app) as client:
        uid = _upload_csv(client)

        aj = client.post(f"/api/v1/uploads/{uid}/analysis-jobs", json={}).json()
        assert _wait_for_terminal(client, aj["job_id"])["status"] == "succeeded"

        ws_an = client.get(f"/api/v1/uploads/{uid}/workspace").json()
        assert ws_an["analysis"]["status"] == "current"
        assert ws_an["analysis"]["has_current"] is True
        assert ws_an["analysis"]["has_stale"] is False
        assert ws_an["analysis"]["latest_job"]["job_id"] == aj["job_id"]
        assert ws_an["cleaning"]["available"] is False

        an = client.get(f"/api/v1/uploads/{uid}/analysis").json()
        rec_id = next(
            r["id"] for r in an["recommendations"] if r["issue"] == "missing_values"
        )

        cj = client.post(
            f"/api/v1/uploads/{uid}/cleaning-jobs",
            json={"approved_recommendation_ids": [rec_id]},
        ).json()
        assert _wait_for_terminal(client, cj["job_id"])["status"] == "succeeded"

        ws_cl = client.get(f"/api/v1/uploads/{uid}/workspace").json()
        assert ws_cl["cleaning"]["available"] is True
        assert ws_cl["cleaning"]["source"] == "manifest"
        assert ws_cl["cleaning"]["published_job_id"] == cj["job_id"]
        assert ws_cl["cleaning"]["has_comparison"] is True
        assert ws_cl["cleaning"]["latest_job"]["job_id"] == cj["job_id"]
        assert ws_cl["active_job"] is None


def test_workspace_stale_analysis_and_failed_newer_cleaning(isolated_storage):
    with TestClient(app) as client:
        uid = _upload_csv(client)

        # Successful analysis + cleaning
        aj1 = client.post(f"/api/v1/uploads/{uid}/analysis-jobs", json={}).json()
        assert _wait_for_terminal(client, aj1["job_id"])["status"] == "succeeded"
        an = client.get(f"/api/v1/uploads/{uid}/analysis").json()
        rec_id = next(
            r["id"] for r in an["recommendations"] if r["issue"] == "missing_values"
        )

        cj1 = client.post(
            f"/api/v1/uploads/{uid}/cleaning-jobs",
            json={"approved_recommendation_ids": [rec_id]},
        ).json()
        assert _wait_for_terminal(client, cj1["job_id"])["status"] == "succeeded"

        # Newer cleaning fails -> previous published generation stays available!
        with patch(
            "backend.app.services.cleaning_service.publish_cleaning_manifest",
            side_effect=RuntimeError("Publish failed"),
        ):
            cj2 = client.post(
                f"/api/v1/uploads/{uid}/cleaning-jobs",
                json={"approved_recommendation_ids": [rec_id]},
            ).json()
            assert _wait_for_terminal(client, cj2["job_id"])["status"] == "failed"

        ws_after_cl_fail = client.get(f"/api/v1/uploads/{uid}/workspace").json()
        assert ws_after_cl_fail["cleaning"]["available"] is True
        assert ws_after_cl_fail["cleaning"]["published_job_id"] == cj1["job_id"]
        assert ws_after_cl_fail["cleaning"]["latest_job"]["job_id"] == cj2["job_id"]
        assert ws_after_cl_fail["cleaning"]["latest_job"]["status"] == "failed"

        # Newer analysis fails -> older report is marked stale, NOT current!
        with patch(
            "backend.app.services.analysis_service.DataAnalyzer.analyze",
            side_effect=RuntimeError("Analysis exploded"),
        ):
            aj2 = client.post(f"/api/v1/uploads/{uid}/analysis-jobs", json={}).json()
            assert _wait_for_terminal(client, aj2["job_id"])["status"] == "failed"

        ws_after_an_fail = client.get(f"/api/v1/uploads/{uid}/workspace").json()
        assert ws_after_an_fail["analysis"]["status"] == "stale"
        assert ws_after_an_fail["analysis"]["has_current"] is False
        assert ws_after_an_fail["analysis"]["has_stale"] is True
        assert ws_after_an_fail["analysis"]["latest_job"]["job_id"] == aj2["job_id"]


def test_workspace_corrupt_manifest_and_legacy_fallback(isolated_storage):
    client = TestClient(app)
    uid = _upload_csv(client)

    # Corrupt manifest with invalid path traversal
    rep_dir = isolated_storage["reports"] / uid
    rep_dir.mkdir(parents=True, exist_ok=True)
    (rep_dir / "cleaning_manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "upload_id": uid,
                "job_id": "bad-job",
                "cleaned_path": "../../etc/passwd",
                "cleaning_metadata_path": "reports/../../etc/passwd",
                "comparison_path": None,
            }
        ),
        encoding="utf-8",
    )
    ws_bad = client.get(f"/api/v1/uploads/{uid}/workspace").json()
    assert ws_bad["cleaning"]["available"] is False
    assert ws_bad["cleaning"]["source"] == "invalid_manifest"

    # Remove manifest and simulate legacy synchronous cleaning files (no comparison)
    (rep_dir / "cleaning_manifest.json").unlink()
    proc_dir = isolated_storage["processed"] / uid
    proc_dir.mkdir(parents=True, exist_ok=True)
    (proc_dir / "cleaned.csv").write_text("name,age,salary\nAlice,30,50000\n", encoding="utf-8")
    (rep_dir / "cleaning.json").write_text(
        json.dumps(
            {
                "upload_id": uid,
                "original_filename": "ws.csv",
                "cleaned_filename": "cleaned.csv",
                "original_records": 3,
                "cleaned_records": 1,
                "comparison_status": "failed",
            }
        ),
        encoding="utf-8",
    )
    ws_legacy = client.get(f"/api/v1/uploads/{uid}/workspace").json()
    assert ws_legacy["cleaning"]["available"] is True
    assert ws_legacy["cleaning"]["source"] == "legacy"
    assert ws_legacy["cleaning"]["has_comparison"] is False
    assert ws_legacy["cleaning"]["published_job_id"] is None


def test_schema_overrides_persist_and_legacy_defaults_empty(isolated_storage):
    client = TestClient(app)
    uid = _upload_csv(client)

    # 1. Analysis without overrides persists empty dict {}
    r_def = client.post(f"/api/v1/uploads/{uid}/analyze", json={})
    assert r_def.status_code == 200, r_def.text
    assert r_def.json()["schema_overrides"] == {}
    saved_def = client.get(f"/api/v1/uploads/{uid}/analysis").json()
    assert saved_def["schema_overrides"] == {}

    # 2. Multiple column overrides (type, required, min, max) persist verbatim
    overrides = {
        "age": {"type": "integer", "required": True, "min": 18, "max": 65},
        "salary": {"type": "float", "min": 0},
        "name": {"type": "string", "required": True},
    }
    r_ovr = client.post(
        f"/api/v1/uploads/{uid}/analyze",
        json={"schema_overrides": overrides},
    )
    assert r_ovr.status_code == 200, r_ovr.text
    body = r_ovr.json()
    assert body["schema_overrides"] == overrides
    assert "inferred_schema" in body and isinstance(body["inferred_schema"], dict)
    assert "schema" in body and body["schema"]["age"]["min"] == 18

    saved_ovr = client.get(f"/api/v1/uploads/{uid}/analysis").json()
    assert saved_ovr["schema_overrides"] == overrides
    assert saved_ovr["inferred_schema"] == body["inferred_schema"]

    # 3. Verify persisted analysis.json on disk contains schema_overrides
    report_path = isolated_storage["reports"] / uid / "analysis.json"
    on_disk = json.loads(report_path.read_text(encoding="utf-8"))
    assert on_disk["schema_overrides"] == overrides

    # 4. Legacy report without schema_overrides remains readable and defaults to {}
    del on_disk["schema_overrides"]
    report_path.write_text(json.dumps(on_disk), encoding="utf-8")
    legacy = client.get(f"/api/v1/uploads/{uid}/analysis")
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["schema_overrides"] == {}
