"""The ThingsBoard sink against an in-memory ThingsBoard that answers the calls the sink makes, shaped after the
ThingsBoard CE 4.4.1 OpenAPI spec (device, alarm, telemetry and device-API controllers)."""
import json
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest
from typer.testing import CliRunner

from animalcentral import alerts, cli, thingsboard, watch
from animalcentral.canonical import write
from animalcentral.http import Http
from animalcentral.mappers import team as team_mapper
from animalcentral.mappers.common import Mapped
from animalcentral.team import TeamError, load_team
from tests.feed_support import assert_no_secret

UTC = timezone.utc
T0 = datetime(2024, 8, 1, tzinfo=UTC)
H = timedelta(hours=1)
NOW = T0 + 1000 * H
URL = "http://tb.example.org:8080"
API_KEY = "tb_ApiKey-9f8e7d"
ENV = {"TB_API_KEY": API_KEY}
TEAM = f"""
[study]
id = "tb-team"
title = "TB team"
contact = "Lead <lead@example.org>"
license = "CC-BY-4.0"

[[deployment]]
tag = "1"
vendor = "wildlife_computers"
animal = "LH-01"
species = "Caretta caretta"
deploy_on = 2024-08-01T00:00:00Z

[[deployment]]
tag = "2"
vendor = "lotek"
animal = "OS-01"
species = "Pandion haliaetus"
deploy_on = 2024-08-01T00:00:00Z
deploy_off = 2024-08-20T00:00:00Z

[thingsboard]
url = "{URL}/"
api_key_env = "TB_API_KEY"
"""
QUIET = '\n[[alert]]\nid = "quiet"\nname = "Tag silent 48 h"\nkind = "silence"\nhours = 48\nseverity = "critical"\n'
runner = CliRunner()


class FakeThingsBoard:
    """Devices, credentials, attributes, telemetry and alarms of one tenant, in memory."""

    def __init__(self, api_key=API_KEY, login=None):
        self.api_key, self.login = api_key, login
        self.devices, self.tokens, self.attributes, self.telemetry, self.alarms = {}, {}, {}, {}, {}
        self.calls, self.fail = [], {}  # fail: (method, path prefix) -> status

    def add_device(self, name, kind="default", info=None):
        device_id = str(uuid.uuid4())
        self.devices[device_id] = {"id": {"entityType": "DEVICE", "id": device_id}, "name": name, "type": kind,
                                   "label": None, "additionalInfo": info, "version": 1}
        self.tokens[device_id] = f"devtok-{device_id[:8]}"
        self.telemetry[device_id] = {}
        return device_id

    def by_name(self, name):
        return next((d for d in self.devices.values() if d["name"] == name), None)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        body = json.loads(request.content) if request.content else None
        self.calls.append((method, path))
        for (m, prefix), status in self.fail.items():
            if m == method and path.startswith(prefix):
                return httpx.Response(status, json={"status": status, "message": f"boom at {request.url}"})
        if path.startswith("/moved"):
            return httpx.Response(200, json={"data": [], "totalElements": 0, "hasNext": False})
        if path == "/api/auth/login":
            if self.login and (body["username"], body["password"]) == self.login:
                return httpx.Response(200, json={"token": "jwt.abc", "refreshToken": "jwt.refresh"})
            return httpx.Response(401, json={"status": 401, "message": "Invalid username or password"})
        if path.startswith("/api/v1/"):
            token = path.split("/")[3]
            device_id = next((i for i, t in self.tokens.items() if t == token), None)
            if device_id is None:
                return httpx.Response(401)
            for entry in body:
                self.telemetry[device_id][entry["ts"]] = entry["values"]
            return httpx.Response(200)
        auth = request.headers.get("X-Authorization")
        if auth not in (f"ApiKey {self.api_key}", "Bearer jwt.abc"):
            return httpx.Response(401, json={"status": 401, "message": "Authentication failed"})
        if path == "/api/tenant/devices":
            found = [d for d in self.devices.values() if "type" not in q or d["type"] == q["type"]]
            size, page = int(q["pageSize"]), int(q["page"])
            return httpx.Response(200, json={"data": found[page * size:(page + 1) * size], "totalElements": len(found),
                                             "hasNext": (page + 1) * size < len(found)})
        if path == "/api/tenant/device":
            found = self.by_name(q["deviceName"])
            return httpx.Response(200, json=found) if found else httpx.Response(404, json={"status": 404})
        if path == "/api/device" and method == "POST":
            if body.get("id"):
                self.devices[body["id"]["id"]] = {**body, "version": body["version"] + 1}
                return httpx.Response(200, json=self.devices[body["id"]["id"]])
            if self.by_name(body["name"]):
                return httpx.Response(400, json={"status": 400, "message": "Device with such name already exists!"})
            device_id = self.add_device(body["name"], body["type"], body.get("additionalInfo"))
            self.devices[device_id]["label"] = body.get("label")
            return httpx.Response(200, json=self.devices[device_id])
        parts = path.strip("/").split("/")
        if parts[:2] == ["api", "device"] and method == "DELETE":
            for store in (self.devices, self.tokens, self.telemetry, self.attributes):
                store.pop(parts[2], None)
            self.alarms = {k: a for k, a in self.alarms.items() if a["originator"]["id"] != parts[2]}
            return httpx.Response(200)
        if parts[:2] == ["api", "device"] and parts[3:] == ["credentials"]:
            return httpx.Response(200, json={"credentialsType": "ACCESS_TOKEN", "credentialsId": self.tokens[parts[2]]})
        if parts[:3] == ["api", "plugins", "telemetry"] and parts[5] == "attributes":
            self.attributes.setdefault(parts[4], {}).update(body)
            return httpx.Response(200)
        if parts[:3] == ["api", "plugins", "telemetry"] and method == "DELETE":
            start, end = int(q["startTs"]), int(q["endTs"])
            self.telemetry[parts[4]] = {ts: v for ts, v in self.telemetry[parts[4]].items() if not start <= ts < end}
            return httpx.Response(200)
        if path == "/api/alarm" and method == "POST":
            if body.get("id"):
                self.alarms[body["id"]["id"]].update(body)
                return httpx.Response(200, json=self.alarms[body["id"]["id"]])
            for a in self.alarms.values():  # ThingsBoard's dedup: one active alarm per originator and type
                if a["originator"] == body["originator"] and a["type"] == body["type"] and not a["cleared"]:
                    a.update(body)
                    return httpx.Response(200, json=a)
            alarm_id = str(uuid.uuid4())
            self.alarms[alarm_id] = {**body, "id": {"entityType": "ALARM", "id": alarm_id}, "cleared": False}
            return httpx.Response(200, json=self.alarms[alarm_id])
        if parts[:2] == ["api", "alarm"] and parts[-1] == "clear":
            self.alarms[parts[2]]["cleared"] = True
            return httpx.Response(200, json=self.alarms[parts[2]])
        if parts[:3] == ["api", "alarm", "DEVICE"]:
            found = [a for a in self.alarms.values() if a["originator"]["id"] == parts[3] and not a["cleared"]]
            return httpx.Response(200, json={"data": found, "totalElements": len(found), "hasNext": False})
        raise AssertionError(f"unexpected call {method} {request.url}")

    def device(self, animal):
        return next(d for d in self.devices.values() if d["name"].startswith(f"{animal} ("))

    def active(self):
        return sorted((self.devices[a["originator"]["id"]]["name"], a["type"], a["severity"])
                      for a in self.alarms.values() if not a["cleared"])


@pytest.fixture
def tb(httpx_mock):
    fake = FakeThingsBoard()
    httpx_mock.add_callback(fake, is_reusable=True)
    return fake


@pytest.fixture
def make_team(tmp_path):
    def make(text=TEAM, extra=""):
        path = tmp_path / "team.toml"
        path.write_text(text + extra, encoding="utf-8")
        return load_team(path)
    return make


def dep_uid(team, animal):
    return team_mapper.deployment_uid(team.key(next(d for d in team.deployments if d.animal == animal)))


def seed(db, team, animal, *hours, flags=()):
    m = team_mapper.map_study(team.id, team.study)
    for d in team.deployments:
        m.extend(team_mapper.map_deployment(team.key(d), team.payload(d)))
    m.event += [{"uid": f"team:{animal}:{h}", "deployment_uid": dep_uid(team, animal), "study_uid": f"team:{team.id}",
                 "ts": T0 + h * H, "geom": f"POINT({-75 + h / 100} 35)", "sensor_type": "argos", "loc_quality": "2",
                 "loc_error_m": 500.0, "qc_flags": list(flags), "scientific_name": "Caretta caretta",
                 "source": "team", "source_record_id": f"{animal}:{h}"} for h in hours]
    write(db, Mapped(**{k: getattr(m, k) for k in ("study", "individual", "tag", "deployment", "event")},
                     overwrite=m.overwrite))
    db.commit()


def push(db, team, now=NOW, env=ENV):
    return thingsboard.run(db, team, now, env=env, http=Http(sleep=lambda s: None, retries=0))


# --- team file -----------------------------------------------------------------------------------------------------

def test_the_thingsboard_table_is_read_with_its_defaults(make_team):
    assert make_team().thingsboard == {"url": URL, "api_key_env": "TB_API_KEY", "device_limit": 1000}
    assert make_team(TEAM.split("[thingsboard]")[0]).thingsboard == {}


@pytest.mark.parametrize("table, error", [
    ('url = "localhost:8080"\napi_key_env = "K"', r"url must be the http\(s\) address"),
    ('url = "http://x"', "give api_key_env"),
    ('url = "http://x"\nusername_env = "U"', "give api_key_env"),
    ('url = "http://x"\napi_key_env = "K"\nusername_env = "U"\npassword_env = "P"', "not both"),
    ('url = "http://x"\napi_key_env = "tb_ApiKey-123"', "must name an environment variable"),
    ('url = "http://x"\napi_key_env = "K"\nprune_after_days = -1', "prune_after_days must be a whole number of 0"),
    ('url = "http://x"\napi_key_env = "K"\ndevice_limit = 0', "device_limit must be a whole number of 1"),
    ('url = "http://x"\napi_key_env = "K"\ntoken = "abc"', "unknown setting token"),
])
def test_a_bad_thingsboard_table_is_refused(make_team, table, error):
    with pytest.raises(TeamError, match=error):
        make_team(TEAM.split("[thingsboard]")[0], f"[thingsboard]\n{table}\n")


def test_rules_sharing_a_name_get_their_id_in_the_alarm_type(make_team):
    team = make_team(extra=QUIET + QUIET.replace('id = "quiet"', 'id = "quiet-2"') + '[[alert]]\nkind = "silence"\n'
                     'hours = 9\n')
    assert thingsboard.alarm_types(team) == {"quiet": "Tag silent 48 h (quiet)", "quiet-2": "Tag silent 48 h (quiet-2)",
                                             "silence-3": "silence-3"}


def test_device_names_add_the_date_when_one_tag_goes_on_one_animal_twice(make_team):
    again = ('\n[[deployment]]\ntag = "1"\nvendor = "wildlife_computers"\nanimal = "LH-01"\nspecies = "Caretta caretta"'
             '\ndeploy_on = 2025-08-01T00:00:00Z\n')
    on, second = 'deploy_on = 2024-08-01T00:00:00Z\n', '\n[[deployment]]\ntag = "2"'
    first = TEAM.replace(on + second, on + 'deploy_off = 2025-01-01T00:00:00Z\n' + second)
    assert sorted(thingsboard.device_names(make_team(first, again)).values()) == [
        "LH-01 (1, 2024-08-01)", "LH-01 (1, 2025-08-01)", "OS-01 (2)"]


def test_telemetry_is_the_fix_at_its_time_in_milliseconds():
    row = {"ts": datetime(2024, 8, 1, 0, 0, 0, 999999, tzinfo=UTC), "lat": 35.0, "lon": -75.0, "sensor_type": "argos",
           "loc_quality": None, "loc_error_m": None, "qc_flags": ["speed", "low_quality"]}
    assert thingsboard.telemetry(row) == {"ts": 1722470400999, "values": {
        "latitude": 35.0, "longitude": -75.0, "sensor_type": "argos", "loc_quality": "",
        "qc_flags": "speed,low_quality"}}


# --- client --------------------------------------------------------------------------------------------------------

def test_a_username_and_password_log_in_once_for_a_bearer_token(httpx_mock):
    fake = FakeThingsBoard(api_key=None, login=("lead@example.org", "pw&<x>"))
    httpx_mock.add_callback(fake, is_reusable=True)
    client = thingsboard.Client({"url": URL, "username_env": "U", "password_env": "P"},
                                {"U": "lead@example.org", "P": "pw&<x>"}, Http(sleep=lambda s: None, retries=0))
    assert client.device_count() == 0 and client.device_by_name("nope") is None
    assert [c for c in fake.calls if c[1] == "/api/auth/login"] == [("POST", "/api/auth/login")]


def test_a_refused_login_names_the_problem_and_no_secret(httpx_mock):
    httpx_mock.add_callback(FakeThingsBoard(), is_reusable=True)
    client = thingsboard.Client({"url": URL, "api_key_env": "K"}, {"K": "wrong-key-123"},
                                Http(sleep=lambda s: None, retries=0))
    with pytest.raises(thingsboard.ThingsBoardError, match="refused the credentials") as exc:
        client.device_count()
    assert "wrong-key-123" not in str(exc.value)


def test_a_missing_environment_variable_is_named():
    with pytest.raises(thingsboard.ThingsBoardError, match="set TB_API_KEY in the environment"):
        thingsboard.Client({"url": URL, "api_key_env": "TB_API_KEY"}, {})


@pytest.mark.db
def test_device_tokens_in_urls_are_masked_in_errors(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1)
    tb.fail[("POST", "/api/v1/")] = 500
    with pytest.raises(thingsboard.ThingsBoardError) as exc:
        push(db, team)
    assert "returned 500" in str(exc.value) and "devtok-" not in str(exc.value)
    assert_no_secret(str(exc.value))


@pytest.mark.db
def test_a_refused_device_token_is_named_and_masked(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1)
    tb.fail[("POST", "/api/v1/")] = 401
    with pytest.raises(thingsboard.ThingsBoardError, match="refused a device's access token") as exc:
        push(db, team)
    assert "devtok-" not in str(exc.value) and "/api/v1/***/telemetry" in str(exc.value)


def test_a_redirect_is_not_followed_and_says_what_to_do(httpx_mock):
    httpx_mock.add_response(status_code=302, headers={"Location": "http://elsewhere.example.net/moved"})
    client = thingsboard.Client({"url": URL, "api_key_env": "K"}, {"K": API_KEY})
    with pytest.raises(thingsboard.ThingsBoardError, match="redirected .* set \\[thingsboard\\] url") as exc:
        client.device_count()
    assert API_KEY not in str(exc.value) and len(httpx_mock.get_requests()) == 1
    client.close()


def test_verbose_logging_keeps_request_urls_out_of_the_log():
    import logging
    cli._setup(verbose=True)
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


# --- push ----------------------------------------------------------------------------------------------------------

@pytest.mark.db
def test_a_push_makes_a_device_per_deployment_and_posts_every_fix(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1, 2, 3)
    result = push(db, team)
    assert (result.devices, result.created, result.posted) == (2, 2, 3)
    turtle = tb.device("LH-01")
    assert (turtle["name"], turtle["type"], turtle["label"]) == ("LH-01 (1)", "animal-tag", "LH-01, Caretta caretta")
    assert turtle["additionalInfo"]["animalcentral"] == {"study": "tb-team", "deployment": dep_uid(team, "LH-01")}
    assert tb.attributes[turtle["id"]["id"]] | {"deployment": None} == {
        "study": "tb-team", "study_title": "TB team", "animal": "LH-01", "species": "Caretta caretta", "tag": "1",
        "vendor": "Wildlife Computers", "deploy_on": "2024-08-01T00:00:00Z", "deploy_off": "", "license": "CC-BY-4.0",
        "deployment": None}
    assert tb.attributes[tb.device("OS-01")["id"]["id"]]["deploy_off"] == "2024-08-20T00:00:00Z"
    points = tb.telemetry[turtle["id"]["id"]]
    assert sorted(points) == [thingsboard.ms(T0 + h * H) for h in (1, 2, 3)]
    assert points[thingsboard.ms(T0 + H)] == {"latitude": 35.0, "longitude": -74.99, "sensor_type": "argos",
                                               "loc_quality": "2", "loc_error_m": 500.0, "qc_flags": ""}
    assert "fixes posted" in result.line()


@pytest.mark.db
def test_a_second_push_changes_nothing(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1, 2)
    push(db, team)
    before = len(tb.calls)
    again = push(db, team)
    assert (again.created, again.posted, again.opened, again.cleared, again.deleted) == (0, 0, 0, 0, 0)
    assert not any(method == "POST" and path in ("/api/device", "/api/alarm") or path.startswith("/api/v1/")
                   for method, path in tb.calls[before:])


@pytest.mark.db
def test_only_new_or_changed_fixes_are_posted_and_gone_ones_deleted(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1, 2, 3)
    push(db, team)
    db.execute("update canonical.event set qc_flags = '{speed}' where uid = 'team:LH-01:2'")
    db.execute("delete from canonical.event where uid = 'team:LH-01:3'")
    db.commit()
    seed(db, team, "LH-01", 4)
    result = push(db, team)
    assert (result.posted, result.deleted) == (2, 1)
    points = tb.telemetry[tb.device("LH-01")["id"]["id"]]
    assert sorted(points) == [thingsboard.ms(T0 + h * H) for h in (1, 2, 4)]
    assert points[thingsboard.ms(T0 + 2 * H)]["qc_flags"] == "speed"


@pytest.mark.db
def test_a_device_deleted_in_thingsboard_is_made_again_with_its_whole_history(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1, 2)
    push(db, team)
    old = tb.device("LH-01")["id"]["id"]
    for store in (tb.devices, tb.tokens, tb.telemetry):
        del store[old]
    result = push(db, team)
    assert (result.created, result.posted) == (1, 2)
    assert len(tb.telemetry[tb.device("LH-01")["id"]["id"]]) == 2


@pytest.mark.db
def test_a_device_name_taken_by_another_device_is_left_alone_and_the_rest_pushed(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1)
    seed(db, team, "OS-01", 1)
    theirs = tb.add_device("LH-01 (1)")
    with pytest.raises(thingsboard.ThingsBoardError, match="LH-01 \\(1\\): ThingsBoard already has a device named"):
        push(db, team)
    assert tb.devices[theirs]["additionalInfo"] is None and tb.telemetry[theirs] == {}
    assert len(tb.telemetry[tb.device("OS-01")["id"]["id"]]) == 1


@pytest.mark.db
def test_open_alerts_are_alarms_and_closed_ones_are_cleared(db, make_team, tb):
    team = make_team(extra=QUIET)
    seed(db, team, "LH-01", 1, 2)
    seed(db, team, "OS-01", 1, 2)
    alerts.evaluate(db, team, NOW)  # both silent since hour 2; the osprey's alert closed when its deployment ended
    result = push(db, team)
    assert result.opened == 1 and tb.active() == [("LH-01 (1)", "Tag silent 48 h", "CRITICAL")]
    alarm = next(a for a in tb.alarms.values() if tb.devices[a["originator"]["id"]]["name"] == "LH-01 (1)")
    assert alarm["startTs"] == thingsboard.ms(T0 + 50 * H)
    assert alarm["details"]["source"] == "animalcentral" and "no fix for more than 48 h" in alarm["details"]["message"]
    seed(db, team, "LH-01", 999)  # the turtle's tag reports again: its alert closes
    alerts.evaluate(db, team, NOW)
    result = push(db, team)
    assert (result.opened, result.cleared) == (0, 1) and tb.active() == []


@pytest.mark.db
def test_a_rebuilt_alert_keeps_its_alarm_and_other_alarms_are_left_alone(db, make_team, tb):
    team = make_team(extra=QUIET)
    seed(db, team, "LH-01", 1)
    alerts.evaluate(db, team, NOW)
    push(db, team)
    turtle = tb.device("LH-01")["id"]["id"]
    tb.alarms["theirs"] = {"id": {"id": "theirs"}, "type": "Battery low", "cleared": False, "details": {},
                           "originator": {"entityType": "DEVICE", "id": turtle}, "severity": "MAJOR"}
    ours = next(i for i, a in tb.alarms.items() if a["type"] == "Tag silent 48 h")
    alerts.rebuild(db, team, NOW)  # new alert ids, the same episode: the alarm is updated, not raised again
    result = push(db, team)
    assert (result.opened, result.updated, result.cleared) == (0, 1, 0)
    assert sorted(a["type"] for a in tb.alarms.values() if not a["cleared"]) == ["Battery low", "Tag silent 48 h"]
    assert tb.alarms[ours]["details"]["alert_id"] == db.execute("select id from ops.alert where deployment_uid = %s",
                                                                (dep_uid(team, "LH-01"),)).fetchone()["id"]


@pytest.mark.db
def test_a_severity_change_updates_the_alarm_in_place(db, make_team, tb):
    team = make_team(extra=QUIET)
    seed(db, team, "LH-01", 1)
    alerts.evaluate(db, team, NOW)
    push(db, team)
    team = make_team(extra=QUIET.replace("critical", "info"))
    alerts.evaluate(db, team, NOW)
    result = push(db, team)
    assert (result.opened, result.updated, result.cleared) == (0, 1, 0)
    assert tb.active() == [("LH-01 (1)", "Tag silent 48 h", "INDETERMINATE")]


@pytest.mark.db
def test_a_telemetry_failure_still_leaves_the_alarms_up_to_date(db, make_team, tb):
    team = make_team(extra=QUIET)
    seed(db, team, "LH-01", 1)
    alerts.evaluate(db, team, NOW)
    tb.fail[("POST", "/api/v1/")] = 500
    with pytest.raises(thingsboard.ThingsBoardError):
        push(db, team)
    assert tb.active() == [("LH-01 (1)", "Tag silent 48 h", "CRITICAL")]


@pytest.mark.db
def test_a_corrected_deploy_on_reuses_the_device_and_posts_the_history_again(db, make_team, tb, caplog):
    team = make_team()
    seed(db, team, "LH-01", 1, 2)
    push(db, team)
    turtle = tb.device("LH-01")["id"]["id"]
    fixed = make_team(TEAM.replace("deploy_on = 2024-08-01T00:00:00Z", "deploy_on = 2024-07-31T22:00:00Z", 1))
    seed(db, fixed, "LH-01")  # the corrected deployment, then its fixes as a new map would resolve them
    db.execute("update canonical.event set deployment_uid = %s", (dep_uid(fixed, "LH-01"),))
    db.commit()
    result = push(db, fixed)
    assert (result.created, result.posted, result.stale, result.problems) == (0, 2, [], [])
    assert tb.device("LH-01")["id"]["id"] == turtle and len(tb.devices) == 2
    assert tb.device("LH-01")["additionalInfo"]["animalcentral"]["deployment"] == dep_uid(fixed, "LH-01")
    assert tb.attributes[turtle]["deploy_on"] == "2024-07-31T22:00:00Z"
    assert push(db, fixed).posted == 0


@pytest.mark.db
def test_attributes_are_saved_again_only_when_they_change(db, make_team, tb):
    team = make_team()
    push(db, team)
    saves = lambda: sum(1 for m, path in tb.calls if path.endswith("/attributes/SERVER_SCOPE"))  # noqa: E731
    assert saves() == 2
    push(db, team)
    assert saves() == 2
    push(db, make_team(TEAM.replace('license = "CC-BY-4.0"', 'license = "CC0-1.0"')))
    assert saves() == 4


@pytest.mark.db
def test_without_prune_ended_and_removed_deployments_keep_their_devices(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1)
    push(db, team)
    fewer = make_team(TEAM.replace('[[deployment]]\ntag = "1"', '[[unused]]\ntag = "1"', 1))
    result = push(db, fewer, now=NOW + timedelta(days=400))
    assert len(tb.devices) == 2 and result.pruned == 0
    assert result.stale == ["LH-01 (1)"] and "delete them in ThingsBoard when done with them" in result.line()


@pytest.mark.db
def test_prune_deletes_devices_of_long_ended_deployments_but_never_removed_ones(db, make_team, tb):
    team = make_team(extra="prune_after_days = 30\n")
    seed(db, team, "LH-01", 1)
    seed(db, team, "OS-01", 1)
    push(db, team, now=datetime(2024, 9, 1, tzinfo=UTC))  # the osprey ended on 08-20: 12 days, kept
    assert len(tb.devices) == 2
    result = push(db, team, now=datetime(2024, 9, 20, tzinfo=UTC))  # 31 days
    assert (result.pruned, result.devices) == (1, 1) and [d["name"] for d in tb.devices.values()] == ["LH-01 (1)"]
    assert db.execute("select count(*) as n from ops.sink_event where deployment_uid = %s",
                      (dep_uid(team, "OS-01"),)).fetchone()["n"] == 0
    fewer = make_team(TEAM.replace('[[deployment]]\ntag = "1"', '[[unused]]\ntag = "1"', 1), "prune_after_days = 30\n")
    result = push(db, fewer, now=datetime(2024, 9, 20, tzinfo=UTC))  # LH-01 taken out of the file: listed, kept
    assert (result.pruned, result.stale, len(tb.devices)) == (0, ["LH-01 (1)"], 1)


@pytest.mark.db
def test_nearing_the_device_limit_is_a_warning(db, make_team, tb, caplog):
    team = make_team(extra="device_limit = 3\n")
    seed(db, team, "LH-01", 1)
    tb.add_device("someone else's sensor")
    result = push(db, team)
    assert "this ThingsBoard tenant holds 3 devices of the 3 the licence allows" in result.line()
    assert "licence allows" in caplog.text


@pytest.mark.db
def test_the_cli_pushes_and_records_a_run(db, make_team, tb, tmp_path, monkeypatch):
    make_team()
    monkeypatch.setenv("TB_API_KEY", API_KEY)
    monkeypatch.setattr(cli, "connect", lambda: _Borrowed(db))
    seed(db, load_team(tmp_path / "team.toml"), "LH-01", 1)
    out = runner.invoke(cli.app, ["push", "thingsboard", str(tmp_path / "team.toml")])
    assert out.exit_code == 0, out.output
    assert "2 devices (2 new), 1 fixes posted" in out.output
    run = db.execute("select step, status, records from ops.ingest_run").fetchone()
    assert (run["step"], run["status"], run["records"]) == ("thingsboard", "ok", 1)


def test_the_cli_refuses_a_team_file_without_a_thingsboard_table(make_team, tmp_path):
    make_team(TEAM.split("[thingsboard]")[0])
    out = runner.invoke(cli.app, ["push", "thingsboard", str(tmp_path / "team.toml")])
    assert out.exit_code == 2 and "has no [thingsboard] table" in out.output


def test_the_cli_knows_one_target(make_team, tmp_path):
    make_team()
    out = runner.invoke(cli.app, ["push", "influx", str(tmp_path / "team.toml")])
    assert out.exit_code == 2 and "the one target is thingsboard" in out.output


@pytest.mark.db
def test_watch_pushes_after_the_alerts_only_for_a_team_with_thingsboard(db, make_team, tb, monkeypatch):
    monkeypatch.setenv("TB_API_KEY", API_KEY)
    team = make_team(extra=QUIET)
    seed(db, team, "LH-01", 1)
    watch.run_cycle(db, team, [], now=NOW, tiles_every=H, echo=lambda line: None)
    steps = [r["step"] for r in db.execute("select step from ops.ingest_run order by id")]
    assert steps[steps.index("alerts"):][:2] == ["alerts", "thingsboard"]
    assert tb.active() == [("LH-01 (1)", "Tag silent 48 h", "CRITICAL")]
    message = db.execute("select message from ops.ingest_run where step = 'thingsboard'").fetchone()["message"]
    assert message.startswith("thingsboard: 2 devices (2 new), 1 fixes posted, 1 alarms raised")
    plain = make_team(TEAM.split("[thingsboard]")[0])
    db.execute("truncate ops.ingest_run cascade")
    db.commit()
    watch.run_cycle(db, plain, [], now=NOW, tiles_every=H, echo=lambda line: None)
    assert "thingsboard" not in [r["step"] for r in db.execute("select step from ops.ingest_run")]


class _Borrowed:
    """cli.connect() stand-in that lends the test connection without closing it."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


@pytest.mark.db
def test_a_fix_moved_to_another_deployment_is_posted_to_its_device(db, make_team, tb):
    team = make_team()
    seed(db, team, "LH-01", 1, 2)
    push(db, team)
    db.execute("update canonical.event set deployment_uid = %s where uid = 'team:LH-01:2'", (dep_uid(team, "OS-01"),))
    db.commit()
    result = push(db, team)
    assert (result.posted, result.deleted) == (1, 1)
    assert sorted(tb.telemetry[tb.device("LH-01")["id"]["id"]]) == [thingsboard.ms(T0 + H)]
    assert sorted(tb.telemetry[tb.device("OS-01")["id"]["id"]]) == [thingsboard.ms(T0 + 2 * H)]
    assert push(db, team).posted == 0


@pytest.mark.db
def test_the_battery_voltage_goes_with_the_fix(db, make_team, tb):
    from psycopg.types.json import Jsonb
    team = make_team()
    seed(db, team, "LH-01", 1, 2)
    db.execute("insert into raw.record (source, kind, source_key, payload) values ('team', 'fix', 'LH-01:1', %s)",
               (Jsonb({"row": {"extras": {"main_v": 3.41}}}),))
    db.commit()
    push(db, team)
    points = tb.telemetry[tb.device("LH-01")["id"]["id"]]
    assert points[thingsboard.ms(T0 + H)]["battery_v"] == 3.41 and "battery_v" not in points[thingsboard.ms(T0 + 2 * H)]
    db.execute("update raw.record set payload = %s where source_key = 'LH-01:1'",
               (Jsonb({"row": {"extras": {"main_v": 3.30}}}),))
    db.commit()
    assert push(db, team).posted == 1 and points[thingsboard.ms(T0 + H)]["battery_v"] == 3.30


def test_the_committed_dashboard_follows_animal_tags_by_type_and_species_and_reads_keys_the_sink_writes():
    from pathlib import Path
    board = json.loads((Path(__file__).resolve().parents[1] / "thingsboard" / "wildlife-monitoring-dashboard.json")
                       .read_text(encoding="utf-8"))
    config = board["configuration"]
    for alias in config["entityAliases"].values():  # no device ids: a new tag, or a remade device, shows up
        kind = alias["filter"]["type"]
        assert kind in ("deviceType", "stateEntity"), alias["alias"]
        if kind == "deviceType":
            assert alias["filter"]["deviceTypes"] == [thingsboard.DEVICE_TYPE]
        else:
            assert alias["filter"].get("defaultStateEntity") is None
    groups = {f["filter"]: f["keyFilters"][0] for f in config["filters"].values()}
    assert {g["key"]["key"] for g in groups.values()} == {"species"}
    from animalcentral.team import Deployment, Team
    d = Deployment("1", "lotek", "OS-01", "Pandion haliaetus", T0, None)
    team = Team({"id": "t", "title": "T", "license": "L"}, [d])
    written = set(thingsboard.KEYS) | set(thingsboard.attributes(team, d)) | {"active"}  # active: ThingsBoard's own
    used = set()
    for w in config["widgets"].values():
        settings = w["config"].get("settings") or {}
        sources = list(w["config"].get("datasources") or [])
        for item in settings.get("markers", []) + settings.get("trips", []):
            sources.append({"dataKeys": [item[k] for k in ("xKey", "yKey") if item.get(k)]
                            + item.get("additionalDataKeys", [])})
        for s in sources:
            used |= {k["name"] for k in s.get("dataKeys", []) if k["type"] in ("timeseries", "attribute")}
    assert used <= written and {"latitude", "longitude", "battery_v", "species"} <= used  # no key the sink never writes

def test_an_environment_url_overrides_the_team_file_s_for_a_container_next_to_thingsboard():
    settings = {"url": URL, "api_key_env": "K"}
    assert thingsboard.Client(settings, {"K": API_KEY}).url == URL
    inside = thingsboard.Client(settings, {"K": API_KEY, thingsboard.URL_ENV: "http://thingsboard:8080/"})
    assert inside.url == "http://thingsboard:8080"
