"""Month and year instead of the day for the birth dates of living people.

Pure functions on Gramps' raw data (JSON objects), without a database, a request or a
Gramps import. The companion of the family site has the same functions, and
`tests/birth_dates.json` holds the cases that both must pass. Change both together.

Every doubt shortens: a person counts as living until a recorded death or an old enough
birth year says otherwise.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping
from types import MappingProxyType
from typing import Any

RawDict = dict[str, Any]

# Gramps' numbers
BIRTH, DEATH, BAPTISM, BLESSING, CHRISTENING, STILLBIRTH = 12, 13, 15, 18, 22, 45
PRIMARY_ROLE = 1
DIVORCE, DIVORCE_FILING, ANNULMENT = 7, 8, 9
# A child's tie to a parent: by birth, by adoption
PARENT_TYPES, PARENT_WORDS = frozenset({1, 2}), frozenset(
    {"birth", "adopted", "adoptive"}
)
# A family's kind: married, civil union
COUPLE_TYPES, COUPLE_WORDS = frozenset({0, 2}), frozenset({"married", "civil union"})
RANGE, SPAN, TEXT_ONLY = 4, 5, 6
AGE_ATTRIBUTES = {10: "Age", 11: "Father's Age", 12: "Mother's Age"}

# Gramps shows a baptism as the birth date of somebody without a birth event. A baby's
# blessing comes as close to the birth.
BIRTH_TYPES = frozenset({BIRTH, BAPTISM, BLESSING, CHRISTENING, STILLBIRTH})
# A custom type counts if its name contains one of these. The site's setting adds more.
BIRTH_WORDS = (
    "birth",
    "born",
    "baptis",
    "baptiz",
    "christen",
    "naming",
    "brit mila",
    "circumcis",
)
# One more year than the rule says, because the server and a birthday can disagree on the date.
NEW_YEAR_SLACK = 1
NO_EVENTS: Mapping[str, int | None] = MappingProxyType({})


def _type_number(value: Any) -> int | None:
    number = value.get("value") if isinstance(value, dict) else value
    return number if type(number) is int else None


def is_birth_type(event_type: Any, extra: tuple[str, ...] = ()) -> bool:
    """Whether an event of this type says when somebody was born, or nearly so."""
    number = _type_number(event_type)
    if number in BIRTH_TYPES:
        return True
    if number is not None and number != 0:
        return False
    name = event_type.get("string") if isinstance(event_type, dict) else event_type
    if not isinstance(name, str):
        # no type that anybody can read
        return True
    name = name.casefold()
    if "bris" in re.findall(r"\w+", name):
        return True
    return any(word.casefold() in name for word in (*BIRTH_WORDS, *extra) if word)


def has_day(date: Any) -> bool:
    """Whether a date can tell more than the month: a day, or words that somebody typed."""
    if not isinstance(date, dict):
        return bool(date)
    if date.get("text"):
        return True
    values = date.get("dateval")
    if not isinstance(values, (list, tuple)):
        return bool(values)
    if len(values) == 4:
        # by far the most common
        return bool(values[0])
    return any(values[start] for start in range(0, len(values), 4))


def shorten(date: Any) -> Any:
    """Return the date with month and year only. The result shares nothing with the original.

    `sortval` is 0 in the result, because the stored one is a day number. A caller who sorts
    has to work it out again from the shortened parts.
    """
    if not isinstance(date, dict):
        return None
    result = {key: value for key, value in date.items() if key != "_object"}
    values = date.get("dateval")
    modifier = date.get("modifier", 0)
    text = date.get("text")
    result.update(text="", sortval=0)
    if modifier == TEXT_ONLY or not isinstance(values, (list, tuple)):
        years = set(
            re.findall(r"(?<!\d)\d{4}(?!\d)", text if isinstance(text, str) else "")
        )
        year = int(years.pop()) if len(years) == 1 else 0
        result.update(modifier=0, calendar=0, newyear=0, dateval=[0, 0, year, False])
        return result
    if len(values) not in (4, 8):
        result.update(modifier=0, dateval=[0, 0, 0, False])
        return result
    short = [0 if place % 4 == 0 else value for place, value in enumerate(values)]
    if len(short) == 8 and short[:4] == short[4:]:
        # both ends in one month: "between May 1990 and May 1990" says nothing more
        short = short[:4]
        if modifier in (RANGE, SPAN):
            modifier = 0
    result.update(modifier=modifier, dateval=short)
    return result


def is_less_exact(stored: Any, new: Any) -> bool:
    """Whether a stored day would give way to a date without one, in whatever month."""
    if (
        not isinstance(stored, dict)
        or not has_day(stored)
        or says_the_same(stored, new)
    ):
        return False
    values = new.get("dateval") if isinstance(new, dict) else None
    if not isinstance(values, (list, tuple)) or not any(values[::4]):
        # words can say more than numbers
        return not (isinstance(new, dict) and new.get("modifier") == TEXT_ONLY)
    old = stored.get("dateval") or ()
    return sum(map(bool, values[::4])) < sum(map(bool, old[::4])) and len(
        values
    ) >= len(old)


def says_the_same(first: Any, second: Any) -> bool:
    """Whether two dates read the same, whatever Gramps stored beside them."""

    def parts(date: Any) -> tuple[Any, ...]:
        date = date if isinstance(date, dict) else {}
        values = [int(value or 0) for value in date.get("dateval") or ()]
        return (
            values or [0, 0, 0, 0],
            date.get("modifier") or 0,
            date.get("quality") or 0,
            date.get("calendar") or 0,
            date.get("newyear") or 0,
            date.get("text") or "",
        )

    try:
        return parts(first) == parts(second)
    except (TypeError, ValueError):
        return False


def loses_the_day(stored: Any, new: Any) -> bool:
    """Whether saving `new` would replace a full date with exactly its shortened form."""
    if not isinstance(stored, dict) or not has_day(stored):
        return False
    short = shorten(stored)
    return not says_the_same(stored, new) and says_the_same(short, new)


def sets_the_day(stored: Any, new: Any) -> bool:
    """Whether saving `new` puts a day there that did not stand there before.

    Words and numbers can name the same day, so a change from one to the other sets none.
    """
    if not isinstance(new, dict) or not has_day(new):
        return False
    if not has_day(stored):
        return True
    dates = (stored, new)
    if any(not isinstance(d, dict) or d.get("modifier") == TEXT_ONLY for d in dates):
        return False
    before, after = ({day for day in d.get("dateval", [])[::4] if day} for d in dates)
    return bool(before) and bool(after) and before.isdisjoint(after)


def typed_day_stands(
    event: RawDict | None,
    subjects: list[str],
    person: str,
    changes: Collection[str],
    history: Iterable[tuple[RawDict | None, RawDict | None, Any]],
    describe: Callable[[Any], str | None],
    extra: tuple[str, ...] = (),
) -> bool:
    """Whether somebody typed the day of a birth, and nobody else touched the date since.

    `history` holds the changes of this event, the newest first: the record before, the
    record after, and the transaction, which `describe` turns into its description.
    `changes` are the descriptions of the changes that this somebody made. The birth has
    to belong to this one `person` and nobody else.

    The last change of the date must be theirs and must have put a day there that did not
    stand there before. If they changed their own date again and kept the day, their
    change before that one decides. A day that somebody else wrote never counts.
    """
    if not event or not changes or subjects != [person]:
        return False
    if not is_birth_type(event.get("type"), extra) or not has_day(event.get("date")):
        return False
    date = event.get("date")
    for old, new, transaction in history:
        old, new = old or {}, new or {}
        same_kind = is_birth_type(old.get("type"), extra) == is_birth_type(
            new.get("type"), extra
        )
        if same_kind and says_the_same(old.get("date"), new.get("date")):
            continue
        description = describe(transaction) if transaction is not None else None
        if (
            not description
            or description not in changes
            or not says_the_same(new.get("date"), date)
        ):
            return False
        if sets_the_day(old.get("date"), new.get("date")):
            return True
        date = old.get("date")
    return False


def shorten_age(value: Any) -> str:
    """Cut a recorded age such as "34 years, 2 months" to whole years."""
    text = value if isinstance(value, str) else str(value or "")
    if re.fullmatch(r"\s*\d{1,3}\s*", text):
        return text
    if re.search(r"\d{4}", text):
        # a date, not an age
        return ""
    years = re.search(
        r"(?<!\d)(\d{1,3})\s*(?:y|yrs?|years?|j|jahre?|a|ans?)(?![a-z])",
        text,
        re.IGNORECASE,
    )
    return years.group(1) if years else ""


def primary_events(person: RawDict) -> list[str]:
    """Handles of the events whose subject this person is."""
    found = []
    for ref in person.get("event_ref_list") or []:
        if isinstance(ref, dict) and ref.get("ref"):
            if _type_number(ref.get("role")) == PRIMARY_ROLE:
                found.append(ref["ref"])
    return found


def _designated(person: RawDict, key: str) -> str | None:
    index, refs = person.get(key, -1), person.get("event_ref_list") or []
    if type(index) is not int or not 0 <= index < len(refs):
        return None
    handle = refs[index].get("ref") if isinstance(refs[index], dict) else None
    return handle if isinstance(handle, str) and handle else None


def firm_birth_year(date: Any) -> int | None:
    """The year of a plain Gregorian date, or the last year of a range."""
    if not isinstance(date, dict) or date.get("calendar", 0) != 0:
        return None
    values, modifier = date.get("dateval"), date.get("modifier", 0)
    if not isinstance(values, (list, tuple)):
        return None
    if modifier == 0 and len(values) == 4:
        year = values[2]
        return year if type(year) is int and year > 0 else None
    if modifier in (RANGE, SPAN) and len(values) == 8:
        first, last = values[2], values[6]
        if type(first) is int and type(last) is int and 0 < first <= last:
            return last
    return None


def counts_as_parent(child_ref: Any, *, mother: bool) -> bool:
    """Whether a family's link makes this mother or father a parent, by birth or adoption.

    A step-parent, a foster parent and a link that says nothing do not count.
    """
    kind = (
        child_ref.get("mrel" if mother else "frel")
        if isinstance(child_ref, dict)
        else None
    )
    number = _type_number(kind)
    if number is not None:
        return number in PARENT_TYPES
    label = kind.get("string") if isinstance(kind, dict) else kind
    return isinstance(label, str) and label.strip().casefold() in PARENT_WORDS


def _is_marriage(family: RawDict) -> bool:
    kind = family.get("type")
    number = _type_number(kind)
    label = kind.get("string") if isinstance(kind, dict) else kind
    return number in COUPLE_TYPES or (
        number is None
        and isinstance(label, str)
        and label.strip().casefold() in COUPLE_WORDS
    )


def is_couple(family: RawDict, read_event: Callable[[str], RawDict | None]) -> bool:
    """Whether a family stands for two people who are married now, as far as it says."""
    if not _is_marriage(family):
        return False
    return _shows_no_end(family, read_event) is True


def _shows_no_end(
    family: RawDict, read_event: Callable[[str], RawDict | None]
) -> bool | None:
    """Whether no event ends the marriage. None if an event can't be read."""
    unknown = False
    for ref in family.get("event_ref_list") or ():
        event = (
            read_event(ref["ref"]) if isinstance(ref, dict) and ref.get("ref") else None
        )
        if event is None:
            unknown = True
            continue
        ended = event.get("type")
        words = ended.get("string") if isinstance(ended, dict) else ended
        if _type_number(ended) in (DIVORCE, DIVORCE_FILING, ANNULMENT) or (
            isinstance(words, str)
            and re.search(r"divorc|annul|separat", words, re.IGNORECASE)
        ):
            return False
    return None if unknown else True


def only_spouse(
    person_handle: str,
    families: Iterable[RawDict | None],
    read_event: Callable[[str], RawDict | None],
    is_dead: Callable[[str], bool],
) -> str | None:
    """Return the one husband or wife of a person, or None if there is not exactly one.

    `families` are all families in which the person is a parent. A marriage ends with a
    divorce, an annulment, a separation or the other's death. With two that have no
    recorded end, nobody can tell which one is over, so neither counts.
    """
    found: set[str] = set()
    for number, family in enumerate(families):
        if family is None:
            return None
        if not _is_marriage(family) or _shows_no_end(family, read_event) is False:
            continue
        pair = [family.get("father_handle"), family.get("mother_handle")]
        others = [handle for handle in pair if handle and handle != person_handle]
        if len(others) != 1:
            # somebody whom the tree does not name
            found.add(f"\0{number}")
        elif not is_dead(others[0]):
            found.add(others[0])
    if len(found) != 1:
        return None
    spouse = found.pop()
    return None if spouse.startswith("\0") else spouse


def merged_without_proof(
    groups: Iterable[Any],
    family: str,
    parent: str,
    child: str | None,
    read_family: Callable[[str], RawDict | None],
    exists: Callable[[str], bool],
) -> bool:
    """Whether a link in this family may be an unproven one that somebody's merge moved there.

    A group is one change without proof: the families that it named, each with the children
    who came into it, then the children and the parents whom it made, each with the
    families that they had before. Two attempts at one change can name two families, and
    only one of them came to be.

    If none of the families is left, the links live on in another one. So these people
    count only in the families from before. If the family is there and one of its new
    children is no longer anybody, that child was merged into another person, and nobody
    can tell who it is now.
    """
    for named, children, parents in groups:
        here = any(handle == family for handle, _ in named)
        if not here and child not in children and parent not in parents:
            continue
        standing = [
            (handle, kids, record)
            for handle, kids in named
            if (record := read_family(handle)) is not None
        ]
        if standing:
            missing = [
                [kid for kid in kids if kid not in children_of(record)]
                for _, kids, record in standing
            ]
            if here and all(missing) and not all(map(exists, sum(missing, []))):
                return True
        elif (child in children and family not in children[child]) or (
            parent in parents and family not in parents[parent]
        ):
            return True
    return False


def lost_after_merge(
    groups: Iterable[Any],
    reader: str,
    read_family: Callable[[str], RawDict | None],
    exists: Callable[[str], bool],
) -> bool:
    """Whether nobody can tell what became of a reader's own changes without proof.

    The family is gone, and so is one of the people in it. That person may be anybody now.
    A change that only gave the reader parents of their own can't make them a parent.
    """
    return any(
        all(read_family(handle) is None for handle, _ in named)
        and not all(map(exists, [*children, *(() if reader in children else parents)]))
        for named, children, parents in groups
    )


def children_of(family: RawDict) -> set[Any]:
    """The handles of a family's children."""
    return {
        ref.get("ref")
        for ref in family.get("child_ref_list") or ()
        if isinstance(ref, dict)
    }


def is_living(
    person: RawDict,
    read_event: Callable[[str], RawDict | None],
    year: int,
    living_years: int | None,
    *,
    approved: Collection[str] = (),
    confirmed: Collection[str] = (),
    unproven: Mapping[str, int | None] = NO_EVENTS,
) -> bool:
    """Whether the person has to be treated as living in this year.

    A recorded death ends it, and so does a birth more than `living_years` ago. Without
    that number only a death does. A burial alone does not.

    A death that is still private may be the word of one relative alone, so it does not
    count. It does if somebody else has confirmed that event (`confirmed`, handles of
    events), or if the owner's list names the person (`approved`, Gramps IDs).

    `unproven` holds events that somebody entered or changed whom nobody vouches for. Such
    a death does not count, though everybody may read it. Such a birth counts with the year
    given there, the last one that did not come from them, or as unknown without one.
    """
    primary = primary_events(person)
    events = {handle: read_event(handle) for handle in primary}
    died = _designated(person, "death_ref_index")
    if died and died not in events:
        events[died] = read_event(died)
    on_list = bool(person.get("gramps_id")) and person["gramps_id"] in approved
    if any(
        event
        and _type_number(event.get("type")) == DEATH
        and (
            on_list
            or handle not in unproven
            and (event.get("private") is False or handle in confirmed)
        )
        for handle, event in events.items()
    ):
        return False
    born = _designated(person, "birth_ref_index")
    if living_years is None or born is None or born not in events:
        return True
    if _type_number((events[born] or {}).get("type")) != BIRTH:
        # A census or a baptism in the place of the birth tells no birth.
        return True
    latest = 0
    for handle, event in events.items():
        if event is None:
            return True
        if handle != born and _type_number(event.get("type")) != BIRTH:
            continue
        known = firm_birth_year(event.get("date"))
        if known is None:
            return True
        if handle in unproven:
            before = unproven[handle]
            if before is None:
                return True
            known = max(known, before)
        latest = max(latest, known)
    return latest >= year - living_years - NEW_YEAR_SLACK
