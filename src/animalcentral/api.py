"""HTTP API plus the static map page."""
from __future__ import annotations

import io
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from animalcentral.db import connect
from animalcentral.ops import recent_runs
from animalcentral.sinks import CsvSink

WEB_DIR = Path(__file__).with_name("web")
app = FastAPI(title="animalcentral", version="0.1.0")

STUDY_COLUMNS = (
    "uid, source, title, access, taxa, time_start, time_end, license, contact, citation, url, redistributable, "
    "ST_AsGeoJSON(footprint)::json as footprint"
)
EXPORT_SQL = """
select e.uid, e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.sensor_type, e.scientific_name,
       i.source_individual_id as individual_id, t.source_tag_id as tag_id, s.title as study_title,
       e.source, e.source_record_id, e.loc_quality, e.loc_error_m, e.qc_flags, e.dup_of,
       coalesce(e.license, s.license) as license, s.citation
from canonical.event e
join canonical.deployment d on d.uid = e.deployment_uid
join canonical.individual i on i.uid = d.individual_uid
join canonical.tag t on t.uid = d.tag_uid
join canonical.study s on s.uid = e.study_uid
where {where}
order by e.study_uid, e.deployment_uid, e.ts
limit %(limit)s
"""


def get_conn():
    with connect() as conn:
        yield conn


def _bbox(value: str | None) -> dict | None:
    if not value:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in value.split(","))
    except ValueError:
        raise HTTPException(422, "bbox must be min_lon,min_lat,max_lon,max_lat")
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


@app.get("/api/species")
def species(conn=Depends(get_conn)) -> list[str]:
    rows = conn.execute("select distinct t as name from canonical.study, unnest(taxa) as t order by 1").fetchall()
    return [r["name"] for r in rows]


@app.get("/api/studies")
def studies(
    source: Annotated[list[str], Query()] = [],
    species: str | None = None,
    access: str | None = None,
    bbox: str | None = None,
    start: date | None = None,
    end: date | None = None,
    limit: int = Query(500, ge=1, le=5000),
    conn=Depends(get_conn),
):
    where, params = ["true"], {"limit": limit}
    if source:
        where.append("source = any(%(source)s)")
        params["source"] = source
    if species:
        where.append("exists (select 1 from unnest(taxa) t where lower(t) = lower(%(species)s))")
        params["species"] = species
    if access:
        where.append("access = %(access)s")
        params["access"] = access
    if (box := _bbox(bbox)) is not None:
        where.append("footprint && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)")
        params.update(box)
    if start:
        where.append("(time_end is null or time_end >= %(start)s)")
        params["start"] = start
    if end:
        where.append("(time_start is null or time_start <= %(end)s)")
        params["end"] = end
    sql = f"select {STUDY_COLUMNS} from canonical.study where {' and '.join(where)} order by title limit %(limit)s"
    return conn.execute(sql, params).fetchall()


@app.get("/api/studies/{uid:path}")
def study(uid: str, conn=Depends(get_conn)):
    row = conn.execute(f"select {STUDY_COLUMNS} from canonical.study where uid = %(uid)s", {"uid": uid}).fetchone()
    if row is None:
        raise HTTPException(404, f"No study with uid {uid}")
    stats = conn.execute(
        "select count(*) as n_events, count(distinct deployment_uid) as n_deployments, "
        "count(*) filter (where cardinality(qc_flags) > 0) as n_flagged "
        "from canonical.event where study_uid = %(uid)s", {"uid": uid}).fetchone()
    return {**row, **stats}


@app.get("/api/export.csv")
def export(
    study: str | None = None,
    source: Annotated[list[str], Query()] = [],
    species: str | None = None,
    bbox: str | None = None,
    start: date | None = None,
    end: date | None = None,
    include_flagged: bool = True,
    include_restricted: bool = False,
    limit: int = Query(500_000, ge=1, le=2_000_000),
    conn=Depends(get_conn),
):
    # Studies under the owner's custom terms are left out unless the caller asks for them explicitly.
    where, params = ["(s.redistributable or %(include_restricted)s)"], {"limit": limit,
                                                                        "include_restricted": include_restricted}
    if study:
        where.append("e.study_uid = %(study)s")
        params["study"] = study
    if source:
        where.append("e.source = any(%(source)s)")
        params["source"] = source
    if species:
        where.append("lower(e.scientific_name) = lower(%(species)s)")
        params["species"] = species
    if (box := _bbox(bbox)) is not None:
        where.append("e.geom && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)")
        params.update(box)
    if start:
        where.append("e.ts >= %(start)s")
        params["start"] = start
    if end:
        where.append("e.ts < %(end)s::date + 1")
        params["end"] = end
    if not include_flagged:
        where.append("cardinality(e.qc_flags) = 0")
    rows = conn.execute(EXPORT_SQL.format(where=" and ".join(where)), params).fetchall()
    buf = io.StringIO()
    CsvSink(buf).write(rows)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="animalcentral-export.csv"'})


@app.get("/api/runs")
def runs(conn=Depends(get_conn)):
    errors = conn.execute(
        "select source, kind, count(*) as n from raw.mapping_error group by 1, 2 order by 1, 2").fetchall()
    return {"runs": recent_runs(conn), "mapping_errors": errors}


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
