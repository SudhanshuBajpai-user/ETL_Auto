import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.app.core import config
from backend.app.services.file_services import validate_upload_id

logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1


def get_cleaning_manifest_path(upload_id: str) -> Path:
    validated_id = validate_upload_id(upload_id)
    return config.REPORTS_DIR.resolve() / validated_id / "cleaning_manifest.json"


def resolve_storage_path(
    rel_path: str | None,
    root_dir: Path,
    expected_prefix: str,
) -> Path | None:
    """Safely resolve a relative storage path strictly inside root_dir."""
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None

    normalized = rel_path.replace("\\", "/").lstrip("/")
    prefix = f"{expected_prefix.rstrip('/')}/"
    if normalized.startswith(prefix):
        normalized = normalized[len(prefix):]

    resolved_root = root_dir.resolve()
    target = (resolved_root / normalized).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError:
        return None
    return target


def read_cleaning_manifest(upload_id: str) -> dict[str, Any] | None:
    """Read and validate the published cleaning_manifest.json for an upload.

    Returns None when no manifest has been published yet (legacy compatibility).
    Raises ValueError if the manifest exists but is corrupted or references invalid paths.
    """
    manifest_path = get_cleaning_manifest_path(upload_id)
    if not manifest_path.is_file():
        return None

    try:
        with manifest_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read cleaning manifest for upload_id=%s", upload_id)
        raise ValueError("Corrupted or unreadable cleaning manifest.") from exc

    if not isinstance(data, dict):
        raise ValueError("Invalid cleaning manifest structure.")

    if data.get("upload_id") != upload_id:
        raise ValueError("Cleaning manifest upload_id mismatch.")

    job_id = data.get("job_id")
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("Cleaning manifest is missing job_id.")

    cleaned_target = resolve_storage_path(
        data.get("cleaned_path"),
        config.PROCESSED_DIR,
        "processed",
    )
    if cleaned_target is None or not cleaned_target.is_file():
        raise ValueError("Cleaning manifest references a missing or invalid cleaned dataset.")

    metadata_target = resolve_storage_path(
        data.get("cleaning_metadata_path"),
        config.REPORTS_DIR,
        "reports",
    )
    if metadata_target is None or not metadata_target.is_file():
        raise ValueError("Cleaning manifest references missing or invalid cleaning metadata.")

    comparison_rel = data.get("comparison_path")
    if comparison_rel is not None:
        comparison_target = resolve_storage_path(
            comparison_rel,
            config.REPORTS_DIR,
            "reports",
        )
        if comparison_target is None or not comparison_target.is_file():
            raise ValueError("Cleaning manifest references a missing or invalid comparison report.")

    return data


def publish_cleaning_manifest(
    upload_id: str,
    job_id: str,
    cleaned_rel_path: str,
    metadata_rel_path: str,
    comparison_rel_path: str | None = None,
) -> Path:
    """Atomically commit a complete cleaning generation via a single manifest rename."""
    report_dir = config.REPORTS_DIR.resolve() / upload_id
    manifest_path = report_dir / "cleaning_manifest.json"
    temp_path = report_dir / ".cleaning_manifest.part"

    payload = {
        "version": MANIFEST_VERSION,
        "upload_id": upload_id,
        "job_id": job_id,
        "published_at": datetime.now(timezone.utc).isoformat(),
        "cleaned_path": cleaned_rel_path,
        "cleaning_metadata_path": metadata_rel_path,
        "comparison_path": comparison_rel_path,
    }

    report_dir.mkdir(parents=True, exist_ok=True)
    try:
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False, allow_nan=False)
        temp_path.replace(manifest_path)
    except Exception:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise

    return manifest_path
