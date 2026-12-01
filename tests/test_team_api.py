import csv
import io
import re

import pytest
from fastapi.testclient import TestClient

from animalcentral.api import WEB_DIR, app, get_conn
from animalcentral.canonical import write
from animalcentral.mappers import team
from animalcentral.mappers.common import Mapped
from animalcentral.qc import run_qc
from tests.factories import event, study, track
from tests.test_team_mapper import DEP_KEY, DEP_UID, DEPLOYMENT, STUDY, fix


def seed_team(db, redistributable=True):
    m = team.map_study("demo", {**STUDY, "redistributable": redistributable})
    m.extend(team.map_deployment(DEP_KEY, DEPLOYMENT))
    m.extend(team.map_fix("k1", fix()))
    m.extend(team.map_fix("k2", fix(lon=-75.2, lat=35.3, ts="2024-07-02T10:00:00Z")))
    write(db, m)


@pytest.fixture
def client(db):
    seed_team(db)
    a, dep_a = track("atn:s1", "atn")
    a.study.append(study("atn:s1", "atn"))
    a.event += [event("atn:e1", dep_a, -75.0, 35.0, study_uid="atn:s1")]
    write(db, a)
    db.commit()
    run_qc(db)
    app.dependency_overrides[get_conn] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.mark.db
def test_deployment_detail_for_the_popup(client):
    body = client.get(f"/api/deployments/{DEP_UID}").json()
    assert body == {"uid": DEP_UID, "study_uid": "team:demo", "source": "team", "animal": "LH-01",
                    "species": "Caretta caretta", "tag": "235617", "vendor": "Wildlife Computers",
                    "sensor_type": "argos", "deploy_on": "2024-06-01T14:00:00Z", "deploy_off": "2024-11-30T00:00:00Z",
                    "n_events": 2, "first_fix": "2024-07-01T10:00:00Z", "last_fix": "2024-07-02T10:00:00Z"}
    assert client.get("/api/deployments/team:demo:dep:nope").status_code == 404


@pytest.mark.db
def test_private_studies_are_filterable_and_exported(client):
    assert [s["uid"] for s in client.get("/api/studies", params={"access": "private"}).json()] == ["team:demo"]
    rows = list(csv.DictReader(io.StringIO(client.get("/api/export.csv", params=[("source", "team")]).text)))
    assert len(rows) == 2 and {r["animalcentral:source"] for r in rows} == {"team"}
    assert rows[0]["individual-local-identifier"] == "LH-01" and rows[0]["tag-local-identifier"] == "235617"
    assert rows[0]["license"] == "private" and rows[0]["animalcentral:location-quality"] == "A"


@pytest.mark.db
def test_a_team_can_keep_its_data_out_of_the_export(db):
    seed_team(db, redistributable=False)
    db.commit()
    app.dependency_overrides[get_conn] = lambda: db
    try:
        text = TestClient(app).get("/api/export.csv").text
    finally:
        app.dependency_overrides.clear()
    assert text.count("\n") == 1  # the header only


def test_page_offers_the_team_source_access_and_colour():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    assert re.search(r'<input type="checkbox" name="source" value="team" checked>', html)
    assert '<option value="private">Your tags (private)</option>' in html
    assert '"team", "#be185d"' in js and re.search(r"\.sw\.team \{ background: #be185d; \}", css)
    assert "/api/deployments/" in js  # team track popups show the deployment
