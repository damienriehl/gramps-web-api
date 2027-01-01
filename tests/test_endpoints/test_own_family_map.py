"""Own-family map reads against an invented SQLite tree."""

import json
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from flask_jwt_extended import create_access_token
from gramps.gen.db import DbTxn
from gramps.gen.db.generic import DbGeneric
from gramps.gen.lib import (
    Attribute,
    ChildRef,
    Event,
    EventRef,
    Family,
    Media,
    Person,
    PersonRef,
    Place,
    PlaceRef,
)

from gramps_webapi.api.access import AccessPolicy
from gramps_webapi.api.cache import request_cache
from gramps_webapi.api.member_limits import storage
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, get_guid, user_db
from gramps_webapi.auth.const import (
    CLAIM_LIMITED_SCOPE,
    ROLE_GUEST,
    ROLE_MEMBER,
    ROLE_OWNER,
    SCOPE_CREATE_OWNER,
)
from gramps_webapi.dbmanager import WebDbManager

MAP = {
    "people": "/api/people/?keys=handle,event_ref_list,family_list,parent_family_list",
    "families": "/api/families/?keys=handle,father_handle,mother_handle,child_ref_list,event_ref_list",
    "events": "/api/events/?keys=date,handle,place,type",
    "coordinates": "/api/places/coordinates/",
}
MEDIA_RULE = json.dumps(
    {"rules": [{"name": "HasAttribute", "values": ["map:bounds", "*"], "regex": True}]}
)
RULE = json.dumps({"rules": [{"name": "IsOwnFamilyOf", "values": ["I_root"]}]})


def _event_ref(handle):
    ref = EventRef()
    ref.ref = handle
    return ref


def _add(db, txn, kind, handle, private=False):
    obj = kind()
    obj.handle = handle
    prefix = "I" if kind is Person else kind.__name__[0]
    obj.gramps_id = f"{prefix}_{handle}"
    obj.set_privacy(private)
    db.method("add_%s", kind.__name__)(obj, txn)
    return obj


def populate(db, unrelated=0):
    """Build one family branch and optional unrelated groups for timing."""
    with DbTxn("Add invented map records", db, batch=True) as txn:
        for handle, place in {
            "own": "pin",
            "shared": "pin",
            "partner": "other_pin",
            "outside": "outside_pin",
            "private_event": "private_event_pin",
            "private_place_event": "private_pin",
            "private_person_event": "outside_pin",
            "child_only": "outside_pin",
        }.items():
            event = _add(db, txn, Event, handle, private=handle == "private_event")
            event.place = place
            db.commit_event(event, txn)

        for handle in (
            "pin",
            "other_pin",
            "outside_pin",
            "private_event_pin",
            "private_pin",
            "unused",
        ):
            place = _add(db, txn, Place, handle, private=handle == "private_pin")
            place.get_name().set_value(f"Invented {handle}")
            place.lat, place.long = "42.0", "-70.0"
            if handle == "pin":
                parent = PlaceRef()
                parent.ref = "unused"
                place.add_placeref(parent)
            db.commit_place(place, txn)

        people = {}
        for handle, refs in {
            "root": ("own", "shared", "private_event", "private_place_event"),
            "child": (),
            "grandchild": (),
            "outside_parent": ("outside", "shared"),
            "outside_child": ("outside",),
            "hidden": ("private_person_event",),
        }.items():
            person = people[handle] = _add(
                db, txn, Person, handle, private=handle == "hidden"
            )
            for ref in refs:
                person.add_event_ref(_event_ref(ref))

        association = PersonRef()
        association.ref = "outside_parent"
        people["root"].add_person_ref(association)

        for handle, father, mother, children, events in (
            ("first", "root", None, ("child", "hidden"), ()),
            ("second", "child", "outside_parent", ("grandchild",), ("partner",)),
            ("third", "grandchild", None, ("outside_child",), ()),
            (
                "child_only_family",
                "outside_parent",
                None,
                ("grandchild",),
                ("child_only",),
            ),
        ):
            family = _add(db, txn, Family, handle)
            family.father_handle, family.mother_handle = father, mother
            for partner in filter(None, (father, mother)):
                people[partner].add_family_handle(handle)
            for child in children:
                ref = ChildRef()
                ref.ref = child
                family.add_child_ref(ref)
                people[child].add_parent_family_handle(handle)
            for event in events:
                family.add_event_ref(_event_ref(event))
            db.commit_family(family, txn)
        for person in people.values():
            db.commit_person(person, txn)

        media = _add(db, txn, Media, "shared_layer")
        attr = Attribute()
        attr.set_type("map:bounds")
        attr.set_value("0,0,1,1")
        media.add_attribute(attr)
        db.commit_media(media, txn, change_time=1)

        for group in range(unrelated):
            suffix = f"bulk{group:04}"
            place = _add(db, txn, Place, suffix)
            place.get_name().set_value(f"Invented {suffix}")
            place.lat, place.long = "42.0", "-70.0"
            db.commit_place(place, txn)
            event = _add(db, txn, Event, suffix)
            event.place = place.handle
            db.commit_event(event, txn)
            father, child = (
                _add(db, txn, Person, f"{relation}{suffix}")
                for relation in ("father", "child")
            )
            family = _add(db, txn, Family, suffix)
            family.father_handle = father.handle
            ref = ChildRef()
            ref.ref = child.handle
            family.add_child_ref(ref)
            family.add_event_ref(_event_ref(event.handle))
            father.add_family_handle(family.handle)
            child.add_parent_family_handle(family.handle)
            child.add_event_ref(_event_ref(event.handle))
            db.commit_family(family, txn)
            db.commit_person(father, txn)
            db.commit_person(child, txn)


def make_site(tmp_path, unrelated=0):
    manager = WebDbManager(name=f"invented_map_{unrelated}", create_if_missing=True)
    db = manager.get_db().db
    try:
        populate(db, unrelated)
    finally:
        db.close()
    app = create_app(
        {
            "TREE": manager.name,
            "SECRET_KEY": "invented-map-test-signing-material",
            "USER_DB_URI": "sqlite://",
            "MEMBER_READING_STATE_PATH": str(tmp_path / "reading.sqlite"),
            "TESTING": True,
            "RATELIMIT_ENABLED": False,
            "MEMBER_LIMIT_MODE": "extreme",
            "REQUEST_CACHE_CONFIG": {"CACHE_TYPE": "SimpleCache"},
        },
        config_from_env=False,
    )
    client = app.test_client()
    headers = {}
    with app.app_context():
        user_db.create_all()
        for name, role in (
            ("guest", ROLE_GUEST),
            ("member", ROLE_MEMBER),
            ("owner", ROLE_OWNER),
        ):
            add_user(name, "invented-password", role=role, tree=manager.dirname)
        account = str(get_guid("member"))
        limited = create_access_token(
            account, additional_claims={CLAIM_LIMITED_SCOPE: SCOPE_CREATE_OWNER}
        )
        headers["limited"] = {"Authorization": f"Bearer {limited}"}
    for name in ("guest", "member", "owner"):
        response = client.post(
            "/api/token/", json={"username": name, "password": "invented-password"}
        )
        assert response.status_code == 200, response.json
        headers[name] = {"Authorization": f"Bearer {response.json['access_token']}"}
    return client, app, headers, account


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    return make_site(tmp_path_factory.mktemp("own-family-map"))


def read(site, route, scope="I_root", who="member", **query):
    url = MAP.get(route, route)
    if scope is not None:
        query["own_family"] = scope
    query_string = "&".join((url.partition("?")[2], urlencode(query))).strip("&")
    return site[0].get(
        url.partition("?")[0], headers=site[2][who], query_string=query_string
    )


def test_scope_graph_and_shared_event(site):
    people = read(site, "people")
    families = read(site, "families")
    events = read(site, "events")
    coords = read(site, "coordinates")
    for response in (people, families, events, coords):
        assert response.status_code == 200, response.json
    assert int(people.headers["X-Total-Count"]) == 4
    assert {row["handle"] for row in people.json} == {
        "root",
        "child",
        "grandchild",
        "hidden",
    }
    assert {row["handle"] for row in people.json} == {
        row["handle"] for row in read(site, "/api/people/", scope=None, rules=RULE).json
    }
    grandchild = next(row for row in people.json if row["handle"] == "grandchild")
    assert grandchild["parent_family_list"] == ["second"]
    groups = {row["handle"]: row for row in families.json}
    assert groups.keys() == {"first", "second", "third"}
    assert not groups["second"]["mother_handle"]
    assert {ref["ref"] for ref in groups["second"]["event_ref_list"]} == {"partner"}
    assert not groups["third"]["child_ref_list"]
    assert [row["handle"] for row in events.json].count("shared") == 1
    assert {row["handle"] for row in events.json} == {
        "own",
        "partner",
        "private_event",
        "private_place_event",
        "private_person_event",
        "shared",
    }
    assert {row["handle"] for row in coords.json} == {
        "pin",
        "other_pin",
        "private_pin",
        "private_event_pin",
        "outside_pin",
    }


@pytest.mark.parametrize("route", MAP)
def test_guest_and_limited_are_refused_even_after_member_read(site, route):
    assert read(site, route).status_code == 200
    for account in ("guest", "limited"):
        query = {"handles": "root"} if route != "coordinates" else {}
        assert read(site, route, who=account, **query).status_code == 403


@pytest.mark.parametrize("route", MAP)
def test_unknown_and_hidden_start_are_indistinguishable(site, route):
    policy = AccessPolicy(view_private=False, full_birth_dates=True)
    with patch("gramps_webapi.api.util.request_policy", return_value=policy):
        unknown = read(site, route, scope="I_unknown")
        hidden = read(site, route, scope="I_hidden")
    assert hidden.status_code == unknown.status_code == 200
    assert hidden.data == unknown.data
    assert hidden.json == unknown.json == []
    assert hidden.headers.get("X-Total-Count") == unknown.headers.get("X-Total-Count")
    if route != "coordinates":
        assert hidden.headers["X-Total-Count"] == "0"


def test_privacy_and_no_response_reuse_between_accounts(site):
    for route in MAP:
        assert read(site, route, who="owner").status_code == 200
    policy = AccessPolicy(view_private=False, full_birth_dates=True)
    with patch("gramps_webapi.api.util.request_policy", return_value=policy):
        people, families, events, coords = (read(site, route) for route in MAP)
        assert read(site, "events", gramps_id="E_private_event").json == []
    assert people.headers["X-Total-Count"] == "3"
    assert {row["handle"] for row in people.json} == {"root", "child", "grandchild"}
    assert {ref["ref"] for row in families.json for ref in row["child_ref_list"]} == {
        "child",
        "grandchild",
    }
    assert events.headers["X-Total-Count"] == "4"
    visible = {row["handle"]: row["place"] for row in events.json}
    assert visible == {
        "own": "pin",
        "partner": "other_pin",
        "private_place_event": "",
        "shared": "pin",
    }
    assert {row["handle"] for row in coords.json} == {"pin", "other_pin"}
    assert b"private_event" not in people.data


@pytest.mark.parametrize("route", MAP)
def test_scoped_responses_are_private_and_not_stored(site, route):
    response = read(site, route)
    assert response.status_code == 200
    assert response.cache_control.private
    assert response.cache_control.no_store
    assert response.get_etag() == (None, None)


@pytest.mark.parametrize("use_saved_name", [True, False])
def test_saved_family_rule_list_uses_current_definition(
    site, tmp_path, monkeypatch, use_saved_name
):
    from gramps_webapi.api.resources import filters as api_filters

    path = str(tmp_path / "filters.xml")
    monkeypatch.setattr(api_filters.filters, "CUSTOM_FILTERS", path)
    name = "Veluna's branch"

    def save(root):
        saved = api_filters.filters.FilterList(path)
        saved.add(
            "Person",
            api_filters.build_filter(
                {"name": name, "rules": [{"name": "IsOwnFamilyOf", "values": [root]}]},
                "Person",
            ),
        )
        saved.save()

    reference = {"name": "MatchesFilter", "values": [name]}
    query = (
        {"filter": name}
        if use_saved_name
        else {"rules": json.dumps({"rules": [reference]})}
    )

    def read_list():
        return read(site, "people", scope=None, **query)

    def handles(response):
        assert response.status_code == 200
        return {row["handle"] for row in response.json}

    with site[1].app_context():
        request_cache.clear()
    save("I_root")
    before = read_list()
    assert "root" in handles(before)
    save("I_outside_parent")
    after = read_list()
    with site[1].app_context():
        request_cache.clear()
    expected = read_list()
    assert "outside_parent" in handles(expected)
    assert handles(after) == handles(expected)
    assert after.data == expected.data
    assert after.headers.get("X-Total-Count") == expected.headers.get("X-Total-Count")
    assert after.get_etag() == expected.get_etag()
    assert after.get_etag() != before.get_etag()


def test_saved_rules_are_loaded_for_the_scoped_request(site, tmp_path, monkeypatch):
    from gramps_webapi.api.resources import filters as api_filters

    path = str(tmp_path / "filters.xml")
    monkeypatch.setattr(api_filters.filters, "CUSTOM_FILTERS", path)
    saved = api_filters.filters.FilterList(path)
    saved.add(
        "Person",
        api_filters.build_filter(
            {"name": "map", "rules": [{"name": "MatchIdOf", "values": ["I_child"]}]},
            "Person",
        ),
    )
    saved.save()

    def refuse_global_reload():
        pytest.fail("Scoped reads must not use the process-wide saved rules")

    monkeypatch.setattr(
        api_filters.filters, "reload_custom_filters", refuse_global_reload
    )
    response = read(site, "people", filter="map")
    assert response.status_code == 200, response.json
    assert response.headers["X-Total-Count"] == "1"
    assert [row["handle"] for row in response.json] == ["child"]


def test_scoped_rules_cannot_reference_the_process_wide_registry(
    site, tmp_path, monkeypatch
):
    from gramps_webapi.api.resources import filters as api_filters

    path = str(tmp_path / "filters.xml")
    monkeypatch.setattr(api_filters.filters, "CUSTOM_FILTERS", path)
    rule = {"name": "MatchesFilter", "values": ["inner"]}
    saved = api_filters.filters.FilterList(path)
    saved.add(
        "Person", api_filters.build_filter({"name": "outer", "rules": [rule]}, "Person")
    )
    saved.save()

    for query in ({"filter": "outer"}, {"rules": json.dumps({"rules": [rule]})}):
        response = read(site, "people", **query)
        assert response.status_code == 422
        assert "reference other saved filters" in response.json["error"]["message"]


def test_intersection_before_filters_sort_paging_and_count(site):
    rules = json.dumps(
        {"rules": [{"name": "MatchesQuery", "values": ["gramps_id != 'E_partner'"]}]}
    )
    response = read(site, "events", rules=rules, sort="-gramps_id", page=2, pagesize=1)
    assert response.status_code == 200, response.json
    assert response.headers["X-Total-Count"] == "5"
    assert [row["handle"] for row in response.json] == ["private_place_event"]
    response = read(site, "events", handles="outside,shared,own", page=2, pagesize=1)
    assert response.headers["X-Total-Count"] == "2"
    assert [row["handle"] for row in response.json] == ["own"]
    assert read(site, "events", gramps_id="E_outside").json == []
    assert read(site, "events", gramps_id="E_own").json[0]["handle"] == "own"


def test_expansions_cannot_return_outside_people(site):
    for query in (
        {"profile": "self"},
        {"profile": ""},
        {"backlinks": "true"},
        {"extend": "all"},
    ):
        assert read(site, "events", **query).status_code == 422
    response = read(
        site,
        "/api/events/",
        keys="handle,extended",
        extend="tag_list",
        handles="shared,outside",
    )
    assert response.status_code == 200, response.json
    assert [row["handle"] for row in response.json] == ["shared"]
    response = read(site, "/api/people/", keys="handle,person_ref_list", handles="root")
    assert response.json == [{"handle": "root", "person_ref_list": []}]


def test_same_rule_and_scope_resolve_the_start_once_per_request(site, monkeypatch):
    resolve = DbGeneric.get_person_from_gramps_id
    lookups = []

    def track(db, gramps_id):
        lookups.append(gramps_id)
        return resolve(db, gramps_id)

    monkeypatch.setattr(DbGeneric, "get_person_from_gramps_id", track)
    for _ in range(2):
        response = read(site, "people", rules=RULE, who="owner")
        assert response.status_code == 200, response.json
        assert response.headers["X-Total-Count"] == "4"
    assert lookups == ["I_root", "I_root"]


def test_unscoped_own_family_rule_does_not_load_unrelated_people(site, monkeypatch):
    get_person = DbGeneric.get_person_from_handle

    def track(db, handle):
        assert handle != "outside_child"
        return get_person(db, handle)

    monkeypatch.setattr(DbGeneric, "get_person_from_handle", track)
    response = read(site, "people", scope=None, rules=RULE, keys="gramps_id")
    assert response.status_code == 200
    assert response.headers["X-Total-Count"] == "4"


def test_member_map_price_and_full_list_cap(site):
    _, app, _, account = site
    with app.app_context():
        chart_key = f"member-reading:{account}:chart:hour"
        records_key = f"member-reading:{account}:records:hour"
        for route in MAP:
            for scope in (None, "I_root"):
                before = storage().get(chart_key)
                response = read(site, route, scope=scope)
                assert response.status_code == 200, response.json
                assert storage().get(chart_key) == before + 1
            assert read(site, route, scope="I_unknown").json == []
            assert storage().get(chart_key) == before + 1
        before = storage().get(records_key)
        with patch.dict(app.config, {"MEMBER_LIST_CAP": 2}):
            response = read(site, "/api/events/", handles="outside,shared,own,partner")
            assert response.status_code == 200, response.json
            assert response.headers["X-Total-Count"] == "3"
            assert [row["handle"] for row in response.json] == ["shared", "own"]
            assert storage().get(records_key) == before + 2
        with patch("gramps_webapi.api.member_limits.CHART_MAX", 3):
            for scope in (None, "I_root"):
                response = read(
                    site, "/api/people/", scope=scope, keys="gramps_id", rules=RULE
                )
                assert response.status_code == 422
                assert response.json["error"]["type"] == "chart_too_large"


def test_scope_cannot_read_during_a_copying_guard_pause(site):
    _, app, _, account = site
    with app.app_context():
        paused_key = f"member-reading:{account}:paused"
        storage().incr(paused_key, 60)
        try:
            for route in MAP:
                unscoped = read(site, route, scope=None)
                scoped = read(site, route)
                assert scoped.status_code == unscoped.status_code == 403
                assert scoped.json == unscoped.json
        finally:
            storage().clear(paused_key)


def test_scope_cannot_reduce_a_chart_below_its_limit(site):
    with patch("gramps_webapi.api.member_limits.CHART_MAX", 3):
        for scope in (None, "I_outside_parent"):
            response = read(
                site, "/api/people/", scope=scope, keys="gramps_id", rules=RULE
            )
            assert response.status_code == 422
            assert response.json["error"]["type"] == "chart_too_large"
        assert (
            read(
                site, "/api/people/", scope="I_unknown", keys="gramps_id", rules=RULE
            ).json
            == []
        )


def test_shared_media_and_unscoped_map_reads(site):
    before = read(site, "/api/media/", scope=None, rules=MEDIA_RULE)
    assert before.status_code == 200
    assert read(site, "/api/media/", rules=MEDIA_RULE).status_code == 422
    assert read(site, "/api/media/", scope=None, rules=MEDIA_RULE).data == before.data
    assert [row["handle"] for row in before.json] == ["shared_layer"]
    for route, expected in (
        ("people", "outside_parent"),
        ("families", "child_only_family"),
        ("events", "outside"),
        ("coordinates", "unused"),
    ):
        assert expected in {row["handle"] for row in read(site, route, scope=None).json}
