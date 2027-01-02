#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020-2025      David Straub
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

"""Base for Gramps object API resources."""

from copy import copy
from operator import itemgetter
from typing import TypeVar

from flask import abort, request
from flask_jwt_extended import get_jwt_identity
from gramps.gen.const import GRAMPS_LOCALE as glocale
from gramps.gen.db import DbTxn
from gramps.gen.db.base import DbReadBase
from gramps.gen.db.dbconst import CLASS_TO_KEY_MAP, KEY_TO_NAME_MAP
from gramps.gen.errors import HandleError
from gramps.gen.lib.json_utils import data_to_object
from gramps.gen.lib.primaryobj import BasicPrimaryObject as GrampsObject
from gramps.gen.lib.tableobj import TableObject
from gramps.gen.utils.grampslocale import GrampsLocale
from marshmallow import Schema
from webargs import fields, validate

from gramps_webapi.types import ResponseReturnValue

from ...auth.const import PERM_ADD_OBJ, PERM_DEL_OBJ, PERM_EDIT_OBJ, PERM_VIEW_PRIVATE
from ...const import GRAMPS_OBJECT_PLURAL
from ..access import RestrictedDb
from ..auth import has_permissions, require_permissions
from ..birth_date_wall import refuse_borrowed_births, refuse_less_exact
from ..blueprint import api_blueprint
from ..cache import request_cache_decorator
from ..member_limits import (
    LIGHT_FIELDS,
    chart_error,
    is_metered_chart,
    limit_page,
    list_cap,
)
from ..name_format import validate_name_format
from ..tasks import (
    run_task,
    update_media_usage_task,
    update_search_indices_from_transaction,
)
from ..util import (
    check_quota_people,
    get_db_handle,
    get_locale_for_language,
    get_tree_from_jwt_or_fail,
    gramps_object_from_dict,
    update_usage_people,
)
from . import ProtectedResource, Resource
from .db_backend import lock_record_for_update
from .delete import delete_object, remove_deleted_from_search_indices
from .emit import GrampsJSONEncoder, matches_stored_record, stored_date_sort_value
from .filters import apply_filter
from .match import match_dates
from .own_family import OwnFamilyScope
from .schemas import DateFormatQueryArgs, OwnFamilyQueryArgs
from .sort import (
    _parse_sort_keys,
    get_raw_sort_key_functions,
    page_handles_in_sql,
    sort_handles_by_raw_data,
    sort_objects,
)
from .util import (
    abort_with_message,
    add_object,
    add_transaction_record_versions,
    check_record_version,
    filter_missing_files,
    fix_object_dict,
    get_backlinks,
    get_extended_attributes,
    get_object_or_none,
    get_reference_profile_for_object,
    get_soundex,
    hash_object,
    transaction_to_json,
    update_object,
    validate_object_dict,
)

T = TypeVar("T", bound=GrampsObject)

_SHORT_FIELDS = {
    endpoint: {frozenset(fields.split(",")) for fields in projections}
    for endpoint, projections in LIGHT_FIELDS.items()
}
# The companion's family projection is already in LIGHT_FIELDS.
_SHORT_FIELDS["api.people"].add(
    frozenset(
        (
            "handle",
            "gramps_id",
            "primary_name",
            "alternate_names",
            "death_ref_index",
            "event_ref_list",
        )
    )
)
_SHORT_LIST_ARGS = {"keys", "jwt", "handles", "sort", "page", "pagesize"}
_OBJECT_OUTPUT_FIELDS = ("backlinks", "extended", "profile", "soundex")


class GrampsObjectResourceHelper(GrampsJSONEncoder):
    """Gramps object helper class."""

    gramps_class_name: str
    include_record_versions = False

    def enable_record_versions(self, args: dict) -> None:
        """Opt in to stored hashes only for users who may edit records."""
        if args.get("versions") and has_permissions({PERM_EDIT_OBJ, PERM_VIEW_PRIVATE}):
            self.include_record_versions = True
            db = self.db_handle
            if isinstance(db, RestrictedDb):
                db.record_version_hash = hash_object

    def _add_record_versions(self, value):
        """Attach versions to records, including records in extended sections."""
        if isinstance(value, TableObject):
            if hasattr(value, "_record_version"):
                return
            db = self.db_handle
            version = (
                db.stored_record_version(value) if isinstance(db, RestrictedDb) else None
            )
            if version is None:
                record = value
                if any(key in vars(value) for key in _OBJECT_OUTPUT_FIELDS):
                    record = copy(value)
                    for key in _OBJECT_OUTPUT_FIELDS:
                        vars(record).pop(key, None)
                version = hash_object(record)
            # The encoder drops the leading underscore on output. Gramps
            # excludes private attributes from the object's stored state.
            value._record_version = version
        elif isinstance(value, list):
            for item in value:
                self._add_record_versions(item)
        elif isinstance(value, dict):
            for item in value.values():
                self._add_record_versions(item)

    def full_object(self, obj: T, args: dict, locale: GrampsLocale = glocale) -> T:
        """Get the full object with extended attributes and backlinks."""
        if self.include_record_versions:
            self._add_record_versions(obj)
        if args.get("backlinks"):
            obj.backlinks = get_backlinks(self.db_handle, obj.handle)
        if args.get("soundex"):
            if self.gramps_class_name not in ["Person", "Family"]:
                abort_with_message(
                    422, f"Option soundex is not allowed for {self.gramps_class_name}"
                )
            obj.soundex = get_soundex(self.db_handle, obj, self.gramps_class_name)
        obj = self.object_extend(obj, args, locale=locale)
        if self.include_record_versions and hasattr(obj, "extended"):
            self._add_record_versions(obj.extended)
        if args.get("profile") and (
            "all" in args["profile"] or "references" in args["profile"]
        ):
            if not hasattr(obj, "profile"):
                # create profile if doesn't exist
                obj.profile = {}
            obj.profile["references"] = get_reference_profile_for_object(
                self.db_handle,
                obj,
                locale=locale,
                name_format=args.get("name_format"),
            )
        return obj

    def object_extend(self, obj: T, args: dict, locale: GrampsLocale = glocale) -> T:
        """Extend the base object attributes as needed."""
        if "extend" in args:
            obj.extended = get_extended_attributes(self.db_handle, obj, args)
        return obj

    def sort_objects(
        self, objects: list[GrampsObject], args: dict, locale: GrampsLocale = glocale
    ) -> list:
        """Sort the list of objects as needed."""
        return sort_objects(
            self.db_handle, self.gramps_class_name, objects, args, locale=locale
        )

    def match_dates(self, objects: list[GrampsObject], date: str) -> list[GrampsObject]:
        """If supported filter objects using date mask."""
        if self.gramps_class_name in ["Event", "Media", "Citation"]:
            return match_dates(objects, date)
        return objects

    @property
    def db_handle(self) -> DbReadBase:
        """Get the readonly database instance."""
        return get_db_handle(readonly=True)

    @property
    def db_handle_writable(self) -> DbReadBase:
        """Get the writable database instance."""
        return get_db_handle(readonly=False)

    def get_object_from_gramps_id(self, gramps_id: str) -> GrampsObject:
        """Get the object given a Gramps ID."""
        query_method = self.db_handle.method(
            "get_%s_from_gramps_id", self.gramps_class_name
        )
        return query_method(gramps_id)

    def get_object_from_handle(self, handle: str) -> GrampsObject:
        """Get the object given a Gramps handle."""
        query_method = self.db_handle.method(
            "get_%s_from_handle", self.gramps_class_name
        )
        return query_method(handle)

    def _parse_object(self) -> GrampsObject:
        """Parse the object."""
        obj_dict = request.json
        if obj_dict is None:
            abort_with_message(400, "Empty object")
        if "_class" not in obj_dict:
            obj_dict["_class"] = self.gramps_class_name
        elif obj_dict["_class"] != self.gramps_class_name:
            abort_with_message(400, "Wrong object type")
        try:
            obj_dict = fix_object_dict(obj_dict)
            validate_object_dict(obj_dict)
        except ValueError as exc:
            abort_with_message(400, f"Error while processing object: {exc}")
        return gramps_object_from_dict(obj_dict)

    def has_handle(self, handle: str) -> bool:
        """Check if the handle exists in the database."""
        query_method = self.db_handle.method("has_%s_handle", self.gramps_class_name)
        return query_method(handle)


class VersionedObjectQueryArgs(DateFormatQueryArgs):
    """Shared arguments for reading stored Gramps objects."""

    versions = fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "If true, include a stored record_version for editors, "
                "including full records in extended."
            )
        },
    )


class GrampsObjectQueryArgs(VersionedObjectQueryArgs):
    """Query arguments for GET /object/<handle>."""

    backlinks = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include handles of objects referring to this object, grouped by object type."
        },
    )
    extend = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.ContainsOnly(
            choices=[
                "all",
                "citation_list",
                "event_ref_list",
                "family_list",
                "note_list",
                "parent_family_list",
                "person_ref_list",
                "placeref_list",
                "primary_parent_family",
                "place",
                "source_handle",
                "father_handle",
                "mother_handle",
                "media_list",
                "reporef_list",
                "tag_list",
                "backlinks",
                "child_ref_list",
            ]
        ),
        metadata={
            "description": "Comma-delimited list of keys for which to include full records in an 'extended' section. Use 'all' to include everything."
        },
    )
    formats = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of media format keys to include."
        },
    )
    format_options = fields.Str(
        validate=validate.Length(min=1),
        metadata={"description": "Options for media format processing."},
    )
    keys = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of top-level keys to return; all others are omitted."
        },
    )
    locale = fields.Str(
        load_default=None,
        validate=validate.Length(min=1, max=5),
        metadata={
            "description": "Language code of the locale to use where applicable. Must be a valid code from the available translations."
        },
    )
    name_format = fields.Str(
        validate=validate_name_format,
        metadata={
            "description": "Format string for name display (see gramps.gen.display.name for syntax)."
        },
    )
    precision = fields.Integer(
        load_default=3,
        validate=validate.Range(min=1, max=3),
        metadata={
            "description": "Number of significant time components in age/span"
            " strings when profile is used: 1=year only, 2=year+month,"
            " 3=year+month+day."
        },
    )
    profile = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.ContainsOnly(
            choices=[
                "all",
                "self",
                "families",
                "events",
                "age",
                "span",
                "ratings",
                "references",
                "participants",
                "name",
            ]
        ),
        metadata={
            "description": "Comma-delimited list of profile sections to include. 'name': for people, names only, without birth/death and with no further database lookups; combined with other options, or for other objects, it acts like 'self'; 'self': name/sex/birth/death; 'families': family summaries; 'events': event list; 'age': age at events; 'span': elapsed time; 'ratings': citation count and confidence; 'references': referring objects; 'participants': event participants (people and families). Use 'all' for everything."
        },
    )
    skipkeys = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of top-level keys to omit from the response; all others are kept."
        },
    )
    place_hierarchy = fields.Boolean(
        load_default=True,
        metadata={
            "description": "If false, omit parent place hierarchy from the place profile. Only relevant when profile is requested for places."
        },
    )
    soundex = fields.Boolean(
        load_default=False,
        metadata={"description": "If true, include the soundex code for the surname."},
    )
    strip = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, strip keys with empty values from the response."
        },
    )


def object_request_body(gramps_class_name: str) -> dict:
    """Build the requestBody doc for a Gramps object mutation endpoint.

    The payload is the object itself, so it is documented by referencing
    the object's already-registered component schema rather than an
    opaque `type: object`. The schema is shared with the response and
    includes response decorations and the optional PUT version precondition.
    """
    return {
        "required": True,
        "content": {
            "application/json": {
                "schema": {
                    "$ref": f"#/components/schemas/{gramps_class_name}",
                }
            }
        },
        "description": (
            f"The {gramps_class_name} object to store. The `_class` field is "
            f"optional; if present it must be `{gramps_class_name}`. "
            "PUT accepts the optional `record_version` returned by GET with "
            "`versions=1`. Omit it from POST."
        ),
    }


class GrampsObjectResource(GrampsObjectResourceHelper, Resource):
    """Resource for a single object."""

    @api_blueprint.response(200, Schema())
    @api_blueprint.arguments(GrampsObjectQueryArgs, location="query")
    @request_cache_decorator
    def get(self, args: dict, handle: str) -> ResponseReturnValue:
        """Get the object."""
        self.enable_record_versions(args)
        try:
            obj = self.get_object_from_handle(handle)
        except HandleError:
            abort(404)
        if obj is None:
            # the private proxy returns None for private objects
            abort(404)
        locale = get_locale_for_language(
            args["locale"], default=True, date_format=args["date_format"]
        )
        is_plain = not (set(request.args) - {"jwt"})
        etag = hash_object(obj) if is_plain else None
        return self.response(
            200,
            self.full_object(obj, args, locale=locale),
            args,
            etag=etag,
        )

    def delete(self, handle: str) -> ResponseReturnValue:
        """Delete the object."""
        require_permissions([PERM_DEL_OBJ])
        try:
            self.get_object_from_handle(handle)
        except HandleError:
            abort(404)
        trans_dict = delete_object(
            self.db_handle_writable, handle, self.gramps_class_name
        )
        tree = get_tree_from_jwt_or_fail()
        # update usage
        if self.gramps_class_name == "Person":
            update_usage_people()
        elif self.gramps_class_name == "Media":
            run_task(update_media_usage_task, tree=tree, user_id=get_jwt_identity())
        # update search indices
        trans_dict_to_reindex = remove_deleted_from_search_indices(tree, trans_dict)
        if trans_dict_to_reindex:
            run_task(
                update_search_indices_from_transaction,
                trans_dict=trans_dict_to_reindex,
                tree=tree,
                user_id=get_jwt_identity(),
            )
        return self.response(200, trans_dict, total_items=len(trans_dict))

    def put(self, handle: str) -> ResponseReturnValue:
        """Modify an existing object.

        A stale record_version returns 409 with reason record_changed and
        current_change in the error body. If-Match still uses the plain GET ETag.
        A successful versioned save includes record_version in each new snapshot.
        """
        require_permissions([PERM_EDIT_OBJ])
        payload = request.json
        has_version = isinstance(payload, dict) and "record_version" in payload
        version = payload.pop("record_version") if has_version else None
        etags = tuple(request.if_match)
        read_db = self.db_handle
        db_handle = self.db_handle_writable
        with DbTxn(f"Edit {self.gramps_class_name}", db_handle) as trans:
            if has_version or etags:
                table = KEY_TO_NAME_MAP[CLASS_TO_KEY_MAP[self.gramps_class_name]]
                lock_record_for_update(db_handle, table, handle)
            stored = get_object_or_none(db_handle, self.gramps_class_name, handle)
            if stored is None:
                abort(404)
            if has_version:
                check_record_version(stored, version)
            if etags:
                visible = stored
                if isinstance(read_db, RestrictedDb):
                    # Legacy ETags hash the visible object, even for a filtered editor.
                    visible = get_object_or_none(
                        RestrictedDb(db_handle, read_db.policy),
                        self.gramps_class_name,
                        handle,
                    )
                current_etag = hash_object(visible)
                if any(etag != current_etag for etag in etags):
                    abort_with_message(412, "Resource does not match provided ETag")
            if has_version:
                for key in _OBJECT_OUTPUT_FIELDS:
                    payload.pop(key, None)
            obj = self._parse_object()
            if not obj:
                abort_with_message(400, "Empty object")
            if (has_version or etags) and obj.handle != handle:
                abort_with_message(400, "Object handle does not match request path")
            refuse_less_exact(db_handle, self.gramps_class_name, obj)
            try:
                update_object(db_handle, obj, trans)
            except ValueError:
                abort_with_message(400, "Error while updating object")
            trans_dict = transaction_to_json(trans)
        # update search index
        tree = get_tree_from_jwt_or_fail()
        user_id = get_jwt_identity()
        run_task(
            update_search_indices_from_transaction,
            trans_dict=trans_dict,
            tree=tree,
            user_id=user_id,
        )
        if has_version:
            add_transaction_record_versions(trans_dict)
        return self.response(200, trans_dict, total_items=len(trans_dict))


class GrampsObjectsQueryArgs(VersionedObjectQueryArgs):
    """Query arguments for GET /objects/."""

    backlinks = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include handles of objects referring to this object, grouped by object type."
        },
    )
    dates = fields.Str(
        load_default=None,
        validate=validate.Regexp(
            r"^([0-9]+|\*)/([1-9]|1[0-2]|\*)/([1-9]|1[0-9]|2[0-9]|3[0-1]|\*)$|"
            r"^-[0-9]+/([1-9]|1[0-2])/([1-9]|1[0-9]|2[0-9]|3[0-1])$|"
            r"^[0-9]+/([1-9]|1[0-2])/([1-9]|1[0-9]|2[0-9]|3[0-1])-$|"
            r"^[0-9]+/([1-9]|1[0-2])/([1-9]|1[0-9]|2[0-9]|3[0-1])-"
            r"[0-9]+/([1-9]|1[0-2])/([1-9]|1[0-9]|2[0-9]|3[0-1])$"
        ),
        metadata={
            "description": "Date range filter. Formats: '-y/m/d' (before), 'y/m/d-' (after), 'y/m/d-y/m/d' (range). Components may use '*' as wildcard."
        },
    )
    extend = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.ContainsOnly(
            choices=[
                "all",
                "citation_list",
                "event_ref_list",
                "family_list",
                "note_list",
                "parent_family_list",
                "person_ref_list",
                "placeref_list",
                "primary_parent_family",
                "place",
                "source_handle",
                "father_handle",
                "mother_handle",
                "media_list",
                "reporef_list",
                "tag_list",
                "backlinks",
                "child_ref_list",
            ]
        ),
        metadata={
            "description": "Comma-delimited list of keys for which to include full records in an 'extended' section. Use 'all' to include everything."
        },
    )
    filter = fields.Str(
        validate=validate.Length(min=1),
        metadata={"description": "Name of an existing custom filter to apply."},
    )
    formats = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of media format keys to include."
        },
    )
    format_options = fields.Str(
        validate=validate.Length(min=1),
        metadata={"description": "Options for media format processing."},
    )
    gramps_id = fields.Str(
        validate=validate.Length(min=1),
        metadata={
            "description": "An alternate user-managed Gramps identifier. If provided, returns only the matching object."
        },
    )
    handles = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of handles to fetch. If provided, returns only the matching objects (non-existing handles are silently skipped)."
        },
    )
    keys = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of top-level keys to return; all others are omitted."
        },
    )
    locale = fields.Str(
        load_default=None,
        validate=validate.Length(min=1, max=5),
        metadata={
            "description": "Language code of the locale to use where applicable. Must be a valid code from the available translations."
        },
    )
    page = fields.Integer(
        load_default=0,
        validate=validate.Range(min=1),
        metadata={
            "description": "Page number of the result subset to return. If omitted, all results are returned."
        },
    )
    pagesize = fields.Integer(
        load_default=20,
        validate=validate.Range(min=1),
        metadata={"description": "Number of items per page when pagination is active."},
    )
    precision = fields.Integer(
        load_default=3,
        validate=validate.Range(min=1, max=3),
        metadata={
            "description": "Number of significant time components in age/span"
            " strings when profile is used: 1=year only, 2=year+month,"
            " 3=year+month+day."
        },
    )
    profile = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.ContainsOnly(
            choices=[
                "all",
                "self",
                "families",
                "events",
                "age",
                "span",
                "ratings",
                "references",
                "participants",
                "name",
            ]
        ),
        metadata={
            "description": "Comma-delimited list of profile sections to include. 'name': for people, names only, without birth/death and with no further database lookups; combined with other options, or for other objects, it acts like 'self'; 'self': name/sex/birth/death; 'families': family summaries; 'events': event list; 'age': age at events; 'span': elapsed time; 'ratings': citation count and confidence; 'references': referring objects; 'participants': event participants (people and families). Use 'all' for everything."
        },
    )
    rules = fields.Str(
        validate=validate.Length(min=1),
        metadata={
            "description": 'Inline filter expression as JSON: {"function": "and"|"or"|"one", "invert": bool, "rules": [{"name": str, "values": [...], "regex": bool}]}.'
        },
    )
    skipkeys = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited list of top-level keys to omit from the response; all others are kept."
        },
    )
    sort = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        metadata={
            "description": "Comma-delimited sort keys, prefix with '-' for descending. Available keys: birth, change, death, gender, gramps_id, name, private, soundex, surname."
        },
    )
    place_hierarchy = fields.Boolean(
        load_default=True,
        metadata={
            "description": "If false, omit parent place hierarchy from the place profile. Only relevant when profile is requested for places."
        },
    )
    soundex = fields.Boolean(
        load_default=False,
        metadata={"description": "If true, include the soundex code for the surname."},
    )
    strip = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, strip keys with empty values from the response."
        },
    )
    filemissing = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, return only media objects whose file is missing from storage (media endpoint only)."
        },
    )
    name_format = fields.Str(
        validate=validate_name_format,
        metadata={
            "description": "Format string for name display (see gramps.gen.display.name for syntax)."
        },
    )


class GrampsObjectsResource(GrampsObjectResourceHelper, Resource):
    """Resource for multiple objects."""

    def _short_list_rows(
        self, keys, args, *, handles=None, total=None, sort=None, locale=glocale
    ):
        """Project stored records through the same database as the object path."""
        if keys is None:
            return None
        db = self.db_handle
        obj_key = CLASS_TO_KEY_MAP[self.gramps_class_name]
        self.filter_only_keys = keys

        def extract(obj):
            return self.extract_objects(self.full_object(obj, args, locale=locale))

        try:
            if handles is not None:
                rows = []
                for handle in handles:
                    if not handle:
                        continue
                    try:
                        data = db._get_raw_data(obj_key, handle)
                    except HandleError:
                        continue
                    if data is None:
                        continue
                    row = self.project_stored_record(data, keys)
                    if row is not None:
                        rows.append(row)
                        continue
                    try:
                        obj = (
                            data_to_object(data)
                            if isinstance(data, dict) and data
                            else self.get_object_from_handle(handle)
                        )
                    except HandleError:
                        continue
                    if obj is not None:
                        rows.append(extract(obj))
                return rows, len(rows) if total is None else total

            sort_keys = get_raw_sort_key_functions(self.gramps_class_name, locale)
            if self.gramps_class_name == "Tag":
                sort_keys["name"] = lambda data: locale.sort_key(data["name"])
            elif self.gramps_class_name == "Event":
                sort_keys["date"] = stored_date_sort_value
            order = _parse_sort_keys(sort, sort_keys)
            if order is None:
                return None
            sort_values = [sort_keys[name] for name, _ in order]
            kinds = {"gramps_id": str, "name": str, "change": int, "private": bool}
            sort_fields = [(name, kinds[name]) for name, _ in order if name in kinds]
            sort_date = any(name == "date" for name, _ in order)
            page = args["page"]
            ordered = []
            for _, data in db._iter_raw_data(obj_key):
                if (
                    not isinstance(data, dict)
                    or data.get("_class") != self.gramps_class_name
                    or type(data.get("handle")) is not str
                    or any(
                        type(data.get(name)) is not kind for name, kind in sort_fields
                    )
                ):
                    return None
                try:
                    values = tuple(key(data) for key in sort_values)
                except (KeyError, TypeError, ValueError):
                    return None
                handle = data["handle"]
                if page:
                    # The object sort loads even off-page records. Let it
                    # handle unusual state that could fail during that load.
                    if not matches_stored_record(data, self.gramps_class_name):
                        return None
                    ordered.append((handle, values, data, None))
                    continue
                row = self.project_stored_record(data, keys)
                obj = None
                if row is None:
                    # Use the same access-checked state as the live iterator.
                    obj = data_to_object(data)
                    handle = obj.handle
                    if sort_date and data["date"] is None:
                        obj.get_date_object()  # live date sorting fills in a null date
                ordered.append((handle, values, row, obj))
            try:
                ordered.sort(key=itemgetter(0))
                for index, (_, reverse) in enumerate(order):
                    ordered.sort(key=lambda row: row[1][index], reverse=reverse)
            except (TypeError, ValueError):
                return None
            total = len(ordered)
            if page:
                offset = (page - 1) * args["pagesize"]
                ordered = ordered[offset : offset + args["pagesize"]]
                return [
                    self.project_stored_record(data, keys) for _, _, data, _ in ordered
                ], total
            return [
                row if row is not None else extract(obj) for _, _, row, obj in ordered
            ], total
        except NotImplementedError:
            # Older backends may only be able to supply full objects.
            return None

    def _short_list_response(self, rows, total):
        """Send a projection with the normal list response headers."""
        return self.response(
            200,
            rows,
            total_items=total,
            already_extracted=True,
        )

    @api_blueprint.response(200, Schema(many=True))
    @api_blueprint.arguments(GrampsObjectsQueryArgs, location="query")
    @request_cache_decorator
    def get(self, args: dict) -> ResponseReturnValue:
        """Get all objects."""
        return self._get_unscoped(args)

    def _get_unscoped(self, args: dict) -> ResponseReturnValue:
        """Serve the regular list, lookup, or filtered page."""
        self.enable_record_versions(args)
        limit_page(args)
        locale = get_locale_for_language(
            args["locale"], default=True, date_format=args["date_format"]
        )
        if "gramps_id" in args:
            obj = self.get_object_from_gramps_id(args["gramps_id"])
            if obj is None:
                abort(404)
            return self.response(
                200,
                [self.full_object(obj, args, locale=locale)],
                args,
                total_items=1,
            )

        keys = args.get("keys")
        if (
            not keys
            or frozenset(keys) not in _SHORT_FIELDS.get(request.endpoint, ())
            or not request.args.keys() <= _SHORT_LIST_ARGS
        ):
            keys = None

        if "handles" in args:
            objects = []
            handles = args["handles"]
            total = None
            if list_cap():
                handles = [handle for handle in handles if self.has_handle(handle)]
                total = len(handles)
                offset = (args["page"] - 1) * args["pagesize"]
                handles = handles[offset : offset + args["pagesize"]]
            rows = self._short_list_rows(
                keys, args, handles=handles, total=total, locale=locale
            )
            if rows is not None:
                return self._short_list_response(*rows)
            for handle in handles:
                try:
                    obj = self.get_object_from_handle(handle)
                except HandleError:
                    continue
                if obj is None:
                    # hidden by the access policy, so as if it didn't exist
                    continue
                objects.append(self.full_object(obj, args, locale=locale))
            return self.response(
                200, objects, args, total_items=len(objects) if total is None else total
            )

        query_method = self.db_handle.method("get_%s_handles", self.gramps_class_name)
        assert query_method is not None  # type checker
        # not Gramps' database-backed sort order, which sorts by values that
        # may be hidden, e.g. private names
        sort = args.get(
            "sort", ["name"] if self.gramps_class_name == "Tag" else ["gramps_id"]
        )

        # if a single page is requested and no filtering is needed, try to sort
        # the handles without loading all objects to memory
        if args["page"] > 0 and not (
            "filter" in args
            or "rules" in args
            or args["dates"]
            or (self.gramps_class_name == "Media" and args.get("filemissing"))
        ):
            offset = (args["page"] - 1) * args["pagesize"]
            # sort and page in SQL if possible
            page = page_handles_in_sql(
                self.db_handle,
                self.gramps_class_name,
                sort,
                offset,
                args["pagesize"],
                locale=locale,
            )
            if page is None:
                sorted_handles = sort_handles_by_raw_data(
                    self.db_handle,
                    self.gramps_class_name,
                    query_method(),
                    sort,
                    locale=locale,
                    try_sql=False,
                )
                if sorted_handles is not None:
                    page = (
                        sorted_handles[offset : offset + args["pagesize"]],
                        len(sorted_handles),
                    )
            if page is not None:
                page_handles, total_items = page
                rows = self._short_list_rows(
                    keys, args, handles=page_handles, total=total_items, locale=locale
                )
                if rows is not None:
                    return self._short_list_response(*rows)
                objects = []
                for handle in page_handles:
                    try:
                        obj = self.get_object_from_handle(handle)
                    except HandleError:
                        # object was deleted after the handles were fetched
                        continue
                    if obj is None:
                        # object is no longer included by a proxy database
                        continue
                    objects.append(self.full_object(obj, args, locale=locale))
                return self.response(200, objects, args, total_items=total_items)

        # ordered by handle, so ties are broken like in sort_handles_by_raw_data
        if "filter" in args or "rules" in args:
            # filter the handles before loading objects, so that only the
            # matching objects are loaded (rules evaluated in SQL, like
            # MatchesQuery, load no other object at all)
            handles = sorted(query_method())
            matching = set(
                apply_filter(self.db_handle, args, self.gramps_class_name, handles)
            )
            refused = chart_error(len(matching))
            if refused is not None:
                return refused
            filtered_total = None
            if list_cap() and not args["dates"] and not args.get("filemissing"):
                ordered = sort_handles_by_raw_data(
                    self.db_handle,
                    self.gramps_class_name,
                    [handle for handle in handles if handle in matching],
                    sort,
                    locale=locale,
                    try_sql=False,
                )
                if ordered is not None:
                    filtered_total = len(ordered)
                    offset = (args["page"] - 1) * args["pagesize"]
                    handles = ordered[offset : offset + args["pagesize"]]
            objects = []
            for handle in handles:
                if handle not in matching:
                    continue
                try:
                    obj = self.get_object_from_handle(handle)
                except HandleError:
                    # object was deleted after the handles were fetched
                    continue
                if obj is not None:
                    objects.append(obj)
            if filtered_total is not None:
                return self.response(
                    200,
                    [self.full_object(obj, args, locale=locale) for obj in objects],
                    args,
                    total_items=filtered_total,
                )
        else:
            rows = self._short_list_rows(keys, args, sort=sort, locale=locale)
            if rows is not None:
                return self._short_list_response(*rows)
            # load all objects to memory
            objects_name = GRAMPS_OBJECT_PLURAL[self.gramps_class_name]
            iter_objects_method = self.db_handle.method("iter_%s", objects_name)
            assert iter_objects_method is not None  # type checker
            objects = sorted(iter_objects_method(), key=lambda obj: obj.handle)

        if self.gramps_class_name == "Media" and args.get("filemissing"):
            objects = filter_missing_files(objects)

        if args["dates"]:
            objects = self.match_dates(objects, args["dates"])

        objects = self.sort_objects(objects, sort, locale=locale)

        total_items = len(objects)

        if args["page"] > 0:
            offset = (args["page"] - 1) * args["pagesize"]
            objects = objects[offset : offset + args["pagesize"]]

        return self.response(
            200,
            [self.full_object(obj, args, locale=locale) for obj in objects],
            args,
            total_items=total_items,
        )

    @api_blueprint.response(201, Schema(many=True))
    def post(self) -> ResponseReturnValue:
        """Post a new object."""
        require_permissions([PERM_ADD_OBJ])
        # check quota
        if self.gramps_class_name == "Person":
            check_quota_people(to_add=1)
        obj = self._parse_object()
        if not obj:
            abort_with_message(400, "Empty object")
        refuse_borrowed_births(self.db_handle, [obj])
        db_handle = self.db_handle_writable
        with DbTxn(f"New {self.gramps_class_name}", db_handle) as trans:
            try:
                add_object(db_handle, obj, trans, fail_if_exists=True)
            except ValueError:
                abort_with_message(400, "Error while adding object")
            trans_dict = transaction_to_json(trans)
        # update usage
        if self.gramps_class_name == "Person":
            update_usage_people()
        # update search index
        tree = get_tree_from_jwt_or_fail()
        user_id = get_jwt_identity()
        run_task(
            update_search_indices_from_transaction,
            trans_dict=trans_dict,
            tree=tree,
            user_id=user_id,
        )
        return self.response(201, trans_dict, total_items=len(trans_dict))


class GrampsObjectProtectedResource(GrampsObjectResource, ProtectedResource):
    """Resource for a single object, requiring authentication."""


class GrampsObjectsProtectedResource(GrampsObjectsResource, ProtectedResource):
    """Resource for a multiple objects, requiring authentication."""


class OwnFamilyObjectsQueryArgs(GrampsObjectsQueryArgs, OwnFamilyQueryArgs):
    """Query arguments for object lists that the map can scope."""


class OwnFamilyObjectsProtectedResource(GrampsObjectsProtectedResource):
    """Protected object lists used by the own-family map."""

    @api_blueprint.response(200, Schema(many=True))
    @api_blueprint.arguments(OwnFamilyObjectsQueryArgs, location="query")
    @request_cache_decorator
    def get(self, args: dict) -> ResponseReturnValue:
        """Get objects, optionally scoped to the family of a person."""
        if "own_family" not in args:
            return self._get_unscoped(args)
        if (
            "profile" in args
            or args["backlinks"]
            or set(args.get("extend", [])) - {"tag_list"}
        ):
            abort_with_message(422, "Own-family lists only support tag_list expansion")

        limit_page(args)
        locale = get_locale_for_language(
            args["locale"], default=True, date_format=args["date_format"]
        )
        self.enable_record_versions(args)
        db = self.db_handle
        scope = OwnFamilyScope(db, args["own_family"])
        records = getattr(
            scope,
            {"Person": "people", "Family": "families", "Event": "events"}[
                self.gramps_class_name
            ],
        )
        handles = (
            [handle for handle in dict.fromkeys(args["handles"]) if handle in records]
            if "handles" in args
            else sorted(records)
        )
        if "gramps_id" in args:
            handles = [
                handle
                for handle in handles
                if records[handle].gramps_id == args["gramps_id"]
            ]
        if "filter" in args or "rules" in args:
            # Keep the same chart ceiling even when the scope trims the chart.
            candidates = (
                sorted(db.get_person_handles())
                if handles and is_metered_chart()
                else handles
            )
            matching = set(apply_filter(db, args, self.gramps_class_name, candidates))
            refused = chart_error(len(matching))
            if refused is not None:
                return refused
            handles = [handle for handle in handles if handle in matching]
        # The scope also prunes relationships inside the selected records.
        # Stored projections would preserve those out-of-scope links.
        objects = [scope.map_record(records[handle]) for handle in handles]
        if args["dates"]:
            objects = self.match_dates(objects, args["dates"])
        if "sort" in args or "handles" not in args:
            objects = self.sort_objects(
                objects, args.get("sort", ["gramps_id"]), locale=locale
            )
        total_items = len(objects)
        if args["page"]:
            offset = (args["page"] - 1) * args["pagesize"]
            objects = objects[offset : offset + args["pagesize"]]
        if self.include_record_versions:
            for obj in objects:
                stored = records[obj.handle]
                self._add_record_versions(stored)
                obj._record_version = stored._record_version
        return self.response(
            200,
            [self.full_object(obj, args, locale=locale) for obj in objects],
            args,
            total_items=total_items,
        )
