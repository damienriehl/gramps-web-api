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


"""Count what leaves the API, without retaining any request details."""

from __future__ import annotations

import logging
import math
import time
from uuid import UUID

from flask import Flask, Response, current_app, g, request
from flask_jwt_extended import get_jwt, get_jwt_identity, verify_jwt_in_request
from flask_jwt_extended.exceptions import JWTExtendedException
from jwt.exceptions import PyJWTError
from limits.storage import storage_from_string

from ..auth.const import CLAIM_LIMITED_SCOPE, PERM_EDIT_OBJ, PERM_VIEW_PRIVATE
from . import reading_state
from .guest import APP_ROUTES, chart_rules
from .guest_limits import DAY, WINDOWS, list_units, parse_limits
from .ratelimiter import limiter

_LOG = logging.getLogger(__name__)
PAUSED = (
    "Your account is paused because it read far more than usual. "
    "A family admin will look at it soon. Nothing is lost."
)
DEFAULTS = {
    "records": "200,600,2000",
    "chart": "3000,9000,30000",
    "images": "6000,20000,60000",
    "originals": "400,1500,5000",
}
STEPS = {
    "records": (50, 100, 200, 400, 600, 1000, 2000),
    "chart": (500, 1000, 3000, 9000, 15000, 30000),
    "images": (500, 1000, 3000, 6000, 20000, 30000, 60000),
    "originals": (50, 100, 200, 400, 1500, 2500, 5000),
}
LIGHT_FIELDS = {
    "api.people": (
        "handle,event_ref_list,family_list,parent_family_list",
        "handle,gramps_id,family_list,parent_family_list,media_list,death_ref_index",
    ),
    "api.families": (
        "handle,father_handle,mother_handle,child_ref_list,event_ref_list",
        "handle,father_handle,mother_handle,child_ref_list",
    ),
    "api.events": ("date,handle,place,type", "gramps_id,handle,date,type,place"),
    "api.tags": ("handle,name",),
}
LISTS = {
    "api.people", "api.families", "api.events", "api.places", "api.notes",
    "api.sources", "api.citations", "api.repositories", "api.media_objects", "api.tags",
}
CHART_MAX = 1000

# A new endpoint defaults to a full record. The URL map test requires an
# explicit decision even for routes that a relative cannot normally use.
ROUTES = {endpoint: "free" for endpoint in APP_ROUTES}
ROUTES.update({"api-docs.openapi_json": "free", "api-docs.openapi_swagger_ui": "free"})
for kind, names in {
    "free": """
        token token_refresh token_sync token_create_owner oidcloginresource
        oidccallbackresource oidccallbackresource_provider oidcconfigresource
        oidctokenexchangeresource oidclogoutresource oidclinkresource
        oidclinkcompleteresource register register_config user_create_owner
        confirm_email reset_password request_password_reset user_oidc_accounts
        user_oidc_account user-push-subscriptions translation translations
        metadata_server date_formats holiday holidays member_reading_self
    """,
    "own": "user change_password tree_config metadata",
    "images": """
        media_object media_objects media-query media_face_detection media_ocr
        get_thumbnail get_cropped get_thumbnail_cropped get_media_map_tile
    """,
    "originals": """
        media_file media_archive media_archive_filename exporter-file
        exporter-file-result report-file report-file-result backup
    """,
    "chart": "relation-paths",
    "records": """
        person people people-query family families families-query event events
        events-query place places places-query places-coordinates source sources
        sources-query citation citations citations-query repository repositories
        repositories-query note notes notes-query tag tags tags-query
        search search_suggestions search_index person-timeline family-timeline
        timeline-people timeline-families relation relations event-span living
        living-dates person-dna-matches person-ydna dna-match-parser facts
        anniversaries_ics chat tasks task transactions transactions_history
        transaction_history_users transaction_history transaction_undo
        object_history news objects delete_objects delete_objects_by_handle
        edit_objects_by_handle merge-person merge-family merge-event merge-place
        merge-source merge-citation merge-repository merge-media merge-note
        bookmarks bookmark bookmark_edit filters filters-namespace filter
        tree trees disable_tree enable_tree repair_tree migrate_tree verify
        custom-type custom-types default-type-map default-type default-types
        types name-formats name-groups set-name-group get-name-group
        reports report exporters exporter importers importer importer-file
        restore-file backups backup-upload-restore backup-restore
        media_archive_upload_zip configs config metadata_researcher users
        guest_reading user_merge trigger_reset_password user_welcome
        user_access_token user_access_token_list user_access_token_item
        member_reading member_reading_steps member_reading_decision
    """,
}.items():
    ROUTES.update({f"api.{name}": kind for name in names.split()})


def init_member_limits(app: Flask) -> None:
    """Validate even dormant limits so a bad configuration fails at startup."""
    config = app.config
    mode = config.setdefault("MEMBER_LIMIT_MODE", "off")
    if mode not in ("off", "extreme", "full"):
        raise ValueError("MEMBER_LIMIT_MODE must be off, extreme or full")
    exempt = config.setdefault("MEMBER_LIMIT_EXEMPT", "")
    config["MEMBER_LIMIT_EXEMPT"] = {
        str(UUID(part.strip())) for part in exempt.split(",") if part.strip()
    }
    limits = {}
    for kind, default in DEFAULTS.items():
        extreme = parse_limits(config.get(f"MEMBER_EXTREME_{kind.upper()}", default))
        if extreme[0] < 2:
            raise ValueError("Member extremes must allow at least two units")
        half = ",".join(str(n // 2) for n in extreme)
        breaks = parse_limits(config.get(f"MEMBER_BREAK_{kind.upper()}", half))
        if any(b >= e for b, e in zip(breaks, extreme)):
            raise ValueError("Member break limits must be below extreme limits")
        limits[kind] = (extreme, breaks)
    config["MEMBER_READING_LIMITS"] = limits
    config["MEMBER_LIST_CAP"] = min(
        100, min(pair[0][0] for pair in limits.values()) // 2
    )
    if mode == "off":
        with app.app_context():
            if limiter.enabled:
                app.extensions["member_reading_storage"] = limiter.storage
            reading_state.init_state(app, _clear if limiter.enabled else None)
        return
    reading_state.init_state(app)
    app.extensions["member_reading_storage"] = (
        limiter.storage
        if limiter.enabled
        else storage_from_string(config.get("RATELIMIT_STORAGE_URI", "memory://"))
    )
    app.before_request(_before)
    app.after_request(_after)


def storage():
    """Share the rate limiter's storage even when its HTTP limits are disabled."""
    return current_app.extensions["member_reading_storage"]


def relative(account: str, permissions: set[str]) -> bool:
    return (
        PERM_VIEW_PRIVATE in permissions
        and PERM_EDIT_OBJ not in permissions
        and account not in current_app.config["MEMBER_LIMIT_EXEMPT"]
    )


def _light() -> bool:
    if request.endpoint == "api.places-coordinates":
        return True
    if request.endpoint not in LISTS or len(request.args.getlist("keys")) != 1:
        return False
    if request.args.keys() - {
        "keys", "jwt", "sort", "page", "pagesize", "handles", "rules", "filter",
        "dates", "gramps_id", "locale", "strip",
    }:
        return False
    fields = set(request.args["keys"].split(","))
    return fields == {"handle"} or any(
        fields == set(projection.split(","))
        for projection in LIGHT_FIELDS.get(request.endpoint, ())
    )


def _kind() -> str:
    kind = ROUTES.get(request.endpoint, "records")
    if _light():
        return "light"
    if (
        request.endpoint == "api.people"
        and not {"handles", "gramps_id"} & request.args.keys()
        and chart_rules()
    ):
        return "chart"
    if kind != "own":
        return kind
    args = request.view_args or {}
    if request.endpoint == "api.metadata":
        return "records" if "surnames" in request.args else "startup"
    if args.get("user_name") == "-" or args.get("tree_id") == "-":
        return "free"
    return "records"


def list_cap() -> int | None:
    """The page size for a full list, including a request with no page."""
    if g.get("member_reader") and _kind() not in ("light", "chart"):
        return current_app.config["MEMBER_LIST_CAP"]
    return None


def limit_page(args: dict) -> None:
    cap = list_cap()
    if cap:
        args["pagesize"] = min(args["pagesize"], cap) if args["page"] else cap
        args["page"] = args["page"] or 1


def limit_query(args: dict) -> None:
    cap = list_cap()
    if cap:
        args["limit"] = min(args["limit"], cap)
        args["count"] = True


def chart_error(count: int) -> Response | None:
    if g.get("member_reader") and _kind() == "chart" and count > CHART_MAX:
        return _error(422, "chart_too_large", "Please choose fewer generations.")
    return None


def _error(code: int, error_type: str, message: str, wait: int = 0) -> Response:
    response = current_app.json.response(
        {"error": {"code": code, "message": message, "type": error_type}}
    )
    response.status_code = code
    response.headers["Cache-Control"] = "no-store"
    if wait:
        response.headers["Retry-After"] = str(wait)
    return response


def _key(account: str, name: str) -> str:
    return f"member-reading:{account}:{name}"


def _step_key(kind: str, step: int) -> str:
    return f"member-reading:step:{kind}:{step}"


def steps() -> dict:
    return {
        kind: {
            step: storage().get(_step_key(kind, step)) if mode() != "off" else 0
            for step in thresholds
        }
        for kind, thresholds in STEPS.items()
    }


def mode() -> str:
    return current_app.config["MEMBER_LIMIT_MODE"]


def _clear(account: str) -> None:
    for window, _ in WINDOWS:
        for kind in DEFAULTS:
            storage().clear(_key(account, f"{kind}:{window}"))
        storage().clear(_key(account, f"amount:{window}"))
    for suffix in ("break", "breaks", "paused"):
        storage().clear(_key(account, suffix))


def decide(account: str, choice: str, until: int | None) -> None:
    """Clear the old totals under the same lock as the final response check."""
    with reading_state.connection(write=True) as db:
        if db is None:
            raise RuntimeError("No durable reading state")
        old = reading_state.read(db, account)
        if old.state == choice and choice != "open" and old.until == until:
            return
        _clear(account)
        now = int(time.time())
        reading_state.save(
            db, account, reading_state.State(choice, None, now, until, now)
        )


def snapshot(db, account: str) -> dict:
    """The cache may have restarted since the pause was recorded."""
    state = reading_state.read(db, account)
    result = {
        **state._asdict(),
        "user_id": account,
        "breaks": 0,
        "amount": None,
        "window": None,
    }
    if mode() == "off":
        return result
    cache = storage()
    result["breaks"] = cache.get(_key(account, "breaks"))
    if state.state == "paused":
        for window, _ in WINDOWS:
            amount = cache.get(_key(account, f"amount:{window}"))
            if amount:
                result.update(amount=amount, window=window)
                break
    elif state.state == "open":
        blocked = _blocked(account, state)
        if blocked is not None:
            result["state"] = "paused" if blocked.status_code == 403 else "break"
            if blocked.status_code == 429:
                result["until"] = int(cache.get_expiry(_key(account, "break")))
    return result


def _blocked(account: str, state: reading_state.State) -> Response | None:
    if state.state == "free":
        return None
    if state.state in ("paused", "closed") or storage().get(_key(account, "paused")):
        return _error(403, "member_paused", PAUSED)
    if current_app.config["MEMBER_LIMIT_MODE"] == "full":
        key = _key(account, "break")
        if storage().get(key):
            wait = max(1, math.ceil(storage().get_expiry(key) - time.time()))
            return _error(
                429,
                "member_break",
                f"Please take a short break. You can read again in {wait} seconds.",
                wait,
            )
    return None


def _before() -> Response | None:
    if request.method == "OPTIONS" or request.endpoint == "api.anniversaries_ics":
        return None
    kind = _kind()
    if kind == "free":
        return None
    try:
        if verify_jwt_in_request(optional=True) is None:
            return None
    except (JWTExtendedException, PyJWTError):
        return None
    claims = get_jwt()
    if claims.get(CLAIM_LIMITED_SCOPE):
        return None
    return check_reader(get_jwt_identity(), set(claims.get("permissions", [])))


def check_reader(account: str, permissions: set[str]) -> Response | None:
    """Also used by the calendar, which authenticates with its own token."""
    if current_app.config["MEMBER_LIMIT_MODE"] == "off" or not relative(
        account, permissions
    ):
        return None
    try:
        with reading_state.connection() as db:
            state = reading_state.read(db, account)
            blocked = _blocked(account, state)
        if _kind() == "startup":
            g.member_startup = blocked is not None
            return None
        if blocked is None:
            g.member_reader = account
        return blocked
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Member reading check unavailable", exc_info=True)
        return None


def _amount(response: Response, kind: str) -> int:
    """Count rows sent, including the rows inside an aggregate response."""
    if request.method == "HEAD" or response.status_code in (204, 304):
        return 0
    if response.mimetype == "text/calendar":
        return response.get_data().count(b"BEGIN:VEVENT")
    if not response.is_json or response.direct_passthrough or response.is_streamed:
        return 1
    data = response.get_json(silent=True)
    if isinstance(data, list):
        if kind == "light":
            return list_units(len(data), 50)
        if request.endpoint == "api.facts":
            return sum(len(item["objects"]) for item in data)
        if request.endpoint == "api.relation-paths":
            return sum(len(item["steps"]) for item in data)
        if request.endpoint in ("api.news", "api.transactions_history"):
            return sum(max(1, len(item.get("changes", []))) for item in data)
        return len(data)
    if isinstance(data, dict):
        if request.endpoint == "api.bookmarks":
            return sum(len(values) for values in data.values())
        if request.endpoint and request.endpoint.endswith("-query"):
            return len(data["items"])
        if request.endpoint == "api.metadata":
            return max(1, len(data.get("surnames", [])))
        if request.endpoint == "api.transaction_history":
            return max(1, len(data.get("changes", [])))
        if request.endpoint == "api.task":
            result = data.get("result_object")
            if isinstance(result, list):
                return max(1, len(result))
            if isinstance(result, dict) and isinstance(result.get("items"), list):
                return max(1, len(result["items"]))
    return 1


def _pause(db, account: str, kind: str, total: int, window: str) -> Response:
    state = reading_state.read(db, account)
    reading_state.save(
        db,
        account,
        reading_state.State("paused", kind, int(time.time()), decided=state.decided),
    )
    if db is None:
        storage().incr(_key(account, "paused"), DAY)
    # Keep only a rough figure until a decision, outside the durable database.
    rounded = round(total, -max(0, len(str(total)) - 2))
    storage().incr(_key(account, f"amount:{window}"), 28 * DAY, amount=rounded)
    return _error(403, "member_paused", PAUSED)


def _charge(db, account: str, kind: str, amount: int) -> Response | None:
    if not amount:
        return None
    cache = storage()
    extremes, breaks = current_app.config["MEMBER_READING_LIMITS"][kind]
    full = current_app.config["MEMBER_LIMIT_MODE"] == "full"
    reached = []
    exceeded = None
    for (window, seconds), extreme, limit in zip(WINDOWS, extremes, breaks):
        key = _key(account, f"{kind}:{window}")
        total = cache.incr(key, seconds, amount=amount)
        if window == "day":
            for step in STEPS[kind]:
                if total - amount <= step < total:
                    cache.incr(_step_key(kind, step), 28 * DAY)
        if total > extreme and exceeded is None:
            exceeded = total, window
        if full and total >= limit:
            reached.append((cache.get_expiry(key), total, window))
    if exceeded:
        return _pause(db, account, kind, *exceeded)
    if reached:
        end, total, window = max(reached)
        if cache.incr(_key(account, "breaks"), DAY) >= 4:
            return _pause(db, account, kind, total, window)
        wait = max(1, math.ceil(end - time.time()))
        cache.incr(_key(account, "break"), wait)
        return _blocked(account, reading_state.State())
    return None


def _after(response: Response) -> Response:
    account = g.pop("member_reader", None)
    if not account:
        return response
    try:
        kind = _kind()
        amount = _amount(response, kind) if 200 <= response.status_code < 300 else 0
        if kind == "light":
            kind = ROUTES[request.endpoint]
        with reading_state.connection(write=True) as db:
            state = reading_state.read(db, account)
            blocked = _blocked(account, state)
            if blocked is None and state.state != "free":
                blocked = _charge(db, account, kind, amount)
        if blocked is not None:
            response.close()
            return blocked
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Member reading counter unavailable", exc_info=True)
    return response

