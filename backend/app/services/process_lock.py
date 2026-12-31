import logging
import os
from pathlib import Path
from typing import TextIO

logger = logging.getLogger(__name__)


class WorkerLockError(RuntimeError):
    """Raised when another live process already owns the background worker lock."""


class WorkerProcessLock:
    """OS-backed exclusive non-blocking lock enforcing a single job-worker process.

    Uses msvcrt.locking on Windows and fcntl.flock on POSIX so the OS kernel
    automatically releases the lock if the owning process terminates abnormally.
    Stale lock files never permanently block startup.
    """

    def __init__(self, lock_path: Path):
        self.lock_path = Path(lock_path).resolve()
        self._handle: TextIO | None = None

    @property
    def is_acquired(self) -> bool:
        return self._handle is not None

    def acquire(self) -> None:
        if self._handle is not None:
            return

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Open in a+ mode without truncating so an existing holder's PID stays intact.
        handle = self.lock_path.open("a+", encoding="utf-8")
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                # Lock 1 byte at offset 0 (works even on an empty file on Windows).
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            # Write current PID for diagnostics only (ownership is enforced by OS lock).
            handle.seek(0)
            handle.truncate(0)
            handle.write(str(os.getpid()))
            handle.flush()
            self._handle = handle
            logger.info("Acquired single-worker process lock at %s (pid=%d).", self.lock_path, os.getpid())
        except OSError as exc:
            handle.close()
            raise WorkerLockError(
                f"Another backend worker process already owns the lock '{self.lock_path.name}'. "
                "This in-process job worker architecture supports only a single Uvicorn worker process."
            ) from exc

    def release(self) -> None:
        if self._handle is None:
            return

        handle = self._handle
        self._handle = None
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            logger.warning("Failed to explicitly unlock %s; OS will release on close.", self.lock_path)
        finally:
            handle.close()
            logger.info("Released single-worker process lock at %s.", self.lock_path)


def get_worker_lock_path(jobs_db_path: Path) -> Path:
    db_path = Path(jobs_db_path).resolve()
    return db_path.parent / f"{db_path.name}.worker.lock"
