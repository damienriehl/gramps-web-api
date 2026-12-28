"""Who gets living people's full birth dates, and who gets month and year.

This module turns the settings, the reader's permissions and the companion's list of
confirmed relatives into an `AccessPolicy`. `access.birth_date_gate` applies it.

Settings (with the prefix GRAMPSWEB_ in the environment):

- `LIVING_BIRTH_DATES`: only the exact word `full` switches the shortening off.
- `LIVING_YEARS`: how long somebody without a recorded death counts as living. If it is
  missing or no whole number, only a recorded death ends the shortening.
- `LIVING_BIRTH_TYPES`: names of further event types that count as a birth, separated
  by commas.
- `BIRTH_READERS_PATH`: the file in which the companion names the accounts whose
  identity somebody confirmed. Without a fresh file nobody counts as confirmed.
"""

from __future__ import annotations

import json
import math
import os
import time
from collections.abc import Collection
from typing import Any

from flask import current_app, g, request
from flask_jwt_extended import get_jwt, get_jwt_identity

from ..auth import get_person_link, get_token_user
from ..auth.const import PERM_EDIT_OBJ, PERM_VIEW_PRIVATE, PERMISSIONS
from ..single_tree import get_single_tree_id
from .access import AccessPolicy
from .access.birth_date_gate import (
    BirthDateReader,
    KnownDeaths,
    NotLiving,
    OwnPeople,
    TypedBirths,
    current_year,
)

READERS_MAX_AGE = 300  # seconds
READERS_VERSION = 2
# keys of people and families whose values never depend on a birth date
DATELESS_KEYS = frozenset(
    {
        "handle",
        "gramps_id",
        "family_list",
        "parent_family_list",
        "media_list",
        "death_ref_index",
        "father_handle",
        "mother_handle",
        "child_ref_list",
    }
)

# (path, state of the file) -> its content, for the latest file only
_readers_memo: dict[tuple[Any, ...], dict[str, Any]] = {}
# cache key -> list, for the latest state of one tree
_not_living_memo: dict[str, NotLiving] = {}
# (cache key, reader) -> the reader's own people
_own_memo: dict[tuple[str, str], OwnPeople] = {}
OWN_MEMO_SIZE = 200


def shortening_is_on() -> bool:
    """Whether this site shortens living people's birth dates."""
    return current_app.config.get("LIVING_BIRTH_DATES") != "full"


def living_years() -> int | None:
    """Return the number of the living rule, or None if it can't be read."""
    value = current_app.config.get("LIVING_YEARS")
    if isinstance(value, bool):
        return None
    try:
        years = int(str(value).strip())
    except ValueError:
        return None
    return years if years > 0 else None


def birth_types() -> tuple[str, ...]:
    """Return the names of further event types that count as a birth."""
    value = current_app.config.get("LIVING_BIRTH_TYPES") or ""
    names = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return tuple(sorted(name for item in names if (name := str(item).strip())))


# policies


def make_policy(
    permissions: Collection[str],
    tree: str,
    reader: BirthDateReader | None = None,
    typed: TypedBirths | None = None,
) -> AccessPolicy:
    """Return the policy for a user with these permissions."""
    view_private = PERM_VIEW_PRIVATE in permissions
    if not shortening_is_on() or PERM_EDIT_OBJ in permissions:
        return AccessPolicy(
            view_private=view_private,
            referenced_only=not view_private,
            full_birth_dates=True,
        )
    return AccessPolicy(
        view_private=view_private,
        referenced_only=not view_private,
        full_birth_dates=False,
        living_years=living_years(),
        birth_types=birth_types(),
        deaths=known_deaths(tree),
        # an unconfirmed visitor is nobody's parent
        reader=reader if view_private else None,
        typed=typed if view_private else None,
    )


def request_policy(tree: str) -> AccessPolicy:
    """Return the policy for the user of this request, worked out once."""
    if "access_policy" not in g:
        permissions = get_jwt().get("permissions", [])
        reader = typed = None
        if (
            shortening_is_on()
            and PERM_VIEW_PRIVATE in permissions
            and PERM_EDIT_OBJ not in permissions
        ):
            reader = find_reader(tree, get_jwt_identity())
            typed = find_typed(tree, get_jwt_identity())
        g.access_policy = make_policy(permissions, tree, reader, typed)
    return g.access_policy


def request_cache_part(tree: str) -> str:
    """Return what this request's cache key needs to know about its reader.

    The site asks for all people and families on its Home page, by the few keys that
    draw the family's graph. Confirmed relatives share those answers with the others.
    """
    keys = set(request.args.get("keys", "").split(","))
    dateless = (
        request.path in ("/api/people/", "/api/families/")
        and set(request.args) <= {"keys", "jwt"}
        and keys <= DATELESS_KEYS
    )
    return request_policy(tree).cache_key(with_reader=not dateless)


def user_policy(tree: str, user_id: str, view_private: bool) -> AccessPolicy:
    """Return the policy for work that a user started, such as a report or a chat.

    A queued job runs later and elsewhere, so the role is read again. `view_private`
    is what the request was allowed to see, and this never adds to it.
    """
    if not shortening_is_on():
        return AccessPolicy(
            view_private=view_private,
            referenced_only=not view_private,
            full_birth_dates=True,
        )
    try:
        role = get_token_user(user_id).role
    except ValueError:
        role = None
    permissions = set(PERMISSIONS.get(role, ()))
    if not view_private:
        # as before for a visitor, whatever became of the account since
        permissions = set()
    elif PERM_VIEW_PRIVATE not in permissions:
        permissions = {PERM_VIEW_PRIVATE}
    reader = typed = None
    if (
        view_private
        and role is not None
        and role >= 0
        and PERM_EDIT_OBJ not in permissions
    ):
        reader = find_reader(tree, user_id)
        typed = find_typed(tree, user_id)
    return make_policy(permissions, tree, reader, typed)


def feed_policy(permissions: Collection[str], tree: str) -> AccessPolicy:
    """Return the policy for a calendar that a program fetches again and again.

    It knows nobody's own people: a calendar must not change its entries because the
    list of confirmed relatives is a minute old.
    """
    return make_policy(permissions, tree)


# confirmed relatives


def _plain_id(user_id: Any) -> str:
    return str(user_id).replace("-", "").lower()


def _read_readers() -> dict[str, Any] | None:
    """Return the companion's list, or None if it is missing, old or unreadable."""
    path = current_app.config.get("BIRTH_READERS_PATH")
    if not path:
        return None
    try:
        stat = os.stat(path)
        key = (str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size)
        document = _readers_memo.get(key)
        if document is None:
            with open(path, encoding="utf-8") as file:
                document = json.load(file)
            if (
                not isinstance(document, dict)
                or document.get("version") != READERS_VERSION
                or not isinstance(document.get("readers"), dict)
            ):
                return None
            document["readers"] = {
                _plain_id(user_id): entry
                for user_id, entry in document["readers"].items()
            }
            _readers_memo.clear()
            _readers_memo[key] = document
        written = document.get("written_at")
        if isinstance(written, bool) or not isinstance(written, (int, float)):
            return None
    except (OSError, ValueError):
        return None
    age = time.time() - written
    if not math.isfinite(age) or not -60 <= age <= READERS_MAX_AGE:
        return None
    return document


def _names(values: Any) -> frozenset[str]:
    if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
        raise TypeError
    return frozenset(values)


def _pairs(children: Any) -> frozenset[tuple[str, str]]:
    if not isinstance(children, dict):
        raise TypeError
    return frozenset(
        (family, child) for family, names in children.items() for child in _names(names)
    )


def _groups(memberships: Any) -> tuple[Any, ...]:
    """Check the unproven changes that `merged_without_proof` reads."""
    if not isinstance(memberships, list):
        raise TypeError
    for named, *people in memberships:
        for family, children in named:
            if not isinstance(family, str) or not isinstance(children, list):
                raise TypeError
        if len(people) != 2 or not all(isinstance(group, dict) for group in people):
            raise TypeError
        for group in people:
            for before in group.values():
                _names(before)
    return tuple(memberships)


def known_deaths(tree: str) -> KnownDeaths:
    """Return which deaths and births count.

    Without a fresh and complete list, nobody can tell which of them somebody entered whom
    nobody vouches for. So then none does. A site without a companion has no such entries.
    """
    if not current_app.config.get("BIRTH_READERS_PATH"):
        return KnownDeaths()
    document = _read_readers()
    try:
        if document is None:
            raise TypeError
        found, unproven = document["deaths"], document["unproven"]["events"]
        if not isinstance(unproven, dict) or not all(
            year is None or type(year) is int for year in unproven.values()
        ):
            raise TypeError
        as_of, current = _state(tree, document)
        return KnownDeaths(
            _names(found["events"]),
            _names(found["people"]),
            unproven,
            as_of=as_of,
            current=current,
        )
    except (TypeError, KeyError):
        return KnownDeaths(complete=False)


def _state(tree: str, document: dict[str, Any]) -> tuple[float, bool]:
    """Return when the list was true, and whether the tree is still the same."""
    # A clock that runs ahead must not vouch for the future. Records tell the second of
    # their last change, so only a change in an earlier second is surely on the list.
    as_of = float(int(min(float(document["written_at"]), time.time())))
    changed = _last_change(tree)
    return as_of, changed is not None and changed < as_of


def spouses_see_days() -> bool:
    """Whether the companion's list opens a confirmed person's day to the spouse."""
    document = _read_readers()
    return document is not None and document.get("spouses") is True


def _confirmed_people(document: dict[str, Any]) -> frozenset[str]:
    """Name the people whom somebody confirmed, if that opens a day to their spouses."""
    if document.get("spouses") is not True:
        return frozenset()
    return frozenset(
        person
        for entry in document["readers"].values()
        if isinstance(entry, dict)
        and isinstance(person := entry.get("person"), str)
        and person
    )


def find_reader(tree: str, user_id: str | None) -> BirthDateReader | None:
    """Return the account as a confirmed relative, if somebody confirmed who it is."""
    if not user_id:
        return None
    document = _read_readers()
    if document is None:
        return None
    entry = document["readers"].get(_plain_id(user_id))
    if not isinstance(entry, dict):
        return None
    user_tree, person = get_person_link(user_id)
    if not person or (user_tree or get_single_tree_id()) != tree:
        return None
    if entry.get("person") != person:
        # the account says that it is somebody else by now
        return None
    try:
        unproven = document["unproven"]
        as_of, current = _state(tree, document)
        return BirthDateReader(
            user_id=str(user_id),
            person=person,
            families=_names(entry["families"]),
            children=_pairs(entry["children"]),
            parents=_pairs(entry["parents"]),
            unproven_families=_names(unproven["families"]),
            unproven_children=_pairs(unproven["children"]),
            unproven_parents=_pairs(unproven["parents"]),
            memberships=_groups(unproven["memberships"]),
            own_memberships=_groups(entry["memberships"]),
            as_of=as_of,
            current=current,
            confirmed=_confirmed_people(document),
        )
    except (TypeError, KeyError, ValueError, AttributeError):
        # a list from an older companion does not say which links count
        return None


def find_typed(tree: str, user_id: str | None) -> TypedBirths | None:
    """Return the births whose day this account typed, by the companion's list."""
    document = _read_readers() if user_id else None
    if document is None:
        return None
    try:
        births = {
            # most changes that people make themselves have no name in the history
            event: (birth["person"], _names(birth["changes"]) - {""})
            for user, found in document["typed"].items()
            if _plain_id(user) == _plain_id(user_id)
            for event, birth in found.items()
            if isinstance(birth["person"], str)
        }
    except (TypeError, KeyError, AttributeError):
        return None
    if not births or (get_person_link(user_id)[0] or get_single_tree_id()) != tree:
        return None
    return TypedBirths(births)


def _last_change(tree: str) -> int | float | None:
    # imported here, since .cache imports .util, which imports this module
    from .cache import (  # pylint: disable=import-outside-toplevel
        get_db_last_change_timestamp,
    )

    return get_db_last_change_timestamp(tree)


# the list of people who don't count as living


def _own_key(reader: BirthDateReader) -> str:
    # As long as the tree is newer than the companion's list, each list counts anew.
    return reader.cache_key() + ("" if reader.current else f":{reader.as_of}")


class StoredNotLiving:
    """Keeps the list for one state of a tree, in this process and in the request cache.

    It holds handles only, and is the same for all readers.
    """

    def __init__(self, tree: str, policy: AccessPolicy) -> None:
        """Remember which state of the tree is about to be read."""
        self._tree = tree
        self._rule = (
            f"{policy.living_years}:{current_year()}:{policy.birth_types}"
            f":{policy.deaths.cache_key()}"
        )
        self._changed = _last_change(tree)

    def _key(self) -> str:
        return f"not-living-3:{self._tree}:{self._changed}:{self._rule}"

    def get(self) -> NotLiving | None:
        """Return the list, if this state of the tree has one."""
        from .cache import request_cache  # pylint: disable=import-outside-toplevel

        if self._changed is None:
            return None
        key = self._key()
        found = _not_living_memo.get(key)
        if found is None:
            found = request_cache.get(key)
            if isinstance(found, NotLiving):
                self._remember(key, found)
            else:
                return None
        return found

    def keep(self, found: NotLiving) -> None:
        """Keep the list, unless somebody changed the tree in the meantime."""
        from .cache import request_cache  # pylint: disable=import-outside-toplevel

        if self._changed is None or _last_change(self._tree) != self._changed:
            return
        self._remember(self._key(), found)
        request_cache.set(self._key(), found)

    def own(self, reader: BirthDateReader) -> OwnPeople | None:
        """Return the reader's own people, if this process has just read them."""
        if self._changed is None:
            return None
        return _own_memo.get((self._key(), _own_key(reader)))

    def keep_own(self, reader: BirthDateReader, own: OwnPeople) -> None:
        """Remember the reader's own people for this state of the tree and the list."""
        if self._changed is None or _last_change(self._tree) != self._changed:
            return
        if len(_own_memo) >= OWN_MEMO_SIZE:
            _own_memo.clear()
        _own_memo[self._key(), _own_key(reader)] = own

    @staticmethod
    def _remember(key: str, found: NotLiving) -> None:
        _not_living_memo.clear()
        _not_living_memo[key] = found
