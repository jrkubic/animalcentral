"""`animalcentral import`: store a team's study, deployments and vendor files as raw records (source `team`).

Each fix is resolved to the deployment whose vendor, tag and time window match, and stored either way: a fix with
no deployment is quarantined at map time, so it shows up in `report` instead of vanishing. Every import also
re-resolves the fixes stored earlier, so editing the team file (a new deployment, a corrected window) takes effect
without importing the files again.
"""
from __future__ import annotations

import csv
import hashlib
import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, NamedTuple

import psycopg

from animalcentral.mappers.common import parse_ts
from animalcentral.mappers.team import deployment_uid
from animalcentral.raw import put_changed
from animalcentral.team import Team, iso_z
from animalcentral.vendors import detect, parse, tag_ids
from animalcentral.vendors.common import json_safe

SOURCE = "team"
EXTENSIONS = {".csv", ".txt", ".json", ".dia", ".diag", ".zip"}  # what a folder walk looks at
WC_LOCATIONS = re.compile(r"^(?P<id>.+)-Locations\.csv$", re.I)
WC_RUN = re.compile(r"^(?P<base>.+)-(?P<run>\d+)$")  # an id that may be `<id>-<solver run>`
MAX_MEMBER_BYTES = 200_000_000  # a zip member bigger than this unzipped is not read (checked before reading)
PAGE = 5000
REVISION = ("row", "extras", "doppler_revision")
POSITIONED = {"lotek"}  # no revised positions: the position is part of the fix key (see fix_key)
SAME_KEY = "same second as another fix"  # a stored Kinéis location is never replaced by a lower revision


class Input(NamedTuple):
    name: str
    data: bytes | None  # None when the file is left out
    explicit: bool  # named on the command line, rather than found in a folder or zip
    skip: str | None = None  # why it is left out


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


def _older_runs(names: list[str]) -> dict[str, str]:
    """{name: reason} for WC Locations files to leave out: older GPS solver runs.

    A portal zip can hold `<id>-Locations.csv` (Argos rows, the newest) and `<id>-N-Locations.csv` for each solver
    run N (Argos plus solved FastGPS). The un-numbered file and the highest run are read. A file counts as run N of
    `<id>` only when `<id>-Locations.csv` sits in the same folder, so ids that merely end in a number
    (`Turtle-01`, `PV16-164825`) are never grouped. The portal names un-numbered files by Ptt and runs by
    DeployID-Ptt, so a run of `<DeployID>-<Ptt>` also belongs to `<Ptt>` when `<Ptt>` is all digits."""
    ids: dict[str, tuple[str, str]] = {}  # name -> (folder, id)
    for name in names:
        path = PurePosixPath(name.replace("\\", "/"))
        if m := WC_LOCATIONS.match(path.name):
            ids[name] = (str(path.parent), m.group("id").lower())
    present = set(ids.values())
    runs: dict[str, tuple[tuple[str, str], int]] = {}  # name -> (group, run)
    for name, (folder, file_id) in ids.items():
        if not (m := WC_RUN.match(file_id)):
            continue
        base, last = m.group("base"), m.group("base").rsplit("-", 1)[-1]
        if (folder, base) in present:
            runs[name] = ((folder, base), int(m.group("run")))
        elif last.isdigit() and (folder, last) in present:
            runs[name] = ((folder, last), int(m.group("run")))
    newest: dict[tuple[str, str], int] = {}
    for group, run in runs.values():
        newest[group] = max(newest.get(group, 0), run)
    return {name: "older solver run" for name, (group, run) in runs.items() if run < newest[group]}


def zip_inputs(name: str, source: Path | bytes) -> Iterator[Input]:
    """The members of a zip, from a file or from bytes a feed pulled (a WC portal zip), named `<name>!<member>`."""
    with zipfile.ZipFile(io.BytesIO(source) if isinstance(source, bytes) else source) as z:
        members = {m.filename: m for m in z.infolist() if not m.is_dir()
                   and PurePosixPath(m.filename).suffix.lower() in EXTENSIONS}
        older = _older_runs(list(members))
        for member in sorted(members):
            info = members[member]
            if PurePosixPath(member).suffix.lower() == ".zip":
                skip = "a zip inside a zip (unzip it first)"
            elif info.file_size > MAX_MEMBER_BYTES:  # the declared size, so nothing is inflated to find out
                skip = f"larger than {MAX_MEMBER_BYTES // 1_000_000} MB unzipped"
            else:
                skip = older.get(member)
            yield Input(f"{name}!{member}", None if skip else z.read(member), False, skip)


def _expand(path: Path, explicit: bool) -> Iterator[Input]:
    if path.suffix.lower() != ".zip":
        yield Input(str(path), path.read_bytes(), explicit)
        return
    yield from zip_inputs(str(path), path)


def read_inputs(paths: Iterable[str | Path]) -> Iterator[Input]:
    """Every file: a named file as is, a folder's files (recursively), a zip's members. Files left out (older WC
    solver runs, nested zips, oversized members) come with `skip` set, so the summary can list them."""
    for given in paths:
        path = Path(given)
        if path.is_dir():
            found = [str(f) for f in sorted(path.rglob("*")) if f.is_file() and f.suffix.lower() in EXTENSIONS]
            older = _older_runs(found)
            for name in found:
                if name in older:
                    yield Input(name, None, False, older[name])
                else:
                    yield from _expand(Path(name), explicit=False)
        elif path.is_file():
            yield from _expand(path, explicit=True)
        else:
            raise FileNotFoundError(f"{path} does not exist")


def fix_key(study: str, vendor: str, fix: dict) -> str:
    """One key per location, so a revised position replaces the fix instead of adding a second one.

    The vendor's own id for the location when there is one (Kinéis dopplerLocId: every revision of a Doppler
    location shares it); otherwise the tag, the time to the second and the fix type (Argos: platform, location date
    and type, one location per satellite pass). A WC FastGPS re-solve or Argos reprocessing therefore replaces the fix
    when it keeps the time to the second; whether re-solves always do is unverified. Vendors whose positions are never
    revised (POSITIONED: Lotek) keep the position in the key, since a burst of fixes, or a file Excel re-saved to the
    minute, puts different fixes at the same time. The study is in the key, so two teams importing the same rows
    keep their own records."""
    ts, kind = fix["ts"], fix["fix_type"]
    if vendor in POSITIONED:
        when = f"{iso_z(ts)}|{fix['lat']:.6f}|{fix['lon']:.6f}"
    else:
        when = iso_z(ts.replace(microsecond=0))
    identity = fix.get("ident") or f"{when}|{kind}"
    parts = [study, vendor, fix["tag"], identity]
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
    # Canonical rows the team file no longer names (a removed deployment, a renamed animal or tag) go too, with
    # their events; mapping writes them again under their current names.
    study_uid = f"{SOURCE}:{team.id}"
    conn.execute("delete from canonical.deployment where starts_with(uid, %s) and uid <> all(%s)",
                 (f"{study_uid}:dep:", [deployment_uid(k) for k in deployments]))
    conn.execute("delete from canonical.individual where study_uid = %s and uid <> all(%s)",
                 (study_uid, [f"{study_uid}:{d.animal}" for d in team.deployments]))
    conn.execute("delete from canonical.tag where source = %s and starts_with(uid, %s) and uid <> all(%s)",
                 (SOURCE, f"{study_uid}:", [f"{study_uid}:{d.vendor}:{d.tag}" for d in team.deployments]))


def _revision(row: dict) -> object:
    return (row.get("extras") or {}).get("doppler_revision")


def import_file(conn: psycopg.Connection, team: Team, name: str, data: bytes, explicit: bool, run_id: int | None,
                vendor: str | None = None, date_order: str | None = None,
                seen: dict[str, dict] | None = None) -> FileResult:
    """Parse one file and store its fixes. A stored fix is only rewritten when the fix itself changed: `file` is not
    compared, so the same rows from another path, or from a second file (a WC zip's un-numbered and solver-run
    Locations), change nothing. `seen` (key -> row) spans the whole import, so rows sharing a key across files are
    caught too."""
    result = FileResult(name)
    text = decode(data)
    result.vendor = vendor or detect(name, text)
    if result.vendor is None:
        result.ignored = not explicit
        result.error = "not a recognised vendor file (name one with --vendor)"
        return result
    try:
        parsed = parse(result.vendor, text, date_order)
    except (ValueError, csv.Error) as exc:  # csv.Error: an unclosed quote or a huge field
        # With --vendor, a zip's or folder's other files (WC Argos.csv, Behavior.csv...) are expected not to parse.
        result.ignored = not explicit and vendor is not None
        result.error = f"{result.vendor}: {exc}"
        return result
    records, seen = {}, seen if seen is not None else {}
    for fix in parsed.fixes:
        key, row = fix_key(team.id, result.vendor, fix), json_safe(fix)
        earlier = seen.get(key)
        # Two different rows with one key in this import (the same tag, time and type): the first is kept and the
        # other counted, so the summary shows it. The same row again (a WC zip's two Locations files) is no loss,
        # and a higher Kinéis revision from a later file is a correction (the stored rank decides).
        if earlier is not None and earlier != row and _revision(earlier) == _revision(row):
            parsed.skip(SAME_KEY)
            continue
        seen[key] = row
        payload = _fix_payload(team, result.vendor, row, name)
        result.unresolved += payload["deployment"] is None
        records[key] = payload
    result.rows, result.fixes, result.skipped = parsed.rows, len(records), parsed.skipped
    result.new = put_changed(conn, SOURCE, "fix", records.items(), run_id, ignore=("file",), rank=REVISION)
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
        changed += put_changed(conn, SOURCE, "fix", updates, run_id, ignore=("file",), rank=REVISION)


def import_inputs(conn: psycopg.Connection, team: Team, inputs: Iterable[Input], run_id: int | None,
                  vendor: str | None = None, date_order: str | None = None) -> list[FileResult]:
    """Write the study, deployments and every input's fixes; commit after each file. The one path for files on
    disk and data pulled by `watch`, so both give the same keys."""
    write_catalog(conn, team, run_id)
    conn.commit()
    results, seen = [], {}
    for item in inputs:
        if item.skip:
            results.append(FileResult(item.name, error=item.skip, ignored=True))
            continue
        results.append(import_file(conn, team, item.name, item.data, item.explicit, run_id, vendor, date_order,
                                   seen))
        conn.commit()
    reresolve(conn, team, run_id)
    conn.commit()
    return results


def import_team(conn: psycopg.Connection, team: Team, paths: Iterable[str | Path], run_id: int | None,
                vendor: str | None = None, date_order: str | None = None) -> list[FileResult]:
    """Import files, folders and zips (see read_inputs)."""
    return import_inputs(conn, team, read_inputs(paths), run_id, vendor, date_order)
