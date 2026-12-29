"""Privacy changes are visible even while the writer or search index lags."""

import gzip
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from gramps.gen.db.txn import DbTxn
from gramps.gen.lib import Name, Person

from gramps_webapi.api.cache import get_db_last_change_timestamp
from gramps_webapi.api.search import get_search_indexer
from gramps_webapi.api.util import close_db
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, user_db
from gramps_webapi.auth.const import ROLE_GUEST, ROLE_MEMBER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG
from gramps_webapi.dbmanager import WebDbManager
from gramps_webapi.tree_changes import (
    mark_tree_change,
    tree_cache_revision,
    tree_last_change,
)

HANDLE = "hiding-test-person"
PUBLIC_NAME = "Vesper"
FORMER_NAME = "Quillwick"
PERSON_URL = f"/api/people/{HANDLE}?keys=handle,alternate_names"


@pytest.fixture(scope="module")
def api():
    manager = WebDbManager(name="Hiding at once")
    with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_AUTH_CONFIG}):
        app = create_app(
            config={
                "TESTING": True,
                "RATELIMIT_ENABLED": False,
                "COMPRESS_MIN_SIZE": 1,
                "COMPRESS_EVALUATE_CONDITIONAL_REQUEST": True,
                "COMPRESS_STREAMING_ENDPOINT_CONDITIONAL": ["api.person"],
            },
            config_from_env=False,
        )
    client = app.test_client()
    with app.app_context():
        user_db.create_all()
        for name, role in (("reader", ROLE_GUEST), ("member", ROLE_MEMBER)):
            add_user(name=name, password="test", role=role, tree=manager.dirname)
    headers = {}
    for name in ("reader", "member"):
        response = client.post(
            "/api/token/", json={"username": name, "password": "test"}
        )
        assert response.status_code == 200
        headers[name] = {"Authorization": f"Bearer {response.json['access_token']}"}
    return app, client, manager, headers


@pytest.fixture
def writer(api):
    _, _, manager, _ = api
    setup = manager.get_db(readonly=False).db
    try:
        person = Person()
        person.handle = HANDLE
        person.get_primary_name().set_first_name(PUBLIC_NAME)
        former = Name()
        former.set_first_name(FORMER_NAME)
        person.add_alternate_name(former)
        with DbTxn("Add a person", setup, batch=True) as txn:
            setup.add_person(person, txn)
    finally:
        close_db(setup)
    db = manager.get_db(readonly=False).db
    try:
        yield db
    finally:
        try:
            with DbTxn("Remove test person", db) as txn:
                db.remove_person(HANDLE, txn)
        finally:
            close_db(db)


def hide_name(db, txn, change_time=None):
    person = db.get_person_from_handle(HANDLE)
    person.get_alternate_names()[0].set_privacy(True)
    db.commit_person(person, txn, change_time=change_time)


@pytest.mark.parametrize("conditional", [False, True], ids=["saved-answer", "etag"])
def test_hide_before_writer_closes(api, writer, conditional):
    _, client, _, headers = api
    request_headers = dict(headers["reader"])
    if conditional:
        request_headers["Accept-Encoding"] = "gzip"
    first = client.get(PERSON_URL, headers=request_headers)
    assert first.status_code == 200
    body = gzip.decompress(first.data) if conditional else first.data
    assert FORMER_NAME.encode() in body
    etag = first.headers["ETag"]
    if conditional:
        request_headers["If-None-Match"] = etag
        assert client.get(PERSON_URL, headers=request_headers).status_code == 304
    with DbTxn("Hide former name", writer) as txn:
        hide_name(writer, txn)
    response = client.get(PERSON_URL, headers=request_headers)
    assert response.status_code == 200
    body = gzip.decompress(response.data) if conditional else response.data
    assert FORMER_NAME.encode() not in body
    assert response.headers["ETag"] != etag


def test_abort_keeps_saved_answer(api, writer):
    app, client, manager, headers = api
    request_headers = {**headers["reader"], "Accept-Encoding": "gzip"}
    first = client.get(PERSON_URL, headers=request_headers)
    assert first.status_code == 200
    assert FORMER_NAME.encode() in gzip.decompress(first.data)
    with app.app_context():
        before = get_db_last_change_timestamp(manager.dirname)
    with pytest.raises(RuntimeError, match="cancel edit"):
        with DbTxn("Aborted hide", writer) as txn:
            hide_name(writer, txn)
            raise RuntimeError("cancel edit")
    with app.app_context():
        assert get_db_last_change_timestamp(manager.dirname) == before
    response = client.get(
        PERSON_URL, headers={**request_headers, "If-None-Match": first.headers["ETag"]}
    )
    assert response.status_code == 304


@pytest.mark.parametrize("filename", ["meta_data.db", "sqlite.db"])
def test_replaced_tree_file_changes_etag(api, writer, tmp_path, filename):
    _, client, _, headers = api
    for name, stamp in (
        ("meta_data.db", 2),
        ("sqlite.db", 1),
        ("webapi-last-change", 3),
    ):
        path = tmp_path / name
        path.write_text(str(stamp * 1_000_000_000))
        os.utime(path, (stamp, stamp))
    request_headers = {**headers["reader"], "Accept-Encoding": "gzip"}
    with patch(
        "gramps_webapi.api.cache.get_db_manager",
        return_value=SimpleNamespace(path=tmp_path),
    ):
        first = client.get(PERSON_URL, headers=request_headers)
        assert first.status_code == 200
        request_headers["If-None-Match"] = first.headers["ETag"]
        assert client.get(PERSON_URL, headers=request_headers).status_code == 304
        replacement = tmp_path / "replacement"
        replacement.touch()
        os.utime(replacement, (1, 1))
        replacement.replace(tmp_path / filename)
        response = client.get(PERSON_URL, headers=request_headers)
        assert response.status_code == 200
        assert response.headers["ETag"] != first.headers["ETag"]


def test_quick_commits_advance_mark(api, writer, monkeypatch):
    app, _, manager, _ = api
    monkeypatch.setattr("time.time_ns", lambda: 1)
    with app.app_context():
        before = get_db_last_change_timestamp(manager.dirname)
        with DbTxn("Hide former name", writer, batch=True) as txn:
            hide_name(writer, txn)
        first = get_db_last_change_timestamp(manager.dirname)
        person = writer.get_person_from_handle(HANDLE)
        person.get_primary_name().set_first_name("Aster")
        with DbTxn("Edit public name", writer) as txn:
            writer.commit_person(person, txn)
        second = get_db_last_change_timestamp(manager.dirname)
    assert before < first < second


def test_damaged_mark_invalidates_reads_and_is_repaired(tmp_path, monkeypatch):
    directory = str(tmp_path)
    marker = tmp_path / "webapi-last-change"
    metadata = tmp_path / "meta_data.db"
    metadata.touch()
    os.utime(metadata, (10, 10))
    # Make the saved mark equal the damaged file's mtime and later than its ctime.
    stamp = time.time_ns() + 60_000_000_000
    monkeypatch.setattr("time.time_ns", lambda: stamp)
    mark_tree_change(directory)
    good_stamp = tree_last_change(directory)
    good_revision = tree_cache_revision(directory)
    monkeypatch.setattr("time.time_ns", lambda: 1)

    marker.write_bytes(b"damaged")
    os.utime(marker, ns=(good_stamp, good_stamp))
    damaged_stamp = tree_last_change(directory)
    damaged_revision = tree_cache_revision(directory)
    assert damaged_stamp != good_stamp
    assert damaged_revision != good_revision
    assert tree_cache_revision(directory) == damaged_revision

    mark_tree_change(directory)
    repaired = int(marker.read_bytes())
    assert repaired > max(good_stamp, damaged_stamp)
    assert tree_last_change(directory) == repaired


def test_writable_marker_advances_when_utime_is_denied(api, writer, monkeypatch):
    app, _, manager, _ = api
    monkeypatch.setattr("time.time_ns", lambda: 1)
    with app.app_context():
        before = get_db_last_change_timestamp(manager.dirname)
        with patch("os.utime", side_effect=PermissionError):
            with DbTxn("Hide former name", writer) as txn:
                hide_name(writer, txn)
        assert get_db_last_change_timestamp(manager.dirname) > before


def test_undo_and_redo_advance_mark(api, writer):
    app, _, manager, _ = api
    with app.app_context():
        with DbTxn("Hide former name", writer) as txn:
            hide_name(writer, txn)
        committed = get_db_last_change_timestamp(manager.dirname)
        writer.undodb.undo()
        undone = get_db_last_change_timestamp(manager.dirname)
        assert (
            not writer.get_person_from_handle(HANDLE).get_alternate_names()[0].private
        )
        writer.undodb.redo()
        redone = get_db_last_change_timestamp(manager.dirname)
        assert writer.get_person_from_handle(HANDLE).get_alternate_names()[0].private
    assert committed < undone < redone


def test_name_group_advances_mark(api, writer):
    app, _, manager, _ = api
    with app.app_context():
        before = get_db_last_change_timestamp(manager.dirname)
        writer.set_name_group_mapping("Quillbrook", "Quillbriar")
        assert get_db_last_change_timestamp(manager.dirname) > before


def test_failed_mark_keeps_committed_write(api, writer, caplog):
    _, _, manager, _ = api
    with patch(
        "gramps_webapi.tree_changes.open",
        side_effect=OSError("marker unavailable"),
        create=True,
    ):
        with DbTxn("Hide former name", writer) as txn:
            hide_name(writer, txn)
    reader = manager.get_db().db
    try:
        assert reader.get_person_from_handle(HANDLE).get_alternate_names()[0].private
    finally:
        close_db(reader)
    assert "Could not mark tree change" in caplog.text


def search(api, query, who="reader", **args):
    _, client, _, headers = api
    response = client.get(
        "/api/search/", query_string={"query": query, **args}, headers=headers[who]
    )
    assert response.status_code == 200, response.json
    return int(response.headers["X-Total-Count"]), response.json


def build_index(api, writer):
    app, _, manager, _ = api
    with app.app_context():
        index = get_search_indexer(manager.dirname)
        index.reindex_full(writer)
    return index


@pytest.mark.parametrize("same_second", [False, True], ids=["later", "same-second"])
def test_guest_current_public_name(api, writer, same_second):
    build_index(api, writer)
    total, hits = search(api, FORMER_NAME)
    assert total == 1
    assert [hit["handle"] for hit in hits] == [HANDLE]
    change = writer.get_person_from_handle(HANDLE).change
    with DbTxn("Hide former name", writer) as txn:
        hide_name(writer, txn, change if same_second else change + 1)
    assert search(api, FORMER_NAME) == (0, [])
    assert search(api, f'"{FORMER_NAME}" AND {PUBLIC_NAME}') == (0, [])
    assert search(api, FORMER_NAME, page=2, pagesize=1) == (0, [])
    total, hits = search(api, f"{FORMER_NAME} OR {PUBLIC_NAME}")
    assert total == 1
    assert [(hit["handle"], hit["rank"]) for hit in hits] == [(HANDLE, 0)]
    assert search(api, PUBLIC_NAME)[0] == 1


def test_incremental_reindexes_same_second(api, writer):
    index = build_index(api, writer)
    change = writer.get_person_from_handle(HANDLE).change
    with DbTxn("Hide former name", writer) as txn:
        hide_name(writer, txn, change)
    assert writer.get_person_from_handle(HANDLE).change == change
    app, _, _, _ = api
    with app.app_context():
        index.reindex_incremental(writer)
    assert index.search(FORMER_NAME, page=1, pagesize=1, include_private=False) == (
        0,
        [],
    )
    assert search(api, FORMER_NAME) == (0, [])
    assert search(api, PUBLIC_NAME)[0] == 1


def test_incremental_writes_latest_edit(api, writer):
    index = build_index(api, writer)
    person = writer.get_person_from_handle(HANDLE)
    person.get_primary_name().set_first_name("Aster")
    with DbTxn("Rename person", writer) as txn:
        writer.commit_person(person, txn)

    def index_newer_edit(current, total):
        assert (current, total) == (0, 1)
        person.get_primary_name().set_first_name("Zinnia")
        with DbTxn("Rename person again", writer) as txn:
            writer.commit_person(person, txn)
        index.add_or_update_object(HANDLE, writer, "Person")

    index.reindex_incremental(writer, progress_cb=index_newer_edit)
    assert index.search("Zinnia", page=1, pagesize=1)[0] == 1
    assert index.search("Aster", page=1, pagesize=1)[0] == 0


def test_guest_list_checks_visibility_without_text_index(api, writer):
    build_index(api, writer)
    with patch(
        "gramps_webapi.api.search.indexer.temporary_people_index",
        side_effect=AssertionError("List queries need no text index"),
    ):
        total, hits = search(api, "*", pagesize=1)
        assert total == 1
        assert [(hit["handle"], hit["rank"]) for hit in hits] == [(HANDLE, 0)]
        assert search(api, "*", page=2, pagesize=1) == (1, [])
        person = writer.get_person_from_handle(HANDLE)
        person.set_privacy(True)
        with DbTxn("Hide person", writer) as txn:
            writer.commit_person(person, txn)
        assert search(api, "*") == (0, [])


def test_member_uses_same_search_hits(api, writer):
    build_index(api, writer)
    before_total, before = search(api, FORMER_NAME, who="member")
    assert before_total == 1
    change = writer.get_person_from_handle(HANDLE).change
    with DbTxn("Hide former name", writer) as txn:
        hide_name(writer, txn, change)
    after_total, after = search(api, FORMER_NAME, who="member")
    assert after_total == before_total
    assert [(hit["handle"], hit["rank"], hit["score"]) for hit in after] == [
        (hit["handle"], hit["rank"], hit["score"]) for hit in before
    ]
