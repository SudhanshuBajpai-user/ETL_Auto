import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ENGINE_ROOT = PROJECT_ROOT / "ETL_processing"

# Load backend/.env without overwriting already-exported environment variables.
load_dotenv(PROJECT_ROOT / "backend" / ".env", override=False)

STORAGE_DIR = PROJECT_ROOT / "backend" / "storage"

DEFAULT_UPLOAD_DIR = STORAGE_DIR / "uploads"
DEFAULT_PROCESSED_DIR = STORAGE_DIR / "processed"
DEFAULT_REPORTS_DIR = STORAGE_DIR / "reports"
DEFAULT_TEMP_EXPORTS_DIR = STORAGE_DIR / "tmp_exports"

UPLOAD_DIR = Path(
    os.environ.get("DATASET_UPLOAD_DIR", str(DEFAULT_UPLOAD_DIR))
).expanduser().resolve()

PROCESSED_DIR = Path(
    os.environ.get("DATASET_PROCESSED_DIR", str(DEFAULT_PROCESSED_DIR))
).expanduser().resolve()

REPORTS_DIR = Path(
    os.environ.get("DATASET_REPORTS_DIR", str(DEFAULT_REPORTS_DIR))
).expanduser().resolve()

TEMP_EXPORTS_DIR = Path(
    os.environ.get("DATASET_TEMP_EXPORTS_DIR", str(DEFAULT_TEMP_EXPORTS_DIR))
).expanduser().resolve()

DEFAULT_JOBS_DB_PATH = STORAGE_DIR / "jobs.db"

JOBS_DB_PATH = Path(
    os.environ.get("JOBS_DB_PATH", str(DEFAULT_JOBS_DB_PATH))
).expanduser().resolve()

def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


APP_ENV = os.environ.get("APP_ENV", "development").strip().lower()
IS_PRODUCTION = APP_ENV == "production"

ENABLE_API_DOCS = _parse_bool(
    os.environ.get("ENABLE_API_DOCS"),
    default=not IS_PRODUCTION,
)

# Initial in-process worker architecture supports a single Uvicorn worker
# process with 1 background job thread (global max concurrent jobs = 1).
MAX_CONCURRENT_JOBS = 1
MAX_ACTIVE_JOBS = int(os.environ.get("MAX_ACTIVE_JOBS", "50"))
if MAX_ACTIVE_JOBS <= 0:
    raise ValueError("MAX_ACTIVE_JOBS must be positive.")

JOB_POLL_INTERVAL_SECONDS = float(os.environ.get("JOB_POLL_INTERVAL_SECONDS", "0.5"))
JOB_RETENTION_DAYS = int(os.environ.get("JOB_RETENTION_DAYS", "7"))
GENERATION_RETENTION_DAYS = int(os.environ.get("GENERATION_RETENTION_DAYS", "7"))
ORPHANED_STAGING_HOURS = float(os.environ.get("ORPHANED_STAGING_HOURS", "24"))
TEMP_EXPORT_MAX_AGE_MINUTES = float(os.environ.get("TEMP_EXPORT_MAX_AGE_MINUTES", "60"))
JOB_SHUTDOWN_TIMEOUT_SECONDS = float(os.environ.get("JOB_SHUTDOWN_TIMEOUT_SECONDS", "5.0"))

if JOB_RETENTION_DAYS <= 0:
    raise ValueError("JOB_RETENTION_DAYS must be positive.")
if GENERATION_RETENTION_DAYS <= 0:
    raise ValueError("GENERATION_RETENTION_DAYS must be positive.")
if ORPHANED_STAGING_HOURS <= 0:
    raise ValueError("ORPHANED_STAGING_HOURS must be positive.")
if TEMP_EXPORT_MAX_AGE_MINUTES <= 0:
    raise ValueError("TEMP_EXPORT_MAX_AGE_MINUTES must be positive.")

MAX_UPLOAD_SIZE_MB = int(os.environ.get("MAX_UPLOAD_SIZE_MB", "200"))

if MAX_UPLOAD_SIZE_MB <= 0:
    raise ValueError("Upload size limit must be positive.")

MAX_UPLOAD_SIZE_BYTES = MAX_UPLOAD_SIZE_MB * 1024 * 1024

# Authentication, quota, and automatic expiration settings.
APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
DAILY_UPLOAD_LIMIT = int(os.environ.get("DAILY_UPLOAD_LIMIT", "5"))
UPLOAD_EXPIRY_HOURS = int(os.environ.get("UPLOAD_EXPIRY_HOURS", "24"))
SESSION_EXPIRY_HOURS = int(os.environ.get("SESSION_EXPIRY_HOURS", str(24 * 7)))
SESSION_COOKIE_NAME = os.environ.get("SESSION_COOKIE_NAME", "dq_session")
ACCESS_COOKIE_NAME = os.environ.get("ACCESS_COOKIE_NAME", "dq_access")
REFRESH_COOKIE_NAME = os.environ.get("REFRESH_COOKIE_NAME", "dq_refresh")
CSRF_COOKIE_NAME = os.environ.get("CSRF_COOKIE_NAME", "dq_csrf")

# JWT authentication configuration.
_ALLOWED_JWT_ALGORITHMS = {"HS256", "HS384", "HS512"}
JWT_ALGORITHM = os.environ.get("JWT_ALGORITHM", "HS256").strip().upper()
if JWT_ALGORITHM not in _ALLOWED_JWT_ALGORITHMS:
    raise ValueError(f"Unsupported JWT_ALGORITHM: '{JWT_ALGORITHM}'.")

JWT_ISSUER = os.environ.get("JWT_ISSUER", "data-quality-api").strip() or "data-quality-api"
JWT_AUDIENCE = os.environ.get("JWT_AUDIENCE", "data-quality-web").strip() or "data-quality-web"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.environ.get("ACCESS_TOKEN_EXPIRE_MINUTES", "15"))
REFRESH_TOKEN_EXPIRE_DAYS = int(os.environ.get("REFRESH_TOKEN_EXPIRE_DAYS", "7"))

if ACCESS_TOKEN_EXPIRE_MINUTES <= 0:
    raise ValueError("ACCESS_TOKEN_EXPIRE_MINUTES must be positive.")
if REFRESH_TOKEN_EXPIRE_DAYS <= 0:
    raise ValueError("REFRESH_TOKEN_EXPIRE_DAYS must be positive.")

_raw_jwt_secret = os.environ.get("JWT_SECRET_KEY", "").strip()
if IS_PRODUCTION:
    if not _raw_jwt_secret or len(_raw_jwt_secret) < 32:
        raise ValueError(
            "JWT_SECRET_KEY must be set to a random secret of at least 32 characters in production."
        )
    JWT_SECRET_KEY = _raw_jwt_secret
elif _raw_jwt_secret:
    if len(_raw_jwt_secret) < 32:
        raise ValueError("JWT_SECRET_KEY must be at least 32 characters long.")
    JWT_SECRET_KEY = _raw_jwt_secret
else:
    import logging as _logging
    import secrets as _secrets

    JWT_SECRET_KEY = _secrets.token_urlsafe(48)
    _logging.getLogger(__name__).warning(
        "JWT_SECRET_KEY is not set; using an ephemeral development secret. "
        "Tokens will be invalidated on server restart."
    )
CLEANUP_INTERVAL_SECONDS = float(os.environ.get("CLEANUP_INTERVAL_SECONDS", str(15 * 60)))
AUTH_RATE_LIMIT_MAX_ATTEMPTS = int(os.environ.get("AUTH_RATE_LIMIT_MAX_ATTEMPTS", "20"))
AUTH_RATE_LIMIT_WINDOW_SECONDS = int(os.environ.get("AUTH_RATE_LIMIT_WINDOW_SECONDS", "60"))

if DAILY_UPLOAD_LIMIT <= 0:
    raise ValueError("DAILY_UPLOAD_LIMIT must be positive.")
if UPLOAD_EXPIRY_HOURS <= 0:
    raise ValueError("UPLOAD_EXPIRY_HOURS must be positive.")
if SESSION_EXPIRY_HOURS <= 0:
    raise ValueError("SESSION_EXPIRY_HOURS must be positive.")
if CLEANUP_INTERVAL_SECONDS <= 0:
    raise ValueError("CLEANUP_INTERVAL_SECONDS must be positive.")

# XLSX decompression bomb protection limits.
MAX_XLSX_UNCOMPRESSED_MB = int(os.environ.get("MAX_XLSX_UNCOMPRESSED_MB", "200"))
MAX_XLSX_MEMBER_UNCOMPRESSED_MB = int(os.environ.get("MAX_XLSX_MEMBER_UNCOMPRESSED_MB", "100"))
MAX_XLSX_MEMBERS = int(os.environ.get("MAX_XLSX_MEMBERS", "10000"))
MAX_XLSX_COMPRESSION_RATIO = float(os.environ.get("MAX_XLSX_COMPRESSION_RATIO", "100.0"))

if MAX_XLSX_UNCOMPRESSED_MB <= 0:
    raise ValueError("MAX_XLSX_UNCOMPRESSED_MB must be positive.")
if MAX_XLSX_MEMBER_UNCOMPRESSED_MB <= 0:
    raise ValueError("MAX_XLSX_MEMBER_UNCOMPRESSED_MB must be positive.")
if MAX_XLSX_MEMBERS <= 0:
    raise ValueError("MAX_XLSX_MEMBERS must be positive.")
if MAX_XLSX_COMPRESSION_RATIO <= 0:
    raise ValueError("MAX_XLSX_COMPRESSION_RATIO must be positive.")

MAX_XLSX_UNCOMPRESSED_BYTES = MAX_XLSX_UNCOMPRESSED_MB * 1024 * 1024
MAX_XLSX_MEMBER_UNCOMPRESSED_BYTES = MAX_XLSX_MEMBER_UNCOMPRESSED_MB * 1024 * 1024

ALLOWED_UPLOAD_EXTENSIONS = {
    ".csv",
    ".xlsx",
    ".json",
}

UPLOAD_CHUNK_SIZE = 1024 * 1024

PREVIEW_DEFAULT_LIMIT = 5
PREVIEW_MAX_LIMIT = 100

_DEFAULT_ORIGINS = (
    "http://localhost:5173,"
    "http://127.0.0.1:5173,"
    "http://localhost:3000,"
    "http://127.0.0.1:3000"
)


def validate_cors_origins(origins: list[str], is_production: bool) -> list[str]:
    if is_production:
        for origin in origins:
            if origin == "*":
                raise ValueError("Wildcard CORS origin '*' is not permitted in production.")
            if not origin.lower().startswith("https://"):
                raise ValueError(
                    f"CORS origin '{origin}' must use HTTPS in production."
                )
    return origins


ALLOWED_ORIGINS = validate_cors_origins(
    [
        origin.strip()
        for origin in os.environ.get("CORS_ALLOWED_ORIGINS", _DEFAULT_ORIGINS).split(",")
        if origin.strip()
    ],
    is_production=IS_PRODUCTION,
)

CORS_ALLOW_CREDENTIALS = _parse_bool(
    os.environ.get("CORS_ALLOW_CREDENTIALS"),
    default=True,
)
CORS_ALLOWED_METHODS = ["GET", "POST", "OPTIONS"]
CORS_ALLOWED_HEADERS = ["Content-Type", "Accept", "Origin", "X-CSRF-Token"]


class Settings(BaseSettings):

    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_name: str = "etl_engine"
    db_user: str = "etl_user"
    db_password: str

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / "backend" / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()