#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#

"""Tests for JWT access-token revocation and scoped token claims."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest
from flask_jwt_extended import create_access_token, decode_token
from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState

from gramps_webapi.app import create_app
from gramps_webapi.auth import (
    add_user,
    create_user_access_token,
    get_guid,
    get_name_and_token_version,
    get_pwhash,
    get_user_details,
    hash_password,
    modify_user,
    user_db,
    verify_password,
)
from gramps_webapi.auth.const import (
    ACCESS_TOKEN_SCOPE_SYNC,
    CLAIM_LIMITED_SCOPE,
    CLAIM_TOKEN_VERSION,
    PERMISSIONS,
    ROLE_ADMIN,
    ROLE_DISABLED,
    ROLE_EDITOR,
    ROLE_MEMBER,
    ROLE_OWNER,
    SCOPE_CREATE_ADMIN,
    SCOPE_CREATE_OWNER,
)
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG

NOTES_URL = "/api/notes/"
NOTE = {"_class": "Note", "text": {"_class": "StyledText", "string": "Test note"}}


@pytest.fixture
def tree():
    name = "Test access token revocation"
    manager = CLIDbManager(DbState())
    path, _ = manager.create_new_db_cli(name, dbid="sqlite")
    try:
        yield Path(path).name
    finally:
        manager.remove_database(name)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv(ENV_CONFIG_FILE, TEST_AUTH_CONFIG)
    app = create_app(
        config={
            "TESTING": True,
            "MEDIA_PREFIX_TREE": True,
            "RATELIMIT_ENABLED": False,
            "DISABLE_TELEMETRY": True,
            "USER_DB_URI": f"sqlite:///{tmp_path / 'users.sqlite'}",
        },
        config_from_env=False,
    )
    with app.app_context():
        user_db.create_all()
    return app


@pytest.fixture
def editor(app, tree):
    with app.app_context():
        add_user(name="editor", password="test-password", role=ROLE_EDITOR, tree=tree)
    return "editor"


def auth_header(token):
    return {"Authorization": f"Bearer {token}"}


def login(client, username):
    response = client.post(
        "/api/token/", json={"username": username, "password": "test-password"}
    )
    assert response.status_code == 200, response.json
    return response.json


def assert_revoked(response):
    assert response.status_code == 401
    assert response.json["message"] == "Token has been revoked"


def test_disabling_editor_revokes_access_token(app, editor):
    client = app.test_client()
    tokens = login(client, editor)
    headers = auth_header(tokens["access_token"])
    assert client.post(NOTES_URL, headers=headers, json=NOTE).status_code == 201
    assert client.get(NOTES_URL, headers=headers).status_code == 200

    with app.app_context():
        claims = decode_token(tokens["access_token"])
        refresh_claims = decode_token(tokens["refresh_token"])
        assert claims[CLAIM_TOKEN_VERSION] == refresh_claims[CLAIM_TOKEN_VERSION] == 0
        assert "scope" not in claims
        modify_user(name=editor, role=ROLE_DISABLED)

    assert_revoked(client.post(NOTES_URL, headers=headers, json=NOTE))
    assert_revoked(client.get(NOTES_URL, headers=headers))
    refresh = client.post(
        "/api/token/refresh/", headers=auth_header(tokens["refresh_token"])
    )
    assert refresh.status_code == 403
    assert refresh.json["error"]["message"] == "Token has been revoked"

    with app.app_context():
        modify_user(name=editor, role=ROLE_MEMBER)

    assert_revoked(client.post(NOTES_URL, headers=headers, json=NOTE))
    assert_revoked(client.get(NOTES_URL, headers=headers))
    new_headers = auth_header(login(client, editor)["access_token"])
    assert client.get(NOTES_URL, headers=new_headers).status_code == 200
    assert client.post(NOTES_URL, headers=new_headers, json=NOTE).status_code == 403


def test_demoting_editor_revokes_session_tokens(app, editor):
    client = app.test_client()
    tokens = login(client, editor)
    headers = auth_header(tokens["access_token"])
    assert client.post(NOTES_URL, headers=headers, json=NOTE).status_code == 201

    with app.app_context():
        modify_user(name=editor, role=ROLE_MEMBER)

    assert_revoked(client.post(NOTES_URL, headers=headers, json=NOTE))
    assert_revoked(client.get(NOTES_URL, headers=headers))
    refresh = client.post(
        "/api/token/refresh/", headers=auth_header(tokens["refresh_token"])
    )
    assert refresh.status_code == 403
    assert refresh.json["error"]["message"] == "Token has been revoked"

    new_headers = auth_header(login(client, editor)["access_token"])
    assert client.get(NOTES_URL, headers=new_headers).status_code == 200
    assert client.post(NOTES_URL, headers=new_headers, json=NOTE).status_code == 403


@pytest.mark.parametrize("new_role", [ROLE_MEMBER, ROLE_EDITOR])
def test_promotion_or_unchanged_role_preserves_access_token(app, tree, new_role):
    with app.app_context():
        add_user(name="member", password="test-password", role=ROLE_MEMBER, tree=tree)

    client = app.test_client()
    headers = auth_header(login(client, "member")["access_token"])

    with app.app_context():
        modify_user(name="member", role=new_role)

    assert client.get(NOTES_URL, headers=headers).status_code == 200


def test_demotion_with_password_change_increments_token_version_once(app, editor):
    with app.app_context():
        guid = str(get_guid(editor))
        _, original_version = get_name_and_token_version(guid)

        modify_user(name=editor, password="new-test-password", role=ROLE_DISABLED)

        _, new_version = get_name_and_token_version(guid)
        assert new_version == original_version + 1


def test_concurrent_password_changes_increment_token_version_twice(
    app, editor, monkeypatch
):
    with app.app_context():
        guid = str(get_guid(editor))
        _, original_version = get_name_and_token_version(guid)

    both_changing = Barrier(2)

    def synchronized_hash(password):
        both_changing.wait(timeout=10)
        return hash_password(password)

    def change_password(password):
        with app.app_context():
            modify_user(name=editor, password=password)

    monkeypatch.setattr("gramps_webapi.auth.hash_password", synchronized_hash)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(change_password, ["first-test-password", "second-test-password"]))

    with app.app_context():
        assert get_name_and_token_version(guid)[1] == original_version + 2


@pytest.mark.parametrize("reuse_username", [False, True])
@pytest.mark.parametrize("use_email", [False, True])
def test_login_keeps_one_account_snapshot(
    app, editor, tree, monkeypatch, reuse_username, use_email
):
    email = "snapshot-editor@example.invalid"
    with app.app_context():
        original_id = str(get_guid(editor))
        if use_email:
            modify_user(name=editor, email=email)

    def verify_during_account_change(**kwargs):
        verified = verify_password(**kwargs)
        with app.app_context():
            if reuse_username:
                modify_user(
                    name=editor,
                    name_new="original-editor",
                    email="renamed-editor@example.invalid" if use_email else None,
                    role=ROLE_MEMBER,
                )
                add_user(
                    name=editor,
                    password="replacement",
                    email=email if use_email else None,
                    role=ROLE_EDITOR,
                    tree=tree,
                )
            else:
                modify_user(name=editor, role=ROLE_MEMBER)
        return verified

    monkeypatch.setattr(
        "gramps_webapi.auth.verify_password", verify_during_account_change
    )
    client = app.test_client()
    token = login(client, email if use_email else editor)["access_token"]
    with app.app_context():
        claims = decode_token(token)
    assert claims["sub"] == original_id
    assert claims[CLAIM_TOKEN_VERSION] == 0
    assert_revoked(client.get(NOTES_URL, headers=auth_header(token)))


@pytest.fixture
def reset_link(app, editor):
    with app.app_context():
        modify_user(editor, email="editor@example.invalid")
    with patch("gramps_webapi.api.tasks._send_password_reset_email") as send:
        response = app.test_client().post(
            f"/api/users/{editor}/password/reset/trigger/"
        )
        assert response.status_code == 201
    _, _, token, _ = send.call_args.args
    return token


def redeem_reset(app, token, password):
    return (
        app.test_client()
        .post(
            "/api/users/-/password/reset/",
            query_string={"jwt": token},
            json={"new_password": password},
        )
        .status_code
    )


def test_reset_redemption_concurrent_requests_allow_one_write(
    app, editor, reset_link, monkeypatch
):
    both_hashing = Barrier(2)

    def synchronized_hash(password):
        both_hashing.wait(timeout=10)
        return hash_password(password)

    monkeypatch.setattr("gramps_webapi.auth.hash_password", synchronized_hash)
    passwords = ["reset-one", "reset-two"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(
            pool.map(lambda pw: redeem_reset(app, reset_link, pw), passwords)
        )

    assert sorted(statuses) == [201, 409]
    with app.app_context():
        assert verify_password(passwords[statuses.index(201)], get_pwhash(editor))


def test_reset_redemption_follows_id_across_username_reassignment(
    app, editor, tree, reset_link, monkeypatch
):
    with app.app_context():
        add_user("replacement", "replacement-password", tree=tree)

    def rename_while_hashing(password):
        with app.app_context():
            modify_user(editor, name_new="renamed-editor")
            modify_user("replacement", name_new=editor)
        return hash_password(password)

    monkeypatch.setattr("gramps_webapi.auth.hash_password", rename_while_hashing)
    assert redeem_reset(app, reset_link, "new-password") == 201
    with app.app_context():
        assert verify_password("new-password", get_pwhash("renamed-editor"))
        assert verify_password("replacement-password", get_pwhash(editor))


def test_reset_redemption_compares_version_on_write(
    app, editor, reset_link, monkeypatch
):
    def demote_while_hashing(password):
        with app.app_context():
            modify_user(editor, role=ROLE_MEMBER)
        return hash_password(password)

    monkeypatch.setattr("gramps_webapi.auth.hash_password", demote_while_hashing)
    assert redeem_reset(app, reset_link, "new-password") == 409
    with app.app_context():
        assert verify_password("test-password", get_pwhash(editor))


def test_reset_redemption_compares_address_on_write(
    app, editor, reset_link, monkeypatch
):
    def change_address_while_hashing(password):
        with app.app_context():
            modify_user(editor, email="new-address@example.invalid")
        return hash_password(password)

    monkeypatch.setattr(
        "gramps_webapi.auth.hash_password", change_address_while_hashing
    )
    assert redeem_reset(app, reset_link, "new-password") == 409
    with app.app_context():
        assert verify_password("test-password", get_pwhash(editor))


@pytest.mark.parametrize("method", ["login", "refresh", "sync"])
def test_issuance_keeps_its_version_if_demoted_before_signing(
    app, editor, monkeypatch, method
):
    client = app.test_client()
    refresh = login(client, editor)["refresh_token"]
    with app.app_context():
        _, sync = create_user_access_token(
            editor, ACCESS_TOKEN_SCOPE_SYNC, "Test device"
        )

    def demote_after_permissions(**_):
        with app.app_context():
            modify_user(name=editor, role=ROLE_MEMBER)
        return False

    monkeypatch.setattr(
        "gramps_webapi.api.resources.token.is_tree_disabled", demote_after_permissions
    )
    if method == "login":
        token = login(client, editor)["access_token"]
    else:
        if method == "refresh":
            exchange = client.post("/api/token/refresh/", headers=auth_header(refresh))
        else:
            exchange = client.post("/api/token/sync/", json={"token": sync})
        assert exchange.status_code == 200, exchange.json
        token = exchange.json["access_token"]

    with app.app_context():
        assert decode_token(token)[CLAIM_TOKEN_VERSION] == 0
    assert_revoked(client.get(NOTES_URL, headers=auth_header(token)))


def test_pre_upgrade_access_token_is_revoked(app, editor, tree):
    with app.app_context():
        token = create_access_token(
            identity=str(get_guid(editor)),
            additional_claims={
                "permissions": list(PERMISSIONS[ROLE_EDITOR]),
                "tree": tree,
            },
        )

    response = app.test_client().get(NOTES_URL, headers=auth_header(token))
    assert_revoked(response)


def test_sync_exchange_marks_scope_and_revokes_with_account(app, editor):
    with app.app_context():
        _, persistent_token = create_user_access_token(
            editor, ACCESS_TOKEN_SCOPE_SYNC, "Test device"
        )

    client = app.test_client()
    exchange = client.post("/api/token/sync/", json={"token": persistent_token})
    assert exchange.status_code == 200, exchange.json
    token = exchange.json["access_token"]
    with app.app_context():
        claims = decode_token(token)
    assert claims["scope"] == ACCESS_TOKEN_SCOPE_SYNC
    assert claims[CLAIM_TOKEN_VERSION] == 0
    headers = auth_header(token)
    assert client.get(NOTES_URL, headers=headers).status_code == 200

    with app.app_context():
        modify_user(name=editor, role=ROLE_DISABLED)

    assert_revoked(client.get(NOTES_URL, headers=headers))


@pytest.mark.parametrize(
    ("with_tree", "scope", "role"),
    [(True, SCOPE_CREATE_OWNER, ROLE_OWNER), (False, SCOPE_CREATE_ADMIN, ROLE_ADMIN)],
)
def test_create_owner_flow(app, tree, with_tree, scope, role):
    client = app.test_client()
    tree_arg = {"tree": tree} if with_tree else {}
    response = client.post("/api/token/create_owner/", json=tree_arg)
    assert response.status_code == 201, response.json
    token = response.json["access_token"]
    with app.app_context():
        assert decode_token(token)[CLAIM_LIMITED_SCOPE] == scope

    response = client.post(
        "/api/users/first-user/create_owner/",
        headers=auth_header(token),
        json={
            "password": "test-password",
            "full_name": "First User",
            "email": "first@example.com",
            **tree_arg,
        },
    )
    assert response.status_code == 201, response.json
    with app.app_context():
        assert get_user_details("first-user")["role"] == role
