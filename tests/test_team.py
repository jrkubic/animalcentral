from datetime import datetime, timezone

import pytest

from animalcentral.team import TeamError, load_team

UTC = timezone.utc
GOOD = """
[study]
id = "demo-carolina"
title = "DEMO (synthetic): Carolina coast tags"
contact = "Field lead <lead@example.org>"
license = "private"

[[deployment]]
tag = "235617"
vendor = "wildlife_computers"
animal = "LH-01"
species = "Caretta caretta"
deploy_on = 2024-06-01T14:00:00Z
deploy_off = 2024-11-30T00:00:00Z

[[deployment]]
tag = 45021                      # a bare integer is fine
vendor = "lotek"
animal = "OS-01"
species = "Pandion haliaetus"
deploy_on = 2024-06-20           # a date means midnight UTC

[feeds.wildlife_computers]
access_key_env = "WC_ACCESS_KEY"
secret_key_env = "WC_SECRET_KEY"
"""


def write(tmp_path, text):
    path = tmp_path / "team.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_study_and_deployments(tmp_path):
    team = load_team(write(tmp_path, GOOD))
    assert team.study["id"] == "demo-carolina" and team.study["redistributable"] is True
    assert team.study["citation"] is None
    wc, lotek = team.deployments
    assert (wc.tag, wc.vendor, wc.animal, wc.species) == ("235617", "wildlife_computers", "LH-01", "Caretta caretta")
    assert wc.deploy_on == datetime(2024, 6, 1, 14, tzinfo=UTC) and wc.deploy_off == datetime(2024, 11, 30, tzinfo=UTC)
    assert lotek.tag == "45021" and lotek.deploy_on == datetime(2024, 6, 20, tzinfo=UTC) and lotek.deploy_off is None


def test_deployment_key_and_payload(tmp_path):
    team = load_team(write(tmp_path, GOOD))
    wc = team.deployments[0]
    assert team.key(wc) == "demo-carolina:LH-01:235617:2024-06-01T14:00:00Z"
    assert team.payload(wc) == {"study": "demo-carolina", "tag": "235617", "vendor": "wildlife_computers",
                                "animal": "LH-01", "species": "Caretta caretta",
                                "deploy_on": "2024-06-01T14:00:00Z", "deploy_off": "2024-11-30T00:00:00Z"}


def test_naive_datetimes_are_utc(tmp_path):
    team = load_team(write(tmp_path, GOOD.replace("2024-06-01T14:00:00Z", "2024-06-01T14:00:00")))
    assert team.deployments[0].deploy_on == datetime(2024, 6, 1, 14, tzinfo=UTC)


def test_resolve_by_vendor_tag_and_window(tmp_path):
    team = load_team(write(tmp_path, GOOD))
    inside = datetime(2024, 7, 1, tzinfo=UTC)
    assert team.resolve("wildlife_computers", ["235617"], inside).animal == "LH-01"
    assert team.resolve("lotek", ["235617"], inside) is None  # the tag belongs to another vendor
    assert team.resolve("wildlife_computers", ["235617"], datetime(2024, 6, 1, 13, 59, tzinfo=UTC)) is None
    off = datetime(2024, 11, 30, tzinfo=UTC)
    assert team.resolve("wildlife_computers", ["235617"], off) is None  # deploy_off is exclusive
    assert team.resolve("wildlife_computers", ["nope", "235617"], inside).animal == "LH-01"  # ids tried in order
    assert team.resolve("lotek", ["45021"], datetime(2030, 1, 1, tzinfo=UTC)).animal == "OS-01"  # open-ended


def test_redeployment_of_a_tag_resolves_by_time(tmp_path):
    text = GOOD + """
[[deployment]]
tag = "235617"
vendor = "wildlife_computers"
animal = "LH-09"
species = "Caretta caretta"
deploy_on = 2024-11-30T00:00:00Z   # starts the moment the first one ends
"""
    team = load_team(write(tmp_path, text))
    assert team.resolve("wildlife_computers", ["235617"], datetime(2024, 12, 5, tzinfo=UTC)).animal == "LH-09"


@pytest.mark.parametrize("change, message", [
    (('vendor = "lotek"', 'vendor = "telonics"'), "unknown vendor 'telonics'"),
    (('animal = "OS-01"\n', ''), "deployment 2: missing animal"),
    (('title = "DEMO (synthetic): Carolina coast tags"\n', ''), "[study]: missing title"),
    (('id = "demo-carolina"', 'id = "demo carolina"'), "study id"),
    (('deploy_off = 2024-11-30T00:00:00Z', 'deploy_off = 2024-05-01T00:00:00Z'), "deploy_off must be after deploy_on"),
    (('deploy_on = 2024-06-20', 'deploy_on = "June"'), "deploy_on"),
])
def test_validation_errors_are_clear(tmp_path, change, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, GOOD.replace(*change)))
    assert message in str(exc.value)


def test_overlapping_deployments_of_one_tag_are_rejected(tmp_path):
    text = GOOD + """
[[deployment]]
tag = "235617"
vendor = "wildlife_computers"
animal = "LH-02"
species = "Caretta caretta"
deploy_on = 2024-10-01T00:00:00Z
"""
    with pytest.raises(TeamError, match="overlap.*235617.*LH-01.*LH-02"):
        load_team(write(tmp_path, text))


def test_missing_study_table_and_bad_toml(tmp_path):
    with pytest.raises(TeamError, match=r"\[study\]"):
        load_team(write(tmp_path, '[[deployment]]\ntag = "1"\n'))
    with pytest.raises(TeamError, match="not valid TOML"):
        load_team(write(tmp_path, "[study\n"))
    with pytest.raises(TeamError, match="redistributable"):
        load_team(write(tmp_path, GOOD.replace('license = "private"', 'license = "private"\nredistributable = "yes"')))


FEEDS = """
[feeds.lotek]
username_env = "LOTEK_USER"
password_env = "LOTEK_PASSWORD"

[feeds.argos]
username_env = "ARGOS_USER"
password_env = "ARGOS_PASSWORD"
program = 1234

[feeds.kineis]
username_env = "KINEIS_USER"
password_env = "KINEIS_PASSWORD"

[feeds.vectronic]
keys_env = "VECTRONIC_KEYS"
"""


def test_feeds_are_read(tmp_path):
    team = load_team(write(tmp_path, GOOD + FEEDS))
    assert team.feeds == {
        "wildlife_computers": {"access_key_env": "WC_ACCESS_KEY", "secret_key_env": "WC_SECRET_KEY"},
        "lotek": {"username_env": "LOTEK_USER", "password_env": "LOTEK_PASSWORD"},
        "argos": {"username_env": "ARGOS_USER", "password_env": "ARGOS_PASSWORD", "program": "1234"},
        "kineis": {"username_env": "KINEIS_USER", "password_env": "KINEIS_PASSWORD"},
        "vectronic": {"keys_env": "VECTRONIC_KEYS"},
    }


def test_no_feeds_is_fine(tmp_path):
    text = GOOD[:GOOD.index("[feeds.wildlife_computers]")]
    assert load_team(write(tmp_path, text)).feeds == {}


@pytest.mark.parametrize("change, message", [
    (('secret_key_env = "WC_SECRET_KEY"\n', ''),"[feeds.wildlife_computers]: missing secret_key_env"),
    (('[feeds.kineis]', '[feeds.telonics]'), "[feeds.telonics]: unknown vendor"),
    (('program = 1234', 'program = "12a"'), "[feeds.argos]: program must be a number"),
    (('program = 1234', 'progam = 1234'), "[feeds.argos]: unknown setting progam"),
    (('username_env = "LOTEK_USER"', 'username_env = 7'), "[feeds.lotek]: username_env must be"),
    (('keys_env = "VECTRONIC_KEYS"', 'keys_env = "C:/collars/keys"'), "[feeds.vectronic]: keys_env must name"),
])
def test_feed_validation_errors_are_clear(tmp_path, change, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, (GOOD + FEEDS).replace(*change)))
    assert message in str(exc.value)


def test_a_secret_pasted_in_place_of_a_variable_name_is_rejected_without_echoing_it(tmp_path):
    secret = "s3cr3t/Key+With=Symbols"
    text = GOOD.replace('secret_key_env = "WC_SECRET_KEY"', f'secret_key_env = "{secret}"')
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, text))
    assert "secret_key_env must name an environment variable" in str(exc.value)
    assert secret not in str(exc.value)


def test_secrets_themselves_are_not_allowed_in_the_file(tmp_path):
    text = GOOD.replace('secret_key_env = "WC_SECRET_KEY"', 'secret_key_env = "WC_SECRET_KEY"\nsecret_key = "x"')
    with pytest.raises(TeamError, match="unknown setting secret_key") as exc:
        load_team(write(tmp_path, text))
    assert "'x'" not in str(exc.value)


def test_feeds_must_be_tables(tmp_path):
    text = 'feeds = "lotek"\n' + GOOD[:GOOD.index("[feeds.wildlife_computers]")]
    with pytest.raises(TeamError, match=r"\[feeds\.<vendor>\]"):
        load_team(write(tmp_path, text))


@pytest.mark.parametrize("value", ["wc_secret_key", "Hunter2", "my password", "9LIVES"])
def test_env_settings_must_look_like_variable_names_and_are_never_echoed(tmp_path, value):
    text = GOOD.replace('secret_key_env = "WC_SECRET_KEY"', f'secret_key_env = "{value}"')
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, text))
    assert "secret_key_env must name an environment variable" in str(exc.value) and value not in str(exc.value)


ALERTS = """
[[alert]]
id = "wea"
kind = "geofence"
name = "In the wind area"
area = "POLYGON((-75.34 36.2,-75.1 36.17,-75.07 36.4,-75.31 36.43,-75.34 36.2))"
area_name = "Kitty Hawk WEA"
on = "enter"
severity = "critical"
species = ["Caretta caretta"]

[[alert]]
kind = "silence"
hours = 48
animals = ["LH-01"]

[[alert]]
kind = "stationary"
radius_m = 200
hours = 72.5

[notify]
webhook_url = "https://hooks.example.org/animalcentral"
map_url = "http://maps.example.org/ac/"
"""


def test_alert_rules_and_notify_are_read(tmp_path):
    team = load_team(write(tmp_path, GOOD + ALERTS))
    wea, silence, still = team.alerts
    assert (wea.id, wea.kind, wea.name, wea.severity, wea.on, wea.area_name) == (
        "wea", "geofence", "In the wind area", "critical", "enter", "Kitty Hawk WEA")
    assert wea.area_wkt.startswith("POLYGON((-75.34 36.2,") and wea.species == ("Caretta caretta",)
    # no id: kind and position among the [[alert]] tables; severity defaults to warning
    assert (silence.id, silence.name, silence.severity, silence.hours, silence.animals) == (
        "silence-2", "silence-2", "warning", 48.0, ("LH-01",))
    assert (still.id, still.radius_m, still.hours) == ("stationary-3", 200.0, 72.5)
    lh01, os01 = team.deployments
    assert wea.applies(lh01) and not wea.applies(os01)
    assert silence.applies(lh01) and not silence.applies(os01)
    assert still.applies(lh01) and still.applies(os01)  # no animals or species: every deployment
    assert team.notify == {"webhook_url": "https://hooks.example.org/animalcentral",
                           "map_url": "http://maps.example.org/ac/"}


def test_a_cluster_rule_is_read_with_its_defaults(tmp_path):
    text = GOOD + '\n[[alert]]\nkind = "cluster"\nradius_m = 200\nwindow_hours = 72\n'
    (rule,) = load_team(write(tmp_path, text)).alerts
    assert (rule.radius_m, rule.window_hours, rule.min_fixes, rule.min_hours) == (200.0, 72.0, 2, None)
    text += "min_fixes = 3\nmin_hours = 1.5\n"
    (rule,) = load_team(write(tmp_path, text)).alerts
    assert (rule.min_fixes, rule.min_hours) == (3, 1.5)
    assert rule.settings() == {"kind": "cluster", "name": "cluster-1", "severity": "warning", "radius_m": 200.0,
                               "window_hours": 72.0, "min_fixes": 3, "min_hours": 1.5}


def test_no_alerts_and_no_notify_is_fine(tmp_path):
    team = load_team(write(tmp_path, GOOD))
    assert team.alerts == [] and team.notify == {}


def test_a_geofence_area_can_be_a_geojson_file_next_to_the_team_file(tmp_path):
    import json
    ring = [[-75.34, 36.2], [-75.1, 36.17], [-75.07, 36.4], [-75.31, 36.43], [-75.34, 36.2]]
    (tmp_path / "areas").mkdir()
    (tmp_path / "areas" / "wea.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"name": "WEA"}, "geometry": {"type": "Polygon", "coordinates": [ring]}},
        {"type": "Feature", "properties": {}, "geometry": {"type": "MultiPolygon", "coordinates": [
            [[[-70, 40], [-69, 40], [-69, 41], [-70, 40]]]]}}]}), encoding="utf-8")
    text = GOOD + '\n[[alert]]\nkind = "geofence"\narea = "areas/wea.geojson"\non = "exit"\n'
    rule = load_team(write(tmp_path, text)).alerts[0]
    assert rule.area_wkt == ("MULTIPOLYGON(((-75.34 36.2,-75.1 36.17,-75.07 36.4,-75.31 36.43,-75.34 36.2)),"
                             "((-70 40,-69 40,-69 41,-70 40)))")
    assert rule.on == "exit" and rule.area_name == "wea"  # no area_name: the file's name


GEOFENCE = '\n[[alert]]\nkind = "geofence"\non = "enter"\narea = "{}"\n'


@pytest.mark.parametrize("area, message", [
    ("POLYGON((0 0,1 0,1 1))", "a ring needs at least 4 points"),
    ("POLYGON((0 0,1 0,1 1,0 1))", "is not closed"),
    ("POLYGON((0 0,1 0,1 x,0 0))", "not a polygon"),
    ("POLYGON((0 0,200 0,1 1,0 0))", "outside -180..180"),
    ("LINESTRING(0 0,1 1)", "neither WKT"),
    ("nowhere.geojson", "neither WKT"),
])
def test_bad_geofence_areas_are_clear_errors(tmp_path, area, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, GOOD + GEOFENCE.format(area)))
    assert "alert 1 (geofence-1): area" in str(exc.value) and message in str(exc.value)


def test_a_geojson_file_without_polygons_is_a_clear_error(tmp_path):
    (tmp_path / "line.geojson").write_text('{"type": "LineString", "coordinates": [[0, 0], [1, 1]]}')
    with pytest.raises(TeamError, match="line.geojson has no Polygon or MultiPolygon"):
        load_team(write(tmp_path, GOOD + GEOFENCE.format("line.geojson")))
    (tmp_path / "bad.geojson").write_text("{not json")
    with pytest.raises(TeamError, match="bad.geojson is not valid JSON"):
        load_team(write(tmp_path, GOOD + GEOFENCE.format("bad.geojson")))


@pytest.mark.parametrize("rule, message", [
    ('kind = "teleport"', "alert 1: unknown kind 'teleport' (one of silence, geofence, stationary, battery, cluster, "
                          "fire, heat)"),
    ('kind = "cluster"\nradius_m = 200', "alert 1 (cluster-1): missing window_hours"),
    ('kind = "cluster"\nradius_m = 200\nwindow_hours = 72\nmin_fixes = 1', "min_fixes must be a whole number of 2"),
    ('kind = "cluster"\nradius_m = 200\nwindow_hours = 72\nmin_hours = 0', "min_hours must be a number above 0"),
    ('kind = "cluster"\nradius_m = 200\nwindow_hours = 72\nhours = 3', "unknown setting hours (a cluster rule"),
    ('hours = 48', "alert 1: missing kind"),
    ('kind = "silence"', "alert 1 (silence-1): missing hours"),
    ('kind = "silence"\nhours = 0', "alert 1 (silence-1): hours must be a number above 0"),
    ('kind = "silence"\nhours = "two days"', "alert 1 (silence-1): hours must be a number above 0"),
    ('kind = "stationary"\nhours = 72', "alert 1 (stationary-1): missing radius_m"),
    ('kind = "geofence"\narea = "POLYGON((0 0,1 0,1 1,0 0))"', "alert 1 (geofence-1): missing on"),
    ('kind = "geofence"\non = "inside"\narea = "POLYGON((0 0,1 0,1 1,0 0))"', "on must be \"enter\" or \"exit\""),
    ('kind = "geofence"\non = "enter"', "alert 1 (geofence-1): missing area"),
    ('kind = "silence"\nhours = 1\nseverity = "panic"', "severity must be one of info, warning, critical"),
    ('kind = "silence"\nhours = 1\nhour = 2', "alert 1 (silence-1): unknown setting hour"),
    ('kind = "silence"\nhours = 1\nanimals = ["LH-09"]', "animals: LH-09 is not an animal in this file"),
    ('kind = "silence"\nhours = 1\nspecies = ["Chelonia mydas"]', "species: Chelonia mydas is not"),
    ('kind = "silence"\nhours = 1\nanimals = ["LH-01"]\nspecies = ["Caretta caretta"]', "animals or species"),
    ('kind = "silence"\nhours = 1\nanimals = "LH-01"', "animals must be a list"),
    ('kind = "silence"\nhours = 1\nid = "a b"', "id 'a b' may only use"),
    ('kind = "battery"', "alert 1 (battery-1): missing below_v"),
    ('kind = "battery"\nbelow_v = 3.4\nreadings = 0', "readings must be a whole number of 1 or more"),
    ('kind = "battery"\nbelow_v = 3.4\nreadings = 2.5', "readings must be a whole number of 1 or more"),
    ('kind = "battery"\nbelow_v = 3.4\nhours = 2', "unknown setting hours (a battery rule takes below_v, readings"),
])

def test_alert_validation_errors_are_clear(tmp_path, rule, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, GOOD + "\n[[alert]]\n" + rule + "\n"))
    assert message in str(exc.value)


def test_a_battery_rule_reads_its_threshold_and_defaults_to_three_readings(tmp_path):
    rule = '[[alert]]\nkind = "battery"\nbelow_v = 3.4\n\n[[alert]]\nkind = "battery"\nbelow_v = 3\nreadings = 1\n'
    first, second = load_team(write(tmp_path, GOOD + "\n" + rule)).alerts
    assert (first.id, first.below_v, first.readings) == ("battery-1", 3.4, 3)
    assert (second.below_v, second.readings) == (3.0, 1)
    assert first.settings() == {"kind": "battery", "name": "battery-1", "severity": "warning", "below_v": 3.4,
                                "readings": 3}


def test_alert_ids_must_be_unique(tmp_path):
    rule = '\n[[alert]]\nid = "quiet"\nkind = "silence"\nhours = 1\n'
    with pytest.raises(TeamError, match="alert 2: id 'quiet' is used twice"):
        load_team(write(tmp_path, GOOD + rule + rule))


ENVIRONMENT = """
[environment.fire]
map_key_env = "FIRMS_MAP_KEY"

[environment.smoke]
"""


def test_environment_tables_are_read_with_their_defaults(tmp_path):
    team = load_team(write(tmp_path, GOOD + ENVIRONMENT))
    assert team.environment == {"fire": {"map_key_env": "FIRMS_MAP_KEY", "satellites": ["VIIRS_NOAA20", "VIIRS_NOAA21"],
                                         "margin_km": 50.0}, "smoke": {}}
    text = GOOD + ENVIRONMENT.replace('"FIRMS_MAP_KEY"', '"FIRMS_MAP_KEY"\nsatellites = ["MODIS"]\nmargin_km = 20')
    assert load_team(write(tmp_path, text)).environment["fire"] == {
        "map_key_env": "FIRMS_MAP_KEY", "satellites": ["MODIS"], "margin_km": 20.0}
    assert load_team(write(tmp_path, GOOD)).environment == {}


@pytest.mark.parametrize("change, message", [
    (('map_key_env = "FIRMS_MAP_KEY"', ''), "[environment.fire]: missing map_key_env"),
    (('map_key_env = "FIRMS_MAP_KEY"', 'map_key_env = "0123456789abcdef0123456789abcdef"'),
     "[environment.fire]: map_key_env must name an environment variable"),
    (('map_key_env = "FIRMS_MAP_KEY"', 'map_key = "abc"'), "[environment.fire]: unknown setting map_key"),
    (('[environment.smoke]', '[environment.smoke]\nkey_env = "X"'), "[environment.smoke]: unknown setting key_env (it "
                                                                    "takes none"),
    (('[environment.smoke]', '[environment.snow]'),
     "[environment.snow]: unknown source (one of fire, smoke, temperature)"),
    (('"FIRMS_MAP_KEY"', '"FIRMS_MAP_KEY"\nsatellites = ["VIIRS_SNPP_NRT"]'), "satellites must be a list of"),
    (('"FIRMS_MAP_KEY"', '"FIRMS_MAP_KEY"\nsatellites = []'), "satellites must be a list of"),
    (('"FIRMS_MAP_KEY"', '"FIRMS_MAP_KEY"\nmargin_km = 0'), "margin_km must be a number above 0"),
])
def test_environment_validation_errors_are_clear(tmp_path, change, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, (GOOD + ENVIRONMENT).replace(*change)))
    assert message in str(exc.value)
    assert "0123456789abcdef" not in str(exc.value)  # a key pasted in place of a variable name is never echoed


def test_a_fire_rule_is_read_with_its_defaults(tmp_path):
    text = GOOD + ENVIRONMENT + '\n[[alert]]\nkind = "fire"\ndistance_km = 10\n\n[[alert]]\nkind = "fire"\nsmoke = ' \
        '"heavy"\nhours = 6\n\n[[alert]]\nkind = "fire"\ndistance_km = 5\nsmoke = "light"\nmin_confidence = "high"\n'
    near, smoky, both = load_team(write(tmp_path, text)).alerts
    assert (near.distance_km, near.smoke, near.hours, near.min_confidence) == (10.0, None, 24.0, "nominal")
    assert (smoky.distance_km, smoky.smoke, smoky.hours, smoky.min_confidence) == (None, "heavy", 6.0, None)
    assert (both.distance_km, both.smoke, both.min_confidence) == (5.0, "light", "high")
    assert near.settings() == {"kind": "fire", "name": "fire-1", "severity": "warning", "hours": 24.0,
                               "distance_km": 10.0, "min_confidence": "nominal"}


@pytest.mark.parametrize("rule, environment, message", [
    ('kind = "fire"', ENVIRONMENT, "give distance_km (a fire this close), smoke (a plume this dense), or both"),
    ('kind = "fire"\ndistance_km = 10', "\n[environment.smoke]\n", "distance_km needs an [environment.fire] table"),
    ('kind = "fire"\nsmoke = "medium"', "", "smoke needs an [environment.smoke] table"),
    ('kind = "fire"\nsmoke = "thick"', ENVIRONMENT, "smoke must be one of light, medium, heavy, got 'thick'"),
    ('kind = "fire"\ndistance_km = 10\nmin_confidence = "certain"', ENVIRONMENT, "min_confidence must be one of low,"),
    ('kind = "fire"\nsmoke = "light"\nmin_confidence = "low"', ENVIRONMENT, "min_confidence is about fire detections"),
    ('kind = "fire"\ndistance_km = -1', ENVIRONMENT, "distance_km must be a number above 0"),
    ('kind = "fire"\ndistance_km = 10\nradius_m = 5', ENVIRONMENT, "unknown setting radius_m (a fire rule takes"),
])
def test_fire_rule_validation_errors_are_clear(tmp_path, rule, environment, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, GOOD + environment + "\n[[alert]]\n" + rule + "\n"))
    assert message in str(exc.value)


def test_a_heat_rule_is_read(tmp_path):
    text = GOOD + "\n[environment.temperature]\n" + '\n[[alert]]\nkind = "heat"\nabove_c = 14\nhours = 6\n' \
        'months = [9, 5, 6, 7, 8]\n\n[[alert]]\nkind = "heat"\nabove_c = -5\n'
    summer, winter = load_team(write(tmp_path, text)).alerts
    assert (summer.above_c, summer.hours, summer.months) == (14.0, 6.0, (5, 6, 7, 8, 9))
    assert (winter.above_c, winter.hours, winter.months) == (-5.0, None, ())
    assert winter.settings() == {"kind": "heat", "name": "heat-2", "severity": "warning", "above_c": -5.0}


@pytest.mark.parametrize("rule, environment, message", [
    ('kind = "heat"\nabove_c = 14', "", "a heat rule needs an [environment.temperature] table"),
    ('kind = "heat"', "\n[environment.temperature]\n", "alert 1 (heat-1): missing above_c"),
    ('kind = "heat"\nabove_c = "hot"', "\n[environment.temperature]\n", "above_c must be a temperature in °C"),
    ('kind = "heat"\nabove_c = 14\nmonths = [0, 7]', "\n[environment.temperature]\n", "months must be a list of month"),
    ('kind = "heat"\nabove_c = 14\nmonths = []', "\n[environment.temperature]\n", "months must be a list of month"),
    ('kind = "heat"\nabove_c = 14\nhours = 0', "\n[environment.temperature]\n", "hours must be a number above 0"),
])
def test_heat_rule_validation_errors_are_clear(tmp_path, rule, environment, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, GOOD + environment + "\n[[alert]]\n" + rule + "\n"))
    assert message in str(exc.value)


@pytest.mark.parametrize("notify, message", [
    ('webhook_url = "ftp://x"', "[notify]: webhook_url must be an http(s) URL"),
    ('webhook_url = "https://a.example/x"\nwebhook_url_env = "HOOK"', "webhook_url or webhook_url_env, not both"),
    ('webhook_url_env = "hook url"', "[notify]: webhook_url_env must name an environment variable"),
    ('email = "a@b.org"', "[notify]: unknown setting email"),
    ('map_url = "localhost:8000"', "[notify]: map_url must be an http(s) URL"),
])
def test_notify_validation_errors_are_clear(tmp_path, notify, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, GOOD + "\n[notify]\n" + notify + "\n"))
    assert message in str(exc.value)
