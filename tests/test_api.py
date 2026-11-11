import csv
import io

import pytest
from fastapi.testclient import TestClient

from animalcentral.api import app, get_conn
from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from animalcentral.qc import run_qc
from tests.factories import event, study, track

pytestmark = pytest.mark.db


@pytest.fixture
def client(db):
    a, dep_a = track("atn:s1", "atn")
    a.study.append(study("atn:s1", "atn"))
    a.event += [event("atn:e1", dep_a, -75.0, 35.0, study_uid="atn:s1"),
                event("atn:e2", dep_a, -74.0, 36.0, minutes=600, study_uid="atn:s1")]
    write(db, a)
    write(db, Mapped(study=[study("movebank:9", "movebank", access="metadata_only", taxa=["Pandion haliaetus"],
                                  footprint="POINT(10 50)")]))
    db.commit()
    run_qc(db)
    app.dependency_overrides[get_conn] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


def export_rows(resp):
    return list(csv.DictReader(io.StringIO(resp.text)))


def test_species_lists_catalog_taxa(client):
    assert client.get("/api/species").json() == ["Caretta caretta", "Pandion haliaetus"]


def test_studies_filters(client):
    assert {s["uid"] for s in client.get("/api/studies").json()} == {"atn:s1", "movebank:9"}
    assert [s["uid"] for s in client.get("/api/studies", params={"access": "metadata_only"}).json()] == ["movebank:9"]
    assert [s["uid"] for s in client.get("/api/studies", params={"bbox": "-82,24,-65,46"}).json()] == ["atn:s1"]
    assert [s["uid"] for s in client.get("/api/studies", params={"species": "pandion haliaetus"}).json()] == ["movebank:9"]
    assert [s["uid"] for s in client.get("/api/studies", params=[("source", "atn")]).json()] == ["atn:s1"]


def test_bad_bbox_is_422(client):
    assert client.get("/api/studies", params={"bbox": "nope"}).status_code == 422
    assert client.get("/api/export.csv", params={"bbox": "1,2,3"}).status_code == 422


def test_study_detail_and_404(client):
    body = client.get("/api/studies/atn:s1").json()
    assert body["n_events"] == 2 and body["license"] == "CC-BY-4.0" and body["footprint"]["type"] == "Polygon"
    assert client.get("/api/studies/nope").status_code == 404


def test_export_csv(client):
    resp = client.get("/api/export.csv", params={"study": "atn:s1"})
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
    rows = export_rows(resp)
    assert len(rows) == 2 and rows[0]["license"] == "CC-BY-4.0" and rows[0]["citation"] == "Cite atn:s1"
    assert rows[0]["animalcentral:source"] == "atn" and "animalcentral:qc-flags" in rows[0]
    assert rows[0]["individual-local-identifier"] == "a1" and rows[0]["study-name"] == "Study atn:s1"


def test_export_flagged_filter(client, db):
    db.execute("update canonical.event set qc_flags = '{speed}' where uid = 'atn:e2'")
    db.commit()
    assert len(export_rows(client.get("/api/export.csv"))) == 2
    rows = export_rows(client.get("/api/export.csv", params={"include_flagged": "false"}))
    assert [r["event-id"] for r in rows] == ["atn:e1"]


def test_export_skips_restricted_studies_unless_asked(client, db):
    db.execute("update canonical.study set redistributable = false where uid = 'atn:s1'")
    db.commit()
    assert len(export_rows(client.get("/api/export.csv"))) == 0
    resp = client.get("/api/export.csv", params={"include_restricted": "true"})
    rows = export_rows(resp)
    assert len(rows) == 2 and rows[0]["license"] and rows[0]["citation"]


def test_runs_and_static_page(client):
    assert client.get("/api/runs").status_code == 200
    assert "animalcentral" in client.get("/").text


@pytest.mark.parametrize("bbox", ["nan,0,1,1", "inf,0,1,1", "-181,0,1,1", "0,0,181,1", "0,-91,1,1", "0,0,1,91",
                                  "0,10,1,5"])
def test_invalid_bbox_values_are_422(client, bbox):
    assert client.get("/api/studies", params={"bbox": bbox}).status_code == 422
    assert client.get("/api/export.csv", params={"bbox": bbox}).status_code == 422


def test_bbox_crossing_the_antimeridian(client, db):
    m, dep = track("fj:1", "atn")
    m.study.append(study("fj:1", "atn", footprint="POLYGON((172 -20,179 -20,179 -15,172 -15,172 -20))"))
    m.event += [event("fj:e1", dep, 175.0, 0.0, study_uid="fj:1"), event("fj:e2", dep, 0.0, 0.0, minutes=600,
                                                                      study_uid="fj:1")]
    write(db, m)
    db.commit()
    box = "170,-30,-170,10"
    assert [s["uid"] for s in client.get("/api/studies", params={"bbox": box}).json()] == ["fj:1"]
    rows = export_rows(client.get("/api/export.csv", params={"bbox": box}))
    assert [r["event-id"] for r in rows] == ["fj:e1"]
    # a normal box still works, and does not match the 175 point
    rows = export_rows(client.get("/api/export.csv", params={"bbox": "-10,-10,10,10"}))
    assert [r["event-id"] for r in rows] == ["fj:e2"]


def test_export_filters_species_source_bbox(client, db):
    m, dep = track("movebank:9", "movebank", species="Pandion haliaetus")
    m.event.append(event("mb:e1", dep, 10.0, 50.0, study_uid="movebank:9", source="movebank",
                         species="Pandion haliaetus"))
    write(db, m)
    db.commit()

    def ids(**params):
        return sorted(r["event-id"] for r in export_rows(client.get("/api/export.csv", params=params)))
    assert ids() == ["atn:e1", "atn:e2", "mb:e1"]
    assert ids(species="PANDION haliaetus") == ["mb:e1"]
    assert ids(source="atn") == ["atn:e1", "atn:e2"]
    assert ids(bbox="5,45,15,55") == ["mb:e1"]
    assert ids(bbox="-80,30,-70,40") == ["atn:e1", "atn:e2"]


def test_export_start_end_are_inclusive_whole_days_utc(client):
    def ids(**params):
        return [r["event-id"] for r in export_rows(client.get("/api/export.csv", params=params))]
    # e1 at 2020-06-01 12:00Z, e2 at 22:00Z the same day
    assert ids(start="2020-06-01", end="2020-06-01") == ["atn:e1", "atn:e2"]
    assert ids(start="2020-06-02") == []
    assert ids(end="2020-05-31") == []
    assert ids(end="2020-06-01") == ["atn:e1", "atn:e2"]


def test_study_start_end_filters(client, db):
    db.execute("update canonical.study set time_start = '2020-06-01 12:00+00', time_end = '2020-06-05 00:00+00' "
               "where uid = 'atn:s1'")
    db.commit()

    def uids(**params):
        return {s["uid"] for s in client.get("/api/studies", params=params).json() if s["source"] == "atn"}
    assert uids(end="2020-06-01") == {"atn:s1"}      # starts that day at noon: whole end day counts
    assert uids(end="2020-05-31") == set()
    assert uids(start="2020-06-05") == {"atn:s1"}
    assert uids(start="2020-06-06") == set()


def test_dates_do_not_depend_on_session_timezone(client, db):
    db.execute("set time zone 'Pacific/Auckland'")  # UTC+12: local midnight is the previous UTC day
    rows = export_rows(client.get("/api/export.csv", params={"start": "2020-06-01", "end": "2020-06-01"}))
    assert len(rows) == 2
    db.execute("set time zone 'America/Los_Angeles'")
    rows = export_rows(client.get("/api/export.csv", params={"start": "2020-06-02"}))
    assert rows == []
    db.rollback()


def test_export_license_prefers_event_then_study(client, db):
    db.execute("update canonical.event set license = 'CC0-1.0' where uid = 'atn:e1'")
    db.execute("update canonical.event set license = null where uid = 'atn:e2'")
    db.commit()
    lic = {r["event-id"]: r["license"] for r in export_rows(client.get("/api/export.csv"))}
    assert lic == {"atn:e1": "CC0-1.0", "atn:e2": "CC-BY-4.0"}


def test_export_truncation_is_marked(client):
    resp = client.get("/api/export.csv", params={"limit": 1})
    lines = resp.text.splitlines()
    assert len(lines) == 3 and lines[-1].startswith("# TRUNCATED")
    full = client.get("/api/export.csv", params={"limit": 2})
    assert "TRUNCATED" not in full.text and len(full.text.splitlines()) == 3


def test_export_streams_over_its_own_connection(client, db, monkeypatch):
    # No get_conn override: the dependency opens a real connection that must stay open while streaming.
    from tests.conftest import TEST_URL
    monkeypatch.setenv("DATABASE_URL", TEST_URL)
    app.dependency_overrides.clear()
    resp = TestClient(app).get("/api/export.csv", params={"study": "atn:s1"})
    assert resp.status_code == 200 and len(export_rows(resp)) == 2
    assert resp.headers["content-type"].startswith("text/csv")
