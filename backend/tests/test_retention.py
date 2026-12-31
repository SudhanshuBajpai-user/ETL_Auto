import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from backend.app.core import config
from backend.app.services import cleaning_manifest, export_service, job_store, retention_service


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    uploads_dir = tmp_path / "uploads"
    processed_dir = tmp_path / "processed"
    reports_dir = tmp_path / "reports"
    temp_exports_dir = tmp_path / "tmp_exports"
    for d in (uploads_dir, processed_dir, reports_dir, temp_exports_dir):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "UPLOAD_DIR", uploads_dir)
    monkeypatch.setattr(config, "PROCESSED_DIR", processed_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(config, "TEMP_EXPORTS_DIR", temp_exports_dir)
    return {
        "uploads": uploads_dir,
        "processed": processed_dir,
        "reports": reports_dir,
        "tmp": temp_exports_dir,
    }


def _set_mtime(path: Path, dt: datetime) -> None:
    ts = dt.timestamp()
    os.utime(path, (ts, ts))


def _seed_job(job_id: str, upload_id: str, job_type: str, status: str, created_at: datetime) -> None:
    iso = created_at.isoformat()
    with job_store._connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, upload_id, job_type, status, request_payload,
                error_message, error_code, result_path,
                created_at, started_at, completed_at, updated_at, attempt_count
            ) VALUES (?, ?, ?, ?, '{}', NULL, NULL, NULL, ?, ?, ?, ?, 1);
            """,
            (
                job_id,
                upload_id,
                job_type,
                status,
                iso,
                iso,
                iso if status in ("succeeded", "failed") else None,
                iso,
            ),
        )


def test_dry_run_makes_no_changes_and_protects_published_and_active(isolated_storage):
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=10)
    recent = now - timedelta(hours=2)

    uid = str(uuid4())
    active_uid = str(uuid4())
    pub_job = str(uuid4())
    old_gen_job = str(uuid4())
    old_an_job = str(uuid4())
    latest_an_job = str(uuid4())
    active_job = str(uuid4())

    # Original upload & analysis report
    (isolated_storage["uploads"] / uid).mkdir()
    (isolated_storage["uploads"] / uid / "source.csv").write_text("a\n1\n", encoding="utf-8")
    (isolated_storage["reports"] / uid).mkdir()
    (isolated_storage["reports"] / uid / "analysis.json").write_text("{}", encoding="utf-8")
    (isolated_storage["reports"] / uid / "figures").mkdir()
    (isolated_storage["reports"] / uid / "figures" / "hist.json").write_text("{}", encoding="utf-8")

    # Published cleaning generation + old superseded generation
    pub_proc = isolated_storage["processed"] / uid / "generations" / pub_job
    pub_rep = isolated_storage["reports"] / uid / "generations" / pub_job
    pub_proc.mkdir(parents=True)
    pub_rep.mkdir(parents=True)
    (pub_proc / "cleaned.csv").write_text("a\n1\n", encoding="utf-8")
    (pub_rep / "cleaning.json").write_text(json.dumps({"job_id": pub_job}), encoding="utf-8")
    _set_mtime(pub_proc, old)
    _set_mtime(pub_rep, old)
    cleaning_manifest.publish_cleaning_manifest(
        upload_id=uid,
        job_id=pub_job,
        cleaned_rel_path=f"processed/{uid}/generations/{pub_job}/cleaned.csv",
        metadata_rel_path=f"reports/{uid}/generations/{pub_job}/cleaning.json",
        comparison_rel_path=None,
    )

    sup_proc = isolated_storage["processed"] / uid / "generations" / old_gen_job
    sup_proc.mkdir(parents=True)
    (sup_proc / "cleaned.csv").write_text("a\n0\n", encoding="utf-8")
    _set_mtime(sup_proc, old)

    # Orphaned staging: one old (eligible) and one recent (protected)
    old_stage = isolated_storage["processed"] / uid / "staging" / "old-stage"
    old_stage.mkdir(parents=True)
    (old_stage / "cleaned.csv").write_text("x", encoding="utf-8")
    _set_mtime(old_stage, now - timedelta(hours=30))

    recent_stage = isolated_storage["processed"] / uid / "staging" / "recent-stage"
    recent_stage.mkdir(parents=True)
    (recent_stage / "cleaned.csv").write_text("y", encoding="utf-8")
    _set_mtime(recent_stage, recent)

    # Seed jobs: old terminal (eligible), published cleaning (protected), latest analysis (protected), active (protected)
    _seed_job(old_an_job, uid, "analysis", "failed", old)
    _seed_job(latest_an_job, uid, "analysis", "succeeded", old)
    _seed_job(pub_job, uid, "cleaning", "succeeded", old)
    _seed_job(old_gen_job, uid, "cleaning", "succeeded", old)
    _seed_job(active_job, active_uid, "analysis", "running", old)

    # Active upload staging must stay untouched
    active_stage = isolated_storage["processed"] / active_uid / "staging" / active_job
    active_stage.mkdir(parents=True)
    (active_stage / "cleaned.csv").write_text("z", encoding="utf-8")
    _set_mtime(active_stage, old)

    # Abandoned temp export vs actively served temp export
    src_csv = isolated_storage["tmp"] / "src.csv"
    src_csv.write_text("a\n1\n", encoding="utf-8")
    active_temp = export_service.create_sanitized_csv_export(src_csv)
    _set_mtime(active_temp, old)
    abandoned_temp = isolated_storage["tmp"] / "csv_export_abandoned.csv"
    abandoned_temp.write_text("a\n2\n", encoding="utf-8")
    _set_mtime(abandoned_temp, old)

    try:
        # 1. Dry-run makes no changes and exposes no absolute paths
        dry = retention_service.execute_cleanup(dry_run=True, now=now)
        assert dry["dry_run"] is True
        assert dry["deleted"] == []
        assert dry["deleted_jobs"] == 0
        serialized = json.dumps(dry)
        assert str(isolated_storage["uploads"]) not in serialized
        assert str(isolated_storage["reports"]) not in serialized

        candidate_locs = {c["location"] for c in dry["candidates"]}
        assert f"processed/{uid}/generations/{old_gen_job}" in candidate_locs
        assert f"processed/{uid}/staging/old-stage" in candidate_locs
        assert "tmp_exports/csv_export_abandoned.csv" in candidate_locs
        assert f"jobs.db/jobs/{old_an_job}" in candidate_locs
        assert f"jobs.db/jobs/{old_gen_job}" in candidate_locs

        # Protected artifacts must NOT appear as candidates
        assert f"processed/{uid}/generations/{pub_job}" not in candidate_locs
        assert f"processed/{uid}/staging/recent-stage" not in candidate_locs
        assert f"processed/{active_uid}/staging/{active_job}" not in candidate_locs
        assert f"tmp_exports/{active_temp.name}" not in candidate_locs
        assert f"jobs.db/jobs/{pub_job}" not in candidate_locs
        assert f"jobs.db/jobs/{latest_an_job}" not in candidate_locs
        assert f"jobs.db/jobs/{active_job}" not in candidate_locs

        # 2. Execute deletes only safe reported candidates
        res = retention_service.execute_cleanup(dry_run=False, now=now)
        assert res["dry_run"] is False
        assert not sup_proc.exists()
        assert not old_stage.exists()
        assert not abandoned_temp.exists()
        assert res["deleted_jobs"] == 2

        # Protected files & records still exist
        assert (isolated_storage["uploads"] / uid / "source.csv").is_file()
        assert (isolated_storage["reports"] / uid / "analysis.json").is_file()
        assert (isolated_storage["reports"] / uid / "figures" / "hist.json").is_file()
        assert (pub_proc / "cleaned.csv").is_file()
        assert recent_stage.exists()
        assert active_stage.exists()
        assert active_temp.is_file()
        assert job_store.get_job(pub_job) is not None
        assert job_store.get_job(latest_an_job) is not None
        assert job_store.get_job(active_job) is not None
    finally:
        export_service.cleanup_temp_export(active_temp)


def test_corrupted_manifest_and_suspicious_paths_abort_safely(isolated_storage):
    uid = str(uuid4())
    rep_dir = isolated_storage["reports"] / uid
    rep_dir.mkdir(parents=True)
    (rep_dir / "cleaning_manifest.json").write_text("{corrupt", encoding="utf-8")

    old_gen = isolated_storage["reports"] / uid / "generations" / str(uuid4())
    old_gen.mkdir(parents=True)
    _set_mtime(old_gen, datetime.now(timezone.utc) - timedelta(days=30))

    # Invalid upload directory name triggers suspicious path detection
    (isolated_storage["reports"] / "not-a-uuid").mkdir()

    # With abort_on_suspicious=True, nothing is deleted and aborted=True
    aborted = retention_service.execute_cleanup(dry_run=False, abort_on_suspicious=True)
    assert aborted["aborted"] is True
    assert old_gen.exists()
    assert len(aborted["suspicious_paths"]) >= 2


def test_cli_dry_run_and_execute_exit_codes(isolated_storage):
    assert retention_service.main(["--dry-run"]) == 0
    assert retention_service.main(["--execute"]) == 0
