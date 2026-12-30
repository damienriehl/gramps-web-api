"""Short lists preserve the bytes and access rules of full-object lists."""

import json

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.lib import Date, Event, EventRef, EventType, Media, MediaRef

from gramps_webapi.api.member_limits import LIGHT_FIELDS
from gramps_webapi.api.resources.base import GrampsObjectsResource

from ..birth_date_tree import CHANGED, open_site

NAME_KEYS = (
    "handle,gramps_id,primary_name,alternate_names,death_ref_index,event_ref_list"
)
EVENT_KEYS = "date,handle,place,type"
LISTS = [
    (endpoint.removeprefix("api."), keys)
    for endpoint, sets in LIGHT_FIELDS.items()
    for keys in sets
] + [("people", NAME_KEYS)]
ROLES = ("owner", "editor", "member", "self", "guest")


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    api = open_site("Short lists", 23, tmp_path_factory.mktemp("short-lists"))
    with api.database() as db, DbTxn("Plant private links", db) as txn:
        hidden = db.get_event_from_handle("e-dead")
        hidden.set_privacy(True)
        db.commit_event(hidden, txn, CHANGED)
        place = db.get_place_from_handle("pl-town")
        place.set_privacy(True)
        db.commit_place(place, txn, CHANGED)
        family = db.get_family_from_handle("f-home")
        family.get_child_ref_list()[0].set_privacy(True)
        db.commit_family(family, txn, CHANGED)
        father = db.get_person_from_handle("p-father")
        father.set_privacy(True)
        db.commit_person(father, txn, CHANGED)

        death = Event()
        death.set_handle("e-recent")
        death.set_gramps_id("E9999")
        death.set_type(EventType.DEATH)
        death.set_date_object(Date(2025, 2, 3))
        db.add_event(death, txn)
        child = db.get_person_from_handle("p-child")
        child.get_primary_name().set_first_name("Véllune")
        ref = EventRef()
        ref.set_reference_handle(death.handle)
        child.set_death_ref(ref)
        child.get_alternate_names()[0].set_privacy(True)
        media = Media()
        media.set_handle("m-invented")
        media.set_path("invented.png")
        db.add_media(media, txn)
        for rectangle in (None, (10, 20, 30, 40)):
            media_ref = MediaRef()
            media_ref.set_reference_handle(media.handle)
            if rectangle:
                media_ref.set_rectangle(rectangle)
                media_ref.set_privacy(True)
            child.add_media_reference(media_ref)
        db.commit_person(child, txn, CHANGED)
    api.list_readers(unproven={"events": {"e-recent": None}})
    return api


@pytest.fixture
def guest_lists(monkeypatch):
    # Exercise the restricted database behind the Guest route allowlist.
    monkeypatch.setattr("gramps_webapi.api.guest.is_guest_request", lambda: False)


def compare(site, role, endpoint, keys, **params):
    query = {"keys": keys, **params}
    url = f"/api/{endpoint}/"
    short = site.get(role, url, query_string=query)
    full = site.get(role, url, query_string={**query, "keys": keys + ",change"})
    assert short.status_code == full.status_code == 200
    assert short.headers["X-Total-Count"] == full.headers["X-Total-Count"]
    rows = full.get_json()
    for row in rows:
        del row["change"]
    assert short.data == json.dumps(rows, sort_keys=True, ensure_ascii=False).encode()
    assert (
        short.headers["ETag"] == site.get(role, url, query_string=query).headers["ETag"]
    )


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("endpoint,keys", LISTS)
def test_list_bytes(site, guest_lists, role, endpoint, keys):
    compare(site, role, endpoint, keys)


@pytest.mark.parametrize(
    "params",
    [
        {"sort": "-gramps_id"},
        {"sort": "place"},
        {"sort": "date,-gramps_id", "page": 2, "pagesize": 3},
        {"sort": "-gramps_id", "page": 2, "pagesize": 3},
        {"page": 99, "pagesize": 2},
        {"handles": "e-death,e-gone,e-dead,e-death,e-child"},
        {"gramps_id": "E9999"},
        {"rules": '{"rules":[{"name":"HasType","values":["Birth"]}]}'},
    ],
)
def test_list_options(site, guest_lists, params):
    compare(site, "guest", "events", EVENT_KEYS, **params)


def test_owner_answer_is_not_shared_with_guest(site, monkeypatch):
    query = {"keys": NAME_KEYS, "handles": "p-dead,p-child,p-father"}
    owner = site.get("owner", "/api/people/", query_string=query)

    def reject_read(*args, **kwargs):
        pytest.fail("The second Owner request should use the saved answer")

    with monkeypatch.context() as cache_hit:
        cache_hit.setattr("gramps_webapi.api.resources.base.get_db_handle", reject_read)
        again = site.get("owner", "/api/people/", query_string=query)
    assert (again.data, again.headers["ETag"]) == (owner.data, owner.headers["ETag"])

    guest = site.get("guest", "/api/people/", query_string=query)
    assert owner.status_code == guest.status_code == 200
    assert owner.headers["ETag"] != guest.headers["ETag"]
    assert b"p-father" in owner.data and b"p-father" not in guest.data
    assert b"e-dead" in owner.data and b"e-dead" not in guest.data
    assert owner.get_json()[0]["death_ref_index"] == 1
    assert guest.get_json()[0]["death_ref_index"] == 0
    assert guest.get_json()[0]["event_ref_list"][0]["ref"] == "e-death"
    assert guest.get_json()[1]["alternate_names"] == []
    assert site.get("guest", f"/api/people/?keys={NAME_KEYS}").status_code == 403


def test_birth_day_access(site):
    url = f"/api/events/?keys={EVENT_KEYS}&handles=e-child"
    for role, day in zip(ROLES, (23, 23, 0, 23, 0)):
        response = site.get(role, url)
        assert response.status_code == 200
        row = response.get_json()[0]
        assert row["date"]["dateval"][0] == day
        assert row["place"] == ("" if role == "guest" else "pl-town")


def test_only_exact_plain_lists_skip_full_objects(site, monkeypatch):
    full_object = GrampsObjectsResource.full_object
    calls = []

    def record(self, obj, args, **kwargs):
        calls.append(obj.handle)
        return full_object(self, obj, args, **kwargs)

    monkeypatch.setattr(GrampsObjectsResource, "full_object", record)
    for extras in (
        "&keys=change",
        "&locale=en",
        "&date_format=0",
        "&filemissing=false",
        "&profile=self",
        "&extend=place",
        "&dates=1987/5/*",
        '&rules={"rules":[{"name":"HasType","values":["Birth"]}]}',
    ):
        calls.clear()
        keys = EVENT_KEYS + ",change" if extras == "&keys=change" else EVENT_KEYS
        query = "" if extras == "&keys=change" else extras
        response = site.get("owner", f"/api/events/?keys={keys}&sort=change{query}")
        assert response.status_code == 200
        assert calls
    calls.clear()
    response = site.get(
        "owner", f"/api/events/?keys={EVENT_KEYS}&sort=change&page=1&pagesize=1"
    )
    assert response.status_code == 200
    assert not calls
