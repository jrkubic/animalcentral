"""HTTP API plus the static map page."""
from __future__ import annotations

import io
import math
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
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
select e.uid, e.deployment_uid, e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.sensor_type, e.scientific_name,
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


def _bbox_clause(column: str, value: str | None, params: dict) -> str | None:
    """SQL for a `min_lon,min_lat,max_lon,max_lat` box. min_lon > max_lon means the box crosses the antimeridian
    and matches (min_lon..180) or (-180..max_lon). Invalid boxes are a 422."""
    if not value:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in value.split(","))
    except ValueError:
        raise HTTPException(422, "bbox must be min_lon,min_lat,max_lon,max_lat")
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        raise HTTPException(422, "bbox values must be finite numbers")
    if not (-180 <= x0 <= 180 and -180 <= x1 <= 180):
        raise HTTPException(422, "bbox longitudes must be within -180..180")
    if not (-90 <= y0 <= 90 and -90 <= y1 <= 90):
        raise HTTPException(422, "bbox latitudes must be within -90..90")
    if y0 > y1:
        raise HTTPException(422, "bbox min_lat must not exceed max_lat")
    params.update(by0=y0, by1=y1)
    if x0 <= x1:
        params.update(bx0=x0, bx1=x1)
        return f"{column} && ST_MakeEnvelope(%(bx0)s, %(by0)s, %(bx1)s, %(by1)s, 4326)"
    params.update(bx0=x0, bx1=x1)
    return (f"({column} && ST_MakeEnvelope(%(bx0)s, %(by0)s, 180, %(by1)s, 4326) "
            f"or {column} && ST_MakeEnvelope(-180, %(by0)s, %(bx1)s, %(by1)s, 4326))")


# Dates are whole UTC days, independent of the session TimeZone.
def _day_start(name: str) -> str:
    return f"(%({name})s::date)::timestamp at time zone 'UTC'"


def _day_after(name: str) -> str:
    return f"((%({name})s::date + 1)::timestamp at time zone 'UTC')"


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
    if (clause := _bbox_clause("footprint", bbox, params)) is not None:
        where.append(clause)
    if start:
        where.append(f"(time_end is null or time_end >= {_day_start('start')})")
        params["start"] = start
    if end:
        where.append(f"(time_start is null or time_start < {_day_after('end')})")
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


BATCH = 5000


def _export_chunks(conn, sql: str, params: dict, limit: int):
    """CSV text in chunks, read through a server-side cursor so memory stays flat."""
    buf = io.StringIO()
    sink = CsvSink(buf)

    def drain() -> str:
        text = buf.getvalue()
        buf.seek(0)
        buf.truncate()
        return text

    n = 0
    with conn.cursor(name="export_events") as cur:
        cur.itersize = BATCH
        cur.execute(sql, params)
        for row in cur:
            if n == limit:
                buf.write(f"# TRUNCATED: export stopped at limit={limit} rows; more rows match. "
                          "Narrow the filters or raise limit." + chr(10))
                break
            sink.write([row])
            n += 1
            if n % BATCH == 0:
                yield drain()
    sink.close()
    yield drain()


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
    """Events as CSV, streamed. Each row carries source, license, citation and qc_flags.

    Studies under the owner's custom terms (redistributable = false) are left out unless
    include_restricted=true. start/end are inclusive UTC days. bbox crossing the antimeridian is
    min_lon > max_lon.

    Truncation: at most `limit` rows are sent. If more rows matched, the body ends with one extra line
    starting `# TRUNCATED:`. A body without that line is complete. (A header cannot carry this because
    the status line and headers are sent before the rows are read.)
    """
    where, params = ["(s.redistributable or %(include_restricted)s)"], {"include_restricted": include_restricted,
                                                                        "limit": limit + 1}
    if study:
        where.append("e.study_uid = %(study)s")
        params["study"] = study
    if source:
        where.append("e.source = any(%(source)s)")
        params["source"] = source
    if species:
        where.append("lower(e.scientific_name) = lower(%(species)s)")
        params["species"] = species
    if (clause := _bbox_clause("e.geom", bbox, params)) is not None:
        where.append(clause)
    if start:
        where.append(f"e.ts >= {_day_start('start')}")
        params["start"] = start
    if end:
        where.append(f"e.ts < {_day_after('end')}")
        params["end"] = end
    if not include_flagged:
        where.append("cardinality(e.qc_flags) = 0")
    sql = EXPORT_SQL.format(where=" and ".join(where))
    # The yield-dependency keeps the connection open until the streamed body has been sent.
    return StreamingResponse(_export_chunks(conn, sql, params, limit), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="animalcentral-export.csv"'})


# What a track popup shows about one deployment: the animal, the tag and its vendor, the deployment window, and the
# fixes loaded. Times are UTC ISO strings whatever the session's time zone.
DEPLOYMENT_SQL = """
select d.uid, i.study_uid, t.source, i.source_individual_id as animal, i.scientific_name as species,
       t.source_tag_id as tag, t.manufacturer as vendor, t.sensor_type,
       {on} as deploy_on, {off} as deploy_off, f.n_events, {first} as first_fix, {last} as last_fix
from canonical.deployment d
join canonical.individual i on i.uid = d.individual_uid
join canonical.tag t on t.uid = d.tag_uid
left join lateral (select count(*) as n_events, min(ts) as t0, max(ts) as t1
                   from canonical.event e where e.deployment_uid = d.uid) f on true
where d.uid = %(uid)s
"""


def _utc_iso(column: str) -> str:
    return f"""to_char({column} at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')"""


@app.get("/api/deployments/{uid:path}")
def deployment(uid: str, conn=Depends(get_conn)):
    sql = DEPLOYMENT_SQL.format(on=_utc_iso("d.deploy_on"), off=_utc_iso("d.deploy_off"), first=_utc_iso("f.t0"),
                                last=_utc_iso("f.t1"))
    row = conn.execute(sql, {"uid": uid}).fetchone()
    if row is None:
        raise HTTPException(404, f"No deployment with uid {uid}")
    return row


# Alerts with what the page shows about them: the animal and its tag, where and when the triggering fix was.
ALERTS_SQL = """
select a.id, a.study_uid, a.rule_id, r.name as rule_name, a.kind, a.severity, a.deployment_uid,
       i.source_individual_id as animal, i.scientific_name as species, t.source_tag_id as tag,
       t.manufacturer as vendor, {opened} as opened_at, {closed} as closed_at, a.close_reason, a.message,
       a.lon, a.lat, {fix_ts} as fix_ts, a.event_uid, a.details
from ops.alert a
join ops.alert_rule r on r.study_uid = a.study_uid and r.rule_id = a.rule_id
left join canonical.deployment d on d.uid = a.deployment_uid
left join canonical.individual i on i.uid = d.individual_uid
left join canonical.tag t on t.uid = d.tag_uid
where {where}
order by a.opened_at desc, a.id desc
limit %(limit)s
"""
ALERT_STATUS = {"open": "a.closed_at is null", "closed": "a.closed_at is not null", "all": "true"}


@app.get("/api/alerts")
def alert_list(
    status: str = Query("all", pattern="^(open|closed|all)$"),
    study: str | None = None,
    limit: int = Query(500, ge=1, le=5000),
    conn=Depends(get_conn),
):
    """Alerts (animalcentral alerts / watch), newest first. Times are UTC ISO strings; lon/lat/fix_ts are the fix
    that opened the alert (null for a tag that never reported)."""
    where, params = [ALERT_STATUS[status]], {"limit": limit}
    if study:
        where.append("a.study_uid = %(study)s")
        params["study"] = study
    sql = ALERTS_SQL.format(opened=_utc_iso("a.opened_at"), closed=_utc_iso("a.closed_at"),
                            fix_ts=_utc_iso("a.fix_ts"), where=" and ".join(where))
    return conn.execute(sql, params).fetchall()


@app.get("/api/alert-areas")
def alert_areas(study: str | None = None, conn=Depends(get_conn)):
    """The geofence rules' areas as a GeoJSON FeatureCollection, for drawing. `label` is a point inside the area."""
    where, params = ["area is not null"], {}
    if study:
        where.append("study_uid = %(study)s")
        params["study"] = study
    rows = conn.execute(
        "select study_uid, rule_id, name, area_name, severity, settings->>'on' as on_, "
        "ST_AsGeoJSON(area)::json as geometry, ST_X(ST_PointOnSurface(area)) as lx, "
        f"ST_Y(ST_PointOnSurface(area)) as ly from ops.alert_rule where {' and '.join(where)} "
        "order by study_uid, rule_id", params).fetchall()
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": r["geometry"], "properties": {
            "study_uid": r["study_uid"], "rule_id": r["rule_id"], "name": r["name"], "area_name": r["area_name"],
            "on": r["on_"], "severity": r["severity"], "label": [r["lx"], r["ly"]]}} for r in rows]}


# Fixes of animals, not acoustic detections or deployment markers. The battery voltage comes with the fix where the
# vendor reports one (Lotek's and Vectronic's Main [V], kept in the raw row's extras), as the battery alert rule reads
# it.
FIX_KINDS = "e.sensor_type not in ('acoustic', 'deployment')"
VOLTS = "(r.payload #>> '{row,extras,main_v}')::float8"
RAW_ROW = "raw.record r on r.source = 'team' and r.kind = 'fix' and r.source_key = e.source_record_id"
# Your own tags (source team), with what the panel and the animal page show: the last fix, the latest battery
# reading, and how many alerts are open.
TAGS_SQL = f"""
select d.uid, i.study_uid, i.source_individual_id as animal, i.scientific_name as species, t.source_tag_id as tag,
       t.manufacturer as vendor, {_utc_iso("d.deploy_on")} as deploy_on, {_utc_iso("d.deploy_off")} as deploy_off,
       c.n_fixes, {_utc_iso("f.ts")} as last_fix, f.lon, f.lat, f.loc_quality, b.volts as battery_v,
       {_utc_iso("b.ts")} as battery_ts,
       (select count(*) from ops.alert a where a.deployment_uid = d.uid and a.closed_at is null) as open_alerts
from canonical.deployment d
join canonical.individual i on i.uid = d.individual_uid
join canonical.tag t on t.uid = d.tag_uid
left join lateral (select count(*) as n_fixes from canonical.event e
                   where e.deployment_uid = d.uid and {FIX_KINDS}) c on true
left join lateral (select e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.loc_quality from canonical.event e
                   where e.deployment_uid = d.uid and {FIX_KINDS} order by e.ts desc limit 1) f on true
left join lateral (select e.ts, {VOLTS} as volts from canonical.event e join {RAW_ROW}
                   where e.deployment_uid = d.uid and r.payload #>> '{{row,extras,main_v}}' is not null
                   order by e.ts desc limit 1) b on true
where t.source = 'team'
order by i.source_individual_id, d.deploy_on
"""
FIXES_SQL = f"""
select * from (
  select {_utc_iso("e.ts")} as ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.sensor_type, e.loc_quality,
         e.loc_error_m, e.qc_flags, {VOLTS} as battery_v, t.temp_c
  from canonical.event e left join {RAW_ROW}
  left join env.fix_temperature t on t.event_uid = e.uid and t.ts = e.ts
  where e.deployment_uid = %(uid)s and {FIX_KINDS}
  order by e.ts desc limit %(limit)s
) newest order by ts
"""


def _battery_alert_v(rules: list[dict], study_uid: str, animal: str, species: str) -> float | None:
    """The battery voltage an alert rule fires under for this animal (the highest, if several rules apply)."""
    found = [r["settings"]["below_v"] for r in rules if r["study_uid"] == study_uid and "below_v" in r["settings"]
             and animal in r["settings"].get("animals", [animal])
             and species in r["settings"].get("species", [species])]
    return max(found) if found else None


@app.get("/api/tags")
def tags(conn=Depends(get_conn)):
    """Your own tags: each deployment with its last fix and how old it is (UTC ISO), its latest battery reading
    (where the vendor reports one) and the battery alert threshold that applies, and its open alerts."""
    rows = conn.execute(TAGS_SQL).fetchall()
    rules = conn.execute("select study_uid, settings from ops.alert_rule where kind = 'battery'").fetchall()
    return [{**r, "battery_alert_v": _battery_alert_v(rules, r["study_uid"], r["animal"], r["species"])} for r in rows]


@app.get("/api/fixes")
def deployment_fixes(deployment: str, limit: int = Query(5000, ge=1, le=50000), conn=Depends(get_conn)):
    """One animal's fixes in time order (the newest `limit`), for its page: position, Argos class, error radius, QC
    flags, battery voltage, and air temperature where looked up ([environment.temperature]). (Not under
    /api/deployments/: that route takes the rest of the path as the uid.)"""
    uid = deployment
    if conn.execute("select 1 from canonical.deployment where uid = %(uid)s", {"uid": uid}).fetchone() is None:
        raise HTTPException(404, f"No deployment with uid {uid}")
    return conn.execute(FIXES_SQL, {"uid": uid, "limit": limit}).fetchall()


@app.get("/api/runs")
def runs(conn=Depends(get_conn)):
    errors = conn.execute(
        "select source, kind, count(*) as n from raw.mapping_error group by 1, 2 order by 1, 2").fetchall()
    return {"runs": recent_runs(conn), "mapping_errors": errors}


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
