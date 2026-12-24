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

"""Pytest configuration."""

import os
from unittest.mock import patch

import pytest

# Configuration from the environment, such as the dev container's, would
# override the config each test sets up, so tests must never see it.
for _key in [key for key in os.environ if key.startswith("GRAMPSWEB_")]:
    del os.environ[_key]


@pytest.fixture(autouse=True, scope="module")
def clear_dbmanager_caches():
    """Start each test module with empty process-wide tree metadata caches.

    Tests remove trees directly with Gramps, which the caches don't notice,
    and Gramps can give a new tree the directory name of a removed one.
    """
    # imported here so that tests/__init__.py has set up GRAMPSHOME first
    from gramps_webapi.dbmanager import clear_caches

    clear_caches()


# These modules check what a user without ViewPrivate gets from routes that are
# refused to a Guest before they run, or use a Guest as any signed-in user. The
# checks behind the route list must hold on their own, so they run without it.
# tests/test_endpoints/test_guest_routes.py checks the list itself.
BEHIND_THE_GUEST_ROUTES = {
    "test_access_tokens",
    "test_artifact_authorization",
    "test_date_formats",
    "test_db_handle",
    "test_delete",
    "test_dna",
    "test_edit_by_handle",
    "test_etag",
    "test_facts",
    "test_filters",
    "test_jwt",
    "test_limiter",
    "test_list_paging",
    "test_media_archive",
    "test_media_cache_control",
    "test_reports",
    "test_paging_sort",
    "test_people_query",
    "test_place_coordinates",
    "test_privacy_canary",
    "test_private_lookups",
    "test_push_subscriptions",
    "test_put",
    "test_reports",
    "test_tasks",
    "test_telemetry",
    "test_timelines",
    "test_token_sync",
    "test_ydna",
}


@pytest.fixture(autouse=True, scope="module")
def behind_the_guest_routes(request):
    """Let a Guest reach every route in the modules listed above."""
    if request.module.__name__.rsplit(".", 1)[-1] not in BEHIND_THE_GUEST_ROUTES:
        yield
        return
    with patch("gramps_webapi.api.guest.is_guest_request", return_value=False):
        yield


# These modules check who may download an archive or export, for users of every
# role. That must hold on its own, so they run without the check of who may
# export at all, which tests/test_endpoints/test_export_permission.py covers.
BEHIND_THE_EXPORT_PERMISSION = {
    "test_artifact_authorization",
    "test_limiter",
    "test_media_archive",
    "test_media_cache_control",
    "test_reports",
}


@pytest.fixture(autouse=True)
def behind_the_export_permission(request):
    """Let any role export in the modules listed above."""
    if request.module.__name__.rpartition(".")[2] in BEHIND_THE_EXPORT_PERMISSION:
        with patch("gramps_webapi.api.auth.can_export", return_value=True):
            yield
    else:
        yield
