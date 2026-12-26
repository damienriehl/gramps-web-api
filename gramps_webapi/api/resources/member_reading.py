#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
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


"""Reading states and decisions for the family administration tools."""

from __future__ import annotations

import logging
import time
from uuid import UUID

from flask import Response, abort
from flask_jwt_extended import get_jwt, get_jwt_identity

from ...auth import User, get_token_user, user_db
from ...auth.const import (
    PERMISSIONS,
    PERM_EDIT_OTHER_TREE_USER,
    PERM_EDIT_OTHER_USER,
    PERM_VIEW_OTHER_TREE_USER,
    PERM_VIEW_OTHER_USER,
)
from ...single_tree import get_single_tree_id
from .. import member_limits, reading_state
from ..auth import require_permissions
from ..blueprint import api_blueprint
from ..util import abort_with_message, get_tree_from_jwt
from . import ProtectedResource
from .emit import GrampsJSONEncoder
from .schemas import (
    MemberReadingArgs,
    MemberReadingDecision,
    MemberReadingSchema,
    MemberReadingSelfSchema,
    MemberReadingStepsSchema,
)

_LOG = logging.getLogger(__name__)


def _account(user_id: UUID, permission: str) -> str:
    """Apply the same tree boundary as the user administration routes."""
    account = str(user_id)
    try:
        user = get_token_user(account)
    except ValueError:
        abort(404)
    tree = get_tree_from_jwt()
    if tree is None or tree != (user.tree or get_single_tree_id()):
        require_permissions([permission])
    if not member_limits.relative(account, PERMISSIONS.get(user.role, set())):
        abort(403)
    return account


class MemberReadingResource(ProtectedResource, GrampsJSONEncoder):
    """Read the current states of relatives."""

    @api_blueprint.response(200, MemberReadingSchema())
    @api_blueprint.arguments(MemberReadingArgs, location="query")
    def get(self, args: dict) -> Response:
        """Get reading states for up to 50 accounts."""
        require_permissions([PERM_VIEW_OTHER_USER])
        ids = list(dict.fromkeys(args["ids"]))
        users = user_db.session.query(User.id, User.role, User.tree).filter(
            User.id.in_(ids)
        )
        tree = get_tree_from_jwt()
        fallback = get_single_tree_id()
        accounts = []
        for uid, role, user_tree in users:
            account = str(uid)
            if not member_limits.relative(account, PERMISSIONS.get(role, set())):
                continue
            if tree is None or tree != (user_tree or fallback):
                require_permissions([PERM_VIEW_OTHER_TREE_USER])
            accounts.append(account)
        try:
            with reading_state.connection() as db:
                rows = member_limits.snapshots(db, accounts)
                states = [rows[str(uid)] for uid in args["ids"] if str(uid) in rows]
        except Exception:  # pylint: disable=broad-except
            _LOG.warning("Reading states unavailable", exc_info=True)
            abort(503)
        return self.response(
            200,
            {"mode": member_limits.mode(), "states": states},
            cache_control="no-store",
        )


class MemberReadingStepsResource(ProtectedResource, GrampsJSONEncoder):
    """Shared totals without account identifiers."""

    @api_blueprint.response(200, MemberReadingStepsSchema())
    def get(self) -> Response:
        """Get the number of daily crossings of each reading threshold."""
        require_permissions([PERM_VIEW_OTHER_USER])
        try:
            steps = member_limits.steps()
        except Exception:  # pylint: disable=broad-except
            _LOG.warning("Reading steps unavailable", exc_info=True)
            abort(503)
        return self.response(200, steps, cache_control="no-store")


class MemberReadingDecisionResource(ProtectedResource, GrampsJSONEncoder):
    """Set one relative's reading access."""

    @api_blueprint.response(200, MemberReadingSelfSchema())
    @api_blueprint.arguments(MemberReadingDecision, location="json")
    def put(self, args: dict, user_id: str) -> Response:
        """Change a relative's reading state."""
        require_permissions([PERM_EDIT_OTHER_USER])
        try:
            uid = UUID(user_id)
        except ValueError:
            abort(422)
        account = _account(uid, PERM_EDIT_OTHER_TREE_USER)
        if member_limits.mode() == "off":
            abort(409)
        until = int(args["until"].timestamp()) if args["until"] else None
        if until is not None and until <= time.time():
            abort(422)
        try:
            applied = member_limits.decide(
                account, args["state"], until, args.get("expected")
            )
        except Exception:  # pylint: disable=broad-except
            _LOG.warning("Reading decision unavailable", exc_info=True)
            abort(503)
        if not applied:
            abort_with_message(
                412, "Reading state changed. Refresh and try again.", "reading_changed"
            )
        return self.response(
            200,
            {"mode": member_limits.mode(), "state": args["state"]},
            cache_control="no-store",
        )


class MemberReadingSelfResource(ProtectedResource, GrampsJSONEncoder):
    """A caller can check their own access during a pause."""

    @api_blueprint.response(200, MemberReadingSelfSchema())
    def get(self) -> Response:
        """Get the caller's own reading state and current mode."""
        account = get_jwt_identity()
        state = "open"
        until = None
        mode = member_limits.mode()
        if mode != "off" and member_limits.relative(
            account, set(get_jwt().get("permissions", []))
        ):
            try:
                with reading_state.connection() as db:
                    row = member_limits.snapshots(db, [account])[account]
                    state = row["state"]
                    if state == "break":
                        until = row["until"]
            except Exception:  # pylint: disable=broad-except
                _LOG.warning("Reading state unavailable", exc_info=True)
        return self.response(
            200,
            {"mode": mode, "state": state, "until": until},
            cache_control="no-store",
        )
