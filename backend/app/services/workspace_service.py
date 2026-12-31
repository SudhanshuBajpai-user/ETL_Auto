import json
import logging
from pathlib import Path
from typing import Any

from backend.app.core import config
from backend.app.services.analysis_service import get_analysis_report_path
from backend.app.services.cleaning_manifest import (
    read_cleaning_manifest,
    resolve_storage_path,
)
from backend.app.services.file_services import (
    UploadError,
    get_upload_source_path,
    get_xlsx_sheets,
    validate_upload_id,
)
from backend.app.services.job_store import (
    is_job_result_available,
    list_jobs_for_upload,
)

logger = logging.getLogger(__name__)


class WorkspaceError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _format_job_summary(job: dict[str, Any] | None) -> dict[str, Any] | None:
    if job is None:
        return None
    return {
        "job_id": job["job_id"],
        "upload_id": job["upload_id"],
        "job_type": job["job_type"],
        "status": job["status"],
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "completed_at": job["completed_at"],
        "updated_at": job["updated_at"],
        "error_message": job["error_message"],
        "error_code": job["error_code"],
        "result_available": is_job_result_available(job),
    }


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _build_cleaning_summary(metadata: dict[str, Any] | None, upload_id: str) -> dict[str, Any] | None:
    if not isinstance(metadata, dict):
        return None
    return {
        "job_id": metadata.get("job_id"),
        "upload_id": upload_id,
        "original_filename": metadata.get("original_filename"),
        "cleaned_filename": metadata.get("cleaned_filename"),
        "original_records": metadata.get("original_records"),
        "cleaned_records": metadata.get("cleaned_records"),
        "approved_recommendation_ids": metadata.get("approved_recommendation_ids", []),
        "applied_transformations": metadata.get("applied_transformations", []),
        "transformation_log": metadata.get("transformation_log", []),
        "comparison_status": metadata.get("comparison_status", "not_run"),
        "comparison_error": metadata.get("comparison_error"),
        "cleaned_at": metadata.get("cleaned_at"),
    }


def get_workspace_state(upload_id: str) -> dict[str, Any]:
    """Return authoritative saved workspace state for an upload without executing new work."""
    try:
        validated_id = validate_upload_id(upload_id)
        source_path, upload_metadata = get_upload_source_path(validated_id)
    except UploadError as exc:
        raise WorkspaceError(exc.message, exc.status_code) from exc

    extension = (upload_metadata.get("extension") or source_path.suffix).lower()
    file_type = extension.lstrip(".")
    original_filename = upload_metadata.get("original_filename") or source_path.name

    # Discover Excel worksheets without loading cell data.
    available_sheets: list[str] = []
    active_sheet: str | None = None
    if extension == ".xlsx":
        try:
            sheet_info = get_xlsx_sheets(validated_id)
            available_sheets = list(sheet_info.get("sheets") or [])
            active_sheet = sheet_info.get("active_sheet")
        except UploadError:
            available_sheets = []
            active_sheet = None

    jobs = list_jobs_for_upload(validated_id, limit=50)
    latest_analysis_job = next((j for j in jobs if j["job_type"] == "analysis"), None)
    latest_cleaning_job = next((j for j in jobs if j["job_type"] == "cleaning"), None)
    active_job = next((j for j in jobs if j["status"] in ("queued", "running")), None)

    # Determine current vs stale analysis strictly using job records + report presence.
    analysis_path = get_analysis_report_path(validated_id)
    analysis_dict = _read_json_dict(analysis_path)
    report_exists = analysis_dict is not None

    if latest_analysis_job is not None:
        job_status = latest_analysis_job["status"]
        if job_status == "succeeded" and report_exists:
            analysis_status = "current"
            has_current_analysis = True
            has_stale_analysis = False
        elif job_status == "failed" and report_exists:
            analysis_status = "stale"
            has_current_analysis = False
            has_stale_analysis = True
        elif job_status in ("queued", "running") and report_exists:
            analysis_status = job_status
            has_current_analysis = False
            has_stale_analysis = True
        else:
            analysis_status = job_status
            has_current_analysis = False
            has_stale_analysis = False
    elif report_exists:
        # Legacy upload analyzed before job tracking existed.
        analysis_status = "current"
        has_current_analysis = True
        has_stale_analysis = False
    else:
        analysis_status = "none"
        has_current_analysis = False
        has_stale_analysis = False

    selected_sheet: str | None = None
    if extension == ".xlsx":
        analyzed_sheet = analysis_dict.get("sheet_name") if analysis_dict else None
        if analyzed_sheet and (not available_sheets or analyzed_sheet in available_sheets):
            selected_sheet = analyzed_sheet
        else:
            selected_sheet = active_sheet

    # Determine published cleaning generation strictly via cleaning_manifest.json (with legacy fallback).
    cleaning_available = False
    has_comparison = False
    published_cleaning_job_id: str | None = None
    cleaning_source = "none"
    cleaning_error: str | None = None
    cleaning_summary: dict[str, Any] | None = None

    try:
        manifest = read_cleaning_manifest(validated_id)
    except ValueError as exc:
        manifest = None
        cleaning_source = "invalid_manifest"
        cleaning_error = str(exc)

    if cleaning_source != "invalid_manifest":
        if manifest is not None:
            meta_path = resolve_storage_path(
                manifest.get("cleaning_metadata_path"),
                config.REPORTS_DIR,
                "reports",
            )
            cleaned_path = resolve_storage_path(
                manifest.get("cleaned_path"),
                config.PROCESSED_DIR,
                "processed",
            )
            if meta_path is not None and meta_path.is_file() and cleaned_path is not None and cleaned_path.is_file():
                meta = _read_json_dict(meta_path)
                cleaning_available = True
                published_cleaning_job_id = manifest.get("job_id")
                cleaning_source = "manifest"
                has_comparison = bool(manifest.get("comparison_path"))
                cleaning_summary = _build_cleaning_summary(meta, validated_id)
            else:
                cleaning_source = "invalid_manifest"
                cleaning_error = "Published cleaning manifest references missing files."
        else:
            # Legacy synchronous cleaning fallback (no manifest yet).
            processed_root = config.PROCESSED_DIR.resolve()
            legacy_cleaned = (processed_root / validated_id / f"cleaned{extension}").resolve()
            if legacy_cleaned.parent == (processed_root / validated_id).resolve() and legacy_cleaned.is_file():
                reports_root = config.REPORTS_DIR.resolve()
                legacy_meta = _read_json_dict(reports_root / validated_id / "cleaning.json")
                legacy_comp = reports_root / validated_id / "cleaning_comparison.json"
                cleaning_available = True
                cleaning_source = "legacy"
                has_comparison = legacy_comp.is_file()
                published_cleaning_job_id = (
                    legacy_meta.get("job_id") if isinstance(legacy_meta, dict) else None
                )
                cleaning_summary = _build_cleaning_summary(legacy_meta, validated_id)

    return {
        "upload": {
            "upload_id": validated_id,
            "filename": original_filename,
            "file_type": file_type,
            "size_bytes": upload_metadata.get("size_bytes"),
            "status": upload_metadata.get("status", "uploaded"),
            "uploaded_at": upload_metadata.get("uploaded_at"),
        },
        "sheets": {
            "available_sheets": available_sheets,
            "active_sheet": active_sheet,
            "selected_sheet": selected_sheet,
            "has_multiple_sheets": len(available_sheets) > 1,
        },
        "active_job": _format_job_summary(active_job),
        "analysis": {
            "status": analysis_status,
            "has_current": has_current_analysis,
            "has_stale": has_stale_analysis,
            "latest_job": _format_job_summary(latest_analysis_job),
        },
        "cleaning": {
            "available": cleaning_available,
            "source": cleaning_source,
            "published_job_id": published_cleaning_job_id,
            "has_comparison": has_comparison,
            "error": cleaning_error,
            "summary": cleaning_summary,
            "latest_job": _format_job_summary(latest_cleaning_job),
        },
    }
