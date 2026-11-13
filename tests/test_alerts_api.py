"""GET /api/alerts and /api/alert-areas."""
import pytest
from fastapi.testclient import TestClient

from animalcentral import alerts
from animalcentral.api import app, get_conn
from tests.test_alerts_db import BOX, QUIET, T0, WEA, H, dep_uid, make_team, seed  # noqa: F401 - make_team: fixture
from tests.test_web import AREA_PROPS


@pytest.fixture
def client(db, make_team):
    team = make_team(QUIET, WEA.replace('on = "enter"', 'on = "enter"\nseverity = "critical"'))
    # LH-01: in the box at hour 10, out at 70, then silent; LH-02: in the box from hour 5 on
    seed(db, team, "LH-01", (0, -75.5, 35.5), (10, -74.5, 35.5), (70, -75.7, 35.7))
    seed(db, team, "LH-02", (5, -74.6, 35.6), (6, -74.7, 35.6))
    alerts.evaluate(db, team, T0 + 200 * H)
    app.dependency_overrides[get_conn] = lambda: db
    yield TestClient(app), team
    app.dependency_overrides.clear()


def brief(rows):
    return [(r["animal"], r["rule_id"], r["opened_at"], r["closed_at"]) for r in rows]


@pytest.mark.db
def test_alerts_newest_first_with_animal_and_position(client):
    c, team = client
    rows = c.get("/api/alerts").json()
    assert brief(rows) == [
        ("LH-01", "quiet", "2024-08-05T22:00:00Z", None),
        ("LH-01", "quiet", "2024-08-03T10:00:00Z", "2024-08-03T22:00:00Z"),
        ("LH-01", "wea", "2024-08-01T10:00:00Z", "2024-08-03T22:00:00Z"),
        ("LH-02", "wea", "2024-08-01T05:00:00Z", None)]
    wea = rows[3]
    assert {k: wea[k] for k in ("study_uid", "kind", "rule_name", "severity", "species", "tag", "vendor",
                                "deployment_uid", "lon", "lat", "fix_ts", "message", "close_reason")} == {
        "study_uid": "team:alert-team", "kind": "geofence", "rule_name": "wea", "severity": "critical",
        "species": "Caretta caretta", "tag": "2", "vendor": "Wildlife Computers",
        "deployment_uid": dep_uid(team, "LH-02"), "lon": -74.6, "lat": 35.6, "fix_ts": "2024-08-01T05:00:00Z",
        "message": "LH-02 entered The box", "close_reason": None}
    assert isinstance(wea["id"], int) and wea["details"] == {"on": "enter"}


@pytest.mark.db
def test_alerts_by_status_and_study(client):
    c, _ = client
    assert [r["closed_at"] for r in c.get("/api/alerts", params={"status": "open"}).json()] == [None, None]
    assert len(c.get("/api/alerts", params={"status": "closed"}).json()) == 2
    assert len(c.get("/api/alerts", params={"status": "all", "study": "team:alert-team"}).json()) == 4
    assert c.get("/api/alerts", params={"study": "team:other"}).json() == []
    assert c.get("/api/alerts", params={"status": "maybe"}).status_code == 422
    assert len(c.get("/api/alerts", params={"limit": 1}).json()) == 1


@pytest.mark.db
def test_alert_areas_are_geojson(client):
    c, _ = client
    body = c.get("/api/alert-areas").json()
    assert body["type"] == "FeatureCollection" and len(body["features"]) == 1
    (area,) = body["features"]
    assert area["geometry"] == {"type": "Polygon", "coordinates": [[[-75, 35], [-74, 35], [-74, 36], [-75, 36],
                                                                     [-75, 35]]]}
    assert area["properties"] == {"study_uid": "team:alert-team", "rule_id": "wea", "name": "wea",
                                  "area_name": "The box", "on": "enter", "severity": "critical",
                                  "label": [-74.5, 35.5]}
    assert set(area["properties"]) == AREA_PROPS  # what the page reads
    assert c.get("/api/alert-areas", params={"study": "team:other"}).json()["features"] == []
    assert BOX.startswith("POLYGON((-75 35")
