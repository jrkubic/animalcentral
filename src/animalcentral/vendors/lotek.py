"""Lotek GPS exports (docs/vendor-formats.md §2): the Web Service CSV, the older GMT/LMT store-on-board layout and
the LifeCycle collar download with its 'Product ID:' preamble.

Tag = Device ID (Collar_ID in the GMT/LMT layout, the preamble's Product ID in collar downloads). Lotek publishes no
column dictionary and every public sample was re-saved by Excel, so dates are accepted in several shapes.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from animalcentral.mappers.common import parse_ts
from animalcentral.vendors.common import Parsed, num, split_table

VENDOR = "lotek"
DATE_COLUMNS = ("Date & Time [GMT]", "GMT Time")
SPLIT_DATE_COLUMNS = (("GMT_Date", "GMT_Time"), ("Date (GMT)", "Time (GMT)"))
DATE_HEADERS = {"date & time [gmt]", "gmt time", "gmt_date", "date (gmt)"}
TAG_COLUMNS = ("Device ID", "Collar_ID")
# Status labels meaning "no fix" in Lotek's API decode tables (collar R/fetch_lotek.R); CSV spellings are unverified.
NO_FIX = re.compile(r"no\s*fix|no\s*sat|time\s*out|not enough|no ephemeris", re.I)
NUMERIC = re.compile(r"^(\d{1,2})[/.](\d{1,2})[/.](\d{4}|\d{2})"
                     r"(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?\s*([AaPp][Mm])?)?$")
DATE_ORDERS = ("dmy", "mdy")
EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=timezone.utc)
SATELLITES = re.compile(r"\((\d+)\s*SVs?\)", re.I)


def is_header(cells: set[str]) -> bool:
    return {"latitude", "longitude"} <= cells and bool(DATE_HEADERS & cells)


def _day_first(values: list[str], date_order: str | None = None) -> bool:
    """Whether a file's slash dates are D/M/Y. Excel writes them in the saving machine's locale, so decide per file:
    a first number above 12 means day-first, a second above 12 means month-first. With no evidence either way the
    file is rejected rather than guessed (a wrong guess silently swaps day and month), unless the caller gives
    `date_order` ('dmy' or 'mdy'). Dotted dates (DD.MM.YYYY) are always day-first and do not vote."""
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


def _when_text(t, row) -> str:
    for column in DATE_COLUMNS:
        if t.has(column):
            return t.get(row, column) or ""
    for date_col, time_col in SPLIT_DATE_COLUMNS:
        if t.has(date_col):
            return f"{t.get(row, date_col) or ''} {t.get(row, time_col) or ''}".strip()
    return ""


def _preamble_tag(preamble: list[list[str]]) -> str | None:
    for cells in preamble:
        m = re.match(r"\s*Product ID\s*:\s*(\S+)", cells[0] if cells else "", re.I)
        if m:
            return m.group(1)
    return None


def parse(text: str, date_order: str | None = None) -> Parsed:
    out = Parsed()
    preamble, t, data = split_table(text, is_header)
    rows = list(data)
    fallback_tag = _preamble_tag(preamble)
    if not t.has("Device ID") and not t.has("Collar_ID") and not fallback_tag:
        raise ValueError("no Device ID column (or Collar_ID, or a 'Product ID:' line above the header)")
    day_first = _day_first([_when_text(t, r) for r in rows], date_order)
    for row in rows:
        out.rows += 1
        status = " ".join((t.get(row, "Fix Status") or t.get(row, "Nav", "Navigation") or "").split())
        if status and NO_FIX.search(status):
            out.skip("no fix")
            continue
        try:
            ts = parse_datetime(_when_text(t, row), day_first)
        except ValueError:
            out.skip("bad date")
            continue
        sats = SATELLITES.search(status)
        sats_col = t.get(row, "Sats", "No. Satellites", "Satellites")
        extras = {"device_name": t.get(row, "Device Name"), "fix_status": status or None,
                  "dop": num(t.get(row, "DOP")), "altitude_m": num(t.get(row, "Altitude", "Height", "Altitude (m)")),
                  "temp_c": num(t.get(row, "Temp [C]", "Temp", "Temperature", "Temperature (Celcius)")),
                  "satellites": int(sats.group(1)) if sats else (int(sats_col) if sats_col and sats_col.isdigit()
                                                                 else None),
                  "validated": t.get(row, "Validated"),
                  "main_v": num(t.get(row, "Main [V]")), "backup_v": num(t.get(row, "Back [V]"))}
        out.add(tag=t.get(row, *TAG_COLUMNS) or fallback_tag, ts=ts, lon=t.get(row, "Longitude"),
                lat=t.get(row, "Latitude"), sensor="gps", fix_type=status or "GPS", extras=extras)
    return out
