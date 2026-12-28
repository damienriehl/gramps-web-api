"""The two anniversary lists on Home."""

import datetime

from flask import Response, request
from gramps.gen.db.dbconst import CLASS_TO_KEY_MAP
from gramps.gen.lib import Date
from gramps.gen.lib.json_utils import data_to_object

from ...auth.const import PERM_VIEW_PRIVATE
from ..auth import require_permissions
from ..birth_date_access import request_policy
from ..blueprint import api_blueprint
from ..cache import request_cache_decorator
from ..util import (
    abort_with_message,
    get_db_handle,
    get_locale_for_language,
    get_tree_from_jwt_or_fail,
)
from . import ProtectedResource
from .emit import GrampsJSONEncoder
from .match import match_date
from .schemas import HomeAnniversariesQueryArgs, HomeAnniversariesSchema
from .util import (
    display_date,
    get_event_participants_profile_for_handle,
    get_event_profile_for_object,
    get_event_summary_from_object,
)

MOST = 10


def _birthday_name(db, event, locale):
    participants = get_event_participants_profile_for_handle(db, event.handle, locale)
    primary = locale.translation.sgettext("Primary")
    subjects = [
        entry["person"]
        for entry in participants["people"]
        if not entry["role"] or entry["role"] in ("Primary", primary)
    ]
    living = [person for person in subjects if not person["death"].get("date")]
    if subjects and not living:
        return None

    names = []
    for person in living:
        given = person["name_given"]
        surname = person["name_surname"]
        suffix = person["name_suffix"]
        if given or surname or suffix:
            names.append(" ".join(filter(None, (given or "…", surname or "…", suffix))))
    return ", ".join(names) or get_event_summary_from_object(db, event, locale)


def _lists(db, day, locale, show_birthdays, show_all):
    today = []
    birthdays = []
    mask = f"*/{day.month}/{day.day}"
    for _, data in db._iter_raw_data(CLASS_TO_KEY_MAP["Event"]):
        date = data.get("date") or {}
        parts = date.get("dateval") or ()
        if len(parts) < 3 or date.get("modifier") == Date.MOD_TEXTONLY:
            continue
        number, month, year = parts[:3]
        if not number:
            # The month on a shortened date belongs to its own calendar.
            if show_birthdays and month == day.month:
                event = data_to_object(data)
                if event.type.xml_str() == "Birth":
                    name = _birthday_name(db, event, locale)
                    if name is not None:
                        birthdays.append((name, event.gramps_id, event.date))
            continue
        if not year or year >= day.year:
            continue
        if date.get("calendar") == Date.CAL_GREGORIAN and (month, number) != (
            day.month,
            day.day,
        ):
            continue
        event = data_to_object(data)
        if not event.type.xml_str().casefold().startswith("alternate") and match_date(
            event.date, mask
        ):
            today.append(event)

    # The events list breaks ties in -date by handle.
    today.sort(key=lambda event: (-event.date.get_sort_value(), event.handle))
    rows = []
    for event in today[:MOST]:
        profile = get_event_profile_for_object(db, event, [], locale=locale)
        rows.append(
            {
                "gramps_id": event.gramps_id,
                "title": profile["summary"],
                "year": event.date.get_year(),
                "date": profile["date"],
                "place": profile["place_name"] or profile["place"] or None,
            }
        )

    if not show_birthdays:
        return {"today": rows, "birthdays": None, "birthdays_total": None}
    birthdays.sort(key=lambda item: (locale.sort_key(item[0]), item[1]))
    shown = birthdays if show_all else birthdays[:MOST]
    return {
        "today": rows,
        "birthdays": [
            {"gramps_id": gramps_id, "name": name, "date": display_date(date, locale)}
            for name, gramps_id, date in shown
        ],
        "birthdays_total": len(birthdays),
    }


class HomeAnniversariesResource(ProtectedResource, GrampsJSONEncoder):
    """Anniversaries for the signed-in reader."""

    @api_blueprint.response(200, HomeAnniversariesSchema)
    @api_blueprint.alt_response(304, description="Lists unchanged", success=True)
    @api_blueprint.arguments(HomeAnniversariesQueryArgs, location="query")
    def get(self, args: dict) -> Response:
        """Get today's anniversaries and this month's birthdays."""
        require_permissions([PERM_VIEW_PRIVATE])
        if any(len(values) != 1 for _, values in request.args.lists()):
            abort_with_message(422, "Parameters must occur only once")
        try:
            day = datetime.date.fromisoformat(args["date"])
        except ValueError:
            abort_with_message(422, "Invalid date")
        # A cached answer must expire when the last time zone leaves that day.
        now = datetime.datetime.now(datetime.timezone.utc)
        first = (now - datetime.timedelta(hours=12)).date()
        last = (now + datetime.timedelta(hours=14)).date()
        if not first <= day <= last:
            abort_with_message(422, "Date must be today somewhere on Earth")
        # Flask-Compress handles validators only when it compresses the answer.
        return self._cached(day, args).make_conditional(request)

    @request_cache_decorator
    def _cached(self, day, args):
        db = get_db_handle()
        policy = request_policy(get_tree_from_jwt_or_fail())
        locale = get_locale_for_language(args["locale"], default=True)
        return self.response(
            200,
            _lists(
                db,
                day,
                locale,
                not policy.full_birth_dates,
                args.get("birthdays") == "all",
            ),
        )
