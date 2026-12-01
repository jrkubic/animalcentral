"""Shared by the feed clients: credentials from the environment, secret redaction, cursors and the pull result.

A client pulls what is new since its cursor and returns it in the form the vendor parsers read (design §4), so
`watch` stores it through the same import path as a file. Every error a client raises is a FeedError whose text
has been through redaction: no key, password or token reaches a log, an ops.ingest_run message or a traceback.
"""
from __future__ import annotations

import json
import os
import pyexpat
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping
from urllib.parse import quote, quote_plus
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from animalcentral.http import Http, HttpError
from animalcentral.mappers.common import parse_ts
from animalcentral.team import Deployment, Team, iso_z
from animalcentral.team_import import Input

# Satellite data arrive late (store and forward, reprocessing), so time windows start a day before the cursor; the
# import is idempotent, so the overlap costs a re-read, never a duplicate.
OVERLAP = timedelta(days=1)
# A cursor never moves past now plus this: one fix from a tag with a wrong clock would otherwise freeze the window
# until that date.
SKEW = timedelta(hours=1)
AUTH_STATUS = {401, 403}
LOGIN_REFUSED = {400, 401, 403}  # an OAuth2 token endpoint answers a wrong password with 400 invalid_grant
MASK = "***"


class FeedError(RuntimeError):
    """A feed failed. The message is already redacted."""


class CredentialsError(FeedError):
    """The vendor refused the credentials: every target would fail the same way, so the whole pull stops."""


class Secrets:
    """Values that must never appear in error text, in the spellings they could appear in: as given, URL-encoded
    (form bodies, query strings), XML-escaped as the SOAP body sends it and with quote entities, and JSON-escaped
    (an error body that echoes a request field)."""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def add(self, *values: str | None) -> None:
        for v in values:
            if v:
                self._values |= {v, quote(v, safe=""), quote_plus(v), escape(v),
                                 escape(v, {'"': "&quot;", "'": "&apos;"}), json.dumps(v)[1:-1],
                                 json.dumps(v, ensure_ascii=False)[1:-1]}

    def redact(self, text: str) -> str:
        for v in sorted(self._values, key=len, reverse=True):  # longest first, so a value inside another goes too
            text = text.replace(v, MASK)
        return text


@dataclass
class Pull:
    """What one pull brought, target by target (a device, a platform, a deployment): the targets that failed are
    listed, and the others are imported and advance their cursors."""

    inputs: list[Input] = field(default_factory=list)  # what to import, in the form the vendor parsers read
    base: dict[str, Any] = field(default_factory=dict)  # the cursor as it was read
    advances: dict[str, Any] = field(default_factory=dict)  # cursor key -> new value, for targets pulled fine
    targets: dict[str, tuple[str, ...]] = field(default_factory=dict)  # input name -> the cursor keys it advances
    failures: dict[str, str] = field(default_factory=dict)  # target -> what went wrong (redacted)
    warnings: list[str] = field(default_factory=list)  # worth a WARNING in the log: data asked for but not got
    vendor: str | None = None  # the parser to use; None lets the import detect it (a WC zip's other files)
    note: str = ""  # for the per-feed summary line

    def add(self, item: Input, *keys: str) -> None:
        self.inputs.append(item)
        self.targets[item.name] = keys

    def cursor_after(self, unreadable: set[str] | frozenset[str] = frozenset()) -> str | None:
        """The cursor to store once the import has committed, or None to keep the old one. A target whose data
        could not be imported (`unreadable` input names) keeps its old value, so it is asked for again."""
        held = {key for name in unreadable for key in self.targets.get(name, ())}
        merged = {**self.base, **{k: v for k, v in self.advances.items() if k not in held}}
        return dump_cursor(merged) if merged != self.base else None

    @property
    def cursor(self) -> str | None:
        return self.cursor_after()


SAFE_EXPAT = (2, 4, 1)


def parse_xml(data: str | bytes) -> ElementTree.Element:
    """Vendor XML, parsed with the stdlib. That is safe only with expat 2.4.1 or later, which limits entity
    expansion ("billion laughs"); external entities are never resolved. An older expat refuses rather than risks it,
    since a dependency (defusedxml) would be needed otherwise."""
    if tuple(pyexpat.version_info) < SAFE_EXPAT:
        found = ".".join(map(str, pyexpat.version_info))
        raise FeedError(f"vendor XML needs expat 2.4.1 or later (this Python has {found}): upgrade Python")
    return ElementTree.fromstring(data)


def load_cursor(text: str | None) -> dict[str, Any]:
    """A feed cursor is a JSON object. One that cannot be read counts as none: the next pull starts over, which the
    idempotent import absorbs."""
    try:
        value = json.loads(text) if text else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def dump_cursor(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), sort_keys=True)


def utc_text(ts: datetime) -> str:
    """`YYYY-MM-DDTHH:MM:SSZ`, the form the clients send in query windows."""
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(value: Any) -> datetime | None:
    try:
        return parse_ts(value) if isinstance(value, str) and value else None
    except ValueError:
        return None


def newest(fixes: list[dict]) -> datetime | None:
    return max((f["ts"] for f in fixes), default=None)


class FeedClient:
    """One vendor's live client. Subclasses set `vendor` and `roles` (the [feeds.<vendor>] settings that name
    environment variables) and implement `_pull`, which fills a Pull target by target through `attempt`."""

    vendor = ""
    roles: tuple[str, ...] = ()

    def __init__(self, team: Team, settings: Mapping[str, str], http: Http, env: Mapping[str, str] | None = None):
        self.team, self.settings, self.http = team, settings, http
        self.secrets = Secrets()
        env = os.environ if env is None else env
        names = [settings[r] for r in self.roles]
        missing = [n for n in names if not env.get(n)]
        if missing:
            raise FeedError(f"{self.vendor}: set {' and '.join(missing)} in the environment (named in "
                            f"[feeds.{self.vendor}] of the team file)")
        self.creds = {r.removesuffix("_env"): env[settings[r]] for r in self.roles}
        self.secrets.add(*self.creds.values())
        http.redact = self.secrets.redact

    @property
    def check(self) -> str:
        """What to check after the server refuses the login: the variable names, never their values."""
        return " and ".join(self.settings[r] for r in self.roles)

    def login_refused(self, exc: HttpError) -> FeedError | HttpError:
        """What a failed login raises: a clear "check credentials" error when the server refused them."""
        if exc.status in LOGIN_REFUSED:
            return CredentialsError(f"the login was refused (HTTP {exc.status}): check {self.check}")
        return exc

    def deployments(self) -> list[Deployment]:
        return [d for d in self.team.deployments if d.vendor == self.vendor]

    def tags(self) -> list[str]:
        return sorted({d.tag for d in self.deployments()})

    def window_start(self, last: str | None, deployments: list[Deployment], now: datetime) -> datetime | None:
        """Where a time window starts: a day before the last fix pulled, else the first deploy_on. None when there
        is nothing to ask for: every deployment ended before that, or none has started yet (a window must not end
        before it starts)."""
        first = min(d.deploy_on for d in deployments)
        try:
            start = parse_ts(last) - OVERLAP if last else first
        except (TypeError, ValueError):  # unreadable or blank: start from the deployment
            start = first
        start = max(start, first)
        if start >= now:
            return None
        if all(d.deploy_off is not None and d.deploy_off <= start for d in deployments):
            return None
        return start

    def advance(self, pull: Pull, key: str, ts: datetime | None, now: datetime) -> None:
        """Move `key` forward to `ts`, capped at now + SKEW (with a warning); a time never moves back (an overlap
        re-reads older fixes)."""
        if ts is None:
            return
        if ts > now + SKEW:
            pull.warnings.append(f"{key}: a fix is dated {iso_z(ts)}, in the future; the cursor stops at "
                                 f"{iso_z(now + SKEW)}")
            ts = now + SKEW
        old = _time(pull.advances.get(key)) or _time(pull.base.get(key))
        if old is None or ts > old:
            pull.advances[key] = iso_z(ts)

    def describe(self, exc: BaseException) -> str:
        """An error's text with secrets masked; a refused login says which variables to check."""
        if isinstance(exc, HttpError) and exc.status in AUTH_STATUS:
            return f"the server refused the credentials (HTTP {exc.status}): check {self.check}"
        if isinstance(exc, (FeedError, HttpError)):
            return self.secrets.redact(str(exc))
        return f"{type(exc).__name__}: {self.secrets.redact(str(exc))}"  # a malformed response

    def attempt(self, pull: Pull, target: str, fn: Callable[[], None]) -> bool:
        """Run one target's part of the pull. Its failure is listed in `pull.failures` and whatever it had added is
        taken back, so the other targets still import and advance. Refused credentials (a 401, a refused login)
        stop the whole pull: every target would fail the same way."""
        inputs, advances = len(pull.inputs), dict(pull.advances)
        try:
            fn()
            return True
        except Exception as exc:
            if isinstance(exc, CredentialsError) or (isinstance(exc, HttpError) and exc.status == 401):
                raise
            for item in pull.inputs[inputs:]:
                pull.targets.pop(item.name, None)
            del pull.inputs[inputs:]
            pull.advances = advances
            pull.failures[target] = self.describe(exc)
            return False

    def pull(self, cursor: str | None, now: datetime) -> Pull:
        """Everything new since `cursor`. A failure of the whole pull comes out as a FeedError with secrets masked,
        and without the original exception chained (its text, or a request in its frame, could hold them)."""
        pull = Pull(base=load_cursor(cursor))
        try:
            self._pull(pull, now)
        except Exception as exc:
            message = f"{self.vendor}: {self.describe(exc)}"
        else:
            return pull
        raise FeedError(message) from None

    def _pull(self, pull: Pull, now: datetime) -> None:
        raise NotImplementedError
