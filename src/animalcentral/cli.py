"""Command line: init-db, ingest, import, watch, alerts, environment, push, map, qc, report, serve."""
from __future__ import annotations

import logging
import signal
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import typer

from animalcentral import alerts as alert_rules
from animalcentral import config
from animalcentral import environment as env_data
from animalcentral import thingsboard as tb_sink
from animalcentral import watch as watch_loop
from animalcentral.connectors import atn, movebank, obis
from animalcentral.db import apply_schema, connect
from animalcentral.http import Http
from animalcentral.mapping import map_source
from animalcentral.mappers.common import parse_ts
from animalcentral.ops import Skips, finish_run, recent_runs, start_run
from animalcentral.qc import run_qc
from animalcentral.team import VENDORS, TeamError, load_team
from animalcentral.team_import import FileResult, import_team
from animalcentral.vendors.common import DATE_ORDERS

app = typer.Typer(help="animalcentral: one catalog and map for animal tracking data.", no_args_is_help=True)
SOURCES = ("atn", "obis_otn", "movebank")
CONNECTORS = {"atn": atn, "obis_otn": obis, "movebank": movebank}
SKIP_DETAILS_SHOWN = 10
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)  # both stop `watch` after the cycle in progress


def _sources(name: str) -> tuple[str, ...]:
    if name == "all":
        return SOURCES
    if name not in SOURCES:
        raise typer.BadParameter(f"source must be one of {', '.join(SOURCES)} or all")
    return (name,)


def _http_for(source: str) -> Http:
    if source == "movebank":
        creds = config.movebank_credentials()
        if not creds:
            raise RuntimeError("Movebank needs MOVEBANK_USER and MOVEBANK_PASSWORD (a free movebank.org account): set them in "
                ".env and run `uv run --env-file .env animalcentral ...`")
        return Http(min_interval=1.0, auth=creds)
    return Http(min_interval=0.2)


def _counts_text(skips: Skips) -> str:
    return ", ".join(f"{k}={n}" for k, n in sorted(skips.counts().items()) if k not in Skips.NOTE_KINDS)


def _listed(details: list[str]) -> str:
    more = f" and {len(details) - SKIP_DETAILS_SHOWN} more" if len(details) > SKIP_DETAILS_SHOWN else ""
    return f"{', '.join(details[:SKIP_DETAILS_SHOWN])}{more}"


def _skip_message(skips: Skips) -> str:
    """'skipped 3: license=2, size=1 (license: 40, 41; size: 50 (900000)); not tracks: a, b' for the message column.

    Skips count as errors; notes (kinds in Skips.NOTE_KINDS) are listed after them and are not errors.
    """
    by_kind: dict[str, list[str]] = {}
    for kind, detail in skips.items:
        by_kind.setdefault(kind, []).append(detail)
    parts = []
    if skips.error_count():
        detail = "; ".join(f"{k}: {_listed(v)}" for k, v in sorted(by_kind.items()) if k not in Skips.NOTE_KINDS)
        parts.append(f"skipped {skips.error_count()}: {_counts_text(skips)} ({detail})")
    if "not_tracks" in by_kind:
        parts.append(f"not tracks: {_listed(by_kind['not_tracks'])}")
    return "; ".join(parts)


def _step(conn, source: str, step: str, fn: Callable[[int, Skips], tuple[int, int]], run_ids: list[int]) -> bool:
    """Run one step as its own ops.ingest_run. A failure is recorded, never raised, so other steps still run.

    `fn` returns (records, errors); skips it adds count as errors (notes excepted) and go in the message.
    Ctrl-C marks the run failed ("interrupted") and is re-raised.
    """
    run_id = start_run(conn, source, step)
    run_ids.append(run_id)
    skips = Skips()
    try:
        records, errors = fn(run_id, skips)
    except BaseException as exc:
        interrupted = not isinstance(exc, Exception)
        message = "interrupted" if interrupted else f"{type(exc).__name__}: {exc}"
        if skips and not interrupted:
            message += f" ({_skip_message(skips)})"
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            finish_run(conn, run_id, status="failed", message=message)
        except Exception:
            if not interrupted:
                raise
        if interrupted:
            raise
        typer.secho(f"{source} {step}: failed: {exc}", fg="red", err=True)
        return False
    finish_run(conn, run_id, status="ok", records=records, errors=errors + skips.error_count(),
               message=_skip_message(skips) or None)
    line = f"{source} {step}: {records} records"
    if errors:
        line += f", {errors} quarantined"
    if skips.error_count():
        line += f", {skips.error_count()} skipped ({_counts_text(skips)})"
    typer.echo(line)
    return True


def _exit_if_failed(conn, run_ids: list[int]) -> None:
    """Exit status 1 when any step of this invocation failed (after the report has been printed)."""
    if run_ids and conn.execute("select 1 from ops.ingest_run where id = any(%s) and status = 'failed' limit 1",
                                (run_ids,)).fetchone():
        raise typer.Exit(1)


def _qc_step(conn, run_ids: list[int]) -> None:
    _step(conn, "all", "qc", lambda run_id, skips: (sum(run_qc(conn).values()), 0), run_ids)


def _print_report(conn, run_ids: list[int] | None = None) -> None:
    runs = recent_runs(conn) if run_ids is None else recent_runs(conn, limit=max(len(run_ids), 1))
    for r in reversed(runs):
        if run_ids is None or r["id"] in run_ids:
            typer.echo(f"{r['started_at']:%Y-%m-%d %H:%M}  {r['source']:<9} {r['step']:<24} {r['status']:<11} "
                       f"records={r['records']:<8} errors={r['errors']:<6} {r['message'] or ''}")
    for e in conn.execute("select source, kind, count(*) as n from raw.mapping_error group by 1, 2 order by 1, 2"):
        typer.echo(f"mapping errors  {e['source']}/{e['kind']}: {e['n']}")


@app.callback()
def _setup(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(levelname)s %(message)s")
    # httpx logs every request URL at INFO: ThingsBoard device tokens and webhook paths are secrets
    logging.getLogger("httpx").setLevel(logging.WARNING)


@app.command("init-db")
def init_db() -> None:
    """Create or update the database schema."""
    with connect() as conn:
        apply_schema(conn)
    typer.echo("schema ready")


@app.command()
def ingest(
    source: str = typer.Argument("all", help="atn | obis_otn | movebank | all"),
    catalog: bool = typer.Option(False, "--catalog", help="Only fetch study metadata (global)."),
    events: bool = typer.Option(False, "--events", help="Only fetch events in the pilot region."),
    then_map: bool = typer.Option(True, "--map/--no-map", help="Map to canonical and run QC afterwards."),
    accept_licenses: bool = typer.Option(
        False, "--accept-licenses", help="Accept each Movebank study's license on your account so its data can be "
        "downloaded (stored in ops.accepted_license). Without it, studies that need a license are listed as skipped."),
    limit: int | None = typer.Option(None, help="Cap events per source, for trial runs."),
    max_locations: int = typer.Option(10_000_000, help="Movebank: skip studies with more deployed locations than this."),
    window_over: int = typer.Option(250_000, help="Movebank: fetch studies with more deployed locations than this "
                                    "one calendar month at a time."),
) -> None:
    """Fetch from sources into the raw store, then map and run QC. Neither --catalog nor --events means both."""
    names = _sources(source)
    do_catalog, do_events = catalog or not events, events or not catalog
    run_ids: list[int] = []
    with connect() as conn:
        for name in names:
            try:
                http = _http_for(name)
            except RuntimeError as exc:
                run_id = start_run(conn, name, "catalog" if do_catalog else "events")
                run_ids.append(run_id)
                finish_run(conn, run_id, status="failed", message=str(exc))
                typer.secho(f"{name}: failed: {exc}", fg="red", err=True)
                continue
            module = CONNECTORS[name]
            if do_catalog:
                _step(conn, name, "catalog",
                      lambda run_id, skips: (module.ingest_catalog(conn, http, run_id, skips=skips), 0), run_ids)
            if do_events:
                extra = {"max_locations": max_locations, "window_over": window_over} if name == "movebank" else {}
                _step(conn, name, "events", lambda run_id, skips: (module.ingest_events(
                    conn, http, run_id, limit=limit, accept_licenses=accept_licenses, skips=skips, **extra), 0),
                    run_ids)
            if then_map:
                _step(conn, name, "map", lambda run_id, skips: map_source(conn, name), run_ids)
        if then_map:
            _qc_step(conn, run_ids)
        typer.echo("\nIngest report")
        _print_report(conn, run_ids)
        _exit_if_failed(conn, run_ids)


def _import_summary(results: list[FileResult], team_file: Path) -> None:
    for r in results:
        if not r.ignored:
            typer.echo(r.line())
    left_out: dict[str, list[str]] = {}
    for r in results:
        if r.ignored:  # a reason per file; "not a recognised vendor file" covers a portal zip's other CSVs
            left_out.setdefault(r.error or "", []).append(Path(r.name.split("!")[-1]).name)
    for reason, names in sorted(left_out.items()):
        typer.echo(f"  left out ({reason}): {_listed(names)}")
    unresolved = sum(r.unresolved for r in results)
    if unresolved:
        typer.echo(f"{unresolved} fixes have no deployment in {team_file}. They are stored and listed as mapping "
                   "errors (animalcentral report); add or widen a [[deployment]] and run import again.")


@app.command("import")
def import_cmd(
    team_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The team's project file (TOML)."),
    paths: list[Path] = typer.Argument(None, exists=True, help="Vendor files, folders or zips. None: re-read the "
                                       "team file only."),
    vendor: str | None = typer.Option(None, "--vendor", help=f"Read every file as this vendor's format when the "
                                      f"headers are ambiguous: {' | '.join(VENDORS)}."),
    date_order: str | None = typer.Option(None, "--date-order", help="dmy | mdy: the order of Lotek and Vectronic "
                                          "slash dates when no day above 12 shows it (such files are rejected "
                                          "otherwise)."),
    then_map: bool = typer.Option(True, "--map/--no-map", help="Map the team source and run its QC afterwards."),
) -> None:
    """Import a team's own tags: its study, deployments and vendor files (Wildlife Computers, Lotek, Argos, Kinéis,
    Vectronic)."""
    if vendor is not None and vendor not in VENDORS:
        raise typer.BadParameter(f"vendor must be one of {', '.join(VENDORS)}", param_hint="--vendor")
    if date_order is not None and date_order not in DATE_ORDERS:
        raise typer.BadParameter(f"date order must be one of {', '.join(DATE_ORDERS)}", param_hint="--date-order")
    try:
        team = load_team(team_file)
    except TeamError as exc:
        typer.secho(f"{team_file}: {exc}", fg="red", err=True)
        raise typer.Exit(2)
    results: list[FileResult] = []

    def do_import(run_id: int, skips: Skips) -> tuple[int, int]:
        results.extend(import_team(conn, team, paths or [], run_id, vendor=vendor, date_order=date_order))
        _import_summary(results, team_file)
        for r in results:
            if r.error and not r.ignored:
                skips.add("file", f"{r.name}: {r.error}")
        return sum(r.fixes for r in results), 0

    run_ids: list[int] = []
    with connect() as conn:
        if _step(conn, "team", "import", do_import, run_ids) and then_map:
            _step(conn, "team", "map", lambda run_id, skips: map_source(conn, "team"), run_ids)
            # scoped to the team's events: the public fixes are not rescanned (see qc.py)
            _step(conn, "team", "qc", lambda run_id, skips: (sum(run_qc(conn, source="team").values()), 0), run_ids)
        typer.echo("\nImport report")
        _print_report(conn, run_ids)
        _exit_if_failed(conn, run_ids)
        if any(r.error and not r.ignored for r in results):
            raise typer.Exit(1)


def _duration(value: str, option: str) -> timedelta:
    try:
        duration = watch_loop.parse_duration(value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint=option)
    if not duration:
        raise typer.BadParameter("must be more than 0", param_hint=option)
    return duration


@app.command()
def watch(
    team_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The team's project file (TOML), with "
                                     "[feeds.<vendor>] tables."),
    every: str = typer.Option("15m", "--every", help="Time between cycle starts (15m, 1h, 90s)."),
    once: bool = typer.Option(False, "--once", help="Run one cycle and exit; the exit status is 1 if a feed failed."),
    tiles_every: str = typer.Option("60m", "--tiles-every", help="Refresh the map tiles at most this often, and "
                                    "only after new fixes arrived (a refresh takes about 2 min at pilot scale)."),
    replay: Path | None = typer.Option(None, "--replay", exists=True, file_okay=False,
                                       help="Feed this folder's vendor files through the cycle as if pulled from the "
                                       "vendors (a demo without accounts; the feeds in the team file are not used)."),
) -> None:
    """Pull your tags' vendor feeds on a schedule: import, map, QC and refresh the tiles each cycle."""
    period, tiles_period = _duration(every, "--every"), _duration(tiles_every, "--tiles-every")
    try:
        team = load_team(team_file)
    except TeamError as exc:
        typer.secho(f"{team_file}: {exc}", fg="red", err=True)
        raise typer.Exit(2)
    if not replay and not team.feeds and not team.environment:
        typer.secho(f"{team_file} has no [feeds.<vendor>] or [environment.<source>] tables: nothing to watch (see "
                    "README, Live feeds)", fg="red", err=True)
        raise typer.Exit(2)
    stop = threading.Event()

    def on_interrupt(signum, frame):
        if stop.is_set():
            raise KeyboardInterrupt  # a second Ctrl-C stops now; the run in progress is marked interrupted
        stop.set()
        typer.echo("stopping after this cycle (Ctrl-C again to stop now)", err=True)

    # signal handlers can only be set from the main thread (not, for instance, from a test runner's worker). SIGTERM
    # (`docker stop`, systemd) is handled like Ctrl-C: the cycle in progress finishes, so its runs are not cut short.
    main = threading.current_thread() is threading.main_thread()
    previous = {sig: signal.signal(sig, on_interrupt) for sig in STOP_SIGNALS} if main else {}
    try:
        failed = watch_loop.watch(connect, team_file, every=period, once=once, tiles_every=tiles_period,
                                  replay=replay, stop=stop, echo=typer.echo)
    except KeyboardInterrupt:
        typer.echo("stopped", err=True)
        raise typer.Exit(130)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if failed:
        raise typer.Exit(1)


def _alert_line(t: dict, when: str, text: str) -> str:
    return f"#{t['alert_id']} {t['animal']} {t['kind']} {t['rule']} [{t['severity']}] {when} UTC: {text}"


@app.command("alerts")
def alerts_cmd(
    team_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The team's project file (TOML), with "
                                     "[[alert]] rules."),
    rebuild: bool = typer.Option(False, "--rebuild", help="Drop the team's alerts and compute them again from its "
                                 "whole history. Never notifies."),
    notify: bool = typer.Option(False, "--notify", help="A live run: send what opened or closed since the last "
                                "evaluation (and anything a failed send left) to the log and the team's webhook."),
    now: str | None = typer.Option(None, "--now", help="Evaluate as of this time (ISO 8601; UTC if no zone), "
                                   "for replaying history. Default: the current time."),
) -> None:
    """Evaluate a team's alert rules: print what opened or closed since the last evaluation, and the open alerts.

    Without --notify nothing is sent, and what this run finds is recorded as dealt with: only live runs (`watch`,
    `alerts --notify`) notify, so history never does."""
    if rebuild and notify:
        raise typer.BadParameter("--rebuild never notifies: run it without --notify", param_hint="--notify")
    try:
        when = parse_ts(now) if now else None
    except ValueError:
        when = None
    if now and when is None:
        raise typer.BadParameter(f"not a time: {now!r} (example: 2024-09-20T00:00:00Z)", param_hint="--now")
    try:
        team = load_team(team_file)
    except TeamError as exc:
        typer.secho(f"{team_file}: {exc}", fg="red", err=True)
        raise typer.Exit(2)
    found: list[dict] = []

    def evaluate(run_id: int, skips: Skips) -> tuple[int, int]:
        if rebuild:
            found.extend(alert_rules.rebuild(conn, team, when))
        elif notify:
            found.extend(alert_rules.run_live(conn, team, when, echo=typer.echo))
        else:
            found.extend(alert_rules.evaluate(conn, team, when))
        return len(found), 0

    run_ids: list[int] = []
    with connect() as conn:
        _step(conn, "team", "alerts", evaluate, run_ids)
        quiet = "" if notify else ", recorded without notifying"
        typer.echo(f"\nTransitions ({len(found)}{quiet}):")
        for t in found:
            if t["transition"] == "opened":
                typer.echo(f"  opened  {_alert_line(t, t['opened_at'][:16].replace('T', ' '), t['message'])}")
            else:
                typer.echo(f"  closed  {_alert_line(t, t['closed_at'][:16].replace('T', ' '), t['close_reason'])}")
        current = alert_rules.open_alerts(conn, team)
        typer.echo(f"\nOpen alerts ({len(current)}):")
        for t in current:
            typer.echo(f"  {_alert_line(t, 'since ' + t['opened_at'][:16].replace('T', ' '), t['message'])}")
        _exit_if_failed(conn, run_ids)


def _day(value: str | None, option: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        raise typer.BadParameter(f"not a date: {value!r} (example: 2024-08-15)", param_hint=option)


@app.command("environment")
def environment_cmd(
    team_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The team's project file (TOML), with "
                                     "[environment.<source>] tables."),
    start: str | None = typer.Option(None, "--start", help="Load history from this day (YYYY-MM-DD, UTC). Default: "
                                     "a live pull, as each watch cycle does (today and the days since the last)."),
    end: str | None = typer.Option(None, "--end", help="The last day to load with --start (default: today)."),
) -> None:
    """Fetch fire detections (NASA FIRMS), smoke plumes (NOAA HMS) and fix temperatures (Open-Meteo) around the
    team's animals, then evaluate the alert rules without notifying: what opened or closed more than 10 days ago is
    recorded as dealt with, so loading history never sends anything; anything more recent is left for watch."""
    first, last = _day(start, "--start"), _day(end, "--end")
    if last and not first:
        raise typer.BadParameter("give --start too", param_hint="--end")
    if first and last and last < first:
        raise typer.BadParameter("must not be before --start", param_hint="--end")
    try:
        team = load_team(team_file)
    except TeamError as exc:
        typer.secho(f"{team_file}: {exc}", fg="red", err=True)
        raise typer.Exit(2)
    if not team.environment:
        typer.secho(f"{team_file} has no [environment.<source>] tables: nothing to fetch (see README, Fire, smoke and "
                    "temperature)", fg="red", err=True)
        raise typer.Exit(2)

    def fetch(run_id: int, skips: Skips) -> tuple[int, int]:
        results = env_data.pull(conn, team, now=alert_rules.utcnow(), start=first, end=last)
        for r in results:
            typer.echo(f"  {r.line()}")
            for failure in r.failures:  # counted as the run's errors: what the other requests brought is stored
                skips.add(r.source, failure)
        return sum(r.records for r in results), 0

    run_ids: list[int] = []
    with connect() as conn:
        _step(conn, "team", "environment", fetch, run_ids)
        if team.alerts:
            # what happened before the live window is history, recorded as dealt with; what is recent is left for
            # watch (or `alerts --notify`) to send
            recent = alert_rules.utcnow() - timedelta(days=env_data.CATCH_UP)
            _step(conn, "team", "alerts", lambda run_id, skips: (
                len(alert_rules.evaluate(conn, team, pending_after=recent)), 0), run_ids)
        typer.echo("\nEnvironment report")
        _print_report(conn, run_ids)
        _exit_if_failed(conn, run_ids)
        if conn.execute("select 1 from ops.ingest_run where id = any(%s) and errors > 0", (run_ids,)).fetchone():
            raise typer.Exit(1)


@app.command()
def push(
    target: str = typer.Argument(..., help="Where to push: thingsboard."),
    team_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The team's project file (TOML), with a "
                                     "[thingsboard] table."),
) -> None:
    """Push a team's deployments, fixes and open alerts to ThingsBoard: devices, telemetry and alarms. `watch` does
    this every cycle; run it after `import` or `alerts`, or to catch up."""
    if target != "thingsboard":
        raise typer.BadParameter("the one target is thingsboard", param_hint="TARGET")
    try:
        team = load_team(team_file)
    except TeamError as exc:
        typer.secho(f"{team_file}: {exc}", fg="red", err=True)
        raise typer.Exit(2)
    if not team.thingsboard:
        typer.secho(f"{team_file} has no [thingsboard] table: nowhere to push (see README, ThingsBoard)", fg="red",
                    err=True)
        raise typer.Exit(2)

    def do_push(run_id: int, skips: Skips) -> tuple[int, int]:
        return tb_sink.run(conn, team, echo=typer.echo).posted, 0

    run_ids: list[int] = []
    with connect() as conn:
        _step(conn, "team", "thingsboard", do_push, run_ids)
        _exit_if_failed(conn, run_ids)


@app.command("map")
def map_cmd(source: str = typer.Argument("all")) -> None:
    """Re-map raw records to canonical without downloading again, then run QC."""
    run_ids: list[int] = []
    with connect() as conn:
        for name in _sources(source):
            _step(conn, name, "map", lambda run_id, skips: map_source(conn, name), run_ids)
        _qc_step(conn, run_ids)
        _exit_if_failed(conn, run_ids)


@app.command()
def qc(source: str | None = typer.Option(None, "--source", help="Only this source's events (e.g. team). Keeps the "
                                         "duplicate flags of the last full run.")) -> None:
    """Recompute QC flags and refresh the tile views."""
    with connect() as conn:
        for flag, n in (run_qc(conn, source=source) if source else run_qc(conn)).items():
            typer.echo(f"{flag}: {n}")


@app.command()
def report() -> None:
    """Show recent runs (counts, skips) and mapping errors per source."""
    with connect() as conn:
        _print_report(conn)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8090) -> None:
    """Run the API and map page."""
    import uvicorn

    uvicorn.run("animalcentral.api:app", host=host, port=port)
