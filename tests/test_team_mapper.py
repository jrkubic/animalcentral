from datetime import datetime, timezone

import psycopg
import pytest

from animalcentral.db import apply_schema
from animalcentral.mapping import MAPPERS, map_source
from animalcentral.mappers import team
from animalcentral.raw import put_records

UTC = timezone.utc
STUDY = {"id": "demo", "title": "DEMO (synthetic)", "contact": "Lead <l@example.org>", "license": "private",
         "citation": None, "redistributable": True}
DEP_KEY = "demo:LH-01:235617:2024-06-01T14:00:00Z"
DEPLOYMENT = {"study": "demo", "tag": "235617", "vendor": "wildlife_computers", "animal": "LH-01",
              "species": "Caretta caretta", "deploy_on": "2024-06-01T14:00:00Z", "deploy_off": "2024-11-30T00:00:00Z"}
DEP_UID = "team:demo:dep:LH-01:235617:2024-06-01T14:00:00Z"


def fix(lon=-75.3, lat=35.2, ts="2024-07-01T10:00:00+00:00", deployment=DEP_KEY, lc="A", sensor="argos"):
    return {"study": "demo", "vendor": "wildlife_computers", "tag": "235617", "deployment": deployment,
            "species": "Caretta caretta" if deployment else None, "license": "private", "file": "t-Locations.csv",
            "row": {"tag": "235617", "ts": ts, "lon": lon, "lat": lat, "sensor": sensor, "lc": lc, "error_m": 1500.0,
                    "fix_type": "Argos" if sensor == "argos" else "FastGPS", "extras": {}}}


def test_mappers_are_registered_in_order():
    assert [kind for kind, _ in MAPPERS["team"]] == ["study", "deployment", "fix"]


def test_study_is_private():
    (row,) = team.map_study("demo", STUDY).study
    assert row["uid"] == "team:demo" and row["access"] == "private" and row["source"] == "team"
    assert row["taxa"] == [] and row["footprint"] is None  # filled from the events by FINALIZE
    assert row["redistributable"] is True and row["title"] == "DEMO (synthetic)"


def test_deployment_rows():
    m = team.map_deployment(DEP_KEY, DEPLOYMENT)
    assert m.individual == [{"uid": "team:demo:LH-01", "study_uid": "team:demo", "source_individual_id": "LH-01",
                             "scientific_name": "Caretta caretta"}]
    # the tag belongs to the study: two teams naming the same vendor tag id do not share a row
    assert m.tag == [{"uid": "team:demo:wildlife_computers:235617", "source": "team", "source_tag_id": "235617",
                      "manufacturer": "Wildlife Computers", "sensor_type": "argos"}]
    assert m.deployment == [{"uid": DEP_UID, "individual_uid": "team:demo:LH-01",
                             "tag_uid": "team:demo:wildlife_computers:235617",
                             "deploy_on": datetime(2024, 6, 1, 14, tzinfo=UTC),
                             "deploy_off": datetime(2024, 11, 30, tzinfo=UTC)}]


def test_fix_event():
    (e,) = team.map_fix("abc", fix()).event
    assert e == {"uid": "team:abc", "deployment_uid": DEP_UID, "study_uid": "team:demo",
                 "ts": datetime(2024, 7, 1, 10, tzinfo=UTC), "geom": "POINT(-75.3 35.2)", "sensor_type": "argos",
                 "loc_quality": "A", "loc_error_m": 1500.0, "scientific_name": "Caretta caretta", "source": "team",
                 "source_record_id": "abc", "license": "private", "raw_ref": "team/fix/abc"}
    (g,) = team.map_fix("g", fix(sensor="gps", lc=None)).event
    assert g["loc_quality"] == "gps"


def test_unresolved_fix_is_an_error():
    with pytest.raises(ValueError, match="tag 235617 has no deployment at 2024-07-01T10:00:00Z"):
        team.map_fix("abc", fix(deployment=None))


@pytest.mark.db
def test_map_source_builds_the_study_and_quarantines_unresolved_fixes(db):
    put_records(db, "team", "study", [("demo", STUDY)], None)
    put_records(db, "team", "deployment", [(DEP_KEY, DEPLOYMENT)], None)
    put_records(db, "team", "fix", [("k1", fix()), ("k2", fix(lon=-75.0, lat=35.6, ts="2024-08-01T00:00:00Z")),
                                    ("k3", fix(deployment=None))], None)
    db.commit()
    assert map_source(db, "team") == (4, 1)
    s = db.execute("select access, taxa, time_start, time_end, ST_AsText(footprint) as fp "
                   "from canonical.study").fetchone()
    assert s["access"] == "private" and s["taxa"] == ["Caretta caretta"]
    assert (s["time_start"], s["time_end"]) == (datetime(2024, 7, 1, 10, tzinfo=UTC), datetime(2024, 8, 1, tzinfo=UTC))
    assert s["fp"] == "POLYGON((-75.3 35.2,-75.3 35.6,-75 35.6,-75 35.2,-75.3 35.2))"
    (err,) = db.execute("select kind, source_key, error from raw.mapping_error").fetchall()
    assert (err["kind"], err["source_key"]) == ("fix", "k3") and "has no deployment" in err["error"]


@pytest.mark.db
def test_private_access_is_allowed_and_the_constraint_survives_reapplying(db):
    # what live databases have: the phase 1 check. Re-applying the schema must swap it, not fail.
    db.execute("alter table canonical.study drop constraint study_access_check")
    db.execute("alter table canonical.study add constraint study_access_check "
               "check (access in ('public_download', 'metadata_only'))")
    db.commit()
    apply_schema(db)
    db.execute("insert into canonical.study (uid, source, source_study_id, title, access) "
               "values ('team:x', 'team', 'x', 'x', 'private')")
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute("insert into canonical.study (uid, source, source_study_id, title, access) "
                   "values ('team:y', 'team', 'y', 'y', 'secret')")
