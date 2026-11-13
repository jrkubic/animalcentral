"""Wildlife Computers portal `*-Locations.csv` (docs/vendor-formats.md §1).

Tag = Ptt (DeployID when Ptt is blank); DeployID is kept in extras so a team file may name either.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from animalcentral.vendors.common import Parsed, num, positive, split_table

VENDOR = "wildlife_computers"
DATE = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?\s+(\d{1,2})-([A-Za-z]{3})-(\d{4})$")
# English abbreviations, matched here rather than with strptime's %b, which follows the machine's locale.
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"), start=1)}
# Rows that are not fixes of the animal: User is the deployment location typed in by a person, Mote is where a shore
# receiver stands, Other is a location added by hand in the portal.
NOT_FIXES = {"user": "User row (typed-in location)", "mote": "Mote row (receiver location)",
             "other": "Other row (typed-in location)"}


def parse_date(text: str | None) -> datetime:
    """`HH:MM:SS[.f] dd-Mon-yyyy`, UTC. FastGPS rows carry 1 to 6 digits of fractional seconds."""
    m = DATE.match((text or "").strip())
    if not m or m.group(6).lower() not in MONTHS:
        raise ValueError(f"not a WC date: {text!r}")
    hh, mm, ss, frac, day, mon, year = m.groups()
    micro = int((frac or "0").ljust(6, "0"))
    return datetime(int(year), MONTHS[mon.lower()], int(day), int(hh), int(mm), int(ss), micro, tzinfo=timezone.utc)


def is_header(cells: set[str]) -> bool:
    return {"date", "type", "latitude", "longitude"} <= cells and bool({"ptt", "deployid"} & cells)


def parse(text: str) -> Parsed:
    out = Parsed()
    _, t, rows = split_table(text, is_header)
    for row in rows:
        out.rows += 1
        kind = t.get(row, "Type") or ""
        if kind.lower() in NOT_FIXES:
            out.skip(NOT_FIXES[kind.lower()])
            continue
        if kind.lower() not in ("argos", "fastgps"):
            out.skip(f"unknown Type {kind!r}")
            continue
        tag = t.get(row, "Ptt") or t.get(row, "DeployID")
        if not tag:
            out.skip("no Ptt or DeployID")
            continue
        try:
            ts = parse_date(t.get(row, "Date"))
        except ValueError:
            out.skip("bad Date")
            continue
        quality = t.get(row, "Quality")
        extras = {"deploy_id": t.get(row, "DeployID"), "instr": t.get(row, "Instr"), "comment": t.get(row, "Comment")}
        if kind.lower() == "argos":
            extras.update(semi_major_m=positive(t.get(row, "Error Semi-major axis")),
                          semi_minor_m=positive(t.get(row, "Error Semi-minor axis")),
                          orientation_deg=num(t.get(row, "Error Ellipse orientation")))
            error = positive(t.get(row, "Error radius")) or extras["semi_major_m"]
            out.add(tag=tag, ts=ts, lon=t.get(row, "Longitude"), lat=t.get(row, "Latitude"), sensor="argos",
                    fix_type=kind, lc=(quality or "").upper() or None, error_m=error, extras=extras)
        else:
            # Quality on FastGPS rows is blank in 2016-17 files and the satellite count in 2024 files.
            extras["satellites"] = int(quality) if quality and quality.isdigit() else None
            out.add(tag=tag, ts=ts, lon=t.get(row, "Longitude"), lat=t.get(row, "Latitude"), sensor="gps",
                    fix_type=kind, extras=extras)
    return out
