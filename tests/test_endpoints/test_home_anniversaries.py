"""Home's two lists, using the same reader and dates as the old event requests."""

import datetime
import json
import os
import time
from unittest.mock import patch

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.lib import Event, EventRef, EventType

from gramps_webapi.api import member_limits
from gramps_webapi.auth import modify_user
from tests.birth_date_tree import CHANGED, _add, _date, open_site
from tests.test_birth_dates_access import _add_child, _record_death, _set_birth_year

PATH = "/api/anniversaries/home/"
DAY = "2026-05-23"
URL = f"{PATH}?date={DAY}&locale=en"
UTC = datetime.timezone.utc


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock(datetime.datetime):
        instant = datetime.datetime(2026, 5, 23, 12, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(datetime, "datetime", Clock)
    return Clock


def plant(site, count=0):
    with site.database() as db, DbTxn("Home", db) as trans:

        def event(number, day, year, kind=EventType.BIRTH, month=5):
            obj = Event()
            obj.set_type(kind)
            obj.set_date_object(_date(day, month, year, False))
            return _add(db, trans, "event", obj, f"e-{number}", f"E{number:04d}")

        event(1, 23, 2010, EventType.GRADUATION)
        event(2, 23, 2026, EventType.GRADUATION)
        event(3, 23, 0, EventType.GRADUATION)
        event(4, 23, 2011, (EventType.CUSTOM, "Alternate Graduation"))
        event(5, 0, 1970)
        event(6, 0, 1970)
        event(7, 0, 1970)
        event(8, 0, 1970)
        event(9, 0, 1970, month=4)
        event(10, 0, 1970, month=6)
        for number, handle in (
            (5, "p-dead"),
            (6, "p-mother"),
            (7, "p-father"),
            (8, "p-mother"),
        ):
            person = db.get_person_from_handle(handle)
            ref = EventRef()
            ref.set_reference_handle(f"e-{number}")
            person.add_event_ref(ref)
            db.commit_person(person, trans, CHANGED)
        for number in range(count):
            if number < 110:
                event(100 + number, 0, 1950)
            else:
                event(100 + number, 23, 1950 + number % 50, EventType.GRADUATION)
    site.list_readers()


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    tree = open_site("home", 23, tmp_path_factory.mktemp("home"))
    plant(tree)
    with tree.app.app_context():
        modify_user(name="claims", person_handle="p-cousin")
    tree.list_readers(spouses=True)
    with open(tree.readers_path, encoding="utf-8") as file:
        document = json.load(file)
    document["readers"][tree.user_ids["claims"]] = {
        "person": "p-cousin",
        "families": [],
        "children": {},
        "parents": {},
        "pairs": {},
        "closed": False,
    }
    with open(tree.readers_path, "w", encoding="utf-8") as file:
        json.dump(document, file)
    return tree


def old_lists(site, user, language):
    """Port the site's filters over the two old profile=all answers."""

    def events(mask, order):
        url = (
            f"/api/events/?dates=*/5/{mask}&sort={order}&profile=all&locale={language}"
        )
        answer = site.get(user, url)
        assert answer.status_code == 200
        return answer.json

    today = []
    for event in events(23, "-date"):
        day, _, year = event["date"]["dateval"][:3]
        if (
            event["type"].lower().startswith("alternate ")
            or not day
            or not year
            or year >= 2026
        ):
            continue
        profile = event["profile"]
        today.append(
            {
                "gramps_id": event["gramps_id"],
                "year": year,
                "title": profile["summary"],
                "place": profile["place_name"] or profile["place"] or None,
                "date": profile["date"],
            }
        )

    birthdays = []
    if user != "editor":
        for event in events("*", "gramps_id"):
            if event["type"] != "Birth" or event["date"]["dateval"][:2] != [0, 5]:
                continue
            profile = event["profile"]
            subjects = [
                p["person"]
                for p in profile["participants"]["people"]
                if p["role"] in ("", "Primary", "Primär")
            ]
            living = [p for p in subjects if not p["death"].get("date")]
            if subjects and not living:
                continue
            names = []
            for p in living:
                given, surname, suffix = (
                    p[f"name_{part}"] for part in ("given", "surname", "suffix")
                )
                if given or surname or suffix:
                    names.append(
                        " ".join(filter(None, (given or "…", surname or "…", suffix)))
                    )
            birthdays.append(
                {
                    "gramps_id": event["gramps_id"],
                    "name": ", ".join(names) or profile["summary"],
                    "date": profile["date"],
                }
            )
        birthdays.sort(key=lambda row: row["name"])
    return {
        "today": today[:10],
        "birthdays": birthdays if user != "editor" else None,
        "birthdays_total": len(birthdays) if user != "editor" else None,
    }


@pytest.mark.parametrize("user", ["member", "mother", "claims", "editor"])
def test_old_lists(site, user):
    answer = site.get(user, URL + "&birthdays=all")
    assert answer.status_code == 200
    assert answer.json == old_lists(site, user, "en")
    if user != "editor":
        ids = {row["gramps_id"] for row in answer.json["birthdays"]}
        assert {"E9006", "E0006", "E0008"} <= ids
        assert not {"E0005", "E9004", "E9005"} & ids
        assert ("E9000" in ids) == (user == "member")


def test_translated_titles(site):
    answer = site.get("editor", URL.replace("locale=en", "locale=de"))
    assert answer.status_code == 200
    assert answer.json["today"] == old_lists(site, "editor", "de")["today"]


def test_cache_by_reader(site):
    answers = [site.get(user, URL) for user in ("member", "mother", "claims", "editor")]
    assert all(answer.status_code == 200 for answer in answers)
    assert len({answer.headers["ETag"] for answer in answers}) == 4
    with patch(
        "gramps_webapi.api.resources.home_anniversaries.get_db_handle",
        side_effect=AssertionError,
    ):
        for user, answer in zip(("member", "mother", "claims", "editor"), answers):
            cached = site.get(user, URL)
            assert cached.data == answer.data
            assert cached.headers["ETag"] == answer.headers["ETag"]


@pytest.mark.parametrize("day", ["2026-05-11", DAY])
def test_hidden_days(tmp_path, clock, day):
    clock.instant = datetime.datetime.fromisoformat(day + "T12:00:00+00:00")
    answers = []
    tags = []
    for number in (11, 23):
        tree = open_site(f"home_twin_{day}_{number}", number, tmp_path)
        plant(tree)
        url = f"{PATH}?date={day}&locale=en&birthdays=all"
        answer = tree.get("member", url)
        assert answer.status_code == 200
        answers.append(answer)
        # Without a tree timestamp the decorator keeps the body hash as the ETag.
        with patch(
            "gramps_webapi.api.cache.get_db_last_change_timestamp", return_value=None
        ):
            uncached = tree.get("member", url)
            assert uncached.data == answer.data
            tags.append(uncached.headers["ETag"])
    assert answers[0].data == answers[1].data
    assert tags[0] == tags[1]
    for header in ("Content-Length", "Content-Type", "Cache-Control"):
        assert answers[0].headers.get(header) == answers[1].headers.get(header)


@pytest.fixture
def fresh(tmp_path):
    return open_site(f"home_{tmp_path.name}", 23, tmp_path)


@pytest.mark.parametrize("change", ["missing", "stale", "old", "death", "link", "year"])
def test_companion(fresh, change):
    user = "mother" if change == "link" else "self"
    before = fresh.get(user, URL)
    assert before.status_code == 200
    assert "E9000" in {row["gramps_id"] for row in before.json["today"]}
    target = "E9000"
    if change == "missing":
        os.unlink(fresh.readers_path)
    elif change == "stale":
        fresh.list_readers(written_at=time.time() - 301)
    elif change == "old":
        fresh.list_readers(unproven=False)
    elif change == "death":
        _record_death(fresh, False, person="p-cousin")
        fresh.list_readers(unproven={"events": {"e-new-death": None}})
        target = "E9010"
    elif change == "link":
        _add_child(fresh, "f-home", "p-cousin", "mother")
        fresh.list_readers(unproven={"children": {"f-home": ["p-cousin"]}})
        target = "E9010"
    else:
        _set_birth_year(fresh, "e-cousin", 1890)
        fresh.list_readers(unproven={"events": {"e-cousin": 1988}})
        target = "E9010"
    after = fresh.get(user, URL + "&birthdays=all")
    assert after.status_code == 200
    assert target not in {row["gramps_id"] for row in after.json["today"]}
    assert (
        fresh.get(
            user, "/api/events/e-child" if target == "E9000" else "/api/events/e-cousin"
        ).json["date"]["dateval"][0]
        == 0
    )
    if target == "E9000":
        assert (
            fresh.get(
                user, URL, headers={"If-None-Match": before.headers["ETag"]}
            ).status_code
            == 200
        )


def test_dates_and_expiry(site, clock):
    clock.instant = datetime.datetime(2026, 5, 1, 10, tzinfo=UTC)
    for day, status in (
        ("2026-04-29", 422),
        ("2026-04-30", 200),
        ("2026-05-01", 200),
        ("2026-05-02", 200),
        ("2026-05-03", 422),
    ):
        assert site.get("member", f"{PATH}?date={day}&locale=en").status_code == status
    clock.instant += datetime.timedelta(hours=2)
    assert site.get("member", f"{PATH}?date=2026-04-30&locale=en").status_code == 422
    clock.instant -= datetime.timedelta(hours=2, microseconds=1)
    assert site.get("member", f"{PATH}?date=2026-05-02&locale=en").status_code == 422


@pytest.mark.parametrize(
    "query",
    [
        "locale=en",
        f"date={DAY}",
        "date=2026-02-30&locale=en",
        "date=20260523&locale=en",
        f"date={DAY}&locale=",
        f"date={DAY}&locale=en&birthdays=10",
        *[
            f"date={DAY}&locale=en&{extra}"
            for extra in (
                "page=1",
                "checksum=abc",
                "locale=de",
                f"date={DAY}",
                "birthdays=all&birthdays=all",
                "jwt=a&jwt=b",
            )
        ],
    ],
)
def test_bad_query(site, query):
    assert site.get("member", f"{PATH}?{query}").status_code == 422


def test_access(site):
    assert site.client.get(URL).status_code == 401
    assert site.get("guest", URL).status_code == 403
    token = site.headers["member"]["Authorization"].split()[1]
    assert site.client.get(URL + "&jwt=" + token).status_code == 200


def test_openapi(site):
    operation = site.client.get("/api/openapi.json").json["paths"][PATH]["get"]
    assert {p["name"] for p in operation["parameters"]} >= {
        "date",
        "locale",
        "birthdays",
    }
    assert "schema" in operation["responses"]["200"]["content"]["application/json"]


@pytest.fixture(scope="module")
def busy(tmp_path_factory):
    tree = open_site(
        "home_busy", 23, tmp_path_factory.mktemp("busy"), MEMBER_LIMIT_MODE="full"
    )
    plant(tree, 205)
    return tree


def counts(site):
    storage = site.app.extensions["member_reading_storage"]
    return tuple(
        storage.get(member_limits._key(site.user_ids["member"], f"{kind}:burst"))
        for kind in ("chart", "records")
    )


def test_prices(busy, clock):
    start, records = counts(busy)
    answer = busy.get("member", URL)
    assert answer.status_code == 200
    assert len(answer.json["today"]) == len(answer.json["birthdays"]) == 10
    assert counts(busy) == (start + 20, records)
    all_rows = busy.get("member", URL + "&birthdays=all")
    total = all_rows.json["birthdays_total"]
    assert total == len(all_rows.json["birthdays"]) > 100
    assert counts(busy) == (start + 30 + total, records)
    cached = busy.get("member", URL, headers={"If-None-Match": answer.headers["ETag"]})
    assert cached.status_code == 304
    assert counts(busy) == (start + 30 + total, records)
    clock.instant = datetime.datetime(2026, 1, 15, tzinfo=UTC)
    empty = busy.get("member", URL.replace(DAY, "2026-01-15"))
    assert empty.json == {"today": [], "birthdays": [], "birthdays_total": 0}
    assert counts(busy) == (start + 31 + total, records)


def test_twenty_visits(busy):
    start, records = counts(busy)
    for _ in range(20):
        assert busy.get("member", URL).status_code == 200
    assert counts(busy) == (start + 400, records)


def test_walk(busy, clock):
    clock.instant = datetime.datetime(2026, 5, 1, 10, tzinfo=UTC)
    accepted = set()
    start, records = counts(busy)
    units = 0
    for offset in range(-120, 246):
        day = clock.instant.date() + datetime.timedelta(days=offset)
        answer = busy.get("member", f"{PATH}?date={day}&locale=en&birthdays=all")
        if answer.status_code == 422:
            continue
        assert answer.status_code == 200
        accepted.add(day)
        units += max(1, len(answer.json["today"]) + len(answer.json["birthdays"]))
        ids = {row["gramps_id"] for row in answer.json["birthdays"]}
        assert ("E0009" in ids) == (day.month == 4)
        assert ("E9000" in ids) == (day.month == 5)
        assert "E0010" not in ids
    assert accepted == {
        datetime.date(2026, 4, 30),
        datetime.date(2026, 5, 1),
        datetime.date(2026, 5, 2),
    }
    assert counts(busy) == (start + units, records)
