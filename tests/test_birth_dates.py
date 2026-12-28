"""The shared table of shortened dates, the living rule and the birth types."""

import copy
import json
from pathlib import Path

import pytest

from gramps_webapi.api.access import birth_dates

CASES = json.loads((Path(__file__).parent / "birth_dates.json").read_text("utf-8"))
YEAR = 2026


def as_date(parts):
    modifier, quality, calendar, newyear, values, text = parts
    return {
        "_class": "Date",
        "modifier": modifier,
        "quality": quality,
        "calendar": calendar,
        "newyear": newyear,
        "dateval": values,
        "text": text,
        "sortval": 2448029,
        "_object": object(),
    }


def strip(date):
    return {k: v for k, v in date.items() if k not in ("_object", "sortval")}


@pytest.mark.parametrize("case", CASES["dates"], ids=lambda case: case["case"])
def test_shortened_dates(case):
    stored = as_date(case["stored"])
    before = {**stored, "dateval": list(stored["dateval"])}
    shown = birth_dates.shorten(stored)
    assert strip(shown) == strip(as_date(case["shown"]))
    assert shown["sortval"] == 0 and "_object" not in shown
    # the original stays, and nothing is shared with it
    assert stored == before
    shown["dateval"][0] = 99
    assert stored == before
    again = birth_dates.shorten(birth_dates.shorten(stored))
    assert strip(again) == strip(as_date(case["shown"]))
    assert not birth_dates.has_day(again)
    assert birth_dates.has_day(stored) is (case["stored"] != case["shown"])
    assert birth_dates.loses_the_day(stored, again) is (case["stored"] != case["shown"])
    assert not birth_dates.loses_the_day(stored, copy.copy(stored))


def test_unreadable_dates_are_empty():
    assert birth_dates.shorten(None) is None
    assert birth_dates.shorten("17 May 1990") is None
    assert birth_dates.shorten({"dateval": [17, 5]})["dateval"] == [0, 0, 0, False]
    assert birth_dates.shorten({"dateval": None})["dateval"] == [0, 0, 0, False]


def living_case(case):
    events = {}
    refs = []
    for number, (kind, name, role, ago, modifier, *private) in enumerate(
        case["events"]
    ):
        year = 0 if ago is None else YEAR - ago
        events[f"E{number}"] = {
            "type": {"value": kind, "string": name},
            "private": bool(private and private[0]),
            "date": {
                "calendar": 0,
                "modifier": modifier,
                "dateval": [0, 0, year, False],
            },
        }
        refs.append({"ref": f"E{number}", "role": {"value": role, "string": ""}})
    person = {
        "gramps_id": "I0001",
        "event_ref_list": refs,
        "birth_ref_index": case["birth"],
        "death_ref_index": case["death"],
    }
    return person, events


@pytest.mark.parametrize(
    "case", CASES["living"]["cases"], ids=lambda case: case["case"]
)
def test_living_rule(case):
    person, events = living_case(case)
    known = {key: frozenset(case.get(key, ())) for key in ("approved", "confirmed")}
    known["unproven"] = {
        event: None if ago is None else YEAR - ago
        for event, ago in case.get("unproven", {}).items()
    }
    assert (
        birth_dates.is_living(person, events.get, YEAR, 100, **known) is case["living"]
    )
    # Without the number, only a recorded death ends the protection.
    dead = not case["living"] and any(
        e[0] == 13
        and (f"E{number}" not in known["unproven"] or known["approved"])
        and e[2] == 1
        and (not e[5:] or known["approved"] | known["confirmed"])
        for number, e in enumerate(case["events"])
    )
    assert birth_dates.is_living(person, events.get, YEAR, None, **known) is not dead


def test_unreadable_event_counts_as_living():
    person, events = living_case(CASES["living"]["cases"][2])
    person["event_ref_list"].append({"ref": "gone", "role": {"value": 1}})
    assert birth_dates.is_living(person, events.get, YEAR, 100)


@pytest.mark.parametrize("value,name,expected", CASES["birth_types"])
def test_birth_types(value, name, expected):
    assert birth_dates.is_birth_type({"value": value, "string": name}) is expected


def test_more_birth_types():
    graduation = {"value": 0, "string": "Graduation party"}
    assert birth_dates.is_birth_type(graduation, ("graduation",))
    assert birth_dates.is_birth_type(None)


@pytest.mark.parametrize("stored,shown", CASES["ages"])
def test_ages(stored, shown):
    assert birth_dates.shorten_age(stored) == shown


@pytest.mark.parametrize("case,stored,new,expected", CASES["less_exact"])
def test_less_exact(case, stored, new, expected):
    dates = [as_date([0, 0, 0, 0, [*value, False], ""]) for value in (stored, new)]
    assert birth_dates.is_less_exact(*dates) is expected
    assert birth_dates.is_less_exact(dates[0], None) is bool(stored[0])


@pytest.mark.parametrize("label,number,expected", CASES["parents"])
def test_who_counts_as_a_parent(label, number, expected):
    ref = {"frel": {"value": number, "string": ""}, "mrel": {"value": 6, "string": ""}}
    assert birth_dates.counts_as_parent(ref, mother=False) is expected
    assert not birth_dates.counts_as_parent(ref, mother=True)
    assert birth_dates.counts_as_parent({"mrel": label}, mother=True) is expected
    assert not birth_dates.counts_as_parent({}, mother=True)


@pytest.mark.parametrize("label,number,events,expected", CASES["couples"])
def test_who_counts_as_a_couple(label, number, events, expected):
    stored = {
        str(i): {"type": {"value": kind, "string": ""}} for i, kind in enumerate(events)
    }
    family = {
        "type": {"value": number, "string": ""},
        "event_ref_list": [{"ref": handle} for handle in stored],
    }
    assert birth_dates.is_couple(family, stored.get) is expected
    if events:
        assert not birth_dates.is_couple(family, lambda _: None)


@pytest.mark.parametrize("case,records,expected", CASES["only_spouse"]["cases"])
def test_only_spouse(case, records, expected):
    events, families = {}, []
    for number, record in enumerate(records):
        if record is None:
            families.append(None)
            continue
        kind, other, ends = record
        refs = []
        for place, end in enumerate(ends):
            handle = f"E{number}-{place}"
            refs.append({"ref": handle})
            if end:
                events[handle] = {"type": {"value": end, "string": ""}}
        pair = ["P", other] if number % 2 else [other, "P"]
        families.append(
            {
                "type": {"value": kind, "string": ""},
                "father_handle": pair[0],
                "mother_handle": pair[1],
                "event_ref_list": refs,
            }
        )
    found = birth_dates.only_spouse("P", families, events.get, lambda h: h == "D")
    assert found == expected, case


@pytest.mark.parametrize(
    "case,stored,new,sets", CASES["sets_the_day"], ids=lambda value: str(value)[:30]
)
def test_sets_the_day(case, stored, new, sets):
    def date(value):
        if isinstance(value, str):
            return {"modifier": 6, "text": value, "dateval": [0, 0, 0, False]}
        return value and {"modifier": 0, "dateval": [*value, False], "text": ""}

    assert birth_dates.sets_the_day(date(stored), date(new)) is sets, case
