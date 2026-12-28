"""Home's short route gives each relative the days that the birth date rule gives them, and no other day.

Two branches meet here: the route and its price, and the rule about the days that somebody typed or may see.
"""

import datetime
import json
import time

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.lib import Date

from .birth_date_tree import YEAR, open_site

DAY = 23
SOMEBODY = ("member", "claims", "contributor")


@pytest.fixture(name="today")
def fixture_today():
    return datetime.datetime.now(datetime.timezone.utc).date()


@pytest.fixture(name="site")
def fixture_site(tmp_path_factory):
    folder = tmp_path_factory.mktemp("home")
    return open_site(
        f"birthdays_{folder.name}", DAY, folder, MEMBER_LIMIT_MODE="extreme"
    )


def born_today(site, today, *events, message="ft-apply-1"):
    """Somebody writes the birth date, as the server does it for a suggestion."""
    with site.database() as db, DbTxn(message, db) as trans:
        for handle in events:
            event = db.get_event_from_handle(handle)
            date = Date()
            date.set(value=(today.day, today.month, YEAR, False))
            event.set_date_object(date)
            db.commit_event(event, trans)


def home(site, user, today):
    """Which of the events stand under today, and which only in the list of the month."""
    answer = site.get(
        user, f"/api/anniversaries/home/?date={today}&locale=en&birthdays=all"
    )
    assert answer.status_code == 200, answer.get_data(as_text=True)
    body = answer.get_json()
    ids = {
        list_: {row["gramps_id"] for row in body[list_] or ()}
        for list_ in ("today", "birthdays")
    }
    return ids["today"], ids["birthdays"], answer


def gramps_id(site, handle):
    with site.database() as db:
        return db.get_event_from_handle(handle).gramps_id


def typed(*changes, event="e-cousin", person="p-cousin"):
    return {"claims": {event: {"person": person, "changes": list(changes)}}}


def test_the_author_reads_the_day_that_they_typed(site, today):
    cousin = gramps_id(site, "e-cousin")
    born_today(site, today, "e-cousin")
    site.list_readers()
    for user in SOMEBODY:
        day, month, _ = home(site, user, today)
        assert cousin not in day and cousin in month, user
    time.sleep(1.05)
    site.list_readers(typed=typed("ft-apply-1"))
    tags = set()
    for user in SOMEBODY:
        day, month, answer = home(site, user, today)
        assert (cousin in day) is (user == "claims")
        assert (cousin in month) is (user != "claims")
        tags.add(answer.headers["ETag"])
    # the two others share an answer, and the author's has another name
    assert len(tags) == 2
    # Somebody else writes the same day again after another one: it is theirs now.
    with site.database() as db, DbTxn("somebody else", db) as trans:
        event = db.get_event_from_handle("e-cousin")
        date = Date()
        date.set(value=(0, today.month, YEAR, False))
        event.set_date_object(date)
        db.commit_event(event, trans)
    born_today(site, today, "e-cousin", message="somebody else")
    day, month, _ = home(site, "claims", today)
    assert cousin not in day and cousin in month


def test_a_parent_and_the_person_by_the_new_list(site, today):
    child = gramps_id(site, "e-child")
    born_today(site, today, "e-child")
    time.sleep(1.05)

    def sees(user):
        day, month, _ = home(site, user, today)
        assert (child in day) is not (child in month)
        return child in day

    site.list_readers()
    assert sees("mother") and sees("self") and not sees("member")
    # The mother is new in the family, and nobody vouches for that.
    site.list_readers(unproven={"parents": {"f-home": ["p-mother"]}})
    assert not sees("mother") and sees("self")
    # Her husband is. She was there before and keeps the child.
    site.list_readers(unproven={"parents": {"f-home": ["p-father"]}})
    assert sees("mother")
    # A list of the version before does not know single parents, and an old one says nothing.
    with open(site.readers_path, encoding="utf-8") as file:
        document = json.load(file)
    for change in ({"version": 1}, {"written_at": time.time() - 301}):
        with open(site.readers_path, "w", encoding="utf-8") as file:
            json.dump(document | change, file)
        assert not sees("mother") and not sees("self"), change


def test_the_price_is_the_rows_whatever_the_history_costs(site, today):
    """The rule asks the tree's history for each typed birth. That is the server's work, not the reader's."""
    storage = site.app.extensions["member_reading_storage"]

    def price(user, headers=None):
        key = f"member-reading:{site.user_ids[user]}:chart:day"
        before = storage.get(key)
        answer = site.get(
            user,
            f"/api/anniversaries/home/?date={today}&locale=en&birthdays=all",
            headers=headers or {},
        )
        body = answer.get_json()
        rows = len(body["today"]) + len(body["birthdays"])
        return storage.get(key) - before, rows

    born_today(site, today, "e-cousin", "e-child")
    time.sleep(1.05)
    for changes in ((), ("ft-apply-1",)):
        site.list_readers(typed=typed(*changes))
        paid, rows = price("claims")
        assert paid == max(1, rows) and rows >= 2
        assert price("member")[0] == paid
    # the companion's own sign-in beside the reader's changes neither the days nor this price
    header = {"X-Companion-Authorization": site.headers["owner"]["Authorization"]}
    assert price("claims", header)[0] == paid
