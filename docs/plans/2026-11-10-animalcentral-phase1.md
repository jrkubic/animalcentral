# animalcentral Phase 1 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** One map and API that shows what animal-tracking data exists across Movebank, ATN and OTN. It covers a global study catalog plus merged, QC-flagged tracks and detections for the US Atlantic coast.

**Architecture:**
- **Connectors.** One Python connector per source writes records exactly as received into a PostGIS `raw` schema.
- **Mappers.** Pure functions turn raw records into a `canonical` schema based on the Movebank data model (study, individual, tag, deployment, event).
- **QC.** A pass flags low Argos location classes, impossible speeds and duplicates across sources. Nothing is deleted.
- **Serving.** FastAPI serves search and CSV export. Martin serves vector tiles from views in a `tiles` schema. A MapLibre page shows the map.

**Tech Stack:** Python 3.12 (uv), httpx, psycopg 3, typer, FastAPI, PostGIS 16-3.4 and Martin (Docker Compose), MapLibre GL 4.7.1, pytest + pytest-httpx.

**Design doc:** `docs/plans/2026-11-10-animalcentral-design.md` (approved).

---

## Facts verified before writing this plan (2026-11-10)

- **ATN ERDDAP: `https://atn.ioos.us/erddap`**
  - Holds 406 datasets. Most are one deployment each, named `atn_<ptt>_<species>_trajectory_<dates>`, with NC_GLOBAL attributes such as `animal_scientific_name`, `animal_id`, `ptt_id`, `deployment_start_datetime/lat/lon`, `license`, `citation`, `creator_name/email`.
  - Row variables include `time, latitude, longitude, type (Argos/User/...), location_class, error_radius`.
  - ERDDAP CSV output puts **units on line 2**. A query that matches nothing returns **HTTP 404**.
  - **Antimeridian quirk:** many Alaska seal datasets report a min/max longitude of roughly -180..180. A dataset bounding box alone cannot select by region, so row-level lat/lon constraints are needed.
  - **Atlantic content is thin.** It is essentially `stanford_import_ssm_public`: one multi-animal dataset of Stanford/TOPP tracklines from 2002–2018. Its rows have `genus, species, common_name, topp_id` and no `type` column; they are state-space-model output, not raw fixes.
- **OBIS: `https://api.obis.org/v3`**
  - The OTN node is `OTN-OBIS`, id `68f83ea7-69a7-44fd-be77-3c3afd6f3cf8`. It has 117 datasets, and `GET /dataset?nodeid=…&size=500` returns all of them.
  - Each dataset has `id, title, url, intellectualrights, citation, contacts[], extent (WKT), updated, records`.
  - `GET /occurrence` supports `datasetid`, `geometry` (WKT), `size`, `fields` (comma list) and `after` (last record `id`, for keyset paging).
  - There are about 1.5M OTN occurrences inside the pilot box. Each has `organismID` (the individual), `catalogNumber`, `eventDate` (`2020-10-02 22:07:21`), `samplingProtocol` (`acoustic detection`), `locality` (receiver station), `coordinateUncertaintyInMeters` and `license`. Records are subsampled to the first detection per hour.
- **Movebank: `https://www.movebank.org/movebank/service/direct-read`**
  - Returns **401 without login**. A free account (HTTP basic auth) is required.
  - Details still to verify in Task 1: field names, the license-acceptance handshake, and sensor type ids.
- **Local machine:** Docker 29 is installed, but Docker Desktop is not running. uv is not installed. The system Python is 3.14; the project pins 3.12 through uv.

---

### Task 0: Tooling and repo skeleton

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `.env.example`, `README.md`, `docker-compose.yml`, `db-init/01-test-db.sql`, `martin/martin.yaml`, `src/animalcentral/__init__.py`, `tests/__init__.py`, `tests/test_smoke_import.py`

**Step 1: Install uv and start Docker Desktop**

Run (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
Then open a new shell. Run: `uv --version`. Expected: `uv 0.x.y`.
Start Docker Desktop from the Start menu. Run: `docker info --format '{{.ServerVersion}}'`. Expected: a version number, not a pipe error.

**Step 2: Write `pyproject.toml`**

```toml
[project]
name = "animalcentral"
version = "0.1.0"
description = "One catalog and map for animal tracking data across Movebank, ATN and OTN."
requires-python = ">=3.12,<3.13"
dependencies = [
  "httpx>=0.27",
  "psycopg[binary]>=3.2",
  "typer>=0.12",
  "fastapi>=0.115",
  "uvicorn>=0.30",
]

[project.scripts]
animalcentral = "animalcentral.cli:app"

[dependency-groups]
dev = ["pytest>=8", "pytest-httpx>=0.30"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/animalcentral"]

[tool.pytest.ini_options]
testpaths = ["tests"]
markers = ["db: needs the test PostGIS database (docker compose up -d db)"]
```

**Step 3: Write the remaining skeleton files**

`.gitignore`:
```
.venv/
__pycache__/
*.pyc
.env
.pytest_cache/
```

`.env.example`:
```
DATABASE_URL=postgresql://animalcentral:animalcentral@localhost:5433/animalcentral
MOVEBANK_USER=
MOVEBANK_PASSWORD=
```

`docker-compose.yml`:
```yaml
services:
  db:
    image: postgis/postgis:16-3.4
    environment:
      POSTGRES_USER: animalcentral
      POSTGRES_PASSWORD: animalcentral
      POSTGRES_DB: animalcentral
    ports: ["5433:5432"]
    volumes:
      - pgdata:/var/lib/postgresql/data
      - ./db-init:/docker-entrypoint-initdb.d:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U animalcentral"]
      interval: 5s
      retries: 20
  martin:
    image: ghcr.io/maplibre/martin:v0.13.0
    command: ["--config", "/config/martin.yaml"]
    volumes: ["./martin:/config:ro"]
    ports: ["3000:3000"]
    depends_on:
      db: { condition: service_healthy }
    restart: unless-stopped
volumes:
  pgdata: {}
```

`db-init/01-test-db.sql`:
```sql
CREATE DATABASE animalcentral_test;
```

`martin/martin.yaml` is a placeholder for now; Task 18 fills it in:
```yaml
listen_addresses: "0.0.0.0:3000"
postgres:
  connection_string: "postgresql://animalcentral:animalcentral@db:5432/animalcentral"
  auto_publish: false
```

`src/animalcentral/__init__.py`:
```python
"""animalcentral: one catalog and map for animal tracking data."""
__version__ = "0.1.0"
```

`tests/__init__.py`: an empty file.

`tests/test_smoke_import.py`:
```python
import animalcentral


def test_package_imports():
    assert animalcentral.__version__ == "0.1.0"
```

`README.md`:
````markdown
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
````

**Step 4: Sync and run the smoke test**

Run: `uv python pin 3.12; uv sync; uv run pytest -q`
Expected: `1 passed`.

**Step 5: Start the database**

Run: `docker compose up -d db; docker compose ps`
Expected: `db` is `healthy` within about 30 s.

**Step 6: Commit**

```bash
git add -A
git commit -m "chore: project skeleton, uv, docker compose"
```

---

### Task 1: API spike (verify, record samples, write notes)

The goal is to confirm the details this plan assumes before code depends on them. No production code is written in this task.

**Files:**
- Create: `docs/spike-notes.md`
- Create: `scripts/spike.py` (throwaway helper; keep it in the repo for reference)

**Step 1: ATN.** Run each command and confirm the output matches **Facts verified** above:
```
curl -s "https://atn.ioos.us/erddap/info/stanford_import_ssm_public/index.csv" | head -3
curl -s -g "https://atn.ioos.us/erddap/tabledap/stanford_import_ssm_public.csv?time,latitude,longitude,genus,species,topp_id&longitude%3E=-82&longitude%3C=-65&latitude%3E=24&latitude%3C=46" | wc -l
```
Record in the notes:
- the header of the info CSV, expected `Row Type,Variable Name,Attribute Name,Data Type,Value`;
- the row count for Stanford inside the box.

**Step 2: OBIS.** Run `curl -s "https://api.obis.org/v3/occurrence?datasetid=6fbacc17-f209-4c77-ba30-312200edbfd7&size=2&fields=id,eventDate,samplingProtocol,locality"`. Record any `samplingProtocol` values other than `acoustic detection` that appear in a sample of 1,000 rows.

**Step 3: Movebank (needs Jake's account).** Ask Jake to create a free account at movebank.org and put the credentials in `.env`. Then use `scripts/spike.py` to:

```python
"""Throwaway Movebank probe. Usage: uv run --env-file .env python scripts/spike.py"""
import hashlib, os
import httpx

API = "https://www.movebank.org/movebank/service/direct-read"
auth = (os.environ["MOVEBANK_USER"], os.environ["MOVEBANK_PASSWORD"])
with httpx.Client(auth=auth, timeout=120) as c:
    studies = c.get(API, params={"entity_type": "study"}).text
    print(studies.splitlines()[0])                       # every study attribute name
    print(len(studies.splitlines()) - 1, "studies")
    print(c.get(API, params={"entity_type": "tag_type"}).text[:800])  # sensor type ids
    sid = input("public study id with download access in the Atlantic box: ")
    r = c.get(API, params={"entity_type": "event", "study_id": sid,
                           "attributes": "event_id,timestamp,location_long,location_lat,individual_local_identifier,tag_local_identifier,individual_taxon_canonical_name,sensor_type_id,argos_lc"})
    print(r.headers.get("content-type"), r.text[:300])
    if not r.text.startswith("event_id"):
        md5 = hashlib.md5(r.text.encode("utf-8")).hexdigest()
        r2 = c.get(API, params={"entity_type": "event", "study_id": sid, "license-md5": md5,
                                "attributes": "event_id,timestamp,location_long,location_lat"})
        print("after license:", r2.text[:300])
```

Record in the notes:
- (a) the study attribute names. Confirm that `id, name, license_type, main_location_lat, main_location_long, taxon_ids, timestamp_first_deployed_location, timestamp_last_deployed_location, principal_investigator_name, contact_person_name, citation, i_have_download_access, i_can_see_data, is_test, number_of_deployed_locations` all exist, and whether `taxon_ids` holds names.
- (b) the sensor type ids for gps, argos-doppler-shift, radio-transmitter and solar-geolocator.
- (c) the exact license handshake: what the first response looks like, and whether `license-md5` alone works or a cookie from the first call is also needed. `httpx.Client` keeps cookies.
- (d) the timestamp format.
- (e) the actual `license_type` values. The plan assumes `CC_0, CC_BY, CC_BY_NC, CUSTOM`.
- (f) whether `entity_type=event` returns only records inside deployments, or also pre-/post-deployment records. Movebank's collaboration guide warns about the latter. If they are included, request deployed records only, or add a QC flag.

**License acceptance — granted.** Jake gave his OK on 2026-11-10. The scope is accepting Movebank study licenses on his account for the pilot-region event pass (this spike, and `--accept-licenses` in Task 20). The connector stores every accepted license text in `ops.accepted_license`.

**Movebank's collaboration guide.** For published uses, Movebank asks that owners of public studies be contacted, even when their license does not require it. Studies with `CUSTOM` licenses may forbid passing their data on. The catalog therefore shows each study's contact, and export leaves out non-redistributable studies by default (Tasks 12 and 16).

**Step 4: Martin.** Run `docker pull ghcr.io/maplibre/martin:v0.13.0`. If that tag doesn't exist, choose the newest tag at least two weeks old from `https://github.com/maplibre/martin/releases` and update `docker-compose.yml`.

**Step 5: Correct the plan.** If any finding contradicts code in Tasks 7–18, fix the affected code in this plan file and note what changed in `docs/spike-notes.md`.
- If Movebank credentials aren't available yet, carry on. The Movebank fixtures in this plan are marked **synthetic** and match the documented format. Revisit Tasks 11–12 once the account exists.

**Step 6: Commit**

```bash
git add docs/spike-notes.md scripts/spike.py docs/plans/2026-11-10-animalcentral-phase1.md docker-compose.yml
git commit -m "docs: API spike notes"
```

---

### Task 2: Config and shared mapper helpers

**Files:**
- Create: `src/animalcentral/config.py`
- Create: `src/animalcentral/mappers/__init__.py` (empty)
- Create: `src/animalcentral/mappers/common.py`
- Test: `tests/test_common.py`

**Step 1: Write the failing tests**

```python
from datetime import datetime, timezone

import pytest

from animalcentral.config import bbox_wkt, in_bbox
from animalcentral.mappers.common import Mapped, contact, envelope_wkt, parse_ts, point_wkt, to_float

UTC = timezone.utc


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2011-06-18T03:37:50Z", datetime(2011, 6, 18, 3, 37, 50, tzinfo=UTC)),
        ("2008-08-14 18:00:00.000", datetime(2008, 8, 14, 18, 0, 0, tzinfo=UTC)),
        ("2020-10-02 22:07:21", datetime(2020, 10, 2, 22, 7, 21, tzinfo=UTC)),
        ("2020-10-02T18:07:21-04:00", datetime(2020, 10, 2, 22, 7, 21, tzinfo=UTC)),
    ],
)
def test_parse_ts_normalises_to_utc(raw, expected):
    assert parse_ts(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "NaN", "nan"])
def test_parse_ts_blank_is_none(raw):
    assert parse_ts(raw) is None


def test_parse_ts_rejects_time_ranges():
    with pytest.raises(ValueError):
        parse_ts("2020-10-02/2020-10-03")


def test_to_float():
    assert to_float("1029") == 1029.0
    assert to_float(12) == 12.0
    assert to_float("NaN") is None
    assert to_float("") is None
    assert to_float(None) is None


def test_point_wkt_validates_ranges():
    assert point_wkt(-76.5, 38.9) == "POINT(-76.5 38.9)"
    assert point_wkt("-76.5", "38.9") == "POINT(-76.5 38.9)"
    with pytest.raises(ValueError):
        point_wkt(-200, 10)
    with pytest.raises(ValueError):
        point_wkt(None, 10)


def test_envelope_wkt():
    assert envelope_wkt(-70, 40, -60, 45) == "POLYGON((-70.0 40.0,-60.0 40.0,-60.0 45.0,-70.0 45.0,-70.0 40.0))"
    assert envelope_wkt(-70, 40, -70, 40) == "POINT(-70.0 40.0)"
    assert envelope_wkt(None, 40, -60, 45) is None


def test_contact():
    assert contact("Peter Boveng", "peter@noaa.gov") == "Peter Boveng <peter@noaa.gov>"
    assert contact("", "a@b.org") == "a@b.org"
    assert contact(None, None) is None


def test_mapped_extend():
    a = Mapped(study=[{"uid": "s1"}])
    a.extend(Mapped(event=[{"uid": "e1"}]))
    assert a.study == [{"uid": "s1"}] and a.event == [{"uid": "e1"}]


def test_pilot_bbox_helpers():
    assert in_bbox(-76.4, 34.6)
    assert not in_bbox(-163.0, 66.6)
    assert bbox_wkt((-1, -2, 3, 4)) == "POLYGON((-1 -2,3 -2,3 4,-1 4,-1 -2))"
```

**Step 2: Run them to confirm they fail**

Run: `uv run pytest tests/test_common.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'animalcentral.config'`.

**Step 3: Implement**

`src/animalcentral/config.py`:
```python
"""Settings and fixed constants."""
from __future__ import annotations

import os

# Pilot region: US Atlantic coast, Gulf of Maine to the Florida Keys. (min_lon, min_lat, max_lon, max_lat)
PILOT_BBOX: tuple[float, float, float, float] = (-82.0, 24.0, -65.0, 46.0)

ATN_ERDDAP = "https://atn.ioos.us/erddap"
OBIS_API = "https://api.obis.org/v3"
OTN_NODE_ID = "68f83ea7-69a7-44fd-be77-3c3afd6f3cf8"  # "OTN-OBIS" node
MOVEBANK_API = "https://www.movebank.org/movebank/service/direct-read"

DEFAULT_MAX_SPEED_MPS = 50.0  # above this, a fix is implausible for nearly any tracked animal
DUP_WINDOW_SECONDS = 60
DUP_DISTANCE_M = 100.0


def database_url() -> str:
    return os.environ.get(
        "DATABASE_URL", "postgresql://animalcentral:animalcentral@localhost:5433/animalcentral"
    )


def movebank_credentials() -> tuple[str, str] | None:
    user, password = os.environ.get("MOVEBANK_USER"), os.environ.get("MOVEBANK_PASSWORD")
    return (user, password) if user and password else None


def in_bbox(lon: float, lat: float, bbox: tuple[float, float, float, float] = PILOT_BBOX) -> bool:
    return bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]


def bbox_wkt(bbox: tuple[float, float, float, float] = PILOT_BBOX) -> str:
    x0, y0, x1, y1 = bbox
    return f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))"
```

`src/animalcentral/mappers/common.py`:
```python
"""Pure helpers shared by all mappers. No database or network access here."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

Row = dict[str, Any]


@dataclass
class Mapped:
    """Canonical rows produced from one or more raw records."""

    study: list[Row] = field(default_factory=list)
    individual: list[Row] = field(default_factory=list)
    tag: list[Row] = field(default_factory=list)
    deployment: list[Row] = field(default_factory=list)
    event: list[Row] = field(default_factory=list)

    def extend(self, other: "Mapped") -> None:
        for name in ("study", "individual", "tag", "deployment", "event"):
            getattr(self, name).extend(getattr(other, name))


_BLANK = {"", "nan", "nat", "none", "null"}


def parse_ts(value: Any) -> datetime | None:
    """Parse a source timestamp and return it in UTC. Values without a zone are treated as UTC,
    which is what every phase-1 source documents."""
    if value is None:
        return None
    text = str(value).strip()
    if text.lower() in _BLANK:
        return None
    if "/" in text:
        raise ValueError(f"time range, not a single timestamp: {text!r}")
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if text.lower() in _BLANK:
        return None
    return float(text)


def point_wkt(lon: Any, lat: Any) -> str:
    x, y = to_float(lon), to_float(lat)
    if x is None or y is None:
        raise ValueError(f"missing coordinate: lon={lon!r} lat={lat!r}")
    if not (-180 <= x <= 180 and -90 <= y <= 90):
        raise ValueError(f"coordinate out of range: lon={x} lat={y}")
    return f"POINT({x} {y})"


def envelope_wkt(min_lon: Any, min_lat: Any, max_lon: Any, max_lat: Any) -> str | None:
    vals = [to_float(v) for v in (min_lon, min_lat, max_lon, max_lat)]
    if any(v is None for v in vals):
        return None
    x0, y0, x1, y1 = vals
    if x0 == x1 and y0 == y1:
        return point_wkt(x0, y0)
    return f"POLYGON(({x0} {y0},{x1} {y0},{x1} {y1},{x0} {y1},{x0} {y0}))"


def contact(name: str | None, email: str | None) -> str | None:
    name, email = (name or "").strip(), (email or "").strip()
    if name and email:
        return f"{name} <{email}>"
    return name or email or None


def require(value: Any, what: str) -> Any:
    if value is None or value == "":
        raise ValueError(f"missing {what}")
    return value
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_common.py -q`
Expected: all pass.

**Step 5: Commit**

```bash
git add src/animalcentral/config.py src/animalcentral/mappers tests/test_common.py
git commit -m "feat: config and shared mapper helpers"
```

---

### Task 3: HTTP client with retry and throttle

**Files:**
- Create: `src/animalcentral/http.py`
- Test: `tests/test_http.py`

**Step 1: Write the failing tests**

```python
import pytest

from animalcentral.http import Http, HttpError

URL = "https://x.test/a"


def make(**kw):
    return Http(sleep=lambda s: None, **kw)


def test_returns_successful_response(httpx_mock):
    httpx_mock.add_response(url=URL, text="ok")
    assert make().get(URL).text == "ok"


def test_retries_on_503_then_succeeds(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok")
    assert make().get(URL).text == "ok"


def test_gives_up_after_retries(httpx_mock):
    for _ in range(3):
        httpx_mock.add_response(url=URL, status_code=503)
    with pytest.raises(HttpError) as err:
        make(retries=2).get(URL)
    assert err.value.status == 503


def test_404_raises_immediately_with_status(httpx_mock):
    httpx_mock.add_response(url=URL, status_code=404, text="no rows")
    with pytest.raises(HttpError) as err:
        make().get(URL)
    assert err.value.status == 404


def test_throttle_waits_between_calls(httpx_mock):
    httpx_mock.add_response(url=URL, text="a")
    httpx_mock.add_response(url=URL, text="b")
    waits = []
    http = Http(sleep=waits.append, min_interval=5.0)
    http.get(URL)
    http.get(URL)
    assert waits and waits[0] > 4.0
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_http.py -q`
Expected: FAIL with `ModuleNotFoundError`.

**Step 3: Implement `src/animalcentral/http.py`**

```python
"""A small HTTP client: polite throttling, retries with backoff, clear errors."""
from __future__ import annotations

import time
from typing import Any, Callable

import httpx

RETRY_STATUS = {429, 500, 502, 503, 504}
USER_AGENT = "animalcentral/0.1 (research prototype)"


class HttpError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Http:
    def __init__(
        self,
        *,
        min_interval: float = 0.0,
        retries: int = 4,
        timeout: float = 120.0,
        auth: tuple[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._client = httpx.Client(
            timeout=timeout, auth=auth, follow_redirects=True, headers={"User-Agent": USER_AGENT}
        )
        self._min_interval = min_interval
        self._retries = retries
        self._sleep = sleep
        self._last: float | None = None

    def get(self, url: str, params: dict[str, Any] | None = None) -> httpx.Response:
        for attempt in range(self._retries + 1):
            if self._last is not None:
                wait = self._min_interval - (time.monotonic() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self._last = time.monotonic()
            try:
                resp = self._client.get(url, params=params)
            except httpx.TransportError as exc:
                if attempt == self._retries:
                    raise HttpError(f"GET {url} failed: {exc}") from exc
            else:
                if resp.status_code not in RETRY_STATUS:
                    if resp.status_code >= 400:
                        raise HttpError(
                            f"GET {resp.url} returned {resp.status_code}: {resp.text[:200]}", resp.status_code
                        )
                    return resp
                if attempt == self._retries:
                    raise HttpError(
                        f"GET {resp.url} returned {resp.status_code} after {attempt + 1} tries", resp.status_code
                    )
            self._sleep(2**attempt)
        raise AssertionError("unreachable")
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_http.py -q`
Expected: all pass. If pytest-httpx complains about responses that were never requested, check that each test uses every response it registers.

**Step 5: Commit**

```bash
git add src/animalcentral/http.py tests/test_http.py
git commit -m "feat: http client with retry and throttle"
```

---

### Task 4: Database schema and test database fixture

**Files:**
- Create: `src/animalcentral/schema.sql`
- Create: `src/animalcentral/db.py`
- Create: `tests/conftest.py`
- Test: `tests/test_schema.py`

**Step 1: Write the failing test**

`tests/conftest.py`:
```python
import os

import psycopg
import pytest
from psycopg.rows import dict_row

from animalcentral.db import apply_schema

TEST_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://animalcentral:animalcentral@localhost:5433/animalcentral_test"
)

TABLES = (
    "raw.record, raw.mapping_error, canonical.event, canonical.deployment, canonical.tag, "
    "canonical.individual, canonical.study, ops.ingest_run, ops.cursor, ops.accepted_license, ops.speed_limit"
)


@pytest.fixture(scope="session")
def _schema_conn():
    try:
        conn = psycopg.connect(TEST_URL, row_factory=dict_row, connect_timeout=3)
    except psycopg.OperationalError:
        if os.environ.get("REQUIRE_DB"):
            raise
        pytest.skip("test database not running: docker compose up -d db")
    conn.execute("drop schema if exists raw, canonical, ops, tiles cascade")
    conn.commit()
    apply_schema(conn)
    yield conn
    conn.close()


@pytest.fixture
def db(_schema_conn):
    conn = _schema_conn
    conn.rollback()
    conn.execute(f"truncate {TABLES} cascade")
    conn.commit()
    yield conn
    conn.rollback()
```

`tests/test_schema.py`:
```python
import pytest

from animalcentral.db import apply_schema

pytestmark = pytest.mark.db


def test_schema_creates_core_tables(db):
    names = {
        r["n"]
        for r in db.execute(
            "select table_schema || '.' || table_name as n from information_schema.tables "
            "where table_schema in ('raw','canonical','ops','tiles')"
        )
    }
    assert {"raw.record", "raw.mapping_error", "canonical.study", "canonical.event", "ops.ingest_run",
            "tiles.study_footprints"} <= names


def test_schema_is_idempotent(db):
    apply_schema(db)
    apply_schema(db)
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_schema.py -q`
Expected: FAIL with `ModuleNotFoundError: animalcentral.db`. (If the DB is not up you will see skips; run `docker compose up -d db` first.)

**Step 3: Implement**

`src/animalcentral/db.py`:
```python
"""Database connection and schema setup."""
from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from animalcentral.config import database_url

SCHEMA_SQL = Path(__file__).with_name("schema.sql")


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or database_url(), row_factory=dict_row)


def apply_schema(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
    conn.commit()
```

`src/animalcentral/schema.sql`:
```sql
create extension if not exists postgis;
create schema if not exists raw;
create schema if not exists canonical;
create schema if not exists ops;
create schema if not exists tiles;

-- ops: run bookkeeping -------------------------------------------------------
create table if not exists ops.ingest_run (
  id bigserial primary key,
  source text not null,
  step text not null,                      -- catalog | events | map | qc
  started_at timestamptz not null default now(),
  finished_at timestamptz,
  status text not null default 'running',  -- running | ok | failed
  records integer not null default 0,
  errors integer not null default 0,
  message text
);
create table if not exists ops.cursor (
  source text not null,
  key text not null,
  value text not null,
  updated_at timestamptz not null default now(),
  primary key (source, key)
);
create table if not exists ops.accepted_license (
  source text not null,
  study_id text not null,
  md5 text not null,
  terms text not null,
  accepted_at timestamptz not null default now(),
  primary key (source, study_id)
);
create table if not exists ops.speed_limit (
  scientific_name text primary key,
  max_mps double precision not null
);

-- raw: source records exactly as received ------------------------------------
create table if not exists raw.record (
  source text not null,
  kind text not null,
  source_key text not null,
  payload jsonb not null,
  fetched_at timestamptz not null default now(),
  run_id bigint references ops.ingest_run(id) on delete set null,
  primary key (source, kind, source_key)
);
create table if not exists raw.mapping_error (
  id bigserial primary key,
  source text not null,
  kind text not null,
  source_key text not null,
  error text not null,
  at timestamptz not null default now()
);

-- canonical: Movebank-style model ---------------------------------------------
create table if not exists canonical.study (
  uid text primary key,
  source text not null,
  source_study_id text not null,
  title text not null,
  contact text,
  license text,
  access text not null check (access in ('public_download', 'metadata_only')),
  taxa text[] not null default '{}',
  time_start timestamptz,
  time_end timestamptz,
  footprint geometry(Geometry, 4326),
  citation text,
  url text,
  redistributable boolean not null default true,  -- false: owner's custom terms; excluded from export by default
  updated_at timestamptz not null default now()
);
create table if not exists canonical.individual (
  uid text primary key,
  study_uid text not null references canonical.study(uid) on delete cascade,
  source_individual_id text not null,
  scientific_name text,
  taxon_key bigint,          -- GBIF backbone key; filled in a later phase
  sex text,
  life_stage text
);
create table if not exists canonical.tag (
  uid text primary key,
  source text not null,
  source_tag_id text not null,
  manufacturer text,
  model text,
  sensor_type text
);
create table if not exists canonical.deployment (
  uid text primary key,
  individual_uid text not null references canonical.individual(uid) on delete cascade,
  tag_uid text not null references canonical.tag(uid) on delete cascade,
  deploy_on timestamptz,
  deploy_off timestamptz
);
create table if not exists canonical.event (
  uid text primary key,
  deployment_uid text not null references canonical.deployment(uid) on delete cascade,
  study_uid text not null references canonical.study(uid) on delete cascade,
  ts timestamptz not null,
  geom geometry(Point, 4326) not null,
  sensor_type text not null,   -- gps | argos | acoustic | ssm | deployment | radio | light-level | other:<id>
  loc_quality text,            -- Argos class (3,2,1,0,A,B,Z) | gps | receiver | ssm | user
  loc_error_m double precision,
  scientific_name text,
  source text not null,
  source_record_id text not null,
  license text,
  qc_flags text[] not null default '{}',
  dup_of text,
  raw_ref text
);
create index if not exists event_geom_idx on canonical.event using gist (geom);
create index if not exists event_dep_ts_idx on canonical.event (deployment_uid, ts);
create index if not exists event_species_ts_idx on canonical.event (lower(scientific_name), ts);
create index if not exists event_study_idx on canonical.event (study_uid);
create index if not exists study_footprint_idx on canonical.study using gist (footprint);

-- tiles: what Martin serves ---------------------------------------------------
create or replace view tiles.study_footprints as
select uid, source, title, access,
       array_to_string(taxa, '|') as taxa,
       extract(epoch from time_start)::bigint as t_start,
       extract(epoch from time_end)::bigint as t_end,
       footprint as geom
from canonical.study
where footprint is not null;

create materialized view if not exists tiles.tracks as
select e.deployment_uid as uid,
       min(e.study_uid) as study_uid,
       min(e.source) as source,
       min(e.scientific_name) as scientific_name,
       min(e.sensor_type) as sensor_type,
       extract(epoch from min(e.ts))::bigint as t_start,
       extract(epoch from max(e.ts))::bigint as t_end,
       count(*)::int as n_points,
       ST_MakeLine(e.geom order by e.ts)::geometry(LineString, 4326) as geom
from canonical.event e
where e.sensor_type not in ('acoustic', 'deployment')
  and not (e.qc_flags && array['duplicate', 'speed', 'low_argos_class'])
group by e.deployment_uid
having count(*) > 1;

create materialized view if not exists tiles.receiver_detections as
select md5(e.study_uid || coalesce(e.scientific_name, '') || ST_AsText(e.geom)) as uid,
       e.study_uid,
       min(e.source) as source,
       e.scientific_name,
       count(*)::int as n_detections,
       count(distinct e.deployment_uid)::int as n_individuals,
       extract(epoch from min(e.ts))::bigint as t_start,
       extract(epoch from max(e.ts))::bigint as t_end,
       e.geom::geometry(Point, 4326) as geom
from canonical.event e
where e.sensor_type = 'acoustic' and not ('duplicate' = any(e.qc_flags))
group by e.study_uid, e.scientific_name, e.geom;
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_schema.py -q`
Expected: 2 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/schema.sql src/animalcentral/db.py tests/conftest.py tests/test_schema.py
git commit -m "feat: PostGIS schema (raw, canonical, ops, tiles)"
```

---

### Task 5: Run bookkeeping and raw store

**Files:**
- Create: `src/animalcentral/ops.py`
- Create: `src/animalcentral/raw.py`
- Test: `tests/test_raw_ops.py`

**Step 1: Write the failing tests**

```python
import pytest

from animalcentral.ops import finish_run, get_cursor, recent_runs, set_cursor, start_run
from animalcentral.raw import put_records

pytestmark = pytest.mark.db


def test_run_lifecycle(db):
    run_id = start_run(db, "atn", "catalog")
    finish_run(db, run_id, status="ok", records=5)
    (run,) = recent_runs(db)
    assert run["status"] == "ok" and run["records"] == 5 and run["finished_at"] is not None


def test_cursor_roundtrip(db):
    assert get_cursor(db, "atn", "events:x") is None
    set_cursor(db, "atn", "events:x", "2020-01-01")
    set_cursor(db, "atn", "events:x", "2021-01-01")
    assert get_cursor(db, "atn", "events:x") == "2021-01-01"


def test_put_records_upserts(db):
    run_id = start_run(db, "atn", "catalog")
    assert put_records(db, "atn", "dataset", [("d1", {"a": 1})], run_id) == 1
    put_records(db, "atn", "dataset", [("d1", {"a": 2})], run_id)
    db.commit()
    rows = db.execute("select payload from raw.record where source='atn'").fetchall()
    assert [r["payload"] for r in rows] == [{"a": 2}]
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_raw_ops.py -q`
Expected: FAIL (module not found).

**Step 3: Implement**

`src/animalcentral/ops.py`:
```python
"""Run bookkeeping (ops.ingest_run) and per-source cursors."""
from __future__ import annotations

import psycopg


def start_run(conn: psycopg.Connection, source: str, step: str) -> int:
    row = conn.execute(
        "insert into ops.ingest_run (source, step) values (%s, %s) returning id", (source, step)
    ).fetchone()
    conn.commit()
    return row["id"]


def finish_run(conn, run_id: int, *, status: str, records: int = 0, errors: int = 0, message: str | None = None) -> None:
    conn.execute(
        "update ops.ingest_run set finished_at = now(), status = %s, records = %s, errors = %s, message = %s "
        "where id = %s",
        (status, records, errors, message, run_id),
    )
    conn.commit()


def recent_runs(conn, limit: int = 30) -> list[dict]:
    return conn.execute(
        "select id, source, step, status, records, errors, message, started_at, finished_at "
        "from ops.ingest_run order by id desc limit %s",
        (limit,),
    ).fetchall()


def get_cursor(conn, source: str, key: str) -> str | None:
    row = conn.execute("select value from ops.cursor where source = %s and key = %s", (source, key)).fetchone()
    return row["value"] if row else None


def set_cursor(conn, source: str, key: str, value: str) -> None:
    conn.execute(
        "insert into ops.cursor (source, key, value) values (%s, %s, %s) "
        "on conflict (source, key) do update set value = excluded.value, updated_at = now()",
        (source, key, value),
    )
```

`src/animalcentral/raw.py`:
```python
"""Writes source records into raw.record exactly as received."""
from __future__ import annotations

from typing import Any, Iterable

import psycopg
from psycopg.types.json import Jsonb

UPSERT = (
    "insert into raw.record (source, kind, source_key, payload, run_id) values (%s, %s, %s, %s, %s) "
    "on conflict (source, kind, source_key) do update "
    "set payload = excluded.payload, fetched_at = now(), run_id = excluded.run_id"
)


def put_records(
    conn: psycopg.Connection, source: str, kind: str, records: Iterable[tuple[str, dict[str, Any]]], run_id: int | None
) -> int:
    rows = [(source, kind, key, Jsonb(payload), run_id) for key, payload in records]
    if rows:
        with conn.cursor() as cur:
            cur.executemany(UPSERT, rows)
    return len(rows)
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_raw_ops.py -q`
Expected: 3 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/ops.py src/animalcentral/raw.py tests/test_raw_ops.py
git commit -m "feat: run bookkeeping, cursors and raw store"
```

---

### Task 6: Canonical writer

**Files:**
- Create: `src/animalcentral/canonical.py`
- Create: `tests/factories.py`
- Test: `tests/test_canonical.py`

**Step 1: Write the failing tests**

`tests/factories.py` holds helpers that the QC, API and other tests reuse:
```python
from datetime import datetime, timedelta, timezone

from animalcentral.mappers.common import Mapped

T0 = datetime(2020, 6, 1, 12, 0, tzinfo=timezone.utc)


def study(uid="s1", source="atn", **kw):
    row = {"uid": uid, "source": source, "source_study_id": uid, "title": f"Study {uid}",
           "access": "public_download", "taxa": ["Caretta caretta"], "license": "CC-BY-4.0",
           "citation": f"Cite {uid}", "contact": "A Person <a@b.org>",
           "footprint": "POLYGON((-80 30,-70 30,-70 40,-80 40,-80 30))"}
    row.update(kw)
    return row


def track(study_uid="s1", source="atn", animal="a1", species="Caretta caretta"):
    """Individual + tag + deployment for one animal. Returns (Mapped, deployment_uid)."""
    ind, tag, dep = f"{study_uid}:{animal}", f"{study_uid}:{animal}:tag", f"{study_uid}:{animal}:dep"
    return Mapped(
        individual=[{"uid": ind, "study_uid": study_uid, "source_individual_id": animal, "scientific_name": species}],
        tag=[{"uid": tag, "source": source, "source_tag_id": animal, "sensor_type": "argos"}],
        deployment=[{"uid": dep, "individual_uid": ind, "tag_uid": tag}],
    ), dep


def event(uid, dep, lon, lat, minutes=0, study_uid="s1", source="atn", species="Caretta caretta",
          sensor="argos", lc="2"):
    return {"uid": uid, "deployment_uid": dep, "study_uid": study_uid, "ts": T0 + timedelta(minutes=minutes),
            "geom": f"POINT({lon} {lat})", "sensor_type": sensor, "loc_quality": lc, "scientific_name": species,
            "source": source, "source_record_id": uid, "license": "CC-BY-4.0"}
```

`tests/test_canonical.py`:
```python
import pytest

from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from tests.factories import event, study, track

pytestmark = pytest.mark.db


def test_write_inserts_and_upserts(db):
    m, dep = track()
    m.study.append(study())
    m.event.append(event("e1", dep, -75.0, 35.0))
    write(db, m)
    write(db, Mapped(study=[study(title="Renamed")]))
    db.commit()
    assert db.execute("select title from canonical.study").fetchone()["title"] == "Renamed"
    row = db.execute("select ST_AsText(geom) as g, ts from canonical.event").fetchone()
    assert row["g"] == "POINT(-75 35)"


def test_write_dedupes_within_batch(db):
    m, dep = track()
    m.study.append(study())
    m.event += [event("e1", dep, -75.0, 35.0), event("e1", dep, -75.5, 35.5)]
    write(db, m)
    db.commit()
    assert db.execute("select count(*) as n from canonical.event").fetchone()["n"] == 1
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_canonical.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/canonical.py`**

```python
"""Upserts mapper output into the canonical schema. QC columns are never written here."""
from __future__ import annotations

import psycopg

from animalcentral.mappers.common import Mapped

COLUMNS: dict[str, list[str]] = {
    "study": ["uid", "source", "source_study_id", "title", "contact", "license", "access", "taxa",
              "time_start", "time_end", "footprint", "citation", "url", "redistributable"],
    "individual": ["uid", "study_uid", "source_individual_id", "scientific_name", "taxon_key", "sex", "life_stage"],
    "tag": ["uid", "source", "source_tag_id", "manufacturer", "model", "sensor_type"],
    "deployment": ["uid", "individual_uid", "tag_uid", "deploy_on", "deploy_off"],
    "event": ["uid", "deployment_uid", "study_uid", "ts", "geom", "sensor_type", "loc_quality", "loc_error_m",
              "scientific_name", "source", "source_record_id", "license", "raw_ref"],
}
GEOMETRY_COLUMNS = {"footprint", "geom"}
ORDER = ("study", "individual", "tag", "deployment", "event")
DEFAULTS = {"taxa": [], "redistributable": True}


def _upsert_sql(table: str) -> str:
    cols = COLUMNS[table]
    values = ", ".join("ST_GeomFromText(%s, 4326)" if c in GEOMETRY_COLUMNS else "%s" for c in cols)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols[1:])
    if table == "study":
        updates += ", updated_at = now()"
    return (
        f"insert into canonical.{table} ({', '.join(cols)}) values ({values}) "
        f"on conflict (uid) do update set {updates}"
    )


def write(conn: psycopg.Connection, mapped: Mapped) -> None:
    with conn.cursor() as cur:
        for table in ORDER:
            unique = {row["uid"]: row for row in getattr(mapped, table)}.values()
            if unique:
                params = [tuple(row.get(c, DEFAULTS.get(c)) for c in COLUMNS[table]) for row in unique]
                cur.executemany(_upsert_sql(table), params)
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_canonical.py -q`
Expected: 2 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/canonical.py tests/factories.py tests/test_canonical.py
git commit -m "feat: canonical upsert writer"
```

---

### Task 7: ATN connector (ERDDAP)

**Files:**
- Create: `src/animalcentral/connectors/__init__.py` (empty)
- Create: `src/animalcentral/connectors/atn.py`
- Test: `tests/test_atn_connector.py`

**Step 1: Write the failing tests**

```python
import re

from animalcentral.connectors import atn
from animalcentral.http import Http

CATALOG_CSV = """datasetID,title,institution,minLongitude,maxLongitude,minLatitude,maxLatitude,minTime,maxTime,infoUrl
,,,degrees_east,degrees_east,degrees_north,degrees_north,UTC,UTC,
allDatasets,"* The List of All Active Datasets in this ERDDAP *",,,,,,,,
stanford_import_ssm_public,"IOOS ATN Trackline Database",ATN,-179.9715,179.9558,-82.44846,73.478,2002-01-12T05:00:00Z,2018-01-29T17:55:00Z,https://atn.ioos.us
"""

INFO_CSV = """Row Type,Variable Name,Attribute Name,Data Type,Value
attribute,NC_GLOBAL,license,String,"Free to use, no warranty"
attribute,NC_GLOBAL,citation,String,Stanford Block Lab
variable,time,,double,
variable,latitude,,float,
variable,longitude,,float,
variable,genus,,String,
variable,species,,String,
variable,topp_id,,int,
attribute,time,units,String,seconds since 1970-01-01T00:00:00Z
"""

ROWS_CSV = """time,latitude,longitude,genus,species,topp_id
UTC,degrees_north,degrees_east,,,
2002-01-12T05:00:00Z,34.5798,-76.423,Thunnus,thynnus,5102357
2002-01-13T05:00:00Z,34.574512,-76.514244,Thunnus,thynnus,5102357
"""


def http():
    return Http(sleep=lambda s: None)


def test_parse_erddap_csv_skips_units_row():
    rows = atn.parse_erddap_csv(ROWS_CSV)
    assert len(rows) == 2 and rows[0]["topp_id"] == "5102357"


def test_fetch_catalog_drops_alldatasets(httpx_mock):
    httpx_mock.add_response(url=re.compile(r".*/tabledap/allDatasets\.csv.*"), text=CATALOG_CSV)
    rows = atn.fetch_catalog(http())
    assert [r["datasetID"] for r in rows] == ["stanford_import_ssm_public"]


def test_fetch_info_reads_globals_and_variables(httpx_mock):
    httpx_mock.add_response(url=re.compile(r".*/info/stanford_import_ssm_public/index\.csv"), text=INFO_CSV)
    info = atn.fetch_info(http(), "stanford_import_ssm_public")
    assert info["attrs"]["license"] == "Free to use, no warranty"
    assert info["variables"] == ["time", "latitude", "longitude", "genus", "species", "topp_id"]


def test_events_url_requests_known_columns_and_encodes_bbox():
    url = atn.events_url("d1", ["time", "latitude", "longitude", "genus", "species", "topp_id", "depth"],
                         (-82.0, 24.0, -65.0, 46.0))
    assert url.startswith("https://atn.ioos.us/erddap/tabledap/d1.csv?time,latitude,longitude,genus,species,topp_id&")
    assert "longitude%3E=-82.0" in url and "latitude%3C=46.0" in url and "depth" not in url


def test_fetch_events_404_means_no_rows(httpx_mock):
    httpx_mock.add_response(url=re.compile(r".*/tabledap/d1\.csv.*"), status_code=404, text="no matching results")
    assert atn.fetch_events(http(), "d1", ["time", "latitude", "longitude"]) == []


def test_event_key_is_stable():
    row = {"time": "t", "latitude": "1", "longitude": "2"}
    assert atn.event_key("d1", row) == atn.event_key("d1", dict(reversed(list(row.items()))))


def test_bbox_overlap_handles_missing_and_wrapped():
    assert atn.overlaps({"minLongitude": "-179.9", "maxLongitude": "179.9", "minLatitude": "-80",
                         "maxLatitude": "70"}, (-82, 24, -65, 46))
    assert not atn.overlaps({"minLongitude": "-170", "maxLongitude": "-160", "minLatitude": "60",
                             "maxLatitude": "70"}, (-82, 24, -65, 46))
    assert atn.overlaps({"minLongitude": "NaN"}, (-82, 24, -65, 46))
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_atn_connector.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/connectors/atn.py`**

```python
"""ATN (IOOS Animal Telemetry Network) via ERDDAP at atn.ioos.us.

Each dataset is one deployment (atn_*) or a multi-animal product (stanford_import_ssm_public).
Events are requested with row-level lat/lon constraints, because dataset bounding boxes that
cross the antimeridian span nearly all longitudes.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
from urllib.parse import quote

import psycopg

from animalcentral.config import ATN_ERDDAP, PILOT_BBOX
from animalcentral.http import Http, HttpError
from animalcentral.mappers.common import to_float
from animalcentral.ops import get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)

CATALOG_VARS = "datasetID,title,institution,minLongitude,maxLongitude,minLatitude,maxLatitude,minTime,maxTime,infoUrl"
WANTED_VARS = ["time", "latitude", "longitude", "type", "location_class", "error_radius", "ptt",
               "genus", "species", "common_name", "topp_id"]


def parse_erddap_csv(text: str) -> list[dict[str, str]]:
    """ERDDAP .csv: header row, then a units row, then data."""
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    header = rows[0]
    return [dict(zip(header, r)) for r in rows[2:] if r]


def fetch_catalog(http: Http) -> list[dict[str, str]]:
    text = http.get(f"{ATN_ERDDAP}/tabledap/allDatasets.csv?{CATALOG_VARS}").text
    return [r for r in parse_erddap_csv(text) if r["datasetID"] != "allDatasets"]


def fetch_info(http: Http, dataset_id: str) -> dict:
    text = http.get(f"{ATN_ERDDAP}/info/{dataset_id}/index.csv").text
    attrs: dict[str, str] = {}
    variables: list[str] = []
    for row in csv.DictReader(io.StringIO(text)):
        if row["Row Type"] == "variable":
            variables.append(row["Variable Name"])
        elif row["Row Type"] == "attribute" and row["Variable Name"] == "NC_GLOBAL":
            attrs[row["Attribute Name"]] = row["Value"]
    return {"attrs": attrs, "variables": variables}


def events_url(dataset_id: str, variables: list[str], bbox=PILOT_BBOX) -> str:
    cols = [v for v in WANTED_VARS if v in variables]
    x0, y0, x1, y1 = (float(v) for v in bbox)
    constraints = quote(f"&longitude>={x0}&longitude<={x1}&latitude>={y0}&latitude<={y1}", safe="&=")
    return f"{ATN_ERDDAP}/tabledap/{dataset_id}.csv?{','.join(cols)}{constraints}"


def fetch_events(http: Http, dataset_id: str, variables: list[str], bbox=PILOT_BBOX) -> list[dict[str, str]]:
    try:
        text = http.get(events_url(dataset_id, variables, bbox)).text
    except HttpError as exc:
        if exc.status == 404:  # ERDDAP's answer to "no rows match"
            return []
        raise
    return parse_erddap_csv(text)


def event_key(dataset_id: str, row: dict) -> str:
    digest = hashlib.sha1(json.dumps(row, sort_keys=True).encode("utf-8")).hexdigest()[:20]
    return f"{dataset_id}:{digest}"


def overlaps(p: dict, bbox) -> bool:
    vals = [to_float(p.get(k)) for k in ("minLongitude", "minLatitude", "maxLongitude", "maxLatitude")]
    if any(v is None for v in vals):
        return True  # unknown extent: let the row-level query decide
    x0, y0, x1, y1 = vals
    return not (x1 < bbox[0] or x0 > bbox[2] or y1 < bbox[1] or y0 > bbox[3])


def ingest_catalog(conn: psycopg.Connection, http: Http, run_id: int) -> int:
    n = 0
    for row in fetch_catalog(http):
        ds = row["datasetID"]
        if get_cursor(conn, "atn", f"info:{ds}") == row.get("maxTime"):
            continue
        info = fetch_info(http, ds)
        put_records(conn, "atn", "dataset", [(ds, {**row, **info})], run_id)
        set_cursor(conn, "atn", f"info:{ds}", row.get("maxTime") or "")
        conn.commit()
        n += 1
    return n


def ingest_events(conn, http: Http, run_id: int, *, bbox=PILOT_BBOX, limit: int | None = None,
                  accept_licenses: bool = False) -> int:
    datasets = conn.execute(
        "select source_key, payload from raw.record where source = 'atn' and kind = 'dataset' order by source_key"
    ).fetchall()
    total = 0
    for d in datasets:
        ds, p = d["source_key"], d["payload"]
        if not overlaps(p, bbox) or get_cursor(conn, "atn", f"events:{ds}") == p.get("maxTime"):
            continue
        attrs = p.get("attrs", {})
        ctx = {"dataset_id": ds, "animal_id": attrs.get("animal_id", ""),
               "animal_scientific_name": attrs.get("animal_scientific_name", ""),
               "license": attrs.get("license", ""), "deploy_on": attrs.get("deployment_start_datetime", "")}
        rows = fetch_events(http, ds, p.get("variables", []), bbox)
        if limit is not None:
            rows = rows[: max(0, limit - total)]
        put_records(conn, "atn", "event", [(event_key(ds, r), {**r, **ctx}) for r in rows], run_id)
        set_cursor(conn, "atn", f"events:{ds}", p.get("maxTime") or "")
        conn.commit()
        total += len(rows)
        log.info("atn %s: %d rows in pilot box", ds, len(rows))
        if limit is not None and total >= limit:
            break
    return total
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_atn_connector.py -q`
Expected: 7 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/connectors tests/test_atn_connector.py
git commit -m "feat: ATN ERDDAP connector"
```

---

### Task 8: ATN mapper

**Files:**
- Create: `src/animalcentral/mappers/atn.py`
- Test: `tests/test_atn_mapper.py`

**Step 1: Write the failing tests**

```python
import pytest

from animalcentral.mappers import atn

SEAL = {
    "datasetID": "atn_38553_seal", "title": "Bearded seal location data", "minLongitude": "-168.2",
    "maxLongitude": "-160.1", "minLatitude": "60.1", "maxLatitude": "70.2", "minTime": "2011-06-18T03:00:00Z",
    "maxTime": "2012-03-14T03:00:00Z", "infoUrl": "https://atn.ioos.us/x",
    "attrs": {"animal_scientific_name": "Erignathus barbatus", "animal_id": "EB2011_3002",
              "creator_name": "Peter Boveng", "creator_email": "peter.boveng@noaa.gov", "license": "Free to use",
              "citation": "Boveng et al. 2024", "deployment_start_lon": "-163.0", "deployment_start_lat": "66.64"},
    "variables": ["time", "latitude", "longitude", "type", "location_class", "error_radius"],
}


def test_dataset_becomes_study():
    (s,) = atn.map_dataset("atn_38553_seal", SEAL).study
    assert s["uid"] == "atn:atn_38553_seal"
    assert s["taxa"] == ["Erignathus barbatus"]
    assert s["access"] == "public_download"
    assert s["contact"] == "Peter Boveng <peter.boveng@noaa.gov>"
    assert s["footprint"].startswith("POLYGON((-168.2 60.1")
    assert s["time_start"].year == 2011


def test_antimeridian_dataset_falls_back_to_deployment_point():
    p = {**SEAL, "minLongitude": "-179.9", "maxLongitude": "179.9"}
    (s,) = atn.map_dataset("x", p).study
    assert s["footprint"] == "POINT(-163.0 66.64)"


ARGOS = {"time": "2011-06-18T03:37:50Z", "latitude": "66.621", "longitude": "-162.987", "type": "Argos",
         "location_class": "1", "error_radius": "1029", "dataset_id": "atn_38553_seal",
         "animal_id": "EB2011_3002", "animal_scientific_name": "Erignathus barbatus", "license": "Free to use",
         "deploy_on": "2011-06-18T03:07:00Z"}


def test_argos_row():
    m = atn.map_event("atn_38553_seal:abc", ARGOS)
    (e,) = m.event
    assert e["sensor_type"] == "argos" and e["loc_quality"] == "1" and e["loc_error_m"] == 1029.0
    assert e["study_uid"] == "atn:atn_38553_seal"
    assert e["deployment_uid"] == "atn:atn_38553_seal:EB2011_3002:dep"
    assert e["geom"] == "POINT(-162.987 66.621)"
    assert m.individual[0]["scientific_name"] == "Erignathus barbatus"
    assert m.deployment[0]["deploy_on"].hour == 3


def test_user_row_is_deployment_location():
    (e,) = atn.map_event("k", {**ARGOS, "type": "User", "location_class": "nan", "error_radius": "NaN"}).event
    assert e["sensor_type"] == "deployment" and e["loc_quality"] == "user" and e["loc_error_m"] is None


def test_lowercase_argos_class_is_normalised():
    (e,) = atn.map_event("k", {**ARGOS, "location_class": "b"}).event
    assert e["loc_quality"] == "B"


STANFORD = {"latitude": "34.5798", "longitude": "-76.423", "time": "2002-01-12T05:00:00Z", "genus": "Thunnus",
            "species": "thynnus", "common_name": "Atlantic Bluefin Tuna", "topp_id": "5102357",
            "dataset_id": "stanford_import_ssm_public", "animal_id": "", "animal_scientific_name": "",
            "license": "Free", "deploy_on": ""}


def test_stanford_row_uses_row_level_animal_and_is_ssm():
    m = atn.map_event("stanford:abc", STANFORD)
    (e,) = m.event
    assert e["scientific_name"] == "Thunnus thynnus"
    assert e["sensor_type"] == "ssm" and e["loc_quality"] == "ssm"
    assert m.individual[0]["source_individual_id"] == "5102357"


def test_missing_time_raises():
    with pytest.raises(ValueError):
        atn.map_event("k", {**ARGOS, "time": ""})
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_atn_mapper.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/mappers/atn.py`**

```python
"""Maps ATN ERDDAP records to canonical rows."""
from __future__ import annotations

from animalcentral.mappers.common import Mapped, contact, envelope_wkt, parse_ts, point_wkt, require, to_float

SENSOR_BY_TYPE = {"argos": "argos", "gps": "gps", "fastgps": "gps", "user": "deployment"}


def map_dataset(key: str, p: dict) -> Mapped:
    a = p.get("attrs") or {}
    sci = a.get("animal_scientific_name") or None
    x0, x1 = to_float(p.get("minLongitude")), to_float(p.get("maxLongitude"))
    if x0 is not None and x1 is not None and x1 - x0 > 180:
        # Tracks crossing the antimeridian report a near-global longitude range. Use the deployment
        # point when there is one; otherwise the mapping runner fills the footprint from the events.
        lon, lat = to_float(a.get("deployment_start_lon")), to_float(a.get("deployment_start_lat"))
        footprint = point_wkt(lon, lat) if lon is not None and lat is not None else None
    else:
        footprint = envelope_wkt(x0, p.get("minLatitude"), x1, p.get("maxLatitude"))
    return Mapped(study=[{
        "uid": f"atn:{key}", "source": "atn", "source_study_id": key, "title": p.get("title") or key,
        "contact": contact(a.get("creator_name"), a.get("creator_email")), "license": a.get("license") or None,
        "access": "public_download", "taxa": [sci] if sci else [],
        "time_start": parse_ts(p.get("minTime")), "time_end": parse_ts(p.get("maxTime")),
        "footprint": footprint, "citation": a.get("citation") or None, "url": p.get("infoUrl") or None,
    }])


def map_event(key: str, p: dict) -> Mapped:
    ds = p["dataset_id"]
    study_uid = f"atn:{ds}"
    animal = p.get("topp_id") or p.get("animal_id") or p.get("ptt") or "unknown"
    if p.get("genus") and p.get("species"):
        sci = f"{p['genus']} {p['species']}"
    else:
        sci = p.get("animal_scientific_name") or None
    ind_uid, tag_uid, dep_uid = f"{study_uid}:{animal}", f"{study_uid}:{animal}:tag", f"{study_uid}:{animal}:dep"

    raw_type = (p.get("type") or "").strip().lower()
    # Rows with no fix type are state-space-model output (e.g. the Stanford trackline product).
    sensor = SENSOR_BY_TYPE.get(raw_type, raw_type) if raw_type else "ssm"
    lc = (p.get("location_class") or "").strip()
    if sensor == "argos":
        loc_quality = None if lc.lower() in ("", "nan") else lc.upper()
    elif sensor == "deployment":
        loc_quality = "user"
    else:
        loc_quality = sensor

    ts = require(parse_ts(p.get("time")), "time")
    return Mapped(
        individual=[{"uid": ind_uid, "study_uid": study_uid, "source_individual_id": animal, "scientific_name": sci}],
        tag=[{"uid": tag_uid, "source": "atn", "source_tag_id": p.get("ptt") or animal,
              "sensor_type": "argos" if sensor in ("argos", "deployment") else sensor}],
        deployment=[{"uid": dep_uid, "individual_uid": ind_uid, "tag_uid": tag_uid,
                     "deploy_on": parse_ts(p.get("deploy_on"))}],
        event=[{"uid": f"atn:{key}", "deployment_uid": dep_uid, "study_uid": study_uid, "ts": ts,
                "geom": point_wkt(p.get("longitude"), p.get("latitude")), "sensor_type": sensor,
                "loc_quality": loc_quality, "loc_error_m": to_float(p.get("error_radius")),
                "scientific_name": sci, "source": "atn", "source_record_id": key,
                "license": p.get("license") or None, "raw_ref": f"atn/event/{key}"}],
    )
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_atn_mapper.py -q`
Expected: 7 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/mappers/atn.py tests/test_atn_mapper.py
git commit -m "feat: ATN mapper"
```

---

### Task 9: OBIS/OTN connector

**Files:**
- Create: `src/animalcentral/connectors/obis.py`
- Test: `tests/test_obis_connector.py`

**Step 1: Write the failing tests**

```python
import re

from animalcentral.connectors import obis
from animalcentral.http import Http

OCC = re.compile(r"https://api\.obis\.org/v3/occurrence.*")


def http():
    return Http(sleep=lambda s: None)


def test_fetch_datasets(httpx_mock):
    httpx_mock.add_response(url=re.compile(r"https://api\.obis\.org/v3/dataset.*"),
                            json={"total": 1, "results": [{"id": "d1", "title": "T"}]})
    assert obis.fetch_datasets(http()) == [{"id": "d1", "title": "T"}]
    (req,) = httpx_mock.get_requests()
    assert req.url.params["nodeid"] == "68f83ea7-69a7-44fd-be77-3c3afd6f3cf8"


def test_iter_occurrences_pages_with_after(httpx_mock):
    httpx_mock.add_response(url=OCC, json={"results": [{"id": "a"}, {"id": "b"}]})
    httpx_mock.add_response(url=OCC, json={"results": [{"id": "c"}]})
    pages = list(obis.iter_occurrences(http(), "d1", page_size=2))
    assert [[r["id"] for r in p] for p in pages] == [["a", "b"], ["c"]]
    first, second = httpx_mock.get_requests()
    assert "after" not in first.url.params and second.url.params["after"] == "b"
    assert first.url.params["datasetid"] == "d1" and "POLYGON" in first.url.params["geometry"]


def test_extent_bbox():
    wkt = "POLYGON((-70.42767 42.84458,-59.03361 42.84458,-59.03361 47.03728,-70.42767 47.03728,-70.42767 42.84458))"
    assert obis.extent_bbox(wkt) == (-70.42767, 42.84458, -59.03361, 47.03728)
    assert obis.extent_bbox(None) is None
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_obis_connector.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/connectors/obis.py`**

```python
"""OTN acoustic detections, published to OBIS under the OTN-OBIS node."""
from __future__ import annotations

import logging
import re
from typing import Iterator

from animalcentral.config import OBIS_API, OTN_NODE_ID, PILOT_BBOX, bbox_wkt
from animalcentral.http import Http
from animalcentral.ops import get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)
SOURCE = "obis_otn"
OCC_FIELDS = ",".join([
    "id", "dataset_id", "eventDate", "decimalLongitude", "decimalLatitude", "scientificName", "organismID",
    "catalogNumber", "coordinateUncertaintyInMeters", "samplingProtocol", "license", "locality",
])
_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def fetch_datasets(http: Http) -> list[dict]:
    return http.get(f"{OBIS_API}/dataset", params={"nodeid": OTN_NODE_ID, "size": 1000}).json()["results"]


def iter_occurrences(http: Http, dataset_id: str, bbox=PILOT_BBOX, page_size: int = 10000) -> Iterator[list[dict]]:
    after = None
    while True:
        params = {"datasetid": dataset_id, "geometry": bbox_wkt(bbox), "size": page_size, "fields": OCC_FIELDS}
        if after:
            params["after"] = after
        page = http.get(f"{OBIS_API}/occurrence", params=params).json()["results"]
        if not page:
            return
        yield page
        if len(page) < page_size:
            return
        after = page[-1]["id"]


def extent_bbox(wkt: str | None) -> tuple[float, float, float, float] | None:
    if not wkt:
        return None
    nums = [float(n) for n in _NUM.findall(wkt)]
    xs, ys = nums[0::2], nums[1::2]
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _overlaps(ext, bbox) -> bool:
    if ext is None:
        return True
    return not (ext[2] < bbox[0] or ext[0] > bbox[2] or ext[3] < bbox[1] or ext[1] > bbox[3])


def ingest_catalog(conn, http: Http, run_id: int) -> int:
    datasets = fetch_datasets(http)
    put_records(conn, SOURCE, "dataset", [(d["id"], d) for d in datasets], run_id)
    conn.commit()
    return len(datasets)


def ingest_events(conn, http: Http, run_id: int, *, bbox=PILOT_BBOX, limit: int | None = None,
                  accept_licenses: bool = False) -> int:
    datasets = conn.execute(
        "select source_key, payload from raw.record where source = %s and kind = 'dataset' order by source_key",
        (SOURCE,),
    ).fetchall()
    total = 0
    for d in datasets:
        ds, p = d["source_key"], d["payload"]
        if not _overlaps(extent_bbox(p.get("extent")), bbox):
            continue
        if get_cursor(conn, SOURCE, f"events:{ds}") == (p.get("updated") or ""):
            continue
        for page in iter_occurrences(http, ds, bbox):
            if limit is not None:
                page = page[: max(0, limit - total)]
            total += put_records(conn, SOURCE, "occurrence", [(r["id"], r) for r in page], run_id)
            conn.commit()
            if limit is not None and total >= limit:
                return total
        set_cursor(conn, SOURCE, f"events:{ds}", p.get("updated") or "")
        conn.commit()
        log.info("obis_otn %s: done, %d occurrences so far", ds, total)
    return total
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_obis_connector.py -q`
Expected: 3 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/connectors/obis.py tests/test_obis_connector.py
git commit -m "feat: OBIS/OTN connector"
```

---

### Task 10: OTN mapper

**Files:**
- Create: `src/animalcentral/mappers/otn.py`
- Test: `tests/test_otn_mapper.py`

**Step 1: Write the failing tests**

```python
import pytest

from animalcentral.mappers import otn

DATASET = {
    "id": "6fbacc17-f209-4c77-ba30-312200edbfd7", "title": "SERC Juvenile Striped Bass Study",
    "url": "https://members.oceantrack.org/ipt/resource?r=x", "intellectualrights": "CC-BY 4.0",
    "citation": "SERC (2021)", "extent": "POLYGON((-77 38,-76 38,-76 39,-77 39,-77 38))",
    "contacts": [{"givenname": "Ocean Tracking Network", "surname": "Data Centre", "email": "otndc@dal.ca"}],
}

OCC = {
    "id": "00000c8e-d5cd-46e1-9981-d16e447a0c13", "dataset_id": "6fbacc17-f209-4c77-ba30-312200edbfd7",
    "eventDate": "2020-10-02 22:07:21", "decimalLongitude": -76.52863, "decimalLatitude": 38.88368,
    "scientificName": "Morone saxatilis", "organismID": "CBJUVSB-1318529-2020-07-21",
    "catalogNumber": "otn:ACT.SERC1:HIGHIS-VR2W-125168", "coordinateUncertaintyInMeters": 1000,
    "samplingProtocol": "acoustic detection", "license": "https://creativecommons.org/licenses/by/4.0/",
    "locality": "LINE\\ARRAY:SERC1, STATION:HIGHIS",
}


def test_dataset_becomes_study():
    (s,) = otn.map_dataset(DATASET["id"], DATASET).study
    assert s["uid"] == "obis_otn:6fbacc17-f209-4c77-ba30-312200edbfd7"
    assert s["contact"] == "Ocean Tracking Network Data Centre <otndc@dal.ca>"
    assert s["footprint"].startswith("POLYGON") and s["license"] == "CC-BY 4.0"


def test_acoustic_detection_is_located_at_receiver():
    m = otn.map_occurrence(OCC["id"], OCC)
    (e,) = m.event
    assert e["sensor_type"] == "acoustic" and e["loc_quality"] == "receiver" and e["loc_error_m"] == 1000.0
    assert e["source_record_id"] == "otn:ACT.SERC1:HIGHIS-VR2W-125168"
    assert e["ts"].hour == 22
    assert m.individual[0]["source_individual_id"] == "CBJUVSB-1318529-2020-07-21"
    assert m.tag[0]["sensor_type"] == "acoustic"


def test_missing_organism_goes_to_unknown_individual():
    m = otn.map_occurrence("x", {**OCC, "organismID": None})
    assert m.individual[0]["uid"].endswith(":unknown")


def test_release_record_is_deployment():
    (e,) = otn.map_occurrence("x", {**OCC, "samplingProtocol": "tracking tags"}).event
    assert e["sensor_type"] == "deployment" and e["loc_quality"] == "user"


def test_date_range_is_rejected():
    with pytest.raises(ValueError):
        otn.map_occurrence("x", {**OCC, "eventDate": "2020-10-02/2020-10-03"})
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_otn_mapper.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/mappers/otn.py`**

```python
"""Maps OBIS (OTN node) datasets and occurrences to canonical rows."""
from __future__ import annotations

from animalcentral.mappers.common import Mapped, contact, parse_ts, point_wkt, require, to_float

SOURCE = "obis_otn"
_GEOMETRY_PREFIXES = ("POLYGON", "MULTIPOLYGON", "POINT")


def map_dataset(key: str, p: dict) -> Mapped:
    c = (p.get("contacts") or [{}])[0] or {}
    name = " ".join(x for x in (c.get("givenname"), c.get("surname")) if x) or c.get("organization")
    extent = p.get("extent")
    footprint = extent if extent and extent.strip().upper().startswith(_GEOMETRY_PREFIXES) else None
    return Mapped(study=[{
        "uid": f"{SOURCE}:{key}", "source": SOURCE, "source_study_id": key, "title": p.get("title") or key,
        "contact": contact(name, c.get("email")), "license": p.get("intellectualrights") or None,
        "access": "public_download", "taxa": [], "footprint": footprint,
        "citation": p.get("citation") or None, "url": p.get("url") or None,
    }])


def _sensor(protocol: str) -> tuple[str, str | None]:
    text = protocol.lower()
    if not text or "acoustic" in text:
        return "acoustic", "receiver"
    if text == "tracking tags" or "release" in text or "tagging" in text:  # OTN release records say "tracking tags"
        return "deployment", "user"
    return text, None


def map_occurrence(key: str, p: dict) -> Mapped:
    study_uid = f"{SOURCE}:{p['dataset_id']}"
    animal = p.get("organismID") or "unknown"
    ind_uid, tag_uid, dep_uid = f"{study_uid}:{animal}", f"{study_uid}:{animal}:tag", f"{study_uid}:{animal}:dep"
    sensor, loc_quality = _sensor(p.get("samplingProtocol") or "")
    sci = p.get("scientificName") or None
    ts = require(parse_ts(p.get("eventDate")), "eventDate")
    return Mapped(
        individual=[{"uid": ind_uid, "study_uid": study_uid, "source_individual_id": animal, "scientific_name": sci}],
        tag=[{"uid": tag_uid, "source": SOURCE, "source_tag_id": animal, "sensor_type": "acoustic"}],
        deployment=[{"uid": dep_uid, "individual_uid": ind_uid, "tag_uid": tag_uid}],
        event=[{"uid": f"{SOURCE}:{key}", "deployment_uid": dep_uid, "study_uid": study_uid, "ts": ts,
                "geom": point_wkt(p.get("decimalLongitude"), p.get("decimalLatitude")), "sensor_type": sensor,
                "loc_quality": loc_quality, "loc_error_m": to_float(p.get("coordinateUncertaintyInMeters")),
                "scientific_name": sci, "source": SOURCE, "source_record_id": p.get("catalogNumber") or key,
                "license": p.get("license") or None, "raw_ref": f"{SOURCE}/occurrence/{key}"}],
    )
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_otn_mapper.py -q`
Expected: 5 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/mappers/otn.py tests/test_otn_mapper.py
git commit -m "feat: OTN mapper"
```

---

### Task 11: Movebank connector

Revisit this task after Task 1, step 3. If the spike showed different field names, a different sensor id or a different license handshake, change the code and tests here to match. The fixtures below are **synthetic**: they follow Movebank's documented CSV layout but are not copied from a real study.

**Files:**
- Create: `src/animalcentral/connectors/movebank.py`
- Test: `tests/test_movebank_connector.py`

**Step 1: Write the failing tests**

```python
import hashlib
import re

import pytest

from animalcentral.connectors import movebank
from animalcentral.http import Http

API = re.compile(r"https://www\.movebank\.org/movebank/service/direct-read.*")
LICENSE = "<html><body>License terms: cite the study owner (synthetic fixture)</body></html>"
EVENTS = (
    "event_id,timestamp,location_long,location_lat,individual_local_identifier,tag_local_identifier,"
    "individual_taxon_canonical_name,sensor_type_id,argos_lc\n"
    "101,2019-05-01 12:00:00.000,-75.1,39.2,osprey-1,tag-9,Pandion haliaetus,653,\n"
    "102,2019-05-01 13:00:00.000,,,osprey-1,tag-9,Pandion haliaetus,653,\n"
    "103,2019-05-09 13:00:00.000,-58.0,-3.1,osprey-1,tag-9,Pandion haliaetus,653,\n"
)


def http():
    return Http(sleep=lambda s: None)


def test_fetch_events_accepts_license_when_allowed(httpx_mock):
    httpx_mock.add_response(url=API, text=LICENSE)
    httpx_mock.add_response(url=API, text=EVENTS)
    accepted = []
    rows = movebank.fetch_events(http(), "42", accept_license=True, on_accept=lambda md5, t: accepted.append(md5))
    assert len(rows) == 3
    md5 = hashlib.md5(LICENSE.encode("utf-8")).hexdigest()
    assert accepted == [md5]
    assert httpx_mock.get_requests()[1].url.params["license-md5"] == md5


def test_fetch_events_refuses_license_by_default(httpx_mock):
    httpx_mock.add_response(url=API, text=LICENSE)
    with pytest.raises(movebank.LicenseNotAccepted):
        movebank.fetch_events(http(), "42", accept_license=False, on_accept=lambda *a: None)


def test_clip_rows_drops_empty_and_outside():
    rows = movebank.parse_csv(EVENTS)
    assert [r["event_id"] for r in movebank.clip_rows(rows, (-82, 24, -65, 46))] == ["101"]


@pytest.mark.parametrize("study, expected", [
    ({"i_have_download_access": "true", "is_test": "false", "main_location_long": "-75", "main_location_lat": "39",
      "number_of_deployed_locations": "1000"}, True),
    ({"i_have_download_access": "false", "is_test": "false", "main_location_long": "-75",
      "main_location_lat": "39"}, False),
    ({"i_have_download_access": "true", "is_test": "false", "main_location_long": "10",
      "main_location_lat": "50"}, False),
    ({"i_have_download_access": "true", "is_test": "true", "main_location_long": "-75",
      "main_location_lat": "39"}, False),
    ({"i_have_download_access": "true", "is_test": "false", "main_location_long": "-75", "main_location_lat": "39",
      "number_of_deployed_locations": "9000000"}, False),
])
def test_selected_for_events(study, expected):
    assert movebank.selected_for_events(study, (-82, 24, -65, 46), 2_000_000) is expected
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_movebank_connector.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/connectors/movebank.py`**

```python
"""Movebank REST (direct-read) connector. Needs a free movebank.org account.

Downloading a study's events may first return its license terms. They are accepted only when
--accept-licenses is given, and each acceptance is stored in ops.accepted_license.
"""
from __future__ import annotations

import csv
import hashlib
import io
import logging
from typing import Callable

from animalcentral.config import MOVEBANK_API, PILOT_BBOX, in_bbox
from animalcentral.http import Http
from animalcentral.mappers.common import to_float
from animalcentral.ops import get_cursor, set_cursor
from animalcentral.raw import put_records

log = logging.getLogger(__name__)
SOURCE = "movebank"
STUDY_ATTRS = [
    "id", "name", "license_type", "main_location_lat", "main_location_long", "taxon_ids",
    "timestamp_first_deployed_location", "timestamp_last_deployed_location", "principal_investigator_name",
    "contact_person_name", "citation", "i_have_download_access", "i_can_see_data", "is_test",
    "number_of_deployed_locations",
]
EVENT_ATTRS = [
    "event_id", "timestamp", "location_long", "location_lat", "individual_local_identifier",
    "tag_local_identifier", "individual_taxon_canonical_name", "sensor_type_id", "argos_lc",
]


class LicenseNotAccepted(RuntimeError):
    pass


def parse_csv(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def _has_column(text: str, column: str) -> bool:
    first = text.split("\n", 1)[0]
    return column in [c.strip().strip('"') for c in first.split(",")]


def fetch_studies(http: Http) -> list[dict[str, str]]:
    text = http.get(MOVEBANK_API, params={"entity_type": "study", "attributes": ",".join(STUDY_ATTRS)}).text
    return parse_csv(text)


def fetch_events(http: Http, study_id: str, *, accept_license: bool,
                 on_accept: Callable[[str, str], None]) -> list[dict[str, str]]:
    params = {"entity_type": "event", "study_id": study_id, "attributes": ",".join(EVENT_ATTRS)}
    text = http.get(MOVEBANK_API, params=params).text
    if not _has_column(text, "event_id"):  # Movebank returned license terms instead of data
        if not accept_license:
            raise LicenseNotAccepted(study_id)
        md5 = hashlib.md5(text.encode("utf-8")).hexdigest()
        on_accept(md5, text)
        text = http.get(MOVEBANK_API, params={**params, "license-md5": md5}).text
        if not _has_column(text, "event_id"):
            raise RuntimeError(f"Movebank study {study_id}: license accepted but no data returned")
    return parse_csv(text)


def clip_rows(rows: list[dict], bbox) -> list[dict]:
    out = []
    for r in rows:
        lon, lat = to_float(r.get("location_long")), to_float(r.get("location_lat"))
        if lon is not None and lat is not None and in_bbox(lon, lat, bbox):
            out.append(r)
    return out


def selected_for_events(s: dict, bbox, max_locations: int) -> bool:
    if str(s.get("i_have_download_access")).lower() != "true" or str(s.get("is_test")).lower() == "true":
        return False
    lon, lat = to_float(s.get("main_location_long")), to_float(s.get("main_location_lat"))
    if lon is None or lat is None or not in_bbox(lon, lat, bbox):
        return False
    n = to_float(s.get("number_of_deployed_locations"))
    return n is None or n <= max_locations


def ingest_catalog(conn, http: Http, run_id: int) -> int:
    studies = fetch_studies(http)
    put_records(conn, SOURCE, "study", [(s["id"], s) for s in studies], run_id)
    conn.commit()
    return len(studies)


def ingest_events(conn, http: Http, run_id: int, *, bbox=PILOT_BBOX, limit: int | None = None,
                  accept_licenses: bool = False, max_locations: int = 2_000_000) -> int:
    studies = [r["payload"] for r in conn.execute(
        "select payload from raw.record where source = %s and kind = 'study' order by source_key", (SOURCE,))]
    total, needs_license = 0, []
    for s in (s for s in studies if selected_for_events(s, bbox, max_locations)):
        sid, marker = s["id"], s.get("timestamp_last_deployed_location") or ""
        if marker and get_cursor(conn, SOURCE, f"events:{sid}") == marker:
            continue  # unchanged since the last complete fetch (an empty marker never counts)

        def remember(md5: str, terms: str, sid: str = sid) -> None:
            conn.execute(
                "insert into ops.accepted_license (source, study_id, md5, terms) values (%s, %s, %s, %s) "
                "on conflict (source, study_id) do update set md5 = excluded.md5, terms = excluded.terms, "
                "accepted_at = now()", (SOURCE, sid, md5, terms))

        try:
            rows = fetch_events(http, sid, accept_license=accept_licenses, on_accept=remember)
        except LicenseNotAccepted:
            needs_license.append(sid)
            continue
        fetched = clip_rows(rows, bbox)
        rows = fetched if limit is None else fetched[: max(0, limit - total)]
        ctx = {"study_id": sid, "license": s.get("license_type") or ""}
        total += put_records(conn, SOURCE, "event", [(r["event_id"], {**r, **ctx}) for r in rows], run_id)
        if marker and len(rows) == len(fetched):  # only a complete fetch advances the cursor
            set_cursor(conn, SOURCE, f"events:{sid}", marker)
        conn.commit()
        if limit is not None and total >= limit:
            break
    if needs_license:
        log.warning("%d Movebank studies need their license accepted (rerun with --accept-licenses): %s",
                    len(needs_license), ", ".join(needs_license[:20]))
    return total
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_movebank_connector.py -q`
Expected: 8 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/connectors/movebank.py tests/test_movebank_connector.py
git commit -m "feat: Movebank connector with opt-in license acceptance"
```

---

### Task 12: Movebank mapper

**Files:**
- Create: `src/animalcentral/mappers/movebank.py`
- Test: `tests/test_movebank_mapper.py`

**Step 1: Write the failing tests**

```python
from animalcentral.mappers import movebank

STUDY = {"id": "42", "name": "Osprey migration (synthetic fixture)", "license_type": "CC_BY",
         "main_location_lat": "39.2", "main_location_long": "-75.1", "taxon_ids": "Pandion haliaetus",
         "timestamp_first_deployed_location": "2019-05-01 12:00:00.000",
         "timestamp_last_deployed_location": "2019-09-01 12:00:00.000", "principal_investigator_name": "R. Bierregaard",
         "contact_person_name": "", "citation": "Synthetic citation", "i_have_download_access": "true"}


def test_study_with_download_access():
    (s,) = movebank.map_study("42", STUDY).study
    assert s["uid"] == "movebank:42" and s["access"] == "public_download"
    assert s["footprint"] == "POINT(-75.1 39.2)" and s["taxa"] == ["Pandion haliaetus"]
    assert s["contact"] == "R. Bierregaard"
    assert "movebank.org" in s["url"]
    assert s["redistributable"] is True


def test_custom_license_is_not_redistributable():
    (s,) = movebank.map_study("44", {**STUDY, "license_type": "CUSTOM"}).study
    assert s["redistributable"] is False


def test_study_without_access_is_metadata_only():
    (s,) = movebank.map_study("43", {**STUDY, "id": "43", "i_have_download_access": "false",
                                     "main_location_lat": "", "main_location_long": ""}).study
    assert s["access"] == "metadata_only" and s["footprint"] is None


EVENT = {"event_id": "101", "timestamp": "2019-05-01 12:00:00.000", "location_long": "-75.1",
         "location_lat": "39.2", "individual_local_identifier": "osprey-1", "tag_local_identifier": "tag-9",
         "individual_taxon_canonical_name": "Pandion haliaetus", "sensor_type_id": "653", "argos_lc": "",
         "study_id": "42", "license": "CC_BY"}


def test_gps_event():
    m = movebank.map_event("101", EVENT)
    (e,) = m.event
    assert e["sensor_type"] == "gps" and e["loc_quality"] == "gps"
    assert e["deployment_uid"] == "movebank:42:dep:osprey-1:tag-9"
    assert m.tag[0]["uid"] == "movebank:42:tag:tag-9"


def test_argos_event_keeps_class():
    (e,) = movebank.map_event("102", {**EVENT, "sensor_type_id": "82798", "argos_lc": "a"}).event
    assert e["sensor_type"] == "argos" and e["loc_quality"] == "A"


def test_unknown_sensor_is_kept_visible():
    (e,) = movebank.map_event("103", {**EVENT, "sensor_type_id": "999"}).event
    assert e["sensor_type"] == "other:999"
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_movebank_mapper.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/mappers/movebank.py`**

```python
"""Maps Movebank studies and events to canonical rows."""
from __future__ import annotations

from animalcentral.mappers.common import Mapped, parse_ts, point_wkt, require, to_float

SOURCE = "movebank"
# Movebank sensor_type_id values. Confirm these in Task 1 (entity_type=tag_type).
SENSOR_BY_ID = {"653": "gps", "82798": "argos", "673": "radio", "3886658": "light-level"}
# Licenses that allow passing the data on. CUSTOM means the owner's own terms, which may forbid it.
# CC_BY_NC allows only non-commercial reuse; revisit this if animalcentral becomes a commercial product.
OPEN_LICENSES = {"CC_0", "CC_BY", "CC_BY_NC"}


def map_study(key: str, p: dict) -> Mapped:
    access = "public_download" if str(p.get("i_have_download_access")).lower() == "true" else "metadata_only"
    lon, lat = to_float(p.get("main_location_long")), to_float(p.get("main_location_lat"))
    return Mapped(study=[{
        "uid": f"{SOURCE}:{key}", "source": SOURCE, "source_study_id": key, "title": p.get("name") or key,
        "contact": (p.get("contact_person_name") or p.get("principal_investigator_name") or None),
        "license": p.get("license_type") or None, "access": access,
        "taxa": [t.strip() for t in (p.get("taxon_ids") or "").split(",") if t.strip()],
        "time_start": parse_ts(p.get("timestamp_first_deployed_location")),
        "time_end": parse_ts(p.get("timestamp_last_deployed_location")),
        "footprint": point_wkt(lon, lat) if lon is not None and lat is not None else None,
        "citation": p.get("citation") or None,
        "url": f"https://www.movebank.org/cms/webapp?gwt_fragment=page=studies,path=study{key}",
        "redistributable": (p.get("license_type") or "").upper() in OPEN_LICENSES,
    }])


def map_event(key: str, p: dict) -> Mapped:
    study_uid = f"{SOURCE}:{p['study_id']}"
    ind = p.get("individual_local_identifier") or "unknown"
    tag = p.get("tag_local_identifier") or "unknown"
    ind_uid, tag_uid, dep_uid = f"{study_uid}:{ind}", f"{study_uid}:tag:{tag}", f"{study_uid}:dep:{ind}:{tag}"
    sensor_id = str(p.get("sensor_type_id") or "")
    sensor = SENSOR_BY_ID.get(sensor_id, f"other:{sensor_id}")
    lc = (p.get("argos_lc") or "").strip().upper()
    loc_quality = (lc or None) if sensor == "argos" else sensor
    sci = p.get("individual_taxon_canonical_name") or None
    return Mapped(
        individual=[{"uid": ind_uid, "study_uid": study_uid, "source_individual_id": ind, "scientific_name": sci}],
        tag=[{"uid": tag_uid, "source": SOURCE, "source_tag_id": tag, "sensor_type": sensor}],
        deployment=[{"uid": dep_uid, "individual_uid": ind_uid, "tag_uid": tag_uid}],
        event=[{"uid": f"{SOURCE}:{key}", "deployment_uid": dep_uid, "study_uid": study_uid,
                "ts": require(parse_ts(p.get("timestamp")), "timestamp"),
                "geom": point_wkt(p.get("location_long"), p.get("location_lat")), "sensor_type": sensor,
                "loc_quality": loc_quality, "loc_error_m": None, "scientific_name": sci, "source": SOURCE,
                "source_record_id": key, "license": p.get("license") or None,
                "raw_ref": f"{SOURCE}/event/{key}"}],
    )
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_movebank_mapper.py -q`
Expected: 6 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/mappers/movebank.py tests/test_movebank_mapper.py
git commit -m "feat: Movebank mapper"
```

---

### Task 13: Mapping runner (raw → canonical, quarantine, finalize)

**Files:**
- Create: `src/animalcentral/mapping.py`
- Test: `tests/test_mapping.py`

**Step 1: Write the failing tests**

```python
import pytest

from animalcentral.mapping import map_source
from animalcentral.raw import put_records

pytestmark = pytest.mark.db

DATASET = {"datasetID": "stanford_import_ssm_public", "title": "Stanford trackline", "minLongitude": "-179.9",
           "maxLongitude": "179.9", "minLatitude": "-80", "maxLatitude": "73", "minTime": "", "maxTime": "",
           "attrs": {"license": "Free"}, "variables": []}
ROW = {"latitude": "34.5798", "longitude": "-76.423", "time": "2002-01-12T05:00:00Z", "genus": "Thunnus",
       "species": "thynnus", "topp_id": "5102357", "dataset_id": "stanford_import_ssm_public",
       "animal_id": "", "animal_scientific_name": "", "license": "Free", "deploy_on": ""}


def test_map_source_writes_canonical_and_quarantines_bad_rows(db):
    put_records(db, "atn", "dataset", [("stanford_import_ssm_public", DATASET)], None)
    put_records(db, "atn", "event", [
        ("s:1", ROW),
        ("s:2", {**ROW, "time": "2002-01-13T05:00:00Z", "latitude": "34.6"}),
        ("s:bad", {**ROW, "time": "not a time"}),
    ], None)
    db.commit()

    ok, failed = map_source(db, "atn")

    assert (ok, failed) == (3, 1)  # 1 dataset + 2 events ok; 1 event quarantined
    assert db.execute("select count(*) n from canonical.event").fetchone()["n"] == 2
    err = db.execute("select source_key, error from raw.mapping_error").fetchone()
    assert err["source_key"] == "s:bad" and "ValueError" in err["error"]
    study = db.execute("select taxa, time_start, ST_GeometryType(footprint) g from canonical.study").fetchone()
    assert study["taxa"] == ["Thunnus thynnus"]          # filled from events by finalize
    assert study["time_start"] is not None and study["g"] == "ST_Polygon"


def test_remap_is_idempotent_and_clears_old_errors(db):
    put_records(db, "atn", "dataset", [("stanford_import_ssm_public", DATASET)], None)
    put_records(db, "atn", "event", [("s:bad", {**ROW, "time": "nope"})], None)
    db.commit()
    map_source(db, "atn")
    db.execute("delete from raw.record where source_key = 's:bad'")
    db.commit()
    assert map_source(db, "atn") == (1, 0)
    assert db.execute("select count(*) n from raw.mapping_error").fetchone()["n"] == 0
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_mapping.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/mapping.py`**

```python
"""Runs mappers over raw records, writes canonical rows, quarantines failures."""
from __future__ import annotations

from typing import Callable, Iterable

import psycopg

from animalcentral.canonical import write
from animalcentral.mappers import atn, movebank, otn
from animalcentral.mappers.common import Mapped

Mapper = Callable[[str, dict], Mapped]
MAPPERS: dict[str, list[tuple[str, Mapper]]] = {
    "atn": [("dataset", atn.map_dataset), ("event", atn.map_event)],
    "obis_otn": [("dataset", otn.map_dataset), ("occurrence", otn.map_occurrence)],
    "movebank": [("study", movebank.map_study), ("event", movebank.map_event)],
}
PAGE_SQL = (
    "select source_key, payload from raw.record where source = %s and kind = %s and source_key > %s "
    "order by source_key limit %s"
)
ERROR_SQL = "insert into raw.mapping_error (source, kind, source_key, error) values (%s, %s, %s, %s)"
FINALIZE_SQL = """
update canonical.study s set
  taxa = case when cardinality(s.taxa) = 0 then coalesce(agg.taxa, '{}') else s.taxa end,
  time_start = coalesce(s.time_start, agg.t0),
  time_end = coalesce(s.time_end, agg.t1),
  footprint = coalesce(s.footprint, agg.extent)
from (
  select study_uid,
         array_agg(distinct scientific_name) filter (where scientific_name is not null) as taxa,
         min(ts) as t0, max(ts) as t1, ST_SetSRID(ST_Extent(geom)::geometry, 4326) as extent
  from canonical.event group by study_uid
) agg
where agg.study_uid = s.uid
"""


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:1000]


def _merge(parts: Iterable[Mapped]) -> Mapped:
    out = Mapped()
    for m in parts:
        out.extend(m)
    return out


def map_source(conn: psycopg.Connection, source: str, batch_size: int = 5000) -> tuple[int, int]:
    """Map every raw record for `source`. Returns (records mapped, records quarantined)."""
    conn.execute("delete from raw.mapping_error where source = %s", (source,))
    ok = failed = 0
    for kind, fn in MAPPERS[source]:
        last = ""
        while True:
            rows = conn.execute(PAGE_SQL, (source, kind, last, batch_size)).fetchall()
            if not rows:
                break
            last = rows[-1]["source_key"]
            good: list[tuple[str, Mapped]] = []
            errors: list[tuple[str, str]] = []
            for r in rows:
                try:
                    good.append((r["source_key"], fn(r["source_key"], r["payload"])))
                except Exception as exc:  # any mapper failure is data, not a crash
                    errors.append((r["source_key"], _describe(exc)))
            try:
                with conn.transaction():
                    write(conn, _merge(m for _, m in good))
            except psycopg.Error:
                for key, m in good:  # find the rows the database rejected
                    try:
                        with conn.transaction():
                            write(conn, m)
                    except psycopg.Error as exc:
                        errors.append((key, _describe(exc)))
            if errors:
                with conn.cursor() as cur:
                    cur.executemany(ERROR_SQL, [(source, kind, k, e) for k, e in errors])
            ok += len(rows) - len(errors)
            failed += len(errors)
            conn.commit()
    conn.execute(FINALIZE_SQL)
    conn.commit()
    return ok, failed
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_mapping.py -q`
Expected: 2 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/mapping.py tests/test_mapping.py
git commit -m "feat: mapping runner with quarantine and study finalize"
```

---

### Task 14: QC flags

**Files:**
- Create: `src/animalcentral/qc.py`
- Test: `tests/test_qc.py`

**Step 1: Write the failing tests**

```python
import pytest

from animalcentral.canonical import write
from animalcentral.qc import run_qc
from tests.factories import event, study, track

pytestmark = pytest.mark.db


def flags(db):
    return {r["uid"]: (r["qc_flags"], r["dup_of"])
            for r in db.execute("select uid, qc_flags, dup_of from canonical.event")}


def seed(db, *tracks_and_events, studies=(("s1", "atn"),)):
    for uid, source in studies:
        write(db, type(track()[0])(study=[study(uid, source)]))
    for m in tracks_and_events:
        write(db, m)
    db.commit()


def test_low_argos_class_flagged(db):
    m, dep = track()
    m.event += [event("e1", dep, -75, 35, lc="B"), event("e2", dep, -75.01, 35, minutes=60, lc="2")]
    seed(db, m)
    run_qc(db)
    assert flags(db)["e1"][0] == ["low_argos_class"] and flags(db)["e2"][0] == []


def test_impossible_speed_flagged(db):
    m, dep = track()
    # 0.1 degree of longitude at 35N is about 9.1 km; covering that in 1 minute is about 150 m/s
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -74.9, 35.0, minutes=1)]
    seed(db, m)
    counts = run_qc(db)
    assert flags(db)["e2"][0] == ["speed"] and counts["speed"] == 1


def test_species_speed_limit_override(db):
    m, dep = track()
    # about 1.1 km in 1 minute is about 18 m/s: fine by default, too fast for a 5 m/s species limit
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.0, 35.01, minutes=1)]
    seed(db, m)
    run_qc(db)
    assert flags(db)["e2"][0] == []
    db.execute("insert into ops.speed_limit values ('Caretta caretta', 5)")
    db.commit()
    run_qc(db)
    assert flags(db)["e2"][0] == ["speed"]


def test_cross_source_duplicate_flagged(db):
    a, dep_a = track("s1", "atn")
    b, dep_b = track("s2", "movebank")
    a.event.append(event("atn:e1", dep_a, -75.0, 35.0, study_uid="s1", source="atn"))
    b.event.append(event("movebank:e1", dep_b, -75.0003, 35.0, minutes=0, study_uid="s2", source="movebank"))
    seed(db, a, b, studies=(("s1", "atn"), ("s2", "movebank")))
    run_qc(db)
    f = flags(db)
    assert f["movebank:e1"] == (["duplicate"], "atn:e1") and f["atn:e1"] == ([], None)


def test_same_source_is_not_a_duplicate(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.0, 35.0)]
    seed(db, m)
    run_qc(db)
    assert all("duplicate" not in v[0] for v in flags(db).values())


def test_qc_refreshes_tile_views(db):
    m, dep = track()
    m.event += [event("e1", dep, -75.0, 35.0), event("e2", dep, -75.01, 35.0, minutes=60)]
    seed(db, m)
    run_qc(db)
    assert db.execute("select n_points from tiles.tracks").fetchone()["n_points"] == 2
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_qc.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/qc.py`**

```python
"""Quality-control flags. Flags only; nothing is deleted.

v1 filters, kept simple on purpose:
- low_argos_class: Argos location class B or Z.
- speed: implied speed from the previous kept fix in the same deployment exceeds a limit
  (ops.speed_limit per species, else DEFAULT_MAX_SPEED_MPS). This simple filter can also flag the
  good fix that follows a bad one.
- duplicate: the same species in another source within DUP_WINDOW_SECONDS and DUP_DISTANCE_M.
  The record with the larger uid is flagged and points at the other in dup_of.
"""
from __future__ import annotations

import psycopg

from animalcentral.config import DEFAULT_MAX_SPEED_MPS, DUP_DISTANCE_M, DUP_WINDOW_SECONDS

RESET = "update canonical.event set qc_flags = '{}', dup_of = null where cardinality(qc_flags) > 0 or dup_of is not null"

LOW_ARGOS = """
update canonical.event set qc_flags = array_append(qc_flags, 'low_argos_class')
where sensor_type = 'argos' and loc_quality in ('B', 'Z')
"""

SPEED = """
with s as (
  select e.uid, e.scientific_name,
         ST_Distance(e.geom::geography, (lag(e.geom) over w)::geography) as d,
         extract(epoch from e.ts - lag(e.ts) over w) as dt
  from canonical.event e
  where not ('low_argos_class' = any(e.qc_flags))
  window w as (partition by e.deployment_uid order by e.ts)
)
update canonical.event e set qc_flags = array_append(e.qc_flags, 'speed')
from s left join ops.speed_limit l on lower(l.scientific_name) = lower(s.scientific_name)
where e.uid = s.uid and s.dt is not null
  and ((s.dt = 0 and s.d > 0) or (s.dt > 0 and s.d / s.dt > coalesce(l.max_mps, %(default)s)))
"""

DUPLICATE = """
update canonical.event e set dup_of = d.other, qc_flags = array_append(e.qc_flags, 'duplicate')
from (
  select distinct on (a.uid) a.uid, b.uid as other
  from canonical.event a
  join canonical.event b
    on b.source <> a.source
   and lower(b.scientific_name) = lower(a.scientific_name)
   and b.ts between a.ts - %(window)s::interval and a.ts + %(window)s::interval
   and ST_DWithin(a.geom::geography, b.geom::geography, %(dist)s)
   and b.uid < a.uid
  order by a.uid, b.uid
) d
where e.uid = d.uid
"""


def run_qc(conn: psycopg.Connection, default_max_speed: float = DEFAULT_MAX_SPEED_MPS) -> dict[str, int]:
    conn.execute(RESET)
    counts = {
        "low_argos_class": conn.execute(LOW_ARGOS).rowcount,
        "speed": conn.execute(SPEED, {"default": default_max_speed}).rowcount,
        "duplicate": conn.execute(
            DUPLICATE, {"window": f"{DUP_WINDOW_SECONDS} seconds", "dist": DUP_DISTANCE_M}
        ).rowcount,
    }
    conn.execute("refresh materialized view concurrently tiles.tracks")
    conn.execute("refresh materialized view concurrently tiles.receiver_detections")
    conn.commit()
    return counts
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_qc.py -q`
Expected: 6 passed. If `test_impossible_speed_flagged` also flags `e1`, check that the window's first row has `dt` null.

**Step 5: Commit**

```bash
git add src/animalcentral/qc.py tests/test_qc.py
git commit -m "feat: QC flags (Argos class, speed, cross-source duplicates)"
```

---

### Task 15: Sinks (CSV now, ThingsBoard later)

**Files:**
- Create: `src/animalcentral/sinks.py`
- Test: `tests/test_sinks.py`

**Step 1: Write the failing tests**

```python
import csv
import io
from datetime import datetime, timezone

from animalcentral.sinks import EXPORT_COLUMNS, CsvSink

ROW = {"uid": "atn:k", "ts": datetime(2020, 6, 1, 12, 0, 5, 250000, tzinfo=timezone.utc), "lon": -75.0,
       "lat": 35.0, "sensor_type": "argos", "scientific_name": "Caretta caretta", "individual_id": "a1",
       "tag_id": "t1", "study_title": "S", "source": "atn", "source_record_id": "k", "loc_quality": "2",
       "loc_error_m": None, "qc_flags": ["speed", "duplicate"], "dup_of": "x", "license": "CC-BY",
       "citation": "Cite"}


def test_csv_sink_writes_movebank_style_header_and_rows():
    buf = io.StringIO()
    assert CsvSink(buf).write([ROW]) == 1
    rows = list(csv.reader(io.StringIO(buf.getvalue())))
    assert rows[0] == [name for name, _ in EXPORT_COLUMNS]
    record = dict(zip(rows[0], rows[1]))
    assert record["timestamp"] == "2020-06-01 12:00:05.250"
    assert record["animalcentral:qc-flags"] == "speed|duplicate"
    assert record["license"] == "CC-BY" and record["animalcentral:location-error-m"] == ""


def test_csv_sink_writes_header_even_when_empty():
    buf = io.StringIO()
    assert CsvSink(buf).write([]) == 0
    assert buf.getvalue().startswith("event-id,timestamp")
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_sinks.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/sinks.py`**

```python
"""Where canonical events go. v1 has the CSV export; phase 2 adds a ThingsBoard sink
(one device per deployment, events posted as telemetry) that implements the same protocol."""
from __future__ import annotations

import csv
from datetime import datetime
from typing import Any, Iterable, Mapping, Protocol, TextIO

# (exported column name, key in the event row). Movebank attribute names where one exists.
EXPORT_COLUMNS = [
    ("event-id", "uid"), ("timestamp", "ts"), ("location-long", "lon"), ("location-lat", "lat"),
    ("sensor-type", "sensor_type"), ("individual-taxon-canonical-name", "scientific_name"),
    ("individual-local-identifier", "individual_id"), ("tag-local-identifier", "tag_id"),
    ("study-name", "study_title"), ("animalcentral:source", "source"),
    ("animalcentral:source-record-id", "source_record_id"), ("animalcentral:location-quality", "loc_quality"),
    ("animalcentral:location-error-m", "loc_error_m"), ("animalcentral:qc-flags", "qc_flags"),
    ("animalcentral:duplicate-of", "dup_of"), ("license", "license"), ("citation", "citation"),
]


class Sink(Protocol):
    def write(self, events: Iterable[Mapping[str, Any]]) -> int: ...


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # Movebank style, UTC
    if isinstance(value, (list, tuple)):
        return "|".join(str(v) for v in value)
    return str(value)


class CsvSink:
    def __init__(self, stream: TextIO):
        self._writer = csv.writer(stream, lineterminator="\n")

    def write(self, events: Iterable[Mapping[str, Any]]) -> int:
        self._writer.writerow([name for name, _ in EXPORT_COLUMNS])
        n = 0
        for e in events:
            self._writer.writerow([_cell(e.get(key)) for _, key in EXPORT_COLUMNS])
            n += 1
        return n
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_sinks.py -q`
Expected: 2 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/sinks.py tests/test_sinks.py
git commit -m "feat: sink protocol and CSV export sink"
```

---

### Task 16: HTTP API

**Files:**
- Create: `src/animalcentral/api.py`
- Create: `src/animalcentral/web/index.html` (placeholder: `<!doctype html><title>animalcentral</title>`; Task 18 replaces it)
- Test: `tests/test_api.py`

**Step 1: Write the failing tests**

```python
import csv
import io

import pytest
from fastapi.testclient import TestClient

from animalcentral.api import app, get_conn
from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from animalcentral.qc import run_qc
from tests.factories import event, study, track

pytestmark = pytest.mark.db


@pytest.fixture
def client(db):
    a, dep_a = track("atn:s1", "atn")
    a.study.append(study("atn:s1", "atn"))
    a.event += [event("atn:e1", dep_a, -75.0, 35.0, study_uid="atn:s1"),
                event("atn:e2", dep_a, -74.0, 36.0, minutes=600, study_uid="atn:s1")]
    write(db, a)
    write(db, Mapped(study=[study("movebank:9", "movebank", access="metadata_only", taxa=["Pandion haliaetus"],
                                  footprint="POINT(10 50)")]))
    db.commit()
    run_qc(db)
    app.dependency_overrides[get_conn] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_species_lists_catalog_taxa(client):
    assert client.get("/api/species").json() == ["Caretta caretta", "Pandion haliaetus"]


def test_studies_filters(client):
    assert {s["uid"] for s in client.get("/api/studies").json()} == {"atn:s1", "movebank:9"}
    assert [s["uid"] for s in client.get("/api/studies", params={"access": "metadata_only"}).json()] == ["movebank:9"]
    assert [s["uid"] for s in client.get("/api/studies", params={"bbox": "-82,24,-65,46"}).json()] == ["atn:s1"]
    assert [s["uid"] for s in client.get("/api/studies", params={"species": "pandion haliaetus"}).json()] == ["movebank:9"]
    assert [s["uid"] for s in client.get("/api/studies", params=[("source", "atn")]).json()] == ["atn:s1"]


def test_bad_bbox_is_422(client):
    assert client.get("/api/studies", params={"bbox": "nope"}).status_code == 422


def test_study_detail_and_404(client):
    body = client.get("/api/studies/atn:s1").json()
    assert body["n_events"] == 2 and body["license"] == "CC-BY-4.0" and body["footprint"]["type"] == "Polygon"
    assert client.get("/api/studies/nope").status_code == 404


def test_export_csv(client):
    resp = client.get("/api/export.csv", params={"study": "atn:s1"})
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(resp.text)))
    assert len(rows) == 2 and rows[0]["license"] == "CC-BY-4.0" and rows[0]["citation"] == "Cite atn:s1"


def test_export_skips_restricted_studies_unless_asked(client, db):
    db.execute("update canonical.study set redistributable = false where uid = 'atn:s1'")
    db.commit()
    assert len(list(csv.DictReader(io.StringIO(client.get("/api/export.csv").text)))) == 0
    resp = client.get("/api/export.csv", params={"include_restricted": "true"})
    assert len(list(csv.DictReader(io.StringIO(resp.text)))) == 2


def test_runs_and_static_page(client):
    assert client.get("/api/runs").status_code == 200
    assert "animalcentral" in client.get("/").text
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_api.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/api.py`**

```python
"""HTTP API plus the static map page."""
from __future__ import annotations

import io
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from animalcentral.db import connect
from animalcentral.ops import recent_runs
from animalcentral.sinks import CsvSink

WEB_DIR = Path(__file__).with_name("web")
app = FastAPI(title="animalcentral", version="0.1.0")

STUDY_COLUMNS = (
    "uid, source, title, access, taxa, time_start, time_end, license, contact, citation, url, redistributable, "
    "ST_AsGeoJSON(footprint)::json as footprint"
)
EXPORT_SQL = """
select e.uid, e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.sensor_type, e.scientific_name,
       i.source_individual_id as individual_id, t.source_tag_id as tag_id, s.title as study_title,
       e.source, e.source_record_id, e.loc_quality, e.loc_error_m, e.qc_flags, e.dup_of, e.license, s.citation
from canonical.event e
join canonical.deployment d on d.uid = e.deployment_uid
join canonical.individual i on i.uid = d.individual_uid
join canonical.tag t on t.uid = d.tag_uid
join canonical.study s on s.uid = e.study_uid
where {where}
order by e.study_uid, e.deployment_uid, e.ts
limit %(limit)s
"""


def get_conn():
    with connect() as conn:
        yield conn


def _bbox(value: str | None) -> dict | None:
    if not value:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in value.split(","))
    except ValueError:
        raise HTTPException(422, "bbox must be min_lon,min_lat,max_lon,max_lat")
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


@app.get("/api/species")
def species(conn=Depends(get_conn)) -> list[str]:
    rows = conn.execute("select distinct t as name from canonical.study, unnest(taxa) as t order by 1").fetchall()
    return [r["name"] for r in rows]


@app.get("/api/studies")
def studies(
    source: Annotated[list[str], Query()] = [],
    species: str | None = None,
    access: str | None = None,
    bbox: str | None = None,
    start: date | None = None,
    end: date | None = None,
    limit: int = Query(500, ge=1, le=5000),
    conn=Depends(get_conn),
):
    where, params = ["true"], {"limit": limit}
    if source:
        where.append("source = any(%(source)s)")
        params["source"] = source
    if species:
        where.append("exists (select 1 from unnest(taxa) t where lower(t) = lower(%(species)s))")
        params["species"] = species
    if access:
        where.append("access = %(access)s")
        params["access"] = access
    if (box := _bbox(bbox)) is not None:
        where.append("footprint && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)")
        params.update(box)
    if start:
        where.append("(time_end is null or time_end >= %(start)s)")
        params["start"] = start
    if end:
        where.append("(time_start is null or time_start <= %(end)s)")
        params["end"] = end
    sql = f"select {STUDY_COLUMNS} from canonical.study where {' and '.join(where)} order by title limit %(limit)s"
    return conn.execute(sql, params).fetchall()


@app.get("/api/studies/{uid:path}")
def study(uid: str, conn=Depends(get_conn)):
    row = conn.execute(f"select {STUDY_COLUMNS} from canonical.study where uid = %(uid)s", {"uid": uid}).fetchone()
    if row is None:
        raise HTTPException(404, f"No study with uid {uid}")
    stats = conn.execute(
        "select count(*) as n_events, count(distinct deployment_uid) as n_deployments, "
        "count(*) filter (where cardinality(qc_flags) > 0) as n_flagged "
        "from canonical.event where study_uid = %(uid)s", {"uid": uid}).fetchone()
    return {**row, **stats}


@app.get("/api/export.csv")
def export(
    study: str | None = None,
    source: Annotated[list[str], Query()] = [],
    species: str | None = None,
    bbox: str | None = None,
    start: date | None = None,
    end: date | None = None,
    include_flagged: bool = True,
    include_restricted: bool = False,
    limit: int = Query(500_000, ge=1, le=2_000_000),
    conn=Depends(get_conn),
):
    # Studies under the owner's custom terms are left out unless the caller asks for them explicitly.
    where, params = ["(s.redistributable or %(include_restricted)s)"], {"limit": limit,
                                                                        "include_restricted": include_restricted}
    if study:
        where.append("e.study_uid = %(study)s")
        params["study"] = study
    if source:
        where.append("e.source = any(%(source)s)")
        params["source"] = source
    if species:
        where.append("lower(e.scientific_name) = lower(%(species)s)")
        params["species"] = species
    if (box := _bbox(bbox)) is not None:
        where.append("e.geom && ST_MakeEnvelope(%(x0)s, %(y0)s, %(x1)s, %(y1)s, 4326)")
        params.update(box)
    if start:
        where.append("e.ts >= %(start)s")
        params["start"] = start
    if end:
        where.append("e.ts < %(end)s::date + 1")
        params["end"] = end
    if not include_flagged:
        where.append("cardinality(e.qc_flags) = 0")
    rows = conn.execute(EXPORT_SQL.format(where=" and ".join(where)), params).fetchall()
    buf = io.StringIO()
    CsvSink(buf).write(rows)
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="animalcentral-export.csv"'})


@app.get("/api/runs")
def runs(conn=Depends(get_conn)):
    errors = conn.execute(
        "select source, kind, count(*) as n from raw.mapping_error group by 1, 2 order by 1, 2").fetchall()
    return {"runs": recent_runs(conn), "mapping_errors": errors}


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
```

**Step 4: Run the tests**

Run: `uv run pytest tests/test_api.py -q`
Expected: 7 passed.

**Step 5: Commit**

```bash
git add src/animalcentral/api.py src/animalcentral/web/index.html tests/test_api.py
git commit -m "feat: API (species, studies, study detail, CSV export, runs)"
```

---

### Task 17: CLI

**Files:**
- Create: `src/animalcentral/cli.py`
- Test: `tests/test_cli.py`

**Step 1: Write the failing tests**

```python
import pytest
from typer.testing import CliRunner

from animalcentral import cli

pytestmark = pytest.mark.db
runner = CliRunner()


@pytest.fixture(autouse=True)
def use_test_db(db, monkeypatch):
    monkeypatch.setattr(cli, "connect", lambda: _NoClose(db))


class _NoClose:
    """Lets the CLI use the test connection inside `with` without closing it."""
    def __init__(self, conn):
        self.conn = conn
    def __enter__(self):
        return self.conn
    def __exit__(self, *exc):
        return False


def test_movebank_without_credentials_fails_alone(db, monkeypatch):
    monkeypatch.delenv("MOVEBANK_USER", raising=False)
    monkeypatch.delenv("MOVEBANK_PASSWORD", raising=False)
    result = runner.invoke(cli.app, ["ingest", "movebank", "--no-map"])
    assert result.exit_code == 0
    run = db.execute("select source, status, message from ops.ingest_run").fetchone()
    assert run["source"] == "movebank" and run["status"] == "failed" and "MOVEBANK_USER" in run["message"]


def test_unknown_source_is_rejected():
    result = runner.invoke(cli.app, ["ingest", "gbif"])
    assert result.exit_code != 0


def test_report_runs(db):
    assert runner.invoke(cli.app, ["report"]).exit_code == 0
```

**Step 2: Run the tests to confirm they fail**

Run: `uv run pytest tests/test_cli.py -q`
Expected: FAIL (module not found).

**Step 3: Implement `src/animalcentral/cli.py`**

```python
"""Command line: init-db, ingest, map, qc, report, serve."""
from __future__ import annotations

import logging
from typing import Callable

import typer

from animalcentral import config
from animalcentral.connectors import atn, movebank, obis
from animalcentral.db import apply_schema, connect
from animalcentral.http import Http
from animalcentral.mapping import map_source
from animalcentral.ops import finish_run, recent_runs, start_run
from animalcentral.qc import run_qc

app = typer.Typer(help="animalcentral: one catalog and map for animal tracking data.", no_args_is_help=True)
SOURCES = ("atn", "obis_otn", "movebank")
CONNECTORS = {"atn": atn, "obis_otn": obis, "movebank": movebank}


def _sources(name: str) -> tuple[str, ...]:
    if name == "all":
        return SOURCES
    if name not in SOURCES:
        raise typer.BadParameter(f"source must be one of {', '.join(SOURCES)} or all")
    return (name,)


def _http_for(source: str) -> Http:
    if source == "movebank":
        creds = config.movebank_credentials()
        if not creds:
            raise RuntimeError("Movebank needs MOVEBANK_USER and MOVEBANK_PASSWORD (a free movebank.org account)")
        return Http(min_interval=1.0, auth=creds)
    return Http(min_interval=0.2)


def _step(conn, source: str, step: str, fn: Callable[[int], tuple[int, int]]) -> bool:
    run_id = start_run(conn, source, step)
    try:
        records, errors = fn(run_id)
    except Exception as exc:  # one source failing must not stop the others
        conn.rollback()
        finish_run(conn, run_id, status="failed", message=f"{type(exc).__name__}: {exc}")
        typer.secho(f"{source} {step}: failed: {exc}", fg="red", err=True)
        return False
    finish_run(conn, run_id, status="ok", records=records, errors=errors)
    typer.echo(f"{source} {step}: {records} records" + (f", {errors} quarantined" if errors else ""))
    return True


@app.callback()
def _setup(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(levelname)s %(message)s")


@app.command("init-db")
def init_db() -> None:
    """Create or update the database schema."""
    with connect() as conn:
        apply_schema(conn)
    typer.echo("schema ready")


@app.command()
def ingest(
    source: str = typer.Argument("all", help="atn | obis_otn | movebank | all"),
    catalog: bool = typer.Option(True, "--catalog/--no-catalog", help="Fetch study metadata (global)."),
    events: bool = typer.Option(True, "--events/--no-events", help="Fetch events in the pilot region."),
    then_map: bool = typer.Option(True, "--map/--no-map", help="Map to canonical and run QC afterwards."),
    accept_licenses: bool = typer.Option(
        False, help="Accept each Movebank study's license on your account so its data can be downloaded. "
                    "Accepted terms are stored in ops.accepted_license."),
    limit: int | None = typer.Option(None, help="Cap events per source, for trial runs."),
) -> None:
    """Fetch from sources into the raw store, then map and run QC."""
    names = _sources(source)
    with connect() as conn:
        for name in names:
            try:
                http = _http_for(name)
            except RuntimeError as exc:
                run_id = start_run(conn, name, "catalog")
                finish_run(conn, run_id, status="failed", message=str(exc))
                typer.secho(f"{name}: skipped: {exc}", fg="red", err=True)
                continue
            module = CONNECTORS[name]
            if catalog:
                _step(conn, name, "catalog", lambda run_id: (module.ingest_catalog(conn, http, run_id), 0))
            if events:
                _step(conn, name, "events", lambda run_id: (module.ingest_events(
                    conn, http, run_id, limit=limit, accept_licenses=accept_licenses), 0))
            if then_map:
                _step(conn, name, "map", lambda run_id: map_source(conn, name))
        if then_map:
            _step(conn, "all", "qc", lambda run_id: (sum(run_qc(conn).values()), 0))


@app.command("map")
def map_cmd(source: str = typer.Argument("all")) -> None:
    """Re-map raw records to canonical without downloading again, then run QC."""
    with connect() as conn:
        for name in _sources(source):
            _step(conn, name, "map", lambda run_id: map_source(conn, name))
        _step(conn, "all", "qc", lambda run_id: (sum(run_qc(conn).values()), 0))


@app.command()
def qc() -> None:
    """Recompute QC flags and refresh the tile views."""
    with connect() as conn:
        for flag, n in run_qc(conn).items():
            typer.echo(f"{flag}: {n}")


@app.command()
def report() -> None:
    """Show recent runs and mapping errors per source."""
    with connect() as conn:
        for r in reversed(recent_runs(conn)):
            typer.echo(f"{r['started_at']:%Y-%m-%d %H:%M}  {r['source']:<9} {r['step']:<8} {r['status']:<7} "
                       f"records={r['records']:<8} errors={r['errors']:<6} {r['message'] or ''}")
        for e in conn.execute("select source, kind, count(*) as n from raw.mapping_error group by 1, 2"):
            typer.echo(f"mapping errors  {e['source']}/{e['kind']}: {e['n']}")


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the API and map page."""
    import uvicorn

    uvicorn.run("animalcentral.api:app", host=host, port=port)
```

**Step 4: Run the tests and then the whole suite**

Run: `uv run pytest tests/test_cli.py -q; uv run pytest -q`
Expected: all pass.

**Step 5: Commit**

```bash
git add src/animalcentral/cli.py tests/test_cli.py
git commit -m "feat: CLI (init-db, ingest, map, qc, report, serve)"
```

---

### Task 18: Martin tile config and map page

**Files:**
- Modify: `martin/martin.yaml`
- Modify: `src/animalcentral/web/index.html`
- Create: `src/animalcentral/web/app.js`, `src/animalcentral/web/style.css`

**Step 1: Write `martin/martin.yaml`**

```yaml
listen_addresses: "0.0.0.0:3000"
postgres:
  connection_string: "postgresql://animalcentral:animalcentral@db:5432/animalcentral"
  auto_publish: false
  tables:
    study_footprints:
      schema: tiles
      table: study_footprints
      srid: 4326
      geometry_column: geom
      geometry_type: GEOMETRY
      properties: { uid: text, source: text, title: text, access: text, taxa: text, t_start: int8, t_end: int8 }
    tracks:
      schema: tiles
      table: tracks
      srid: 4326
      geometry_column: geom
      geometry_type: LINESTRING
      properties: { uid: text, study_uid: text, source: text, scientific_name: text, sensor_type: text, t_start: int8, t_end: int8, n_points: int4 }
    receiver_detections:
      schema: tiles
      table: receiver_detections
      srid: 4326
      geometry_column: geom
      geometry_type: POINT
      properties: { uid: text, study_uid: text, source: text, scientific_name: text, n_detections: int4, n_individuals: int4, t_start: int8, t_end: int8 }
```

**Step 2: Check that Martin serves all three sources**

Run: `uv run animalcentral init-db; docker compose up -d martin; curl -s localhost:3000/catalog`
Expected: JSON listing `study_footprints`, `tracks`, `receiver_detections`. If Martin rejects the config (key names change between versions), check `docker compose logs martin` and the docs for the pinned version, then adjust.

**Step 3: Write `src/animalcentral/web/index.html`**

```html
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>animalcentral</title>
  <link rel="stylesheet" href="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css">
  <link rel="stylesheet" href="style.css">
</head>
<body>
  <aside id="panel">
    <h1>animalcentral</h1>
    <p class="sub">What is tracked here, across Movebank, ATN and OTN.</p>
    <label>Species <select id="species"><option value="">All species</option></select></label>
    <fieldset>
      <legend>Sources</legend>
      <label><input type="checkbox" name="source" value="movebank" checked> <span class="sw movebank"></span>Movebank</label>
      <label><input type="checkbox" name="source" value="atn" checked> <span class="sw atn"></span>ATN</label>
      <label><input type="checkbox" name="source" value="obis_otn" checked> <span class="sw obis_otn"></span>OTN (via OBIS)</label>
    </fieldset>
    <label>Studies
      <select id="access">
        <option value="">All studies</option>
        <option value="public_download">Data downloadable</option>
        <option value="metadata_only">Metadata only</option>
      </select>
    </label>
    <div class="row">
      <label>From year <input id="start" type="number" min="1980" max="2030" placeholder="any"></label>
      <label>To year <input id="end" type="number" min="1980" max="2030" placeholder="any"></label>
    </div>
    <a id="export" class="button" href="#">Download CSV for this view</a>
    <p class="legend">Solid outlines: data you can download. Dashed: metadata only (contact the owner).
      Lines: tracks. Dots: acoustic receivers that detected animals.</p>
  </aside>
  <div id="map"></div>
  <script src="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js"></script>
  <script src="app.js"></script>
</body>
</html>
```

**Step 4: Write `src/animalcentral/web/style.css`**

```css
:root { --ink: #13242b; --muted: #56676d; --paper: #f2f5f4; --rule: #c9d4d2; --accent: #0b6e6c; }
* { box-sizing: border-box; }
html, body { margin: 0; height: 100%; font: 14px/1.45 system-ui, sans-serif; color: var(--ink); }
body { display: grid; grid-template-columns: 300px 1fr; }
#panel { padding: 16px; background: var(--paper); border-right: 1px solid var(--rule); overflow-y: auto;
         display: flex; flex-direction: column; gap: 12px; }
#panel h1 { margin: 0; font-size: 20px; }
.sub, .legend { margin: 0; color: var(--muted); font-size: 12px; }
label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
fieldset label { flex-direction: row; align-items: center; gap: 6px; color: var(--ink); font-size: 13px; }
fieldset { border: 1px solid var(--rule); border-radius: 4px; display: flex; flex-direction: column; gap: 6px; }
select, input[type=number] { font: inherit; padding: 4px 6px; color: var(--ink); }
.row { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.button { display: block; text-align: center; padding: 8px; background: var(--accent); color: #fff;
          border-radius: 4px; text-decoration: none; }
.sw { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
.sw.movebank { background: #c2410c; } .sw.atn { background: #0369a1; } .sw.obis_otn { background: #15803d; }
#map { height: 100%; }
.popup h3 { margin: 0 0 4px; font-size: 14px; }
.popup dl { margin: 0; display: grid; grid-template-columns: auto 1fr; gap: 2px 8px; font-size: 12px; }
.popup dt { color: var(--muted); }
@media (max-width: 700px) { body { grid-template-columns: 1fr; grid-template-rows: auto 60vh; } }
```

**Step 5: Write `src/animalcentral/web/app.js`**

```js
const TILES = window.ANIMALCENTRAL_TILES || "http://localhost:3000";
const COLOR = ["match", ["get", "source"], "movebank", "#c2410c", "atn", "#0369a1", "obis_otn", "#15803d", "#6b7280"];
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const map = new maplibregl.Map({
  container: "map",
  style: {
    version: 8,
    sources: { osm: { type: "raster", tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"], tileSize: 256,
                      attribution: "© OpenStreetMap contributors" } },
    layers: [{ id: "osm", type: "raster", source: "osm" }],
  },
  center: [-74, 36],
  zoom: 4,
});

function filters() {
  const sources = [...document.querySelectorAll("input[name=source]:checked")].map((i) => i.value);
  const startYear = parseInt($("start").value, 10);
  const endYear = parseInt($("end").value, 10);
  return {
    sources, species: $("species").value, access: $("access").value,
    start: Number.isFinite(startYear) ? Date.UTC(startYear, 0, 1) / 1000 : null,
    end: Number.isFinite(endYear) ? Date.UTC(endYear + 1, 0, 1) / 1000 : null,
  };
}

function expression(kind, f) {
  const all = ["all", ["in", ["get", "source"], ["literal", f.sources]]];
  if (f.species) all.push(kind === "study" ? ["in", f.species, ["coalesce", ["get", "taxa"], ""]]
                                           : ["==", ["get", "scientific_name"], f.species]);
  if (kind === "study" && f.access) all.push(["==", ["get", "access"], f.access]);
  if (f.start !== null) all.push([">=", ["coalesce", ["get", "t_end"], 4102444800], f.start]);
  if (f.end !== null) all.push(["<", ["coalesce", ["get", "t_start"], 0], f.end]);
  return all;
}

const LAYERS = [
  ["study-fill", "study", ["==", ["geometry-type"], "Polygon"]],
  ["study-outline-download", "study", ["all", ["==", ["geometry-type"], "Polygon"], ["==", ["get", "access"], "public_download"]]],
  ["study-outline-meta", "study", ["all", ["==", ["geometry-type"], "Polygon"], ["==", ["get", "access"], "metadata_only"]]],
  ["study-point", "study", ["==", ["geometry-type"], "Point"]],
  ["tracks", "track", null],
  ["detections", "track", null],
];

function apply() {
  const f = filters();
  for (const [id, kind, base] of LAYERS) {
    map.setFilter(id, base ? ["all", base, expression(kind, f)] : expression(kind, f));
  }
  updateExport();
}

function updateExport() {
  const f = filters();
  const b = map.getBounds();
  const params = new URLSearchParams({ bbox: [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].map((v) => v.toFixed(4)).join(",") });
  f.sources.forEach((s) => params.append("source", s));
  if (f.species) params.set("species", f.species);
  if ($("start").value) params.set("start", `${$("start").value}-01-01`);
  if ($("end").value) params.set("end", `${$("end").value}-12-31`);
  $("export").href = `/api/export.csv?${params}`;
}

async function showStudy(e) {
  const uid = e.features[0].properties.uid;
  const s = await (await fetch(`/api/studies/${encodeURIComponent(uid)}`)).json();
  const html = `<div class="popup"><h3>${esc(s.title)}</h3><dl>
    <dt>Source</dt><dd>${esc(s.source)}</dd>
    <dt>Access</dt><dd>${s.access === "public_download" ? "Data downloadable" : "Metadata only"}</dd>
    <dt>Species</dt><dd>${esc((s.taxa || []).join(", "))}</dd>
    <dt>Dates</dt><dd>${esc((s.time_start || "").slice(0, 10))} to ${esc((s.time_end || "").slice(0, 10))}</dd>
    <dt>Contact</dt><dd>${esc(s.contact)}</dd>
    <dt>License</dt><dd>${esc(s.license)}${s.redistributable ? "" : " (use requires the owner's terms; not in exports)"}</dd>
    <dt>Cite</dt><dd>${esc(s.citation)}</dd>
    <dt>Here</dt><dd>${s.n_events} points, ${s.n_flagged} flagged</dd></dl>
    ${s.url ? `<p><a href="${esc(s.url)}" target="_blank" rel="noopener">Open at source</a></p>` : ""}
    ${s.n_events ? `<p><a href="/api/export.csv?study=${encodeURIComponent(uid)}">Download this study's points</a></p>` : ""}</div>`;
  new maplibregl.Popup({ maxWidth: "340px" }).setLngLat(e.lngLat).setHTML(html).addTo(map);
}

map.on("load", async () => {
  map.addSource("studies", { type: "vector", url: `${TILES}/study_footprints` });
  map.addSource("tracks", { type: "vector", url: `${TILES}/tracks` });
  map.addSource("detections", { type: "vector", url: `${TILES}/receiver_detections` });
  const fp = { source: "studies", "source-layer": "study_footprints" };
  map.addLayer({ id: "study-fill", type: "fill", ...fp, paint: { "fill-color": COLOR,
    "fill-opacity": ["case", ["==", ["get", "access"], "public_download"], 0.10, 0.04] } });
  map.addLayer({ id: "study-outline-download", type: "line", ...fp, paint: { "line-color": COLOR, "line-width": 1.2 } });
  map.addLayer({ id: "study-outline-meta", type: "line", ...fp, paint: { "line-color": COLOR, "line-width": 1, "line-dasharray": [3, 3] } });
  map.addLayer({ id: "study-point", type: "circle", ...fp, paint: { "circle-color": COLOR, "circle-radius": 5,
    "circle-stroke-color": "#ffffff", "circle-stroke-width": 1.5,
    "circle-opacity": ["case", ["==", ["get", "access"], "public_download"], 0.9, 0.35] } });
  map.addLayer({ id: "tracks", type: "line", source: "tracks", "source-layer": "tracks",
    paint: { "line-color": COLOR, "line-width": 1.2, "line-opacity": 0.75 } });
  map.addLayer({ id: "detections", type: "circle", source: "detections", "source-layer": "receiver_detections",
    paint: { "circle-color": COLOR, "circle-opacity": 0.8,
             "circle-radius": ["interpolate", ["linear"], ["get", "n_detections"], 1, 2, 1000, 7] } });
  for (const id of ["study-fill", "study-point"]) {
    map.on("click", id, showStudy);
    map.on("mouseenter", id, () => (map.getCanvas().style.cursor = "pointer"));
    map.on("mouseleave", id, () => (map.getCanvas().style.cursor = ""));
  }
  const species = await (await fetch("/api/species")).json();
  for (const name of species) $("species").add(new Option(name, name));
  document.querySelectorAll("#panel select, #panel input").forEach((el) => el.addEventListener("change", apply));
  map.on("moveend", updateExport);
  apply();
});
```

**Step 6: Check it in a browser**

Run: `uv run animalcentral serve` and open `http://localhost:8000`. Load data first with Task 19 fixtures or a small live run: `uv run animalcentral ingest atn --limit 2000`.
Expected:
- The map loads.
- The species list fills.
- ATN tracks off North Carolina are drawn in blue.
- Unticking ATN hides them.
- Clicking a footprint opens a popup with license and citation.
- "Download CSV" downloads a file.

Take one Playwright screenshot to confirm.

**Step 7: Commit**

```bash
git add martin/martin.yaml src/animalcentral/web
git commit -m "feat: Martin tile sources and MapLibre map page"
```

---

### Task 19: End-to-end smoke test

**Files:**
- Create: `tests/fixtures/e2e_raw.json`
- Test: `tests/test_e2e.py`

**Step 1: Write the fixture.** The ATN and OTN records are real, trimmed from the 2026-11-10 probes. The Movebank records are **synthetic** and labelled as such in their titles.

`tests/fixtures/e2e_raw.json`:
```json
[
  {"source": "atn", "kind": "dataset", "key": "stanford_import_ssm_public", "payload": {
    "datasetID": "stanford_import_ssm_public", "title": "IOOS ATN Trackline Database from Core 1 Dump from the Stanford Block Lab",
    "minLongitude": "-179.9715", "maxLongitude": "179.9558", "minLatitude": "-82.44846", "maxLatitude": "73.478",
    "minTime": "2002-01-12T05:00:00Z", "maxTime": "2018-01-29T17:55:00Z", "infoUrl": "https://atn.ioos.us",
    "attrs": {"license": "The data may be used and redistributed for free but is not intended for legal use.", "creator_name": "IOOS ATN", "creator_email": "atn@ioos.us"},
    "variables": ["latitude", "longitude", "time", "genus", "common_name", "species", "topp_id"]}},
  {"source": "atn", "kind": "event", "key": "stanford_import_ssm_public:1", "payload": {
    "latitude": "34.5798", "longitude": "-76.423", "time": "2002-01-12T05:00:00Z", "genus": "Thunnus", "species": "thynnus",
    "common_name": "Atlantic Bluefin Tuna", "topp_id": "5102357", "dataset_id": "stanford_import_ssm_public",
    "animal_id": "", "animal_scientific_name": "", "license": "Free, not for legal use", "deploy_on": ""}},
  {"source": "atn", "kind": "event", "key": "stanford_import_ssm_public:2", "payload": {
    "latitude": "34.574512", "longitude": "-76.514244", "time": "2002-01-13T05:00:00Z", "genus": "Thunnus", "species": "thynnus",
    "common_name": "Atlantic Bluefin Tuna", "topp_id": "5102357", "dataset_id": "stanford_import_ssm_public",
    "animal_id": "", "animal_scientific_name": "", "license": "Free, not for legal use", "deploy_on": ""}},
  {"source": "obis_otn", "kind": "dataset", "key": "6fbacc17-f209-4c77-ba30-312200edbfd7", "payload": {
    "id": "6fbacc17-f209-4c77-ba30-312200edbfd7", "title": "SERC Juvenile Striped Bass Study",
    "url": "https://members.oceantrack.org/ipt/resource?r=otnsercsercjuvenilestripe", "intellectualrights": "CC-BY 4.0",
    "citation": "Smithsonian Environmental Research Center", "extent": "POLYGON((-77 38,-76 38,-76 39.5,-77 39.5,-77 38))",
    "contacts": [{"givenname": "Ocean Tracking Network", "surname": "Data Centre", "email": "otndc@dal.ca"}], "updated": "2026-09-23T12:22:13.447Z"}},
  {"source": "obis_otn", "kind": "occurrence", "key": "00000c8e-d5cd-46e1-9981-d16e447a0c13", "payload": {
    "id": "00000c8e-d5cd-46e1-9981-d16e447a0c13", "dataset_id": "6fbacc17-f209-4c77-ba30-312200edbfd7",
    "eventDate": "2020-10-02 22:07:21", "decimalLongitude": -76.52863, "decimalLatitude": 38.88368,
    "scientificName": "Morone saxatilis", "organismID": "CBJUVSB-1318529-2020-07-21",
    "catalogNumber": "otn:ACT.SERC1:HIGHIS-VR2W-125168-2020_06_02T12_CBJUVSB-1318529-2020-07-21_2020-10-02T22",
    "coordinateUncertaintyInMeters": 1000, "samplingProtocol": "acoustic detection",
    "license": "https://creativecommons.org/licenses/by/4.0/", "locality": "LINE\\ARRAY:SERC1, STATION:HIGHIS"}},
  {"source": "movebank", "kind": "study", "key": "900001", "payload": {
    "id": "900001", "name": "SYNTHETIC FIXTURE: osprey tracks", "license_type": "CC_BY", "main_location_lat": "39.2",
    "main_location_long": "-75.1", "taxon_ids": "Pandion haliaetus", "timestamp_first_deployed_location": "2019-05-01 12:00:00.000",
    "timestamp_last_deployed_location": "2019-05-02 12:00:00.000", "principal_investigator_name": "Fixture PI",
    "contact_person_name": "", "citation": "Synthetic fixture, not a real study", "i_have_download_access": "true", "is_test": "false"}},
  {"source": "movebank", "kind": "study", "key": "900002", "payload": {
    "id": "900002", "name": "SYNTHETIC FIXTURE: closed seabird study", "license_type": "CUSTOM", "main_location_lat": "",
    "main_location_long": "", "taxon_ids": "Morus bassanus", "principal_investigator_name": "Fixture PI",
    "citation": "", "i_have_download_access": "false", "is_test": "false"}},
  {"source": "movebank", "kind": "event", "key": "9000011", "payload": {
    "event_id": "9000011", "timestamp": "2019-05-01 12:00:00.000", "location_long": "-75.1", "location_lat": "39.2",
    "individual_local_identifier": "osprey-1", "tag_local_identifier": "tag-9", "individual_taxon_canonical_name": "Pandion haliaetus",
    "sensor_type_id": "653", "argos_lc": "", "study_id": "900001", "license": "CC_BY"}},
  {"source": "movebank", "kind": "event", "key": "9000012", "payload": {
    "event_id": "9000012", "timestamp": "2019-05-01 18:00:00.000", "location_long": "-75.6", "location_lat": "38.4",
    "individual_local_identifier": "osprey-1", "tag_local_identifier": "tag-9", "individual_taxon_canonical_name": "Pandion haliaetus",
    "sensor_type_id": "653", "argos_lc": "", "study_id": "900001", "license": "CC_BY"}}
]
```

**Step 2: Write the test**

`tests/test_e2e.py`:
```python
import csv
import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from animalcentral.api import app, get_conn
from animalcentral.mapping import map_source
from animalcentral.qc import run_qc
from animalcentral.raw import put_records

pytestmark = pytest.mark.db
FIXTURE = Path(__file__).parent / "fixtures" / "e2e_raw.json"
PILOT = "-82,24,-65,46"


def test_three_sources_one_map(db):
    for rec in json.loads(FIXTURE.read_text(encoding="utf-8")):
        put_records(db, rec["source"], rec["kind"], [(rec["key"], rec["payload"])], None)
    db.commit()
    for source in ("atn", "obis_otn", "movebank"):
        ok, failed = map_source(db, source)
        assert failed == 0, db.execute("select * from raw.mapping_error").fetchall()
    run_qc(db)

    app.dependency_overrides[get_conn] = lambda: db
    try:
        client = TestClient(app)
        in_pilot = client.get("/api/studies", params={"bbox": PILOT}).json()
        assert {s["source"] for s in in_pilot} == {"atn", "obis_otn", "movebank"}

        everything = client.get("/api/studies").json()
        assert any(s["access"] == "metadata_only" for s in everything)

        rows = list(csv.DictReader(io.StringIO(client.get("/api/export.csv", params={"bbox": PILOT}).text)))
        assert {r["animalcentral:source"] for r in rows} == {"atn", "obis_otn", "movebank"}
        assert all(r["license"] for r in rows)

        assert db.execute("select count(*) n from tiles.tracks").fetchone()["n"] == 2       # tuna + osprey
        assert db.execute("select count(*) n from tiles.receiver_detections").fetchone()["n"] == 1
    finally:
        app.dependency_overrides.clear()
```

**Step 3: Run it**

Run: `uv run pytest tests/test_e2e.py -q`
Expected: 1 passed. If it fails, use @superpowers:systematic-debugging. Do not loosen the assertions.

**Step 4: Run the full suite with the DB required**

Run (PowerShell): `$env:REQUIRE_DB=1; uv run pytest -q`
Expected: all pass, 0 skipped.

**Step 5: Commit**

```bash
git add tests/fixtures/e2e_raw.json tests/test_e2e.py
git commit -m "test: end-to-end smoke test across all three sources"
```

---

### Task 20: First live run and definition-of-done check

**Step 1: Trial run with caps**

Run: `uv run --env-file .env animalcentral -v ingest all --limit 5000`
Expected:
- ATN, OBIS and Movebank catalogs all load.
- Each source loads up to 5,000 events.
- If Movebank has no credentials, its step shows "skipped" and the rest continue.

Run: `uv run animalcentral report`. Write the counts and any mapping errors into `docs/spike-notes.md` under "First live run". Every mapping error points to a format quirk. List the top error messages and fix any mapper bugs they reveal (TDD: add the failing record as a test case first).

**Step 2: Full run**

Run: `uv run --env-file .env animalcentral -v ingest all`.
- Expect OBIS to take the longest (about 1.5M occurrences at 10k per page).
- Run with `--accept-licenses`. Jake approved this on 2026-11-10, and the scope is pilot-region Movebank studies. Afterwards, list `ops.accepted_license` (study id and accepted_at) in `docs/spike-notes.md` so Jake can see what was agreed to.

**Step 3: Check against the definition of done (design §9)**

Use @superpowers:verification-before-completion and record the evidence in `docs/spike-notes.md`:
1. `ingest all` fills the global catalog and the Atlantic events: confirm with `report` output.
2. The map shows global footprints, downloadable and metadata-only styled differently, plus Atlantic tracks and detections: confirm with a screenshot at zoom 2 and at zoom 6 over North Carolina.
3. Filters work, and the popup shows license, citation and contact: confirm with a screenshot.
4. The filtered CSV export contains source, license and QC flags: confirm with `head` of the downloaded file.
5. The ingest report shows counts and mapping errors per source: confirm with `report` output.

**Step 4: Update the README with real numbers and known limits, then commit**

Known limits to state in the README:
- ATN's ERDDAP Atlantic coverage is essentially the Stanford/TOPP 2002–2018 product.
- Movebank studies are chosen by their main location only.
- The speed filter is naive.
- The event pass only fetches studies that have download access.

```bash
git add README.md docs/spike-notes.md
git commit -m "docs: first live run results and known limits"
```

---

## Deferred (not in phase 1)

- **ATN beyond ERDDAP:** check whether the NCEI archive or the ATN DAC portal has Atlantic turtle and shark deployments that ERDDAP does not serve.
- GBIF backbone `taxon_key` matching, which would make species filtering robust across synonyms.
- Darwin Core export (the movepub approach) and export back to Movebank format.
- Scheduled refresh, TimescaleDB, state-space smoothing.
- Phase 2: vendor connectors (Wildlife Computers, Lotek, Argos/Kinéis), a ThingsBoard `Sink`, and alerts.
