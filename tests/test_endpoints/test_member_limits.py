"""Reading limits for accounts that may see private records."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import open_database
from gramps.gen.lib import Person, Surname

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

    def call(path, name="member", method="GET", **kwargs):
        return call.app.test_client().open(
            f"/api{path}",
            method=method,
            headers={"Authorization": f"Bearer {tokens[name]}"},
            **kwargs,
        )

    call.app, call.start, call.ids = app, start, ids
    call.handles, call.path = handles, root / "member_reading.sqlite3"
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


def test_walker(site):
    received = 0
    for handle in site.handles[: SIZE // 10]:
        answer = site(f"/people/{handle}")
        if answer.status_code != 200:
            break
        received += 1
    assert received == 200
    assert answer.status_code == 403
    assert answer.json["error"]["type"] == "member_paused"
    assert answer.headers["Cache-Control"] == "no-store"
    assert "Retry-After" not in answer.headers
    assert site("/people/").status_code == 403
    assert site("/users/-/").status_code == 200
    assert site("/metadata/").status_code == 200
    assert "researcher" not in site("/metadata/").json
    assert site("/metadata/?surnames=true").status_code == 403
    assert site.app.test_client().post(
        "/api/token/", json={"username": "member", "password": PASSWORD}
    ).status_code == 200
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
    from gramps_webapi.api.member_limits import ROUTES

    assert {r.endpoint for r in site.app.url_map.iter_rules()} == set(ROUTES)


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
        answer = site(path)
        assert answer.status_code == 429
        assert answer.json["error"]["type"] == "member_break"
        assert answer.headers["Retry-After"] == "600"
        assert answer.headers["Cache-Control"] == "no-store"
        now += 300
        assert site(path).headers["Retry-After"] == "300"
        now += 301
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
        assert steps()["records"][100] == 1
    keys = [key for key in limiter.storage.storage if "member-reading" in key]
    assert all(site.handles[0] not in key and "127.0.0.1" not in key for key in keys)
    assert all(site.ids["member"] not in k for k in keys if "step" in k)
    assert site("/people/?gramps_id=I0000").status_code in (200, 404)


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
    assert site("/people/").status_code == 403
    assert len(site("/people/", "editor").json) == SIZE


def test_handles_and_small_limit(site):
    site.app = site.start(MEMBER_EXTREME_IMAGES="12,100,1000")
    handles = ",".join(site.handles[:103] + ["missing"])
    path = f"/people/?handles={handles}&keys=handle,note_list"
    answer = site(path)
    assert len(answer.json) == 6
    assert int(answer.headers["X-Total-Count"]) == 103
    assert site(path + "&page=2&pagesize=1000").json == site(
        f"/people/?handles={','.join(site.handles[6:12])}&keys=handle,note_list"
    ).json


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
    assert site(path).status_code == 403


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


def test_search(site, monkeypatch):
    from gramps_webapi.api.resources import search

    class Index:
        def search(self, page, pagesize, **options):
            start = (page - 1) * pagesize
            return SIZE, [
                {"handle": handle, "object_type": "person", "rank": rank}
                for rank, handle in enumerate(
                    site.handles[start : start + pagesize], start
                )
            ]

    monkeypatch.setattr(search, "get_search_indexer", lambda tree: Index())
    answer = site("/search/?query=Sample&pagesize=900")
    assert len(answer.json) == 100
    assert int(answer.headers["X-Total-Count"]) == SIZE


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
    assert site("/users/-/reading/").json == {"mode": "extreme", "state": "paused"}
    assert site(path).status_code == 403
    assert decision(site, "closed").status_code == 200
    assert site(path).status_code == 403
    assert decision(site, "open").status_code == 200
    assert site(path).status_code == 200
    assert site("/users/-/reading/").json == {"mode": "extreme", "state": "open"}


def test_free_expires(site, monkeypatch):
    from datetime import datetime, timezone
    import time

    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    site.app = site.start(MEMBER_EXTREME_RECORDS="2,4,8")
    until = datetime.fromtimestamp(now + 7 * 86400, timezone.utc).isoformat()
    assert decision(site, "free", until=until).status_code == 200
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
    assert site(f"/people/{site.handles[0]}").status_code == 403
    row = states(site)["states"][0]
    assert row["amount"] == 200
    assert row["kind"] == "records"
    assert row["breaks"] == 0
    assert site.handles[0] not in str(row)
    assert site("/users/reading/steps/", "owner").json["records"]["100"] == 1
    assert decision(site, "open").status_code == 200
    assert states(site)["states"][0]["amount"] is None
    assert site(path).status_code == 200
    assert decision(site, "closed").status_code == 200
    decided = states(site)["states"][0]["decided"]
    site.app = site.start(MEMBER_LIMIT_MODE="off")
    row = states(site)["states"][0]
    assert row["state"] == "open"
    assert row["decided"] == decided
    assert site("/users/-/reading/").json == {"state": "open", "mode": "off"}


def test_decision_validation(site):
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
    for _ in range(3):
        headers = {"HTTP_IF_NONE_MATCH": answer.headers["ETag"]}
        assert site(path, environ_base=headers).status_code == 304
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

