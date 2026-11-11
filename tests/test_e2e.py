"""End to end: fixtures -> real connectors (mocked HTTP) -> CLI ingest/map/QC -> API.

Nothing here touches the network. HTTP is answered from tests/fixtures/e2e/ by one router;
a request the router does not know fails the test.
"""
import csv
import hashlib
import io
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from animalcentral import cli
from animalcentral.api import app, get_conn

pytestmark = pytest.mark.db
FIX = Path(__file__).parent / "fixtures" / "e2e"
PILOT = "-82,24,-65,46"
SOURCES = {"atn", "obis_otn", "movebank"}
BASS = "e2e00000-0000-0000-0000-000000000001"
PACIFIC = "e2e00000-0000-0000-0000-000000000002"
runner = CliRunner()


def fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def license_page(study_id: str) -> str:
    return (f"<html><body><h1>License Terms:</h1><p>Cite the owner of study {study_id}. "
            "(synthetic fixture)</p></body></html>")


class Router:
    """Answers ATN, OBIS and Movebank requests from the fixture files. Anything else fails the test."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url, q = request.url, request.url.params
        if url.host == "atn.ioos.us":
            if url.path.endswith("/tabledap/allDatasets.csv"):
                return httpx.Response(200, text=fixture("atn_catalog.csv"))
            if m := re.search(r"/info/atn_e2e_(\w+)/index\.csv$", url.path):
                return httpx.Response(200, text=fixture(f"atn_info_{m[1]}.csv"))
            if m := re.search(r"/tabledap/atn_e2e_(\w+)\.csv$", url.path):
                return httpx.Response(200, text=fixture(f"atn_events_{m[1]}.csv"))
        elif url.host == "api.obis.org":
            if url.path.endswith("/v3/dataset"):
                return httpx.Response(200, text=fixture("obis_datasets.json"))
            if url.path.endswith("/v3/occurrence") and q.get("datasetid") == BASS:
                return httpx.Response(200, text=fixture("obis_occurrences.json"))
        elif url.host == "www.movebank.org":
            assert request.headers.get("authorization", "").startswith("Basic "), "Movebank call without basic auth"
            if q.get("entity_type") == "study":
                return httpx.Response(200, text=fixture("movebank_studies.csv"))
            if q.get("entity_type") == "event" and q.get("study_id") in ("900001", "900002"):
                sid = q["study_id"]
                terms = license_page(sid)
                if "license-md5" not in q:  # Movebank answers every download with the terms first
                    return httpx.Response(200, content=terms.encode("utf-8"))
                assert q["license-md5"] == hashlib.md5(terms.encode("utf-8")).hexdigest()
                return httpx.Response(200, text=fixture(f"movebank_events_{sid}.csv"))
        raise AssertionError(f"unexpected request: {url}")


@pytest.fixture
def wired(db, httpx_mock, monkeypatch):
    """The CLI pointed at the test database, with mocked HTTP and no polite delays."""

    class _NoClose:
        def __enter__(self):
            return db

        def __exit__(self, *exc):
            return False

    httpx_mock.add_callback(Router(), is_reusable=True)
    monkeypatch.setattr(cli, "connect", lambda: _NoClose())
    monkeypatch.setenv("MOVEBANK_USER", "fixture-user")
    monkeypatch.setenv("MOVEBANK_PASSWORD", "fixture-pass")
    real_http = cli.Http  # same client and auth as production
    monkeypatch.setattr(cli, "Http", lambda **kw: real_http(auth=kw.get("auth"), sleep=lambda s: None))
    return db


@pytest.fixture
def pipeline(wired):
    result = runner.invoke(cli.app, ["ingest", "all", "--accept-licenses"])
    assert result.exit_code == 0, result.output
    app.dependency_overrides[get_conn] = lambda: wired
    yield TestClient(app), wired, result
    app.dependency_overrides.clear()


def export(client, **params):
    resp = client.get("/api/export.csv", params={"bbox": PILOT, **params})
    assert resp.status_code == 200
    assert "# TRUNCATED" not in resp.text  # a complete export has no marker line
    return list(csv.DictReader(io.StringIO(resp.text)))


def test_studies_from_all_three_sources_in_one_box(pipeline):
    client, _, _ = pipeline
    in_box = client.get("/api/studies", params={"bbox": PILOT}).json()
    assert {s["source"] for s in in_box} == SOURCES
    uids = {s["uid"] for s in in_box}
    assert {"atn:atn_e2e_tuna", "atn:atn_e2e_osprey", f"obis_otn:{BASS}", "movebank:900001", "movebank:900002"} <= uids
    assert f"obis_otn:{PACIFIC}" not in uids and "movebank:900003" not in uids and "movebank:900004" not in uids
    missing = [s["uid"] for s in in_box if not (s["license"] and s["citation"])]
    assert not missing, f"studies without license or citation: {missing}"
    everything = {s["uid"]: s for s in client.get("/api/studies").json()}
    assert everything["movebank:900003"]["access"] == "metadata_only"
    assert everything["movebank:900002"]["redistributable"] is False
    assert everything["movebank:900001"]["redistributable"] is True


def test_export_has_all_three_sources_with_license_citation_and_flags(pipeline):
    client, _, _ = pipeline
    rows = export(client)
    assert {r["animalcentral:source"] for r in rows} == SOURCES
    assert all(r["license"] and r["citation"] and "animalcentral:qc-flags" in r for r in rows)
    by_source = {s: [r for r in rows if r["animalcentral:source"] == s] for s in SOURCES}
    assert len(by_source["atn"]) == 5 and len(by_source["obis_otn"]) == 2
    assert {r["event-id"] for r in by_source["movebank"]} == {"movebank:9000011", "movebank:9000012",
                                                              "movebank:9000013"}
    # the Movebank fix at -58,-3.1 is outside the pilot box: clipped at ingest, so it was never stored
    assert "movebank:9000014" not in {r["event-id"] for r in export(client, bbox="-180,-90,180,90")}


def test_custom_licence_study_is_left_out_unless_restricted_is_included(pipeline):
    client, _, _ = pipeline
    default = export(client)
    assert not {"movebank:9000021", "movebank:9000022"} & {r["event-id"] for r in default}
    rows = export(client, include_restricted="true")
    gannet = [r for r in rows if r["study-name"].startswith("SYNTHETIC FIXTURE: custom-licence")]
    assert len(gannet) == 2 and all(r["license"] == "CUSTOM" and r["citation"] for r in gannet)
    assert len(rows) == len(default) + 2


def test_qc_flags_fire_on_the_bad_fixtures(pipeline):
    client, db, _ = pipeline
    rows = {r["event-id"]: r for r in export(client)}
    z = next(r for r in rows.values() if r["animalcentral:location-quality"] == "Z")
    assert z["animalcentral:qc-flags"] == "low_argos_class" and z["animalcentral:source"] == "atn"
    # an ATN and a Movebank osprey fix 20 s and about 14 m apart: the larger uid (Movebank) is the duplicate
    dup = rows["movebank:9000011"]
    assert dup["animalcentral:qc-flags"] == "duplicate" and dup["animalcentral:duplicate-of"].startswith("atn:")
    assert len(export(client, include_flagged="false")) == len(rows) - 2
    # flagged fixes stay out of the track lines: tuna, two ospreys (ATN, Movebank) and the gannet remain
    assert db.execute("select count(*) n from tiles.tracks").fetchone()["n"] == 4
    assert db.execute("select n_detections from tiles.receiver_detections").fetchall() == [{"n_detections": 2}]


def test_every_step_of_every_source_was_recorded(pipeline):
    _, db, result = pipeline
    got = {(r["source"], r["step"]): r for r in db.execute("select * from ops.ingest_run").fetchall()}
    for s in SOURCES:
        for step in ("catalog", "events", "map"):
            assert got[(s, step)]["status"] == "ok", (s, step)
    assert got[("all", "qc")]["status"] == "ok" and len(got) == 10
    assert got[("movebank", "catalog")]["records"] == 4
    assert got[("movebank", "events")]["records"] == 5 and got[("movebank", "events")]["errors"] == 0
    assert got[("atn", "events")]["records"] == 5 and got[("obis_otn", "events")]["records"] == 2
    assert all(got[(s, "map")]["errors"] == 0 for s in SOURCES)
    assert db.execute("select count(*) n from raw.mapping_error").fetchone()["n"] == 0
    assert "Ingest report" in result.output


def test_accepted_movebank_licenses_are_stored(pipeline):
    _, db, _ = pipeline
    rows = db.execute("select source, study_id, md5, terms from ops.accepted_license order by study_id").fetchall()
    assert [(r["source"], r["study_id"]) for r in rows] == [("movebank", "900001"), ("movebank", "900002")]
    assert rows[0]["terms"] == license_page("900001")
    assert rows[0]["md5"] == hashlib.md5(license_page("900001").encode("utf-8")).hexdigest()


def test_without_accept_licenses_movebank_events_are_skipped(wired):
    result = runner.invoke(cli.app, ["ingest", "movebank"])
    assert result.exit_code == 0, result.output
    assert wired.execute("select count(*) n from canonical.event").fetchone()["n"] == 0
    assert wired.execute("select count(*) n from ops.accepted_license").fetchone()["n"] == 0
    (run,) = wired.execute("select message from ops.ingest_run where step = 'events'").fetchall()
    assert "license=2" in run["message"]
