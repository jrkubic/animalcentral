"""Quality-control flags. Flags only; nothing is deleted.

Rules (v1, kept simple on purpose):
- low_argos_class: Argos location class B or Z.
- speed: implied speed from the previous fix in the same deployment exceeds a limit
  (ops.speed_limit per species, else DEFAULT_MAX_SPEED_MPS). Acoustic and deployment events are not
  movement fixes and are ignored; so are low-class Argos fixes (already flagged). This simple filter
  can also flag the good fix that follows a bad one.
- duplicate: the same species in another source within DUP_WINDOW_SECONDS and DUP_DISTANCE_M.
  The record with the larger uid is flagged and points at the other in dup_of, except that a team's own fix
  (source 'team') is never the one flagged: a team that also archives its tags on Movebank keeps its own copy on
  the map, and the public copy points at it.

run_qc computes the complete flag set in one statement and only writes rows whose flags differ from what
is stored, so it is re-runnable and idempotent (no row churn on a second run).

run_qc(source=...) recomputes one source only, so a team import never rescans the 18.7M public fixes. The
low-class and speed rules are exact when scoped: they look at one deployment at a time, and a deployment belongs
to one source. The duplicate rule is not run, because finding a source's duplicates means scanning every other
source in the same species and time windows (most of the full run's cost), and its verdict can land on the other
source's row. A scoped run therefore keeps the duplicate flags of the last full run, and touches other sources'
rows only to release those flagged as copies of one of its rows that is gone or no longer a match (RELEASE_SQL);
`animalcentral qc` (unscoped) brings duplicates fully up to date.
"""
from __future__ import annotations

import psycopg

from animalcentral.config import DEFAULT_MAX_SPEED_MPS, DUP_DISTANCE_M, DUP_WINDOW_SECONDS

APPLY = """
with low as (
  select uid from canonical.event e
  where sensor_type = 'argos' and coalesce(loc_quality, '') in ('B', 'Z'){scope}
),
fixes as (
  select e.uid, e.scientific_name,
         ST_Distance(e.geom::geography, (lag(e.geom) over w)::geography) as d,
         extract(epoch from e.ts - lag(e.ts) over w) as dt
  from canonical.event e
  where e.sensor_type not in ('acoustic', 'deployment')
    and not (e.sensor_type = 'argos' and coalesce(e.loc_quality, '') in ('B', 'Z')){scope}
  window w as (partition by e.deployment_uid order by e.ts, e.uid)
),
fast as (
  select f.uid
  from fixes f
  where f.dt is not null
    and ((f.dt = 0 and f.d > 0)
         or (f.dt > 0 and f.d / f.dt > coalesce(
               (select min(l.max_mps) from ops.speed_limit l
                where lower(l.scientific_name) = lower(f.scientific_name)), %(default)s)))
),
{dup}
flagged as (
  select uid, 1 as ord, 'low_argos_class' as flag, null::text as other from low
  union all select uid, 2, 'speed', null from fast
  union all select uid, 3, 'duplicate', other from dup
),
want as (
  select uid, array_agg(flag order by ord) as flags, max(other) as other
  from flagged group by uid
),
touch as (  -- rows that carry flags now, plus rows that should: nothing else is visited
  select uid from canonical.event e where (cardinality(qc_flags) > 0 or dup_of is not null){scope}
  union
  select uid from want
)
update canonical.event e
set qc_flags = coalesce(w.flags, '{{}}'), dup_of = w.other
from touch t
left join want w on w.uid = t.uid
where e.uid = t.uid
  and (e.qc_flags is distinct from coalesce(w.flags, '{{}}') or e.dup_of is distinct from w.other)
"""
# The cross-source duplicate rule, run by full (unscoped) runs only.
DUPLICATE_RULE = """
multi as (  -- only (species, sensor type) pairs seen in more than one source can have cross-source duplicates;
            -- gating on species alone sends dense acoustic clusters through the join whenever another source
            -- tracks that species by satellite (about 33 s to 258 s at 2M events)
  select lower(scientific_name) as sp, sensor_type as st from canonical.event
  group by 1, 2 having count(distinct source) > 1
),
dup as (
  select distinct on (a.uid) a.uid, b.uid as other
  from canonical.event a
  join multi on multi.sp = lower(a.scientific_name) and multi.st = a.sensor_type
  join canonical.event b
    on lower(b.scientific_name) = multi.sp
   and b.source <> a.source
   and b.sensor_type = a.sensor_type
   and b.ts between a.ts - %(window)s::interval and a.ts + %(window)s::interval
   -- which copy is flagged: a team's own fix always stays (its public archive copy goes), else the larger uid.
   -- `is true` keeps the planner from turning this into a pkey range scan per row.
   and (case when a.source = 'team' then false when b.source = 'team' then true else b.uid < a.uid end) is true
   and ST_DWithin(a.geom::geography, b.geom::geography, %(dist)s)
  order by a.uid, (b.source = 'team') desc, b.uid
),"""
# Scoped runs keep each row's duplicate verdict from the last full run (see the module docstring).
KEPT_DUPLICATES = """dup as (
  select uid, dup_of as other from canonical.event e where 'duplicate' = any(qc_flags){scope}
),"""
SCOPE = " and e.source = %(source)s"
# A scoped run also releases other sources' rows flagged as copies of this source's rows when the partner is gone
# (its deployment left the team file, it was quarantined) or no longer matches (moved, retimed): otherwise they
# stay hidden from the tiles until a full run. Event uids start with '<source>:', so the partial index on dup_of
# finds them without scanning the public fixes.
RELEASE_SQL = """
update canonical.event a
set qc_flags = array_remove(a.qc_flags, 'duplicate'), dup_of = null
where a.dup_of is not null and a.dup_of like %(prefix)s and a.source <> %(source)s
  and not exists (
    select 1 from canonical.event b
    where b.uid = a.dup_of
      and lower(b.scientific_name) = lower(a.scientific_name)
      and b.sensor_type = a.sensor_type
      and b.ts between a.ts - %(window)s::interval and a.ts + %(window)s::interval
      and ST_DWithin(a.geom::geography, b.geom::geography, %(dist)s))
"""

COUNTS = """
select count(*) filter (where 'low_argos_class' = any(qc_flags)) as low_argos_class,
       count(*) filter (where 'speed' = any(qc_flags)) as speed,
       count(*) filter (where 'duplicate' = any(qc_flags)) as duplicate
from canonical.event e where true{scope}
"""


def apply_sql(scoped: bool) -> str:
    scope = SCOPE if scoped else ""
    dup = (KEPT_DUPLICATES if scoped else DUPLICATE_RULE).format(scope=scope)
    return APPLY.format(scope=scope, dup=dup)


def refresh_tile_views(conn: psycopg.Connection) -> None:
    conn.execute("refresh materialized view concurrently tiles.tracks")
    conn.execute("refresh materialized view concurrently tiles.receiver_detections")
    conn.execute("refresh materialized view concurrently tiles.event_density")


def run_qc(conn: psycopg.Connection, default_max_speed: float = DEFAULT_MAX_SPEED_MPS, source: str | None = None,
           refresh_tiles: bool = True) -> dict[str, int]:
    """Recompute QC flags (all sources, or only `source`) and refresh the tile views unless refresh_tiles=False.
    Returns the flagged events per rule, for that source when scoped."""
    params = {"default": default_max_speed, "window": f"{DUP_WINDOW_SECONDS} seconds", "dist": DUP_DISTANCE_M,
              "source": source}
    conn.execute(apply_sql(source is not None), params)
    if source is not None:
        conn.execute(RELEASE_SQL, {**params, "prefix": source.replace("%", r"\%").replace("_", r"\_") + ":%"})
    counts = dict(conn.execute(COUNTS.format(scope=SCOPE if source else ""), params).fetchone())
    if refresh_tiles:
        refresh_tile_views(conn)
    conn.commit()
    return counts
