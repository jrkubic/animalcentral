import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from animalcentral import alerts
from animalcentral.mapping import map_source
from animalcentral.qc import run_qc
from animalcentral.team import load_team
from animalcentral.team_import import import_team

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "demo"
UTC = timezone.utc


def make_demo():
    if "make_demo" not in sys.modules:  # dataclasses look their module up in sys.modules
        spec = importlib.util.spec_from_file_location("make_demo", ROOT / "scripts" / "make_demo.py")
        sys.modules["make_demo"] = module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return sys.modules["make_demo"]


def test_committed_demo_is_what_the_script_writes(tmp_path):
    make_demo().main(tmp_path)
    written = sorted(p.name for p in tmp_path.iterdir())
    assert written == sorted(p.name for p in DEMO.iterdir())
    for name in written:
        assert (tmp_path / name).read_bytes() == (DEMO / name).read_bytes(), f"demo/{name} is stale: run make_demo.py"


def test_demo_is_small_and_labelled_synthetic():
    team = load_team(DEMO / "team.toml")
    assert team.study["title"].startswith("DEMO (synthetic)")
    assert sum(len(p.read_bytes().splitlines()) for p in DEMO.iterdir()) < 6000
    assert make_demo().WEA_WKT in (DEMO / "README.md").read_text(encoding="utf-8")


@pytest.fixture
def demo_db(db):
    results = import_team(db, load_team(DEMO / "team.toml"), [DEMO], None)
    map_source(db, "team")
    run_qc(db, source="team")
    return db, results


def fixes(db, animal, where="true"):
    return db.execute(
        "select e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.sensor_type, e.loc_quality, e.qc_flags "
        "from canonical.event e join canonical.deployment d on d.uid = e.deployment_uid "
        "join canonical.individual i on i.uid = d.individual_uid "
        f"where i.source_individual_id = %s and {where} order by e.ts", (animal,)).fetchall()


@pytest.mark.db
def test_demo_imports_with_nothing_unresolved(demo_db):
    db, results = demo_db
    assert {r.vendor for r in results} == {"wildlife_computers", "lotek", "argos", "kineis"}
    assert not any(r.error for r in results) and sum(r.unresolved for r in results) == 0
    assert db.execute("select count(*) as n from raw.mapping_error").fetchone()["n"] == 0
    animals = {r["source_individual_id"] for r in db.execute("select source_individual_id from canonical.individual")}
    assert animals == {"LH-01", "LH-02", "LH-03", "OS-01", "OS-02", "SH-01", "GS-01"}


@pytest.mark.db
def test_demo_speeds_are_realistic(demo_db):
    db, _ = demo_db
    flags = db.execute("select sensor_type, loc_quality, qc_flags from canonical.event "
                       "where cardinality(qc_flags) > 0").fetchall()
    assert not [f for f in flags if "speed" in f["qc_flags"]]
    assert {f["loc_quality"] for f in flags} <= {"B", "Z"}  # only low Argos classes are flagged
    total = db.execute("select count(*) as n from canonical.event where sensor_type = 'argos'").fetchone()["n"]
    assert 0.2 < len(flags) / total < 0.5  # B and Z are common in turtle and fin-tag data


@pytest.mark.db
def test_lh01_enters_the_wind_energy_area(demo_db):
    db, _ = demo_db
    inside = "not ('low_argos_class' = any(e.qc_flags)) and ST_Within(e.geom, ST_GeomFromText(%s, 4326))"
    hits = db.execute(
        "select min(e.ts) as first, max(e.ts) as last, count(*) as n from canonical.event e "
        "join canonical.deployment d on d.uid = e.deployment_uid "
        "join canonical.individual i on i.uid = d.individual_uid "
        f"where i.source_individual_id = 'LH-01' and {inside}", (make_demo().WEA_WKT,)).fetchone()
    assert hits["n"] >= 10 and datetime(2024, 8, 8, tzinfo=UTC) < hits["first"] < datetime(2024, 8, 14, tzinfo=UTC)
    assert hits["last"] < datetime(2024, 8, 26, tzinfo=UTC)
    for other in ("LH-02", "LH-03"):
        assert not db.execute(
            "select 1 from canonical.event e join canonical.deployment d on d.uid = e.deployment_uid "
            "join canonical.individual i on i.uid = d.individual_uid "
            f"where i.source_individual_id = %s and {inside}", (other, make_demo().WEA_WKT)).fetchone()


@pytest.mark.db
def test_lh02_goes_silent_in_mid_september(demo_db):
    db, _ = demo_db
    last = fixes(db, "LH-02")[-1]["ts"]
    assert datetime(2024, 9, 13, tzinfo=UTC) < last <= datetime(2024, 9, 14, 6, 40, tzinfo=UTC)


@pytest.mark.db
def test_lh03_stays_within_200_m_for_six_days(demo_db):
    db, _ = demo_db
    good = [f for f in fixes(db, "LH-03") if not f["qc_flags"]]
    # the longest run of consecutive unflagged fixes that all lie within 200 m of the run's first fix
    best, start = timedelta(0), 0
    for i in range(1, len(good)):
        while db.execute("select ST_Distance(ST_MakePoint(%s, %s)::geography, ST_MakePoint(%s, %s)::geography) > 200 "
                         "as far", (good[start]["lon"], good[start]["lat"], good[i]["lon"], good[i]["lat"])
                         ).fetchone()["far"]:
            start += 1
        best = max(best, good[i]["ts"] - good[start]["ts"])
    assert best >= timedelta(days=6)


@pytest.mark.db
def test_demo_alerts_are_exactly_the_four_scenarios(demo_db):
    db, _ = demo_db
    team = load_team(DEMO / "team.toml")
    found = alerts.rebuild(db, team, datetime(2026, 11, 13, tzinfo=UTC))

    def episodes():
        return db.execute(
            "select i.source_individual_id as animal, a.rule_id, a.severity, a.opened_at, a.closed_at, a.close_reason "
            "from ops.alert a join canonical.deployment d on d.uid = a.deployment_uid "
            "join canonical.individual i on i.uid = d.individual_uid order by animal, a.opened_at").fetchall()
    rows = episodes()
    assert [(r["animal"], r["rule_id"], r["severity"], r["close_reason"]) for r in rows] == [
        ("LH-01", "kitty-hawk-wea", "warning", "left the area"),
        ("LH-02", "turtle-silence", "warning", "deployment ended"),
        ("LH-03", "turtle-stationary", "critical", "moved more than 200 m"),
        ("OS-02", "osprey-battery", "warning", None)]
    lh01, lh02, lh03, os02 = rows

    def day(ts):
        return ts.astimezone(UTC).strftime("%d %b")
    assert (day(lh01["opened_at"]), day(lh01["closed_at"])) == ("12 Aug", "18 Aug")
    assert datetime(2024, 9, 16, tzinfo=UTC) <= lh02["opened_at"] <= datetime(2024, 9, 16, 6, 40, tzinfo=UTC)
    assert lh02["closed_at"] == datetime(2024, 11, 30, tzinfo=UTC)
    assert (day(lh03["opened_at"]), day(lh03["closed_at"])) == ("20 Aug", "27 Aug")
    assert day(os02["opened_at"]) == "05 Oct" and os02["closed_at"] is None  # the collar keeps fading
    assert len(found) == 7 and not alerts.pending(db, team)  # history: nothing to send
    assert alerts.rebuild(db, team, datetime(2026, 11, 13, tzinfo=UTC)) and episodes() == rows  # deterministic


def test_demo_area_file_is_the_approximate_outline_and_says_so():
    import json
    data = json.loads((DEMO / make_demo().WEA_FILE).read_text(encoding="utf-8"))
    (feature,) = data["features"]
    assert "APPROXIMATE" in feature["properties"]["note"] and "not the official" in feature["properties"]["note"]
    rule = next(r for r in load_team(DEMO / "team.toml").alerts if r.kind == "geofence")
    assert rule.area_wkt == make_demo().WEA_WKT
