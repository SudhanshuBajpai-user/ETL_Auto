import json
import logging
import math
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.app.core import config
from backend.app.core.engine_path import ensure_engine_path
from backend.app.serializers.json_serializer import to_json_compatible
from backend.app.services.cleaning_manifest import (
    read_cleaning_manifest,
    resolve_storage_path,
)
from backend.app.services.file_services import (
    UploadError,
    get_upload_source_path,
    validate_upload_id,
)

ensure_engine_path()
from pipeline.analyzer import DataAnalyzer  # noqa: E402

logger = logging.getLogger(__name__)


class ComparisonError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _is_real_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _metric_pair(before: Any, after: Any) -> dict[str, Any]:
    b = before if _is_real_number(before) else None
    a = after if _is_real_number(after) else None
    delta = None
    if b is not None and a is not None:
        raw_delta = float(a) - float(b)
        if math.isfinite(raw_delta):
            delta = int(raw_delta) if isinstance(b, int) and isinstance(a, int) else round(raw_delta, 6)
    return {
        "before": b,
        "after": a,
        "delta": delta,
    }


def _sum_missing_values(analysis: dict[str, Any]) -> int | None:
    cols = analysis.get("eda", {}).get("statistics", {}).get("columns")
    if not isinstance(cols, dict):
        return None
    total = 0
    found_any = False
    for info in cols.values():
        if isinstance(info, dict) and _is_real_number(info.get("missing_count")):
            total += int(info["missing_count"])
            found_any = True
    return total if found_any else None


def _sum_outliers(analysis: dict[str, Any], method: str) -> int | None:
    cols = analysis.get("profiling", {}).get("columns")
    if not isinstance(cols, dict):
        return None
    total = 0
    found_any = False
    for info in cols.values():
        if not isinstance(info, dict):
            continue
        anomalies = info.get("anomalies", {})
        if not isinstance(anomalies, dict):
            continue
        method_res = anomalies.get(method, {})
        if isinstance(method_res, dict) and _is_real_number(method_res.get("count")):
            total += int(method_res["count"])
            found_any = True
    return total if found_any else None


def _extract_column_snapshot(analysis: dict[str, Any], column: str) -> dict[str, Any]:
    stat_info = (
        analysis.get("eda", {})
        .get("statistics", {})
        .get("columns", {})
        .get(column, {})
    )
    prof_info = analysis.get("profiling", {}).get("columns", {}).get(column, {})
    stats = stat_info.get("statistics", {}) if isinstance(stat_info, dict) else {}
    anomalies = prof_info.get("anomalies", {}) if isinstance(prof_info, dict) else {}

    def _outlier_count(method: str) -> int | None:
        m = anomalies.get(method, {}) if isinstance(anomalies, dict) else {}
        return int(m["count"]) if isinstance(m, dict) and _is_real_number(m.get("count")) else None

    return {
        "kind": stat_info.get("kind") if isinstance(stat_info, dict) else None,
        "missing_count": stat_info.get("missing_count") if isinstance(stat_info, dict) else prof_info.get("missing_count"),
        "invalid_count": stat_info.get("invalid_count") if isinstance(stat_info, dict) else prof_info.get("invalid_count"),
        "mean": stats.get("mean") if isinstance(stats, dict) else None,
        "median": stats.get("median") if isinstance(stats, dict) else None,
        "min": stats.get("min") if isinstance(stats, dict) else None,
        "max": stats.get("max") if isinstance(stats, dict) else None,
        "unique_count": stats.get("unique_count") if isinstance(stats, dict) else None,
        "outliers_iqr": _outlier_count("iqr"),
        "outliers_zscore": _outlier_count("zscore"),
        "outliers_modified_zscore": _outlier_count("modified_zscore"),
    }


def _compute_comparison_payload(
    upload_id: str,
    before_analysis: dict[str, Any],
    after_analysis: dict[str, Any],
    duplicate_keys: list[str],
    outlier_cfg: dict[str, float],
    source_sheet_name: str | None = None,
    cleaned_sheet_name: str | None = None,
) -> dict[str, Any]:
    before_ds = before_analysis.get("dataset", {})
    after_ds = after_analysis.get("dataset", {})

    before_records = before_ds.get("total_records")
    after_records = after_ds.get("total_records")
    rows_removed = (
        int(before_records) - int(after_records)
        if _is_real_number(before_records) and _is_real_number(after_records)
        else None
    )

    before_cols = before_ds.get("columns") if isinstance(before_ds.get("columns"), list) else []
    after_cols = after_ds.get("columns") if isinstance(after_ds.get("columns"), list) else []

    before_val = before_analysis.get("validation", {})
    after_val = after_analysis.get("validation", {})

    before_dup = before_analysis.get("duplicates", {})
    after_dup = after_analysis.get("duplicates", {})

    all_columns: list[str] = []
    seen: set[str] = set()
    for col in list(before_cols) + list(after_cols):
        if col not in seen:
            seen.add(col)
            all_columns.append(col)

    column_comparisons: dict[str, dict[str, Any]] = {}
    for col in all_columns:
        b_snap = _extract_column_snapshot(before_analysis, col)
        a_snap = _extract_column_snapshot(after_analysis, col)
        column_comparisons[col] = {
            "kind": a_snap["kind"] or b_snap["kind"],
            "missing_count": _metric_pair(b_snap["missing_count"], a_snap["missing_count"]),
            "invalid_count": _metric_pair(b_snap["invalid_count"], a_snap["invalid_count"]),
            "mean": _metric_pair(b_snap["mean"], a_snap["mean"]),
            "median": _metric_pair(b_snap["median"], a_snap["median"]),
            "min": _metric_pair(b_snap["min"], a_snap["min"]),
            "max": _metric_pair(b_snap["max"], a_snap["max"]),
            "unique_count": _metric_pair(b_snap["unique_count"], a_snap["unique_count"]),
            "outliers_iqr": _metric_pair(b_snap["outliers_iqr"], a_snap["outliers_iqr"]),
            "outliers_zscore": _metric_pair(b_snap["outliers_zscore"], a_snap["outliers_zscore"]),
            "outliers_modified_zscore": _metric_pair(
                b_snap["outliers_modified_zscore"],
                a_snap["outliers_modified_zscore"],
            ),
        }

    return {
        "upload_id": upload_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "configuration_used": {
            "duplicate_keys": list(duplicate_keys),
            "outlier_config": dict(outlier_cfg),
            "schema_column_count": len(before_analysis.get("schema", {})),
            "source_sheet_name": source_sheet_name,
            "cleaned_sheet_name": cleaned_sheet_name,
        },
        "dataset": {
            "total_records": _metric_pair(before_records, after_records),
            "total_columns": _metric_pair(len(before_cols), len(after_cols)),
            "rows_removed": rows_removed,
            "source_sheet_name": source_sheet_name,
            "cleaned_sheet_name": cleaned_sheet_name,
        },
        "quality": {
            "valid_records": _metric_pair(before_val.get("valid_count"), after_val.get("valid_count")),
            "invalid_records": _metric_pair(before_val.get("invalid_count"), after_val.get("invalid_count")),
            "missing_values": _metric_pair(
                _sum_missing_values(before_analysis),
                _sum_missing_values(after_analysis),
            ),
            "duplicate_records": _metric_pair(
                before_dup.get("duplicate_count"),
                after_dup.get("duplicate_count"),
            ),
            "outliers_iqr": _metric_pair(
                _sum_outliers(before_analysis, "iqr"),
                _sum_outliers(after_analysis, "iqr"),
            ),
            "outliers_zscore": _metric_pair(
                _sum_outliers(before_analysis, "zscore"),
                _sum_outliers(after_analysis, "zscore"),
            ),
            "outliers_modified_zscore": _metric_pair(
                _sum_outliers(before_analysis, "modified_zscore"),
                _sum_outliers(after_analysis, "modified_zscore"),
            ),
        },
        "columns": column_comparisons,
    }


def get_comparison_report_path(upload_id: str) -> Path:
    validated_id = validate_upload_id(upload_id)
    return config.REPORTS_DIR.resolve() / validated_id / "cleaning_comparison.json"


def _persist_comparison_report_to(report_path: Path, payload: dict[str, Any]) -> Path:
    report_dir = report_path.parent
    temp_path = report_dir / f".{report_path.name}.part"

    try:
        serialized = to_json_compatible(payload)
        json_text = json.dumps(
            serialized,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )
        report_dir.mkdir(parents=True, exist_ok=True)
        with temp_path.open("w", encoding="utf-8") as handle:
            handle.write(json_text)
        temp_path.replace(report_path)
    except (TypeError, ValueError) as exc:
        logger.exception("Failed to serialize comparison report to %s", report_path)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise ComparisonError("Failed to serialize cleaning comparison report.", 500) from exc
    except OSError as exc:
        logger.exception("Failed to persist comparison report to %s", report_path)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise ComparisonError("Unable to persist cleaning comparison report.", 500) from exc

    return report_path


def _persist_comparison_report(upload_id: str, payload: dict[str, Any]) -> Path:
    report_path = config.REPORTS_DIR.resolve() / upload_id / "cleaning_comparison.json"
    return _persist_comparison_report_to(report_path, payload)


def build_cleaning_comparison(
    upload_id: str,
    before_analysis: dict[str, Any],
    cleaned_path: Path,
    sheet_name: str | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Analyze the cleaned dataset using the exact saved before-analysis configuration
    and persist a before-vs-after comparison report.
    """
    saved_schema = before_analysis.get("schema", {})
    if not isinstance(saved_schema, dict):
        saved_schema = {}

    saved_duplicates = before_analysis.get("duplicates", {})
    duplicate_keys = (
        saved_duplicates.get("keys", [])
        if isinstance(saved_duplicates, dict) and isinstance(saved_duplicates.get("keys"), list)
        else []
    )

    saved_outlier = before_analysis.get("outlier_config")
    if not isinstance(saved_outlier, dict):
        saved_outlier = {}
    outlier_cfg = {
        "iqr_multiplier": float(saved_outlier.get("iqr_multiplier", 1.5)),
        "zscore_threshold": float(saved_outlier.get("zscore_threshold", 3.0)),
        "modified_zscore_threshold": float(saved_outlier.get("modified_zscore_threshold", 3.5)),
    }

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_config_path = Path(temp_dir) / "comparison_config.json"
        temp_config_path.write_text(
            json.dumps(
                {
                    "columns": saved_schema,
                    "duplicate_keys": duplicate_keys,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        analyzer = DataAnalyzer(
            config_path=str(temp_config_path),
            iqr_multiplier=outlier_cfg["iqr_multiplier"],
            zscore_threshold=outlier_cfg["zscore_threshold"],
            modified_zscore_threshold=outlier_cfg["modified_zscore_threshold"],
            # Skip generating Plotly figures for the comparison run.
            eda_config={"enabled_charts": []},
        )
        after_analysis = analyzer.analyze(
            file_path=cleaned_path,
            sheet_name=sheet_name,
        )

    source_sheet_name = before_analysis.get("sheet_name")
    cleaned_sheet_name = sheet_name if cleaned_path.suffix.lower() == ".xlsx" else None

    payload = _compute_comparison_payload(
        upload_id=upload_id,
        before_analysis=before_analysis,
        after_analysis=after_analysis,
        duplicate_keys=duplicate_keys,
        outlier_cfg=outlier_cfg,
        source_sheet_name=source_sheet_name,
        cleaned_sheet_name=cleaned_sheet_name,
    )
    serialized = to_json_compatible(payload)
    if output_path is not None:
        _persist_comparison_report_to(output_path, serialized)
    else:
        _persist_comparison_report(upload_id, serialized)
    logger.info("Persisted cleaning comparison report upload_id=%s", upload_id)
    return serialized


def get_saved_comparison(upload_id: str) -> dict[str, Any]:
    try:
        validated_id = validate_upload_id(upload_id)
        get_upload_source_path(validated_id)
    except UploadError as exc:
        raise ComparisonError(exc.message, exc.status_code) from exc

    # Prefer the atomically published cleaning manifest when present.
    try:
        manifest = read_cleaning_manifest(validated_id)
    except ValueError as exc:
        raise ComparisonError(str(exc), 500) from exc

    if manifest is not None:
        comp_rel = manifest.get("comparison_path")
        if comp_rel is None:
            raise ComparisonError(
                f"No cleaning comparison report is available for the latest cleaning run on upload '{validated_id}'.",
                404,
            )
        report_path = resolve_storage_path(comp_rel, config.REPORTS_DIR, "reports")
        if report_path is None or not report_path.is_file():
            raise ComparisonError(
                "Published cleaning comparison report could not be located.",
                500,
            )
    else:
        report_path = get_comparison_report_path(validated_id)
        if not report_path.is_file():
            raise ComparisonError(
                f"No cleaning comparison report found for upload '{validated_id}'.",
                404,
            )

    try:
        with report_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read cleaning comparison report for upload_id=%s", validated_id)
        raise ComparisonError("Corrupted or unreadable cleaning comparison report.", 500) from exc

    if not isinstance(data, dict):
        raise ComparisonError("Invalid stored cleaning comparison report structure.", 500)

    return data
