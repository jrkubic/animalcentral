import json
import re
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import pytest

from animalcentral.feeds.argos import URL, Client, unwrap
from animalcentral.feeds.common import FeedError
from animalcentral.vendors import argos
from tests.feed_support import NOW, SECRETS, UTC, assert_no_secret, env, http, pulled, team

FIXTURES = Path(__file__).parent / "fixtures" / "vendors"
SETTINGS = {"username_env": "ARGOS_USER", "password_env": "ARGOS_PASSWORD"}
ENV = env(ARGOS_USER="USER", ARGOS_PASSWORD="PASSWORD")
# The fixture's passes, moved to November 2026 so they fall in the 20-day window
CSV = (FIXTURES / "argos-getcsv.csv").read_text(encoding="utf-8").replace("2024-06-0", "2026-11-0")
ON = datetime(2026, 11, 1, tzinfo=UTC)


def soap(payload: str) -> bytes:
    """A getCsv answer as ArgosWS sends it: the text XML-escaped in <return>, in a multipart/related XOP body."""
    return ("--uuid:7c1e\r\nContent-Type: application/xop+xml; charset=UTF-8; type=\"application/soap+xml\"\r\n"
            "Content-Transfer-Encoding: binary\r\nContent-ID: <root.message@cxf.apache.org>\r\n\r\n"
            '<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope"><soap:Body>'
            '<ns2:csvResponse xmlns:ns2="http://service.dataxmldistribution.argos.cls.fr/types">'
            f"<ns2:return>{escape(payload)}</ns2:return></ns2:csvResponse></soap:Body></soap:Envelope>"
            "\r\n--uuid:7c1e--\r\n").encode("utf-8")


def errors(*codes: tuple[str, str]) -> str:
    return "<data><errors>" + "".join(f'<error code="{c}">{m}</error>' for c, m in codes) + "</errors></data>"


def client(*deployments, settings=None):
    t = team(*(deployments or [("171001", "argos", ON, None)]))
    return Client(t, settings or SETTINGS, http(), env=ENV)


def fields(request) -> dict[str, str]:
    """The csvRequest fields, in order, unescaped."""
    from xml.etree import ElementTree
    body = ElementTree.fromstring(request.content)
    request_el = body.find(".//{http://service.dataxmldistribution.argos.cls.fr/types}csvRequest")
    return {child.tag.split("}")[1]: child.text for child in request_el}


def test_first_pull_asks_back_to_the_deployment_and_imports_the_csv(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", content=soap(CSV),
                            headers={"Content-Type": 'multipart/related; type="application/xop+xml"'})
    pull = client().pull(None, NOW)
    request = httpx_mock.get_requests()[0]
    assert request.headers["Content-Type"].startswith("application/soap+xml")
    assert fields(request) == {"username": SECRETS["USER"], "password": SECRETS["PASSWORD"], "platformId": "171001",
                               "nbDaysFromNow": "13", "displayLocation": "true", "displayDiagnostic": "true",
                               "showHeader": "true"}
    assert escape(SECRETS["PASSWORD"]).encode() in request.content  # sent escaped, so the XML stays well formed
    assert [(i.name, i.data.decode()) for i in pull.inputs] == [("argos:platform:171001.csv", CSV)]
    assert argos.parse(pull.inputs[0].data.decode()).fixes == argos.parse(CSV).fixes
    assert json.loads(pull.cursor) == {"platform:171001": "2026-11-04T01:30:40Z"} and pull.vendor == "argos"


def test_the_window_overlaps_the_cursor_by_a_day(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", content=soap(errors(("4", "no data"))))
    pull = client().pull(json.dumps({"platform:171001": "2026-11-11T12:00:00Z"}), NOW)
    assert fields(httpx_mock.get_requests()[0])["nbDaysFromNow"] == "3"  # 2 days since the cursor, plus 1
    assert pull.inputs == [] and pull.cursor is None


def test_the_window_never_exceeds_20_days(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", content=soap(CSV))
    pull = client(("171001", "argos", datetime(2026, 6, 1, tzinfo=UTC), None)).pull(None, NOW)
    assert fields(httpx_mock.get_requests()[0])["nbDaysFromNow"] == "20"
    assert pull.warnings == ["platform:171001: asked for 20 days, the most ArgosWS keeps; older data needs a file "
                             "import"]  # watch logs it at WARNING


def test_a_program_is_one_call_and_platforms_are_one_each(httpx_mock):
    two = [("171001", "argos", ON, None), ("171002", "argos", ON, None)]
    httpx_mock.add_response(url=URL, method="POST", content=soap(CSV))
    pull = client(*two, settings={**SETTINGS, "program": "1234"}).pull(None, NOW)
    assert fields(httpx_mock.get_requests()[0])["programNumber"] == "1234"
    assert json.loads(pull.cursor) == {"program:1234": "2026-11-04T01:30:40Z"}
    httpx_mock.reset()
    for _ in two:
        httpx_mock.add_response(url=URL, method="POST", content=soap(errors(("4", "no data"))))
    client(*two).pull(None, NOW)
    assert [fields(r)["platformId"] for r in httpx_mock.get_requests()] == ["171001", "171002"]


def test_ended_platforms_are_not_asked_for(httpx_mock):
    ended = ("171009", "argos", datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))
    assert client(ended).pull(None, NOW).inputs == [] and httpx_mock.get_requests() == []


def test_error_3_is_a_credentials_message_without_secrets(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST",
                            content=soap(errors(("3", f"authentication failed for {SECRETS['USER']}"))))
    with pytest.raises(FeedError) as err:
        client().pull(None, NOW)
    assert str(err.value) == "argos: ArgosWS refused the credentials (error 3): check ARGOS_USER and ARGOS_PASSWORD"


def test_other_payload_errors_fail_the_pull(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", content=soap(errors(("2", "max response reached"))))
    with pytest.raises(FeedError, match="ArgosWS error 2: max response reached"):
        pulled(client())


@pytest.mark.parametrize("status", [401, 403])
def test_http_auth_errors_say_what_to_check(httpx_mock, status):
    httpx_mock.add_response(url=URL, method="POST", status_code=status, text=SECRETS["PASSWORD"])
    with pytest.raises(FeedError) as err:
        pulled(client())
    assert "check ARGOS_USER and ARGOS_PASSWORD" in str(err.value)
    assert_no_secret(str(err.value))


def test_server_errors_are_retried(httpx_mock):
    httpx_mock.add_response(url=URL, method="POST", status_code=500)
    httpx_mock.add_response(url=URL, method="POST", content=soap(CSV))
    assert len(client().pull(None, NOW).inputs) == 1


def test_a_soap_fault_echoing_the_request_is_redacted(httpx_mock):
    fault = ('<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope"><soap:Body><soap:Fault>'
             f"<soap:Reason><soap:Text>Unmarshalling error: password {escape(SECRETS['PASSWORD'])}</soap:Text>"
             "</soap:Reason></soap:Fault></soap:Body></soap:Envelope>")
    httpx_mock.add_response(url=URL, method="POST", status_code=400, text=fault)
    with pytest.raises(FeedError) as err:
        pulled(client())
    assert_no_secret(str(err.value))
    assert "***" in str(err.value)


def test_a_response_without_return_names_the_fault():
    fault = "<env:Fault><env:Reason><env:Text>bad</env:Text></env:Reason></env:Fault>"
    with pytest.raises(FeedError, match="no <return> element"):
        unwrap(fault)


def test_unwrap_decodes_entities_and_cdata():
    assert unwrap('<return>"a";"b&amp;c"&#13;\n</return>') == '"a";"b&c"\r\n'
    assert unwrap("<ns:return><![CDATA[\"x\";\"<y>\"]]></ns:return>") == '"x";"<y>"'
    assert re.sub(r"\s", "", unwrap(f"<return>{escape(errors(('4', 'none')))}</return>")) == ""


def test_one_failing_platform_does_not_stop_the_others(httpx_mock):
    two = [("171001", "argos", ON, None), ("171002", "argos", ON, None)]
    httpx_mock.add_response(url=URL, method="POST", content=soap(errors(("2", "max response reached"))))
    httpx_mock.add_response(url=URL, method="POST", content=soap(CSV.replace('"171001"', '"171002"')))
    pull = client(*two).pull(None, NOW)
    assert list(pull.failures) == ["platform:171001"] and "max response" in pull.failures["platform:171001"]
    assert [i.name for i in pull.inputs] == ["argos:platform:171002.csv"]
    assert json.loads(pull.cursor) == {"platform:171002": "2026-11-04T01:30:40Z"}
