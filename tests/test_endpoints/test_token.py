#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2023      David Straub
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

"""Tests for the `gramps_webapi.api` module."""

import unittest
from unittest.mock import patch
from unittest.mock import patch

from flask_jwt_extended.utils import decode_token
from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState

from gramps_webapi.app import create_app
from gramps_webapi.auth import User, add_user, get_guid, get_user_details, user_db
from gramps_webapi.auth.const import ROLE_DISABLED, ROLE_OWNER, ROLE_UNCONFIRMED
from gramps_webapi.auth.passwords import hash_password_salt
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG
from gramps_webapi.dbmanager import WebDbManager

from . import BASE_URL, TEST_USERS, get_test_client
from .util import fetch_header


class TestToken(unittest.TestCase):
    """Test cases for the /api/token endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_login_no_credentials(self):
        """Test login response no credentials."""
        rv = self.client.post(BASE_URL + "/token/")
        self.assertEqual(rv.status_code, 422)

    def test_login_wrong_password(self):
        """Test login response for wrong password."""
        rv = self.client.post(
            BASE_URL + "/token/",
            json={"username": TEST_USERS[ROLE_OWNER]["name"], "password": "notreal"},
        )
        self.assertEqual(rv.status_code, 403)
        self.assertEqual(rv.json["error"]["type"], "invalid_credentials")

    def test_login_wrong_username(self):
        """Test login response for wrong username."""
        rv = self.client.post(
            BASE_URL + "/token/",
            json={
                "username": "notreal",
                "password": TEST_USERS[ROLE_OWNER]["password"],
            },
        )
        self.assertEqual(rv.status_code, 403)
        self.assertEqual(rv.json["error"]["type"], "invalid_credentials")

    def test_login_unconfirmed_account(self):
        """Test login response for an unconfirmed account."""
        with self.client.application.app_context():
            add_user(
                name="unconfirmed_user",
                password="pw",
                role=ROLE_UNCONFIRMED,
            )
        rv = self.client.post(
            BASE_URL + "/token/",
            json={"username": "unconfirmed_user", "password": "pw"},
        )
        self.assertEqual(rv.status_code, 403)
        self.assertEqual(rv.json["error"]["message"], "Account not confirmed")
        self.assertEqual(rv.json["error"]["type"], "account_unconfirmed")

    def test_login_unconfirmed_account_wrong_password(self):
        """Test login response for an unconfirmed account with wrong password."""
        with self.client.application.app_context():
            add_user(
                name="unconfirmed_user_wrong_pw",
                password="pw",
                role=ROLE_UNCONFIRMED,
            )
        rv = self.client.post(
            BASE_URL + "/token/",
            json={"username": "unconfirmed_user_wrong_pw", "password": "notreal"},
        )
        self.assertEqual(rv.status_code, 403)
        self.assertEqual(rv.json["error"]["message"], "Invalid username or password")
        self.assertEqual(rv.json["error"]["type"], "invalid_credentials")

    def test_login_disabled_account(self):
        """Test login response for a disabled account."""
        with self.client.application.app_context():
            add_user(
                name="disabled_user",
                password="pw",
                role=ROLE_DISABLED,
            )
        rv = self.client.post(
            BASE_URL + "/token/",
            json={"username": "disabled_user", "password": "pw"},
        )
        self.assertEqual(rv.status_code, 403)
        self.assertEqual(rv.json["error"]["message"], "Account disabled")
        self.assertEqual(rv.json["error"]["type"], "account_disabled")

    def test_login_response(self):
        """Test login response."""
        rv = self.client.post(
            BASE_URL + "/token/",
            json={
                "username": TEST_USERS[ROLE_OWNER]["name"],
                "password": TEST_USERS[ROLE_OWNER]["password"],
            },
        )
        self.assertEqual(rv.status_code, 200)
        self.assertIn("access_token", rv.json)
        self.assertIn("refresh_token", rv.json)

    def test_login_email_resolves_one_account_with_exact_username_priority(self):
        """An exact username wins even when another account owns that address."""
        address = "login+tag@example.invalid"
        with self.client.application.app_context():
            tree = get_user_details(TEST_USERS[ROLE_OWNER]["name"])["tree"]
            add_user(
                "invite-0123abcd", "test-invite-password", email=address, tree=tree
            )
            invite_id = str(get_guid("invite-0123abcd"))
            add_user(address, "test-exact-password", tree=tree)
            exact_id = str(get_guid(address))

        for identifier, password, expected_id in (
            (address, "test-exact-password", exact_id),
            (f"  {address.upper()}  ", "test-invite-password", invite_id),
        ):
            with self.subTest(identifier=identifier):
                response = self.client.post(
                    BASE_URL + "/token/",
                    json={"username": identifier, "password": password},
                )
                self.assertEqual(response.status_code, 200)
                with self.client.application.app_context():
                    for key in ("access_token", "refresh_token"):
                        self.assertEqual(
                            decode_token(response.json[key])["sub"], expected_id
                        )

        response = self.client.post(
            BASE_URL + "/token/",
            json={"username": address, "password": "test-invite-password"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json["error"]["type"], "invalid_credentials")

    def test_login_email_shared_address(self):
        address = "login-ä@example.invalid"
        with self.client.application.app_context():
            tree = get_user_details(TEST_USERS[ROLE_OWNER]["name"])["tree"]
            add_user("email-first", "test-first", email=address, tree=tree)
            add_user("email-second", "test-second", email=address.upper(), tree=tree)
            add_user(
                "email-disabled", "test-disabled", email=address, role=ROLE_DISABLED
            )
            add_user(
                "email-unconfirmed",
                "test-pending",
                email=address,
                role=ROLE_UNCONFIRMED,
            )
            ids = {
                name: str(get_guid(name)) for name in ("email-first", "email-second")
            }

        for name, password in (
            ("email-first", "test-first"),
            ("email-second", "test-second"),
        ):
            with self.subTest(name=name):
                response = self.client.post(
                    BASE_URL + "/token/",
                    json={"username": f"  {address.upper()}  ", "password": password},
                )
                self.assertEqual(response.status_code, 200)
                for key in ("access_token", "refresh_token"):
                    with self.client.application.app_context():
                        self.assertEqual(
                            decode_token(response.json[key])["sub"], ids[name]
                        )

        response = self.client.post(
            BASE_URL + "/token/", json={"username": address, "password": "test-pending"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json["error"]["type"], "account_unconfirmed")

    def test_login_email_password_collision_counts_inactive_accounts(self):
        password = "test-shared-password"
        for index, (first_role, second_role) in enumerate(
            (
                (0, ROLE_DISABLED),
                (0, ROLE_UNCONFIRMED),
                (0, None),
                (ROLE_DISABLED, ROLE_DISABLED),
            )
        ):
            with self.subTest(roles=(first_role, second_role)):
                address = f"inactive-collision-{index}@example.invalid"
                with self.client.application.app_context():
                    tree = get_user_details(TEST_USERS[ROLE_OWNER]["name"])["tree"]
                    for candidate, role in enumerate((first_role, second_role)):
                        username = f"inactive-collision-{index}-{candidate}"
                        add_user(
                            username, password, email=address, role=role, tree=tree
                        )
                        if role is None:
                            User.query.filter_by(name=username).update({"role": None})
                    user_db.session.commit()

                response = self.client.post(
                    BASE_URL + "/token/",
                    json={"username": address, "password": password},
                )
                self.assertEqual(response.status_code, 403)
                self.assertEqual(
                    response.json["error"]["type"], "ambiguous_credentials"
                )
                self.assertNotIn("access_token", response.json)
                self.assertNotIn("refresh_token", response.json)

    def test_login_email_bounds_identifier_before_lookup(self):
        domain = "@example.invalid"
        address = "a" * (320 - len(domain)) + domain
        password = "test-password"
        with self.client.application.app_context():
            tree = get_user_details(TEST_USERS[ROLE_OWNER]["name"])["tree"]
            add_user("email-length-boundary", password, email=address, tree=tree)

        response = self.client.post(
            BASE_URL + "/token/", json={"username": address, "password": password}
        )
        self.assertEqual(response.status_code, 200)

        with patch("gramps_webapi.auth.resolve_login_users") as lookup:
            response = self.client.post(
                BASE_URL + "/token/",
                json={"username": f" {address}", "password": password},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json["error"]["type"], "invalid_credentials")
        lookup.assert_not_called()

    def test_login_email_password_collision_and_bounded_hash_work(self):
        address = "email-collision@example.invalid"
        missing = "email-missing@example.invalid"

        def login(identifier, password, expected_hashes=8):
            with patch(
                "gramps_webapi.auth.passwords.hash_password_salt",
                wraps=hash_password_salt,
            ) as hash_work:
                response = self.client.post(
                    BASE_URL + "/token/",
                    json={"username": identifier, "password": password},
                )
                self.assertEqual(hash_work.call_count, expected_hashes)
            return response

        with self.client.application.app_context():
            tree = get_user_details(TEST_USERS[ROLE_OWNER]["name"])["tree"]
            add_user("email-collision-0", "test-password", email=address, tree=tree)
        unknown = login(missing, "test-password")
        self.assertEqual(unknown.status_code, 403)
        self.assertEqual(login(address, "wrong-password").data, unknown.data)

        with self.client.application.app_context():
            for index in range(1, 8):
                add_user(
                    f"email-collision-{index}",
                    "test-password",
                    email=address,
                    tree=tree,
                )
        self.assertEqual(login(address, "wrong-password").data, unknown.data)
        ambiguous = login(address, "test-password")
        self.assertEqual(ambiguous.status_code, 403)
        self.assertEqual(
            ambiguous.json["error"],
            {
                "type": "ambiguous_credentials",
                "code": 403,
                "message": (
                    "More than one person uses this email and password. "
                    "Use 'Lost password?' to set a different password for one of you."
                ),
            },
        )
        with self.client.application.app_context():
            add_user(
                "email-collision-over-cap", "test-password", email=address, tree=tree
            )
        self.assertEqual(login(address, "test-password").data, unknown.data)

    def test_login_email_preserves_exact_whitespace_username(self):
        username = "  whitespace@example.invalid  "
        with self.client.application.app_context():
            tree = get_user_details(TEST_USERS[ROLE_OWNER]["name"])["tree"]
            add_user(username, "test-name", tree=tree)
            add_user(
                "whitespace-mailbox", "test-mail", email=username.strip(), tree=tree
            )
            expected_id = str(get_guid(username))
        for password, status in (("test-name", 200), ("test-mail", 403)):
            response = self.client.post(
                BASE_URL + "/token/", json={"username": username, "password": password}
            )
            self.assertEqual(response.status_code, status)
            if status == 200:
                with self.client.application.app_context():
                    self.assertEqual(
                        decode_token(response.json["access_token"])["sub"], expected_id
                    )

    def test_login_email_null_role_is_ineligible(self):
        username = "email-null-role"
        address = f"{username}@example.invalid"
        with self.client.application.app_context():
            add_user(username, "test-password", email=address)
            User.query.filter_by(name=username).update({"role": None})
            user_db.session.commit()
        for identifier in (username, address):
            response = self.client.post(
                BASE_URL + "/token/",
                json={"username": identifier, "password": "test-password"},
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json["error"]["type"], "invalid_credentials")

    def test_login_email_preserves_inactive_account_checks(self):
        """The correct password still cannot sign in to an inactive account."""
        for role, error_type in (
            (ROLE_DISABLED, "account_disabled"),
            (ROLE_UNCONFIRMED, "account_unconfirmed"),
        ):
            with self.subTest(role=role):
                username = f"login-inactive-{role}"
                address = f"{username}@example.invalid"
                with self.client.application.app_context():
                    add_user(
                        username, "test-inactive-password", email=address, role=role
                    )
                for password, expected_type in (
                    ("test-inactive-password", error_type),
                    ("test-wrong-password", "invalid_credentials"),
                ):
                    response = self.client.post(
                        BASE_URL + "/token/",
                        json={"username": address, "password": password},
                    )
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.json["error"]["type"], expected_type)

    def test_create_owner_response(self):
        """Test response to create_owner."""
        rv = self.client.get(f"{BASE_URL}/token/create_owner/")
        self.assertEqual(rv.status_code, 405)

    def test_create_owner_post_response(self):
        """Test response to create_owner."""
        rv = self.client.post(f"{BASE_URL}/token/create_owner/")
        self.assertEqual(rv.status_code, 405)

    def test_create_owner_tree_response(self):
        """Test response to create_owner."""
        headers = fetch_header(self.client)
        rv = self.client.get(f"{BASE_URL}/trees/-", headers=headers)
        assert rv.status_code == 200
        tree = rv.json["id"]
        rv = self.client.post(f"{BASE_URL}/token/create_owner/", json={"tree": tree})
        self.assertEqual(rv.status_code, 405)


class TestTokenRefresh(unittest.TestCase):
    """Test cases for the /api/token/refresh endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.client = get_test_client()

    def test_refresh_no_header(self):
        """Test refresh response no header."""
        rv = self.client.post(BASE_URL + "/token/refresh/")
        self.assertEqual(rv.status_code, 401)

    def test_refresh_bad_token(self):
        """Test refresh response bad token format."""
        rv = self.client.post(
            BASE_URL + "/token/refresh/", headers={"Authorization": "Bearer invalid"}
        )
        self.assertEqual(rv.status_code, 422)

    def test_refresh_wrong_token(self):
        """Test refresh response wrong token presented."""
        rv = self.client.post(
            BASE_URL + "/token/",
            json={
                "username": TEST_USERS[ROLE_OWNER]["name"],
                "password": TEST_USERS[ROLE_OWNER]["password"],
            },
        )
        self.assertEqual(rv.status_code, 200)
        access_token = rv.json["access_token"]
        rv = self.client.post(
            BASE_URL + "/token/refresh/",
            headers={"Authorization": "Bearer {}".format(access_token)},
        )
        self.assertEqual(rv.status_code, 422)

    def test_refresh_response(self):
        """Test refresh response."""
        rv = self.client.post(
            BASE_URL + "/token/",
            json={
                "username": TEST_USERS[ROLE_OWNER]["name"],
                "password": TEST_USERS[ROLE_OWNER]["password"],
            },
        )
        self.assertEqual(rv.status_code, 200)
        refresh_token = rv.json["refresh_token"]
        rv = self.client.post(
            BASE_URL + "/token/refresh/",
            headers={"Authorization": "Bearer {}".format(refresh_token)},
        )
        self.assertIn("access_token", rv.json)
        self.assertNotIn("refresh_token", rv.json)


class TestTokenCreateOwner(unittest.TestCase):
    """Test cases for the /api/token/create_owner endpoint."""

    @classmethod
    def setUpClass(cls):
        """Test class setup."""
        cls.name = "Test Web API"
        cls.dbman = CLIDbManager(DbState())
        _, _name = cls.dbman.create_new_db_cli(cls.name, dbid="sqlite")
        with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_AUTH_CONFIG}):
            cls.app = create_app(config_from_env=False)
        cls.app.config["TESTING"] = True
        cls.client = cls.app.test_client()
        with cls.app.app_context():
            user_db.create_all()
            db_manager = WebDbManager(name=cls.name, create_if_missing=False)
            cls.tree_id = db_manager.dirname

    @classmethod
    def tearDownClass(cls):
        cls.dbman.remove_database(cls.name)

    def test_create_admin_response_get(self):
        """Test response to create_owner."""
        rv = self.client.get(f"{BASE_URL}/token/create_owner/")
        self.assertEqual(rv.status_code, 200)
        self.assertIn("access_token", rv.json)
        encoded_token = rv.json["access_token"]
        with self.app.app_context():
            token = decode_token(encoded_token)
        assert token["limited_scope"] == "create_admin"

    def test_create_admin_response_post(self):
        """Test response to create_owner."""
        rv = self.client.post(f"{BASE_URL}/token/create_owner/")
        self.assertEqual(rv.status_code, 201)
        self.assertIn("access_token", rv.json)
        encoded_token = rv.json["access_token"]
        with self.app.app_context():
            token = decode_token(encoded_token)
        assert token["limited_scope"] == "create_admin"

    def test_create_admin_response_post_tree_wrong(self):
        """Test response to create_owner."""
        rv = self.client.post(
            f"{BASE_URL}/token/create_owner/", json={"tree": "idontexist"}
        )
        self.assertEqual(rv.status_code, 404)

    def test_create_admin_response_post_tree_empty_string(self):
        """Test response to create_owner."""
        rv = self.client.post(f"{BASE_URL}/token/create_owner/", json={"tree": ""})
        self.assertEqual(rv.status_code, 201)
        self.assertIn("access_token", rv.json)
        encoded_token = rv.json["access_token"]
        with self.app.app_context():
            token = decode_token(encoded_token)
        assert token["limited_scope"] == "create_admin"

    def test_create_admin_response_post_tree(self):
        """Test response to create_owner."""
        rv = self.client.post(
            f"{BASE_URL}/token/create_owner/", json={"tree": self.tree_id}
        )
        self.assertEqual(rv.status_code, 201)
        self.assertIn("access_token", rv.json)
        encoded_token = rv.json["access_token"]
        with self.app.app_context():
            token = decode_token(encoded_token)
        assert token["limited_scope"] == "create_owner"
