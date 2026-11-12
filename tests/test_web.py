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


def martin_functions() -> dict[str, str]:
    """{source id: SQL function} from martin.yaml's `functions:` block."""
    return dict(re.findall(r"^    (\w+):\n      schema: tiles\n      function: (\w+)$", MARTIN_YAML, re.M))


# What each tile function puts on its features. The click handler needs uid / study_uid; the page's filters need
# source, taxa or scientific_name, access and t_start / t_end.
TILE_PROPS = {
    "study_footprints": {"uid", "source", "title", "access", "taxa", "t_start", "t_end"},
    "tracks": {"uid", "study_uid", "source", "scientific_name", "sensor_type", "t_start", "t_end", "n_points"},
    "receiver_detections": {"uid", "study_uid", "source", "scientific_name", "n_detections", "n_individuals",
                            "t_start", "t_end"},
}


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
    assert martin_functions() == {"study_footprints": "study_footprints_mvt", "tracks": "tracks_mvt",
                                  "receiver_detections": "receiver_detections_mvt"}
    assert "tables:" not in MARTIN_YAML  # Martin's table queries return empty tiles at the antimeridian


def test_script_source_layers_are_the_martin_sources():
    js = (WEB_DIR / "app.js").read_text()
    assert set(re.findall(r'"source-layer": "(\w+)"', js)) == set(martin_functions())


def test_martin_tile_cache_is_off():
    # Martin never invalidates cached tiles, so a nonzero cache would serve stale data after an ingest.
    assert re.search(r"^cache_size_mb:\s*0\s*(#.*)?$", MARTIN_YAML, re.M)


def test_page_reads_the_properties_the_tiles_carry():
    js = (WEB_DIR / "app.js").read_text()
    used = set(re.findall(r'\["get", "(\w+)"\]', js)) | set(re.findall(r"properties\.(\w+)", js))
    assert used <= set().union(*TILE_PROPS.values()), used - set().union(*TILE_PROPS.values())


def mvt_has(tile: bytes, layer: str, keys: set[str]) -> bool:
    """True if the MVT has `layer` and every key. Names and keys are length-prefixed strings in fields 1 and 3,
    so this cannot be fooled by one key being a substring of another (uid / study_uid)."""
    def field(tag: int, s: str) -> bytes:
        return bytes([tag, len(s)]) + s.encode()
    return field(0x0A, layer) in tile and all(field(0x1A, k) in tile for k in keys)


@pytest.fixture
def tile_data(db):
    # A footprint, a track and a receiver, all around -75, 35.
    write(db, Mapped(study=[study("s1", "atn")]))
    m, dep = track()
    # The track zig-zags ~1.8 px at zoom 5 (~540 m in web mercator) every step: snapping to the tile grid alone
    # keeps every zig-zag; the pre-simplified copy drops them.
    m.event += [event(f"e{i:02d}", dep, -75.0 + i * 0.02, 35.0 + (i % 2) * 0.004, minutes=60 * i) for i in range(60)]
    m.event += [event("rx", dep, -75.5, 35.5, sensor="acoustic", lc="receiver")]
    write(db, m)
    db.commit()
    run_qc(db)  # refreshes the tile views

    def tile(source, z, x, y):
        fn = martin_functions()[source]
        return bytes(db.execute(f"select tiles.{fn}(%s, %s, %s) as t", (z, x, y)).fetchone()["t"])
    return tile


@pytest.mark.db
def test_every_tile_function_carries_its_properties(tile_data):
    for source, props in TILE_PROPS.items():
        assert mvt_has(tile_data(source, 5, 9, 12), source, props), source  # the z5 tile holding -75, 35
        assert tile_data(source, 4, 0, 0) == b"", source  # nothing there: an empty tile, not null


@pytest.mark.db
def test_tiles_touching_the_antimeridian_are_not_empty(tile_data):
    # z1/0/0 is lon -180..0, north. Widening it by the tile buffer and transforming to lon/lat used to wrap
    # its corners and search lon 2.8..177.2 instead.
    for source in TILE_PROPS:
        assert tile_data(source, 1, 0, 0) != b"", source


@pytest.mark.db
def test_footprints_reaching_the_poles_do_not_break_tiles(db):
    # ST_Transform to web mercator fails on a vertex at +/-90; such a footprint used to error every tile it touched.
    write(db, Mapped(study=[study("pole", "atn", footprint="POLYGON((-80 30,-70 30,-70 90,-80 90,-80 30))")]))
    db.commit()
    tile = bytes(db.execute("select tiles.study_footprints_mvt(0, 0, 0) as t").fetchone()["t"])
    assert mvt_has(tile, "study_footprints", {"uid"})


@pytest.mark.db
def test_track_tiles_are_simplified_at_low_zoom(tile_data, db):
    low = tile_data("tracks", 5, 9, 12)
    unsimplified = db.execute(
        "select length(ST_AsMVT(t, 'tracks', 4096, 'geom')) as n from (select uid, study_uid, source, "
        "scientific_name, sensor_type, t_start, t_end, n_points, ST_AsMVTGeom(ST_Transform(geom, 3857), "
        "ST_TileEnvelope(5, 9, 12), 4096, 64, true) as geom from tiles.tracks) t").fetchone()["n"]
    assert len(low) < unsimplified
    # every band draws: z0-2, z3-4, z5-6 (above), z7-8 copies, then full detail cut to the tile
    for z, x, y in [(2, 1, 1), (4, 4, 6), (8, 74, 101), (12, 1194, 1622)]:
        assert mvt_has(tile_data("tracks", z, x, y), "tracks", {"uid"}), z


@pytest.mark.db
def test_high_zoom_track_tiles_match_the_whole_track(tile_data, db):
    # Above z8 the track is cut to the tile before it is transformed; that must not change what is drawn.
    whole = bytes(db.execute(
        "select ST_AsMVT(t, 'tracks', 4096, 'geom') as t from (select uid, study_uid, source, scientific_name, "
        "sensor_type, t_start, t_end, n_points, ST_AsMVTGeom(tiles.to_mercator(geom), ST_TileEnvelope(12, 1194, 1622), "
        "4096, 64, true) as geom from tiles.tracks) t where t.geom is not null").fetchone()["t"])
    assert whole and tile_data("tracks", 12, 1194, 1622) == whole


@pytest.mark.db
def test_date_filter_properties_are_whole_numbers(db):
    # The page compares t_start / t_end with epoch seconds; a float or timestamp would break the filter silently.
    for view in TILE_PROPS:
        types = {r["name"]: r["type"] for r in db.execute(
            "select a.attname as name, format_type(a.atttypid, a.atttypmod) as type from pg_attribute a "
            "join pg_class c on c.oid = a.attrelid join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'tiles' and c.relname = %s and a.attname in ('t_start', 't_end')", (view,))}
        assert types == {"t_start": "bigint", "t_end": "bigint"}, view
