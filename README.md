# animalcentral

One catalog and map for animal tracking data across Movebank, the Animal Telemetry Network (ATN) and the Ocean Tracking Network (OTN, via OBIS).

Design: `docs/plans/2026-11-10-animalcentral-design.md`.

## Run it

```
docker compose up -d db
uv sync
uv run animalcentral init-db
uv run --env-file .env animalcentral ingest all --accept-licenses   # accepts each Movebank study's license on your account
docker compose up -d martin
uv run --env-file .env animalcentral serve   # http://localhost:8000
uv run animalcentral report                  # counts, skips and mapping errors per source
```

The database init scripts (PostGIS setup and the `animalcentral_test` database) run only when the `pgdata` volume is first created. If `animalcentral_test` is missing, recreate the volume with `docker compose down -v` and then `docker compose up -d db`. **This wipes all local data** in the database.

Put your Movebank login in `.env` (copy `.env.example`). Without it, Movebank fails clearly and the other sources still run.

## What the first live run loaded (2026-11-11)

About 35 minutes, 0 mapping errors. Details and evidence are in `docs/spike-notes.md`.

| Source | Catalog | Events in the US Atlantic pilot box |
|---|---|---|
| Movebank | 8,867 studies (1,012 downloadable) | 3.56M fixes from 55 studies |
| OTN via OBIS | 125 datasets | 2.01M acoustic detections and releases |
| ATN | 404 datasets | 23.8k state-space-model positions |

![North Carolina at zoom 6](docs/img/dod-nc-z6.png)

## Known limits

- **ATN's Atlantic coverage** through ERDDAP is essentially one product: Stanford/TOPP tracklines, 2002–2018, which are smoothed state-space-model output rather than raw fixes.
- **Movebank studies are chosen by their main location only.** A study based elsewhere whose animals visit the box is not fetched.
- **The event pass only fetches studies you have download access to.** Studies over 250k locations are skipped (8 in the pilot box). Change this with `--max-locations`.
- **The speed filter is naive.** It uses one threshold per species, and it also flags the good fix that follows a bad one.
- **Some Movebank fixes stay unnamed.** That is 426k fixes from studies that list several species or none, and the species filter can't match them.
- **Light-level geolocator fixes are not drawn as tracks.** They are only accurate to about 150 km, but they are in the export.
- Movebank `visible` / `manually_marked_outlier` attributes are not read yet, so owner-marked outliers are included.
- **Licenses:** CC_BY_NC studies are non-commercial only. CUSTOM-license studies are left out of the export unless you ask for `include_restricted=true`.
