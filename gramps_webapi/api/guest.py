"""The routes a Guest may use.

A Guest is an account that may not view private records. Every route is refused
to a Guest unless it is listed here, so a new route starts out refused. What a
listed route returns is limited by `access.RestrictedDb`.
"""

from __future__ import annotations

import json
from typing import Callable, NamedTuple, Optional

from flask import Flask, request
from flask_jwt_extended import get_jwt, verify_jwt_in_request
from flask_jwt_extended.exceptions import JWTExtendedException
from jwt.exceptions import PyJWTError

from ..auth.const import CLAIM_LIMITED_SCOPE, PERM_VIEW_PRIVATE
from .auth import has_permissions, is_own_family_read
from .util import abort_with_message

Check = Callable[[], bool]


class Allowed(NamedTuple):
    """What a Guest may do with a route."""

    methods: frozenset[str]
    # tells whether this request to the route is allowed, too
    check: Optional[Check] = None


def _own_account() -> bool:
    return (request.view_args or {}).get("user_name") == "-"


def _own_tree() -> bool:
    return (request.view_args or {}).get("tree_id") == "-"


def _named_records() -> bool:
    """Allow a lookup of records by ID or handle, not a list or a filter."""
    args = request.args
    return bool(args.get("gramps_id") or args.get("handles")) and not (
        {"filter", "rules"} & args.keys()
    )


# The people rules of the charts. They only follow family links.
CHART_RULES = frozenset(
    {
        "ConnectionPathBetween",
        "DegreesOfSeparation",
        "IsLessThanNthGenerationAncestorOf",
        "IsLessThanNthGenerationDescendantOf",
        "RelationshipPathBetween",
    }
)


def _named_or_charted_people() -> bool:
    """Allow a lookup of people by ID or handle, or the people in a chart."""
    return _named_records() or chart_rules()


def chart_rules(allowed_rules: frozenset[str] = CHART_RULES) -> bool:
    """Recognize the allowed family-link rules used by charts."""
    if "filter" in request.args or len(request.args.getlist("rules")) != 1:
        return False
    try:
        rules = json.loads(request.args["rules"])
        return (
            bool(rules["rules"])
            and not rules.get("invert")
            and all(
                rule["name"] in allowed_rules and not rule.get("regex")
                for rule in rules["rules"]
            )
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _without_surnames() -> bool:
    return "surnames" not in request.args


GET = frozenset({"GET"})
POST = frozenset({"POST"})

GUEST_ROUTES: dict[str, Allowed] = {
    # sign-in, own account and password; these also work when signed out
    "api.token": Allowed(POST),
    "api.token_refresh": Allowed(POST),
    "api.oidcconfigresource": Allowed(GET),
    "api.register_config": Allowed(GET),
    "api.request_password_reset": Allowed(POST),
    "api.reset_password": Allowed(GET | POST),
    "api.user": Allowed(GET, _own_account),
    "api.change_password": Allowed(POST, _own_account),
    # what the app needs to start
    "api.metadata": Allowed(GET, _without_surnames),
    "api.tree_config": Allowed(GET, _own_tree),
    "api.translation": Allowed(GET | POST),
    "api.translations": Allowed(GET),
    # single records, by handle or by Gramps ID
    "api.person": Allowed(GET),
    "api.people": Allowed(GET, _named_or_charted_people),
    "api.person-timeline": Allowed(GET),
    "api.family": Allowed(GET),
    "api.families": Allowed(GET, _named_records),
    "api.event": Allowed(GET),
    "api.events": Allowed(GET, _named_records),
    "api.media_object": Allowed(GET),
    "api.media_objects": Allowed(GET, _named_records),
    "api.note": Allowed(GET),
    "api.notes": Allowed(GET, _named_records),
    "api.citation": Allowed(GET),
    "api.citations": Allowed(GET, _named_records),
    "api.source": Allowed(GET),
    "api.repository": Allowed(GET),
    "api.place": Allowed(GET),
    "api.tag": Allowed(GET),
    # pictures
    "api.media_file": Allowed(GET),
    "api.get_thumbnail": Allowed(GET),
    "api.get_cropped": Allowed(GET),
    "api.get_thumbnail_cropped": Allowed(GET),
    # how two people are related
    "api.relation": Allowed(GET),
    "api.relations": Allowed(GET),
    "api.relation-paths": Allowed(GET),
    # searches people only, see `resources.search`
    "api.search": Allowed(GET),
    # names only people whom the Guest can open
    "api.search_suggestions": Allowed(GET),
}

# Routes outside the API: the app's own files and the health check
APP_ROUTES = frozenset({"ready", "send_index", "send_static", "static"})


def is_guest_request() -> bool:
    """Whether the request carries a valid access token of a Guest."""
    try:
        if verify_jwt_in_request(optional=True) is None:
            return False
    except (JWTExtendedException, PyJWTError):
        # Routes answer a refresh token or a broken one themselves.
        return False
    # A link from an e-mail works only on its own route.
    return not get_jwt().get(CLAIM_LIMITED_SCOPE) and not has_permissions(
        {PERM_VIEW_PRIVATE}
    )


def refuse_guest_routes() -> None:
    """Refuse a Guest every request that isn't listed above."""
    endpoint = request.endpoint
    if endpoint is None or endpoint in APP_ROUTES or request.method == "OPTIONS":
        return
    if not is_guest_request():
        return
    allowed = GUEST_ROUTES.get(endpoint)
    method = "GET" if request.method == "HEAD" else request.method
    if (
        is_own_family_read()
        or allowed is None
        or method not in allowed.methods
        or (allowed.check is not None and not allowed.check())
    ):
        abort_with_message(403, "Guests cannot use this")


def init_guest_routes(app: Flask) -> None:
    """Check every request of the app."""
    app.before_request(refuse_guest_routes)
