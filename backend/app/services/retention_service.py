import argparse
import json
import logging
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from backend.app.core import config
from backend.app.services.cleaning_manifest import read_cleaning_manifest
from backend.app.services.export_service import is_temp_export_active
from backend.app.services.file_services import UploadError, validate_upload_id
from backend.app.services.job_store import _connect, initialize_database

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_from_mtime(mtime: float) -> str:
    return datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_contained(target: Path, root: Path) -> bool:
    try:
        resolved_root = root.resolve()
        resolved_target = target.resolve()
        resolved_target.relative_to(resolved_root)
        return True
    except (ValueError, OSError):
        return False


def _dir_size_and_count(directory: Path) -> tuple[int, int]:
    total_bytes = 0
    file_count = 0
    try:
        for item in directory.rglob("*"):
            if item.is_symlink():
                continue
            if item.is_file():
                try:
                    total_bytes += item.stat().st_size
                    file_count += 1
                except OSError:
                    continue
    except OSError:
        pass
    return total_bytes, file_count


def _relative_label(area: str, path: Path, root: Path) -> str:
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        return f"{area}/{rel}"
    except ValueError:
        return f"{area}/{path.name}"


def _load_job_index() -> tuple[set[str], set[str], dict[str, str], list[dict[str, Any]]]:
    """Return (active_upload_ids, active_job_ids, latest_analysis_job_by_upload, all_terminal_jobs)."""
    if not config.JOBS_DB_PATH.is_file():
        return set(), set(), {}, []

    initialize_database()
    active_uploads: set[str] = set()
    active_jobs: set[str] = set()
    latest_analysis: dict[str, str] = {}
    terminal_jobs: list[dict[str, Any]] = []

    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT job_id, upload_id, job_type, status, created_at, completed_at, updated_at
            FROM jobs
            ORDER BY created_at DESC, rowid DESC;
            """
        ).fetchall()

    for row in rows:
        job_id = row["job_id"]
        upload_id = row["upload_id"]
        job_type = row["job_type"]
        status = row["status"]
        if status in ("queued", "running"):
            active_uploads.add(upload_id)
            active_jobs.add(job_id)
        else:
            terminal_jobs.append(dict(row))
        if job_type == "analysis" and upload_id not in latest_analysis:
            latest_analysis[upload_id] = job_id

    return active_uploads, active_jobs, latest_analysis, terminal_jobs


def scan_storage() -> dict[str, Any]:
    """Read-only inventory of configured storage directories (relative locations only)."""
    areas = {
        "uploads": config.UPLOAD_DIR,
        "processed": config.PROCESSED_DIR,
        "reports": config.REPORTS_DIR,
        "tmp_exports": config.TEMP_EXPORTS_DIR,
    }
    total_files = 0
    total_bytes = 0
    area_stats: dict[str, dict[str, int]] = {}
    suspicious_paths: list[str] = []

    for area_name, root in areas.items():
        if not root.exists():
            area_stats[area_name] = {"files": 0, "bytes": 0}
            continue
        files = 0
        size = 0
        for item in root.rglob("*"):
            if item.is_symlink():
                if not _is_contained(item, root):
                    suspicious_paths.append(f"{area_name}/{item.name} (symlink escape)")
                else:
                    suspicious_paths.append(f"{area_name}/{item.name} (symlink)")
                continue
            if item.is_file():
                if not _is_contained(item, root):
                    suspicious_paths.append(f"{area_name}/{item.name} (outside root)")
                    continue
                try:
                    st = item.stat()
                    files += 1
                    size += st.st_size
                except OSError:
                    continue
        area_stats[area_name] = {"files": files, "bytes": size}
        total_files += files
        total_bytes += size

    return {
        "total_files": total_files,
        "total_bytes": total_bytes,
        "areas": area_stats,
        "suspicious_paths": suspicious_paths,
    }


def identify_cleanup_candidates(
    job_retention_days: int | None = None,
    generation_retention_days: int | None = None,
    orphaned_staging_hours: float | None = None,
    temp_export_max_age_minutes: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Identify safe cleanup candidates without modifying any files or database rows."""
    current_time = now or _utc_now()
    job_cutoff = current_time - timedelta(
        days=job_retention_days if job_retention_days is not None else config.JOB_RETENTION_DAYS
    )
    gen_cutoff = current_time - timedelta(
        days=(
            generation_retention_days
            if generation_retention_days is not None
            else config.GENERATION_RETENTION_DAYS
        )
    )
    staging_cutoff = current_time - timedelta(
        hours=(
            orphaned_staging_hours
            if orphaned_staging_hours is not None
            else config.ORPHANED_STAGING_HOURS
        )
    )
    temp_cutoff = current_time - timedelta(
        minutes=(
            temp_export_max_age_minutes
            if temp_export_max_age_minutes is not None
            else config.TEMP_EXPORT_MAX_AGE_MINUTES
        )
    )

    active_uploads, active_jobs, latest_analysis_jobs, terminal_jobs = _load_job_index()
    candidates: list[dict[str, Any]] = []
    suspicious_paths: list[str] = []
    protected_counts: dict[str, int] = {
        "original_uploads": 0,
        "analysis_reports": 0,
        "published_generations": 0,
        "active_upload_artifacts": 0,
        "recent_staging": 0,
        "active_temp_exports": 0,
        "protected_terminal_jobs": 0,
    }

    # Count protected original uploads (never deleted while active workspace retention is preserved).
    if config.UPLOAD_DIR.is_dir():
        for entry in config.UPLOAD_DIR.iterdir():
            if entry.is_symlink():
                suspicious_paths.append(f"uploads/{entry.name} (symlink)")
            elif entry.is_dir():
                protected_counts["original_uploads"] += 1

    # Inspect published manifests and protect latest analysis reports.
    published_job_by_upload: dict[str, str] = {}
    corrupted_manifest_uploads: set[str] = set()

    if config.REPORTS_DIR.is_dir():
        for upload_dir in config.REPORTS_DIR.iterdir():
            if upload_dir.is_symlink():
                suspicious_paths.append(f"reports/{upload_dir.name} (symlink)")
                continue
            if not upload_dir.is_dir():
                continue
            try:
                upload_id = validate_upload_id(upload_dir.name)
            except UploadError:
                suspicious_paths.append(f"reports/{upload_dir.name} (invalid upload id)")
                continue

            if (upload_dir / "analysis.json").is_file():
                protected_counts["analysis_reports"] += 1

            try:
                manifest = read_cleaning_manifest(upload_id)
            except ValueError as exc:
                corrupted_manifest_uploads.add(upload_id)
                suspicious_paths.append(f"reports/{upload_id}/cleaning_manifest.json ({exc})")
                continue

            if manifest is not None:
                published_job_by_upload[upload_id] = manifest["job_id"]
                protected_counts["published_generations"] += 1

    # 1. Superseded cleaning generations and orphaned staging dirs across processed/ and reports/.
    for area_name, root in (("processed", config.PROCESSED_DIR), ("reports", config.REPORTS_DIR)):
        if not root.is_dir():
            continue
        for upload_dir in root.iterdir():
            if upload_dir.is_symlink():
                suspicious_paths.append(f"{area_name}/{upload_dir.name} (symlink)")
                continue
            if not upload_dir.is_dir():
                continue
            try:
                upload_id = validate_upload_id(upload_dir.name)
            except UploadError:
                suspicious_paths.append(f"{area_name}/{upload_dir.name} (invalid upload id)")
                continue

            if upload_id in active_uploads:
                protected_counts["active_upload_artifacts"] += 1
                continue

            # Superseded immutable generations.
            gens_dir = upload_dir / "generations"
            if gens_dir.is_symlink():
                suspicious_paths.append(f"{area_name}/{upload_id}/generations (symlink)")
            elif gens_dir.is_dir():
                if upload_id in corrupted_manifest_uploads:
                    protected_counts["published_generations"] += 1
                else:
                    published_job_id = published_job_by_upload.get(upload_id)
                    for gen_dir in gens_dir.iterdir():
                        if gen_dir.is_symlink():
                            suspicious_paths.append(
                                _relative_label(area_name, gen_dir, root) + " (symlink)"
                            )
                            continue
                        if not gen_dir.is_dir() or not _is_contained(gen_dir, root):
                            continue
                        gen_job_id = gen_dir.name
                        if gen_job_id == published_job_id or gen_job_id in active_jobs:
                            continue
                        try:
                            mtime = gen_dir.stat().st_mtime
                        except OSError:
                            continue
                        gen_dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
                        if gen_dt < gen_cutoff:
                            size_bytes, _ = _dir_size_and_count(gen_dir)
                            candidates.append(
                                {
                                    "artifact_type": "superseded_generation",
                                    "location": _relative_label(area_name, gen_dir, root),
                                    "size_bytes": size_bytes,
                                    "last_modified": _iso_from_mtime(mtime),
                                    "reason": "Superseded cleaning generation older than retention period.",
                                    "safe_to_delete": True,
                                    "_upload_id": upload_id,
                                    "_job_id": gen_job_id,
                                    "_area": area_name,
                                }
                            )

            # Orphaned staging dirs.
            staging_dir = upload_dir / "staging"
            if staging_dir.is_symlink():
                suspicious_paths.append(f"{area_name}/{upload_id}/staging (symlink)")
            elif staging_dir.is_dir():
                for st_dir in staging_dir.iterdir():
                    if st_dir.is_symlink():
                        suspicious_paths.append(
                            _relative_label(area_name, st_dir, root) + " (symlink)"
                        )
                        continue
                    if not st_dir.is_dir() or not _is_contained(st_dir, root):
                        continue
                    st_job_id = st_dir.name
                    if st_job_id in active_jobs:
                        protected_counts["active_upload_artifacts"] += 1
                        continue
                    try:
                        mtime = st_dir.stat().st_mtime
                    except OSError:
                        continue
                    st_dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
                    if st_dt < staging_cutoff:
                        size_bytes, _ = _dir_size_and_count(st_dir)
                        candidates.append(
                            {
                                "artifact_type": "orphaned_staging",
                                "location": _relative_label(area_name, st_dir, root),
                                "size_bytes": size_bytes,
                                "last_modified": _iso_from_mtime(mtime),
                                "reason": "Orphaned staging directory older than grace period.",
                                "safe_to_delete": True,
                                "_upload_id": upload_id,
                                "_job_id": st_job_id,
                                "_area": area_name,
                            }
                        )
                    else:
                        protected_counts["recent_staging"] += 1

    # 2. Abandoned temporary CSV exports.
    if config.TEMP_EXPORTS_DIR.is_dir():
        for entry in config.TEMP_EXPORTS_DIR.iterdir():
            if entry.is_symlink():
                suspicious_paths.append(f"tmp_exports/{entry.name} (symlink)")
                continue
            if not entry.is_file() or not _is_contained(entry, config.TEMP_EXPORTS_DIR):
                continue
            if is_temp_export_active(entry):
                protected_counts["active_temp_exports"] += 1
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            file_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            if file_dt < temp_cutoff:
                candidates.append(
                    {
                        "artifact_type": "abandoned_temp_export",
                        "location": _relative_label("tmp_exports", entry, config.TEMP_EXPORTS_DIR),
                        "size_bytes": st.st_size,
                        "last_modified": _iso_from_mtime(st.st_mtime),
                        "reason": "Abandoned temporary export file older than max age and not in use.",
                        "safe_to_delete": True,
                    }
                )
            else:
                protected_counts["active_temp_exports"] += 1

    # 3. Expired terminal jobs in SQLite.
    protected_job_ids = set(published_job_by_upload.values()) | set(latest_analysis_jobs.values())
    for row in terminal_jobs:
        job_id = row["job_id"]
        if job_id in protected_job_ids:
            protected_counts["protected_terminal_jobs"] += 1
            continue
        ts = _parse_iso(row.get("completed_at")) or _parse_iso(row.get("updated_at")) or _parse_iso(row.get("created_at"))
        if ts is None or ts >= job_cutoff:
            protected_counts["protected_terminal_jobs"] += 1
            continue
        candidates.append(
            {
                "artifact_type": "expired_terminal_job",
                "location": f"jobs.db/jobs/{job_id}",
                "size_bytes": 0,
                "last_modified": ts.isoformat(),
                "reason": "Terminal job record older than JOB_RETENTION_DAYS and not referenced by active workspace.",
                "safe_to_delete": True,
                "_job_id": job_id,
            }
        )

    return {
        "candidates": candidates,
        "protected_counts": protected_counts,
        "suspicious_paths": suspicious_paths,
    }


def _strip_internal_fields(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in candidates
    ]


def generate_cleanup_report(
    job_retention_days: int | None = None,
    generation_retention_days: int | None = None,
    orphaned_staging_hours: float | None = None,
    temp_export_max_age_minutes: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Generate a complete dry-run storage inspection and cleanup report."""
    scan = scan_storage()
    analysis = identify_cleanup_candidates(
        job_retention_days=job_retention_days,
        generation_retention_days=generation_retention_days,
        orphaned_staging_hours=orphaned_staging_hours,
        temp_export_max_age_minutes=temp_export_max_age_minutes,
        now=now,
    )
    candidates = analysis["candidates"]
    suspicious = sorted(set(scan["suspicious_paths"] + analysis["suspicious_paths"]))

    return {
        "dry_run": True,
        "generated_at": (now or _utc_now()).isoformat(),
        "total_files_scanned": scan["total_files"],
        "total_bytes_scanned": scan["total_bytes"],
        "areas": scan["areas"],
        "candidate_count": len(candidates),
        "total_candidate_bytes": sum(item["size_bytes"] for item in candidates),
        "protected": analysis["protected_counts"],
        "suspicious_paths": suspicious,
        "candidates": _strip_internal_fields(candidates),
    }


def cleanup_temporary_exports(
    execute: bool = False,
    max_age_minutes: float | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Inspect or remove abandoned temporary CSV export files not actively being served."""
    analysis = identify_cleanup_candidates(
        temp_export_max_age_minutes=max_age_minutes,
        now=now,
    )
    temp_candidates = [
        item for item in analysis["candidates"] if item["artifact_type"] == "abandoned_temp_export"
    ]
    deleted: list[str] = []
    errors: list[str] = []

    if execute:
        temp_root = config.TEMP_EXPORTS_DIR.resolve()
        for item in temp_candidates:
            rel = item["location"].split("/", 1)[1]
            target = (temp_root / rel).resolve()
            if not _is_contained(target, temp_root) or target.is_symlink():
                errors.append(f"Skipped unsafe path: {item['location']}")
                continue
            if is_temp_export_active(target):
                continue
            try:
                target.unlink(missing_ok=True)
                deleted.append(item["location"])
                logger.info("Deleted abandoned temporary export: %s", item["location"])
            except OSError as exc:
                errors.append(f"Failed deleting {item['location']}: {exc}")
                logger.warning("Failed deleting temporary export %s: %s", item["location"], exc)

    return {
        "dry_run": not execute,
        "candidate_count": len(temp_candidates),
        "deleted": deleted,
        "errors": errors,
        "candidates": _strip_internal_fields(temp_candidates),
    }


def execute_cleanup(
    dry_run: bool = True,
    job_retention_days: int | None = None,
    generation_retention_days: int | None = None,
    orphaned_staging_hours: float | None = None,
    temp_export_max_age_minutes: float | None = None,
    now: datetime | None = None,
    abort_on_suspicious: bool = False,
) -> dict[str, Any]:
    """Run retention cleanup (dry-run by default). Re-checks live state before every deletion."""
    report = generate_cleanup_report(
        job_retention_days=job_retention_days,
        generation_retention_days=generation_retention_days,
        orphaned_staging_hours=orphaned_staging_hours,
        temp_export_max_age_minutes=temp_export_max_age_minutes,
        now=now,
    )
    report["dry_run"] = dry_run
    report["deleted"] = []
    report["deleted_jobs"] = 0
    report["errors"] = []
    report["aborted"] = False

    if dry_run:
        return report

    if abort_on_suspicious and report["suspicious_paths"]:
        report["aborted"] = True
        report["errors"].append("Aborted cleanup due to suspicious or corrupted storage paths.")
        return report

    # Re-scan immediately before destructive actions to reduce race window.
    fresh = identify_cleanup_candidates(
        job_retention_days=job_retention_days,
        generation_retention_days=generation_retention_days,
        orphaned_staging_hours=orphaned_staging_hours,
        temp_export_max_age_minutes=temp_export_max_age_minutes,
        now=now,
    )
    active_uploads, active_jobs, _latest_an, _term = _load_job_index()
    area_roots = {
        "processed": config.PROCESSED_DIR,
        "reports": config.REPORTS_DIR,
        "tmp_exports": config.TEMP_EXPORTS_DIR,
    }
    job_ids_to_delete: list[str] = []

    for item in fresh["candidates"]:
        atype = item["artifact_type"]
        location = item["location"]

        if atype == "expired_terminal_job":
            job_id = item.get("_job_id")
            if job_id and job_id not in active_jobs:
                job_ids_to_delete.append(job_id)
            continue

        area_name, rel = location.split("/", 1)
        root = area_roots.get(area_name)
        if root is None:
            report["errors"].append(f"Unknown storage area: {location}")
            continue

        target = root / rel
        if target.is_symlink() or not _is_contained(target, root):
            report["errors"].append(f"Skipped unsafe path: {location}")
            continue

        if atype in ("superseded_generation", "orphaned_staging"):
            upload_id = item.get("_upload_id")
            job_id = item.get("_job_id")
            if upload_id in active_uploads or job_id in active_jobs:
                continue
            if atype == "superseded_generation":
                try:
                    manifest = read_cleaning_manifest(upload_id)
                except ValueError:
                    report["errors"].append(f"Skipped due to corrupted manifest: {location}")
                    continue
                if manifest is not None and manifest.get("job_id") == job_id:
                    continue
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                    report["deleted"].append(location)
                    logger.info("Deleted %s: %s", atype, location)
            except OSError as exc:
                report["errors"].append(f"Failed deleting {location}: {exc}")
                logger.warning("Failed deleting %s: %s", location, exc)
        elif atype == "abandoned_temp_export":
            if is_temp_export_active(target):
                continue
            try:
                target.unlink(missing_ok=True)
                report["deleted"].append(location)
                logger.info("Deleted abandoned temp export: %s", location)
            except OSError as exc:
                report["errors"].append(f"Failed deleting {location}: {exc}")
                logger.warning("Failed deleting %s: %s", location, exc)

    if job_ids_to_delete and config.JOBS_DB_PATH.is_file():
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                placeholders = ",".join("?" for _ in job_ids_to_delete)
                cursor = conn.execute(
                    f"""
                    DELETE FROM jobs
                    WHERE job_id IN ({placeholders})
                      AND status IN ('succeeded', 'failed');
                    """,
                    tuple(job_ids_to_delete),
                )
                report["deleted_jobs"] = cursor.rowcount or 0
                conn.execute("COMMIT;")
                if report["deleted_jobs"]:
                    logger.info("Deleted %d expired terminal job record(s).", report["deleted_jobs"])
            except Exception as exc:
                conn.execute("ROLLBACK;")
                report["errors"].append(f"Failed deleting expired job rows: {exc}")
                logger.exception("Failed deleting expired terminal job records.")

    return report


def expire_upload_artifacts(upload_id: str) -> dict[str, Any]:
    """Idempotently delete all storage files and SQLite job records for an expired upload."""
    validated_id = validate_upload_id(upload_id)
    deleted_areas: list[str] = []
    errors: list[str] = []

    for area_name, root in (
        ("uploads", config.UPLOAD_DIR),
        ("processed", config.PROCESSED_DIR),
        ("reports", config.REPORTS_DIR),
    ):
        target = root / validated_id
        if not target.exists():
            continue
        if target.is_symlink() or not _is_contained(target, root):
            errors.append(f"Skipped unsafe path: {area_name}/{validated_id}")
            continue
        try:
            shutil.rmtree(target)
            deleted_areas.append(f"{area_name}/{validated_id}")
            logger.info("Expired upload cleanup removed %s/%s", area_name, validated_id)
        except OSError as exc:
            errors.append(f"Failed deleting {area_name}/{validated_id}: {exc}")
            logger.warning("Failed removing %s/%s during expiry cleanup: %s", area_name, validated_id, exc)

    deleted_jobs = 0
    if config.JOBS_DB_PATH.is_file():
        with _connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                # Fail any active jobs first so they cannot publish stale state.
                conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed',
                        error_message = 'Upload expired and was removed.',
                        error_code = 410
                    WHERE upload_id = ? AND status IN ('queued', 'running');
                    """,
                    (validated_id,),
                )
                cursor = conn.execute(
                    "DELETE FROM jobs WHERE upload_id = ?;",
                    (validated_id,),
                )
                deleted_jobs = cursor.rowcount or 0
                conn.execute("COMMIT;")
            except Exception as exc:
                conn.execute("ROLLBACK;")
                errors.append(f"Failed removing SQLite jobs for {validated_id}: {exc}")
                logger.exception("Failed removing SQLite jobs for expired upload %s", validated_id)

    return {
        "upload_id": validated_id,
        "deleted_areas": deleted_areas,
        "deleted_jobs": deleted_jobs,
        "errors": errors,
    }


async def run_expiry_cleanup_cycle(now_utc: datetime | None = None) -> dict[str, Any]:
    """Query PostgreSQL for expired uncleaned uploads and remove all associated artifacts."""
    from sqlalchemy import select

    from backend.app.database.connection import SessionLocal
    from backend.app.database.models import UploadRecord

    now = now_utc or _utc_now()
    expired_ids: list[str] = []
    cleaned_ids: list[str] = []
    errors: list[str] = []

    async with SessionLocal() as db:
        stmt = select(UploadRecord).where(
            UploadRecord.expires_at <= now,
            UploadRecord.expired_cleaned_at.is_(None),
        )
        rows = (await db.execute(stmt)).scalars().all()
        for record in rows:
            uid = str(record.upload_id)
            expired_ids.append(uid)
            outcome = expire_upload_artifacts(uid)
            if outcome["errors"]:
                errors.extend(outcome["errors"])
            else:
                # Remove the upload-history DB record once all storage artifacts and SQLite jobs
                # are safely deleted; daily_upload_quotas remains completely untouched.
                await db.delete(record)
                cleaned_ids.append(uid)
        await db.commit()

    temp_res = cleanup_temporary_exports(execute=True, now=now)
    return {
        "checked_at": now.isoformat(),
        "expired_found": len(expired_ids),
        "cleaned": cleaned_ids,
        "temp_exports_deleted": len(temp_res["deleted"]),
        "errors": errors + temp_res["errors"],
    }


class ExpiryCleanupScheduler:
    """Periodic background thread executing 24-hour upload expiry cleanup."""

    def __init__(self, interval_seconds: float | None = None):
        import threading

        self._threading = threading
        self._interval = interval_seconds if interval_seconds is not None else config.CLEANUP_INTERVAL_SECONDS
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = self._threading.Thread(
            target=self._loop,
            name="dq-expiry-cleanup",
            daemon=True,
        )
        self._thread.start()
        logger.info("Started periodic expiry cleanup scheduler (interval=%.0fs).", self._interval)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
            logger.info("Stopped periodic expiry cleanup scheduler.")

    def _loop(self) -> None:
        import asyncio

        while not self._stop_event.wait(timeout=self._interval):
            try:
                result = asyncio.run(run_expiry_cleanup_cycle())
                if result["expired_found"] or result["temp_exports_deleted"]:
                    logger.info(
                        "Expiry cleanup cycle finished: expired=%d cleaned=%d temp_deleted=%d errors=%d",
                        result["expired_found"],
                        len(result["cleaned"]),
                        result["temp_exports_deleted"],
                        len(result["errors"]),
                    )
            except Exception:
                logger.exception("Error during periodic expiry cleanup cycle.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect and safely clean expired storage artifacts (dry-run by default)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Report cleanup candidates without deleting anything (default).",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help="Actually delete safe cleanup candidates after re-validation.",
    )
    parser.add_argument(
        "--abort-on-suspicious",
        action="store_true",
        help="Abort execution with exit code 2 if suspicious or corrupted paths are detected.",
    )
    args = parser.parse_args(argv)

    try:
        result = execute_cleanup(
            dry_run=not args.execute,
            abort_on_suspicious=args.abort_on_suspicious,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if result.get("aborted"):
            return 2
        if result.get("errors"):
            return 1
        return 0
    except Exception as exc:
        logger.exception("Retention cleanup command failed.")
        print(f"Retention cleanup failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
