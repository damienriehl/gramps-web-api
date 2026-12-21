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
from copy import deepcopy
from unittest.mock import patch
from uuid import uuid4

from gramps.cli.clidbman import CLIDbManager
from gramps.gen.dbstate import DbState
from gramps.gen.lib import Attribute, Event, EventRef, Family, Person
from gramps.gen.lib.json_utils import object_to_dict

from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, get_guid, modify_user, user_db
from gramps_webapi.auth.const import ROLE_ADMIN, ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG
from gramps_webapi.dbmanager import WebDbManager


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

    def _add_citation(self):
        handle = uuid4().hex
        response = self.client.post(
            "/api/citations/",
            json={
                "_class": "Citation",
                "handle": handle,
                "gramps_id": f"C{handle[:8]}",
            },
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 201, response.json)
        return handle, response.json

    def _add_person(self, *note_handles, citation_handles=()):
        handle = uuid4().hex
        response = self.client.post(
            "/api/people/",
            json={
                "_class": "Person",
                "handle": handle,
                "gramps_id": f"I{handle[:8]}",
                "note_list": list(note_handles),
                "citation_list": list(citation_handles),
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

    def test_guard_refuses_retained_or_new_citation_link(self):
        for retain_link in (True, False):
            with self.subTest(retain_link=retain_link):
                citation, creation = self._add_citation()
                person, person_creation = self._add_person(
                    citation_handles=[citation] if retain_link else []
                )
                old = person_creation[0]["new"]
                new = deepcopy(old)
                new["primary_name"]["first_name"] = "Updated"
                new["citation_list"] = [citation]
                update = {
                    "type": "update",
                    "_class": "Person",
                    "handle": person,
                    "old": old,
                    "new": new,
                }
                deletion = {
                    "type": "delete",
                    "_class": "Citation",
                    "handle": citation,
                    "old": creation[0]["new"],
                    "new": None,
                }

                response = self._replay([update, deletion], guard_references="true")

                self._assert_conflict(response, "missing_reference: Citation")
                self.assertEqual(self._get(f"citations/{citation}").status_code, 200)
                saved = self._get(f"people/{person}").json
                self.assertEqual(
                    saved["primary_name"]["first_name"],
                    old["primary_name"]["first_name"],
                )
                self.assertEqual(saved["citation_list"], old["citation_list"])

    def _unlink_citation(self):
        citation, creation = self._add_citation()
        person, person_creation = self._add_person(citation_handles=[citation])
        old = person_creation[0]["new"]
        response = self._replay(
            [
                {
                    "type": "update",
                    "_class": "Person",
                    "handle": person,
                    "old": old,
                    "new": {**old, "citation_list": []},
                }
            ]
        )
        self.assertEqual(response.status_code, 200, response.json)
        return creation, person, response.json

    def test_guarded_update_only_inverse_refuses_missing_citation(self):
        creation, person, unlink = self._unlink_citation()
        self.assertEqual(self._replay(creation, undo=True).status_code, 200)

        response = self._replay(unlink, undo=True, guard_references=True)

        self._assert_conflict(response, "missing_reference: Citation")
        self.assertEqual(self._get(f"people/{person}").json["citation_list"], [])

    def test_guarded_commit_rechecks_references_after_preview(self):
        creation, person, unlink = self._unlink_citation()
        history = self._get("transactions/history/?sort=-id")
        self.assertEqual(history.status_code, 200, history.json)
        preview = self._get(f"transactions/history/{history.json[0]['id']}/undo")
        self.assertEqual(preview.status_code, 200, preview.json)
        self.assertTrue(preview.json["can_undo_without_force"])

        # Commit a second writer's delete after the conflict preview.
        self.assertEqual(self._replay(creation, undo=True).status_code, 200)
        response = self._replay(unlink, undo=True, guard_references=True)

        self._assert_conflict(response, "missing_reference: Citation")
        self.assertEqual(self._get(f"people/{person}").json["citation_list"], [])

    def test_guarded_replay_allows_deleting_and_recreating_a_referenced_handle(self):
        note, creation = self._add_note()
        person, _ = self._add_person(note)
        add = creation[0]
        delete = {**add, "type": "delete", "old": add["new"], "new": None}

        response = self._replay([delete, add], guard_references=True)

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get(f"notes/{note}").status_code, 200)
        self.assertEqual(self._get(f"people/{person}").json["note_list"], [note])

    def test_guarded_replay_preserves_a_recreated_default_person(self):
        person, creation = self._add_person()
        dbmgr = WebDbManager(name=self.name, create_if_missing=False)
        db = dbmgr.get_db(force_unlock=True).db
        try:
            db.set_default_person_handle(person)
        finally:
            db.close()
        self.assertEqual(self._get("metadata/").json["default_person"], person)
        add = creation[0]
        delete = {**add, "type": "delete", "old": add["new"], "new": None}

        response = self._replay([delete, add], guard_references=True)

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get(f"people/{person}").status_code, 200)
        self.assertEqual(self._get("metadata/").json["default_person"], person)

        response = self._replay([delete], guard_references=True)

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get(f"people/{person}").status_code, 404)
        self.assertIsNone(self._get("metadata/").json["default_person"])

    def test_guarded_replay_checks_nested_references(self):
        missing_handle = uuid4().hex
        person, event, family = Person(), Event(), Family()
        event_ref = EventRef()
        event_ref.set_reference_handle(missing_handle)
        person.add_event_ref(event_ref)
        attribute = Attribute()
        attribute.add_citation(missing_handle)
        event.add_attribute(attribute)
        family.add_note(missing_handle)
        for obj, target_class in (
            (person, "Event"),
            (event, "Citation"),
            (family, "Note"),
        ):
            with self.subTest(target=target_class):
                obj.handle = uuid4().hex
                obj.gramps_id = f"X{obj.handle[:8]}"
                response = self._replay(
                    [
                        {
                            "type": "add",
                            "_class": type(obj).__name__,
                            "handle": obj.handle,
                            "old": None,
                            "new": object_to_dict(obj),
                        }
                    ],
                    guard_references=True,
                )
                self._assert_conflict(response, f"missing_reference: {target_class}")

    def test_guarded_undo_allows_unlinking_a_surviving_referrer(self):
        person, person_creation = self._add_person()
        citation, creation = self._add_citation()
        old = person_creation[0]["new"]
        new = {**old, "citation_list": [citation]}
        update = {
            "type": "update",
            "_class": "Person",
            "handle": person,
            "old": old,
            "new": new,
        }
        forward = self._replay([update])
        self.assertEqual(forward.status_code, 200, forward.json)
        response = self._replay(
            creation + forward.json, undo="true", guard_references="true"
        )

        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(self._get(f"citations/{citation}").status_code, 404)
        self.assertEqual(self._get(f"people/{person}").json["citation_list"], [])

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
            query_string={
                "expected_id": str(self.member_id),
                "expected_role": ROLE_MEMBER,
                "expected_email": "member@example.com",
                "expected_person_handle": "",
                "jwt": self.access_token,
            },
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

        self._assert_conflict(response, "expected state mismatch")
        for name, password in [("original", "member-pw"), ("member", "replacement-pw")]:
            details = self._get(f"users/{name}/").json
            self.assertIsNone(details["person_handle"])
            self.assertNotEqual(details["full_name"], body["full_name"])
            self.assertEqual(self._login(name, password).status_code, 200)

    def test_renamed_target_refuses_guarded_writes_with_expected_state_conflict(self):
        rename = self.client.put(
            "/api/users/member/", json={"name_new": "renamed"}, headers=self.headers
        )
        self.assertEqual(rename.status_code, 200, rename.json)
        token = self._login("renamed", "member-pw").json["access_token"]
        member_headers = {"Authorization": f"Bearer {token}"}
        query = {"expected_id": str(self.member_id)}
        for method, suffix, body in (
            ("PUT", "", {"password": "new-pw"}),
            ("DELETE", "", None),
            (
                "POST",
                "password/change",
                {"old_password": "member-pw", "new_password": "new-pw"},
            ),
            ("POST", "welcome/", None),
        ):
            with self.subTest(method=method, suffix=suffix):
                url = f"/api/users/member/{suffix}"
                response = self.client.open(
                    url,
                    method=method,
                    query_string=query,
                    headers=self.headers,
                    json=body,
                )
                self.assertEqual(response.status_code, 409, response.json)
                self.assertEqual(
                    response.json,
                    {"error": {"code": 409, "message": "expected state mismatch"}},
                )
                self.assertEqual(
                    self.client.open(
                        url, method=method, headers=self.headers, json=body
                    ).status_code,
                    404,
                )
                self.assertEqual(
                    self.client.open(
                        url,
                        method=method,
                        query_string=query,
                        headers=member_headers,
                        json=body,
                    ).status_code,
                    403,
                )
                self.assertEqual(
                    self.client.open(
                        url, method=method, query_string=query, json=body
                    ).status_code,
                    401,
                )
        self.assertEqual(self._login("renamed", "member-pw").status_code, 200)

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
        self._assert_conflict(response, "expected state mismatch")
        response = self.client.post(
            "/api/users/member/password/change",
            query_string=query,
            json={"old_password": "member-pw", "new_password": "new-pw"},
            headers=self.headers,
        )
        self._assert_conflict(response, "expected state mismatch")
        self.assertEqual(self._login("member", "member-pw").status_code, 200)

    def test_any_expected_state_mismatch_leaves_account_unchanged(self):
        before = self._get("users/member/").json
        for query in (
            {"expected_role": ROLE_MEMBER + 1},
            {"expected_email": "previous@example.com"},
            {"expected_person_handle": uuid4().hex},
        ):
            with self.subTest(query=query):
                response = self.client.put(
                    "/api/users/member/",
                    query_string=query,
                    json={"email": "changed@example.com", "password": "new-pw"},
                    headers=self.headers,
                )
                self._assert_conflict(response, "expected state mismatch")
                self.assertEqual(self._get("users/member/").json, before)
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

    def test_named_writes_check_tree_and_target_authority_before_expected_state(self):
        other_tree_name = f"Test write guards {uuid4().hex}"
        path, _ = self.dbman.create_new_db_cli(other_tree_name, dbid="sqlite")
        self.addCleanup(self.dbman.remove_database, other_tree_name)
        with self.app.app_context():
            add_user(name="higher", password="test-pw", role=ROLE_ADMIN, tree=self.tree)
            add_user(
                name="other",
                password="test-pw",
                role=ROLE_MEMBER,
                tree=os.path.basename(path),
            )
        for target, role in (("higher", ROLE_ADMIN), ("other", ROLE_MEMBER)):
            for method, suffix, body in (
                ("PUT", "", {"full_name": "Updated"}),
                ("DELETE", "", None),
                (
                    "POST",
                    "password/change",
                    {"old_password": "test-pw", "new_password": "changed"},
                ),
                ("POST", "welcome/", None),
            ):
                with self.subTest(target=target, method=method, suffix=suffix):
                    for expected_role in (role, ROLE_OWNER):
                        response = self.client.open(
                            f"/api/users/{target}/{suffix}",
                            method=method,
                            query_string={"expected_role": expected_role},
                            headers=self.headers,
                            json=body,
                        )
                        self.assertEqual(response.status_code, 403, response.json)

    def test_welcome_only_dispatches_for_the_expected_state(self):
        url = "/api/users/member/welcome/"
        with patch("gramps_webapi.api.resources.user.run_task") as dispatch:
            for query in (
                {"expected_id": str(uuid4())},
                {"expected_email": "previous@example.com"},
            ):
                response = self.client.post(
                    url, query_string=query, headers=self.headers
                )
                self._assert_conflict(response, "expected state mismatch")
            dispatch.assert_not_called()

            response = self.client.post(
                url,
                query_string={"expected_id": str(self.member_id), "locale": "de"},
                headers=self.headers,
            )
            self.assertEqual(response.status_code, 201, response.json)
            self.assertEqual(dispatch.call_args.kwargs["email"], "member@example.com")
            self.assertEqual(dispatch.call_args.kwargs["locale"], "de")

    def test_anonymous_reset_trigger_ignores_expected_state(self):
        url = "/api/users/member/password/reset/trigger/"
        for expected_state in (
            {},
            {
                "expected_id": str(self.member_id),
                "expected_email": "member@example.com",
            },
            {"expected_id": str(uuid4())},
            {"expected_role": ROLE_OWNER},
            {"expected_email": "previous@example.com"},
            {"expected_person_handle": uuid4().hex},
            {"expected_id": "ignored", "expected_role": "ignored"},
        ):
            with self.subTest(fields=tuple(expected_state)):
                with patch("gramps_webapi.api.resources.user.run_task") as dispatch:
                    response = self.client.post(
                        url, query_string={**expected_state, "locale": "de"}
                    )
                    self.assertEqual(response.status_code, 201, response.json)
                    self.assertEqual(response.data, b"")
                    dispatch.assert_called_once()
                    self.assertEqual(
                        dispatch.call_args.kwargs["email"], "member@example.com"
                    )
                    self.assertEqual(dispatch.call_args.kwargs["locale"], "de")

    def test_anonymous_reset_trigger_acknowledges_smtp_failure(self):
        url = "/api/users/{}/password/reset/trigger/"
        with patch(
            "gramps_webapi.api.util.smtplib.SMTP_SSL",
            side_effect=ConnectionRefusedError,
        ) as smtp:
            with self.assertLogs(self.app.logger, level="ERROR") as logs:
                existing = self.client.post(url.format("member"))
                missing = self.client.post(url.format("missing"))
        smtp.assert_called_once()
        self.assertEqual((existing.status_code, existing.data), (201, b""))
        self.assertEqual((missing.status_code, missing.data), (201, b""))
        self.assertIn("Password reset email", "\n".join(logs.output))
