# Demo team (synthetic)

Everything here is made up: the animals, the tags, the positions and the people. `scripts/make_demo.py` writes it
from a fixed random seed, so it is the same on every run. Use it to try the import, the map, the live-feed loop and
the alerts without a vendor account:

```
uv run animalcentral import demo/team.toml demo/
uv run animalcentral alerts demo/team.toml --rebuild              # the alerts in the demo's history (see Alerts)
uv run animalcentral watch demo/team.toml --replay demo/ --once   # the files as if pulled by the vendor feeds
```

The files follow the vendor layouts in `docs/vendor-formats.md` (one file per vendor), and the import resolves every
fix to a deployment in `team.toml` (0 unresolved). Speeds are realistic for each species, so the speed rule flags
nothing in normal movement; Argos classes B and Z are flagged `low_argos_class`, as they would be in real data.

| File | Format | Rows |
|---|---|---|
| `turtles-1-Locations.csv` | Wildlife Computers portal Locations.csv (solver run 1: Argos + FastGPS) | 1,495 |
| `ospreys-lotek.csv` | Lotek Web Service CSV | 1,828 |
| `shark-argos-getcsv.csv` | ArgosWS getCsv (`;`, quoted) | 671 |
| `seal-kineis-bulk.json` | Kinéis retrieve-bulk response | 338 |

Rows are data rows: Locations rows (including one `User` row per tag, which is not a fix), Lotek fixes, ArgosWS
messages (a pass repeats its location on every message) and Kinéis messages.

## Loggerhead turtles (*Caretta caretta*), Wildlife Computers SPOT tags, June-October 2024

Mostly Argos locations with a realistic class mix, plus a few FastGPS fixes, off North Carolina. Each turtle carries
one of the scenarios the demo's alert rules catch (see Alerts):

- **LH-01** (Ptt 235617): Forages off Cape Hatteras, then moves north and spends about a week (12-18 August) inside the approximate Kitty Hawk wind energy area before leaving to the east and heading back south.
- **LH-02** (Ptt 235618): Ranges from Cape Lookout towards Cape Hatteras. Its tag goes silent on 14 September: no transmissions after 06:40 UTC, while the deployment runs to 30 November.
- **LH-03** (Ptt 235619): Stays within about 200 m of one spot off Oregon Inlet for 7 days (20-27 August), the pattern of a possible mortality or a shed tag. Only FastGPS fixes and Argos class B/Z fixes (which QC flags) come in during those days. Then it moves again and heads south.

LH-01 and LH-03 come off on 1 November, just after their last transmissions; LH-02's deployment runs to 30 November.

Approximate Kitty Hawk wind energy area used for LH-01, also in `kitty-hawk-wea-approx.geojson` (**approximate, hand-drawn for the
demo, not the official lease boundary**):

```
POLYGON((-75.34 36.2,-75.1 36.17,-75.07 36.4,-75.31 36.43,-75.34 36.2))
```

## Alerts

`team.toml` has four `[[alert]]` rules: three for the turtles and one for the ospreys' collar batteries.
`animalcentral alerts demo/team.toml --rebuild` finds exactly these episodes (`tests/test_demo.py` checks the set),
and the map shows them in its Alerts panel:

| Animal | Rule | Opens | Closes |
|---|---|---|---|
| LH-01 | `kitty-hawk-wea`: geofence, enter (warning) | 12 Aug 2024, first fix inside | 18 Aug, first fix outside |
| LH-02 | `turtle-silence`: 48 h (warning) | 16 Sep, 48 h after the last fix (14 Sep) | 30 Nov, deployment ends |
| LH-03 | `turtle-stationary`: 200 m, 72 h (critical) | 20 Aug, first fix of the still spell | 27 Aug, moved 200+ m |
| OS-02 | `osprey-battery`: under 3.4 V, 3 readings (warning) | 5 Oct, first of 3 low readings in a row | still open |

Nothing else fires. The shark's and the seal's tags report too rarely for a 48 h silence rule, and the shark swims
through the wind energy area, so those rules are restricted to `species = ["Caretta caretta"]`. The battery rule reads
the Lotek collars' `Main [V]` column: OS-01's stays between 3.48 and 3.56 V. The silence rule counts
the turtles' QC-flagged class B and Z fixes (a poor position still shows that the tag transmits); the geofence and
stationary rules ignore them. `[notify]` has a commented-out `webhook_url`: set it to receive each alert opening and
closing as JSON from `watch` or `alerts --notify`. The commented-out `[thingsboard]` table pushes the seven tags to
ThingsBoard as devices, with their fixes as telemetry (and the ospreys' battery voltage), and raises OS-02's
battery alert as an alarm.

## Ospreys (*Pandion haliaetus*), Lotek GPS collars, September-October 2024

Hourly GPS fixes from 1 September to 10 October 2024 (a few scheduled fixes fail and are missing). They fly in
daylight, rest at night and on the odd stopover day, and fly through the night only over open water.

- **OS-01** (Device ID 45021): Leaves the Pamlico Sound nest area on 12 September, flies down the coast and through Florida, Cuba and Hispaniola, crosses the Caribbean overnight and winters in the Venezuelan llanos.
- **OS-02** (Device ID 45022): Leaves Lake Mattamuskeet on 19 September on a similar route, crosses from Haiti to the Paraguaná peninsula and ends the season in the Roraima savannas of northern Brazil. Its collar's main battery fades from 1 October (the `osprey-battery` alert).

## Sandbar shark (*Carcharhinus plumbeus*), Argos (ArgosWS getCsv), May-November 2024

**SH-01** (platform 171234): a fin-mounted tag, so locations come only when the fin breaks
the surface, about one a day and mostly classes A and B. It summers off Delaware Bay, then heads south past Cape
Hatteras towards South Carolina. About a quarter of the passes give messages but no location.

## Grey seal (*Halichoerus grypus*), Kinéis (retrieve-bulk JSON), August-September 2025

**GS-01** (device 254170): hauls out on Monomoy off Cape Cod and makes foraging trips of
4-8 days to Nantucket Shoals, Georges Bank and north of the Cape. Kinéis carries Argos data only from July 2025,
hence 2025. Some passes also carry a GPS snapshot taken at a surfacing between passes; some Doppler
locations arrive twice, as a refined second revision, which the import keeps instead of the first.
