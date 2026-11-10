import pytest

from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from tests.factories import event, study, track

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
