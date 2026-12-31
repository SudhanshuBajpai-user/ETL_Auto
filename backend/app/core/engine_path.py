import sys

from backend.app.core.config import ENGINE_ROOT


def ensure_engine_path() -> None:
    """Ensure ETL_processing/ is on sys.path so existing engine modules resolve
    their internal imports cleanly regardless of the working directory.
    """
    engine_path = str(ENGINE_ROOT.resolve())
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)
