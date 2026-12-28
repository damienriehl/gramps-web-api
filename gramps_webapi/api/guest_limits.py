"""How much a Guest may read before a short break.

A Guest is somebody whom no reviewer has confirmed yet. People who browse never
come near these limits. A program that copies the tree page by page meets them
within minutes. Nobody but a Guest is counted.

Only running totals are kept, in the rate limiter's storage, and they end with
their time window. Nothing records which pages somebody opened, and a network
address is stored only as a keyed hash.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from ipaddress import ip_address, ip_network
from typing import Iterator, NamedTuple, Optional

from flask import Flask, Response, current_app, g, request
from flask_jwt_extended import get_jwt, get_jwt_identity

from ..auth.const import ACCESS_TOKEN_SCOPE_SYNC
from .guest import APP_ROUTES, is_guest_request
from .ratelimiter import limiter

_LOG = logging.getLogger(__name__)

# (name, seconds)
WINDOWS = (("burst", 600), ("hour", 3600), ("day", 86400))
DAY = 86400

# Measured in a browser against a synthetic tree of 1,900 people: a person page
# costs 4 to 7 page units and 1 to 4 pictures, a chart 2 to 20 units and one
# picture for each person with a portrait. A new page every 15 seconds without
# a pause is about 240 units in ten minutes and 1,440 in an hour.
DEFAULT_PAGES = "500,1500,5000"
DEFAULT_IMAGES = "1200,4000,12000"
# A family gathering shares one address, and so do the customers of some mobile
# networks. Only Guests count towards it.
DEFAULT_NETWORK_FACTOR = 6

# A list costs one unit more for each of these many records in the answer.
RECORDS_PER_UNIT = 5

SHORT_BREAK = "You've been looking at a lot of pages. Please take a short break."
DAY_BREAK = (
    "You've been looking at a lot of pages today. Please come back in a few hours."
)

IMAGES = frozenset(
    {
        "api.media_file",
        "api.get_thumbnail",
        "api.get_cropped",
        "api.get_thumbnail_cropped",
    }
)
# Signing in, the own account and starting the app always work and cost nothing.
FREE = APP_ROUTES | {
    "api.token",
    "api.token_refresh",
    "api.oidcconfigresource",
    "api.register_config",
    "api.request_password_reset",
    "api.reset_password",
    "api.user",
    "api.change_password",
    "api.metadata",
    "api.tree_config",
    "api.translation",
    "api.translations",
}
# Requests from inside the deployment have no visitor's address.
_INTERNAL = tuple(
    map(
        ip_network,
        (
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "127.0.0.0/8",
            "::1/128",
            "fc00::/7",
        ),
    )
)


class Meter(NamedTuple):
    """One running total and the most it may reach."""

    key: str
    seconds: int
    maximum: int


def parse_limits(value: str) -> tuple[int, ...]:
    """Read the limits for ten minutes, an hour and a day."""
    limits = tuple(int(part) for part in str(value).split(","))
    if len(limits) != len(WINDOWS) or list(limits) != sorted(limits) or limits[0] < 1:
        raise ValueError("Use three rising limits: ten minutes, an hour and a day")
    return limits


def _network() -> Optional[str]:
    """Return a keyed hash of the visitor's network, or None inside the deployment."""
    try:
        address = ip_address(request.remote_addr or "")
    except ValueError:
        return None
    address = getattr(address, "ipv4_mapped", None) or address
    if any(address in network for network in _INTERNAL):
        return None
    # One household usually holds a whole /64.
    name = str(
        ip_network((address, 64), strict=False) if address.version == 6 else address
    )
    secret = str(current_app.config["SECRET_KEY"]).encode()
    return hmac.new(
        secret, f"guest-network:{name}".encode(), hashlib.sha256
    ).hexdigest()


def _kind() -> str:
    return "images" if request.endpoint in IMAGES else "pages"


def _key(scope: str, subject: str, kind: str, window: str) -> str:
    return f"guest-reading:{scope}:{subject}:{kind}:{window}"


def _subject() -> str:
    """A sync device can still take a break without stopping the signed-in Guest."""
    user = get_jwt_identity()
    return f"sync:{user}" if get_jwt().get("scope") == ACCESS_TOKEN_SCOPE_SYNC else user


def _meters() -> Iterator[Meter]:
    kind = _kind()
    limits = current_app.config["GUEST_READING_LIMITS"][kind]
    factor = current_app.config["GUEST_READING_LIMITS"]["factor"]
    user, network = _subject(), _network()
    for (window, seconds), maximum in zip(WINDOWS, limits):
        yield Meter(_key("user", user, kind, window), seconds, maximum)
        if network:
            yield Meter(
                _key("network", network, kind, window), seconds, maximum * factor
            )


def _applies() -> bool:
    """Whether this request is a Guest's and counts."""
    if (
        not limiter.enabled
        or request.endpoint is None
        or request.endpoint in FREE
        or request.method == "OPTIONS"
    ):
        return False
    return is_guest_request()


def _pause() -> Optional[Response]:
    """Answer a Guest who has reached a limit."""
    g.guest_reading = False
    if not _applies():
        return None
    storage = limiter.storage
    try:
        reached = [
            meter for meter in _meters() if storage.get(meter.key) >= meter.maximum
        ]
        if not reached:
            g.guest_reading = True
            return None
        ends = max(storage.get_expiry(meter.key) for meter in reached)
        wait = max(1, int(ends - time.time()) + 1)
        # One break counts once, however often the browser asks meanwhile.
        user = _subject()
        if any(meter.key.startswith("guest-reading:user:") for meter in reached) and (
            storage.incr(f"guest-reading:break:{user}", wait) == 1
        ):
            storage.incr(f"guest-reading:breaks:{user}", DAY)
    except Exception:  # pylint: disable=broad-except
        # A counter that can't be read must not close the site.
        _LOG.warning("Guest reading limits are unavailable", exc_info=True)
        return None
    message = DAY_BREAK if wait > 3600 else SHORT_BREAK
    response = current_app.json.response(
        {"error": {"code": 429, "message": message, "type": "guest_break"}}
    )
    response.status_code = 429
    response.headers["Retry-After"] = str(wait)
    response.headers["Cache-Control"] = "no-store"
    return response


def list_units(records: int, per_unit: int) -> int:
    """Round a light list up to a whole reading unit."""
    return (records + per_unit - 1) // per_unit


def _units(response: Response) -> int:
    """Count one request, and more for a list with many records."""
    if _kind() == "images":
        return 1
    try:
        records = int(response.headers.get("X-Total-Count", 0))
        if "page" in request.args or "pagesize" in request.args:
            records = min(records, int(request.args.get("pagesize", 20)))
    except ValueError:
        records = 0
    return list_units(max(0, records) + 1, RECORDS_PER_UNIT)


def _count(response: Response) -> Response:
    if g.pop("guest_reading", False):
        try:
            units = _units(response)
            for meter in _meters():
                limiter.storage.incr(meter.key, meter.seconds, amount=units)
        except Exception:  # pylint: disable=broad-except
            _LOG.warning("Guest reading limits are unavailable", exc_info=True)
    return response


def reading_today(user_id: str) -> dict:
    """Return one account's totals for the last day, without what was read."""
    storage = limiter.storage
    return {
        "user_id": user_id,
        "pages": storage.get(_key("user", user_id, "pages", "day")),
        "images": storage.get(_key("user", user_id, "images", "day")),
        "breaks": storage.get(f"guest-reading:breaks:{user_id}"),
    }


def clear_guest(account: str) -> None:
    """Leave shared network totals alone when an account goes away."""
    for subject in (account, f"sync:{account}"):
        for window, _ in WINDOWS:
            for kind in ("pages", "images"):
                limiter.storage.clear(_key("user", subject, kind, window))
        for suffix in ("break", "breaks"):
            limiter.storage.clear(f"guest-reading:{suffix}:{subject}")


def init_guest_limits(app: Flask) -> None:
    """Count what Guests read. Call this after the check of the Guest routes."""
    factor = int(app.config.get("GUEST_LIMIT_NETWORK_FACTOR") or DEFAULT_NETWORK_FACTOR)
    if factor < 1:
        raise ValueError("Use a network factor of at least 1")
    app.config["GUEST_READING_LIMITS"] = {
        "pages": parse_limits(app.config.get("GUEST_LIMIT_PAGES") or DEFAULT_PAGES),
        "images": parse_limits(app.config.get("GUEST_LIMIT_IMAGES") or DEFAULT_IMAGES),
        "factor": factor,
    }
    app.before_request(_pause)
    app.after_request(_count)
