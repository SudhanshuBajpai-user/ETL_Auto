import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.app.api.router import api_router
from backend.app.core import config
from backend.app.core.logging_config import setup_logging
from backend.app.database.connection import engine
from backend.app.database.init_db import initialize_pg_schema
from backend.app.services.job_store import initialize_database, recover_interrupted_jobs
from backend.app.services.job_worker import job_worker
from backend.app.services.process_lock import WorkerProcessLock, get_worker_lock_path
from backend.app.services.retention_service import ExpiryCleanupScheduler

setup_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage single-worker lock, PostgreSQL schema, job DB recovery, worker, and expiry scheduler.

    NOTE: This in-process worker architecture supports a single Uvicorn worker process only.
    """
    lock = WorkerProcessLock(get_worker_lock_path(config.JOBS_DB_PATH))
    lock.acquire()
    cleanup_scheduler = ExpiryCleanupScheduler()
    try:
        try:
            await initialize_pg_schema()
        except Exception:
            logger.exception("PostgreSQL schema initialization failed during startup.")
            raise
        initialize_database()
        recover_interrupted_jobs()
        job_worker.start()
        cleanup_scheduler.start()
        yield
    finally:
        cleanup_scheduler.stop()
        try:
            job_worker.stop()
        finally:
            await engine.dispose()
            lock.release()


app = FastAPI(
    title="Data quality",
    description="Automated data quality, cleaning, and exploratory data analysis API.",
    version="0.1.0",
    docs_url="/docs" if config.ENABLE_API_DOCS else None,
    redoc_url="/redoc" if config.ENABLE_API_DOCS else None,
    openapi_url="/openapi.json" if config.ENABLE_API_DOCS else None,
    lifespan=lifespan,
)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

    if config.IS_PRODUCTION:
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        is_https = request.url.scheme == "https" or forwarded_proto == "https"
        if is_https:
            response.headers.setdefault(
                "Strict-Transport-Security",
                "max-age=31536000; includeSubDomains",
            )
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_credentials=config.CORS_ALLOW_CREDENTIALS,
    allow_methods=config.CORS_ALLOWED_METHODS,
    allow_headers=config.CORS_ALLOWED_HEADERS,
)

app.include_router(api_router)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception(
        "Unhandled exception for %s %s",
        request.method,
        request.url.path,
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "An internal server error occurred."},
    )


@app.get("/", tags=["Root"])
async def root():
    return {"message": "Welcome to the party"}
