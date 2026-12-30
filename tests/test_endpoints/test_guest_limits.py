"""A Guest who reads very much gets a short break. Nobody else is counted."""

import json
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import open_database
from gramps.gen.lib import Person, Surname

from gramps_webapi.api.guest import APP_ROUTES, GUEST_ROUTES
from gramps_webapi.api.guest_limits import (
    DAY_BREAK,
    DEFAULT_IMAGES,
    DEFAULT_PAGES,
    FREE,
    IMAGES,
    SHORT_BREAK,
    parse_limits,
)
from gramps_webapi.api.ratelimiter import (
    limiter,
    limiter_per_tree,
    limiter_per_user,
)
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, user_db
from gramps_webapi.auth.const import ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_EXAMPLE_GRAMPS_AUTH_CONFIG
from gramps_webapi.dbmanager import WebDbManager
from tests import ExampleDbSQLite

TREE = "guest_limits"
PASSWORD = "synthetic-pw"
LIMITERS = limiter, limiter_per_tree, limiter_per_user


@pytest.fixture(scope="module")
def site():
    enabled = [each.enabled for each in LIMITERS]
    ExampleDbSQLite(name=TREE)
    db = open_database(TREE, force_unlock=True)
    handles = []
    with DbTxn("Add synthetic people", db) as trans:
        for number in range(12):
            person, surname = Person(), Surname()
            surname.set_surname(f"Limitov{number}")
            person.get_primary_name().add_surname(surname)
            db.add_person(person, trans)
            handles.append(person.handle)
    db.close()
    with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_EXAMPLE_GRAMPS_AUTH_CONFIG}):
        app = create_app(
            {
                "TESTING": True,
                "RATELIMIT_ENABLED": True,
                "TREE": TREE,
                "PROXY_FIX_X_FOR": 1,
                "GUEST_LIMIT_PAGES": "6,12,18",
                "GUEST_LIMIT_IMAGES": "3,30,300",
                "GUEST_LIMIT_NETWORK_FACTOR": 2,
            },
            config_from_env=False,
        )
    client = app.test_client()
    names = {"guest": 0, "other": 0, "third": 0, "member": 1, "owner": 4}
    with app.app_context():
        user_db.create_all()
        manager = WebDbManager(name=TREE)
        for name, role in names.items():
            add_user(name, PASSWORD, role=role, tree=manager.dirname)
    tokens, ids = {}, {}
    for number, name in enumerate(names):
        answer = client.post(
            "/api/token/",
            json={"username": name, "password": PASSWORD},
            headers={"X-Forwarded-For": f"203.0.113.{100 + number}"},
        )
        tokens[name] = answer.json["access_token"]

    def get(path, name="guest", address="198.51.100.7"):
        headers = {"Authorization": f"Bearer {tokens[name]}"}
        if address:
            headers["X-Forwarded-For"] = address
        return client.get(f"/api{path}", headers=headers)

    for name in names:
        ids[name] = client.get(
            "/api/users/", headers={"Authorization": f"Bearer {tokens['owner']}"}
        ).json
    get.ids = {user["name"]: user["user_id"] for user in ids["owner"]}
    get.handles, get.app = handles, app
    yield get
    with app.app_context():
        user_db.drop_all()
    # the limiters are shared by every app of this process
    for each, before in zip(LIMITERS, enabled):
        each.enabled = before


@pytest.fixture(autouse=True)
def fresh():
    limiter.storage.reset()


def _read(site, times, **who):
    return [
        site(f"/people/{site.handles[n % 12]}", **who).status_code for n in range(times)
    ]


def test_guest_gets_a_break_and_a_plain_message(site):
    assert _read(site, 6) == [200] * 6
    answer = site(f"/people/{site.handles[0]}")
    assert answer.status_code == 429
    assert answer.json["error"] == {
        "code": 429,
        "message": "You've been looking at a lot of pages. Please take a short break.",
        "type": "guest_break",
    }
    assert 0 < int(answer.headers["Retry-After"]) <= 601
    assert answer.headers["Cache-Control"] == "no-store"
    # pictures have their own limit, and the app itself keeps working
    assert site("/media/missing/thumbnail/20").status_code == 404
    for path in ("/users/-/", "/metadata/"):
        assert site(path).status_code == 200


@pytest.mark.parametrize("name", ["member", "owner"])
def test_members_are_never_counted(site, name):
    assert _read(site, 40, name=name) == [200] * 40


def test_pictures_are_counted_apart(site):
    answers = [site("/media/missing/thumbnail/20").status_code for _ in range(4)]
    assert answers == [404, 404, 404, 429]
    assert _read(site, 1) == [200]


def test_a_list_costs_by_its_records(site):
    assert site(f"/people/?handles={','.join(site.handles)}").status_code == 200
    # 1 for the request and 2 for its 12 records
    assert _read(site, 4) == [200, 200, 200, 429]


@pytest.mark.parametrize("form", ["direct", "nested", "combined"])
def test_guest_cannot_use_own_family(site, form):
    own_family = {"name": "IsOwnFamilyOf", "values": ["I_INVENTED"]}
    chart_rule = {
        "name": "IsLessThanNthGenerationAncestorOf",
        "values": ["I_INVENTED", 2, True],
    }
    rules = {
        "direct": [own_family],
        "nested": [{"rules": [own_family]}],
        "combined": [chart_rule, own_family],
    }[form]
    query = urlencode({"rules": json.dumps({"rules": rules})})
    answer = site(f"/people/?{query}")
    assert answer.status_code == 403
    assert answer.json["error"]["message"] == "Guests cannot use this"
    assert site(f"/people/?{query}", name="member").status_code == 200


def test_the_network_limit_covers_several_accounts(site):
    assert _read(site, 6) == [200] * 6
    assert _read(site, 6, name="other") == [200] * 6
    assert _read(site, 1, name="third") == [429]
    # the same person on another network, and requests from inside the deployment
    assert _read(site, 1, name="third", address="198.51.100.8") == [200]
    limiter.storage.reset()
    for name in ("guest", "other", "third"):
        assert _read(site, 6, name=name, address=None) == [200] * 6


def test_the_storage_holds_no_address_and_no_page(site):
    _read(site, 3)
    keys = [key for key in limiter.storage.storage if "guest-reading" in key]
    assert len(keys) == 6
    for key in keys:
        assert "198.51.100" not in key
        assert not any(handle in key for handle in site.handles)


def test_the_owner_reads_totals_only(site):
    _read(site, 9)
    path = f"/guest-reading/?users={site.ids['guest']},{site.ids['other']}"
    assert site(path, name="owner").json == [
        {"user_id": site.ids["guest"], "pages": 6, "images": 0, "breaks": 1},
        {"user_id": site.ids["other"], "pages": 0, "images": 0, "breaks": 0},
    ]
    for name in ("guest", "member"):
        assert site(path, name=name).status_code == 403
    assert site("/guest-reading/", name="owner").status_code == 422
    many = ",".join(str(uuid4()) for _ in range(51))
    assert site(f"/guest-reading/?users={many}", name="owner").status_code == 422


def test_a_day_limit_says_so(site):
    storage = limiter.storage
    _read(site, 1)
    key = next(k for k in storage.storage if ":user:" in k and k.endswith("pages:day"))
    storage.incr(key, 86400, amount=50)
    answer = site(f"/people/{site.handles[0]}")
    assert (answer.status_code, answer.json["error"]["message"]) == (429, DAY_BREAK)
    assert DAY_BREAK != SHORT_BREAK


def test_a_broken_counter_does_not_close_the_site(site):
    with patch.object(limiter.storage, "get", side_effect=RuntimeError):
        assert _read(site, 1) == [200]
    with patch.object(limiter.storage, "incr", side_effect=RuntimeError):
        assert _read(site, 1) == [200]


def test_every_guest_route_is_counted_or_free():
    assert IMAGES <= GUEST_ROUTES.keys()
    assert FREE - APP_ROUTES <= GUEST_ROUTES.keys()
    counted = GUEST_ROUTES.keys() - FREE - IMAGES
    assert {"api.person", "api.people", "api.relation", "api.search"} <= counted


@pytest.mark.parametrize("value", ["", "1,2", "3,2,1", "0,1,2", "a,b,c", "1,2,3,4"])
def test_limits_must_rise(value):
    with pytest.raises(ValueError):
        parse_limits(value)


def test_defaults_leave_room_for_a_busy_evening():
    burst, hour, day = parse_limits(DEFAULT_PAGES)
    # a new person page of 6 units every 15 seconds, for three hours
    assert (burst, hour, day) >= (240, 1440, 4320) and hour >= 1440 and day >= 4320
    assert parse_limits(DEFAULT_IMAGES)[0] >= burst
