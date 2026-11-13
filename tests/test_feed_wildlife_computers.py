import hashlib
import hmac
import io
import json
import zipfile
from datetime import datetime
from pathlib import Path

import pytest

from animalcentral.feeds.common import FeedError
from animalcentral.feeds.wildlife_computers import URL, Client, sign
from tests.feed_support import NOW, SECRETS, UTC, assert_no_secret, env, http, team

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
SETTINGS = {"access_key_env": "WC_ACCESS_KEY", "secret_key_env": "WC_SECRET_KEY"}
ENV = env(WC_ACCESS_KEY="ACCESS", WC_SECRET_KEY="SECRET")
LIST_BODY = b"action=get_deployments"
DEPLOYMENTS = b"""<?xml version="1.0" encoding="UTF-8"?>
<data>
  <deployment>
    <id>5f1a2b3c4d5e6f7a8b9c0d1e</id><owner>lab</owner><status>active</status><deploy_id>LH2024_B</deploy_id>
    <tag><tag_type>SPOT</tag_type><serial_number>24S0001</serial_number></tag>
    <argos><program_number>1234</program_number><ptt_decimal>222222</ptt_decimal></argos>
    <deployment><start>1722470400</start><end></end></deployment>
    <last_update_date>1730000000</last_update_date>
  </deployment>
  <deployment>
    <id>5f1a2b3c4d5e6f7a8b9c0d1f</id><deploy_id>LH2024_A</deploy_id>
    <argos><ptt_decimal>111111</ptt_decimal></argos>
    <last_update_date>1720000000</last_update_date>
  </deployment>
  <deployment>
    <id>5f1a2b3c4d5e6f7a8b9c0d20</id><deploy_id>SOMEONE_ELSE</deploy_id>
    <argos><ptt_decimal>999999</ptt_decimal></argos>
    <last_update_date>1730000000</last_update_date>
  </deployment>
</data>"""
ON = datetime(2024, 6, 1, tzinfo=UTC)


def portal_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("222222-Locations.csv", (FIXTURES / "wc-2024-1-Locations.csv").read_bytes())
        z.writestr("222222-Argos.csv", "DeployID,Ptt,Instr,RecordType\n")
    return buf.getvalue()


def client(**kw):
    t = team(("222222", "wildlife_computers", ON, None), ("LH2024_A", "wildlife_computers", ON, None))
    return Client(t, SETTINGS, http(), env=kw.get("env", ENV))


def test_hmac_matches_an_independent_computation():
    body, key = b"action=download_deployment&id=5f1a2b3c4d5e6f7a8b9c0d1e", "s3cret-key"
    expected = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
    assert sign(body, key) == expected
    # the published HMAC-SHA256 example vector, so a change in encoding or hex case is caught as well
    assert sign(b"The quick brown fox jumps over the lazy dog", "key") == (
        "f7bc83f430538424b13298e6aa6fb143ef4d59a14946175997479dbc2d1a3cd8")


def test_requests_are_signed_over_the_exact_body(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", match_content=LIST_BODY, content=DEPLOYMENTS)
    for _ in range(2):
        httpx_mock.add_response(url=URL, method="POST", content=portal_zip())
    client().pull(None, NOW)
    for request in httpx_mock.get_requests():
        expected = hmac.new(SECRETS["SECRET"].encode(), request.content, hashlib.sha256).hexdigest()
        assert request.headers["X-Hash"] == expected
        assert request.headers["X-Access"] == SECRETS["ACCESS"]
        assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert [r.content for r in httpx_mock.get_requests()] == [
        LIST_BODY, b"action=download_deployment&id=5f1a2b3c4d5e6f7a8b9c0d1e",
        b"action=download_deployment&id=5f1a2b3c4d5e6f7a8b9c0d1f"]


def test_only_the_team_s_changed_deployments_are_downloaded(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", match_content=LIST_BODY, content=DEPLOYMENTS)
    httpx_mock.add_response(url=URL, method="POST",
                            match_content=b"action=download_deployment&id=5f1a2b3c4d5e6f7a8b9c0d1e",
                            content=portal_zip())
    # LH2024_A is unchanged since the cursor; SOMEONE_ELSE is not in the team file
    cursor = json.dumps({"5f1a2b3c4d5e6f7a8b9c0d1f": "1720000000"})
    pull = client().pull(cursor, NOW)
    assert [(i.name, i.skip) for i in pull.inputs] == [
        ("wildlife_computers:LH2024_B-5f1a2b3c4d5e6f7a8b9c0d1e.zip!222222-Argos.csv", None),
        ("wildlife_computers:LH2024_B-5f1a2b3c4d5e6f7a8b9c0d1e.zip!222222-Locations.csv", None)]
    assert pull.vendor is None  # the import detects the Locations file, as for a zip on the command line
    assert json.loads(pull.cursor) == {"5f1a2b3c4d5e6f7a8b9c0d1e": "1730000000",
                                       "5f1a2b3c4d5e6f7a8b9c0d1f": "1720000000"}
    assert "1 of 2 deployments changed" in pull.note


def test_nothing_changed_downloads_nothing_and_keeps_the_cursor(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", match_content=LIST_BODY, content=DEPLOYMENTS)
    cursor = json.dumps({"5f1a2b3c4d5e6f7a8b9c0d1e": "1730000000", "5f1a2b3c4d5e6f7a8b9c0d1f": "1720000000"})
    pull = client().pull(cursor, NOW)
    assert pull.inputs == [] and pull.cursor is None


@pytest.mark.parametrize("status", [401, 403])
def test_refused_credentials_say_which_variables_to_check(httpx_mock, status):
    httpx_mock.add_response(url=URL, method="POST", status_code=status, text=f"bad key {SECRETS['ACCESS']}")
    with pytest.raises(FeedError) as err:
        client().pull(None, NOW)
    text = str(err.value)
    assert "refused the credentials" in text and "check WC_ACCESS_KEY and WC_SECRET_KEY" in text
    assert_no_secret(text)
    assert err.value.__cause__ is None and err.value.__suppress_context__


def test_server_errors_are_retried(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", status_code=503)
    httpx_mock.add_response(url=URL, method="POST", match_content=LIST_BODY, content=b"<data></data>")
    assert client().pull(None, NOW).inputs == []


def test_an_error_page_echoing_a_secret_is_redacted(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", status_code=400,
                            text=f"X-Access={SECRETS['ACCESS']}&key={SECRETS['SECRET']}")
    with pytest.raises(FeedError) as err:
        client().pull(None, NOW)
    assert "400" in str(err.value)
    assert_no_secret(str(err.value))


def test_an_unexpected_listing_fails_loudly(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", content=b"<error>Invalid hash</error>")
    with pytest.raises(FeedError, match="returned <error>"):
        client().pull(None, NOW)


def test_missing_credentials_name_the_variables_only():
    with pytest.raises(FeedError) as err:
        client(env={"WC_ACCESS_KEY": SECRETS["ACCESS"]})
    assert "set WC_SECRET_KEY in the environment" in str(err.value)
    assert_no_secret(str(err.value))


def test_a_corrupt_zip_fails_only_its_deployment(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", match_content=LIST_BODY, content=DEPLOYMENTS)
    httpx_mock.add_response(url=URL, method="POST", content=b"<html>maintenance</html>")
    httpx_mock.add_response(url=URL, method="POST", content=portal_zip())
    pull = client().pull(None, NOW)
    assert list(pull.failures) == ["deployment LH2024_B"] and "did not download as a zip" in str(pull.failures)
    assert {i.name.split("!")[0] for i in pull.inputs} == {"wildlife_computers:LH2024_A-5f1a2b3c4d5e6f7a8b9c0d1f.zip"}
    assert json.loads(pull.cursor) == {"5f1a2b3c4d5e6f7a8b9c0d1f": "1720000000"}


def test_an_unreadable_member_holds_back_only_its_deployment_s_cursor(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", match_content=LIST_BODY, content=DEPLOYMENTS)
    for _ in range(2):
        httpx_mock.add_response(url=URL, method="POST", content=portal_zip())
    pull = client().pull(None, NOW)
    bad = {i.name for i in pull.inputs if i.name.startswith("wildlife_computers:LH2024_B-5f1a2b3c4d5e6f7a8b9c0d1e.zip!")}
    assert json.loads(pull.cursor_after(bad)) == {"5f1a2b3c4d5e6f7a8b9c0d1f": "1720000000"}


REUSED = b"""<data>
  <deployment><id>aaaaaaaaaaaaaaaaaaaaaaa1</id><deploy_id>222222</deploy_id>
    <argos><ptt_decimal>222222</ptt_decimal></argos><last_update_date>1710000000</last_update_date></deployment>
  <deployment><id>aaaaaaaaaaaaaaaaaaaaaaa2</id><deploy_id>222222</deploy_id>
    <argos><ptt_decimal>222222</ptt_decimal></argos><last_update_date>1730000000</last_update_date></deployment>
</data>"""


def test_two_deployments_of_a_reused_ptt_keep_their_own_inputs_and_cursor(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", match_content=LIST_BODY, content=REUSED)
    for _ in range(2):
        httpx_mock.add_response(url=URL, method="POST", content=portal_zip())
    pull = client().pull(None, NOW)
    names = [i.name for i in pull.inputs]
    assert len(names) == len(set(names)) == 4  # nothing overwritten
    first = {n for n in names if "aaaaaaaaaaaaaaaaaaaaaaa1" in n}
    assert len(first) == 2
    # the first deployment's files could not be read: only the second advances
    assert json.loads(pull.cursor_after(first)) == {"aaaaaaaaaaaaaaaaaaaaaaa2": "1730000000"}
