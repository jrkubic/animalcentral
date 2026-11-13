from datetime import timedelta

import pytest

from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from tests.factories import T0, event, study, track

pytestmark = pytest.mark.db


def test_write_inserts_and_upserts(db):
    m, dep = track()
    m.study.append(study())
    m.event.append(event("e1", dep, -75.0, 35.0))
    write(db, m)
    write(db, Mapped(study=[study(title="Renamed")]))
    db.commit()
    assert db.execute("select title from canonical.study").fetchone()["title"] == "Renamed"
    row = db.execute("select ST_AsText(geom) as g, ts from canonical.event").fetchone()
    assert row["g"] == "POINT(-75 35)"


def test_write_dedupes_within_batch(db):
    m, dep = track()
    m.study.append(study())
    m.event += [event("e1", dep, -75.0, 35.0), event("e1", dep, -75.5, 35.5)]
    write(db, m)
    db.commit()
    assert db.execute("select count(*) as n from canonical.event").fetchone()["n"] == 1


def _xmin(db, table, uid):
    return db.execute(f"select xmin::text as x from canonical.{table} where uid = %s", (uid,)).fetchone()["x"]


def test_identical_upsert_does_not_rewrite_rows(db):
    m, dep = track()
    m.study.append(study())
    m.event.append(event("e1", dep, -75.0, 35.0))
    write(db, m)
    db.commit()
    before = {t: _xmin(db, t, uid) for t, uid in (("event", "e1"), ("study", "s1"), ("deployment", dep))}
    write(db, m)
    db.commit()
    assert {t: _xmin(db, t, uid) for t, uid in (("event", "e1"), ("study", "s1"), ("deployment", dep))} == before


def _dep_row(dep, deploy_on):
    return {"uid": dep, "individual_uid": "s1:a1", "tag_uid": "s1:a1:tag", "deploy_on": deploy_on}


def test_blank_parent_value_does_not_erase_known_one_across_writes(db):
    m, dep = track()
    m.study.append(study())
    m.deployment[0]["deploy_on"] = T0
    write(db, m)
    db.commit()
    write(db, Mapped(deployment=[_dep_row(dep, None)],
                     individual=[{"uid": "s1:a1", "study_uid": "s1", "source_individual_id": "a1",
                                  "scientific_name": None}]))
    db.commit()
    assert db.execute("select deploy_on from canonical.deployment").fetchone()["deploy_on"] == T0
    assert db.execute("select scientific_name from canonical.individual").fetchone()["scientific_name"] == (
        "Caretta caretta")


def test_parent_rows_merge_within_batch(db):
    m, dep = track()
    m.study.append(study())
    later = T0 + timedelta(days=1)
    m.deployment += [_dep_row(dep, T0), _dep_row(dep, None)]
    write(db, m)
    db.commit()
    assert db.execute("select deploy_on from canonical.deployment").fetchone()["deploy_on"] == T0
    m.deployment += [_dep_row(dep, later), _dep_row(dep, None)]
    write(db, m)
    db.commit()
    assert db.execute("select deploy_on from canonical.deployment").fetchone()["deploy_on"] == later



def test_tables_marked_overwrite_replace_known_values_with_null(db):
    write(db, Mapped(study=[study("s1", "atn")]))
    m, dep = track()
    m.deployment[0]["deploy_off"] = T0
    write(db, m)
    m.deployment[0]["deploy_off"] = None
    write(db, m)  # merged: a blank does not erase a known value
    assert db.execute("select deploy_off from canonical.deployment").fetchone()["deploy_off"] == T0
    m.overwrite = {"deployment"}
    write(db, m)  # authoritative: the row is written as given
    assert db.execute("select deploy_off from canonical.deployment").fetchone()["deploy_off"] is None
