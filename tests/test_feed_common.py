import json
from xml.sax.saxutils import escape

import pytest

from animalcentral.feeds.common import FeedError, Secrets
from animalcentral.feeds.lotek import BASE, Client
from tests.feed_support import NOW, SECRETS, UTC, http, team

QUOTED = 'pa"ss\\wörd&<1>'  # changes under JSON escaping, and under XML escaping with and without quote entities


@pytest.mark.parametrize("form", [
    QUOTED, json.dumps(QUOTED)[1:-1], json.dumps(QUOTED, ensure_ascii=False)[1:-1], escape(QUOTED),
    escape(QUOTED, {'"': "&quot;"}),
])
def test_every_spelling_a_secret_can_be_echoed_in_is_masked(form):
    secrets = Secrets()
    secrets.add(QUOTED)
    assert secrets.redact(f"error: {form} rejected") == "error: *** rejected"


def test_an_error_body_is_masked_before_it_is_cut_short(httpx_mock):
    from datetime import datetime
    httpx_mock.add_response(url=f"{BASE}/user/login", method="POST", json={"access_token": "tok"})
    # the password straddles the 200 characters an error message keeps of a response body
    httpx_mock.add_response(status_code=400, text="x" * 195 + SECRETS["PASSWORD"])
    c = Client(team(("45001", "lotek", datetime(2026, 11, 1, tzinfo=UTC), None)),
               {"username_env": "LOTEK_USER", "password_env": "LOTEK_PASSWORD"}, http(),
               env={"LOTEK_USER": SECRETS["USER"], "LOTEK_PASSWORD": SECRETS["PASSWORD"]})
    with pytest.raises(FeedError) as err:
        p = c.pull(None, NOW)
        raise FeedError("; ".join(p.failures.values()))
    assert SECRETS["PASSWORD"][:5] not in str(err.value) and "***" in str(err.value)


@pytest.mark.parametrize("version", [(2, 2, 10), (2, 4, 0)])
def test_xml_from_a_vendor_is_refused_with_an_old_expat(monkeypatch, version):
    import pyexpat
    from animalcentral.feeds.argos import unwrap
    from animalcentral.feeds.wildlife_computers import deployments
    monkeypatch.setattr(pyexpat, "version_info", version)
    with pytest.raises(FeedError, match=r"expat 2\.4\.1 or later"):
        deployments(b"<data></data>")
    with pytest.raises(FeedError, match=r"expat 2\.4\.1 or later"):
        unwrap("<return>a</return>")
