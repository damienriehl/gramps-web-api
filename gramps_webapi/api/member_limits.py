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


"""Count what leaves the API, without retaining any request details.

Light lists cost one chart unit per 1,000 rows, rounded up per answer.
News costs one chart unit per 1,000 changes, rounded up for each batch
of up to 100 transactions, with a minimum of one unit per answer.
Empty transactions count as one change. A list of stories costs one chart unit per event.

Sync reads count against the signed-in account's limits. On Member GETs,
a verified companion can move full tree records (including media records)
and search hits to chart units, one per row with a minimum of one. This
doesn't use the search allowance or change the caller's access.
"""

from __future__ import annotations

import logging
import math
import time
from uuid import UUID

from flask import Flask, Response, current_app, g, request
from flask_jwt_extended import (
    decode_token,
    get_jwt,
    get_jwt_identity,
    verify_jwt_in_request,
)
from flask_jwt_extended.exceptions import JWTExtendedException
from jwt.exceptions import PyJWTError
from limits.storage import RedisStorage, storage_from_string

from ..auth.const import (
    CLAIM_LIMITED_SCOPE,
    CLAIM_TOKEN_VERSION,
    PERM_EDIT_OBJ,
    PERM_EDIT_OTHER_USER,
    PERM_VIEW_PRIVATE,
)
from ..undodb import NEWS_BATCH_SIZE
from . import reading_state
from .auth import account_authorizes, is_own_family_read
from .guest import APP_ROUTES, CHART_RULES, chart_rules
from .guest_limits import DAY, WINDOWS, clear_guest, list_units, parse_limits
from .ratelimiter import limiter

_LOG = logging.getLogger(__name__)
PAUSED = (
    "Your account is paused because it read far more than usual. "
    "A family admin will look at it soon. Nothing is lost. "
    "If you need the site sooner, please contact a family admin."
)
DEFAULTS = {
    "records": "240,1250,2000",
    "chart": "3000,9000,30000",
    "images": "6000,20000,60000",
    "originals": "400,1500,5000",
}
DISCOUNTED_SEARCH_HITS = 600
LIGHT_ROWS_PER_UNIT = 1000
# Calendar programs refresh every few hours and several devices can share a link.
CALENDAR_PER_HOUR = 20
CALENDAR_PER_DAY = 60
STEPS = {
    "records": (50, 100, 180, 240, 600, 1000, 1250, 2000),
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
    "api.sources": ("handle,title",),
    "api.tags": ("handle,name",),
}
LIST_PARAMS = {
    "keys",
    "jwt",
    "sort",
    "page",
    "pagesize",
    "handles",
    "rules",
    "filter",
    "dates",
    "gramps_id",
    "locale",
    "strip",
}
SUMMARY_PARAMS = LIST_PARAMS | {"extend", "profile", "precision"}
# The site's list pages request these fields, extensions and profiles.
SUMMARY_FIELDS = {
    "api.people": (
        "gramps_id,profile,change,handle,private,extended",
        "tag_list",
        "self,age",
    ),
    "api.families": (
        "gramps_id,profile,change,handle,private,extended",
        "tag_list",
        "self",
    ),
    "api.events": (
        "gramps_id,profile,description,change,handle,private,extended",
        "tag_list",
        "participants",
    ),
    "api.places": (
        "gramps_id,name,place_type,change,handle,private,extended",
        "tag_list",
        None,
    ),
    "api.sources": (
        "gramps_id,title,author,pubinfo,change,handle,private,extended",
        "tag_list",
        None,
    ),
    "api.repositories": (
        "gramps_id,name,type,change,handle,private,extended",
        "tag_list",
        None,
    ),
    "api.citations": (
        "gramps_id,extended,page,change,handle,private",
        "source_handle,tag_list",
        None,
    ),
}
LISTS = {
    "api.people",
    "api.families",
    "api.events",
    "api.places",
    "api.notes",
    "api.sources",
    "api.citations",
    "api.repositories",
    "api.media_objects",
    "api.tags",
}
SINGLES = {f"api.{name}" for name in """
    person family event place note source citation repository media_object tag
""".split()}
COMPANION_READS = LISTS | SINGLES | {"api.search"}
CHART_MAX = 1000
MEMBER_CHART_RULES = CHART_RULES | {"IsOwnFamilyOf"}

# Only these endpoints can change data. Other POSTs, including queries
# and chat, can still have their answers withheld.
WRITES = LISTS | SINGLES | {f"api.{name}" for name in """
        media_file objects transactions delete_objects delete_objects_by_handle
        edit_objects_by_handle transaction_undo bookmark_edit filters-namespace
        filter set-name-group metadata_researcher config tree trees disable_tree
        enable_tree repair_tree migrate_tree tree_config users user change_password
        user_merge user_access_token user_access_token_list user_access_token_item
        member_reading_decision importer-file restore-file backups backup backup-restore
        backup-upload-restore media_archive_upload_zip search_index
        merge-person merge-family merge-event merge-place merge-citation
        merge-source merge-repository merge-media merge-note
    """.split()}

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
    "chart": "relation-paths news",
    "home": "home_anniversaries",
    "overview": "person-timeline family-timeline",
    "records": """
        person people people-query family families families-query event events
        events-query place places places-query places-coordinates source sources
        sources-query citation citations citations-query repository repositories
        repositories-query note notes notes-query tag tags tags-query
        search search_suggestions search_index
        timeline-people timeline-families relation relations event-span living
        living-dates person-dna-matches person-ydna dna-match-parser facts
        anniversaries_ics chat tasks task transactions transactions_history
        transaction_history_users transaction_history transaction_undo
        object_history objects delete_objects delete_objects_by_handle
        edit_objects_by_handle merge-person merge-family merge-event merge-place
        merge-source merge-citation merge-repository merge-media merge-note
        bookmarks bookmark bookmark_edit filters filters-namespace filter
        tree trees disable_tree enable_tree repair_tree migrate_tree verify
        custom-type custom-types default-type-map default-type default-types
        types name-formats name-groups set-name-group get-name-group
        reports report exporters exporter importers importer importer-file
        restore-file backups backup-upload-restore backup-restore
        media_archive_upload_zip configs config metadata_researcher users
        guest_reading user_merge trigger_reset_password user_welcome reset_mail_loss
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
    if limiter.enabled:
        app.extensions["member_reading_storage"] = limiter.storage
    elif mode != "off":
        app.extensions["member_reading_storage"] = storage_from_string(
            config.get("RATELIMIT_STORAGE_URI", "memory://")
        )
    with app.app_context():
        reading_state.init_state(app, forget, _clear if limiter.enabled else None)
    if mode == "off":
        return
    app.before_request(_before)
    app.after_request(_measure)


def storage():
    """Share the rate limiter's storage even when its HTTP limits are disabled."""
    return current_app.extensions["member_reading_storage"]


def relative(account: str, permissions: set[str]) -> bool:
    return (
        PERM_VIEW_PRIVATE in permissions
        and PERM_EDIT_OBJ not in permissions
        and account not in current_app.config["MEMBER_LIMIT_EXEMPT"]
    )


def _projection(params: set[str]) -> set[str]:
    """Only accept known parameters supplied once each."""
    args = request.args
    if is_own_family_read():
        params = params | {"own_family"}
    if args.keys() - params or any(len(values) != 1 for _, values in args.lists()):
        return set()
    return set(args.get("keys", "").split(","))


def _light() -> bool:
    """Recognize the site's light lists, including the map's event tags."""
    if request.endpoint == "api.places-coordinates":
        return True
    if request.endpoint not in LISTS:
        return False
    args = request.args
    if (
        request.endpoint == "api.events"
        and args.get("handles")
        and args.get("extend") == "tag_list"
        and args.get("keys") == "handle,extended"
    ):
        return bool(_projection(LIST_PARAMS | {"extend"}))
    fields = _projection(LIST_PARAMS)
    return fields == {"handle"} or any(
        fields == set(projection.split(","))
        for projection in LIGHT_FIELDS.get(request.endpoint, ())
    )


def _summary() -> bool:
    if request.endpoint not in SUMMARY_FIELDS:
        return False
    keys, extend, profile = SUMMARY_FIELDS[request.endpoint]
    return (
        request.args.get("extend") == extend
        and request.args.get("profile") == profile
        and _projection(SUMMARY_PARAMS) == set(keys.split(","))
    )


def _kind() -> str:
    """Distinguish capped overviews from uncapped charts before charging."""
    kind = ROUTES.get(request.endpoint, "records")
    if _light():
        return "light"
    if _summary():
        return "overview"
    if (
        request.endpoint == "api.people"
        and not {"handles", "gramps_id"} & request.args.keys()
        and chart_rules(MEMBER_CHART_RULES)
    ):
        return "chart"
    if kind != "own":
        return kind
    args = request.view_args or {}
    if args.get("user_name") == "-" or args.get("tree_id") == "-":
        return "free"
    return "records"


def list_cap() -> int | None:
    """Cap full lists and overviews even when the request omits a page."""
    if g.get("member_reader") and _kind() not in ("light", "chart", "home"):
        return current_app.config["MEMBER_LIST_CAP"]
    return None


def limit_page(args: dict) -> None:
    cap = list_cap()
    if cap:
        args["pagesize"] = min(args["pagesize"], cap) if args["page"] else cap
        args["page"] = args["page"] or 1


def news_change_cap() -> int | None:
    """Limit each metered news batch to 5,000 changes, or five chart units."""
    return 5000 if g.get("member_reader") else None


def limit_query(args: dict) -> None:
    cap = list_cap()
    if cap:
        args["limit"] = min(args["limit"], cap)
        args["count"] = True


def is_metered_chart() -> bool:
    """Whether this request uses the member chart allowance."""
    return bool(g.get("member_reader")) and _kind() == "chart"


def chart_error(count: int) -> Response | None:
    if is_metered_chart() and count > CHART_MAX:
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


def steps() -> dict:
    with reading_state.connection() as db:
        return reading_state.steps(db, STEPS)


def mode() -> str:
    return current_app.config["MEMBER_LIMIT_MODE"]


def _clear_delivered(account: str, kind: str) -> None:
    """Keep only the last crossed threshold for the rest of its original day."""
    cache = storage()
    key = _key(account, f"delivered:{kind}")
    total = cache.get(key)
    if not total:
        return
    marker = _key(account, f"crossed:{kind}")
    previous = cache.get(marker)
    if previous:
        total += previous + 1
    highest = max((step for step in STEPS[kind] if step < total), default=0)
    if highest > previous:
        remaining = math.ceil(cache.get_expiry(key) - time.time())
        cache.clear(marker)
        if remaining > 0:
            cache.incr(marker, remaining, amount=highest)
    cache.clear(key)


def _clear(account: str, deleting: bool = False) -> None:
    for kind in DEFAULTS:
        if deleting:
            storage().clear(_key(account, f"delivered:{kind}"))
            storage().clear(_key(account, f"crossed:{kind}"))
        else:
            _clear_delivered(account, kind)
    for window, _ in WINDOWS:
        for kind in DEFAULTS:
            storage().clear(_key(account, f"{kind}:{window}"))
        storage().clear(_key(account, f"amount:{window}"))
    for suffix in ("break", "breaks", "paused", "search:day"):
        storage().clear(_key(account, suffix))
    if deleting:
        for window in ("hour", "day"):
            storage().clear(f"calendar-reading:{account}:{window}")


def forget(account: str) -> None:
    """A committed account deletion must survive either store being unavailable."""
    try:
        with reading_state.connection(write=True) as db:
            if db is not None:
                db.execute("DELETE FROM reading WHERE account=?", (account,))
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Unable to remove reading state", exc_info=True)
    try:
        if "member_reading_storage" in current_app.extensions:
            _clear(account, deleting=True)
    except Exception:  # pylint: disable=broad-except
        # Whatever stays behind expires by itself within a day.
        _LOG.warning("Unable to remove reading totals", exc_info=True)
    try:
        if limiter.enabled:
            clear_guest(account)
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Unable to remove Guest reading totals", exc_info=True)


def decide(
    account: str, choice: str, until: int | None, expected: dict | None = None
) -> bool:
    """Clear the old totals under the same lock as the final response check."""
    with reading_state.connection(write=True) as db:
        if db is None:
            raise RuntimeError("No durable reading state")
        if expected is not None:
            current = snapshots(db, [account], require_cache=True)[account]
            if any(current[key] != value for key, value in expected.items()):
                return False
        old = reading_state.read(db, account)
        if old.state == choice and choice != "open" and old.until == until:
            return True
        _clear(account)
        now = int(time.time())
        reading_state.save(
            db, account, reading_state.State(choice, None, now, until, now)
        )
        return True


def snapshots(
    db, accounts: list[str], *, require_cache: bool = False
) -> dict[str, dict]:
    """Read each durable decision once, even when the cache is unavailable."""
    states = reading_state.read_many(db, accounts)
    result = {}
    keys = []
    breaks = []
    for account in accounts:
        state = states.get(account, reading_state.State())
        result[account] = {
            **state._asdict(),
            "user_id": account,
            "breaks": 0 if mode() == "off" else None,
            "amount": None,
            "window": None,
        }
        keys.append(_key(account, "breaks"))
        if state.state == "paused":
            keys.extend(_key(account, f"amount:{window}") for window, _ in WINDOWS)
        elif state.state == "open":
            keys.append(_key(account, "paused"))
            if mode() == "full":
                breaks.append(_key(account, "break"))
    if mode() == "off" or not accounts:
        return result
    try:
        cache = storage()
        if isinstance(cache, RedisStorage):
            with cache.get_connection(True).pipeline(transaction=False) as pipe:
                for key in keys:
                    pipe.get(cache.prefixed_key(key))
                for key in breaks:
                    pipe.ttl(cache.prefixed_key(key))
                values = pipe.execute()
            counts = {key: int(value or 0) for key, value in zip(keys, values)}
            ends = {
                key: int(time.time()) + ttl
                for key, ttl in zip(breaks, values[len(keys) :])
                if ttl >= 0
            }
        else:
            counts = {key: cache.get(key) for key in keys}
            ends = {key: int(cache.get_expiry(key)) for key in breaks if cache.get(key)}
    except Exception:  # pylint: disable=broad-except
        if require_cache:
            raise
        _LOG.warning("Member reading cache unavailable", exc_info=True)
        return result
    for account, row in result.items():
        row["breaks"] = counts[_key(account, "breaks")]
        if row["state"] == "paused":
            for window, _ in WINDOWS:
                amount = counts[_key(account, f"amount:{window}")]
                if amount:
                    row.update(amount=amount, window=window)
                    break
        elif row["state"] == "open":
            if counts[_key(account, "paused")]:
                row["state"] = "paused"
            elif _key(account, "break") in ends:
                row.update(state="break", until=ends[_key(account, "break")])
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
    if request.method == "OPTIONS" or request.endpoint in (
        "api.anniversaries_ics",
        "api.metadata",
    ):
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


def check_metadata(surnames: bool) -> Response | None:
    """Use the validated query flag after the protected view authenticates."""
    return check_reader(
        get_jwt_identity(), set(get_jwt().get("permissions", [])), startup=not surnames
    )


def check_reader(
    account: str, permissions: set[str], startup: bool = False
) -> Response | None:
    """Also used by the calendar, which authenticates with its own token."""
    if mode() == "off":
        return None
    limited = relative(account, permissions)
    if request.endpoint == "api.anniversaries_ics":
        g.calendar_reader = (account, limited)
    if not limited:
        return None
    try:
        with reading_state.connection() as db:
            state = reading_state.read(db, account)
            blocked = _blocked(account, state)
        if startup:
            g.member_startup = blocked is not None
            return None
        if blocked is None and request.endpoint != "api.anniversaries_ics":
            g.member_reader = account
        return blocked
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Member reading check unavailable", exc_info=True)
        return None


def _story(event: dict) -> bool:
    """Use only the type and tags visible in the answer."""
    name = event.get("type")
    if isinstance(name, dict):
        name = name.get("string")
    tags = (event.get("extended") or {}).get("tags") or []
    return name in ("Story", "Shipwreck") or any(
        isinstance(tag, dict) and tag.get("name") == "Home page" for tag in tags
    )


def _price(response: Response) -> tuple[str, int]:
    """Choose the counter and count the rows sent, including aggregates."""
    kind = _kind()
    counter = "chart" if kind in ("light", "overview", "home") else kind
    if request.method == "HEAD" or response.status_code in (204, 304):
        return counter, 0
    if not response.is_json or response.direct_passthrough or response.is_streamed:
        return counter, 1
    data = response.get_json(silent=True)
    if isinstance(data, list):
        if kind == "light":
            return counter, list_units(len(data), LIGHT_ROWS_PER_UNIT)
        if request.endpoint == "api.events" and data and all(map(_story, data)):
            return "chart", len(data)
        if request.endpoint == "api.facts":
            return counter, sum(len(item["objects"]) for item in data)
        if request.endpoint == "api.relation-paths":
            return counter, sum(len(item["steps"]) for item in data)
        if request.endpoint == "api.news":
            units = 0
            for start in range(0, len(data), NEWS_BATCH_SIZE):
                changes = sum(
                    max(1, len(item["changes"]))
                    for item in data[start : start + NEWS_BATCH_SIZE]
                )
                units += list_units(changes, LIGHT_ROWS_PER_UNIT)
            return counter, max(1, units)
        if request.endpoint == "api.transactions_history":
            return counter, sum(max(1, len(item.get("changes", []))) for item in data)
        return counter, len(data)
    if isinstance(data, dict):
        if kind == "home":
            return counter, max(1, len(data["today"]) + len(data["birthdays"] or []))
        if request.endpoint == "api.bookmarks":
            return counter, sum(len(values) for values in data.values())
        if request.endpoint and request.endpoint.endswith("-query"):
            return counter, len(data["items"])
        if request.endpoint == "api.metadata":
            return counter, max(1, list_units(len(data.get("surnames", [])), 50))
        if request.endpoint == "api.transaction_history":
            return counter, max(1, len(data.get("changes", [])))
        if request.endpoint == "api.task":
            result = data.get("result_object")
            if isinstance(result, list):
                return counter, max(1, len(result))
            if isinstance(result, dict) and isinstance(result.get("items"), list):
                return counter, max(1, len(result["items"]))
    return counter, 1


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
    cache = storage()
    extremes, breaks = current_app.config["MEMBER_READING_LIMITS"][kind]
    full = current_app.config["MEMBER_LIMIT_MODE"] == "full"
    reached = []
    exceeded = None
    for (window, seconds), extreme, limit in zip(WINDOWS, extremes, breaks):
        key = _key(account, f"{kind}:{window}")
        total = cache.incr(key, seconds, amount=amount)
        if total > extreme and exceeded is None:
            exceeded = total, window
        if full and total >= limit:
            reached.append((cache.get_expiry(key), total, window))
    if exceeded:
        return _pause(db, account, kind, *exceeded)
    if reached:
        end, total, window = max(reached)
        if cache.incr(_key(account, "breaks"), DAY) >= 4:
            _pause(db, account, kind, total, window)
        else:
            wait = max(1, math.ceil(end - time.time()))
            cache.incr(_key(account, "break"), wait)
    return None


def _measure(response: Response) -> Response:
    """Measure the uncompressed answer before Flask-Compress handles validators."""
    if g.get("member_reader") and 200 <= response.status_code < 300:
        try:
            g.member_charge = _price(response)
        except Exception:  # pylint: disable=broad-except
            _LOG.warning("Member reading measurement unavailable", exc_info=True)
    return response


def _calendar_response(response: Response, account: str, limited: bool) -> Response:
    """Recheck access and count only a calendar that will actually leave the API."""
    if (
        request.method != "GET"
        or response.status_code != 200
        or not response.get_data()
    ):
        return response
    try:
        with reading_state.connection(write=True) as db:
            blocked = (
                _blocked(account, reading_state.read(db, account)) if limited else None
            )
            if blocked is not None:
                return blocked
            cache = storage()
            windows = (
                (f"calendar-reading:{account}:hour", 3600, CALENDAR_PER_HOUR),
                (f"calendar-reading:{account}:day", DAY, CALENDAR_PER_DAY),
            )
            ends = [
                cache.get_expiry(key)
                for key, _, limit in windows
                if cache.get(key) >= limit
            ]
            if ends:
                wait = max(1, math.ceil(max(ends) - time.time()))
                return _error(429, "calendar_limit", "Please try again later.", wait)
            for key, seconds, _ in windows:
                cache.incr(key, seconds)
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Calendar counter unavailable", exc_info=True)
    return response


def _valid_companion() -> bool:
    """Check the second token without installing it as the request JWT."""
    try:
        scheme, token = request.headers["X-Companion-Authorization"].split()
        if scheme.lower() != "bearer":
            return False
        claims = decode_token(token)
        fresh = claims["fresh"]
        tree = get_jwt().get("tree")
        if (
            claims["type"] != "access"
            or "exp" not in claims
            or not (fresh is True or fresh >= time.time())
            or CLAIM_LIMITED_SCOPE in claims
            or "scope" in claims
            or not tree
            or claims.get("tree") != tree
            or PERM_EDIT_OTHER_USER not in claims["permissions"]
        ):
            return False
        # Check revocation (token version), tree and the Owner/Admin permission
        # together in a fresh database read.
        return account_authorizes(
            claims[current_app.config["JWT_IDENTITY_CLAIM"]],
            tree,
            claims.get(CLAIM_TOKEN_VERSION),
            {PERM_EDIT_OTHER_USER},
        )
    except Exception:  # pylint: disable=broad-except
        # An optional credential must never affect delivery or appear in logs.
        return False


def charge_response(response: Response) -> Response:
    """Apply the charge only after conditional handling determines delivery."""
    calendar = g.pop("calendar_reader", None)
    if calendar:
        return _calendar_response(response, *calendar)
    charge = g.pop("member_charge", None)
    if not charge or not 200 <= response.status_code < 300:
        return response
    account = g.pop("member_reader")
    kind, amount = charge
    companion = (
        request.method == "GET"
        and response.status_code != 204
        and kind in ("records", "images")
        and request.endpoint in COMPANION_READS
        and "X-Companion-Authorization" in request.headers
        # Look the account up before the reading store is locked.
        and _valid_companion()
    )
    writing = request.endpoint in WRITES and request.method in (
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    )
    try:
        with reading_state.connection(write=bool(amount or companion)) as db:
            state = reading_state.read(db, account)
            blocked = _blocked(account, state)
            chargeable = blocked is None and state.state != "free"
            if chargeable and companion:
                kind, amount = "chart", max(1, amount)
            if chargeable and amount:
                hits = (
                    amount
                    if request.endpoint == "api.search" and kind == "records"
                    else 0
                )
                if hits:
                    key = _key(account, "search:day")
                    total = storage().incr(key, DAY, amount=hits)
                    full_price = min(hits, max(0, total - DISCOUNTED_SEARCH_HITS))
                    amount = list_units(hits - full_price, 4) + full_price
                blocked = _charge(db, account, kind, amount)
                if blocked is not None and hits:
                    # The pause still charges the attempt, but no hits left the API.
                    storage().incr(key, DAY, amount=-hits)
            if (
                amount
                and db is not None
                and state.state != "free"
                and (blocked is None or writing)
            ):
                cache = storage()
                marker = _key(account, f"crossed:{kind}")
                previous = cache.get(marker)
                expiry = DAY
                if previous:
                    expiry = max(1, math.ceil(cache.get_expiry(marker) - time.time()))
                total = cache.incr(
                    _key(account, f"delivered:{kind}"), expiry, amount=amount
                )
                # A crossed step proves at least one delivery beyond it.
                if previous:
                    total += previous + 1
                crossed = [
                    step for step in STEPS[kind] if total - amount <= step < total
                ]
                if crossed:
                    reading_state.raise_steps(db, kind, crossed)
        if blocked is not None and not writing:
            response.close()
            return blocked
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Member reading counter unavailable", exc_info=True)
    return response
