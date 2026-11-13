# animalcentral

One catalog and map for animal tracking data across Movebank, the Animal Telemetry Network (ATN) and the Ocean Tracking Network (OTN, via OBIS).

Design: `docs/plans/2026-11-10-animalcentral-design.md`.

## Run it

```
cp .env.example .env    # then add your Movebank login
docker compose up -d db
uv sync
uv run animalcentral init-db                 # also rebuilds the tile views (~50 s at 18.7M events; tiles pause meanwhile)
uv run --env-file .env animalcentral ingest all --accept-licenses   # accepts each Movebank study's license on your account
docker compose up -d martin
uv run animalcentral serve                   # http://localhost:8000
uv run animalcentral report                  # counts, skips and mapping errors per source
```

The database init scripts (PostGIS setup and the `animalcentral_test` database) run only when the `pgdata` volume is first created. If `animalcentral_test` is missing, recreate the volume with `docker compose down -v` and then `docker compose up -d db`. **This wipes all local data** in the database.

Put your Movebank login in `.env`. With the login blank, Movebank fails clearly and the other sources still run.

## Import your own tags

A team describes its project in one TOML file: the study, and one `[[deployment]]` per tag on an animal. Then it
imports the files its vendors give it. `demo/` is a worked, synthetic example (see `demo/README.md`):

```
uv run animalcentral import demo/team.toml demo/      # files, folders or zips; prints rows / fixes / unresolved per file
```

```toml
[study]
id = "my-project"                    # becomes the study uid team:my-project
title = "Carolina loggerheads"
contact = "Field lead <lead@example.org>"
license = "CC-BY-4.0"
redistributable = true               # include it in the CSV export (the default)

[[deployment]]
tag = "235617"                       # WC Ptt (or DeployID), Lotek Device ID, Argos platform id, Kinéis deviceRef
vendor = "wildlife_computers"        # wildlife_computers | lotek | argos | kineis
animal = "LH-01"
species = "Caretta caretta"
deploy_on = 2024-06-01T14:00:00Z
deploy_off = 2024-11-30T00:00:00Z    # optional
```

- **Formats:** Wildlife Computers portal `*-Locations.csv` (or the portal zip), the Lotek Web Service CSV, ArgosWS
  `getCsv` and DIAG text, and a saved Kinéis `/retrieve-bulk` JSON response. The vendor is detected from the headers;
  pass `--vendor` when it cannot be. Details and sources: `docs/vendor-formats.md`.
- **Your tags are private:** their study has access "Your tags (private)", they draw in magenta under the "Your tags"
  source, and they stay on the machine that imported them (there is no login; see the phase 2 design, §9).
- **Fixes outside every deployment** are kept and listed as mapping errors (`animalcentral report`). Add or widen a
  deployment and run the import again, with or without the files: stored fixes are matched against the edited team
  file. Importing the same file twice changes nothing.
- The import maps the team's data and runs QC on the team's fixes only (`animalcentral qc --source team`), so it
  does not rescan the public data. Cross-source duplicates are found by the full `animalcentral qc`.

## Live feeds

`watch` pulls a team's tags from the vendors' own APIs on a schedule, so new fixes reach the map without
downloading files. Name the environment variables that hold each vendor's credentials in the team file (never the
credentials themselves):

```toml
[feeds.wildlife_computers]           # Data Portal API keys
access_key_env = "WC_ACCESS_KEY"
secret_key_env = "WC_SECRET_KEY"

[feeds.lotek]                        # Lotek Web Service login
username_env = "LOTEK_USER"
password_env = "LOTEK_PASSWORD"

[feeds.argos]                        # ArgosWS login; program is optional (else one call per platform)
username_env = "ARGOS_USER"
password_env = "ARGOS_PASSWORD"
program = 1234

[feeds.kineis]                       # Kinéis (CLS) telemetry API login
username_env = "KINEIS_USER"
password_env = "KINEIS_PASSWORD"
```

```
uv run --env-file .env animalcentral watch teams/my-project.toml            # every 15 min; Ctrl-C stops after the cycle
uv run --env-file .env animalcentral watch teams/my-project.toml --once     # one cycle; exit status 1 if a feed failed
uv run animalcentral watch demo/team.toml --replay demo/ --once            # the demo files as if pulled: no accounts
```

- **Each cycle** pulls every feed since its cursor and imports what came the same way as `import` (same keys, so a
  fix pulled twice, or imported from a file and pulled, is stored once), then maps the team's data, runs its QC and
  evaluates its alert rules, sending what changed (see Alerts). The map tiles are refreshed only after new fixes
  arrive, at most every `--tiles-every` (default 60m).
- **A failing feed** (a refused login, a vendor outage) is reported and skipped; the others still run, and its
  cursor stays put, so the next cycle asks again. Within a feed, one failing device, platform or deployment does not
  stop the rest: they are imported and the run lists what failed. Every feed is a run in `animalcentral report`
  (`feed:<vendor>`); warnings (an Argos pull cut to 20 days, a fix dated in the future) are logged at WARNING.
- **A database restart** is reported in one line and the cycle counts as failed; the next cycle connects again.
- **Secrets** are read from the environment only, and are masked in every error message and run record.
- **Unverified:** no client has been run against a live vendor account yet. Each follows the vendor's documentation
  and open-source clients (`docs/vendor-formats.md`, "What our client sends"). ArgosWS keeps only 20 days of data;
  older Argos data needs a file import.

## Alerts

`[[alert]]` rules in the team file watch your tags. `demo/team.toml` has one of each (see `demo/README.md`):

```toml
[[alert]]
id = "wind-area"                     # optional; names the rule's alerts (default: kind and place, e.g. geofence-1)
kind = "geofence"                    # opens at the first fix inside the area, closes at the first fix outside
area = "areas/wind-area.geojson"     # a GeoJSON file next to the team file, or WKT: "POLYGON((lon lat, ...))"
area_name = "Kitty Hawk WEA"
on = "enter"                         # or "exit": the mirror image
species = ["Caretta caretta"]        # optional: only these species, or animals = ["LH-01"]; default: every tag
severity = "warning"                 # info | warning (default) | critical

[[alert]]
kind = "silence"                     # no fix for more than `hours`; closes at the next fix
hours = 48

[[alert]]
kind = "stationary"                  # 3+ fixes over at least `hours`, all within radius_m of the first one
radius_m = 200
hours = 72
severity = "critical"

[notify]
webhook_url = "https://hooks.example.org/..."  # or webhook_url_env = "ALERT_WEBHOOK" to keep the URL out of the file
map_url = "http://localhost:8000/"             # the map link in each notification (this is the default)
```

```
uv run animalcentral alerts teams/my-project.toml             # print what opened or closed, and what is open
uv run animalcentral alerts teams/my-project.toml --rebuild   # drop the team's alerts and recompute them
uv run animalcentral alerts teams/my-project.toml --notify    # the same, and send what changed
```

- **Episodes.** An alert opens and may close. Each is computed from the deployment's own fixes inside its window,
  so recomputing gives the same alerts, and alerts whose data or rule changed are replaced. Geofence and stationary
  rules ignore QC-flagged fixes. Silence counts them: a class B fix is a poor position, but it shows the tag
  transmits. A tag that never reported is silent from its `deploy_on`. A fix on the edge of an area is inside. An
  alert still open when its deployment ends is closed then.
- **Notifications** go out only from live runs: every `watch` cycle (an `alerts` step after QC) and
  `alerts --notify`. Other runs record what they find as dealt with, and a rule's first evaluation (a new rule, or
  one whose settings changed) is silent, so a team's history never fires. A plain `alerts` while `watch` runs
  therefore takes the changes it finds away from `watch`.
- **The webhook** gets one JSON POST per opening or closing: `transition`, `kind`, `rule`, `severity`, `animal`,
  `species`, `tag`, `vendor`, `opened_at`, `closed_at`, `position` (the fix that opened it), `message` and `url`
  (`<map_url>#alert=<id>`, which opens the alert on the map). `id` is unique per transition, so a receiver can drop
  a repeat. A failed POST leaves the transition and those after it for the next cycle, sent in order. The cycle's
  `alerts` step fails (exit status 1 with `--once`). Errors name the webhook's host only.
- **The map** draws open alerts as rings (red critical, amber warning) and the 20 most recently closed ones faintly,
  outlines geofence areas with dashes, and lists alerts in the panel. Click one to fly to it.

## What is loaded (2026-11-12)

The first live run (2026-11-11) took about 35 minutes. The 8 big Movebank studies it skipped were fetched month by month on 2026-11-12, which took about 50 minutes plus 40 minutes of mapping and QC. Both runs had 0 mapping errors. Details and evidence are in `docs/spike-notes.md`.

| Source | Catalog | Events in the US Atlantic pilot box |
|---|---|---|
| Movebank | 8,867 studies (1,012 downloadable) | 16.7M fixes from 63 studies |
| OTN via OBIS | 125 datasets | 2.01M acoustic detections and releases |
| ATN | 404 datasets | 23.8k state-space-model positions |

![Osprey tracks along the Atlantic flyway (species filter, zoom 6)](docs/img/dod-filter-osprey.png)

## Known limits

- **ATN's Atlantic coverage** through ERDDAP is essentially one product: Stanford/TOPP tracklines, 2002–2018, which are smoothed state-space-model output rather than raw fixes.
- **Movebank studies are chosen by their main location only.** A study based elsewhere whose animals visit the box is not fetched.
- **The event pass only fetches studies you have download access to.** Studies over 250k deployed locations (`--window-over`) are fetched one calendar month at a time, from their first to their last deployed fix, so stray fixes outside that range are missed. Studies over 10M locations (`--max-locations`) are skipped; none in the pilot box are that big. A month is fetched again on every run until it ended 30 days before the study's last fix.
- **The speed filter is naive.** It uses one threshold per species, and it also flags the good fix that follows a bad one.
- **Some Movebank fixes stay unnamed.** That is 1.01M fixes, and the species filter can't match them. 593k come from studies that list several species (mostly Delmarva Wintering Waterfowl, 494k, and Egrets & Herons, 94k).
- **Light-level geolocator fixes are not drawn as tracks.** They are only accurate to about 150 km, but they are in the export.
- **Zoomed out, the map shows density rather than tracks.** 16.7M fixes drawn as lines paint the coast solid, so below zoom 9 a heatmap of fix counts (1.2–78 km cells, filtered like the tracks) stands in and tracks fade in from zoom 9 to 10.5. Untick "Show density when zoomed out" to see tracks at every zoom. Dense hubs (a colony, a ground station) still overdraw at zoom 10+.
- **Species names are matched exactly; there is no taxonomy yet.** Genus or family names from owners (`Falco`, `Setophaga`, `Didelphidae`) are separate entries and don't match their species. Map matching is case-sensitive; the export is not.
- **About 421k of the unnamed fixes come from 5 studies that declare no taxa**, even where the title names the animal (e.g. "Surf Scoter (Diving Bird Study)").
- **The CSV export stops at 500k rows by default** (`limit`, up to 2M) and then ends with a `# TRUNCATED: ...` line. Narrow the view, or read it with `comment="#"` in pandas. "Download CSV for this view" includes QC-flagged fixes the map hides.
- Movebank `visible` / `manually_marked_outlier` attributes are not read yet, so owner-marked outliers are included.
- **Licenses:** CC_BY_NC studies are non-commercial only. CUSTOM-license studies are left out of the export unless you ask for `include_restricted=true`.
