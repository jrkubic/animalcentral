"""Environmental data (issue #22) against the database: where fires are asked for, what a pull stores and remembers,
how a refused key or a failing request reads, and the fire alert rule."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from animalcentral import alerts, cli, watch
from animalcentral import environment as env_data
from animalcentral.canonical import write
from animalcentral.environment import firms, hms
from animalcentral.http import Http
from animalcentral.mappers import team as team_mapper
from animalcentral.mappers.common import Mapped
from animalcentral.ops import get_cursor
from animalcentral.team import load_team

UTC = timezone.utc
H = timedelta(hours=1)
KEY = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"  # the shape of a FIRMS map key: 32 lower-case hex digits
FIXTURES = Path(__file__).parent / "fixtures" / "environment"
TEAM = """
[study]
id = "moose-team"
title = "Moose team"
contact = "Lead <lead@example.org>"
license = "CC-BY-4.0"

[[deployment]]
tag = "1"
vendor = "vectronic"
animal = "M-01"
species = "Alces alces"
deploy_on = 2024-01-01T00:00:00Z

[[deployment]]
tag = "2"
vendor = "vectronic"
animal = "M-02"
species = "Alces alces"
deploy_on = 2024-01-01T00:00:00Z
deploy_off = 2024-03-01T00:00:00Z
"""
FIRE = '\n[environment.fire]\nmap_key_env = "FIRMS_MAP_KEY"\n'
SMOKE = "\n[environment.smoke]\n"


@pytest.fixture
def make_team(tmp_path):
    def make(*parts):
        path = tmp_path / "team.toml"
        path.write_text(TEAM + "".join(parts), encoding="utf-8")
        return load_team(path)
    return make


def dep_uid(team, animal):
    d = next(d for d in team.deployments if d.animal == animal)
    return team_mapper.deployment_uid(team.key(d))


def seed(db, team, animal, *points):
    """Canonical rows for the team and GPS fixes (time, lon, lat) for one animal."""
    m = team_mapper.map_study(team.id, team.study)
    for d in team.deployments:
        m.extend(team_mapper.map_deployment(team.key(d), team.payload(d)))
    m.event += [{"uid": f"team:{animal}:{ts.isoformat()}", "deployment_uid": dep_uid(team, animal),
                 "study_uid": f"team:{team.id}", "ts": ts, "geom": f"POINT({lon} {lat})", "sensor_type": "gps",
                 "loc_quality": "gps", "scientific_name": "Alces alces", "source": "team",
                 "source_record_id": f"{animal}:{ts.isoformat()}"}
                for ts, lon, lat in points]
    write(db, Mapped(**{k: getattr(m, k) for k in ("study", "individual", "tag", "deployment", "event")},
                     overwrite=m.overwrite))
    db.commit()


def http():
    return Http(sleep=lambda s: None, retries=2, follow_redirects=False)


def area_url(source, box, days, first):
    return f"{firms.BASE}/area/csv/{KEY}/{source}/{','.join(f'{v:.4f}' for v in box)}/{days}/{first}"


HEADER = "latitude,longitude,bright_ti4,scan,track,acq_date,acq_time,satellite,instrument,confidence,version," \
         "bright_ti5,frp,daynight\n"


def csv_row(lat, lon, day, hhmm, confidence="n", frp=12.5):
    return f"{lat},{lon},330.1,0.4,0.4,{day},{hhmm},N20,VIIRS,{confidence},2.0NRT,290.2,{frp},D\n"


# --- where to look -------------------------------------------------------------------------------------------------

@pytest.mark.db
def test_fires_are_asked_for_around_each_animal_in_the_window(db, make_team):
    team = make_team(FIRE)
    t = datetime(2024, 2, 10, tzinfo=UTC)
    seed(db, team, "M-01", (t, -91.8, 47.9), (t + 5 * H, -91.7, 48.0), (t + 6 * H, 10.0, 10.0))
    db.execute("update canonical.event set qc_flags = '{speed}' where ST_X(geom) = 10")  # an outlier: no box for it
    seed(db, team, "M-02", (t - timedelta(days=3), -92.5, 47.95))  # nothing in the window: its last fix stands in
    db.commit()
    (box,) = env_data.areas(db, team, date(2024, 2, 10), date(2024, 2, 10), 50)  # the two boxes overlap: one
    m01, m02 = env_data.pad((-91.8, 47.9, -91.7, 48.0), 50), env_data.pad((-92.5, 47.95, -92.5, 47.95), 50)
    assert box == pytest.approx(env_data.merge([m01, m02])[0]) and box[0] == m02[0]  # M-02's reaches further west
    assert env_data.areas(db, team, date(2024, 3, 20), date(2024, 3, 20), 50) == []  # no fix in the week before
    # both last seen on Feb 28; on Mar 3 only M-01 is still deployed (M-02 came off on Mar 1)
    end = datetime(2024, 2, 28, tzinfo=UTC)
    seed(db, team, "M-01", (end, -91.7, 48.0))
    seed(db, team, "M-02", (end, -92.5, 47.95))
    assert env_data.areas(db, team, date(2024, 3, 3), date(2024, 3, 3), 50) == [
        pytest.approx(env_data.pad((-91.7, 48.0, -91.7, 48.0), 50))]


@pytest.mark.db
def test_the_margin_widens_to_the_farthest_fire_rule(make_team):
    team = make_team(FIRE, '\n[[alert]]\nkind = "fire"\ndistance_km = 80\n')
    assert env_data.margin_km(team) == 80
    assert env_data.margin_km(make_team(FIRE)) == 50


# --- pulling -------------------------------------------------------------------------------------------------------

NOW = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)


@pytest.fixture
def live_team(db, make_team):
    team = make_team(FIRE, SMOKE)
    seed(db, team, "M-01", (NOW - 20 * H, -91.8, 47.9))
    return team


def hms_text(day_of_year: str) -> bytes:
    """The HMS fixture, dated another day."""
    return (FIXTURES / "hms-smoke-20250815.kml").read_text(encoding="utf-8").replace("2025227", day_of_year).encode()


@pytest.mark.db
def test_a_live_pull_stores_fires_and_plumes_and_remembers_where_it_got_to(db, live_team, httpx_mock):
    box = env_data.pad((-91.8, 47.9, -91.8, 47.9), 50)
    fire = HEADER + csv_row(47.945, -91.8, "2026-08-14", "1830")
    httpx_mock.add_response(url=area_url("VIIRS_NOAA20_NRT", box, 2, "2026-08-14"), text=fire)
    httpx_mock.add_response(url=area_url("VIIRS_NOAA21_NRT", box, 2, "2026-08-14"), text=HEADER)
    httpx_mock.add_response(url=hms.url(date(2026, 8, 14)), content=hms_text("2026226"), headers={"ETag": '"v1"'})
    httpx_mock.add_response(url=hms.url(date(2026, 8, 15)), status_code=404)
    fire_result, smoke_result = env_data.pull(db, live_team, now=NOW, env={"FIRMS_MAP_KEY": KEY}, http=http())
    assert (fire_result.records, fire_result.failures) == (1, [])
    assert fire_result.line() == "fire: 1 detections (2 requests, 2026-08-14 to 2026-08-15)"
    # the fixture's last Placemark is a Point
    assert smoke_result.line() == "smoke: 4 plumes (no file yet for 2026-08-15; 1 placemarks unreadable)"
    row = db.execute("select satellite, ts, confidence, frp, ST_X(geom) as lon from env.fire").fetchone()
    assert row == {"satellite": "VIIRS NOAA-20", "ts": datetime(2026, 8, 14, 18, 30, tzinfo=UTC),
                   "confidence": "nominal", "frp": 12.5, "lon": -91.8}
    plumes = db.execute("select uid, density, start_ts, ST_IsValid(geom) as ok from env.smoke order by uid").fetchall()
    assert [p["uid"] for p in plumes] == ["2026-08-14:1", "2026-08-14:2", "2026-08-14:3", "2026-08-14:4"]
    assert all(p["ok"] for p in plumes) and plumes[0]["start_ts"] == datetime(2026, 8, 14, 12, tzinfo=UTC)
    assert get_cursor(db, "team", "environment:moose-team:fire") == "2026-08-15"
    assert get_cursor(db, "team", "environment:smoke") == '{"etags": {"2026-08-14": "\\"v1\\""}, "last": "2026-08-15"}'


@pytest.mark.db
def test_an_unchanged_plume_file_is_not_read_again(db, live_team, httpx_mock):
    db.execute("insert into ops.cursor (source, key, value) values ('team', 'environment:smoke', "
               """'{"etags": {"2026-08-14": "\\"v1\\""}, "last": "2026-08-15"}')""")
    db.commit()
    httpx_mock.add_response(url=hms.url(date(2026, 8, 14)), status_code=304, match_headers={"If-None-Match": '"v1"'})
    httpx_mock.add_response(url=hms.url(date(2026, 8, 15)), content=hms_text("2026227"), headers={"ETag": '"w"'})
    team = load_team_text(live_team, SMOKE)
    (smoke,) = env_data.pull(db, team, now=NOW, http=http())
    assert smoke.line() == "smoke: 4 plumes (1 days unchanged; 1 placemarks unreadable)"
    assert db.execute("select count(*) as n from env.smoke where day = '2026-08-15'").fetchone()["n"] == 4


def load_team_text(team, *parts):
    """The same team with other [environment] tables."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "team.toml"
        path.write_text(TEAM + "".join(parts), encoding="utf-8")
        return load_team(path)


@pytest.mark.db
def test_a_refused_key_stops_the_fire_pull_without_showing_the_key(db, live_team, httpx_mock):
    box = env_data.pad((-91.8, 47.9, -91.8, 47.9), 50)
    httpx_mock.add_response(url=area_url("VIIRS_NOAA20_NRT", box, 2, "2026-08-14"), status_code=400,
                            text="Invalid MAP_KEY.")
    team = load_team_text(live_team, FIRE)
    (fire,) = env_data.pull(db, team, now=NOW, env={"FIRMS_MAP_KEY": KEY}, http=http())
    assert fire.failures == ["FIRMS refused the key, or its limit of 5,000 requests per 10 minutes was reached "
                             "(HTTP 400): check FIRMS_MAP_KEY"]
    assert get_cursor(db, "team", "environment:moose-team:fire") is None  # asked for again next cycle


@pytest.mark.db
def test_a_failing_request_is_listed_redacted_and_the_others_still_store(db, live_team, httpx_mock):
    box = env_data.pad((-91.8, 47.9, -91.8, 47.9), 50)
    for _ in range(3):  # the try and its two retries
        httpx_mock.add_response(url=area_url("VIIRS_NOAA20_NRT", box, 2, "2026-08-14"), status_code=503)
    httpx_mock.add_response(url=area_url("VIIRS_NOAA21_NRT", box, 2, "2026-08-14"),
                            text=HEADER + csv_row(47.95, -91.8, "2026-08-15", "0705"))
    team = load_team_text(live_team, FIRE)
    (fire,) = env_data.pull(db, team, now=NOW, env={"FIRMS_MAP_KEY": KEY}, http=http())
    assert fire.records == 1 and len(fire.failures) == 1
    assert fire.failures[0].startswith("VIIRS_NOAA20_NRT 2026-08-14+2d: GET https://firms.modaps.eosdis.nasa.gov/api/"
                                       "area/csv/***/VIIRS_NOAA20_NRT/") and "503 after 3 tries" in fire.failures[0]
    assert KEY not in " ".join(fire.failures)
    assert get_cursor(db, "team", "environment:moose-team:fire") is None


@pytest.mark.db
def test_a_missing_key_is_a_clear_failure(db, live_team):
    (fire,) = env_data.pull(db, load_team_text(live_team, FIRE), now=NOW, env={}, http=http())
    assert fire.failures == [f"set FIRMS_MAP_KEY in the environment (a FIRMS map key, free from {firms.KEY_URL})"]


@pytest.mark.db
def test_history_uses_the_archive_where_near_real_time_data_is_gone(db, make_team, httpx_mock):
    team = make_team('\n[environment.fire]\nmap_key_env = "FIRMS_MAP_KEY"\nsatellites = ["VIIRS_NOAA20"]\n')
    seed(db, team, "M-01", (datetime(2024, 8, 2, tzinfo=UTC), -91.8, 47.9))
    box = env_data.pad((-91.8, 47.9, -91.8, 47.9), 50)
    httpx_mock.add_response(url=f"{firms.BASE}/data_availability/csv/{KEY}/ALL",
                            text="data_id,min_date,max_date\nVIIRS_NOAA20_NRT,2026-06-01,2026-08-15\n"
                                 "VIIRS_NOAA20_SP,2018-04-01,2026-05-31\n")
    httpx_mock.add_response(url=area_url("VIIRS_NOAA20_SP", box, 3, "2024-08-01"),
                            text=HEADER + csv_row(47.95, -91.8, "2024-08-02", "1830").replace("2.0NRT", "2"))
    (fire,) = env_data.pull(db, team, now=NOW, start=date(2024, 8, 1), end=date(2024, 8, 3),
                            env={"FIRMS_MAP_KEY": KEY}, http=http())
    assert fire.records == 1 and not fire.failures
    assert db.execute("select source from env.fire").fetchone()["source"] == "VIIRS_NOAA20_SP"
    assert get_cursor(db, "team", "environment:moose-team:fire") is None  # history leaves the live cursor alone


@pytest.mark.db
def test_no_fixes_means_no_fire_requests(db, make_team):
    (fire,) = env_data.pull(db, make_team(FIRE), now=NOW, env={"FIRMS_MAP_KEY": KEY}, http=http())
    assert fire.line() == "fire: 0 detections (no fixes to look around)" and not fire.failures


# --- the fire rule -------------------------------------------------------------------------------------------------

T0 = datetime(2024, 8, 1, tzinfo=UTC)
RULE = '\n[[alert]]\nid = "fire"\nkind = "fire"\ndistance_km = 10\nsmoke = "medium"\nanimals = ["M-01"]\n'


def fire(lon, lat, hours, confidence="nominal", frp=12.5):
    ts = T0 + hours * H
    return firms.Detection(f"{lon}:{lat}:{hours}", "VIIRS_NOAA21_NRT", "VIIRS NOAA-21", ts, lon, lat, confidence, frp,
                           "D", "2.0NRT")


def plume(n, density, w, s, e, nn, start_h, end_h):
    return hms.Plume(n, T0 + start_h * H, T0 + end_h * H, density, "GOES-EAST",
                     f"POLYGON(({w} {s},{e} {s},{e} {nn},{w} {nn},{w} {s}))")


@pytest.fixture
def exposed(db, make_team):
    team = make_team(FIRE, SMOKE, RULE)
    seed(db, team, "M-01", (T0, -91.0, 47.0), (T0 + H, -91.8, 47.9), (T0 + 2 * H, -91.8, 47.91),
         (T0 + 3 * H, -90.5, 47.0), (T0 + 4 * H, -89.0, 46.0), (T0 + 5 * H, -89.0, 46.0))
    firms.store(db, [fire(-91.8, 47.945, 2),  # ~5 km north of hours 1 and 2
                     fire(-91.0, 47.027, 0, confidence="low"),  # ~3 km from hour 0, but low confidence
                     fire(-91.8, 47.92, 40)])  # next to hours 1 and 2, but 38 h later
    hms.store(db, T0.date(), [plume(1, "heavy", -89.5, 45.5, -88.5, 46.5, 3, 5),  # over hours 4 and 5
                              plume(2, "light", -91.5, 46.5, -90.5, 47.5, 0, 1)])  # over hour 0, but too thin
    db.commit()
    return team


@pytest.mark.db
def test_a_fire_rule_opens_near_a_fire_or_under_smoke(db, exposed):
    alerts.evaluate(db, exposed, T0 + 100 * H)
    near, smoky = db.execute("select * from ops.alert order by opened_at").fetchall()
    assert (near["opened_at"], near["closed_at"], near["close_reason"]) == (
        T0 + H, T0 + 3 * H, "no fire within 10 km and out of the smoke")
    assert near["event_uid"] == f"team:M-01:{(T0 + H).isoformat()}"
    assert near["message"] == "M-01: 5.0 km from a fire detected 2024-08-01 02:00 UTC (VIIRS NOAA-21, 12.5 MW)"
    assert near["details"] == {
        "distance_km": 10.0, "smoke": "medium", "hours": 24.0, "fire_km": pytest.approx(5.0, abs=0.01),
        "fire_at": "2024-08-01T02:00:00Z", "frp": 12.5, "satellite": "VIIRS NOAA-21", "fires": 1,
        "closest_km": pytest.approx(3.9, abs=0.05), "fixes": 2}
    assert (smoky["opened_at"], smoky["closed_at"]) == (T0 + 4 * H, None)
    assert smoky["message"] == "M-01: under heavy smoke (NOAA HMS, 2024-08-01 03:00 UTC to 2024-08-01 05:00 UTC)"
    assert smoky["details"]["smoke_density"] == "heavy" and "fire_km" not in smoky["details"]


@pytest.mark.db
def test_a_fire_rule_without_smoke_ignores_plumes_and_one_with_low_confidence_takes_more_fires(db, exposed, make_team):
    team = make_team(FIRE, SMOKE, '\n[[alert]]\nid = "fire"\nkind = "fire"\ndistance_km = 10\nmin_confidence = "low"\n')
    alerts.evaluate(db, team, T0 + 100 * H)
    rows = db.execute("select opened_at, closed_at, message from ops.alert order by opened_at").fetchall()
    # hour 0 now counts (the low-confidence fire), hours 1-2 as before; hours 4-5 are smoke only: no alert
    assert [(r["opened_at"], r["closed_at"]) for r in rows] == [(T0, T0 + 3 * H)]
    assert rows[0]["message"].startswith("M-01: 3.0 km from a fire detected 2024-08-01 00:00 UTC")


@pytest.mark.db
def test_a_fire_rule_leaves_out_flagged_fixes_and_other_animals(db, exposed):
    db.execute("update canonical.event set qc_flags = '{speed}' where ts = %s", (T0 + H,))
    db.commit()
    alerts.evaluate(db, exposed, T0 + 100 * H)
    first = db.execute("select opened_at from ops.alert order by opened_at").fetchone()
    assert first["opened_at"] == T0 + 2 * H


@pytest.mark.db
def test_a_fire_seen_late_moves_the_alert_s_opening_instead_of_opening_another(db, make_team):
    team = make_team(FIRE, '\n[[alert]]\nid = "fire"\nkind = "fire"\ndistance_km = 10\nanimals = ["M-01"]\n')
    seed(db, team, "M-01", (T0, -91.8, 47.6), (T0 + 4 * H, -91.8, 47.9), (T0 + 30 * H, -80.0, 40.0))
    firms.store(db, [fire(-91.8, 47.92, 3)])  # near hour 4 only
    db.commit()
    alerts.evaluate(db, team, T0 + 40 * H, live=True)  # the rule's first evaluation: silent
    alerts.evaluate(db, team, T0 + 40 * H, live=True)
    (before,) = db.execute("select * from ops.alert").fetchall()
    assert before["opened_at"] == T0 + 4 * H
    firms.store(db, [fire(-91.8, 47.62, 10)])  # a later pass sees a fire near hour 0, within 24 h of it
    db.commit()
    assert alerts.evaluate(db, team, T0 + 40 * H, live=True) == []  # nothing new to send
    (after,) = db.execute("select * from ops.alert").fetchall()
    assert (after["id"], after["opened_at"], after["event_uid"]) == (
        before["id"], T0, f"team:M-01:{T0.isoformat()}")
    assert after["notified_open_at"] == before["notified_open_at"] and not alerts.pending(db, team)


@pytest.mark.db
def test_a_non_live_evaluation_can_leave_recent_transitions_for_watch(db, exposed):
    alerts.evaluate(db, exposed, T0)  # the rule's first evaluation (always silent), before any fix
    alerts.evaluate(db, exposed, T0 + 100 * H, pending_after=T0 + 4 * H)
    rows = db.execute("select opened_at, notified_open_at, notified_close_at from ops.alert order by opened_at")
    (old, recent) = rows.fetchall()
    assert old["notified_open_at"] and old["notified_close_at"]  # opened at hour 1, closed at 3: history
    assert recent["notified_open_at"] is None  # opened at hour 4: watch sends it
    assert [t["transition"] for t in alerts.pending(db, exposed)] == ["opened"]


@pytest.mark.db
def test_a_live_pull_never_waits_on_data_availability(db, live_team, monkeypatch):
    db.execute("insert into ops.cursor (source, key, value) values ('team', 'environment:moose-team:fire', "
               "'2026-08-05')")  # watch was stopped for ten days
    db.commit()

    def unavailable(self):
        raise AssertionError("a live pull asked data_availability")
    asked = []
    monkeypatch.setattr(firms.Firms, "availability", unavailable)
    monkeypatch.setattr(firms.Firms, "area", lambda self, source, box, first, n: asked.append((source, first, n))
                        or ([], 0))
    (fire,) = env_data.pull(db, load_team_text(live_team, FIRE), now=NOW, env={"FIRMS_MAP_KEY": KEY}, http=http())
    # NRT for every day back to the cursor (the early days have no fix near them, so nothing is asked for them)
    assert not fire.failures and {s for s, *_ in asked} == {"VIIRS_NOAA20_NRT", "VIIRS_NOAA21_NRT"}
    assert fire.notes[0].endswith("2026-08-05 to 2026-08-15")  # a day before the cursor, capped at CATCH_UP days


# --- temperature and the heat rule ---------------------------------------------------------------------------------

TEMPERATURE = "\n[environment.temperature]\n"
JULY = datetime(2024, 7, 1, tzinfo=UTC)


@pytest.mark.db
def test_fixes_without_a_temperature_are_looked_up_once(db, make_team, httpx_mock):
    import json
    team = make_team(TEMPERATURE)
    seed(db, team, "M-01", (JULY + 6 * H, -91.81, 47.94), (JULY + 6.5 * H, -91.79, 47.86))
    answer = (FIXTURES / "open-meteo-1place.json").read_text(encoding="utf-8")
    temps = json.loads(answer)["hourly"]["temperature_2m"]
    httpx_mock.add_response(text=answer)
    (result,) = env_data.pull(db, team, now=NOW, start=date(2024, 7, 1), end=date(2024, 7, 1), http=http())
    assert result.line() == "temperature: 2 fixes (1 requests)"
    request = httpx_mock.get_request()
    assert (request.url.params["latitude"], request.url.params["start_date"]) == ("47.9", "2024-07-01")
    rows = db.execute("select temp_c from env.fix_temperature order by ts").fetchall()
    assert [r["temp_c"] for r in rows] == [temps[6], pytest.approx((temps[6] + temps[7]) / 2)]
    # nothing left to look up: no request (pytest-httpx fails on an unexpected one)
    (again,) = env_data.pull(db, team, now=NOW, start=date(2024, 7, 1), end=date(2024, 7, 1), http=http())
    assert again.line() == "temperature: 0 fixes"
    # a fix a re-import moved is looked up again
    db.execute("update canonical.event set geom = 'SRID=4326;POINT(-91.7 47.9)' where ts = %s", (JULY + 6 * H,))
    db.commit()
    httpx_mock.add_response(text=answer)
    (moved,) = env_data.pull(db, team, now=NOW, start=date(2024, 7, 1), end=date(2024, 7, 1), http=http())
    assert moved.records == 1


@pytest.mark.db
def test_a_failed_temperature_request_is_listed(db, make_team, httpx_mock):
    team = make_team(TEMPERATURE)
    seed(db, team, "M-01", (JULY + 6 * H, -91.81, 47.94))
    httpx_mock.add_response(status_code=400, json={"error": True, "reason": "Parameter 'start_date' is out of range"})
    (result,) = env_data.pull(db, team, now=NOW, start=date(2024, 7, 1), http=http())
    assert result.records == 0 and len(result.failures) == 1 and "out of range" in result.failures[0]


def temps(db, animal, by_hour):
    """Fixes of one animal, an hour apart from JULY, with their looked-up temperatures."""
    team = by_hour["team"]
    seed(db, team, animal, *[(JULY + h * H, -91.8, 47.9) for h in by_hour["values"]])
    for h, t in by_hour["values"].items():
        db.execute("insert into env.fix_temperature (event_uid, ts, lon, lat, temp_c) values (%s, %s, -91.8, 47.9, %s)",
                   (f"team:{animal}:{(JULY + h * H).isoformat()}", JULY + h * H, t))
    db.commit()


@pytest.mark.db
def test_a_heat_rule_opens_after_enough_hours_above_the_threshold(db, make_team):
    team = make_team(TEMPERATURE, '\n[[alert]]\nid = "hot"\nkind = "heat"\nabove_c = 14\nhours = 2\n')
    temps(db, "M-01", {"team": team, "values": {0: 12.0, 1: 15.0, 2: 16.0, 3: 17.0, 4: 13.0, 5: 18.0, 6: 19.0}})
    alerts.evaluate(db, team, JULY + 100 * H)
    (row,) = db.execute("select * from ops.alert").fetchall()  # hours 5-6 are only 1 h above: not yet
    assert (row["opened_at"], row["closed_at"], row["close_reason"]) == (JULY + H, JULY + 4 * H,
                                                                         "back to 14 °C or below")
    assert row["message"] == "M-01: air temperature above 14 °C at its fixes for 2 h (up to 17.0 °C)"
    assert row["details"] == {"above_c": 14.0, "hours": 2.0, "temp_c": 15.0, "max_c": 17.0, "hours_above": 2.0,
                              "fixes": 3, "confirmed_at": "2024-07-01T03:00:00Z"}


@pytest.mark.db
def test_a_heat_rule_keeps_to_its_months(db, make_team):
    team = make_team(TEMPERATURE, '\n[[alert]]\nkind = "heat"\nabove_c = 14\nmonths = [8]\n')
    temps(db, "M-01", {"team": team, "values": {0: 20.0, 1: 21.0}})
    alerts.evaluate(db, team, JULY + 100 * H)
    assert db.execute("select count(*) as n from ops.alert").fetchone()["n"] == 0  # July: out of season


# --- watch and the command line ------------------------------------------------------------------------------------

@pytest.mark.db
def test_the_environment_step_runs_before_the_alerts_and_fails_on_a_failure(db, exposed, monkeypatch):
    calls = []

    def pull(conn, team, now):
        calls.append(now)
        return [env_data.Pulled("fire", 2, ["2 requests"]), env_data.Pulled("smoke", 0, failures=["2024-08-01: 503"])]
    monkeypatch.setattr(watch.env_data, "pull", pull)
    monkeypatch.setattr(watch, "POST_CYCLE", [watch.environment, watch.alerts])
    cycle = watch.run_cycle(db, exposed, [], now=T0 + 100 * H, tiles_every=H, echo=lambda s: None)
    assert calls == [T0 + 100 * H]
    assert cycle.failed_steps == ["environment: fire: 2 detections (2 requests); smoke: 0 plumes; FAILED 1: "
                                  "2024-08-01: 503"]
    steps = [r["step"] for r in db.execute("select step from ops.ingest_run order by id")]
    assert steps.index("environment") < steps.index("alerts")


def test_the_environment_step_is_left_out_without_environment_tables(tmp_path):
    path = tmp_path / "team.toml"
    path.write_text(TEAM, encoding="utf-8")
    assert not watch.environment.wanted(load_team(path))
    path.write_text(TEAM + SMOKE, encoding="utf-8")
    assert watch.environment.wanted(load_team(path))


runner = CliRunner()


@pytest.fixture
def team_file(tmp_path):
    path = tmp_path / "team.toml"
    path.write_text(TEAM + SMOKE + '\n[[alert]]\nkind = "fire"\nsmoke = "heavy"\n', encoding="utf-8")
    return path


@pytest.mark.db
def test_the_environment_command_pulls_then_evaluates_silently(db, team_file, monkeypatch):
    seen = {}

    def pull(conn, team, now, start, end):
        seen.update(start=start, end=end)
        return [env_data.Pulled("smoke", 3, ["1 days unchanged"])]
    monkeypatch.setattr(cli.env_data, "pull", pull)
    monkeypatch.setattr(cli, "connect", lambda: _Same(db))
    result = runner.invoke(cli.app, ["environment", str(team_file), "--start", "2024-08-01", "--end", "2024-08-03"])
    assert result.exit_code == 0, result.output
    assert seen == {"start": date(2024, 8, 1), "end": date(2024, 8, 3)}
    assert "  smoke: 3 plumes (1 days unchanged)" in result.output
    steps = [r["step"] for r in db.execute("select step from ops.ingest_run order by id")]
    assert steps == ["environment", "alerts"] and not alerts.pending(db, load_team(team_file))


@pytest.mark.db
def test_the_environment_command_exits_1_when_a_request_failed(db, team_file, monkeypatch):
    monkeypatch.setattr(cli.env_data, "pull", lambda *a, **k: [env_data.Pulled("smoke", 0, failures=["x: 503"])])
    monkeypatch.setattr(cli, "connect", lambda: _Same(db))
    result = runner.invoke(cli.app, ["environment", str(team_file)])
    assert result.exit_code == 1 and "FAILED 1: x: 503" in result.output


@pytest.mark.parametrize("args, message", [
    (["--end", "2024-08-01"], "give --start too"),
    (["--start", "August"], "not a date"),
    (["--start", "2024-08-02", "--end", "2024-08-01"], "must not be before --start"),
])
def test_the_environment_command_refuses_bad_dates(team_file, args, message):
    result = runner.invoke(cli.app, ["environment", str(team_file), *args])
    assert result.exit_code == 2 and message in result.output


def test_the_environment_command_needs_environment_tables(tmp_path):
    path = tmp_path / "team.toml"
    path.write_text(TEAM, encoding="utf-8")
    result = runner.invoke(cli.app, ["environment", str(path)])
    assert result.exit_code == 2 and "no [environment.<source>] tables" in result.output


class _Same:
    """connect() for the CLI in tests: the test's own connection, left open."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False
