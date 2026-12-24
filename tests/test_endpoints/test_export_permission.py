#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      David Straub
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

"""Tests for exporting the whole tree, which is for admins unless set."""

from unittest.mock import patch

import pytest

from gramps_webapi.auth.const import (
    ROLE_ADMIN,
    ROLE_EDITOR,
    ROLE_GUEST,
    ROLE_MEMBER,
    ROLE_OWNER,
)

from gramps_webapi.app import parse_switch

from . import BASE_URL, get_test_client
from .util import fetch_header

FILE_ID = "00000000-0000-4000-8000-000000000000"
ROUTES = [
    ("POST", "/exporters/gramps/file"),
    ("GET", "/exporters/gramps/file"),
    ("GET", f"/exporters/gramps/file/processed/{FILE_ID}.gramps"),
    ("POST", "/media/archive/"),
    ("GET", f"/media/archive/{FILE_ID}.zip"),
    ("GET", "/reports/indiv_complete/file"),
    ("POST", "/reports/indiv_complete/file"),
    ("GET", f"/reports/indiv_complete/file/processed/{FILE_ID}.txt"),
]


def _open(role, method, path):
    client = get_test_client()
    return client.open(
        BASE_URL + path, method=method, headers=fetch_header(client, role=role)
    )


def _export_flag(role):
    return _open(role, "GET", "/metadata/").json["server"]["export"]


@pytest.mark.parametrize("role", [ROLE_GUEST, ROLE_MEMBER])
@pytest.mark.parametrize("method, path", ROUTES)
def test_export_is_refused_below_editor(role, method, path):
    assert _open(role, method, path).status_code == 403


@pytest.mark.parametrize("role", [ROLE_EDITOR, ROLE_OWNER, ROLE_ADMIN])
def test_editors_and_above_can_export(role):
    assert _open(role, "POST", "/exporters/gramps/file").status_code == 201
    # past the permission check: there is no such file
    for method, path in ROUTES[2], ROUTES[4], ROUTES[7]:
        assert _open(role, method, path).status_code == 404
    assert _export_flag(role) is True


def test_setting_lets_members_export_but_never_guests():
    assert _export_flag(ROLE_MEMBER) is False
    config = get_test_client().application.config
    assert config["MEMBERS_CAN_EXPORT"] is False
    with patch.dict(config, {"MEMBERS_CAN_EXPORT": True}):
        assert _open(ROLE_MEMBER, "POST", "/exporters/gramps/file").status_code == 201
        assert _export_flag(ROLE_MEMBER) is True
        assert _open(ROLE_GUEST, "POST", "/exporters/gramps/file").status_code == 403
        assert _export_flag(ROLE_GUEST) is False


def test_members_still_see_the_list_of_formats():
    assert _open(ROLE_MEMBER, "GET", "/exporters/").status_code == 200


def test_members_still_see_the_list_of_reports():
    assert _open(ROLE_MEMBER, "GET", "/reports/").status_code == 200


@pytest.mark.parametrize("value", [False, None, "", 0, "0", "False", "no", " Off "])
def test_a_setting_that_says_no_is_off(value):
    assert parse_switch("MEMBERS_CAN_EXPORT", value) is False


@pytest.mark.parametrize("value", [True, 1, "1", "True", "yes", "ON"])
def test_a_setting_that_says_yes_is_on(value):
    assert parse_switch("MEMBERS_CAN_EXPORT", value) is True


def test_an_unknown_setting_stops_the_start():
    with pytest.raises(ValueError, match="MEMBERS_CAN_EXPORT"):
        parse_switch("MEMBERS_CAN_EXPORT", "maybe")
