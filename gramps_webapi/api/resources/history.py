#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2024      David Straub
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

"""Database Transaction history endpoints."""

import hashlib
import json
from itertools import islice
from typing import Dict

from flask import Response
from flask_jwt_extended import get_jwt, get_jwt_identity
from gramps.gen.db import REFERENCE_KEY
from gramps.gen.db.dbconst import KEY_TO_CLASS_MAP, TXNADD, TXNDEL, TXNUPD
from marshmallow import Schema
from webargs import fields, validate

from ...auth import get_all_user_details
from ...auth.const import (
    CLAIM_TOKEN_VERSION,
    PERM_ADD_OBJ,
    PERM_DEL_OBJ,
    PERM_EDIT_OBJ,
    PERM_VIEW_PRIVATE,
)
from ...types import ResponseReturnValue
from ..access import RestrictedDb
from ..auth import require_permissions
from ..cache import get_user_dict
from ..tasks import (
    AsyncResult,
    make_task_response,
    process_transactions,
    run_task,
    old_unchanged,
)
from ..util import (
    abort_with_message,
    get_db_handle,
    get_tree_from_jwt_or_fail,
)
from ..blueprint import api_blueprint
from ..member_limits import limit_page, news_change_cap
from . import ProtectedResource
from .schemas import HistoryUserSchema, ObjectChangeSchema, UndoTransactionSchema
from .util import etag_unchanged, get_object_or_none, reverse_transaction

# The history keeps values that somebody removed on purpose, such as an address or a
# phone number. Only the people who look after the tree may read it.
HISTORY_PERMISSIONS = [PERM_VIEW_PRIVATE, PERM_EDIT_OBJ]

# The records that the news name. A change to anything else is not news.
NEWS_CLASSES = frozenset(
    {
        "Person",
        "Family",
        "Event",
        "Media",
        "Place",
        "Note",
        "Source",
        "Citation",
        "Repository",
    }
)

trans_code = {"delete": TXNDEL, "add": TXNADD, "update": TXNUPD}
OBJECT_CLASSES = sorted(set(KEY_TO_CLASS_MAP.values()))


class TransactionsHistoryQueryArgs(Schema):
    """Query arguments for GET /transactions/history/."""

    old = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data before the change."
        },
    )
    new = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data after the change."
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
    sort = fields.Str(
        validate=validate.Length(min=1),
        metadata={
            "description": "Sort order for transactions. Use 'id' for ascending or '-id' for descending."
        },
    )
    before = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only transactions committed before this time."
        },
    )
    after = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only transactions committed after this time."
        },
    )
    before_id = fields.Integer(
        load_default=None,
        validate=validate.Range(min=0),
        metadata={
            "description": "Transaction ID; if provided, return only transactions with an id strictly less than this value. Unlike the timestamp-based `before`/`after` cursor, this is exact and has no floating-point precision loss."
        },
    )
    after_id = fields.Integer(
        load_default=None,
        validate=validate.Range(min=0),
        metadata={
            "description": "Transaction ID; if provided, return only transactions with an id strictly greater than this value. Unlike the timestamp-based `before`/`after` cursor, this is exact and has no floating-point precision loss. 0 means 'from the beginning'."
        },
    )
    user = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.Length(min=1),
        metadata={
            "description": "Comma-delimited user names; if provided, return only transactions made by these users. Names that are not a user of this tree match nothing."
        },
    )


class TransactionsHistoryResource(ProtectedResource):
    """Resource for database transaction history."""

    @api_blueprint.response(200, UndoTransactionSchema(many=True))
    @api_blueprint.arguments(TransactionsHistoryQueryArgs, location="query")
    def get(self, args: Dict) -> Response:
        """Return a list of transactions."""
        require_permissions(HISTORY_PERMISSIONS)
        db_handle = get_db_handle()
        undodb = db_handle.undodb

        # the ETag covers the resolved IDs: renaming a user changes what a name
        # matches without necessarily changing the matching count
        user_ids = resolve_user_ids(args.get("user"))
        max_id, count = undodb.get_transactions_state(
            before=args["before"],
            after=args["after"],
            before_id=args["before_id"],
            after_id=args["after_id"],
            user_ids=user_ids,
        )
        etag = transactions_etag({**args, "user_ids": user_ids}, max_id, count)
        if etag_unchanged(etag):
            return transactions_response(None, count=count, etag=etag)

        ascending = args.get("sort") != "-id"
        transactions, count = undodb.get_transactions(
            page=args["page"],
            pagesize=args["pagesize"],
            old_data=args["old"],
            new_data=args["new"],
            ascending=ascending,
            before=args["before"],
            after=args["after"],
            before_id=args["before_id"],
            after_id=args["after_id"],
            user_ids=user_ids,
            known_count=count,
        )

        # replace user IDs by user name
        user_dict = get_user_dict(transaction_user_ids(transactions))
        transactions = [
            fix_transaction_user(transaction, user_dict) for transaction in transactions
        ]
        return transactions_response(json.dumps(transactions), count=count, etag=etag)


class NewsQueryArgs(Schema):
    """Query arguments for GET /news/."""

    page = fields.Integer(load_default=1, validate=validate.Range(min=1))
    pagesize = fields.Integer(load_default=20, validate=validate.Range(min=1, max=100))


class NewsResource(ProtectedResource):
    """Who changed which kind of record, and nothing of what the records say."""

    @api_blueprint.arguments(NewsQueryArgs, location="query")
    def get(self, args: Dict) -> Response:
        """Return up to 100 transactions without messages or record contents.

        Metered readers receive up to 5,000 changes per page.
        """
        limit_page(args)
        require_permissions([PERM_VIEW_PRIVATE])
        db_handle = get_db_handle()
        restricted = isinstance(db_handle, RestrictedDb)
        max_id, count = (
            db_handle.news_state()
            if restricted
            else db_handle.undodb.get_transactions_state()
        )
        own_id = get_jwt_identity()
        remaining = news_change_cap()
        etag = transactions_etag(
            {**args, "news": own_id, "change_cap": remaining}, max_id, count
        )
        if etag_unchanged(etag):
            return transactions_response(None, count=count, etag=etag)
        if restricted:
            transactions, count = db_handle.news(
                page=args["page"], pagesize=args["pagesize"], known_count=count
            )
        else:
            transactions, count = db_handle.undodb.get_transactions(
                page=args["page"],
                pagesize=args["pagesize"],
                old_data=False,
                new_data=False,
                ascending=False,
                known_count=count,
            )
        user_dict = get_user_dict(transaction_user_ids(transactions))
        news = []
        for index, transaction in enumerate(transactions, start=1):
            # Even a transaction with no visible changes costs one row.
            later = len(transactions) - index
            limit = None if remaining is None else max(0, remaining - later)
            item = news_transaction(transaction, user_dict, own_id, limit)
            news.append(item)
            if remaining is not None:
                remaining -= max(1, len(item["changes"]))
        return transactions_response(json.dumps(news), count=count, etag=etag)


def news_transaction(
    transaction: Dict, user_dict: Dict, own_id: str, limit: int | None = None
) -> Dict:
    """Name the author and the changed records. Leave out every other value."""
    user_id = transaction["connection"]["user_id"]
    user = user_dict.get(user_id) or {}
    name = user.get("name") or ""
    changes = (
        {key: change[key] for key in ("obj_class", "obj_handle", "trans_type")}
        for change in transaction["changes"]
        if change["obj_class"] in NEWS_CLASSES
    )
    item = {
        "timestamp": transaction["timestamp"],
        "undo": bool(transaction.get("undo")),
        # The service that applies a relative's suggestion marks its transactions so.
        "applied": (transaction.get("description") or "").startswith("ft-"),
        "own": user_id is not None and str(user_id) == str(own_id),
        # Somebody may sign in with an address, and that is not for other readers.
        "user": user
        and {
            "name": None if "@" in name else name,
            "full_name": user.get("full_name"),
        }
        or None,
        "changes": list(islice(changes, limit)),
    }
    if next(changes, None) is not None:
        item["partial"] = True
    return item


class ObjectHistoryQueryArgs(Schema):
    """Query arguments for GET /transactions/history/objects/<obj_class>/<obj_handle>/."""

    old = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data before the change."
        },
    )
    new = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data after the change."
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
    sort = fields.Str(
        validate=validate.Length(min=1),
        metadata={
            "description": "Sort order for changes. Use 'id' for ascending or '-id' for descending (by timestamp)."
        },
    )
    before = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only changes committed before this time."
        },
    )
    after = fields.Float(
        load_default=None,
        metadata={
            "description": "Unix timestamp; if provided, return only changes committed after this time."
        },
    )
    user = fields.DelimitedList(
        fields.Str(validate=validate.Length(min=1)),
        validate=validate.Length(min=1),
        metadata={
            "description": "Comma-delimited user names; if provided, return only changes made by these users. Names that are not a user of this tree match nothing."
        },
    )
    change_type = fields.DelimitedList(
        fields.Str(validate=validate.OneOf(sorted(trans_code))),
        validate=validate.Length(min=1),
        metadata={
            "description": "Comma-delimited change types ('add', 'update', 'delete'); if provided, return only changes of these types."
        },
    )


class ObjectHistoryResource(ProtectedResource):
    """Resource for the change history of a single object."""

    @api_blueprint.response(200, ObjectChangeSchema(many=True))
    @api_blueprint.arguments(ObjectHistoryQueryArgs, location="query")
    def get(self, args: Dict, obj_class: str, obj_handle: str) -> Response:
        """Return the change history of a single object as a flat list of changes."""
        require_permissions(HISTORY_PERMISSIONS)
        if obj_class not in OBJECT_CLASSES:
            abort_with_message(422, f"Unknown object class: {obj_class}")
        db_handle = get_db_handle()
        undodb = db_handle.undodb

        user_ids = resolve_user_ids(args.get("user"))
        trans_types = (
            None
            if args.get("change_type") is None
            else sorted({trans_code[name] for name in args["change_type"]})
        )
        max_ts, count = undodb.get_object_changes_state(
            obj_class=obj_class,
            obj_handle=obj_handle,
            before=args["before"],
            after=args["after"],
            user_ids=user_ids,
            trans_types=trans_types,
        )
        etag = transactions_etag(
            {**args, "user_ids": user_ids},
            max_ts,
            count,
            obj_key=(obj_class, obj_handle),
        )
        if etag_unchanged(etag):
            return transactions_response(None, count=count, etag=etag)

        ascending = args.get("sort") != "-id"
        changes, count = undodb.get_object_changes(
            obj_class=obj_class,
            obj_handle=obj_handle,
            page=args["page"],
            pagesize=args["pagesize"],
            old_data=args["old"],
            new_data=args["new"],
            ascending=ascending,
            before=args["before"],
            after=args["after"],
            user_ids=user_ids,
            trans_types=trans_types,
            known_count=count,
        )

        # replace user IDs by user name
        user_dict = get_user_dict(transaction_user_ids(changes))
        changes = [fix_transaction_user(change, user_dict) for change in changes]
        return transactions_response(json.dumps(changes), count=count, etag=etag)


class TransactionHistoryUsersResource(ProtectedResource):
    """Resource for the users that appear in the transaction history."""

    @api_blueprint.response(200, HistoryUserSchema(many=True))
    def get(self) -> ResponseReturnValue:
        """Return the users with at least one change in this tree's history.

        Only the names already shown in the history are returned, so this is
        available to everyone who may view the history, unlike /users/.
        """
        require_permissions(HISTORY_PERMISSIONS)
        undodb = get_db_handle().undodb
        user_ids = undodb.get_user_ids()
        user_dict = get_user_dict(user_ids)
        # IDs without an account (deleted users, Gramps desktop) are skipped
        users = [user_dict[user_id] for user_id in user_ids if user_id in user_dict]
        return sorted(users, key=lambda user: user["name"])


class TransactionHistoryQueryArgs(Schema):
    """Query arguments for GET /transactions/history/<id>/."""

    old = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data before the change."
        },
    )
    new = fields.Boolean(
        load_default=False,
        metadata={
            "description": "If true, include the raw object data after the change."
        },
    )


class TransactionHistoryResource(ProtectedResource):
    """Resource for viewing individual transaction history."""

    @api_blueprint.response(200, UndoTransactionSchema())
    @api_blueprint.arguments(TransactionHistoryQueryArgs, location="query")
    def get(self, args: Dict, transaction_id: int) -> Response:
        """Return a single transaction."""
        require_permissions(HISTORY_PERMISSIONS)
        db_handle = get_db_handle()
        undodb = db_handle.undodb
        transaction = undodb.get_transaction(
            transaction_id=transaction_id,
            old_data=args["old"],
            new_data=args["new"],
        )
        if not transaction:
            abort_with_message(404, f"Transaction {transaction_id} not found")

        # replace user IDs by user name
        user_dict = get_user_dict(transaction_user_ids([transaction]))
        transaction = fix_transaction_user(transaction, user_dict)

        return transaction


class UndoQueryArgs(Schema):
    """Query arguments for POST /history/transactions/<id>/undo/."""

    force = fields.Boolean(
        load_default=False,
        metadata={
            "description": (
                "If true, skip the object state and reference conflict checks. "
                "Deleting a record in a forced undo can leave dangling references."
            )
        },
    )
    message = fields.String(
        load_default=None,
        metadata={
            "description": "Message to use for the transaction in the undo log. Defaults to 'Undo'."
        },
    )


class TransactionUndoResource(ProtectedResource):
    """Resource for undoing transactions."""

    def get(self, transaction_id: int) -> ResponseReturnValue:
        """Check for conflicts such as external references to deleted records."""
        require_permissions(HISTORY_PERMISSIONS)

        # Get the transaction to check
        db_handle = get_db_handle()
        undodb = db_handle.undodb
        transaction = undodb.get_transaction(
            transaction_id=transaction_id,
            old_data=True,
            new_data=True,
        )
        if not transaction:
            abort_with_message(404, f"Transaction {transaction_id} not found")

        # Check each change in the transaction for conflicts
        conflicts: list[dict] = []
        can_undo_without_force = True
        changes = [
            change
            for change in transaction["changes"]
            if str(change["obj_class"]) != str(REFERENCE_KEY)
        ]
        changed = {(change["obj_class"], change["obj_handle"]) for change in changes}

        for change in changes:
            class_name = change["obj_class"]
            handle = change["obj_handle"]

            if change["trans_type"] == TXNDEL:
                # Check if an object with this handle already exists (would be a conflict)
                handle_func = db_handle.method("has_%s_handle", class_name)
                if handle_func and handle_func(handle):
                    conflicts.append(
                        {
                            "change_index": len(conflicts),
                            "object_class": class_name,
                            "handle": handle,
                            "conflict_type": "object_exists",
                            "description": f"Cannot undo delete: object with handle {handle} already exists",
                        }
                    )
                    can_undo_without_force = False
            else:
                try:
                    if change["trans_type"] == TXNADD:
                        # For add transactions, check if current object differs from what was added (new_data)
                        new_data = change.get("new_data")
                        unchanged = old_unchanged(
                            db_handle, class_name, handle, new_data
                        )
                    else:
                        # For update transactions, check if current object still matches the
                        # post-update state (new_data). If so, nothing has changed since this
                        # transaction and it's safe to undo.
                        new_data = change.get("new_data")
                        unchanged = old_unchanged(
                            db_handle, class_name, handle, new_data
                        )

                    if not unchanged:
                        conflicts.append(
                            {
                                "change_index": len(conflicts),
                                "object_class": class_name,
                                "handle": handle,
                                "conflict_type": "object_changed",
                                "description": f"Object {class_name} with handle {handle} has been modified since the original transaction",
                            }
                        )
                        can_undo_without_force = False
                    if change["trans_type"] == TXNADD:
                        for ref_class, ref_handle in sorted(
                            db_handle.find_backlink_handles(handle)
                        ):
                            if (ref_class, ref_handle) in changed:
                                continue
                            referrer = get_object_or_none(
                                db_handle, ref_class, ref_handle
                            )
                            if (
                                referrer is None
                                or (class_name, handle)
                                not in referrer.get_referenced_handles_recursively()
                            ):
                                continue
                            conflicts.append(
                                {
                                    "change_index": len(conflicts),
                                    "object_class": class_name,
                                    "handle": handle,
                                    "conflict_type": "external_reference",
                                    "description": (
                                        f"{ref_class} {ref_handle} still refers "
                                        "to this object"
                                    ),
                                }
                            )
                            can_undo_without_force = False
                except Exception as e:
                    if "No handle function found" in str(e):
                        # Skip objects we can't check (like references)
                        continue
                    conflicts.append(
                        {
                            "change_index": len(conflicts),
                            "object_class": class_name,
                            "handle": handle,
                            "conflict_type": "check_failed",
                            "description": f"Could not verify object state: {str(e)}",
                        }
                    )
                    can_undo_without_force = False

        result = {
            "transaction_id": transaction_id,
            "can_undo_without_force": can_undo_without_force,
            "total_changes": len(changes),
            "conflicts_count": len(conflicts),
            "conflicts": conflicts,
        }

        return result, 200

    @api_blueprint.arguments(UndoQueryArgs, location="query")
    def post(self, args: Dict, transaction_id: int) -> ResponseReturnValue:
        """Undo a transaction using background processing."""
        require_permissions([PERM_ADD_OBJ, PERM_EDIT_OBJ, PERM_DEL_OBJ])

        # Get the transaction to undo
        db_handle = get_db_handle()
        undodb = db_handle.undodb
        transaction = undodb.get_transaction(
            transaction_id=transaction_id,
            old_data=True,
            new_data=True,
        )
        if not transaction:
            abort_with_message(404, f"Transaction {transaction_id} not found")

        # Convert transaction to the format expected by reverse_transaction
        # Skip reference entries as they are handled automatically by the database
        payload = []
        for change in transaction["changes"]:
            if str(change["obj_class"]) == str(REFERENCE_KEY):
                continue  # Skip reference entries
            item = {
                "type": {TXNADD: "add", TXNUPD: "update", TXNDEL: "delete"}[
                    change["trans_type"]
                ],
                "_class": change["obj_class"],
                "handle": change["obj_handle"],
                "old": change.get("old_data"),
                "new": change.get("new_data"),
            }
            payload.append(item)

        # Reverse the transaction
        reversed_payload = reverse_transaction(payload)

        tree = get_tree_from_jwt_or_fail()
        user_id = get_jwt_identity()

        # Always use background processing for undo operations
        message = args["message"] or "Undo"
        task = run_task(
            process_transactions,
            tree=tree,
            user_id=user_id,
            payload=reversed_payload,
            force=args["force"],
            guard_references=not args["force"],
            message=message,
            token_version=get_jwt()[CLAIM_TOKEN_VERSION],
        )
        if isinstance(task, AsyncResult):
            return make_task_response(task)
        return task, 200


def resolve_user_ids(names: list[str] | None) -> list[str] | None:
    """Map user names to the IDs stored in the history, or None if unfiltered.

    Only users of the current tree are considered, so names from other trees
    match nothing, as do unknown ones.
    """
    if names is None:
        return None
    wanted = set(names)
    # read from the auth DB, not the cached user dict: the cache is only
    # refreshed for unknown IDs, so new or renamed names would go stale
    tree = get_tree_from_jwt_or_fail()
    users = get_all_user_details(tree=tree, include_guid=True)
    return sorted(str(user["user_id"]) for user in users if user["name"] in wanted)


def transaction_user_ids(transactions: list[Dict]) -> set[str]:
    """Get the IDs of the users that committed the given transactions."""
    return {transaction["connection"]["user_id"] for transaction in transactions}


def transactions_etag(
    args: Dict, max_id: int | None, count: int, obj_key: tuple | None = None
) -> str:
    """Build a cache validator for a page of the transaction history.

    `obj_key` (obj_class, obj_handle) scopes the ETag to a single object's
    history so it cannot collide with the ETag of another object's history.

    The user names resolved into the response are not covered: a rename becomes
    visible only once the next transaction is written.
    """
    tree_id = get_tree_from_jwt_or_fail()
    state = json.dumps(
        [tree_id, obj_key, max_id, count, args], sort_keys=True, default=str
    )
    return hashlib.sha256(state.encode()).hexdigest()


def transactions_response(payload: str | None, count: int, etag: str) -> Response:
    """Build the transaction history response, or a 304 if payload is None."""
    res = Response(
        response=payload,
        status=200 if payload is not None else 304,
        mimetype="application/json",
    )
    res.headers.add("X-Total-Count", str(count))
    res.headers.add("ETag", f'"{etag}"')
    # let the client cache the response, but always revalidate it
    res.headers.add("Cache-Control", "no-cache")
    return res


def fix_transaction_user(transaction, user_dict):
    """Replace the user ID by the user name."""

    return {
        **transaction,
        "connection": {
            **{k: v for k, v in transaction["connection"].items() if k != "user_id"},
            "user": user_dict.get(transaction["connection"]["user_id"]),
        },
    }
