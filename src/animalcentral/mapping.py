"""Runs mappers over raw records, writes canonical rows, quarantines failures."""
from __future__ import annotations

from typing import Callable, Iterable

import psycopg

from animalcentral.canonical import write
from animalcentral.mappers import atn, movebank, otn, team
from animalcentral.mappers.common import Mapped

Mapper = Callable[[str, dict], Mapped]
MAPPERS: dict[str, list[tuple[str, Mapper]]] = {
    "atn": [("dataset", atn.map_dataset), ("event", atn.map_event)],
    "obis_otn": [("dataset", otn.map_dataset), ("occurrence", otn.map_occurrence)],
    "movebank": [("study", movebank.map_study), ("event", movebank.map_event)],
    "team": [("study", team.map_study), ("deployment", team.map_deployment), ("fix", team.map_fix)],
}
PAGE_SQL = (
    "select source_key, payload from raw.record where source = %s and kind = %s and source_key > %s "
    "order by source_key limit %s"
)
ERROR_SQL = "insert into raw.mapping_error (source, kind, source_key, error) values (%s, %s, %s, %s)"
FINALIZE_SQL = """
update canonical.study s set
  taxa = case when cardinality(s.taxa) = 0 then coalesce(agg.taxa, '{}') else s.taxa end,
  time_start = coalesce(s.time_start, agg.t0),
  time_end = greatest(s.time_end, agg.t1),
  footprint = coalesce(s.footprint, agg.extent)
from (
  select study_uid,
         array_agg(distinct scientific_name) filter (where scientific_name is not null) as taxa,
         min(ts) as t0, max(ts) as t1, ST_SetSRID(ST_Extent(geom)::geometry, 4326) as extent
  from canonical.event where source = %(source)s group by study_uid
) agg
where agg.study_uid = s.uid and s.source = %(source)s
  and (s.taxa is distinct from case when cardinality(s.taxa) = 0 then coalesce(agg.taxa, '{}') else s.taxa end
       or s.time_start is distinct from coalesce(s.time_start, agg.t0)
       or s.time_end is distinct from greatest(s.time_end, agg.t1)
       or (s.footprint is null and agg.extent is not null))
"""
# Many Movebank studies name the species only at study level, so ~17% of live fixes had no per-event species and
# never matched the species filter. When the study lists exactly one taxon, unnamed events and individuals take it.
# Named rows are never overwritten, and studies with several taxa stay unnamed (ambiguous).
FILL_SPECIES_SQL = (
    """update canonical.event e set scientific_name = s.taxa[1] from canonical.study s
       where e.study_uid = s.uid and e.source = %(source)s and s.source = %(source)s
         and e.scientific_name is null and cardinality(s.taxa) = 1""",
    """update canonical.individual i set scientific_name = s.taxa[1] from canonical.study s
       where i.study_uid = s.uid and s.source = %(source)s
         and i.scientific_name is null and cardinality(s.taxa) = 1""",
)
# Sources whose study taxa, times and footprint come wholly from their events (map_study leaves them empty). FINALIZE
# only grows those values, so after events are quarantined (a shortened deployment) they are rebuilt from scratch.
REBUILT_STUDIES = {"team"}
RESET_STUDIES_SQL = ("update canonical.study set taxa = '{}', time_start = null, time_end = null, footprint = null "
                     "where source = %(source)s")
EXISTING_STUDIES_SQL = "select uid from canonical.study where source = %s and uid = any(%s)"
DELETE_STUDIES_SQL = "delete from canonical.study where source = %s and uid = any(%s)"  # cascades to its events
CATALOG_KINDS = {"study", "dataset"}  # kinds that map to canonical.study; every other kind maps to events
DELETE_EVENTS_SQL = "delete from canonical.event where source = %s and uid = any(%s)"
# PostGIS reports bad WKT (unclosed rings, parse errors) as SQLSTATE XX000, which psycopg raises as InternalError_.
DB_REJECTED = (psycopg.IntegrityError, psycopg.DataError, psycopg.errors.InternalError_)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:1000]


def _merge(parts: Iterable[Mapped]) -> Mapped:
    out = Mapped()
    for m in parts:
        out.extend(m)
    return out


def map_source(conn: psycopg.Connection, source: str, batch_size: int = 5000) -> tuple[int, int]:
    """Map every raw record for `source`. Returns (records mapped, records quarantined)."""
    conn.execute("delete from raw.mapping_error where source = %s", (source,))
    ok = failed = 0
    for kind, fn in MAPPERS[source]:
        catalog = kind in CATALOG_KINDS
        last = ""
        while True:
            rows = conn.execute(PAGE_SQL, (source, kind, last, batch_size)).fetchall()
            if not rows:
                break
            last = rows[-1]["source_key"]
            good: list[tuple[str, Mapped]] = []
            errors: list[tuple[str, str]] = []
            for r in rows:
                try:
                    good.append((r["source_key"], fn(r["source_key"], r["payload"])))
                except Exception as exc:  # any mapper failure is data, not a crash
                    errors.append((r["source_key"], _describe(exc)))
            # One query finds which studies exist; events of missing ones skip the slow row-by-row fallback.
            wanted = list({e["study_uid"] for _, m in good for e in m.event})
            if wanted:
                have = {r["uid"] for r in conn.execute(EXISTING_STUDIES_SQL, (source, wanted))}
                kept = []
                for key, m in good:
                    gone = next((e["study_uid"] for e in m.event if e["study_uid"] not in have), None)
                    if gone is None:
                        kept.append((key, m))
                    else:
                        errors.append((key, f"study {gone} missing or quarantined"))
                good = kept
            try:
                with conn.transaction():
                    write(conn, _merge(m for _, m in good))
            except DB_REJECTED:
                for key, m in good:  # find the rows the database rejected
                    try:
                        with conn.transaction():
                            write(conn, m)
                    except DB_REJECTED as exc:
                        errors.append((key, _describe(exc)))
            if errors:
                with conn.cursor() as cur:
                    cur.executemany(ERROR_SQL, [(source, kind, k, e) for k, e in errors])
                # A quarantined key must not leave a stale canonical row behind (a study takes its events with it).
                uids = [f"{source}:{k}" for k, _ in errors]
                conn.execute(DELETE_STUDIES_SQL if catalog else DELETE_EVENTS_SQL, (source, uids))
            if catalog:  # fill study taxa/time/footprint before committing the catalog rewrite
                conn.execute(FINALIZE_SQL, {"source": source})
            ok += len(rows) - len(errors)
            failed += len(errors)
            conn.commit()
    for sql in FILL_SPECIES_SQL:
        conn.execute(sql, {"source": source})
    if source in REBUILT_STUDIES:
        conn.execute(RESET_STUDIES_SQL, {"source": source})
    conn.execute(FINALIZE_SQL, {"source": source})
    conn.commit()
    return ok, failed
