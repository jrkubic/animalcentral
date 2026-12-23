import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from animalcentral import cli, watch
from animalcentral.feeds.common import FeedError, Pull, load_cursor
from animalcentral.ops import get_cursor
from animalcentral.team import load_team
from animalcentral.team_import import Input, import_team

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "vendors"
DEMO = ROOT / "demo"
UTC = timezone.utc
T0 = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
runner = CliRunner()
TEAM = """
[study]
id = "watch-team"
title = "Watch team"
contact = "Lead <lead@example.org>"
license = "CC-BY-4.0"

[[deployment]]
tag = "45001"
vendor = "lotek"
animal = "O1"
species = "Pandion haliaetus"
deploy_on = 2024-09-01T00:00:00Z

[[deployment]]
tag = "171001"
vendor = "argos"
animal = "S1"
species = "Carcharhinus plumbeus"
deploy_on = 2024-06-01T00:00:00Z

[[deployment]]
tag = "286541"
vendor = "kineis"
animal = "G1"
species = "Halichoerus grypus"
deploy_on = 2025-08-01T00:00:00Z

[feeds.lotek]
username_env = "LOTEK_USER"
password_env = "LOTEK_PASSWORD"
"""
FILES = {"lotek": "lotek-webservice.csv", "argos": "argos-getcsv.csv", "kineis": "kineis-bulk.json"}


class Fake:
    """A feed client that hands over a fixture file, or fails."""

    def __init__(self, vendor, cursor="c1", fail=None, data=None):
        self.vendor, self.cursor, self.fail, self.data = vendor, cursor, fail, data
        self.asked = []

    def pull(self, cursor, now):
        self.asked.append(cursor)
        if self.fail:
            raise self.fail
        data = self.data if self.data is not None else (FIXTURES / FILES[self.vendor]).read_bytes()
        pull = Pull(base=load_cursor(cursor), vendor=self.vendor, note="fake")
        pull.add(Input(f"fake:{self.vendor}", data, True), "at")
        pull.advances["at"] = self.cursor
        return pull


def feed(client):
    return watch.Feed(client.vendor, f"feed:watch-team:{client.vendor}", lambda: client)


@pytest.fixture
def team(tmp_path):
    path = tmp_path / "team.toml"
    path.write_text(TEAM, encoding="utf-8")
    return load_team(path)


def cycle(db, team, *clients, now=T0, every=HOUR):
    lines = []
    result = watch.run_cycle(db, team, [feed(c) for c in clients], now=now, tiles_every=every, echo=lines.append)
    return result, lines


def runs(db, step=None):
    rows = db.execute("select source, step, status, records, message from ops.ingest_run order by id").fetchall()
    return [r for r in rows if step is None or r["step"] == step]


@pytest.mark.db
def test_a_failing_feed_is_recorded_and_the_others_still_run(db, team):
    refused = "argos: the login was refused (HTTP 401): check ARGOS_USER and ARGOS_PASSWORD"
    bad = Fake("argos", fail=FeedError(refused))
    result, lines = cycle(db, team, Fake("lotek"), bad, Fake("kineis"))
    assert [(r["source"], r["step"], r["status"]) for r in runs(db)] == [
        ("team", "feed:lotek", "ok"), ("team", "feed:argos", "failed"), ("team", "feed:kineis", "ok"),
        ("team", "map", "ok"), ("team", "qc", "ok"), ("team", "alerts", "ok"), ("team", "tiles", "ok")]
    assert "check ARGOS_USER and ARGOS_PASSWORD" in runs(db, "feed:argos")[0]["message"]
    assert result.failed and [f.ok for f in result.feeds] == [True, False, True]
    assert lines[0] == "  feed lotek: 1 files, 3 fixes (3 new); fake"
    assert lines[1].startswith("  feed argos: FAILED: argos: the login was refused")
    assert len(lines) == 4 and lines[3].startswith("cycle 2026-11-13 12:00 UTC: 7 new fixes")
    vendors = db.execute("select distinct t.manufacturer from canonical.event e join canonical.deployment d on "
                         "d.uid = e.deployment_uid join canonical.tag t on t.uid = d.tag_uid order by 1").fetchall()
    assert [v["manufacturer"] for v in vendors] == ["Kinéis", "Lotek"]


@pytest.mark.db
def test_the_cursor_moves_only_after_a_committed_import(db, team, monkeypatch):
    def stored():
        return load_cursor(get_cursor(db, "team", "feed:watch-team:lotek")).get("at")
    cycle(db, team, Fake("lotek", cursor="first"))
    assert stored() == "first"
    # the pull fails: the cursor stays
    cycle(db, team, Fake("lotek", cursor="second", fail=FeedError("lotek: boom")))
    assert stored() == "first"
    # the pulled data cannot be read: the cursor stays, and the run says why
    result, _ = cycle(db, team, Fake("lotek", cursor="third", data=b"Device ID,Latitude\n1,2\n"))
    assert stored() == "first" and result.failed
    assert "could not be read" in runs(db, "feed:lotek")[-1]["message"]
    # the import itself fails: the cursor stays
    def broken(*args, **kw):
        raise RuntimeError("database went away")
    monkeypatch.setattr(watch, "import_inputs", broken)
    result, _ = cycle(db, team, Fake("lotek", cursor="fourth"))
    assert stored() == "first" and result.failed
    monkeypatch.undo()
    # the next good pull asks from the cursor that was kept
    retry = Fake("lotek", cursor="fifth")
    cycle(db, team, retry)
    assert retry.asked == ['{"at": "first"}'] and stored() == "fifth"


@pytest.mark.db
def test_stored_records_point_at_their_feed_s_run(db, team):
    cycle(db, team, Fake("lotek"))
    run_id = runs(db, "feed:lotek")[0]
    ids = {r["run_id"] for r in db.execute("select distinct run_id from raw.record where kind = 'fix'")}
    feed_run = db.execute("select id from ops.ingest_run where step = 'feed:lotek'").fetchone()["id"]
    assert ids == {feed_run} and run_id["records"] == 3


@pytest.mark.db
def test_the_tile_refresh_waits_for_new_fixes_and_for_tiles_every(db, team):
    def tiles():
        return len(runs(db, "tiles"))
    first, _ = cycle(db, team, Fake("lotek"), now=T0)
    assert first.tiles == "tiles refreshed" and tiles() == 1
    # new fixes 10 minutes later: they wait, since the last refresh is less than an hour old
    later, _ = cycle(db, team, Fake("argos"), now=T0 + timedelta(minutes=10))
    assert later.tiles == "tiles refresh due after 13:00 UTC" and tiles() == 1
    # nothing new, but fixes are waiting and the hour has passed: refresh
    due, _ = cycle(db, team, Fake("argos"), now=T0 + timedelta(minutes=61))
    assert due.new == 0 and due.tiles == "tiles refreshed" and tiles() == 2
    # nothing new and nothing waiting: no refresh, however long it has been
    idle, _ = cycle(db, team, Fake("argos"), now=T0 + 5 * HOUR)
    assert idle.tiles == "tiles up to date" and tiles() == 2
    assert db.execute("select count(*) as n from tiles.event_density where source = 'team'").fetchone()["n"] > 0


@pytest.mark.db
def test_post_cycle_steps_run_after_qc(db, team, monkeypatch):
    seen = []

    def alerts(conn, t, c):
        seen.append((t.id, c.new))
        return 2
    monkeypatch.setattr(watch, "POST_CYCLE", [alerts])
    cycle(db, team, Fake("lotek"))
    assert seen == [("watch-team", 3)]
    assert [r["step"] for r in runs(db)][-3:] == ["qc", "alerts", "tiles"]
    assert runs(db, "alerts")[0]["records"] == 2


@pytest.mark.db
def test_a_feed_pull_stores_what_a_file_import_stores(db, team):
    """The keys must not depend on the way in: a fix imported from a file and pulled by a feed is one record."""
    import_team(db, team, [FIXTURES / f for f in FILES.values()], None)
    before = db.execute("select source_key, payload - 'file' as p from raw.record order by 1").fetchall()
    result, _ = cycle(db, team, *(Fake(v) for v in FILES))
    assert result.new == 0
    assert db.execute("select source_key, payload - 'file' as p from raw.record order by 1").fetchall() == before


def test_replay_groups_a_folder_by_vendor():
    team = load_team(DEMO / "team.toml")
    feeds = watch.replay_feeds(team, DEMO)
    assert [(f.vendor, f.cursor_key) for f in feeds] == [
        ("argos", "replay:demo-carolina:argos"), ("kineis", "replay:demo-carolina:kineis"),
        ("lotek", "replay:demo-carolina:lotek"), ("wildlife_computers", "replay:demo-carolina:wildlife_computers")]
    pull = feeds[2].make().pull(None, T0)
    assert [Path(i.name).name for i in pull.inputs] == ["ospreys-lotek.csv"] and pull.vendor == "lotek"
    assert feeds[2].make().pull(pull.cursor, T0).inputs == []  # unchanged files: nothing new


@pytest.mark.parametrize("text, expected", [
    ("15m", timedelta(minutes=15)), ("1h", HOUR), ("90s", timedelta(seconds=90)), ("1h30m", timedelta(minutes=90)),
    ("20", timedelta(minutes=20)),
])
def test_durations(text, expected):
    assert watch.parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "15x", "m", "1.5h"])
def test_bad_durations(text):
    with pytest.raises(ValueError):
        watch.parse_duration(text)


@pytest.mark.db
def test_stop_ends_the_loop_between_cycles(db, team, tmp_path, monkeypatch):
    stop, naps, cycles = threading.Event(), [], []
    monkeypatch.setattr(watch, "run_cycle", lambda *a, **kw: cycles.append(kw["now"]) or watch.Cycle(kw["now"]))
    clock = iter([T0, T0, T0 + timedelta(seconds=2.5), T0 + timedelta(seconds=3)])

    def nap(seconds):
        naps.append(seconds)
        if len(naps) == 2:
            stop.set()  # what Ctrl-C does
    failed = watch.watch(lambda: _NoClose(db), tmp_path / "team.toml", every=timedelta(seconds=900), once=False,
                         tiles_every=HOUR,
                         stop=stop, clock=lambda: next(clock), sleep=nap, echo=lambda s: None)
    assert failed is False and len(cycles) == 1 and naps == [1.0, 1.0]


class _NoClose:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


@pytest.fixture
def run(db, monkeypatch):
    monkeypatch.setattr(cli, "connect", lambda: _NoClose(db))
    return lambda *args: runner.invoke(cli.app, ["watch", *map(str, args)])


@pytest.mark.db
def test_once_exits_1_when_a_feed_failed(run, team, tmp_path, monkeypatch):
    monkeypatch.delenv("LOTEK_USER", raising=False)
    monkeypatch.delenv("LOTEK_PASSWORD", raising=False)
    result = run(tmp_path / "team.toml", "--once")
    assert result.exit_code == 1, result.output
    assert "feed lotek: FAILED: lotek: set LOTEK_USER and LOTEK_PASSWORD in the environment" in result.output


@pytest.mark.db
def test_once_with_replay_exits_0_and_a_second_cycle_has_nothing_new(db, run):
    first = run(DEMO / "team.toml", "--replay", DEMO, "--once")
    assert first.exit_code == 0, first.output
    assert "feed wildlife_computers: 1 files, " in first.output and "tiles refreshed" in first.output
    assert db.execute("select count(*) as n from canonical.event where source = 'team'").fetchone()["n"] > 1000
    again = run(DEMO / "team.toml", "--replay", DEMO, "--once")
    assert again.exit_code == 0 and "0 new fixes" in again.output and "replay: no file changed" in again.output
    report = runner.invoke(cli.app, ["report"])
    assert "feed:lotek" in report.output and "feed:kineis" in report.output


@pytest.mark.db
def test_a_team_file_without_feeds_is_refused(run):
    result = run(DEMO / "team.toml", "--once")
    assert result.exit_code == 2 and "no [feeds.<vendor>] or [environment.<source>] tables" in result.output


def test_bad_durations_are_refused_before_anything_runs():
    result = runner.invoke(cli.app, ["watch", str(DEMO / "team.toml"), "--every", "soon"])
    assert result.exit_code == 2 and "not a duration" in result.output


@pytest.mark.db
def test_a_live_client_runs_through_the_cycle(db, team, httpx_mock):
    from animalcentral.feeds.lotek import BASE
    from animalcentral.http import Http
    httpx_mock.add_response(url=f"{BASE}/user/login", method="POST", json={"access_token": "tok"})
    httpx_mock.add_response(json=[{"DeviceID": 45001, "DevName": "Osprey A", "RecDateTime": "2026-11-12T13:00:12",
                                   "Latitude": 35.4, "Longitude": -76.5, "PDOP": 1.8}])
    https = {"lotek": Http(sleep=lambda s: None, follow_redirects=False)}
    feeds = watch.live_feeds(team, https, env={"LOTEK_USER": "u", "LOTEK_PASSWORD": "p"})
    result = watch.run_cycle(db, team, feeds, now=T0, tiles_every=HOUR, echo=lambda s: None)
    assert not result.failed and result.new == 1
    assert get_cursor(db, "team", "feed:watch-team:lotek") == '{"45001": "2026-11-12T13:00:12Z"}'
    assert db.execute("select count(*) as n from canonical.event where source = 'team'").fetchone()["n"] == 1


@pytest.mark.db
def test_fixes_committed_by_a_feed_that_then_failed_still_mark_the_tiles_stale(db, team, monkeypatch):
    cycle(db, team, Fake("argos"), now=T0)  # refreshed at T0
    real = watch.import_inputs

    def import_then_fail(conn, t, inputs, run_id, **kw):
        real(conn, t, inputs, run_id, **kw)  # the fixes are committed...
        raise RuntimeError("connection lost")  # ...then something breaks before the cursor moves
    monkeypatch.setattr(watch, "import_inputs", import_then_fail)
    failed, _ = cycle(db, team, Fake("lotek"), now=T0 + timedelta(minutes=10))
    monkeypatch.undo()
    assert failed.failed and failed.tiles == "tiles refresh due after 13:00 UTC"
    retry, _ = cycle(db, team, Fake("lotek"), now=T0 + 2 * HOUR)  # stored already: nothing new, but still stale
    assert retry.new == 0 and retry.tiles == "tiles refreshed"


class Partial:
    """A client whose pull has one good target and one that failed."""
    vendor = "lotek"

    def pull(self, cursor, now):
        data = (FIXTURES / FILES["lotek"]).read_bytes()
        return Pull([Input("fake:good", data, True)], base={"old": "x"}, advances={"good": "2026-11-12T00:00:00Z"},
                    targets={"fake:good": ("good",)}, failures={"device 45002": "HTTP 404"}, vendor="lotek")


@pytest.mark.db
def test_a_partly_failed_pull_imports_what_succeeded_and_fails_the_run(db, team):
    result, lines = cycle(db, team, Partial())
    assert get_cursor(db, "team", "feed:watch-team:lotek") == '{"good": "2026-11-12T00:00:00Z", "old": "x"}'
    assert result.failed and result.feeds[0].new == 3
    run = runs(db, "feed:lotek")[0]
    assert run["status"] == "failed" and "device 45002: HTTP 404" in run["message"] and "3 fixes" in run["message"]
    assert "device 45002: HTTP 404" in lines[0]


class Warned(Fake):
    def pull(self, cursor, now):
        pull = super().pull(cursor, now)
        pull.warnings.append("45001: a fix is dated 2031-01-01T00:00:00Z, in the future")
        return pull


@pytest.mark.db
def test_warnings_go_to_the_log_the_run_message_and_the_summary(db, team, caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="animalcentral.watch"):
        result, lines = cycle(db, team, Warned("lotek"))
    assert not result.failed
    assert "lotek: 45001: a fix is dated 2031-01-01T00:00:00Z, in the future" in caplog.text
    assert "a fix is dated 2031" in runs(db, "feed:lotek")[0]["message"] and "a fix is dated 2031" in lines[0]


class FakeHttp:
    made = []

    def __init__(self):
        self.closed = False
        self.redact = None
        FakeHttp.made.append(self)

    def close(self):
        self.closed = True


def test_each_vendor_gets_one_http_client_for_the_whole_watch(team, monkeypatch):
    FakeHttp.made = []
    monkeypatch.setattr(watch, "make_http", FakeHttp)
    https = {}
    env = {"LOTEK_USER": "u", "LOTEK_PASSWORD": "p"}
    for _ in range(3):  # three cycles
        watch.live_feeds(team, https, env)[0].make()
    assert len(FakeHttp.made) == 1 and https == {"lotek": FakeHttp.made[0]}


@pytest.mark.db
def test_http_clients_are_closed_when_watch_ends(db, team, tmp_path, monkeypatch):
    FakeHttp.made = []
    monkeypatch.setattr(watch, "make_http", FakeHttp)
    monkeypatch.delenv("LOTEK_USER", raising=False)
    watch.watch(lambda: _NoClose(db), tmp_path / "team.toml", every=HOUR, once=True, tiles_every=HOUR,
                echo=lambda s: None)
    assert FakeHttp.made and all(h.closed for h in FakeHttp.made)


def test_stopping_after_a_failed_cycle_still_reports_the_failure(tmp_path, monkeypatch):
    (tmp_path / "team.toml").write_text(TEAM, encoding="utf-8")
    stop = threading.Event()

    def failing_cycle(*a, **kw):
        stop.set()  # Ctrl-C during the cycle
        c = watch.Cycle(kw["now"])
        c.failed_steps.append("qc: boom")
        return c
    monkeypatch.setattr(watch, "run_cycle", failing_cycle)
    assert watch.watch(lambda: _NoClose(None), tmp_path / "team.toml", every=HOUR, once=False, tiles_every=HOUR,
                       stop=stop, clock=lambda: T0, echo=lambda s: None) is True


def test_a_database_restart_is_logged_and_the_next_cycle_reconnects(tmp_path, monkeypatch):
    import psycopg
    (tmp_path / "team.toml").write_text(TEAM, encoding="utf-8")
    stop, lines, attempts = threading.Event(), [], []

    def connect():
        attempts.append(1)
        if len(attempts) == 1:
            raise psycopg.OperationalError("connection refused: the server is starting up")
        return _NoClose(None)

    def ok_cycle(*a, **kw):
        stop.set()
        return watch.Cycle(kw["now"])
    monkeypatch.setattr(watch, "run_cycle", ok_cycle)
    clock = iter([T0, T0 + HOUR, T0 + HOUR])
    failed = watch.watch(connect, tmp_path / "team.toml", every=HOUR, once=False, tiles_every=HOUR, stop=stop,
                         clock=lambda: next(clock), sleep=lambda s: None, echo=lines.append)
    assert len(attempts) == 2 and failed is False
    assert lines[0] == ("cycle 2026-11-13 12:00 UTC: database unavailable (OperationalError: connection refused: "
                        "the server is starting up); trying again next cycle")


@pytest.mark.db
def test_once_with_the_database_down_exits_1_without_a_traceback(run, tmp_path, monkeypatch):
    import psycopg

    def down():
        raise psycopg.OperationalError("connection refused")
    monkeypatch.setattr(cli, "connect", down)
    result = run(DEMO / "team.toml", "--replay", DEMO, "--once")
    assert result.exit_code == 1 and "database unavailable" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


@pytest.mark.db
def test_no_transaction_is_left_open_while_a_feed_talks_to_its_vendor(db, team):
    from psycopg.pq import TransactionStatus
    seen = []

    class Watching(Fake):
        def pull(self, cursor, now):
            seen.append(db.info.transaction_status)
            return super().pull(cursor, now)
    cycle(db, team, Watching("lotek"))
    assert seen == [TransactionStatus.IDLE]


@pytest.mark.db
def test_a_run_left_running_by_a_dropped_connection_is_closed_next_cycle(db, team, monkeypatch):
    import psycopg
    from animalcentral.ops import start_run
    earlier = []

    def dropped(conn, t, feeds, *, cycle, **kw):
        cycle.run_ids.append(start_run(conn, "team", "feed:lotek"))
        raise psycopg.OperationalError("server closed the connection unexpectedly")
    monkeypatch.setattr(watch, "run_cycle", dropped)
    assert watch._cycle(lambda: _NoClose(db), team, [], T0, HOUR, lambda s: None, earlier) is True
    assert runs(db, "feed:lotek")[0]["status"] == "running"
    monkeypatch.undo()
    watch._cycle(lambda: _NoClose(db), team, [], T0 + HOUR, HOUR, lambda s: None, earlier)
    run = runs(db, "feed:lotek")[0]
    assert (run["status"], run["message"]) == ("failed", "interrupted (connection lost)")


@pytest.mark.db
def test_runs_a_crashed_watch_left_running_are_closed_once_they_are_stale(db, team):
    db.execute("insert into ops.ingest_run (source, step, started_at) values "
               "('team', 'feed:argos', now() - interval '7 hours'), ('team', 'feed:kineis', now() - interval '5 min'), "
               "('team', 'import', now() - interval '7 hours')")
    db.commit()
    cycle(db, team)
    rows = {r["step"]: (r["status"], r["message"]) for r in runs(db) if r["step"] in ("feed:argos", "feed:kineis",
                                                                                      "import")}
    assert rows == {"feed:argos": ("failed", "interrupted (connection lost)"), "feed:kineis": ("running", None),
                    "import": ("running", None)}  # another watch may still be pulling; import is not watch's


def test_sigterm_stops_watch_after_the_cycle_like_ctrl_c(team, tmp_path, monkeypatch):
    """`docker stop` sends SIGTERM: the cycle in progress finishes and the loop stops, as with a first Ctrl-C."""
    import signal
    path = tmp_path / "team.toml"
    path.write_text(TEAM, encoding="utf-8")
    seen = {}

    def fake_watch(connect, team_file, *, stop, **kw):
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # what the OS would do on `docker stop`
        seen["stopped"] = stop.is_set()
        return False
    before = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(watch, "watch", fake_watch)
    out = runner.invoke(cli.app, ["watch", str(path), "--once"])
    assert out.exit_code == 0, out.output
    assert seen == {"stopped": True} and "stopping after this cycle" in out.output
    assert signal.getsignal(signal.SIGTERM) is before  # handlers restored afterwards
