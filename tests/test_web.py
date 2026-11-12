import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from animalcentral.api import WEB_DIR, app
from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from animalcentral.qc import run_qc
from tests.factories import event, study, track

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
    assert martin_source_names() == {"study_footprints", "tracks", "receiver_detections"}
    assert "  functions:\n    tracks:\n      schema: tiles\n      function: tracks_mvt\n" in MARTIN_YAML


def test_script_source_layers_are_the_martin_sources():
    js = (WEB_DIR / "app.js").read_text()
    assert set(re.findall(r'"source-layer": "(\w+)"', js)) == martin_source_names()


def test_martin_tile_cache_is_off():
    # Martin never invalidates cached tiles, so a nonzero cache would serve stale data after an ingest.
    assert re.search(r"^cache_size_mb:\s*0\s*(#.*)?$", MARTIN_YAML, re.M)


def test_click_targets_have_the_study_uid_property():
    sources = martin_sources()
    assert "uid" in sources["study_footprints"]
    assert "study_uid" in sources["receiver_detections"] and "study_uid" in TRACK_PROPS


def martin_source_names() -> set[str]:
    """Every source id in martin.yaml: tables and functions."""
    return set(re.findall(r"^    (\w+):\s*$", MARTIN_YAML, re.M))


# What tiles.tracks_mvt puts on each track feature: the click handler needs study_uid, the filters the rest.
TRACK_PROPS = {"uid", "study_uid", "source", "scientific_name", "sensor_type", "t_start", "t_end", "n_points"}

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
    for props in (TRACK_PROPS, set(martin_sources()["receiver_detections"])):
        assert {"source", "scientific_name", "t_start", "t_end"} <= props


@pytest.mark.db
def test_track_tiles_carry_the_properties_and_are_simplified_at_low_zoom(db):
    # A track that zig-zags ~1.8 px at zoom 5 (~540 m in web mercator) every step: snapping alone keeps every zig-zag,
    # the pre-simplified copy drops them.
    write(db, Mapped(study=[study("s1", "atn")]))
    m, dep = track()
    m.event += [event(f"e{i:02d}", dep, -75.0 + i * 0.02, 35.0 + (i % 2) * 0.004, minutes=60 * i) for i in range(60)]
    write(db, m)
    db.commit()
    run_qc(db)  # refreshes the tile views

    def tile(z, x, y):
        return bytes(db.execute("select tiles.tracks_mvt(%s, %s, %s) as t", (z, x, y)).fetchone()["t"])

    low = tile(5, 9, 12)  # the z5 tile holding -75, 35
    for prop in TRACK_PROPS | {"tracks"}:
        assert prop.encode() in low, prop
    assert tile(4, 0, 0) == b""  # nothing there: an empty tile, not null
    unsimplified = db.execute(
        "select length(ST_AsMVT(t, 'tracks', 4096, 'geom')) as n from (select uid, study_uid, source, "
        "scientific_name, sensor_type, t_start, t_end, n_points, ST_AsMVTGeom(ST_Transform(geom, 3857), "
        "ST_TileEnvelope(5, 9, 12), 4096, 64, true) as geom from tiles.tracks) t").fetchone()["n"]
    assert len(low) < unsimplified
    assert tile(12, 1194, 1622) != b""  # full detail at high zoom (the z12 tile holding -75, 35)
