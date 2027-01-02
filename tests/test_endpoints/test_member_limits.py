"""Reading limits for accounts that may see private records."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import open_database
from gramps.gen.lib import Note, Person, Source, Surname

from gramps_webapi.api.ratelimiter import limiter, limiter_per_tree, limiter_per_user
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, get_guid, user_db
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_EXAMPLE_GRAMPS_AUTH_CONFIG
from gramps_webapi.dbmanager import WebDbManager
from tests import ExampleDbSQLite

TREE = "member_limits"
SIZE = 2500
PASSWORD = "synthetic-pw"
LIMITERS = limiter, limiter_per_tree, limiter_per_user


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    enabled = [each.enabled for each in LIMITERS]
    ExampleDbSQLite(name=TREE)
    db = open_database(TREE, force_unlock=True)
    handles = []
    with DbTxn("Add synthetic people", db) as trans:
        for number in range(SIZE - db.get_number_of_people()):
            person, surname = Person(), Surname()
            surname.set_surname(f"Sample{number}")
            person.get_primary_name().add_surname(surname)
            db.add_person(person, trans)
            handles.append(person.handle)
        for number in range(101):
            source = Source()
            source.set_title(f"Source {number}")
            db.add_source(source, trans)
    search_handles = db.get_person_handles()
    db.close()
    root = tmp_path_factory.mktemp("reading")
    config = {
        "TESTING": True,
        "RATELIMIT_ENABLED": True,
        "TREE": TREE,
        "USER_DB_URI": f"sqlite:///{root / 'users.sqlite'}",
        "MEMBER_LIMIT_MODE": "extreme",
    }

    def start(**options):
        with patch.dict(
            "os.environ", {ENV_CONFIG_FILE: TEST_EXAMPLE_GRAMPS_AUTH_CONFIG}
        ):
            return create_app({**config, **options}, config_from_env=False)

    app = start()
    roles = {"member": 1, "service": 1, "contributor": 2, "editor": 3, "owner": 4}
    with app.app_context():
        user_db.create_all()
        manager = WebDbManager(name=TREE)
        for name, role in roles.items():
            add_user(name, PASSWORD, role=role, tree=manager.dirname)
        ids = {name: str(get_guid(name)) for name in roles}
    config["MEMBER_LIMIT_EXEMPT"] = ids["service"]
    app = start()
    tokens = {}
    for i, name in enumerate(roles):
        answer = app.test_client().post(
            "/api/token/",
            json={"username": name, "password": PASSWORD},
            environ_base={"REMOTE_ADDR": f"192.0.2.{i+1}"},
        )
        tokens[name] = answer.json["access_token"]

    auth_headers = {
        name: {"Authorization": f"Bearer {token}"} for name, token in tokens.items()
    }

    def call(path, name="member", method="GET", **kwargs):
        headers = {**auth_headers[name], **kwargs.pop("headers", {})}
        return call.app.test_client().open(
            f"/api{path}",
            method=method,
            headers=headers,
            **kwargs,
        )

    call.app, call.start, call.ids, call.tokens = app, start, ids, tokens
    call.headers = auth_headers
    call.handles, call.path = handles, root / "member_reading.sqlite3"
    call.search_handles = search_handles
    yield call
    with app.app_context():
        user_db.drop_all()
    for each, before in zip(LIMITERS, enabled):
        each.enabled = before


@pytest.fixture(autouse=True)
def fresh(site):
    site.app = site.start()
    limiter.storage.reset()
    yield
    site.start(MEMBER_LIMIT_MODE="off")
    limiter.storage.reset()


def test_record_defaults(site):
    limits = site.app.config["MEMBER_READING_LIMITS"]["records"]
    assert limits == ((240, 1250, 2000), (120, 625, 1000))
    steps = site("/users/reading/steps/", "owner").json["records"]
    assert sorted(map(int, steps)) == [50, 100, 180, 240, 600, 1000, 1250, 2000]


def test_walker(site):
    received = 0
    for handle in site.handles[: SIZE // 10]:
        answer = site(f"/people/{handle}")
        if answer.status_code != 200:
            break
        received += 1
    assert received == 240
    assert answer.status_code == 403
    assert answer.json["error"]["type"] == "member_paused"
    assert answer.headers["Cache-Control"] == "no-store"
    assert "Retry-After" not in answer.headers
    assert site("/people/").status_code == 403
    assert site("/users/-/").status_code == 200
    assert site("/metadata/").status_code == 200
    assert "researcher" not in site("/metadata/").json
    assert site("/metadata/?surnames=true").status_code == 403
    assert answer.json["error"]["message"].endswith(
        "Nothing is lost. If you need the site sooner, please contact a family admin."
    )
    assert site("/metadata/?surnames=false").json == site("/metadata/").json
    assert (
        site.app.test_client()
        .post("/api/token/", json={"username": "member", "password": PASSWORD})
        .status_code
        == 200
    )
    limiter.storage.reset()
    site.app = site.start()
    assert site("/people/").status_code == 403
    assert site.path.stat().st_mode & 0o777 == 0o600
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    assert site(f"/people/{site.handles[0]}").status_code == 200
    site.app = site.start()
    assert site(f"/people/{site.handles[0]}").status_code == 200


@pytest.mark.parametrize(
    "name", ["member", "contributor", "editor", "owner", "service"]
)
def test_permissions(site, name):
    site.app = site.start(MEMBER_EXTREME_RECORDS="2,4,8")
    path = f"/people/{site.handles[0]}"
    codes = [site(path, name).status_code for _ in range(3)]
    assert codes == [200, 200, 403 if name in ("member", "contributor") else 200]


def test_concurrent_reads(site):
    site.app = site.start(MEMBER_EXTREME_RECORDS="4,8,16")
    path = f"/people/{site.handles[0]}"
    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(lambda _: site(path).status_code, range(12)))
    assert sorted(codes) == [200] * 4 + [403] * 8


def test_unknown_mode(site):
    with pytest.raises(ValueError, match="MEMBER_LIMIT_MODE"):
        site.start(MEMBER_LIMIT_MODE="unknown")


def test_routes_have_a_decision(site):
    from gramps_webapi.api.member_limits import ROUTES, WRITES

    assert {r.endpoint for r in site.app.url_map.iter_rules()} == set(ROUTES)
    assert WRITES <= ROUTES.keys()
    assert "api.chat" not in WRITES
    assert not any(endpoint.endswith("-query") for endpoint in WRITES)


def test_breaks(site, monkeypatch):
    import time

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    site.app = site.start(
        MEMBER_LIMIT_MODE="full",
        MEMBER_EXTREME_RECORDS="4,40,400",
        MEMBER_BREAK_RECORDS="2,20,200",
    )
    path = f"/people/{site.handles[0]}"
    for _ in range(3):
        assert site(path).status_code == 200
        assert site(path).status_code == 200
        answer = site(path)
        assert answer.status_code == 429
        assert answer.json["error"]["type"] == "member_break"
        assert answer.headers["Retry-After"] == "600"
        assert answer.headers["Cache-Control"] == "no-store"
        assert site("/users/-/reading/").json == {
            "mode": "full",
            "state": "break",
            "until": int(now) + 600,
        }
        now += 300
        assert site(path).headers["Retry-After"] == "300"
        now += 301
        assert site("/users/-/reading/").json["until"] is None
    assert site(path).status_code == 200
    assert site(path).status_code == 200
    assert site(path).json["error"]["type"] == "member_paused"


def test_storage_failure(site, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(limiter.storage, "incr", unavailable)
    assert site(f"/people/{site.handles[0]}").status_code == 200


def test_state_failure(site, monkeypatch):
    import sqlite3

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(sqlite3, "connect", unavailable)
    assert site(f"/people/{site.handles[0]}").status_code == 200


def test_steps_and_privacy(site):
    from gramps_webapi.api.member_limits import steps

    path = f"/people/?handles={','.join(site.handles[:100])}"
    assert site(path).status_code == 200
    assert site(f"/people/{site.handles[0]}").status_code == 200
    with site.app.app_context():
        assert steps()["records"][100] >= 1
    assert site("/people/?gramps_id=I0000").status_code in (200, 404)
    keys = [key for key in limiter.storage.storage if "member-reading" in key]
    assert all("I0000" not in key for key in keys)
    assert all(site.handles[0] not in key and "127.0.0.1" not in key for key in keys)
    assert all(site.ids["member"] not in k for k in keys if "step" in k)


def test_off(site):
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    assert site(f"/people/{site.handles[0]}").status_code == 200
    assert not any("member-reading" in key for key in limiter.storage.storage)


def test_cap(site):
    answer = site("/people/?extend=all&profile=all&backlinks=true")
    assert len(answer.json) == 100
    assert int(answer.headers["X-Total-Count"]) == SIZE
    other = site("/people/?page=2&pagesize=100000")
    assert len(other.json) == 100
    assert other.json[0]["handle"] != answer.json[0]["handle"]
    assert int(other.headers["X-Total-Count"]) == SIZE
    assert len(site("/people/?page=3&pagesize=40").json) == 40
    assert site("/people/").status_code == 403
    assert len(site("/people/", "editor").json) == SIZE


def test_handles_and_small_limit(site):
    site.app = site.start(MEMBER_EXTREME_IMAGES="12,100,1000")
    handles = ",".join(site.handles[:103] + ["missing"])
    path = f"/people/?handles={handles}&keys=handle,note_list"
    answer = site(path)
    assert len(answer.json) == 6
    assert int(answer.headers["X-Total-Count"]) == 103
    assert (
        site(path + "&page=2&pagesize=1000").json
        == site(
            f"/people/?handles={','.join(site.handles[6:12])}&keys=handle,note_list"
        ).json
    )


@pytest.mark.parametrize(
    "keys",
    [
        "handle",
        "family_list,event_ref_list,parent_family_list,handle",
        "death_ref_index,media_list,gramps_id,handle,family_list,parent_family_list",
    ],
)
def test_light(site, keys):
    path = f"/people/?keys={keys}"
    assert len(site(path).json) == SIZE
    assert len(site(path + "&profile=self").json) == 100
    assert len(site(path + "&extend=all&pagesize=50&page=1").json) == 50
    assert len(site(path).json) == SIZE
    assert limiter.storage.get(f"member-reading:{site.ids['member']}:chart:day") == 6
    records = f"member-reading:{site.ids['member']}:records:day"
    assert limiter.storage.get(records) == 150


MAP_EVENTS = "/events/?handles=one,two&extend=tag_list&keys=handle,extended"
TREE_LISTS = [
    "/people/?keys=handle,event_ref_list,family_list,parent_family_list",
    "/people/?keys=handle,gramps_id,family_list,parent_family_list,"
    "media_list,death_ref_index",
    "/families/?keys=handle,father_handle,mother_handle,child_ref_list,"
    "event_ref_list",
    "/families/?keys=handle,father_handle,mother_handle,child_ref_list",
    "/events/?keys=date,handle,place,type",
    "/events/?keys=gramps_id,handle,date,type,place",
]


@pytest.mark.parametrize(
    "path",
    [
        *TREE_LISTS,
        MAP_EVENTS,
        "/tags/?keys=handle,name",
        "/media/?keys=handle",
        "/places/coordinates/",
    ],
)
def test_light_helpers(site, path):
    from flask import g
    from gramps_webapi.api import member_limits

    with site.app.test_request_context("/api" + path):
        g.member_reader = site.ids["member"]
        assert member_limits.list_cap() is None
        member_limits._measure(site.app.json.response([{}] * 1001))
        assert g.member_charge == ("chart", 2)


# GrampsjsViewObjectsBase adds the initial page, size and sort to each _fetchUrl.
SUMMARIES = [
    "/people/?locale=en&profile=self,age&precision=1&keys=gramps_id,profile,change,handle,private,extended&extend=tag_list",
    "/families/?locale=en&profile=self&keys=gramps_id,profile,change,handle,private,extended&extend=tag_list",
    "/events/?locale=en&profile=participants&keys=gramps_id,profile,description,change,handle,private,extended&extend=tag_list",
    "/places/?keys=gramps_id,name,place_type,change,handle,private,extended&extend=tag_list",
    "/sources/?keys=gramps_id,title,author,pubinfo,change,handle,private,extended&extend=tag_list",
    "/repositories/?keys=gramps_id,name,type,change,handle,private,extended&extend=tag_list",
    "/citations/?extend=source_handle,tag_list&keys=gramps_id,extended,page,change,handle,private",
]


@pytest.mark.parametrize("path", SUMMARIES)
def test_summary(site, path):
    answer = site(path + "&page=1&pagesize=24&sort=-change")
    assert answer.status_code == 200
    assert 0 < len(answer.json) <= 24
    chart = f"member-reading:{site.ids['member']}:chart:day"
    assert limiter.storage.get(chart) == len(answer.json)
    assert not limiter.storage.get(f"member-reading:{site.ids['member']}:records:day")


@pytest.mark.parametrize(
    "path",
    [
        SUMMARIES[0] + "&keys=handle",
        SUMMARIES[0] + "&page=1&page=2",
        SUMMARIES[0] + "&profile=all",
        SUMMARIES[0] + "&extend=all",
        SUMMARIES[0] + "&precision=2",
        SUMMARIES[0] + "&backlinks=true",
        SUMMARIES[0] + "&soundex=true",
        SUMMARIES[0] + "&formats=all",
        SUMMARIES[0] + "&format_options=all",
        SUMMARIES[0] + "&Keys=handle",
        SUMMARIES[0].replace("handle", "Handle"),
        SUMMARIES[0].replace("self,age", "age,self"),
        SUMMARIES[0].replace("self,age", "all"),
        SUMMARIES[0].replace("self,age", "Self,age"),
        SUMMARIES[0].replace("tag_list", "all"),
        SUMMARIES[0].replace("tag_list", "TAG_LIST"),
        SUMMARIES[0].replace("extended", "extended,note_list"),
        SUMMARIES[0].replace(",private", ""),
        SUMMARIES[0].replace("&profile=self,age", ""),
        SUMMARIES[0].replace("&extend=tag_list", ""),
        SUMMARIES[3] + "&profile=self",
        SUMMARIES[6].replace("source_handle,tag_list", "tag_list,source_handle"),
        MAP_EVENTS.replace("tag_list", "all"),
        MAP_EVENTS + "&profile=participants",
        MAP_EVENTS + "&backlinks=true",
        MAP_EVENTS.replace("handle,extended", "handle,extended,type"),
        MAP_EVENTS.replace("handles=one,two&", ""),
        MAP_EVENTS + "&extend=tag_list",
        "/people/?keys=handle&keys=handle,note_list",
        "/people/?keys=handle&profile=all",
        "/people/?keys=handle&backlinks=true",
        "/people/?keys=handle&soundex=true",
        "/people/?keys=handle&formats=all",
        "/people/?keys=handle&sort=name&sort=change",
        "/notes/?keys=gramps_id,type,text,change,handle,private,extended&extend=tag_list",
        "/media/?locale=en&profile=self&keys=gramps_id,mime,desc,change,handle,private,checksum,profile,extended&extend=tag_list",
    ],
)
def test_full_projections(site, path):
    from flask import g
    from gramps_webapi.api import member_limits

    with site.app.test_request_context("/api" + path):
        g.member_reader = site.ids["member"]
        assert member_limits.list_cap() == 100
        member_limits._measure(site.app.json.response([{}, {}]))
        kind = "images" if path.startswith("/media/") else "records"
        assert g.member_charge == (kind, 2)


def test_filtered_summary_and_light(site, monkeypatch):
    from gramps_webapi.api.resources import base

    monkeypatch.setattr(base, "apply_filter", lambda *args: args[3][:1001])
    rules = '&rules={"rules":[{"name":"DegreesOfSeparation","values":["I0001",3]}]}'
    path = SUMMARIES[0].replace("gramps_id,profile", "profile,gramps_id") + rules
    assert len(site(path).json) == 100
    assert len(site(path + "&page=2&pagesize=900").json) == 100
    assert len(site("/people/?keys=handle" + rules).json) == 1001
    assert limiter.storage.get(f"member-reading:{site.ids['member']}:chart:day") == 202


HOME = {"extended": {"tags": [{"name": "Other"}, {"name": "Home page"}]}}
STORY = {"type": "Story"}


@pytest.mark.parametrize(
    "rows,kind",
    [
        ([STORY, {"type": "Shipwreck"}], "chart"),
        ([{"type": {"string": "Story"}}, {"type": {"string": "Shipwreck"}}], "chart"),
        ([HOME, HOME], "chart"),
        ([HOME, STORY], "chart"),
        ([STORY, {"type": "Birth"}], "records"),
        ([{"type": "Birth"}, {"extended": {"tags": []}}], "records"),
        ([HOME, {"extended": {"tags": [{"name": "Home Page"}]}}], "records"),
        ([], "records"),
    ],
)
def test_story_prices(site, rows, kind):
    from flask import g
    from gramps_webapi.api import member_limits

    with site.app.test_request_context("/api/events/?extend=tag_list"):
        g.member_reader = site.ids["member"]
        assert member_limits.list_cap() == 100
        member_limits._measure(site.app.json.response(rows))
        assert g.member_charge == (kind, len(rows))


def test_single_story(site):
    from flask import g
    from gramps_webapi.api import member_limits

    with site.app.test_request_context("/api/events/one"):
        g.member_reader = site.ids["member"]
        member_limits._measure(site.app.json.response(STORY))
        assert g.member_charge == ("records", 1)


@pytest.mark.parametrize(
    "path,kind",
    [
        ("/people/GNUJQCL9MD64AM56OH/timeline", "chart"),
        ("/families/9OUJQCBOHW9UEK9CNV/timeline", "chart"),
        ("/timelines/people/", "records"),
        ("/timelines/families/", "records"),
    ],
)
def test_timeline_price(site, path, kind):
    site.app = site.start(MEMBER_EXTREME_IMAGES="2,100,1000")
    answer = site(path + "?page=1&pagesize=900")
    assert answer.status_code == 200
    assert len(answer.json) == 1
    assert limiter.storage.get(f"member-reading:{site.ids['member']}:{kind}:day") == 1


def test_query(site):
    path = "/people/query/"
    body = {"select": ["handle"], "limit": 1000}
    first = site(path, method="POST", json=body)
    assert len(first.json["items"]) == 100
    assert int(first.headers["X-Total-Count"]) == SIZE
    body["after"] = first.json["next_after"]
    other = site(path, method="POST", json=body)
    assert len(other.json["items"]) == 100
    assert other.json["items"][0] != first.json["items"][0]
    assert site(path, method="POST", json=body).status_code == 403


def test_chart(site, monkeypatch):
    from gramps_webapi.api.resources import base

    monkeypatch.setattr(base, "apply_filter", lambda *args: args[3][:1001])
    path = (
        '/people/?rules={"rules":[{"name":"DegreesOfSeparation","values":["I0001",3]}]}'
    )
    answer = site(path)
    assert answer.status_code == 422
    assert answer.json["error"]["type"] == "chart_too_large"
    assert answer.headers["Cache-Control"] == "no-store"
    assert not any("member-reading" in k for k in limiter.storage.storage)
    assert len(site(path, "editor").json) == 1001


@pytest.fixture
def search_index(site, monkeypatch):
    from gramps_webapi.api.resources import search

    assert len(site.search_handles) == SIZE

    class Index:
        def search(self, page, pagesize, **options):
            start = (page - 1) * pagesize
            return SIZE, [
                {"handle": handle, "object_type": "person", "rank": rank}
                for rank, handle in enumerate(
                    site.search_handles[start : start + pagesize], start
                )
            ]

    monkeypatch.setattr(search, "get_search_indexer", lambda tree: Index())


@pytest.mark.parametrize(
    "size,hits,units", [(1, 1, 1), (4, 4, 1), (5, 5, 2), (900, 100, 25)]
)
def test_search(site, search_index, size, hits, units):
    answer = site(f"/search/?query=Sample&pagesize={size}")
    assert len(answer.json) == hits
    assert int(answer.headers["X-Total-Count"]) == SIZE
    records = f"member-reading:{site.ids['member']}:records:day"
    assert limiter.storage.get(records) == units


def search_key(site, name="member"):
    return f"member-reading:{site.ids[name]}:search:day"


@pytest.fixture
def companion(site):
    return {"X-Companion-Authorization": site.headers["owner"]["Authorization"]}


def daily(site, kind):
    return limiter.storage.get(f"member-reading:{site.ids['member']}:{kind}:day")


@pytest.mark.parametrize(
    "collection",
    "people families events places sources citations repositories media notes tags".split(),
)
def test_companion_records(site, companion, collection):
    path = f"/{collection}/?page=1&pagesize=2"
    rows = site(path, headers=companion).json
    assert rows
    handle = rows[0]["handle"]
    single = site(f"/{collection}/{handle}", headers=companion)
    assert single.json["handle"] == handle
    assert daily(site, "chart") == len(rows) + 1
    assert daily(site, "records") == daily(site, "images") == 0
    assert site(path).json == rows
    assert daily(site, "images" if collection == "media" else "records") == len(rows)


def test_companion_batch(site, companion):
    path = f"/people/?handles={','.join(site.handles[:105])}&backlinks=true"
    rows = site(path, headers=companion).json
    assert len(rows) == 100
    assert "backlinks" in rows[0]
    assert site("/people/?handles=missing", headers=companion).json == []
    assert daily(site, "chart") == 101
    assert daily(site, "records") == 0


def test_companion_search(site, companion, search_index):
    path = "/search/?query=Sample&pagesize=8"
    assert len(site(path).json) == 8
    assert len(site(path, headers=companion).json) == 8
    assert site(path + "&page=999", headers=companion).json == []
    assert daily(site, "chart") == 9
    assert daily(site, "records") == 2
    assert daily(site, "search") == 8


def test_companion_invalid(site, caplog):
    from datetime import timedelta
    from flask_jwt_extended import (
        create_access_token,
        create_refresh_token,
        decode_token,
    )

    with site.app.app_context():
        owner = decode_token(site.tokens["owner"])
        claims = {key: owner[key] for key in ("permissions", "tree", "token_version")}

        def issue(**extra):
            return create_access_token(
                identity=owner["sub"], fresh=True, additional_claims={**claims, **extra}
            )

        tokens = {
            "garbled": "invalid.companion.token",
            "signature": site.tokens["owner"].rsplit(".", 1)[0] + ".AAAA",
            "expired": create_access_token(
                identity=owner["sub"],
                fresh=True,
                expires_delta=timedelta(minutes=-1),
                additional_claims=claims,
            ),
            "refresh": create_refresh_token(
                identity=owner["sub"], additional_claims=claims
            ),
            "limited": issue(limited_scope="reset_password"),
            "sync": issue(scope="sync"),
            "stale": issue(fresh=False),
            "wrong tree": issue(tree="elsewhere"),
            "member": site.tokens["member"],
            "editor": site.tokens["editor"],
        }
    path = f"/people/{site.handles[0]}"
    normal = site(path)
    assert normal.status_code == 200
    for case, token in tokens.items():
        answer = site(path, headers={"X-Companion-Authorization": f"Bearer {token}"})
        assert answer.data == normal.data, case
        assert token not in caplog.text, case
    assert daily(site, "records") == 1 + len(tokens)
    assert daily(site, "chart") == 0


@pytest.mark.parametrize(
    "change", [{"role": -1}, {"role": 3}, {"tree": "other"}, {"token_version": 1}, None]
)
def test_companion_live_admin(site, change):
    from gramps_webapi.auth import User, delete_user
    from gramps_webapi.auth.const import ROLE_ADMIN

    with site.app.app_context():
        add_user(
            "companion", PASSWORD, role=ROLE_ADMIN, tree=WebDbManager(name=TREE).dirname
        )
    try:
        login = site.app.test_client().post(
            "/api/token/", json={"username": "companion", "password": PASSWORD}
        )
        headers = {"X-Companion-Authorization": f"Bearer {login.json['access_token']}"}
        path = f"/people/{site.handles[0]}"
        assert site(path, headers=headers).status_code == 200
        assert daily(site, "chart") == 1
        with site.app.app_context():
            if change is None:
                delete_user("companion")
            else:
                # Change just one field, so a version bump can't mask a missing role check.
                user_db.session.query(User).filter_by(name="companion").update(change)
                user_db.session.commit()
        assert site(path, headers=headers).status_code == 200
        assert daily(site, "records") == 1
    finally:
        if change is not None:
            with site.app.app_context():
                delete_user("companion")


def test_companion_caller(site, companion, monkeypatch):
    from flask_jwt_extended import current_user, get_jwt, get_jwt_identity
    from gramps_webapi.api import member_limits

    site.app.extensions["flask-jwt-extended"].user_lookup_loader(
        lambda _, claims: claims["sub"]
    )
    seen = []

    def observe():
        seen.append(
            (get_jwt()["sub"], get_jwt_identity(), current_user._get_current_object())
        )

    check = member_limits.account_authorizes

    def during(*args):
        observe()
        return check(*args)

    monkeypatch.setattr(member_limits, "account_authorizes", during)
    site.app.after_request(lambda response: observe() or response)
    with site.app.test_client() as client:
        headers = {**companion, "Authorization": f"Bearer {site.tokens['member']}"}
        response = client.get(f"/api/people/{site.handles[0]}", headers=headers)
        assert response.status_code == 200
        observe()
    assert seen == [(site.ids["member"],) * 3] * 3
    assert daily(site, "chart") == 1


def test_companion_only_on_delivery(site, companion):
    from gramps_webapi.api import member_limits

    companion["Accept-Encoding"] = "gzip"
    path = "/people/?page=1&pagesize=10"
    answer = site(path, headers=companion)
    assert "X-Companion-Authorization" not in answer.vary
    assert daily(site, "chart") == 10
    with patch.object(member_limits, "decode_token") as decode:
        headers = {**companion, "If-None-Match": answer.headers["ETag"]}
        assert site(path, headers=headers).status_code == 304
        assert site(path, headers=companion, method="HEAD").status_code == 200
        assert daily(site, "chart") == 10
        assert daily(site, "records") == 0
        assert decision(site, "paused").status_code == 200
        assert site(path, headers=companion).status_code == 403
        site.app = site.start(MEMBER_LIMIT_MODE="off")
        assert site(path, headers=companion).status_code == 200
        decode.assert_not_called()


def test_companion_other_prices(site, companion, monkeypatch):
    from gramps_webapi.api import member_limits

    for endpoint in ("media_file", "get_thumbnail", "search_suggestions"):
        monkeypatch.setitem(
            site.app.view_functions, f"api.{endpoint}", lambda **kwargs: ["result"]
        )
    with patch.object(member_limits, "decode_token") as decode:
        for path in (
            "/media/example/file",
            "/media/example/thumbnail/20",
            "/search/suggestions/?query=Sample",
        ):
            assert site(path, headers=companion).status_code == 200
        assert (
            site(
                "/people/query/",
                method="POST",
                headers=companion,
                json={"select": ["handle"], "limit": 2},
            ).status_code
            == 200
        )
        assert len(site("/people/?keys=handle", headers=companion).json) == SIZE
        decode.assert_not_called()
    assert daily(site, "images") == daily(site, "originals") == 1
    assert daily(site, "records") == 3
    assert daily(site, "chart") == 3


def test_search_allowance(site, search_index, monkeypatch):
    import time

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    path = "/search/?query=Sample&pagesize=100"
    prefix = f"member-reading:{site.ids['member']}"
    cache = limiter.storage
    for _ in range(6):
        assert len(site(path).json) == 100
    assert cache.get(f"{prefix}:records:day") == 150
    before = site("/users/reading/steps/", "owner").json["records"]
    now += 3600
    assert len(site("/search/?query=Sample&pagesize=51").json) == 51
    assert cache.get(f"{prefix}:records:day") == 201
    assert cache.get(f"{prefix}:delivered:records") == 201
    assert cache.get(search_key(site)) == 651
    after = site("/users/reading/steps/", "owner").json["records"]
    assert after["180"] == before["180"] + 1
    now += 86400 - 3600
    assert len(site(path).json) == 100
    assert cache.get(search_key(site)) == 100
    assert cache.get(f"{prefix}:records:day") == 25


def test_search_split(site, search_index):
    path = "/search/?query=Sample&pagesize=100"
    for _ in range(5):
        assert len(site(path).json) == 100
    assert len(site("/search/?query=Sample&pagesize=97").json) == 97
    assert len(site("/search/?query=Sample&pagesize=8").json) == 8
    # 150 units for the first 597, then one for three and five at full price.
    records = f"member-reading:{site.ids['member']}:records:day"
    assert limiter.storage.get(records) == 156


def test_search_parallel(site, search_index):
    cache = limiter.storage
    cache.incr(search_key(site), 86400, amount=596)
    path = "/search/?query=Sample&pagesize=4"
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(lambda _: site(path).status_code, range(2)))
    assert codes == [200, 200]
    assert cache.get(f"member-reading:{site.ids['member']}:records:day") == 5
    assert cache.get(search_key(site)) == 604


def test_search_reset(site, search_index):
    cache = limiter.storage
    path = "/search/?query=Sample&pagesize=20"
    for name in ("member", "contributor"):
        cache.incr(search_key(site, name), 86400, amount=600)
    assert decision(site, "open").status_code == 200
    assert site(path).status_code == 200
    assert site(path, "contributor").status_code == 200
    assert cache.get(search_key(site)) == 20
    assert cache.get(search_key(site, "contributor")) == 620
    assert cache.get(f"member-reading:{site.ids['member']}:records:day") == 5
    assert cache.get(f"member-reading:{site.ids['contributor']}:records:day") == 20


def test_search_delivery(site, search_index):
    path = "/search/?query=Sample&pagesize=20"
    headers = {"Accept-Encoding": "gzip"}
    answer = site(path, headers=headers)
    headers["If-None-Match"] = answer.headers["ETag"]
    assert site(path, headers=headers).status_code == 304
    assert site(path, method="HEAD").status_code == 200
    assert site(path + "&page=200").json == []
    for name in ("service", "owner"):
        assert site(path, name).status_code == 200
        assert not limiter.storage.get(search_key(site, name))
    assert limiter.storage.get(search_key(site)) == 20
    assert decision(site, "free", until="2099-01-01T00:00:00Z").status_code == 200
    assert site(path).status_code == 200
    assert not limiter.storage.get(search_key(site))


def test_search_cache_failure(site, search_index, monkeypatch):
    cache = limiter.storage
    increment = cache.incr

    def unavailable(key, *args, **kwargs):
        if key == search_key(site):
            raise OSError("unavailable")
        return increment(key, *args, **kwargs)

    monkeypatch.setattr(cache, "incr", unavailable)
    assert len(site("/search/?query=Sample&pagesize=20").json) == 20
    assert site("/users/-/reading/").json["state"] == "open"
    assert not cache.get(f"member-reading:{site.ids['member']}:records:day")


@pytest.mark.parametrize("mode,maximum", [("full", 1300), ("extreme", 750)])
def test_search_walker(site, search_index, monkeypatch, mode, maximum):
    import time

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    site.app = site.start(MEMBER_LIMIT_MODE=mode)
    received = 0
    for page in range(1, SIZE // 20 + 1):
        path = f"/search/?query=Sample&page={page}&pagesize=20"
        answer = site(path)
        if answer.status_code == 429:
            now += int(answer.headers["Retry-After"]) + 1
            answer = site(path)
        if answer.status_code == 403:
            break
        assert answer.status_code == 200
        received += len(answer.json)
    assert answer.status_code == 403
    assert answer.json["error"]["type"] == "member_paused"
    assert received < maximum
    assert limiter.storage.get(search_key(site)) == received
    delivered = f"member-reading:{site.ids['member']}:delivered:records"
    assert limiter.storage.get(delivered) == 150 + received - 600


def test_eager_reader(site, search_index):
    site.app = site.start(MEMBER_LIMIT_MODE="full")
    for page in range(1, 5):
        path = SUMMARIES[0] + f"&page={page}&pagesize=24&sort=-change"
        assert len(site(path).json) == 24
    for handle in site.handles[:40]:
        assert site(f"/people/{handle}").status_code == 200
    for number in range(15):
        assert len(site(f"/search/?query=Sample{number}&page=1&pagesize=20").json) == 20
    prefix = f"member-reading:{site.ids['member']}"
    assert limiter.storage.get(f"{prefix}:records:day") == 115
    assert limiter.storage.get(f"{prefix}:chart:day") == 96
    assert site("/users/-/reading/").json["state"] == "open"


def decision(site, state, name="member", by="owner", **kwargs):
    return site(
        f"/users/{site.ids[name]}/reading/",
        by,
        method="PUT",
        json={"state": state, **kwargs},
    )


def states(site, name="member"):
    return site(f"/users/reading/states/?ids={site.ids[name]}", "owner").json


@pytest.mark.parametrize("name", ["member", "contributor"])
def test_admin_permissions(site, name):
    assert site(f"/users/reading/states/?ids={site.ids[name]}", name).status_code == 403
    assert site("/users/reading/steps/", name).status_code == 403
    assert decision(site, "paused", by=name).status_code == 403


def test_decisions(site):
    path = f"/people/{site.handles[0]}"
    assert decision(site, "paused", "editor").status_code == 403
    assert decision(site, "paused", "service").status_code == 403
    assert decision(site, "paused").status_code == 200
    first = states(site)
    assert first["mode"] == "extreme"
    assert first["states"][0]["state"] == "paused"
    assert decision(site, "paused").status_code == 200
    assert states(site) == first
    assert site("/users/-/reading/").json == {
        "mode": "extreme",
        "state": "paused",
        "until": None,
    }
    assert site(path).status_code == 403
    assert decision(site, "closed").status_code == 200
    assert site(path).status_code == 403
    assert decision(site, "open").status_code == 200
    assert site(path).status_code == 200
    assert site("/users/-/reading/").json == {
        "mode": "extreme",
        "state": "open",
        "until": None,
    }


def test_expected_decision(site, monkeypatch):
    from gramps_webapi.api import member_limits

    def revision():
        row = states(site)["states"][0]
        return {key: row[key] for key in ("state", "since", "decided")}

    assert decision(site, "paused", expected=revision()).status_code == 200
    expected = revision()
    original = member_limits.decide

    def interpose(*args, **kwargs):
        original(site.ids["member"], "closed", None)
        return original(*args, **kwargs)

    monkeypatch.setattr(member_limits, "decide", interpose)
    answer = decision(site, "open", expected=expected)
    assert answer.status_code == 412
    assert answer.json["error"]["type"] == "reading_changed"
    assert answer.json["error"]["message"]
    assert revision()["state"] == "closed"
    monkeypatch.setattr(member_limits, "decide", original)
    for field in ("since", "decided"):
        stale = {**revision(), field: None}
        assert decision(site, "open", expected=stale).status_code == 412
    assert decision(site, "open", expected=revision()).status_code == 200
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    assert decision(site, "open", expected=revision()).status_code == 409


def test_expected_break(site):
    site.app = site.start(MEMBER_LIMIT_MODE="full", MEMBER_BREAK_RECORDS="1,20,200")
    row = states(site)["states"][0]
    expected = {key: row[key] for key in ("state", "since", "decided")}
    assert site(f"/people/{site.handles[0]}").status_code == 200
    assert decision(site, "open", expected=expected).status_code == 412
    assert site("/users/-/reading/").json["state"] == "break"
    expected["state"] = "break"
    assert decision(site, "open", expected=expected).status_code == 200


def test_free_expires(site, monkeypatch):
    from datetime import datetime, timezone
    import time

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    site.app = site.start(MEMBER_EXTREME_RECORDS="2,4,8")
    until = datetime.fromtimestamp(now + 7 * 86400, timezone.utc).isoformat()
    assert decision(site, "free", until=until).status_code == 200
    assert site("/users/-/reading/").json["until"] is None
    now += 3 * 86400
    limiter.storage.reset()
    site.app = site.start(MEMBER_EXTREME_RECORDS="2,4,8")
    path = f"/people/{site.handles[0]}"
    assert [site(path).status_code for _ in range(3)] == [200, 200, 200]
    now += 5 * 86400
    assert [site(path).status_code for _ in range(3)] == [200, 200, 403]


def test_pause_amount_and_reset(site):
    path = "/people/?page=1&pagesize=100"
    assert site(path).status_code == 200
    assert site(path).status_code == 200
    assert site("/people/?page=1&pagesize=40").status_code == 200
    assert site(f"/people/{site.handles[0]}").status_code == 403
    row = states(site)["states"][0]
    assert row["amount"] == 240
    assert row["kind"] == "records"
    assert row["breaks"] == 0
    assert site.handles[0] not in str(row)
    assert site("/users/reading/steps/", "owner").json["records"]["100"] >= 1
    amounts = [
        key
        for key in limiter.storage.storage
        if "member-reading" in key and ":amount:" in key
    ]
    assert len(amounts) == 1
    assert decision(site, "open").status_code == 200
    assert amounts[0] not in limiter.storage.storage
    assert states(site)["states"][0]["amount"] is None
    assert site(path).status_code == 200
    assert decision(site, "closed").status_code == 200
    decided = states(site)["states"][0]["decided"]
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    row = states(site)["states"][0]
    assert row["state"] == "open"
    assert row["decided"] == decided
    assert site("/users/-/reading/").json == {
        "state": "open",
        "mode": "off",
        "until": None,
    }


def test_decision_validation(site):
    assert decision(site, "open", expected={"state": "open"}).status_code == 422
    ids = ",".join([site.ids["member"]] * 51)
    assert site(f"/users/reading/states/?ids={ids}", "owner").status_code == 422
    assert site("/users/reading/states/?ids=invalid", "owner").status_code == 422
    assert decision(site, "free").status_code == 422
    assert decision(site, "free", until="2000-01-01T00:00:00Z").status_code == 422
    assert decision(site, "open", until="2030-01-01T00:00:00Z").status_code == 422


def test_file_responses(site, monkeypatch):
    from flask import Response

    site.app = site.start(MEMBER_EXTREME_ORIGINALS="2,4,8")
    closed = []

    def send(handle):
        response = Response(iter([b"content"]), direct_passthrough=True)
        response.call_on_close(lambda: closed.append(handle))
        return response

    monkeypatch.setitem(site.app.view_functions, "api.media_file", send)
    path = "/media/example/file"
    assert site(path, method="HEAD").status_code == 200
    assert site(path, buffered=True).status_code == 200
    assert site(path, buffered=True).status_code == 200
    closed.clear()
    assert site(path).status_code == 403
    assert closed == ["example"]
    assert site(path, method="HEAD").status_code == 403


def test_picture_revalidation(site, monkeypatch):
    from flask import Response

    site.app = site.start(MEMBER_EXTREME_IMAGES="2,4,8")

    def picture(handle, size):
        return Response(b"picture", mimetype="image/jpeg")

    monkeypatch.setitem(site.app.view_functions, "api.get_thumbnail", picture)
    path = "/media/example/thumbnail/20"
    answer = site(path)
    assert answer.status_code == 200
    from gramps_webapi.api import reading_state

    connect = reading_state._connect
    statements = []

    def trace(path):
        db = connect(path)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(reading_state, "_connect", trace)
    for _ in range(3):
        headers = {"HTTP_IF_NONE_MATCH": answer.headers["ETag"]}
        assert site(path, environ_base=headers).status_code == 304
    assert not any(sql.startswith("BEGIN") for sql in statements)
    assert site(path).status_code == 200
    assert site(path).status_code == 403


def test_cached_list(site):
    path = "/people/?keys=gramps_id,handle"
    assert len(site(path, "editor").json) == SIZE
    assert len(site(path).json) == 100
    assert len(site(path, "editor").json) == SIZE
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    assert len(site(path).json) == SIZE


def test_filtered_list_and_chart_disguise(site, monkeypatch):
    from gramps_webapi.api.resources import base

    monkeypatch.setattr(base, "apply_filter", lambda *args: args[3][:120])
    path = '/people/?rules={"rules":[{"name":"HasTag","values":["Sample"]}]}'
    answer = site(path)
    assert len(answer.json) == 100
    assert int(answer.headers["X-Total-Count"]) == 120
    assert len(site(path + "&page=2&pagesize=100").json) == 20
    assert len(site(path).json) == 100
    handles = ",".join(site.handles[:110])
    url = (
        '/people/?rules={"rules":[{"name":"DegreesOfSeparation","values":["I0001",3]}]}'
        f"&handles={handles}"
    )
    assert site(url).status_code == 403


def test_two_apps_share_decisions(site):
    other = site.start()
    path = f"/people/{site.handles[0]}"
    assert decision(site, "paused").status_code == 200
    site.app = other
    assert site(path).status_code == 403
    assert decision(site, "open").status_code == 200
    assert site(path).status_code == 200


@pytest.mark.parametrize("mode,expected", [("full", 429), ("extreme", 403)])
def test_saved_note(site, monkeypatch, mode, expected):
    from gramps_webapi.api.resources import base

    monkeypatch.setattr(base, "run_task", lambda *args, **kwargs: None)
    site.app = site.start(
        MEMBER_LIMIT_MODE=mode,
        MEMBER_EXTREME_RECORDS="2,10,20",
        MEMBER_BREAK_RECORDS="1,5,10",
    )
    path = f"/people/{site.handles[0]}"
    if mode == "extreme":
        assert site(path, "contributor").status_code == 200
        assert site(path, "contributor").status_code == 200
    note = {"_class": "Note", "text": {"_class": "StyledText", "string": "Synthetic"}}
    before = len(site("/notes/", "editor").json)
    saved = site("/notes/", "contributor", method="POST", json=note)
    assert saved.status_code == 201
    assert len(saved.json) == 1
    assert site(path, "contributor").status_code == expected
    assert (
        site("/notes/", "contributor", method="POST", json=note).status_code == expected
    )
    assert len(site("/notes/", "editor").json) == before + 1


def test_chat_is_read(site, monkeypatch):
    site.app = site.start(MEMBER_EXTREME_RECORDS="2,4,8")
    monkeypatch.setitem(site.app.view_functions, "api.chat", lambda: ["a", "b", "c"])
    assert site("/chat/", method="POST", json={}).status_code == 403


def test_page_starts_break(site, monkeypatch):
    import time

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    site.app = site.start(MEMBER_LIMIT_MODE="full")
    for page in range(1, 4):
        path = f"/people/?page={page}&pagesize=100"
        assert len(site(path).json) == 100
        assert len(site("/people/?page=1&pagesize=20").json) == 20
        blocked = site(path)
        assert blocked.status_code == 429
        now += int(blocked.headers["Retry-After"]) + 1


def test_gzip_revalidation(site):
    path = "/people/?page=1&pagesize=20"
    headers = {"Accept-Encoding": "gzip"}
    answer = site(path, headers=headers)
    assert answer.headers["Content-Encoding"] == "gzip"
    headers["If-None-Match"] = answer.headers["ETag"]
    assert site(path, headers=headers).status_code == 304
    assert limiter.storage.get(f"member-reading:{site.ids['member']}:records:day") == 20


def test_source_titles(site):
    path = "/sources/?keys=handle,title"
    answer = site(path)
    assert len(answer.json) > 100
    assert (
        limiter.storage.get(f"member-reading:{site.ids['member']}:chart:day")
        == (len(answer.json) + 999) // 1000
    )
    assert len(site(path + "&extend=all").json) == 100


def mock_news(site, monkeypatch, sizes):
    from types import SimpleNamespace

    from sqlalchemy import insert

    from gramps_webapi.api.resources import history
    from gramps_webapi.undodb import Change, Connection, DbUndoSQLWeb, Transaction

    undo = DbUndoSQLWeb(None, "sqlite://")
    with undo.session_scope() as session:
        session.execute(insert(Connection), [{"id": 1}])
        if sizes:
            session.execute(
                insert(Transaction),
                [
                    {"connection_id": 1, "first": 1, "last": size, "timestamp": index}
                    for index, size in reversed(list(enumerate(sizes)))
                ],
            )
        if max(sizes, default=0):
            session.execute(
                insert(Change),
                [
                    {
                        "id": index,
                        "connection_id": 1,
                        "obj_class": "Person",
                        "obj_handle": f"invented-{index}",
                        "trans_type": 1,
                    }
                    for index in range(1, max(sizes) + 1)
                ],
            )
    monkeypatch.setattr(history, "get_db_handle", lambda: SimpleNamespace(undodb=undo))
    monkeypatch.setattr(history, "get_user_dict", lambda ids: {})


@pytest.mark.parametrize("mode", ["extreme", "full"])
@pytest.mark.parametrize(
    "sizes,units", [([], 1), ([0], 1), ([1000], 1), ([1000, 0], 2), ([1001], 2)]
)
def test_news_price(site, monkeypatch, mode, sizes, units):
    site.app = site.start(MEMBER_LIMIT_MODE=mode)
    mock_news(site, monkeypatch, sizes)
    answer = site("/news/")
    assert answer.status_code == 200
    assert [len(item["changes"]) for item in answer.json] == sizes
    prefix = f"member-reading:{site.ids['member']}"
    assert limiter.storage.get(f"{prefix}:chart:day") == units
    assert not limiter.storage.get(f"{prefix}:records:day")


def test_surname_price(site):
    answer = site("/metadata/?surnames=true")
    assert answer.status_code == 200
    count = len(answer.json["surnames"])
    assert count > 200
    key = f"member-reading:{site.ids['member']}:records:day"
    assert limiter.storage.get(key) == (count + 49) // 50


@pytest.mark.parametrize("mode", ["extreme", "full"])
@pytest.mark.parametrize("sizes", [[10001], [5000, 5001]])
def test_oversized_news(site, monkeypatch, mode, sizes):
    site.app = site.start(MEMBER_LIMIT_MODE=mode, MEMBER_BREAK_RECORDS="2,20,200")
    mock_news(site, monkeypatch, sizes)
    path = f"/news/?page=1&pagesize={len(sizes)}"
    answer = site(path)
    assert answer.status_code == 200
    assert answer.headers["X-Total-Count"] == str(len(sizes))
    assert len(answer.json) == len(sizes)
    assert any(item.get("partial") for item in answer.json)
    assert sum(len(item["changes"]) for item in answer.json) == 5000
    key = f"member-reading:{site.ids['member']}:chart:day"
    assert limiter.storage.get(key) == 5
    assert states(site)["states"][0]["state"] == "open"
    headers = {"If-None-Match": answer.headers["ETag"]}
    assert site(path, headers=headers).status_code == 304
    assert limiter.storage.get(key) == 5
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    full = site(path, headers=headers)
    assert [len(item["changes"]) for item in full.json] == sizes
    assert not any("partial" in item for item in full.json)


@pytest.mark.parametrize(
    "dense_rows,first_size,units",
    [((0,), 1, 6), ((100,), 1, 6), ((0, 100), 1, 10), ((), 40, 5), ((), 41, 6)],
)
def test_news_large_page_matches_two_small_pages(
    site, monkeypatch, dense_rows, first_size, units
):
    sizes = [first_size] * 100 + [1] * 100
    for index in dense_rows:
        sizes[index] = 5000
    mock_news(site, monkeypatch, sizes)
    small = [site(f"/news/?page={page}&pagesize=100") for page in (1, 2)]
    assert all(response.status_code == 200 for response in small)
    rows = small[0].json + small[1].json
    assert [i for i, row in enumerate(rows) if row.get("partial")] == list(dense_rows)
    assert all(len(rows[i]["changes"]) == 4901 for i in dense_rows)
    key = f"member-reading:{site.ids['member']}:chart:day"
    assert limiter.storage.get(key) == units
    limiter.storage.reset()

    large = site("/news/?pagesize=200")
    assert large.status_code == 200
    assert large.headers["X-Total-Count"] == "200"
    assert large.json == rows
    assert limiter.storage.get(key) == units


def test_news_odd_last_large_page_matches_two_small_pages(site, monkeypatch):
    mock_news(site, monkeypatch, [1] * 300 + [5000, 0, 1])
    small = [site(f"/news/?page={page}&pagesize=100") for page in (3, 4)]
    assert all(response.status_code == 200 for response in small)
    assert [len(response.json) for response in small] == [100, 3]
    last_rows = small[1].json
    assert [len(row["changes"]) for row in last_rows] == [4998, 0, 1]
    assert last_rows[0]["partial"] is True
    key = f"member-reading:{site.ids['member']}:chart:day"
    assert limiter.storage.get(key) == 6
    limiter.storage.reset()

    large = site("/news/?page=2&pagesize=200")
    assert large.status_code == 200
    assert large.headers["X-Total-Count"] == "303"
    assert large.json == small[0].json + last_rows
    assert limiter.storage.get(key) == 6


def test_news_large_page_still_pauses_copying(site, monkeypatch):
    site.app = site.start(MEMBER_EXTREME_CHART="15,80,800")
    mock_news(site, monkeypatch, [50] * 400)
    assert site("/news/?pagesize=200&page=1").status_code == 200
    refused = site("/news/?pagesize=200&page=2")
    assert refused.status_code == 403
    assert refused.json["error"]["type"] == "member_paused"
    assert site("/news/?pagesize=200&page=2").status_code == 403


def test_news_bulk_import_is_one_partial_transaction(site):
    from gramps_webapi.api.util import close_db

    with site.app.app_context():
        db = (
            WebDbManager(name=TREE).get_db(user_id=site.ids["owner"], readonly=False).db
        )
        try:
            with DbTxn("Synthetic import", db) as txn:
                handles = [db.add_note(Note(), txn) for _ in range(5001)]
        finally:
            close_db(db)

    path = "/news/?pagesize=1"
    answer = site(path)
    assert answer.status_code == 200
    (row,) = answer.json
    assert row["partial"] is True
    assert [change["obj_handle"] for change in row["changes"]] == handles[:5000]
    assert all(
        change.keys() == {"obj_class", "obj_handle", "trans_type"}
        for change in row["changes"]
    )
    (row,) = site(path, name="owner").json
    assert "partial" not in row and row["own"]
    assert [change["obj_handle"] for change in row["changes"]] == handles


@pytest.mark.parametrize("people,units", [(3300, 321), (6000, 339), (31000, 539)])
def test_first_visit(site, monkeypatch, people, units):
    from flask import request
    from gramps_webapi.api.member_limits import limit_page

    site.app = site.start(MEMBER_LIMIT_MODE="full")
    mock_news(site, monkeypatch, [50] * 1000)
    for page in range(1, 11):
        answer = site(f"/news/?page={page}&pagesize=100")
        assert answer.status_code == 200
        assert sum(len(item["changes"]) for item in answer.json) == 5000

    def list_answer():
        args = {
            "page": request.args.get("page", 0, type=int),
            "pagesize": request.args.get("pagesize", 20, type=int),
        }
        limit_page(args)
        if not args["page"]:
            return site.app.json.response(rows)
        start = (args["page"] - 1) * args["pagesize"]
        return site.app.json.response(rows[start : start + args["pagesize"]])

    for name in ("people", "families", "events"):
        monkeypatch.setitem(site.app.view_functions, f"api.{name}", list_answer)
    handles = ",".join(f"event{i}" for i in range(120))
    for path in TREE_LISTS:
        count = 2 * people if path.startswith("/events/") else people
        rows = [{"handle": "sample"}] * count
        answer = site(path)
        assert answer.status_code == 200
        assert len(answer.json) == count

    rows = [{"handle": f"event{i}", "extended": {"tags": []}} for i in range(120)]
    assert len(site(MAP_EVENTS.replace("one,two", handles)).json) == 120
    for path, rows in [
        (f"/events/?handles={handles}&extend=tag_list", [HOME] * 120),
        ("/events/?extend=tag_list&sort=-change", [STORY] * 120),
    ]:
        for page, size in [(1, 100), (2, 20)]:
            answer = site(path + f"&page={page}&pagesize=120")
            assert answer.status_code == 200
            assert len(answer.json) == size
    prefix = f"member-reading:{site.ids['member']}"
    assert limiter.storage.get(f"{prefix}:records:burst") < 100
    chart = limiter.storage.get(f"{prefix}:chart:burst")
    assert chart < 1500
    assert chart == units


def test_history_and_news_skip_the_generic_list_cap(site, monkeypatch):
    from gramps_webapi.api import member_limits

    calls = []
    monkeypatch.setattr(member_limits, "list_cap", lambda: calls.append(True))
    assert site("/transactions/history/", "editor").status_code == 200
    assert (
        site(
            f"/transactions/history/objects/Person/{site.handles[0]}", "editor"
        ).status_code
        == 200
    )
    assert site("/news/?pagesize=200").status_code == 200
    assert not calls


def test_filtered_sort(site, monkeypatch):
    from gramps_webapi.api.resources import base, sort

    matches = site.handles[:120]
    monkeypatch.setattr(base, "apply_filter", lambda *args: matches)
    path = '/people/?rules={"rules":[{"name":"HasTag","values":["Sample"]}]}&sort=-change,private&page=2&pagesize=24'
    expected = site(path, "editor")
    assert expected.status_code == 200
    original = sort.get_raw_sort_key_functions
    seen = set()

    def keys(*args, **kwargs):
        def change(data):
            seen.add(data["handle"])
            return data["change"]

        return {**original(*args, **kwargs), "change": change}

    monkeypatch.setattr(sort, "get_raw_sort_key_functions", keys)
    answer = site(path)
    assert answer.json == expected.json
    assert answer.headers["X-Total-Count"] == "120"
    assert seen == set(matches)


def test_fresh_get_routes(site):
    from gramps_webapi.api.member_limits import ROUTES

    handles = {}
    for name in (
        "people",
        "families",
        "places",
        "events",
        "sources",
        "citations",
        "repositories",
        "notes",
        "media",
        "tags",
    ):
        rows = site(f"/{name}/?page=1&pagesize=2", "editor").json
        handles[name] = [row["handle"] for row in rows]
    values = {
        "handle": site.handles[0],
        "handle1": handles["people"][0],
        "handle2": handles["people"][1],
        "size": 20,
        "x1": 0,
        "y1": 0,
        "x2": 50,
        "y2": 50,
        "x": 0,
        "y": 0,
        "z": 0,
        "datatype": "event_types",
        "surname": "Sample0",
        "namespace": "Person",
        "tree_id": "-",
        "user_name": "member",
        "user_id": site.ids["member"],
        "scope": "anniversaries_ics",
        "extension": "gramps",
        "obj_class": "Person",
        "obj_handle": site.handles[0],
        "transaction_id": 1,
        "token_id": 1,
    }
    token = site("/users/-/access-tokens/anniversaries_ics/", method="POST").json[
        "token"
    ]
    queries = {
        "anniversaries_ics": f"?token={token}",
        "home_anniversaries": f"?date={datetime.now(timezone.utc).date()}&locale=en",
        "metadata": "?surnames=true",
        "search": "?query=Sample",
        "search_suggestions": "?query=Sample",
        "member_reading": f"?ids={site.ids['member']}",
    }
    failures = {}
    for rule in site.app.url_map.iter_rules():
        if "GET" not in rule.methods or ROUTES[rule.endpoint] == "free":
            continue
        name = rule.endpoint.removeprefix("api.")
        collection = rule.rule.split("/")[2]
        params = {arg: values.get(arg, "missing") for arg in rule.arguments}
        if collection in handles and handles[collection] and "handle" in params:
            params["handle"] = handles[collection][0]
        if name == "event-span":
            params["handle1"], params["handle2"] = handles[collection]
        path = rule.build(params, append_unknown=False)[1].removeprefix("/api")
        limiter.storage.reset()
        # The name-setting resource also advertises GET, but its GET handler
        # accepts only a surname. The setter has no readable answer.
        if name == "set-name-group":
            continue
        answer = site(path + queries.get(name, ""))
        assert answer.status_code < 500, (name, answer.status_code)
        if name in (
            "anniversaries_ics",
            "home_anniversaries",
            "metadata",
            "news",
            "people",
            "sources",
        ):
            assert answer.status_code == 200, name
        if name == "anniversaries_ics":
            assert answer.data.count(b"BEGIN:VEVENT") > 200
        if answer.status_code == 403 and "member_paused" in answer.text:
            failures[name] = answer.status_code
            assert decision(site, "open").status_code == 200
    assert not failures


def test_decision_clears_delivered(site):
    site.app = site.start(MEMBER_EXTREME_RECORDS="2,4,8")
    path = f"/people/{site.handles[0]}"
    assert [site(path).status_code for _ in range(3)] == [200, 200, 403]
    key = f"member-reading:{site.ids['member']}:delivered:records"
    assert limiter.storage.get(key) == 2
    assert decision(site, "open").status_code == 200
    assert key not in limiter.storage.storage
    assert not limiter.storage.get(
        f"member-reading:{site.ids['member']}:crossed:records"
    )


def test_delivered_steps(site, monkeypatch):
    import time

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    path = "/people/?page=1&pagesize=100"
    url = "/users/reading/steps/"
    before = site(url, "owner").json["records"]
    assert [site(path).status_code for _ in range(2)] == [200, 200]
    assert site("/people/?page=1&pagesize=40").status_code == 200
    assert site(path).status_code == 403
    after = site(url, "owner").json["records"]
    assert after["240"] == before["240"]
    assert after["180"] == before["180"] + 1
    assert after["50"] == before["50"] + 1
    assert after["100"] == before["100"] + 1
    now += 300
    assert decision(site, "open").status_code == 200
    assert not any(":delivered:" in key for key in limiter.storage.storage)
    marker = f"member-reading:{site.ids['member']}:crossed:records"
    assert limiter.storage.get(marker) == 180
    assert decision(site, "open").status_code == 200
    assert site(path).status_code == 200
    reopened = site(url, "owner").json["records"]
    assert reopened["50"] == after["50"]
    assert reopened["240"] == after["240"] + 1
    assert decision(site, "open").status_code == 200
    assert limiter.storage.get(marker) == 240
    now += 86401 - 300
    assert not limiter.storage.get(marker)
    assert site(path).status_code == 200
    assert site(url, "owner").json["records"]["50"] == after["50"] + 1


def test_durable_steps(site):
    import sqlite3
    from contextlib import closing
    from datetime import datetime, timezone

    url = "/users/reading/steps/"
    assert site("/people/").status_code == 200
    first = site(url, "owner").json
    assert first["records"]["50"] >= 1
    limiter.storage.reset()
    site.app = site.start()
    assert site(url, "owner").json == first
    assert first["first_day"] == datetime.now(timezone.utc).date().isoformat()
    with closing(sqlite3.connect(site.path)) as db:
        columns = [row[1] for row in db.execute("PRAGMA table_info(steps)")]
        assert columns == ["kind", "step", "total"]
        assert (
            db.execute(
                "SELECT total FROM steps WHERE kind='records' AND step=50"
            ).fetchone()[0]
            == first["records"]["50"]
        )
    assert not any(":step:" in key for key in limiter.storage.storage)


def test_cache_down(site, monkeypatch):
    assert decision(site, "paused").status_code == 200
    before = states(site)["states"][0]

    def unavailable(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(limiter.storage, "get", unavailable)
    ids = ",".join([site.ids["member"], site.ids["contributor"]])
    answer = site(f"/users/reading/states/?ids={ids}", "owner")
    assert answer.status_code == 200
    paused, opened = answer.json["states"]
    assert paused == {**before, "breaks": None}
    assert opened["state"] == "open"
    assert opened["breaks"] is None
    assert site("/users/-/reading/").json["state"] == "paused"


@pytest.mark.parametrize("version", [2, 999])
def test_newer_file(site, tmp_path, version):
    import sqlite3
    from contextlib import closing

    path = tmp_path / "member_reading.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(f"PRAGMA user_version={version}")
    path.chmod(0o640)
    before = path.read_bytes()
    app = site.start(USER_DB_URI=f"sqlite:///{tmp_path / 'users.sqlite'}")
    assert app.extensions["member_reading_failed"]
    assert path.read_bytes() == before
    assert path.stat().st_mode & 0o777 == 0o640
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_state_privacy():
    from gramps_webapi.api import reading_state

    assert "account" in reading_state.__doc__
    assert "never" in reading_state.__doc__
    assert "crossing" in reading_state.__doc__


def test_batch_queries(site, monkeypatch):
    from sqlalchemy import event
    from gramps_webapi.api import reading_state

    ids = [site.ids["member"], site.ids["contributor"]] * 25
    assert decision(site, "closed", "contributor").status_code == 200
    connect = reading_state._connect
    queries = []

    def trace(path):
        db = connect(path)
        db.set_trace_callback(queries.append)
        return db

    monkeypatch.setattr(reading_state, "_connect", trace)
    users = []

    def record(conn, cursor, sql, *args):
        if "FROM users" in sql:
            users.append(sql)

    with site.app.app_context():
        engine = user_db.engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        answer = site(f"/users/reading/states/?ids={','.join(ids)}", "owner")
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert answer.status_code == 200
    assert [row["user_id"] for row in answer.json["states"]] == ids
    assert [row["state"] for row in answer.json["states"]] == ["open", "closed"] * 25
    assert len(users) == 2  # JWT revocation and the batch
    assert len([sql for sql in queries if sql.startswith("SELECT")]) == 1


def test_batch_skips_ineligible(site):
    from uuid import uuid4
    from gramps_webapi.auth import delete_user, modify_user

    with site.app.app_context():
        add_user("removed", PASSWORD, role=1)
        removed = str(get_guid("removed"))
        delete_user("removed")
        add_user("promoted", PASSWORD, role=1)
        promoted = str(get_guid("promoted"))
        modify_user("promoted", role=3)
    try:
        ids = [
            str(uuid4()),
            removed,
            site.ids["service"],
            site.ids["editor"],
            promoted,
            site.ids["member"],
        ]
        answer = site(f"/users/reading/states/?ids={','.join(ids)}", "owner")
        assert answer.status_code == 200
        assert [row["user_id"] for row in answer.json["states"]] == [site.ids["member"]]
    finally:
        with site.app.app_context():
            delete_user("promoted")


def test_upgrade_preserves_decision(site, tmp_path):
    import sqlite3
    from contextlib import closing
    from gramps_webapi.api import reading_state

    path = tmp_path / "member_reading.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE reading (account TEXT PRIMARY KEY, state TEXT NOT NULL, kind TEXT, since INTEGER, until INTEGER, decided INTEGER)"
        )
        db.execute(
            "INSERT INTO reading VALUES (?, 'closed', NULL, 1, NULL, 1)",
            (site.ids["member"],),
        )
        db.execute("PRAGMA user_version=1")
    app = site.start(USER_DB_URI=f"sqlite:///{tmp_path / 'users.sqlite'}")
    with app.app_context(), reading_state.connection() as db:
        assert reading_state.read(db, site.ids["member"]).state == "closed"
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM measuring").fetchone()[0] == 1


def test_batch_tree_boundary(site):
    from gramps_webapi.auth import delete_user

    with site.app.app_context():
        add_user("elsewhere", PASSWORD, role=1, tree="other-tree")
        account = get_guid("elsewhere")
    try:
        assert site(f"/users/reading/states/?ids={account}", "owner").status_code == 403
    finally:
        with site.app.app_context():
            delete_user("elsewhere")


def test_batch_pipeline(site, monkeypatch):
    from unittest.mock import MagicMock
    from limits.storage import RedisStorage

    site.app = site.start(MEMBER_LIMIT_MODE="full")
    cache = MagicMock(spec=RedisStorage)
    cache.prefixed_key.side_effect = lambda key: f"prefix:{key}"
    connection = cache.get_connection.return_value
    pipe = connection.pipeline.return_value.__enter__.return_value
    pipe.execute.return_value = [b"1", None, 300]
    monkeypatch.setitem(site.app.extensions, "member_reading_storage", cache)
    row = states(site)["states"][0]
    assert row["state"] == "break"
    assert row["breaks"] == 1
    assert row["until"] is not None
    pipe.execute.assert_called_once()
    cache.get.assert_not_called()


def calendar_link(site, name="member"):
    token = site("/users/-/access-tokens/anniversaries_ics/", name, method="POST").json[
        "token"
    ]
    return f"/api/anniversaries.ics?token={token}"


@pytest.mark.parametrize("mode", ["extreme", "full"])
def test_calendar_isolated(site, monkeypatch, mode):
    import time

    site.app = site.start(MEMBER_LIMIT_MODE=mode, MEMBER_EXTREME_RECORDS="2,4,8")
    link = calendar_link(site)
    client = site.app.test_client()
    cache = limiter.storage
    cache.reset()
    before = states(site)
    steps = site("/users/reading/steps/", "owner").json
    disk = site.path.read_bytes()
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    for i in range(30):
        if i in (10, 20):
            now += 61
        answer = client.get(link + ("&event_types=all" if i % 2 else ""))
        assert answer.status_code == (200 if i < 20 else 429)
        if i < 20:
            assert answer.data.startswith(b"BEGIN:VCALENDAR")
        else:
            assert answer.headers["Retry-After"] == "3478"
            assert answer.headers["Cache-Control"] == "no-store"
    assert states(site) == before
    assert site("/users/reading/steps/", "owner").json == steps
    assert site.path.read_bytes() == disk
    assert not any("member-reading:" in key for key in cache.storage)
    assert site(f"/people/{site.handles[0]}").status_code == 200


def test_calendar_windows(site, monkeypatch):
    import time

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    client = site.app.test_client()
    link = calendar_link(site)
    first = client.get(link)
    assert first.status_code == 200
    assert (
        client.get(link, headers={"If-None-Match": first.headers["ETag"]}).status_code
        == 304
    )
    assert client.head(link).status_code == 200
    assert client.get(link + "&generation_depth=0").status_code == 422
    assert client.get("/api/anniversaries.ics?token=invalid").status_code == 401
    assert [client.get(link).status_code for _ in range(5)] == [200] * 5
    assert client.head(link).status_code == 200
    assert (
        client.get(link).status_code == 429
    )  # Ten requests per link, including free ones.
    old, link = link, calendar_link(site)
    now += 61
    assert client.get(old).status_code == 401
    assert [client.get(link).status_code for _ in range(10)] == [200] * 10
    now += 61
    assert [client.get(link).status_code for _ in range(4)] == [200] * 4
    assert client.get(link).headers["Retry-After"] == "3478"
    assert (
        client.get(link, headers={"If-None-Match": first.headers["ETag"]}).status_code
        == 304
    )
    assert client.head(link).status_code == 200
    assert client.get(calendar_link(site, "contributor")).status_code == 200
    now += 3477
    assert client.get(link).headers["Retry-After"] == "1"
    now += 61
    for _ in range(2):
        assert [client.get(link).status_code for _ in range(10)] == [200] * 10
        now += 61
        assert [client.get(link).status_code for _ in range(10)] == [200] * 10
        now += 3539
    assert client.get(link).headers["Retry-After"] == "75540"
    now += 75539
    assert client.get(link).headers["Retry-After"] == "1"
    now += 1
    assert client.get(link).status_code == 200


@pytest.mark.parametrize(
    "state,code", [("paused", 403), ("closed", 403), ("break", 429)]
)
def test_calendar_stops(site, state, code):
    site.app = site.start(MEMBER_LIMIT_MODE="full", MEMBER_BREAK_RECORDS="2,20,200")
    link = calendar_link(site)
    limiter.storage.reset()
    if state == "break":
        assert site(f"/people/{site.handles[0]}").status_code == 200
        assert site(f"/people/{site.handles[0]}").status_code == 200
    else:
        assert decision(site, state).status_code == 200
    before = states(site)
    answer = site.app.test_client().get(link)
    assert answer.status_code == code
    assert states(site) == before


def test_calendar_cache_down(site, monkeypatch):
    from unittest.mock import Mock

    link = calendar_link(site)

    def unavailable(*args, **kwargs):
        raise OSError("unavailable")

    cache = Mock()
    cache.get.side_effect = unavailable
    monkeypatch.setitem(site.app.extensions, "member_reading_storage", cache)
    assert site.app.test_client().get(link).status_code == 200
    monkeypatch.setitem(site.app.extensions, "member_reading_storage", limiter.storage)
    assert decision(site, "closed").status_code == 200
    monkeypatch.setitem(site.app.extensions, "member_reading_storage", cache)
    assert site.app.test_client().get(link).status_code == 403


def test_member_sync_shares_budget(site):
    from datetime import timedelta
    from gramps_webapi.api.auth import create_reset_password_token
    from gramps_webapi.auth import get_token_user

    token = site(
        "/users/-/access-tokens/sync/tokens/", method="POST", json={"label": "device"}
    ).json["token"]
    client = site.app.test_client()
    sync = client.post("/api/token/sync/", json={"token": token}).json["access_token"]
    with site.app.app_context():
        reset = create_reset_password_token(
            get_token_user(site.ids["member"]), timedelta(hours=1)
        )
    limiter.storage.reset()
    path = f"/api/people/{site.handles[0]}"
    assert client.get(path + "?jwt=" + reset).status_code in (401, 422)
    headers = {"Authorization": f"Bearer {sync}"}
    answer = client.get("/api/metadata/?surnames=true", headers=headers)
    assert answer.status_code == 200
    records = f"member-reading:{site.ids['member']}:records:day"
    assert limiter.storage.get(records) == (len(answer.json["surnames"]) + 49) // 50
    site.app = site.start(MEMBER_EXTREME_RECORDS="2,4,8")
    path = f"/people/{site.handles[0]}"
    assert site(path, headers=headers).status_code == 200
    assert site(path).status_code == 200
    assert limiter.storage.get(records) == 2
    assert site(path, headers=headers).json["error"]["type"] == "member_paused"
    assert site(path).status_code == 403


@pytest.fixture
def cleanup_time(site):
    import time
    from gramps_webapi.api import reading_state

    with site.app.app_context(), reading_state.connection() as db:
        last = db.execute("SELECT last_run FROM cleanup").fetchone()[0]
    return max(last, int(time.time())) + 86400


@pytest.mark.parametrize("mode", ["extreme", "off"])
def test_retention(site, monkeypatch, mode, cleanup_time):
    import time
    from gramps_webapi.api import reading_state

    now = cleanup_time
    monkeypatch.setattr(time, "time", lambda: now)
    cutoff = now - 365 * 86400
    ids = site.ids
    with site.app.app_context(), reading_state.connection(write=True) as db:
        for name, state in {
            "member": reading_state.State("open", since=cutoff - 1, decided=cutoff),
            "contributor": reading_state.State(
                "open", since=cutoff + 1, decided=cutoff - 1
            ),
            "editor": reading_state.State(
                "free", until=cutoff + 1, decided=cutoff - 20
            ),
            "owner": reading_state.State("free", until=cutoff - 1, decided=cutoff - 20),
            "service": reading_state.State("closed", since=now - 730 * 86400),
        }.items():
            reading_state.save(db, ids[name], state)
        reading_state.raise_steps(db, "chart", [500])
    before = site("/users/reading/steps/", "owner").json
    site.app = site.start(MEMBER_LIMIT_MODE=mode)
    with site.app.app_context(), reading_state.connection() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert set(row[0] for row in db.execute("SELECT account FROM reading")) == {
            ids["contributor"],
            ids["editor"],
            ids["service"],
        }
        if mode != "off":
            assert reading_state.read(db, ids["service"]).state == "closed"
            assert reading_state.read(db, ids["editor"]).state == "open"
    assert ids["member"].encode() not in site.path.read_bytes()
    assert ids["owner"].encode() not in site.path.read_bytes()
    assert site("/users/reading/steps/", "owner").json == before
    if mode != "off":
        expected = {"state": "open", "since": None, "decided": None}
        assert decision(site, "paused", expected=expected).status_code == 200
        assert decision(site, "open", expected=expected).status_code == 412


@pytest.mark.parametrize("merge", [False, True])
def test_removed_account(site, merge):
    from gramps_webapi.api import reading_state
    from gramps_webapi.auth import delete_user, merge_users, get_token_user

    with site.app.app_context():
        tree = get_token_user(site.ids["member"]).tree
        add_user("removed", PASSWORD, role=1, tree=tree)
        uid = str(get_guid("removed"))
        with reading_state.connection(write=True) as db:
            reading_state.save(db, uid, reading_state.State("closed"))
        cache = limiter.storage
        keys = [
            f"member-reading:{uid}:{suffix}"
            for suffix in (
                "records:day",
                "crossed:chart",
                "delivered:images",
                "amount:hour",
                "break",
                "breaks",
                "paused",
                "search:day",
            )
        ] + [
            f"guest-reading:user:{uid}:pages:day",
            f"guest-reading:breaks:{uid}",
            f"calendar-reading:{uid}:hour",
            f"calendar-reading:{uid}:day",
        ]
        for key in keys:
            cache.incr(key, 86400)
        if merge:
            merge_users(uid, site.ids["member"], tree, tree)
        else:
            delete_user("removed")
        with pytest.raises(ValueError):
            get_token_user(uid)
        assert all(not cache.get(key) for key in keys)
        assert uid.encode() not in site.path.read_bytes()


def test_orphan_recovery(site, monkeypatch, cleanup_time):
    import time
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from gramps_webapi.api import reading_state
    from gramps_webapi.auth import delete_user

    now = cleanup_time
    monkeypatch.setattr(time, "time", lambda: now)
    with site.app.app_context():
        add_user("removed", PASSWORD, role=1)
        uid = str(get_guid("removed"))
        with reading_state.connection(write=True) as db:
            reading_state.save(db, uid, reading_state.State("paused"))
            reading_state.save(db, site.ids["member"], reading_state.State("closed"))
        with patch.object(
            reading_state, "_connect", side_effect=OSError("unavailable")
        ):
            delete_user("removed")
        with pytest.raises(ValueError):
            get_guid("removed")

    def fail_read(conn, cursor, sql, *args):
        if "FROM users" in sql:
            raise OSError("unavailable")

    event.listen(Engine, "before_cursor_execute", fail_read)
    try:
        site.app = site.start()
    finally:
        event.remove(Engine, "before_cursor_execute", fail_read)
    assert uid.encode() in site.path.read_bytes()
    assert site.ids["member"].encode() in site.path.read_bytes()
    now += 86400
    site.app = site.start()
    assert uid.encode() not in site.path.read_bytes()
    assert site.ids["member"].encode() in site.path.read_bytes()


def test_daily_retention(site, monkeypatch, cleanup_time):
    import time
    from gramps_webapi.api import reading_state

    now = cleanup_time
    monkeypatch.setattr(time, "time", lambda: now)
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    uid = site.ids["member"]
    with site.app.app_context(), reading_state.connection(write=True) as db:
        reading_state.save(
            db, uid, reading_state.State("open", since=now - 364 * 86400)
        )
    monkeypatch.setattr(reading_state.Thread, "start", reading_state.Thread.run)
    now += 86400 - 1
    assert site("/users/-/reading/").status_code == 200
    assert uid.encode() in site.path.read_bytes()
    now += 1
    assert site("/users/-/reading/").status_code == 200
    assert uid.encode() not in site.path.read_bytes()


def test_two_processes_clean_once(site, monkeypatch, cleanup_time):
    import multiprocessing
    import time
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from gramps_webapi.api import reading_state

    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(2)
    scans = ctx.Value("i", 0)
    now = cleanup_time
    monkeypatch.setattr(time, "time", lambda: now)
    with site.app.app_context(), reading_state.connection(write=True) as db:
        reading_state.save(db, site.ids["member"], reading_state.State("closed"))
        reading_state.save(
            db, site.ids["editor"], reading_state.State("open", decided=1)
        )

    def count(conn, cursor, sql, *args):
        if "FROM users" in sql:
            with scans.get_lock():
                scans.value += 1

    def start():
        event.listen(Engine, "before_cursor_execute", count)
        barrier.wait(timeout=10)
        site.start()

    processes = [ctx.Process(target=start) for _ in range(2)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0
    assert scans.value == 1
    assert site.ids["editor"].encode() not in site.path.read_bytes()
    assert site.ids["member"].encode() in site.path.read_bytes()


def test_guest_sync_shares_budget(site, companion):
    from gramps_webapi.auth import create_user_access_token, delete_user

    site.app = site.start(GUEST_LIMIT_PAGES="2,4,8")
    with site.app.app_context():
        tree = WebDbManager(name=TREE).dirname
        add_user("reader", PASSWORD, role=0, tree=tree)
        uid = str(get_guid("reader"))
        _, token = create_user_access_token("reader", "sync", "device")
    client = site.app.test_client()
    try:
        sync = client.post("/api/token/sync/", json={"token": token}).json[
            "access_token"
        ]
        headers = {"Authorization": f"Bearer {sync}"}
        path = f"/api/people/{site.handles[0]}"
        login = client.post(
            "/api/token/", json={"username": "reader", "password": PASSWORD}
        )
        signed_in = {
            **companion,
            "Authorization": f"Bearer {login.json['access_token']}",
        }
        assert client.get(path, headers=headers).status_code == 200
        assert client.get(path, headers=signed_in).status_code == 200
        assert client.get(path, headers=headers).status_code == 429
        assert client.get(path, headers=signed_in).status_code == 429
        assert limiter.storage.get(f"guest-reading:user:{uid}:pages:day") == 2
        assert limiter.storage.get(f"guest-reading:breaks:{uid}") == 1
    finally:
        with site.app.app_context():
            delete_user("reader")
    assert not any(uid in key for key in limiter.storage.storage)


def test_calendar_cache_outage(site, monkeypatch):
    link = calendar_link(site)

    def unavailable(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(limiter.storage, "get", unavailable)
    assert site.app.test_client().get(link).status_code == 200
