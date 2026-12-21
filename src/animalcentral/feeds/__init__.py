"""Live feed clients for `animalcentral watch` (design §4): one module per vendor, shared parts in common.py."""
from __future__ import annotations

from animalcentral.feeds import argos, kineis, lotek, vectronic, wildlife_computers
from animalcentral.feeds.common import FeedClient, FeedError, Pull
from animalcentral.http import Http

CLIENTS: dict[str, type[FeedClient]] = {
    "wildlife_computers": wildlife_computers.Client, "lotek": lotek.Client, "argos": argos.Client,
    "kineis": kineis.Client, "vectronic": vectronic.Client,
}
# Seconds between requests to one vendor. None publishes a rate limit; one a second is polite for a few calls per
# cycle, and a Kinéis client in the wild ([APIS-R]) waits 5 s, which paging large pulls would make slow.
MIN_INTERVAL = 1.0


def make_http() -> Http:
    """The client a feed uses. Redirects are refused: the WC keys travel in custom headers, which httpx would carry
    to another host."""
    return Http(min_interval=MIN_INTERVAL, follow_redirects=False)


__all__ = ["CLIENTS", "FeedClient", "FeedError", "Pull", "make_http"]
