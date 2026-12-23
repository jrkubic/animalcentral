create extension if not exists postgis;
create schema if not exists raw;
create schema if not exists canonical;
create schema if not exists ops;
create schema if not exists tiles;
create schema if not exists env;

-- ops: run bookkeeping -------------------------------------------------------
create table if not exists ops.ingest_run (
  id bigserial primary key,
  source text not null,
  step text not null,                      -- catalog | events | import | map | qc
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  status text not null default 'running',  -- running | ok | failed
  records integer not null default 0,
  errors integer not null default 0,
  message text
);
create table if not exists ops.cursor (
  source text not null,
  key text not null,
  value text not null,
  updated_at timestamptz not null default now(),
  primary key (source, key)
);
create table if not exists ops.accepted_license (
  source text not null,
  study_id text not null,
  md5 text not null,
  terms text not null,
  accepted_at timestamptz not null default now(),
  primary key (source, study_id)
);
create table if not exists ops.speed_limit (
  scientific_name text primary key,
  max_mps double precision not null
);

-- Alerts (animalcentral.alerts): a team's [[alert]] rules as last evaluated, and the episodes they found.
create table if not exists ops.alert_rule (
  study_uid text not null,                 -- team:<study id>
  rule_id text not null,
  kind text not null,                      -- silence | geofence | stationary | battery | cluster | fire | heat
  name text not null,
  severity text not null,                  -- info | warning | critical
  settings jsonb not null,                 -- the rule as the team file states it; a change re-evaluates it silently
  area geometry(Geometry, 4326),           -- geofence: the area, for evaluation and for the map
  area_name text,
  updated_at timestamptz not null default now(),
  primary key (study_uid, rule_id)
);
create table if not exists ops.alert (
  id bigserial primary key,
  study_uid text not null,
  rule_id text not null,
  kind text not null,
  deployment_uid text not null,
  opened_at timestamptz not null,
  closed_at timestamptz,                   -- null while open
  close_reason text,
  event_uid text,                          -- the fix that opened it (silence: the last fix before the gap)
  fix_ts timestamptz,
  lon double precision,
  lat double precision,
  message text not null,
  severity text not null,
  details jsonb not null default '{}',
  notified_open_at timestamptz,            -- null: the opening still has to be sent
  notified_close_at timestamptz,           -- null on a closed alert: the closing still has to be sent
  unique (study_uid, rule_id, deployment_uid, opened_at),
  foreign key (study_uid, rule_id) references ops.alert_rule on delete cascade
);
create index if not exists alert_open_idx on ops.alert (study_uid) where closed_at is null;

-- Sinks (animalcentral.thingsboard): each fix as last posted to a sink, so a fix is posted again only when it changes
-- (its QC flags, a re-import) and a fix that is gone is deleted there too. sink = thingsboard:<study id>.
create table if not exists ops.sink_event (
  sink text not null,
  event_uid text not null,
  deployment_uid text not null,
  ts timestamptz not null,
  digest text not null,                    -- md5 of what was posted (thingsboard.DIGEST)
  posted_at timestamptz not null default now(),
  primary key (sink, event_uid)
);

-- env: environmental data near the teams' animals (animalcentral.environment) -----------------------------------
-- Facts about the world, not about one team: a fire fetched for one team's animals counts for any team's rule.
create table if not exists env.fire (
  uid text primary key,                    -- md5 of satellite, time and position: NRT and SP copies match
  source text not null,                    -- the FIRMS source it came from: VIIRS_NOAA20_NRT, MODIS_SP, ...
  satellite text not null,                 -- as shown: VIIRS NOAA-20, MODIS Aqua, ...
  ts timestamptz not null,                 -- the satellite pass (acq_date + acq_time, UTC)
  geom geometry(Point, 4326) not null,     -- the centre of the hot spot (375 m across for VIIRS, 1 km for MODIS)
  confidence text not null,                -- low | nominal | high (MODIS percentages mapped: <30, <80, else)
  frp double precision,                    -- fire radiative power, MW
  daynight text,                           -- D | N
  version text,                            -- e.g. 2.0NRT
  fetched_at timestamptz not null default now()
);
create index if not exists fire_ts_idx on env.fire (ts);
create index if not exists fire_geom_idx on env.fire using gist (geom);
-- fire rules ask "within distance_km of this fix" in metres, on the spheroid
create index if not exists fire_geog_idx on env.fire using gist ((geom::geography));
create table if not exists env.smoke (
  uid text primary key,                    -- <day>:<n>, n: its place in the day's file
  day date not null,                       -- the HMS analysis day (the file); a day's plumes are replaced together
  start_ts timestamptz not null,           -- the imagery the plume was drawn from
  end_ts timestamptz not null,
  density text not null,                   -- light | medium | heavy
  satellite text,                          -- GOES-EAST, GOES-WEST, ...
  geom geometry(MultiPolygon, 4326) not null,  -- as drawn, made valid (analysts' rings can cross themselves)
  fetched_at timestamptz not null default now()
);
create index if not exists smoke_day_idx on env.smoke (day);
create index if not exists smoke_geom_idx on env.smoke using gist (geom);

-- raw: source records exactly as received ------------------------------------
create table if not exists raw.record (
  source text not null,
  kind text not null,
  source_key text not null,
  payload jsonb not null,
  fetched_at timestamptz not null default now(),
  run_id bigint references ops.ingest_run(id) on delete set null,
  primary key (source, kind, source_key)
);
create table if not exists raw.mapping_error (
  id bigserial primary key,
  source text not null,
  kind text not null,
  source_key text not null,
  error text not null,
  at timestamptz not null default now()
);

-- canonical: Movebank-style model ---------------------------------------------
create table if not exists canonical.study (
  uid text primary key,
  source text not null,
  source_study_id text not null,
  title text not null,
  contact text,
  license text,
  access text not null check (access in ('public_download', 'metadata_only', 'private')),
  taxa text[] not null default '{}',
  time_start timestamptz,
  time_end timestamptz,
  footprint geometry(Geometry, 4326),
  citation text,
  url text,
  redistributable boolean not null default true,  -- false: owner's custom terms; excluded from export by default
  updated_at timestamptz not null default now()
);
-- 'private' (a team's own tags, phase 2) came after the table existed in live databases, where `create table if not
-- exists` leaves the old check in place: swap it by name.
alter table canonical.study drop constraint if exists study_access_check;
alter table canonical.study add constraint study_access_check
  check (access in ('public_download', 'metadata_only', 'private'));
create table if not exists canonical.individual (
  uid text primary key,
  study_uid text not null references canonical.study(uid) on delete cascade,
  source_individual_id text not null,
  scientific_name text,
  taxon_key bigint,          -- GBIF backbone key; filled in a later phase
  sex text,
  life_stage text
);
create table if not exists canonical.tag (
  uid text primary key,
  source text not null,
  source_tag_id text not null,
  manufacturer text,
  model text,
  sensor_type text
);
create table if not exists canonical.deployment (
  uid text primary key,
  individual_uid text not null references canonical.individual(uid) on delete cascade,
  tag_uid text not null references canonical.tag(uid) on delete cascade,
  deploy_on timestamptz,
  deploy_off timestamptz
);
create table if not exists canonical.event (
  uid text primary key,
  deployment_uid text not null references canonical.deployment(uid) on delete cascade,
  study_uid text not null references canonical.study(uid) on delete cascade,
  ts timestamptz not null,
  geom geometry(Point, 4326) not null,
  sensor_type text not null,   -- gps | argos | acoustic | ssm | deployment | radio | light-level | other:<id>
  loc_quality text,            -- Argos class (3,2,1,0,A,B,Z) | gps | receiver | ssm | user
  loc_error_m double precision,
  scientific_name text,
  source text not null,
  source_record_id text not null,
  license text,
  qc_flags text[] not null default '{}',
  dup_of text,
  raw_ref text
);
create index if not exists event_geom_idx on canonical.event using gist (geom);
create index if not exists event_dep_ts_idx on canonical.event (deployment_uid, ts);
create index if not exists event_species_ts_idx on canonical.event (lower(scientific_name), ts);
create index if not exists event_study_idx on canonical.event (study_uid, deployment_uid, ts);
-- Rows flagged as copies of another row: few, and found by their partner's uid prefix (qc.RELEASE_SQL).
create index if not exists event_dup_of_idx on canonical.event (dup_of text_pattern_ops) where dup_of is not null;
create index if not exists study_footprint_idx on canonical.study using gist (footprint);

-- The air temperature at a fix's place and time (Open-Meteo, 2 m; animalcentral.environment), for heat rules and the
-- animal page. Per fix, so it goes with its fix; ts, lon and lat are the fix's as looked up, so a fix a re-import moved
-- is looked up again.
create table if not exists env.fix_temperature (
  event_uid text primary key references canonical.event(uid) on delete cascade,
  ts timestamptz not null,
  lon double precision not null,
  lat double precision not null,
  temp_c double precision not null,
  fetched_at timestamptz not null default now()
);

-- tiles: what Martin serves ---------------------------------------------------
-- Web mercator ends at +/-85.06 degrees and ST_Transform fails on a vertex at +/-90, which would break a whole
-- tile (or the tracks refresh). Every geometry is clipped to the mercator world before it is transformed.
create or replace function tiles.to_mercator(g geometry)
returns geometry language sql immutable parallel safe as $fn$
  select ST_Transform(ST_ClipByBox2D(g, ST_MakeEnvelope(-180, -85.0511, 180, 85.0511)::box2d), 3857)
$fn$;

-- One screen pixel at zoom z, in web-mercator metres: MapLibre draws a 4096-unit tile 512 px wide.
create or replace function tiles.pixel(z integer)
returns double precision language sql immutable parallel safe as $fn$
  select 8 * 40075016.68557849 / (4096 * 2 ^ z)
$fn$;

create or replace view tiles.study_footprints as
select uid, source, title, access,
       array_to_string(taxa, '|') as taxa,
       extract(epoch from time_start)::bigint as t_start,
       extract(epoch from time_end)::bigint as t_end,
       footprint as geom
from canonical.study
where footprint is not null;

-- The tile matviews are derived data, so init-db rebuilds them; a changed definition then always takes effect.
drop materialized view if exists tiles.tracks;
create materialized view tiles.tracks as
-- Only the tile function reads this view, so every geometry is stored in web mercator (EPSG:3857): tiles are
-- cut and drawn in the projection they are shown in, with no transform per request. geom is the full track;
-- geom_z2 .. geom_z8 are copies for the zoom bands z0-2, z3-4, z5-6 and z7-8, each simplified by one screen
-- pixel at the band's top zoom (tiles.pixel). At 16.7M fixes this took the opening z4 tiles from ~2.4 MB to
-- ~0.8 MB. ST_AsMVTGeom drops a track once it snaps to zero length at a zoom.
select l.uid, l.study_uid, l.source, l.scientific_name, l.sensor_type, l.t_start, l.t_end, l.n_points,
       l.g3857 as geom,
       ST_Simplify(l.g3857, tiles.pixel(2), true) as geom_z2,
       ST_Simplify(l.g3857, tiles.pixel(4), true) as geom_z4,
       ST_Simplify(l.g3857, tiles.pixel(6), true) as geom_z6,
       ST_Simplify(l.g3857, tiles.pixel(8), true) as geom_z8
from (
  select t.*, tiles.to_mercator(t.geom) as g3857 from (
  select e.deployment_uid as uid,
         min(e.study_uid) as study_uid,
         min(e.source) as source,
         min(e.scientific_name) as scientific_name,
         min(e.sensor_type) as sensor_type,
         extract(epoch from min(e.ts))::bigint as t_start,
         extract(epoch from max(e.ts))::bigint as t_end,
         count(*)::int as n_points,
         ST_MakeLine(e.geom order by e.ts, e.uid)::geometry(LineString, 4326) as geom
  from canonical.event e
  -- light-level geolocator fixes are only good to ~150 km; drawn as lines they zig-zag ~300 km per step and
  -- paint the whole pilot region solid. They stay in canonical.event and the export.
  where e.sensor_type not in ('acoustic', 'deployment', 'light-level')
    and not (e.qc_flags && array['duplicate', 'speed', 'low_argos_class'])
  group by e.deployment_uid
  having count(*) > 1
  ) t
) l;

drop materialized view if exists tiles.receiver_detections;
create materialized view tiles.receiver_detections as
select md5(concat_ws('|', e.study_uid, coalesce(e.scientific_name, '<null>'), ST_AsEWKB(e.geom)::text)) as uid,
       e.study_uid,
       min(e.source) as source,
       e.scientific_name,
       count(*)::int as n_detections,
       count(distinct e.deployment_uid)::int as n_individuals,
       extract(epoch from min(e.ts))::bigint as t_start,
       extract(epoch from max(e.ts))::bigint as t_end,
       e.geom::geometry(Point, 4326) as geom
from canonical.event e
where e.sensor_type = 'acoustic' and not ('duplicate' = any(e.qc_flags))
group by e.study_uid, e.scientific_name, e.geom;

-- How many fixes fall in each grid cell, for the density (heatmap) layer that replaces tracks when zoomed out:
-- at regional zoom 16M fixes paint the coast solid as lines. Cells are 8 screen pixels wide at the top zoom of
-- their band (band 3: z0-3, ~78 km; band 5: z4-5, ~20 km; band 7: z6-7, ~4.9 km; band 9: z8-10, ~1.2 km) and
-- keep source, species and year (UTC), so the page's filters still apply. Same fixes as the tracks and receivers:
-- no QC-flagged fixes, no deployment records, no light-level geolocator fixes (only good to ~150 km). Unlike
-- tiles.tracks, a deployment's lone fix still counts (it is a place an animal was, even if there is no line).
-- t_end is the year's last second, inclusive like the tracks' t_end, so "From year" does not take the year before.
drop materialized view if exists tiles.event_density;
create materialized view tiles.event_density as
select md5(concat_ws('|', c.band, c.source, coalesce(c.scientific_name, '<null>'), c.yr, ST_AsEWKB(c.geom)::text))
         as uid,
       c.band, c.source, c.scientific_name,
       extract(epoch from make_date(c.yr, 1, 1))::bigint as t_start,
       extract(epoch from make_date(c.yr + 1, 1, 1))::bigint - 1 as t_end,
       c.n, c.geom
from (
  -- Band 9 is counted from the fixes; bands 7, 5 and 3 re-bin band 9's cells instead of 18M fixes again. A
  -- coarse cell is then off by at most half a band-9 cell (~0.6 km), under a pixel at zoom 7.
  with fine as (
    select p.source, p.scientific_name, p.yr, count(*)::int as n,
           ST_SnapToGrid(p.g, 8 * tiles.pixel(9))::geometry(Point, 3857) as geom
    from (select e.source, e.scientific_name, extract(year from e.ts at time zone 'UTC')::int as yr, tiles.to_mercator(e.geom) as g
          from canonical.event e
          where e.sensor_type not in ('deployment', 'light-level')
            and not (e.qc_flags && array['duplicate', 'speed', 'low_argos_class'])) p
    group by 1, 2, 3, 5
  )
  select 9 as band, f.source, f.scientific_name, f.yr, f.n, f.geom from fine f
  union all
  select b.band, f.source, f.scientific_name, f.yr, sum(f.n)::int,
         ST_SnapToGrid(f.geom, 8 * tiles.pixel(b.band))::geometry(Point, 3857)
  from fine f cross join (values (3), (5), (7)) as b(band)
  group by 1, 2, 3, 4, 6
) c;

-- unique indexes let Martin's views be refreshed concurrently (no read lock)
create unique index if not exists event_density_uid_idx on tiles.event_density (uid);
-- one spatial index per band: a low-zoom tile covers most of the coast, and a shared index would hand it every
-- fine cell there only for the band filter to drop them (a seq scan of ~1M rows, ~100 ms, per tile)
create index if not exists event_density_b3_idx on tiles.event_density using gist (geom) where band = 3;
create index if not exists event_density_b5_idx on tiles.event_density using gist (geom) where band = 5;
create index if not exists event_density_b7_idx on tiles.event_density using gist (geom) where band = 7;
create index if not exists event_density_b9_idx on tiles.event_density using gist (geom) where band = 9;
create unique index if not exists tracks_uid_idx on tiles.tracks (uid);
create index if not exists tracks_geom_idx on tiles.tracks using gist (geom);
create unique index if not exists receiver_detections_uid_idx on tiles.receiver_detections (uid);
create index if not exists receiver_detections_geom_idx on tiles.receiver_detections using gist (geom);

-- Martin serves every layer through these functions rather than its own table queries. Its table queries (and a
-- naive version of these) widen the tile by a margin and transform it to lon/lat; past the +/-180 edge the
-- corners wrap, so tiles touching the antimeridian (all of zoom 1) searched the wrong half of the world and
-- came back empty. tiles.tile_bbox clips the widened tile to the world first.
create or replace function tiles.tile_bbox(z integer, x integer, y integer)
returns geometry language sql immutable parallel safe as $fn$
  select ST_Transform(ST_ClipByBox2D(ST_TileEnvelope(z, x, y, margin => 64.0 / 4096),
                                     ST_TileEnvelope(0, 0, 0)::box2d), 4326)
$fn$;

create or replace function tiles.study_footprints_mvt(z integer, x integer, y integer)
returns bytea language sql stable parallel safe as $fn$
  select coalesce(ST_AsMVT(t, 'study_footprints', 4096, 'geom'), ''::bytea) from (
    select f.uid, f.source, f.title, f.access, f.taxa, f.t_start, f.t_end,
           ST_AsMVTGeom(tiles.to_mercator(f.geom), ST_TileEnvelope(z, x, y), 4096, 64, true) as geom
    from tiles.study_footprints f
    where f.geom && tiles.tile_bbox(z, x, y)
  ) t where t.geom is not null
$fn$;

-- Up to z8 tiles use the pre-simplified copy for their band; above that, the full track. tiles.tracks is in web
-- mercator, so the widened tile needs no transform (and cannot wrap at the antimeridian).
create or replace function tiles.tracks_mvt(z integer, x integer, y integer)
returns bytea language sql stable parallel safe as $fn$
  select coalesce(ST_AsMVT(t, 'tracks', 4096, 'geom'), ''::bytea) from (
    select tr.uid, tr.study_uid, tr.source, tr.scientific_name, tr.sensor_type, tr.t_start, tr.t_end, tr.n_points,
           ST_AsMVTGeom(case when z <= 2 then tr.geom_z2 when z <= 4 then tr.geom_z4
                             when z <= 6 then tr.geom_z6 when z <= 8 then tr.geom_z8 else tr.geom end,
                        ST_TileEnvelope(z, x, y), 4096, 64, true) as geom
    from tiles.tracks tr
    where tr.geom && ST_TileEnvelope(z, x, y, margin => 64.0 / 4096)
  ) t where t.geom is not null
$fn$;

-- The page fades density out by zoom 10, so nothing is served above that. One branch per band, each naming its
-- band as a literal, so the planner can use that band's partial index; the z guards leave one branch running.
create or replace function tiles.event_density_mvt(z integer, x integer, y integer)
returns bytea language sql stable parallel safe as $fn$
  select coalesce(ST_AsMVT(t, 'event_density', 4096, 'geom'), ''::bytea) from (
    -- no uid: a unique string per cell would be most of the tile, and density is not clickable
    select d.source, d.scientific_name, d.t_start, d.t_end, d.n,
           ST_AsMVTGeom(d.geom, ST_TileEnvelope(z, x, y), 4096, 64, true) as geom
    from (
      select * from tiles.event_density where z <= 3 and band = 3
        and geom && ST_TileEnvelope(z, x, y, margin => 64.0 / 4096)
      union all
      select * from tiles.event_density where z between 4 and 5 and band = 5
        and geom && ST_TileEnvelope(z, x, y, margin => 64.0 / 4096)
      union all
      select * from tiles.event_density where z between 6 and 7 and band = 7
        and geom && ST_TileEnvelope(z, x, y, margin => 64.0 / 4096)
      union all
      select * from tiles.event_density where z between 8 and 10 and band = 9
        and geom && ST_TileEnvelope(z, x, y, margin => 64.0 / 4096)
    ) d
  ) t where t.geom is not null
$fn$;

-- Fire detections and smoke plumes read their tables directly: they change every watch cycle and stay small (only
-- around the teams' animals for fires; a few dozen plumes a day), so there is no view to refresh. Times are epoch
-- seconds, for the page's "detected in the last ..." filter.
create or replace function tiles.fire_detections_mvt(z integer, x integer, y integer)
returns bytea language sql stable parallel safe as $fn$
  -- (the row is q, not t: t is a column here, and ST_AsMVT(t) would take the column)
  select coalesce(ST_AsMVT(q, 'fire_detections', 4096, 'geom'), ''::bytea) from (
    select f.uid, f.satellite, f.confidence, f.frp, extract(epoch from f.ts)::bigint as t,
           ST_AsMVTGeom(tiles.to_mercator(f.geom), ST_TileEnvelope(z, x, y), 4096, 64, true) as geom
    from env.fire f
    where f.geom && tiles.tile_bbox(z, x, y)
  ) q where q.geom is not null
$fn$;

create or replace function tiles.smoke_plumes_mvt(z integer, x integer, y integer)
returns bytea language sql stable parallel safe as $fn$
  select coalesce(ST_AsMVT(t, 'smoke_plumes', 4096, 'geom'), ''::bytea) from (
    select s.uid, s.density, s.satellite, extract(epoch from s.start_ts)::bigint as t_start,
           extract(epoch from s.end_ts)::bigint as t_end,
           ST_AsMVTGeom(tiles.to_mercator(s.geom), ST_TileEnvelope(z, x, y), 4096, 64, true) as geom
    from env.smoke s
    where s.geom && tiles.tile_bbox(z, x, y)
  ) t where t.geom is not null
$fn$;

create or replace function tiles.receiver_detections_mvt(z integer, x integer, y integer)
returns bytea language sql stable parallel safe as $fn$
  select coalesce(ST_AsMVT(t, 'receiver_detections', 4096, 'geom'), ''::bytea) from (
    select d.uid, d.study_uid, d.source, d.scientific_name, d.n_detections, d.n_individuals, d.t_start, d.t_end,
           ST_AsMVTGeom(tiles.to_mercator(d.geom), ST_TileEnvelope(z, x, y), 4096, 64, true) as geom
    from tiles.receiver_detections d
    where d.geom && tiles.tile_bbox(z, x, y)
  ) t where t.geom is not null
$fn$;
