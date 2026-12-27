"""Keep a full date from being replaced with its shortened form.

Whoever may save a record reads it in full. But a page can be older than its reader's
role: a relative opens a record, becomes an editor, and saves what the page still shows.
Then the month and year from that page would replace the day. So saving a birth date that
is exactly the shortened form of the stored one needs an extra word: `less_exact=1`.
"""

from __future__ import annotations

from typing import Any

from flask import request
from gramps.gen.db.base import DbReadBase
from gramps.gen.db.dbconst import CLASS_TO_KEY_MAP
from gramps.gen.lib.json_utils import object_to_data

from .access.birth_date_gate import age_number, has_dated_name
from .access.birth_dates import (
    is_birth_type,
    loses_the_day,
    says_the_same,
    shorten_age,
)
from .birth_date_access import birth_types, shortening_is_on
from .util import abort_with_message

MESSAGE = (
    "The tree has a more exact date than this one. "
    "To replace it anyway, repeat the request with less_exact=1."
)


def confirmed_less_exact() -> bool:
    """Whether the request says that the less exact date is meant."""
    return request.args.get("less_exact", "").strip().lower() in ("1", "true")


def _name_dates(person: dict[str, Any], dated_only: bool) -> list[Any]:
    names = [person.get("primary_name"), *(person.get("alternate_names") or ())]
    return [
        name.get("date")
        for name in names
        if isinstance(name, dict) and (not dated_only or has_dated_name(name))
    ]


def _ages(record: dict[str, Any]) -> list[tuple[Any, Any, Any]]:
    """Return (holder, type, value) of the recorded ages, on the record and its events."""
    holders = [(None, record)]
    holders += [
        (ref.get("ref"), ref)
        for ref in record.get("event_ref_list") or ()
        if isinstance(ref, dict)
    ]
    return [
        (key, number, item.get("value"))
        for key, holder in holders
        for item in holder.get("attribute_list") or ()
        if (number := age_number(item)) is not None
    ]


def loses_detail(
    class_name: str,
    stored: dict[str, Any],
    new: dict[str, Any],
    extra_types: tuple[str, ...] = (),
) -> bool:
    """Whether saving `new` would put a shortened value where a full one is stored."""
    if class_name == "Event":
        if (
            is_birth_type(stored.get("type"), extra_types)
            or is_birth_type(new.get("type"), extra_types)
        ) and loses_the_day(stored.get("date"), new.get("date")):
            return True
    if class_name == "Person":
        after = _name_dates(new, dated_only=False)
        for date in _name_dates(stored, dated_only=True):
            if not any(says_the_same(date, other) for other in after) and any(
                loses_the_day(date, other) for other in after
            ):
                return True
    if class_name in ("Event", "Person", "Family"):
        kept = _ages(new)
        return any(
            (key, number, value) not in kept
            and shorten_age(value) != value
            and (key, number, shorten_age(value)) in kept
            for key, number, value in _ages(stored)
        )
    return False


def replaces_full_date(db_handle: DbReadBase, class_name: str, obj: Any) -> bool:
    """Whether saving this object would lose a day that the tree holds.

    `db_handle` must be the database that is written to.
    """
    if not shortening_is_on() or class_name not in ("Event", "Person", "Family"):
        return False
    new = object_to_data(obj)
    handle = new.get("handle")
    stored = (
        db_handle._get_raw_data(CLASS_TO_KEY_MAP[class_name], handle)
        if handle
        else None
    )
    return stored is not None and loses_detail(class_name, stored, new, birth_types())


def sender_missed_the_day(
    db_handle: DbReadBase, class_name: str, old: Any, obj: Any
) -> bool:
    """Whether a transaction loses a day that its sender did not know about.

    Gramps' own comparison of `old` with the stored record finds two dates equal if
    only their numbers differ, so it would let a transaction from a stale page pass.
    """
    if not isinstance(old, dict) or not replaces_full_date(db_handle, class_name, obj):
        return False
    stored = db_handle._get_raw_data(CLASS_TO_KEY_MAP[class_name], obj.handle)
    return loses_detail(class_name, stored, old, birth_types())


def refuse_less_exact(db_handle: DbReadBase, class_name: str, obj: Any) -> None:
    """Abort with 409 if the save would lose a day and the request doesn't mean it."""
    if not confirmed_less_exact() and replaces_full_date(db_handle, class_name, obj):
        abort_with_message(409, MESSAGE, extra={"reason": "less_exact"})
