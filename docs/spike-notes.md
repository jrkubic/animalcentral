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

## Plan corrections (Step 5)

One finding contradicts plan code, and the plan has been fixed.

- **Task 10 (OTN mapper):** `_sensor()` mapped release records to `deployment` only when `samplingProtocol` contained "release" or "tagging", and the test used the made-up value `"tag release"`. The real value is `"tracking tags"`. The old code would have given those 2,473 in-box rows `sensor_type = "tracking tags"` and `loc_quality = None`. The Task 4 QC excludes only `acoustic` and `deployment` from the speed check, so those rows would have been speed-checked like fixes.
  - **Change:** the test now uses `"samplingProtocol": "tracking tags"`, and `_sensor()` now checks `text == "tracking tags" or "release" in text or "tagging" in text` before returning `("deployment", "user")`.

Nothing else contradicts Tasks 7–18:
- The ATN CSV layout (units on line 2, 404 when nothing matches) and the Stanford columns match the fixtures in Tasks 7, 8 and 13.
- The OBIS fields and the timestamp formats match Tasks 9 and 10.
