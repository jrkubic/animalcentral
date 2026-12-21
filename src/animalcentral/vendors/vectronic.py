"""Vectronic GPS Plus X position exports (docs/vendor-formats.md §5): the full layout and the reduced one.

Tag = CollarID. GPS Plus X writes the separator, decimal mark and dates in the Windows locale of the machine that
exported the file, so `,` and `;` files, decimal commas and D/M/Y or M/D/Y dates are all accepted; the day order is
decided per file, as for Lotek. Units are part of some column names (`Latitude [°]`, `Temp [°C]`), and the degree
sign does not survive every re-encoding, so columns are found with the unit dropped.
"""
from __future__ import annotations

import re

from animalcentral.vendors.common import (PLACEHOLDERS, Parsed, Table, is_day_first, norm, num, parse_datetime,
                                          positive, split_table)

VENDOR = "vectronic"
UNITS = re.compile(r"\s*\[[^\]]*\]$")
REQUIRED = {"collarid", "utc_date", "utc_time", "fixtype", "latitude", "longitude"}
# Fix types without a position: `No Fix` (seen in exports), and fixes from one or two satellites (codes 1 and 2 of
# the API's idFixType; their CSV spelling is UNVERIFIED).
NO_FIX = re.compile(r"no\s*fix|\b[12][\s-]*sats?\b", re.I)


def is_header(cells: set[str]) -> bool:
    return REQUIRED <= {UNITS.sub("", c) for c in cells}


def _without_units(t: Table) -> Table:
    """The same columns, looked up by name without the unit: `Latitude [°]` as `Latitude`."""
    out = Table([])
    for name, i in sorted(t.index.items(), key=lambda item: item[1]):
        out.index.setdefault(UNITS.sub("", name), i)
    return out


def _split(text: str):
    """(header, data rows, delimiter): the list separator is the exporting machine's, `,` or `;`."""
    for delimiter in (",", ";"):
        try:
            _, t, data = split_table(text, is_header, delimiter)
        except ValueError:
            continue
        return _without_units(t), list(data), delimiter
    raise ValueError("no GPS Plus X header row found (CollarID, UTC_Date, UTC_Time, FixType, Latitude, Longitude); "
                     "export it with the header")


def parse(text: str, date_order: str | None = None) -> Parsed:
    out = Parsed()
    t, rows, delimiter = _split(text)

    def number(row: list[str], name: str) -> float | None:
        """A column's number, read with a decimal comma in `;` files."""
        value = t.get(row, name)
        return num(value.replace(",", ".") if value and delimiter == ";" else value)

    day_first = is_day_first([t.get(r, "UTC_Date") or "" for r in rows], date_order)
    for row in rows:
        out.rows += 1
        fix_type = " ".join((t.get(row, "FixType") or "").split())
        if NO_FIX.search(fix_type):
            out.skip("no fix")
            continue
        tag = t.get(row, "CollarID")
        if not tag:
            out.skip("no CollarID")
            continue
        try:
            ts = parse_datetime(f"{t.get(row, 'UTC_Date') or ''} {t.get(row, 'UTC_Time') or ''}".strip(), day_first)
        except ValueError:
            out.skip("bad date")
            continue
        animal, sats = t.get(row, "AnimalID"), number(row, "Sats")
        # Beacon [V] is the battery the API calls backupVoltage (INFERRED), kept under Lotek's name for it.
        extras = {"animal_id": None if (animal or "").lower() in PLACEHOLDERS else animal,
                  "origin": t.get(row, "Origin"), "dop": number(row, "DOP"), "altitude_m": number(row, "Height"),
                  "satellites": int(sats) if sats else None, "error_3d_m": positive(number(row, "3D_Error")),
                  "mortality": t.get(row, "Mort. Status"), "activity": number(row, "Activity"),
                  "main_v": number(row, "Main"), "backup_v": number(row, "Beacon"), "temp_c": number(row, "Temp")}
        out.add(tag=tag, ts=ts, lon=number(row, "Longitude"), lat=number(row, "Latitude"), sensor="gps",
                fix_type=fix_type or "GPS", extras=extras)
    return out
