"""``core.schedules`` time math (weekly, once, date ranges, DST in America/Chicago), wording, actions
and the admin form parser."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from automation_server.core.model import Control, ControlKind, Option
from automation_server.core.schedules import (
    Schedule,
    action_label,
    actions_for,
    describe_when,
    latest_occurrence,
    next_occurrence,
    parse_action_key,
    site_zone,
    zone_name,
)
from automation_server.web.pages.admin.schedules import parse_form

CHI = ZoneInfo("America/Chicago")


def weekly(days: set[int], at: time, **kw: object) -> Schedule:
    return Schedule(1, "S", True, "room.lights", "full", "weekly", at, days=frozenset(days), **kw)  # type: ignore[arg-type]


def once(day: date, at: time) -> Schedule:
    return Schedule(1, "S", True, "room.lights", "full", "once", at, on_date=day)


def chi(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=CHI)


def test_weekly_next_and_latest() -> None:
    sunday_830 = weekly({6}, time(8, 30))
    # Mon 21 Dec 2026 → next Sunday 27 Dec
    assert next_occurrence(sunday_830, chi(2026, 12, 21, 12), CHI) == chi(2026, 12, 27, 8, 30)
    assert latest_occurrence(sunday_830, chi(2026, 12, 21, 12), CHI) == chi(2026, 12, 20, 8, 30)
    # exactly at the time: latest includes it, next is a week later
    at = chi(2026, 12, 27, 8, 30)
    assert latest_occurrence(sunday_830, at, CHI) == at
    assert next_occurrence(sunday_830, at, CHI) == chi(2027, 1, 3, 8, 30)


def test_weekly_date_range_is_inclusive() -> None:
    tree = weekly(set(range(7)), time(17, 0), start_date=date(2026, 12, 1), end_date=date(2027, 1, 6))
    assert next_occurrence(tree, chi(2026, 11, 15), CHI) == chi(2026, 12, 1, 17)
    assert next_occurrence(tree, chi(2027, 1, 6, 12), CHI) == chi(2027, 1, 6, 17)
    assert next_occurrence(tree, chi(2027, 1, 6, 18), CHI) is None
    assert latest_occurrence(tree, chi(2026, 11, 30, 23), CHI) is None


def test_once() -> None:
    eve = once(date(2026, 12, 24), time(17, 0))
    assert next_occurrence(eve, chi(2026, 12, 21), CHI) == chi(2026, 12, 24, 17)
    assert next_occurrence(eve, chi(2026, 12, 24, 17), CHI) is None
    assert latest_occurrence(eve, chi(2026, 12, 24, 16, 59), CHI) is None
    assert latest_occurrence(eve, chi(2026, 12, 25), CHI) == chi(2026, 12, 24, 17)


def test_wall_time_survives_dst() -> None:
    nine = weekly({6}, time(9, 0))
    before = next_occurrence(nine, chi(2027, 3, 1), CHI)  # Sun 7 Mar, CST
    after = next_occurrence(nine, before, CHI)  # Sun 14 Mar, CDT
    assert before is not None and after is not None
    assert before.astimezone(CHI).hour == after.astimezone(CHI).hour == 9
    assert (after - before).total_seconds() == 7 * 86400 - 3600


def test_nonexistent_spring_forward_time_moves_forward() -> None:
    odd = once(date(2027, 3, 14), time(2, 30))  # 02:30 does not exist that night
    at = next_occurrence(odd, chi(2027, 3, 13), CHI)
    assert at is not None and at.astimezone(CHI).strftime("%H:%M") == "03:30"


def test_ambiguous_fall_back_time_runs_once_at_the_first() -> None:
    odd = weekly({6}, time(1, 30))  # Sun 7 Nov 2027: 01:30 happens twice
    first = next_occurrence(odd, chi(2027, 11, 6), CHI)
    assert first == datetime(2027, 11, 7, 6, 30, tzinfo=UTC)  # 01:30 CDT
    assert next_occurrence(odd, first, CHI) == chi(2027, 11, 14, 1, 30)  # not again an hour later


def test_describe_when() -> None:
    assert describe_when(weekly({6}, time(8, 30))) == "Sun 08:30"
    assert describe_when(weekly(set(range(7)), time(17, 0))) == "Every day 17:00"
    assert describe_when(weekly({0, 1, 2, 3, 4}, time(7, 0))) == "Weekdays 07:00"
    ranged = weekly({0, 2}, time(18, 0), start_date=date(2026, 12, 1), end_date=date(2027, 1, 6))
    assert describe_when(ranged) == "Mon, Wed 18:00 · Dec 01 2026 – Jan 06 2027"
    until = weekly({6}, time(9, 0), end_date=date(2027, 1, 6))
    assert describe_when(until) == "Sun 09:00 · until Jan 06 2027"
    assert describe_when(once(date(2026, 12, 24), time(17, 0))) == "Thu 24 Dec 2026 17:00"


def test_actions() -> None:
    lights = Control(
        id="room.lights",
        kind=ControlKind.SCENE_GROUP,
        label="Lights",
        options=(Option(key="full", label="Full"), Option(key="off", label="Off")),
    )
    mute = Control(id="room.mute", kind=ControlKind.MUTE, label="Speakers")
    level = Control(id="room.volume", kind=ControlKind.LEVEL, label="Volume")
    actions = actions_for([lights, level, mute])
    assert [a.label for a in actions] == ["Lights: Full", "Lights: Off", "Speakers: Mute", "Speakers: Unmute"]
    assert [a.key for a in actions] == [
        "room.lights=full",
        "room.lights=off",
        "room.mute=mute:on",
        "room.mute=mute:off",
    ]
    assert parse_action_key("room.mute=mute:on") == ("room.mute", True)
    assert parse_action_key("room.lights=full") == ("room.lights", "full")
    assert parse_action_key("nonsense") is None
    controls = {c.id: c for c in (lights, mute, level)}
    assert action_label(controls, "room.lights", "full") == "Lights: Full"
    assert action_label(controls, "room.lights", "gone") is None
    assert action_label(controls, "room.volume", "x") is None
    assert action_label(controls, "missing", "x") is None


def test_site_zone_reads_tz(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "America/Chicago")
    assert zone_name(site_zone()) == "America/Chicago"
    monkeypatch.setenv("TZ", "Not/AZone")
    assert site_zone() is not None  # falls back, never raises


# --------------------------------------------------------------------------- form
LIGHTS = actions_for(
    [
        Control(
            id="room.lights",
            kind=ControlKind.SCENE_GROUP,
            label="Lights",
            options=(Option(key="full", label="Full"),),
        )
    ]
)
NOW = chi(2026, 12, 21, 10)


def test_form_weekly_ok() -> None:
    form = {
        "name": " Sunday ",
        "action": "room.lights=full",
        "repeat": "weekly",
        "at_time": "08:30",
        "days": ["6"],
        "end_date": "2027-01-06",
        "enabled": "on",
    }
    fields, _, errors = parse_form(form, LIGHTS, now=NOW, zone=CHI)
    assert errors == {} and fields is not None
    assert (fields.name, fields.value, fields.days, fields.at_time) == ("Sunday", "full", {6}, time(8, 30))
    assert fields.end_date == date(2027, 1, 6) and fields.on_date is None and fields.enabled


def test_form_errors() -> None:
    _, _, errors = parse_form({"repeat": "weekly", "action": "room.lights=gone"}, LIGHTS, now=NOW, zone=CHI)
    assert set(errors) == {"name", "action", "at_time", "days"}
    past = {
        "name": "x",
        "action": "room.lights=full",
        "repeat": "once",
        "on_date": "2026-12-20",
        "at_time": "09:00",
    }
    assert "on_date" in parse_form(past, LIGHTS, now=NOW, zone=CHI)[2]
    backwards = {
        "name": "x",
        "action": "room.lights=full",
        "repeat": "weekly",
        "days": ["1"],
        "at_time": "09:00",
        "start_date": "2027-01-06",
        "end_date": "2026-12-01",
    }
    assert "end_date" in parse_form(backwards, LIGHTS, now=NOW, zone=CHI)[2]


def test_form_once_ignores_weekly_fields() -> None:
    form = {
        "name": "Eve",
        "action": "room.lights=full",
        "repeat": "once",
        "on_date": "2026-12-24",
        "at_time": "17:00",
        "days": ["1"],
    }
    fields, _, errors = parse_form(form, LIGHTS, now=NOW, zone=CHI)
    assert not errors and fields is not None
    assert fields.on_date == date(2026, 12, 24) and fields.days == frozenset() and not fields.enabled
