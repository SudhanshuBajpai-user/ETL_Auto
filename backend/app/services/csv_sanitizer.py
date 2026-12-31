import math
import re
from decimal import Decimal
from typing import Any

# Leading characters that Excel, LibreOffice Calc, and Google Sheets may
# interpret as formula triggers or control prefixes (OWASP CSV Injection).
_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# Matches legitimate signed/unsigned decimal integers, floats, and scientific
# notation (e.g. -5, -10.5, 0, +3.14, 1e-5) without allowing formula operators.
_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def is_safe_numeric_string(value: str) -> bool:
    """Return True if value is strictly a finite numeric literal string."""
    if not value:
        return False
    if value[0] in ("\t", "\r") or value[-1] in ("\t", "\r"):
        return False
    stripped = value.strip()
    if not stripped or stripped != value:
        # Reject leading/trailing whitespace around signed tokens such as " -1+1".
        return False
    if not _NUMERIC_RE.fullmatch(stripped):
        return False
    try:
        num = float(stripped)
    except ValueError:
        return False
    return math.isfinite(num)


def sanitize_csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula-injection payloads in untrusted CSV cells.

    Strategy:
    - Leaves None, booleans, ints, floats, and Decimals untouched.
    - Leaves empty strings and legitimate finite numeric strings (e.g. '-5', '-10.5', '0') untouched.
    - Leaves ordinary strings, Unicode text, and strings with formula characters only
      in the middle (e.g. 'user@example.com', 'a=b') untouched.
    - Prefixes a single apostrophe (') before any string starting with '=', '+', '-',
      '@', tab ('\\t'), or carriage return ('\\r'), or starting with those characters
      after leading whitespace.
    """
    if value is None:
        return None
    if isinstance(value, (bool, int, float, Decimal)):
        return value
    if not isinstance(value, str):
        return value
    if not value:
        return value

    # Tab or CR at index 0 is always neutralized before numeric checks.
    if value[0] in ("\t", "\r"):
        return f"'{value}"

    if is_safe_numeric_string(value):
        return value

    if value[0] in _DANGEROUS_PREFIXES:
        return f"'{value}"

    stripped = value.lstrip()
    if stripped and stripped[0] in _DANGEROUS_PREFIXES:
        return f"'{value}"

    return value
