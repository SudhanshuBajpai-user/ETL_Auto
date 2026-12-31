import copy
import json
import logging
import math
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from backend.app.core import config
from backend.app.core.engine_path import ensure_engine_path
from backend.app.schemas.dataset import MissingValueChoice, RecommendationChoice
from backend.app.serializers.json_serializer import to_json_compatible
from backend.app.services.analysis_service import get_analysis_report_path
from backend.app.services.cleaning_manifest import (
    publish_cleaning_manifest,
    resolve_storage_path,
)
from backend.app.services.comparison_service import build_cleaning_comparison
from backend.app.services.file_services import (
    UploadError,
    get_upload_source_path,
    validate_upload_id,
)

ensure_engine_path()
from engine.ingestion import read_rows  # noqa: E402
from engine.reporting import export_dataset  # noqa: E402
from engine.transformation import apply_transformations, cast_value  # noqa: E402

logger = logging.getLogger(__name__)

# Matches the exact actions supported by ETL_processing/engine/transformation.py.
SUPPORTED_TRANSFORMATION_ACTIONS = {
    "keep",
    "remove_rows",
    "fill_missing",
    "set_missing",
    "replace_invalid_with_missing",
    "replace_value",
    "cap_values",
}

NUMERIC_COLUMN_TYPES = {"integer", "float"}
NUMERIC_MISSING_STRATEGIES = {"mean", "median", "constant"}
CATEGORICAL_MISSING_STRATEGIES = {"mode", "constant"}


class CleaningError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _load_analysis_report(upload_id: str) -> dict[str, Any]:
    report_path = get_analysis_report_path(upload_id)
    if not report_path.is_file():
        raise CleaningError(
            f"No analysis report found for upload '{upload_id}'. Run analysis before cleaning.",
            404,
        )

    try:
        with report_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read analysis report for upload_id=%s", upload_id)
        raise CleaningError("Unable to read saved analysis report.", 500) from exc

    if not isinstance(data, dict):
        raise CleaningError("Corrupted analysis report.", 500)

    return data


def _validate_and_prepare_missing_choice(
    rec: dict[str, Any],
    choice: MissingValueChoice,
    schema: dict[str, Any],
) -> tuple[str, Any | None]:
    """Validate a user-selected imputation strategy against recommendation and column type."""
    rec_id = choice.recommendation_id

    if rec.get("issue") != "missing_values" or rec.get("suggested_action") != "fill_missing":
        raise CleaningError(
            f"Recommendation '{rec_id}' is not a missing_values recommendation and cannot accept imputation choices.",
            400,
        )

    column = rec.get("column")
    if not column or column not in schema:
        raise CleaningError(
            f"Target column '{column}' for recommendation '{rec_id}' was not found in schema.",
            400,
        )

    col_type = schema[column].get("type", "unknown")
    is_numeric = col_type in NUMERIC_COLUMN_TYPES
    allowed = NUMERIC_MISSING_STRATEGIES if is_numeric else CATEGORICAL_MISSING_STRATEGIES

    if choice.strategy not in allowed:
        kind_label = f"numeric ({col_type})" if is_numeric else f"categorical ({col_type})"
        raise CleaningError(
            f"Strategy '{choice.strategy}' is not supported for {kind_label} column '{column}'. "
            f"Allowed strategies: {', '.join(sorted(allowed))}.",
            400,
        )

    if choice.strategy != "constant":
        return choice.strategy, None

    raw_value = choice.value
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        raise CleaningError(
            f"A constant replacement value is required for recommendation '{rec_id}'.",
            400,
        )

    if isinstance(raw_value, bool) and col_type in NUMERIC_COLUMN_TYPES:
        raise CleaningError(
            f"Invalid constant value '{raw_value}' for {col_type} column '{column}'.",
            400,
        )

    try:
        casted = cast_value(raw_value, col_type)
    except (ValueError, TypeError, OverflowError) as exc:
        raise CleaningError(
            f"Invalid constant value '{raw_value}' for {col_type} column '{column}': {exc}",
            400,
        ) from exc

    if isinstance(casted, float) and not math.isfinite(casted):
        raise CleaningError(
            f"Constant value for column '{column}' must be a finite number.",
            400,
        )

    return "constant", casted


def _resolve_alternative_action(
    rec: dict[str, Any],
    choice: RecommendationChoice,
) -> tuple[str, dict[str, Any]]:
    """Resolve a selected alternative strictly from the saved recommendation object."""
    rec_id = choice.recommendation_id
    selected_action = choice.selected_action

    if selected_action not in SUPPORTED_TRANSFORMATION_ACTIONS:
        raise CleaningError(
            f"Action '{selected_action}' is not a supported transformation for recommendation '{rec_id}'.",
            400,
        )

    alternatives = rec.get("alternatives")
    if not isinstance(alternatives, list):
        raise CleaningError(
            f"Recommendation '{rec_id}' does not offer any alternative actions.",
            400,
        )

    matched = next(
        (
            alt for alt in alternatives
            if isinstance(alt, dict) and alt.get("action") == selected_action
        ),
        None,
    )

    if matched is None:
        raise CleaningError(
            f"Action '{selected_action}' is not an available alternative for recommendation '{rec_id}'.",
            400,
        )

    params = matched.get("parameters")
    if not isinstance(params, dict):
        raise CleaningError(
            f"Alternative '{selected_action}' for recommendation '{rec_id}' has invalid parameters.",
            400,
        )

    return selected_action, copy.deepcopy(params)


def _resolve_approved_actions(
    recommendations: list[dict[str, Any]],
    approved_ids: list[str],
    cleaning_choices: list[MissingValueChoice] | None = None,
    recommendation_choices: list[RecommendationChoice] | None = None,
    schema: dict[str, Any] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve user-approved recommendation IDs, missing-value overrides, and alternative actions.

    Uses only saved recommendation records from analysis.json.
    Never trusts client-supplied transformation parameters.
    """
    schema = schema or {}
    cleaning_choices = cleaning_choices or []
    recommendation_choices = recommendation_choices or []

    rec_by_id: dict[str, dict[str, Any]] = {}
    for rec in recommendations:
        rec_id = rec.get("id")
        if isinstance(rec_id, str):
            rec_by_id[rec_id] = rec

    choice_by_id: dict[str, MissingValueChoice] = {
        choice.recommendation_id: choice
        for choice in cleaning_choices
    }
    alt_by_id: dict[str, RecommendationChoice] = {
        choice.recommendation_id: choice
        for choice in recommendation_choices
    }

    overlap = sorted(set(choice_by_id) & set(alt_by_id))
    if overlap:
        raise CleaningError(
            f"Conflicting choices for recommendation ID(s): {', '.join(overlap)}.",
            400,
        )

    # Combine approved_ids with IDs supplied only in cleaning_choices or recommendation_choices.
    effective_ids: list[str] = list(approved_ids)
    for rec_id in list(choice_by_id) + list(alt_by_id):
        if rec_id not in effective_ids:
            effective_ids.append(rec_id)

    unknown = [rec_id for rec_id in effective_ids if rec_id not in rec_by_id]
    if unknown:
        raise CleaningError(
            f"Unknown recommendation ID(s): {', '.join(unknown)}.",
            400,
        )

    approved_actions: list[dict[str, Any]] = []
    applied_metadata: list[dict[str, Any]] = []

    for rec_id in effective_ids:
        rec = rec_by_id[rec_id]

        if rec_id in alt_by_id:
            action, effective_params = _resolve_alternative_action(
                rec=rec,
                choice=alt_by_id[rec_id],
            )
            meta_entry: dict[str, Any] = {
                "recommendation_id": rec_id,
                "issue": rec.get("issue"),
                "column": rec.get("column"),
                "action": action,
                "selected_from_alternatives": True,
            }
            if action == "fill_missing" and "strategy" in effective_params:
                meta_entry["strategy"] = effective_params["strategy"]
                if effective_params["strategy"] == "constant" and "value" in effective_params:
                    meta_entry["value"] = effective_params["value"]
            approved_actions.append({
                "action": action,
                "parameters": effective_params,
            })
            applied_metadata.append(meta_entry)
            continue

        action = rec.get("suggested_action")
        params = rec.get("parameters")

        if action not in SUPPORTED_TRANSFORMATION_ACTIONS:
            raise CleaningError(
                f"Recommendation '{rec_id}' uses unsupported transformation action '{action}'.",
                400,
            )

        if not isinstance(params, dict):
            raise CleaningError(
                f"Recommendation '{rec_id}' has invalid transformation parameters.",
                400,
            )

        effective_params = copy.deepcopy(params)
        meta_entry = {
            "recommendation_id": rec_id,
            "issue": rec.get("issue"),
            "column": rec.get("column"),
            "action": action,
        }

        if rec_id in choice_by_id:
            strategy, constant_value = _validate_and_prepare_missing_choice(
                rec=rec,
                choice=choice_by_id[rec_id],
                schema=schema,
            )
            effective_params["strategy"] = strategy
            meta_entry["strategy"] = strategy
            if strategy == "constant":
                effective_params["value"] = constant_value
                meta_entry["value"] = constant_value
            else:
                effective_params.pop("value", None)
        elif action == "fill_missing" and "strategy" in effective_params:
            meta_entry["strategy"] = effective_params["strategy"]

        approved_actions.append({
            "action": action,
            "parameters": effective_params,
        })
        applied_metadata.append(meta_entry)

    return effective_ids, approved_actions, applied_metadata


def _write_cleaned_dataset_to(
    target_path: Path,
    rows: list[dict[str, Any]],
) -> None:
    """Write the cleaned dataset atomically to target_path."""
    target_dir = target_path.parent
    temp_path = target_dir / f".{target_path.stem}.part{target_path.suffix}"

    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        export_dataset(rows, temp_path)
        temp_path.replace(target_path)
    except ValueError as exc:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise CleaningError(str(exc), 400) from exc
    except OSError as exc:
        logger.exception("Failed to write cleaned dataset to %s", target_path)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise CleaningError("Unable to write cleaned dataset.", 500) from exc


def _write_json_atomic(target_path: Path, payload: dict[str, Any], label: str) -> Path:
    """Persist JSON metadata atomically to target_path."""
    target_dir = target_path.parent
    temp_path = target_dir / f".{target_path.name}.part"

    try:
        serialized = to_json_compatible(payload)
        json_text = json.dumps(
            serialized,
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )
        target_dir.mkdir(parents=True, exist_ok=True)
        with temp_path.open("w", encoding="utf-8") as handle:
            handle.write(json_text)
        temp_path.replace(target_path)
    except (TypeError, ValueError) as exc:
        logger.exception("Failed to serialize %s to %s", label, target_path)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise CleaningError(f"Failed to serialize {label}.", 500) from exc
    except OSError as exc:
        logger.exception("Failed to persist %s to %s", label, target_path)
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        raise CleaningError(f"Unable to persist {label}.", 500) from exc

    return target_path


def _write_cleaned_dataset(
    upload_id: str,
    rows: list[dict[str, Any]],
    extension: str,
) -> tuple[Path, str]:
    """Write the cleaned dataset atomically under processed/{upload_id}/cleaned{ext}."""
    cleaned_filename = f"cleaned{extension}"
    cleaned_path = config.PROCESSED_DIR.resolve() / upload_id / cleaned_filename
    _write_cleaned_dataset_to(cleaned_path, rows)
    return cleaned_path, cleaned_filename


def _persist_cleaning_metadata(upload_id: str, metadata: dict[str, Any]) -> Path:
    """Persist cleaning metadata atomically under reports/{upload_id}/cleaning.json."""
    metadata_path = config.REPORTS_DIR.resolve() / upload_id / "cleaning.json"
    return _write_json_atomic(metadata_path, metadata, "cleaning metadata")


def _cleanup_dir(path: Path) -> None:
    try:
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def validate_cleaning_submission(
    upload_id: str,
    sheet_name: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Fast pre-flight validation before enqueueing a cleaning job."""
    try:
        validated_id = validate_upload_id(upload_id)
        source_path, upload_metadata = get_upload_source_path(validated_id)
    except UploadError as exc:
        raise CleaningError(exc.message, exc.status_code) from exc

    analysis = _load_analysis_report(validated_id)
    extension = (upload_metadata.get("extension") or source_path.suffix).lower()
    analyzed_sheet_name = analysis.get("sheet_name") if extension == ".xlsx" else None
    if extension == ".xlsx":
        if sheet_name is not None and analyzed_sheet_name is not None and sheet_name != analyzed_sheet_name:
            raise CleaningError(
                f"Worksheet mismatch: analysis was run on '{analyzed_sheet_name}', "
                f"but cleaning requested '{sheet_name}'. Re-run analysis on '{sheet_name}' first.",
                400,
            )

    return validated_id, analysis


def _publish_cleaning_generation(
    upload_id: str,
    job_id: str,
    extension: str,
    staged_cleaned_path: Path,
    staged_comparison_path: Path | None,
    cleaning_metadata: dict[str, Any],
) -> tuple[str, str, str | None]:
    """Move staged artifacts into an immutable generation dir and atomically commit the manifest."""
    processed_root = config.PROCESSED_DIR.resolve()
    reports_root = config.REPORTS_DIR.resolve()

    gen_processed_dir = processed_root / upload_id / "generations" / job_id
    gen_reports_dir = reports_root / upload_id / "generations" / job_id
    gen_processed_dir.mkdir(parents=True, exist_ok=True)
    gen_reports_dir.mkdir(parents=True, exist_ok=True)

    cleaned_filename = f"cleaned{extension}"
    gen_cleaned_path = gen_processed_dir / cleaned_filename
    staged_cleaned_path.replace(gen_cleaned_path)

    cleaned_rel_path = f"processed/{upload_id}/generations/{job_id}/{cleaned_filename}"
    metadata_rel_path = f"reports/{upload_id}/generations/{job_id}/cleaning.json"
    comparison_rel_path: str | None = None

    if staged_comparison_path is not None and staged_comparison_path.is_file():
        gen_comparison_path = gen_reports_dir / "cleaning_comparison.json"
        staged_comparison_path.replace(gen_comparison_path)
        comparison_rel_path = f"reports/{upload_id}/generations/{job_id}/cleaning_comparison.json"

    generation_meta = dict(cleaning_metadata)
    generation_meta["job_id"] = job_id
    generation_meta["cleaned_path"] = cleaned_rel_path
    generation_meta["comparison_path"] = comparison_rel_path
    _write_json_atomic(gen_reports_dir / "cleaning.json", generation_meta, "cleaning metadata")

    # SINGLE ATOMIC COMMIT POINT: manifest rename flips active published generation.
    publish_cleaning_manifest(
        upload_id=upload_id,
        job_id=job_id,
        cleaned_rel_path=cleaned_rel_path,
        metadata_rel_path=metadata_rel_path,
        comparison_rel_path=comparison_rel_path,
    )

    # Best-effort legacy compatibility copies after the manifest is safely committed.
    try:
        legacy_cleaned = processed_root / upload_id / cleaned_filename
        legacy_cleaned.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gen_cleaned_path, legacy_cleaned)
        _persist_cleaning_metadata(upload_id, generation_meta)
        legacy_comp = reports_root / upload_id / "cleaning_comparison.json"
        if comparison_rel_path is not None:
            shutil.copy2(gen_reports_dir / "cleaning_comparison.json", legacy_comp)
    except OSError:
        logger.warning(
            "Failed to update legacy compatibility copies for upload_id=%s job_id=%s",
            upload_id,
            job_id,
        )

    return cleaned_rel_path, metadata_rel_path, comparison_rel_path


def get_cleaning_job_result(job: dict[str, Any]) -> dict[str, Any]:
    """Load and validate the exact cleaning result produced by a succeeded cleaning job."""
    job_id = job["job_id"]
    upload_id = job["upload_id"]

    metadata_path = resolve_storage_path(
        job.get("result_path"),
        config.REPORTS_DIR,
        "reports",
    )
    if metadata_path is None or not metadata_path.is_file():
        raise CleaningError("Cleaning job result metadata could not be found.", 404)

    try:
        with metadata_path.open("r", encoding="utf-8") as handle:
            metadata = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read cleaning result metadata for job_id=%s", job_id)
        raise CleaningError("Corrupted cleaning job result metadata.", 500) from exc

    if not isinstance(metadata, dict):
        raise CleaningError("Invalid cleaning job result metadata structure.", 500)

    if metadata.get("job_id") != job_id or metadata.get("upload_id") != upload_id:
        raise CleaningError("Cleaning result metadata does not match the requested job.", 500)

    comparison_payload: dict[str, Any] | None = None
    comparison_rel = metadata.get("comparison_path")
    if isinstance(comparison_rel, str) and comparison_rel.strip():
        comp_path = resolve_storage_path(comparison_rel, config.REPORTS_DIR, "reports")
        if comp_path is not None and comp_path.is_file():
            try:
                with comp_path.open("r", encoding="utf-8") as handle:
                    parsed_comp = json.load(handle)
                if isinstance(parsed_comp, dict):
                    comparison_payload = parsed_comp
            except (OSError, json.JSONDecodeError):
                logger.warning("Failed to read comparison report for job_id=%s", job_id)

    return {
        "upload_id": upload_id,
        "message": "Cleaning completed successfully",
        "original_filename": metadata.get("original_filename", ""),
        "cleaned_filename": metadata.get("cleaned_filename", ""),
        "approved_recommendation_ids": metadata.get("approved_recommendation_ids", []),
        "original_records": metadata.get("original_records", 0),
        "cleaned_records": metadata.get("cleaned_records", 0),
        "applied_transformations": metadata.get("applied_transformations", []),
        "transformation_log": metadata.get("transformation_log", []),
        "comparison_status": metadata.get("comparison_status", "not_run"),
        "comparison": comparison_payload,
        "comparison_error": metadata.get("comparison_error"),
    }


def clean_upload(
    upload_id: str,
    approved_recommendation_ids: list[str] | None = None,
    sheet_name: str | None = None,
    cleaning_choices: list[MissingValueChoice] | None = None,
    recommendation_choices: list[RecommendationChoice] | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Apply user-approved recommendations to the original uploaded dataset.

    Stages cleaned output and comparison artifacts under job-specific directories,
    then atomically commits cleaning_manifest.json as the single publication point.
    """
    effective_job_id = job_id or str(uuid4())
    try:
        validated_id = validate_upload_id(upload_id)
        source_path, upload_metadata = get_upload_source_path(validated_id)
    except UploadError as exc:
        raise CleaningError(exc.message, exc.status_code) from exc

    analysis = _load_analysis_report(validated_id)
    recommendations = analysis.get("recommendations", [])
    schema = analysis.get("schema", {})

    if not isinstance(recommendations, list):
        raise CleaningError("Corrupted analysis report: invalid recommendations.", 500)

    effective_ids, approved_actions, applied_metadata = _resolve_approved_actions(
        recommendations=recommendations,
        approved_ids=approved_recommendation_ids or [],
        cleaning_choices=cleaning_choices or [],
        recommendation_choices=recommendation_choices or [],
        schema=schema,
    )

    extension = (upload_metadata.get("extension") or source_path.suffix).lower()
    analyzed_sheet_name = analysis.get("sheet_name") if extension == ".xlsx" else None
    effective_sheet_name = analyzed_sheet_name

    if extension == ".xlsx":
        if sheet_name is not None and analyzed_sheet_name is not None and sheet_name != analyzed_sheet_name:
            raise CleaningError(
                f"Worksheet mismatch: analysis was run on '{analyzed_sheet_name}', "
                f"but cleaning requested '{sheet_name}'. Re-run analysis on '{sheet_name}' first.",
                400,
            )
        if effective_sheet_name is None:
            effective_sheet_name = sheet_name

    try:
        rows = list(read_rows(source_path, sheet_name=effective_sheet_name))
    except FileNotFoundError as exc:
        raise CleaningError("Original uploaded dataset not found.", 404) from exc
    except json.JSONDecodeError as exc:
        raise CleaningError(f"Malformed JSON file: {exc.msg}.", 400) from exc
    except zipfile.BadZipFile as exc:
        raise CleaningError("The source file is not a valid XLSX workbook.", 400) from exc
    except UnicodeDecodeError as exc:
        raise CleaningError("Source file encoding is not valid UTF-8.", 400) from exc
    except ValueError as exc:
        raise CleaningError(str(exc), 400) from exc
    except Exception as exc:
        logger.exception("Failed to read source dataset for upload_id=%s", validated_id)
        raise CleaningError("Unable to read the original uploaded dataset.", 500) from exc

    if not rows:
        raise CleaningError("Dataset is empty.", 400)

    try:
        result = apply_transformations(
            rows=rows,
            approved_actions=approved_actions,
            schema=schema,
        )
    except ValueError as exc:
        raise CleaningError(str(exc), 400) from exc
    except Exception as exc:
        logger.exception("Transformation failed for upload_id=%s", validated_id)
        raise CleaningError("Unable to apply approved transformations.", 500) from exc

    extension = (upload_metadata.get("extension") or source_path.suffix).lower()
    original_filename = upload_metadata.get("original_filename") or source_path.name
    cleaned_filename = f"cleaned{extension}"
    cleaned_sheet_name = "Cleaned Data" if extension == ".xlsx" else None

    staging_processed_dir = config.PROCESSED_DIR.resolve() / validated_id / "staging" / effective_job_id
    staging_reports_dir = config.REPORTS_DIR.resolve() / validated_id / "staging" / effective_job_id
    staged_cleaned_path = staging_processed_dir / cleaned_filename
    staged_comparison_path = staging_reports_dir / "cleaning_comparison.json"

    try:
        # 1. Write cleaned output to job-specific staging location.
        _write_cleaned_dataset_to(staged_cleaned_path, result["rows"])

        cleaned_at = datetime.now(timezone.utc).isoformat()
        transformation_log = to_json_compatible(result["transformation_log"])

        # 2. Run before-and-after comparison against the staged cleaned output.
        comparison_status = "completed"
        comparison_payload: dict[str, Any] | None = None
        comparison_error: str | None = None
        published_comp_source: Path | None = None
        try:
            comparison_payload = build_cleaning_comparison(
                upload_id=validated_id,
                before_analysis=analysis,
                cleaned_path=staged_cleaned_path,
                sheet_name=cleaned_sheet_name,
                output_path=staged_comparison_path,
            )
            published_comp_source = staged_comparison_path
        except Exception as exc:
            logger.exception("Comparison analysis failed for upload_id=%s", validated_id)
            comparison_status = "failed"
            comparison_error = str(exc) or "Comparison analysis failed."

        cleaning_metadata = {
            "job_id": effective_job_id,
            "upload_id": validated_id,
            "original_filename": original_filename,
            "cleaned_filename": cleaned_filename,
            "source_sheet_name": effective_sheet_name,
            "cleaned_sheet_name": cleaned_sheet_name,
            "original_records": result["original_record_count"],
            "cleaned_records": result["cleaned_record_count"],
            "removed_row_indices": result["removed_row_indices"],
            "approved_recommendation_ids": effective_ids,
            "applied_transformations": applied_metadata,
            "transformation_log": transformation_log,
            "cleaned_at": cleaned_at,
            "comparison_status": comparison_status,
            "comparison_error": comparison_error,
        }

        # 3. Publish generation and atomically flip cleaning_manifest.json.
        _publish_cleaning_generation(
            upload_id=validated_id,
            job_id=effective_job_id,
            extension=extension,
            staged_cleaned_path=staged_cleaned_path,
            staged_comparison_path=published_comp_source,
            cleaning_metadata=cleaning_metadata,
        )
    finally:
        _cleanup_dir(staging_processed_dir)
        _cleanup_dir(staging_reports_dir)

    logger.info(
        "Completed cleaning upload_id=%s job_id=%s approved=%s original_records=%d cleaned_records=%d comparison=%s",
        validated_id,
        effective_job_id,
        effective_ids,
        result["original_record_count"],
        result["cleaned_record_count"],
        comparison_status,
    )

    return {
        "upload_id": validated_id,
        "message": "Cleaning completed successfully",
        "original_filename": original_filename,
        "cleaned_filename": cleaned_filename,
        "approved_recommendation_ids": effective_ids,
        "original_records": result["original_record_count"],
        "cleaned_records": result["cleaned_record_count"],
        "applied_transformations": applied_metadata,
        "transformation_log": transformation_log,
        "comparison_status": comparison_status,
        "comparison": comparison_payload,
        "comparison_error": comparison_error,
    }
