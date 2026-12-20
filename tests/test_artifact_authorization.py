"""Authorization regressions for processed files and queued jobs."""

from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4
from zipfile import ZipFile

import pytest
from celery.result import AsyncResult
from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState
from gramps.gen.lib import Media
from gramps.gen.lib.json_utils import object_to_dict
from werkzeug.exceptions import HTTPException

from gramps_webapi.api import tasks
from gramps_webapi.api.media import MediaHandlerS3
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, modify_user, user_db
from gramps_webapi.auth.const import ROLE_DISABLED, ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG
from gramps_webapi.util.task_state import run_tracked

EXPORT = "/api/exporters/gramps/file"
ARCHIVE = "/api/media/archive/"
REPORT = '/api/reports/ancestor_report/file?options={"pid":"I0001"}'
TRANSACTIONS = "/api/transactions/?background=true"
PRIVATE_MEDIA = "synthetic-private.txt"


def headers(client, username):
    """Log in to get a JWT for the account's current role."""
    response = client.post("/api/token/", json={"username": username, "password": "pw"})
    assert response.status_code == 200, response.json
    return {"Authorization": f"Bearer {response.json['access_token']}"}


def note_payload():
    """Build a synthetic transaction for queue tests."""
    handle = uuid4().hex
    return [
        {
            "type": "add",
            "_class": "Note",
            "handle": handle,
            "old": None,
            "new": {
                "_class": "Note",
                "handle": handle,
                "gramps_id": "N0100",
                "text": {"_class": "StyledText", "string": "Synthetic note"},
            },
        }
    ]


@pytest.fixture
def client(monkeypatch, tmp_path):
    """Use a real empty Gramps tree and an isolated user database."""
    name = f"Artifact authorization {uuid4().hex}"
    dbman = CLIDbManager(DbState())
    path, _ = dbman.create_new_db_cli(name, dbid="sqlite")
    try:
        tree = Path(path).name
        monkeypatch.setenv(ENV_CONFIG_FILE, TEST_AUTH_CONFIG)
        app = create_app(
            config_from_env=False,
            config={
                "TESTING": True,
                "RATELIMIT_ENABLED": False,
                "DISABLE_TELEMETRY": True,
                "USER_DB_URI": f"sqlite:///{tmp_path / 'users.sqlite'}",
                "EXPORT_DIR": str(tmp_path / "exports"),
                "REPORT_DIR": str(tmp_path / "reports"),
                "MEDIA_BASE_DIR": str(tmp_path),
                "MEDIA_PREFIX_TREE": False,
            },
        )
        with app.app_context():
            user_db.create_all()
            for username, role in (
                ("guest", ROLE_GUEST),
                ("member", ROLE_MEMBER),
                ("owner", ROLE_OWNER),
            ):
                add_user(name=username, password="pw", role=role, tree=tree)
        test_client = app.test_client()
        owner_headers = headers(test_client, "owner")
        for person_id, private in (("I0001", True), ("I0002", False)):
            response = test_client.post(
                "/api/people/",
                json={
                    "_class": "Person",
                    "gramps_id": person_id,
                    "private": private,
                    "primary_name": {"_class": "Name", "first_name": "Synthetic"},
                },
                headers=owner_headers,
            )
            assert response.status_code == 201, response.json
        (tmp_path / PRIVATE_MEDIA).write_text("Synthetic private media")
        media = Media()
        media.gramps_id = "O0001"
        media.set_path(PRIVATE_MEDIA)
        media.set_mime_type("text/plain")
        media.set_privacy(True)
        response = test_client.post(
            "/api/objects/", headers=owner_headers, json=[object_to_dict(media)]
        )
        assert response.status_code == 201, response.json
        yield test_client
    finally:
        dbman.remove_database(name)


@pytest.mark.parametrize("endpoint", [EXPORT, ARCHIVE, REPORT])
def test_private_file_requires_requester_and_current_private_access(client, endpoint):
    member_headers = headers(client, "member")
    result = client.post(endpoint, headers=member_headers)
    assert result.status_code == 201, result.json
    url = result.json["url"]

    assert client.get(url, headers=headers(client, "owner")).status_code == 404
    with client.application.app_context():
        modify_user("member", role=ROLE_GUEST)

    assert client.get(url, headers=member_headers).status_code == 401
    assert client.get(url, headers=headers(client, "member")).status_code == 404
    # Denied downloads did not consume the file.
    with client.application.app_context():
        modify_user("member", role=ROLE_MEMBER)
    with client.get(url, headers=headers(client, "member")) as response:
        assert response.status_code == 200
        if endpoint == ARCHIVE:
            with ZipFile(BytesIO(response.data)) as archive:
                assert PRIVATE_MEDIA in archive.namelist()


def test_public_archive_downloads_for_its_requester(client):
    guest_headers = headers(client, "guest")
    result = client.post(ARCHIVE, headers=guest_headers)
    assert result.status_code == 201, result.json
    url = result.json["url"]
    assert client.get(url, headers=headers(client, "owner")).status_code == 404
    with client.get(url, headers=guest_headers) as response:
        assert response.status_code == 200
        assert response.mimetype == "application/zip"
        with ZipFile(BytesIO(response.data)) as archive:
            assert PRIVATE_MEDIA not in archive.namelist()


def test_processed_public_export_survives_requesters_demotion(client):
    result = client.post(f"{EXPORT}?private=true", headers=headers(client, "member"))
    assert result.status_code == 201, result.json
    with client.application.app_context():
        modify_user("member", role=ROLE_GUEST)
    with client.get(result.json["url"], headers=headers(client, "member")) as response:
        assert response.status_code == 200


def test_private_archive_is_authorized_before_signing_s3_redirect(client, monkeypatch):
    member_headers = headers(client, "member")
    result = client.post(ARCHIVE, headers=member_headers)
    assert result.status_code == 201, result.json
    url = result.json["url"]
    handler = Mock(spec=MediaHandlerS3)
    handler.get_file_archive_url.return_value = "https://example.com/synthetic.zip"
    monkeypatch.setattr(
        "gramps_webapi.api.resources.export_media.get_media_handler",
        lambda *args, **kwargs: handler,
    )
    assert client.get(url, headers=member_headers).status_code == 307
    handler.reset_mock()

    with client.application.app_context():
        modify_user("member", role=ROLE_GUEST)

    response = client.get(url, headers=headers(client, "member"))
    assert response.status_code == 404
    assert "Location" not in response.headers
    handler.get_file_archive_url.assert_not_called()


def test_processed_legacy_file_without_authorization_is_not_found(client):
    path = Path(client.application.config["EXPORT_DIR"], f"{uuid4()}.gramps")
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"old export")
    response = client.get(
        f"{EXPORT}/processed/{path.name}", headers=headers(client, "owner")
    )
    assert response.status_code == 404
    assert path.is_file()


def dispatch(client, task, endpoint, username, **request_args):
    """Dispatch through the real endpoint without contacting a broker."""
    task_id = str(uuid4())
    result = Mock(spec=AsyncResult, id=task_id)
    auth = headers(client, username)
    with (
        patch.dict(
            client.application.config, CELERY_CONFIG={"task_always_eager": False}
        ),
        patch.object(task, "apply_async", return_value=result) as apply_async,
    ):
        response = client.post(endpoint, headers=auth, **request_args)
    assert response.status_code == 202, response.json
    assert apply_async.call_args.kwargs["task_id"] == task_id
    return (
        response.json["task"]["href"],
        task_id,
        apply_async.call_args.kwargs["kwargs"],
    )


def test_queued_transaction_rejects_disabled_requester_before_writing(client):
    payload = note_payload()
    _, _, kwargs = dispatch(
        client, tasks.process_transactions, TRANSACTIONS, "owner", json=payload
    )
    assert kwargs["token_version"] == 0
    with client.application.app_context():
        modify_user("owner", role=ROLE_DISABLED)
        with pytest.raises(HTTPException) as exc:
            tasks.process_transactions.run(**kwargs)
        assert exc.value.code == 403

    response = client.get(
        f"/api/notes/{payload[0]['handle']}", headers=headers(client, "member")
    )
    assert response.status_code == 404


@pytest.mark.parametrize("new_role", [ROLE_DISABLED, ROLE_GUEST, ROLE_MEMBER])
def test_queued_export_rejects_revoked_version_before_opening_tree(client, new_role):
    _, _, kwargs = dispatch(client, tasks.export_db, EXPORT, "member")
    assert kwargs["token_version"] == 0
    with (
        client.application.app_context(),
        patch.object(tasks, "get_db_outside_request") as open_db,
    ):
        if new_role == ROLE_MEMBER:
            modify_user("member", role=ROLE_DISABLED)
        modify_user("member", role=new_role)
        with pytest.raises(HTTPException) as exc:
            tasks.export_db.run(**kwargs)
        assert exc.value.code == 403
    open_db.assert_not_called()


def test_export_rechecks_authorization_before_releasing_file(client, monkeypatch):
    _, _, kwargs = dispatch(client, tasks.export_db, EXPORT, "member")
    real_export = tasks.run_export

    def export_then_demote(*args, **options):
        result = real_export(*args, **options)
        modify_user("member", role=ROLE_GUEST)
        return result

    monkeypatch.setattr(tasks, "run_export", export_then_demote)
    with client.application.app_context(), pytest.raises(HTTPException) as exc:
        tasks.export_db.run(**kwargs)
    assert exc.value.code == 403
    assert not list(Path(client.application.config["EXPORT_DIR"]).glob("*.gramps"))


def test_private_task_result_requires_requester_and_current_private_access(client):
    href, task_id, kwargs = dispatch(client, tasks.export_db, EXPORT, "member")
    with client.application.app_context():
        expected = run_tracked(task_id, lambda: tasks.export_db.run(**kwargs))
    response = client.get(href, headers=headers(client, "member"))
    assert response.status_code == 200
    assert response.json["result_object"] == expected
    assert client.get(href, headers=headers(client, "owner")).status_code == 404
    with client.application.app_context():
        modify_user("member", role=ROLE_GUEST)
    assert client.get(href, headers=headers(client, "member")).status_code == 404
