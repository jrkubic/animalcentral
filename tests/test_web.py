import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from animalcentral.api import WEB_DIR, app

ROOT = Path(__file__).resolve().parents[1]
MARTIN_YAML = (ROOT / "martin" / "martin.yaml").read_text()


def martin_sources() -> dict[str, dict[str, str]]:
    """{source: {property: type}} read from martin.yaml (flow-style `properties:` lines)."""
    out, current = {}, None
    for line in MARTIN_YAML.splitlines():
        if m := re.match(r"^    (\w+):\s*$", line):
            current = m.group(1)
        elif current and (m := re.match(r"^\s+properties:\s*\{(.*)\}\s*$", line)):
            out[current] = dict(p.strip().split(": ") for p in m.group(1).split(","))
    return out


def test_page_and_static_files_are_served():
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 200 and "maplibre-gl@4.7.1" in page.text
    for path, kind in (("/app.js", "javascript"), ("/style.css", "css")):
        resp = client.get(path)
        assert resp.status_code == 200 and kind in resp.headers["content-type"]
    # the page must reference every asset it needs, relative so it works behind a prefix
    assert 'src="app.js"' in page.text and 'href="style.css"' in page.text


def test_page_has_every_control_the_script_reads():
    html = (WEB_DIR / "index.html").read_text()
    js = (WEB_DIR / "app.js").read_text()
    for el_id in set(re.findall(r'\$\("(\w+)"\)', js)):
        assert f'id="{el_id}"' in html, el_id
    assert 'container: "map"' in js and 'id="map"' in html


def test_script_covers_all_footprint_geometry_types():
    js = (WEB_DIR / "app.js").read_text()
    for geometry in ("Polygon", "LineString", "Point"):
        assert f'"{geometry}"' in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_script_parses():
    subprocess.run(["node", "--check", str(WEB_DIR / "app.js")], check=True)


def test_martin_declares_the_three_sources():
    assert set(martin_sources()) == {"study_footprints", "tracks", "receiver_detections"}


def test_script_source_layers_are_the_martin_sources():
    js = (WEB_DIR / "app.js").read_text()
    assert set(re.findall(r'"source-layer": "(\w+)"', js)) == set(martin_sources())


def test_martin_tile_cache_is_off():
    # Martin never invalidates cached tiles, so a nonzero cache would serve stale data after an ingest.
    assert re.search(r"^cache_size_mb:\s*0\s*(#.*)?$", MARTIN_YAML, re.M)


def test_click_targets_have_the_study_uid_property():
    sources = martin_sources()
    assert "uid" in sources["study_footprints"]
    assert "study_uid" in sources["tracks"] and "study_uid" in sources["receiver_detections"]


PG_TYPES = {"text": "text", "int8": "bigint", "int4": "integer"}


@pytest.mark.db
def test_tile_properties_match_the_views_and_cover_the_filters(db):
    # Declared properties must be real columns of the declared type, so Martin's catalog and the page's
    # filters agree. The date filters compare t_start/t_end as numbers: they break silently if these drift.
    for name, props in martin_sources().items():
        cols = {r["name"]: r["type"] for r in db.execute(
            "select a.attname as name, format_type(a.atttypid, a.atttypmod) as type from pg_attribute a "
            "join pg_class c on c.oid = a.attrelid join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'tiles' and c.relname = %s and a.attnum > 0 and not a.attisdropped", (name,))}
        for prop, martin_type in props.items():
            assert cols.get(prop) == PG_TYPES[martin_type], (name, prop, cols.get(prop))
    # The page filters on these properties client-side.
    assert {"source", "access", "taxa", "t_start", "t_end"} <= set(martin_sources()["study_footprints"])
    for name in ("tracks", "receiver_detections"):
        assert {"source", "scientific_name", "t_start", "t_end"} <= set(martin_sources()[name])
