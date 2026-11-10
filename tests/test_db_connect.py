from animalcentral import db as dbmod
from animalcentral.config import database_url


def test_default_database_url_uses_ipv4_loopback(monkeypatch):
    # "localhost" makes libpq try ::1 first, which Docker does not bind; that stalls.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert "@127.0.0.1:5433/" in database_url()


def test_connect_sets_a_timeout(monkeypatch):
    seen = {}
    monkeypatch.setattr(dbmod.psycopg, "connect", lambda url, **kw: seen.update(url=url, **kw))
    dbmod.connect("postgresql://x@127.0.0.1/y")
    assert seen["connect_timeout"] == 5 and seen["url"] == "postgresql://x@127.0.0.1/y"
