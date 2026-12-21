# Vendor formats

Reference for the parsers in `src/animalcentral/vendors/` and the live clients in `src/animalcentral/feeds/`
(`watch`, design §4; what each client sends is under "What our client sends").
Condensed from research done on 2026-11-13. Every fact has a source. Labels:

- **VERIFIED**: a primary source says it, or it is in a published sample file or working client code.
- **OBSERVED**: seen in real sample files, but no vendor document says it.
- **INFERRED**: reasoned from the evidence. Check before relying on it.
- **UNVERIFIED**: could not be confirmed.

No third-party sample file is copied into this repo. The test fixtures (`tests/fixtures/vendors/`) and the demo
(`demo/`) are synthetic and written to the layouts below.

What the parsers emit for every vendor: `tag`, `ts` (UTC), `lon`, `lat`, `sensor` (`argos` | `gps`), `lc` (Argos
class or None), `error_m` (error radius, else semi-major axis, else None; a `0` is treated as missing), `fix_type`
(the vendor's own word) and `extras` (other useful columns). Columns are found by header name, case-insensitively,
never by position.

## 1. Wildlife Computers (WC)

Sources:
[WC-PDF] "Spreadsheet File Descriptions" v.202605, https://static.wildlifecomputers.com/Spreadsheet-File-Descriptions-4.pdf
(marked confidential: facts only, no quotes) ·
[WC-LOC] Location Processing user guide, https://static.wildlifecomputers.com/manuals/Location-Processing-User-Guide.pdf ·
[WCUTILS] https://github.com/noaa-afsc/wcUtils ·
[ARGOSQC] https://github.com/ianjonsen/ArgosQC ·
[OTN] https://github.com/ocean-tracking-network/rt-sat-to-obis ·
[SAEON] https://github.com/SAEON/sapri-deployment-engine/blob/main/deployment-engine/api_client.py ·
[CIOFFI] https://williamcioffi.github.io/sattag_supplement_pub/datastreams.html

### Portal zip

- One zip per deployment holds `<id>-Locations.csv`, `<id>-Argos.csv`, `<id>-FastGPS.csv`, `-All.csv`, `-Behavior.csv`,
  `-Status.csv`, `-Summary.csv` and more; the set varies by tag. `<id>` is the DeployID or the Ptt. VERIFIED
  ([WCUTILS] `inst/164825`, [OTN] `input/ATN/`).
- `<id>-N-Locations.csv` is the output of GPS solver run N and "consolidates Argos and Fastloc GPS locations". The
  un-numbered `<id>-Locations.csv` holds Argos and User/Mote rows only. VERIFIED ([WC-PDF] pp.23-24, [WC-LOC] p.18).
- A portal archive can hold several copies of Locations and FastGPS with different contents ([CIOFFI]).
- **Our choice:** in a zip or folder the importer reads the un-numbered `<id>-Locations.csv` (it may hold Argos rows
  newer than the last solver run) and the highest-numbered `<id>-N-Locations.csv` (Argos plus solved FastGPS), and
  lists lower-numbered runs as left out. A file is treated as run N of `<id>` only when `<id>-Locations.csv` is in the
  same folder or zip (or, since runs are named DeployID-Ptt and the un-numbered file by Ptt, when the id's last `-`
  part is an all-digit `<Ptt>` with its own `<Ptt>-Locations.csv`). Ids that merely end in a number (`Turtle-01`) are
  never grouped, and without an un-numbered file every run is read; a re-solved FastGPS fix then replaces the earlier
  one when its time is unchanged (same key). Argos rows present in both files are stored once. A file named on the
  command line is always read. Zip members over 200 MB unzipped, and zips inside zips, are listed as left out.

### `*-Locations.csv` (what we parse)

Header, VERIFIED in files from 2011-2024 ([WCUTILS] `inst/164825/164825-Locations.csv`, [OTN]
`input/ATN/6639c31d17e8481ac009c3b5/264706-Locations.csv`):

```
DeployID,Ptt,Instr,Date,Type,Quality,Latitude,Longitude,Error radius,Error Semi-major axis,Error Semi-minor axis,Error Ellipse orientation,Offset,Offset orientation,GPE MSD,GPE U,Count,Comment
```

- **Title Case drift** (OBSERVED, 2024 solver-run files processed with 3.0.633, [OTN] `264706-1-Locations.csv`):
  `Error Radius,Error Semi-Major Axis,Error Semi-Minor Axis,Error Ellipse Orientation,...,Offset Orientation`. Same order.
  [WCUTILS] `R/read_locs.R` switches on the spelling. WC itself advises relying on column names, not order ([WC-PDF] p.3).
- The PDF says `PTT`; files say `Ptt`. The PDF omits `Count`; files have it. VERIFIED.
- **Date:** `HH:MM:SS dd-Mon-yyyy`, English month abbreviations (`04:03:00 21-Sep-2016`). VERIFIED ([WCUTILS]
  `R/read_locs.R`). FastGPS rows add fractional seconds with 1-6 digits (`03:18:01.82 21-Sep-2016`,
  `16:43:14.254000 07-May-2024`). OBSERVED.
- **Time zone UTC:** strong evidence (Argos pass times match `-Argos.csv`; `version.txt` says UTC; every client parses
  as UTC; [WC-LOC] p.18 says GPE3 rows are UTC) but no WC sentence says Locations `Date` is UTC. UNVERIFIED.
- **Leading comma-only lines:** 2016-2017 `FastGPS.csv` files start with 3 lines of commas before the header ([WCUTILS]
  `R/read_fastGPS.R` uses `skip = 3`; [CIOFFI]). Not documented for Locations files, but the parser skips such lines
  anyway.
- **Type values** (OBSERVED in 23 sample files):

  | Type | Quality | Error columns | We emit |
  |---|---|---|---|
  | `Argos` | LC `3 2 1 0 A B Z` | usually filled; sometimes blank (e.g. a 2024 `A` row) | sensor `argos`, lc = Quality |
  | `FastGPS` | blank (2016-17) or satellite count 4-8 (2024) | blank | sensor `gps`, satellites in extras |
  | `User` | blank | blank | skipped: the deployment location typed in by the user |
  | `Mote` | blank | blank | skipped: where a shore receiver is, not the animal |
  | `Other` | | | skipped. The CSV spelling is UNVERIFIED ([WC-LOC] p.9 shows it in the portal list only) |

  The PDF says "Argos or GPS"; files say `FastGPS`. VERIFIED discrepancy.
- **Error ellipse** ([WC-PDF] p.23): `Error radius` (m), `Error Semi-major axis` / `Semi-minor axis` (m),
  `Error Ellipse orientation` (degrees from north; blank means 0). `GPE MSD` and `GPE U` are historical.
  `Comment` carries flags such as `Lon > 4 deviations from mean` (OBSERVED).
- **Tag:** the team file's `tag` is matched against `Ptt` first, then `DeployID`. The parser emits `Ptt` as the tag
  (falling back to `DeployID` when `Ptt` is blank) and keeps `DeployID` in `extras.deploy_id`.

### Other WC files (not parsed yet)

- `*-Argos.csv`, one row per pass: `DeployID,Ptt,Instr,RecordType,MsgCount,Duplicates,Corrupt,AvgInterval,MinInterval,Date,Satellite,LocationQuality,Latitude,Longitude,Latitude2,Longitude2,IQ,Duration,Frequency,Power`.
  No ellipse columns; passes without a location have blank LC/lat/lon. VERIFIED ([WCUTILS], [OTN]).
- `*-FastGPS.csv`: `Name,Day,Time,Count,Time Offset,LocNumber,Failures,Hauled Out,Satellites,InitLat,InitLon,InitTime,InitType,Latitude,Longitude,Height,Bad Sats,[50CI,95CI | R95],Residual,Time Error,...`
  then `Id,Range,Signal,Doppler,CNR` repeated 15 times (duplicate names). 2024 solved files add `50CI,95CI`; raw 2024
  files have `R95` (meaning UNVERIFIED). `Day` + `Time` are split; solved Locations times are 1-2 s later than
  `Day + Time` (OBSERVED). Failed solves keep the row with blank lat/lon.

### Data Portal API (for `watch`)

No public WC API documentation exists; everything below agrees across 5 open-source clients ([WCUTILS] `R/wcPOST.R`,
[ARGOSQC] `R/wc_get_files.R`, [OTN] `py_nrt/argos_wc_project_config.py`, [SAEON]). Vendor spec UNVERIFIED.

- `POST https://my.wildlifecomputers.com/services/`, form body; `action` selects the operation.
- Headers `X-Access: <access key>` and `X-Hash: hex(HMAC-SHA256(key = secret key, msg = exact body string))`,
  lowercase hex. The hashed bytes must equal the sent bytes.
- Actions: `action=get_deployments` (XML), `action=get_deployments&owner_id=<id>`, `action=get_collaborators` (XML),
  `action=download_deployment&id=<24-hex deployment id>` (binary zip, includes the default solver runs).
- `get_deployments` XML: `data/deployment/{id, owner, status, deploy_id, tag/{tag_type, serial_number},
  argos/{program_number, ptt_decimal, first_uplink_date, last_uplink_date}, deployment/{start, end},
  last_update_date, last_location, labels}`. Reconstructed from client XPaths: UNVERIFIED. Dates are epoch seconds
  UTC. `last_update_date` is the natural sync cursor ([SAEON]).
- Clients retry corrupt zips ([WCUTILS] `wcGetZip.R`). Content-Type requirement, error format, rate limits and
  pagination: UNVERIFIED.

### What our client sends (`feeds/wildlife_computers.py`). UNVERIFIED LIVE: no account

- `POST https://my.wildlifecomputers.com/services/`, `Content-Type: application/x-www-form-urlencoded`, body
  `action=get_deployments`, headers `X-Access: <$access_key_env>` and `X-Hash: <hex HMAC-SHA256 of the body bytes,
  keyed with $secret_key_env>`. The body is encoded once and those bytes are both signed and sent.
- Reads `data/deployment` elements: `id`, `deploy_id`, `argos/ptt_decimal`, `last_update_date`. A deployment is the
  team's when its Ptt or DeployID is a `wildlife_computers` tag in the team file. A root other than `<data>` fails
  the pull (the layout is reconstructed, so a surprise should be loud).
- For each of the team's deployments whose `last_update_date` differs from the cursor (or has none):
  `action=download_deployment&id=<id>`, signed the same way. The zip goes through the importer's zip reader
  (`zip_inputs`): the same solver-run rule, size cap and vendor detection as a zip named on the command line.
  A response that is not a zip fails that deployment only, and its cursor entry stays.
- Cursor: `{"<deployment id>": "<last_update_date>"}`. Redirects are refused (the keys are in custom headers).

## 2. Lotek

Sources:
[LOTEK-WS] https://www.lotek.com/lotek-web-service/ ·
[LOTEK-HELP] https://webservice.lotek.com/API/Help ·
[COLLAR] https://github.com/Huh/collar (`R/lotek_auth.R`, `R/fetch_lotek.R`, `inst/extdata/`) ·
[BIOHUB] https://github.com/bcgov/biohubbc/blob/dev/api/src/services/telemetry-services/telemetry-lotek-service.ts ·
[BCTW] https://github.com/bcgov/bctw-api/blob/main/bctw-api/src/types/vendor.ts ·
[PNX] https://github.com/PnX-SI/Ressources-techniques/blob/master/Python/lotek2db/lib/api.py ·
[AKROGIS] https://github.com/AKROGIS/AnimalMovement/blob/master/Database/LookupTableData.sql ·
[LOTEK-CLOUD] https://data.lotek.com/guidance

There is no public Lotek column dictionary for any CSV. UNVERIFIED throughout; the layouts below come from real files.

### Web Service CSV (Iridium / Globalstar collars; what we parse first)

```
Device Name,Device ID,Date & Time [GMT],Date & Time [Local],Latitude,Longitude,Altitude,Fix Status,DOP,Temp [C],Main [V],Back [V]
```

- Seen in three independent public files ([COLLAR] `inst/extdata/lotek.CSV`; a 2016-17 UC Davis file; a 2024 file
  with a UTF-8 BOM and without `Main [V],Back [V]`). An older variant has no `Device Name` ([AKROGIS], format "N").
- `Main [V]` and `Back [V]` (main and backup battery volts) are kept as `main_v` and `backup_v`; the battery alert
  rule reads `main_v`.
- `Date & Time [GMT]` is UTC; `[Local]` is a fixed user/device offset (OBSERVED: -7 h, -8 h, +9:30 h). We read GMT
  and ignore Local.
- **Raw date string UNVERIFIED:** every public sample was re-saved by Excel (serials such as `43374.292`,
  `12/20/2016 2:00`, `19/3/2024 12:00`). The parser accepts ISO, `M/D/YYYY H:MM[:SS]`, `D/M/YYYY ...` and Excel
  serials (rounded to the second), with optional `AM`/`PM` and 2-digit years (00-69 are 20xx). Day-first vs
  month-first is decided per file: a first number above 12 means day-first, a second number above 12 means
  month-first. A file with no evidence either way is rejected rather than guessed: import it with
  `--date-order dmy` or `--date-order mdy`. A file with both is rejected.
- `Fix Status` (OBSERVED): `3D-V Fix`, `3D Fix` (older Iridium; "V" = validated, INFERRED);
  `4 or more SV KF     (6 SVs)`, `3-D least-squares   (4 SVs)` (LiteTrack-style, padded, satellite count in brackets).
  The full vocabulary, and how no-fix rows look in a CSV, are UNVERIFIED. The parser drops rows with no lat/lon, with
  0/0 (the API's no-fix marker per [PNX] `lotek2db.py`), or whose status reads as no fix (`No fix`, `No satellites`,
  `Time out`, `Not enough satellites`, `No ephemeris`; labels from the API decode table in [COLLAR] `R/fetch_lotek.R`).
- `DOP` is one number; PDOP vs HDOP is UNVERIFIED. It is kept in extras, not used as an error radius.
- **Tag:** `Device ID`.

### Older layouts

- Store-on-board "GMT/LMT" export (GPS_3300/4400-era, product mapping INFERRED), two spellings:
  `No,GMT_Date,GMT_Time,LMT_Date,LMT_Time,ECEF_X,ECEF_Y,ECEF_Z,Latitude,Longitude,Height,DOP,Nav,Validated,Sats,Sat,C/N,...,Main,Bkup,Temp,Longitude,Latitude,Collar_ID,Remarks`
  ([AKROGIS]; note the second, later `Longitude,Latitude` pair: the parser takes the first) and
  `Data Number,Date (GMT),Time (GMT),Date (LMT),Time (LMT),ECEF X (m),...,Latitude,Longitude,Altitude (m),DOP,Navigation,Validated,No. Satellites,...`
  ([COLLAR] `inst/extdata/lotek_2.csv`). Dates like `09.12.2015` are DD.MM.YYYY (INFERRED from the GMT/LMT offset);
  another file uses `M/D/YYYY`. `Nav` = `3D` (`2D` UNVERIFIED), `Validated` = `Yes`/`No`. Tag = `Collar_ID` when
  present.
- LifeCycle Pro collar download: 4 preamble lines (`Product Type: ...`, `Product ID: 100892`, `Firmware Version: ...`,
  commas) then `GMT Time,Latitude,Longitude,Altitude,Duration,Temperature,DOP,Satellites` ([COLLAR]
  `inst/extdata/lotek_from_collar.csv`). Tag = the preamble's `Product ID`.
- Argos-based Lotek PTTs (PinPoint): no public CSV layout found. UNVERIFIED. Movebank decodes them from Argos DS/XML.

### Web Service API (for `watch`)

- Base `https://webservice.lotek.com/API`. Endpoints listed verbatim at [LOTEK-HELP] (no documentation per endpoint):
  `GET gps?deviceId=&dtStart=&dtEnd=`, `GET gps/count?...` (plain string `Number of positions: 10`),
  `GET positions/findByDate?from=&to=&deviceId=`, `GET positions/findByUploadDate?...` (behaviour UNVERIFIED),
  `GET devices`, `GET devices/{deviceId}`, `GET alerts`.
- Auth (VERIFIED in 3 clients: [COLLAR], [BIOHUB], [PNX]): `POST /API/user/login`, form
  `grant_type=password&username=&password=`; response `access_token`, `token_type`, `refresh_token`, `userName`,
  `.expires` (`expires_in` UNVERIFIED). Then `Authorization: Bearer <token>`. About an hour; refresh is unreliable, so
  log in again.
- `gps` / `positions` return arrays of `ChannelStatus, UploadTimeStamp, Latitude, Longitude, Altitude, ECEFx, ECEFy,
  ECEFz, RxStatus, PDOP, MainV, BkUpV, Temperature, FixDuration, bHasTempVoltage, DevName, DeltaTime, FixType,
  CEPRadius, CRC, DeviceID, RecDateTime` ([COLLAR], [BCTW], [BIOHUB]). `RecDateTime` is the fix time (string format and
  zone UNVERIFIED, treated as UTC). No fix = `Latitude == 0 && Longitude == 0` ([PNX]). `CEPRadius` units UNVERIFIED.
- `RxStatus` meaning depends on the product family (Iridium Track vs LiteTrack bitfield) per a non-public Lotek manual
  cited by [COLLAR]: secondhand.
- Separate Lotek Cloud Service for Argos/Kinéis projects ([LOTEK-CLOUD]): static API key, `GET
  https://data.lotek.com/api/data/download?projectId=&tagId=&start=&end=&skip=&take=`, all times UTC. Response schema
  UNVERIFIED.

### What our client sends (`feeds/lotek.py`). UNVERIFIED LIVE: no account

- `POST https://webservice.lotek.com/API/user/login`, form `grant_type=password&username=<$username_env>&password=
  <$password_env>`; reads `access_token`. A 400, 401 or 403 there is reported as "the login was refused: check
  <variable names>" (OAuth2 servers answer a wrong password with 400 `invalid_grant`). One login per cycle.
- Per device (each `lotek` tag in the team file whose deployments have not all ended):
  `GET https://webservice.lotek.com/API/gps?deviceId=<tag>&dtStart=<YYYY-MM-DDTHH:MM:SSZ>&dtEnd=<now>` with
  `Authorization: Bearer <token>`. `dtStart` is a day before the device's cursor, or its first `deploy_on`. The
  parameter names come from [LOTEK-HELP]; the date format they accept is UNVERIFIED.
- Each position becomes a Web Service CSV row (`DevName` -> `Device Name`, `DeviceID` -> `Device ID`, `RecDateTime`
  -> `Date & Time [GMT]`, `Latitude`, `Longitude`, `Altitude`, `PDOP` -> `DOP`, `Temperature` -> `Temp [C]`, `MainV`,
  `BkUpV`) and the Lotek parser reads the result, so 0/0 no-fix rows and extras are handled once. `RecDateTime` is
  first turned into ISO UTC: ISO is taken as is, and a slash date is read month-first (.NET's en-US default;
  UNVERIFIED), so a window whose days are all 12 or less never stops the parser. `FixType`
  is a code whose labels are not public, so `Fix Status` is left blank and the fix type is `GPS`; a fix imported
  from a CSV export (`3D-V Fix`) and pulled by the API therefore gets two keys (see the PR's questions).
- Cursor: `{"<device id>": "<newest fix time>"}`; it never moves back.

## 3. Argos (CLS)

Sources:
[ARGOS-MANUAL] https://www.argos-system.org/cls-argos-system-user-manual ·
[ARGOSWEB-MANUAL] https://www.argos-system.org/cls-argosweb-user-manual ·
[WSDL] https://ws-argos.cls.fr/argosDws/services/DixService?wsdl ·
[ARGOS-RUBY] https://github.com/npolar/argos-ruby ·
[MB-FORMATS] https://www.movebank.org/cms/movebank-content/import-supported-formats ·
[MB-DICT] https://www.movebank.org/cms/movebank-content/movebank-attribute-dictionary

### Location classes and the error ellipse

- LC accuracy ([ARGOS-MANUAL] §3.4): 3 < 250 m, 2 250-500 m, 1 500-1500 m, 0 > 1500 m, A and B no estimate (A: 3
  messages, B: 1-2), Z invalid, G = GPS (< 100 m). The QC rule flags B and Z.
- Ellipse ([ARGOS-MANUAL] §3.2.4): error radius, semi-major, semi-minor (m), orientation (degrees from north), GDOP.
  Least-squares locations with 2-3 messages get only orientation and GDOP, so **radius and axes of `0.0` mean missing**
  (seen in [ARGOS-RUBY] `spec/argos/_soap/getXml.xml`).
- Times are UTC per the Argos manual; ArgosWeb downloads let the user pick a time zone, so those files may not be
  ([MB-FORMATS]).

### ArgosWS `getCsv` (what we parse)

From a captured response ([ARGOS-RUBY] `spec/argos/_soap/getCsv.csv`, with `showHeader` and all display flags on):

```
"programNumber";"platformId";"platformType";"platformModel";"platformName";"platformHexId";"satellite";"bestMsgDate";"duration";"nbMessage";"message120";"bestLevel";"frequency";"locationDate";"latitude";"longitude";"altitude";"locationClass";"gpsSpeed";"gpsHeading";"latitude2";"longitude2";"altitude2";"index";"nopc";"errorRadius";"semiMajor";"semiMinor";"orientation";"hdop";"bestDate";"compression";"type";"alarm";"concatenated";"date";"level";"doppler";"rawData";"formatOrder";"formatName";"order";"name";"valueType";"value";"valueStr";...
```

- `;`-separated, every field double-quoted, a trailing `;` on each row, ISO UTC dates with milliseconds
  (`2014-02-27T04:59:57.000Z`), `frequency` in Hz in E-notation. VERIFIED.
- **One row per message**: the pass and location columns repeat on every message of a pass, so the parser keeps one
  fix per (platformId, locationDate, latitude, longitude). The sensor group `order;name;valueType;value;valueStr`
  repeats once per sensor (duplicate names: first occurrence wins).
- Passes without a location have empty location fields (VERIFIED, `csvResponse.xml`); they are dropped.
- We use `latitude`/`longitude`; `latitude2`/`longitude2` (the alternate Doppler solution) go to extras.
- The 30th column is `hdop`; that it is the manual's GDOP is UNVERIFIED.
- A reduced-column variant without a header exists (`csvResponse.xml`); without a header the parser cannot find
  columns and rejects the file.
- **Tag:** `platformId`.

### DIAG text (what we parse)

Layout from [ARGOS-MANUAL] §6.3.6.1 / §6.4.3.1 (p.49), field meanings pp.42-43:

```
Prog 00009
00001 Date : 23.03.07 08:16:30 LC : 1 IQ : 68
Lat1 : 43.552N Lon1 : 1.483E Lat2 : 57.258N Lon2 : 73.021W
Nb mes : 009 Nb mes>-120dB : 001 Best level : -120 dB
Pass duration : 300s NOPC : 4
Calcul freq : 401 650000.6 Hz Altitude : 213 m
082 08 18 03
```

- `Date : dd.mm.yy hh:mm:ss` is UTC with a **2-digit year**. We read 78-99 as 19xx and 00-77 as 20xx (Argos began in
  1978). INFERRED.
- Lat/lon carry hemisphere letters (N/S/E/W). Unlocated passes use `?` placeholders (`Lat1 : ???????`), seen in
  [ARGOS-RUBY] `spec/argos/_diag/990660_A.DIA`; they are dropped. Longitudes above 180 (0-360 convention, also seen
  in CLS reprocessing CSVs and DS files) are normalised to -180..180.
- Older variants have `LI : -7` instead of `IQ`, and `Dist track` instead of `NOPC` ([ARGOS-RUBY]
  `lib/argos/diag.rb`). The parser accepts either.
- DIAG has no error ellipse, so `error_m` is None. Lat2/Lon2, IQ, NOPC, Nb mes go to extras.
- **Tag:** the platform number on the record line, leading zeros removed (`02170` matches team tag `2170`).

### Not parsed

- ArgosWeb "download" CSV: user-chosen columns and order ([ARGOSWEB-MANUAL] pp.21, 42); names seen in scripts:
  `Platform ID`, `Loc. quality`, `Loc. date`, `Error radius`, `Semi-major axis`, ... The full header and date format
  are UNVERIFIED.
- CLS reprocessing CSV (`Platform ID No.;Latitude;Longitude;...;Loc. date=yyyy/MM/dd HH:mm:ss;...`, 0-360
  longitudes); provenance UNVERIFIED.
- WC `*-All.csv` (Argos messages re-exported by WC, `,`-separated, `MM/DD/YYYY HH:MM:SS`).
- DS: no hemisphere letters, 0-360 longitudes, no Lat2/IQ/NOPC ([ARGOS-RUBY] `lib/argos/ds.rb`).

### ArgosWS SOAP (for `watch`)

- `https://ws-argos.cls.fr/argosDws/services/DixService` (SOAP 1.2, document/literal, live on 2026-11-13; mirror
  `https://ws-argos.clsamerica.com/...`). Operations [WSDL]: `getCsv`, `getXml`, `getStreamXml`, `getKml`, `getXsd`,
  `getPlatformList`, `getObsCsv`, `getObsXml`, `getAop`, `sendMessage`, `consultMessage`.
- Request: `username`, `password`; `programNumber` | `platformId`; optional `nbPassByPtt`; `period{startDate,
  endDate}` | `nbDaysFromNow`; optional `referenceDate` (`BEST_MSG_DATE` | `MODIFICATION_DATE`), `locClass`,
  `geographicArea`, `compression`, `mostRecentPassages`; display flags; `showHeader` for CSV.
- **20 days of history only** (https://www.argos-system.org/products/available-argos-options/; [ARGOS-RUBY]
  `lib/argos/soap.rb`). Whether more is rejected or clamped: UNVERIFIED.
- The CSV/XML comes back as escaped text in `<return>` inside a multipart/related (XOP) SOAP envelope. Errors are in
  the payload as `/data/errors/error@code`: 2 max response, 3 auth, 4 no data, 9 start after end (from client comments:
  partly UNVERIFIED).
- ArgosWS probably serves Argos-Classic receptions only, not Kinéis-only ones (INFERRED from
  https://wildlifecomputers.com/blog/kineis-updates-what-you-need-to-know/). No retirement notice found.

### What our client sends (`feeds/argos.py`). UNVERIFIED LIVE: no account

- `POST https://ws-argos.cls.fr/argosDws/services/DixService`, `Content-Type: application/soap+xml; charset=utf-8;
  action="getCsv"`, a SOAP 1.2 envelope with `typ:csvRequest` (`typ` =
  `http://service.dataxmldistribution.argos.cls.fr/types`) holding, in this order: `username`, `password` (both
  XML-escaped), `programNumber` (when `program` is set in `[feeds.argos]`) or `platformId` (one call per `argos` tag
  otherwise), `nbDaysFromNow`, `displayLocation=true`, `displayDiagnostic=true` (the error ellipse columns),
  `showHeader=true`. `nbPassByPtt` is not sent; its default is UNVERIFIED.
- `nbDaysFromNow` = whole days from a day before the cursor (else the first `deploy_on`) to now, at most 20. A longer
  gap is cut to 20 days, logged as a WARNING and noted in the run message: older data needs a file import.
- Error 2 ("max response", the answer would be too big) fails that program's or platform's call; the others still
  import. Nothing splits the window yet: with `program` set, try without it (one call per platform), or import a
  file. How big "too big" is: UNVERIFIED.
- The answer's `<return>` element (any prefix, plain or inside the multipart/related XOP body) is parsed as XML to
  unescape it. When it holds `<data><errors>`: code 4 is "no data", code 3 "check credentials", anything else fails
  the pull. A response without `<return>` fails with the SOAP fault reason, redacted. The CSV is imported as getCsv
  text.
- Cursor: `{"program:<n>" | "platform:<id>": "<newest location date>"}`.

## 4. Kinéis (CLS Telemetry API)

Sources:
[OPENAPI] https://api.groupcls.com/telemetry/api/v1/openapi (spec 0.2.x, live 2026-11-13) ·
[OIDC] https://account.groupcls.com/auth/realms/cls/.well-known/openid-configuration ·
[GUNDI] https://github.com/PADAS/gundi-integration-kineis ·
[APIS-R] https://github.com/ornitho-logics/apis/blob/main/R/kineis.R ·
[WC-KINEIS] https://static.wildlifecomputers.com/Kineis-Data-Integration-Quick-Guide.pdf

### What we parse: a saved `/retrieve-bulk` response

```json
{"contents": [ {message}, ... ], "pageInfo": {"hasNextPage": false, "hasPreviousPage": false, "endCursor": "..."}}
```

The parser also accepts a list of such pages or a bare list of messages.

`Message` fields [OPENAPI]:

- identity and time: `deviceMsgUid`, `providerMsgId` (int64), `msgType`, `deviceUid`, `deviceRef`, `modemRef`,
  `msgTs`/`msgDatetime`, `acqTs`/`acqDatetime`, `collectionName`, `eventOrigin`; `kineisMetadata{sat, mod, level, snr,
  freq, ...}`; `rawData`, `bitLength`.
- Doppler: `dopplerLocId`, `dopplerRevision`, `dopplerTs`/`dopplerDatetime`, `dopplerAcqTs`/`dopplerAcqDatetime`,
  `dopplerLocLon`, `dopplerLocLat`, `dopplerLocAlt`, `dopplerLocErrorRadius`, `dopplerDeviceFrequency`,
  `dopplerLocClass`, `dopplerNbMsg`.
- GPS: `gpsLocTs`/`gpsLocDatetime`, `gpsLocLon`, `gpsLocLat`, `gpsLocAlt`, `gpsLocSpeed`, `gpsLocHeading`.

Parser rules:

- One fix per location present on a message: Doppler (sensor `argos`, lc = `dopplerLocClass`, error =
  `dopplerLocErrorRadius`, fix_type `Doppler`) and GPS (sensor `gps`, fix_type `GPS`).
- **Message ids exceed 2^53** (`deviceMsgUid` 59220647342112783): R clients had to quote them, and a published sample
  shows the rounding damage ([GUNDI] `docs/kineis-api-samples/retrieve-bulk-response.json` vs the spec). The parser
  reads integers as strings and keeps ids as strings.
- Response datetimes come with and without `Z` ([GUNDI] `docs/kineis-api-reference.md`); both are read as UTC. When a
  `*Datetime` is missing, the `*Ts` epoch milliseconds are used.
- One Doppler location (`dopplerLocId`) can arrive in several `dopplerRevision`s: the parser keeps the highest
  revision, ties broken by the latest `dopplerAcqDatetime` ([GUNDI] `app/actions/transformers.py`). The same location
  repeats across messages; duplicates collapse.
- (0, 0) positions are dropped ([GUNDI] `app/datasource/kineis.py` guards for them; that the API emits them is
  UNVERIFIED).
- `dopplerLocClass` values handled by clients: `3 2 1 0 A B`; whether `Z` or `G` occur is UNVERIFIED. Kinéis gives no
  ellipse, Lat2/Lon2, IQ or NOPC: only the error radius.
- **Tag:** `deviceRef` ("argosId for argos" [OPENAPI], i.e. the Argos platform id for legacy devices), falling back to
  `deviceUid`; the team file's `tag` may name either.
- Data exist only from 1 July 2025 ([WC-KINEIS] p.8).

### API (for `watch`)

- Base `https://api.groupcls.com/telemetry/api/v1`. Token: `POST
  https://account.groupcls.com/auth/realms/cls/protocol/openid-connect/token`, form
  `grant_type=password&client_id=api-telemetry&username=&password=` (every working client; [OIDC] also lists
  `client_credentials`, availability to customers UNVERIFIED). Lifetime UNVERIFIED (clients assume 300 s when
  `expires_in` is absent). Send `Authorization: Bearer <jwt>`.
- Endpoints (POST, JSON) [OPENAPI]: `/retrieve-bulk`, `/retrieve-bulk-count`, `/retrieve-device-list`,
  `/retrieve-realtime`, `/retrieve-kineis-aop`. `/retrieve-doppler` is not in the public spec ([GUNDI] lists it,
  role-gated): UNVERIFIED.
- `/retrieve-bulk` body: required `pagination{first, after?}`; flags `retrieveMetadata`, `retrieveRawData`,
  `retrieveDoppler`, `retrieveGpsLoc`, `retrieveSensors`, `retrieveAdditionnalProperties` (sic); filters `deviceUids`,
  `deviceRefs`, `fromTs`/`toTs` (epoch ms) or `fromDatetime`/`toDatetime` (`YYYY-MM-DDTHH:mm:ss.SSSZ`),
  `datetimeFormat` (`TS` | `DATETIME` | `TS_DATETIME`), `sortBy`. Response `{contents, pageInfo{hasNextPage,
  hasPreviousPage, endCursor}}`: send `after = endCursor` until `hasNextPage` is false.
- `/retrieve-realtime`: `fromCheckpoint` (0 = last 6 h), returns `{checkpoint, contents}`; meant to be called every
  ~5 min. The 60 s minimum and the one-hour checkpoint window come from [GUNDI]: UNVERIFIED.
- Errors: `{origin, type, code, msg}`. Rate limits and maximum page size: not published (UNVERIFIED); [APIS-R]
  self-throttles to one request per 5 s.
- Portal CSV export (28 columns, English account language required, [WC-KINEIS] pp.4, 11): header names UNVERIFIED.

### What our client sends (`feeds/kineis.py`). UNVERIFIED LIVE: no account

- Token: `POST https://account.groupcls.com/auth/realms/cls/protocol/openid-connect/token`, form
  `grant_type=password&client_id=api-telemetry&username=&password=`; reads `access_token`. 400/401/403 is reported as
  "the login was refused: check <variable names>".
- `POST https://api.groupcls.com/telemetry/api/v1/retrieve-bulk`, `Authorization: Bearer <token>`, JSON
  `{"pagination": {"first": 1000, "after": <endCursor>}, "retrieveDoppler": true, "retrieveGpsLoc": true,
  "retrieveMetadata": true, "deviceRefs": [<kineis tags>], "fromDatetime": "<YYYY-MM-DDTHH:mm:ss.SSSZ>",
  "toDatetime": "<now>", "datetimeFormat": "DATETIME"}`, until `pageInfo.hasNextPage` is false. A page that says
  there is another but repeats or omits `endCursor`, or more than 1000 pages, fails that request. A 401 mid-pull renews
  the token once (tokens are thought to last ~300 s) and retries that page.
- The team file's Kinéis tags must be `deviceRef`s for the feed (the file import also matches `deviceUid`).
  Which timestamp `fromDatetime` filters on is UNVERIFIED; we assume the message time.
- The pages are imported as they came (`[page, page, ...]`, a list of pages the parser reads), so big ids are never
  rounded. Cursor: `{"<deviceRef>": "<newest msgDatetime>"}`, one per device, so a device added later gets its own
  history; each window starts a day before its device's entry (else at its `deploy_on`). Devices whose windows start
  the same day share a request, from the earliest start.

## 5. Vectronic

Sources:
[SPEC3] HTTP Wildlife API OpenAPI spec ("VECTRONIC Wildlife - INVENTA API" 4.0.10), https://api.vectronic-wildlife.com/v3/api-docs ·
[SPECINV] INVENTA API OpenAPI spec, https://api.inventa.vectronic-wildlife.com/v1/v3/api-docs ·
[VAPI] https://www.vectronic-aerospace.com/vectronic-api/ ·
[VUPD3] https://www.vectronic-aerospace.com/http-wildlife-api/ ·
[MAN] GPS Plus X manual (2019), https://cdn.vectronic-wildlife.com/webpage-content/downloads-wildlife/manuals/software-manuals/GPS-Plus-X-Manual.pdf ·
[COLLAR] https://github.com/Huh/collar (`R/fetch_vectronics.R`, `inst/extdata/`) ·
[BCTW] https://github.com/bcgov/bctw-api (`src/apis/vendor/vectronic.ts`, `src/import/vectronic_registration.ts`) ·
[AKRO] https://github.com/AKROGIS/AnimalMovement (`SqlServer_Parsers/VectronicParsers.cs`) ·
[MU] https://github.com/MovingUngulate/Collar/blob/master/R/getVec.R ·
[AGS] an ArcGIS layer of GPS Plus X exports, https://services3.arcgis.com/hG7UfxX49PQ8XkXh/arcgis/rest/services/Steinwildtelemetrie/FeatureServer/layers?f=json ·
[MBLF] https://www.movebank.org/cms/movebank-content/live-data-feeds ·
[LIVE] our requests to the HTTP Wildlife API with Vectronic's public demo collar 1000001 and its key from [COLLAR],
2026-12-21

### GPS Plus X position export (what we parse)

The full layout ([AGS] field names, OBSERVED; [MU] reads the same columns by position):

```
No,CollarID,UTC_Date,UTC_Time,LMT_Date,LMT_Time,Origin,SCTS_Date,SCTS_Time,ECEF_X [m],ECEF_Y [m],ECEF_Z [m],Latitude [°],Longitude [°],Height [m],DOP,FixType,3D_Error [m],Sats,Sat,C/N,...(12 Sat,C/N pairs)...,Mort. Status,Activity,Main [V],Beacon [V],Temp [°C],Easting,Northing,AnimalID,GroupID
```

and a reduced one ([COLLAR] `inst/extdata/vectronics.csv`, OBSERVED):

```
No,CollarID,AnimalID,UTC_Date,UTC_Time,LMT_Date,LMT_Time,Origin,SCTS_Date,SCTS_Time,Latitude,Longitude,Height,DOP,FixType,3D_Error [m],Sats,Mort. Status,Activity,Main [V],Beacon [V],Temp [C]
```

- **Locale:** the list separator, the decimal mark and the date and time formats follow the exporting machine's
  Windows settings ([MAN] p.205, VERIFIED). Seen: `M/D/YYYY` with 24-hour times ([COLLAR]) and with `AM`/`PM` ([MU]
  parses `%m/%d/%Y %I:%M:%S %p`). The parser takes `,` or `;` files, reads decimal commas in `;` files, and decides
  day-first or month-first per file exactly as for Lotek (dotted `DD.MM.YYYY` dates are day-first; a file with no
  day above 12 needs `--date-order`). A German-locale file (`;`, `14.03.2024`, `48,51`) is INFERRED, not seen.
- **Units in names:** `Latitude [°]`, `Temp [°C]` or `Temp [C]`; the degree sign arrives mojibaked in some files
  ([AGS]). Columns are found by name with the bracketed unit dropped. The `Sat,C/N` pairs repeat (first one wins).
- **Time:** `UTC_Date` + `UTC_Time` (UTC "without daylight saving"; `LMT` is UTC plus a user-set correction, [MAN]
  pp.169-170, VERIFIED). We read UTC and ignore LMT. `SCTS` is when the provider received the message.
- **FixType** (OBSERVED: [AGS], [COLLAR]): `val. GPS-3D`, `GPS-3D`, `GPS-2D`, `No Fix`. The manual spells it
  `GPS-Val.-3D` (≥5 satellites and DOP < 10, [MAN] p.163). `No Fix` rows have no position and DOP 0; the parser
  drops them, and 1- and 2-satellite fixes (`GPS-1 Sat`, `GPS-2 Sat`: the API's codes 1 and 2; their CSV spelling is
  UNVERIFIED).
- **Header:** exporting it is optional ([MAN] p.167); a file without one is rejected. No preamble is known.
- Extras: `AnimalID` (`N/A` dropped), `Origin`, `DOP`, `Height`, `Sats` (`0` dropped: satellite-relayed rows say 0),
  `3D_Error [m]` (`0` dropped), `Mort. Status`, `Activity`, `Main [V]` as `main_v` (the battery alert rule reads it),
  `Beacon [V]` as `backup_v` (that it is the API's `backupVoltage` is INFERRED), `Temp` as `temp_c`.
- **Tag:** `CollarID`.
- Not parsed: GPS Plus X `.TXT`, `.GDF`, `.DBF` and the other export formats ([MAN] p.166), INVENTA's CSV export
  (user-chosen separator, headers UNVERIFIED), and the mortality, activity and proximity files.

### HTTP Wildlife API (for `watch`)

- `GET https://api.vectronic-wildlife.com/v3/collar/{collarId}/gps?collarkey=<key>` ([VAPI], [SPEC3]); also `/v2`
  (deprecated in the spec), `.../gps/count`, and `act`, `mit`, `mor`, `prx`, `sep`, `trap`, `vit`. Filters
  `afterScts`, `beforeScts`, `afterAcquisition`, `beforeAcquisition` (date-time, "after or equal"), `gt-id`,
  `onlyValid`. [LIVE]: `2018-07-01T00:00:00` and the same with `Z` are accepted, a bare date is a 400, and
  `afterScts` with `afterAcquisition` filters on both. No paging: one JSON array.
- **Auth:** each collar has its own key, sent as `collarkey` in the query ([VAPI], VERIFIED). [LIVE]: another collar's
  key is a 403 with an empty body; a malformed key a 500. Rate limits are not published (UNVERIFIED).
- **Key files:** `Collar<ID>_Registration.keyx` ([MAN] p.22), XML: `<collarKey><collar ID="1000001"><comIDList>
  <comID comType="Iridium">...</comID></comIDList><key>hex</key><collarType>300</collarType></collar></collarKey>`
  ([COLLAR] `inst/extdata`; [BCTW] and [COLLAR] read `collar@ID` and `key`). Keys of 256 and 512 hex digits are seen.
- **v3 `gps` fields** ([SPEC3], [LIVE]): `idPosition, idCollar, acquisitionTime, scts, originCode, ecefX/Y/Z,
  latitude, longitude, height, dop, idFixType, positionError, satCount, ch01SatId ... ch12SatCnr, idMortalityStatus,
  activity, mainVoltage, backupVoltage, temperature, originCodeString, mortalityModeString, fixtypeString, utm{...},
  lightConditionCode, lightConditionString`. v3 leaves out keys whose value is null ([VUPD3]; [LIVE]); a no-fix row
  has no `latitude`.
- `idFixType` ([SPEC3]): 0 No Fix, 1 GPS-1 Sat, 2 GPS-2 Sat, 3 GPS-2D, 4 GPS-3D, 5 val. GPS-3D. `originCode`: `I`
  Iridium, `G` Globalstar, `S` GSM SMS, `F` GSM FTP, `C` collar, `A` Argos, `T` terminal. `idMortalityStatus` has no
  published list ([LIVE]: 1 `normal`, 5 `Mortality no radius`).
- Times have no zone (`2018-03-14T00:01:38`, [LIVE]; the spec's example has `Z`); UTC is INFERRED (INVENTA states UTC).
  No-fix rows can carry placeholder times such as `2000-01-01T03:31:40` ([COLLAR] `vectronics_2.csv`).
- A newer INVENTA API (`https://api.inventa.vectronic-wildlife.com/v1`, header `x-api-key`, `POST /gps` with
  `collarIds`, paged, `gtId` cursor, ISO UTC times, valid positions only; [SPECINV]) uses one account key instead of
  key files. Not used yet.
- Movebank has a Vectronic live feed, set up in INVENTA ("Data Forwarding") ([MBLF], VERIFIED). Which sensor type the
  fixes get there is UNVERIFIED, and our Movebank reader has not been tried on such a study.

### What our client sends (`feeds/vectronic.py`). Run live against the public demo collar only

- `[feeds.vectronic] keys_env` names a variable holding a folder of `.keyx` files (searched with its subfolders) or a
  single file. Each cycle reads them: `collar@ID` -> `key`. A file that does not parse, or has no collar and key, is a
  WARNING; a collar in the team file without a key fails alone. Keys are masked in every error text.
- Per collar (each `vectronic` tag whose deployments have not all ended):
  `GET https://api.vectronic-wildlife.com/v3/collar/<tag>/gps?collarkey=<key>&afterScts=<YYYY-MM-DDTHH:MM:SS>&
  afterAcquisition=<first deploy_on>`. `afterScts` is a day before the collar's cursor, else its first `deploy_on`.
  The window is on receipt time because Iridium and GSM collars send stored fixes late, and a recovered collar's
  memory can be uploaded long after: a window on the fix time would miss them.
- Each position becomes a GPS Plus X row (`acquisitionTime` -> `UTC_Date`/`UTC_Time`, `latitude` -> `Latitude [°]`,
  `idFixType` -> `FixType` spelled as the export spells it, `mortalityModeString` -> `Mort. Status`, `mainVoltage` ->
  `Main [V]`, `backupVoltage` -> `Beacon [V]`, ...) and the Vectronic parser reads the result. A fix pulled from the
  API and the same fix imported from an export therefore get one key (tag, time to the second, fix type).
- Cursor: `{"<collar id>": "<newest scts>"}`, no-fix rows included; it never moves back. A 403 (a wrong key) fails
  that collar only.
- [LIVE] on 2026-12-21: demo collar 1000001 from 2018-03-01 gave 330 rows, 326 without a fix and 4 fixes; a wrong
  key gave "the server refused the credentials (HTTP 403)".

### Shared by every client (`feeds/common.py`)

- Failures are per target (a WC deployment, a Lotek device, an Argos program or platform, a group of Kinéis
  devices): the others are imported and advance their own cursor entries, and the run is marked failed with the
  failing targets listed. Refused credentials (HTTP 401, a refused login, Argos error 3) stop the whole pull.
- A cursor time never moves past now plus an hour: a fix dated later (a tag with a wrong clock) is a WARNING, and
  the cursor stops there. A deployment that has not started yet is not asked for.
- Vendor XML is parsed by the stdlib only with expat 2.4.1 or later (entity-expansion limits); otherwise refused.
- Secrets are masked in every error text, in their plain, URL-, XML- and JSON-escaped spellings, before an error
  body is cut to length.

## 6. Summary of what is unverified

- **Every live client** (`src/animalcentral/feeds/`): no request has been sent to a vendor with a team's account.
  The clients are tested against recordings shaped after the sources above (pytest-httpx), not live answers. The
  Vectronic client has run against Vectronic's public demo collar.

- WC: an explicit UTC statement for Locations `Date`; the whole API (no vendor docs); the `Other` type spelling;
  `R95`.
- Lotek: any column dictionary; the raw (non-Excel) date string; the full `Fix Status` vocabulary and no-fix rows in
  CSVs; PDOP vs HDOP; the API manual (secondhand via [COLLAR]); `RecDateTime` format; `CEPRadius` units.
- Argos: the ArgosWS interface specification PDF (v1.7); `hdop` semantics; what `nbDaysFromNow > 20` does; the
  ArgosWeb CSV header.
- Kinéis: the API user manual (rate limits, page size, token lifetime, `/retrieve-doppler`, class vocabulary); a
  captured live response with Doppler fields (the field list comes from the spec's examples).
- Vectronic: a real export from a team (German-locale files, the CSV spelling of 1- and 2-satellite fixes, the full
  `Origin` and `Mort. Status` vocabularies); the API's time zone; its rate limits; `Beacon [V]` = `backupVoltage`.
