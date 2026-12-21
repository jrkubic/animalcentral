"""Vectronic HTTP Wildlife API, v3 (docs/vendor-formats.md §5, "API"). Run live against Vectronic's public demo
collar only: no account.

Each collar has its own key, in the `.keyx` registration file Vectronic issues with it; [feeds.vectronic] keys_env
names a variable holding the folder (or the one file) the team keeps them in. For each collar in the team file, `gps`
asks for the positions received since a day before its cursor and acquired since its first deploy_on. The JSON
positions are written out as rows of the GPS Plus X CSV export, so the Vectronic parser does all the normalising
(no-fix rows, dates, extras) exactly as for an exported file. The cursor is {collar id: newest receipt time (scts)}:
a collar out of coverage, or read out after recovery, sends old fixes late, which a window on the fix time would miss.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from pathlib import Path
from typing import Any

from animalcentral.feeds.common import FeedClient, FeedError, Pull, parse_xml
from animalcentral.mappers.common import parse_ts
from animalcentral.team_import import Input

BASE = "https://api.vectronic-wildlife.com/v3/collar"
# idFixType codes ([SPEC3]), spelled as GPS Plus X exports spell them, so a fix pulled from the API and the same fix
# imported from an export get one key.
FIX_TYPES = {0: "No Fix", 1: "GPS-1 Sat", 2: "GPS-2 Sat", 3: "GPS-2D", 4: "GPS-3D", 5: "val. GPS-3D"}
# GPS Plus X column <- API field. Dates are split into the export's date and time columns below.
COLUMNS = {"CollarID": "idCollar", "UTC_Date": "acquisitionTime", "UTC_Time": None, "Origin": "originCode",
           "SCTS_Date": "scts", "SCTS_Time": None, "Latitude [°]": "latitude", "Longitude [°]": "longitude",
           "Height [m]": "height", "DOP": "dop", "FixType": "idFixType", "3D_Error [m]": "positionError",
           "Sats": "satCount", "Mort. Status": "mortalityModeString", "Activity": "activity",
           "Main [V]": "mainVoltage", "Beacon [V]": "backupVoltage", "Temp [°C]": "temperature"}


def stamp(ts: datetime) -> str:
    """`YYYY-MM-DDTHH:MM:SS`, without a zone, as the API's own times and its clients' queries are written."""
    return ts.strftime("%Y-%m-%dT%H:%M:%S")


def read_keys(path: Path) -> tuple[dict[str, str], list[str]]:
    """({collar id: key}, problems) from a `.keyx` file, or every one in a folder and its subfolders."""
    files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.suffix.lower() == ".keyx")
    keys: dict[str, str] = {}
    problems = []
    for file in files:
        try:
            root = parse_xml(file.read_bytes())
        except (OSError, SyntaxError) as exc:  # ElementTree.ParseError is a SyntaxError
            problems.append(f"{file.name}: not a key file ({type(exc).__name__})")
            continue
        found = [(c.get("ID", "").strip(), (c.findtext("key") or "").strip()) for c in root.iter("collar")]
        if not any(collar and key for collar, key in found):
            problems.append(f"{file.name}: no collar ID and key in it")
        keys.update((collar, key) for collar, key in found if collar and key)
    return keys, problems


def _time(value: Any) -> datetime | None:
    """An API time (no zone: UTC, INFERRED), or None."""
    try:
        return parse_ts(value)
    except ValueError:
        return None


def _split(value: Any) -> tuple[str, str]:
    """An API time as the export's (date, time). One that does not read is passed on whole, for the parser to count as
    a bad date."""
    ts = _time(value)
    if ts is None:
        return ("" if value is None else str(value)), ""
    return ts.strftime("%Y-%m-%d"), ts.strftime("%H:%M:%S")


def rows(positions: list[dict[str, Any]], collar: str) -> list[dict[str, str]]:
    """API positions as GPS Plus X CSV rows."""
    out = []
    for p in positions:
        row = {column: "" if field is None or p.get(field) is None else str(p[field])
               for column, field in COLUMNS.items()}
        row["CollarID"] = row["CollarID"] or collar
        row["UTC_Date"], row["UTC_Time"] = _split(p.get("acquisitionTime"))
        row["SCTS_Date"], row["SCTS_Time"] = _split(p.get("scts"))
        code = p.get("idFixType")
        row["FixType"] = FIX_TYPES.get(code, p.get("fixtypeString") or ("" if code is None else str(code)))
        row["Mort. Status"] = str(p.get("mortalityModeString") or p.get("idMortalityStatus") or "")
        out.append(row)
    return out


def to_csv(table: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(COLUMNS), lineterminator="\n")
    writer.writeheader()
    writer.writerows(table)
    return buf.getvalue()


class Client(FeedClient):
    vendor = "vectronic"
    roles = ("keys_env",)

    def _collar(self, pull: Pull, collar: str, key: str | None, start: datetime, first: datetime, now: datetime
                ) -> None:
        if key is None:
            raise FeedError(f"no .keyx file for collar {collar} in what {self.settings['keys_env']} names")
        resp = self.http.get(f"{BASE}/{collar}/gps", params={"collarkey": key, "afterScts": stamp(start),
                                                             "afterAcquisition": stamp(first)})
        positions = resp.json()
        if not isinstance(positions, list):
            raise FeedError("gps did not return a list of positions")
        if not positions:
            return
        pull.add(Input(f"vectronic:{collar}.csv", to_csv(rows(positions, collar)).encode("utf-8"), True), collar)
        received = [ts for p in positions if isinstance(p, dict) and (ts := _time(p.get("scts")))]
        self.advance(pull, collar, max(received, default=None), now)

    def _pull(self, pull: Pull, now: datetime) -> None:
        pull.vendor = "vectronic"
        windows = []
        for collar in self.tags():
            deployments = [d for d in self.deployments() if d.tag == collar]
            start = self.window_start(pull.base.get(collar), deployments, now)
            if start is not None:  # ended or not started: skip
                windows.append((collar, start, min(d.deploy_on for d in deployments)))
        if not windows:
            pull.note = "no collar to ask"
            return
        folder = Path(self.creds["keys"])
        if not folder.exists():
            raise FeedError(f"{self.settings['keys_env']} names a folder or file that does not exist")
        keys, problems = read_keys(folder)
        pull.warnings.extend(problems)
        self.secrets.add(*keys.values())
        for collar, start, first in windows:
            self.attempt(pull, f"collar {collar}", lambda collar=collar, start=start, first=first:
                         self._collar(pull, collar, keys.get(collar), start, first, now))
        pull.note = f"{len(windows)} collars asked, {len(pull.inputs)} with positions"

