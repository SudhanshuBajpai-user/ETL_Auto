import asyncio
import logging

from sqlalchemy import text

from backend.app.database.base import Base
from backend.app.database.connection import engine
from backend.app.database import models  # noqa: F401 — ensure ORM metadata is registered

logger = logging.getLogger(__name__)


_JWT_SESSION_MIGRATIONS = [
    "ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS auth_scheme TEXT NOT NULL DEFAULT 'opaque';",
    "ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS family_id UUID NULL;",
    "ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS refresh_jti TEXT NULL;",
    "ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS previous_token_hash TEXT NULL;",
    "ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS rotated_at TIMESTAMPTZ NULL;",
    "ALTER TABLE user_sessions ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMPTZ NULL;",
    "CREATE INDEX IF NOT EXISTS ix_user_sessions_family_id ON user_sessions (family_id);",
    "CREATE INDEX IF NOT EXISTS ix_user_sessions_refresh_jti ON user_sessions (refresh_jti);",
    """
    CREATE INDEX IF NOT EXISTS idx_uploads_user_active_uploaded
    ON uploads (user_id, uploaded_at DESC)
    WHERE expired_cleaned_at IS NULL AND status != 'expired';
    """,
    # Safely revoke any legacy opaque sessions so they cannot be treated as JWT refresh sessions.
    """
    UPDATE user_sessions
    SET revoked_at = NOW()
    WHERE auth_scheme = 'opaque' AND revoked_at IS NULL;
    """,
]


async def migrate_user_sessions_for_jwt(conn) -> None:
    """Apply safe, idempotent schema upgrades for JWT refresh sessions."""
    for stmt in _JWT_SESSION_MIGRATIONS:
        await conn.execute(text(stmt))


async def initialize_pg_schema() -> None:
    """Create PostgreSQL tables idempotently and apply safe JWT session migrations."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await migrate_user_sessions_for_jwt(conn)
    logger.info("PostgreSQL schema initialized and migrated successfully.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(initialize_pg_schema())
