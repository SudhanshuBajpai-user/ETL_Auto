import json
import logging
import zipfile
from itertools import islice
from pathlib import Path

from backend.app.core import config
from backend.app.core.engine_path import ensure_engine_path
from backend.app.services.file_services import UploadError, get_upload_source_path

ensure_engine_path()
from ETL_processing.engine.ingestion import read_rows  # noqa: E402

logger = logging.getLogger(__name__)


class PreviewError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def preview_dataset(
    file_path: str | Path,
    limit: int = config.PREVIEW_DEFAULT_LIMIT,
    sheet_name: str | None = None,
) -> dict:
    if limit < 1 or limit > config.PREVIEW_MAX_LIMIT:
        raise PreviewError(
            f"Preview limit must be between 1 and {config.PREVIEW_MAX_LIMIT}.",
            400,
        )

    try:
        rows = read_rows(Path(file_path), sheet_name=sheet_name)
        preview = list(islice(rows, limit))
    except FileNotFoundError as exc:
        raise PreviewError("Dataset file not found.", 404) from exc
    except json.JSONDecodeError as exc:
        raise PreviewError(f"Malformed JSON file: {exc.msg}.", 400) from exc
    except zipfile.BadZipFile as exc:
        raise PreviewError("The file is not a valid XLSX workbook.", 400) from exc
    except UnicodeDecodeError as exc:
        raise PreviewError("File encoding is not valid UTF-8.", 400) from exc
    except ValueError as exc:
        message = str(exc)
        if "Dataset has no headers" in message:
            return {
                "columns": [],
                "total_columns": 0,
                "preview": [],
            }
        raise PreviewError(message, 400) from exc
    except Exception as exc:
        logger.exception("Unexpected error previewing dataset: %s", file_path)
        raise PreviewError("Unable to preview the uploaded dataset.", 500) from exc

    columns = list(preview[0].keys()) if preview else []

    return {
        "columns": columns,
        "total_columns": len(columns),
        "preview": preview,
    }


def preview_upload(
    upload_id: str,
    limit: int = config.PREVIEW_DEFAULT_LIMIT,
    sheet_name: str | None = None,
) -> dict:
    try:
        source_path, _metadata = get_upload_source_path(upload_id)
    except UploadError as exc:
        raise PreviewError(exc.message, exc.status_code) from exc

    result = preview_dataset(source_path, limit=limit, sheet_name=sheet_name)
    return {
        "upload_id": upload_id,
        "columns": result["columns"],
        "total_columns": result["total_columns"],
        "preview": result["preview"],
        "limit": limit,
        "returned_rows": len(result["preview"]),
    }
