"""Alert storage: evaluate() against the database, its transitions, and what is notified when."""
from datetime import datetime, timedelta, timezone

import pytest

from animalcentral import alerts
from animalcentral.canonical import write
from animalcentral.mappers import team as team_mapper
from animalcentral.mappers.common import Mapped
from animalcentral.team import load_team

UTC = timezone.utc
T0 = datetime(2024, 8, 1, tzinfo=UTC)
H = timedelta(hours=1)
LATER = T0 + 1000 * H
TEAM = """
[study]
id = "alert-team"
title = "Alert team"
contact = "Lead <lead@example.org>"
license = "CC-BY-4.0"

[[deployment]]
tag = "1"
vendor = "wildlife_computers"
animal = "LH-01"
species = "Caretta caretta"
deploy_on = 2024-08-01T00:00:00Z

[[deployment]]
tag = "2"
vendor = "wildlife_computers"
animal = "LH-02"
species = "Caretta caretta"
deploy_on = 2024-08-01T00:00:00Z
"""
QUIET = '\n[[alert]]\nid = "quiet"\nkind = "silence"\nhours = 48\nanimals = ["LH-01"]\n'
BOX = "POLYGON((-75 35,-74 35,-74 36,-75 36,-75 35))"
WEA = f'\n[[alert]]\nid = "wea"\nkind = "geofence"\non = "enter"\narea = "{BOX}"\narea_name = "The box"\n'


@pytest.fixture
def make_team(tmp_path):
    def make(*rules, extra=""):
        path = tmp_path / "team.toml"
        path.write_text(TEAM + "".join(rules) + extra, encoding="utf-8")
        return load_team(path)
    return make


def dep_uid(team, animal):
    d = next(d for d in team.deployments if d.animal == animal)
    return team_mapper.deployment_uid(team.key(d))


def seed(db, team, animal, *points):
    """Canonical rows for the team and fixes (hours from T0, lon, lat) for one animal."""
    m = team_mapper.map_study(team.id, team.study)
    for d in team.deployments:
        m.extend(team_mapper.map_deployment(team.key(d), team.payload(d)))
    m.event += [{"uid": f"team:{animal}:{h}", "deployment_uid": dep_uid(team, animal), "study_uid": f"team:{team.id}",
                 "ts": T0 + h * H, "geom": f"POINT({lon} {lat})", "sensor_type": "argos", "loc_quality": "2",
                 "scientific_name": "Caretta caretta", "source": "team", "source_record_id": f"{animal}:{h}"}
                for h, lon, lat in points]
    write(db, Mapped(**{k: getattr(m, k) for k in ("study", "individual", "tag", "deployment", "event")},
                     overwrite=m.overwrite))
    db.commit()


def stored(db):
    return db.execute("select * from ops.alert order by opened_at, rule_id, deployment_uid").fetchall()


def hours(ts):
    return None if ts is None else (ts - T0) / H


def brief(transitions):
    return [(t["transition"], t["rule"], t["animal"], hours(datetime.fromisoformat(t["opened_at"])))
            for t in transitions]


@pytest.mark.db
def test_episodes_are_stored_with_their_fix_and_message(db, make_team):
    team = make_team(QUIET)
    seed(db, team, "LH-01", (0, -75.5, 35.5), (10, -75.6, 35.6), (70, -75.7, 35.7))
    alerts.evaluate(db, team, LATER)
    gap, tail = stored(db)
    assert (gap["rule_id"], gap["kind"], gap["deployment_uid"], gap["severity"]) == (
        "quiet", "silence", dep_uid(team, "LH-01"), "warning")
    assert (hours(gap["opened_at"]), hours(gap["closed_at"]), gap["close_reason"]) == (58, 70, "fix received")
    assert (gap["event_uid"], gap["lon"], gap["lat"], hours(gap["fix_ts"])) == ("team:LH-01:10", -75.6, 35.6, 10)
    assert gap["message"] == "LH-01: no fix for more than 48 h (last fix 2024-08-01 10:00 UTC)"
    assert gap["details"] == {"hours": 48, "last_fix": "2024-08-01T10:00:00Z"}
    assert (hours(tail["opened_at"]), tail["closed_at"]) == (118, None)
    # LH-02 has no rule (animals = ["LH-01"])
    assert {r["deployment_uid"] for r in stored(db)} == {dep_uid(team, "LH-01")}


@pytest.mark.db
def test_re_evaluation_is_idempotent(db, make_team):
    team = make_team(QUIET, WEA)
    seed(db, team, "LH-01", (0, -75.5, 35.5), (10, -74.5, 35.5), (70, -75.7, 35.7))
    alerts.evaluate(db, team, LATER)
    before = stored(db)
    assert alerts.evaluate(db, team, LATER) == []
    assert stored(db) == before  # same rows, same ids, nothing re-notified


@pytest.mark.db
def test_the_first_evaluation_of_a_rule_is_silent_and_later_ones_are_live(db, make_team):
    team = make_team(QUIET)
    seed(db, team, "LH-01", (0, -75.5, 35.5), (10, -75.6, 35.6))
    first = alerts.evaluate(db, team, T0 + 100 * H, live=True)
    assert brief(first) == [("opened", "quiet", "LH-01", 58)]
    assert all(r["notified_open_at"] for r in stored(db))  # history: recorded as dealt with, never sent
    # a fix arrives: the episode closes, and that is news
    seed(db, team, "LH-01", (110, -75.6, 35.6))
    second = alerts.evaluate(db, team, T0 + 120 * H, live=True)
    assert brief(second) == [("closed", "quiet", "LH-01", 58)]
    assert second[0]["closed_at"] == "2024-08-05T14:00:00Z" and second[0]["close_reason"] == "fix received"
    (row,) = stored(db)
    assert row["notified_open_at"] is not None and row["notified_close_at"] is None  # to be sent
    # time passes with no fix: a new episode opens
    third = alerts.evaluate(db, team, T0 + 200 * H, live=True)
    assert brief(third) == [("opened", "quiet", "LH-01", 158)]
    assert stored(db)[-1]["notified_open_at"] is None


@pytest.mark.db
def test_an_episode_that_opened_and_closed_between_evaluations_gives_both_transitions(db, make_team):
    team = make_team(WEA)
    seed(db, team, "LH-01", (0, -75.5, 35.5))
    assert alerts.evaluate(db, team, T0 + H, live=True) == []
    seed(db, team, "LH-01", (5, -74.5, 35.5), (9, -73.5, 35.5))
    assert [t["transition"] for t in alerts.evaluate(db, team, T0 + 10 * H, live=True)] == ["opened", "closed"]
    (row,) = stored(db)
    assert row["notified_open_at"] is None and row["notified_close_at"] is None
    assert row["message"] == "LH-01 entered The box"


@pytest.mark.db
def test_non_live_evaluations_never_leave_anything_to_send(db, make_team):
    team = make_team(QUIET)
    seed(db, team, "LH-01", (0, -75.5, 35.5))
    alerts.evaluate(db, team, T0 + 10 * H)
    seed(db, team, "LH-01", (100, -75.5, 35.5))
    transitions = alerts.evaluate(db, team, T0 + 200 * H)  # `alerts` without --notify
    assert [t["transition"] for t in transitions] == ["opened", "closed", "opened"]
    assert not alerts.pending(db, team)


@pytest.mark.db
def test_stale_episodes_are_deleted(db, make_team):
    team = make_team(QUIET, WEA)
    seed(db, team, "LH-01", (0, -75.5, 35.5), (10, -74.5, 35.5), (70, -75.7, 35.7))
    alerts.evaluate(db, team, LATER)
    assert {r["rule_id"] for r in stored(db)} == {"quiet", "wea"}
    # QC now flags the fix inside the box: that geofence episode no longer exists
    db.execute("update canonical.event set qc_flags = '{speed}' where uid = 'team:LH-01:10'")
    db.commit()
    alerts.evaluate(db, team, LATER)
    assert {r["rule_id"] for r in stored(db)} == {"quiet"}
    # the rule leaves the team file: its alerts and its stored rule go
    alerts.evaluate(db, make_team(WEA), LATER)
    assert stored(db) == [] and [r["rule_id"] for r in db.execute("select rule_id from ops.alert_rule")] == ["wea"]


@pytest.mark.db
def test_a_rule_whose_settings_change_is_evaluated_afresh_and_silently(db, make_team):
    team = make_team(QUIET)
    seed(db, team, "LH-01", (0, -75.5, 35.5), (60, -75.5, 35.5))
    alerts.evaluate(db, team, T0 + 61 * H, live=True)
    assert [hours(r["opened_at"]) for r in stored(db)] == [48]
    shorter = make_team(QUIET.replace("hours = 48", "hours = 24"))
    transitions = alerts.evaluate(db, shorter, T0 + 61 * H, live=True)
    assert [hours(r["opened_at"]) for r in stored(db)] == [24]
    assert transitions and not alerts.pending(db, shorter)


@pytest.mark.db
def test_a_closed_episode_whose_closing_fix_is_flagged_reopens(db, make_team):
    team = make_team(QUIET)
    seed(db, team, "LH-01", (0, -75.5, 35.5), (60, -75.5, 35.5))
    alerts.evaluate(db, team, T0 + 70 * H)
    db.execute("update canonical.event set qc_flags = '{low_argos_class}' where uid = 'team:LH-01:60'")
    db.commit()
    assert alerts.evaluate(db, team, T0 + 70 * H, live=True) == []
    (row,) = stored(db)
    assert row["closed_at"] is None and row["notified_close_at"] is None


@pytest.mark.db
def test_a_fix_on_the_edge_of_a_geofence_is_inside(db, make_team):
    team = make_team(WEA)
    # outside, on the west edge, outside, on a corner, a hair outside the north edge
    seed(db, team, "LH-01", (0, -75.5, 35.5), (1, -75, 35.5), (2, -75.5, 35.5), (3, -74, 36), (4, -74.5, 36.000001))
    alerts.evaluate(db, team, LATER)
    assert [(hours(r["opened_at"]), hours(r["closed_at"])) for r in stored(db)] == [(1, 2), (3, 4)]


@pytest.mark.db
def test_an_invalid_area_is_a_clear_error(db, make_team):
    bowtie = WEA.replace(BOX, "POLYGON((-75 35,-74 36,-74 35,-75 36,-75 35))")
    with pytest.raises(alerts.AlertError, match="alert wea: the area is not a valid polygon: Self-intersection"):
        alerts.evaluate(db, make_team(bowtie), LATER)


@pytest.mark.db
def test_rebuild_recomputes_from_scratch_without_notifying(db, make_team):
    team = make_team(QUIET)
    seed(db, team, "LH-01", (0, -75.5, 35.5))
    alerts.evaluate(db, team, T0 + 10 * H)
    seed(db, team, "LH-01", (100, -75.5, 35.5))
    alerts.evaluate(db, team, T0 + 200 * H, live=True)
    assert alerts.pending(db, team)
    transitions = alerts.rebuild(db, team, T0 + 200 * H)
    assert [t["transition"] for t in transitions] == ["opened", "closed", "opened"]
    assert [(hours(r["opened_at"]), hours(r["closed_at"])) for r in stored(db)] == [(48, 100), (148, None)]
    assert not alerts.pending(db, team)
