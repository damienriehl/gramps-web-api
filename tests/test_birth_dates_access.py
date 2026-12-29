"""Who sees the day of a birth, and what keeps it in the tree."""

from __future__ import annotations

import copy
import json
import os
import re
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.lib import ChildRef, Date, Event, EventRef, EventType, Family, Person

from gramps_webapi.api import birth_date_access
from gramps_webapi.api.access import AccessPolicy, RestrictedDb
from gramps_webapi.api.access.birth_date_gate import (
    BirthDateGate,
    BirthDateReader,
    KnownDeaths,
    TypedBirths,
)
from gramps_webapi.auth import modify_user
from gramps_webapi.auth.const import PERMISSIONS, ROLE_EDITOR, ROLE_MEMBER

from . import typed_days
from .birth_date_tree import MONTH, YEAR, open_site

DAY = 23
FULL = [DAY, MONTH, YEAR, False]
SHORT = [0, MONTH, YEAR, False]
FULL_VIEW = ("owner", "editor")
RELATIVES = ("contributor", "member", "claims", "self", "mother")


@pytest.fixture(name="site")
def fixture_site(tmp_path_factory):
    folder = tmp_path_factory.mktemp("access")
    return open_site(f"birthdays_{folder.name}", DAY, folder)


@pytest.fixture(scope="module", name="shared")
def fixture_shared(tmp_path_factory):
    """A site for tests that change nothing."""
    return open_site("birthdays_shared", DAY, tmp_path_factory.mktemp("shared"))


def day_of(site, user, event="e-child"):
    """The day that this account gets for an event, 0 if none."""
    answer = site.get(user, f"/api/events/{event}")
    assert answer.status_code == 200, answer.get_data(as_text=True)
    return answer.get_json()["date"]["dateval"][0]


def days(site, user, *events):
    return {event: day_of(site, user, event) for event in events}


# who


def test_who_sees_the_day(shared):
    shared.list_readers()
    for user in FULL_VIEW:
        assert set(days(shared, user, *shared.tree.hidden_events[:4]).values()) == {DAY}
    for user in ("contributor", "member", "claims", "guest"):
        # a visitor does not even get an event that belongs to nobody
        events = [
            event
            for event in shared.tree.hidden_events
            if (user, event) != ("guest", "e-orphan")
        ]
        assert set(days(shared, user, *events).values()) == {0}
    # one's own birth and nobody else's
    seen = days(shared, "self", *shared.tree.hidden_events)
    assert {event for event, day in seen.items() if day} == {"e-child"}
    # one's own and those of the children, also of twins who share the event
    seen = days(shared, "mother", *shared.tree.hidden_events)
    assert {event for event, day in seen.items() if day} == {
        "e-child",
        "e-twins",
        "e-mother",
    }
    # the dead, and those born too long ago
    for user in ("guest", *RELATIVES):
        assert days(shared, user, "e-dead", "e-old", "e-death", "e-wedding") == {
            "e-dead": 11,
            "e-old": 13,
            "e-death": 9,
            "e-wedding": 21,
        }


def test_what_a_short_date_looks_like(shared):
    event = shared.get("member", "/api/events/e-twins?profile=all").get_json()
    assert event["date"]["dateval"] == SHORT
    assert event["date"]["text"] == ""
    assert event["date"]["sortval"] == Date(YEAR, MONTH, 0).sortval
    assert event["profile"]["date"] == "1987-05"
    ranged = shared.get("member", "/api/events/e-range").get_json()["date"]
    assert (ranged["dateval"], ranged["modifier"]) == (SHORT, Date.MOD_NONE)
    words = shared.get("member", "/api/events/e-words").get_json()["date"]
    assert (words["dateval"], words["text"]) == ([0, 0, YEAR, False], "")
    person = shared.get("member", "/api/people/p-child?profile=all").get_json()
    assert person["primary_name"]["date"]["dateval"] == SHORT
    assert person["event_ref_list"][1]["attribute_list"][0]["value"] == "22"
    assert person["profile"]["birth"]["date"] == "1987-05"
    # the people around them stay as they are
    full = shared.get("owner", "/api/people/p-child").get_json()
    for key in set(full) - {"primary_name", "alternate_names", "event_ref_list"}:
        assert person[key] == full[key], key


@pytest.mark.parametrize(
    "setting,day",
    [("full", DAY), ("month", 0), ("", 0), ("Full", 0), (None, 0), ("off", 0)],
)
def test_only_the_exact_word_switches_it_off(shared, setting, day):
    with patch.dict(shared.app.config, {"LIVING_BIRTH_DATES": setting}):
        assert day_of(shared, "member") == day


def test_without_the_number_only_a_death_shows_the_day(shared):
    for value in (None, "", "a hundred", True, 0, -5):
        with patch.dict(shared.app.config, {"LIVING_YEARS": value}):
            assert days(shared, "member", "e-old", "e-dead") == {
                "e-old": 0,
                "e-dead": 11,
            }


def test_more_birth_types(shared):
    assert day_of(shared, "member", "e-school") == 3
    with patch.dict(shared.app.config, {"LIVING_BIRTH_TYPES": "party, graduation"}):
        # a standard type is never one of the custom names
        assert day_of(shared, "member", "e-school") == 3
        assert day_of(shared, "member", "e-naming") == 0


# confirmed relatives


def test_nobody_is_confirmed_without_a_fresh_list(shared):
    shared.list_readers()
    assert day_of(shared, "self") == DAY
    now = time.time()
    for written_at in (now - 301, now + 3600, "now", None):
        if written_at is not None:
            shared.list_readers(written_at=written_at)
        else:
            os.remove(shared.readers_path)
        assert day_of(shared, "self") == 0
        assert day_of(shared, "mother") == 0
    for content in ("", "{", "[]", '{"version": 1}', '{"version": 2, "readers": []}'):
        with open(shared.readers_path, "w", encoding="utf-8") as file:
            file.write(content)
        assert day_of(shared, "self") == 0
    shared.list_readers()
    assert day_of(shared, "self") == DAY


def test_the_list_has_to_name_the_same_person(shared):
    shared.list_readers(self={"person": "p-cousin"})
    assert day_of(shared, "self") == 0
    assert day_of(shared, "self", "e-cousin") == 0
    for broken in ({"families": "x"}, {"children": []}, {"children": {"f": 3}}):
        shared.list_readers(self=broken)
        assert day_of(shared, "self") == 0
    shared.list_readers()


def test_a_link_that_the_parent_added_does_not_count(shared):
    shared.list_readers(mother={"children": {"f-home": ["p-child"]}})
    assert days(shared, "mother", "e-child", "e-twins", "e-mother") == {
        "e-child": 0,
        "e-twins": DAY,
        "e-mother": DAY,
    }
    shared.list_readers(mother={"families": ["f-home"]})
    assert days(shared, "mother", "e-child", "e-twins", "e-mother") == {
        "e-child": 0,
        "e-twins": 0,
        "e-mother": DAY,
    }
    shared.list_readers()
    assert day_of(shared, "mother") == DAY


def _next_list(site, **changes):
    """Let the companion write again, in a later second than the last change."""
    time.sleep(1.05)
    site.list_readers(**changes)


def _add_child(site, family_handle, child_handle, user):
    """Link a child as the server does it for this account."""
    from gramps_webapi.dbmanager import WebDbManager

    with site.app.app_context():
        state = WebDbManager(dirname=site.tree_id).get_db(
            readonly=False, user_id=site.user_ids[user]
        )
        db = state.db
        with DbTxn("link", db) as trans:
            family = db.get_family_from_handle(family_handle)
            ref = ChildRef()
            ref.set_reference_handle(child_handle)
            family.add_child_ref(ref)
            db.commit_family(family, trans)
            child = db.get_person_from_handle(child_handle)
            child.add_parent_family_handle(family_handle)
            db.commit_person(child, trans)
        db.close()


def test_a_new_link_waits_for_the_next_list(site):
    """The companion may not have written yet that the parent added it."""
    site.list_readers()
    assert day_of(site, "mother", "e-cousin") == 0
    time.sleep(0.05)
    _add_child(site, "f-home", "p-cousin", "owner")
    assert day_of(site, "mother", "e-cousin") == 0
    # The next list says that nothing of it was the parent's own doing.
    _next_list(site)
    assert day_of(site, "mother", "e-cousin") == DAY


def test_a_link_written_by_the_account_itself_never_counts(site):
    """An account that could write once may have made itself a parent."""
    _add_child(site, "f-home", "p-cousin", "mother")
    _next_list(site)
    assert days(site, "mother", "e-cousin", "e-child", "e-mother") == {
        "e-cousin": 0,
        "e-child": 0,
        "e-mother": DAY,
    }


def test_all_three_records_have_to_agree(site):
    with site.database() as db, DbTxn("half a link", db) as trans:
        family = Family()
        family.set_handle("f-claimed")
        family.set_mother_handle("p-mother")
        ref = ChildRef()
        ref.set_reference_handle("p-cousin")
        family.add_child_ref(ref)
        db.add_family(family, trans)
        mother = db.get_person_from_handle("p-mother")
        mother.add_family_handle("f-claimed")
        db.commit_person(mother, trans)
    _next_list(site)
    assert day_of(site, "mother", "e-cousin") == 0
    assert day_of(site, "mother", "e-child") == DAY


def test_a_new_person_link_ends_the_view(site):
    assert day_of(site, "self") == DAY
    with site.app.app_context():
        modify_user(name="self", person_handle="p-cousin")
    # before the companion's next list
    assert days(site, "self", "e-child", "e-cousin") == {"e-child": 0, "e-cousin": 0}


def test_a_role_change_changes_the_view(site):
    assert day_of(site, "member") == 0
    with site.app.app_context():
        modify_user(name="member", role=ROLE_EDITOR)
    site.login("member")
    assert day_of(site, "member") == DAY
    with site.app.app_context():
        modify_user(name="member", role=ROLE_MEMBER)
    site.login("member")
    assert day_of(site, "member") == 0


# living and dead


def _record_death(site, private, person="p-child", handle="e-new-death"):
    with site.database() as db, DbTxn("death", db) as trans:
        event = Event()
        event.set_handle(handle)
        event.set_type(EventType.DEATH)
        event.set_privacy(private)
        db.add_event(event, trans)
        record = db.get_person_from_handle(person)
        before = copy.deepcopy(record)
        ref = EventRef()
        ref.set_reference_handle(handle)
        record.set_death_ref(ref)
        db.commit_person(record, trans)
    return before


def test_the_life_of_a_death_that_one_relative_entered(site):
    """It opens the day only after somebody else has confirmed it, and closes with an undo."""
    everybody = ("member", "claims", "contributor", "self", "mother", "owner")

    def seen():
        return {user: day_of(site, user) for user in everybody}

    closed = dict.fromkeys(everybody, 0) | dict.fromkeys(
        ("self", "mother", "owner"), DAY
    )
    assert seen() == closed
    before = _record_death(site, private=True)
    assert seen() == closed
    # the whole list says the same as single lookups
    assert site.get("member", "/api/events/?keys=handle,date").status_code == 200
    assert seen() == closed
    # somebody else's confirmation is not this one's
    site.list_readers(deaths={"events": ["e-other"], "people": []})
    assert seen() == closed
    # confirmed, but the record has to stay private for another reason
    _next_list(site, deaths={"events": ["e-new-death"], "people": []})
    assert seen() == dict.fromkeys(everybody, DAY)
    # the list is gone: nobody can tell, so the day closes, and nobody gets an error
    site.list_readers(written_at=time.time() - 301)
    assert seen() == closed | {"self": 0, "mother": 0}
    # shown to everybody, so the event itself does not say any more who vouches for it
    site.list_readers()
    with site.database() as db, DbTxn("confirm", db) as trans:
        event = db.get_event_from_handle("e-new-death")
        event.set_privacy(False)
        db.commit_event(event, trans)
    assert seen() == closed, "before the next list"
    _next_list(site)
    assert seen() == dict.fromkeys(everybody, DAY)
    site.list_readers(unproven={"events": {"e-new-death": None}})
    assert seen() == closed
    assert site.get("member", "/api/events/?keys=handle,date").status_code == 200
    assert seen() == closed
    dead = site.get("member", "/api/people/p-child?profile=all").get_json()
    assert dead["death_ref_index"] >= 0 and dead["profile"]["death"], "shown as dead"
    with site.database() as db, DbTxn("undo", db) as trans:
        db.commit_person(before, trans)
        db.remove_event("e-new-death", trans)
    _next_list(site)
    assert seen() == closed


def test_a_list_that_can_not_tell_what_is_proven_opens_nothing(site):
    """Then the death of anybody may be the word of an account that nobody knows."""
    old = {"e-dead": 11, "e-old": 13}
    closed = {"e-dead": 0, "e-old": 0}
    assert days(site, "member", *old) == old
    whole = {"events": {}, "families": [], "children": {}}
    for broken in (
        False,
        {"events": None},
        {"events": ["e-dead"]},
        {"events": {"e-dead": "1931"}},
    ):
        site.list_readers(unproven=broken)
        assert days(site, "member", *old) == closed, broken
        assert days(site, "self", "e-child") == {"e-child": DAY if broken else 0}
        # also when the list of all people is made at once
        assert site.get("member", "/api/events/?keys=handle,date").status_code == 200
        assert days(site, "member", *old) == closed, broken
        assert days(site, "owner", *old) == old
    for broken in ({"families": None}, {"children": []}, {"children": {"f": "x"}}):
        site.list_readers(unproven={**whole, **broken})
        assert day_of(site, "self") == 0
        assert day_of(site, "mother", "e-mother") == 0
    site.list_readers(written_at=time.time() - 301)
    assert days(site, "member", *old) == closed
    os.remove(site.readers_path)
    assert days(site, "member", *old) == closed
    # a site without a companion has no such entries
    with patch.dict(site.app.config, {"BIRTH_READERS_PATH": ""}):
        assert days(site, "member", *old) == old


def _set_birth_year(site, handle, year):
    with site.database() as db, DbTxn("another year", db) as trans:
        event = db.get_event_from_handle(handle)
        date = Date()
        date.set(value=(DAY, MONTH, year, False))
        event.set_date_object(date)
        db.commit_event(event, trans)


def test_an_older_birth_year_needs_proof(site):
    _set_birth_year(site, "e-cousin", 1890)
    assert day_of(site, "member", "e-cousin") == 0, "before the next list"
    time.sleep(1.05)
    for year, day in ((None, 0), (YEAR, 0), (1885, DAY)):
        site.list_readers(unproven={"events": {"e-cousin": year}})
        assert day_of(site, "member", "e-cousin") == day
    site.list_readers()
    assert day_of(site, "member", "e-cousin") == DAY


def test_a_change_of_anything_else_leaves_the_dead_alone(site):
    """Only the events that changed after the list are in doubt."""
    _set_birth_year(site, "e-cousin", 1990)
    assert days(site, "member", "e-dead", "e-old") == {"e-dead": 11, "e-old": 13}
    _set_birth_year(site, "e-old", 1881)
    assert days(site, "member", "e-dead", "e-old") == {"e-dead": 11, "e-old": 0}


def test_a_new_death_opens_nothing_before_the_history_has_it(site):
    """The record is there first. The history and the time of the tree follow."""
    _next_list(site)
    assert day_of(site, "member") == 0
    with (
        patch(
            "gramps_webapi.api.birth_date_access._last_change",
            return_value=time.time() - 100,
        ),
        patch(
            "gramps_webapi.undodb.DbUndoSQLWeb.get_object_changes_state",
            return_value=(None, 0),
        ),
    ):
        _record_death(site, private=False)
        assert day_of(site, "member") == 0
        assert site.get("member", "/api/events/?keys=handle").status_code == 200
        assert day_of(site, "member") == 0
        _add_child(site, "f-home", "p-cousin", "owner")
        assert day_of(site, "mother", "e-cousin") == 0


def test_links_that_nobody_vouches_for_count_for_nobody(site):
    site.list_readers(unproven={"children": {"f-home": ["p-child"]}})
    seen = days(site, "mother", "e-child", "e-twins", "e-mother")
    assert seen == {"e-child": 0, "e-twins": DAY, "e-mother": DAY}
    site.list_readers(unproven={"families": ["f-home"]})
    seen = days(site, "mother", "e-child", "e-twins", "e-mother")
    assert seen == {"e-child": 0, "e-twins": 0, "e-mother": DAY}
    # Such a family of other people may be gone. That says nothing about this reader's.
    site.list_readers(
        unproven={"families": ["f-gone"], "children": {"f-gone-too": ["p-x"]}}
    )
    assert day_of(site, "mother") == DAY


def _write_day(site, day, message, year=YEAR, handle="e-cousin", **parts):
    """Let the server write a birth date, as it does for the companion's suggestion."""
    with site.database() as db, DbTxn(message, db) as trans:
        event = db.get_event_from_handle(handle)
        date = Date()
        date.set(value=(day, MONTH, year, False), **parts)
        event.set_date_object(date)
        db.commit_event(event, trans)


def _typed(event="e-cousin", person="p-cousin", changes=("ft-apply-1",)):
    return {"claims": {event: {"person": person, "changes": list(changes)}}}


def test_whoever_typed_a_day_sees_it_until_somebody_changes_it(site):
    """Nobody has confirmed who the author is. The companion's list alone opens nothing."""
    others = ("member", "self", "mother", "guest", "contributor")
    _next_list(site, typed=_typed())
    assert day_of(site, "claims", "e-cousin") == 0, "not in the history"
    _write_day(site, 4, "ft-apply-1")
    assert day_of(site, "claims", "e-cousin") == 4
    assert all(day_of(site, user, "e-cousin") == 0 for user in others)
    # the day alone, not the person, and no other event
    assert days(site, "claims", "e-child", "e-twins") == {"e-child": 0, "e-twins": 0}
    listed = site.get("claims", "/api/events/?keys=handle,date").get_json()
    seen = {e["handle"]: e["date"]["dateval"][0] for e in listed if e["date"]}
    assert seen["e-cousin"] == 4 and seen["e-child"] == 0
    # a change of anything but the date is no correction
    with site.database() as db, DbTxn("a place", db) as trans:
        event = db.get_event_from_handle("e-cousin")
        event.set_description("at home")
        db.commit_event(event, trans)
    assert day_of(site, "claims", "e-cousin") == 4
    # somebody corrects it, and nobody waits for the next list
    _write_day(site, 9, "a correction")
    assert day_of(site, "claims", "e-cousin") == 0
    # somebody else makes the author's day true again
    _write_day(site, 4, "back again")
    assert day_of(site, "claims", "e-cousin") == 0
    _next_list(site, typed=_typed())
    assert day_of(site, "claims", "e-cousin") == 0
    # and the author once more
    _write_day(site, 5, "ft-apply-2")
    assert day_of(site, "claims", "e-cousin") == 0
    site.list_readers(typed=_typed(changes=("ft-apply-1", "ft-apply-2")))
    assert day_of(site, "claims", "e-cousin") == 5


def test_a_typed_day_opens_nothing_that_stood_there_before(site):
    """The day that stood there, with another year or another certainty, or as words."""
    day = site.tree.day
    for number, parts in enumerate(
        (
            {"year": YEAR},
            {"year": YEAR + 9},
            {"modifier": Date.MOD_ABOUT},
            {"text": f"the {day}th of May"},
        )
    ):
        _write_day(site, day, f"ft-apply-{number}", handle="e-child", **parts)
        site.list_readers(
            typed=_typed("e-child", "p-child", [f"ft-apply-{n}" for n in range(9)])
        )
        assert day_of(site, "claims") == 0, parts
        assert day_of(site, "owner") == day


def test_a_typed_day_needs_the_same_person_and_a_fresh_list(site):
    _write_day(site, 4, "ft-apply-1")
    site.list_readers(typed=_typed())
    assert day_of(site, "claims", "e-cousin") == 4
    for typed in (
        _typed(person="p-child"),
        _typed(changes=("ft-apply-9",)),
        _typed(changes=()),
        {"claims": []},
        {"claims": {"e-cousin": None}},
        {"member": {}},
    ):
        site.list_readers(typed=typed)
        assert day_of(site, "claims", "e-cousin") == 0, typed
    site.list_readers(typed=_typed(), written_at=time.time() - 301)
    assert day_of(site, "claims", "e-cousin") == 0
    site.list_readers(typed=_typed())
    with patch(
        "gramps_webapi.undodb.DbUndoSQLWeb.get_object_changes", side_effect=OSError
    ):
        # another address, because the answer to the first one is kept
        assert day_of(site, "claims", "e-cousin?profile=all") == 0
    # the birth belongs to somebody else, too
    with site.database() as db, DbTxn("a twin", db) as trans:
        twin = db.get_person_from_handle("p-about")
        ref = EventRef()
        ref.set_reference_handle("e-cousin")
        twin.add_event_ref(ref)
        db.commit_person(twin, trans)
    assert day_of(site, "claims", "e-cousin") == 0


def test_the_gate_follows_the_rule_for_typed_days():
    """6,000 invented histories. The companion goes through the same ones."""
    answers = []
    for history in typed_days.histories():
        rows = [
            {
                "old_data": typed_days.event(row[0]),
                "new_data": typed_days.event(row[1]),
                "transaction_id": row,
            }
            for row in reversed(history["rows"])
        ]
        people = {
            handle: {
                "handle": handle,
                "event_ref_list": [{"ref": "e", "role": {"value": 1}}],
            }
            for handle in history["subjects"]
        }
        current = typed_days.event(history["current"])
        db = SimpleNamespace(
            undodb=SimpleNamespace(
                get_object_changes=lambda *_, page, pagesize, **__: (
                    rows[(page - 1) * pagesize : page * pagesize],
                    0,
                ),
                get_transaction=lambda row, **_: {"description": typed_days.name(row)},
            ),
            find_backlink_handles=lambda *_: [("Person", handle) for handle in people],
            _get_raw_data=lambda _, handle: people.get(handle, current),
        )
        own = {typed_days.name(row) for row in history["rows"] if row[3] == "me"}
        typed = TypedBirths({"e": ("p", frozenset(own))})
        gate = BirthDateGate(db, living_years=100, typed=typed)
        answers.append(gate._typed_day_stands("e"))
        assert answers[-1] is typed_days.sees(history), history
    with open(
        os.path.join(os.path.dirname(__file__), "birth_dates.json"), encoding="utf-8"
    ) as file:
        assert typed_days.fingerprint(answers) == json.load(file)["typed_days"]


def test_the_companion_can_ask_the_history_the_same_question(site):
    """It needs these fields to use the same rule. Nobody below editor may ask."""
    _write_day(site, 4, "")
    _write_day(site, 5, "ft-apply-1")
    url = "/api/transactions/history/objects/Event/e-cousin"
    query = "?old=1&new=1&sort=-id&page=1&pagesize=20"
    rows = site.get("editor", url + query).get_json()
    days_ = [
        (row["old_data"]["date"]["dateval"][0], row["new_data"]["date"]["dateval"][0])
        for row in rows[:2]
    ]
    assert days_ == [(4, 5), (DAY, 4)]
    url = "/api/transactions/history/{}?old=0&new=0"
    names = [
        site.get("editor", url.format(row["transaction_id"])).get_json()["description"]
        for row in rows[:2]
    ]
    assert names == ["ft-apply-1", ""]
    assert site.get("claims", url.format(rows[0]["transaction_id"])).status_code == 403


def test_the_author_corrects_the_month_and_keeps_the_day(site):
    """The day that stands there is still the one that they typed."""
    _write_day(site, 4, "ft-apply-1")
    _write_day(site, 4, "ft-apply-2", year=YEAR + 1)
    site.list_readers(typed=_typed(changes=("ft-apply-1", "ft-apply-2")))
    assert day_of(site, "claims", "e-cousin") == 4
    # In between, somebody else wrote it. The author's last change kept that day.
    _write_day(site, 4, "somebody else", year=YEAR)
    _write_day(site, 4, "ft-apply-3", year=YEAR + 1)
    site.list_readers(typed=_typed(changes=("ft-apply-1", "ft-apply-2", "ft-apply-3")))
    assert day_of(site, "claims", "e-cousin") == 0


def test_a_change_without_a_name_is_nobodys(site):
    """An import or a direct edit has an empty description."""
    _write_day(site, 4, "")
    site.list_readers(typed=_typed(changes=("",)))
    assert day_of(site, "claims", "e-cousin") == 0
    _write_day(site, 5, "ft-apply-1")
    site.list_readers(typed=_typed(changes=("", "ft-apply-1")))
    assert day_of(site, "claims", "e-cousin") == 5
    _write_day(site, 6, "")
    assert day_of(site, "claims", "e-cousin") == 0


def test_a_child_without_proof_stays_closed_after_a_merge(site):
    """The family in which nobody vouched for the child is gone. The link lives on."""
    change = _merge_the_mother_and_child_into_home(site)
    seen = ("e-child", "e-twins", "e-mother")
    whole = {"e-child": DAY, "e-twins": DAY, "e-mother": DAY}
    none = {"e-child": 0, "e-twins": 0}

    def group(*named, parents=None, **before):
        children = {child: before.get(child, []) for _, kids in named for child in kids}
        return [[list(pair) for pair in named], children, parents or {}, {}, change]

    gone = ("f-gone", ["p-child", "p-cousin"])
    cases = [
        (group(gone), {"e-child": 0}),
        # This family was theirs before, so the change is about another one.
        (group(gone, **{"p-child": ["f-home"]}), {}),
        (group(gone, **{"p-child": ["f-other"]}), {"e-child": 0}),
        # somebody else's child
        (group(("f-gone", ["p-cousin"])), {}),
        # One change that named two families: one of them never came to be.
        (group(("f-gone", ["p-child"]), ("f-couple", [])), {}),
        (group(("f-gone", ["p-child"]), ("f-gone-too", ["p-child"])), {"e-child": 0}),
        # The new child of a family that is still there is nobody any more.
        (group(("f-home", ["p-new"])), none),
        (group(("f-home", ["p-new"]), ("f-home", ["p-child"])), {}),
        # Somebody took the new child out of it. They are still themselves.
        (group(("f-home", ["p-cousin"])), {}),
        # The reader became a parent by such a change, and had this family before or not.
        (group(("f-gone", []), parents={"p-mother": ["f-home"]}), {}),
        (group(("f-gone", []), parents={"p-mother": []}), none),
        (group(("f-gone", []), parents={"p-father": []}), {}),
    ]
    _next_list(site)
    for memberships, closed in cases:
        for part in (
            {"unproven": {"memberships": [memberships]}},
            {"mother": {"memberships": [memberships]}},
        ):
            site.list_readers(**part)
            assert days(site, "mother", *seen) == {**whole, **closed}, part
    # A change that this reader made, and nobody knows what became of its people. Then
    # nothing is sure for this reader, and it says nothing about anybody else's.
    lost = group(("f-gone", ["p-new"]))
    # Another change has this number, as after a restore. Then nobody can tell.
    twin = group(("f-gone", ["p-twin1", "p-twin2"]))
    site.list_readers(unproven={"memberships": [twin]})
    assert days(site, "mother", *seen) == whole
    for other in ([change[0], "ft-apply-2"], [change[0] + 999, change[1]]):
        site.list_readers(unproven={"memberships": [[*twin[:-1], other]]})
        assert days(site, "mother", *seen) == {**whole, "e-twins": 0}
    site.list_readers(mother={"memberships": [lost]})
    assert days(site, "mother", *seen) == {**whole, **none}
    site.list_readers(unproven={"memberships": [lost]})
    assert days(site, "mother", *seen) == whole
    # It gave the reader a father, who is nobody any more. That made the reader no parent.
    own_father = [
        [["f-gone", ["p-mother"]]],
        {"p-mother": []},
        {"p-new": []},
        {},
        change,
    ]
    site.list_readers(mother={"memberships": [own_father]})
    assert days(site, "mother", *seen) == whole
    for broken in (
        None,
        [["f"]],
        [[["f"], ["c"]]],
        [[[["f", "c"]], {}, {}, {}, change]],
        [[[["f", ["c"]]], {"c": "x"}, {}, {}, change]],
        [[[["f", ["c"]]], {"c": []}, {}]],
        [[[["f", ["c"]]], {"c": []}, {}, {"c": 3}, change]],
        [[[["f", ["c"]]], {"c": []}, {}, {}, ["1", "ft-apply-1"]]],
        [[[["f", ["c"]]], {"c": []}, {}, {}, [1]]],
        {"f": ["c"]},
        "xy",
        [3],
    ):
        site.list_readers(unproven={"memberships": broken})
        assert day_of(site, "mother", "e-child") == 0, broken
        assert day_of(site, "mother", "e-mother") == 0, broken


def _merge_the_mother_and_child_into_home(site):
    """Write a history: a change without proof, and then a merge that put these two there."""
    with site.database() as db:
        family = db.get_family_from_handle("f-home")
        bare = copy.deepcopy(family)
        bare.set_mother_handle(None)
        bare.set_child_ref_list(
            [ref for ref in bare.get_child_ref_list() if ref.ref != "p-child"]
        )
        with DbTxn("before", db) as trans:
            db.commit_family(bare, trans)
    _write_day(site, DAY, "ft-apply-1")
    with site.database() as db, DbTxn("Merge Family", db) as trans:
        db.commit_family(family, trans)
    return _last_change(site, "ft-apply-1")


def _last_change(site, name):
    rows = site.get(
        "owner", "/api/transactions/history/?pagesize=9&page=1&sort=-id"
    ).get_json()
    return next([row["id"], name] for row in rows if row["description"] == name)


@pytest.mark.parametrize("order", ["double, child", "child, double"])
def test_gramps_merges_the_family_of_a_double_by_itself(site, order):
    """An unknown account adds "Bobby, a child of the father and Rae". An admin merges both.

    Rae becomes his wife, and Bobby becomes his child from before, whose mother nobody
    recorded. The wife is not that mother.
    """

    def raw(table, handle):
        return json.loads(site.stored(table, handle))

    def added(kind, record):
        return {
            "type": "add",
            "_class": kind,
            "handle": record["handle"],
            "old": None,
            "new": record,
        }

    def updated(kind, old, new):
        return {
            "type": "update",
            "_class": kind,
            "handle": old["handle"],
            "old": old,
            "new": new,
        }

    def send(message, *items):
        url = f"/api/transactions/?message={message}"
        done = site.post("owner", url, json=list(items))
        assert done.status_code == 200, done.get_data(as_text=True)

    home, cousin = raw("family", "f-home"), raw("person", "p-cousin")
    father = raw("person", "p-father")
    tie = home["child_ref_list"][0]

    def family(handle, father, child):
        return {
            **home,
            "handle": handle,
            "gramps_id": handle.upper(),
            "father_handle": father,
            "event_ref_list": [],
            "child_ref_list": [{**tie, "ref": child}],
        }

    def newcomer(handle, **links):
        return {
            **cousin,
            "handle": handle,
            "gramps_id": handle.upper(),
            "event_ref_list": [],
            "birth_ref_index": -1,
            "family_list": [],
            "parent_family_list": [],
            **links,
        }

    his = {**family("f-his", "p-father", "p-cousin"), "mother_handle": None}
    before = [*father["family_list"], "f-his"]
    send(
        "his",
        added("Family", his),
        updated("Person", father, {**father, "family_list": before}),
        updated("Person", cousin, {**cousin, "parent_family_list": ["f-his"]}),
    )
    father = raw("person", "p-father")
    send(
        "ft-apply-1",
        added("Person", newcomer("p-rae", family_list=["f-double"])),
        added("Person", newcomer("p-bobby", parent_family_list=["f-double"])),
        added(
            "Family",
            {**family("f-double", "p-father", "p-bobby"), "mother_handle": "p-rae"},
        ),
        updated("Person", father, {**father, "family_list": [*before, "f-double"]}),
    )
    unproven = {
        "families": ["f-double"],
        "children": {"f-double": ["p-bobby"]},
        "memberships": [
            [
                [["f-double", ["p-bobby"]]],
                {"p-bobby": []},
                {"p-father": before, "p-rae": []},
                {handle: handle.upper() for handle in ("p-rae", "p-bobby")},
                _last_change(site, "ft-apply-1"),
            ]
        ],
    }
    for step in order.split(", "):
        kept, gone = {
            "double": ("p-mother", "p-rae"),
            "child": ("p-cousin", "p-bobby"),
        }[step]
        done = site.post("owner", f"/api/people/{kept}/merge/{gone}", json={})
        assert done.status_code < 300, done.get_data(as_text=True)
        _next_list(site, unproven=unproven)
        assert days(site, "mother", "e-cousin", "e-child") == {
            "e-cousin": 0,
            "e-child": DAY,
        }, step
    refs = raw("family", "f-home")["child_ref_list"]
    assert refs[-1]["ref"] == "p-cousin"
    assert site.get("owner", "/api/families/f-double").status_code == 404
    # With proof the change leaves the list, and she is the mother.
    site.list_readers()
    assert day_of(site, "mother", "e-cousin") == DAY


def test_an_undo_removes_the_family_that_held_two_siblings(site):
    """The child is in a second family without parents for a while. The first one never changes."""

    def raw(table, handle):
        return json.loads(site.stored(table, handle))

    child, home = raw("person", "p-child"), raw("family", "f-home")
    tie = {**home["child_ref_list"][0]}
    both = {
        **home,
        "handle": "f-both",
        "gramps_id": "F-both",
        "father_handle": None,
        "mother_handle": None,
        "event_ref_list": [],
        "child_ref_list": [{**tie, "ref": h} for h in ("p-child", "p-new")],
    }
    new = {
        **raw("person", "p-cousin"),
        "handle": "p-new",
        "gramps_id": "I-new",
        "event_ref_list": [],
        "birth_ref_index": -1,
        "family_list": [],
        "parent_family_list": ["f-both"],
    }
    after = {**child, "parent_family_list": ["f-home", "f-both"]}
    items = [
        {"type": "add", "_class": "Person", "handle": "p-new", "old": None, "new": new},
        {
            "type": "add",
            "_class": "Family",
            "handle": "f-both",
            "old": None,
            "new": both,
        },
        {
            "type": "update",
            "_class": "Person",
            "handle": "p-child",
            "old": child,
            "new": after,
        },
    ]
    done = site.post("owner", "/api/transactions/?message=ft-apply-1", json=items)
    assert done.status_code == 200, done.get_data(as_text=True)
    assert raw("person", "p-child")["parent_family_list"] == ["f-home", "f-both"]
    pair = [
        [
            [["f-both", ["p-child", "p-new"]]],
            {"p-child": ["f-home"], "p-new": []},
            {},
            {"p-new": "I-new"},
            _last_change(site, "ft-apply-1"),
        ]
    ]
    unproven = {"families": ["f-both"], "memberships": pair}
    _next_list(site, unproven=unproven)
    assert days(site, "mother", "e-child", "e-twins") == {
        "e-child": DAY,
        "e-twins": DAY,
    }
    (last,) = site.get(
        "owner", "/api/transactions/history/?pagesize=1&page=1&sort=-id"
    ).get_json()
    undone = site.post("owner", f"/api/transactions/history/{last['id']}/undo", json={})
    assert undone.status_code == 200, undone.get_data(as_text=True)
    for url in ("/api/families/f-both", "/api/people/p-new"):
        assert site.get("owner", url).status_code == 404
    assert raw("person", "p-child")["parent_family_list"] == ["f-home"]
    # before and after the companion knows of the undo
    for part in (unproven, None):
        _next_list(site, unproven=part)
        assert day_of(site, "mother", "e-child") == DAY


def test_old_births_and_the_owners_list_come_before_a_private_death(site):
    _record_death(site, private=True, person="p-old", handle="e-old-death")
    assert day_of(site, "member", "e-old") == 13
    _record_death(site, private=True, person="p-cousin", handle="e-cousin-death")
    assert day_of(site, "member", "e-cousin") == 0
    gramps_id = site.get("owner", "/api/people/p-cousin").get_json()["gramps_id"]
    site.list_readers(deaths={"events": [], "people": [gramps_id]})
    assert day_of(site, "member", "e-cousin") == DAY
    for broken in ("x", {"events": gramps_id}, {"events": [], "people": [3]}, []):
        site.list_readers(deaths=broken)
        assert day_of(site, "member", "e-old") == 0
        assert day_of(site, "member", "e-cousin") == 0


def test_only_parents_by_birth_or_adoption(site):
    from gramps.gen.lib import ChildRefType

    for kind, day in (
        (ChildRefType.NONE, 0),
        (ChildRefType.STEPCHILD, 0),
        (ChildRefType.FOSTER, 0),
        (ChildRefType.UNKNOWN, 0),
        (ChildRefType.ADOPTED, DAY),
        (ChildRefType.BIRTH, DAY),
    ):
        with site.database() as db, DbTxn("tie", db) as trans:
            family = db.get_family_from_handle("f-home")
            ref = family.get_child_ref_list()[0]
            ref.set_mother_relation(kind)
            db.commit_family(family, trans)
        _next_list(site)
        assert days(site, "mother", "e-child", "e-twins") == {
            "e-child": day,
            "e-twins": DAY,
        }, kind


def test_husbands_and_wives_with_confirmed_identities(site):
    from gramps.gen.lib import FamilyRelType

    flag = "living_birth_dates_spouses"
    # "claims" becomes the father, "self" is the wife in the other couple
    with site.app.app_context():
        modify_user(name="claims", person_handle="p-father")
    father = {
        "person": "p-father",
        "families": [],
        "children": {},
        "parents": {},
        "memberships": [],
    }

    def write(spouses=True, both=True, **blocked):
        _next_list(site, spouses=spouses, **blocked)
        if both:
            with open(site.readers_path, encoding="utf-8") as file:
                document = json.load(file)
            document["readers"][site.user_ids["claims"]] = father
            with open(site.readers_path, "w", encoding="utf-8") as file:
                json.dump(document, file)

    for spouses in (None, False, "yes", 1):
        write(spouses)
        assert day_of(site, "mother", "e-father") == 0
        assert flag not in site.get("mother", "/api/metadata/").get_json()
    # one confirmed identity is not enough, for either side
    write(both=False)
    assert days(site, "mother", "e-father", "e-child") == {
        "e-father": 0,
        "e-child": DAY,
    }
    assert days(site, "claims", "e-father", "e-mother") == {
        "e-father": 0,
        "e-mother": 0,
    }
    # the husband of the confirmed "self" has no confirmed account either
    assert day_of(site, "self", "e-cousin") == 0
    write()
    assert days(site, "mother", "e-father", "e-child", "e-cousin") == {
        "e-father": DAY,
        "e-child": DAY,
        "e-cousin": 0,
    }
    assert days(site, "claims", "e-mother", "e-father") == {
        "e-mother": DAY,
        "e-father": DAY,
    }
    assert site.get("mother", "/api/metadata/").get_json()[flag] is True
    # a marriage that one account added itself opens nothing to that account
    write(mother={"families": ["f-home"]})
    assert day_of(site, "mother", "e-father") == 0
    assert day_of(site, "claims", "e-mother") == DAY

    # One of the two is new in the family, and nobody vouches for that. The other one, who
    # was there before, keeps the children. They are no couple, seen from either side.
    for new, stays, out in (
        ("p-father", "mother", "claims"),
        ("p-mother", "claims", "mother"),
    ):
        partner = {"mother": "e-father", "claims": "e-mother"}
        write(unproven={"parents": {"f-home": [new]}})
        assert days(site, stays, "e-child", "e-twins", partner[stays]) == {
            "e-child": DAY,
            "e-twins": DAY,
            partner[stays]: 0,
        }
        assert days(site, out, "e-child", "e-twins", partner[out]) == {
            "e-child": 0,
            "e-twins": 0,
            partner[out]: 0,
        }
    # The same for one reader alone, who suggested it. The other one keeps everything.
    write(mother={"parents": {"f-home": ["p-father"]}})
    assert days(site, "mother", "e-child", "e-father") == {
        "e-child": DAY,
        "e-father": 0,
    }
    assert day_of(site, "claims", "e-mother") == DAY
    # Somebody merged that parent into another person: nobody can tell which one it was.
    for blocked in (
        {"mother": {"parents": {"f-home": ["p-gone"]}}},
        {"unproven": {"parents": {"f-home": ["p-gone"]}}},
    ):
        write(**blocked)
        assert days(site, "mother", "e-child", "e-father", "e-mother") == {
            "e-child": 0,
            "e-father": 0,
            "e-mother": DAY,
        }

    def change(action):
        with site.database() as db, DbTxn("change", db) as trans:
            family = db.get_family_from_handle("f-home")
            action(db, family, trans)
            db.commit_family(family, trans)
        write()

    def divorce(db, family, trans):
        event = Event()
        event.set_handle("e-divorce")
        event.set_type(EventType.DIVORCE)
        db.add_event(event, trans)
        ref = EventRef()
        ref.set_reference_handle("e-divorce")
        family.add_event_ref(ref)

    change(divorce)
    ended = {"e-father": 0, "e-child": DAY}
    assert days(site, "mother", "e-father", "e-child") == ended
    change(
        lambda db, family, trans: family.set_event_ref_list(
            family.get_event_ref_list()[:-1]
        )
    )
    assert day_of(site, "mother", "e-father") == DAY
    # a second marriage without a recorded end, for either of the two
    for other in ("p-father", "p-mother"):
        with site.database() as db, DbTxn("second marriage", db) as trans:
            before = copy.deepcopy(db.get_person_from_handle(other))
            family = Family()
            family.set_handle(f"f-second-{other}")
            family.set_relationship(FamilyRelType(FamilyRelType.MARRIED))
            if other == "p-father":
                family.set_father_handle(other)
                family.set_mother_handle("p-about")
            else:
                family.set_mother_handle(other)
                family.set_father_handle("p-about")
            db.add_family(family, trans)
            person = db.get_person_from_handle(other)
            person.add_family_handle(family.handle)
            db.commit_person(person, trans)
        write()
        assert day_of(site, "mother", "e-father") == 0
        assert day_of(site, "claims", "e-mother") == 0
        assert day_of(site, "mother", "e-child") == DAY
        # that one ended with a death which somebody confirmed
        alive = _record_death(site, False, person="p-about", handle=f"e-dead-{other}")
        write()
        assert day_of(site, "mother", "e-father") == DAY
        with site.database() as db, DbTxn("back", db) as trans:
            db.commit_person(alive, trans)
            db.commit_person(before, trans)
            db.remove_family(family.handle, trans)
        write()
        assert day_of(site, "mother", "e-father") == DAY
    change(
        lambda db, family, trans: family.set_relationship(
            FamilyRelType(FamilyRelType.UNMARRIED)
        )
    )
    assert days(site, "mother", "e-father", "e-child") == ended


def test_a_shared_event_with_one_living_person_is_short(site):
    with site.database() as db, DbTxn("death", db) as trans:
        person = db.get_person_from_handle("p-twin1")
        ref = EventRef()
        ref.set_reference_handle("e-death")
        person.set_death_ref(ref)
        db.commit_person(person, trans)
    assert day_of(site, "member", "e-twins") == 0


def test_single_lookups_and_the_whole_list_agree(shared):
    with shared.database() as db:

        class Kept:
            value = None

            def get(self):
                return self.value

            def keep(self, found):
                self.value = found

            def own(self, reader):
                return None

            def keep_own(self, reader, own):
                pass

        def answers(gate, limit):
            with patch(
                "gramps_webapi.api.access.birth_date_gate.SINGLE_LOOKUPS", limit
            ):
                return [
                    json.dumps(
                        dict(gate.clean(kind, _raw(db, kind, handle))), default=str
                    )
                    for kind, handles in (
                        ("Event", shared.tree.events),
                        ("Person", shared.tree.people),
                        ("Family", shared.tree.families),
                    )
                    for handle in handles
                ]

        kept = Kept()
        single = answers(BirthDateGate(db, living_years=100), 1000)
        at_once = answers(BirthDateGate(db, living_years=100, shared=kept), 0)
        assert kept.value is not None
        later = answers(BirthDateGate(db, living_years=100, shared=kept), 1000)
        assert single == at_once == later


def _raw(db, class_name, handle):
    from gramps.gen.db.dbconst import CLASS_TO_KEY_MAP

    data = dict(db._get_raw_data(CLASS_TO_KEY_MAP[class_name], handle))
    data.pop("_object", None)
    return data


# every way to read the database


def test_every_read_method(shared):
    """No method of the restricted database returns the day in any form."""
    with shared.database() as base:
        db = RestrictedDb(base, AccessPolicy(view_private=True, living_years=100))
        handles = shared.tree.hidden_events
        event_key, person_key = 1, 0
        from gramps.gen.db.dbconst import EVENT_KEY, PERSON_KEY

        event_key, person_key = EVENT_KEY, PERSON_KEY

        def id_of(handle):
            return base.get_event_from_handle(handle).gramps_id

        from gramps.gen.lib.json_utils import object_to_string

        results = {
            "from_handle": [
                object_to_string(db.get_event_from_handle(h)) for h in handles
            ],
            "from_id": [
                object_to_string(db.get_event_from_gramps_id(id_of(h))) for h in handles
            ],
            "raw": [str(db.get_raw_event_data(h)) for h in handles],
            "raw_key": [str(db._get_raw_data(event_key, h)) for h in handles],
            "raw_id": [
                str(db._get_raw_from_id_data(event_key, id_of(h))) for h in handles
            ],
            "raw_event_id": [
                str(db._get_raw_event_from_id_data(id_of(h))) for h in handles
            ],
            "iter": [
                object_to_string(e) for e in db.iter_events() if e.handle in handles
            ],
            "iter_raw": [
                str(d) for h, d in db._iter_raw_data(event_key) if h in handles
            ],
            "iter_raw_event": [
                str(d) for h, d in db._iter_raw_event_data() if h in handles
            ],
            "cursor": [str(d) for h, d in db.get_event_cursor() if h in handles],
            "people": [str(d) for _, d in db._iter_raw_data(person_key)],
            "people_many": [
                str(d) for _, d in db.get_raw_person_data_many(shared.tree.people)
            ],
            "families_many": [
                str(d) for _, d in db.get_raw_family_data_many(shared.tree.families)
            ],
        }
        for name, texts in results.items():
            assert texts, name
            for text in texts:
                compact = text.replace(" ", "")
                assert f"[{DAY},{MONTH}," not in compact, name
                assert f"{DAY}th" not in text and f"{DAY} days" not in text, name
        # what a day would still be found in
        assert str(Date(YEAR, MONTH, DAY).sortval) not in str(results)
        # the base database itself is out of reach
        for attribute in ("db", "dbapi", "undodb"):
            assert not hasattr(db, attribute), attribute
        assert db.basedb is db


def test_what_has_no_birth_date_is_passed_on(shared):
    with shared.database() as base:
        db = RestrictedDb(base, AccessPolicy(view_private=True, living_years=100))
        assert db.get_number_of_people() == base.get_number_of_people()
        assert list(db.iter_event_handles()) == list(base.iter_event_handles())
        assert sorted(db.find_backlink_handles("pl-town")) == sorted(
            base.find_backlink_handles("pl-town")
        )
        assert db.get_place_from_handle("pl-town").handle == "pl-town"
        assert db.has_note_handle("n-town") and not db.has_note_handle("missing")


# policies


def test_policies_by_role(shared):
    with shared.app.test_request_context():
        for role, permissions in PERMISSIONS.items():
            policy = birth_date_access.make_policy(permissions, shared.tree_id)
            assert policy.full_birth_dates is (role >= ROLE_EDITOR), role
            assert policy.view_private is (role >= ROLE_MEMBER), role
        assert AccessPolicy.everything().is_unlimited
        assert not AccessPolicy(view_private=True).is_unlimited


def test_work_for_a_user_reads_the_role_again(site):
    with site.app.app_context():

        def policy(user, view_private=True):
            return birth_date_access.user_policy(
                site.tree_id, site.user_ids[user], view_private
            )

        assert policy("editor").is_unlimited
        assert not policy("member").full_birth_dates
        assert policy("self").reader.person == "p-child"
        assert policy("claims").reader is None
        # never more than the request was allowed
        assert not policy("editor", view_private=False).view_private
        assert not policy("editor", view_private=False).full_birth_dates
        modify_user(name="editor", role=ROLE_MEMBER)
        assert not policy("editor").full_birth_dates
        unknown = birth_date_access.user_policy(site.tree_id, "nobody", True)
        assert not unknown.full_birth_dates


def test_nobody_below_editor_gets_a_database_to_write(site):
    from gramps_webapi.api.util import get_db_outside_request

    with site.app.test_request_context():
        with pytest.raises(Exception) as error:
            get_db_outside_request(
                site.tree_id,
                AccessPolicy(view_private=True),
                readonly=False,
                user_id=site.user_ids["member"],
            )
        assert error.value.code == 403
    event = site.get("member", "/api/events/e-child").get_json()
    for user in RELATIVES:
        answer = site.client.put(
            "/api/events/e-child", json=event, headers=site.headers[user]
        )
        assert answer.status_code == 403


# caches


CACHED = [
    "/api/events/?profile=all",
    "/api/people/?extend=all&profile=all",
    "/api/people/p-child?extend=all&profile=all",
    "/api/people/p-child/timeline",
    "/api/families/f-home/timeline",
    "/api/timelines/people/",
    "/api/facts/",
    "/api/places/pl-town?profile=all,references&extend=all",
]
ORDERS = [
    ("owner", "member", "self", "mother", "claims", "contributor", "guest", "owner"),
    ("member", "owner", "member", "mother", "self", "member"),
]


@pytest.mark.parametrize("order", ORDERS)
def test_no_answer_reaches_another_kind_of_reader(site, order):
    expected = {}
    for url in CACHED:
        for user in dict.fromkeys(order):
            with patch("gramps_webapi.api.cache.skip_cache_condition_request"):
                expected[url, user] = site.get(
                    user, f"{url}{'&' if '?' in url else '?'}locale=en"
                ).get_data()
    # now with one URL for all
    for url in CACHED:
        tags = {}
        for user in order:
            answer = site.get(user, url)
            if user == "guest" and answer.status_code == 403:
                continue
            assert answer.status_code == 200
            full = f"[{DAY},{MONTH}" in answer.get_data(as_text=True).replace(" ", "")
            if user in ("member", "claims", "contributor", "guest"):
                assert not full, (url, user)
            tags[user] = answer.headers.get("ETag")
        for user, tag in tags.items():
            for other in tags:
                answer = site.get(other, url, headers={"If-None-Match": tag})
                same_view = (other in FULL_VIEW) == (user in FULL_VIEW)
                if not same_view and other != "guest":
                    assert answer.status_code == 200, (url, user, other)


def test_confirmed_relatives_share_answers_without_dates(site):
    def tags(url):
        return {
            user: site.get(user, url).headers["ETag"]
            for user in ("member", "self", "mother")
        }

    for url in (
        "/api/people/?keys=handle,gramps_id,family_list,death_ref_index",
        "/api/families/?keys=handle,father_handle,mother_handle,child_ref_list",
    ):
        assert len(set(tags(url).values())) == 1, url
    for url in (
        "/api/people/",
        "/api/people/?keys=handle,primary_name",
        "/api/people/?keys=handle&sort=birth",
        "/api/people/?keys=",
        "/api/people/?keys=handle&profile=all",
        "/api/events/?keys=handle",
        "/api/people/p-child?keys=handle",
    ):
        assert len(set(tags(url).values())) == 3, url


def test_the_year_is_part_of_the_key(site):
    url = "/api/events/?keys=handle,date"
    first = site.get("member", url).headers["ETag"]
    assert site.get("member", url).headers["ETag"] == first
    with (
        patch("gramps_webapi.api.access.policy.current_year", return_value=2150),
        patch(
            "gramps_webapi.api.access.birth_date_gate.current_year", return_value=2150
        ),
        patch("gramps_webapi.api.birth_date_access.current_year", return_value=2150),
    ):
        later = site.get("member", url)
        assert later.headers["ETag"] != first
        # by then nobody without a death counts as living
        assert f"[{DAY},{MONTH}" in later.get_data(as_text=True).replace(" ", "")


def test_the_kept_list_follows_the_tree(site):
    site.get("member", "/api/events/")
    assert len(birth_date_access._not_living_memo) <= 1
    assert day_of(site, "member") == 0
    before = _record_death(site, private=False)
    _next_list(site)
    assert day_of(site, "member") == DAY
    with site.database() as db, DbTxn("undo", db) as trans:
        db.commit_person(before, trans)
    assert day_of(site, "member") == 0


def test_switched_off_nothing_is_kept_and_keys_are_the_old_ones(shared):
    from gramps_webapi.api.cache import make_cache_key_request

    with patch.dict(shared.app.config, {"LIVING_BIRTH_DATES": "full"}):
        for user, ending in (("member", "1"), ("owner", "1"), ("guest", "guest-2")):
            with shared.app.test_request_context(
                "/api/events/", headers=shared.headers[user]
            ):
                from flask_jwt_extended import verify_jwt_in_request

                verify_jwt_in_request()
                assert make_cache_key_request().endswith(ending)
                assert "month" not in make_cache_key_request()


# the edit wall


def put(site, user, url, body, **kwargs):
    return site.client.put(url, json=body, headers=site.headers[user], **kwargs)


def test_a_stale_page_can_not_save_the_short_date(site):
    """A relative loads the record, becomes an editor, and saves the old page."""
    before = site.stored("event", "e-child")
    page = site.get("member", "/api/events/e-child").get_json()
    with site.app.app_context():
        modify_user(name="member", role=ROLE_EDITOR)
    site.login("member")
    page["description"] = "a new description"
    answer = put(site, "member", "/api/events/e-child", page)
    assert answer.status_code == 409
    assert answer.get_json()["error"]["reason"] == "less_exact"
    assert site.stored("event", "e-child") == before
    # what the editor sees is full, and saving that works
    page = site.get("member", "/api/events/e-child").get_json()
    page["description"] = "a new description"
    assert put(site, "member", "/api/events/e-child", page).status_code == 200
    assert day_of(site, "owner") == DAY
    # meant so
    page["date"].update(dateval=SHORT, sortval=0)
    assert put(site, "member", "/api/events/e-child", page).status_code == 409
    url = "/api/events/e-child?less_exact=1"
    assert put(site, "member", url, page).status_code == 200
    assert day_of(site, "owner") == 0


def test_other_changes_of_the_date_are_not_held_up(site):
    page = site.get("editor", "/api/events/e-child").get_json()
    for value in ([24, MONTH, YEAR, False], [9, 6, YEAR + 1, False]):
        page["date"]["dateval"] = value
        assert put(site, "editor", "/api/events/e-child", page).status_code == 200
    # a page from before the day was known, in another month
    page["date"]["dateval"] = SHORT
    assert put(site, "editor", "/api/events/e-child", page).status_code == 409
    # an event that is no birth
    page = site.get("editor", "/api/events/e-wedding").get_json()
    page["date"]["dateval"] = [0, 6, 2014, False]
    assert put(site, "editor", "/api/events/e-wedding", page).status_code == 200


@pytest.mark.parametrize("kind,handle", [("people", "p-child"), ("families", "f-home")])
def test_a_stale_page_can_not_save_short_names_and_ages(site, kind, handle):
    table = {"people": "person", "families": "family"}[kind]
    before = site.stored(table, handle)
    page = site.get("member", f"/api/{kind}/{handle}").get_json()
    url = f"/api/{kind}/{handle}"
    assert put(site, "editor", url, page).status_code == 409
    assert site.stored(table, handle) == before
    page = site.get("editor", url).get_json()
    assert put(site, "editor", url, page).status_code == 200
    assert (
        json.loads(site.stored(table, handle)).items()
        >= {k: v for k, v in json.loads(before).items() if k != "change"}.items()
    )


def test_transactions_can_not_lose_the_day(site):
    before = site.stored("event", "e-child")
    full = json.loads(before)
    short = {**full, "date": {**full["date"], "dateval": SHORT, "sortval": 0}}

    def item(old):
        return [
            {
                "type": "update",
                "_class": "Event",
                "handle": "e-child",
                "old": old,
                "new": short,
            }
        ]

    # the sender does not know the stored record
    answer = site.post("editor", "/api/transactions/", json=item(short))
    assert answer.status_code == 400
    answer = site.post("editor", "/api/transactions/?force=1", json=item(short))
    assert answer.status_code == 409
    answer = site.post(
        "editor", "/api/transactions/?force=1&background=1", json=item(short)
    )
    assert answer.status_code == 409
    assert site.stored("event", "e-child") == before
    # a forced add over a record of which the sender says that it is new
    add = [{**item(None)[0], "type": "add"}]
    answer = site.post("editor", "/api/transactions/?force=1", json=add)
    assert answer.status_code == 409
    assert site.stored("event", "e-child") == before
    # An older companion knows the day, but it would write whatever a relative typed.
    for query in ("", "?background=1", "?guard_references=1"):
        answer = site.post("editor", f"/api/transactions/{query}", json=item(full))
        assert answer.status_code == 409, query
        assert answer.get_json()["error"]["reason"] == "less_exact"
    assert site.stored("event", "e-child") == before
    # the companion says so after an admin's decision
    done = site.post("editor", "/api/transactions/?less_exact=1", json=item(full))
    assert done.status_code == 200
    assert day_of(site, "owner") == 0
    # and the way back restores the day
    undo = site.post("editor", "/api/transactions/?undo=1", json=done.get_json())
    assert undo.status_code == 200
    restored, original = (
        json.loads(t) for t in (site.stored("event", "e-child"), before)
    )
    assert {**restored, "change": 0} == {**original, "change": 0}


def test_a_contributor_can_add_but_not_replace(site):
    event = {"_class": "Event", "type": {"_class": "EventType", "string": "Birth"}}
    event["date"] = {"_class": "Date", "dateval": [5, 6, 1999, False]}
    added = site.post("contributor", "/api/events/", json=event)
    assert added.status_code == 201
    handle = added.get_json()[0]["handle"]
    # nobody is known to be its subject, so it is short from now on
    assert day_of(site, "contributor", handle) == 0
    assert day_of(site, "owner", handle) == 5
    before = site.stored("event", "e-child")
    for body in ({**event, "handle": "e-child"},):
        for url in ("/api/events/", "/api/objects/"):
            answer = site.post(
                "contributor", url, json=[body] if "objects" in url else body
            )
            assert answer.status_code >= 400
            assert str(DAY) not in answer.get_data(as_text=True)
    assert site.stored("event", "e-child") == before


# news, calendar, metadata, verify


def test_news_still_works(site):
    page = site.get("editor", "/api/events/e-wedding").get_json()
    page["description"] = "changed"
    put(site, "editor", "/api/events/e-wedding", page)
    for user in ("member", "self", "contributor"):
        news = site.get(user, "/api/news/")
        assert news.status_code == 200
        assert news.get_json()[0]["changes"][0]["obj_handle"] == "e-wedding"
        assert (
            news.headers["X-Total-Count"]
            == site.get("owner", "/api/news/").headers["X-Total-Count"]
        )
    assert site.get("guest", "/api/news/").status_code == 403


def test_calendar_has_the_month(shared):
    def calendar(user):
        token = shared.post(user, "/api/users/-/access-tokens/anniversaries_ics/")
        answer = shared.client.get(
            f"/api/anniversaries.ics?token={token.get_json()['token']}"
        )
        assert answer.status_code == 200
        return answer.get_data(as_text=True).replace("\r\n ", "")

    member, owner = calendar("member"), calendar("owner")
    assert "UID:e-child@" in owner and "Birthday this month" not in owner
    assert f"{MONTH:02d}{DAY}" in owner
    assert "UID:e-child-month@" in member and "UID:e-child@" not in member
    assert "SUMMARY:Birthday this month: " in member
    entry = member.split("UID:e-child-month@")[1].split("END:VEVENT")[0]
    assert f"DTSTART;VALUE=DATE:{time.gmtime().tm_year - 1}{MONTH:02d}01" in entry
    # A calendar does not know whose it is, and stays the same from day to day.
    assert "UID:e-child-month@" in calendar("self")


def test_metadata_tells_the_site(shared):
    flag = "living_birth_dates_month"
    for user, value in (("member", True), ("self", True), ("editor", False)):
        assert shared.get(user, "/api/metadata/").get_json()[flag] is value
    member = shared.get("member", "/api/metadata/").get_json()
    owner = shared.get("owner", "/api/metadata/").get_json()
    assert set(member) == set(owner)
    assert member["database"] == owner["database"]
    with patch.dict(shared.app.config, {"LIVING_BIRTH_DATES": "full"}):
        assert flag not in shared.get("member", "/api/metadata/").get_json()


def test_switched_off_is_the_same_for_all_with_private_view(shared):
    with patch.dict(shared.app.config, {"LIVING_BIRTH_DATES": "full"}):
        for url in (*CACHED, "/api/events/e-child?profile=all"):
            assert (
                shared.get("member", url).get_data()
                == shared.get("owner", url).get_data()
            )
        assert shared.post("member", "/api/trees/-/verify").status_code == 201


def test_a_missing_linked_person_is_no_error(site):
    with site.database() as db, DbTxn("remove", db) as trans:
        db.remove_person("p-child", trans)
    assert site.get("self", "/api/events/e-mother").status_code == 200
    assert day_of(site, "self", "e-mother") == 0


def test_reader_keys_differ():
    base = BirthDateReader("u", "p")
    keys = {
        reader.cache_key()
        for reader in (
            base,
            BirthDateReader("u2", "p"),
            BirthDateReader("u", "p2"),
            BirthDateReader("u", "p", frozenset({"f"})),
            BirthDateReader("u", "p", frozenset(), frozenset({("f", "c")})),
            BirthDateReader("u", "p", current=True),
            BirthDateReader("u", "p", unproven_families=frozenset({"f"})),
            BirthDateReader("u", "p", unproven_children=frozenset({("f", "c")})),
            BirthDateReader("u", "p", parents=frozenset({("f", "c")})),
            BirthDateReader("u", "p", unproven_parents=frozenset({("f", "c")})),
            BirthDateReader("u", "p", memberships=([[["f", ["c"]]], {"c": []}, {}],)),
            BirthDateReader(
                "u", "p", own_memberships=([[["f", ["c"]]], {"c": []}, {}],)
            ),
        )
    }
    assert len(keys) == 12
    keys = {
        TypedBirths(events).cache_key()
        for events in (
            {},
            {"e": ("p", frozenset({"a"}))},
            {"e": ("p2", frozenset({"a"}))},
            {"e": ("p", frozenset({"b"}))},
            {"e2": ("p", frozenset({"a"}))},
        )
    }
    assert len(keys) == 5
    keys = {
        deaths.cache_key()
        for deaths in (
            KnownDeaths(),
            KnownDeaths(frozenset({"e"})),
            KnownDeaths(frozenset(), frozenset({"e"})),
            KnownDeaths(unproven={"e": None}),
            KnownDeaths(unproven={"e": 1890}),
            KnownDeaths(current=False),
            KnownDeaths(complete=False),
        )
    }
    assert len(keys) == 7


def test_records_do_not_claim_ages_to_the_day(shared):
    member = shared.get("member", "/api/facts/?rank=5&locale=en")
    owner = shared.get("owner", "/api/facts/?rank=5&locale=en")
    assert member.status_code == owner.status_code == 200
    exact = re.compile(r"years?, \d+ months?, \d+ days?")
    assert exact.search(owner.get_data(as_text=True))
    assert not exact.search(member.get_data(as_text=True))


def _set_day(site, value):
    with site.database() as db, DbTxn("day", db) as trans:
        event = db.get_event_from_handle("e-child")
        date = Date()
        date.set(value=value, text="")
        event.set_date_object(date)
        db.commit_event(event, trans)


def test_stale_transactions_and_undos_keep_a_newer_day(site):
    """Gramps finds two dates equal if only their numbers differ."""
    _set_day(site, (0, 6, YEAR, False))
    month = json.loads(site.stored("event", "e-child"))
    change = {
        "type": "update",
        "_class": "Event",
        "handle": "e-child",
        "old": month,
        "new": {**month, "description": "changed"},
    }
    done = site.post("editor", "/api/transactions/", json=[change]).get_json()
    _set_day(site, (21, 7, YEAR, False))
    before = site.stored("event", "e-child")
    again = site.post("editor", "/api/transactions/", json=[change])
    assert again.status_code == 400
    for query, status in (("", 400), ("?force=1", 409)):
        assert (
            site.post("editor", f"/api/transactions/{query}", json=[change]).status_code
            == status
        )
    for query, status in (("?undo=1", 400), ("?undo=1&force=1", 409)):
        assert (
            site.post("editor", f"/api/transactions/{query}", json=done).status_code
            == status
        )
    # an "add" for a record that is there by now
    add = {**change, "type": "add", "old": {}}
    for query, status in (("", 400), ("?force=1", 409)):
        assert (
            site.post("editor", f"/api/transactions/{query}", json=[add]).status_code
            == status
        )
    assert site.stored("event", "e-child") == before


def _sync(site, change, day, query, download):
    """Send what Gramps Web Sync sends: `old` from a fresh export, and always force."""
    from gramps.gen.db.utils import import_as_dict, make_database
    from gramps.gen.lib.json_utils import object_to_dict, string_to_object
    from gramps.gen.user import User

    if download == "json":
        old = string_to_object(site.stored("event", "e-child"))
    else:
        answer = site.get("owner", "/api/exporters/gramps/file?compress=0")
        path = f"{site.readers_path}.gramps"
        with open(path, "wb") as file:
            file.write(answer.get_data())
        old = import_as_dict(path, User()).get_event_from_handle("e-child")
    new = object_to_dict(old)
    new.update(change)
    if day is not None:
        new["date"] = {
            **new["date"],
            "dateval": [day, MONTH, YEAR, False],
            "sortval": 0,
        }
    item = {"type": "update", "_class": "Event", "handle": "e-child"}
    item.update(old=object_to_dict(old), new=new)
    return site.post("owner", f"/api/transactions/{query}", json=[item])


@pytest.mark.parametrize("download", ["json", "xml"])
def test_desktop_sync_is_not_held_up(site, download):
    for change, day in (({"description": "from the desktop"}, None), ({}, 24), ({}, 0)):
        answer = _sync(site, change, day, "?force=1&background=1", download)
        assert answer.status_code == 200, answer.get_data(as_text=True)
    assert day_of(site, "owner") == 0


def test_a_merge_keeps_the_day(site):
    with site.database() as db, DbTxn("second", db) as trans:
        event = Event(db.get_event_from_handle("e-child"))
        event.set_handle("e-second")
        event.set_gramps_id("E9999")
        date = Date()
        date.set(value=(0, MONTH, YEAR, False), text="")
        event.set_date_object(date)
        db.add_event(event, trans)
    before = site.stored("event", "e-child")
    url = "/api/events/{}/merge/{}"
    answer = site.post("editor", url.format("e-second", "e-child"))
    assert answer.status_code == 409
    assert site.stored("event", "e-child") == before
    assert site.post("editor", url.format("e-child", "e-second")).status_code == 200
    assert day_of(site, "owner") == DAY


def test_nobody_borrows_a_birth_to_read_its_day(site):
    """Somebody who may add people could make an orphan birth that of an invented dead person."""
    person = {
        "_class": "Person",
        "primary_name": {"_class": "Name", "first_name": "Nobody"},
        "event_ref_list": [
            {"_class": "EventRef", "ref": event, "role": "Primary"}
            for event in ("e-orphan", "e-death")
        ],
        "death_ref_index": 1,
    }
    for url, body in (("/api/people/", person), ("/api/objects/", [person])):
        answer = site.post("contributor", url, json=body)
        assert answer.status_code == 403, answer.get_data(as_text=True)
    assert day_of(site, "contributor", "e-orphan") == 0
    person["event_ref_list"] = person["event_ref_list"][1:]
    person["death_ref_index"] = 0
    assert site.post("contributor", "/api/people/", json=person).status_code == 201


def test_a_merge_does_not_free_a_blocked_link(site):
    from gramps.gen.lib import Attribute, AttributeType

    # The parent added "p-new", whom an admin then merged into the cousin. Gramps leaves
    # the old ID there.
    _write_day(site, DAY, "ft-apply-1")
    _add_child(site, "f-home", "p-cousin", "owner")
    group = [
        [["f-home", ["p-new"]]],
        {"p-new": []},
        {},
        {"p-new": "I-new"},
        _last_change(site, "ft-apply-1"),
    ]
    own = {"children": {"f-home": ["p-new"]}, "memberships": [group]}
    for trace, child in ((False, 0), (True, DAY)):
        if trace:
            with site.database() as db, DbTxn("trace", db) as trans:
                person = db.get_person_from_handle("p-cousin")
                attribute = Attribute()
                attribute.set_type(AttributeType("Merged Gramps ID"))
                attribute.set_value("I-new")
                person.add_attribute(attribute)
                db.commit_person(person, trans)
        _next_list(site, mother=own)
        assert days(site, "mother", "e-cousin", "e-child", "e-mother") == {
            "e-cousin": 0,
            "e-child": child,
            "e-mother": DAY,
        }
    # A family that is gone, or never came to be, says nothing by itself. What the change
    # named does: see `test_a_child_without_proof_stays_closed_after_a_merge`.
    for gone in ({"families": ["f-gone"]}, {"children": {"f-gone": ["p-new"]}}):
        site.list_readers(mother=gone)
        assert day_of(site, "mother", "e-child") == DAY


def test_ages_on_the_person_and_in_the_search(site):
    from gramps.gen.lib import Attribute, AttributeType
    from gramps_webapi.api.search import get_search_indexer

    with site.database() as db:
        with DbTxn("age", db) as trans:
            person = db.get_person_from_handle("p-child")
            attribute = Attribute()
            attribute.set_type(AttributeType.AGE)
            attribute.set_value("36 years, 7 months, 10 days")
            person.add_attribute(attribute)
            db.commit_person(person, trans)
        with site.app.app_context():
            get_search_indexer(site.tree_id).reindex_full(db)
    found = site.get("member", "/api/people/p-child").get_json()["attribute_list"]
    assert found[0]["value"] == "36"
    owner = site.get("owner", "/api/people/p-child").get_json()["attribute_list"]
    assert owner[0]["value"] == "36 years, 7 months, 10 days"
    assert site.get("member", "/api/search/?query=7 months, 10 days").get_json() == []
