"""A guest must not tell a private record from one that does not exist."""

from unittest.mock import patch

import pytest

from gramps_webapi.api.access.db import RestrictedDb
from gramps_webapi.auth.const import ROLE_GUEST

from . import BASE_URL, get_test_client
from .util import fetch_header

EVENT = "a5af0eb6ce0378db417"
MEDIA = "F8JYGQFL2PKLSYH79X"


@pytest.mark.parametrize(
    ("path", "handle"),
    [
        ("/events/{}/span/" + EVENT, EVENT),
        ("/events/" + EVENT + "/span/{}", EVENT),
        ("/media/{}/face_detection", MEDIA),
    ],
)
def test_private_looks_like_missing(path, handle):
    client = get_test_client()
    headers = fetch_header(client, role=ROLE_GUEST)
    missing = client.get(BASE_URL + path.format("missing"), headers=headers)
    # The restricted view returns None for a private record.
    with patch.object(RestrictedDb, "_RestrictedDb__get_object", return_value=None):
        private = client.get(BASE_URL + path.format(handle), headers=headers)
    assert missing.status_code == private.status_code == 404
    assert private.data == missing.data
