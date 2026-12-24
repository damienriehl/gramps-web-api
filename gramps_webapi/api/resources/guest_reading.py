"""How much the Guests have read today, for the owner's tools."""

from __future__ import annotations

from marshmallow import Schema, validate
from webargs import fields

from ...auth.const import PERM_VIEW_OTHER_USER
from ..auth import require_permissions
from ..blueprint import api_blueprint
from ..guest_limits import reading_today
from . import ProtectedResource


class GuestReadingArgs(Schema):
    """The accounts to report."""

    users = fields.DelimitedList(
        fields.UUID(),
        required=True,
        validate=validate.Length(min=1, max=50),
        metadata={"description": "Up to 50 user IDs, separated by commas."},
    )


class GuestReadingResource(ProtectedResource):
    """Daily totals of the named accounts. They never say what was read."""

    @api_blueprint.arguments(GuestReadingArgs, location="query")
    def get(self, args):
        """Get how many pages and pictures each named account read today."""
        require_permissions([PERM_VIEW_OTHER_USER])
        return [reading_today(str(user)) for user in args["users"]]
