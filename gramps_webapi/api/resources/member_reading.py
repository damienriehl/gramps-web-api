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

from ...auth import get_token_user
from ...auth.const import (
    PERMISSIONS,
    PERM_EDIT_OTHER_TREE_USER,
    PERM_EDIT_OTHER_USER,
    PERM_VIEW_OTHER_TREE_USER,
    PERM_VIEW_OTHER_USER,
)
from .. import member_limits, reading_state
from ..auth import require_permissions
from ..blueprint import api_blueprint
from ..util import get_tree_from_jwt, get_tree_id_or_none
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
    if tree is None or tree != get_tree_id_or_none(account):
        require_permissions([permission])
    if not member_limits.relative(account, PERMISSIONS[user.role]):
        abort(403)
    return account


class MemberReadingResource(ProtectedResource, GrampsJSONEncoder):
    """Read the current states of relatives."""

    @api_blueprint.response(200, MemberReadingSchema())
    @api_blueprint.arguments(MemberReadingArgs, location="query")
    def get(self, args: dict) -> Response:
        """Get reading states for up to 50 accounts."""
        require_permissions([PERM_VIEW_OTHER_USER])
        accounts = [_account(uid, PERM_VIEW_OTHER_TREE_USER) for uid in args["ids"]]
        try:
            with reading_state.connection() as db:
                states = [member_limits.snapshot(db, uid) for uid in accounts]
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
            member_limits.decide(account, args["state"], until)
        except Exception:  # pylint: disable=broad-except
            _LOG.warning("Reading decision unavailable", exc_info=True)
            abort(503)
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
        mode = member_limits.mode()
        if mode != "off" and member_limits.relative(
            account, set(get_jwt().get("permissions", []))
        ):
            try:
                with reading_state.connection() as db:
                    state = member_limits.snapshot(db, account)["state"]
            except Exception:  # pylint: disable=broad-except
                _LOG.warning("Reading state unavailable", exc_info=True)
        return self.response(
            200, {"mode": mode, "state": state}, cache_control="no-store"
        )

