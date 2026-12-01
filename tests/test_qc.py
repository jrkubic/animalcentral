import pytest

from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from animalcentral.qc import run_qc
from tests.factories import event, study, track

pytestmark = pytest.mark.db


def flags(db):
    return {r["uid"]: (r["qc_flags"], r["dup_of"])
            for r in db.execute("select uid, qc_flags, dup_of from canonical.event")}


def seed(db, *tracks_and_events, studies=(("s1", "atn"),)):
    for uid, source in studies:
        write(db, Mapped(study=[study(uid, source)]))
    for m in tracks_and_events:
        write(db, m)
    db.commit()


def test_low_argos_class_flagged(db):
    m, dep = track()
    m.event += [event("e1", dep, -75, 35, lc="B"), event("e2", dep, -75.01, 35, minutes=60, lc="2")]
    seed(db, m)
    run_qc(db)
    assert flags(db)["e1"][0] == ["low_argos_class"] and flags(db)["e2"][0] == []


def test_impossible_speed_flagged(db):
    m, dep = track()
    # 0.1 degree of longitude at 35N is about 9.1 km; covering that in 1 minute is about 150 m/s
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -74.9, 35.0, minutes=1)]
    seed(db, m)
    counts = run_qc(db)
    assert flags(db)["e1"][0] == [] and flags(db)["e2"][0] == ["speed"] and counts["speed"] == 1


def test_species_speed_limit_override(db):
    m, dep = track()
    # about 1.1 km in 1 minute is about 18 m/s: fine by default, too fast for a 5 m/s species limit
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.0, 35.01, minutes=1)]
    seed(db, m)
    run_qc(db)
    assert flags(db)["e2"][0] == []
    db.execute("insert into ops.speed_limit values ('Caretta caretta', 5)")
    db.commit()
    run_qc(db)
    assert flags(db)["e2"][0] == ["speed"]
    db.execute("delete from ops.speed_limit")
    db.commit()
    run_qc(db)  # flags are recomputed, so a removed limit clears the flag
    assert flags(db)["e2"][0] == []


def test_acoustic_and_deployment_events_skip_speed_check(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0, sensor="acoustic", lc="receiver"),
                event("e2", dep, -74.0, 35.0, minutes=1, sensor="acoustic", lc="receiver"),
                event("e3", dep, -73.0, 35.0, minutes=2, sensor="deployment", lc="user")]
    seed(db, m)
    assert run_qc(db)["speed"] == 0


def test_cross_source_duplicate_flagged(db):
    a, dep_a = track("s1", "atn")
    b, dep_b = track("s2", "movebank")
    a.event.append(event("atn:e1", dep_a, -75.0, 35.0, study_uid="s1", source="atn"))
    b.event.append(event("movebank:e1", dep_b, -75.0003, 35.0, minutes=0, study_uid="s2", source="movebank"))
    seed(db, a, b, studies=(("s1", "atn"), ("s2", "movebank")))
    run_qc(db)
    f = flags(db)
    assert f["movebank:e1"] == (["duplicate"], "atn:e1") and f["atn:e1"] == ([], None)


def test_cross_source_far_or_late_is_not_a_duplicate(db):
    a, dep_a = track("s1", "atn")
    b, dep_b = track("s2", "movebank")
    a.event.append(event("atn:e1", dep_a, -75.0, 35.0, study_uid="s1", source="atn"))
    b.event += [event("movebank:far", dep_b, -75.002, 35.0, study_uid="s2", source="movebank"),  # ~180 m
                event("movebank:late", dep_b, -75.0, 35.0, minutes=2, study_uid="s2", source="movebank")]
    seed(db, a, b, studies=(("s1", "atn"), ("s2", "movebank")))
    run_qc(db)
    assert all("duplicate" not in v[0] for v in flags(db).values())


def test_same_source_is_not_a_duplicate(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.0, 35.0)]
    seed(db, m)
    run_qc(db)
    assert all("duplicate" not in v[0] for v in flags(db).values())


def test_qc_is_idempotent_and_does_not_rewrite_rows(db):
    m, dep = track()
    m.event += [event("e1", dep, -75, 35, lc="B"), event("e2", dep, -74.9, 35.0, minutes=1)]
    seed(db, m)
    first = run_qc(db)
    xmin = db.execute("select uid, xmin::text from canonical.event order by uid").fetchall()
    assert run_qc(db) == first
    assert db.execute("select uid, xmin::text from canonical.event order by uid").fetchall() == xmin


def test_qc_refreshes_tile_views(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.01, 35.0, minutes=60)]
    seed(db, m)
    run_qc(db)
    assert db.execute("select n_points from tiles.tracks").fetchone()["n_points"] == 2


def test_flagged_events_drop_out_of_tracks_after_qc(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.01, 35.0, minutes=60),
                event("e3", dep, -75.02, 35.0, minutes=120, lc="Z")]
    seed(db, m)
    run_qc(db)
    assert db.execute("select n_points from tiles.tracks").fetchone()["n_points"] == 2


def test_deployment_event_between_fixes_is_not_flagged_for_speed(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0, sensor="gps", lc="gps"),
                event("e2", dep, -74.0, 35.0, minutes=1, sensor="deployment", lc="user"),
                event("e3", dep, -75.0, 35.001, minutes=10, sensor="gps", lc="gps")]
    seed(db, m)
    run_qc(db)
    assert all(v[0] == [] for v in flags(db).values())


def test_low_class_argos_fix_does_not_poison_next_fix(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -70.0, 35.0, minutes=10, lc="B"),
                event("e3", dep, -75.0, 35.001, minutes=20)]
    seed(db, m)
    run_qc(db)
    f = flags(db)
    assert f["e2"][0] == ["low_argos_class"] and f["e3"][0] == []


def test_null_class_argos_fix_is_still_speed_checked(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0, lc=None), event("e2", dep, -74.9, 35.0, minutes=1, lc=None)]
    seed(db, m)
    run_qc(db)
    assert flags(db)["e2"][0] == ["speed"]


def test_same_timestamp_different_place_is_flagged(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.0, 35.001)]
    seed(db, m)
    run_qc(db)
    assert flags(db)["e2"][0] == ["speed"] and flags(db)["e1"][0] == []


def test_same_timestamp_same_place_is_not_flagged(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.0, 35.0)]
    seed(db, m)
    run_qc(db)
    assert all(v[0] == [] for v in flags(db).values())


def test_dup_of_is_cleared_when_duplicate_goes_away(db):
    a, dep_a = track("s1", "atn")
    b, dep_b = track("s2", "movebank")
    a.event.append(event("atn:e1", dep_a, -75.0, 35.0, study_uid="s1", source="atn"))
    b.event.append(event("movebank:e1", dep_b, -75.0003, 35.0, study_uid="s2", source="movebank"))
    seed(db, a, b, studies=(("s1", "atn"), ("s2", "movebank")))
    run_qc(db)
    assert flags(db)["movebank:e1"] == (["duplicate"], "atn:e1")
    db.execute("delete from canonical.event where uid = 'atn:e1'")
    db.commit()
    run_qc(db)
    assert flags(db)["movebank:e1"] == ([], None)


def test_duplicate_points_at_smallest_uid(db):
    a, dep_a = track("s1", "atn")
    b, dep_b = track("s2", "movebank")
    a.event += [event("atn:e2", dep_a, -75.0, 35.0, study_uid="s1", source="atn"),
                event("atn:e1", dep_a, -75.0, 35.0001, study_uid="s1", source="atn")]
    b.event.append(event("movebank:e1", dep_b, -75.0, 35.0, study_uid="s2", source="movebank"))
    seed(db, a, b, studies=(("s1", "atn"), ("s2", "movebank")))
    run_qc(db)
    assert flags(db)["movebank:e1"] == (["duplicate"], "atn:e1")


def test_duplicate_needs_same_sensor_type(db):
    a, dep_a = track("s1", "atn")
    b, dep_b = track("s2", "movebank")
    a.event.append(event("atn:e1", dep_a, -75.0, 35.0, study_uid="s1", source="atn", sensor="argos"))
    b.event.append(event("movebank:e1", dep_b, -75.0, 35.0, study_uid="s2", source="movebank",
                         sensor="gps", lc="gps"))
    seed(db, a, b, studies=(("s1", "atn"), ("s2", "movebank")))
    run_qc(db)
    assert all(v == ([], None) for v in flags(db).values())


def test_duplicate_needs_same_species(db):
    a, dep_a = track("s1", "atn")
    b, dep_b = track("s2", "movebank", species="Pandion haliaetus")
    a.event.append(event("atn:e1", dep_a, -75.0, 35.0, study_uid="s1", source="atn"))
    b.event.append(event("movebank:e1", dep_b, -75.0, 35.0, study_uid="s2", source="movebank",
                         species="Pandion haliaetus"))
    seed(db, a, b, studies=(("s1", "atn"), ("s2", "movebank")))
    run_qc(db)
    assert all(v == ([], None) for v in flags(db).values())


def test_conflicting_species_limits_use_the_lowest(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.0, 35.01, minutes=1)]  # about 18 m/s
    seed(db, m)
    db.execute("insert into ops.speed_limit values ('Caretta caretta', 100), ('caretta caretta', 5)")
    db.commit()
    run_qc(db)
    assert flags(db)["e2"][0] == ["speed"]


def test_light_level_geolocator_fixes_are_not_drawn_as_tracks(db):
    # Geolocator positions are only good to ~150 km; joined into lines they zig-zag ~300 km per step and,
    # at pilot scale, paint the whole region solid. They stay in canonical.event and the export.
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0, sensor="light-level", lc=None),
                event("e2", dep, -72.0, 38.0, minutes=720, sensor="light-level", lc=None)]
    seed(db, m)
    run_qc(db)
    assert db.execute("select count(*) as n from tiles.tracks").fetchone()["n"] == 0
    assert db.execute("select count(*) as n from canonical.event").fetchone()["n"] == 2


def _team_and_atn(db):
    """A team track and an ATN track, each with a low-class fix and a too-fast fix, plus a cross-source pair."""
    a, dep_a = track("s1", "atn")
    t, dep_t = track("team:s", "team")
    d, dep_d = track("team:s", "team", animal="a2")  # its own deployment, so it only meets the ATN fix
    a.event += [event("atn:b", dep_a, -75.0, 35.0, study_uid="s1", source="atn", lc="B"),
                event("atn:1", dep_a, -75.0, 35.0, minutes=60, study_uid="s1", source="atn"),
                event("atn:fast", dep_a, -74.9, 35.0, minutes=61, study_uid="s1", source="atn")]
    t.event += [event("team:b", dep_t, -76.0, 34.0, study_uid="team:s", source="team", lc="Z"),
                event("team:1", dep_t, -76.0, 34.0, minutes=60, study_uid="team:s", source="team"),
                event("team:fast", dep_t, -75.9, 34.0, minutes=61, study_uid="team:s", source="team")]
    d.event.append(event("team:dup", dep_d, -75.0, 35.0001, minutes=60, study_uid="team:s", source="team"))
    seed(db, a, t, d, studies=(("s1", "atn"), ("team:s", "team")))


def test_scoped_qc_flags_only_its_source(db):
    _team_and_atn(db)
    counts = run_qc(db, source="team")
    f = flags(db)
    assert f["team:b"][0] == ["low_argos_class"] and f["team:fast"][0] == ["speed"] and f["team:1"][0] == []
    assert all(f[uid] == ([], None) for uid in ("atn:b", "atn:1", "atn:fast"))  # other sources are not touched
    assert f["team:dup"] == ([], None)  # the cross-source duplicate rule does not run scoped
    assert counts == {"low_argos_class": 1, "speed": 1, "duplicate": 0}  # counts are for the source only


def test_scoped_qc_keeps_other_sources_flags_and_the_last_duplicate_verdict(db):
    _team_and_atn(db)
    run_qc(db)  # a full run: flags both sources and finds the duplicate (the ATN copy: the team's own wins)
    before = flags(db)
    assert before["atn:1"] == (["duplicate"], "team:dup") and before["atn:fast"][0] == ["speed"]
    db.execute("update canonical.event set geom = 'SRID=4326;POINT(-76 34.0001)' where uid = 'team:fast'")
    db.execute("update canonical.event set geom = 'SRID=4326;POINT(-74.99 35)' where uid = 'atn:fast'")
    db.commit()
    run_qc(db, source="team")
    after = flags(db)
    assert after["team:fast"] == ([], None)  # recomputed for the team source
    assert {k: v for k, v in after.items() if k.startswith("atn:")} == {k: v for k, v in before.items()
                                                                        if k.startswith("atn:")}
    run_qc(db, source="atn")
    after = flags(db)
    assert after["atn:fast"] == ([], None)  # recomputed for ATN
    assert after["atn:1"] == (["duplicate"], "team:dup")  # kept from the full run


def test_scoped_qc_refreshes_tiles_unless_asked_not_to(db):
    _team_and_atn(db)
    density = "select count(*) as n from tiles.event_density where source = 'team'"
    run_qc(db, source="team", refresh_tiles=False)
    assert db.execute(density).fetchone()["n"] == 0
    run_qc(db, source="team")
    assert db.execute(density).fetchone()["n"] > 0


def test_the_team_copy_of_a_duplicate_is_kept(db):
    # A team that also archives its tags on Movebank: the public copy is flagged and points at the team's row, even
    # though 'movebank:' sorts before 'team:'. Between public sources the larger uid is still the one flagged.
    m, dep_m = track("s2", "movebank")
    t, dep_t = track("team:s", "team")
    m.event.append(event("movebank:e1", dep_m, -75.0, 35.0, study_uid="s2", source="movebank"))
    t.event.append(event("team:e1", dep_t, -75.0003, 35.0, study_uid="team:s", source="team"))
    a, dep_a = track("s1", "atn")
    a.event.append(event("atn:e1", dep_a, -75.0001, 35.0, study_uid="s1", source="atn"))
    seed(db, m, t, a, studies=(("s2", "movebank"), ("team:s", "team"), ("s1", "atn")))
    run_qc(db)
    f = flags(db)
    assert f["team:e1"] == ([], None)
    assert f["movebank:e1"] == (["duplicate"], "team:e1") and f["atn:e1"] == (["duplicate"], "team:e1")


def test_scoped_qc_releases_public_copies_of_team_fixes_that_are_gone(db):
    _team_and_atn(db)
    db.execute("update canonical.event set loc_quality = 'B' where uid = 'atn:1'")  # a flag of its own to keep
    db.commit()
    run_qc(db)
    assert flags(db)["atn:1"] == (["low_argos_class", "duplicate"], "team:dup")
    run_qc(db, source="team")
    assert flags(db)["atn:1"] == (["low_argos_class", "duplicate"], "team:dup")  # still a pair: kept
    db.execute("delete from canonical.event where uid = 'team:dup'")  # its deployment left the team file
    db.commit()
    run_qc(db, source="team")
    assert flags(db)["atn:1"] == (["low_argos_class"], None)


def test_scoped_qc_releases_public_copies_of_team_fixes_that_moved(db):
    _team_and_atn(db)
    run_qc(db)
    db.execute("update canonical.event set geom = 'SRID=4326;POINT(-74 35)' where uid = 'team:dup'")
    db.commit()
    run_qc(db, source="team")
    f = flags(db)
    assert f["atn:1"] == ([], None) and f["atn:fast"][0] == ["speed"]


def test_duplicate_pointers_are_indexed(db):
    (row,) = db.execute("select indexdef from pg_indexes where indexname = 'event_dup_of_idx'").fetchall()
    assert "dup_of" in row["indexdef"] and "WHERE (dup_of IS NOT NULL)" in row["indexdef"]
