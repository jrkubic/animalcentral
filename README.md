# animalcentral

One catalog and map for animal tracking data across Movebank, the Animal Telemetry Network (ATN) and the Ocean Tracking Network (OTN, via OBIS).

Design: `docs/plans/2026-11-10-animalcentral-design.md`.

## Run it

```
docker compose up -d db
uv sync
uv run animalcentral init-db
uv run --env-file .env animalcentral ingest all
docker compose up -d martin
uv run animalcentral serve   # http://localhost:8000
```

The database init scripts (PostGIS setup and the `animalcentral_test` database) run only when the `pgdata` volume is first created. If `animalcentral_test` is missing, recreate the volume with `docker compose down -v` and then `docker compose up -d db`. **This wipes all local data** in the database.
