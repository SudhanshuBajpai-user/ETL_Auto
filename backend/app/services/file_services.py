import json
import logging
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import UploadFile
from openpyxl import load_workbook

from backend.app.core import config

logger = logging.getLogger(__name__)


class UploadError(Exception):

    def __init__(self, message: str, status_code: int = 400):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def validate_filename(filename: str | None) -> str:
    # Never use the supplied filename as a storage path.
    filename = (filename or "").replace("\\", "/")
    filename = filename.rsplit("/", 1)[-1].strip()

    filename = "".join(
        character
        for character in filename
        if character.isprintable()
    )

    if not filename or filename in {".", ".."}:
        raise UploadError("Invalid filename.", 400)

    if len(filename) > 255:
        raise UploadError("Filename is too long.", 400)

    return filename


def validate_upload_id(upload_id: str) -> str:
    """Validate that upload_id is a canonical UUID before touching the filesystem."""
    try:
        parsed = UUID(upload_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise UploadError("Invalid upload ID format.", 400) from exc

    if str(parsed) != upload_id:
        raise UploadError("Invalid upload ID format.", 400)

    return str(parsed)


def get_upload_directory(upload_id: str) -> Path:
    validated_id = validate_upload_id(upload_id)
    upload_dir = config.UPLOAD_DIR.resolve()
    target_dir = (upload_dir / validated_id).resolve()

    if target_dir.parent != upload_dir:
        raise UploadError("Invalid upload ID path.", 400)

    return target_dir


def get_upload_metadata(upload_id: str) -> dict:
    upload_directory = get_upload_directory(upload_id)
    metadata_path = upload_directory / "metadata.json"

    if not metadata_path.is_file():
        raise UploadError(f"Upload '{upload_id}' was not found.", 404)

    try:
        with metadata_path.open("r", encoding="utf-8") as metadata_file:
            metadata = json.load(metadata_file)
    except (OSError, json.JSONDecodeError) as exc:
        logger.exception("Failed to read metadata for upload_id=%s", upload_id)
        raise UploadError("Unable to read upload metadata.", 500) from exc

    if not isinstance(metadata, dict):
        raise UploadError("Corrupted upload metadata.", 500)

    return metadata


def get_upload_source_path(upload_id: str) -> tuple[Path, dict]:
    upload_directory = get_upload_directory(upload_id)
    metadata = get_upload_metadata(upload_id)

    stored_filename = metadata.get("stored_filename")
    if not stored_filename or Path(stored_filename).name != stored_filename:
        raise UploadError("Corrupted upload metadata: invalid stored filename.", 500)

    source_path = (upload_directory / stored_filename).resolve()
    if source_path.parent != upload_directory:
        raise UploadError("Invalid stored file path.", 400)

    if not source_path.is_file():
        raise UploadError(f"Uploaded file for '{upload_id}' is missing.", 404)

    return source_path, metadata


def validate_xlsx(path: Path) -> None:
    """Validate XLSX ZIP structure and enforce decompression-bomb limits without extracting."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > config.MAX_XLSX_MEMBERS:
                raise UploadError(
                    f"XLSX archive exceeds the maximum allowed member count ({config.MAX_XLSX_MEMBERS}).",
                    413,
                )

            names = set()
            total_uncompressed = 0

            for info in infos:
                names.add(info.filename)
                file_size = info.file_size
                compress_size = info.compress_size

                if (
                    not isinstance(file_size, int)
                    or not isinstance(compress_size, int)
                    or file_size < 0
                    or compress_size < 0
                ):
                    raise UploadError("Invalid XLSX ZIP metadata.", 400)

                if file_size > config.MAX_XLSX_MEMBER_UNCOMPRESSED_BYTES:
                    raise UploadError(
                        "XLSX archive member exceeds the maximum uncompressed size limit.",
                        413,
                    )

                total_uncompressed += file_size
                if total_uncompressed > config.MAX_XLSX_UNCOMPRESSED_BYTES:
                    raise UploadError(
                        "XLSX archive exceeds the maximum total uncompressed size limit.",
                        413,
                    )

                if compress_size == 0 and file_size > 0:
                    raise UploadError("Invalid XLSX ZIP compression metadata.", 400)

                if compress_size > 0:
                    ratio = file_size / compress_size
                    if ratio > config.MAX_XLSX_COMPRESSION_RATIO:
                        raise UploadError(
                            "XLSX archive exceeds the maximum allowed compression ratio.",
                            413,
                        )

            required_files = {
                "[Content_Types].xml",
                "xl/workbook.xml",
            }
            if not required_files.issubset(names):
                raise UploadError("Invalid XLSX workbook structure.", 400)
    except UploadError:
        raise
    except zipfile.BadZipFile as exc:
        raise UploadError(
            "The uploaded file is not a valid XLSX workbook.",
            400,
        ) from exc
    except Exception as exc:
        raise UploadError(
            "Invalid or corrupted XLSX archive metadata.",
            400,
        ) from exc


def get_xlsx_sheets(upload_id: str) -> dict:
    """Discover worksheet names from an uploaded XLSX workbook without loading cell data."""
    source_path, metadata = get_upload_source_path(upload_id)
    extension = (metadata.get("extension") or source_path.suffix).lower()

    if extension != ".xlsx":
        raise UploadError(
            "Worksheet discovery is only supported for XLSX files.",
            400,
        )

    # Enforce identical ZIP decompression protections before invoking openpyxl.
    validate_xlsx(source_path)

    workbook = None
    try:
        workbook = load_workbook(filename=source_path, read_only=True, data_only=True)
        sheets = list(workbook.sheetnames)
        if not sheets:
            raise UploadError("The workbook contains no worksheets.", 400)
        active_sheet = workbook.active.title if workbook.active else sheets[0]
    except UploadError:
        raise
    except zipfile.BadZipFile as exc:
        raise UploadError("The uploaded file is not a valid XLSX workbook.", 400) from exc
    except Exception as exc:
        logger.exception("Failed to read workbook metadata for upload_id=%s", upload_id)
        raise UploadError("Unable to read worksheet metadata from the workbook.", 400) from exc
    finally:
        if workbook is not None:
            workbook.close()

    return {
        "upload_id": upload_id,
        "sheets": sheets,
        "active_sheet": active_sheet,
        "has_multiple_sheets": len(sheets) > 1,
    }


async def store_upload(
    upload: UploadFile,
    owner_user_id: str | None = None,
    expires_at: datetime | None = None,
) -> dict:
    original_filename = validate_filename(upload.filename)
    extension = Path(original_filename).suffix.lower()

    if extension not in config.ALLOWED_UPLOAD_EXTENSIONS:
        raise UploadError(
            "Unsupported file format. Upload CSV, XLSX or JSON.",
            415,
        )

    upload_id = str(uuid4())
    upload_directory = config.UPLOAD_DIR / upload_id
    temporary_path = upload_directory / ".upload.part"
    stored_filename = f"source{extension}"
    stored_path = upload_directory / stored_filename
    metadata_temp = upload_directory / ".metadata.part"
    metadata_path = upload_directory / "metadata.json"

    file_size = 0

    try:
        config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        upload_directory.mkdir(exist_ok=False)

        with temporary_path.open("xb") as destination:
            while True:
                chunk = await upload.read(config.UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break

                file_size += len(chunk)

                if file_size > config.MAX_UPLOAD_SIZE_BYTES:
                    raise UploadError(
                        f"File exceeds the {config.MAX_UPLOAD_SIZE_MB} MB upload limit.",
                        413,
                    )

                destination.write(chunk)

        if file_size == 0:
            raise UploadError("Empty files cannot be uploaded.", 400)

        if extension == ".xlsx":
            validate_xlsx(temporary_path)

        temporary_path.replace(stored_path)

        uploaded_at = datetime.now(timezone.utc)

        metadata = {
            "upload_id": upload_id,
            "original_filename": original_filename,
            "extension": extension,
            "content_type": upload.content_type,
            "size_bytes": file_size,
            "stored_filename": stored_filename,
            "status": "uploaded",
            "uploaded_at": uploaded_at.isoformat(),
        }
        if owner_user_id is not None:
            metadata["owner_user_id"] = str(owner_user_id)
        if expires_at is not None:
            metadata["expires_at"] = expires_at.isoformat()

        with metadata_temp.open("x", encoding="utf-8") as metadata_file:
            json.dump(metadata, metadata_file, indent=4, ensure_ascii=False)

        metadata_temp.replace(metadata_path)

        logger.info(
            "Stored upload upload_id=%s filename=%s size_bytes=%d",
            upload_id,
            original_filename,
            file_size,
        )

        return {
            "upload_id": upload_id,
            "filename": original_filename,
            "file_type": extension.lstrip("."),
            "size_bytes": file_size,
            "status": "uploaded",
            "uploaded_at": uploaded_at,
        }

    except UploadError:
        shutil.rmtree(upload_directory, ignore_errors=True)
        raise

    except OSError as exc:
        logger.exception("Filesystem error while storing upload")
        shutil.rmtree(upload_directory, ignore_errors=True)
        raise UploadError(
            "Unable to store the uploaded file. Check storage permissions.",
            500,
        ) from exc

    except BaseException:
        shutil.rmtree(upload_directory, ignore_errors=True)
        raise


def is_upload_expired_on_disk(upload_id: str, now_utc: datetime | None = None) -> bool:
    """Check expiration timestamp stored in metadata.json without needing an async DB session.

    Returns False when metadata.json is absent (e.g. legacy/unit-test uploads without expiry metadata).
    """
    try:
        metadata = get_upload_metadata(upload_id)
    except UploadError:
        return False

    raw_expiry = metadata.get("expires_at")
    if not raw_expiry or not isinstance(raw_expiry, str):
        return False
    try:
        expires_at = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        else:
            expires_at = expires_at.astimezone(timezone.utc)
    except ValueError:
        return False

    now = now_utc or datetime.now(timezone.utc)
    return expires_at <= now


def delete_upload_directory(upload_id: str) -> None:
    """Safely remove an upload directory on DB rollback or expiry cleanup."""
    try:
        target = get_upload_directory(upload_id)
        if target.exists() and not target.is_symlink():
            shutil.rmtree(target, ignore_errors=True)
    except UploadError:
        pass
