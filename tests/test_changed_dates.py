"""A record whose date was changed since is a changed record, whatever kind of date it is.

Gramps' own comparison finds two dates equal if calendar, modifier, quality and typed
words are the same, even if day, month and year differ.
"""

from __future__ import annotations

import copy
import json

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import import_as_dict
from gramps.gen.lib import Address, Date, Event, EventType
from gramps.gen.lib.json_utils import object_to_dict
from gramps.gen.user import User

from gramps_webapi.api.tasks import old_unchanged

from .birth_date_tree import open_site

WEDDING = "/api/events/e-wedding"
# (modifier, quality, calendar, newyear, value, text)
DATES = {
    "plain": (0, 0, 0, 0, (21, 6, 2014, False), ""),
    "month": (0, 0, 0, 0, (0, 6, 2014, False), ""),
    "year": (0, 0, 0, 0, (0, 0, 2014, False), ""),
    "none": (0, 0, 0, 0, (0, 0, 0, False), ""),
    "words beside": (0, 0, 0, 0, (21, 6, 2014, False), "midsummer"),
    "words only": (6, 0, 0, 0, (0, 0, 0, False), "a sunny day"),
    "about": (3, 1, 0, 0, (0, 6, 1814, False), ""),
    "before": (1, 0, 0, 0, (1, 6, 1814, False), ""),
    "from": (7, 0, 0, 0, (1, 6, 1814, False), ""),
    "range": (4, 0, 0, 0, (1, 6, 1814, False, 3, 7, 1815, False), ""),
    "span": (5, 2, 0, 0, (0, 6, 1814, False, 0, 0, 1815, False), ""),
    "Julian": (0, 0, 1, 0, (4, 5, 1714, False), ""),
    "dual": (0, 0, 1, 0, (4, 2, 1714, True), ""),
    "new year in March": (0, 0, 1, 2, (4, 2, 1714, False), ""),
    "Hebrew": (0, 0, 2, 0, (5, 9, 5750, False), ""),
    "French": (0, 0, 3, 0, (5, 9, 8, False), ""),
    "Persian": (0, 0, 4, 0, (5, 9, 1370, False), ""),
    "Islamic": (0, 0, 5, 0, (5, 9, 1420, False), ""),
    "Swedish": (0, 0, 6, 0, (5, 9, 1710, False), ""),
    "before our era": (0, 0, 0, 0, (0, 0, -44, False), ""),
}


def make_date(name):
    modifier, quality, calendar, newyear, value, text = DATES[name]
    date = Date()
    if modifier == Date.MOD_TEXTONLY:
        date.set_as_text(text)
    elif any(value):
        date.set(quality, modifier, calendar, value, text, newyear)
    return date


@pytest.fixture(scope="module", name="site")
def fixture_site(tmp_path_factory):
    site = open_site("changed_dates", 23, tmp_path_factory.mktemp("dates"))
    with site.database() as db, DbTxn("odd dates", db) as trans:
        for number, name in enumerate(DATES):
            event = Event()
            event.set_handle(f"odd{number}")
            event.set_gramps_id(f"ODD{number:02d}")
            event.set_type(EventType.RESIDENCE)
            event.set_date_object(make_date(name))
            db.add_event(event, trans)
        person = db.get_person_from_handle("p-dead")
        address = Address()
        address.set_date_object(make_date("span"))
        person.add_address(address)
        db.commit_person(person, trans)
    return site


@pytest.fixture(params=["full", "month"], autouse=True)
def fixture_setting(request, site, monkeypatch):
    """The rule about changed records does not depend on the birth dates."""
    monkeypatch.setitem(site.app.config, "LIVING_BIRTH_DATES", request.param)


def test_an_unchanged_record_is_unchanged(site, tmp_path):
    """As the server stores it, as JSON from an answer, and after a way through Gramps XML."""
    export = tmp_path / "export.gramps"
    export.write_bytes(
        site.get("owner", "/api/exporters/gramps/file?compress=0").get_data()
    )
    copied = import_as_dict(str(export), User())
    with site.database() as db:
        checked = 0
        for number, name in enumerate(DATES):
            stored = object_to_dict(db.get_event_from_handle(f"odd{number}"))
            assert old_unchanged(db, "Event", f"odd{number}", stored), name
            as_json = json.loads(json.dumps(stored))
            assert old_unchanged(db, "Event", f"odd{number}", as_json), name
            # what the file keeps of a date, and what not, is up to Gramps
            exported = object_to_dict(copied.get_event_from_handle(f"odd{number}"))
            if exported["date"]["dateval"] == stored["date"]["dateval"]:
                checked += 1
                assert old_unchanged(db, "Event", f"odd{number}", exported), name
        assert checked >= len(DATES) - 3
        for class_name, iterate in (
            ("Person", db.iter_people),
            ("Family", db.iter_families),
        ):
            for obj in iterate():
                as_json = json.loads(json.dumps(object_to_dict(obj)))
                assert old_unchanged(db, class_name, obj.handle, as_json)


def test_each_other_number_is_a_change(site):
    with site.database() as db:
        for number, name in enumerate(DATES):
            stored = object_to_dict(db.get_event_from_handle(f"odd{number}"))
            for place, value in enumerate(stored["date"]["dateval"]):
                old = copy.deepcopy(stored)
                old["date"]["dateval"] = list(old["date"]["dateval"])
                old["date"]["dateval"][place] = (
                    not value if isinstance(value, bool) else value + 1
                )
                assert not old_unchanged(db, "Event", f"odd{number}", old), (
                    name,
                    place,
                )
        person = object_to_dict(db.get_person_from_handle("p-dead"))
        person["address_list"][0]["date"]["dateval"] = [
            0,
            6,
            1814,
            False,
            0,
            0,
            1816,
            False,
        ]
        assert not old_unchanged(db, "Person", "p-dead", person)


def _change(site, **changes):
    page = site.get("editor", WEDDING).get_json()
    page["date"].update(changes.pop("date", {}))
    page.update(changes)
    answer = site.client.put(WEDDING, json=page, headers=site.headers["editor"])
    assert answer.status_code == 200
    history = site.get(
        "editor", "/api/transactions/history/?sort=-id&pagesize=1&page=1"
    )
    return answer.get_json(), history.get_json()[0]["id"]


def _day(site):
    return site.get("owner", WEDDING).get_json()["date"]["dateval"][0]


def test_an_old_undo_does_not_bring_an_old_date_back(site):
    _, described = _change(
        site, description="first", date={"dateval": [21, 6, 2014, False]}
    )
    _change(site, date={"dateval": [22, 6, 2014, False]})
    undo = f"/api/transactions/history/{described}/undo"
    # the preview says what the undo then does
    preview = site.get("editor", undo).get_json()
    assert preview["can_undo_without_force"] is False
    assert preview["conflicts"][0]["conflict_type"] == "object_changed"
    answer = site.post("editor", undo)
    assert answer.status_code == 409
    conflict = answer.get_json()["error"]["conflicts"][0]
    assert conflict["conflict_type"] == "object_changed"
    assert conflict["handle"] == "e-wedding"
    assert _day(site) == 22
    # an admin who means it
    assert site.post("editor", f"{undo}?force=1").status_code == 200
    _change(site, date={"dateval": [21, 6, 2014, False]})


def test_undo_and_redo_still_work(site):
    _change(site, date={"dateval": [21, 6, 2014, False]})
    done, number = _change(site, date={"dateval": [25, 6, 2014, False]})
    undo = f"/api/transactions/history/{number}/undo"
    assert site.get("editor", undo).get_json()["can_undo_without_force"] is True
    assert site.post("editor", undo).status_code == 200
    assert _day(site) != 25
    assert site.post("editor", "/api/transactions/", json=done).status_code == 200
    assert _day(site) == 25


def test_a_stale_transaction_is_refused(site):
    _change(site, date={"dateval": [21, 6, 2014, False]})
    stale = json.loads(site.stored("event", "e-wedding"))
    _change(site, date={"dateval": [22, 6, 2014, False]})
    item = {
        "type": "update",
        "_class": "Event",
        "handle": "e-wedding",
        "old": stale,
        "new": {**stale, "description": "stale"},
    }
    assert site.post("editor", "/api/transactions/", json=[item]).status_code == 400
    assert _day(site) == 22
    # Gramps Web Sync forces, after its user has seen the differences
    answer = site.post("editor", "/api/transactions/?force=1&background=1", json=[item])
    assert answer.status_code == 200
    assert _day(site) == 21
