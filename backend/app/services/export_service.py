import csv
import json
import logging
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

from backend.app.core import config
from backend.app.serializers.json_serializer import to_json_compatible
from backend.app.services.analysis_service import (
    get_analysis_report_path,
    get_figures_dir,
    reconstruct_quality_report,
    validate_figure_id,
)
from backend.app.services.cleaning_manifest import (
    read_cleaning_manifest,
    resolve_storage_path,
)
from backend.app.services.csv_sanitizer import sanitize_csv_cell
from backend.app.services.file_services import (
    UploadError,
    get_upload_source_path,
    validate_upload_id,
)

logger = logging.getLogger(__name__)

_ACTIVE_TEMP_EXPORTS_LOCK = threading.Lock()
_ACTIVE_TEMP_EXPORTS: set[Path] = set()


def is_temp_export_active(path: Path) -> bool:
    """Return True if a temporary export file is currently registered as active."""
    resolved = Path(path).resolve()
    with _ACTIVE_TEMP_EXPORTS_LOCK:
        return resolved in _ACTIVE_TEMP_EXPORTS

_MEDIA_TYPES = {
    ".csv": "text/csv",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".json": "application/json",
}

_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9._-]+")


class ExportError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def sanitize_download_stem(filename: str | None) -> str:
    """Produce a safe filename stem with no path separators, quotes, or CR/LF."""
    raw = (filename or "dataset").replace("\\", "/").rsplit("/", 1)[-1]
    stem = Path(raw).stem
    # Remove any control chars and unsafe characters to prevent header injection.
    stem = _SAFE_STEM_RE.sub("_", stem).strip("._-")
    if not stem:
        return "dataset"
    return stem[:120]


def _resolve_upload_and_metadata(upload_id: str) -> tuple[str, Path, dict[str, Any]]:
    try:
        validated_id = validate_upload_id(upload_id)
        source_path, upload_metadata = get_upload_source_path(validated_id)
    except UploadError as exc:
        raise ExportError(exc.message, exc.status_code) from exc
    return validated_id, source_path, upload_metadata


def _load_saved_analysis(upload_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    validated_id, source_path, upload_metadata = _resolve_upload_and_metadata(upload_id)
    report_path = get_analysis_report_path(validated_id)

    if not report_path.is_file():
        raise ExportError(
            f"No analysis report found for upload '{validated_id}'. Run analysis before exporting.",
            404,
        )

    try:
        with report_path.open("r", encoding="utf-8") as handle:
            analysis = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read analysis report for upload_id=%s", validated_id)
        raise ExportError("Corrupted or unreadable analysis report.", 500) from exc

    if not isinstance(analysis, dict):
        raise ExportError("Invalid stored analysis report structure.", 500)

    dataset_info = analysis.get("dataset")
    if not isinstance(dataset_info, dict):
        dataset_info = {}
    else:
        dataset_info = dict(dataset_info)

    original_filename = upload_metadata.get("original_filename") or source_path.name
    dataset_info["filename"] = original_filename

    return validated_id, dataset_info, analysis


def _serialize_report_json(payload: dict[str, Any], upload_id: str) -> bytes:
    try:
        compatible = to_json_compatible(payload)
        text = json.dumps(
            compatible,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )
        return text.encode("utf-8")
    except (TypeError, ValueError) as exc:
        logger.exception("Failed to serialize export JSON for upload_id=%s", upload_id)
        raise ExportError("Failed to serialize report to strict JSON.", 500) from exc


def get_cleaned_export(upload_id: str) -> tuple[Path, str, str]:
    """Locate the cleaned dataset file and return (path, media_type, download_filename)."""
    validated_id, source_path, upload_metadata = _resolve_upload_and_metadata(upload_id)

    extension = (upload_metadata.get("extension") or source_path.suffix).lower()
    if extension not in _MEDIA_TYPES:
        raise ExportError(f"Unsupported dataset format: '{extension}'.", 400)

    # Prefer the atomically published cleaning manifest so staged or interrupted
    # artifacts are never served through exports.
    try:
        manifest = read_cleaning_manifest(validated_id)
    except ValueError as exc:
        raise ExportError(str(exc), 500) from exc

    if manifest is not None:
        cleaned_path = resolve_storage_path(
            manifest.get("cleaned_path"),
            config.PROCESSED_DIR,
            "processed",
        )
        if cleaned_path is None or not cleaned_path.is_file():
            raise ExportError("Published cleaned dataset could not be located.", 500)
    else:
        processed_root = config.PROCESSED_DIR.resolve()
        processed_dir = (processed_root / validated_id).resolve()
        if processed_dir.parent != processed_root:
            raise ExportError("Invalid processed file path.", 400)

        cleaned_path = (processed_dir / f"cleaned{extension}").resolve()
        if cleaned_path.parent != processed_dir:
            raise ExportError("Invalid cleaned file path.", 400)

        if not cleaned_path.is_file():
            raise ExportError(
                f"No cleaned dataset found for upload '{validated_id}'. Run cleaning before downloading.",
                404,
            )

    original_filename = upload_metadata.get("original_filename") or source_path.name
    stem = sanitize_download_stem(original_filename)
    download_filename = f"cleaned_{stem}{extension}"
    media_type = _MEDIA_TYPES[extension]

    logger.info("Serving cleaned export upload_id=%s filename=%s", validated_id, download_filename)
    return cleaned_path, media_type, download_filename


def create_sanitized_csv_export(source_csv_path: Path) -> Path:
    """Stream source_csv_path into a unique temporary CSV with formula-injection neutralization.

    Never modifies the committed source CSV file.
    """
    temp_root = config.TEMP_EXPORTS_DIR.resolve()
    temp_root.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            newline="",
            encoding="utf-8-sig",
            prefix="csv_export_",
            suffix=".csv",
            dir=str(temp_root),
            delete=False,
        ) as dst_handle:
            temp_path = Path(dst_handle.name).resolve()
            writer = csv.writer(dst_handle)
            with source_csv_path.open("r", newline="", encoding="utf-8-sig") as src_handle:
                reader = csv.reader(src_handle)
                for row in reader:
                    writer.writerow([sanitize_csv_cell(cell) for cell in row])
        with _ACTIVE_TEMP_EXPORTS_LOCK:
            _ACTIVE_TEMP_EXPORTS.add(temp_path)
        return temp_path
    except OSError as exc:
        if temp_path is not None:
            with _ACTIVE_TEMP_EXPORTS_LOCK:
                _ACTIVE_TEMP_EXPORTS.discard(temp_path)
            temp_path.unlink(missing_ok=True)
        logger.exception("Failed to create sanitized CSV export")
        raise ExportError("Unable to prepare CSV download.", 500) from exc


def cleanup_temp_export(temp_path: Path) -> None:
    """Safely remove a temporary export file strictly inside config.TEMP_EXPORTS_DIR."""
    try:
        temp_root = config.TEMP_EXPORTS_DIR.resolve()
        resolved = Path(temp_path).resolve()
        resolved.relative_to(temp_root)
        resolved.unlink(missing_ok=True)
    except (ValueError, OSError):
        logger.warning("Skipped cleanup for temporary export file.")
    finally:
        try:
            resolved = Path(temp_path).resolve()
        except OSError:
            resolved = Path(temp_path)
        with _ACTIVE_TEMP_EXPORTS_LOCK:
            _ACTIVE_TEMP_EXPORTS.discard(resolved)


def export_quality_report(upload_id: str) -> tuple[bytes, str]:
    """Build a downloadable JSON quality report from the saved analysis.json."""
    validated_id, dataset_info, analysis = _load_saved_analysis(upload_id)

    raw_qr = analysis.get("quality_report")
    if not isinstance(raw_qr, dict):
        raise ExportError("Stored analysis report is missing a valid quality_report section.", 500)

    quality_report = reconstruct_quality_report(analysis)

    payload = {
        "upload_id": validated_id,
        "dataset": dataset_info,
        "quality_report": quality_report,
    }

    content = _serialize_report_json(payload, validated_id)
    stem = sanitize_download_stem(dataset_info.get("filename"))
    download_filename = f"{stem}_quality_report.json"

    logger.info("Serving quality report export upload_id=%s filename=%s", validated_id, download_filename)
    return content, download_filename


def export_eda_report(upload_id: str) -> tuple[bytes, str]:
    """Build a downloadable JSON EDA report from saved analysis.json and figure files."""
    validated_id, dataset_info, analysis = _load_saved_analysis(upload_id)

    raw_eda = analysis.get("eda")
    if not isinstance(raw_eda, dict):
        raise ExportError("Stored analysis report is missing a valid eda section.", 500)

    eda = dict(raw_eda)
    embedded_figures = eda.get("figures")
    figures: dict[str, Any] = (
        dict(embedded_figures) if isinstance(embedded_figures, dict) else {}
    )

    # Load separately persisted figures when present (canonical format).
    figure_ids = eda.get("figure_ids")
    if isinstance(figure_ids, list) and figure_ids:
        figures_dir = get_figures_dir(validated_id).resolve()
        for raw_id in figure_ids:
            try:
                safe_id = validate_figure_id(str(raw_id))
            except Exception:
                continue
            fig_path = (figures_dir / f"{safe_id}.json").resolve()
            if fig_path.parent == figures_dir and fig_path.is_file():
                try:
                    figures[safe_id] = json.loads(fig_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    logger.exception("Failed to load figure %s for EDA export upload_id=%s", safe_id, validated_id)
                    raise ExportError("Corrupted visualization figure file.", 500) from exc

    eda["figures"] = figures

    payload = {
        "upload_id": validated_id,
        "dataset": dataset_info,
        "eda": eda,
    }

    content = _serialize_report_json(payload, validated_id)
    stem = sanitize_download_stem(dataset_info.get("filename"))
    download_filename = f"{stem}_eda_report.json"

    logger.info("Serving EDA report export upload_id=%s filename=%s", validated_id, download_filename)
    return content, download_filename
