import json
from datetime import date, datetime, time, timezone
from decimal import Decimal

import numpy as np
import plotly.graph_objects as go
import pytest

from backend.app.serializers.json_serializer import to_json_compatible


def _strict_dumps(payload) -> str:
    return json.dumps(payload, allow_nan=False)


def test_normal_dicts_lists_and_primitives():
    data = {
        "string": "hello",
        "int": 42,
        "float": 3.14,
        "bool": True,
        "none": None,
        "list": [1, "two", 3.0],
        "tuple": (4, 5),
    }
    result = to_json_compatible(data)
    assert result == {
        "string": "hello",
        "int": 42,
        "float": 3.14,
        "bool": True,
        "none": None,
        "list": [1, "two", 3.0],
        "tuple": [4, 5],
    }
    _strict_dumps(result)


def test_numpy_scalars():
    data = {
        "int64": np.int64(7),
        "int32": np.int32(-3),
        "float64": np.float64(2.5),
        "float32": np.float32(1.25),
        "bool_true": np.bool_(True),
        "bool_false": np.bool_(False),
    }
    result = to_json_compatible(data)
    assert type(result["int64"]) is int
    assert result["int64"] == 7
    assert type(result["int32"]) is int
    assert result["int32"] == -3
    assert type(result["float64"]) is float
    assert result["float64"] == 2.5
    assert type(result["float32"]) is float
    assert result["float32"] == 1.25
    assert result["bool_true"] is True
    assert result["bool_false"] is False
    _strict_dumps(result)


def test_numpy_arrays():
    arr_1d = np.array([1, 2, 3])
    arr_2d = np.array([[1.0, np.nan], [np.inf, -np.inf]])

    result = to_json_compatible({"arr_1d": arr_1d, "arr_2d": arr_2d})
    assert result == {
        "arr_1d": [1, 2, 3],
        "arr_2d": [[1.0, None], [None, None]],
    }
    _strict_dumps(result)


def test_plotly_figure():
    fig = go.Figure(
        data=[go.Bar(x=["A", "B"], y=np.array([10, 20]))],
        layout=go.Layout(title="Sample Chart"),
    )
    result = to_json_compatible(fig)
    assert isinstance(result, dict)
    assert "data" in result
    assert "layout" in result
    assert result["layout"]["title"]["text"] == "Sample Chart"
    assert result["data"][0]["y"] == [10, 20]
    _strict_dumps(result)


def test_datetime_date_time_and_decimal():
    data = {
        "dt": datetime(2026, 12, 27, 9, 55, 0, tzinfo=timezone.utc),
        "d": date(2026, 12, 27),
        "t": time(9, 55, 12),
        "dec": Decimal("12.34"),
        "dec_nan": Decimal("NaN"),
        "dec_inf": Decimal("Infinity"),
    }
    result = to_json_compatible(data)
    assert result["dt"] == "2026-12-27T09:55:00+00:00"
    assert result["d"] == "2026-12-27"
    assert result["t"] == "09:55:12"
    assert result["dec"] == 12.34
    assert result["dec_nan"] is None
    assert result["dec_inf"] is None
    _strict_dumps(result)


def test_non_finite_floats():
    data = {
        "nan": float("nan"),
        "inf": float("inf"),
        "neg_inf": float("-inf"),
        "np_nan": np.float64("nan"),
        "np_inf": np.float64("inf"),
        "np_neg_inf": np.float64("-inf"),
    }
    result = to_json_compatible(data)
    assert result == {
        "nan": None,
        "inf": None,
        "neg_inf": None,
        "np_nan": None,
        "np_inf": None,
        "np_neg_inf": None,
    }
    _strict_dumps(result)


def test_nested_combinations():
    fig = go.Figure(data=[go.Scatter(x=[1, 2], y=[np.nan, 4.5])])
    nested = {
        "meta": {
            "created": date(2026, 1, 1),
            "counts": (np.int64(1), np.int64(2)),
        },
        "values": [
            {"score": Decimal("99.5"), "bad": float("inf")},
            {"arr": np.array([1.5, float("-inf")])},
        ],
        "figures": {"chart": fig},
    }
    result = to_json_compatible(nested)
    assert result["meta"]["created"] == "2026-01-01"
    assert result["meta"]["counts"] == [1, 2]
    assert result["values"][0] == {"score": 99.5, "bad": None}
    assert result["values"][1] == {"arr": [1.5, None]}
    assert isinstance(result["figures"]["chart"], dict)
    _strict_dumps(result)


def test_unsupported_objects_raise_type_error():
    class CustomObj:
        pass

    with pytest.raises(TypeError, match="CustomObj"):
        to_json_compatible(CustomObj())

    with pytest.raises(TypeError, match="set"):
        to_json_compatible({1, 2, 3})

    with pytest.raises(TypeError, match="CustomObj"):
        to_json_compatible({"nested": [CustomObj()]})
