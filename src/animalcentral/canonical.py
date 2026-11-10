"""Upserts mapper output into the canonical schema. QC columns are never written here."""
from __future__ import annotations

import psycopg

from animalcentral.mappers.common import Mapped

COLUMNS: dict[str, list[str]] = {
    "study": ["uid", "source", "source_study_id", "title", "contact", "license", "access", "taxa",
              "time_start", "time_end", "footprint", "citation", "url", "redistributable"],
    "individual": ["uid", "study_uid", "source_individual_id", "scientific_name", "taxon_key", "sex", "life_stage"],
    "tag": ["uid", "source", "source_tag_id", "manufacturer", "model", "sensor_type"],
    "deployment": ["uid", "individual_uid", "tag_uid", "deploy_on", "deploy_off"],
    "event": ["uid", "deployment_uid", "study_uid", "ts", "geom", "sensor_type", "loc_quality", "loc_error_m",
              "scientific_name", "source", "source_record_id", "license", "raw_ref"],
}
GEOMETRY_COLUMNS = {"footprint", "geom"}
ORDER = ("study", "individual", "tag", "deployment", "event")
DEFAULTS = {"taxa": [], "redistributable": True}


def _upsert_sql(table: str) -> str:
    cols = COLUMNS[table]
    values = ", ".join("ST_GeomFromText(%s, 4326)" if c in GEOMETRY_COLUMNS else "%s" for c in cols)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols[1:])
    if table == "study":
        updates += ", updated_at = now()"
    return (
        f"insert into canonical.{table} ({', '.join(cols)}) values ({values}) "
        f"on conflict (uid) do update set {updates}"
    )


def write(conn: psycopg.Connection, mapped: Mapped) -> None:
    with conn.cursor() as cur:
        for table in ORDER:
            unique = {row["uid"]: row for row in getattr(mapped, table)}.values()
            if unique:
                params = [tuple(row.get(c, DEFAULTS.get(c)) for c in COLUMNS[table]) for row in unique]
                cur.executemany(_upsert_sql(table), params)
