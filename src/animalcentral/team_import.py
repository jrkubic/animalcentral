"""`animalcentral import`: store a team's study, deployments and vendor files as raw records (source `team`).

Each fix is resolved to the deployment whose vendor, tag and time window match, and stored either way: a fix with
no deployment is quarantined at map time, so it shows up in `report` instead of vanishing. Every import also
re-resolves the fixes stored earlier, so editing the team file (a new deployment, a corrected window) takes effect
without importing the files again.
"""
from __future__ import annotations

import hashlib
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator

import psycopg

from animalcentral.mappers.common import parse_ts
from animalcentral.mappers.team import deployment_uid
from animalcentral.raw import put_changed
from animalcentral.team import Team, iso_z
from animalcentral.vendors import PARSERS, detect, tag_ids
from animalcentral.vendors.common import json_safe

SOURCE = "team"
EXTENSIONS = {".csv", ".txt", ".json", ".dia", ".diag", ".zip"}  # what a folder walk looks at
WC_LOCATIONS = re.compile(r"^(?P<prefix>.+?)(?:-(?P<run>\d+))?-Locations\.csv$", re.I)
PAGE = 5000


@dataclass
class FileResult:
    name: str
    vendor: str | None = None
    rows: int = 0
    fixes: int = 0
    unresolved: int = 0
    new: int = 0  # records added or changed by this import
    skipped: Counter = field(default_factory=Counter)
    error: str | None = None  # the file could not be read
    ignored: bool = False  # a file in a folder or zip that is not a vendor location file

    def line(self) -> str:
        if self.error:
            return f"  {self.name}: {self.error}"
        why = ", ".join(f"{reason} {n}" for reason, n in sorted(self.skipped.items()))
        return (f"  {self.name}: {self.vendor}, rows={self.rows} fixes={self.fixes} unresolved={self.unresolved} "
                f"new={self.new}" + (f" (left out: {why})" if why else ""))


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")  # ArgosWS declares ISO-8859-1 inside its payloads


def _keep_latest_runs(names: list[str]) -> list[str]:
    """WC zips can hold Locations files from several GPS solver runs (`<id>-N-Locations.csv`). Keep the
    un-numbered file (Argos rows, newest) and the highest-numbered run (Argos plus solved FastGPS); identical Argos
    rows collapse on their key. Files are grouped by folder and by the id's last '-' part, since the portal names
    files by Ptt or by DeployID-Ptt."""
    best: dict[tuple[str, str], int] = {}
    for name in names:
        path = PurePosixPath(name.replace("\\", "/"))
        m = WC_LOCATIONS.match(path.name)
        if m and m.group("run"):
            group = (str(path.parent), m.group("prefix").rsplit("-", 1)[-1])
            best[group] = max(best.get(group, 0), int(m.group("run")))
    kept = []
    for name in names:
        path = PurePosixPath(name.replace("\\", "/"))
        m = WC_LOCATIONS.match(path.name)
        if m and m.group("run"):
            if int(m.group("run")) < best[(str(path.parent), m.group("prefix").rsplit("-", 1)[-1])]:
                continue
        kept.append(name)
    return kept


def _expand(path: Path, explicit: bool) -> Iterator[tuple[str, bytes, bool]]:
    if path.suffix.lower() != ".zip":
        yield str(path), path.read_bytes(), explicit
        return
    with zipfile.ZipFile(path) as z:
        members = [m.filename for m in z.infolist() if not m.is_dir()
                   and PurePosixPath(m.filename).suffix.lower() in EXTENSIONS - {".zip"}]
        for member in sorted(_keep_latest_runs(members)):
            yield f"{path}!{member}", z.read(member), False


def read_inputs(paths: Iterable[str | Path]) -> Iterator[tuple[str, bytes, bool]]:
    """(name, bytes, explicit) for every file: a named file as is, a folder's files (recursively), a zip's members.
    `explicit` is False for files found inside a folder or zip, where non-vendor files are expected."""
    for given in paths:
        path = Path(given)
        if path.is_dir():
            found = [str(f) for f in sorted(path.rglob("*")) if f.is_file() and f.suffix.lower() in EXTENSIONS]
            for name in _keep_latest_runs(found):
                yield from _expand(Path(name), explicit=False)
        elif path.is_file():
            yield from _expand(path, explicit=True)
        else:
            raise FileNotFoundError(f"{path} does not exist")


def fix_key(vendor: str, fix: dict) -> str:
    """Same vendor, tag, time, position and fix type: same key, so importing a file twice stores it once."""
    parts = [vendor, fix["tag"], iso_z(fix["ts"]), f"{fix['lat']:.6f}", f"{fix['lon']:.6f}", fix["fix_type"]]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def _fix_payload(team: Team, vendor: str, row: dict, file: str) -> dict:
    """The stored record. `row` is the normalised fix, JSON-safe (ts as an ISO string)."""
    dep = team.resolve(vendor, tag_ids(vendor, row), parse_ts(row["ts"]))
    return {"study": team.id, "vendor": vendor, "tag": dep.tag if dep else row["tag"],
            "deployment": team.key(dep) if dep else None, "species": dep.species if dep else None,
            "license": team.study["license"], "file": file, "row": row}


def write_catalog(conn: psycopg.Connection, team: Team, run_id: int | None) -> None:
    """The study and its deployments. Deployments no longer in the team file are removed from raw and canonical
    (with their events, which are mapped again under whatever deployment now holds them)."""
    put_changed(conn, SOURCE, "study", [(team.id, team.study)], run_id)
    deployments = {team.key(d): team.payload(d) for d in team.deployments}
    put_changed(conn, SOURCE, "deployment", deployments.items(), run_id)
    conn.execute("delete from raw.record where source = %s and kind = 'deployment' and payload->>'study' = %s "
                 "and source_key <> all(%s)", (SOURCE, team.id, list(deployments)))
    conn.execute("delete from canonical.deployment where starts_with(uid, %s) and uid <> all(%s)",
                 (f"{SOURCE}:{team.id}:dep:", [deployment_uid(k) for k in deployments]))


def import_file(conn: psycopg.Connection, team: Team, name: str, data: bytes, explicit: bool, run_id: int | None,
                vendor: str | None = None, written: set[str] | None = None) -> FileResult:
    """Parse one file and store its fixes. `written` holds the keys earlier files of this import stored: a fix in
    two files (a WC zip's un-numbered and solver-run Locations) is stored by the first only, so its `file` does not
    flip on every re-import."""
    result, written = FileResult(name), written if written is not None else set()
    text = decode(data)
    result.vendor = vendor or detect(name, text)
    if result.vendor is None:
        result.ignored = not explicit
        result.error = "not a recognised vendor file (name one with --vendor)"
        return result
    try:
        parsed = PARSERS[result.vendor](text)
    except ValueError as exc:
        # With --vendor, a zip's or folder's other files (WC Argos.csv, Behavior.csv...) are expected not to parse.
        result.ignored = not explicit and vendor is not None
        result.error = f"{result.vendor}: {exc}"
        return result
    records = {}
    for fix in parsed.fixes:
        key = fix_key(result.vendor, fix)
        if key in written:
            parsed.skip("in an earlier file")
            continue
        payload = _fix_payload(team, result.vendor, json_safe(fix), name)
        result.unresolved += payload["deployment"] is None
        records[key] = payload
    written.update(records)
    result.rows, result.fixes, result.skipped = parsed.rows, len(records), parsed.skipped
    result.new = put_changed(conn, SOURCE, "fix", records.items(), run_id)
    return result


def reresolve(conn: psycopg.Connection, team: Team, run_id: int | None) -> int:
    """Resolve every stored fix of the study again against the team file. Returns how many changed."""
    changed, last = 0, ""
    while True:
        rows = conn.execute(
            "select source_key, payload from raw.record where source = %s and kind = 'fix' and payload->>'study' = %s "
            "and source_key > %s order by source_key limit %s", (SOURCE, team.id, last, PAGE)).fetchall()
        if not rows:
            return changed
        last = rows[-1]["source_key"]
        updates = []
        for r in rows:
            p = r["payload"]
            fresh = _fix_payload(team, p["vendor"], p["row"], p["file"])
            if fresh != p:
                updates.append((r["source_key"], fresh))
        changed += put_changed(conn, SOURCE, "fix", updates, run_id)


def import_team(conn: psycopg.Connection, team: Team, paths: Iterable[str | Path], run_id: int | None,
                vendor: str | None = None) -> list[FileResult]:
    """Write the study, deployments and every file's fixes; commit after each file."""
    write_catalog(conn, team, run_id)
    conn.commit()
    results, written = [], set()
    for name, data, explicit in read_inputs(paths):
        results.append(import_file(conn, team, name, data, explicit, run_id, vendor, written))
        conn.commit()
    reresolve(conn, team, run_id)
    conn.commit()
    return results
