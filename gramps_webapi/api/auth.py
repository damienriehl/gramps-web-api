#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020      David Straub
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

"""API resource endpoints."""

from datetime import timedelta
from functools import wraps
from hmac import compare_digest, digest
from json import dumps
from typing import Iterable

from flask import abort, current_app, request
from flask_jwt_extended import create_access_token, get_jwt, verify_jwt_in_request
from flask_jwt_extended.exceptions import NoAuthorizationError, RevokedTokenError
from sqlalchemy import select
from sqlalchemy.exc import StatementError

from ..auth import User, get_name_and_token_version, get_token_user, user_db
from ..auth.const import (
    CLAIM_LIMITED_SCOPE,
    CLAIM_TOKEN_VERSION,
    CLAIM_WELCOME,
    PERM_EDIT_OBJ,
    PERM_VIEW_PRIVATE,
    PERMISSIONS,
    ROLE_GUEST,
    SCOPE_CONF_EMAIL,
    SCOPE_CREATE_ADMIN,
    SCOPE_CREATE_OWNER,
    SCOPE_RESET_PW,
)
from ..single_tree import get_single_tree_id

CLAIM_LOCALE = "locale"
CLAIM_RESET_BINDING = "reset_binding"

OWN_FAMILY_READS = frozenset(
    {"api.people", "api.families", "api.events", "api.places-coordinates"}
)


def is_own_family_read() -> bool:
    """Whether the request uses the map's own-family scope."""
    return (
        request.method in {"GET", "HEAD"}
        and request.endpoint in OWN_FAMILY_READS
        and "own_family" in request.args
    )


def locale_claims(locale: str | None) -> dict:
    """Return the JWT claims that carry the language of an e-mail link."""
    return {CLAIM_LOCALE: locale} if locale else {}


def _reset_link_binding(user: User) -> str:
    """Bind the address and password state without including either in the JWT."""
    key = current_app.config["SECRET_KEY"]
    if isinstance(key, str):
        key = key.encode()
    state = dumps([user.email, user.pwhash], separators=(",", ":")).encode()
    return digest(key, b"gramps-webapi/password-reset\0" + state, "sha256").hex()


def create_reset_password_token(
    user: User,
    expires_delta: timedelta,
    *,
    welcome: bool = False,
    locale: str | None = None,
) -> str:
    """Create a one-time password link for the address in this account snapshot."""
    claims = {
        CLAIM_RESET_BINDING: _reset_link_binding(user),
        CLAIM_LIMITED_SCOPE: SCOPE_RESET_PW,
        CLAIM_TOKEN_VERSION: user.token_version,
        **locale_claims(locale),
    }
    if welcome:
        claims[CLAIM_WELCOME] = True
    return create_access_token(
        identity=str(user.id), additional_claims=claims, expires_delta=expires_delta
    )


def get_reset_link_user(user_id: str, claims: dict) -> User | None:
    """Read a fresh snapshot and check that the password link is still valid."""
    try:
        user = get_token_user(user_id)
    except ValueError:
        return None
    if user.role is None or user.token_version != claims.get(CLAIM_TOKEN_VERSION):
        return None
    binding = claims.get(CLAIM_RESET_BINDING)
    if binding is None:
        # Keep long-lived welcome links issued before mailbox binding valid.
        if claims.get(CLAIM_WELCOME) is True and user.pwhash == claims.get("old_hash"):
            return user
    elif isinstance(binding, str) and compare_digest(
        _reset_link_binding(user), binding
    ):
        return user
    return None


class EmailLinkVersionMismatch(RevokedTokenError):
    """An e-mail link was revoked because the account version changed."""


def is_access_token_revoked(header: dict, claims: dict) -> bool:
    """Check access-token revocation with one indexed user lookup per request.

    Refresh tokens are checked by the refresh endpoint. Bootstrap tokens have
    no user. E-mail links can be used by accounts awaiting activation.
    """
    scope = claims.get(CLAIM_LIMITED_SCOPE)
    if claims["type"] == "refresh" or scope in (
        SCOPE_CREATE_ADMIN,
        SCOPE_CREATE_OWNER,
    ):
        return False
    if CLAIM_TOKEN_VERSION not in claims:
        return True

    # Telemetry and the endpoint can verify the same token in one request.
    versions = request.environ.setdefault("gramps_webapi.jwt_revocation", {})
    is_email_link = scope in (SCOPE_CONF_EMAIL, SCOPE_RESET_PW)
    token_id = claims["jti"]
    if token_id not in versions:
        user_id = claims[current_app.config["JWT_IDENTITY_CLAIM"]]
        try:
            _, versions[token_id] = get_name_and_token_version(
                user_id, active_only=not is_email_link
            )
        except ValueError:
            versions[token_id] = None
    current_version = versions[token_id]
    if current_version is None:
        return True
    if claims[CLAIM_TOKEN_VERSION] == current_version:
        return False
    if is_email_link:
        raise EmailLinkVersionMismatch(header, claims)
    return True


def jwt_required(func):
    """Check JWT.

    Raise if claims include limited_scope key.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        verify_jwt_in_request()
        claims = get_jwt()
        if claims.get(CLAIM_LIMITED_SCOPE):
            if is_own_family_read():
                abort(403)
            raise NoAuthorizationError
        return func(*args, **kwargs)

    return wrapper


def fresh_jwt_required(func):
    """Check JWT and require it to be fresh.

    Raise if claims include limited_scope key.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        verify_jwt_in_request(fresh=True)
        claims = get_jwt()
        if claims.get(CLAIM_LIMITED_SCOPE):
            raise NoAuthorizationError
        return func(*args, **kwargs)

    return wrapper


def jwt_limited_scope_required(func):
    """Check JWT.

    Raise if claims do not include limited_scope key.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        verify_jwt_in_request()
        claims = get_jwt()
        if not claims.get(CLAIM_LIMITED_SCOPE):
            raise NoAuthorizationError
        return func(*args, **kwargs)

    return wrapper


def jwt_refresh_token_required(func):
    """Check JWT."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        verify_jwt_in_request(refresh=True)
        return func(*args, **kwargs)

    return wrapper


def has_permissions(scope: Iterable[str]) -> bool:
    """Check a set of permissions and return False if any are missing."""
    claims = get_jwt()
    user_permissions = set(claims.get("permissions", []))
    required_permissions = set(scope)
    missing_permissions = required_permissions - user_permissions
    if missing_permissions:
        return False
    return True


def require_permissions(scope: Iterable[str]) -> None:
    """Require a set of permissions or fail with a 403."""
    if not has_permissions(scope):
        abort(403)


def can_export() -> bool:
    """Whether the user may export the whole tree and all its media files."""
    if has_permissions({PERM_EDIT_OBJ}):
        return True
    return current_app.config["MEMBERS_CAN_EXPORT"] is True and has_permissions(
        {PERM_VIEW_PRIVATE}
    )


def require_export_permission() -> None:
    """Fail with a 403 unless the user may export the whole tree."""
    if not can_export():
        # imported here, as `util` imports this module
        from .util import abort_with_message

        abort_with_message(403, "Only an admin can export the tree")


def account_authorizes(
    user_id: str,
    tree: str,
    token_version: int | None,
    permissions: Iterable[str],
) -> bool:
    """Check current account state in a fresh read, independent of JWT claims."""
    if token_version is None:
        return False
    try:
        with user_db.engine.connect() as connection:
            account = connection.execute(
                select(User.role, User.tree, User.token_version).where(
                    User.id == user_id, User.role >= ROLE_GUEST
                )
            ).one_or_none()
    except StatementError as exc:
        if isinstance(exc.orig, ValueError):
            return False
        raise
    return (
        account is not None
        and account.role in PERMISSIONS
        and (account.tree or get_single_tree_id()) == tree
        and (account.token_version or 0) == token_version
        and set(permissions).issubset(PERMISSIONS[account.role])
    )
