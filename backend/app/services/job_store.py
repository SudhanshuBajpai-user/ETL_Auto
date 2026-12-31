import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator
from uuid import UUID, uuid4

from backend.app.core import config
from backend.app.services.file_services import UploadError, get_upload_source_path

logger = logging.getLogger(__name__)

SUPPORTED_JOB_TYPES = {"analysis", "cleaning"}
VALID_STATUSES = {"queued", "running", "succeeded", "failed"}
ACTIVE_STATUSES = {"queued", "running"}

VALID_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"running", "failed"},
    "running": {"succeeded", "failed"},
    "succeeded": set(),
    "failed": set(),
}

RESTART_RECOVERY_MESSAGE = (
    "Job was interrupted by a server restart. Please retry."
)


class JobStoreError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_job_id(job_id: str) -> str:
    try:
        parsed = UUID(job_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise JobStoreError("Invalid job ID format.", 400) from exc
    if str(parsed) != job_id:
        raise JobStoreError("Invalid job ID format.", 400)
    return str(parsed)


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Open a fresh per-operation SQLite connection (never shared across threads)."""
    db_path = config.JOBS_DB_PATH.resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA foreign_keys = ON;")
        yield conn
    finally:
        conn.close()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_payload = row["request_payload"]
    try:
        payload = json.loads(raw_payload) if raw_payload else {}
    except json.JSONDecodeError:
        payload = {}

    return {
        "job_id": row["job_id"],
        "upload_id": row["upload_id"],
        "job_type": row["job_type"],
        "status": row["status"],
        "request_payload": payload,
        "error_message": row["error_message"],
        "error_code": row["error_code"],
        "result_path": row["result_path"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
        "updated_at": row["updated_at"],
        "attempt_count": row["attempt_count"],
    }


def initialize_database() -> None:
    """Create the jobs table and indexes if they do not already exist."""
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id          TEXT PRIMARY KEY,
                    upload_id       TEXT NOT NULL,
                    job_type        TEXT NOT NULL,
                    status          TEXT NOT NULL,
                    request_payload TEXT NOT NULL,
                    error_message   TEXT,
                    error_code      INTEGER,
                    result_path     TEXT,
                    created_at      TEXT NOT NULL,
                    started_at      TEXT,
                    completed_at    TEXT,
                    updated_at      TEXT NOT NULL,
                    attempt_count   INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_jobs_status_created
                ON jobs (status, created_at);
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_jobs_upload_created
                ON jobs (upload_id, created_at DESC);
                """
            )
            # Safely migrate from per-(upload_id, job_type) uniqueness to
            # cross-operation per-upload uniqueness (at most one active job of any type).
            conflicts = conn.execute(
                """
                SELECT upload_id, COUNT(*) AS cnt
                FROM jobs
                WHERE status IN ('queued', 'running')
                GROUP BY upload_id
                HAVING COUNT(*) > 1;
                """
            ).fetchall()
            if conflicts:
                conflict_ids = ", ".join(row["upload_id"] for row in conflicts)
                raise RuntimeError(
                    "Cannot migrate jobs database to cross-operation exclusivity: "
                    f"conflicting active jobs exist for upload(s): {conflict_ids}. "
                    "Resolve conflicting active jobs before restarting."
                )

            conn.execute("DROP INDEX IF EXISTS idx_jobs_active_upload_type;")
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_active_upload
                ON jobs (upload_id)
                WHERE status IN ('queued', 'running');
                """
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise


def create_job(
    upload_id: str,
    job_type: str = "analysis",
    request_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a new queued job, rejecting duplicate active jobs for the same upload and type."""
    if job_type not in SUPPORTED_JOB_TYPES:
        raise JobStoreError(f"Unsupported job type: '{job_type}'.", 400)

    job_id = str(uuid4())
    now = _utc_now()
    serialized_payload = json.dumps(request_payload or {}, ensure_ascii=False, allow_nan=False)

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            active_count = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running');"
            ).fetchone()[0]
            if active_count >= config.MAX_ACTIVE_JOBS:
                conn.execute("ROLLBACK;")
                raise JobStoreError(
                    "Job queue is currently full. Please retry after active jobs complete.",
                    429,
                )

            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, upload_id, job_type, status, request_payload,
                    error_message, error_code, result_path,
                    created_at, started_at, completed_at, updated_at, attempt_count
                ) VALUES (?, ?, ?, 'queued', ?, NULL, NULL, NULL, ?, NULL, NULL, ?, 0);
                """,
                (job_id, upload_id, job_type, serialized_payload, now, now),
            )
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            conn.execute("COMMIT;")
        except JobStoreError:
            raise
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK;")
            raise JobStoreError(
                f"An active job is already queued or running for upload '{upload_id}'.",
                409,
            ) from exc
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return _row_to_dict(row)


def get_job(job_id: str) -> dict[str, Any] | None:
    safe_id = _validate_job_id(job_id)
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?;",
            (safe_id,),
        ).fetchone()
    return _row_to_dict(row) if row is not None else None


def get_active_job_for_upload(
    upload_id: str,
    job_type: str | None = None,
) -> dict[str, Any] | None:
    with _connect() as conn:
        if job_type is not None:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE upload_id = ? AND job_type = ? AND status IN ('queued', 'running')
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (upload_id, job_type),
            ).fetchone()
        else:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE upload_id = ? AND status IN ('queued', 'running')
                ORDER BY created_at DESC
                LIMIT 1;
                """,
                (upload_id,),
            ).fetchone()
    return _row_to_dict(row) if row is not None else None


def claim_next_job(supported_types: set[str] | None = None) -> dict[str, Any] | None:
    """Atomically claim the oldest queued job and transition it to 'running'."""
    allowed_types = sorted(supported_types or SUPPORTED_JOB_TYPES)
    if not allowed_types:
        return None

    placeholders = ",".join("?" for _ in allowed_types)
    now = _utc_now()

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            candidate = conn.execute(
                f"""
                SELECT job_id FROM jobs
                WHERE status = 'queued' AND job_type IN ({placeholders})
                ORDER BY created_at ASC, rowid ASC
                LIMIT 1;
                """,
                tuple(allowed_types),
            ).fetchone()

            if candidate is None:
                conn.execute("COMMIT;")
                return None

            job_id = candidate["job_id"]
            conn.execute(
                """
                UPDATE jobs
                SET status = 'running',
                    started_at = ?,
                    updated_at = ?,
                    attempt_count = attempt_count + 1
                WHERE job_id = ? AND status = 'queued';
                """,
                (now, now, job_id),
            )
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return _row_to_dict(row) if row is not None else None


def _transition_terminal(
    job_id: str,
    target_status: str,
    result_path: str | None = None,
    error_message: str | None = None,
    error_code: int | None = None,
) -> dict[str, Any]:
    safe_id = _validate_job_id(job_id)
    now = _utc_now()

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            current = conn.execute(
                "SELECT status FROM jobs WHERE job_id = ?;",
                (safe_id,),
            ).fetchone()
            if current is None:
                conn.execute("ROLLBACK;")
                raise JobStoreError(f"Job '{safe_id}' was not found.", 404)

            current_status = current["status"]
            if target_status not in VALID_TRANSITIONS.get(current_status, set()):
                conn.execute("ROLLBACK;")
                raise JobStoreError(
                    f"Invalid job status transition: '{current_status}' -> '{target_status}'.",
                    409,
                )

            conn.execute(
                """
                UPDATE jobs
                SET status = ?,
                    result_path = ?,
                    error_message = ?,
                    error_code = ?,
                    completed_at = ?,
                    updated_at = ?
                WHERE job_id = ?;
                """,
                (target_status, result_path, error_message, error_code, now, now, safe_id),
            )
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?;",
                (safe_id,),
            ).fetchone()
            conn.execute("COMMIT;")
        except JobStoreError:
            raise
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return _row_to_dict(row)


def mark_job_succeeded(job_id: str, result_path: str | None = None) -> dict[str, Any]:
    """Transition a running job to 'succeeded' and record its relative result path."""
    return _transition_terminal(
        job_id=job_id,
        target_status="succeeded",
        result_path=result_path,
        error_message=None,
        error_code=None,
    )


def mark_job_failed(
    job_id: str,
    error_message: str,
    error_code: int = 500,
) -> dict[str, Any]:
    """Transition a queued or running job to 'failed' with a safe client-facing error."""
    safe_message = (error_message or "Job execution failed.").strip()[:500]
    return _transition_terminal(
        job_id=job_id,
        target_status="failed",
        result_path=None,
        error_message=safe_message,
        error_code=int(error_code),
    )


def recover_interrupted_jobs() -> int:
    """Mark jobs left in 'running' state after an interrupted process as 'failed'.

    Leaves 'queued' jobs intact so the worker can pick them up on startup.
    NOTE: Assumes a single Uvicorn worker process.
    """
    now = _utc_now()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            cursor = conn.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    error_message = ?,
                    error_code = 500,
                    completed_at = ?,
                    updated_at = ?
                WHERE status = 'running';
                """,
                (RESTART_RECOVERY_MESSAGE, now, now),
            )
            count = cursor.rowcount or 0
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    if count:
        logger.warning("Recovered %d interrupted running job(s) as failed.", count)
    return count


def list_jobs_for_upload(upload_id: str, limit: int = 20) -> list[dict[str, Any]]:
    safe_limit = max(1, min(int(limit), 100))
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM jobs
            WHERE upload_id = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT ?;
            """,
            (upload_id, safe_limit),
        ).fetchall()
    return [_row_to_dict(row) for row in rows]


def resolve_report_result_path(result_path: str | None) -> Path | None:
    """Safely resolve a job's relative result_path strictly inside config.REPORTS_DIR."""
    if not isinstance(result_path, str) or not result_path.strip():
        return None

    rel = result_path.replace("\\", "/").lstrip("/")
    if rel.startswith("reports/"):
        rel = rel[len("reports/"):]

    reports_root = config.REPORTS_DIR.resolve()
    target = (reports_root / rel).resolve()
    try:
        target.relative_to(reports_root)
    except ValueError:
        return None
    return target


def is_job_result_available(job: dict[str, Any]) -> bool:
    """Return True only when a job succeeded and its committed result exists safely on disk."""
    if job.get("status") != "succeeded":
        return False

    target = resolve_report_result_path(job.get("result_path"))
    if target is None or not target.is_file():
        return False

    if job.get("job_type") == "cleaning":
        try:
            with target.open("r", encoding="utf-8") as handle:
                meta = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(meta, dict) or meta.get("job_id") != job.get("job_id"):
            return False

    return True


def reserve_running_job(
    upload_id: str,
    job_type: str = "analysis",
    request_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically reserve an upload by inserting a job directly in 'running' state.

    Used by the synchronous analysis endpoint so it cannot execute concurrently
    with an active asynchronous job for the same upload.
    """
    if job_type not in SUPPORTED_JOB_TYPES:
        raise JobStoreError(f"Unsupported job type: '{job_type}'.", 400)

    job_id = str(uuid4())
    now = _utc_now()
    serialized_payload = json.dumps(request_payload or {}, ensure_ascii=False, allow_nan=False)

    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, upload_id, job_type, status, request_payload,
                    error_message, error_code, result_path,
                    created_at, started_at, completed_at, updated_at, attempt_count
                ) VALUES (?, ?, ?, 'running', ?, NULL, NULL, NULL, ?, ?, NULL, ?, 1);
                """,
                (job_id, upload_id, job_type, serialized_payload, now, now, now),
            )
            row = conn.execute(
                "SELECT * FROM jobs WHERE job_id = ?;",
                (job_id,),
            ).fetchone()
            conn.execute("COMMIT;")
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK;")
            raise JobStoreError(
                f"An active job is already queued or running for upload '{upload_id}'.",
                409,
            ) from exc
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return _row_to_dict(row)


def enqueue_analysis_job(
    upload_id: str,
    request_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate upload existence and enqueue an analysis job without running analysis."""
    try:
        source_path, _metadata = get_upload_source_path(upload_id)
    except UploadError as exc:
        raise JobStoreError(exc.message, exc.status_code) from exc

    validated_upload_id = source_path.parent.name
    return create_job(
        upload_id=validated_upload_id,
        job_type="analysis",
        request_payload=request_payload or {},
    )


def enqueue_cleaning_job(
    upload_id: str,
    request_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate upload existence and enqueue a cleaning job without running cleaning."""
    try:
        source_path, _metadata = get_upload_source_path(upload_id)
    except UploadError as exc:
        raise JobStoreError(exc.message, exc.status_code) from exc

    validated_upload_id = source_path.parent.name
    return create_job(
        upload_id=validated_upload_id,
        job_type="cleaning",
        request_payload=request_payload or {},
    )
