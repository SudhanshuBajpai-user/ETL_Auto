import json
import logging
import re
import shutil
import tempfile
import zipfile
from itertools import islice
from pathlib import Path
from typing import Any

from backend.app.core import config
from backend.app.core.engine_path import ensure_engine_path
from backend.app.schemas.dataset import ColumnSchemaOverride, EDAConfig, OutlierConfig
from backend.app.serializers.json_serializer import to_json_compatible
from backend.app.services.file_services import (
    UploadError,
    get_upload_source_path,
    get_xlsx_sheets,
    validate_upload_id,
)

ensure_engine_path()
from engine.ingestion import read_rows  # noqa: E402
from engine.schema import infer_schema  # noqa: E402
from pipeline.analyzer import DataAnalyzer  # noqa: E402

logger = logging.getLogger(__name__)

MAX_INVALID_RECORDS_PREVIEW = 20
DEFAULT_BATCH_SIZE = 1000
NUMERIC_TYPES = {"integer", "float"}
_SAFE_FIGURE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class AnalysisError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def validate_figure_id(figure_id: str) -> str:
    if not isinstance(figure_id, str) or not _SAFE_FIGURE_ID_RE.match(figure_id):
        raise AnalysisError("Invalid figure ID format.", 400)
    return figure_id


def get_figures_dir(upload_id: str) -> Path:
    validated_id = validate_upload_id(upload_id)
    return config.REPORTS_DIR.resolve() / validated_id / "figures"


def reconstruct_quality_report(analysis: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the full quality_report from canonical top-level fields.

    Supports both new canonical analysis.json (where profiling & recommendations
    are stored once at the top level) and legacy reports where they were duplicated.
    """
    raw_qr = analysis.get("quality_report")
    qr = dict(raw_qr) if isinstance(raw_qr, dict) else {}

    if "profiling" not in qr or qr["profiling"] is None:
        qr["profiling"] = analysis.get("profiling", {})
    if "recommendations" not in qr or qr["recommendations"] is None:
        qr["recommendations"] = analysis.get("recommendations", [])
    if "transformation_log" not in qr:
        qr["transformation_log"] = []

    return qr


def _persist_figures(upload_id: str, serialized_figures: dict[str, Any]) -> list[str]:
    """Persist each serialized Plotly figure separately under reports/{upload_id}/figures/."""
    report_dir = config.REPORTS_DIR.resolve() / upload_id
    figures_dir = report_dir / "figures"
    figure_ids: list[str] = []

    try:
        figures_dir.mkdir(parents=True, exist_ok=True)

        for fig_id, fig_payload in serialized_figures.items():
            safe_id = validate_figure_id(str(fig_id))
            fig_text = json.dumps(
                fig_payload,
                ensure_ascii=False,
                allow_nan=False,
            )
            temp_path = figures_dir / f".{safe_id}.part"
            target_path = figures_dir / f"{safe_id}.json"
            temp_path.write_text(fig_text, encoding="utf-8")
            temp_path.replace(target_path)
            figure_ids.append(safe_id)

        # Clean up stale figures from any previous analysis run for this upload.
        keep_names = {f"{fid}.json" for fid in figure_ids}
        for existing in figures_dir.glob("*.json"):
            if existing.name not in keep_names:
                existing.unlink(missing_ok=True)
    except AnalysisError:
        raise
    except (TypeError, ValueError) as exc:
        logger.exception("Failed to serialize Plotly figures for upload_id=%s", upload_id)
        raise AnalysisError("Failed to serialize visualization figures.", 500) from exc
    except OSError as exc:
        logger.exception("Failed to persist Plotly figures for upload_id=%s", upload_id)
        raise AnalysisError("Unable to persist visualization figures.", 500) from exc

    return figure_ids


def get_saved_figure(upload_id: str, figure_id: str) -> dict[str, Any]:
    """Retrieve a single serialized Plotly figure belonging to the given upload."""
    try:
        validated_id = validate_upload_id(upload_id)
        get_upload_source_path(validated_id)
    except UploadError as exc:
        raise AnalysisError(exc.message, exc.status_code) from exc

    safe_fig_id = validate_figure_id(figure_id)

    report_path = get_analysis_report_path(validated_id)
    if not report_path.is_file():
        raise AnalysisError(f"No analysis report found for upload '{validated_id}'.", 404)

    try:
        analysis = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read analysis report for upload_id=%s", validated_id)
        raise AnalysisError("Corrupted or unreadable analysis report.", 500) from exc

    eda = analysis.get("eda", {}) if isinstance(analysis, dict) else {}

    # Check separate figure file first (new canonical format)
    figures_dir = get_figures_dir(validated_id).resolve()
    fig_path = (figures_dir / f"{safe_fig_id}.json").resolve()
    if fig_path.parent != figures_dir:
        raise AnalysisError("Invalid figure path.", 400)

    if fig_path.is_file():
        try:
            payload = json.loads(fig_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.exception("Failed to read figure %s for upload_id=%s", safe_fig_id, validated_id)
            raise AnalysisError("Corrupted visualization figure file.", 500) from exc
        return {
            "upload_id": validated_id,
            "figure_id": safe_fig_id,
            "figure": payload,
        }

    # Backward compatibility: fall back to embedded figure inside legacy analysis.json
    embedded_figures = eda.get("figures")
    if isinstance(embedded_figures, dict) and safe_fig_id in embedded_figures:
        return {
            "upload_id": validated_id,
            "figure_id": safe_fig_id,
            "figure": to_json_compatible(embedded_figures[safe_fig_id]),
        }

    raise AnalysisError(
        f"Figure '{safe_fig_id}' was not found for upload '{validated_id}'.",
        404,
    )


def _resolve_duplicate_keys(
    dataset_columns: list[str],
    requested_keys: list[str] | None,
) -> tuple[list[str], str]:
    if requested_keys is None:
        return list(dataset_columns), "exact"

    column_set = set(dataset_columns)
    missing = [key for key in requested_keys if key not in column_set]
    if missing:
        raise AnalysisError(
            f"Unknown duplicate key column(s): {', '.join(missing)}.",
            400,
        )
    return list(requested_keys), "selected_keys"


def _resolve_schema_overrides(
    dataset_columns: list[str],
    inferred: dict[str, str],
    schema_overrides: dict[str, ColumnSchemaOverride] | None,
) -> dict[str, dict[str, Any]]:
    if not schema_overrides:
        return {}

    column_set = set(dataset_columns)
    unknown = [col for col in schema_overrides if col not in column_set]
    if unknown:
        raise AnalysisError(
            f"Unknown column(s) in schema_overrides: {', '.join(unknown)}.",
            400,
        )

    custom_columns: dict[str, dict[str, Any]] = {}
    for col, override in schema_overrides.items():
        effective_type = override.type or inferred.get(col, "unknown")
        has_bounds = override.min is not None or override.max is not None

        if has_bounds and effective_type not in NUMERIC_TYPES:
            raise AnalysisError(
                f"min and max constraints are not supported for column '{col}' "
                f"with type '{effective_type}'.",
                400,
            )

        rules: dict[str, Any] = {}
        if override.type is not None:
            rules["type"] = override.type
        if override.required is not None:
            rules["required"] = override.required
        if override.min is not None:
            rules["min"] = override.min
        if override.max is not None:
            rules["max"] = override.max

        if rules:
            custom_columns[col] = rules

    return custom_columns


def _persist_analysis_report(upload_id: str, serialized_payload: dict[str, Any]) -> Path:
    """Persist canonical analysis output atomically under reports/{upload_id}/analysis.json."""
    report_dir = config.REPORTS_DIR.resolve() / upload_id
    report_path = report_dir / "analysis.json"
    temp_path = report_dir / ".analysis.part"

    try:
        json_text = json.dumps(
            serialized_payload,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )
        report_dir.mkdir(parents=True, exist_ok=True)
        with temp_path.open("w", encoding="utf-8") as handle:
            handle.write(json_text)
        temp_path.replace(report_path)
    except (TypeError, ValueError) as exc:
        logger.exception("Strict JSON serialization failed for upload_id=%s", upload_id)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise AnalysisError("Failed to serialize analysis report to strict JSON.", 500) from exc
    except OSError as exc:
        logger.exception("Failed to write analysis report for upload_id=%s", upload_id)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise AnalysisError("Unable to persist analysis report.", 500) from exc

    return report_path


def get_analysis_report_path(upload_id: str) -> Path:
    validated_id = validate_upload_id(upload_id)
    return config.REPORTS_DIR.resolve() / validated_id / "analysis.json"


def get_saved_analysis(upload_id: str) -> dict[str, Any]:
    """Load the saved canonical analysis report and reconstruct full AnalysisResponse."""
    try:
        validated_id = validate_upload_id(upload_id)
        get_upload_source_path(validated_id)
    except UploadError as exc:
        raise AnalysisError(exc.message, exc.status_code) from exc

    report_path = get_analysis_report_path(validated_id)
    if not report_path.is_file():
        raise AnalysisError(
            f"No completed analysis found for upload '{validated_id}'.",
            404,
        )

    try:
        analysis = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read analysis report for upload_id=%s", validated_id)
        raise AnalysisError("Corrupted or unreadable analysis report.", 500) from exc

    if not isinstance(analysis, dict):
        raise AnalysisError("Invalid stored analysis report structure.", 500)

    response = dict(analysis)
    response["upload_id"] = validated_id
    raw_overrides = response.get("schema_overrides")
    response["schema_overrides"] = dict(raw_overrides) if isinstance(raw_overrides, dict) else {}
    response["quality_report"] = reconstruct_quality_report(analysis)

    # Ensure eda always contains figure_ids list (legacy report compatibility)
    eda = dict(response.get("eda") or {})
    if "figure_ids" not in eda:
        embedded = eda.get("figures")
        eda["figure_ids"] = list(embedded.keys()) if isinstance(embedded, dict) else []
    if "figures" not in eda:
        eda["figures"] = {}
    eda["figures"] = {}
    response["eda"] = eda

    return response


def analyze_upload(
    upload_id: str,
    sheet_name: str | None = None,
    duplicate_keys: list[str] | None = None,
    schema_overrides: dict[str, ColumnSchemaOverride] | None = None,
    outlier_config: OutlierConfig | None = None,
    eda_config: EDAConfig | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Run the existing DataAnalyzer against an uploaded dataset and persist canonical results."""
    try:
        validated_id = validate_upload_id(upload_id)
        source_path, metadata = get_upload_source_path(validated_id)
    except UploadError as exc:
        raise AnalysisError(exc.message, exc.status_code) from exc

    original_filename = metadata.get("original_filename") or source_path.name
    extension = (metadata.get("extension") or source_path.suffix).lower()

    resolved_sheet_name = sheet_name
    if extension == ".xlsx":
        try:
            sheet_info = get_xlsx_sheets(validated_id)
        except UploadError as exc:
            raise AnalysisError(exc.message, exc.status_code) from exc

        if resolved_sheet_name is None:
            resolved_sheet_name = sheet_info["active_sheet"]
        elif resolved_sheet_name not in sheet_info["sheets"]:
            raise AnalysisError(
                f"Worksheet '{resolved_sheet_name}' was not found in the workbook.",
                400,
            )

    # Single-pass load of source dataset (reused for columns, schema inference, and DataAnalyzer)
    try:
        rows = list(read_rows(source_path, sheet_name=resolved_sheet_name))
        if not rows:
            raise AnalysisError("Dataset is empty.", 400)
        dataset_columns = list(rows[0].keys())
        inferred = infer_schema(iter(rows))
    except AnalysisError:
        raise
    except FileNotFoundError as exc:
        raise AnalysisError("Dataset file not found.", 404) from exc
    except json.JSONDecodeError as exc:
        raise AnalysisError(f"Malformed JSON file: {exc.msg}.", 400) from exc
    except zipfile.BadZipFile as exc:
        raise AnalysisError("The file is not a valid XLSX workbook.", 400) from exc
    except UnicodeDecodeError as exc:
        raise AnalysisError("File encoding is not valid UTF-8.", 400) from exc
    except ValueError as exc:
        raise AnalysisError(str(exc), 400) from exc
    except Exception as exc:
        logger.exception("Unexpected error reading dataset for upload_id=%s", validated_id)
        raise AnalysisError("Unable to read the uploaded dataset.", 500) from exc

    effective_keys, duplicate_mode = _resolve_duplicate_keys(
        dataset_columns=dataset_columns,
        requested_keys=duplicate_keys,
    )

    custom_columns = _resolve_schema_overrides(
        dataset_columns=dataset_columns,
        inferred=inferred,
        schema_overrides=schema_overrides,
    )

    effective_outlier_cfg = outlier_config or OutlierConfig()
    effective_outlier_dict = {
        "iqr_multiplier": effective_outlier_cfg.iqr_multiplier,
        "zscore_threshold": effective_outlier_cfg.zscore_threshold,
        "modified_zscore_threshold": effective_outlier_cfg.modified_zscore_threshold,
    }

    effective_eda_cfg = eda_config or EDAConfig()
    if (
        effective_eda_cfg.scatter_color_column is not None
        and effective_eda_cfg.scatter_color_column not in dataset_columns
    ):
        raise AnalysisError(
            f"Unknown scatter color column: '{effective_eda_cfg.scatter_color_column}'.",
            400,
        )

    effective_eda_dict = {
        "enabled_charts": list(effective_eda_cfg.enabled_charts),
        "histogram_bins": effective_eda_cfg.histogram_bins,
        "bar_top_n": effective_eda_cfg.bar_top_n,
        "pie_top_n": effective_eda_cfg.pie_top_n,
        "scatter_color_column": effective_eda_cfg.scatter_color_column,
        "correlation_method": effective_eda_cfg.correlation_method,
    }

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_config_path = Path(temp_dir) / "analysis_config.json"
            temp_config_path.write_text(
                json.dumps(
                    {
                        "columns": custom_columns,
                        "duplicate_keys": effective_keys,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            analyzer = DataAnalyzer(
                config_path=str(temp_config_path),
                batch_size=batch_size,
                iqr_multiplier=effective_outlier_cfg.iqr_multiplier,
                zscore_threshold=effective_outlier_cfg.zscore_threshold,
                modified_zscore_threshold=effective_outlier_cfg.modified_zscore_threshold,
                eda_config=effective_eda_dict,
            )
            raw_result = analyzer.analyze(
                file_path=source_path,
                sheet_name=resolved_sheet_name,
                _rows=rows,
                validation_summary_only=True,
                max_invalid_records=MAX_INVALID_RECORDS_PREVIEW,
            )
    except AnalysisError:
        raise
    except FileNotFoundError as exc:
        raise AnalysisError("Dataset file not found.", 404) from exc
    except json.JSONDecodeError as exc:
        raise AnalysisError(f"Malformed JSON file: {exc.msg}.", 400) from exc
    except zipfile.BadZipFile as exc:
        raise AnalysisError("The file is not a valid XLSX workbook.", 400) from exc
    except UnicodeDecodeError as exc:
        raise AnalysisError("File encoding is not valid UTF-8.", 400) from exc
    except ValueError as exc:
        raise AnalysisError(str(exc), 400) from exc
    except Exception as exc:
        logger.exception("DataAnalyzer failed for upload_id=%s", validated_id)
        raise AnalysisError("Unable to analyze the uploaded dataset.", 500) from exc

    dataset_info = dict(raw_result["dataset"])
    dataset_info["filename"] = original_filename

    raw_validation = raw_result["validation"]
    validation_summary = {
        "valid_count": raw_validation["valid_count"],
        "invalid_count": raw_validation["invalid_count"],
        "invalid_records_preview": raw_validation["invalid_records"][
            :MAX_INVALID_RECORDS_PREVIEW
        ],
    }

    duplicates = dict(raw_result["duplicates"])
    duplicates["mode"] = duplicate_mode
    duplicates["keys"] = effective_keys

    # Canonical quality_report summary (avoids duplicating profiling & recommendations on disk)
    raw_qr = dict(raw_result["quality_report"])
    quality_dup_stats = dict(raw_qr.get("duplicate_statistics", {}))
    quality_dup_stats["mode"] = duplicate_mode
    quality_dup_stats["keys"] = effective_keys

    canonical_quality_report = {
        "report_version": raw_qr.get("report_version", "1.0"),
        "summary": raw_qr.get("summary", {}),
        "duplicate_statistics": quality_dup_stats,
        "transformation_log": raw_qr.get("transformation_log", []),
    }

    raw_eda = raw_result["eda"]
    raw_figures = raw_eda.get("figures", {}) if isinstance(raw_eda, dict) else {}

    try:
        serialized_figures = to_json_compatible(raw_figures) if isinstance(raw_figures, dict) else {}
    except TypeError as exc:
        logger.exception("Figure JSON serialization error for upload_id=%s", validated_id)
        raise AnalysisError(
            "Analysis produced an unsupported value for figure serialization.",
            500,
        ) from exc

    figure_ids = _persist_figures(validated_id, serialized_figures)

    eda_summary = {
        "statistics": raw_eda.get("statistics", {}),
        "correlations": raw_eda.get("correlations", {}),
        "chart_recommendations": raw_eda.get("chart_recommendations", []),
        "figure_ids": figure_ids,
        "figures": {},
    }

    persisted_payload = {
        "upload_id": validated_id,
        "dataset": dataset_info,
        "inferred_schema": inferred,
        "schema_overrides": custom_columns,
        "outlier_config": effective_outlier_dict,
        "eda_config": effective_eda_dict,
        "sheet_name": resolved_sheet_name if extension == ".xlsx" else None,
        "schema": raw_result["schema"],
        "validation": validation_summary,
        "profiling": raw_result["profiling"],
        "duplicates": duplicates,
        "eda": eda_summary,
        "recommendations": raw_result["recommendations"],
        "quality_report": canonical_quality_report,
    }

    try:
        serialized = to_json_compatible(persisted_payload)
    except TypeError as exc:
        logger.exception("JSON serialization error for upload_id=%s", validated_id)
        raise AnalysisError(
            "Analysis produced an unsupported value for JSON serialization.",
            500,
        ) from exc

    _persist_analysis_report(validated_id, serialized)

    # Return full quality_report semantics in the API response without duplicating on disk
    api_response = dict(serialized)
    api_response["quality_report"] = reconstruct_quality_report(serialized)

    logger.info(
        "Completed analysis upload_id=%s filename=%s records=%d duplicates=%d recommendations=%d figures=%d mode=%s",
        validated_id,
        original_filename,
        dataset_info.get("total_records", 0),
        duplicates.get("duplicate_count", 0),
        len(raw_result.get("recommendations", [])),
        len(figure_ids),
        duplicate_mode,
    )

    return api_response
