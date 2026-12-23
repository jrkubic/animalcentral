"""`animalcentral alerts` and the alerts step of `watch`."""
import json
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from animalcentral import cli, watch
from tests.test_alerts_db import HOOK, QUIET, T0, H, TEAM, seed, stored
from tests.test_watch import _NoClose

runner = CliRunner()


@pytest.fixture
def team_file(tmp_path):
    path = tmp_path / "team.toml"
    path.write_text(TEAM + QUIET + f'\n[notify]\nwebhook_url = "{HOOK}"\n', encoding="utf-8")
    return path


@pytest.fixture
def run(db, monkeypatch):
    monkeypatch.setattr(cli, "connect", lambda: _NoClose(db))
    return lambda *args: runner.invoke(cli.app, ["alerts", *map(str, args)])


@pytest.fixture
def seeded(db, team_file):
    from animalcentral.team import load_team
    team = load_team(team_file)
    seed(db, team, "LH-01", (0, -75.5, 35.5), (10, -75.6, 35.6), (70, -75.7, 35.7))
    return team


@pytest.mark.db
def test_rebuild_prints_transitions_and_open_alerts_and_sends_nothing(run, seeded, team_file, db):
    # no response is registered with httpx_mock: any request would fail the test
    result = run(team_file, "--rebuild", "--now", "2024-08-10T00:00:00Z")
    assert result.exit_code == 0, result.output
    gap, tail = stored(db)
    assert "Transitions (3, recorded without notifying):" in result.output
    assert (f"  opened  #{gap['id']} LH-01 silence quiet [warning] 2024-08-03 10:00 UTC: LH-01: no fix for more than "
            "48 h (last fix 2024-08-01 10:00 UTC)") in result.output
    assert f"  closed  #{gap['id']} LH-01 silence quiet [warning] 2024-08-03 22:00 UTC: fix received" in result.output
    assert "Open alerts (1):" in result.output
    assert f"  #{tail['id']} LH-01 silence quiet [warning] since 2024-08-05 22:00 UTC: LH-01: no fix" in result.output
    assert db.execute("select count(*) as n from ops.ingest_run where step = 'alerts' and status = 'ok'"
                      ).fetchone()["n"] == 1


@pytest.mark.db
def test_notify_sends_what_happened_since_the_last_evaluation(run, seeded, team_file, db, httpx_mock):
    assert run(team_file, "--now", "2024-08-04T00:00:00Z").exit_code == 0  # nothing open yet at that time
    httpx_mock.add_response(url=HOOK, method="POST")
    result = run(team_file, "--notify", "--now", "2024-08-10T00:00:00Z")
    assert result.exit_code == 0, result.output
    assert [json.loads(r.content)["transition"] for r in httpx_mock.get_requests()] == ["opened"]
    assert "alert opened [warning] LH-01: no fix" in result.output  # the log notifier's line


@pytest.mark.db
def test_a_failed_notification_exits_1(run, seeded, team_file, httpx_mock):
    run(team_file, "--now", "2024-08-04T00:00:00Z")
    httpx_mock.add_response(url=HOOK, method="POST", status_code=400)
    result = run(team_file, "--notify", "--now", "2024-08-10T00:00:00Z")
    assert result.exit_code == 1 and "0 of 1 transitions sent" in result.output


@pytest.mark.parametrize("args, message", [
    (("--rebuild", "--notify"), "--rebuild never notifies"),
    (("--now", "yesterday"), "--now"),
])
def test_bad_options_are_refused(team_file, args, message):
    result = runner.invoke(cli.app, ["alerts", str(team_file), *args])
    assert result.exit_code == 2 and message in result.output


def test_a_bad_team_file_exits_2(tmp_path):
    path = tmp_path / "team.toml"
    path.write_text(TEAM + '\n[[alert]]\nkind = "teleport"\n', encoding="utf-8")
    result = runner.invoke(cli.app, ["alerts", str(path)])
    assert result.exit_code == 2 and "unknown kind 'teleport'" in result.output


def test_alerts_run_in_every_watch_cycle():
    # fire rules see this cycle's detections; ThingsBoard's alarms follow the alerts
    assert [step.__name__ for step in watch.POST_CYCLE] == ["environment", "alerts", "thingsboard"]


@pytest.mark.db
def test_watch_evaluates_live_and_notifies(db, seeded, team_file, httpx_mock, monkeypatch):
    monkeypatch.setattr(watch, "POST_CYCLE", [watch.alerts])
    first = watch.run_cycle(db, seeded, [], now=T0 + 20 * H, tiles_every=H, echo=lambda s: None)
    assert not first.failed  # the rule's first evaluation: silent, nothing sent
    for _ in range(3):
        httpx_mock.add_response(url=HOOK, method="POST")
    second = watch.run_cycle(db, seeded, [], now=T0 + 200 * H, tiles_every=H, echo=lambda s: None)
    assert not second.failed
    sent = [json.loads(r.content) for r in httpx_mock.get_requests()]
    assert [(t["transition"], t["opened_at"]) for t in sent] == [
        ("opened", "2024-08-03T10:00:00Z"), ("closed", "2024-08-03T10:00:00Z"), ("opened", "2024-08-05T22:00:00Z")]
    run = db.execute("select status, records from ops.ingest_run where step = 'alerts' order by id desc").fetchone()
    assert (run["status"], run["records"]) == ("ok", 3)


@pytest.mark.db
def test_a_webhook_failure_fails_the_cycle_step_and_is_retried(db, seeded, team_file, httpx_mock, monkeypatch):
    monkeypatch.setattr(watch, "POST_CYCLE", [watch.alerts])
    watch.run_cycle(db, seeded, [], now=T0 + 20 * H, tiles_every=H, echo=lambda s: None)
    httpx_mock.add_response(url=HOOK, method="POST", status_code=400)
    failed = watch.run_cycle(db, seeded, [], now=T0 + 200 * H, tiles_every=H, echo=lambda s: None)
    assert failed.failed and failed.failed_steps[0].startswith("alerts: 0 of 3 transitions sent")
    for _ in range(3):
        httpx_mock.add_response(url=HOOK, method="POST")
    retry = watch.run_cycle(db, seeded, [], now=T0 + 200 * H + timedelta(minutes=15), tiles_every=H,
                            echo=lambda s: None)
    assert not retry.failed and len(httpx_mock.get_requests()) == 4
