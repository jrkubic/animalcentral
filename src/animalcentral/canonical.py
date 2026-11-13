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
# Parent rows shared by many events: a later blank value must not erase a known one.
MERGED = {"individual", "tag", "deployment"}


def _upsert_sql(table: str, merge: bool) -> str:
    cols = COLUMNS[table]
    values = ", ".join("ST_GeomFromText(%s, 4326)" if c in GEOMETRY_COLUMNS else "%s" for c in cols)
    if merge:
        new = {c: f"coalesce(excluded.{c}, t.{c})" for c in cols[1:]}
    else:
        new = {c: f"excluded.{c}" for c in cols[1:]}
    updates = ", ".join(f"{c} = {expr}" for c, expr in new.items())
    if table == "study":
        updates += ", updated_at = now()"
    # Skip the update (no new row version) when nothing would change.
    changed = " or ".join(f"t.{c} is distinct from {expr}" for c, expr in new.items())
    return (
        f"insert into canonical.{table} as t ({', '.join(cols)}) values ({values}) "
        f"on conflict (uid) do update set {updates} where {changed}"
    )


def _dedupe(rows: list[dict], merge: bool) -> list[dict]:
    """One row per uid. Merged parent tables: per column, the last non-None value wins."""
    if not merge:
        return list({row["uid"]: row for row in rows}.values())
    merged: dict[str, dict] = {}
    for row in rows:
        into = merged.setdefault(row["uid"], {})
        for c, v in row.items():
            if v is not None or c not in into:
                into[c] = v
    return list(merged.values())


def write(conn: psycopg.Connection, mapped: Mapped) -> None:
    with conn.cursor() as cur:
        for table in ORDER:
            # A source that owns its parent rows outright (a team file) writes them as given, so a deploy_off
            # removed from the file is cleared here too.
            merge = table in MERGED and table not in mapped.overwrite
            unique = _dedupe(getattr(mapped, table), merge)
            if unique:
                params = [tuple(row.get(c, DEFAULTS.get(c)) for c in COLUMNS[table]) for row in unique]
                cur.executemany(_upsert_sql(table, merge), params)
