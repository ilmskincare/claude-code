"""Missing-data representation and the imputation guard.

Spec section 3.3: a missing value is represented as ``None`` and rendered as
``BLANK`` in all output. Imputation is prohibited. Any module that cannot
compute a value must emit ``BLANK`` and a reason code, never a default.

The reason code is the whole point. ``BLANK`` on its own tells a reader that a
figure is absent; ``BLANK`` with ``NOT_TESTED`` tells them why, and that is the
difference between an argument from absence and an argument from silence.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Final

BLANK: Final[str] = "BLANK"


class Reason(str, Enum):
    """Why a value is absent. Extend rather than reuse an approximate code."""

    NOT_SUPPLIED = "NOT_SUPPLIED"            # the source file did not carry it
    NOT_TESTED = "NOT_TESTED"                # the test was not taken
    OUTSIDE_THRESHOLD = "OUTSIDE_THRESHOLD"  # tested, outside vendor threshold
    NOT_AVAILABLE = "NOT_AVAILABLE"          # record set does not survive
    NOT_DONE = "NOT_DONE"                    # not searched / not attempted
    NO_RESULT = "NO_RESULT"                  # searched, nothing found
    NOT_COMPUTABLE = "NOT_COMPUTABLE"        # inputs absent or out of domain
    NOT_RESOLVED = "NOT_RESOLVED"            # no run-time authority to resolve
    PLATFORM_LACKS_FIELD = "PLATFORM_LACKS_FIELD"
    OUT_OF_TABLE = "OUT_OF_TABLE"            # outside the reference table range
    TOOL_ABSENT = "TOOL_ABSENT"              # external dependency not installed
    ZERO_INFLATED = "ZERO_INFLATED"          # quantile falls inside a point mass at zero


@dataclass(frozen=True)
class Missing:
    """An absent value carrying its reason. Renders as ``BLANK``."""

    reason: Reason
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial
        return BLANK

    def __bool__(self) -> bool:
        # Guards against ``value or default`` quietly substituting a default.
        raise TypeError(
            "Missing has no truth value: handle it explicitly rather than "
            "falling through to a default (spec 3.3 prohibits imputation)."
        )


def is_missing(value: Any) -> bool:
    return value is None or isinstance(value, Missing)


def render(value: Any, *, places: int | None = None) -> str:
    """Render a value for output. Anything absent renders as ``BLANK``."""
    if is_missing(value):
        return BLANK
    if isinstance(value, float) and places is not None:
        return f"{value:.{places}f}"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def reason_of(value: Any, default: Reason = Reason.NOT_SUPPLIED) -> str:
    """The reason code accompanying an absent value."""
    if isinstance(value, Missing):
        return value.reason.value
    if value is None:
        return default.value
    return ""


def parse_optional_float(raw: str | None, *, reason: Reason = Reason.NOT_SUPPLIED):
    """Parse a float from a source field, or return ``Missing``.

    Never returns 0.0 for an unparseable or empty field: a zero is a
    measurement and an absence is not.

    ``nan``, ``inf`` and an overflowing literal such as ``1e999`` all satisfy
    ``float()``, and a negative figure parses too. None of them is a shared-DNA
    measurement, a count or a position, which is everything this is used for,
    and a NaN compares false with every threshold, so it used to fall through
    the bands and be scored. They are absent values with a reason, like any
    other field that cannot be read.
    """
    if raw is None:
        return Missing(reason)
    text = raw.strip()
    if text == "" or text.upper() == BLANK or text == "-":
        return Missing(reason, detail=f"source field {text!r}")
    try:
        value = float(text.replace(",", ""))
    except ValueError:
        return Missing(Reason.NOT_COMPUTABLE, detail=f"unparseable {text!r}")
    if not math.isfinite(value):
        return Missing(Reason.NOT_COMPUTABLE, detail=f"not a finite number: {text!r}")
    if value < 0:
        return Missing(Reason.NOT_COMPUTABLE, detail=f"negative figure: {text!r}")
    return value


def parse_optional_int(raw: str | None, *, reason: Reason = Reason.NOT_SUPPLIED):
    value = parse_optional_float(raw, reason=reason)
    if isinstance(value, Missing):
        return value
    return int(value)


def require(value: Any, field: str):
    """Assert a value is present, naming the field if it is not."""
    if is_missing(value):
        raise ValueError(f"{field} is BLANK ({reason_of(value)}) and is required here")
    return value
