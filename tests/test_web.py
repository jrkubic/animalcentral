import re
from datetime import datetime, timezone
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from animalcentral.api import WEB_DIR, app
from animalcentral.canonical import write
from animalcentral.mappers.common import Mapped
from animalcentral.qc import run_qc
from tests.factories import T0, event, study, track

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
    "event_density": {"source", "scientific_name", "t_start", "t_end", "n"},
}
# The environmental layers (issue #22), read straight from env.fire and env.smoke: t is the satellite pass.
ENV_TILE_PROPS = {
    "fire_detections": {"uid", "satellite", "confidence", "frp", "t"},
    "smoke_plumes": {"uid", "density", "satellite", "t_start", "t_end"},
}
# What the page reads from the alert features it builds from /api/alerts (alertFeatures), and from /api/alert-areas
# (tests/test_alerts_api.py checks the API gives exactly these).
ALERT_PROPS = {"id", "severity", "closed"}
AREA_PROPS = {"study_uid", "rule_id", "name", "area_name", "on", "severity", "label"}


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


def test_martin_declares_every_source():
    assert martin_functions() == {"study_footprints": "study_footprints_mvt", "tracks": "tracks_mvt",
                                  "receiver_detections": "receiver_detections_mvt",
                                  "event_density": "event_density_mvt", "fire_detections": "fire_detections_mvt",
                                  "smoke_plumes": "smoke_plumes_mvt"}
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
    used |= {m for name in ("fireHtml", "smokeHtml") for m in re.findall(r"\bp\.(\w+)", function_body(js, name))}
    known = set().union(*TILE_PROPS.values(), *ENV_TILE_PROPS.values(), ALERT_PROPS, AREA_PROPS)
    assert used <= known, used - known


def test_fire_and_smoke_popups_escape_every_value():
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    for name in ("fireHtml", "smokeHtml"):
        values = re.findall(r"\$\{(.*?)\}", function_body(js, name).rsplit("return ", 1)[1])
        assert values and all(v.startswith("esc(") for v in values), (name, values)


@pytest.mark.db
def test_fire_and_smoke_tiles_carry_their_properties(db):
    db.execute("insert into env.fire (uid, source, satellite, ts, geom, confidence, frp) values ('f1', "
               "'VIIRS_NOAA21_NRT', 'VIIRS NOAA-21', '2026-08-14T13:30:00Z', 'SRID=4326;POINT(-75 35)', "
               "'nominal', 4.5)")
    db.execute("insert into env.smoke (uid, day, start_ts, end_ts, density, satellite, geom) values ('2026-08-14:1', "
               "'2026-08-14', '2026-08-14T12:00:00Z', '2026-08-14T14:20:00Z', 'heavy', 'GOES-EAST', "
               "'SRID=4326;MULTIPOLYGON(((-76 34,-74 34,-74 36,-76 36,-76 34)))')")
    db.commit()
    for source, props in ENV_TILE_PROPS.items():
        fn = martin_functions()[source]
        tile = bytes(db.execute(f"select tiles.{fn}(5, 9, 12) as t").fetchone()["t"])
        assert mvt_has(tile, source, props), source
        assert bytes(db.execute(f"select tiles.{fn}(4, 0, 0) as t").fetchone()["t"]) == b"", source


def function_body(js: str, name: str) -> str:
    start = js.index(f"function {name}(")
    return js[start:js.index("\n}\n", start)]


def test_alert_features_carry_what_the_rings_read():
    body = function_body((WEB_DIR / "app.js").read_text(), "alertFeatures")
    props = re.search(r"properties: \{(.*?)\}", body).group(1)
    assert set(re.findall(r"(\w+):", props)) == ALERT_PROPS


def test_alert_html_escapes_every_value():
    js = (WEB_DIR / "app.js").read_text()
    for name in ("alertItem", "alertHtml"):
        returned = function_body(js, name).split("return ", 1)[1]
        values = re.findall(r"\$\{(.*?)\}", returned)
        assert values and all(v.startswith("esc(") for v in values), (name, values)
    assert "esc(f.properties.area_name || f.properties.name)" in js  # area labels


def test_page_has_the_alert_panel_and_layers():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text()
    assert '<section id="alerts" hidden>' in html and "<h2>Alerts</h2>" in html and "<details>" in html
    assert '"/api/alerts?status=all"' in js and '"/api/alert-areas"' in js
    assert 'id: "alert-rings", type: "circle"' in js and '"line-dasharray": [4, 3]' in js
    assert re.search(r'critical: "#dc2626", warning: "#d97706"', js)  # red ring for critical, amber for warning
    assert "#alert=" in js and 'addEventListener("hashchange", focusHash)' in js  # notification links open the alert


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
    # The track zig-zags ~1.8 tile units at zoom 5 (~490 m in web mercator) every step: snapping to the tile grid
    # alone keeps every zig-zag; the pre-simplified copy (tolerance ~1.2 km at z5) drops them.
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


def track_tile(db, z, x, y, geom):
    """A tracks tile built straight from tiles.tracks with the given geometry expression (web mercator)."""
    return bytes(db.execute(
        "select coalesce(ST_AsMVT(t, 'tracks', 4096, 'geom'), '') as t from (select uid, study_uid, source, "
        f"scientific_name, sensor_type, t_start, t_end, n_points, ST_AsMVTGeom({geom}, ST_TileEnvelope(%s, %s, %s), "
        "4096, 64, true) as geom from tiles.tracks) t where t.geom is not null", (z, x, y)).fetchone()["t"])


@pytest.mark.db
def test_track_tiles_are_simplified_at_low_zoom(tile_data, db):
    assert len(tile_data("tracks", 5, 9, 12)) < len(track_tile(db, 5, 9, 12, "geom"))


@pytest.mark.db
def test_each_zoom_band_draws_its_own_copy(tile_data, db):
    for z, x, y, column in [(2, 1, 1, "geom_z2"), (3, 2, 3, "geom_z4"), (4, 4, 6, "geom_z4"), (5, 9, 12, "geom_z6"),
                            (6, 18, 25, "geom_z6"), (8, 74, 101, "geom_z8"), (9, 149, 202, "geom"),
                            (12, 1194, 1622, "geom")]:
        expected = track_tile(db, z, x, y, column)
        assert mvt_has(expected, "tracks", {"uid"}) and tile_data("tracks", z, x, y) == expected, (z, column)


@pytest.mark.db
def test_long_diagonal_tracks_follow_the_mercator_line(db):
    # Argos fixes can be a degree apart. Each segment must be drawn as the straight line between its two fixes in
    # web mercator, the projection the map shows; cutting tracks in lon/lat bent such segments by up to ~20 px.
    write(db, Mapped(study=[study("s1", "atn")]))
    m, dep = track()
    m.event += [event(f"d{i}", dep, -75.0 + i, 60.0 + i * 0.5, minutes=60 * 24 * i) for i in range(4)]
    write(db, m)
    db.commit()
    run_qc(db)
    z = 12
    line = "ST_Transform(ST_MakeLine(e.geom order by e.ts), 3857)"
    mx, my = db.execute(f"select ST_X(p) x, ST_Y(p) y from (select ST_LineInterpolatePoint({line}, 0.1) p "
                        "from canonical.event e) q").fetchone().values()
    half = 20037508.342789244
    x, y = int((mx + half) / (2 * half) * 2 ** z), int((half - my) / (2 * half) * 2 ** z)
    expected = track_tile(db, z, x, y, f"(select {line} from canonical.event e)")
    tile = bytes(db.execute("select tiles.tracks_mvt(%s, %s, %s) as t", (z, x, y)).fetchone()["t"])
    assert mvt_has(expected, "tracks", {"uid"}) and tile == expected


@pytest.mark.db
def test_date_filter_properties_are_whole_numbers(db):
    # The page compares t_start / t_end with epoch seconds; a float or timestamp would break the filter silently.
    for view in TILE_PROPS:
        types = {r["name"]: r["type"] for r in db.execute(
            "select a.attname as name, format_type(a.atttypid, a.atttypmod) as type from pg_attribute a "
            "join pg_class c on c.oid = a.attrelid join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'tiles' and c.relname = %s and a.attname in ('t_start', 't_end')", (view,))}
        assert types == {"t_start": "bigint", "t_end": "bigint"}, view


@pytest.mark.db
def test_density_counts_the_fixes_the_map_draws(db):
    write(db, Mapped(study=[study("s1", "atn")]))
    m, dep = track()
    m.event += [event(f"e{i}", dep, -75.0 + i * 0.001, 35.0, minutes=10 * i) for i in range(5)]
    m.event += [event("rx", dep, -75.5, 35.5, sensor="acoustic", lc="receiver")]  # detections count too
    m.event += [event("dep", dep, -75.0, 35.0, sensor="deployment", lc="user"),  # left out, as on the map
                event("geo", dep, -75.0, 35.0, sensor="light-level", lc=None),
                event("bad", dep, -75.0, 35.0, minutes=5, lc="Z")]  # QC flags it low_argos_class
    write(db, m)
    db.commit()
    run_qc(db)
    rows = db.execute("select band, sum(n) as n from tiles.event_density group by band order by band").fetchall()
    assert rows == [{"band": 3, "n": 6}, {"band": 5, "n": 6}, {"band": 7, "n": 6}, {"band": 9, "n": 6}]


@pytest.mark.db
def test_density_years_are_utc_and_inclusive(db):
    # One fix 30 minutes before 2021 UTC and one 30 minutes after. In New York both are 2020 local time; the
    # page filters by UTC years, so the view must bin by UTC whatever the refreshing session's time zone.
    write(db, Mapped(study=[study("s1", "atn")]))
    m, dep = track()
    eve = (datetime(2020, 12, 31, 23, 30, tzinfo=timezone.utc) - T0).total_seconds() / 60
    m.event += [event("eve", dep, -75.0, 35.0, minutes=eve), event("day", dep, -75.01, 35.0, minutes=eve + 60)]
    write(db, m)
    db.commit()
    db.execute("set time zone 'America/New_York'")
    try:
        run_qc(db)
    finally:
        db.execute("set time zone 'UTC'")
    years = db.execute("select t_start, t_end, sum(n) as n from tiles.event_density where band = 9 "
                       "group by 1, 2 order by 1").fetchall()
    y2020, y2021 = 1577836800, 1609459200  # 2020-01-01 and 2021-01-01 UTC
    # t_end is the year's last second, like a track's last fix: "From 2021" (t_end >= y2021) drops 2020
    assert [(r["t_start"], r["t_end"], r["n"]) for r in years] == [(y2020, y2021 - 1, 1), (y2021, 1640995199, 1)]


def density_tile(db, z, x, y, band):
    """A density tile built straight from one band of tiles.event_density."""
    return bytes(db.execute(
        "select coalesce(ST_AsMVT(t, 'event_density', 4096, 'geom'), '') as t from (select source, scientific_name, "
        "t_start, t_end, n, ST_AsMVTGeom(geom, ST_TileEnvelope(%s, %s, %s), 4096, 64, true) as geom "
        "from tiles.event_density where band = %s) t where t.geom is not null", (z, x, y, band)).fetchone()["t"])


@pytest.mark.db
def test_density_tiles_use_the_band_for_their_zoom(tile_data, db):
    # every zoom either side of each band edge serves exactly that band's cells
    for z, x, y, band in [(3, 2, 3, 3), (4, 4, 6, 5), (5, 9, 12, 5), (6, 18, 25, 7), (7, 37, 50, 7),
                          (8, 74, 101, 9), (10, 298, 405, 9)]:
        expected = density_tile(db, z, x, y, band)
        assert mvt_has(expected, "event_density", {"n"}) and tile_data("event_density", z, x, y) == expected, z
    # the bands really differ: the fixture's 60 fixes along 1.2 degrees share fewer cells at band 3 than band 9
    n = {r["band"]: r["n"] for r in db.execute("select band, count(*) as n from tiles.event_density group by band")}
    assert n[3] < n[5] < n[7] < n[9]
    assert tile_data("event_density", 11, 597, 811) == b""  # the page has faded density out by then
    assert tile_data("tracks", 11, 597, 811) != b""  # (that tile does hold the fixture)


def test_page_has_your_tags_and_the_animal_page():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    assert '<section id="tags" hidden>' in html and '<aside id="animal" hidden>' in html
    assert '"/api/tags"' in js and "/api/fixes?deployment=" in js
    assert "#animal=" in js and "Open ${esc(a.animal)}'s page" in js  # alert popups link to the animal's page
    for layer in ("animal-track", "animal-trail", "animal-now", "fire", "smoke"):
        assert f'id: "{layer}"' in js
    assert "QUIET_MS = 48 * 3600 * 1000" in js  # reporting: a fix in the last 48 h, as on the dashboard


def test_tag_and_animal_html_escape_every_value():
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    # pieces built just before, escaping their own values
    built = {"batteryChart(fixes, t.battery_alert_v)", "historyRows(fixes)", "battery", "ticks", "thr", "dates"}
    for name in ("tagItem", "tagsSummary", "animalHtml", "historyRows", "batteryChart"):
        values = re.findall(r"\$\{(.*?)\}", function_body(js, name).rsplit("return ", 1)[1])  # the HTML returned
        assert values and all(v.startswith("esc(") or v in built for v in values), (name, values)
