from datetime import datetime, timezone

import pytest

from animalcentral.team import TeamError, load_team

UTC = timezone.utc
GOOD = """
[study]
id = "demo-carolina"
title = "DEMO (synthetic): Carolina coast tags"
contact = "Field lead <lead@example.org>"
license = "private"

[[deployment]]
tag = "235617"
vendor = "wildlife_computers"
animal = "LH-01"
species = "Caretta caretta"
deploy_on = 2024-06-01T14:00:00Z
deploy_off = 2024-11-30T00:00:00Z

[[deployment]]
tag = 45021                      # a bare integer is fine
vendor = "lotek"
animal = "OS-01"
species = "Pandion haliaetus"
deploy_on = 2024-06-20           # a date means midnight UTC

[[alert]]                        # later PRs read these; the loader ignores them
kind = "geofence"

[feeds.wildlife_computers]
access_key_env = "WC_ACCESS_KEY"
secret_key_env = "WC_SECRET_KEY"
"""


def write(tmp_path, text):
    path = tmp_path / "team.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_study_and_deployments(tmp_path):
    team = load_team(write(tmp_path, GOOD))
    assert team.study["id"] == "demo-carolina" and team.study["redistributable"] is True
    assert team.study["citation"] is None
    wc, lotek = team.deployments
    assert (wc.tag, wc.vendor, wc.animal, wc.species) == ("235617", "wildlife_computers", "LH-01", "Caretta caretta")
    assert wc.deploy_on == datetime(2024, 6, 1, 14, tzinfo=UTC) and wc.deploy_off == datetime(2024, 11, 30, tzinfo=UTC)
    assert lotek.tag == "45021" and lotek.deploy_on == datetime(2024, 6, 20, tzinfo=UTC) and lotek.deploy_off is None


def test_deployment_key_and_payload(tmp_path):
    team = load_team(write(tmp_path, GOOD))
    wc = team.deployments[0]
    assert team.key(wc) == "demo-carolina:LH-01:235617:2024-06-01T14:00:00Z"
    assert team.payload(wc) == {"study": "demo-carolina", "tag": "235617", "vendor": "wildlife_computers",
                                "animal": "LH-01", "species": "Caretta caretta",
                                "deploy_on": "2024-06-01T14:00:00Z", "deploy_off": "2024-11-30T00:00:00Z"}


def test_naive_datetimes_are_utc(tmp_path):
    team = load_team(write(tmp_path, GOOD.replace("2024-06-01T14:00:00Z", "2024-06-01T14:00:00")))
    assert team.deployments[0].deploy_on == datetime(2024, 6, 1, 14, tzinfo=UTC)


def test_resolve_by_vendor_tag_and_window(tmp_path):
    team = load_team(write(tmp_path, GOOD))
    inside = datetime(2024, 7, 1, tzinfo=UTC)
    assert team.resolve("wildlife_computers", ["235617"], inside).animal == "LH-01"
    assert team.resolve("lotek", ["235617"], inside) is None  # the tag belongs to another vendor
    assert team.resolve("wildlife_computers", ["235617"], datetime(2024, 6, 1, 13, 59, tzinfo=UTC)) is None
    off = datetime(2024, 11, 30, tzinfo=UTC)
    assert team.resolve("wildlife_computers", ["235617"], off) is None  # deploy_off is exclusive
    assert team.resolve("wildlife_computers", ["nope", "235617"], inside).animal == "LH-01"  # ids tried in order
    assert team.resolve("lotek", ["45021"], datetime(2030, 1, 1, tzinfo=UTC)).animal == "OS-01"  # open-ended


def test_redeployment_of_a_tag_resolves_by_time(tmp_path):
    text = GOOD + """
[[deployment]]
tag = "235617"
vendor = "wildlife_computers"
animal = "LH-09"
species = "Caretta caretta"
deploy_on = 2024-11-30T00:00:00Z   # starts the moment the first one ends
"""
    team = load_team(write(tmp_path, text))
    assert team.resolve("wildlife_computers", ["235617"], datetime(2024, 12, 5, tzinfo=UTC)).animal == "LH-09"


@pytest.mark.parametrize("change, message", [
    (('vendor = "lotek"', 'vendor = "telonics"'), "unknown vendor 'telonics'"),
    (('animal = "OS-01"\n', ''), "deployment 2: missing animal"),
    (('title = "DEMO (synthetic): Carolina coast tags"\n', ''), "[study]: missing title"),
    (('id = "demo-carolina"', 'id = "demo carolina"'), "study id"),
    (('deploy_off = 2024-11-30T00:00:00Z', 'deploy_off = 2024-05-01T00:00:00Z'), "deploy_off must be after deploy_on"),
    (('deploy_on = 2024-06-20', 'deploy_on = "June"'), "deploy_on"),
])
def test_validation_errors_are_clear(tmp_path, change, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, GOOD.replace(*change)))
    assert message in str(exc.value)


def test_overlapping_deployments_of_one_tag_are_rejected(tmp_path):
    text = GOOD + """
[[deployment]]
tag = "235617"
vendor = "wildlife_computers"
animal = "LH-02"
species = "Caretta caretta"
deploy_on = 2024-10-01T00:00:00Z
"""
    with pytest.raises(TeamError, match="overlap.*235617.*LH-01.*LH-02"):
        load_team(write(tmp_path, text))


def test_missing_study_table_and_bad_toml(tmp_path):
    with pytest.raises(TeamError, match=r"\[study\]"):
        load_team(write(tmp_path, '[[deployment]]\ntag = "1"\n'))
    with pytest.raises(TeamError, match="not valid TOML"):
        load_team(write(tmp_path, "[study\n"))
    with pytest.raises(TeamError, match="redistributable"):
        load_team(write(tmp_path, GOOD.replace('license = "private"', 'license = "private"\nredistributable = "yes"')))


FEEDS = """
[feeds.lotek]
username_env = "LOTEK_USER"
password_env = "LOTEK_PASSWORD"

[feeds.argos]
username_env = "ARGOS_USER"
password_env = "ARGOS_PASSWORD"
program = 1234

[feeds.kineis]
username_env = "KINEIS_USER"
password_env = "KINEIS_PASSWORD"
"""


def test_feeds_are_read(tmp_path):
    team = load_team(write(tmp_path, GOOD + FEEDS))
    assert team.feeds == {
        "wildlife_computers": {"access_key_env": "WC_ACCESS_KEY", "secret_key_env": "WC_SECRET_KEY"},
        "lotek": {"username_env": "LOTEK_USER", "password_env": "LOTEK_PASSWORD"},
        "argos": {"username_env": "ARGOS_USER", "password_env": "ARGOS_PASSWORD", "program": "1234"},
        "kineis": {"username_env": "KINEIS_USER", "password_env": "KINEIS_PASSWORD"},
    }


def test_no_feeds_is_fine(tmp_path):
    text = GOOD[:GOOD.index("[feeds.wildlife_computers]")]
    assert load_team(write(tmp_path, text)).feeds == {}


@pytest.mark.parametrize("change, message", [
    (('secret_key_env = "WC_SECRET_KEY"\n', ''),"[feeds.wildlife_computers]: missing secret_key_env"),
    (('[feeds.kineis]', '[feeds.telonics]'), "[feeds.telonics]: unknown vendor"),
    (('program = 1234', 'program = "12a"'), "[feeds.argos]: program must be a number"),
    (('program = 1234', 'progam = 1234'), "[feeds.argos]: unknown setting progam"),
    (('username_env = "LOTEK_USER"', 'username_env = 7'), "[feeds.lotek]: username_env must be"),
])
def test_feed_validation_errors_are_clear(tmp_path, change, message):
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, (GOOD + FEEDS).replace(*change)))
    assert message in str(exc.value)


def test_a_secret_pasted_in_place_of_a_variable_name_is_rejected_without_echoing_it(tmp_path):
    secret = "s3cr3t/Key+With=Symbols"
    text = GOOD.replace('secret_key_env = "WC_SECRET_KEY"', f'secret_key_env = "{secret}"')
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, text))
    assert "secret_key_env must name an environment variable" in str(exc.value)
    assert secret not in str(exc.value)


def test_secrets_themselves_are_not_allowed_in_the_file(tmp_path):
    text = GOOD.replace('secret_key_env = "WC_SECRET_KEY"', 'secret_key_env = "WC_SECRET_KEY"\nsecret_key = "x"')
    with pytest.raises(TeamError, match="unknown setting secret_key") as exc:
        load_team(write(tmp_path, text))
    assert "'x'" not in str(exc.value)


def test_feeds_must_be_tables(tmp_path):
    text = 'feeds = "lotek"\n' + GOOD[:GOOD.index("[feeds.wildlife_computers]")]
    with pytest.raises(TeamError, match=r"\[feeds\.<vendor>\]"):
        load_team(write(tmp_path, text))


@pytest.mark.parametrize("value", ["wc_secret_key", "Hunter2", "my password", "9LIVES"])
def test_env_settings_must_look_like_variable_names_and_are_never_echoed(tmp_path, value):
    text = GOOD.replace('secret_key_env = "WC_SECRET_KEY"', f'secret_key_env = "{value}"')
    with pytest.raises(TeamError) as exc:
        load_team(write(tmp_path, text))
    assert "secret_key_env must name an environment variable" in str(exc.value) and value not in str(exc.value)
