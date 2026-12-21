"""Shared by the vendor parsers: header lookup by name, number parsing and the normalised fix.

A parser turns one vendor file into `Parsed`: the fixes, how many data rows it read, and why it left rows out.
Every fix is a dict with tag, ts (aware UTC datetime), lon, lat, sensor (argos | gps), lc (Argos class or None),
error_m (best single error radius in metres, or None), fix_type (the vendor's own word) and extras (other useful
columns, JSON-safe). See docs/vendor-formats.md for the formats.
"""
from __future__ import annotations

import csv
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from animalcentral.mappers.common import parse_ts

PLACEHOLDERS = {"", "?", "nan", "null", "none", "n/a", "na"}
# Dates as Excel or a Windows locale writes them (Lotek, GPS Plus X): D/M/Y or M/D/Y, dotted D.M.Y, 12-hour times.
NUMERIC = re.compile(r"^(\d{1,2})[/.](\d{1,2})[/.](\d{4}|\d{2})"
                     r"(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?\s*([AaPp][Mm])?)?$")
DATE_ORDERS = ("dmy", "mdy")
EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=timezone.utc)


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


def is_day_first(values: list[str], date_order: str | None = None) -> bool:
    """Whether a file's slash dates are D/M/Y. Excel and GPS Plus X write them in the saving machine's locale, so
    decide per file: a first number above 12 means day-first, a second above 12 means month-first. With no evidence
    either way the file is rejected rather than guessed (a wrong guess silently swaps day and month), unless the
    caller gives `date_order` ('dmy' or 'mdy'). Dotted dates (DD.MM.YYYY) are always day-first and do not vote."""
    first = second = differ = False
    for v in values:
        m = NUMERIC.match(v)
        if m and "/" in v:
            first |= int(m.group(1)) > 12
            second |= int(m.group(2)) > 12
            differ |= int(m.group(1)) != int(m.group(2))
    if first and second:
        raise ValueError("the file mixes day-first and month-first dates")
    if date_order is not None:
        if date_order not in DATE_ORDERS:
            raise ValueError(f"date order must be one of {', '.join(DATE_ORDERS)}")
        if (first and date_order == "mdy") or (second and date_order == "dmy"):
            found = "day-first" if first else "month-first"
            raise ValueError(f"--date-order {date_order} contradicts the file, whose dates are {found}")
        return date_order == "dmy"
    if differ and not (first or second):
        raise ValueError("no date shows whether the day or the month comes first (none above 12): "
                         "import it with --date-order dmy or --date-order mdy")
    return first


def parse_datetime(value: str, day_first: bool) -> datetime:
    text = value.strip()
    if re.fullmatch(r"\d{5}(\.\d+)?", text):  # an Excel serial day number, rounded to the second
        return EXCEL_EPOCH + timedelta(seconds=round(float(text) * 86_400))
    m = NUMERIC.match(text)
    if m:
        a, b, year, hh, mm, ss, frac, half = m.groups()
        day, month = (a, b) if day_first or "." in text else (b, a)
        year = int(year) + (0 if len(year) == 4 else 2000 if int(year) < 70 else 1900)  # 00-69 are 20xx
        hour = int(hh or 0)
        if half:  # 12 AM is midnight, 12 PM noon
            if not 1 <= hour <= 12:
                raise ValueError(f"not a 12-hour time: {value!r}")
            hour = hour % 12 + (12 if half.lower() == "pm" else 0)
        return datetime(year, int(month), int(day), hour, int(mm or 0), int(ss or 0),
                        int((frac or "0").ljust(6, "0")), tzinfo=timezone.utc)
    parsed = parse_ts(text)
    if parsed is None:
        raise ValueError(f"not a date: {value!r}")
    return parsed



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
