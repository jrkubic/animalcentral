"""ThingsBoard, the operational sink (design §6): a team's deployments as ThingsBoard devices, their fixes as
telemetry and their open alerts as alarms. Written against ThingsBoard CE 4.4 (its REST API as its own OpenAPI spec
describes it); every call used is in CE 3.x as well, except API keys (4.3 on), which a username and password replace.

push() makes ThingsBoard match the database, so running it twice changes nothing and a run that failed is caught up
by the next. Every write is idempotent for that reason, and the shared Http client may retry it:

- Devices: one per deployment, named "<animal> (<tag>)" (plus the deployment date when the team deploys one tag on
  one animal twice), of type animal-tag, labelled "<animal>, <species>", with the study, species, vendor and
  deployment window as server attributes.
  A device carries its study and deployment in additionalInfo. A device of the same name is taken over only when
  it is the team's own for a deployment the file no longer has (a corrected deploy_on); any other is never touched.
- Telemetry: each fix is posted through the device HTTP API (POST /api/v1/<token>/telemetry, so the device profile's
  rule chain sees it, as it would a tag's own upload) as latitude, longitude, sensor_type, loc_quality, loc_error_m,
  qc_flags and battery_v (where the vendor reports it: Lotek, Vectronic) at the fix time. ops.sink_event remembers
  each fix as posted: a fix is posted again only when it changes (new QC flags, a re-import), one that is gone is
  deleted from
  ThingsBoard, and a device made anew (a new or reset ThingsBoard) gets its whole history. ThingsBoard keys
  telemetry by time, so of two fixes of one deployment at the same millisecond (Lotek keeps both) it holds the one
  posted last.
- Alarms: one active alarm per open alert, of type = the rule's name (alarm_types), updated in place when the alert
  changes and cleared once it closes. ThingsBoard mirrors the alerts open at each push: one that opened and closed
  between two pushes reaches the log and the webhook but not ThingsBoard, and an alarm cleared by hand in
  ThingsBoard while its alert is open is raised again.
- The device count: each device ThingsBoard holds counts toward its licence (CE 4.4 on: 1,000 for non-commercial use,
  100 for commercial). Over 90% of [thingsboard] device_limit is a warning. With prune_after_days, the devices of
  deployments that ended that many days ago are deleted (with their telemetry and alarms; the fixes stay in the
  database). Devices of deployments the team file no longer has are listed, never deleted.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

import psycopg

from animalcentral import alerts as alert_rules
from animalcentral.feeds.common import Secrets
from animalcentral.http import Http, HttpError
from animalcentral.mappers.team import deployment_uid
from animalcentral.ops import get_cursor, set_cursor
from animalcentral.team import VENDORS, Deployment, Team, iso_z

log = logging.getLogger(__name__)
URL_ENV = "ANIMALCENTRAL_THINGSBOARD_URL"  # overrides [thingsboard] url when set (see Client)
DEVICE_TYPE = "animal-tag"
MARK = "animalcentral"  # the additionalInfo key and the alarm details' `source` that tell our devices and alarms apart
SEVERITY = {"critical": "CRITICAL", "warning": "WARNING", "info": "INDETERMINATE"}
KEYS = ("latitude", "longitude", "sensor_type", "loc_quality", "loc_error_m", "qc_flags", "battery_v")
BATCH = 500  # fixes per telemetry POST, about 60 kB
PAGE = 100
WARN_AT = 0.9  # of device_limit
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# What a fix looks like to ThingsBoard; a change to any of it posts the fix again. The time as epoch seconds, so the
# digest does not depend on the session's TimeZone or DateStyle.
VOLTS = "(r.payload #>> '{row,extras,main_v}')::float8"  # main battery voltage (Lotek, Vectronic), from the raw row
DIGEST = ("md5(concat_ws('|', extract(epoch from e.ts), ST_X(e.geom), ST_Y(e.geom), e.sensor_type, e.loc_quality, "
          f"e.loc_error_m, array_to_string(e.qc_flags, ','), {VOLTS}))")
TO_POST_SQL = f"""
select e.uid, e.deployment_uid, e.ts, ST_X(e.geom) as lon, ST_Y(e.geom) as lat, e.sensor_type, e.loc_quality,
       e.loc_error_m, e.qc_flags, {VOLTS} as volts, {DIGEST} as digest
from canonical.event e
left join raw.record r on r.source = 'team' and r.kind = 'fix' and r.source_key = e.source_record_id
left join ops.sink_event s  -- as posted to this deployment's device: a fix moved to another one is posted there
  on s.sink = %(sink)s and s.event_uid = e.uid and s.deployment_uid = e.deployment_uid
where e.study_uid = %(study)s and e.sensor_type not in ('acoustic', 'deployment')
  and e.deployment_uid = any(%(deps)s) and s.digest is distinct from {DIGEST}
order by e.deployment_uid, e.ts, e.uid
"""
# Posted fixes that are gone, or that moved to another deployment (an edited team file): deleted from ThingsBoard.
GONE_SQL = """
select s.event_uid, s.deployment_uid, s.ts from ops.sink_event s
left join canonical.event e on e.uid = s.event_uid
where s.sink = %(sink)s and s.deployment_uid = any(%(deps)s)
  and (e.uid is null or e.deployment_uid <> s.deployment_uid)
order by s.deployment_uid, s.ts
"""
UPSERT_POSTED = """
insert into ops.sink_event (sink, event_uid, deployment_uid, ts, digest) values (%s, %s, %s, %s, %s)
on conflict (sink, event_uid) do update set deployment_uid = excluded.deployment_uid, ts = excluded.ts,
  digest = excluded.digest, posted_at = now()
"""


class ThingsBoardError(RuntimeError):
    """ThingsBoard refused or could not be reached, or a deployment could not be pushed. The message is redacted."""


class NameTaken(ThingsBoardError):
    """A device of the deployment's name exists that animalcentral did not make for it."""


def ms(ts: datetime) -> int:
    return (ts - EPOCH) // timedelta(milliseconds=1)


def sink_key(team: Team) -> str:
    return f"thingsboard:{team.id}"


def device_names(team: Team) -> dict[str, str]:
    """deployment uid -> device name: "<animal> (<tag>)", with the date when one tag goes on one animal twice."""
    def short(d: Deployment) -> str:
        return f"{d.animal} ({d.tag})"
    counts: dict[str, int] = {}
    for d in team.deployments:
        counts[short(d)] = counts.get(short(d), 0) + 1
    return {deployment_uid(team.key(d)): short(d) if counts[short(d)] == 1
            else f"{d.animal} ({d.tag}, {d.deploy_on:%Y-%m-%d})" for d in team.deployments}


def label(d: Deployment) -> str:
    """The device label, which ThingsBoard shows in place of the name in widgets (an alarm's originator): the animal
    and its species."""
    return f"{d.animal}, {d.species}"


def attributes(team: Team, d: Deployment) -> dict[str, Any]:
    """The device's server attributes. An open deployment has deploy_off "" (ThingsBoard keeps no null)."""
    return {"study": team.id, "study_title": team.study["title"], "animal": d.animal, "species": d.species,
            "tag": d.tag, "vendor": VENDORS[d.vendor], "deploy_on": iso_z(d.deploy_on),
            "deploy_off": iso_z(d.deploy_off) if d.deploy_off else "", "license": team.study["license"],
            "deployment": deployment_uid(team.key(d))}


def telemetry(row: dict[str, Any]) -> dict[str, Any]:
    values = {"latitude": row["lat"], "longitude": row["lon"], "sensor_type": row["sensor_type"],
              "loc_quality": row["loc_quality"] or "", "qc_flags": ",".join(row["qc_flags"])}
    if row["loc_error_m"] is not None:
        values["loc_error_m"] = row["loc_error_m"]
    if row.get("volts") is not None:
        values["battery_v"] = row["volts"]
    return {"ts": ms(row["ts"]), "values": values}


class Client:
    """The REST calls push() makes. Errors are ThingsBoardErrors with every secret (the API key, the password, the
    session token and the device tokens, which travel in URLs) masked."""

    def __init__(self, settings: dict[str, Any], env: dict[str, str] | None = None, http: Http | None = None):
        env = os.environ if env is None else env
        # The team file's url is ThingsBoard as seen from where you run animalcentral; a container running `watch`
        # next to ThingsBoard reaches it by service name instead (docker-compose.yml sets this for the watch service).
        self.url = (env.get(URL_ENV) or settings["url"]).rstrip("/")
        self.secrets = Secrets()
        # no redirects: the API key and session token travel in X-Authorization, which httpx would carry to another host
        self.http = http or Http(retries=2, timeout=30, follow_redirects=False)
        self.http.redact = self.secrets.redact
        self._login: tuple[str, str] | None = None
        self._auth: dict[str, str] = {}

        def need(name: str) -> str:
            value = env.get(settings[name])
            if not value:
                raise ThingsBoardError(f"[thingsboard] {name}: set {settings[name]} in the environment")
            self.secrets.add(value)
            return value
        if "api_key_env" in settings:
            self._auth = {"X-Authorization": f"ApiKey {need('api_key_env')}"}
        else:
            self._login = (need("username_env"), need("password_env"))

    def close(self) -> None:
        self.http.close()

    def _call(self, method: str, path: str, *, missing_ok: bool = False, auth: bool = True, **kwargs: Any) -> Any:
        """The JSON answer (None when empty, or for a 404 with missing_ok)."""
        if auth and not self._auth:
            self._sign_in()
        try:
            resp = self.http.request(method, f"{self.url}{path}", headers=self._auth if auth else None, **kwargs)
        except HttpError as exc:
            if missing_ok and exc.status == 404:
                return None
            where = self.secrets.redact(f"{method} {path.split('?')[0]}")
            if exc.status in (401, 403) and not auth and path.startswith("/api/v1/"):
                raise ThingsBoardError(f"ThingsBoard refused a device's access token ({where}: HTTP {exc.status}); "
                                       "its credentials changed during the push, or a proxy blocks the device API "
                                       "(/api/v1/)") from None
            if exc.status in (401, 403):
                raise ThingsBoardError(f"ThingsBoard refused the credentials ({where}: HTTP {exc.status}); a tenant "
                                       "administrator's API key or login is needed") from None
            if exc.status and 300 <= exc.status < 400:
                raise ThingsBoardError(f"ThingsBoard redirected {where} (HTTP {exc.status}); set [thingsboard] url to "
                                       "the address it redirects to (https:// behind a proxy?)") from None
            raise ThingsBoardError(self.secrets.redact(f"ThingsBoard: {exc}")) from None
        return resp.json() if resp.content else None

    def _sign_in(self) -> None:
        user, password = self._login
        token = self._call("POST", "/api/auth/login", auth=False, json={"username": user, "password": password})
        self.secrets.add(token["token"], token.get("refreshToken"))
        self._auth = {"X-Authorization": f"Bearer {token['token']}"}

    def _pages(self, path: str, **params: Any) -> Iterator[dict[str, Any]]:
        page = 0
        while True:
            found = self._call("GET", path, params={**params, "pageSize": PAGE, "page": page,
                                                    "sortProperty": "createdTime", "sortOrder": "ASC"})
            yield from found["data"]
            if not found.get("hasNext"):
                return
            page += 1

    def devices(self) -> Iterator[dict[str, Any]]:
        return self._pages("/api/tenant/devices", type=DEVICE_TYPE)

    def device_count(self) -> int:
        """Every device of the tenant, of any type: what the licence counts."""
        return self._call("GET", "/api/tenant/devices", params={"pageSize": 1, "page": 0})["totalElements"]

    def device_by_name(self, name: str) -> dict[str, Any] | None:
        return self._call("GET", "/api/tenant/device", params={"deviceName": name}, missing_ok=True)

    def save_device(self, device: dict[str, Any]) -> dict[str, Any]:
        return self._call("POST", "/api/device", json=device)

    def delete_device(self, device_id: str) -> None:
        self._call("DELETE", f"/api/device/{device_id}", missing_ok=True)  # a retried delete finds it gone

    def token(self, device_id: str) -> str:
        creds = self._call("GET", f"/api/device/{device_id}/credentials")
        if creds.get("credentialsType") != "ACCESS_TOKEN":
            raise ThingsBoardError(f"device {device_id} uses {creds.get('credentialsType')} credentials; the sink "
                                   "posts with an access token")
        self.secrets.add(creds["credentialsId"])
        return creds["credentialsId"]

    def save_attributes(self, device_id: str, values: dict[str, Any]) -> None:
        self._call("POST", f"/api/plugins/telemetry/DEVICE/{device_id}/attributes/SERVER_SCOPE", json=values)

    def post_telemetry(self, token: str, entries: list[dict[str, Any]]) -> None:
        self._call("POST", f"/api/v1/{token}/telemetry", auth=False, json=entries)

    def delete_telemetry(self, device_id: str, ts: int) -> None:
        """The fix at ts, every key (endTs is one millisecond on, so the range holds ts however its end is read)."""
        self._call("DELETE", f"/api/plugins/telemetry/DEVICE/{device_id}/timeseries/delete",
                   params={"keys": ",".join(KEYS), "startTs": ts, "endTs": ts + 1, "deleteAllDataForKeys": "false",
                           "deleteLatest": "true", "rewriteLatestIfDeleted": "true"})

    def active_alarms(self, device_id: str) -> list[dict[str, Any]]:
        return list(self._pages(f"/api/alarm/DEVICE/{device_id}", searchStatus="ACTIVE"))

    def save_alarm(self, alarm: dict[str, Any]) -> dict[str, Any]:
        return self._call("POST", "/api/alarm", json=alarm)

    def clear_alarm(self, alarm_id: str) -> None:
        self._call("POST", f"/api/alarm/{alarm_id}/clear")


@dataclass
class Pushed:
    devices: int = 0
    created: int = 0
    posted: int = 0
    deleted: int = 0  # fixes deleted from ThingsBoard
    opened: int = 0  # alarms
    updated: int = 0
    cleared: int = 0
    pruned: int = 0  # devices deleted
    stale: list[str] = field(default_factory=list)  # our devices of deployments the team file no longer has
    problems: list[str] = field(default_factory=list)  # deployments that could not be pushed
    warnings: list[str] = field(default_factory=list)

    def line(self) -> str:
        out = (f"thingsboard: {self.devices} devices ({self.created} new), {self.posted} fixes posted, "
               f"{self.opened} alarms raised, {self.cleared} cleared")
        if self.updated:
            out += f", {self.updated} updated"
        if self.deleted:
            out += f", {self.deleted} fixes deleted"
        if self.pruned:
            out += f", {self.pruned} devices pruned"
        return "; ".join([out, *self.warnings])


def _ours(device: dict[str, Any]) -> dict[str, Any]:
    mark = (device.get("additionalInfo") or {}).get(MARK)
    return mark if isinstance(mark, dict) else {}


def _device(tb: Client, team: Team, d: Deployment, uid: str, name: str, found: dict[str, Any] | None,
            gone: set[str]) -> tuple[dict[str, Any], str | None]:
    """The deployment's device, made or brought up to date: (device, why its history is to be posted afresh: "new",
    the uid of the deployment whose device it took over, or None). A device of this name that marks one of the
    study's deployments the team file no longer has (`gone`: a corrected deploy_on, a renamed deployment) is taken
    over; any other is never touched."""
    mark, fresh = {"study": team.id, "deployment": uid}, None
    if found is None:
        found = tb.device_by_name(name)
        if found is not None and _ours(found) != mark:
            old = _ours(found)
            if old.get("study") != team.id or old.get("deployment") not in gone:
                raise NameTaken(f"ThingsBoard already has a device named {name!r} that is not this deployment's; "
                                "rename or delete it there")
            fresh = old["deployment"]
            found = tb.save_device({**found, "additionalInfo": {**(found.get("additionalInfo") or {}), MARK: mark}})
    if found is None:
        info = {"description": f"{team.study['title']}: {d.animal}, {d.species}", MARK: mark}
        try:
            return tb.save_device({"name": name, "type": DEVICE_TYPE, "label": label(d),
                                   "additionalInfo": info}), "new"
        except ThingsBoardError:  # a retried create that had gone through: the device is there now
            if (again := tb.device_by_name(name)) is None or _ours(again) != mark:
                raise
            found, fresh = again, "new"
    if (found["name"], found.get("label"), found.get("type")) != (name, label(d), DEVICE_TYPE):
        found = tb.save_device({**found, "name": name, "label": label(d), "type": DEVICE_TYPE})
    return found, fresh


def _ended(d: Deployment, now: datetime, days: int | None) -> bool:
    return days is not None and d.deploy_off is not None and d.deploy_off <= now - timedelta(days=days)


def _attributes(conn: psycopg.Connection, tb: Client, sink: str, device: dict[str, Any], values: dict[str, Any],
                fresh: bool) -> None:
    """Saved only when they changed (each save is an event for ThingsBoard's rule chain) or the device is fresh."""
    key = f"attributes:{device['id']['id']}"
    digest = hashlib.md5(json.dumps(values, sort_keys=True).encode()).hexdigest()
    unchanged = not fresh and get_cursor(conn, sink, key) == digest
    conn.commit()
    if unchanged:
        return
    tb.save_attributes(device["id"]["id"], values)
    set_cursor(conn, sink, key, digest)
    conn.commit()


def _post(conn: psycopg.Connection, tb: Client, sink: str, team: Team, devices: dict[str, dict[str, Any]],
          result: Pushed) -> None:
    """Fixes that are new or changed since they were last posted, and deletions of the ones that are gone. Each
    batch is recorded in ops.sink_event (and committed) once ThingsBoard took it."""
    deps = list(devices)
    gone = conn.execute(GONE_SQL, {"sink": sink, "deps": deps}).fetchall()
    rows = conn.execute(TO_POST_SQL, {"sink": sink, "study": f"team:{team.id}", "deps": deps}).fetchall()
    conn.commit()  # no transaction stays open while ThingsBoard answers
    for r in gone:
        tb.delete_telemetry(devices[r["deployment_uid"]]["id"]["id"], ms(r["ts"]))
        conn.execute("delete from ops.sink_event where sink = %s and event_uid = %s", (sink, r["event_uid"]))
        conn.commit()
        result.deleted += 1
    by_dep: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_dep.setdefault(r["deployment_uid"], []).append(r)
    for uid, fixes in by_dep.items():
        token = tb.token(devices[uid]["id"]["id"])
        for i in range(0, len(fixes), BATCH):
            batch = fixes[i:i + BATCH]
            tb.post_telemetry(token, [telemetry(r) for r in batch])
            with conn.cursor() as cur:
                cur.executemany(UPSERT_POSTED, [(sink, r["uid"], uid, r["ts"], r["digest"]) for r in batch])
            conn.commit()
            result.posted += len(batch)


def alarm_types(team: Team) -> dict[str, str]:
    """rule id -> alarm type: the rule's name, or "<name> (<id>)" for rules that share one (ThingsBoard merges a
    device's active alarms of one type)."""
    counts: dict[str, int] = {}
    for rule in team.alerts:
        counts[rule.name] = counts.get(rule.name, 0) + 1
    return {r.id: r.name if counts[r.name] == 1 else f"{r.name} ({r.id})" for r in team.alerts}


def _alarm(t: dict[str, Any], kind: str, device_id: str) -> dict[str, Any]:
    return {"type": kind, "originator": {"entityType": "DEVICE", "id": device_id},
            "severity": SEVERITY[t["severity"]], "startTs": ms(datetime.fromisoformat(t["opened_at"])),
            "details": {"source": MARK, "alert_id": t["alert_id"], "rule": t["rule"], "kind": t["kind"],
                        "message": t["message"], "position": t["position"], "details": t["details"],
                        "url": t["url"]}}


def _alarms(conn: psycopg.Connection, tb: Client, team: Team, devices: dict[str, dict[str, Any]],
            result: Pushed) -> None:
    """Each device's active alarms made to match its open alerts. An alarm is the same episode as the open alert of
    its type that opened at its startTs: it is updated in place when the alert changed (severity, message, a new id
    after `alerts --rebuild`), so ThingsBoard's notifications do not fire again. Any other alarm of ours is cleared,
    and an open alert without one raises it. Alarms ThingsBoard's own rules raised are left alone."""
    types: dict[str, str] = alarm_types(team)
    wanted: dict[str, dict[str, dict[str, Any]]] = {}
    for t in alert_rules.open_alerts(conn, team):
        if t["rule"] in types:
            wanted.setdefault(t["deployment"], {})[types[t["rule"]]] = t
    conn.commit()
    for uid, device in devices.items():
        device_id = device["id"]["id"]
        bodies = {kind: _alarm(t, kind, device_id) for kind, t in wanted.get(uid, {}).items()}
        have = {a["type"]: a for a in tb.active_alarms(device_id) if (a.get("details") or {}).get("source") == MARK}
        for kind, a in have.items():
            if kind not in bodies or a.get("startTs") != bodies[kind]["startTs"]:
                tb.clear_alarm(a["id"]["id"])
                result.cleared += 1
        for kind, body in bodies.items():
            a = have.get(kind)
            if a is None or a.get("startTs") != body["startTs"]:
                tb.save_alarm(body)
                result.opened += 1
            elif (a.get("severity"), a.get("details")) != (body["severity"], body["details"]):
                tb.save_alarm({**body, "id": a["id"]})
                result.updated += 1


def push(conn: psycopg.Connection, team: Team, tb: Client, now: datetime | None = None) -> Pushed:
    """Make ThingsBoard match the team's deployments, fixes and open alerts (see the module docstring): devices,
    then alarms (the urgent part, so a telemetry failure never holds them up), then fixes. A deployment that cannot
    be pushed (its device name is taken) is left out and listed; the rest are pushed, then a ThingsBoardError names
    it. Any other ThingsBoard error stops the push; what was done is kept."""
    now = now or alert_rules.utcnow()
    settings, sink, result = team.thingsboard, sink_key(team), Pushed()
    days = settings.get("prune_after_days")
    names = device_names(team)
    ours = {}
    for device in tb.devices():
        mark = _ours(device)
        if mark.get("study") == team.id:
            ours[mark.get("deployment")] = device
    live = {deployment_uid(team.key(d)): d for d in team.deployments}
    gone = set(ours) - set(live)
    devices: dict[str, dict[str, Any]] = {}
    for uid, d in live.items():
        if _ended(d, now, days):
            continue
        try:
            device, fresh = _device(tb, team, d, uid, names[uid], ours.get(uid), gone)
        except NameTaken as exc:
            result.problems.append(f"{d.animal} ({d.tag}): {exc}")
            continue
        if fresh:  # a new or taken-over device has none of this deployment's history yet
            conn.execute("delete from ops.sink_event where sink = %s and deployment_uid = any(%s)",
                         (sink, [uid, fresh]))
            conn.commit()
            gone.discard(fresh)
            result.created += fresh == "new"
        _attributes(conn, tb, sink, device, attributes(team, d), bool(fresh))
        devices[uid] = device
    result.devices = len(devices)
    for uid, device in sorted(ours.items(), key=lambda kv: kv[1]["name"]):
        if uid in gone:  # never deleted: a deployment taken out of the file by mistake must not lose its device
            result.stale.append(device["name"])
        elif uid in live and _ended(live[uid], now, days):
            tb.delete_device(device["id"]["id"])
            conn.execute("delete from ops.sink_event where sink = %s and deployment_uid = %s", (sink, uid))
            conn.commit()
            result.pruned += 1
    _alarms(conn, tb, team, devices, result)
    _post(conn, tb, sink, team, devices, result)
    count, limit = tb.device_count(), settings["device_limit"]
    if count >= WARN_AT * limit:
        result.warnings.append(f"this ThingsBoard tenant holds {count} devices of the {limit} the licence allows "
                               "(prune_after_days in [thingsboard] deletes ended deployments)")
    if result.stale:
        result.warnings.append(f"{len(result.stale)} devices of deployments no longer in the team file: "
                               f"{', '.join(result.stale[:10])} (delete them in ThingsBoard when done with them)")
    for warning in result.warnings:
        log.warning("thingsboard: %s", warning)
    if result.problems:
        raise ThingsBoardError(f"{len(result.problems)} deployments not pushed ({'; '.join(result.problems)}); "
                               f"pushed the rest: {result.line()}")
    return result


def run(conn: psycopg.Connection, team: Team, now: datetime | None = None, env: dict[str, str] | None = None,
        http: Http | None = None, echo: Callable[[str], Any] | None = None) -> Pushed:
    """push() with a client made from the team's [thingsboard] table, closed afterwards."""
    tb = Client(team.thingsboard, env, http)
    try:
        result = push(conn, team, tb, now)
    finally:
        tb.close()
    if echo:
        echo(result.line())
    return result
