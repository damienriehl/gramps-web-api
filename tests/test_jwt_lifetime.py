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

"""Tests for the operator-configurable JWT access-token lifetime."""

from datetime import timedelta
from pathlib import Path

import pytest
from flask_jwt_extended import decode_token

from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, user_db
from gramps_webapi.auth.const import ROLE_ADMIN
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_AUTH_CONFIG


@pytest.fixture
def make_app(monkeypatch):
    monkeypatch.setenv(ENV_CONFIG_FILE, TEST_AUTH_CONFIG)

    def factory():
        return create_app(
            config={
                "TESTING": True,
                "MEDIA_PREFIX_TREE": True,
                "RATELIMIT_ENABLED": False,
            }
        )

    return factory


def test_default_access_token_lifetime(make_app):
    app = make_app()
    assert app.config["JWT_ACCESS_TOKEN_EXPIRES"] == timedelta(seconds=900)


def test_access_token_lifetime_from_env(make_app, monkeypatch):
    monkeypatch.setenv("GRAMPSWEB_JWT_ACCESS_TOKEN_EXPIRES", "300")
    monkeypatch.setenv("GRAMPSWEB_JWT_REFRESH_TOKEN_EXPIRES", "600")
    app = make_app()
    assert app.config["JWT_ACCESS_TOKEN_EXPIRES"] == timedelta(seconds=300)
    assert app.config["JWT_REFRESH_TOKEN_EXPIRES"] is False

    with app.app_context():
        user_db.create_all()
        add_user(name="admin", password="123", role=ROLE_ADMIN, tree=None)

    response = app.test_client().post(
        "/api/token/", json={"username": "admin", "password": "123"}
    )
    assert response.status_code == 200
    with app.app_context():
        claims = decode_token(response.json["access_token"])
    assert claims["exp"] - claims["iat"] == 300


@pytest.mark.parametrize(
    ("value", "seconds"), [('"120"', 120), ("timedelta(seconds=450)", 450)]
)
def test_access_token_lifetime_from_file(make_app, monkeypatch, tmp_path, value, seconds):
    config = tmp_path / "jwt.cfg"
    config.write_text(
        Path(TEST_AUTH_CONFIG).read_text(encoding="utf-8")
        + f"\nfrom datetime import timedelta\nJWT_ACCESS_TOKEN_EXPIRES = {value}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_CONFIG_FILE, str(config))
    assert make_app().config["JWT_ACCESS_TOKEN_EXPIRES"] == timedelta(seconds=seconds)


@pytest.mark.parametrize("value", ["60", "abc"])
def test_invalid_access_token_lifetime(make_app, monkeypatch, value):
    monkeypatch.setenv("GRAMPSWEB_JWT_ACCESS_TOKEN_EXPIRES", value)
    with pytest.raises(ValueError, match="JWT_ACCESS_TOKEN_EXPIRES"):
        make_app()
