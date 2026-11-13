"""Shared by the feed client tests: a team, fake credentials, and a check that no secret leaks into error text."""
from __future__ import annotations

from datetime import datetime, timezone

from animalcentral.http import Http
from animalcentral.team import Deployment, Team

UTC = timezone.utc
NOW = datetime(2026, 11, 13, 12, 0, tzinfo=UTC)
# Distinctive values, so a leak is easy to spot; characters that change under URL and XML escaping included.
SECRETS = {"ACCESS": "acc-7f3e9d2b", "SECRET": "sec&<ret>+/=Q9", "USER": "field.lead", "PASSWORD": "pw&<x>+/= 123"}


def team(*deployments: tuple[str, str, datetime, datetime | None], feeds: dict | None = None) -> Team:
    """A team with (tag, vendor, deploy_on, deploy_off) deployments."""
    deps = [Deployment(tag, vendor, f"A{i}", "Caretta caretta", on, off)
            for i, (tag, vendor, on, off) in enumerate(deployments)]
    return Team({"id": "feed-team", "title": "t", "contact": "c", "license": "CC-BY-4.0", "citation": None,
                 "redistributable": True}, deps, feeds or {})


def http() -> Http:
    return Http(sleep=lambda s: None, follow_redirects=False)


def env(**names: str) -> dict[str, str]:
    """{env var name: secret}, e.g. env(WC_ACCESS_KEY="ACCESS")."""
    return {name: SECRETS[which] for name, which in names.items()}


def assert_no_secret(text: str) -> None:
    for value in SECRETS.values():
        assert value not in text, f"secret {value!r} leaked into {text!r}"


def pulled(client, cursor=None):
    """A pull, raising its per-target failures as one FeedError, for tests about how a failure reads."""
    from animalcentral.feeds.common import FeedError
    pull = client.pull(cursor, NOW)
    if pull.failures:
        raise FeedError("; ".join(f"{target}: {why}" for target, why in pull.failures.items()))
    return pull
