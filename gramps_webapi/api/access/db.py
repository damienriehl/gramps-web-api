#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      David Straub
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

"""A read-only database that only returns what an access policy allows.

`RestrictedDb` is not a Gramps proxy: it has no `db` attribute, so Gramps
code that unwraps proxies (e.g. `probably_alive`) can't reach the base
database through it. It implements only the methods Gramps Web API needs;
all other `DbReadBase` methods raise `NotImplementedError`.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from functools import partial
from typing import (
    TYPE_CHECKING,
    Callable,
    ContextManager,
    Generator,
    Iterable,
    Iterator,
    NoReturn,
    Optional,
    Sequence,
    Union,
)

from gramps.gen.db import DbReadBase
from gramps.gen.db.bookmarks import DbBookmarks
from gramps.gen.db.dbconst import CLASS_TO_KEY_MAP, KEY_TO_CLASS_MAP, KEY_TO_NAME_MAP
from gramps.gen.db.generic import Cursor
from gramps.gen.errors import HandleError
from gramps.gen.lib import Researcher, Tag
from gramps.gen.lib.primaryobj import PrimaryObject
from gramps.gen.utils.grampslocale import GrampsLocale
from gramps.gen.lib.json_utils import (
    DataDict,
    data_to_object,
    remove_object,
    string_to_data,
)

from ...future_gramps.raw_data_many import RAW_DATA_BATCH_SIZE
from ..resources.db_backend import (
    has_secondary_columns,
    sql_count,
    sql_sorted_handles,
)
from .birth_date_gate import BirthDateGate, SharedList
from .policy import AccessPolicy
from .sanitize import (
    LINK_PREFIX,
    JsonValue,
    RawData,
    as_handle,
    as_list,
    as_object,
    note_links,
    sanitize,
)

if TYPE_CHECKING:
    from ..search.text import ObjectRows

# primary object classes with privacy, by class name
CLASS_NAMES = [
    "Person",
    "Family",
    "Event",
    "Place",
    "Source",
    "Citation",
    "Media",
    "Repository",
    "Note",
]
# table names, also used in method names (`get_person_from_handle`, ...)
TABLES = {name: KEY_TO_NAME_MAP[CLASS_TO_KEY_MAP[name]] for name in CLASS_NAMES}
# `iter_people`, `iter_families`, ...
ITER_NAMES = {
    "Person": "people",
    "Family": "families",
    "Event": "events",
    "Place": "places",
    "Source": "sources",
    "Citation": "citations",
    "Media": "media",
    "Repository": "repositories",
    "Note": "notes",
}


# (handle, extra column) of an object that is visible on its own
Row = tuple[str, Optional[str]]
# Columns needed besides the handle to decide whether an object is visible.
EXTRA_COLUMNS = {
    "Citation": "source_handle",
    # only the data of notes that may contain links
    "Note": "CASE WHEN json_data LIKE ? THEN json_data END",
}
# Lookups of single handles in a table, after which all visible handles of the
# table are read at once. Handles looked up in batches don't count.
SINGLE_LOOKUPS = 200

# Classes whose records can hold a birth date or an exact age
BIRTH_DATE_CLASSES = ("Person", "Family", "Event")

CUSTOM_TYPE_METHODS = [
    "get_child_reference_types",
    "get_event_attribute_types",
    "get_event_roles",
    "get_event_types",
    "get_family_attribute_types",
    "get_family_event_types",
    "get_family_relation_types",
    "get_media_attribute_types",
    "get_name_types",
    "get_note_types",
    "get_origin_types",
    "get_person_attribute_types",
    "get_person_event_types",
    "get_place_types",
    "get_repository_types",
    "get_source_attribute_types",
    "get_source_media_types",
    "get_url_types",
]


class RestrictedDb(DbReadBase):
    """Read-only access to a tree, restricted by an access policy."""

    def __init__(
        self,
        db: DbReadBase,
        policy: AccessPolicy,
        not_living: Optional[SharedList] = None,
    ) -> None:
        """Wrap the base database `db`.

        `not_living` keeps the list of people who don't count as living, for
        a policy with shortened birth dates.
        """
        super().__init__()
        # name-mangled, so that code looking for `db` or `basedb` finds
        # nothing to unwrap
        self.__db = db
        self.__policy = policy
        self.record_version_hash: Callable[[PrimaryObject], str] | None = None
        self.__version_sources: dict[int, tuple[PrimaryObject, RawData]] = {}
        self.__not_living = not_living
        # shortens living people's birth dates, None if the policy shows them
        self.__birth_dates = (
            None
            if policy.full_birth_dates
            else BirthDateGate(
                db,
                living_years=policy.living_years,
                extra_types=policy.birth_types,
                deaths=policy.deaths,
                reader=policy.reader,
                typed=policy.typed,
                shared=not_living,
            )
        )
        # class name -> all visible handles
        self.__visible: dict[str, frozenset[str]] = {}
        # class name -> handle -> visible, for single and batch lookups
        self.__single: dict[str, dict[str, bool]] = {}
        # class name -> number of single lookups
        self.__lookups: dict[str, int] = {}
        # family handle -> handles of children with a public child reference,
        # read at once when iterating over all people
        self.__child_refs: Optional[dict[str, frozenset[str]]] = None
        # the same for single families, until a request needs many
        self.__single_child_refs: dict[str, frozenset[str]] = {}
        # number of single families read for their child references
        self.__child_ref_lookups = 0
        # (class name, handle) -> whether a visible record leads to the object,
        # for a policy that asks for that
        self.__referenced: dict[tuple[str, str], bool] = {}
        self.name_formats = db.name_formats
        # the tree's title, set by Gramps when opening it
        self.db_name = getattr(db, "db_name", "")
        for name in (
            "bookmarks",
            "family_bookmarks",
            "event_bookmarks",
            "place_bookmarks",
            "source_bookmarks",
            "citation_bookmarks",
            "repo_bookmarks",
            "media_bookmarks",
            "note_bookmarks",
        ):
            setattr(self, name, self.__restrict_bookmarks(getattr(db, name), name))
        for class_name in CLASS_NAMES:
            self.__add_methods(class_name)
        # Custom types are collected from all objects, private or not, as by
        # the private proxy before (see KNOWN_LEAKS in the privacy canary).
        # They tell what hidden objects contain, so a policy limited to
        # referenced objects gets none.
        for name in CUSTOM_TYPE_METHODS:
            setattr(self, name, list if policy.referenced_only else getattr(db, name))

    @property
    def policy(self) -> AccessPolicy:
        """The access policy applied by this database."""
        return self.__policy

    # visibility

    def is_visible(self, class_name: str, handle: Optional[str]) -> bool:
        """Whether the object with this handle exists and is visible."""
        if not self.__policy.referenced_only:
            return self.__visible_alone(class_name, handle)
        return self.__visible_alone(class_name, handle) and self.__is_referenced(
            class_name, handle or ""
        )

    def __visible_alone(self, class_name: str, handle: Optional[str]) -> bool:
        """Whether the object is visible, whatever refers to it."""
        if class_name == "Tag":
            # tags have no privacy
            return True
        if not handle:
            return False
        if self.__policy.sees_everything:
            return bool(self.__db.method("has_%s_handle", TABLES[class_name])(handle))
        visible = self.__visible.get(class_name)
        if visible is not None:
            return handle in visible
        # Look up single handles until a request needs many: reading all
        # visible handles of a large table costs more than a few lookups.
        cache = self.__single.setdefault(class_name, {})
        if handle in cache:
            return cache[handle]
        lookups = self.__lookups.get(class_name, 0)
        if lookups >= SINGLE_LOOKUPS:
            return handle in self.__handles_visible_alone(class_name)
        self.__lookups[class_name] = lookups + 1
        rows = self.__select_visible(
            class_name, EXTRA_COLUMNS.get(class_name), [handle]
        )
        cache[handle] = bool(rows) and self.__row_visible(class_name, rows[0])
        return cache[handle]

    def __check_visible_many(self, class_name: str, handles: Iterable[str]) -> None:
        """Look up whether many handles are visible, a batch per query.

        Afterwards, `is_visible` answers for them without a query.
        """
        if (
            class_name == "Tag"
            or class_name in self.__visible
            or self.__policy.sees_everything
        ):
            return
        cache = self.__single.setdefault(class_name, {})
        todo = [handle for handle in dict.fromkeys(handles) if handle not in cache]
        column = EXTRA_COLUMNS.get(class_name)
        for start in range(0, len(todo), RAW_DATA_BATCH_SIZE):
            batch = todo[start : start + RAW_DATA_BATCH_SIZE]
            rows = self.__select_visible(class_name, column, batch)
            if class_name == "Citation":
                # their sources decide whether they are visible
                self.__check_visible_many("Source", [row[1] for row in rows if row[1]])
            visible = {row[0]: self.__row_visible(class_name, row) for row in rows}
            for handle in batch:
                cache[handle] = visible.get(handle, False)

    def __visible_handles(self, class_name: str) -> frozenset[str]:
        handles = self.__handles_visible_alone(class_name)
        if class_name == "Person" or not self.__policy.referenced_only:
            return handles
        return frozenset(
            handle for handle in handles if self.__is_referenced(class_name, handle)
        )

    def __is_referenced(self, class_name: str, handle: str) -> bool:
        """Whether a visible person leads to an object that is visible alone.

        Follows references backwards, only through visible objects and only
        through references that aren't private. A family counts if one of its
        members is visible, and people always count.
        """
        if class_name == "Person":
            return True
        known = self.__referenced
        start = (class_name, handle)
        if start in known:
            return known[start]
        # object -> the object it was reached from
        came_from: dict[tuple[str, str], Optional[tuple[str, str]]] = {start: None}
        todo = [start]
        while todo:
            current = todo.pop()
            referrers: list[tuple[str, str]] = []
            if current[0] == "Family":
                found = self.__has_visible_member(current[1])
            else:
                referrers = self.__visible_referrers(*current)
                found = any(
                    referrer[0] == "Person" or known.get(referrer, False)
                    for referrer in referrers
                )
            if found:
                step: Optional[tuple[str, str]] = current
                while step is not None:
                    known[step] = True
                    step = came_from[step]
                return True
            for referrer in referrers:
                if referrer not in came_from and referrer not in known:
                    came_from[referrer] = current
                    todo.append(referrer)
        # nothing visible leads to any of them
        known.update((item, False) for item in came_from)
        return False

    def __has_visible_member(self, family_handle: str) -> bool:
        family = self.__db._get_raw_data(CLASS_TO_KEY_MAP["Family"], family_handle)
        if family is None:
            return False
        members = [
            as_handle(family["father_handle"]),
            as_handle(family["mother_handle"]),
            *_public_children(family),
        ]
        return any(self.__visible_alone("Person", member) for member in members)

    def __visible_referrers(
        self, class_name: str, handle: str
    ) -> list[tuple[str, str]]:
        """Return the objects visible alone that refer to a handle in public.

        Stops at the first person, who settles that the object is visible.
        """
        classes = ("Person", "Family") if class_name == "Event" else CLASS_NAMES
        found: dict[str, list[str]] = {}
        for ref_class, ref_handle in self.__db.find_backlink_handles(handle):
            if ref_class in classes:
                found.setdefault(ref_class, []).append(ref_handle)
        result = []
        for ref_class in CLASS_NAMES:  # people come first
            handles = found.get(ref_class, [])
            for start in range(0, len(handles), RAW_DATA_BATCH_SIZE):
                batch = handles[start : start + RAW_DATA_BATCH_SIZE]
                if len(batch) > 1:
                    self.__check_visible_many(ref_class, batch)
                for ref_handle in batch:
                    if not self.__visible_alone(ref_class, ref_handle):
                        continue
                    data = self.__db._get_raw_data(
                        CLASS_TO_KEY_MAP[ref_class], ref_handle
                    )
                    if data is None or not _refers_publicly(data, handle):
                        continue
                    result.append((ref_class, ref_handle))
                    if ref_class == "Person":
                        return result
        return result

    def __note_references(self, data: RawData) -> Callable[[str, Optional[str]], bool]:
        """Return the visibility check for the references of a visible object.

        A visible object leads to everything it refers to in public, so no
        lookup is needed for that.
        """
        name = data.get("primary_name")
        if not self.__policy.referenced_only or (
            # a private name is removed only after its references were checked
            isinstance(name, dict)
            and name.get("private")
        ):
            return self.is_visible

        def is_visible(class_name: str, handle: Optional[str]) -> bool:
            if class_name in ("Person", "Family"):
                return self.is_visible(class_name, handle)
            if not handle or not self.__visible_alone(class_name, handle):
                return False
            self.__referenced[class_name, handle] = True
            return True

        return is_visible

    def __handles_visible_alone(self, class_name: str) -> frozenset[str]:
        if class_name not in self.__visible:
            self.__visible[class_name] = frozenset(
                row[0]
                for row in self.__select_visible(
                    class_name, EXTRA_COLUMNS.get(class_name)
                )
                if self.__row_visible(class_name, row)
            )
        return self.__visible[class_name]

    def __row_visible(self, class_name: str, row: Row) -> bool:
        """Whether an object that is visible on its own is visible.

        `row` is (handle, extra column), see `EXTRA_COLUMNS`.
        """
        if class_name == "Citation":
            # a citation of a source that isn't visible is hidden, since
            # Gramps' private proxy hides references to it
            source_handle = row[1]
            return not source_handle or self.__visible_alone("Source", source_handle)
        if class_name == "Note":
            # a note linking to an object that isn't visible is hidden
            json_data = row[1]
            return json_data is None or self.__links_visible(string_to_data(json_data))
        return True

    def __select_visible(
        self,
        class_name: str,
        column: Optional[str] = None,
        handles: Optional[Sequence[str]] = None,
    ) -> list[Row]:
        """Return (handle, column) rows of objects that are visible on their own.

        Filters on the `private` secondary column, and on the handles if
        given. Without a column, the second value is None.
        """
        db = self.__db
        if not has_secondary_columns(db):
            return list(self.__select_visible_python(class_name, column, handles))
        sql = (
            f"SELECT handle, {column or 'NULL'} FROM {TABLES[class_name]} "
            f"WHERE {self.__policy.sql_condition()}"
        )
        params: list[Union[str, int]] = (
            [f"%{LINK_PREFIX}%"] if column and "?" in column else []
        )
        if handles is not None:
            if not handles:
                return []
            sql += f" AND handle IN ({', '.join('?' * len(handles))})"
            params.extend(handles)
        treeid = getattr(db.dbapi, "treeid", None)
        if treeid is not None:
            sql += " AND treeid = ?"
            params.append(treeid)
        db.dbapi.execute(sql, params)
        return db.dbapi.fetchall()

    def __select_visible_python(
        self, class_name: str, column: Optional[str], handles: Optional[Sequence[str]]
    ) -> Iterator[Row]:
        """Like `__select_visible`, for backends without SQL."""
        key = CLASS_TO_KEY_MAP[class_name]
        if handles is None:
            items: Iterable[tuple[str, RawData]] = self.__db._iter_raw_data(key)
        else:
            items = _raw_data_many(self.__db, key, handles)
        for item_handle, data in items:
            if not self.__policy.is_visible(data):
                continue
            if not column:
                yield item_handle, None
            elif class_name == "Citation":
                yield item_handle, as_handle(data.get("source_handle"))
            else:
                text = json.dumps(remove_object(data))
                yield item_handle, text if LINK_PREFIX in text else None

    def __links_visible(self, data: RawData) -> bool:
        for class_name, key, link_value in note_links(data):
            value: Optional[str] = link_value
            if class_name not in TABLES:
                continue
            if key == "gramps_id":
                target = self.__db._get_raw_from_id_data(
                    CLASS_TO_KEY_MAP[class_name], value
                )
                value = as_handle(target["handle"]) if target else None
            if class_name == "Note":
                # only the note's own privacy, to avoid cycles
                visible = bool(value) and bool(
                    self.__select_visible("Note", handles=[value or ""])
                )
            else:
                visible = self.__visible_alone(class_name, value)
            if not visible:
                return False
        return True

    def get_sorted_handles(
        self,
        class_name: str,
        order: list[tuple[str, bool]],
        locale: Optional[GrampsLocale] = None,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> Optional[tuple[list[str], int]]:
        """Return a page of visible handles sorted in SQL, and their total number.

        `order` is a list of (column, descending), most significant first, see
        `db_backend.sql_sorted_handles`. Without `limit`, all handles are
        returned. Return None if the backend can't sort this in SQL.
        """
        if not has_secondary_columns(self.__db):
            return None
        if class_name == "Tag":
            # tags have no privacy
            table, condition = "tag", "1 = 1"
        elif class_name in TABLES:
            table, condition = TABLES[class_name], self.__policy.sql_condition()
        else:
            return None
        if class_name == "Tag" and self.__policy.referenced_only:
            return None
        if not self.__policy.sees_everything and (
            class_name in EXTRA_COLUMNS
            or (self.__policy.referenced_only and class_name != "Person")
        ):
            # visibility isn't decided by the private column alone, so page
            # after filtering
            handles = sql_sorted_handles(self.__db, table, order, condition, locale)
            if handles is None:
                return None
            visible = self.__visible_handles(class_name)
            handles = [handle for handle in handles if handle in visible]
            end = None if limit is None else offset + limit
            return handles[offset:end], len(handles)
        handles = sql_sorted_handles(
            self.__db, table, order, condition, locale, limit, offset
        )
        if handles is None:
            return None
        if limit is None and offset == 0:
            return handles, len(handles)
        return handles, sql_count(self.__db, table, condition)

    # raw data and objects

    def __sanitize(self, class_name: str, data: RawData) -> DataDict:
        if self.__birth_dates is not None:
            # before anything can return the record or an object made from it
            data = self.__birth_dates.clean(class_name, data)
        if self.__policy.sees_everything:
            # no record and no reference to hide
            return data if isinstance(data, DataDict) else DataDict(data)
        clean = sanitize(data, self.__note_references(data))
        if class_name == "Person":
            person_handle = as_handle(data["handle"]) or ""
            clean["parent_family_list"] = [
                handle
                for handle in as_list(clean["parent_family_list"])
                if self.__child_ref_visible(as_handle(handle) or "", person_handle)
            ]
        return DataDict(clean)

    def __visible_object(self, class_name: str, data: RawData) -> PrimaryObject:
        """Keep the stored snapshot only when visible fields differ."""
        visible = self.__sanitize(class_name, data)
        obj = data_to_object(visible)
        if self.record_version_hash is not None and visible != data:
            # Key by object identity since the same handle can be read again
            # after a concurrent edit. Keep the original object alive as well.
            self.__version_sources[id(obj)] = (obj, data)
        return obj

    def stored_record_version(self, obj: PrimaryObject) -> str | None:
        """Hash a changed projection's stored snapshot without reading it again."""
        snapshot = self.__version_sources.get(id(obj))
        if snapshot is not None and self.record_version_hash is not None:
            return self.record_version_hash(data_to_object(snapshot[1]))
        return None

    def __child_ref_visible(self, family_handle: str, person_handle: str) -> bool:
        """Whether the family's reference to the child isn't private."""
        cache = self.__single_child_refs
        if self.__child_refs is None and family_handle not in cache:
            if self.__child_ref_lookups >= SINGLE_LOOKUPS:
                self.__load_child_refs()
            else:
                self.__child_ref_lookups += 1
                family = self.__db._get_raw_data(
                    CLASS_TO_KEY_MAP["Family"], family_handle
                )
                cache[family_handle] = (
                    frozenset() if family is None else _public_children(family)
                )
        if self.__child_refs is not None:
            return person_handle in self.__child_refs.get(family_handle, ())
        return person_handle in cache[family_handle]

    def __check_child_refs_many(self, family_handles: Iterable[str]) -> None:
        """Read the public child references of many families, a batch per query."""
        if self.__child_refs is not None:
            return
        cache = self.__single_child_refs
        todo = [
            handle for handle in dict.fromkeys(family_handles) if handle not in cache
        ]
        for handle, data in _raw_data_many(self.__db, CLASS_TO_KEY_MAP["Family"], todo):
            cache[handle] = _public_children(data)
        for handle in todo:
            cache.setdefault(handle, frozenset())

    def __load_child_refs(self) -> None:
        """Read the public child references of all families at once."""
        if self.__child_refs is None:
            self.__child_refs = {
                handle: _public_children(data)
                for handle, data in self.__db._iter_raw_data(CLASS_TO_KEY_MAP["Family"])
            }

    def hides_birth_day(self, event_handle: str) -> bool:
        """Whether the reader gets no day for this birth, whatever is stored."""
        return self.__birth_dates is not None and self.__birth_dates.hides_day(
            self.__db._get_raw_data(CLASS_TO_KEY_MAP["Event"], event_handle)
        )

    def __get_visible_raw(
        self, class_name: str, handle: Optional[str]
    ) -> Optional[RawData]:
        # without hidden records, the record itself says whether it exists
        if not self.__policy.sees_everything and not self.is_visible(
            class_name, handle
        ):
            return None
        return self.__db._get_raw_data(CLASS_TO_KEY_MAP[class_name], handle)

    def __get_raw(self, class_name: str, handle: Optional[str]) -> Optional[DataDict]:
        data = self.__get_visible_raw(class_name, handle)
        return None if data is None else self.__sanitize(class_name, data)

    def __get_raw_many(
        self, class_name: str, handles: Iterable[str]
    ) -> Iterator[tuple[str, DataDict]]:
        """Yield (handle, sanitized raw data) of the visible objects, in batches.

        Whether the objects, and everything they reference, are visible is
        looked up for a whole batch at once.
        """
        todo = [handle for handle in dict.fromkeys(handles) if handle]
        if self.__policy.sees_everything:
            # the base database skips handles that don't exist
            for handle, data in _raw_data_many(
                self.__db, CLASS_TO_KEY_MAP[class_name], todo
            ):
                yield handle, self.__sanitize(class_name, data)
            return
        self.__check_visible_many(class_name, todo)
        visible = [handle for handle in todo if self.is_visible(class_name, handle)]
        key = CLASS_TO_KEY_MAP[class_name]
        for start in range(0, len(visible), RAW_DATA_BATCH_SIZE):
            batch = list(
                _raw_data_many(
                    self.__db, key, visible[start : start + RAW_DATA_BATCH_SIZE]
                )
            )
            self.__check_references_many(class_name, [data for _, data in batch])
            for handle, data in batch:
                yield handle, self.__sanitize(class_name, data)

    def iter_public_person_search_rows(
        self, handles: Iterable[str]
    ) -> Iterator[ObjectRows]:
        """Build only the public search documents of the people requested."""
        from ..search.text import VARIANT_FULL, object_rows

        handles = list(handles)
        self.__check_visible_many("Person", handles)
        visible = (handle for handle in handles if self.is_visible("Person", handle))
        for _, data in _raw_data_many(self.__db, CLASS_TO_KEY_MAP["Person"], visible):
            if data.get("private"):
                continue
            rows = object_rows(data_to_object(data), "Person")
            # Use the stored names for indexing so display placeholders never match.
            rows.docs = [
                doc for doc in rows.docs if doc[1] != VARIANT_FULL and not doc[2]
            ]
            rows.refs.clear()
            yield rows

    def __check_references_many(self, class_name: str, items: list[RawData]) -> None:
        """Look up whether everything the objects reference is visible."""
        wanted: dict[str, list[str]] = {}

        def record(target: str, handle: Optional[str]) -> bool:
            if handle:
                wanted.setdefault(target, []).append(handle)
            # as if visible, so that everything that might be asked is seen
            return True

        for data in items:
            sanitize(data, record)
        for target, handles in wanted.items():
            self.__check_visible_many(target, handles)
        if class_name == "Person":
            self.__check_child_refs_many(
                handle
                for data in items
                for value in as_list(data["parent_family_list"])
                if (handle := as_handle(value))
            )

    def __get_object(
        self, class_name: str, handle: Optional[str]
    ) -> Optional[PrimaryObject]:
        """Like the base database: HandleError if missing, None if hidden."""
        if handle is None:
            raise HandleError("Handle is None")
        if not handle:
            raise HandleError("Handle is empty")
        data = self.__get_visible_raw(class_name, handle)
        if data is not None:
            return self.__visible_object(class_name, data)
        if self.__db._get_raw_data(CLASS_TO_KEY_MAP[class_name], handle) is None:
            raise HandleError(f"Handle {handle} not found")
        return None

    def __get_visible_raw_from_id(
        self, class_name: str, gramps_id: str
    ) -> Optional[RawData]:
        data = self.__db._get_raw_from_id_data(CLASS_TO_KEY_MAP[class_name], gramps_id)
        if data is None or not (
            self.__policy.sees_everything
            or self.is_visible(class_name, as_handle(data["handle"]))
        ):
            return None
        return data

    def __get_raw_from_id(self, class_name: str, gramps_id: str) -> Optional[DataDict]:
        data = self.__get_visible_raw_from_id(class_name, gramps_id)
        return None if data is None else self.__sanitize(class_name, data)

    def __get_object_from_id(
        self, class_name: str, gramps_id: str
    ) -> Optional[PrimaryObject]:
        data = self.__get_visible_raw_from_id(class_name, gramps_id)
        return None if data is None else self.__visible_object(class_name, data)

    def __iter_visible_raw(self, class_name: str) -> Iterator[tuple[str, RawData]]:
        if self.__policy.sees_everything:
            yield from self.__db._iter_raw_data(CLASS_TO_KEY_MAP[class_name])
            return
        visible = self.__visible_handles(class_name)
        if class_name == "Person":
            self.__load_child_refs()
        for handle, data in self.__db._iter_raw_data(CLASS_TO_KEY_MAP[class_name]):
            if handle in visible:
                yield handle, data

    def __iter_raw(self, class_name: str) -> Iterator[tuple[str, DataDict]]:
        for handle, data in self.__iter_visible_raw(class_name):
            yield handle, self.__sanitize(class_name, data)

    def __iter_objects(self, class_name: str) -> Iterator[PrimaryObject]:
        for _, data in self.__iter_visible_raw(class_name):
            yield self.__visible_object(class_name, data)

    def __iter_handles(self, class_name: str) -> Iterator[str]:
        visible = self.__visible_handles(class_name)
        for handle in self.__db.method("iter_%s_handles", TABLES[class_name])():
            if handle in visible:
                yield handle

    def __get_handles(
        self,
        class_name: str,
        sort_handles: bool = False,
        locale: Optional[GrampsLocale] = None,
    ) -> list[str]:
        """Return the visible handles, unsorted."""
        if sort_handles:
            # the base database would sort by values that may be hidden
            raise NotImplementedError("Sorted handles are not supported")
        visible = self.__visible_handles(class_name)
        get_handles = self.__db.method("get_%s_handles", TABLES[class_name])
        return [handle for handle in get_handles() if handle in visible]

    def __add_unlimited_methods(self, class_name: str) -> None:
        """Add methods for a reader from whom no record is hidden.

        Handles, counts and records that can't hold a birth date come straight
        from the base database. The others pass `__sanitize`.
        """
        table, plural = TABLES[class_name], ITER_NAMES[class_name]
        names = [
            f"has_{table}_handle",
            f"iter_{table}_handles",
            f"get_{table}_handles",
            f"get_number_of_{plural}",
        ]
        if class_name in BIRTH_DATE_CLASSES:
            methods = {
                f"get_{table}_from_handle": partial(self.__get_object, class_name),
                f"get_{table}_from_gramps_id": partial(
                    self.__get_object_from_id, class_name
                ),
                f"get_raw_{table}_data": partial(self.__get_raw, class_name),
                f"_get_raw_{table}_from_id_data": partial(
                    self.__get_raw_from_id, class_name
                ),
                f"_iter_raw_{table}_data": partial(self.__iter_raw, class_name),
                f"get_{table}_cursor": lambda: Cursor(
                    partial(self.__iter_raw, class_name)
                ),
                f"iter_{plural}": partial(self.__iter_objects, class_name),
            }
            if class_name in ("Person", "Family"):
                methods[f"get_raw_{table}_data_many"] = partial(
                    self.__get_raw_many, class_name
                )
            for name, method in methods.items():
                setattr(self, name, method)
        else:
            names += [
                f"get_{table}_from_handle",
                f"get_{table}_from_gramps_id",
                f"get_raw_{table}_data",
                f"_get_raw_{table}_from_id_data",
                f"_iter_raw_{table}_data",
                f"get_{table}_cursor",
                f"iter_{plural}",
            ]
        if class_name == "Media":
            names.append("has_object_handle")
        for name in names:
            method = getattr(self.__db, name, None)
            if method is not None:
                setattr(self, name, method)

    def __add_methods(self, class_name: str) -> None:
        """Add the per-class methods, e.g. `get_person_from_handle`."""
        if self.__policy.sees_everything:
            self.__add_unlimited_methods(class_name)
            return
        table = TABLES[class_name]
        methods = {
            f"get_{table}_from_handle": partial(self.__get_object, class_name),
            f"get_{table}_from_gramps_id": partial(
                self.__get_object_from_id, class_name
            ),
            f"get_raw_{table}_data": partial(self.__get_raw, class_name),
            f"_get_raw_{table}_from_id_data": partial(
                self.__get_raw_from_id, class_name
            ),
            f"_iter_raw_{table}_data": partial(self.__iter_raw, class_name),
            f"get_{table}_cursor": lambda: Cursor(partial(self.__iter_raw, class_name)),
            f"has_{table}_handle": partial(self.is_visible, class_name),
            f"iter_{table}_handles": partial(self.__iter_handles, class_name),
            f"get_{table}_handles": partial(self.__get_handles, class_name),
            f"iter_{ITER_NAMES[class_name]}": partial(self.__iter_objects, class_name),
            f"get_number_of_{ITER_NAMES[class_name]}": lambda: len(
                self.__visible_handles(class_name)
            ),
        }
        if class_name in ("Person", "Family"):
            methods[f"get_raw_{table}_data_many"] = partial(
                self.__get_raw_many, class_name
            )
        if class_name == "Media":
            # Gramps' name for `has_media_handle`
            methods["has_object_handle"] = methods["has_media_handle"]
        for name, method in methods.items():
            setattr(self, name, method)

    def _get_raw_data(self, obj_key: int, handle: str) -> Optional[RawData]:
        """Return the sanitized raw data of a visible object, else None."""
        class_name = KEY_TO_CLASS_MAP.get(obj_key)
        if class_name == "Tag":
            return self.get_raw_tag_data(handle)
        return self.__get_raw(class_name, handle)

    def _iter_raw_data(self, obj_key: int) -> Iterator[tuple[str, RawData]]:
        """Iterate over the sanitized raw data of visible objects."""
        class_name = KEY_TO_CLASS_MAP.get(obj_key)
        if class_name == "Tag":
            return (
                (handle, data)
                for handle, data in self.__db._iter_raw_data(obj_key)
                if self.is_visible("Tag", handle)
            )
        return self.__iter_raw(class_name)

    def _get_raw_from_id_data(self, obj_key: int, gramps_id: str) -> Optional[RawData]:
        """Return the sanitized raw data of a visible object, else None."""
        return self.__get_raw_from_id(KEY_TO_CLASS_MAP[obj_key], gramps_id)

    # references

    def find_backlink_handles(
        self, handle: str, include_classes: Optional[list[str]] = None
    ) -> Iterator[tuple[str, str]]:
        """Find visible objects that reference the handle after sanitizing.

        This also skips objects that only reference the handle through
        something hidden, e.g. a private media reference.
        """
        if self.__policy.sees_everything:
            yield from self.__db.find_backlink_handles(handle, include_classes)
            return
        for class_name, ref_handle in self.__db.find_backlink_handles(
            handle, include_classes
        ):
            if class_name not in TABLES:
                # tags
                yield class_name, ref_handle
                continue
            data = self.__get_raw(class_name, ref_handle)
            if data is None:
                continue
            obj = data_to_object(data)
            if any(
                ref == handle for _, ref in obj.get_referenced_handles_recursively()
            ):
                yield class_name, ref_handle

    # people

    def get_default_handle(self) -> Optional[str]:
        """Return the home person's handle, if visible."""
        handle = self.__db.get_default_handle()
        if handle and self.is_visible("Person", handle):
            return handle
        return None

    def get_default_person(self) -> Optional[PrimaryObject]:
        """Return the home person, if visible."""
        handle = self.get_default_handle()
        return self.get_person_from_handle(handle) if handle else None

    def get_surname_list(self) -> list[str]:
        """Return the sorted surnames of people whose primary name is visible."""
        if self.__policy.sees_everything:
            return self.__db.get_surname_list()
        visible = set()
        people = self.__visible_handles("Person")
        # no need to sanitize: only the primary name is used
        for handle, data in self.__db._iter_raw_data(CLASS_TO_KEY_MAP["Person"]):
            if handle not in people:
                continue
            name = as_object(data["primary_name"])
            if name.get("private"):
                continue
            # like Gramps' list, the first surname, not the one flagged primary
            surnames = as_list(name["surname_list"])
            visible.add(as_object(surnames[0])["surname"] if surnames else "")
        return [s for s in self.__db.get_surname_list() if s in visible]

    # metadata that doesn't depend on privacy

    def get_dbname(self) -> str:
        """Return the name of the tree."""
        return self.__db.get_dbname()

    def get_dbid(self) -> str:
        """Return the ID of the tree."""
        return self.__db.get_dbid()

    def get_summary(self) -> dict[str, str]:
        """Return a dictionary of summary items."""
        return self.__db.get_summary()

    def get_researcher(self) -> Researcher:
        """Return the researcher (tree owner) information."""
        return self.__db.get_researcher()

    def get_mediapath(self) -> Optional[str]:
        """Return the base path of media files."""
        return self.__db.get_mediapath()

    def get_save_path(self) -> str:
        """Return the path of the database directory."""
        return self.__db.get_save_path()

    def get_schema_version(self) -> int:
        """Return the database schema version."""
        return self.__db.get_schema_version()

    def get_name_group_mapping(self, surname: str) -> str:
        """Return the group a surname belongs to."""
        return self.__db.get_name_group_mapping(surname)

    def get_name_group_keys(self) -> list[str]:
        """Return the surnames that have a group."""
        return self.__db.get_name_group_keys()

    # tags have no privacy, but may only be used by hidden objects

    def get_tag_from_handle(self, handle: str) -> Tag:
        """Return a tag."""
        if not self.is_visible("Tag", handle):
            raise HandleError(f"Handle {handle} not found")
        return self.__db.get_tag_from_handle(handle)

    def get_tag_from_name(self, name: str) -> Optional[Tag]:
        """Return a tag by name."""
        tag = self.__db.get_tag_from_name(name)
        return tag if tag and self.is_visible("Tag", tag.handle) else None

    def get_tag_handles(
        self, *args: Union[bool, GrampsLocale], **kwargs: Union[bool, GrampsLocale]
    ) -> list[str]:
        """Return all visible tag handles."""
        handles = self.__db.get_tag_handles(*args, **kwargs)
        return [handle for handle in handles if self.is_visible("Tag", handle)]

    def iter_tag_handles(self) -> Iterator[str]:
        """Iterate over all visible tag handles."""
        return (h for h in self.__db.iter_tag_handles() if self.is_visible("Tag", h))

    def iter_tags(self) -> Iterator[Tag]:
        """Iterate over all visible tags."""
        return (t for t in self.__db.iter_tags() if self.is_visible("Tag", t.handle))

    def get_number_of_tags(self) -> int:
        """Return the number of visible tags."""
        if not self.__policy.referenced_only:
            return self.__db.get_number_of_tags()
        return len(self.get_tag_handles())

    def get_raw_tag_data(self, handle: str) -> Optional[RawData]:
        """Return the raw data of a visible tag."""
        if not self.is_visible("Tag", handle):
            return None
        return self.__db.get_raw_tag_data(handle)

    def has_tag_handle(self, handle: str) -> bool:
        """Whether a visible tag with this handle exists."""
        return self.is_visible("Tag", handle) and self.__db.has_tag_handle(handle)

    # bookmarks

    def __restrict_bookmarks(self, bookmarks: DbBookmarks, name: str) -> DbBookmarks:
        class_name = {
            "bookmarks": "Person",
            "family_bookmarks": "Family",
            "event_bookmarks": "Event",
            "place_bookmarks": "Place",
            "source_bookmarks": "Source",
            "citation_bookmarks": "Citation",
            "repo_bookmarks": "Repository",
            "media_bookmarks": "Media",
            "note_bookmarks": "Note",
        }[name]
        return _RestrictedBookmarks(bookmarks, partial(self.is_visible, class_name))

    def get_bookmarks(self) -> DbBookmarks:
        """Return the person bookmarks."""
        return self.bookmarks

    def get_family_bookmarks(self) -> DbBookmarks:
        """Return the family bookmarks."""
        return self.family_bookmarks

    def get_event_bookmarks(self) -> DbBookmarks:
        """Return the event bookmarks."""
        return self.event_bookmarks

    def get_place_bookmarks(self) -> DbBookmarks:
        """Return the place bookmarks."""
        return self.place_bookmarks

    def get_source_bookmarks(self) -> DbBookmarks:
        """Return the source bookmarks."""
        return self.source_bookmarks

    def get_citation_bookmarks(self) -> DbBookmarks:
        """Return the citation bookmarks."""
        return self.citation_bookmarks

    def get_repo_bookmarks(self) -> DbBookmarks:
        """Return the repository bookmarks."""
        return self.repo_bookmarks

    def get_media_bookmarks(self) -> DbBookmarks:
        """Return the media bookmarks."""
        return self.media_bookmarks

    def get_note_bookmarks(self) -> DbBookmarks:
        """Return the note bookmarks."""
        return self.note_bookmarks

    # lifecycle

    @contextmanager
    def restricted_context(
        self, context: Callable[[DbReadBase], ContextManager[DbReadBase]]
    ) -> Generator[RestrictedDb, None, None]:
        """Apply a context manager to the base database and restrict the result.

        Used to read from a snapshot (`snapshot.consistent_read`) with the
        same policy.
        """
        with context(self.__db) as db:
            yield (
                self
                if db is self.__db
                else RestrictedDb(db, self.__policy, self.__not_living)
            )

    def news_state(self) -> tuple[Optional[int], int]:
        """Return the newest transaction's ID and the number of transactions."""
        self.__require_all_records()
        return self.__db.undodb.get_transactions_state()

    def news(
        self,
        page: int,
        pagesize: int,
        max_id: Optional[int],
        count: int,
        change_cap: Optional[int],
    ) -> list[dict]:
        """Return the newest transactions without any old or new value.

        This is all that such a reader gets of the tree's history.
        """
        self.__require_all_records()
        return self.__db.undodb.get_news_transactions(
            page=page,
            pagesize=pagesize,
            max_id=max_id,
            count=count,
            change_cap=change_cap,
        )

    def __require_all_records(self) -> None:
        if not self.__policy.sees_everything:
            raise PermissionError("The history tells about hidden records")

    def is_open(self) -> bool:
        """Whether the base database is open."""
        return self.__db.is_open()

    def close(self) -> None:
        """Close the base database and its undo log."""
        # imported here, since ..util imports this module
        from ..util import close_db  # pylint: disable=import-outside-toplevel

        close_db(self.__db)


def _raw_data_many(
    db: DbReadBase, obj_key: int, handles: Iterable[str]
) -> Iterator[tuple[str, RawData]]:
    """Yield (handle, raw data) of the objects that exist, a batch per query.

    Reads one by one if the database can't read many at once, which needs the
    future_gramps patches.
    """
    read_many = getattr(db, "_get_raw_data_many", None)
    if read_many is not None:
        yield from read_many(obj_key, handles)
        return
    for handle in dict.fromkeys(handles):
        data = db._get_raw_data(obj_key, handle)
        if data is not None:
            yield handle, data


def _refers_publicly(data: JsonValue, handle: str, top: bool = True) -> bool:
    """Whether an object's raw data refers to a handle outside private parts."""
    if isinstance(data, str):
        return data == handle or (
            data.startswith(LINK_PREFIX) and data.endswith(f"/handle/{handle}")
        )
    if isinstance(data, list):
        return any(_refers_publicly(item, handle, False) for item in data)
    if isinstance(data, dict):
        if not top and data.get("private"):
            return False
        return any(
            _refers_publicly(value, handle, False)
            for key, value in data.items()
            if key not in ("_object", "handle", "gramps_id")
        )
    return False


def _public_children(family: RawData) -> frozenset[str]:
    """Handles of the children whose reference in the family isn't private."""
    refs = [as_object(ref) for ref in as_list(family["child_ref_list"])]
    return frozenset(
        handle
        for ref in refs
        if not ref.get("private") and (handle := as_handle(ref["ref"]))
    )


class _RestrictedBookmarks(DbBookmarks):
    """Bookmarks with only visible objects, read-only."""

    def __init__(
        self, bookmarks: DbBookmarks, is_visible: Callable[[Optional[str]], bool]
    ) -> None:
        super().__init__()
        self._source = bookmarks
        self._is_visible = is_visible

    def get(self) -> list[str]:
        """Return the visible bookmarks."""
        return [handle for handle in self._source.get() if self._is_visible(handle)]

    def load(self, new_list: list[str]) -> NoReturn:
        raise NotImplementedError

    def set(self, new_list: list[str]) -> NoReturn:
        raise NotImplementedError

    def append(self, item: str) -> NoReturn:
        raise NotImplementedError

    def append_list(self, item_list: list[str]) -> NoReturn:
        raise NotImplementedError

    def remove(self, item: str) -> NoReturn:
        raise NotImplementedError

    def insert(self, pos: int, item: str) -> NoReturn:
        raise NotImplementedError

    def pop(self, item: int) -> NoReturn:
        raise NotImplementedError
