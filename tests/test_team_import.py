import json
import re
import shutil
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from animalcentral import cli, team_import
from animalcentral.vendors import detect

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
runner = CliRunner()
TEAM = """
[study]
id = "fixture-team"
title = "Fixture team"
contact = "Lead <lead@example.org>"
license = "CC-BY-4.0"

[[deployment]]
tag = "111111"
vendor = "wildlife_computers"
animal = "T1"
species = "Caretta caretta"
deploy_on = 2016-07-01T00:00:00Z
deploy_off = 2016-08-01T00:00:00Z

[[deployment]]
tag = "LH2024_B"                 # a DeployID: matches the rows whose Ptt is 222222
vendor = "wildlife_computers"
animal = "T2"
species = "Caretta caretta"
deploy_on = 2024-08-01T00:00:00Z

[[deployment]]
tag = "45001"
vendor = "lotek"
animal = "O1"
species = "Pandion haliaetus"
deploy_on = 2024-09-01T00:00:00Z

[[deployment]]
tag = "171001"
vendor = "argos"
animal = "S1"
species = "Carcharhinus plumbeus"
deploy_on = 2024-06-01T00:00:00Z

[[deployment]]
tag = "286541"
vendor = "kineis"
animal = "G1"
species = "Halichoerus grypus"
deploy_on = 2025-08-01T00:00:00Z

[[deployment]]
tag = "47123"
vendor = "vectronic"
animal = "W1"
species = "Canis lupus"
deploy_on = 2024-03-01T00:00:00Z
"""
FILES = ["wc-2016-Locations.csv", "wc-2024-1-Locations.csv", "lotek-webservice.csv", "argos-getcsv.csv",
         "kineis-bulk.json", "vectronic-gpsplusx.csv"]
# fixes per file, and the two with no deployment: DeployID LH2024_C (WC 2024) and deviceUid 70499 (Kinéis)
FIXES = {"wc-2016-Locations.csv": 4, "wc-2024-1-Locations.csv": 5, "lotek-webservice.csv": 3, "argos-getcsv.csv": 3,
         "kineis-bulk.json": 4, "vectronic-gpsplusx.csv": 3}


@pytest.mark.parametrize("name, vendor", [
    ("wc-2016-Locations.csv", "wildlife_computers"), ("wc-2024-1-Locations.csv", "wildlife_computers"),
    ("lotek-webservice.csv", "lotek"), ("lotek-gmt-lmt.csv", "lotek"), ("lotek-lifecycle.csv", "lotek"),
    ("argos-getcsv.csv", "argos"), ("argos-diag.txt", "argos"), ("kineis-bulk.json", "kineis"),
    ("vectronic-gpsplusx.csv", "vectronic"), ("vectronic-reduced.csv", "vectronic"),
])
def test_detects_each_vendor_from_headers(name, vendor):
    assert detect(name, team_import.decode((FIXTURES / name).read_bytes())) == vendor


@pytest.mark.parametrize("name, text", [
    ("x-Argos.csv", "DeployID,Ptt,Instr,RecordType,MsgCount\n"), ("notes.txt", "hello\n"),
    ("data.json", '{"features": []}'), ("broken.json", "{"),
])
def test_other_files_are_not_detected(name, text):
    assert detect(name, text) is None


def listing(paths):
    return [(Path(i.name).name, i.explicit, i.skip) for i in team_import.read_inputs(paths)]


def test_folders_and_zips_keep_the_latest_wc_solver_run(tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    shutil.copy(FIXTURES / "lotek-webservice.csv", folder / "lotek.csv")
    (folder / "README.md").write_text("not data")
    with zipfile.ZipFile(folder / "164825.zip", "w") as z:
        for member in ("164825-Locations.csv", "PV16-164825-1-Locations.csv", "PV16-164825-2-Locations.csv",
                       "164825-Argos.csv", "164825-Behavior.csv"):
            z.writestr(member, "x")
    # un-numbered Locations (newest Argos rows) plus the highest solver run (FastGPS); run 1 is left out, and said so
    assert listing([folder]) == [
        ("164825.zip!164825-Argos.csv", False, None), ("164825.zip!164825-Behavior.csv", False, None),
        ("164825.zip!164825-Locations.csv", False, None),
        ("164825.zip!PV16-164825-1-Locations.csv", False, "older solver run"),
        ("164825.zip!PV16-164825-2-Locations.csv", False, None), ("lotek.csv", False, None)]
    assert listing([folder / "lotek.csv"]) == [("lotek.csv", True, None)]


@pytest.mark.parametrize("names", [
    ["Turtle-01-Locations.csv", "Turtle-02-Locations.csv"],  # ids with a hyphen are not solver runs
    ["PV16-164825-1-Locations.csv", "PV16-164830-1-Locations.csv"],  # two deployments' first runs
    ["Seal-01-Locations.csv", "Turtle-01-Locations.csv"],
    ["164825-1-Locations.csv", "164825-2-Locations.csv"],  # runs with no un-numbered file: nothing to group by
])
def test_files_that_only_look_like_solver_runs_are_all_kept(tmp_path, names):
    for name in names:
        (tmp_path / name).write_text("x")
    assert [skip for _, _, skip in listing([tmp_path])] == [None] * len(names)


def test_a_run_of_an_exact_id_is_grouped_with_it(tmp_path):
    for name in ("Turtle-Locations.csv", "Turtle-1-Locations.csv", "Turtle-2-Locations.csv"):
        (tmp_path / name).write_text("x")
    assert listing([tmp_path]) == [("Turtle-1-Locations.csv", False, "older solver run"),
                                   ("Turtle-2-Locations.csv", False, None), ("Turtle-Locations.csv", False, None)]


def test_nested_and_oversized_zip_members_are_left_out(tmp_path, monkeypatch):
    monkeypatch.setattr(team_import, "MAX_MEMBER_BYTES", 10)
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("inner.zip", "x")
        z.writestr("big-Locations.csv", "x" * 11)
        z.writestr("ok.csv", "x" * 10)
    assert listing([archive]) == [("a.zip!big-Locations.csv", False, "larger than 0 MB unzipped"),
                                  ("a.zip!inner.zip", False, "a zip inside a zip (unzip it first)"),
                                  ("a.zip!ok.csv", False, None)]


class _NoClose:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


@pytest.fixture
def run(db, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "connect", lambda: _NoClose(db))
    team_file = tmp_path / "team.toml"
    team_file.write_text(TEAM, encoding="utf-8")

    def invoke(*args, team=None):
        if team is not None:
            team_file.write_text(team, encoding="utf-8")
        return runner.invoke(cli.app, ["import", str(team_file), *map(str, args)])
    return invoke


def count(db, sql):
    return db.execute(f"select count(*) as n from {sql}").fetchone()["n"]


@pytest.mark.db
def test_import_stores_maps_and_qcs_the_team_files(db, run):
    result = run(*(FIXTURES / f for f in FILES))
    assert result.exit_code == 0, result.output
    for name, n in FIXES.items():
        assert any(name in line and f"fixes={n}" in line for line in result.output.splitlines()), name
    assert "unresolved=1" in result.output and "2 fixes have no deployment" in result.output
    assert count(db, "raw.record where source = 'team' and kind = 'fix'") == sum(FIXES.values())
    assert count(db, "canonical.event where source = 'team'") == sum(FIXES.values()) - 2
    errors = [r["error"] for r in db.execute("select error from raw.mapping_error where source = 'team'")]
    assert sorted(e.split(" has no")[0] for e in errors) == ["ValueError: tag 70499", "ValueError: tag LH2024_C"]
    s = db.execute("select access, taxa, footprint is not null as fp from canonical.study").fetchone()
    assert s == {"access": "private", "fp": True,
                 "taxa": ["Canis lupus", "Carcharhinus plumbeus", "Caretta caretta", "Halichoerus grypus",
                          "Pandion haliaetus"]}
    steps = [(r["source"], r["step"], r["status"]) for r in db.execute("select * from ops.ingest_run order by id")]
    assert steps == [("team", "import", "ok"), ("team", "map", "ok"), ("team", "qc", "ok")]
    # scoped QC ran (B and Z classes are flagged) and the tile views were refreshed
    assert count(db, "canonical.event where 'low_argos_class' = any(qc_flags)") > 0
    assert count(db, "tiles.event_density where source = 'team'") > 0


@pytest.mark.db
def test_reimporting_the_same_files_changes_nothing(db, run):
    run(*(FIXTURES / f for f in FILES))
    before = db.execute("select source_key, xmin::text as x, fetched_at from raw.record order by 1").fetchall()
    events = db.execute("select uid, xmin::text as x from canonical.event order by 1").fetchall()
    result = run(*(FIXTURES / f for f in FILES))
    assert result.exit_code == 0 and "new=0" in result.output and "new=1" not in result.output
    assert db.execute("select source_key, xmin::text as x, fetched_at from raw.record order by 1").fetchall() == before
    assert db.execute("select uid, xmin::text as x from canonical.event order by 1").fetchall() == events


@pytest.mark.db
def test_editing_the_team_file_re_resolves_stored_fixes(db, run):
    run(*(FIXTURES / f for f in FILES))
    widened = TEAM + """
[[deployment]]
tag = "70499"
vendor = "kineis"
animal = "G2"
species = "Halichoerus grypus"
deploy_on = 2025-08-01T00:00:00Z
"""
    result = run(team=widened.replace('tag = "171001"', 'tag = "999999"'))  # no files: the stored fixes re-resolve
    assert result.exit_code == 0, result.output
    errors = {r["error"].split(" has no")[0] for r in db.execute("select error from raw.mapping_error")}
    assert errors == {"ValueError: tag 171001", "ValueError: tag LH2024_C"}
    assert count(db, "canonical.event where deployment_uid like 'team:fixture-team:dep:G2:%'") == 1
    # the shark's old deployment is gone with its events, not left behind on the map
    assert count(db, "canonical.deployment where uid like '%:S1:171001:%'") == 0
    assert count(db, "canonical.event where scientific_name = 'Carcharhinus plumbeus'") == 0


@pytest.mark.db
def test_vendor_option_and_unrecognised_files(db, run, tmp_path):
    odd = tmp_path / "positions.dat"
    odd.write_bytes((FIXTURES / "argos-diag.txt").read_bytes())
    unknown = tmp_path / "notes.csv"
    unknown.write_text("a,b\n1,2\n")
    result = run(unknown)
    assert result.exit_code == 1 and "not a recognised vendor file" in result.output
    assert run(odd, "--vendor", "argos").exit_code == 0
    assert count(db, "raw.record where kind = 'fix'") == 3
    assert run(odd, "--vendor", "telonics").exit_code != 0


@pytest.mark.db
def test_a_bad_team_file_stops_before_touching_the_database(db, run):
    result = run(team=TEAM.replace('vendor = "lotek"', 'vendor = "telonics"'))
    assert result.exit_code == 2 and "unknown vendor 'telonics'" in result.output
    assert count(db, "ops.ingest_run") == 0


@pytest.mark.db
def test_a_portal_zip_with_two_locations_files_stores_shared_rows_once(db, run, tmp_path):
    solved = (FIXTURES / "wc-2024-1-Locations.csv").read_text(encoding="utf-8")
    argos_only = "\n".join(line for line in solved.splitlines() if "FastGPS" not in line) + "\n"
    archive = tmp_path / "222222.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("222222-Locations.csv", argos_only)
        z.writestr("LH2024_B-222222-1-Locations.csv", solved)
        z.writestr("222222-Argos.csv", "DeployID,Ptt,Instr,RecordType\n")
    first = run(archive, "--vendor", "wildlife_computers")  # a forced vendor does not make the Argos.csv an error
    assert first.exit_code == 0, first.output
    assert "222222-Argos.csv" in first.output and "left out" in first.output
    assert count(db, "raw.record where kind = 'fix'") == 5
    again = run(archive)
    assert again.exit_code == 0 and "new=1" not in again.output and "new=0" in again.output


@pytest.mark.db
def test_missing_paths_fail_before_anything_is_written(db, run, tmp_path):
    result = run(tmp_path / "nope.csv")
    assert result.exit_code == 2 and "does not exist" in result.output
    assert count(db, "ops.ingest_run") == 0


@pytest.mark.db
def test_date_order_option_reaches_the_lotek_parser(db, run, tmp_path):
    from tests.test_vendor_lotek import AMBIGUOUS
    odd = tmp_path / "lotek.csv"
    odd.write_text(AMBIGUOUS)
    result = run(odd)
    assert result.exit_code == 1 and "--date-order" in result.output
    assert run(odd, "--date-order", "dmy").exit_code == 0
    assert count(db, "raw.record where kind = 'fix' and payload #>> '{row,ts}' like '2024-04-03%'") == 1
    assert run(odd, "--date-order", "ymd").exit_code == 2


@pytest.mark.db
def test_two_teams_importing_the_same_rows_keep_their_own_records(db, run):
    assert run(FIXTURES / "lotek-webservice.csv").exit_code == 0
    other = TEAM.replace('id = "fixture-team"', 'id = "other-team"')
    assert run(FIXTURES / "lotek-webservice.csv", team=other).exit_code == 0
    by_study = {r["s"]: r["n"] for r in db.execute(
        "select payload->>'study' as s, count(*) as n from raw.record where kind = 'fix' group by 1")}
    assert by_study == {"fixture-team": 3, "other-team": 3}
    assert count(db, "canonical.event where study_uid = 'team:fixture-team'") == 3
    assert count(db, "canonical.event where study_uid = 'team:other-team'") == 3


@pytest.mark.db
def test_reimporting_a_file_from_another_path_changes_nothing(db, run, tmp_path):
    run(FIXTURES / "lotek-webservice.csv")
    records = "select source_key, xmin::text as x, payload->>'file' as f from raw.record order by 1"
    before = db.execute(records).fetchall()
    moved = tmp_path / "copy.csv"
    shutil.copy(FIXTURES / "lotek-webservice.csv", moved)
    result = run(moved)
    assert "new=0" in result.output
    # the record keeps the file that first brought it
    assert db.execute(records).fetchall() == before


def doppler_fixes(db):
    return [r["payload"]["row"] for r in db.execute(
        "select payload from raw.record where kind = 'fix' and payload #>> '{row,fix_type}' = 'Doppler' "
        "and payload #>> '{row,tag}' = '286541'")]


@pytest.mark.db
def test_a_later_doppler_revision_replaces_the_earlier_one(db, run, tmp_path):
    messages = json.loads((FIXTURES / "kineis-bulk.json").read_text(encoding="utf-8"))["contents"]
    rev1, rev2 = tmp_path / "rev1.json", tmp_path / "rev2.json"
    rev1.write_text(json.dumps({"contents": [messages[0]]}))  # location 501, revision 1
    rev2.write_text(json.dumps({"contents": [messages[1]]}))  # location 501, revision 2, moved
    run(rev1)
    run(rev2)
    (fix,) = doppler_fixes(db)
    assert fix["extras"]["doppler_revision"] == 2 and fix["lat"] == 41.51
    run(rev1)  # the older revision arriving again does not win
    (fix,) = doppler_fixes(db)
    assert fix["extras"]["doppler_revision"] == 2
    assert count(db, "canonical.event where sensor_type = 'argos'") == 1


@pytest.mark.db
@pytest.mark.parametrize("name, old, new", [
    ("wc-2024-1-Locations.csv", "36.1012,-75.3301", "36.1050,-75.3330"),  # a FastGPS re-solve
    ("argos-getcsv.csv", '"36.91234";"-75.61234"', '"36.92000";"-75.60000"'),  # Argos reprocessing
])
def test_a_repositioned_fix_updates_in_place(db, run, tmp_path, name, old, new):
    text = (FIXTURES / name).read_text(encoding="utf-8")
    assert old in text
    revised = tmp_path / name
    revised.write_text(text.replace(old, new), encoding="utf-8")
    run(FIXTURES / name)
    n = count(db, "raw.record where kind = 'fix'")
    result = run(revised)
    assert count(db, "raw.record where kind = 'fix'") == n and re.search(r"new=1\b", result.output)
    lat = float(new.replace('"', "").replace(";", ",").split(",")[0])
    assert count(db, f"canonical.event where ST_Y(geom) = {lat}") == 1


@pytest.mark.db
def test_removing_deploy_off_clears_it(db, run):
    assert run().exit_code == 0
    dep = "canonical.deployment where uid like '%:T1:%'"
    assert db.execute(f"select deploy_off from {dep}").fetchone()["deploy_off"] is not None
    assert run(team=TEAM.replace("deploy_off = 2016-08-01T00:00:00Z\n", "")).exit_code == 0
    assert db.execute(f"select deploy_off from {dep}").fetchone()["deploy_off"] is None


@pytest.mark.db
def test_a_file_the_csv_reader_rejects_fails_alone(db, run, tmp_path):
    header = (FIXTURES / "wc-2024-1-Locations.csv").read_text(encoding="utf-8").splitlines()[0]
    broken = tmp_path / "a-Locations.csv"
    broken.write_text(f'{header}\nX,1,SPOT,"{"x" * 200_000}"\n')  # a field over the csv module's limit
    result = run(broken, FIXTURES / "lotek-webservice.csv")
    assert result.exit_code == 1 and "field larger than field limit" in result.output
    assert count(db, "raw.record where kind = 'fix'") == 3  # the other file was imported


@pytest.mark.db
def test_shortening_a_deployment_updates_the_study_extent_in_the_same_import(db, run):
    run(FIXTURES / "kineis-bulk.json")
    end = "select time_end from canonical.study where uid = 'team:fixture-team'"
    assert db.execute(end).fetchone()["time_end"].isoformat() == "2025-08-10T19:02:00.500000+00:00"
    shorter = TEAM.replace("deploy_on = 2025-08-01T00:00:00Z", "deploy_on = 2025-08-01T00:00:00Z\n"
                           "deploy_off = 2025-08-10T15:30:00Z")
    assert run(team=shorter).exit_code == 0
    assert db.execute(end).fetchone()["time_end"].isoformat() == "2025-08-10T15:10:18.001000+00:00"


@pytest.mark.db
def test_renaming_an_animal_leaves_no_old_rows(db, run):
    run(FIXTURES / "wc-2016-Locations.csv")
    assert run(team=TEAM.replace('animal = "T1"', 'animal = "T1-renamed"')).exit_code == 0
    assert count(db, "canonical.individual where uid = 'team:fixture-team:T1'") == 0
    assert count(db, "canonical.event e join canonical.deployment d on d.uid = e.deployment_uid "
                     "where d.individual_uid = 'team:fixture-team:T1-renamed'") == 4


LOTEK = "Device ID,Date & Time [GMT],Latitude,Longitude,Fix Status\n"


@pytest.mark.db
def test_lotek_fixes_in_the_same_minute_are_all_kept(db, run, tmp_path):
    # Excel re-saves Lotek times to the minute (serials to ~86 s): fixes of a burst share a time, not a position
    burst = tmp_path / "burst.csv"
    burst.write_text(LOTEK + "".join(f"45001,9/14/2024 13:00,35.{i}000,-76.5,3D Fix\n" for i in range(1, 4)))
    result = run(burst)
    assert "fixes=3" in result.output and count(db, "raw.record where kind = 'fix'") == 3


@pytest.mark.db
def test_rows_sharing_a_key_are_counted_not_dropped_silently(db, run, tmp_path):
    header, *rows = (FIXTURES / "wc-2024-1-Locations.csv").read_text(encoding="utf-8").splitlines()
    same_second = rows[2].replace("36.1100,-75.3400", "36.2000,-75.4000")  # another Argos row, same Ptt and time
    one = tmp_path / "one-Locations.csv"
    one.write_text("\n".join([header, rows[2], same_second]) + "\n")
    result = run(one)
    assert "fixes=1" in result.output and "same second as another fix 1" in result.output
    # across files of one import too; the identical row in a second file is not a loss and is not counted
    other = tmp_path / "other-Locations.csv"
    other.write_text("\n".join([header, rows[2], rows[3]]) + "\n")
    third = tmp_path / "third-Locations.csv"
    third.write_text("\n".join([header, same_second]) + "\n")
    result = run(other, third)
    line = {name: next(x for x in result.output.splitlines() if name in x) for name in (other.name, third.name)}
    assert "same second" not in line[other.name] and "same second as another fix 1" in line[third.name]


def test_a_zip_in_memory_is_read_like_a_zip_file(tmp_path):
    archive = tmp_path / "164825.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for member in ("164825-Locations.csv", "PV16-164825-1-Locations.csv", "PV16-164825-2-Locations.csv"):
            z.writestr(member, "x")
    from_bytes = [(i.name, i.data, i.explicit, i.skip)
                  for i in team_import.zip_inputs("feed/164825.zip", archive.read_bytes())]
    from_file = [(i.name.replace(str(archive), "feed/164825.zip"), i.data, i.explicit, i.skip)
                 for i in team_import.read_inputs([tmp_path])]
    assert from_bytes == from_file and len(from_bytes) == 3


@pytest.mark.db
def test_import_inputs_stores_what_a_file_import_would(db, run, tmp_path):
    from animalcentral.team import load_team
    archive = tmp_path / "222222.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("LH2024_B-222222-1-Locations.csv", (FIXTURES / "wc-2024-1-Locations.csv").read_bytes())
    assert run(archive).exit_code == 0
    stored = db.execute("select source_key, payload - 'file' as p from raw.record where kind = 'fix' "
                        "order by 1").fetchall()
    db.execute("truncate raw.record")
    db.commit()
    team = load_team(tmp_path / "team.toml")
    results = team_import.import_inputs(db, team, team_import.zip_inputs("feed:wc/222222.zip", archive.read_bytes()),
                                        None)
    assert [(r.name, r.fixes, r.error) for r in results] == [("feed:wc/222222.zip!LH2024_B-222222-1-Locations.csv",
                                                              5, None)]
    assert db.execute("select source_key, payload - 'file' as p from raw.record where kind = 'fix' "
                      "order by 1").fetchall() == stored
