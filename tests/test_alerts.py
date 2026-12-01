"""Alert episodes from hand-built tracks: each rule's opening, closing and edge cases (pure, no database)."""
from datetime import datetime, timedelta, timezone

import pytest

from animalcentral.alerts import Fix, episodes, haversine_m, move_m
from animalcentral.team import AlertRule, Deployment

UTC = timezone.utc
T0 = datetime(2024, 8, 1, tzinfo=UTC)
H = timedelta(hours=1)
LON, LAT = -75.5, 35.5
DEP = Deployment("235617", "wildlife_computers", "LH-01", "Caretta caretta", T0 - 24 * H, T0 + 29 * 24 * H)
OPEN_DEP = Deployment("235617", "wildlife_computers", "LH-01", "Caretta caretta", T0 - 24 * H, None)
LATER = T0 + 60 * 24 * H  # well after every track and DEP's deploy_off
SILENCE = AlertRule("quiet", "silence", "quiet", "warning", hours=48)
ENTER = AlertRule("wea", "geofence", "wea", "warning", on="enter", area_wkt="POLYGON((0 0,1 0,1 1,0 0))")
EXIT = AlertRule("home", "geofence", "home", "warning", on="exit", area_wkt="POLYGON((0 0,1 0,1 1,0 0))")
STILL = AlertRule("still", "stationary", "still", "critical", radius_m=200, hours=72)


def fix(hours, east_m=0.0, inside=False, flagged=False, n=None):
    lon, lat = move_m(LON, LAT, east_m, 0)
    return Fix(f"f{n if n is not None else hours}", T0 + hours * H, lon, lat, inside=inside, flagged=flagged)


def spans(found):
    """(opened_at, closed_at, close_reason) in hours from T0 (None while open)."""
    def h(ts):
        return None if ts is None else (ts - T0) / H
    return [(h(e.opened_at), h(e.closed_at), e.close_reason) for e in found]


# --- silence -----------------------------------------------------------------------------------------------------

def test_silence_opens_after_hours_without_a_fix_and_closes_at_the_next():
    found = episodes(SILENCE, DEP, [fix(0), fix(10), fix(70), fix(80)], LATER)
    assert spans(found)[0] == (58, 70, "fix received")
    assert found[0].fix.uid == "f10"  # where it was last seen
    assert found[0].details == {"hours": 48, "last_fix": "2024-08-01T10:00:00Z"}


def test_silence_stays_open_at_now():
    found = episodes(SILENCE, OPEN_DEP, [fix(0), fix(10)], T0 + 100 * H)
    assert spans(found) == [(58, None, None)]


def test_silence_is_closed_by_the_end_of_the_deployment():
    found = episodes(SILENCE, DEP, [fix(0), fix(10)], LATER)
    assert spans(found) == [(58, 29 * 24, "deployment ended")]


def test_silence_threshold_is_exclusive():
    # a fix exactly `hours` after the last one arrived in time; so did now == last + hours
    assert episodes(SILENCE, OPEN_DEP, [fix(0), fix(48)], T0 + 48 * H) == []
    assert spans(episodes(SILENCE, OPEN_DEP, [fix(0), fix(48)], T0 + 96 * H + timedelta(seconds=1))) == [
        (96, None, None)]


def test_silence_with_no_fix_counts_from_the_deployment():
    found = episodes(SILENCE, OPEN_DEP, [], T0 + 30 * H)
    assert spans(found) == [(24, None, None)] and found[0].fix is None
    assert episodes(SILENCE, OPEN_DEP, [], T0 + 23 * H) == []  # not yet


def test_silence_with_a_single_fix():
    assert spans(episodes(SILENCE, OPEN_DEP, [fix(5)], T0 + 54 * H)) == [(53, None, None)]


def test_silence_counts_flagged_fixes_and_ignores_fixes_outside_the_deployment():
    # a class B fix (QC-flagged) is a poor position but proof the tag transmits: it ends a silence
    track = [fix(0), fix(30, flagged=True), fix(40 * 24, n="after")]  # the last is after deploy_off
    assert spans(episodes(SILENCE, DEP, track, LATER)) == [(78, 29 * 24, "deployment ended")]
    early = Fix("early", T0 - 30 * H, LON, LAT)  # before deploy_on: the tag on the bench, not the animal
    assert spans(episodes(SILENCE, DEP, [early], T0 + 30 * H)) == [(24, None, None)]


def test_silence_ignores_fixes_after_now():
    # evaluated as of an earlier time: the later fix has not arrived yet
    assert spans(episodes(SILENCE, OPEN_DEP, [fix(0), fix(100)], T0 + 60 * H)) == [(48, None, None)]


def test_a_deployment_that_ends_before_the_threshold_is_not_silent():
    dep = Deployment("1", "lotek", "A", "Pandion haliaetus", T0 - H, T0 + 40 * H)
    assert episodes(SILENCE, dep, [fix(0)], LATER) == []


# --- geofence ----------------------------------------------------------------------------------------------------

def test_geofence_enter_opens_at_the_first_fix_inside_and_closes_at_the_first_outside():
    track = [fix(0), fix(1, inside=True), fix(2, inside=True), fix(3), fix(4), fix(5, inside=True)]
    found = episodes(ENTER, OPEN_DEP, track, LATER)
    assert spans(found) == [(1, 3, "left the area"), (5, None, None)]
    assert [e.fix.uid for e in found] == ["f1", "f5"]


def test_geofence_enter_opens_at_the_first_fix_ever_if_it_is_inside():
    assert spans(episodes(ENTER, OPEN_DEP, [fix(0, inside=True), fix(1)], LATER)) == [(0, 1, "left the area")]


def test_geofence_exit_is_the_mirror_image():
    track = [fix(0, inside=True), fix(1), fix(2), fix(3, inside=True)]
    assert spans(episodes(EXIT, OPEN_DEP, track, LATER)) == [(1, 3, "back in the area")]
    assert spans(episodes(EXIT, OPEN_DEP, [fix(0)], LATER)) == [(0, None, None)]


def test_geofence_ignores_flagged_fixes_and_closes_at_the_end_of_the_deployment():
    track = [fix(0), fix(1, inside=True), fix(2, flagged=True), fix(3, inside=True)]
    assert spans(episodes(ENTER, DEP, track, LATER)) == [(1, 29 * 24, "deployment ended")]


def test_geofence_without_fixes_has_no_episode():
    assert episodes(ENTER, OPEN_DEP, [], LATER) == [] and episodes(EXIT, OPEN_DEP, [], LATER) == []


# --- stationary --------------------------------------------------------------------------------------------------

def test_stationary_opens_at_the_first_fix_of_a_still_run_and_closes_when_it_moves():
    track = [fix(-5, -5000), fix(0), fix(24, 80), fix(50, -60), fix(72, 150), fix(80, 900), fix(90, 5000)]
    found = episodes(STILL, OPEN_DEP, track, LATER)
    assert spans(found) == [(0, 80, "moved more than 200 m")]
    assert found[0].fix.uid == "f0"
    assert found[0].details == {"radius_m": 200, "hours": 72, "fixes": 4, "confirmed_at": "2024-08-04T00:00:00Z"}


def test_stationary_stays_open_at_now_and_counts_exactly_hours():
    track = [fix(0), fix(30, 20), fix(72, -20)]  # exactly 72 hours: at least `hours`
    assert spans(episodes(STILL, OPEN_DEP, track, T0 + 100 * H)) == [(0, None, None)]
    assert episodes(STILL, OPEN_DEP, track[:2] + [fix(71.9, -20)], LATER) == []


def test_stationary_needs_three_fixes():
    assert episodes(STILL, OPEN_DEP, [fix(0), fix(100, 10)], LATER) == []
    assert episodes(STILL, OPEN_DEP, [fix(0)], LATER) == [] and episodes(STILL, OPEN_DEP, [], LATER) == []


def test_stationary_measures_from_the_episode_s_first_fix():
    # each step is under 200 m, but the drift from the first fix is not: a slow swimmer is not stationary
    track = [fix(h, 150 * i) for i, h in enumerate(range(0, 120, 12))]
    assert episodes(STILL, OPEN_DEP, track, LATER) == []


def test_stationary_ignores_flagged_fixes():
    # the flagged fix 5 km off (Argos class Z) neither breaks the run nor counts towards it
    track = [fix(0), fix(30, 20), fix(40, 5000, flagged=True), fix(72, -20), fix(73, 3000, flagged=True)]
    assert spans(episodes(STILL, OPEN_DEP, track, LATER)) == [(0, None, None)]
    assert episodes(STILL, OPEN_DEP, [fix(0), fix(30, 20, flagged=True), fix(72, -20)], LATER) == []


def test_stationary_closed_by_the_end_of_the_deployment():
    assert spans(episodes(STILL, DEP, [fix(0), fix(30, 20), fix(72, -20)], LATER)) == [
        (0, 29 * 24, "deployment ended")]


def test_rules_apply_only_to_their_animals():
    rule = AlertRule("quiet", "silence", "quiet", "warning", animals=("LH-02",), hours=48)
    assert episodes(rule, OPEN_DEP, [], LATER) == []


def test_episodes_are_deterministic_whatever_the_fix_order():
    track = [fix(0), fix(10), fix(70), fix(80), fix(200)]
    assert episodes(SILENCE, DEP, track, LATER) == episodes(SILENCE, DEP, track[::-1], LATER)


def test_haversine_is_geodesic_on_the_sphere():
    assert haversine_m((LON, LAT), move_m(LON, LAT, 200, 0)) == pytest.approx(200, abs=0.01)
    assert haversine_m((0, 0), (1, 0)) == pytest.approx(111_195, rel=1e-4)


# --- battery -----------------------------------------------------------------------------------------------------

LOW = AlertRule("low", "battery", "low", "warning", below_v=3.4, readings=3)


def reading(hours, volts, flagged=False):
    return Fix(f"v{hours}", T0 + hours * H, LON, LAT, flagged=flagged, volts=volts)


def test_battery_opens_at_the_first_of_three_low_readings_and_closes_at_the_first_of_three_good():
    volts = [3.52, 3.38, 3.36, 3.35, 3.33, 3.45, 3.47, 3.46, 3.48]
    found = episodes(LOW, OPEN_DEP, [reading(h, v) for h, v in enumerate(volts)], LATER)
    assert spans(found) == [(1, 5, "battery back above 3.4 V")]
    assert found[0].details == {"below_v": 3.4, "readings": 3, "volts": 3.38, "last_volts": 3.33}


def test_battery_needs_low_readings_in_a_row():
    volts = [3.38, 3.36, 3.45, 3.38, 3.37, 3.5]  # never three low in a row
    assert episodes(LOW, OPEN_DEP, [reading(h, v) for h, v in enumerate(volts)], LATER) == []


def test_battery_stays_open_through_a_single_good_reading_and_at_now():
    volts = [3.3, 3.3, 3.3, 3.5, 3.3, 3.29]
    found = episodes(LOW, OPEN_DEP, [reading(h, v) for h, v in enumerate(volts)], LATER)
    assert spans(found) == [(0, None, None)] and found[0].details["last_volts"] == 3.29


def test_battery_counts_flagged_fixes_skips_fixes_without_a_voltage_and_ends_with_the_deployment():
    fixes = [reading(0, 3.3, flagged=True), reading(1, None), reading(2, 3.3), fix(3), reading(4, 3.2, flagged=True)]
    assert spans(episodes(LOW, DEP, fixes, LATER)) == [(0, 29 * 24, "deployment ended")]


def test_battery_threshold_is_exclusive_and_one_reading_can_be_enough():
    one = AlertRule("low", "battery", "low", "warning", below_v=3.4, readings=1)
    assert episodes(one, OPEN_DEP, [reading(0, 3.4)], LATER) == []
    assert spans(episodes(one, OPEN_DEP, [reading(0, 3.39)], LATER)) == [(0, None, None)]


def test_tags_without_voltages_never_open_a_battery_alert():
    assert episodes(LOW, OPEN_DEP, [fix(h) for h in range(10)], LATER) == []
