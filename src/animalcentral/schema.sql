create extension if not exists postgis;
create schema if not exists raw;
create schema if not exists canonical;
create schema if not exists ops;
create schema if not exists tiles;

-- ops: run bookkeeping -------------------------------------------------------
create table if not exists ops.ingest_run (
  id bigserial primary key,
  source text not null,
  step text not null,                      -- catalog | events | map | qc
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
  access text not null check (access in ('public_download', 'metadata_only')),
  taxa text[] not null default '{}',
  time_start timestamptz,
  time_end timestamptz,
  footprint geometry(Geometry, 4326),
  citation text,
  url text,
  redistributable boolean not null default true,  -- false: owner's custom terms; excluded from export by default
  updated_at timestamptz not null default now()
);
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
create index if not exists study_footprint_idx on canonical.study using gist (footprint);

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
-- geom_z2 .. geom_z8 are web-mercator copies for the zoom bands z0-2, z3-4, z5-6 and z7-8, each simplified by
-- one screen pixel at the band's top zoom (tiles.pixel), so the tile function (tiles.tracks_mvt) does not
-- re-simplify millions of vertices per request. At 16M fixes this took the opening z4 tiles from ~2.4 MB to
-- ~0.5 MB. A track shorter than a pixel collapses; ST_AsMVTGeom then drops it at those zooms.
select l.uid, l.study_uid, l.source, l.scientific_name, l.sensor_type, l.t_start, l.t_end, l.n_points, l.geom,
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

-- unique indexes let Martin's views be refreshed concurrently (no read lock)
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

-- Up to z8 tiles use the pre-simplified copy for their band. Above that, a track is cut to the (widened) tile
-- before it is transformed: tracks run to 480k vertices and a tile overlaps ~350 of them by bounding box, so
-- transforming whole tracks took ~650 ms a tile against ~80 ms.
create or replace function tiles.tracks_mvt(z integer, x integer, y integer)
returns bytea language sql stable parallel safe as $fn$
  select coalesce(ST_AsMVT(t, 'tracks', 4096, 'geom'), ''::bytea) from (
    select tr.uid, tr.study_uid, tr.source, tr.scientific_name, tr.sensor_type, tr.t_start, tr.t_end, tr.n_points,
           ST_AsMVTGeom(case when z <= 2 then tr.geom_z2 when z <= 4 then tr.geom_z4
                             when z <= 6 then tr.geom_z6 when z <= 8 then tr.geom_z8
                             else ST_Transform(ST_ClipByBox2D(tr.geom, tiles.tile_bbox(z, x, y)::box2d), 3857) end,
                        ST_TileEnvelope(z, x, y), 4096, 64, true) as geom
    from tiles.tracks tr
    where tr.geom && tiles.tile_bbox(z, x, y)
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
