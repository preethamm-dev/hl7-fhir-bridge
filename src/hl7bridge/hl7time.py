"""HL7 timestamps to FHIR date and dateTime.

HL7 v2 writes times as digits with optional precision and an optional offset:

    2026            year only
    20261215        a date
    202612150930    to the minute
    20261215093012.5+0530

FHIR uses ISO 8601 with dashes and colons, keeps the same precision for
dates, and requires a time zone whenever a time of day is present. When an
HL7 timestamp has a time but no offset, the bridge applies the configured
default (``+05:30``, India Standard Time). ADR 0006 explains that choice.
"""

from __future__ import annotations

import re

_DTM = re.compile(
    r"(?P<y>\d{4})(?:(?P<mo>\d{2})(?:(?P<d>\d{2})"
    r"(?:(?P<h>\d{2})(?:(?P<mi>\d{2})(?:(?P<s>\d{2})(?:\.(?P<f>\d{1,4}))?)?)?)?)?)?"
    r"(?P<tz>[+-]\d{4})?\Z"
)


def _match(value: str) -> re.Match | None:
    return _DTM.match(value.strip()) if value else None


def to_fhir_date(value: str) -> str | None:
    """Date part only, at the precision given (YYYY, YYYY-MM or YYYY-MM-DD)."""
    m = _match(value)
    if not m:
        return None
    out = m["y"]
    if m["mo"]:
        out += f"-{m['mo']}"
        if m["d"]:
            out += f"-{m['d']}"
    return out


def to_fhir_datetime(value: str, default_tz: str = "+05:30") -> str | None:
    """A FHIR dateTime. Returns None for empty or malformed input."""
    m = _match(value)
    if not m:
        return None
    if not m["h"]:
        return to_fhir_date(value)
    seconds = m["s"] or "00"
    fraction = f".{m['f']}" if m["f"] else ""
    tz = default_tz
    if m["tz"]:
        tz = f"{m['tz'][:3]}:{m['tz'][3:]}"
    minute = m["mi"] or "00"
    return f"{m['y']}-{m['mo']}-{m['d']}T{m['h']}:{minute}:{seconds}{fraction}{tz}"


def to_fhir_instant(value: str, default_tz: str = "+05:30") -> str | None:
    """A FHIR instant needs at least seconds; anything less precise is not an instant."""
    m = _match(value)
    if not m or not m["s"]:
        return None
    return to_fhir_datetime(value, default_tz)
