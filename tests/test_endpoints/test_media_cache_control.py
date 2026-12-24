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

"""Tests for the browser cache limits on media, by role."""

import tempfile
from unittest.mock import patch

import pytest

from gramps_webapi.api import MEDIA_CONTENT_RULE
from gramps_webapi.api.file import FileHandler
from gramps_webapi.auth.const import ROLE_EDITOR, ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER

from . import BASE_URL, get_test_client
from .util import fetch_header

MEDIA = BASE_URL + "/media/"
HANDLE = "F8JYGQFL2PKLSYH79X"
NO_STORE = "private, no-store"
ONE_DAY = "private, max-age=86400"
REVALIDATE = "private, no-cache"
ROUTES = {
    "file": f"{MEDIA}{HANDLE}/file",
    "thumbnail": f"{MEDIA}{HANDLE}/thumbnail/20",
    "cropped": f"{MEDIA}{HANDLE}/cropped/10/10/90/90",
    "cropped thumbnail": f"{MEDIA}{HANDLE}/cropped/10/10/90/90/thumbnail/20",
    # past the maximum zoom, so the file needs no map bounds
    "tile": f"{MEDIA}{HANDLE}/tile/10/512/341?max_zoom=5",
    "face detection": f"{MEDIA}{HANDLE}/face_detection",
}


@pytest.fixture(scope="module")
def client():
    return get_test_client()


# The file route takes no checksum, so a browser asks for a file each time.
VERSIONED = {
    name: url + ("&" if "?" in url else "?") + "checksum=c1"
    for name, url in ROUTES.items()
    if name not in ("file", "face detection")
}


@pytest.mark.parametrize("name", ROUTES)
def test_guest_pictures_are_never_stored(client, name):
    # A member fills the server's cache first. Its entry must not decide the header.
    for addresses, allowed in ((ROUTES, REVALIDATE), (VERSIONED, ONE_DAY)):
        if name not in addresses:
            continue
        for role, expected in (
            (ROLE_MEMBER, allowed),
            (ROLE_GUEST, NO_STORE),
            (ROLE_OWNER, allowed),
        ):
            headers = fetch_header(client, role=role)
            rv = client.get(addresses[name], headers=headers)
            assert rv.status_code == 200
            assert rv.headers.getlist("Cache-Control") == [expected]
            assert "Authorization" in rv.headers["Vary"]
            assert "Expires" not in rv.headers


@pytest.mark.parametrize("name", [*VERSIONED, "file"])
def test_only_the_verified_token_names_the_role(client, name):
    guest = fetch_header(client, role=ROLE_GUEST)["Authorization"].split()[1]
    member = fetch_header(client, role=ROLE_MEMBER)["Authorization"].split()[1]
    url = VERSIONED.get(name, ROUTES[name])
    url += "&" if "?" in url else "?"
    allowed = ONE_DAY if name in VERSIONED else REVALIDATE
    # The app sends the token of a picture in the address.
    rv = client.get(f"{url}jwt={guest}", headers={"X-Role": "4"})
    assert (rv.status_code, rv.headers["Cache-Control"]) == (200, NO_STORE)
    rv = client.get(f"{url}jwt={member}")
    assert (rv.status_code, rv.headers["Cache-Control"]) == (200, allowed)
    for token in ("", member[:-6] + "AAAAAA"):
        rv = client.get(f"{url}jwt={token}")
        assert rv.status_code in (401, 422)
        assert rv.headers["Cache-Control"] == NO_STORE


@pytest.mark.parametrize("url", ROUTES.values(), ids=ROUTES)
def test_members_can_revalidate(client, url):
    headers = fetch_header(client, role=ROLE_MEMBER)
    rv = client.get(url, headers=headers)
    etag = rv.headers["ETag"]
    assert rv.status_code == 200 and rv.data
    again = client.get(url, headers={**headers, "If-None-Match": etag})
    assert (again.status_code, again.data) == (304, b"")
    assert again.headers["Cache-Control"] == REVALIDATE
    other = client.get(url, headers={**headers, "If-None-Match": '"another"'})
    assert (other.status_code, other.data) == (200, rv.data)


def test_errors_are_not_kept(client):
    url = f"{MEDIA}does_not_exist/thumbnail/20?checksum=c1"
    for role, expected in ((ROLE_GUEST, NO_STORE), (ROLE_MEMBER, REVALIDATE)):
        rv = client.get(url, headers=fetch_header(client, role=role))
        assert (rv.status_code, rv.headers["Cache-Control"]) == (404, expected)


def test_ocr(client):
    with patch.object(FileHandler, "get_ocr", return_value="text"):
        for role, expected in ((ROLE_GUEST, NO_STORE), (ROLE_MEMBER, REVALIDATE)):
            rv = client.post(
                f"{MEDIA}{HANDLE}/ocr", headers=fetch_header(client, role=role)
            )
            assert rv.headers["Cache-Control"] == expected


def test_archives(client):
    config = client.application.config
    with (
        tempfile.TemporaryDirectory() as folder,
        patch.dict(config, {"EXPORT_DIR": folder}),
    ):
        for role, expected in ((ROLE_GUEST, NO_STORE), (ROLE_EDITOR, REVALIDATE)):
            headers = fetch_header(client, role=role)
            made = client.post(f"{MEDIA}archive/", headers=headers)
            assert (made.status_code, made.headers["Cache-Control"]) == (201, expected)
            for extra, status in (({}, 200), ({"Range": "bytes=10-"}, 206)):
                rv = client.get(made.json["url"], headers={**headers, **extra})
                assert (rv.status_code, rv.headers["Cache-Control"]) == (
                    status,
                    expected,
                )
                rv.close()


def test_every_media_route_is_covered(client):
    """A new media route needs a decision: does it send the file's content?"""
    records = {
        MEDIA,
        f"{MEDIA}query/",
        f"{MEDIA}<string:handle>",
        f"{MEDIA}<string:phoenix_handle>/merge/<string:titanic_handle>",
    }
    rules = {
        rule.rule
        for rule in client.application.url_map.iter_rules()
        if rule.rule.startswith(MEDIA)
    }
    assert {rule for rule in rules if not MEDIA_CONTENT_RULE.match(rule)} == records


def test_other_routes_keep_their_policy(client):
    rv = client.get(MEDIA, headers=fetch_header(client, role=ROLE_GUEST))
    assert rv.headers["Cache-Control"] == "no-cache"
