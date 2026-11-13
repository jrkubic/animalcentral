"""Quality-control flags. Flags only; nothing is deleted.

Rules (v1, kept simple on purpose):
- low_argos_class: Argos location class B or Z.
- speed: implied speed from the previous fix in the same deployment exceeds a limit
  (ops.speed_limit per species, else DEFAULT_MAX_SPEED_MPS). Acoustic and deployment events are not
  movement fixes and are ignored; so are low-class Argos fixes (already flagged). This simple filter
  can also flag the good fix that follows a bad one.
- duplicate: the same species in another source within DUP_WINDOW_SECONDS and DUP_DISTANCE_M.
  The record with the larger uid is flagged and points at the other in dup_of.

run_qc computes the complete flag set in one statement and only writes rows whose flags differ from what
is stored, so it is re-runnable and idempotent (no row churn on a second run).
"""
from __future__ import annotations

import psycopg

from animalcentral.config import DEFAULT_MAX_SPEED_MPS, DUP_DISTANCE_M, DUP_WINDOW_SECONDS

APPLY = """
with low as (
  select uid from canonical.event
  where sensor_type = 'argos' and coalesce(loc_quality, '') in ('B', 'Z')
),
fixes as (
  select e.uid, e.scientific_name,
         ST_Distance(e.geom::geography, (lag(e.geom) over w)::geography) as d,
         extract(epoch from e.ts - lag(e.ts) over w) as dt
  from canonical.event e
  where e.sensor_type not in ('acoustic', 'deployment')
    and not (e.sensor_type = 'argos' and coalesce(e.loc_quality, '') in ('B', 'Z'))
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
   and (b.uid < a.uid) is true  -- keeps the planner from turning this into a pkey range scan per row
   and ST_DWithin(a.geom::geography, b.geom::geography, %(dist)s)
  order by a.uid, b.uid
),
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
  select uid from canonical.event where cardinality(qc_flags) > 0 or dup_of is not null
  union
  select uid from want
)
update canonical.event e
set qc_flags = coalesce(w.flags, '{}'), dup_of = w.other
from touch t
left join want w on w.uid = t.uid
where e.uid = t.uid
  and (e.qc_flags is distinct from coalesce(w.flags, '{}') or e.dup_of is distinct from w.other)
"""

COUNTS = """
select count(*) filter (where 'low_argos_class' = any(qc_flags)) as low_argos_class,
       count(*) filter (where 'speed' = any(qc_flags)) as speed,
       count(*) filter (where 'duplicate' = any(qc_flags)) as duplicate
from canonical.event
"""


def run_qc(conn: psycopg.Connection, default_max_speed: float = DEFAULT_MAX_SPEED_MPS) -> dict[str, int]:
    """Recompute QC flags and refresh the tile views. Returns the total flagged events per rule."""
    conn.execute(APPLY, {"default": default_max_speed, "window": f"{DUP_WINDOW_SECONDS} seconds",
                         "dist": DUP_DISTANCE_M})
    counts = dict(conn.execute(COUNTS).fetchone())
    conn.execute("refresh materialized view concurrently tiles.tracks")
    conn.execute("refresh materialized view concurrently tiles.receiver_detections")
    conn.execute("refresh materialized view concurrently tiles.event_density")
    conn.commit()
    return counts
