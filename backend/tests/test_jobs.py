import threading
import time
from uuid import uuid4

import pytest

from backend.app.core import config
from backend.app.services import job_store
from backend.app.services.analysis_service import AnalysisError
from backend.app.services.job_worker import JobWorker


@pytest.fixture
def isolated_jobs_db(tmp_path, monkeypatch):
    db_path = tmp_path / "jobs.db"
    upload_dir = tmp_path / "uploads"
    reports_dir = tmp_path / "reports"
    upload_dir.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "JOBS_DB_PATH", db_path)
    monkeypatch.setattr(config, "UPLOAD_DIR", upload_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)

    job_store.initialize_database()
    return db_path


def _wait_for_status(job_id: str, expected: set[str], timeout: float = 3.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = job_store.get_job(job_id)
        if job and job["status"] in expected:
            return job
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not reach {expected} within {timeout}s")


def test_initialize_database_creates_schema(isolated_jobs_db):
    assert isolated_jobs_db.is_file()
    # Calling initialize_database repeatedly is idempotent
    job_store.initialize_database()


def test_create_job_and_request_payload_persistence(isolated_jobs_db):
    upload_id = str(uuid4())
    payload = {
        "sheet_name": "Orders",
        "duplicate_keys": ["id"],
        "outlier_config": {"iqr_multiplier": 2.0},
    }
    created = job_store.create_job(upload_id=upload_id, job_type="analysis", request_payload=payload)

    assert created["status"] == "queued"
    assert created["upload_id"] == upload_id
    assert created["job_type"] == "analysis"
    assert created["request_payload"] == payload
    assert created["attempt_count"] == 0
    assert created["started_at"] is None
    assert created["completed_at"] is None

    fetched = job_store.get_job(created["job_id"])
    assert fetched["request_payload"] == payload

    active = job_store.get_active_job_for_upload(upload_id)
    assert active["job_id"] == created["job_id"]


def test_valid_and_invalid_status_transitions(isolated_jobs_db):
    upload_id = str(uuid4())
    job = job_store.create_job(upload_id=upload_id)
    jid = job["job_id"]

    # Cannot succeed a queued job directly
    with pytest.raises(job_store.JobStoreError) as exc:
        job_store.mark_job_succeeded(jid, result_path="reports/x/analysis.json")
    assert exc.value.status_code == 409

    # Claim -> running
    claimed = job_store.claim_next_job()
    assert claimed["job_id"] == jid
    assert claimed["status"] == "running"
    assert claimed["attempt_count"] == 1
    assert claimed["started_at"] is not None

    # Running -> succeeded
    done = job_store.mark_job_succeeded(jid, result_path=f"reports/{upload_id}/analysis.json")
    assert done["status"] == "succeeded"
    assert done["result_path"] == f"reports/{upload_id}/analysis.json"
    assert done["completed_at"] is not None

    # Terminal succeeded -> failed is forbidden
    with pytest.raises(job_store.JobStoreError) as exc2:
        job_store.mark_job_failed(jid, "cannot fail after success")
    assert exc2.value.status_code == 409


def test_duplicate_active_job_rejected_same_upload_and_allowed_separate_uploads(isolated_jobs_db):
    u1 = str(uuid4())
    u2 = str(uuid4())

    j1 = job_store.create_job(upload_id=u1)
    assert j1["status"] == "queued"

    # Second queued job for same upload must be rejected (409)
    with pytest.raises(job_store.JobStoreError) as exc:
        job_store.create_job(upload_id=u1)
    assert exc.value.status_code == 409

    # Separate upload can queue cleanly
    j2 = job_store.create_job(upload_id=u2)
    assert j2["status"] == "queued"

    # Even while j1 is running, another job for u1 is rejected
    claimed = job_store.claim_next_job()
    assert claimed["job_id"] == j1["job_id"]
    with pytest.raises(job_store.JobStoreError) as exc2:
        job_store.create_job(upload_id=u1)
    assert exc2.value.status_code == 409

    # Once j1 finishes, u1 can queue again
    job_store.mark_job_succeeded(j1["job_id"], result_path=f"reports/{u1}/analysis.json")
    j3 = job_store.create_job(upload_id=u1)
    assert j3["status"] == "queued"
    assert len(job_store.list_jobs_for_upload(u1)) == 2


def test_atomic_job_claiming_across_threads(isolated_jobs_db):
    job_store.create_job(upload_id=str(uuid4()))
    claimed_ids = []
    lock = threading.Lock()

    def try_claim():
        result = job_store.claim_next_job()
        if result is not None:
            with lock:
                claimed_ids.append(result["job_id"])

    threads = [threading.Thread(target=try_claim) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly one thread must claim the single queued job
    assert len(claimed_ids) == 1


def test_restart_recovery_marks_running_failed_and_preserves_queued(isolated_jobs_db):
    u_running = str(uuid4())
    u_queued = str(uuid4())

    j_run = job_store.create_job(upload_id=u_running)
    claimed = job_store.claim_next_job()
    assert claimed["job_id"] == j_run["job_id"]

    j_queue = job_store.create_job(upload_id=u_queued)

    recovered = job_store.recover_interrupted_jobs()
    assert recovered == 1

    after_run = job_store.get_job(j_run["job_id"])
    assert after_run["status"] == "failed"
    assert "restart" in after_run["error_message"].lower()
    assert after_run["error_code"] == 500
    assert after_run["completed_at"] is not None

    after_queue = job_store.get_job(j_queue["job_id"])
    assert after_queue["status"] == "queued"


def test_worker_success_expected_failure_unexpected_failure_and_continuation(isolated_jobs_db):
    u_ok = str(uuid4())
    u_bad = str(uuid4())
    u_boom = str(uuid4())
    u_after = str(uuid4())

    def fake_handler(job):
        uid = job["upload_id"]
        if uid == u_bad:
            raise AnalysisError("Bad dataset format", 400)
        if uid == u_boom:
            raise RuntimeError("secret stack detail should not leak")
        return f"reports/{uid}/analysis.json"

    worker = JobWorker(handlers={"analysis": fake_handler}, poll_interval=0.05)
    worker.start()
    try:
        j_ok = job_store.create_job(upload_id=u_ok)
        j_bad = job_store.create_job(upload_id=u_bad)
        j_boom = job_store.create_job(upload_id=u_boom)
        j_after = job_store.create_job(upload_id=u_after)
        worker.wake()

        res_ok = _wait_for_status(j_ok["job_id"], {"succeeded", "failed"})
        res_bad = _wait_for_status(j_bad["job_id"], {"succeeded", "failed"})
        res_boom = _wait_for_status(j_boom["job_id"], {"succeeded", "failed"})
        res_after = _wait_for_status(j_after["job_id"], {"succeeded", "failed"})

        assert res_ok["status"] == "succeeded"
        assert res_ok["result_path"] == f"reports/{u_ok}/analysis.json"

        assert res_bad["status"] == "failed"
        assert res_bad["error_code"] == 400
        assert res_bad["error_message"] == "Bad dataset format"

        assert res_boom["status"] == "failed"
        assert res_boom["error_code"] == 500
        assert "secret stack detail" not in res_boom["error_message"]

        # Worker continued processing after both failures!
        assert res_after["status"] == "succeeded"
    finally:
        worker.stop(timeout=2.0)

    assert not worker.is_running
