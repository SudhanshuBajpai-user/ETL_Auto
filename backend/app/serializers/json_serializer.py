from __future__ import annotations

import base64
import math
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

import numpy as np
import plotly.graph_objects as go


def _decode_plotly_bdata(value: Any) -> Any:
    """Decode Plotly 6+/7+ binary array dicts ({'dtype', 'bdata', optional 'shape'})
    into plain Python lists so figure JSON is directly readable by any frontend.
    """
    if isinstance(value, dict):
        if "bdata" in value and "dtype" in value and set(value.keys()) <= {"bdata", "dtype", "shape"}:
            raw = base64.b64decode(value["bdata"])
            arr = np.frombuffer(raw, dtype=np.dtype(value["dtype"]))
            if "shape" in value:
                shape_val = value["shape"]
                if isinstance(shape_val, str):
                    shape = tuple(int(dim.strip()) for dim in shape_val.split(","))
                else:
                    shape = tuple(shape_val)
                arr = arr.reshape(shape)
            return arr.tolist()
        return {k: _decode_plotly_bdata(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode_plotly_bdata(item) for item in value]
    return value


def _sanitize_float(value: float) -> float | None:
    """Convert non-finite floats (NaN, Infinity, -Infinity) to None."""
    if not math.isfinite(value):
        return None
    return value


def to_json_compatible(value: Any) -> Any:
    """Recursively convert Python, NumPy, Plotly, datetime, and Decimal values
    into strict JSON-compatible structures (safe with json.dumps(..., allow_nan=False)).

    Raises TypeError for unsupported object types instead of falling back to str().
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value

    if isinstance(value, np.bool_):
        return bool(value)

    if isinstance(value, np.integer):
        return int(value)

    if isinstance(value, np.floating):
        return _sanitize_float(float(value))

    if isinstance(value, float):
        return _sanitize_float(float(value))

    if isinstance(value, go.Figure):
        return to_json_compatible(_decode_plotly_bdata(value.to_plotly_json()))

    if isinstance(value, np.ndarray):
        return to_json_compatible(value.tolist())

    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        return float(value)

    if isinstance(value, (datetime, date, time)):
        return value.isoformat()

    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                if isinstance(key, (int, float, bool, np.integer, np.floating, np.bool_)) or key is None:
                    normalized_key = str(to_json_compatible(key))
                else:
                    raise TypeError(
                        f"Unsupported dictionary key type for JSON serialization: {type(key).__name__}"
                    )
            else:
                normalized_key = key
            result[normalized_key] = to_json_compatible(item)
        return result

    if isinstance(value, (list, tuple)):
        return [to_json_compatible(item) for item in value]

    raise TypeError(
        f"Object of type {type(value).__name__} is not JSON serializable"
    )
