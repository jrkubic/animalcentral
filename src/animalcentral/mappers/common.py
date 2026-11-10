"""Pure helpers shared by all mappers. No database or network access here."""
from __future__ import annotations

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

    def extend(self, other: "Mapped") -> None:
        for name in ("study", "individual", "tag", "deployment", "event"):
            getattr(self, name).extend(getattr(other, name))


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
        raise ValueError(f"time range, not a single timestamp: {text!r}")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text.lower() in _BLANK:
        return None
    return float(text)


def point_wkt(lon: Any, lat: Any) -> str:
    x, y = to_float(lon), to_float(lat)
    if x is None or y is None:
        raise ValueError(f"missing coordinate: lon={lon!r} lat={lat!r}")
    if not (-180 <= x <= 180 and -90 <= y <= 90):
        raise ValueError(f"coordinate out of range: lon={x} lat={y}")
    return f"POINT({x} {y})"


def envelope_wkt(min_lon: Any, min_lat: Any, max_lon: Any, max_lat: Any) -> str | None:
    vals = [to_float(v) for v in (min_lon, min_lat, max_lon, max_lat)]
    if any(v is None for v in vals):
        return None
    x0, y0, x1, y1 = vals
    if x0 == x1 and y0 == y1:
        return point_wkt(x0, y0)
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
