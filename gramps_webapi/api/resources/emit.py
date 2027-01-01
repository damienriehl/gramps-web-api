#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020      Christopher Horn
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

"""Gramps Json Encoder."""

import hashlib
from functools import lru_cache
from operator import itemgetter
from typing import Any, Optional

import gramps.gen.lib as lib
from flask import Response, current_app, json
from gramps.gen.db import DbBookmarks
from gramps.gen.lib.baseobj import BaseObject
from gramps.gen.lib.json_utils import DataDict, DataList, data_to_object, object_to_dict

_STORED_TYPES = {
    cls.__name__: cls
    for cls in (
        lib.AttributeType,
        lib.ChildRefType,
        lib.EventRoleType,
        lib.EventType,
        lib.FamilyRelType,
        lib.NameOriginType,
        lib.NameType,
        lib.SourceMediaType,
        lib.SrcAttributeType,
        lib.UrlType,
    )
}

# Gramps' stored fields understood by the projection. An installed writer
# with a different shape must use the full object encoder.
_STORED_FIELDS = {
    "Address": (
        "_class citation_list city country county date locality note_list phone "
        "postal private state street"
    ),
    "Attribute": "_class citation_list note_list private type value",
    "ChildRef": "_class citation_list frel mrel note_list private ref",
    "Date": "_class calendar dateval format modifier newyear quality sortval text",
    "Event": (
        "_class attribute_list change citation_list date description gramps_id "
        "handle media_list note_list place private tag_list type"
    ),
    "EventRef": "_class attribute_list citation_list note_list private ref role",
    "Family": (
        "_class attribute_list change child_ref_list citation_list complete "
        "event_ref_list father_handle gramps_id handle lds_ord_list media_list "
        "mother_handle note_list private tag_list type"
    ),
    "LdsOrd": "_class citation_list date famc note_list place private status temple type",
    "MediaRef": "_class attribute_list citation_list note_list private rect ref",
    "Name": (
        "_class call citation_list date display_as famnick first_name group_as "
        "nick note_list private sort_as suffix surname_list title type"
    ),
    "Person": (
        "_class address_list alternate_names attribute_list birth_ref_index "
        "change citation_list death_ref_index event_ref_list family_list gender "
        "gramps_id handle lds_ord_list media_list note_list parent_family_list "
        "person_ref_list primary_name private tag_list urls"
    ),
    "PersonRef": "_class citation_list note_list private ref rel",
    "RepoRef": "_class call_number media_type note_list private ref",
    "Source": (
        "_class abbrev attribute_list author change gramps_id handle media_list "
        "note_list private pubinfo reporef_list tag_list title"
    ),
    "SrcAttribute": "_class private type value",
    "Surname": "_class connector origintype prefix primary surname",
    "Tag": "_class change color handle name priority",
    "Url": "_class desc path private type",
    **dict.fromkeys(_STORED_TYPES, "_class string value"),
}

_JSON_KINDS = {
    "null": (type(None),),
    "string": (str,),
    "integer": (int,),
    "boolean": (bool,),
    "number": (int, float),
    "array": (list, DataList),
    "object": (dict, DataDict),
}
_DATE_PART_KINDS = tuple(map(type, lib.Date.EMPTY))


def _field_shape(schema, default=...):
    """Compile the value kinds and any array item or record constraint."""
    kinds = {type(default)} if default is not ... else set()
    items = record_name = None
    for option in schema.get("oneOf", (schema,)):
        declared = option.get("type", ())
        for kind in (declared,) if isinstance(declared, str) else declared:
            kinds.update(_JSON_KINDS[kind])
            if kind == "array":
                items = (
                    _field_shape(option["items"]),
                    option.get("minItems", 0),
                    option.get("maxItems", float("inf")),
                )
            elif kind == "object":
                record_name = option["properties"]["_class"]["enum"][0]
    return frozenset(kinds), items, record_name


@lru_cache(maxsize=None)
def _stored_shape(name):
    """Compile field shapes for a writer with the expected stored fields."""
    fields = _STORED_FIELDS.get(name)
    if fields is None:
        return None
    keys = frozenset(fields.split())
    cls = getattr(lib, name)
    state = object_to_dict(cls())
    if state.keys() != keys:
        return None
    properties = cls.get_schema()["properties"]
    # The schema omits stored Date.format and Family.complete. The writer
    # adds _class and properties such as EventRef.role, and omits private
    # implementation attributes. Date.year is computed and is never stored.
    shapes = {
        key: _field_shape(
            (
                {"type": ["null", "string"]}
                if name == "Date" and key == "format"
                else properties.get(key, {})
            ),
            value,
        )
        for key, value in state.items()
    }
    scalar_kinds = {
        key: next(iter(kinds))
        for key, (kinds, items, record_name) in shapes.items()
        if len(kinds) == 1 and items is None and record_name is None
    }
    scalar_values = itemgetter(*scalar_kinds) if len(scalar_kinds) > 1 else None
    remaining = tuple(
        key
        for key in shapes
        if (scalar_values is None or key not in scalar_kinds)
        and (name != "Date" or key != "dateval")
    )
    return keys, shapes, scalar_values, tuple(scalar_kinds.values()), remaining


def _matches_value(value, shape):
    kinds, items, record_name = shape
    if type(value) not in kinds:
        return False
    if items is not None and value is not None:
        item_shape, minimum, maximum = items
        return minimum <= len(value) <= maximum and (
            not value or all(_matches_value(item, item_shape) for item in value)
        )
    if record_name is not None:
        return matches_stored_record(value, record_name)
    return True


def matches_stored_record(data, name):
    """Check that a record can be read using the known stored fields."""
    shape = _stored_shape(name)
    if shape is None or not isinstance(data, dict):
        return False
    keys, shapes, scalar_values, scalar_kinds, remaining = shape
    if data.keys() != keys or data["_class"] != name:
        return False
    if scalar_values and tuple(map(type, scalar_values(data))) != scalar_kinds:
        return False
    if name == "Date":
        # The schema permits integer and boolean items in any order. The
        # writer stores one (day, month, year, slash) group per endpoint.
        parts = data["dateval"]
        kinds = _DATE_PART_KINDS
        if data["modifier"] in (lib.Date.MOD_RANGE, lib.Date.MOD_SPAN):
            kinds = kinds * 2
        if not isinstance(parts, list) or tuple(map(type, parts)) != kinds:
            return False
    return not remaining or all(
        _matches_value(data[key], shapes[key]) for key in remaining
    )


_EMPTY_DATE_SORT_VALUE = lib.Date().get_sort_value()


def stored_date_sort_value(data):
    """Return the value used by Event.get_date_object().get_sort_value()."""
    date = data["date"]
    if date is None:
        return _EMPTY_DATE_SORT_VALUE
    if (
        not isinstance(date, dict)
        or date.get("_class") != "Date"
        or "_object" in date
        or type(date.get("sortval")) is not int
    ):
        raise ValueError("Unrecognized stored date")
    return date["sortval"]


@lru_cache(maxsize=128)
def _stored_type(cls, number):
    """Get Gramps' XML label for a standard type code."""
    return data_to_object(
        {"_class": cls.__name__, "value": number, "string": ""}
    ).xml_str()


def default(obj: Any):
    """Handle unserializable objects."""
    current_app.logger.error("Unexpected object type: " + obj.__class__.__name__)
    return None


class GrampsJSONEncoder:
    """Customizes Gramps Web API output."""

    gramps_class_name = ""

    def __init__(self):
        """Initialize class."""
        self.strip_empty_keys = False
        self.filter_only_keys = []
        self.filter_skip_keys = []

    def response(
        self,
        status: int = 200,
        payload: Optional[Any] = None,
        args: Optional[dict] = None,
        total_items: int = -1,
        etag: Optional[str] = None,
        cache_control: Optional[str] = None,
        already_extracted: bool = False,
    ) -> Response:
        """Prepare response."""
        if payload is None:
            payload = {}
        args = args or {}
        if "strip" in args:
            self.strip_empty_keys = args["strip"]
        else:
            self.strip_empty_keys = False
        if "keys" in args:
            self.filter_only_keys = args["keys"]
        else:
            self.filter_only_keys = []
        if "skipkeys" in args:
            self.filter_skip_keys = args["skipkeys"]
        else:
            self.filter_skip_keys = []
        response_string = json.dumps(
            payload if already_extracted else self.extract_objects(payload),
            ensure_ascii=False,
            sort_keys=True,
            default=default,
        )
        res = Response(
            status=status,
            response=response_string,
            mimetype="application/json",
        )

        if total_items > -1:
            res.headers.add("X-Total-Count", str(total_items))

        if etag:
            res.set_etag(etag)
            res._has_custom_etag = True  # type: ignore[attr-defined]
        else:
            # by default, use the hash of the response as ETag
            res.set_etag(hashlib.sha256(response_string.encode("utf-8")).hexdigest())

        if cache_control:
            res.headers.add("Cache-Control", cache_control)
        else:
            # by default, use a no-cache policy: allow the browser to cache,
            # but always revalidate with the server
            res.headers.add("Cache-Control", "no-cache")

        return res

    def project_stored_record(self, data, keys: list[str]) -> Optional[dict]:
        """Project an access-checked record when it matches the current writer."""
        # The object path decodes even unrequested fields before projecting.
        if not matches_stored_record(data, self.gramps_class_name):
            return None
        row = {key: self._stored_value(data[key]) for key in keys}
        for key in ("father_handle", "mother_handle"):
            if key in row and row[key] is None:
                row[key] = ""
        return row

    def _stored_value(self, value):
        if isinstance(value, list):
            return [self._stored_value(item) for item in value]
        if not isinstance(value, dict):
            return value
        name = value["_class"]
        if name == "Date":
            record = dict(value)
            del record["_class"]
            date = lib.Date.__new__(lib.Date)
            date.set_object_state(record)
            record.pop("thumb", None)
            return {"year": date.year, **record}
        if name in _STORED_TYPES:
            cls = _STORED_TYPES[name]
            number = value["value"]
            return (
                value["string"] if number == cls._CUSTOM else _stored_type(cls, number)
            )
        record = {
            key: self._stored_value(item)
            for key, item in value.items()
            if key not in ("_class", "thumb")
        }
        if "rect" in record and record["rect"] is None:
            record["rect"] = []
        return record

    def is_null(self, value: Any) -> bool:
        """Test for empty value."""
        if value is None:
            return True
        try:
            return len(value) == 0
        except TypeError:
            pass
        return False

    def extract_object(self, obj: Any, apply_filter=True) -> dict:
        """Extract and filter attributes for a Gramps object."""
        data = {}
        for key, value in obj.__class__.__dict__.items():
            if isinstance(value, property):
                if key.startswith("_"):
                    key = key[2 + key.find("__") :]
                if apply_filter:
                    if self.filter_only_keys and key not in self.filter_only_keys:
                        continue
                    if self.filter_skip_keys and key in self.filter_skip_keys:
                        continue
                value = getattr(obj, key)
                if not self.strip_empty_keys or not self.is_null(value):
                    data[key] = value
        for key, value in obj.__dict__.items():
            if key.startswith("_"):
                key = key[2 + key.find("__") :]
            # Values we always filter out, data presented through different endpoint
            if key in ["thumb"]:
                continue
            if apply_filter:
                if self.filter_only_keys and key not in self.filter_only_keys:
                    continue
                if self.filter_skip_keys and key in self.filter_skip_keys:
                    continue
            if key == "rect" and value is None:
                value = []
            if key in ["mother_handle", "father_handle", "famc"] and value is None:
                value = ""
            if not self.strip_empty_keys or not self.is_null(value):
                data[key] = value
        return data

    def extract_objects(self, obj, level=0):
        """Recursively extract and filter object attributes."""
        if isinstance(obj, (str, int, bool)):
            return obj
        if isinstance(obj, lib.GrampsType):
            return obj.xml_str()
        if isinstance(
            obj,
            (
                BaseObject,
                lib.Date,
                lib.StyledText,
                lib.StyledTextTag,
                lib.Researcher,
                DbBookmarks,
            ),
        ):
            level = level + 1
            return self.extract_objects(
                self.extract_object(obj, bool(level == 1)), level=level
            )
        if isinstance(obj, type([])):
            result = []
            for item in obj:
                result.append(self.extract_objects(item, level=level))
            return result
        if isinstance(obj, type({})):
            result = {}
            for key in obj:
                if level == 0:
                    if self.filter_only_keys and key not in self.filter_only_keys:
                        continue
                    if self.filter_skip_keys and key in self.filter_skip_keys:
                        continue
                value = obj[key]
                if key in ["lat", "long"] and value is None:
                    value = 0
                if not self.strip_empty_keys or not self.is_null(obj[key]):
                    result.update({key: self.extract_objects(value, level=level)})
            return result
        return obj
