from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from backend.app.api.dependencies import (
    get_current_user,
    require_csrf,
    verify_upload_ownership,
)
from backend.app.core import config
from backend.app.database.connection import get_db
from backend.app.database.models import UploadRecord, User
from backend.app.schemas.dataset import (
    AnalysisRequest,
    AnalysisResponse,
    CleanRequest,
    CleanResponse,
    DatasetMetadataRequest,
    DatasetMetadataResponse,
    DatasetPreviewResponse,
    JobStatusResponse,
    JobSubmissionResponse,
    UploadResponse,
    WorksheetInfoResponse,
)
from backend.app.services.analysis_service import (
    AnalysisError,
    analyze_upload,
    get_saved_analysis,
    get_saved_figure,
)
from backend.app.services.auth_service import (
    QuotaExceededError,
    record_upload_in_db,
    release_upload_quota,
    reserve_upload_quota,
)
from backend.app.services.cleaning_service import (
    CleaningError,
    clean_upload,
    get_cleaning_job_result,
    validate_cleaning_submission,
)
from backend.app.services.comparison_service import ComparisonError, get_saved_comparison
from backend.app.services.export_service import (
    ExportError,
    cleanup_temp_export,
    create_sanitized_csv_export,
    export_eda_report,
    export_quality_report,
    get_cleaned_export,
)
from backend.app.services.file_services import (
    UploadError,
    delete_upload_directory,
    get_upload_source_path,
    get_xlsx_sheets,
    store_upload,
    validate_upload_id,
)
from backend.app.services.job_store import (
    JobStoreError,
    enqueue_analysis_job,
    enqueue_cleaning_job,
    get_job,
    is_job_result_available,
    mark_job_failed,
    mark_job_succeeded,
    reserve_running_job,
)
from backend.app.services.job_worker import notify_new_job
from backend.app.services.preview_services import PreviewError, preview_upload
from backend.app.services.workspace_service import WorkspaceError, get_workspace_state

router = APIRouter()


@router.post(
    "/api/v1/datasets/metadata",
    response_model=DatasetMetadataResponse,
)
async def recieve_dataset_metadata(
    metadata: DatasetMetadataRequest,
    _current_user: User = Depends(require_csrf),
):
    return {
        "message": "Dataset metadata received successfully",
        "dataset_name": metadata.dataset_name,
        "description": metadata.description,
    }


@router.post(
    "/api/v1/uploads",
    response_model=UploadResponse,
)
async def upload_file(
    file: UploadFile = File(...),
    current_user: User = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
):
    try:
        quota_date, _quota = await reserve_upload_quota(db, current_user.id)
    except QuotaExceededError as exc:
        return JSONResponse(status_code=429, content=exc.to_payload())

    stored_result = None
    try:
        stored_result = await store_upload(
            file,
            owner_user_id=str(current_user.id),
        )
        uploaded_at = stored_result["uploaded_at"]
        expires_at = uploaded_at + timedelta(hours=config.UPLOAD_EXPIRY_HOURS)

        # Persist authoritative ownership & 24-hour expiration in PostgreSQL.
        await record_upload_in_db(
            db=db,
            upload_id=stored_result["upload_id"],
            user_id=current_user.id,
            original_filename=stored_result["filename"],
            stored_filename=f"source.{stored_result['file_type']}",
            extension=f".{stored_result['file_type']}",
            size_bytes=stored_result["size_bytes"],
            uploaded_at=uploaded_at,
            expires_at=expires_at,
        )
        return stored_result
    except UploadError as exc:
        await release_upload_quota(db, current_user.id, quota_date)
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc
    except Exception:
        if stored_result is not None:
            delete_upload_directory(stored_result["upload_id"])
        await release_upload_quota(db, current_user.id, quota_date)
        raise


def _serialize_upload_item(record: UploadRecord) -> dict:
    return {
        "upload_id": str(record.upload_id),
        "filename": record.original_filename,
        "extension": record.extension,
        "file_type": record.extension.lstrip("."),
        "file_size": record.size_bytes,
        "status": record.status,
        "uploaded_at": record.uploaded_at.isoformat() if record.uploaded_at else None,
        "expires_at": record.expires_at.isoformat() if record.expires_at else None,
        "selected_sheet": record.selected_sheet,
    }


@router.get("/api/v1/uploads")
async def list_user_uploads(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    filters = (
        UploadRecord.user_id == current_user.id,
        UploadRecord.status != "expired",
        UploadRecord.expired_cleaned_at.is_(None),
        UploadRecord.expires_at > now,
    )

    total_stmt = select(func.count()).select_from(UploadRecord).where(*filters)
    total = int((await db.execute(total_stmt)).scalar_one() or 0)

    items_stmt = (
        select(UploadRecord)
        .where(*filters)
        .order_by(UploadRecord.uploaded_at.desc())
        .limit(limit)
        .offset(offset)
    )
    records = (await db.execute(items_stmt)).scalars().all()

    return {
        "items": [_serialize_upload_item(r) for r in records],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/api/v1/uploads/{upload_id}")
async def get_upload_detail(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    record = await verify_upload_ownership(db, upload_id, current_user.id)
    return _serialize_upload_item(record)


@router.get("/api/v1/uploads/{upload_id}/workspace")
async def get_upload_workspace(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        return get_workspace_state(upload_id)
    except WorkspaceError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc


@router.get(
    "/api/v1/uploads/{upload_id}/sheets",
    response_model=WorksheetInfoResponse,
)
async def list_workbook_sheets(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        return get_xlsx_sheets(upload_id)
    except UploadError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc


@router.get(
    "/api/v1/uploads/{upload_id}/preview",
    response_model=DatasetPreviewResponse,
)
async def get_upload_preview(
    upload_id: str,
    limit: int = Query(
        default=config.PREVIEW_DEFAULT_LIMIT,
        ge=1,
        le=config.PREVIEW_MAX_LIMIT,
        description="Maximum number of rows to return in the preview.",
    ),
    sheet_name: str | None = Query(
        default=None,
        description="Optional Excel worksheet name (XLSX files only).",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        return preview_upload(upload_id, limit=limit, sheet_name=sheet_name)
    except PreviewError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc


@router.post(
    "/api/v1/uploads/{upload_id}/analyze",
    response_model=AnalysisResponse,
)
async def analyze_uploaded_dataset(
    upload_id: str,
    request: AnalysisRequest | None = Body(default=None),
    current_user: User = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)

    sheet_name = request.sheet_name if request else None
    duplicate_keys = request.duplicate_keys if request else None
    schema_overrides = request.schema_overrides if request else None
    outlier_config = request.outlier_config if request else None
    eda_config = request.eda_config if request else None

    try:
        validated_id = validate_upload_id(upload_id)
        get_upload_source_path(validated_id)
    except UploadError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    payload = request.model_dump(exclude_none=True) if request else {}
    try:
        reservation = reserve_running_job(
            upload_id=validated_id,
            job_type="analysis",
            request_payload=payload,
        )
    except JobStoreError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    job_id = reservation["job_id"]

    try:
        result = analyze_upload(
            upload_id=validated_id,
            sheet_name=sheet_name,
            duplicate_keys=duplicate_keys,
            schema_overrides=schema_overrides,
            outlier_config=outlier_config,
            eda_config=eda_config,
        )
    except AnalysisError as exc:
        mark_job_failed(job_id=job_id, error_message=exc.message, error_code=exc.status_code)
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc
    except Exception:
        mark_job_failed(
            job_id=job_id,
            error_message="An internal server error occurred.",
            error_code=500,
        )
        raise

    mark_job_succeeded(job_id=job_id, result_path=f"reports/{validated_id}/analysis.json")
    return result


@router.post(
    "/api/v1/uploads/{upload_id}/analysis-jobs",
    status_code=202,
    response_model=JobSubmissionResponse,
)
async def submit_analysis_job(
    upload_id: str,
    request: AnalysisRequest | None = Body(default=None),
    current_user: User = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)

    try:
        validated_id = validate_upload_id(upload_id)
        source_path, metadata = get_upload_source_path(validated_id)
    except UploadError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    # Fast pre-flight worksheet validation for XLSX uploads.
    extension = (metadata.get("extension") or source_path.suffix).lower()
    if extension == ".xlsx" and request and request.sheet_name is not None:
        try:
            sheet_info = get_xlsx_sheets(validated_id)
        except UploadError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        if request.sheet_name not in sheet_info["sheets"]:
            raise HTTPException(
                status_code=400,
                detail=f"Worksheet '{request.sheet_name}' was not found in the workbook.",
            )

    payload = request.model_dump(exclude_none=True) if request else {}

    try:
        job = enqueue_analysis_job(
            upload_id=validated_id,
            request_payload=payload,
        )
    except JobStoreError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    notify_new_job()

    return {
        "job_id": job["job_id"],
        "upload_id": job["upload_id"],
        "job_type": job["job_type"],
        "status": job["status"],
        "created_at": job["created_at"],
        "result_available": False,
    }


@router.get(
    "/api/v1/jobs/{job_id}",
    response_model=JobStatusResponse,
)
async def get_job_status(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        job = get_job(job_id)
    except JobStoreError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    if job is None:
        raise HTTPException(
            status_code=404,
            detail=f"Job '{job_id}' was not found.",
        )

    await verify_upload_ownership(db, job["upload_id"], current_user.id)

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


@router.get(
    "/api/v1/jobs/{job_id}/result",
    response_model=CleanResponse,
)
async def get_job_result(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        job = get_job(job_id)
    except JobStoreError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    if job is None:
        raise HTTPException(
            status_code=404,
            detail=f"Job '{job_id}' was not found.",
        )

    await verify_upload_ownership(db, job["upload_id"], current_user.id)

    if job["job_type"] != "cleaning":
        raise HTTPException(
            status_code=400,
            detail=f"Result retrieval via this endpoint is only supported for cleaning jobs (got '{job['job_type']}').",
        )

    if job["status"] != "succeeded":
        raise HTTPException(
            status_code=409,
            detail=f"Job '{job_id}' has not succeeded (current status: '{job['status']}').",
        )

    if not is_job_result_available(job):
        raise HTTPException(
            status_code=404,
            detail=f"No committed result is available for job '{job_id}'.",
        )

    try:
        return get_cleaning_job_result(job)
    except CleaningError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc


@router.get(
    "/api/v1/uploads/{upload_id}/analysis",
    response_model=AnalysisResponse,
)
async def get_completed_analysis(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        return get_saved_analysis(upload_id)
    except AnalysisError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc


@router.get("/api/v1/uploads/{upload_id}/figures/{figure_id}")
async def get_analysis_figure(
    upload_id: str,
    figure_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        return get_saved_figure(upload_id, figure_id)
    except AnalysisError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc


@router.post(
    "/api/v1/uploads/{upload_id}/cleaning-jobs",
    status_code=202,
    response_model=JobSubmissionResponse,
)
async def submit_cleaning_job(
    upload_id: str,
    request: CleanRequest,
    current_user: User = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        validated_id, _analysis = validate_cleaning_submission(
            upload_id=upload_id,
            sheet_name=request.sheet_name,
        )
    except CleaningError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    payload = request.model_dump(exclude_none=True)

    try:
        job = enqueue_cleaning_job(
            upload_id=validated_id,
            request_payload=payload,
        )
    except JobStoreError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    notify_new_job()

    return {
        "job_id": job["job_id"],
        "upload_id": job["upload_id"],
        "job_type": job["job_type"],
        "status": job["status"],
        "created_at": job["created_at"],
        "result_available": False,
    }


@router.post(
    "/api/v1/uploads/{upload_id}/clean",
    response_model=CleanResponse,
)
async def clean_uploaded_dataset(
    upload_id: str,
    request: CleanRequest,
    current_user: User = Depends(require_csrf),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        validated_id = validate_upload_id(upload_id)
        get_upload_source_path(validated_id)
    except UploadError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    payload = request.model_dump(exclude_none=True)
    try:
        reservation = reserve_running_job(
            upload_id=validated_id,
            job_type="cleaning",
            request_payload=payload,
        )
    except JobStoreError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    job_id = reservation["job_id"]

    try:
        result = clean_upload(
            upload_id=validated_id,
            approved_recommendation_ids=request.approved_recommendation_ids,
            sheet_name=request.sheet_name,
            cleaning_choices=request.cleaning_choices,
            recommendation_choices=request.recommendation_choices,
            job_id=job_id,
        )
    except CleaningError as exc:
        mark_job_failed(job_id=job_id, error_message=exc.message, error_code=exc.status_code)
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc
    except Exception:
        mark_job_failed(
            job_id=job_id,
            error_message="An internal error occurred during cleaning.",
            error_code=500,
        )
        raise

    mark_job_succeeded(
        job_id=job_id,
        result_path=f"reports/{validated_id}/generations/{job_id}/cleaning.json",
    )
    return result


@router.get("/api/v1/uploads/{upload_id}/cleaning-comparison")
async def get_cleaning_comparison(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        return get_saved_comparison(upload_id)
    except ComparisonError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc


@router.get("/api/v1/uploads/{upload_id}/exports/cleaned")
async def download_cleaned_dataset(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        cleaned_path, media_type, download_filename = get_cleaned_export(upload_id)
    except ExportError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    if media_type == "text/csv":
        try:
            sanitized_path = create_sanitized_csv_export(cleaned_path)
        except ExportError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        return FileResponse(
            path=sanitized_path,
            media_type=media_type,
            filename=download_filename,
            background=BackgroundTask(cleanup_temp_export, sanitized_path),
        )

    return FileResponse(
        path=cleaned_path,
        media_type=media_type,
        filename=download_filename,
    )


@router.get("/api/v1/uploads/{upload_id}/exports/report")
async def download_quality_report(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        content, download_filename = export_quality_report(upload_id)
    except ExportError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    return Response(
        content=content,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{download_filename}"',
        },
    )


@router.get("/api/v1/uploads/{upload_id}/exports/eda")
async def download_eda_report(
    upload_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await verify_upload_ownership(db, upload_id, current_user.id)
    try:
        content, download_filename = export_eda_report(upload_id)
    except ExportError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
        ) from exc

    return Response(
        content=content,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{download_filename}"',
        },
    )
