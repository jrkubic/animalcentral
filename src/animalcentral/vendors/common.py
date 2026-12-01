"""Shared by the vendor parsers: header lookup by name, number parsing and the normalised fix.

A parser turns one vendor file into `Parsed`: the fixes, how many data rows it read, and why it left rows out.
Every fix is a dict with tag, ts (aware UTC datetime), lon, lat, sensor (argos | gps), lc (Argos class or None),
error_m (best single error radius in metres, or None), fix_type (the vendor's own word) and extras (other useful
columns, JSON-safe). See docs/vendor-formats.md for the formats.
"""
from __future__ import annotations

import csv
import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterator

PLACEHOLDERS = {"", "?", "nan", "null", "none", "n/a", "na"}


def norm(header: str) -> str:
    """Header names compared case- and space-insensitively, because vendors change capitalisation over the years."""
    return " ".join(header.replace("﻿", "").strip().lower().split())


def num(value: Any) -> float | None:
    """A finite float, or None for blanks and placeholders such as DIAG's '?'."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in PLACEHOLDERS or set(text) == {"?"}:
        return None
    try:
        result = float(text)
    except ValueError:
        return None
    return result if math.isfinite(result) else None


def positive(value: Any) -> float | None:
    """Error radii and axes: CLS writes 0.0 when it has no estimate, so zero means missing, not perfect."""
    x = num(value)
    return x if x is not None and x > 0 else None


def lon180(lon: float) -> float:
    """Longitudes in the 0-360 convention (some Argos products) become -180..180."""
    return lon - 360 if lon > 180 else lon


class Table:
    """Column lookup by header name. A repeated name (Argos sensor groups, Lotek's second Longitude) maps to its
    first column, which is the primary one in every layout we know."""

    def __init__(self, header: list[str]):
        self.index: dict[str, int] = {}
        for i, name in enumerate(header):
            self.index.setdefault(norm(name), i)

    def has(self, *names: str) -> bool:
        return all(norm(n) in self.index for n in names)

    def get(self, row: list[str], *names: str) -> str | None:
        """The first of `names` that the header has, stripped; None when absent or blank."""
        for name in names:
            i = self.index.get(norm(name))
            if i is not None:
                value = row[i].strip() if i < len(row) else ""
                return value or None
        return None


def split_table(text: str, is_header: Callable[[set[str]], bool], delimiter: str = ","
                ) -> tuple[list[list[str]], Table, Iterator[list[str]]]:
    """(preamble rows, header, data rows). Lines before the header (comma-only lines in old WC files, Lotek's
    'Product ID:' block) are returned as the preamble. Blank data rows are skipped."""
    reader = csv.reader(text.splitlines(), delimiter=delimiter)
    preamble: list[list[str]] = []
    for cells in reader:
        if is_header({norm(c) for c in cells}):
            def data(reader=reader) -> Iterator[list[str]]:
                for row in reader:
                    if any(c.strip() for c in row):
                        yield row
            return preamble, Table(cells), data()
        preamble.append(cells)
    raise ValueError("no header row found")


def json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


@dataclass
class Parsed:
    fixes: list[dict[str, Any]] = field(default_factory=list)
    rows: int = 0  # data rows (or messages, or DIAG records) read
    skipped: Counter = field(default_factory=Counter)  # reason -> rows left out

    def skip(self, reason: str) -> None:
        self.skipped[reason] += 1

    def add(self, *, tag: Any, ts: datetime, lon: Any, lat: Any, sensor: str, fix_type: str, lc: str | None = None,
            error_m: float | None = None, extras: dict[str, Any] | None = None, ident: str | None = None) -> bool:
        """Append a fix, or count why not. Returns True when it was added. `ident` is the vendor's own id for the
        location (a Kinéis dopplerLocId), when it has one: the import keys the fix on it."""
        x, y = num(lon), num(lat)
        if x is None or y is None:
            self.skip("no position")
            return False
        x = lon180(x)
        if not (-180 <= x <= 180 and -90 <= y <= 90):
            self.skip("position out of range")
            return False
        if x == 0 and y == 0:  # several vendors write 0,0 for "no fix"
            self.skip("position 0,0")
            return False
        fix = {"tag": str(tag), "ts": ts, "lon": x, "lat": y, "sensor": sensor, "lc": lc or None, "error_m": error_m,
               "fix_type": fix_type, "extras": {k: v for k, v in (extras or {}).items() if v is not None}}
        if ident:
            fix["ident"] = ident
        self.fixes.append(fix)
        return True
