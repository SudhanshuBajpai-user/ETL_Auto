import logging
import threading
from typing import Any, Callable

from backend.app.core import config
from backend.app.schemas.dataset import (
    ColumnSchemaOverride,
    EDAConfig,
    MissingValueChoice,
    OutlierConfig,
    RecommendationChoice,
)
from backend.app.services.analysis_service import AnalysisError, analyze_upload
from backend.app.services.cleaning_service import CleaningError, clean_upload
from backend.app.services.file_services import is_upload_expired_on_disk
from backend.app.services.job_store import (
    claim_next_job,
    mark_job_failed,
    mark_job_succeeded,
)

logger = logging.getLogger(__name__)

JobHandler = Callable[[dict[str, Any]], str | None]


def _default_analysis_handler(job: dict[str, Any]) -> str:
    """Execute the existing synchronous analyze_upload() from a job record."""
    upload_id = job["upload_id"]
    payload = job.get("request_payload") or {}

    sheet_name = payload.get("sheet_name")
    duplicate_keys = payload.get("duplicate_keys")

    raw_schema = payload.get("schema_overrides")
    schema_overrides = (
        {
            col: ColumnSchemaOverride.model_validate(rules)
            for col, rules in raw_schema.items()
        }
        if isinstance(raw_schema, dict)
        else None
    )

    raw_outlier = payload.get("outlier_config")
    outlier_config = (
        OutlierConfig.model_validate(raw_outlier)
        if isinstance(raw_outlier, dict)
        else None
    )

    raw_eda = payload.get("eda_config")
    eda_config = (
        EDAConfig.model_validate(raw_eda)
        if isinstance(raw_eda, dict)
        else None
    )

    analyze_upload(
        upload_id=upload_id,
        sheet_name=sheet_name,
        duplicate_keys=duplicate_keys,
        schema_overrides=schema_overrides,
        outlier_config=outlier_config,
        eda_config=eda_config,
    )

    return f"reports/{upload_id}/analysis.json"


def _default_cleaning_handler(job: dict[str, Any]) -> str:
    """Execute the existing clean_upload() with job-specific staging and manifest commit."""
    job_id = job["job_id"]
    upload_id = job["upload_id"]
    payload = job.get("request_payload") or {}

    approved_ids = payload.get("approved_recommendation_ids") or []
    sheet_name = payload.get("sheet_name")

    raw_cleaning_choices = payload.get("cleaning_choices")
    cleaning_choices = (
        [MissingValueChoice.model_validate(item) for item in raw_cleaning_choices]
        if isinstance(raw_cleaning_choices, list)
        else []
    )

    raw_rec_choices = payload.get("recommendation_choices")
    recommendation_choices = (
        [RecommendationChoice.model_validate(item) for item in raw_rec_choices]
        if isinstance(raw_rec_choices, list)
        else []
    )

    clean_upload(
        upload_id=upload_id,
        approved_recommendation_ids=approved_ids,
        sheet_name=sheet_name,
        cleaning_choices=cleaning_choices,
        recommendation_choices=recommendation_choices,
        job_id=job_id,
    )

    return f"reports/{upload_id}/generations/{job_id}/cleaning.json"


class JobWorker:
    """Single-threaded in-process background job worker.

    NOTE: Supports a single Uvicorn worker process only.
    Uses threading.Event for bounded waiting and graceful shutdown.
    """

    def __init__(
        self,
        handlers: dict[str, JobHandler] | None = None,
        poll_interval: float | None = None,
    ):
        self._handlers: dict[str, JobHandler] = (
            dict(handlers)
            if handlers is not None
            else {
                "analysis": _default_analysis_handler,
                "cleaning": _default_cleaning_handler,
            }
        )
        self._poll_interval = (
            poll_interval
            if poll_interval is not None
            else config.JOB_POLL_INTERVAL_SECONDS
        )
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="dq-job-worker",
            daemon=True,
        )
        self._thread.start()
        logger.info("Started background job worker thread.")

    def wake(self) -> None:
        self._wake_event.set()

    def stop(self, timeout: float | None = None) -> None:
        """Signal the worker to stop claiming new jobs and wait for it to exit."""
        wait_seconds = (
            timeout if timeout is not None else config.JOB_SHUTDOWN_TIMEOUT_SECONDS
        )
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=wait_seconds)
            if self._thread.is_alive():
                logger.warning(
                    "Background job worker did not exit within %.1fs shutdown timeout.",
                    wait_seconds,
                )
            else:
                logger.info("Background job worker stopped cleanly.")
            self._thread = None

    def _run_loop(self) -> None:
        supported_types = set(self._handlers.keys())
        while not self._stop_event.is_set():
            job = None
            try:
                job = claim_next_job(supported_types=supported_types)
            except Exception:
                logger.exception("Error while claiming next queued job.")
                self._wait()
                continue

            if job is None:
                self._wait()
                continue

            self._execute_job(job)

    def _wait(self) -> None:
        self._wake_event.wait(timeout=self._poll_interval)
        self._wake_event.clear()

    def _execute_job(self, job: dict[str, Any]) -> None:
        job_id = job["job_id"]
        job_type = job["job_type"]
        handler = self._handlers.get(job_type)

        if handler is None:
            mark_job_failed(
                job_id=job_id,
                error_message=f"Unsupported job type: '{job_type}'.",
                error_code=400,
            )
            return

        logger.info(
            "Executing background job job_id=%s type=%s upload_id=%s",
            job_id,
            job_type,
            job["upload_id"],
        )

        if is_upload_expired_on_disk(job["upload_id"]):
            mark_job_failed(
                job_id=job_id,
                error_message="This upload has expired and is no longer available.",
                error_code=410,
            )
            return

        try:
            result_path = handler(job)
            if is_upload_expired_on_disk(job["upload_id"]):
                mark_job_failed(
                    job_id=job_id,
                    error_message="Upload expired before job result could be finalized.",
                    error_code=410,
                )
                return
            mark_job_succeeded(job_id=job_id, result_path=result_path)
            logger.info("Background job succeeded job_id=%s", job_id)
        except (AnalysisError, CleaningError) as exc:
            logger.warning(
                "Background job failed with expected error job_id=%s code=%d message=%s",
                job_id,
                exc.status_code,
                exc.message,
            )
            mark_job_failed(
                job_id=job_id,
                error_message=exc.message,
                error_code=exc.status_code,
            )
        except Exception:
            logger.exception("Unexpected error executing background job job_id=%s", job_id)
            mark_job_failed(
                job_id=job_id,
                error_message=f"An internal error occurred during {job_type}.",
                error_code=500,
            )


job_worker = JobWorker()


def notify_new_job() -> None:
    job_worker.wake()
