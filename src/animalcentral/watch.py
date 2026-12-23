"""`animalcentral watch`: the live-feed loop (design §4).

Each cycle pulls every configured feed since its cursor and imports what came through the same path as a file
import (`import_inputs`), each feed as its own ops.ingest_run (source `team`, step `feed:<vendor>`). A feed's cursor
moves only after its import has committed, so a failed pull or import is simply asked for again next cycle (the
import is idempotent). A failing feed never stops the others. Then the team source is mapped and QC'd, the
post-cycle steps run (fire, smoke and temperature, the alert rules, then ThingsBoard), and the tile views are
refreshed when new fixes arrived and the last refresh is at least `tiles_every` old.

`--replay <folder>` swaps the vendor clients for files on disk (Replay), so the loop can be shown without accounts.
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, ContextManager, Protocol, Sequence

import psycopg

from animalcentral import alerts as alert_rules
from animalcentral import environment as env_data
from animalcentral import thingsboard as tb_sink
from animalcentral.feeds import CLIENTS, make_http
from animalcentral.feeds.common import FeedError, Pull, load_cursor
from animalcentral.http import Http
from animalcentral.mapping import map_source
from animalcentral.mappers.common import parse_ts
from animalcentral.ops import finish_run, get_cursor, set_cursor, start_run
from animalcentral.qc import refresh_tile_views, run_qc
from animalcentral.team import Team, iso_z, load_team
from animalcentral.team_import import Input, decode, import_inputs, read_inputs
from animalcentral.vendors import detect

SOURCE = "team"
log = logging.getLogger(__name__)
TILES_REFRESHED = "tiles:refreshed_at"  # ops.cursor keys (source `team`): when watch last refreshed the tiles,
TILES_STALE = "tiles:stale_since"  # and since when new fixes have been waiting for a refresh ("" = none)


class Puller(Protocol):
    def pull(self, cursor: str | None, now: datetime) -> Pull: ...


@dataclass
class Feed:
    vendor: str
    cursor_key: str  # ops.cursor key, per study and vendor, so two teams' feeds never share a cursor
    make: Callable[[], Puller]  # builds the client; may raise FeedError (credentials missing from the environment)


@dataclass
class FeedResult:
    vendor: str
    ok: bool
    files: int = 0
    fixes: int = 0
    new: int = 0
    unresolved: int = 0
    message: str = ""

    def line(self) -> str:
        if not self.ok:
            return f"  feed {self.vendor}: FAILED: {self.message}"
        out = f"  feed {self.vendor}: {self.files} files, {self.fixes} fixes ({self.new} new)"
        if self.unresolved:
            out += f", {self.unresolved} without a deployment"
        return out + (f"; {self.message}" if self.message else "")


@dataclass
class Cycle:
    started: datetime
    feeds: list[FeedResult] = field(default_factory=list)
    failed_steps: list[str] = field(default_factory=list)
    run_ids: list[int] = field(default_factory=list)
    tiles: str = ""

    @property
    def new(self) -> int:
        return sum(f.new for f in self.feeds)

    @property
    def failed(self) -> bool:
        return bool(self.failed_steps) or any(not f.ok for f in self.feeds)


def environment(conn: psycopg.Connection, team: Team, cycle: Cycle) -> tuple[int, str]:
    """Fetch the fire detections, smoke plumes and fix temperatures around the team's animals (issue #22), before the
    alerts step so fire and heat rules see them. What came is stored even when a request fails; the step then fails, listing it, and the
    source asks for the same days again next cycle. Only for a team file with [environment.<source>] tables."""
    results = env_data.pull(conn, team, now=cycle.started)
    line = "; ".join(r.line() for r in results)
    if any(r.failures for r in results):
        raise env_data.EnvError(line)
    return sum(r.records for r in results), line


environment.wanted = lambda team: bool(team.environment)  # type: ignore[attr-defined]


def alerts(conn: psycopg.Connection, team: Team, cycle: Cycle) -> int:
    """Evaluate the team's alert rules as of the cycle's start, as a live run, and send what is pending (design §5).
    A transition that could not be sent fails the step and goes out with a later cycle."""
    return len(alert_rules.run_live(conn, team, cycle.started))


def thingsboard(conn: psycopg.Connection, team: Team, cycle: Cycle) -> tuple[int, str]:
    """Push the team's devices, new fixes and open alerts to ThingsBoard (design §6), after the alerts step so the
    alarms match this cycle's alerts. Only for a team file with a [thingsboard] table."""
    result = tb_sink.run(conn, team, cycle.started)
    return result.posted, result.line()


thingsboard.wanted = lambda team: bool(team.thingsboard)  # type: ignore[attr-defined]

# Steps run after QC, in order, each as its own ops.ingest_run (step = the function's name): fn(conn, team, cycle)
# -> records, or (records, message). A step with a `wanted(team)` that is false is left out of the cycle.
POST_CYCLE: list[Callable[[psycopg.Connection, Team, Cycle], int | tuple[int, str]]] = [
    environment, alerts, thingsboard]


def live_feeds(team: Team, https: dict[str, Http], env: dict[str, str] | None = None) -> list[Feed]:
    """A Feed per [feeds.<vendor>] table. Http clients are kept across cycles (`https`), with their throttling."""
    def http(vendor: str) -> Http:
        if vendor not in https:  # once per vendor for the whole watch; watch closes them when it ends
            https[vendor] = make_http()
        return https[vendor]

    def make(vendor: str) -> Callable[[], Puller]:
        return lambda: CLIENTS[vendor](team, team.feeds[vendor], http(vendor), env)
    return [Feed(v, f"feed:{team.id}:{v}", make(v)) for v in team.feeds]


class Replay:
    """Stands in for a vendor client: hands over a folder's files of one vendor, as if just pulled. The cursor is a
    digest of the files, so a second cycle pulls nothing until a file changes."""

    def __init__(self, vendor: str, inputs: list[Input]):
        self.vendor, self.inputs = vendor, inputs

    def pull(self, cursor: str | None, now: datetime) -> Pull:
        digest = hashlib.sha1()
        for i in self.inputs:
            digest.update(i.name.encode() + b"\0" + (i.data or b"") + b"\0")
        pull = Pull(base=load_cursor(cursor), vendor=self.vendor)
        if pull.base.get("files") == digest.hexdigest():
            pull.note = "replay: no file changed"
            return pull
        for item in self.inputs:
            pull.add(item, "files")
        pull.advances["files"] = digest.hexdigest()
        pull.note = f"replay of {len(self.inputs)} files"
        return pull


def replay_feeds(team: Team, folder: Path) -> list[Feed]:
    """A Feed per vendor found among the folder's files (detected from their headers, like `import`)."""
    by_vendor: dict[str, list[Input]] = {}
    for item in read_inputs([folder]):
        if item.data is not None and (vendor := detect(item.name, decode(item.data))):
            by_vendor.setdefault(vendor, []).append(Input(item.name, item.data, True))
    return [Feed(v, f"replay:{team.id}:{v}", lambda v=v: Replay(v, by_vendor[v])) for v in sorted(by_vendor)]


def _record(conn: psycopg.Connection, step: str, fn: Callable[[int], tuple[int, int, str | None]], cycle: Cycle
            ) -> str | None:
    """Run fn(run_id) as one ops.ingest_run; fn returns (records, errors, message). Returns None, or the error: a
    failure is recorded, not raised. Ctrl-C marks the run "interrupted" and is re-raised."""
    run_id = start_run(conn, SOURCE, step)
    cycle.run_ids.append(run_id)
    try:
        records, errors, message = fn(run_id)
    except BaseException as exc:
        interrupted = not isinstance(exc, Exception)
        try:
            conn.rollback()
            finish_run(conn, run_id, status="failed",
                       message="interrupted" if interrupted else f"{type(exc).__name__}: {exc}"[:2000])
        except Exception:
            if not interrupted:
                raise
        if interrupted:
            raise
        return str(exc)
    finish_run(conn, run_id, status="ok", records=records, errors=errors, message=message)
    return None


def _step(conn: psycopg.Connection, step: str, fn: Callable[[int], tuple[int, int, str | None]], cycle: Cycle
          ) -> bool:
    """A cycle step other than a feed: its failure is listed in the cycle line."""
    error = _record(conn, step, fn, cycle)
    if error is not None:
        cycle.failed_steps.append(f"{step}: {error}")
    return error is None


def _feed(conn: psycopg.Connection, team: Team, feed: Feed, now: datetime, cycle: Cycle) -> FeedResult:
    result = FeedResult(feed.vendor, ok=False)

    def pull_and_import(run_id: int) -> tuple[int, int, str | None]:
        client = feed.make()
        cursor = get_cursor(conn, SOURCE, feed.cursor_key)
        conn.commit()  # no transaction stays open (holding a snapshot and a backend) while the vendor answers
        pull = client.pull(cursor, now)
        results = import_inputs(conn, team, pull.inputs, run_id, vendor=pull.vendor) if pull.inputs else []
        unreadable = [r for r in results if r.error and not r.ignored]
        # Only now, after the import has committed; a target that failed, or whose data could not be read, keeps
        # its old value, so it is asked for again next cycle.
        advanced = pull.cursor_after({r.name for r in unreadable})
        if advanced is not None:
            set_cursor(conn, SOURCE, feed.cursor_key, advanced)
            conn.commit()
        used = [r for r in results if not r.ignored]
        result.files, result.fixes = len(used), sum(r.fixes for r in used)
        result.new, result.unresolved = sum(r.new for r in used), sum(r.unresolved for r in used)
        for warning in pull.warnings:  # data asked for but not got, or a cursor held back: worth a look
            log.warning("%s: %s", feed.vendor, warning)
        result.message = "; ".join(filter(None, [pull.note, *pull.warnings]))
        problems = [f"{target}: {why}" for target, why in pull.failures.items()]
        problems += [f"{r.name}: could not be read: {r.error}" for r in unreadable]
        if problems:  # the run fails and lists them; what the other targets brought is stored
            raise FeedError(f"{len(problems)} failed ({'; '.join(problems)}); imported {result.fixes} fixes "
                            f"({result.new} new) from the rest")
        return result.fixes, result.unresolved, "; ".join(filter(None, [f"new={result.new}", result.message]))

    error = _record(conn, f"feed:{feed.vendor}", pull_and_import, cycle)
    result.ok = error is None
    if error is not None:
        result.message = error
    return result


def _when(value: str | None) -> datetime | None:
    try:
        return parse_ts(value) if value else None
    except ValueError:  # an unreadable cursor counts as none
        return None


def _tiles(conn: psycopg.Connection, cycle: Cycle, now: datetime, every: timedelta) -> None:
    # Whatever this cycle's runs changed in raw counts, not just the feeds that succeeded: a feed that fails after
    # committing some files has still changed the map, and its retry will find those rows already stored.
    changed = conn.execute("select exists (select 1 from raw.record where source = %s and run_id = any(%s)) as x",
                           (SOURCE, cycle.run_ids)).fetchone()["x"]
    if changed and not get_cursor(conn, SOURCE, TILES_STALE):
        set_cursor(conn, SOURCE, TILES_STALE, iso_z(now))
        conn.commit()
    if not get_cursor(conn, SOURCE, TILES_STALE):
        cycle.tiles = "tiles up to date"
        return
    last = _when(get_cursor(conn, SOURCE, TILES_REFRESHED))
    if last and now - last < every:
        cycle.tiles = f"tiles refresh due after {last + every:%H:%M} UTC"
        return

    def refresh(run_id: int) -> tuple[int, int, str | None]:
        refresh_tile_views(conn)
        set_cursor(conn, SOURCE, TILES_REFRESHED, iso_z(now))
        set_cursor(conn, SOURCE, TILES_STALE, "")
        conn.commit()
        return 0, 0, None
    cycle.tiles = "tiles refreshed" if _step(conn, "tiles", refresh, cycle) else "tiles refresh failed"


# Runs a watch left at "running" are closed at the start of a cycle: those of this watch's earlier cycles (a
# connection dropped mid-run), and any watch step older than STALE_AFTER (a watch that crashed). The margin is wide
# because another team's watch may share the table and still be pulling.
STALE_AFTER = timedelta(hours=6)
RELEASE_SQL = """
update ops.ingest_run set status = 'failed', finished_at = now(), message = 'interrupted (connection lost)'
where status = 'running' and source = %(source)s
  and (id = any(%(ids)s)
       or (started_at < now() - %(stale)s and (step like 'feed:%%' or step = any(%(steps)s))))
"""


def release_stale(conn: psycopg.Connection, earlier: Sequence[int]) -> int:
    steps = ["map", "qc", "tiles", *(step.__name__ for step in POST_CYCLE)]
    n = conn.execute(RELEASE_SQL, {"source": SOURCE, "ids": list(earlier), "stale": STALE_AFTER,
                                   "steps": steps}).rowcount
    conn.commit()
    return n


def _counted(done: int | tuple[int, str]) -> tuple[int, int, str | None]:
    records, message = done if isinstance(done, tuple) else (done, None)
    return records, 0, message


def run_cycle(conn: psycopg.Connection, team: Team, feeds: list[Feed], *, now: datetime, tiles_every: timedelta,
              echo: Callable[[str], Any] = print, cycle: Cycle | None = None, earlier: Sequence[int] = ()) -> Cycle:
    """One cycle. `earlier`: run ids of this watch's previous cycles that may have been left running."""
    cycle = cycle or Cycle(now)
    release_stale(conn, list(earlier))
    for feed in feeds:
        result = _feed(conn, team, feed, now, cycle)
        cycle.feeds.append(result)
        echo(result.line())

    def map_team(run_id: int) -> tuple[int, int, str | None]:
        import_inputs(conn, team, [], run_id)  # the study and deployments as the team file now says (it may change)
        mapped, quarantined = map_source(conn, SOURCE)
        return mapped, quarantined, None
    _step(conn, "map", map_team, cycle)
    # scoped to the team's events, and without the tiles: those are refreshed below, at most every tiles_every
    _step(conn, "qc", lambda run_id: (sum(run_qc(conn, source=SOURCE, refresh_tiles=False).values()), 0, None),
          cycle)
    for step in POST_CYCLE:
        if getattr(step, "wanted", lambda team: True)(team):
            _step(conn, step.__name__, lambda run_id, step=step: _counted(step(conn, team, cycle)), cycle)
    _tiles(conn, cycle, now, tiles_every)
    failed = f"; failed: {', '.join(cycle.failed_steps)}" if cycle.failed_steps else ""
    echo(f"cycle {now:%Y-%m-%d %H:%M} UTC: {cycle.new} new fixes, {cycle.tiles}{failed}")
    return cycle


DURATION = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def parse_duration(text: str) -> timedelta:
    """'15m', '1h', '90s', '1h30m'; a bare number is minutes."""
    text = text.strip().lower()
    if text.isdigit():
        return timedelta(minutes=int(text))
    m = DURATION.match(text)
    if not text or not m or not any(m.groups()):
        raise ValueError(f"not a duration: {text!r} (examples: 15m, 1h, 90s, 1h30m)")
    h, mi, s = (int(g or 0) for g in m.groups())
    return timedelta(hours=h, minutes=mi, seconds=s)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _cycle(connect: Callable[[], ContextManager[psycopg.Connection]], team: Team, feeds: list[Feed],
           started: datetime, tiles_every: timedelta, echo: Callable[[str], Any], earlier: list[int]) -> bool:
    """One cycle on a fresh connection. A database that is down or restarting is reported in one line and the
    cycle counts as failed; the next cycle connects again, so `watch --every` rides out a restart, and closes the
    runs the dropped connection left at "running" (`earlier` carries their ids)."""
    cycle = Cycle(started)
    try:
        with connect() as conn:
            failed = run_cycle(conn, team, feeds, now=started, tiles_every=tiles_every, echo=echo, cycle=cycle,
                               earlier=earlier).failed
        earlier.clear()  # all closed: released above, or finished by this cycle
        return failed
    except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
        earlier.extend(cycle.run_ids)
        message = f"database unavailable ({type(exc).__name__}: {str(exc).strip()}); trying again next cycle"
        log.error("%s", message)
        echo(f"cycle {started:%Y-%m-%d %H:%M} UTC: {message}")
        return True


def watch(connect: Callable[[], ContextManager[psycopg.Connection]], team_file: Path, *, every: timedelta,
          once: bool, tiles_every: timedelta, replay: Path | None = None, stop: threading.Event | None = None,
          clock: Callable[[], datetime] = utcnow, sleep: Callable[[float], None] = time.sleep,
          echo: Callable[[str], Any] = print, env: dict[str, str] | None = None) -> bool:
    """Run cycles until `stop` is set (between cycles), or one with `once`. The team file is read again each
    cycle, so edits take effect without a restart, and each cycle opens its own connection (`connect`), so none
    sits idle between cycles. Returns whether the last cycle had a failure."""
    stop = stop or threading.Event()
    https: dict[str, Http] = {}
    earlier: list[int] = []  # run ids a dropped connection may have left running
    try:
        while True:
            started = clock()
            try:
                team = load_team(team_file)
                feeds = replay_feeds(team, replay) if replay else live_feeds(team, https, env)
            except (ValueError, OSError) as exc:  # TeamError is a ValueError
                echo(f"cycle {started:%Y-%m-%d %H:%M} UTC: {team_file}: {exc}")
                failed = True
            else:
                failed = _cycle(connect, team, feeds, started, tiles_every, echo, earlier)
            if once or stop.is_set():  # Ctrl-C stops between cycles, and the exit status still tells of a failure
                return failed
            wake = started + every
            echo(f"next cycle at {wake:%H:%M:%S} UTC (Ctrl-C to stop)")
            while not stop.is_set() and (left := (wake - clock()).total_seconds()) > 0:
                sleep(min(left, 1.0))  # short naps, so Ctrl-C (which sets stop) is seen within a second
            if stop.is_set():
                return failed
    finally:
        for client in https.values():
            client.close()
