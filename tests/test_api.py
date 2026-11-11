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
