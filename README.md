# animalcentral

One catalog and map for animal tracking data across Movebank, the Animal Telemetry Network (ATN) and the Ocean Tracking Network (OTN, via OBIS), and for your own tags alongside them.

Design: `docs/plans/2026-11-10-animalcentral-design.md`.

## See it

A 2½-minute captioned walkthrough with the synthetic demo team: [docs/media/animalcentral-demo.mp4](docs/media/animalcentral-demo.mp4).

| One map across Movebank, ATN, OTN and your tags | Alerts on your tags | An animal's page, with a replay of its track |
|---|---|---|
| ![The map zooming into the North Carolina coast](docs/img/demo-map.gif) | ![A geofence alert: a turtle in the Kitty Hawk wind energy area](docs/img/demo-alerts.gif) | ![An osprey's page: battery chart, and its migration replayed](docs/img/demo-replay.gif) |

## What it solves

- **"Who has tracked this species here before?"** Public tracking data sits in three catalogs with three search
  tools. animalcentral loads them into one map: 8,867 Movebank studies, 404 ATN datasets and 125 OTN datasets, with
  16.7M Movebank fixes in the US Atlantic pilot region. Filter by species, source, study and year. Zoomed out, a
  heatmap shows where tracking has happened. "Download CSV for this view" exports exactly what you are looking at,
  with each row's licence and citation; studies with custom licence terms are left out unless you ask for them.
  (Run it, What is loaded.)
- **Your own tags are spread across five vendor portals.** Wildlife Computers, Lotek, Argos (CLS), Kinéis and
  Vectronic each have their own portal and file format. One team file lists your deployments, and `import` reads
  every vendor's files into one study. Each fix is matched to the animal its tag was on at that time; a fix outside
  every deployment is kept and reported, not lost. Importing a file twice changes nothing. Your tags stay private on
  your machine and draw in magenta over the public data. (Import your own tags.)
- **Downloading new fixes by hand.** `watch` pulls each vendor's API on a schedule (every 15 minutes by default)
  through the same path as a file import, so new fixes reach the map on their own. (Live feeds. The vendor clients
  follow each vendor's documentation but haven't yet been run against a live account.)
- **Bad positions mixed in with good ones.** Argos positions can be kilometres off. QC flags three kinds of suspect
  fix without deleting anything:
  - Argos classes B and Z;
  - fixes that imply an impossible speed for the species;
  - near-identical fixes of the same species from two sources (the same animal in both catalogs).

  The map hides flagged fixes, and the export keeps them, with the flag on each row.
- **Problems noticed weeks late.** Alert rules watch your tags and say so as soon as the data shows it:
  - **silence:** a tag stops reporting (battery, failure, or an animal that died out of view);
  - **geofence:** an animal enters or leaves an area, such as a wind energy lease, shipping lane, fisheries closure or
    protected area;
  - **stationary:** an animal stays within a small radius for days (possible mortality or a shed tag);
  - **battery:** a collar's battery is running down (Lotek and Vectronic, which report a voltage), so you can act
    while it still reports;
  - **cluster:** GPS fixes gather at one place, even for under an hour or across trips away and back: the kills, dens,
    beds and carcasses a field crew visits;
  - **fire:** an animal is near a fire a satellite has detected, or under a smoke plume;
  - **heat:** the air temperature where an animal is stays above a threshold for hours.

  Each alert is a ring on the map and a JSON POST to your webhook. (Alerts.)
- **Not knowing what conditions the animals are in.** `watch` also fetches the fires NASA's satellites detect around
  your animals (FIRMS) and the smoke plumes NOAA maps over North America (HMS). Both are drawn on the map, and the
  `fire` rule alerts on them while the fire is burning. It also looks up the air temperature at each fix
  (Open-Meteo), for the `heat` rule: a moose above the temperature at which it starts to suffer heat stress. (Fire,
  smoke and temperature.)
- **Day-to-day operations.** `push thingsboard` turns each deployment into a ThingsBoard device, each fix into
  telemetry and each open alert into an alarm. The Wildlife Monitoring & Tracking Center dashboard shows:
  - which tags reported in the last 48 hours;
  - the lowest collar battery;
  - marine and land & avian views;
  - a page per animal with a trajectory replay.

  ThingsBoard adds what animalcentral doesn't build: acknowledging and assigning alarms, alarm history, and
  notification rules (email, SMS, Slack) that you set up in ThingsBoard without code. (ThingsBoard.)
- **Running it yourself.** Everything runs in Docker on one machine, animalcentral itself included, restarting
  after a reboot. The same stack runs on a 64-bit Raspberry Pi for an always-on setup at home. (Running it in Docker,
  Running it on a Raspberry Pi.)

**An example.** A loggerhead's tag reports a fix inside the Kitty Hawk wind energy area. The next `watch` cycle:
1. imports the fix and runs QC on it;
2. opens a geofence alert and POSTs it to your webhook, with a link that opens it on the map;
3. raises a "Turtle in the Kitty Hawk wind energy area" alarm on the turtle's ThingsBoard device.

When a later fix is outside the area, the alert closes and the alarm is cleared. The demo team (`demo/`) shows this,
plus a silent tag, a turtle that stopped moving and a fading osprey collar, all without a vendor account.

## Run it

```
cp .env.example .env    # then add your Movebank login
docker compose up -d db
uv sync
uv run animalcentral init-db                 # also rebuilds the tile views (~50 s at 18.7M events; tiles pause meanwhile)
uv run --env-file .env animalcentral ingest all --accept-licenses   # accepts each Movebank study's license on your account
docker compose up -d martin
uv run animalcentral serve                   # http://localhost:8090 (--port to change it)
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
tag = "235617"                       # WC Ptt (or DeployID), Lotek Device ID, Argos platform id, Kinéis deviceRef,
                                     # Vectronic CollarID
vendor = "wildlife_computers"        # wildlife_computers | lotek | argos | kineis | vectronic
animal = "LH-01"
species = "Caretta caretta"
deploy_on = 2024-06-01T14:00:00Z
deploy_off = 2024-11-30T00:00:00Z    # optional
```

- **Formats:** Wildlife Computers portal `*-Locations.csv` (or the portal zip), the Lotek Web Service CSV, ArgosWS
  `getCsv` and DIAG text, a saved Kinéis `/retrieve-bulk` JSON response, and the Vectronic GPS Plus X position CSV
  (exported with its header). The vendor is detected from the headers; pass `--vendor` when it cannot be. Lotek and
  Vectronic files carry dates in the exporting computer's format: when no day above 12 shows whether the day or the
  month comes first, pass `--date-order dmy` or `mdy`. Details and sources: `docs/vendor-formats.md`.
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

[feeds.vectronic]                    # Vectronic: a folder of the collars' .keyx key files (or one file)
keys_env = "VECTRONIC_KEYS"
```

Vectronic has no login: each collar has its own key, in the `Collar<ID>_Registration.keyx` file that came with it.
Put the files in one folder and set `VECTRONIC_KEYS` to its path. In Docker, put them in `teams/keys/` and set
`VECTRONIC_KEYS=/teams/keys`, since `teams/` is mounted at `/teams`.

```
uv run --env-file .env animalcentral watch teams/my-project.toml            # every 15 min; Ctrl-C stops after the cycle
uv run --env-file .env animalcentral watch teams/my-project.toml --once     # one cycle; exit status 1 if a feed failed
uv run animalcentral watch demo/team.toml --replay demo/ --once            # the demo files as if pulled: no accounts
```

- **Each cycle** pulls every feed since its cursor and imports what came the same way as `import` (same keys, so a
  fix pulled twice, or imported from a file and pulled, is stored once), then maps the team's data, runs its QC and
  evaluates its alert rules, sending what changed (see Alerts), then pushes to ThingsBoard when the team file has a
  `[thingsboard]` table. The map tiles are refreshed only after new fixes arrive, at most every `--tiles-every`
  (default 60m).
- **A failing feed** (a refused login, a vendor outage) is reported and skipped; the others still run, and its
  cursor stays put, so the next cycle asks again. Within a feed, one failing device, platform or deployment does not
  stop the rest: they are imported and the run lists what failed. Every feed is a run in `animalcentral report`
  (`feed:<vendor>`); warnings (an Argos pull cut to 20 days, a fix dated in the future) are logged at WARNING.
- **A database restart** is reported in one line and the cycle counts as failed; the next cycle connects again.
- **Secrets** are read from the environment only, and are masked in every error message and run record.
- **Unverified:** no client has been run against a team's live vendor account yet. Each follows the vendor's
  documentation and open-source clients (`docs/vendor-formats.md`, "What our client sends"); the Vectronic client
  has also been run against Vectronic's public demo collar. ArgosWS keeps only 20 days of data;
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

[[alert]]
kind = "battery"                     # the tag's main battery under below_v for `readings` readings in a row
below_v = 3.4
readings = 3                         # optional (the default); closes after as many good readings in a row

[[alert]]
kind = "cluster"                     # GPS fixes gathering within radius_m of a moving centre; see Clusters below
radius_m = 200
window_hours = 72                    # a return within this long is another visit; closes this long after the last
min_fixes = 2                        # optional (the default)
min_hours = 1                        # optional: time on site before it counts (default: none)
severity = "info"

[[alert]]
kind = "fire"                        # near a fire or under smoke; needs [environment.fire] and/or [environment.smoke]
distance_km = 10                     # a fire detected within this distance of a fix, and/or
smoke = "medium"                     # the fix under a plume at least this dense: light | medium | heavy
hours = 24                           # optional (the default): how far apart in time a fix and a fire or plume can be
min_confidence = "nominal"           # optional (the default): leave out low-confidence detections

[[alert]]
kind = "heat"                        # air temperature at the fixes above above_c; needs [environment.temperature]
above_c = 14                         # moose in summer (Renecker & Hudson 1986); -5 with winter months for winter
hours = 6                            # optional: confirmed after this long above it (default: at once)
months = [5, 6, 7, 8, 9]             # optional: only fixes in these months (UTC); default: all year

[notify]
webhook_url = "https://hooks.example.org/..."  # or webhook_url_env = "ALERT_WEBHOOK" to keep the URL out of the file
map_url = "http://localhost:8090/"             # the map link in each notification (this is the default)
```

```
uv run animalcentral alerts teams/my-project.toml             # print what opened or closed, and what is open
uv run animalcentral alerts teams/my-project.toml --rebuild   # drop the team's alerts and recompute them
uv run animalcentral alerts teams/my-project.toml --notify    # the same, and send what changed
```

- **Episodes.** An alert opens and may close. Each is computed from the deployment's own fixes inside its window,
  so recomputing gives the same alerts, and alerts whose data or rule changed are replaced. Geofence, stationary and
  cluster rules ignore QC-flagged fixes. Silence counts them: a class B fix is a poor position, but it shows the tag
  transmits. A tag that never reported is silent from its `deploy_on`. A fix on the edge of an area is inside. An
  alert still open when its deployment ends is closed then.
- **Battery** reads the voltage that comes with each fix: today that is Lotek's `Main [V]` (files and the Web
  Service), so the rule never opens for other vendors' tags. Wildlife Computers' `-Status.csv` files and Argos sensor
  data may carry voltages too; neither is read yet. Several readings in a row are needed because one reading can dip
  in the cold. Files imported before this rule existed carry no voltage: import them again.
- **Clusters** follow GPSeqClus (Clapp et al. 2021,
  [doi:10.1111/2041-210X.13572](https://doi.org/10.1111/2041-210X.13572)), so its settings carry over. In time order,
  a fix joins the nearest cluster whose centre is within `radius_m` and whose last fix is at most `window_hours` old,
  else it starts one; the centre moves with each fix. Time on site adds
  up the intervals between consecutive fixes in the cluster, so time away is not counted; a return is another visit.
  (Fire and heat rules are described under Fire, smoke and temperature.)
  An alert opens at the cluster's first fix once it has `min_fixes` fixes and `min_hours` on site; its position is
  the centre, and its details give fixes, visits and hours. GPS fixes only: Argos error is larger than any useful
  radius. One fix every few hours makes `min_fixes = 2` a long stay; one every 20 minutes, a short one. A place the
  animal only passes through twice is a cluster with no time on site, as in GPSeqClus; `min_hours` leaves those out.
- **Notifications** go out only from live runs: every `watch` cycle (an `alerts` step after QC) and
  `alerts --notify`. Other runs record what they find as dealt with, and a rule's first evaluation (a new rule, or
  one whose settings changed) is silent, so a team's history never fires. A plain `alerts` while `watch` runs
  therefore takes the changes it finds away from `watch`.
- **The webhook** gets one JSON POST per opening or closing: `transition`, `kind`, `rule`, `severity`, `animal`,
  `species`, `tag`, `vendor`, `opened_at`, `closed_at`, `position` (the fix that opened it; for a cluster, its
  centre), `message` and `url`
  (`<map_url>#alert=<id>`, which opens the alert on the map). `id` is unique per transition, so a receiver can drop
  a repeat. A failed POST leaves the transition and those after it for the next cycle, sent in order. The cycle's
  `alerts` step fails (exit status 1 with `--once`). Errors name the webhook's host only.
- **The map** draws open alerts as rings (red critical, amber warning) and the 20 most recently closed ones faintly,
  outlines geofence areas with dashes, and lists alerts in the panel. Click one to fly to it.

## Fire, smoke and temperature

`[environment.*]` tables in the team file fetch environmental data around your animals (issue #22):

```toml
[environment.fire]                   # NASA FIRMS active fire detections, worldwide
map_key_env = "FIRMS_MAP_KEY"        # a free key, by email: https://firms.modaps.eosdis.nasa.gov/api/map_key/
satellites = ["VIIRS_NOAA20", "VIIRS_NOAA21"]  # optional (the default); also VIIRS_SNPP, MODIS
margin_km = 50                       # optional (the default): how far around the animals to fetch fires

[environment.smoke]                  # NOAA HMS smoke plumes, North America; no key, no settings

[environment.temperature]            # Open-Meteo air temperature at each fix, worldwide; no key, no settings
```

```
uv run --env-file .env animalcentral environment teams/my-project.toml        # what each watch cycle does
uv run --env-file .env animalcentral environment teams/my-project.toml --start 2024-06-01 --end 2024-09-30  # history
```

- **Fires** come from [FIRMS](https://firms.modaps.eosdis.nasa.gov/), which finds hot spots in satellite images. Each
  detection is a point with a time (the satellite pass), a confidence (low, nominal or high) and a fire radiative
  power in MW. A VIIRS hot spot is about 375 m across, a MODIS one 1 km. Detections appear within about 3 hours of a
  pass, and within minutes over the US and Canada. FIRMS is asked only about boxes around each animal's fixes,
  widened by `margin_km` (and at least the widest fire rule); boxes that overlap are merged. Suomi NPP has sent
  nothing since 2026-11-12, so the default is NOAA-20 and NOAA-21. History older than FIRMS's near-real-time data
  comes from its standard-processing archive.
- **Smoke** comes from NOAA's [Hazard Mapping System](https://www.ospo.noaa.gov/products/land/hms.html): analysts
  draw plumes on GOES satellite images several times a day, graded light, medium or heavy, with the time span of the
  images. A plume is smoke anywhere in the air seen from above, not a ground-level reading. A day's file is fetched
  only when it has changed.
- **Temperature** comes from [Open-Meteo](https://open-meteo.com/en/docs/historical-weather-api)'s historical
  weather API: hourly 2 m air temperature from reanalysis back to 1940, completed with forecast models for the last
  few days. Each unflagged fix without one is looked up once (by 0.1° cell, between the hours either side of it) and
  stored with the fix; a fix a re-import moves is looked up again. It is the model's temperature for a cell 9 to 25
  km across, not what the animal felt in shade or water. Open-Meteo is free for non-commercial use, about 10,000
  calls a day. The animal page shows it in the fix history (°C).
- **Each `watch` cycle** fetches today and yesterday (and the days since the last cycle, up to 10, after a pause;
  temperatures for fixes of the last 10 days that have none), in an `environment` step before the alerts.
  `environment` without `--start` does the same; with `--start` it loads history. Either way it then evaluates the
  alert rules without notifying: what opened or closed more than 10 days ago is recorded as dealt with, so loading
  history never sends anything, and anything more recent is left for `watch` (or `alerts --notify`) to send. A
  failed request is listed in the run and asked for again next cycle; what the other requests brought is kept. The
  FIRMS key is in the request URL, so it is masked in every error. Detections and plumes are stored once for every
  team on the machine.
- **The `fire` rule** opens at the first fix within `distance_km` of a detection at least `min_confidence`, seen no
  more than `hours` before or after the fix, or under a plume at least as dense as `smoke` drawn from images within
  `hours` of it. It closes at the next fix with neither, and ignores QC-flagged fixes. The message names the nearest
  fire, its time, satellite and power, or the plume; the details add how many detections there were and the closest
  any fix of the episode came. A fix taken before a satellite pass is matched to the fire only once that pass is
  processed, so a short `hours` can close an alert between passes and open it again; 24 h makes that rare. A fire
  or plume seen later can also move an alert's opening to an earlier fix: it stays the same alert (same link, not
  announced twice).
- **The `heat` rule** opens at the first fix above `above_c` of a run of such fixes lasting at least `hours`, and
  closes at the next fix at or below it (or in a month the rule leaves out). Fixes with no temperature yet are
  skipped. The thresholds that suit moose are commonly cited from Renecker & Hudson (1986, *Can. J. Zool.*
  64:322–327): 14 °C in summer and −5 °C in winter, so a team can keep a summer rule and a winter one, each with
  its `months`. The message gives how long and how hot.
- **The map** draws detections as orange dots (bigger for more power, faint for low confidence) and plumes as grey
  haze, darker where denser. "Fire and smoke" in the panel turns them off and chooses how recent: the last 24 hours,
  7 days (the default), 30 days or any time. Click a dot or a plume for its details. On an existing install, run
  `init-db` and then `docker compose restart martin`: Martin reads its list of layers when it starts.
- **Unverified:** without a FIRMS key, the client has not been run against the FIRMS API. Its CSV columns were checked
  against FIRMS's public files; the rest follows FIRMS's API pages (`environment/firms.py`). The HMS and Open-Meteo
  clients were run against their servers (2025-08-13 to 17: 268 plumes, and the temperature at 18 fixes).

## Your tags on the map

The panel starts with your own tags:
- **The summary:** how many tags you have, how many sent a fix in the last 48 hours, and the lowest collar battery
  (red when it is under the battery alert's threshold).
- **The list:** each tag with the age of its last fix (green under 48 hours, red after), its battery where the vendor
  reports one (Lotek), and its open alerts.

Click a tag, or "Open … page" in an alert's popup, for **the animal's page**:
- its deployment, last fix and fix count;
- a battery chart with the alert threshold as a dashed line;
- a **replay** that draws the track fix by fix, with a slider and a play button;
- the newest 200 fixes with Argos class, battery, air temperature (with `[environment.temperature]`) and QC flags.

The page has its own link (`#animal=<deployment>`), like an alert's (`#alert=<id>`). QC-flagged fixes are listed but
left out of the track and the replay, as they are on the map.

## ThingsBoard

`push thingsboard` hands a team's tags to [ThingsBoard](https://thingsboard.io) CE, an open IoT platform with
dashboards, rule chains and alarm notifications (email, SMS, Slack). Each deployment becomes a device, its fixes
become telemetry and its open alerts become alarms. `watch` pushes every cycle, after the alerts.

```toml
[thingsboard]
url = "http://localhost:8080"
api_key_env = "TB_API_KEY"           # a tenant administrator's API key (ThingsBoard 4.3 on), or instead:
# username_env = "TB_USER"           #   a tenant administrator's login
# password_env = "TB_PASSWORD"
# prune_after_days = 90              # delete devices of deployments that ended this long ago (default: never)
# device_limit = 1000                # warn at 90% of this (default 1000: CE's free non-commercial limit)
```

```
docker compose --profile thingsboard run --rm -e INSTALL_TB=true -e LOAD_DEMO=true thingsboard   # once: about 2 min
docker compose --profile thingsboard up -d thingsboard                                          # http://localhost:8080
uv run --env-file .env animalcentral push thingsboard teams/my-project.toml
```

The first time you open `http://localhost:8080`, ThingsBoard asks for its free licence key (CE 4.4 on). The setup
page links to the portal that issues it, then asks for a system administrator account. `LOAD_DEMO=true` adds the
demo tenant administrator, `tenant@thingsboard.org` / `tenant`. Sign in as a tenant administrator (not the system
administrator), create an API key for that user, and put it in `.env` as `TB_API_KEY`.

- **Devices** are named `<animal> (<tag>)`, of type `animal-tag`, labelled `<animal>, <species>`. Server attributes hold
  the study, animal, species, tag, vendor, `deploy_on`, `deploy_off` and licence. A device of that name that
  animalcentral did not make is never taken over: the deployment is skipped and the run fails, naming it. (Your own
  device for a deployment you edited, say a corrected `deploy_on`, is reused and gets the history again.)
- **Telemetry** is each fix at its own time: `latitude`, `longitude`, `sensor_type`, `loc_quality` (Argos class),
  `loc_error_m` and `qc_flags` (comma-separated; empty for a clean fix). Fixes go through the device API, so the
  device profile's rule chain sees them as it would a tag's own upload. A fix is posted once, and again only when it
  changes (new QC flags). A fix that is gone is deleted from ThingsBoard. A device made anew gets the deployment's
  whole history.
- **Alarms** mirror the open alerts: one per open alert, of type = the rule's name (plus its id when two rules
  share a name), with severity CRITICAL, WARNING or INDETERMINATE (info). An alarm is updated in place when its
  alert changes (`alerts --rebuild` does not raise it again) and cleared when the alert closes. Alarms that
  ThingsBoard's own rules raise are left alone. An alert that opens and closes between two pushes reaches the
  webhook and the log, but not ThingsBoard; an alarm you clear in ThingsBoard while its alert is open comes back.
- **The licence counts every device** ThingsBoard holds, active or not. CE 4.4 is free for non-commercial use up to
  1,000 devices, or commercial use up to 100 on one server (BUSL 1.1; earlier versions are Apache 2.0). A push warns
  at 90% of `device_limit`. Ended deployments keep their devices unless `prune_after_days` is set; their fixes stay
  in the database either way. Devices of deployments you take out of the team file are listed, never deleted.

**A ready-made dashboard.** `thingsboard/wildlife-monitoring-dashboard.json` (the Wildlife Monitoring & Tracking
Center) shows every `animal-tag` device. Import it under Dashboards, +, Import dashboard.
- **Header:** tags tracked, tags with a fix in the last 48 h, the lowest collar battery (and which collar), marine
  and land counts.
- **Central Operations:** a map of the latest positions, a table of every tag (species, vendor, Argos class, battery,
  error radius, QC flags, age of the last fix), the battery voltage chart and the alarms.
- **Marine Wildlife and Land & Avian:** the same by group. The groups are dashboard filters on the `species`
  attribute (Filters in the toolbar): add a species there when you tag a new one.
- **Animal details** (click a row or an alarm): the deployment, the latest fix, and a trajectory replay with the fix
  history.

Battery thresholds match the demo's alert rule: under 3.4 V is critical, under 3.5 V is a watch. Change both here
and in the team file's `below_v` if your collars differ. The alarm table covers a year, so an alarm still open after
months stays in view. The range buttons (7d to 1y) set the battery chart and the trajectory; the demo's tracks are
from 2024, so pick Custom to see them.

![The Wildlife Monitoring & Tracking Center with the demo team](docs/img/tb-dashboard.png)

## Running it in Docker

`uv run animalcentral ...` stops when its terminal closes. For an always-on setup, the `app` profile runs
animalcentral itself in containers next to the database: `map` (the map and API, http://localhost:8090) and `watch`
(the live-feed loop over one team file). Both restart on failure and after a reboot, as do the database and
ThingsBoard, provided Docker itself starts at boot: it does on a Pi, and on Windows Docker Desktop needs "Start Docker
Desktop when you sign in" turned on.

```
mkdir teams && cp my-project.toml teams/team.toml       # the team file, plus any GeoJSON areas it names
docker compose --profile app up -d --build              # builds the image, starts db, martin, map and watch
docker compose --profile app logs -f watch              # each cycle's feed lines and summary
docker compose run --rm map init-db                     # any other command, in the same image
docker compose --profile app --profile thingsboard up -d   # the same, with ThingsBoard
```

- **Settings,** in `.env` next to `docker-compose.yml`. Compose reads them for its own settings, and `watch` gets
  the whole file as its environment, so the vendor and ThingsBoard credentials named in the team file come from there:
  - `TEAMS_DIR` (default `./teams`): the folder mounted read-only at `/teams`;
  - `TEAM_FILE` (default `team.toml`): the team file in that folder;
  - `WATCH_EVERY` (default `15m`): the time between cycles;
  - `MAP_PORT` (default `8090`): the map's port on this machine, if 8090 is taken by another app;
  - `LISTEN_ADDRESS` (default `127.0.0.1`): see below.
- **ThingsBoard by service name.** Inside the compose network ThingsBoard is `http://thingsboard:8080`, not
  `localhost`, so `watch` is given `ANIMALCENTRAL_THINGSBOARD_URL`, which overrides the team file's `url`. Keep `url`
  as seen from your own machine for `push` runs there. If ThingsBoard runs elsewhere, set
  `ANIMALCENTRAL_THINGSBOARD_URL` in `.env` to its address.
- **Other machines on your network.** The map (8090), the tiles (3000) and ThingsBoard (8080) listen on this machine
  only. Set `LISTEN_ADDRESS=0.0.0.0` to open them to your network, for example on a Pi you browse from a laptop or
  phone. There is no login on the map or the tiles, so only do this on a network you trust. The database (5433) stays
  local either way.
- **Stopping.** `docker compose stop` gives `watch` up to 5 minutes to finish the cycle in progress (a tile refresh
  takes about 2), as Ctrl-C does.
- **Demo, without vendor accounts:** `TEAMS_DIR=./demo docker compose --profile app run --rm watch watch
  /teams/team.toml --replay /teams --once`.

## Running it on a Raspberry Pi

Every container in `docker-compose.yml` runs on arm64 (64-bit Raspberry Pi OS): Martin, ThingsBoard
(`thingsboard/tb-node`) and its Postgres as they are, and the database once `.env` on the Pi has
`POSTGIS_IMAGE=imresamu/postgis:16-3.4`, the multi-arch build of `postgis/postgis` (which is amd64 only). The test
suite passes against that image. animalcentral's own image builds from `python:3.12-slim` for arm64 as well, so
`docker compose --profile app up -d --build` on the Pi runs the whole stack (Running it in Docker); add
`LISTEN_ADDRESS=0.0.0.0` to `.env` to reach it from your other devices.

- **Memory (an estimate, not yet measured on a Pi).** The pilot database holds 18.7M fixes and its tile refresh is
  the heavy part; ThingsBoard is a JVM and wants 1 to 1.5 GB. A Pi 5 with 8 GB should run both; with 4 GB, expect to
  choose between the public catalog and ThingsBoard.
- **Disk.** Put the volumes on an SSD, not the SD card: the database is about 24 GB at pilot scale and is rewritten on
  every tile refresh.
- **Moving the data.** `docker compose exec -T db pg_dump -U animalcentral -Fc animalcentral > ac.dump` here, then
  `pg_restore` into the Pi's fresh database, which builds every index anew. Re-run `init-db` afterwards. Don't point
  the multi-arch image at a volume the default image made: it sorts text by a newer glibc, so it would need a REINDEX.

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

## Licence

The code is MIT-licensed (`LICENSE`). The data it loads is not: each Movebank study, ATN dataset and OTN dataset
keeps its owner's licence, which animalcentral records per row and carries into every export. The demo team
(`demo/`) is synthetic and free to use.
