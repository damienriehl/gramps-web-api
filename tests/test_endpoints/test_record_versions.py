"""Conditional object saves and reads using synthetic tree records."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState

from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, user_db
from gramps_webapi.auth.const import ROLE_EDITOR, ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_EMPTY_GRAMPS_AUTH_CONFIG


@pytest.fixture
def tree(monkeypatch, request):
    name = f"Record versions {uuid4().hex}"
    manager = CLIDbManager(DbState())
    path, _ = manager.create_new_db_cli(name, dbid="sqlite")
    request.addfinalizer(lambda: manager.remove_database(name))
    monkeypatch.setenv(ENV_CONFIG_FILE, TEST_EMPTY_GRAMPS_AUTH_CONFIG)
    app = create_app(
        config_from_env=False,
        config={"TREE": name, "TESTING": True, "RATELIMIT_ENABLED": False},
    )
    client = app.test_client()
    users = {
        "a": ROLE_EDITOR,
        "b": ROLE_OWNER,
        "member": ROLE_MEMBER,
        "guest": ROLE_GUEST,
    }
    with app.app_context():
        user_db.create_all()
        for user, role in users.items():
            add_user(
                name=user, password="test-pass", role=role, tree=path.split("/")[-1]
            )
    headers = {}
    for user in users:
        token = client.post(
            "/api/token/", json={"username": user, "password": "test-pass"}
        )
        assert token.status_code == 200, token.json
        headers[user] = {"Authorization": f"Bearer {token.json['access_token']}"}
    return app, client, headers


def read(tree, path, user="a"):
    _, client, headers = tree
    response = client.get(f"/api/{path}", headers=headers[user])
    assert response.status_code == 200, response.json
    return response.json


def add(tree, route, **data):
    _, client, headers = tree
    response = client.post(f"/api/{route}/", headers=headers["b"], json=data)
    assert response.status_code == 201, response.json
    record = next(item["new"] for item in response.json if item["type"] == "add")
    assert "record_version" not in record
    return record["handle"]


def save(tree, path, record, user="a", **headers):
    _, client, auth = tree
    return client.put(f"/api/{path}", headers=auth[user] | headers, json=record)


def assert_stale(response, current):
    assert response.status_code == 409, response.json
    assert response.json["error"]["reason"] == "record_changed"
    assert response.json["error"]["current_change"] == current["change"]


@pytest.mark.parametrize("nested", [False, True])
def test_stale_family_save_keeps_new_child_and_history(tree, nested):
    parent = add(tree, "people")
    child = add(tree, "people")
    family = add(tree, "families", father_handle=parent)
    path = f"families/{family}"
    direct = read(tree, f"{path}?versions=1&extend=all&profile=all")
    if nested:
        old = read(tree, f"people/{parent}?versions=1&extend=all&profile=all")[
            "extended"
        ]["families"][0]
    else:
        old = direct
    assert old["record_version"] == direct["record_version"]

    newer = read(tree, f"{path}?versions=1&extend=all&profile=all", user="b")
    newer["child_ref_list"] = [{"ref": child, "frel": "Birth", "mrel": "Birth"}]
    response = save(tree, path, newer, user="b")
    assert response.status_code == 200, response.json
    saved = read(tree, path)
    history = read(tree, "transactions/history/?old=1&new=1")

    assert_stale(save(tree, path, old), saved)
    assert read(tree, path) == saved
    assert [ref["ref"] for ref in saved["child_ref_list"]] == [child]
    assert read(tree, f"people/{child}")["parent_family_list"] == [family]
    assert read(tree, "transactions/history/?old=1&new=1") == history
    extended = read(tree, f"people/{child}?versions=1&extend=all")["extended"]
    version = read(tree, f"{path}?versions=1")["record_version"]
    assert extended["primary_parent_family"]["record_version"] == version
    assert extended["parent_families"][0]["record_version"] == version


def test_stale_person_save_keeps_new_family(tree):
    person = add(tree, "people")
    path = f"people/{person}"
    old = read(tree, f"{path}?versions=1")
    family = add(tree, "families", father_handle=person)
    current = read(tree, path)
    history = read(tree, "transactions/history/")
    assert_stale(save(tree, path, old), current)
    assert read(tree, path)["family_list"] == [family]
    assert read(tree, f"families/{family}")["father_handle"] == person
    assert read(tree, "transactions/history/") == history


def test_same_second_and_versionless_saves(tree, monkeypatch):
    from gramps.plugins.db.dbapi import dbapi

    with monkeypatch.context() as frozen:
        frozen.setattr(dbapi, "time", SimpleNamespace(time=lambda: 1700000000))
        event = add(tree, "events", description="First")
        path = f"events/{event}"
        old = read(tree, f"{path}?versions=1")
        first = save(tree, path, {**old, "description": "Second"}, user="b")
        assert first.status_code == 200, first.json
        assert "record_version" not in first.json[0]["new"]
        current = read(tree, f"{path}?versions=1")
        assert old["change"] == current["change"]
        assert old["record_version"] != current["record_version"]
        assert_stale(save(tree, path, old), current)
        assert_stale(save(tree, path, {**current, "record_version": None}), current)

        legacy = deepcopy(old)
        del legacy["record_version"]
        response = save(tree, path, legacy)
        assert response.status_code == 200, response.json
        assert read(tree, path)["description"] == "First"


@pytest.mark.parametrize("legacy_etag", [False, True])
def test_rechecks_after_another_writer_commits(tree, monkeypatch, legacy_etag):
    from gramps_webapi.api.resources.base import GrampsObjectResourceHelper

    app, client, headers = tree
    event = add(tree, "events", description="Original")
    path = f"events/{event}"
    request_headers = {}
    if legacy_etag:
        response = client.get(f"/api/{path}", headers=headers["a"])
        assert response.status_code == 200, response.json
        old = response.json
        request_headers["If-Match"] = response.headers["ETag"]
    else:
        old = read(tree, f"{path}?versions=1")
    newer = read(tree, path, user="b")

    writable = GrampsObjectResourceHelper.db_handle_writable.fget
    intervened = False

    def open_for_write(resource):
        nonlocal intervened
        if not intervened:
            intervened = True
            with app.app_context():
                result = save(
                    tree, path, {**newer, "description": "Writer B"}, user="b"
                )
                assert result.status_code == 200, result.json
        return writable(resource)

    monkeypatch.setattr(
        GrampsObjectResourceHelper, "db_handle_writable", property(open_for_write)
    )
    result = save(tree, path, {**old, "description": "Writer A"}, **request_headers)
    current = read(tree, path)
    if legacy_etag:
        assert result.status_code == 412, result.json
    else:
        assert_stale(result, current)
    assert current["description"] == "Writer B"


def test_version_projection_and_access_cache(tree):
    event = add(tree, "events", description="Synthetic event")
    person = add(tree, "people", event_ref_list=[{"ref": event}])
    path = f"people/{person}"
    query = "?versions=1&extend=all&strip=1"
    row = read(tree, path + query)
    assert (
        row["extended"]["events"][0]["record_version"]
        == read(tree, f"events/{event}?versions=1")["record_version"]
    )
    assert read(tree, f"people/?handles={person}&versions=1&keys=record_version") == [
        {"record_version": row["record_version"]}
    ]
    assert "record_version" not in read(tree, path + query + "&skipkeys=record_version")
    # Editors and Members share private visibility. Warm both request orders.
    for user in ("member", "guest"):
        assert "record_version" not in read(tree, path + query, user=user)
        assert (
            "record_version"
            not in read(tree, f"people/?handles={person}&versions=1", user=user)[0]
        )
    assert read(tree, path + query) == row
    assert "record_version" not in read(tree, path)


def test_hidden_record_and_read_only_account_cannot_write(tree):
    _, client, headers = tree
    event = add(tree, "events", private=True)
    person = add(tree, "people", event_ref_list=[{"ref": event}])
    path = f"people/{person}"
    assert read(tree, path + "?versions=1&extend=all")["extended"]["events"][0][
        "record_version"
    ]
    guest = read(tree, path + "?versions=1&extend=all", user="guest")
    assert guest["extended"]["events"] == []
    assert "record_version" not in guest
    assert (
        client.get(
            f"/api/events/{event}?versions=1", headers=headers["guest"]
        ).status_code
        == 404
    )
    assert save(tree, path, guest, user="guest").status_code == 403


def test_filtered_editor_uses_stored_birth_version(tree, monkeypatch):
    from flask import request
    from gramps.plugins.db.dbapi import dbapi

    from gramps_webapi.api import birth_date_access, util
    from gramps_webapi.api.access import AccessPolicy

    app, _, headers = tree
    app.config["LIVING_BIRTH_DATES"] = "month"
    original = util.request_policy

    def editor_policy(tree_id):
        if request.headers.get("Authorization") == headers["a"]["Authorization"]:
            return AccessPolicy(view_private=True, full_birth_dates=False)
        return original(tree_id)

    monkeypatch.setattr(util, "request_policy", editor_policy)
    monkeypatch.setattr(birth_date_access, "request_policy", editor_policy)
    monkeypatch.setattr(dbapi, "time", SimpleNamespace(time=lambda: 1700000000))
    event = add(tree, "events", type="Birth", date={"dateval": [8, 3, 2000, False]})
    add(tree, "people", event_ref_list=[{"ref": event, "role": "Primary"}])
    path = f"events/{event}"
    old = read(tree, path + "?versions=1")
    owner = read(tree, path + "?versions=1", user="b")
    assert old["date"]["dateval"][0] == 0
    assert owner["date"]["dateval"][0] == 8
    assert old["record_version"] == owner["record_version"]

    # A current version gets past the stale check but still needs confirmation
    # to replace the full birth date with a month-only date.
    result = save(tree, path, old)
    assert result.status_code == 409, result.json
    assert result.json["error"]["reason"] == "less_exact"

    owner["date"]["dateval"][0] = 9
    result = save(tree, path, owner, user="b")
    assert result.status_code == 200, result.json
    current = read(tree, path + "?versions=1")
    assert current["date"] == old["date"]
    assert_stale(save(tree, path, old), current)
    stored = read(tree, path, user="b")
    assert stored["date"]["dateval"][0] == 9

    result = save(
        tree, path, {**current, "date": stored["date"], "description": "Edited"}
    )
    assert result.status_code == 200, result.json


def test_post_does_not_accept_record_version(tree):
    _, client, headers = tree
    history = read(tree, "transactions/history/")
    response = client.post(
        "/api/people/", headers=headers["a"], json={"record_version": "x"}
    )
    assert response.status_code == 400, response.json
    assert read(tree, "transactions/history/") == history


@pytest.mark.parametrize(
    ("route", "ref_list"), [("events", "event_ref_list"), ("media", "media_list")]
)
def test_history_undo_guards_later_references(tree, route, ref_list):
    _, client, headers = tree
    if route == "media":
        response = client.post(
            "/api/transactions/",
            headers=headers["b"],
            json=[
                {
                    "type": "add",
                    "_class": "Media",
                    "handle": "synthetic-media",
                    "old": None,
                    "new": {
                        "_class": "Media",
                        "handle": "synthetic-media",
                        "gramps_id": "O0001",
                    },
                }
            ],
        )
        assert response.status_code == 200, response.json
        handle = "synthetic-media"
    else:
        handle = add(tree, route)
    history = read(tree, "transactions/history/?sort=-id")
    path = f"transactions/history/{history[0]['id']}/undo"
    assert read(tree, path)["can_undo_without_force"]
    person = add(tree, "people", **{ref_list: [{"ref": handle}]})

    check = read(tree, path)
    assert not check["can_undo_without_force"]
    assert [conflict["conflict_type"] for conflict in check["conflicts"]] == [
        "external_reference"
    ]
    history = read(tree, "transactions/history/")
    result = client.post(f"/api/{path}", headers=headers["a"])
    assert result.status_code == 409, result.json
    assert read(tree, f"{route}/{handle}")
    assert read(tree, f"people/{person}")[ref_list][0]["ref"] == handle
    assert read(tree, "transactions/history/") == history

    result = client.post(f"/api/{path}?force=1", headers=headers["a"])
    assert result.status_code == 200, result.json
    assert client.get(f"/api/{route}/{handle}", headers=headers["a"]).status_code == 404
    assert read(tree, f"people/{person}")[ref_list][0]["ref"] == handle
