# animalcentral — design

Date: 2026-11-10 · Status: approved (brainstorm) · Next: implementation plan

## 1. Problem

Animal-tracking data is split across vendor portals, across separate marine and terrestrial networks, and across inconsistent formats. Combining or even finding it is slow and manual.

### Evidence

| Claim | Verdict | Source |
|---|---|---|
| Vendors report the same variables inconsistently, which blocks automated upload and combining data | Supported (wording originates here; from 2016) | Campbell, Urbano, Davidson, Dettki & Cagnacci 2016, *A plea for standards in reporting data collected by animal-borne electronic devices*, Animal Biotelemetry 4:1, https://doi.org/10.1186/s40317-015-0096-x. Date formats such as `dd/MM/yyyy h:mm` and `MM.dd.yyyy`; a firmware change altered speed units "without any related change in data output files"; import routines per device are "time-consuming and error-prone". |
| Manufacturers' file heterogeneity is "a major bottleneck for standardisation" | Supported | Sequeira et al. 2021, Methods in Ecology and Evolution 12:996–1007, https://doi.org/10.1111/2041-210X.13593 |
| Few studies are open; marine and terrestrial platforms evolved separately | Supported | Davidson et al. 2025, *Establishing bio-logging data collections as dynamic archives of animal life on Earth*, Nature Ecology & Evolution 9:204–213, https://doi.org/10.1038/s41559-024-02585-4. Only 1,203 of 9,647 discoverable studies (12%) allow public download. Platforms "followed parallel, but largely separate, trajectories". Large syntheses take "months or years", "limiting our ability to respond to time-sensitive data needs". |
| Integrating data takes a long time; time zones are mishandled | Supported | Urbano, Cagnacci & Euromammals 2021, Frontiers in Ecology and Evolution 9, https://doi.org/10.3389/fevo.2021.727023. Deployment times recorded in local time vs device times in UTC. |
| No central repository; acoustic vendors do not share codes | Supported | IOOS/ATN regional workshops 2017–2019 summary, https://cdn.ioos.noaa.gov/media/2021/08/ATN-Regional-Workshops-Summary.pdf. "No central data repository from which others can access and use ALL telemetry data"; lack of Vemco/Lotek code sharing "significantly limits data collection efficiency". |
| Lotek splits data across several web services | Supported, but about 4 login hosts rather than 5; "Lotek Cloud Service" may consolidate | https://lotek.com/lotek-web-service |
| Movebank decodes Argos PTT GPS/sensor data only for GeoTrak, Lotek and Microwave | Supported | https://www.movebank.org/cms/movebank-content/import-supported-formats |
| Movebank does not guarantee live-feed uptime; Wildlife Computers is not on its live-feed list | Supported | https://www.movebank.org/cms/movebank-content/live-data-feeds |
| The Argos → Kinéis transition adds portals and credentials | Supported, current | Wildlife Computers *Kineis Data Integration Quick Guide* v.202609 ("The Three Portals"; automatic integration "is not yet available"), https://static.wildlifecomputers.com/Kineis-Data-Integration-Quick-Guide.pdf |
| The same tracks appear in both ATN and OBIS | **Unclear**: possible duplication routes are documented, but no confirmed duplicates were found | https://ioos.github.io/ioos-atn-data/atn-archive.html; Kot et al. 2010 PLoS ONE 5:e12990 |

Corrections to the original pitch:
- Movebank now automates live feeds from 30+ manufacturers, so "uploads can't be automated" is outdated for GPS collars.
- No source quantifies the hours researchers spend preparing data.
- Evidence for wind-energy permitting pain is weak so far.

Existing partial solutions:
- Movebank live feeds
- Gundi / EarthRanger
- the `collar` R package
- OpenCollarAPI
- movepub
- MoveApps
- each network's own data system (ATN DAC, OTN, ETN, Motus, BiP)

### Where the gap is

1. **Discovery and combination across networks.** No single place lets you see Movebank, ATN and OTN data together.
2. **Argos/Kinéis PTT data outside the three vendors Movebank decodes**, especially Wildlife Computers.
3. **Operational, live use** with alerts and dashboards; no platform guarantees it.

## 2. Users and phasing

- **Phase 1 (this design):** researchers using public data. The core question it answers is "What's tracked here, across all sources?"
- **Phase 2:** teams with their own tags.
  - Vendor connectors: Wildlife Computers, Lotek, Argos/Kinéis.
  - Live feeds and alerts.
  - ThingsBoard as the downstream operational layer: one device per deployment, with canonical events pushed as telemetry over its HTTP/MQTT API.

## 3. Phase 1 scope

- **Sources:**
  - Movebank (REST API; free account required; license accepted per study)
  - ATN (ERDDAP tabledap)
  - OTN (via the OBIS API)
- **Catalog:** global, including **metadata-only** studies, which are shown so users can see what exists and whom to contact.
- **Events:** only for downloadable studies that intersect the **US Atlantic coast pilot region** (Gulf of Maine to Florida).
- **Out of scope (YAGNI):**
  - TimescaleDB
  - state-space smoothing
  - GraphQL
  - scheduled refresh
  - vendor connectors
  - authentication on our own API

## 4. Architecture

```
connectors (movebank, atn_erddap, obis_otn) ──► PostGIS raw schema (JSONB, unchanged)
   mappers (pure, re-runnable) ──► canonical schema ──► QC flags ──► views
   FastAPI (search, study detail, export) + Martin (vector tiles) ──► MapLibre page
   sinks/ interface (v1: CSV export; P2: ThingsBoard, alerts, Movebank export)
```

- Python, managed with `uv`; Docker Compose runs PostGIS and Martin.
- Repo: `C:\Projects\animalcentral`.
- CLI: `animalcentral ingest <source|all> [--catalog|--events]`, `animalcentral map`, `animalcentral qc`.

## 5. Canonical data model

Based on the Movebank model, plus Darwin Core taxonomy.

| Table | Key fields |
|---|---|
| `study` | source, source_study_id, title, contact, license, access (`public_download` / `metadata_only`), taxa[], time_start/end, footprint geometry (bounding box, or a point when that is all the source provides), citation, url |
| `individual` | study, source_individual_id, scientific_name, taxon_key (GBIF backbone), sex, life_stage |
| `tag` | source_tag_id, manufacturer, model, sensor_type (`gps` / `argos` / `acoustic` / `radio` / `light-level`) |
| `deployment` | individual, tag, deploy_on, deploy_off |
| `event` | deployment, ts (UTC), geom, sensor_type, loc_quality, source, source_record_id, license, qc_flags, raw_ref |

- Acoustic detections are stored as events located at the receiver, with `loc_quality = 'receiver'`.
- OBIS records that lack individual or tag IDs attach to a study-level "unknown individual".

## 6. Data flow

1. **Catalog pass** (global): source metadata becomes `study` rows.
2. **Events pass** (pilot bounding box, downloadable studies only): records go into raw tables.
3. **Map:** raw rows become canonical rows. This step can be re-run without downloading again.
4. **QC (flags only; nothing is deleted):**
   - cross-source duplicate: same taxon, timestamp within ±1 min, location within ±100 m
   - speed above a threshold for the species' class
   - Argos location class Z or B
5. **Refresh:** a manual CLI run; incremental using a stored cursor per source.

**Spike first:** confirm the Movebank API fields, the ATN ERDDAP server and datasets, and how much OTN data in OBIS can be resolved to individuals.

## 7. Error handling

- An `ingest_run` table records counts and errors for each run.
- Each source is isolated, so one failing source does not stop the others.
- Requests use backoff and respect each source's rate limits (Movebank's in particular).
- Rows that fail to map go to `raw.mapping_error` and do not stop the run.
- License and citation stay attached through to every export.

## 8. Testing

- Mapper unit tests use saved sample payloads, including problem cases: time zones, Argos location classes, missing fields.
- Connector tests use recorded HTTP responses; CI makes no live calls.
- QC tests use small hand-built tracks.
- An end-to-end smoke test loads fixtures into dockerised PostGIS and checks that the API returns all three sources within one bounding box.

## 9. Definition of done (phase 1)

1. `animalcentral ingest all` fills the global catalog and the Atlantic events.
2. The map shows global study footprints (downloadable and metadata-only styled differently) plus pilot-region tracks and detections.
3. Filters work for species, source, date and access; a study popup shows license, citation and contact.
4. A filtered export produces one merged CSV in Movebank format, including source, license and QC flags.
5. An ingest report shows counts and mapping errors per source.
