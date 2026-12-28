"""Shorten the birth dates of living people while a tree is read.

`BirthDateGate` belongs to one `RestrictedDb`. It gets every record in raw form before
Gramps builds an object from it, so pages, filters, sorting, ages and calendars all work
with the shortened date and need no rule of their own.

The gate keeps a list of events that may be shown in full, not of events to shorten. An
event that is missing from it, because it is new, belongs to nobody or could not be read,
is shortened.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Protocol

from gramps.gen.db import DbReadBase
from gramps.gen.db.dbconst import CLASS_TO_KEY_MAP
from gramps.gen.lib.date import Date, DateError

from .birth_dates import (
    AGE_ATTRIBUTES,
    BIRTH_TYPES,
    counts_as_parent,
    has_day,
    is_birth_type,
    is_couple,
    is_living,
    only_spouse,
    primary_events,
    shorten,
    shorten_age,
    typed_day_stands,
)

LOG = logging.getLogger(__name__)

# Events and people that are looked up one by one before all are read at once
SINGLE_LOOKUPS = 200
MARRIED_NAME = 3
PERSON, FAMILY, EVENT = (
    CLASS_TO_KEY_MAP[name] for name in ("Person", "Family", "Event")
)


def _digest(*names: Iterable[str]) -> str:
    text = json.dumps([sorted(group) for group in names])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass(frozen=True)
class BirthDateReader:
    """A relative whose identity somebody else confirmed.

    They see their own birth date in full, and their children's. `families` and `children`
    are links that came through the companion and that no admin and nobody else with a
    confirmed identity vouches for. Those do not count. `as_of` is the time when the lists
    were true.
    """

    user_id: str
    person: str
    families: frozenset[str] = frozenset()
    children: frozenset[tuple[str, str]] = frozenset()
    # Families and the one parent in them who is new and unproven. The other one who was
    # there before keeps the children, but the two are no couple.
    parents: frozenset[tuple[str, str]] = frozenset()
    # The same for every reader, whoever it is. Such a family may be gone without harm.
    unproven_families: frozenset[str] = frozenset()
    unproven_children: frozenset[tuple[str, str]] = frozenset()
    unproven_parents: frozenset[tuple[str, str]] = frozenset()
    # For each unproven change: the families that it named, and the children who came into
    # one of them, with the families that each had before. The children are closed in that
    # family. If it is gone, somebody merged it, and they are closed in all but the ones
    # from before.
    memberships: tuple[tuple[frozenset[str], Mapping[str, frozenset[str]]], ...] = (
        field(default=(), hash=False)
    )
    as_of: float = 0.0
    # whether the tree has not changed since `as_of`
    current: bool = False
    # Everybody whose identity is confirmed, if husbands and wives see each other's day.
    # Both of them have to be on it.
    confirmed: frozenset[str] = frozenset()

    def cache_key(self) -> str:
        """Everything about the reader that decides an answer from a given tree."""
        return ":".join(
            (
                self.user_id,
                self.person,
                str(int(self.current)),
                _digest(self.confirmed) if self.confirmed else "",
                _digest(
                    self.families,
                    map("/".join, self.children),
                    map("/".join, self.parents),
                    self.unproven_families,
                    map("/".join, self.unproven_children),
                    map("/".join, self.unproven_parents),
                    [
                        json.dumps(
                            [
                                sorted(families),
                                sorted((c, sorted(b)) for c, b in children.items()),
                            ]
                        )
                        for families, children in self.memberships
                    ],
                ),
            )
        )


@dataclass(frozen=True)
class TypedBirths:
    """Births whose day this account typed itself, whether or not anybody knows who it is.

    `events` names the person whose birth each one is, and the changes that put the day
    there, by their descriptions in the tree's history. The list of the companion alone
    opens nothing: the history has to say that the last change of the date is one of them.
    """

    events: Mapping[str, tuple[str, frozenset[str]]] = field(
        default_factory=dict, hash=False
    )

    def cache_key(self) -> str:
        """Tell one state of the list from another."""
        return _digest(
            [
                "/".join((event, person, *sorted(changes)))
                for event, (person, changes) in self.events.items()
            ]
        )


@dataclass(frozen=True)
class KnownDeaths:
    """What the companion knows about the deaths and births that came through it.

    `events` are deaths that count although their records are private, because an admin or
    two confirmed relatives vouch for them. `people` are the Gramps IDs on the owner's list.
    `unproven` holds the deaths and births for which nobody vouches so far, with the last
    birth year that did not come from them (see `is_living`).

    Without `complete`, the companion's list is missing, and nobody can tell which deaths
    came through it. Then everybody counts as living. `as_of` is the time when the list was
    true, None on a site without a companion, and `current` whether the tree is still the same.
    """

    events: frozenset[str] = frozenset()
    people: frozenset[str] = frozenset()
    unproven: Mapping[str, int | None] = field(default_factory=dict, hash=False)
    complete: bool = True
    as_of: float | None = None
    current: bool = True

    def cache_key(self) -> str:
        """Tell one state of the lists from another."""
        if not self.complete:
            return "unknown"
        return _digest(
            self.events,
            self.people,
            [f"{event}:{year}" for event, year in self.unproven.items()],
        ) + ("" if self.current else ":older")


def _changed_since(record: Any, moment: float) -> bool:
    """Whether a record changed at this time or later, by the time that Gramps wrote on it.

    The record itself says so from the first moment on. The history and the time of the
    tree follow a little later.
    """
    return bool(record) and (record.get("change") or 0) >= int(moment)


# handles of a reader's own people, and of the events whose subjects they are
OwnPeople = tuple[frozenset[str], frozenset[str]]


@dataclass(frozen=True)
class NotLiving:
    """Who counts as not living, and which events belong only to such people."""

    people: frozenset[str]
    events: frozenset[str]


class SharedList(Protocol):
    """Keeps a `NotLiving` for later requests, as long as the tree stays the same."""

    def get(self) -> NotLiving | None:
        """Return the list for the tree as it is now, if somebody has made it."""

    def keep(self, found: NotLiving) -> None:
        """Keep the list, unless the tree changed while it was made."""

    def own(self, reader: BirthDateReader) -> OwnPeople | None:
        """Return the reader's own people in the tree as it is now, if known."""

    def keep_own(self, reader: BirthDateReader, own: OwnPeople) -> None:
        """Keep the reader's own people as long as neither they nor the tree change."""


@lru_cache(maxsize=8192)
def _short_parts(
    modifier: Any,
    quality: Any,
    calendar: Any,
    newyear: Any,
    values: tuple[Any, ...],
    text: Any,
) -> dict[str, Any]:
    """Return what changes in a date that is shortened, with the fitting sort value.

    Kept, because an answer can hold thousands of dates. Callers must copy it.
    """
    short = shorten(
        {
            "modifier": modifier,
            "quality": quality,
            "calendar": calendar,
            "newyear": newyear,
            "dateval": values,
            "text": text,
        }
    )
    date = Date()
    try:
        date.set(
            quality,
            short["modifier"],
            short["calendar"],
            tuple(short["dateval"]),
            "",
            short["newyear"],
        )
        short["sortval"] = date.sortval
    except (DateError, ValueError, TypeError, IndexError):
        # Gramps refuses the date, as it would refuse the stored one
        short["sortval"] = 0
    return short


def shorten_date(date: Any) -> dict[str, Any]:
    """Return a date with month and year only, and with the sort value that fits."""
    base = date if isinstance(date, dict) else {"_class": "Date", "format": None}
    values = base.get("dateval")
    parts = _short_parts(
        base.get("modifier", 0),
        base.get("quality", 0),
        base.get("calendar", 0),
        base.get("newyear", 0),
        tuple(values) if isinstance(values, (list, tuple)) else (),
        base.get("text") or "",
    )
    return _bare(base, **{**parts, "dateval": list(parts["dateval"])})


def current_year() -> int:
    """The year that the living rule counts from."""
    return datetime.now(timezone.utc).year


def age_number(attribute: Any) -> int | None:
    """The type of an attribute that states an age, else None."""
    kind = attribute.get("type") if isinstance(attribute, dict) else None
    if not isinstance(kind, dict):
        return None
    if kind.get("value") in AGE_ATTRIBUTES:
        return kind["value"]
    if (
        kind.get("value") == 0
        and "age" in str(kind.get("string", "")).casefold().split()
    ):
        return 10
    return None


def _has_exact_age(holder: Any) -> bool:
    return isinstance(holder, dict) and any(
        age_number(item) is not None
        and shorten_age(item.get("value")) != item.get("value")
        for item in holder.get("attribute_list") or ()
    )


def _bare(value: dict[str, Any], /, **changes: Any) -> dict[str, Any]:
    """Copy an object without the Gramps object that may be cached in it."""
    result = {key: item for key, item in value.items() if key != "_object"}
    result.update(changes)
    return result


def _with_short_ages(holder: Any) -> Any:
    if not _has_exact_age(holder):
        return holder
    return _bare(
        holder,
        attribute_list=[
            (
                item
                if age_number(item) is None
                else _bare(item, value=shorten_age(item.get("value")))
            )
            for item in holder["attribute_list"]
        ],
    )


def has_dated_name(name: Any) -> bool:
    """Whether a name holds a day that may be the birth date. A married name does not."""
    date = name.get("date") if isinstance(name, dict) else None
    if not date or not has_day(date):
        return False
    kind = name.get("type")
    return not (isinstance(kind, dict) and kind.get("value") == MARRIED_NAME)


def _with_short_name(name: Any) -> Any:
    if not has_dated_name(name):
        return name
    return _bare(name, date=shorten_date(name["date"]))


def shorten_person(data: dict[str, Any]) -> dict[str, Any]:
    """Shorten the dates of names and the recorded ages. Return `data` if there are none."""
    refs = data.get("event_ref_list") or ()
    others = data.get("alternate_names")
    if not (
        has_dated_name(data.get("primary_name"))
        or (others and any(map(has_dated_name, others)))
        or (data.get("attribute_list") and _has_exact_age(data))
        # hardly any reference has an attribute
        or any(ref.get("attribute_list") and _has_exact_age(ref) for ref in refs)
    ):
        return data
    return _bare(
        _with_short_ages(data),
        primary_name=_with_short_name(data.get("primary_name")),
        alternate_names=[
            _with_short_name(n) for n in data.get("alternate_names") or ()
        ],
        event_ref_list=[_with_short_ages(ref) for ref in refs],
    )


def shorten_family(data: dict[str, Any]) -> dict[str, Any]:
    """Shorten the recorded ages of the parents. Return `data` if there are none."""
    refs = data.get("event_ref_list") or ()
    if not (data.get("attribute_list") and _has_exact_age(data)) and not any(
        ref.get("attribute_list") and _has_exact_age(ref) for ref in refs
    ):
        return data
    return _bare(
        _with_short_ages(data), event_ref_list=[_with_short_ages(ref) for ref in refs]
    )


class BirthDateGate:
    """Decides for one reader of one database which dates to shorten."""

    def __init__(
        self,
        db: DbReadBase,
        *,
        living_years: int | None,
        extra_types: tuple[str, ...] = (),
        deaths: KnownDeaths = KnownDeaths(),
        reader: BirthDateReader | None = None,
        typed: TypedBirths | None = None,
        shared: SharedList | None = None,
    ) -> None:
        """Set up a gate in front of the base database `db`."""
        self._db = db
        self._living_years = living_years
        self._extra_types = extra_types
        self._deaths = deaths
        self._reader = reader
        self._typed = typed.events if typed else {}
        self._stands: dict[str, bool] = {}
        self._shared = shared
        self._year = current_year()
        self._all: NotLiving | None = None
        self._asked_shared = False
        self._people: dict[str, bool] = {}
        self._events: dict[str, bool] = {}
        self._own: frozenset[str] | None = None
        self._own_events: frozenset[str] = frozenset()

    # what the database calls

    def clean(self, class_name: str, data: Any) -> Any:
        """Return the record as this reader may see it.

        A record without anything to shorten is returned as it is, not copied.
        """
        if data is None:
            return None
        if class_name == "Event":
            return self._clean_event(data)
        if class_name == "Person":
            short = shorten_person(data)
            if short is data or self._shows_person(data.get("handle")):
                return data
            return short
        if class_name == "Family":
            short = shorten_family(data)
            if short is data or all(
                self._shows_person(data.get(key))
                for key in ("father_handle", "mother_handle")
                if data.get(key)
            ):
                return data
            return short
        return data

    def hides_day(self, data: Any) -> bool:
        """Whether an event is a birth whose day this reader never gets.

        The answer does not tell whether the tree holds a day.
        """
        return (
            data is not None
            and is_birth_type(data.get("type"), self._extra_types)
            and not self._shows_event(data.get("handle"))
        )

    def _clean_event(self, data: Any) -> Any:
        kind = data.get("type")
        number = kind.get("value") if isinstance(kind, dict) else None
        if number and number not in BIRTH_TYPES and not data.get("attribute_list"):
            # most events: neither a birth nor an age, and no more to look at
            return data
        birth = is_birth_type(data.get("type"), self._extra_types)
        dated = birth and has_day(data.get("date"))
        aged = _has_exact_age(data)
        if not dated and not aged:
            return data
        if self._shows_event(data.get("handle")):
            return data
        result = _bare(_with_short_ages(data))
        if dated:
            result["date"] = shorten_date(data.get("date"))
        return result

    # who is living

    def _shows_person(self, handle: Any) -> bool:
        if not isinstance(handle, str) or not handle:
            return False
        if handle in self._own_people():
            return True
        if (known := self._known()) is not None:
            return handle in known.people
        if handle not in self._people:
            if len(self._people) >= SINGLE_LOOKUPS:
                return handle in self._load().people
            self._people[handle] = self._not_living(self._raw(PERSON, handle))
        return self._people[handle]

    def _shows_event(self, handle: Any) -> bool:
        if not isinstance(handle, str) or not handle:
            return False
        self._own_people()
        if handle in self._own_events or self._typed_day_stands(handle):
            return True
        if (known := self._known()) is not None:
            return handle in known.events
        if handle not in self._events:
            if len(self._events) >= SINGLE_LOOKUPS:
                return handle in self._load().events
            self._events[handle] = self._only_not_living(handle)
        return self._events[handle]

    def _typed_day_stands(self, handle: str) -> bool:
        """Whether this reader typed the day of a birth, and nobody touched the date since."""
        if handle not in self._typed:
            return False
        if handle not in self._stands:
            try:
                self._stands[handle] = self._last_typed_by_reader(handle)
            except Exception as error:  # pylint: disable=broad-except
                # without a history nobody can say who typed it
                LOG.warning("Could not tell who typed a day: %s", type(error).__name__)
                self._stands[handle] = False
        return self._stands[handle]

    def _last_typed_by_reader(self, handle: str) -> bool:
        """Ask the tree's own history. The companion asks it with the same function."""
        person, changes = self._typed[handle]
        undodb = self._db.undodb

        def history() -> Iterable[tuple[Any, Any, Any]]:
            page = 0
            while rows := undodb.get_object_changes(
                "Event",
                handle,
                page=(page := page + 1),
                pagesize=20,
                ascending=False,
                known_count=0,
            )[0]:
                for row in rows:
                    yield row["old_data"], row["new_data"], row["transaction_id"]

        def describe(transaction: int) -> str | None:
            found = undodb.get_transaction(transaction, old_data=False, new_data=False)
            return found["description"] if found else None

        return typed_day_stands(
            self._raw(EVENT, handle),
            [subject["handle"] for subject in self._subjects(handle)],
            person,
            changes,
            history(),
            describe,
            self._extra_types,
        )

    def _subjects(self, event_handle: str) -> list[Any]:
        """Return the people whose event this is."""
        return [
            person
            for _, handle in self._db.find_backlink_handles(event_handle, ["Person"])
            if (person := self._raw(PERSON, handle)) is not None
            and event_handle in primary_events(person)
        ]

    def _only_not_living(self, event_handle: str) -> bool:
        """Whether an event has subjects, and none of them is living."""
        subjects = self._subjects(event_handle)
        return bool(subjects) and all(map(self._not_living, subjects))

    def _not_living(self, person: Any) -> bool:
        if person is None:
            return False
        return not self._living(person, lambda handle: self._raw(EVENT, handle))

    def _living(self, person: Any, read_event: Callable[[str], Any]) -> bool:
        deaths = self._deaths
        if not deaths.complete:
            # nobody can tell which deaths and births count
            return True
        unproven = deaths.unproven
        if deaths.as_of is not None:
            # An event that changed after the companion made its list may be one more.
            new = [
                ref["ref"]
                for ref in person.get("event_ref_list") or ()
                if _changed_since(read_event(ref["ref"]), deaths.as_of)
            ]
            if new:
                unproven = {**dict.fromkeys(new), **unproven}
        return is_living(
            person,
            read_event,
            self._year,
            self._living_years,
            approved=self._deaths.people,
            confirmed=self._deaths.events,
            unproven=unproven,
        )

    def _raw(self, key: int, handle: str) -> Any:
        return self._db._get_raw_data(key, handle)

    def _known(self) -> NotLiving | None:
        if self._all is None and not self._asked_shared:
            self._asked_shared = True
            if self._shared is not None:
                self._all = self._shared.get()
        return self._all

    def _load(self) -> NotLiving:
        """Go through all people once."""
        if self._all is None:
            self._all = self.read_all()
            if self._shared is not None:
                self._shared.keep(self._all)
        return self._all

    def read_all(self) -> NotLiving:
        """Find everybody who does not count as living, and the events that are only theirs."""
        if not self._deaths.complete:
            return NotLiving(frozenset(), frozenset())
        # Only these parts of an event matter, so do not keep the rest.
        events = {
            handle: {
                key: data.get(key) for key in ("type", "date", "private", "change")
            }
            for handle, data in self._db._iter_raw_data(EVENT)
        }
        people, theirs, living = set(), set(), set()
        for handle, person in self._db._iter_raw_data(PERSON):
            subjects = primary_events(person)
            if self._living(person, events.get):
                living.update(subjects)
            else:
                people.add(handle)
                theirs.update(subjects)
        return NotLiving(frozenset(people), frozenset(theirs - living))

    # the reader's own people

    def _own_people(self) -> frozenset[str]:
        if self._own is None:
            if self._reader is not None and self._shared is not None:
                known = self._shared.own(self._reader)
                if known is not None:
                    self._own, self._own_events = known
                    return self._own
            own = (
                {self._reader.person, *self._relatives(self._reader)}
                if self._reader
                else ()
            )
            events: set[str] = set()
            for handle in own:
                if (person := self._raw(PERSON, handle)) is not None:
                    events.update(primary_events(person))
            self._own, self._own_events = frozenset(own), frozenset(events)
            if self._reader is not None and self._shared is not None:
                self._shared.keep_own(self._reader, (self._own, self._own_events))
        return self._own

    def _relatives(self, reader: BirthDateReader) -> Iterable[str]:
        """The reader's children, and the spouse if the site says so, by links that count."""
        person = self._raw(PERSON, reader.person)
        if person is None:
            return
        # A merge gives a blocked record another handle. Then nobody can tell which link
        # it was, so more is blocked rather than less.
        merged = set()
        for family_handle in reader.families:
            if self._raw(FAMILY, family_handle) is None:
                return
        for family_handle, child in reader.children:
            family = self._raw(FAMILY, family_handle)
            if family is None:
                return
            if child not in {
                ref.get("ref") for ref in family.get("child_ref_list") or ()
            }:
                merged.add(family_handle)
        for family_handle, _ in reader.parents:
            if self._raw(FAMILY, family_handle) is None:
                return
        newcomers = reader.parents | reader.unproven_parents
        for family_handle in person.get("family_list") or ():
            if (
                family_handle in reader.families
                or family_handle in reader.unproven_families
                or family_handle in merged
            ):
                continue
            family = self._raw(FAMILY, family_handle)
            if family is None or reader.person not in (
                family.get("father_handle"),
                family.get("mother_handle"),
            ):
                continue
            new = {parent for handle, parent in newcomers if handle == family_handle}
            if reader.person in new or not new <= {
                family.get("father_handle"),
                family.get("mother_handle"),
            }:
                # Either the reader is the one without proof, or somebody merged or
                # replaced that parent, and nobody can tell who it is now.
                continue
            if not self._settled(reader, family_handle, family):
                continue
            mother = family.get("mother_handle") == reader.person
            spouse = family.get("father_handle" if mother else "mother_handle")
            if (
                spouse in reader.confirmed
                and spouse not in new
                and is_couple(family, lambda handle: self._raw(EVENT, handle))
                and self._only_spouse(reader.person) == spouse
                and self._only_spouse(spouse) == reader.person
            ):
                other = self._raw(PERSON, spouse)
                if other and family_handle in (other.get("family_list") or ()):
                    yield spouse
            for ref in family.get("child_ref_list") or ():
                handle = ref.get("ref") if isinstance(ref, dict) else None
                if not handle or not counts_as_parent(ref, mother=mother):
                    continue
                if (
                    family_handle,
                    handle,
                ) in reader.children | reader.unproven_children:
                    continue
                if any(
                    family_handle in families
                    or family_handle not in children[handle]
                    and all(self._raw(FAMILY, other) is None for other in families)
                    for families, children in reader.memberships
                    if handle in children
                ):
                    continue
                child = self._raw(PERSON, handle)
                # all three records have to agree about the link
                if child and family_handle in (child.get("parent_family_list") or ()):
                    yield handle

    def _only_spouse(self, handle: str) -> str | None:
        person = self._raw(PERSON, handle) or {}
        return only_spouse(
            handle,
            [self._raw(FAMILY, family) for family in person.get("family_list") or ()],
            lambda event: self._raw(EVENT, event),
            lambda other: self._not_living(self._raw(PERSON, other)),
        )

    def _settled(
        self, reader: BirthDateReader, family_handle: str, family: dict[str, Any]
    ) -> bool:
        """Whether the list of unaccepted links covers all that happened to this family.

        A change after the list was made may be a link that the reader has just added. A
        change that the account wrote to the tree itself is not in the list at all.
        """
        undodb = getattr(self._db, "undodb", None)
        if undodb is None or _changed_since(family, reader.as_of):
            return False
        try:
            if undodb.get_object_changes_state(
                "Family", family_handle, user_ids=[reader.user_id]
            )[1]:
                return False
            if reader.current:
                return True
            latest, _ = undodb.get_object_changes_state("Family", family_handle)
        except Exception:  # pylint: disable=broad-except
            # no history, so nobody can say who added the link
            return False
        return latest is None or latest / 1e9 < reader.as_of
