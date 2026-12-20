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

"""Tests for guarded transaction replay and username-addressed writes."""

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState

from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, get_guid, modify_user, user_db
from gramps_webapi.auth.const import ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG


class TestWriteGuards(unittest.TestCase):
    """Exercise both opt-in guards through the API using synthetic records."""

    def setUp(self):
        self.name = f"Test write guards {uuid4().hex}"
        self.dbman = CLIDbManager(DbState())
        path, _ = self.dbman.create_new_db_cli(self.name, dbid="sqlite")
        self.addCleanup(self.dbman.remove_database, self.name)
        self.tree = os.path.basename(path)
        with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_AUTH_CONFIG}):
            self.app = create_app(
                config={"TESTING": True, "RATELIMIT_ENABLED": False},
                config_from_env=False,
            )
        self.client = self.app.test_client()
        with self.app.app_context():
            user_db.create_all()
            add_user(name="owner", password="owner-pw", role=ROLE_OWNER, tree=self.tree)
            add_user(
                name="member",
                password="member-pw",
                email="member@example.com",
                role=ROLE_MEMBER,
                tree=self.tree,
            )
            self.member_id = get_guid("member")
        token = self._login("owner", "owner-pw")
        self.assertEqual(token.status_code, 200, token.json)
        self.access_token = token.json["access_token"]
        self.headers = {"Authorization": f"Bearer {self.access_token}"}

    def _login(self, username, password):
        return self.client.post(
            "/api/token/", json={"username": username, "password": password}
        )

    def _add_note(self):
        handle = uuid4().hex
        response = self.client.post(
            "/api/notes/",
            json={
                "_class": "Note",
                "handle": handle,
                "gramps_id": f"N{handle[:8]}",
                "text": {"_class": "StyledText", "string": "Synthetic note"},
            },
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 201, response.json)
        return handle, response.json

    def _add_person(self, *note_handles):
        handle = uuid4().hex
        response = self.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "handle": handle,
                "gramps_id": f"I{handle[:8]}",
                "note_list": list(note_handles),
            },
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 201, response.json)
        return handle, response.json

    def _replay(self, payload, **query):
        return self.client.post(
            "/api/transactions/", query_string=query, json=payload, headers=self.headers
        )

    def _get(self, path):
        return self.client.get(f"/api/{path}", headers=self.headers)

    def _assert_conflict(self, response, message):
        self.assertEqual(response.status_code, 409, response.json)
        self.assertEqual(response.json["error"]["message"], message)

    def test_guarded_undo_refuses_external_reference_without_changes(self):
        note, creation = self._add_note()
        independent, independent_creation = self._add_note()
        person, _ = self._add_person(note)

        response = self._replay(
            creation + independent_creation, undo="true", guard_references="true"
        )
        self._assert_conflict(response, "external_reference: Person")
        self.assertEqual(self._get(f"notes/{note}").status_code, 200)
        self.assertEqual(self._get(f"notes/{independent}").status_code, 200)
        self.assertEqual(self._get(f"people/{person}").json["note_list"], [note])

    def test_guarded_undo_allows_referrer_in_payload(self):
        note, creation = self._add_note()
        person, person_creation = self._add_person(note)

        response = self._replay(
            creation + person_creation, undo="true", guard_references="true"
        )
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get(f"notes/{note}").status_code, 404)
        self.assertEqual(self._get(f"people/{person}").status_code, 404)

    def test_undo_without_guard_keeps_raw_replay_behavior(self):
        note, creation = self._add_note()
        person, _ = self._add_person(note)

        response = self._replay(creation, undo="true")
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get(f"notes/{note}").status_code, 404)
        self.assertEqual(self._get(f"people/{person}").status_code, 200)

    def test_guarded_forward_delete_also_refuses_external_reference(self):
        note, creation = self._add_note()
        self._add_person(note)
        deletion = {
            "type": "delete",
            "_class": "Note",
            "handle": note,
            "old": creation[0]["new"],
            "new": None,
        }

        response = self._replay([deletion], guard_references="true", background="true")
        self._assert_conflict(response, "external_reference: Person")
        self.assertEqual(self._get(f"notes/{note}").status_code, 200)

    def test_matching_id_allows_password_and_person_link_update(self):
        person, _ = self._add_person()
        response = self.client.put(
            "/api/users/member/",
            query_string={"expected_id": str(self.member_id), "jwt": self.access_token},
            json={"password": "new-pw", "person_handle": person},
        )

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get("users/member/").json["person_handle"], person)
        self.assertEqual(self._login("member", "new-pw").status_code, 200)

    def test_reused_username_refuses_old_id_without_changes(self):
        person, _ = self._add_person()
        with self.app.app_context():
            modify_user(name="member", name_new="original")
            add_user(
                name="member",
                password="replacement-pw",
                role=ROLE_MEMBER,
                tree=self.tree,
            )
        body = {"full_name": "Changed", "password": "new-pw", "person_handle": person}

        response = self.client.put(
            "/api/users/member/",
            query_string={"expected_id": str(self.member_id)},
            json=body,
            headers=self.headers,
        )

        self._assert_conflict(response, "expected_id mismatch")
        for name, password in [("original", "member-pw"), ("member", "replacement-pw")]:
            details = self._get(f"users/{name}/").json
            self.assertIsNone(details["person_handle"])
            self.assertNotEqual(details["full_name"], body["full_name"])
            self.assertEqual(self._login(name, password).status_code, 200)

    def test_update_without_expected_id(self):
        response = self.client.put(
            "/api/users/member/", json={"full_name": "Updated"}, headers=self.headers
        )

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get("users/member/").json["full_name"], "Updated")

    def test_delete_and_password_change_refuse_a_mismatched_id(self):
        query = {"expected_id": str(uuid4())}
        response = self.client.delete(
            "/api/users/member/", query_string=query, headers=self.headers
        )
        self._assert_conflict(response, "expected_id mismatch")
        response = self.client.post(
            "/api/users/member/password/change",
            query_string=query,
            json={"old_password": "member-pw", "new_password": "new-pw"},
            headers=self.headers,
        )
        self._assert_conflict(response, "expected_id mismatch")
        self.assertEqual(self._login("member", "member-pw").status_code, 200)

    def test_delete_accepts_query_jwt_with_expected_id(self):
        response = self.client.delete(
            "/api/users/member/",
            query_string={"expected_id": str(self.member_id), "jwt": self.access_token},
        )

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get("users/member/").status_code, 404)

    def test_password_change_accepts_query_jwt_with_expected_id(self):
        response = self.client.post(
            "/api/users/member/password/change",
            query_string={"expected_id": str(self.member_id), "jwt": self.access_token},
            json={"old_password": "member-pw", "new_password": "new-pw"},
        )

        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(self._login("member", "new-pw").status_code, 200)

    def test_user_email_routes_only_dispatch_for_the_expected_id(self):
        for path in ("welcome/", "password/reset/trigger/"):
            with self.subTest(path=path):
                url = f"/api/users/member/{path}"
                with patch("gramps_webapi.api.resources.user.run_task") as dispatch:
                    response = self.client.post(
                        url,
                        query_string={"expected_id": str(uuid4())},
                        headers=self.headers,
                    )
                    self._assert_conflict(response, "expected_id mismatch")
                    dispatch.assert_not_called()

                    response = self.client.post(
                        url,
                        query_string={"expected_id": str(self.member_id), "locale": "de"},
                        headers=self.headers,
                    )
                    self.assertEqual(response.status_code, 201, response.json)
                    self.assertEqual(
                        dispatch.call_args.kwargs["email"], "member@example.com"
                    )
                    self.assertEqual(dispatch.call_args.kwargs["locale"], "de")
