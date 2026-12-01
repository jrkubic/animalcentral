"""Argos (CLS) files (docs/vendor-formats.md §3): the ArgosWS getCsv export and the DIAG text format.

Tag = the platform id (DIAG: the platform number with its leading zeros removed).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from animalcentral.mappers.common import parse_ts
from animalcentral.vendors.common import Parsed, lon180, num, positive, split_table

VENDOR = "argos"
DIAG_RECORD = re.compile(
    r"^\s*(\d+)\s+Date\s*:\s*(\d{2})\.(\d{2})\.(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\s+LC\s*:\s*(\S+)", re.M)
PROG = re.compile(r"^\s*Prog\s+(\d+)", re.M)


def is_diag(text: str) -> bool:
    return DIAG_RECORD.search(text) is not None


def is_getcsv_header(cells: set[str]) -> bool:
    return {"platformid", "locationdate", "latitude", "longitude"} <= cells


def _int(value) -> int | None:
    x = num(value)
    return int(x) if x is not None else None


def parse_getcsv(text: str) -> Parsed:
    """One row per received message, with the pass's location repeated on each: keep one fix per location."""
    out = Parsed()
    try:
        _, t, rows = split_table(text, is_getcsv_header, delimiter=";")
    except ValueError:
        raise ValueError("no getCsv header row (export with showHeader=true)") from None
    seen: set[tuple] = set()
    for row in rows:
        out.rows += 1
        when, lat, lon = t.get(row, "locationDate"), t.get(row, "latitude"), t.get(row, "longitude")
        if not when or lat is None or lon is None:
            out.skip("no location")
            continue
        try:
            ts = parse_ts(when)
        except ValueError:  # one unreadable date drops that row, not the file
            out.skip("bad date")
            continue
        tag = t.get(row, "platformId")
        if (tag, when, lat, lon) in seen:
            out.skip("repeated message of a pass")
            continue
        seen.add((tag, when, lat, lon))
        lc = (t.get(row, "locationClass") or "").upper() or None
        semi_major = positive(t.get(row, "semiMajor"))
        extras = {"program": t.get(row, "programNumber"), "satellite": t.get(row, "satellite"),
                  "nb_messages": _int(t.get(row, "nbMessage")), "best_level_db": num(t.get(row, "bestLevel")),
                  "latitude2": num(t.get(row, "latitude2")), "longitude2": num(t.get(row, "longitude2")),
                  "semi_major_m": semi_major, "semi_minor_m": positive(t.get(row, "semiMinor")),
                  "orientation_deg": num(t.get(row, "orientation")) if semi_major else None,
                  "hdop": num(t.get(row, "hdop"))}
        gps = lc == "G"  # class G is a GPS position relayed through Argos
        out.add(tag=tag, ts=ts, lon=lon, lat=lat, sensor="gps" if gps else "argos",
                fix_type="GPS" if gps else "Argos", lc=None if gps else lc,
                error_m=positive(t.get(row, "errorRadius")) or semi_major, extras=extras)
    return out


def _coordinate(text: str | None) -> float | None:
    """'43.552N', '1.483E', '73.021W', '???????'. Longitudes above 180 (0-360 convention) become negative."""
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)([NSEW]?)", (text or "").strip().upper())
    if not m:
        return None
    value = float(m.group(1))
    if m.group(2) in ("S", "W"):
        value = -value
    return lon180(value) if m.group(2) in ("E", "W", "") else value


def _field(record: str, pattern: str) -> str | None:
    m = re.search(pattern, record)
    return m.group(1) if m else None


def _year(yy: str) -> int:
    """DIAG years have two digits. Argos began in 1978, so 78-99 are 19xx and 00-77 are 20xx."""
    return 1900 + int(yy) if int(yy) >= 78 else 2000 + int(yy)


def parse_diag(text: str) -> Parsed:
    out = Parsed()
    starts = list(DIAG_RECORD.finditer(text))
    programs = [(m.start(), m.group(1)) for m in PROG.finditer(text)]
    for i, m in enumerate(starts):
        out.rows += 1
        record = text[m.start(): starts[i + 1].start() if i + 1 < len(starts) else len(text)]
        platform, dd, mo, yy, hh, mi, ss, lc = m.groups()
        program = next((p for pos, p in reversed(programs) if pos < m.start()), None)
        try:
            ts = datetime(_year(yy), int(mo), int(dd), int(hh), int(mi), int(ss), tzinfo=timezone.utc)
        except ValueError:
            out.skip("bad date")
            continue
        lat = _coordinate(_field(record, r"Lat1\s*:\s*(\S+)"))
        lon = _coordinate(_field(record, r"Lon1\s*:\s*(\S+)"))
        extras = {"program": program, "iq": _field(record, r"\bIQ\s*:\s*(\S+)"),
                  "li": _field(record, r"\bLI\s*:\s*(\S+)"),
                  "latitude2": _coordinate(_field(record, r"Lat2\s*:\s*(\S+)")),
                  "longitude2": _coordinate(_field(record, r"Lon2\s*:\s*(\S+)")),
                  "nb_messages": _int(_field(record, r"Nb mes\s*:\s*(\S+)")),
                  "best_level_db": num(_field(record, r"Best level\s*:\s*(\S+)")),
                  "pass_duration_s": num(_field(record, r"Pass duration\s*:\s*([\d.?]+)")),
                  "nopc": _int(_field(record, r"NOPC\s*:\s*(\S+)")),
                  "altitude_m": num(_field(record, r"Altitude\s*:\s*(\S+)"))}
        out.add(tag=str(int(platform)), ts=ts, lon=lon, lat=lat, sensor="argos", fix_type="Argos",
                lc=lc.upper(), extras=extras)
    return out


def parse(text: str) -> Parsed:
    return parse_diag(text) if is_diag(text) else parse_getcsv(text)
