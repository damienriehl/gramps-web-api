"""Short lists preserve the bytes and access rules of full-object lists."""

import json
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.lib import Date, Event, EventRef, EventType, Media, MediaRef
from gramps.gen.lib.json_utils import object_to_dict
from gramps.gen.user import User
from gramps.gen.utils.resourcepath import ResourcePath
from gramps.plugins.importer.importxml import importData

from gramps_webapi.api.cache import request_cache
from gramps_webapi.api.member_limits import LIGHT_FIELDS
from gramps_webapi.api.resources.base import GrampsObjectsResource
from gramps_webapi.api.resources.emit import _stored_shape
from gramps_webapi.auth import add_user
from gramps_webapi.auth.const import ROLE_ADMIN

from ..birth_date_tree import CHANGED, open_site

NAME_KEYS = (
    "handle,gramps_id,primary_name,alternate_names,death_ref_index,event_ref_list"
)
EVENT_KEYS = "date,handle,place,type"
MEDIA_KEYS = LIGHT_FIELDS["api.people"][1]
FAMILY_KEYS = LIGHT_FIELDS["api.families"][0]
LISTS = [
    (endpoint.removeprefix("api."), keys)
    for endpoint, sets in LIGHT_FIELDS.items()
    for keys in sets
] + [("people", NAME_KEYS)]
ROLES = ("admin", "owner", "editor", "contributor", "member", "self", "guest")
SHORTENED_ROLES = {"contributor", "member", "guest"}
GUEST_HANDLES = {"people": "p-child", "families": "f-home", "events": "e-child"}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    api = open_site("Short lists", 23, tmp_path_factory.mktemp("short-lists"))
    with api.app.app_context():
        add_user("admin", "admin-password", role=ROLE_ADMIN, tree=api.tree_id)
    api.login("admin")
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


def clear_cache(site):
    with site.app.app_context():
        request_cache.clear()


def answer(response):
    return (
        response.status_code,
        response.data,
        response.headers.get("X-Total-Count"),
        response.headers.get("ETag"),
    )


@contextmanager
def object_path(monkeypatch):
    with monkeypatch.context() as objects:
        objects.setattr(
            GrampsObjectsResource, "_short_list_rows", lambda *a, **kw: None
        )
        yield


def compare(site, monkeypatch, role, endpoint, keys, *, status=200, **params):
    def read():
        return site.get(
            role, f"/api/{endpoint}/", query_string={"keys": keys, **params}
        )

    clear_cache(site)
    with object_path(monkeypatch):
        full = read()
    clear_cache(site)
    short = read()
    assert answer(short) == answer(full)
    if status is not None:
        assert short.status_code == status
    return short


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("endpoint,keys", LISTS)
def test_list_bytes(site, monkeypatch, role, endpoint, keys):
    if role == "guest":
        compare(site, monkeypatch, role, endpoint, keys, status=403)
        if endpoint not in GUEST_HANDLES:
            return
        compare(
            site, monkeypatch, role, endpoint, keys, handles=GUEST_HANDLES[endpoint]
        )
    else:
        compare(site, monkeypatch, role, endpoint, keys)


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
def test_list_options(site, monkeypatch, params):
    compare(site, monkeypatch, "member", "events", EVENT_KEYS, **params)
    status = 200 if {"handles", "gramps_id"} & params.keys() else 403
    compare(site, monkeypatch, "guest", "events", EVENT_KEYS, status=status, **params)


@pytest.mark.parametrize("birth_dates", ["month", "full"])
@pytest.mark.parametrize(
    "endpoint,keys,handles,root,unscoped_only,rule",
    [
        (
            "people",
            NAME_KEYS,
            "p-child,p-old,p-father",
            "I9002",
            "p-old",
            {"name": "IsOwnFamilyOf", "values": ["I9002"]},
        ),
        (
            "families",
            FAMILY_KEYS,
            "f-home,f-couple",
            "I9000",
            "p-cousin",
            {"name": "MatchesQuery", "values": ["gramps_id == 'F9000'"]},
        ),
        (
            "events",
            EVENT_KEYS,
            "e-child,e-old,e-dead,e-school",
            "I9002",
            "e-old",
            {"name": "HasType", "values": ["Birth"]},
        ),
    ],
)
def test_family_scope_and_rules_match_object_lists(
    site, monkeypatch, birth_dates, endpoint, keys, handles, root, unscoped_only, rule
):
    monkeypatch.setitem(site.app.config, "LIVING_BIRTH_DATES", birth_dates)
    rules = json.dumps({"rules": [rule]})
    queries = [
        {"handles": handles},
        {"handles": handles, "own_family": root},
        {"rules": rules, "sort": "gramps_id", "page": 1, "pagesize": 2},
        {
            "handles": handles,
            "own_family": root,
            "rules": rules,
            "sort": "-gramps_id",
            "page": 1,
            "pagesize": 2,
        },
    ]

    def read(role, query):
        return site.get(role, f"/api/{endpoint}/", query_string={"keys": keys, **query})

    expected = {}
    with object_path(monkeypatch):
        for role in ROLES:
            clear_cache(site)
            for index, query in enumerate(queries):
                expected[role, index] = answer(read(role, query))
    clear_cache(site)
    project = GrampsObjectsResource.project_stored_record
    projected = []

    def record(self, data, keys):
        projected.append(data["handle"])
        return project(self, data, keys)

    monkeypatch.setattr(GrampsObjectsResource, "project_stored_record", record)
    # Keep the cache warm across readers with different permissions and grants.
    for role in ROLES:
        for index, query in enumerate(queries):
            projected.clear()
            response = read(role, query)
            assert answer(response) == expected[role, index]
            status = 403 if role == "guest" and index else 200
            assert response.status_code == status, (role, query, response.json)
            if index:
                assert not projected
            if "own_family" in query and role != "guest":
                assert (
                    response.cache_control.private and response.cache_control.no_store
                )
                assert response.get_etag() == (None, None)
                assert unscoped_only.encode() not in response.data
            if index == 0 and role == "admin":
                assert projected == handles.split(",")
                assert unscoped_only.encode() in response.data
            if index == 3 and role != "guest":
                assert response.json
                excluded = {
                    "people": "p-old",
                    "families": "f-couple",
                    "events": "e-school",
                }[endpoint]
                assert all(row["handle"] != excluded for row in response.json)


def test_repeated_family_rules_keep_the_first_rule_in_the_cache_key(site, monkeypatch):
    child, distant = (
        json.dumps({"rules": [{"name": "IsOwnFamilyOf", "values": [root]}]})
        for root in ("I9002", "I9013")
    )

    def read(role, first, second):
        return site.get(
            role,
            "/api/people/",
            query_string=[("keys", NAME_KEYS), ("rules", first), ("rules", second)],
        )

    clear_cache(site)
    with object_path(monkeypatch):
        expected = read("member", distant, child)
    assert [row["handle"] for row in expected.json] == ["p-old"]
    clear_cache(site)
    first = read("contributor", child, distant)
    assert first.status_code == 200
    assert "p-child" in {row["handle"] for row in first.json}
    assert answer(read("member", distant, child)) == answer(expected)


@contextmanager
def stored_change(site, table, handle, change):
    stored = site.stored(table, handle)
    row = json.loads(stored)
    change(row)

    def write(data):
        with site.database() as db:
            db.dbapi.execute(
                f"UPDATE {table} SET json_data=? WHERE handle=?", [data, handle]
            )
            db.dbapi.commit()

    write(json.dumps(row))
    try:
        yield
    finally:
        write(stored)
        clear_cache(site)


_MISSING = object()


@pytest.mark.parametrize(
    "table,path,value",
    [
        ("event", "date.thumb", "marker"),
        ("event", "description", _MISSING),
        ("event", "type", _MISSING),
        ("event", "private", _MISSING),
        ("event", "date.newyear", _MISSING),
        ("event", "_class", "Unknown"),
        ("event", "date._class", "Unknown"),
        ("event", "date.dateval", [0, 0, 0, "odd"]),
        ("event", "extra", "marker"),
        ("person", "event_ref_list.0.role", _MISSING),
        ("person", "event_ref_list.0.role._class", "NameType"),
        ("person", "media_list.0.rect", _MISSING),
        ("person", "media_list.0.rect", [0, 0, 10]),
        ("person", "death_ref_index", _MISSING),
        ("person", "primary_name._f", "marker"),
        ("person", "primary_name", None),
        ("person", "primary_name", _MISSING),
        ("person", "primary_name.surname_list.0.primary", "odd"),
        ("person", "primary_name.note_list", [42]),
        ("person", "primary_name.citation_list", "odd"),
        ("person", "event_ref_list.1.attribute_list.0.type.string", _MISSING),
        ("family", "child_ref_list.0.mrel", _MISSING),
        ("source", "title", None),
        ("source", "title", _MISSING),
    ],
)
def test_unfamiliar_records(site, monkeypatch, table, path, value):
    handle, endpoint, keys = {
        "event": ("e-child", "events", EVENT_KEYS),
        "person": (
            "p-child",
            "people",
            MEDIA_KEYS if path.startswith("media_list.") else NAME_KEYS,
        ),
        "family": ("f-home", "families", FAMILY_KEYS),
        "source": ("s-town", "sources", "handle,title"),
    }[table]

    def change(row):
        *fields, field = path.split(".")
        for key in fields:
            row = row[int(key) if key.isdigit() else key]
        if value is _MISSING:
            del row[field]
        else:
            row[field] = value

    get_object = GrampsObjectsResource.get_object_from_handle
    fallbacks = []

    def count(self, handle):
        fallbacks.append(handle)
        return get_object(self, handle)

    with stored_change(site, table, handle, change):
        for role in ROLES:
            for params in ({"handles": handle}, {}):
                compare(site, monkeypatch, role, endpoint, keys, status=None, **params)
        clear_cache(site)
        with monkeypatch.context() as count_fallbacks:
            count_fallbacks.setattr(
                GrampsObjectsResource, "get_object_from_handle", count
            )
            site.get(
                "owner",
                f"/api/{endpoint}/",
                query_string={"keys": keys, "handles": handle},
            )
        assert not fallbacks


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(date=None),
        lambda d: d["date"].update(sortval="odd"),
        lambda d: d["date"].pop("sortval"),
        lambda d: d.update(gramps_id=42),
        lambda d: d.pop("description"),
    ],
    ids=(
        "null-date",
        "odd-sort-value",
        "missing-sort-value",
        "odd-id",
        "missing-description",
    ),
)
def test_sort_with_unfamiliar_values(site, monkeypatch, change):
    with stored_change(site, "event", "e-child", change):
        for role in ROLES:
            compare(
                site,
                monkeypatch,
                role,
                "events",
                EVENT_KEYS,
                status=None,
                handles="e-child",
            )
            for params in (
                {"sort": "date"},
                {"sort": "-date"},
                {"sort": "change,-date", "page": 1, "pagesize": 3},
                {"sort": "change,-date", "page": 99, "pagesize": 3},
                {"sort": "gramps_id"},
            ):
                compare(
                    site, monkeypatch, role, "events", EVENT_KEYS, status=None, **params
                )


def test_null_date_uses_empty_date_sort_value(site, monkeypatch):
    with stored_change(site, "event", "e-child", lambda d: d.update(date=None)):
        for role in (role for role in ROLES if role != "guest"):
            response = compare(
                site, monkeypatch, role, "events", EVENT_KEYS, sort="date"
            )
            assert response.json[0]["handle"] == "e-child"
            assert response.json[0]["date"]["dateval"] == [0, 0, 0, False]


def test_date_page_projects_only_selected_records(site, monkeypatch):
    project = GrampsObjectsResource.project_stored_record
    projected = []

    def count(self, data, keys):
        projected.append(data["handle"])
        return project(self, data, keys)

    monkeypatch.setattr(GrampsObjectsResource, "project_stored_record", count)
    response = compare(
        site,
        monkeypatch,
        "member",
        "events",
        EVENT_KEYS,
        sort="-date,gramps_id",
        page=2,
        pagesize=2,
    )
    assert projected == [row["handle"] for row in response.json]
    assert len(projected) == 2


def test_only_unfamiliar_row_uses_objects(site, monkeypatch):
    full_object = GrampsObjectsResource.full_object
    fallbacks = []

    def count(self, obj, args, **kwargs):
        fallbacks.append(obj.handle)
        return full_object(self, obj, args, **kwargs)

    monkeypatch.setattr(GrampsObjectsResource, "full_object", count)
    with stored_change(
        site, "event", "e-child", lambda d: d["date"].update(thumb="marker")
    ):
        for role in ROLES:
            fallbacks.clear()
            query = {"keys": EVENT_KEYS, "handles": "e-death,e-child,e-old"}
            clear_cache(site)
            response = site.get(role, "/api/events/", query_string=query)
            assert response.status_code == 200
            assert [row["handle"] for row in response.json] == [
                "e-death",
                "e-child",
                "e-old",
            ]
            assert fallbacks == ["e-child"]
            if role != "guest":
                fallbacks.clear()
                response = site.get(
                    role,
                    "/api/events/",
                    query_string={"keys": EVENT_KEYS, "sort": "date"},
                )
                assert response.status_code == 200
                assert fallbacks == ["e-child"]


def test_unrequested_nested_damage(site, monkeypatch):
    with stored_change(
        site,
        "event",
        "e-child",
        lambda d: d.update(
            attribute_list=[{"_class": "Unknown"}],
        ),
    ):
        for role in ROLES:
            compare(
                site,
                monkeypatch,
                role,
                "events",
                EVENT_KEYS,
                status=500,
                handles="e-child",
            )
            if role != "guest":
                compare(
                    site,
                    monkeypatch,
                    role,
                    "events",
                    EVENT_KEYS,
                    status=500,
                    sort="date",
                    page=99,
                )


@pytest.mark.parametrize("cls,field", [(Date, "thumb"), (Event, "new_field")])
@pytest.mark.parametrize("written", [False, True])
def test_writer_with_extra_field_uses_object_encoder(
    site, monkeypatch, cls, field, written
):
    query = {"keys": EVENT_KEYS, "handles": "e-child"}
    init = cls.__init__

    def writer_init(self, *args, **kwargs):
        init(self, *args, **kwargs)
        setattr(self, field, "marker")

    def change(data):
        record = data["date"] if cls is Date else data
        record[field] = object_to_dict(cls())[field]

    def reject_read(*args, **kwargs):
        pytest.fail("The warm request should serve the saved object answer")

    full_object = GrampsObjectsResource.full_object
    extracted = []

    def count(self, obj, args, **kwargs):
        extracted.append(obj.handle)
        return full_object(self, obj, args, **kwargs)

    monkeypatch.setattr(cls, "__init__", writer_init)
    _stored_shape.cache_clear()
    record = (
        stored_change(site, "event", "e-child", change) if written else nullcontext()
    )
    try:
        with record:
            clear_cache(site)
            with object_path(monkeypatch):
                old = site.get("guest", "/api/events/", query_string=query)
            with monkeypatch.context() as warm:
                warm.setattr(GrampsObjectsResource, "_short_list_rows", reject_read)
                assert answer(
                    site.get("guest", "/api/events/", query_string=query)
                ) == answer(old)
            clear_cache(site)
            monkeypatch.setattr(GrampsObjectsResource, "full_object", count)
            cold = site.get("guest", "/api/events/", query_string=query)
            assert cold.status_code == 200
            row = cold.json[0]
            assert field not in (row["date"] if cls is Date else row)
            assert answer(cold) == answer(old)
            assert extracted == ["e-child"]
    finally:
        _stored_shape.cache_clear()


@pytest.fixture(scope="module")
def imported_site(tmp_path_factory):
    example = Path(ResourcePath().doc_dir, "example", "gramps", "example.gramps")
    if not example.is_file():
        example = example.with_suffix(".gramps.gz")
    api = open_site("XML short lists", 23, tmp_path_factory.mktemp("short-lists-xml"))
    with api.database() as db:
        importData(db, str(example), User())
        assert db.get_number_of_people() > len(api.tree.people)
    return api


@pytest.mark.parametrize("fixture", ["site", "imported_site"])
def test_ordinary_records_need_no_fallbacks(fixture, request, monkeypatch):
    api = request.getfixturevalue(fixture)
    api.list_readers(unproven={"events": {"e-recent": None}})
    full_object = GrampsObjectsResource.full_object
    fallbacks = []

    def count(self, obj, args, **kwargs):
        fallbacks.append(self.gramps_class_name)
        return full_object(self, obj, args, **kwargs)

    monkeypatch.setattr(GrampsObjectsResource, "full_object", count)
    clear_cache(api)
    total = 0
    roles = ("owner",) if fixture == "imported_site" else ROLES
    for role in roles:
        for endpoint, keys in LISTS:
            query = {"keys": keys}
            if role == "guest":
                if endpoint not in GUEST_HANDLES:
                    continue
                query["handles"] = GUEST_HANDLES[endpoint]
            response = api.get(role, f"/api/{endpoint}/", query_string=query)
            assert response.status_code == 200
            total += int(response.headers["X-Total-Count"])
    print(f"{fixture}: {len(fallbacks)} object fallbacks across {total} projected rows")
    assert not fallbacks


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
    for role in ROLES:
        day = 0 if role in SHORTENED_ROLES else 23
        response = site.get(role, url)
        assert response.status_code == 200
        row = response.get_json()[0]
        assert row["date"]["dateval"][0] == day, role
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
