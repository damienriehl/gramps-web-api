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
from typing import Any, Optional

import gramps.gen.lib as lib
from flask import Response, current_app, json
from gramps.gen.db import DbBookmarks
from gramps.gen.lib.baseobj import BaseObject
from gramps.gen.lib.json_utils import DataDict, DataList, data_to_object, object_to_dict

# These secondary records have the same public fields in Gramps' stored
# state and in the API.
_STORED_RECORDS = {
    "Attribute",
    "ChildRef",
    "EventRef",
    "MediaRef",
    "Name",
    "Surname",
}
_STORED_TYPES = {
    cls.__name__: cls
    for cls in (
        lib.AttributeType,
        lib.ChildRefType,
        lib.EventRoleType,
        lib.EventType,
        lib.NameOriginType,
        lib.NameType,
    )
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
    """Freeze the installed Gramps writer's keys and field shapes once per class."""
    cls = getattr(lib, name)
    state = object_to_dict(cls())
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
    return frozenset(state), shapes


def _matches_value(value, shape):
    kinds, items, record_name = shape
    if type(value) not in kinds:
        return False
    if items is not None and value is not None:
        item_shape, minimum, maximum = items
        return minimum <= len(value) <= maximum and all(
            _matches_value(item, item_shape) for item in value
        )
    if record_name is not None:
        return _matches_record(value, record_name)
    return True


def _matches_record(data, name, selected=None):
    keys, shapes = _stored_shape(name)
    if not isinstance(data, dict) or data.keys() != keys or data["_class"] != name:
        return False
    if selected is not None:
        # Damage deep inside an unrequested field can make the object path
        # fail. The projection may still send the requested, access-checked fields.
        return all(
            type(value) in shapes[key][0] for key, value in data.items()
        ) and all(_matches_value(data[key], shapes[key]) for key in selected)
    if name == "Date":
        # The schema permits integer and boolean items in any order. The
        # writer stores one (day, month, year, slash) group per endpoint.
        parts = data["dateval"]
        kinds = _DATE_PART_KINDS
        if data["modifier"] in (lib.Date.MOD_RANGE, lib.Date.MOD_SPAN):
            kinds = kinds * 2
        if not isinstance(parts, list) or tuple(map(type, parts)) != kinds:
            return False
    return all(_matches_value(value, shapes[key]) for key, value in data.items())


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
        if not _matches_record(data, self.gramps_class_name, keys):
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
            return {"year": date.year, **record}
        if name in _STORED_TYPES:
            cls = _STORED_TYPES[name]
            number = value["value"]
            return (
                value["string"] if number == cls._CUSTOM else _stored_type(cls, number)
            )
        if name in _STORED_RECORDS:
            record = {
                key: self._stored_value(item)
                for key, item in value.items()
                if key != "_class"
            }
            if "rect" in record and record["rect"] is None:
                record["rect"] = []
            return record
        raise AssertionError(f"No short-list projection for {name}")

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
