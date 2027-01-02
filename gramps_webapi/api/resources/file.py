#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2020        Christopher Horn
# Copyright (C) 2020, 2021  David Straub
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

"""Endpoint for up- and downloading media files."""

import json
import os
from http import HTTPStatus
from typing import Dict

from flask import Response, abort, request
from flask_jwt_extended import get_jwt_identity
from gramps.gen.db import DbTxn
from gramps.gen.errors import HandleError
from gramps.gen.lib import Media
from marshmallow import Schema
from webargs import fields

from ...auth import add_tree_usage_media
from ...auth.const import PERM_EDIT_OBJ
from ...util import get_extension
from ..auth import require_permissions
from ..blueprint import api_blueprint
from ..file import normalize_media_path, process_file
from ..media import check_quota_media, get_media_handler
from ..tasks import run_task, update_media_usage_task
from ..util import (
    abort_with_message,
    get_db_handle,
    get_tree_from_jwt,
    get_tree_from_jwt_or_fail,
)
from . import ProtectedResource
from .db_backend import lock_record_for_update
from .util import (
    add_transaction_record_versions,
    check_record_version,
    transaction_to_json,
    update_object,
)


class MediaFileGetQueryArgs(Schema):
    """Query arguments for GET /media/<handle>/file."""

    download = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, return the file as an attachment (forces download)."
        },
    )
    jwt = fields.String(
        required=False,
        metadata={
            "description": "JWT token for download authentication (used when the browser fetches the file directly)."
        },
    )


class MediaFilePutQueryArgs(Schema):
    """Query arguments for PUT /media/<handle>/file."""

    uploadmissing = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, upload a missing file for an existing media object without modifying the object record."
        },
    )
    record_version = fields.String(
        metadata={
            "description": "Refuse the upload if the media record no longer has this version."
        },
    )


class MediaFileResource(ProtectedResource):
    """Resource for media files."""

    @api_blueprint.arguments(MediaFileGetQueryArgs, location="query")
    def get(self, args: Dict, handle) -> Response:
        """Download a file."""
        db_handle = get_db_handle()
        try:
            obj = db_handle.get_media_from_handle(handle)
        except HandleError:
            abort(HTTPStatus.NOT_FOUND)
        if obj is None:
            # the private proxy returns None for private objects
            abort(HTTPStatus.NOT_FOUND)
        tree = get_tree_from_jwt()
        handler = get_media_handler(db_handle, tree).get_file_handler(
            handle, db_handle=db_handle
        )
        download = bool(args.get("download"))
        filename = os.path.basename(normalize_media_path(obj.path))
        return handler.send_file(
            etag=obj.checksum, download=download, filename=filename
        )

    @api_blueprint.arguments(MediaFilePutQueryArgs, location="query")
    def put(self, args: Dict, handle: str) -> Response:
        """Upload a file and update the media object."""
        require_permissions([PERM_EDIT_OBJ])
        db_handle = get_db_handle()
        try:
            obj: Media = db_handle.get_media_from_handle(handle)
        except HandleError:
            abort(HTTPStatus.NOT_FOUND)
        if obj is None:
            abort(HTTPStatus.NOT_FOUND)
        etags = tuple(request.if_match)
        version = args.get("record_version")
        if version is None and any(etag != obj.checksum for etag in etags):
            abort_with_message(412, "ETag mismatch. Resource has been modified.")
        mime = request.mimetype
        if not mime:
            abort_with_message(HTTPStatus.NOT_ACCEPTABLE, "Media type not recognized")
        checksum, size, f = process_file(request.stream)
        tree = get_tree_from_jwt_or_fail()
        db_handle = get_db_handle(readonly=False)
        trans_dict = None
        # The upload body arrived before the lock. Use the current record for
        # both the preconditions and the file fields.
        with f, DbTxn("Edit Media Object", db_handle) as trans:
            lock_record_for_update(db_handle, "media", handle)
            try:
                obj = db_handle.get_media_from_handle(handle)
            except HandleError:
                abort(HTTPStatus.NOT_FOUND)
            if version is not None:
                check_record_version(obj, version)
            if any(etag != obj.checksum for etag in etags):
                abort_with_message(412, "ETag mismatch. Resource has been modified.")

            media_handler = get_media_handler(db_handle, tree)
            file_handler = media_handler.get_file_handler(handle, db_handle=db_handle)
            if checksum == obj.checksum and (
                not args["uploadmissing"] or file_handler.file_exists()
            ):
                abort_with_message(
                    HTTPStatus.CONFLICT,
                    "Uploaded file has the same checksum as the existing media object",
                )
            if args["uploadmissing"]:
                if checksum != obj.checksum:
                    abort_with_message(
                        HTTPStatus.CONFLICT, "Uploaded file has the wrong checksum"
                    )
                size_delta = size
                check_quota_media(to_add=size_delta, tree=tree)
                try:
                    media_handler.upload_file(f, checksum, mime, path=obj.get_path())
                except ValueError:
                    abort_with_message(HTTPStatus.FORBIDDEN, "File access not allowed")
            else:
                if not get_extension(mime):
                    abort_with_message(
                        HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Media type not supported"
                    )
                try:
                    size_old = file_handler.get_file_size()
                except FileNotFoundError:
                    size_old = 0
                size_delta = size - size_old
                if size_delta > 0:
                    check_quota_media(to_add=size_delta, tree=tree)
                media_handler.upload_file(f, checksum, mime)
                obj.set_checksum(checksum)
                obj.set_path(media_handler.get_default_filename(checksum, mime))
                obj.set_mime_type(mime)
                try:
                    update_object(db_handle, obj, trans)
                except (AttributeError, ValueError):
                    abort_with_message(400, "Error while updating object")
                trans_dict = transaction_to_json(trans)
        if size_delta > 0:
            add_tree_usage_media(tree, size_delta)
        run_task(update_media_usage_task, tree=tree, user_id=get_jwt_identity())
        if trans_dict is None:
            return Response(status=200)
        if version is not None:
            add_transaction_record_versions(trans_dict)
        return Response(
            response=json.dumps(trans_dict), status=200, mimetype="application/json"
        )
