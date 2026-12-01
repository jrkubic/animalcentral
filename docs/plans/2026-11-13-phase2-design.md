# animalcentral phase 2: teams with their own tags

Date: 2026-11-13. Status: built autonomously at Jake's request ("just go for it"). Open questions are listed in each PR
and in §9. Builds on the phase 1 design (`2026-11-10-animalcentral-design.md`, §2 "Phase 2").

## 1. Goal

A team that deploys its own tags should see them on the same map as the public Movebank, ATN and OTN data. They
should get alerts when something needs attention, and have the data flow on to their operational tools. The phase 1
design names three parts:

1. **Vendor connectors:** Wildlife Computers, Lotek, Argos/Kinéis. This is gap 2 of the design: Movebank decodes
   Argos data for only three vendors, and Wildlife Computers isn't one of them.
2. **Live feeds and alerts:** gap 3, operational use.
3. **ThingsBoard as the downstream operational layer:** one device per deployment, with canonical events pushed as
   telemetry.

## 2. Team projects

A team describes its project in one TOML file (`teams/<name>.toml`; `demo/team.toml` is the worked example):

```toml
[study]
id = "demo-carolina"                 # becomes canonical uid team:demo-carolina
title = "DEMO (synthetic): Carolina coast tags"
contact = "Field lead <lead@example.org>"
license = "private"                  # free text; shown in popups and the export
redistributable = true               # it is the team's own data, so its export includes it

[[deployment]]                       # Movebank reference-data fields, under TOML names
tag = "235617"                       # what the vendor files call it: WC Ptt/DeployID, Lotek Device ID, Argos Platform ID
vendor = "wildlife_computers"        # wildlife_computers | lotek | argos | kineis
animal = "LH-01"
species = "Caretta caretta"
deploy_on = 2024-06-01T14:00:00Z
deploy_off = 2024-11-30T00:00:00Z    # optional; open-ended if left out

[[alert]]                            # see §5
kind = "geofence"
...

[feeds.wildlife_computers]           # optional, for watch (§4); secrets come from the environment
access_key_env = "WC_ACCESS_KEY"
secret_key_env = "WC_SECRET_KEY"
```

Team studies get `access = 'private'`, a new value alongside `public_download` and `metadata_only`. Their events use
source `team`, and the vendor is kept on `canonical.tag.manufacturer` and in `raw_ref`. A single source keeps the
mapping, QC, tiles and filters simple: one "Your tags" checkbox and one colour.

## 3. Vendor formats (`src/animalcentral/vendors/`)

Each parser turns a vendor file or API response into normalised rows: tag, ts (UTC), lon, lat, sensor, Argos class,
error radius and ellipse, and vendor extras. It is driven by header names, never column positions, because the
vendors add and rename columns over the years.

| Vendor | Files | API (for watch) |
|---|---|---|
| Wildlife Computers | Portal `*-Locations.csv` (Argos, FastGPS and User rows), alone or inside the portal's per-deployment zip | Data Portal API: `POST https://my.wildlifecomputers.com/services/`, HMAC-SHA256 of the body (`X-Access`, `X-Hash`); `get_deployments`, `download_deployment` (zip) |
| Lotek | Web Service CSV export (`Date & Time [GMT]`, `Fix Status`, `DOP`), plus the older GMT/LMT layout | Web Service API: login at `/API/user/login` (OAuth2 password grant), then `gps?deviceId=&from=&to=` (JSON) |
| Argos (CLS) | ArgosWS `getCsv` CSV (`;`-separated, quoted, ISO dates) and the DIAG text format | ArgosWS SOAP `getCsv` (`https://ws-argos.cls.fr/argosDws/services/DixService`; 20-day window) |
| Kinéis | n/a (the portal CSV is unverified) | Kinéis telemetry API: OIDC password token, `POST /retrieve-bulk` (messages with `dopplerLoc*` / `gpsLoc*`) |

The sources for every column and endpoint are in `docs/vendor-formats.md`. All fixtures are synthetic, written to
those formats; no third-party files are copied into the repo.

**Import.** `animalcentral import <team.toml> [files...]` reads the team file and writes the study and deployments
as raw records. It parses each file (or every file in a folder or zip), resolves each row to the deployment whose
tag and time window match, and stores the row with that resolution in `raw.record` (source `team`). A row with no
matching deployment is still stored, then quarantined at map time ("tag X has no deployment at ts"). It shows up in
`report` rather than vanishing. Row keys are a hash of vendor, tag, timestamp, position and fix type, so
re-importing the same file changes nothing.

## 4. Live feeds: `animalcentral watch`

`watch <team.toml> [--every 15m] [--once]` runs a loop of these steps:

1. **Pull.** For each configured feed, fetch everything since that feed's cursor (`ops.cursor`).
2. **Import.** Store what was pulled, through the same path as the file import.
3. **Map.** Map the `team` source only. This is incremental by nature: the team source is small.
4. **QC.** Run it scoped to `team` events (low Argos class and speed), so a cycle never rescans the 18.7M public
   fixes.
5. **Alerts.** Evaluate the rules (§5).
6. **Sinks.** Push new events and alert changes (§6).
7. **Tiles.** Refresh the tile matviews only when new events arrived, and at most every `--tiles-every`
   (default 60 min). A full refresh takes about 2 min at pilot scale.

Each step is recorded in `ops.ingest_run`. A failing feed is logged and skipped; the rest of the cycle still runs.

## 5. Alerts

Rules live in the team file. Each alert is a row in `ops.alert`: rule, deployment, status (open / closed),
opened_at, closed_at, the triggering fix, and a message. There is at most one open alert per rule and deployment.

| Kind | Opens when | Closes when | Why teams care |
|---|---|---|---|
| `silence` | no fix for `hours` while deployed | a fix arrives | tag failure, battery, animal died out of view |
| `geofence` (`on = "enter"` or `"exit"`) | a fix enters (or leaves) a polygon (`area` = WKT or a GeoJSON file) | the animal is back outside (or inside) | wind-lease areas, shipping lanes, protected areas, fisheries closures |
| `stationary` | every fix in the last `hours` is within `radius_m` | a fix outside the radius | possible mortality or a dropped tag |
| `battery` (added 2026-12-01) | `readings` voltages in a row under `below_v` | as many readings at or above it | a tag about to go dark: recover or replace it while it still reports |

Rules run over deployed fixes only, with QC-flagged fixes ignored. They can be replayed: `alerts --rebuild` drops a
team's alerts and walks its history, which is how the demo's alerts are made.

The page reads alerts from `GET /api/alerts`. It shows open alerts as markers and lists them in the panel.

## 6. Sinks

- **Webhook:** each alert opening or closing is POSTed as JSON to `webhook_url` (team file).
- **ThingsBoard** (`animalcentral push thingsboard <team.toml>`, and from `watch`):
  - **Devices:** one device per deployment, named `<animal> (<tag>)`, of type `animal-tag`. Server attributes
    hold species, study, vendor, deploy_on/off and license.
  - **Telemetry:** each canonical event is posted to `POST /api/v1/{token}/telemetry` as
    `{ts, values: {latitude, longitude, loc_quality, sensor_type, qc_flags}}`.
  - **Cursors:** a cursor per device means each event is pushed once.
  - **Alerts:** each alert becomes a ThingsBoard alarm on its device (type = rule name), and is cleared when it
    closes.
  - **Local stack:** a `thingsboard` Docker Compose profile (ThingsBoard CE with Postgres) runs it locally.

  As built (2026-12-01, `animalcentral.thingsboard`), against ThingsBoard CE 4.4.1. Three changes from the plan
  above:
  - **Not a cursor but a record of each fix as posted** (`ops.sink_event`, with a digest). A time cursor would miss
    late Argos fixes and QC flags that change after a push. The record also lets a removed fix be deleted, and a
    device made anew (a reset ThingsBoard) gets its whole history.
  - **Alarms mirror the open alerts instead of the notifier transitions.** Each push makes a device's active alarms
    match its open alerts. A team that adds ThingsBoard later sees what is open now, and a ThingsBoard outage never
    holds up the webhook. The cost: an alert that opens and closes between two pushes never becomes an alarm. Two
    rules with one name get "<name> (<id>)" as alarm type, since ThingsBoard merges a device's active alarms of one
    type.
  - **Pruning and a device count.** CE 4.4 is under BUSL 1.1. It is free for non-commercial use up to 1,000 devices,
    and for commercial use up to 100 on one server. Every device ThingsBoard holds counts, so a push warns at 90% of
    `device_limit`. `prune_after_days` deletes the devices of long-ended deployments. Devices of deployments taken
    out of the team file are never deleted, only listed.

  Live run (2026-12-01, local CE 4.4.1): the demo team pushed as 7 devices and all 3,754 fixes in 6 s, a second
  push changed nothing, and its open alert was raised, cleared and raised again as the alerts changed.

## 7. Map and API

- **Sources:** a "Your tags" source checkbox and colour (`team`, magenta).
- **Access:** private studies appear under the access filter as "Your tags (private)".
- **Popups:** team tracks show the vendor, the tag and the deployment window.
- **Alerts:** a panel list and markers.
- **Export:** the team's own data is included (`redistributable = true` unless the team says otherwise).

## 8. Testing

- **Parsers:** unit tests per format, on synthetic fixtures that follow the documented headers. Each test also
  covers a quirk: Title Case ellipse columns, FastGPS fractional seconds, DIAG `?` placeholders, 0–360 longitudes,
  and Kinéis message ids above 2^53.
- **API clients:** pytest-httpx recordings shaped after the documented requests and responses, with no live calls.
  The WC HMAC is checked against a known-answer vector.
- **Import:** idempotent (re-importing the same file changes nothing), correct deployment resolution, rows outside
  any deployment quarantined.
- **Alerts:** small hand-built tracks for each rule, covering open, close and no duplicate opens. `--rebuild` is
  deterministic.
- **ThingsBoard:** pytest-httpx for the protocol, plus one live run against the local container for the PR
  screenshots.
- **Demo:** `scripts/make_demo.py` writes synthetic vendor files and a team file. Importing them gives a known set
  of alerts.

## 9. Open questions (also in the PRs)

1. **Vendor accounts.** No live vendor API was called. The WC, Lotek, ArgosWS and Kinéis clients follow the docs and
   open-source clients. Does the team, or a partner, have accounts for a live test?
2. **Private data and auth.** Private data is only as private as the machine it runs on. Phase 1 ruled out
   authentication on our own API. Is a hosted, multi-team version on the roadmap? That needs auth and per-team row
   filtering.
3. **ThingsBoard edition and hosting.** Is it CE self-hosted, ThingsBoard Cloud, or PE? Devices and alarms work the
   same on all three; the dashboards differ. *Answered 2026-12-01:* CE self-hosted, latest (4.4), for a personal,
   non-commercial project, which makes the limit 1,000 devices. PE and Cloud's free tiers stop at 100 and 5 devices.
4. **Alert delivery.** Webhook only, or also email or SMS? ThingsBoard can send those from its rule chain.
   *Answered 2026-12-01:* the webhook is enough. Email, SMS and Slack are left to ThingsBoard's notification rules,
   or a follow-up if someone asks; this is a personal tool. More rule kinds: low battery added (Lotek voltages);
   unusual movement (#7) and returned to land (#8) filed as follow-ups.
