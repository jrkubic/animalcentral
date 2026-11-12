# API spike notes (Task 1)

Run on 2026-11-10. These notes record what the three sources actually return, checked against the "Facts verified" section of the phase-1 plan.

## ATN (ERDDAP, `https://atn.ioos.us/erddap`)

**Info CSV header.** `GET /info/stanford_import_ssm_public/index.csv` starts with

```
Row Type,Variable Name,Attribute Name,Data Type,Value
```

This matches the plan.

**Stanford rows in the pilot box.** The plan's query (`time,latitude,longitude,genus,species,topp_id`, box -82..-65 lon, 24..46 lat) returns 23,847 lines. Line 1 is the column names and line 2 is the units (`UTC,degrees_north,degrees_east,,,`), so there are **23,845 data rows**:

- 161 animals (distinct `topp_id`);
- 3 species: *Thunnus thynnus*, *Caretta caretta* and *Makaira nigricans*;
- times from 2002-01-12T05:00:00Z to 2017-12-09T11:52:00Z, all in ISO `...Z` form.

**Variables.** The Stanford dataset has `latitude, longitude, time, genus, common_name, species, event_id, workgroup, topp_id, deploy_year, taxon, time_coverage_start, time_coverage_end, deployment_date`. It has no `type` or `location_class` column, which confirms these rows are state-space-model output.

**Other facts checked:**
- A query that matches nothing returns HTTP 404 (tested with `latitude>=89`). This matches the plan.
- `allDatasets` lists 404 datasets once its own row is removed. The facts file says 406. The small drift doesn't affect any code.

## OBIS / OTN (`https://api.obis.org/v3`)

**The sample query from the plan works as documented.** `GET /occurrence?datasetid=6fbacc17-…&size=2&fields=id,eventDate,samplingProtocol,locality` returns `{"total": 69505, "results": [...]}`. The first record is `eventDate "2020-10-02 22:07:21"`, `samplingProtocol "acoustic detection"`, `locality "LINE\ARRAY:SERC1, STATION:HIGHIS"`.

**`samplingProtocol` values.**
- In a 1,000-row sample of that dataset, all 1,000 rows are `acoustic detection`.
- Across the whole OTN node, `GET /facet?facets=samplingProtocol&nodeid=68f83ea7-…` returns exactly two values:
  - `acoustic detection`: 8,610,938 rows overall and 1,996,080 inside the pilot box;
  - **`tracking tags`**: 31,649 rows overall and 2,473 inside the pilot box.
- `tracking tags` rows are **tag release records**. They have `basisOfRecord = HumanObservation` (detections are `MachineObservation`), a `catalogNumber` ending in `-release` (for example `NARR-2326-release`), and a place name in `locality` (for example `NarraguagusRiver`) rather than a receiver station.

**`eventDate` formats.** In a 5,000-row sample from the box, three formats appear:
- `2020-10-02 22:07:21`: 95%;
- `2022-08-22 16:28:53.091200`, with microseconds: 5%;
- `2022-07-16T16:50:00Z`: only on the release records.

`parse_ts` (Task 2) handles all three.

**Volume.** Inside the pilot box, the OTN node has about **2.0M occurrences** (1,998,553), against about 1.5M in the facts file. The difference changes nothing in the code. Ingest time and database size will be roughly a third higher than estimated.

## Martin

`docker pull ghcr.io/maplibre/martin:v0.13.0` works. `martin --version` prints `martin 0.13.0`, and the image accepts `-c/--config`. `docker-compose.yml` is unchanged.

## Movebank (probed 2026-11-11, read-only, no license accepted)

Jake's account is in `.env`. The probe was read-only: it sent no `license-md5`, so no license was accepted. `scripts/spike.py` *does* accept a license interactively and does not record it in `ops.accepted_license`, so don't run it. Accepting licenses waits for Task 20's `--accept-licenses` run.

- [x] (a) All 15 study attributes the connector asks for exist. The full study list is 8,867 studies (5.8 MB). `taxon_ids` holds **names**, comma-separated (e.g. `Neophron percnopterus,Sarcogyps calvus`), so the mapper's use is right. The study-level `sensor_type_ids` is also names (`GPS,Argos Doppler Shift`), not ids.
- [x] (b) `entity_type=tag_type` ids: gps 653, radio-transmitter 673, argos-doppler-shift 82798, **solar-geolocator 3886361** (the mapper's 3886658 is wrong), acoustic-telemetry 1239574236, gnss 3090218818, sigfox-geolocation 2299894820, geolocation-api 3090218812, atlas-geolocation 4342918458, bird-ring 397, natural-mark 2365682. The rest (acceleration, barometer, magnetometer, ...) are non-location sensors.
- [~] (c) Every downloadable study tried returned a license page on first request, **including CC_0** (36121409), CC_BY_NC (6417542214) and CUSTOM (344144451). Each was HTTP 200 with no content-type and no Set-Cookie. The body is HTML starting `<html>
<p>By accepting this document the user agrees to the following:</p>` and contains `License Terms:`. So a cookie isn't involved. Still unconfirmed: whether `license-md5` alone is accepted on the second request. Task 20 confirms it.
- [~] (d) Timestamp format: `2023-12-14 06:00:33.000`, with no zone suffix. Movebank documents these as UTC. Confirm on real event rows in Task 20.
- [x] (e) `license_type` values are exactly `CUSTOM` (7,917), `CC_0` (464), `CC_BY` (260), `CC_BY_NC` (226).
- [ ] (f) Pre- and post-deployment records: needs event rows, so it waits for Task 20.
- [ ] (g) The `visible` / `manually_marked_outlier` event attributes: check them in Task 20.
- [x] (h) The `sensor_type_id` filter is not needed at the study level. Filter per event using the ids in (b).
- [x] (i) The license page contains "License Terms", so the planned fix-A check (lowercase text contains "license terms") matches. md5 is computed over the raw response bytes.

**Pilot box size:** 69 downloadable studies (`i_have_download_access=true`, not test) have their main location in the box: 31 CC_0, 17 CC_BY_NC, 15 CC_BY, 6 CUSTOM. Together they hold **22.5M deployed locations**. `max_locations` (250k by default, fix B) is a per-study filter: any study with more locations than that is skipped entirely, and the skipped ids and sizes are logged. It is not a run-wide cap; `limit` is. Decide in Task 20 whether to raise it.

## First live run (2026-11-11)

Commands: `ingest all --limit 5000` (trial, no licenses), then `ingest all --accept-licenses` (Jake approved accepting
licenses for pilot-region Movebank studies on 2026-11-10 and confirmed "go ahead" on 2026-11-11). Full run took about 35 minutes. All steps `ok`, exit 0, **0 mapping errors**.

| Source | Studies in catalog | Events in pilot box | Notes |
|---|---|---|---|
| ATN | 404 datasets | 23,844 (Stanford/TOPP SSM) | `ioos_atn_contacts` noted as "not tracks" |
| OTN (OBIS) | 125 datasets | 2,010,126 occurrences (2.0M acoustic + 2,475 release records) | 53 datasets have events in the box |
| Movebank | 8,867 (1,012 downloadable, 7,855 metadata-only) | 3,556,032 from 55 studies | 8 studies skipped for size, listed below |

**QC flags:** Movebank `low_argos_class` 35,267 and `speed` 10,494; ATN `speed` 97. **No cross-source duplicates**, which is consistent with the research finding that ATN/OBIS overlap is undocumented.

**Movebank studies skipped for size** (over the 250k-location per-study cap): 1448377103 (1.13M), 1509697502 (9.22M),
17469219 (2.39M), 2553108901 (560k), 288396691 (2.61M), 2944153255 (328k), 8868155 (2.69M), 9299692009 (440k). These need a time-windowed fetch in a later phase (done 2026-11-12, see below).

### Corrections to the read-only probe
- (c) Not every study answers with a license page first. In the trial, only 4 of the first studies reached did. The `license-md5` handshake **works with md5 alone** (no cookie): 54 licenses were accepted and each study's data arrived on the second request.
- (d) Timestamps arrive as `2014-06-29 00:05:35.000`, are treated as UTC, and look right on real fixes (e.g. NC cat GPS).
- (f), (g) still open: the event pass does not yet request `visible` / `manually_marked_outlier`. Add them and drop outliers in a later phase.

### Bugs the live run found (fixed)
1. **Light-level geolocator fixes painted the pilot region solid.** 33k fixes with a median 310 km between steps were drawn as lines. They are now left out of `tiles.tracks`, but stay in `canonical.event` and the export. `init-db` now rebuilds the tile views, so view changes apply to existing databases. (1f083cb)
2. **17% of Movebank fixes had no species** (602k of 3.56M), because many studies name the species only at study level. Unnamed events and individuals now take the study's species when it lists exactly one. That named 176k fixes; 426k stay unnamed because their study lists several taxa or none. (9e7ddd5)
3. Martin's tile cache served stale tiles after data changed (fixed in batch 7, `cache_size_mb: 0`).

### Definition of done (design §9): evidence
1. `ingest all` fills the global catalog and the Atlantic events: ✅ (counts above, from the run report).
2. The map shows global footprints (downloadable vs metadata-only) plus Atlantic tracks and detections: ✅ `docs/img/dod-world-z2.png` (147 footprints, 5,941 metadata-only study points, 2,480 track segments, 6,880 receivers rendered) and `docs/img/dod-nc-z6.png`.
3. Filters work and the popup shows license, citation and contact: ✅ `docs/img/dod-popup.png` (Surf Scoter, CC_0, full citation), `docs/img/dod-filter-osprey.png` (species filter gives 141 osprey tracks). No page errors in headless Edge.
4. The filtered CSV export has source, license and QC flags: ✅ A Cape Hatteras box export (`limit=20000`) returned Movebank and ATN rows. Columns include `animalcentral:source`, `animalcentral:qc-flags`, `license` and `citation`; flags seen were `low_argos_class` 390 and `speed` 73. The file ended with the `# TRUNCATED` marker.
5. The ingest report shows counts and mapping errors per source: ✅ (`animalcentral report`).

### Movebank licenses accepted on Jake's account (54; 5 are CUSTOM)

| Study id | Title | License | Accepted (UTC) |
|---|---|---|---|
| 1071101052 | Herring Gulls (Larus Argentatus); Ronconi; Kent Island, Canada | CC_0 | 2026-11-11 16:33:28 |
| 1071134107 | Herring Gulls (Larus Argentatus); Ronconi; Brier Island, Canada | CC_0 | 2026-11-11 16:33:36 |
| 1080341217 | Herring Gulls (Larus Argentatus); Clark; Massachussets, United States | CC_0 | 2026-11-11 16:33:48 |
| 11948467 | NCSU Mammalogy Campus Carnivores | CC_0 | 2026-11-11 16:35:30 |
| 1207235729 | Coyote (Canis latrans) movement in the northern blue ridge mountains - Virginia | CC_0 | 2026-11-11 16:35:34 |
| 1404033416 | NC Breeding ABDU | CC_0 | 2026-11-11 16:35:49 |
| 1542174679 | ICARUS Canada 2021 | CC_0 | 2026-11-11 16:36:27 |
| 1542182482 | ICARUS Pinyon Jay | CC_0 | 2026-11-11 16:36:30 |
| 1559596686 | ICARUS Ocean Drifter | CC_0 | 2026-11-11 16:36:33 |
| 1623435186 | Roseate tern (Sterna dougalii), North Brother Island, Canada; McKnight | CC_0 | 2026-11-11 16:36:33 |
| 1910442974 | Purple martin Progne subis movement ecology in southern Quebec | CC_0 | 2026-11-11 16:37:02 |
| 236023 | Suburban coyotes and other carnivores, Bogan and Kays, Albany NY | CC_0 | 2026-11-11 16:38:02 |
| 2575458863 | GPS tracking of wild pigs in southern Florida (2019-2021) | CC_0 | 2026-11-11 16:38:24 |
| 2782529952 | Brown Pelican_Virginia | CC_0 | 2026-11-11 16:38:36 |
| 2783096023 | Red Knot Tracking Project, Mispillion Harbor, DE - Delaware Shorebird Project | CC_0 | 2026-11-11 16:38:44 |
| 2943485 | NYSDEC Raptor Tracking | CC_0 | 2026-11-11 16:38:53 |
| 3168000943 | Northern Gannet (Diving Bird Study) | CC_0 | 2026-11-11 16:39:47 |
| 3168030668 | Red-throated Loon (Diving Bird Study) | CC_0 | 2026-11-11 16:39:55 |
| 3360767360 | Surf Scoter (Diving Bird Study) | CC_0 | 2026-11-11 16:40:07 |
| 36121409 | Savannah sparrow, Kent Island, New Brunswick (data from Mitchell et al. 2015) | CC_0 | 2026-11-11 16:40:19 |
| 3615655 | Domestic Cats in the Albany Pine Bush, New York | CC_0 | 2026-11-11 16:40:22 |
| 4353860777 | Use of multiple South American nonbreeding regions and seasonally distinct migration routes by an individual Scarlet Tanager (Piranga olivacea). Data from Raybuck et al. 2024. | CC_0 | 2026-11-11 16:40:28 |
| 8332508820 | bear - PZ - Virginia - location | CC_0 | 2026-11-11 16:41:59 |
| 8849813 | LifeTrack - Great Egrets | CC_0 | 2026-11-11 16:41:59 |
| 18072398 | Eastern whip-poor-will migrations (data from English et al. 2017) | CC_BY | 2026-11-11 16:36:57 |
| 1996035916 | GPS tracking of American crows in central Pennsylvania | CC_BY | 2026-11-11 16:37:14 |
| 2204980653 | Migration of red knots on Kiawah-Seabrook Island | CC_BY | 2026-11-11 16:37:56 |
| 2282953625 | Non-breeding movements of Bicknell’s Thrush using archival high-resolution GPS tags | CC_BY | 2026-11-11 16:37:57 |
| 230394 | NYSDEC Indiana Bats | CC_BY | 2026-11-11 16:37:59 |
| 246511326 | Striped Mud Turtles (Kinosternon baurii) Lakeland, FL | CC_BY | 2026-11-11 16:38:04 |
| 2564825948 | American black bear movement ecology in Connecticut | CC_BY | 2026-11-11 16:38:07 |
| 2976678046 | White-tailed Deer Movement Florida | CC_BY | 2026-11-11 16:39:35 |
| 67281010 | NC Wood Stork Tracking | CC_BY | 2026-11-11 16:41:31 |
| 746910348 | Satellite tracking of black-capped petrels, 2019 | CC_BY | 2026-11-11 16:41:54 |
| 9022680555 | White and Seavey Islands, New Hampshire MBON common tern GPS telemetry 2024 | CC_BY | 2026-11-11 16:42:37 |
| 1031414292 | American White Ibis Behavioral Seasons | CC_BY_NC | 2026-11-11 16:33:14 |
| 1416160002 | Annual Movements of Bicknell’s Thrush (Catharus bicknelli) from Light-level Geolocation | CC_BY_NC | 2026-11-11 16:35:59 |
| 1433022345 | Eastern whip-poor-will connectivity | CC_BY_NC | 2026-11-11 16:36:03 |
| 1476564311 | Vulture_CTT_CapeMay | CC_BY_NC | 2026-11-11 16:36:11 |
| 1953142787 | Key Largo Mesopredators | CC_BY_NC | 2026-11-11 16:37:04 |
| 1990489346 | Range-wide Migratory Connectivity of Painted Buntings (Geolocator) | CC_BY_NC | 2026-11-11 16:37:11 |
| 31575534 | Short-finned pilot whales CRC NW Atlantic | CC_BY_NC | 2026-11-11 16:39:42 |
| 3226927440 | Bobcat Solar Levin North Carolina | CC_BY_NC | 2026-11-11 16:40:02 |
| 447975336 | Swainson's Thrush Departure Decisions | CC_BY_NC | 2026-11-11 16:40:28 |
| 559335125 | Local flight paths of nocturnally migrating birds | CC_BY_NC | 2026-11-11 16:41:01 |
| 6250087 | Short-eared Owl & Northern Harrier - NYSDEC | CC_BY_NC | 2026-11-11 16:41:22 |
| 6417542214 | Northern Saw-whet Owl - Nomadism, Post-breeding Dispersal, and Home Ranges using GPS | CC_BY_NC | 2026-11-11 16:41:25 |
| 6459871 | Peregrine Falcon - NYSDEC | CC_BY_NC | 2026-11-11 16:41:27 |
| 6925808 | Martes pennanti LaPoint New York | CC_BY_NC | 2026-11-11 16:41:48 |
| 108619038 | Osprey Bierregaard North and South America (2007-2013) | CUSTOM | 2026-11-11 16:34:47 |
| 13422489 | Eastern Box Turtle Tracking, NC Wildlife | CUSTOM | 2026-11-11 16:35:47 |
| 344144451 | Georgia 4-H Releases 5 year old Education Turtle | CUSTOM | 2026-11-11 16:40:16 |
| 45989874 | Bald eagle / Haliaeetus leucocephalus / Bullis | CUSTOM | 2026-11-11 16:40:34 |
| 905127805 | DLC Pilot ACC, Lemur catta | CUSTOM | 2026-11-11 16:42:52 |

## Windowed run of the 8 big studies (2026-11-12)

Command: `ingest movebank --events --accept-licenses` (followups branch). Each study over 250k deployed locations
(`--window-over`) was fetched one calendar month at a time with `timestamp_start` / `timestamp_end` (yyyyMMddHHmmssSSS,
both ends inclusive, verified live). Events took 51 minutes, mapping 37, QC a few. All steps `ok`, exit 0, **0 mapping
errors**, no failed months. The run used the first version of the "closed month" rule (any month before the last
fix's month). A cleanup then dropped the one month per study that the 30-day rule would not have closed, and a rerun
fetched those months again: 26 requests, 311k records, about 23 minutes with mapping and QC.

| Study id | Title | License | Deployed locations | Fixes in the box | Months |
|---|---|---|---|---|---|
| 1448377103 | Wood stork (Mycteria americana) Southeastern US 2004-2019 | CC_0 | 1.13M | 942,393 | 2004-05 → 2019-09 |
| 1509697502 | Delmarva Wintering Waterfowl AIV and Poultry | CC_0 | 9.22M | 5,402,000 | 2019-05 → 2026-11 |
| 17469219 | Egrets & Herons | CC_BY_NC | 2.39M | 1,467,451 | 2014-03 → 2026-04 |
| 2553108901 | GPS tracking of white-tailed deer in western Virginia | CC_0 | 560k | 561,048 | 2019-01 → 2021-12 |
| 288396691 | Black Vultures and Turkey Vultures Southeastern USA | CC_BY_NC | 2.61M | 2,473,786 | 2013-06 → 2015-09 |
| 2944153255 | American Herring Gulls - GPS - Lobster Bay, Southwest Nova Scotia, Canada | CC_0 | 328k | 323,297 | 2019-05 → 2022-08 |
| 8868155 | Osprey Bierregaard North and South America | CUSTOM | 2.69M | 1,537,045 | 2000-06 → 2019-10 |
| 9299692009 | American Herring Gulls GPS - Acadia University - Lobster Bay, SW Nova Scotia | CC_BY_NC | 440k | 417,533 | 2019-05 → 2024-05 |

Movebank now holds **16,680,585 fixes from 63 studies** (was 3.56M from 55). QC flags: `low_argos_class` 40,388 and
`speed` 18,003 (ATN `speed` 97). 1,014,795 Movebank fixes have no species: 593k from studies listing several taxa
(Delmarva 494k, Egrets & Herons 94k), 422k from studies listing none.

**Tiles at this size:** z4 tracks tiles were ~2.4 MB and z10–12 took 0.7–1 s. One-pixel simplification per zoom band
and storing tracks in web mercator (no transform per request) brought them to ~0.8 MB and ~0.15-0.2 s. A browser timing note: waiting for
`map.loaded() && map.areTilesLoaded()` with Playwright's `wait_for_function` reported ~11 s per move; the map's own
`idle` event fires within 1 s. Use `idle`.

### Movebank licenses accepted for the windowed run (8; 1 is CUSTOM; 62 in total)

| Study id | License | Accepted (UTC) |
|---|---|---|
| 1448377103 | CC_0 | 2026-11-12 20:57:18 |
| 1509697502 | CC_0 | 2026-11-12 21:03:39 |
| 17469219 | CC_BY_NC | 2026-11-12 21:19:55 |
| 2553108901 | CC_0 | 2026-11-12 21:28:28 |
| 288396691 | CC_BY_NC | 2026-11-12 21:30:18 |
| 2944153255 | CC_0 | 2026-11-12 21:35:47 |
| 8868155 | CUSTOM | 2026-11-12 21:37:21 |
| 9299692009 | CC_BY_NC | 2026-11-12 21:46:33 |

## Plan corrections (Step 5)

One finding contradicts plan code, and the plan has been fixed.

- **Task 10 (OTN mapper):** `_sensor()` mapped release records to `deployment` only when `samplingProtocol` contained "release" or "tagging", and the test used the made-up value `"tag release"`. The real value is `"tracking tags"`. The old code would have given those 2,473 in-box rows `sensor_type = "tracking tags"` and `loc_quality = None`. The Task 4 QC excludes only `acoustic` and `deployment` from the speed check, so those rows would have been speed-checked like fixes.
  - **Change:** the test now uses `"samplingProtocol": "tracking tags"`, and `_sensor()` now checks `text == "tracking tags" or "release" in text or "tagging" in text` before returning `("deployment", "user")`.

Nothing else contradicts Tasks 7–18:
- The ATN CSV layout (units on line 2, 404 when nothing matches) and the Stanford columns match the fixtures in Tasks 7, 8 and 13.
- The OBIS fields and the timestamp formats match Tasks 9 and 10.
