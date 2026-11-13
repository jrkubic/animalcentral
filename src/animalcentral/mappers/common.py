"""Pure helpers shared by all mappers. No database or network access here."""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

Row = dict[str, Any]


@dataclass
class Mapped:
    """Canonical rows produced from one or more raw records."""

    study: list[Row] = field(default_factory=list)
    individual: list[Row] = field(default_factory=list)
    tag: list[Row] = field(default_factory=list)
    deployment: list[Row] = field(default_factory=list)
    event: list[Row] = field(default_factory=list)
    # Parent tables whose rows are authoritative: written as given (a None clears a stored value) instead of merged.
    overwrite: set[str] = field(default_factory=set)

    def extend(self, other: "Mapped") -> None:
        for name in ("study", "individual", "tag", "deployment", "event"):
            getattr(self, name).extend(getattr(other, name))
        self.overwrite |= other.overwrite


_BLANK = {"", "nan", "nat", "none", "null"}


def parse_ts(value: Any) -> datetime | None:
    """Parse a source timestamp and return it in UTC. Values without a zone are treated as UTC,
    which is what every phase-1 source documents."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _BLANK:
        return None
    if "/" in text:
        raise ValueError(f"not a single ISO timestamp: {text!r}")
    parsed = datetime.fromisoformat(text.upper().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        text = str(value).strip()
        if text.lower() in _BLANK:
            return None
        result = float(text)
    return result if math.isfinite(result) else None


def point_wkt(lon: Any, lat: Any) -> str:
    x, y = to_float(lon), to_float(lat)
    if x is None or y is None:
        raise ValueError(f"missing coordinate: lon={lon!r} lat={lat!r}")
    if not (-180 <= x <= 180 and -90 <= y <= 90):
        raise ValueError(f"coordinate out of range: lon={x} lat={y}")
    return f"POINT({x} {y})"


def envelope_wkt(min_lon: Any, min_lat: Any, max_lon: Any, max_lat: Any) -> str | None:
    """Bounding box as WKT. Returns None for a missing or invalid extent rather than raising,
    so one bad extent never quarantines a whole study (the footprint is filled from events later)."""
    vals = [to_float(v) for v in (min_lon, min_lat, max_lon, max_lat)]
    if any(v is None for v in vals):
        return None
    x0, y0, x1, y1 = vals
    if not all(-180 <= x <= 180 for x in (x0, x1)) or not all(-90 <= y <= 90 for y in (y0, y1)):
        return None
    if x0 > x1 or y0 > y1:
        return None
    if x0 == x1 and y0 == y1:
        return point_wkt(x0, y0)
    if x0 == x1 or y0 == y1:
        return f"LINESTRING({x0} {y0},{x1} {y1})"
    return f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))"


def contact(name: str | None, email: str | None) -> str | None:
    name, email = (name or "").strip(), (email or "").strip()
    if name and email:
        return f"{name} <{email}>"
    return name or email or None


def require(value: Any, what: str) -> Any:
    if value is None or value == "":
        raise ValueError(f"missing {what}")
    return value
