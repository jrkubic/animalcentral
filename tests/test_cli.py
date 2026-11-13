from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from animalcentral import cli
from animalcentral.raw import put_records

pytestmark = pytest.mark.db
runner = CliRunner()


class _NoClose:
    """Lets the CLI use the test connection inside `with` without closing it."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        return False


class FakeConnector:
    """Stands in for a connector module: no network, records its calls."""

    def __init__(self, catalog=3, events=5, skips=(), fail_events=None):
        self.catalog, self.events, self.skip_items, self.fail_events = catalog, events, skips, fail_events
        self.calls = []

    def ingest_catalog(self, conn, http, run_id, **kw):
        self.calls.append(("catalog", {}))
        return self.catalog

    def ingest_events(self, conn, http, run_id, **kw):
        self.calls.append(("events", kw))
        if self.fail_events:
            raise self.fail_events
        for kind, detail in self.skip_items:
            kw["skips"].add(kind, detail)
        return self.events


@pytest.fixture(autouse=True)
def fakes(db, monkeypatch):
    monkeypatch.setattr(cli, "connect", lambda: _NoClose(db))
    monkeypatch.setenv("MOVEBANK_USER", "u")
    monkeypatch.setenv("MOVEBANK_PASSWORD", "p")
    fake = {name: FakeConnector() for name in cli.SOURCES}
    monkeypatch.setattr(cli, "CONNECTORS", fake)
    monkeypatch.setattr(cli, "map_source", lambda conn, name: (10, 1))
    monkeypatch.setattr(cli, "run_qc", lambda conn, **kw: {"gap": 2, "speed": 1, **kw})
    return fake


def runs(db):
    return db.execute("select source, step, status, records, errors, message from ops.ingest_run order by id").fetchall()


def test_ingest_all_runs_every_step_for_every_source(db, fakes):
    result = runner.invoke(cli.app, ["ingest", "all"])
    assert result.exit_code == 0, result.output
    got = [(r["source"], r["step"], r["status"]) for r in runs(db)]
    for s in cli.SOURCES:
        assert (s, "catalog", "ok") in got and (s, "events", "ok") in got and (s, "map", "ok") in got
    assert ("all", "qc", "ok") in got
    row = next(r for r in runs(db) if r["source"] == "atn" and r["step"] == "map")
    assert (row["records"], row["errors"]) == (10, 1)


def test_catalog_and_events_flags_select_a_step(db, fakes):
    assert runner.invoke(cli.app, ["ingest", "atn", "--catalog", "--no-map"]).exit_code == 0
    assert [c for c, _ in fakes["atn"].calls] == ["catalog"]
    fakes["atn"].calls.clear()
    assert runner.invoke(cli.app, ["ingest", "atn", "--events", "--no-map"]).exit_code == 0
    assert [c for c, _ in fakes["atn"].calls] == ["events"]


def test_movebank_without_credentials_fails_alone(db, fakes, monkeypatch):
    monkeypatch.delenv("MOVEBANK_USER", raising=False)
    monkeypatch.delenv("MOVEBANK_PASSWORD", raising=False)
    monkeypatch.setattr(cli, "SOURCES", ("movebank", "atn", "obis_otn"))  # failing source first: continue, not break
    result = runner.invoke(cli.app, ["ingest", "all", "--no-map"])
    assert result.exit_code == 1 and "--env-file .env" in result.output
    assert "Ingest report" in result.output
    mb = [r for r in runs(db) if r["source"] == "movebank"]
    assert len(mb) == 1 and mb[0]["status"] == "failed" and "MOVEBANK_USER" in mb[0]["message"]
    assert fakes["movebank"].calls == []
    assert [c for c, _ in fakes["atn"].calls] == ["catalog", "events"]
    assert [c for c, _ in fakes["obis_otn"].calls] == ["catalog", "events"]


def test_one_failing_source_does_not_stop_the_others(db, fakes):
    fakes["atn"].fail_events = RuntimeError("boom")
    result = runner.invoke(cli.app, ["ingest", "all", "--no-map"])
    assert result.exit_code == 1 and "Ingest report" in result.output and "boom" in result.output
    failed = [r for r in runs(db) if r["status"] == "failed"]
    assert [(r["source"], r["step"]) for r in failed] == [("atn", "events")] and "boom" in failed[0]["message"]
    assert [c for c, _ in fakes["obis_otn"].calls] == ["catalog", "events"]
    assert [c for c, _ in fakes["movebank"].calls] == ["catalog", "events"]


def test_failed_catalog_does_not_block_events_or_map(db, fakes, monkeypatch):
    def broken(conn, http, run_id):
        raise RuntimeError("catalog down")

    fakes["atn"].ingest_catalog = broken
    runner.invoke(cli.app, ["ingest", "atn"])
    assert [(r["step"], r["status"]) for r in runs(db) if r["source"] == "atn"] == [
        ("catalog", "failed"), ("events", "ok"), ("map", "ok")]


def test_skips_are_recorded_as_run_errors(db, fakes):
    fakes["movebank"].skip_items = [("license", "40"), ("license", "41"), ("size", "50 (900000)")]
    result = runner.invoke(cli.app, ["ingest", "movebank", "--events", "--no-map"])
    assert result.exit_code == 0
    (r,) = runs(db)
    assert (r["status"], r["records"], r["errors"]) == ("ok", 5, 3)
    assert "license=2" in r["message"] and "size=1" in r["message"] and "40" in r["message"]
    assert "3 skipped" in result.output


def test_accept_licenses_defaults_off_and_passes_through(db, fakes):
    runner.invoke(cli.app, ["ingest", "movebank", "--events", "--no-map"])
    assert fakes["movebank"].calls[-1][1]["accept_licenses"] is False
    runner.invoke(cli.app, ["ingest", "movebank", "--events", "--no-map", "--accept-licenses"])
    assert fakes["movebank"].calls[-1][1]["accept_licenses"] is True


def test_limit_and_max_locations_pass_through(db, fakes):
    runner.invoke(cli.app, ["ingest", "all", "--events", "--no-map", "--limit", "7", "--max-locations", "99",
                             "--window-over", "5"])
    assert fakes["atn"].calls[-1][1]["limit"] == 7
    assert "max_locations" not in fakes["atn"].calls[-1][1]
    assert fakes["movebank"].calls[-1][1]["max_locations"] == 99
    assert fakes["movebank"].calls[-1][1]["window_over"] == 5


def test_unknown_source_is_rejected():
    result = runner.invoke(cli.app, ["ingest", "gbif"])
    assert result.exit_code != 0


def test_map_command_maps_then_runs_qc(db, fakes):
    assert runner.invoke(cli.app, ["map", "atn"]).exit_code == 0
    assert [(r["source"], r["step"]) for r in runs(db)] == [("atn", "map"), ("all", "qc")]


def test_qc_command_prints_flag_counts():
    result = runner.invoke(cli.app, ["qc"])
    assert result.exit_code == 0 and "gap: 2" in result.output and "speed: 1" in result.output
    assert "source" not in result.output


def test_qc_command_can_be_scoped_to_one_source():
    result = runner.invoke(cli.app, ["qc", "--source", "team"])
    assert result.exit_code == 0 and "source: team" in result.output  # the fake echoes what it was called with


def test_report_shows_counts_skips_and_mapping_errors(db, fakes):
    fakes["movebank"].skip_items = [("license", "40")]
    runner.invoke(cli.app, ["ingest", "all", "--no-map"])
    db.execute("insert into raw.mapping_error (source, kind, source_key, error) values "
               "('atn', 'event', 'k1', 'bad'), ('atn', 'event', 'k2', 'bad')")
    db.commit()
    result = runner.invoke(cli.app, ["report"])
    assert result.exit_code == 0, result.output
    assert "mapping errors" in result.output and "atn/event: 2" in result.output
    assert "movebank" in result.output and "license=1" in result.output


def test_ingest_all_ends_with_the_report(db, fakes):
    fakes["atn"].skip_items = [("missing_columns", "ioos_atn_contacts")]
    result = runner.invoke(cli.app, ["ingest", "all", "--no-map"])
    assert "Ingest report" in result.output and "missing_columns=1" in result.output


def test_report_runs_on_empty_db():
    assert runner.invoke(cli.app, ["report"]).exit_code == 0


def test_step_rolls_back_a_failed_transaction_before_recording(db):
    ids = []
    assert cli._step(db, "x", "y", lambda run_id, skips: db.execute("select 1/0"), ids) is False
    (r,) = runs(db)
    assert r["status"] == "failed" and "DivisionByZero" in r["message"]


def test_interrupt_marks_the_run_failed_and_propagates(db):
    def interrupted(run_id, skips):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cli._step(db, "x", "y", interrupted, [])
    (r,) = runs(db)
    assert r["status"] == "failed" and r["message"] == "interrupted"


def test_non_track_datasets_are_noted_but_not_errors(db, fakes):
    fakes["atn"].skip_items = [("not_tracks", "ioos_atn_contacts"), ("http_error", "d2: 500")]
    result = runner.invoke(cli.app, ["ingest", "atn", "--events", "--no-map"])
    (r,) = runs(db)
    assert r["errors"] == 1 and "not tracks: ioos_atn_contacts" in r["message"] and "http_error=1" in r["message"]
    assert "not_tracks=" not in result.output.split("Ingest report")[0]


def test_only_notes_leave_a_clean_run(db, fakes):
    fakes["atn"].skip_items = [("not_tracks", "ioos_atn_contacts")]
    result = runner.invoke(cli.app, ["ingest", "atn", "--events", "--no-map"])
    (r,) = runs(db)
    assert result.exit_code == 0 and r["errors"] == 0 and r["message"] == "not tracks: ioos_atn_contacts"
