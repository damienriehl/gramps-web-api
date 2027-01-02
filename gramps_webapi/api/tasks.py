# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2021-2024      David Straub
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

"""Execute tasks."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from functools import partial
from http import HTTPStatus
from typing import Any, Callable, Dict, List, Optional, Union

import sqlalchemy as sa
from celery import Task, shared_task
from celery.result import AsyncResult
from flask import current_app, has_request_context, jsonify
from flask_jwt_extended import decode_token, get_jwt, get_jwt_identity
from flask_jwt_extended.exceptions import JWTExtendedException
from gramps.gen.db import DbTxn
from gramps.gen.db.base import DbReadBase
from gramps.gen.errors import HandleError
from gramps.gen.lib.json_utils import data_to_object, object_to_dict
from gramps.gen.merge.diff import diff_items
from jwt.exceptions import PyJWTError
from werkzeug.exceptions import HTTPException

from gramps_webapi.api.search.indexer import SearchIndexer

from ..auth import (
    TaskTree,
    get_owner_emails,
    get_token_user,
    resolve_login_users,
    user_db,
)
from ..auth.const import (
    CLAIM_LIMITED_SCOPE,
    CLAIM_TOKEN_VERSION,
    PERM_ADD_OBJ,
    PERM_DEL_OBJ,
    PERM_EDIT_OBJ,
    PERM_VIEW_PRIVATE,
    ROLE_GUEST,
)
from ..auth.oidc_helpers import is_local_auth_disabled
from ..const import GRAMPS_OBJECT_PLURAL
from ..i18n import get_translation
from ..undodb import migrate as migrate_undodb
from ..util.task_state import (
    LOCK_BACKUP,
    LOCK_MEDIA_USAGE,
    LOCK_SEARCH_INDEX,
    LOCK_SEARCH_INDEX_INCREMENTAL,
    LOCK_WRITE,
    TaskLocked,
    acquire,
    mark_failed,
    progress_reporter,
    run_tracked,
    store_task_audience,
)
from ..verify_lib import run_verify
from .access import AccessPolicy
from .artifacts import Audience, record_artifact
from .auth import (
    CLAIM_LOCALE,
    account_authorizes,
    create_reset_password_token,
    get_reset_link_user,
)
from .backup import (
    extract_data,
    find_missing_media,
    read_backup,
    restore_tree_config,
    restore_users,
    write_backup,
)
from .backup_store import get_backup_store
from .birth_date_access import user_policy
from .birth_date_wall import MESSAGE as LESS_EXACT
from .birth_date_wall import replaces_full_date, sender_missed_the_day
from .check import check_database
from .emails import (
    email_confirm_email,
    email_new_user,
    email_reset_pw,
    email_welcome,
)
from .export import prepare_options, run_export
from .media import (
    MediaHandlerS3,
    delete_expired_local_archives,
    get_local_archive_dir,
    get_media_handler,
    update_usage_media,
)
from .media_importer import MediaImporter
from .report import run_report
from .reset_mail_state import record_loss
from .resources.bulk_edit import edit_objects_by_handle
from .resources.db_backend import is_sqlite
from .resources.delete import (
    delete_all_objects,
    delete_objects_by_handle,
    remove_deleted_from_search_indices,
)
from .resources.restore import (
    apply_reset_changeset,
    changeset_people_delta,
    compute_reset_changeset,
    load_backup_db,
    summarize_changeset,
)
from .resources.util import (
    abort_with_message,
    dry_run_import,
    get_object_or_none,
    run_import,
    transaction_to_json,
)
from .search import get_search_indexer
from .telemetry import send_telemetry
from .util import (
    MailDeliveryError,
    UserTaskProgress,
    check_quota_people,
    close_db,
    get_config,
    get_db_manager,
    get_db_outside_request,
    get_locale_for_language,
    get_site_name,
    gramps_object_from_dict,
    require_tree_import_enabled,
    send_email,
    update_usage_ai,
    update_usage_people,
    upgrade_gramps_database,
)


def get_task_result_cutoff() -> datetime:
    """Return the earliest ``created_at`` that is still within the Celery result TTL."""
    from celery import current_app as celery_app

    ttl = getattr(celery_app.conf, "result_expires", None)
    if ttl is None:
        ttl = timedelta(seconds=86400)
    elif not isinstance(ttl, timedelta):
        ttl = timedelta(seconds=int(ttl))
    return datetime.now(timezone.utc).replace(tzinfo=None) - ttl


def _purge_expired_task_rows() -> None:
    """Delete task_tree rows older than the Celery result TTL.

    Rows still holding a lock are kept: they are released by the reaper.
    """
    cutoff = get_task_result_cutoff()
    user_db.session.query(TaskTree).filter(
        TaskTree.created_at < cutoff, TaskTree.lock_key.is_(None)
    ).delete(synchronize_session=False)
    user_db.session.commit()


def _acquire(
    task_id: str, task: Task, lock_key: str | None, kwargs: dict
) -> str | None:
    """Record the task, aborting with 409 if its lock is held by another task.

    Returns the ID of the active task a coalesced dispatch was folded into.
    """
    tree = kwargs.get("tree")
    user_id = kwargs.get("user_id")
    try:
        _purge_expired_task_rows()
        return acquire(task_id, task.name, tree, user_id, lock_key)
    except TaskLocked as exc:
        abort_with_message(
            HTTPStatus.CONFLICT,
            "Another task is already running on this tree",
            error_type="task_locked",
            extra={"task": task_reference(AsyncResult(exc.holder_id))},
        )
    except sa.exc.SQLAlchemyError:
        user_db.session.rollback()
        if lock_key is not None:
            # without its row, the lock can't be enforced
            logging.getLogger(__name__).error(
                "Could not acquire lock %s on tree %s", lock_key, tree, exc_info=True
            )
            abort_with_message(
                HTTPStatus.SERVICE_UNAVAILABLE, "Task tracking is unavailable"
            )
        logging.getLogger(__name__).warning(
            "task_tree DB operation failed for task %s; dispatching anyway",
            task_id,
            exc_info=True,
        )
        return None


def _request_audience(kwargs: dict) -> Audience | None:
    """Identify the requester authorized to poll this job for its result."""
    tree = kwargs.get("tree")
    user_id = kwargs.get("user_id")
    if not tree or not user_id or not has_request_context():
        return None
    try:
        claims = get_jwt()
    except RuntimeError:
        return None
    if (
        CLAIM_TOKEN_VERSION not in claims
        or claims.get(CLAIM_LIMITED_SCOPE)
        or claims.get("tree") != tree
        or get_jwt_identity() != user_id
    ):
        return None
    # Tasks without an explicit visibility setting may return private data.
    private = kwargs.get("view_private", kwargs.get("include_private", True))
    return Audience(user_id=user_id, tree=tree, private=private)


def run_task(task: Task, **kwargs) -> Union[AsyncResult, Any]:
    """Send a task to the task queue or run immediately if no queue set up.

    A task declared with a ``lock_key`` is exclusive per tree and key (see
    util/task_state.py): a second dispatch aborts with 409 or, for a
    coalescing key, is folded into the active task. The result then refers to
    the active task, or is None when running without a queue. Dry runs don't
    change the tree, so they never lock.
    """
    lock_key = None if kwargs.get("dry_run") else getattr(task, "lock_key", None)
    if not current_app.config["CELERY_CONFIG"]:
        task_id = None
        if lock_key is not None:
            task_id = str(uuid.uuid4())
            if _acquire(task_id, task, lock_key, kwargs) is not None:
                return None
        with current_app.app_context():
            try:
                return run_tracked(task_id, lambda: task(**kwargs))
            except HTTPException:
                # the task aborted with an API error - preserve status & message
                raise
            except Exception as exc:
                abort_with_message(500, str(exc))
    task_id = str(uuid.uuid4())
    holder_id = _acquire(task_id, task, lock_key, kwargs)
    if holder_id is not None:
        return AsyncResult(holder_id)
    try:
        audience = _request_audience(kwargs)
        if audience is not None:
            store_task_audience(task_id, dict(audience))
        options = (
            {"kwargsrepr": "<hidden>"} if getattr(task, "private_args", False) else {}
        )
        return task.apply_async(kwargs=kwargs, task_id=task_id, **options)
    except Exception as exc:
        try:
            mark_failed(task_id, str(exc))
        except sa.exc.SQLAlchemyError:
            logging.getLogger(__name__).warning(
                "Failed to mark task %s as failed", task_id, exc_info=True
            )
        raise


def task_reference(task: AsyncResult) -> dict[str, str]:
    """Return the location of the task status endpoint and the task ID."""
    return {"href": f"/api/tasks/{task.id}", "id": task.id}


def make_task_response(task: AsyncResult):
    """Make a 202 response with the location of the task status endpoint."""
    payload = {"task": task_reference(task)}
    response = jsonify(payload)
    response.status_code = HTTPStatus.ACCEPTED
    return response


def clip_progress(x: float) -> float:
    """Clip the progress to [0, 1), else return -1."""
    if x < 0 or x >= 1:
        return -1
    return x


def _hide_mail_arguments(task, _task_id, _args, _kwargs):
    """Mask arguments in the task tracer, including eager and legacy requests."""
    task.request.argsrepr = task.request.kwargsrepr = "<hidden>"


_mail_task = partial(
    shared_task,
    before_start=_hide_mail_arguments,
    private_args=True,
    ignore_result=True,
    store_errors_even_if_ignored=False,
)


@_mail_task()
def request_password_reset(
    identifier: str, locale: str | None = None, allow_email: bool = True
) -> None:
    """Resolve one anonymous request and deliver one message per active account."""
    if is_local_auth_disabled() or (not allow_email and identifier == "-"):
        return
    try:
        candidates = [
            (str(user.id), user.email)
            for user in resolve_login_users(identifier, allow_email=allow_email)
            if user.email and user.role is not None and user.role >= ROLE_GUEST
        ]
    except sa.exc.SQLAlchemyError:
        current_app.logger.error("Password reset account lookup failed.")
        return
    finally:
        # End the lookup transaction before re-reading each intended recipient.
        user_db.session.rollback()
    for user_id, email in candidates:
        try:
            user = get_token_user(user_id)
        except ValueError:
            continue
        try:
            if user.email != email or user.role is None or user.role < ROLE_GUEST:
                continue
            token = create_reset_password_token(
                user, expires_delta=timedelta(hours=1), locale=locale
            )
            label = ((user.fullname or "").strip() if allow_email else "") or user.name
        finally:
            user_db.session.rollback()
        _deliver_reset_mail(email, label, token, locale)


_RESET_RETRY_DELAYS = (60, 300)


def _record_reset_mail_loss(kind: str) -> None:
    current_app.logger.error("Password reset email delivery failed (%s).", kind)
    try:
        record_loss(kind)
    except Exception:
        current_app.logger.error("Could not record password reset email loss.")


def _deliver_reset_mail(
    email: str, label: str, token: str, locale: str | None, attempt: int = 0
) -> None:
    try:
        _send_password_reset_email(email, label, token, locale)
    except MailDeliveryError as exc:
        if (
            exc.temporary
            and attempt < len(_RESET_RETRY_DELAYS)
            and current_app.config["CELERY_CONFIG"]
        ):
            try:
                retry_password_reset.apply_async(
                    kwargs={"token": token, "attempt": attempt + 1, "kind": exc.kind},
                    kwargsrepr="<hidden>",
                    countdown=_RESET_RETRY_DELAYS[attempt],
                )
                return
            except Exception:
                current_app.logger.error(
                    "Could not schedule password reset email retry."
                )
        _record_reset_mail_loss(exc.kind)
    except Exception:
        _record_reset_mail_loss("other")


def _reset_link_recipient(claims: dict) -> tuple[str, str] | None:
    """Recheck the account and its mailbox binding before delivery."""
    user_id = claims[current_app.config["JWT_IDENTITY_CLAIM"]]
    try:
        user = get_reset_link_user(user_id, claims)
        if user and user.email and user.role is not None and user.role >= ROLE_GUEST:
            return user.email, (user.fullname or "").strip() or user.name
    except sa.exc.SQLAlchemyError:
        current_app.logger.error("Password reset account lookup failed.")
    finally:
        user_db.session.rollback()
    return None


@_mail_task()
def retry_password_reset(token: str, attempt: int, kind: str) -> None:
    """Retry with the original link and a fresh account snapshot."""
    if is_local_auth_disabled():
        return
    try:
        claims = decode_token(token, allow_expired=True)
    except (JWTExtendedException, PyJWTError):
        return
    recipient = _reset_link_recipient(claims)
    if recipient is None:
        return
    if claims["exp"] <= datetime.now(timezone.utc).timestamp():
        _record_reset_mail_loss(kind)
        return
    email, label = recipient
    _deliver_reset_mail(email, label, token, claims.get(CLAIM_LOCALE), attempt)


@_mail_task()
def send_email_reset_password(
    email: str, user_name: str, token: str, locale: str | None = None
):
    """Send a legacy exact-username reset if its intended address still matches."""
    if is_local_auth_disabled():
        return
    try:
        claims = decode_token(token)
    except (JWTExtendedException, PyJWTError):
        return
    recipient = _reset_link_recipient(claims)
    if recipient is not None and recipient[0] == email:
        _deliver_reset_mail(email, user_name, token, locale)


def _send_password_reset_email(
    email: str, user_name: str, token: str, locale: str | None
):
    """Render and deliver a password reset email."""
    _ = get_translation(locale).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    body, body_html = email_reset_pw(
        base_url=base_url, user_name=user_name, token=token, locale=locale
    )
    subject = f"{_('Reset Your Password')} · {get_site_name()}"
    send_email(subject=subject, body=body, to=[email], body_html=body_html)


@_mail_task()
def send_email_welcome(
    email: str,
    user_name: str,
    inviter: str,
    token: str,
    days: int,
    locale: Optional[str] = None,
):
    """Send a welcome e-mail to a user created by somebody else."""
    _ = get_translation(locale).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    body, body_html = email_welcome(
        base_url=base_url,
        user_name=user_name,
        inviter=inviter,
        token=token,
        days=days,
        locale=locale,
    )
    subject = _("Welcome to %s") % get_site_name()
    send_email(subject=subject, body=body, to=[email], body_html=body_html)


@_mail_task()
def send_email_confirm_email(
    email: str, user_name: str, token: str, locale: Optional[str] = None
):
    """Send an email to confirm an e-mail address."""
    _ = get_translation(locale).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    body, body_html = email_confirm_email(
        base_url=base_url, user_name=user_name, token=token, locale=locale
    )
    subject = _("Confirm your e-mail address")
    send_email(subject=subject, body=body, to=[email], body_html=body_html)


@_mail_task()
def send_email_new_user(
    username: str,
    fullname: str,
    email: str,
    tree: str,
    include_admins: bool,
    include_treeless: bool | None = None,
):
    """Send an email to owners to notify of a new registered user.

    `include_treeless` is ignored and only accepted for tasks queued by an
    earlier version: get_owner_emails() decides that by itself now.
    """
    # the owners' languages are unknown, so this e-mail stays in English
    _ = get_translation(None).gettext
    base_url = get_config("BASE_URL").rstrip("/")
    body = email_new_user(
        base_url=base_url, username=username, fullname=fullname, email=email
    )
    subject = _("New registered user")
    emails = get_owner_emails(tree=tree, include_admins=include_admins)
    if emails:
        send_email(subject=subject, body=body, to=emails)


def _search_reindex_full(
    tree: str, user_id: str, progress_cb: Optional[Callable] = None
) -> None:
    """Rebuild the search index."""
    indexer = get_search_indexer(tree)
    db = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=True, user_id=user_id
    )
    try:
        indexer.reindex_full(db, progress_cb=progress_cb)
    finally:
        close_db(db)


def progress_callback_count(title: str = "", message: str = "") -> Callable:
    """Build a progress callback that stores progress in the result backend.

    Throttled to (at most) one report per integer percentage point, the
    same way `__main__.py`'s CLI `progress_callback_count_factory` throttles
    its logging: `pct`/`pct_prev` are derived from `current`/`total` alone,
    with `prev` defaulting to `current - 1` when a caller doesn't pass one.
    That makes the throttle self-contained -- a producer that calls back
    once per object with no `prev` (most of them: check.py, media.py,
    media_importer.py, delete.py, restore.py, and reindex_incremental's own
    per-object loop) still collapses to ~100 progress reports regardless of
    tree size. A producer that *does* pass real `prev` values (reindex_full,
    batched by chunk_size) throttles the same way, just computed from its
    own strides instead of single-object steps.
    """
    report = progress_reporter()

    def callback(current: int, total: int, prev: int | None = None) -> None:
        if total == 0:
            return
        pct = int(100 * current / total)
        if prev is None:
            prev = current - 1
        pct_prev = int(100 * prev / total)
        if current != 0 and pct == pct_prev:
            return
        report(
            {
                "current": current,
                "total": total,
                "progress": clip_progress(current / total),
                "title": title,
                "message": message,
            }
        )

    return callback


def set_progress_title(title: str = "", message: str = "") -> None:
    """Set a title/message indicating progress."""
    progress_reporter()({"title": title, "message": message})


@shared_task(bind=True, lock_key=LOCK_SEARCH_INDEX)
def search_reindex_full(self, tree: str, user_id: str, semantic: bool = False) -> None:
    """Rebuild the full-text search index.

    The ``semantic`` parameter is ignored; it is accepted so that jobs
    enqueued before semantic search was removed still run.
    """
    return _search_reindex_full(
        tree=tree,
        user_id=user_id,
        progress_cb=progress_callback_count(title="Updating search index..."),
    )


def _search_reindex_incremental(
    tree: str, user_id: str, progress_cb: Optional[Callable] = None
) -> None:
    """Run an incremental reindex of the search index."""
    indexer = get_search_indexer(tree)
    db = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=True, user_id=user_id
    )
    try:
        indexer.reindex_incremental(db, progress_cb=progress_cb)
    finally:
        close_db(db)


@shared_task(bind=True, lock_key=LOCK_SEARCH_INDEX_INCREMENTAL)
def search_reindex_incremental(
    self, tree: str, user_id: str, semantic: bool = False
) -> None:
    """Run an incremental reindex of the full-text search index.

    The ``semantic`` parameter is ignored; it is accepted so that jobs
    enqueued before semantic search was removed still run.
    """
    return _search_reindex_incremental(
        tree=tree,
        user_id=user_id,
        progress_cb=progress_callback_count(title="Updating search index..."),
    )


def queue_search_index_build(tree: str, user_id: str) -> bool:
    """Start building a tree's search index if it isn't built yet.

    That is the case after an upgrade that changed the index, or for a tree
    that was never indexed. Returns whether the index is being built.

    Without a task queue, nothing is started: building in the request would
    block it for minutes on a large tree. The frontend then asks an admin to
    build the index instead. A failure to start is logged, not raised, so
    that it doesn't break the request that triggered it.
    """
    if get_search_indexer(tree).is_built():
        return False
    if not current_app.config["CELERY_CONFIG"]:
        return False
    try:
        run_task(search_reindex_full, tree=tree, user_id=user_id)
    except HTTPException as exc:
        if exc.code != HTTPStatus.CONFLICT:
            logging.getLogger(__name__).warning(
                "Could not start building the search index: %s", exc
            )
            return False
        # 409: a task holding the search index lock, i.e. this build, runs
    except Exception:  # pylint: disable=broad-except
        logging.getLogger(__name__).warning(
            "Could not start building the search index", exc_info=True
        )
        return False
    return True


def update_search_indices_after_import(tree: str, user_id: str) -> list[dict[str, str]]:
    """Bring the search indices up to date after an import or restore.

    With a task queue, the reindex runs as separate tasks so that the import
    result is available as soon as the data is committed and a failing reindex
    cannot make the import look failed. Returns references to those tasks;
    without a task queue, the reindex runs inline and nothing is returned.
    """
    result = run_task(search_reindex_incremental, tree=tree, user_id=user_id)
    if isinstance(result, AsyncResult):
        return [task_reference(result)]
    return []


@shared_task(bind=True, lock_key=LOCK_WRITE)
def import_file(
    self,
    tree: str,
    user_id: str,
    file_name: str,
    extension: str,
    delete: bool = True,
    dry_run: bool = False,
):
    """Import a file."""
    try:
        require_tree_import_enabled()
        dry_run_result = dry_run_import(
            file_name=file_name,
            extension=extension,
            progress_cb=progress_callback_count(title="Reading file..."),
        )
        if dry_run_result is None:
            raise ValueError(f"Failed importing {extension} file")
        # the dry run's own messages are only reported for a dry run; for a real
        # import they are replaced below by the ones the actual import emitted
        object_counts = {k: v for k, v in dry_run_result.items() if k != "messages"}
        if dry_run:
            return dry_run_result
        check_quota_people(to_add=object_counts["people"], tree=tree, user_id=user_id)
        db_handle = get_db_outside_request(
            tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
        )
        try:
            messages = run_import(
                db_handle=db_handle,
                file_name=file_name,
                extension=extension.lower(),
                delete=delete,
                task=self,
                progress_cb=progress_callback_count(title="Importing..."),
            )
        finally:
            close_db(db_handle)
    finally:
        # a rejected file (malformed, over quota) never reaches the import
        # that would otherwise delete it
        if delete and os.path.isfile(file_name):
            try:
                os.remove(file_name)
            except OSError as e:
                logging.getLogger(__name__).warning(
                    "Failed to delete temporary file %s: %s", file_name, e
                )
    update_usage_people(tree=tree, user_id=user_id)
    # imported media objects can refer to files already on disk
    run_task(update_media_usage_task, tree=tree, user_id=user_id)
    index_tasks = update_search_indices_after_import(tree=tree, user_id=user_id)
    return {**object_counts, "messages": messages, "index_tasks": index_tasks}


@shared_task(bind=True, lock_key=LOCK_WRITE)
def restore_backup(
    self,
    tree: str,
    user_id: str,
    file_name: str,
    extension: str,
    dry_run: bool = False,
):
    """Reset a tree to the state of an uploaded backup file.

    Computes the delta between the live tree and the backup (add/update/delete)
    and, unless ``dry_run`` is set, applies it in a single transaction. Returns a
    per-object-type summary of the changeset in both cases.
    """
    try:
        require_tree_import_enabled()
        summary, _ = _reset_tree(
            tree=tree,
            user_id=user_id,
            file_name=file_name,
            extension=extension,
            dry_run=dry_run,
        )
    finally:
        try:
            os.remove(file_name)
        except OSError:
            pass
    if dry_run:
        return summary
    update_usage_people(tree=tree, user_id=user_id)
    run_task(update_media_usage_task, tree=tree, user_id=user_id)
    index_tasks = update_search_indices_after_import(tree=tree, user_id=user_id)
    return {**summary, "index_tasks": index_tasks}


def _reset_tree(
    tree: str,
    user_id: str,
    file_name: str,
    extension: str,
    dry_run: bool,
    check_media: bool = False,
) -> tuple[dict[str, dict[str, int]], list[str] | None]:
    """Reset a tree to the state of a backup file, see `restore_backup`.

    Returns the changeset summary and, with `check_media`, the Gramps IDs of
    the backup's media objects whose files don't exist.
    """
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=dry_run, user_id=user_id
    )
    missing_media = None
    try:
        set_progress_title(title="Computing differences...")
        backup_db = load_backup_db(file_name=file_name, extension=extension.lower())
        try:
            changeset = compute_reset_changeset(db_handle, backup_db)
            if check_media:
                missing_media = find_missing_media(
                    get_media_handler(db_handle, tree=tree), backup_db
                )
        finally:
            backup_db.close()
        summary = summarize_changeset(db_handle, changeset)
        if not dry_run:
            check_quota_people(
                to_add=max(0, changeset_people_delta(changeset)),
                tree=tree,
                user_id=user_id,
            )
            apply_reset_changeset(
                db_handle,
                changeset,
                progress_cb=progress_callback_count(title="Restoring from backup..."),
            )
    finally:
        close_db(db_handle)
    return summary, missing_media


@shared_task(bind=True, lock_key=LOCK_BACKUP)
def create_backup(self, tree: str, user_id: str) -> dict[str, Any]:
    """Create a stored backup archive of a tree and prune the oldest ones."""
    store = get_backup_store()
    backup_id, file_path = store.new_path(tree)
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=True, user_id=user_id
    )
    try:
        manifest = write_backup(
            db_handle,
            tree=tree,
            tree_name=get_db_manager(tree).name,
            file_path=file_path,
            user=UserTaskProgress(task=self),
        )
    except HandleError:
        abort_with_message(
            422,
            "The family tree contains a reference to a record that does "
            "not exist, so it cannot be backed up. Running the check & "
            "repair tool on the tree should fix this.",
        )
    finally:
        close_db(db_handle)
    store.prune(tree, keep=current_app.config["BACKUP_KEEP"], keep_id=backup_id)
    return {
        "id": backup_id,
        "size": os.path.getsize(file_path),
        "restorable": True,
        "manifest": manifest,
    }


@shared_task(bind=True, lock_key=LOCK_WRITE)
def restore_backup_archive(
    self,
    tree: str,
    user_id: str,
    file_name: str,
    data: bool,
    tree_settings: bool,
    users: bool,
    dry_run: bool = False,
):
    """Restore the selected parts of a tree from a backup archive.

    The archive, an upload or a copy of a stored backup, must have been
    validated with `read_backup` before, and is deleted afterwards. The Gramps
    data is restored first, so that a failure there leaves the tree settings
    and users untouched.
    """
    result: dict[str, Any] = {}
    try:
        if data:
            require_tree_import_enabled()
        backup = read_backup(file_name, verify=False)
        result["manifest"] = backup.manifest
        if data:
            with tempfile.TemporaryDirectory(prefix="gramps-restore-") as directory:
                summary, missing_media = _reset_tree(
                    tree=tree,
                    user_id=user_id,
                    file_name=extract_data(file_name, directory),
                    extension="gramps",
                    dry_run=dry_run,
                    check_media=True,
                )
            result["data"] = summary
            result["missing_media"] = missing_media
            if not dry_run:
                # right away, so that the data is consistent with its usage and
                # search indices even if restoring another part fails
                update_usage_people(tree=tree, user_id=user_id)
                run_task(update_media_usage_task, tree=tree, user_id=user_id)
                result["index_tasks"] = update_search_indices_after_import(
                    tree=tree, user_id=user_id
                )
        if tree_settings:
            result["tree_settings"] = restore_tree_config(
                tree, backup.tree_config, dry_run=dry_run
            )
        if users:
            result["users"] = restore_users(tree, backup.users, dry_run=dry_run)
    finally:
        try:
            os.remove(file_name)
        except OSError:
            pass
    return result


def _require_job_authorization(
    tree: str,
    user_id: str,
    token_version: int | None,
    permissions: set[str],
) -> None:
    if not account_authorizes(user_id, tree, token_version, permissions):
        abort_with_message(403, "Task authorization has changed")


def _publish_processed_file(
    directory: str,
    filename: str,
    tree: str,
    user_id: str,
    view_private: bool,
    token_version: int | None,
) -> None:
    file_path = os.path.join(current_app.config[directory], filename)
    try:
        _require_job_authorization(
            tree, user_id, token_version, {PERM_VIEW_PRIVATE} if view_private else set()
        )
        record_artifact(
            file_path, Audience(user_id=user_id, tree=tree, private=view_private)
        )
    except Exception:
        try:
            os.remove(file_path)
        except FileNotFoundError:
            pass
        raise


@shared_task(bind=True)
def export_db(
    self,
    tree: str,
    user_id: str,
    extension: str,
    options: Dict,
    view_private: bool,
    token_version: int | None = None,
) -> dict[str, str | list[str]]:
    """Export a database."""
    _require_job_authorization(
        tree, user_id, token_version, {PERM_VIEW_PRIVATE} if view_private else set()
    )
    db_handle = get_db_outside_request(
        tree=tree,
        policy=user_policy(tree, user_id, view_private),
        readonly=True,
        user_id=user_id,
    )
    try:
        prepared_options = prepare_options(db_handle, options)
        file_name, file_type, messages = run_export(
            db_handle,
            extension,
            prepared_options,
            task=self,
            progress=progress_callback_count(title="Exporting..."),
        )
    finally:
        close_db(db_handle)

    _publish_processed_file(
        "EXPORT_DIR", file_name, tree, user_id, view_private, token_version
    )
    extension = file_type.lstrip(".")
    return {
        "file_name": file_name,
        "file_type": file_type,
        "url": f"/api/exporters/{extension}/file/processed/{file_name}",
        "messages": messages,
    }


@shared_task()
def generate_report(
    tree: str,
    user_id: str,
    report_id: str,
    options: Dict,
    view_private: bool,
    locale: Optional[str] = None,
    token_version: int | None = None,
) -> Dict[str, str]:
    """Generate a Gramps report."""
    _require_job_authorization(
        tree, user_id, token_version, {PERM_VIEW_PRIVATE} if view_private else set()
    )
    db_handle = get_db_outside_request(
        tree=tree,
        policy=user_policy(tree, user_id, view_private),
        readonly=True,
        user_id=user_id,
    )
    try:
        file_name, file_type = run_report(
            db_handle=db_handle,
            report_id=report_id,
            report_options=options,
            language=locale,
        )
    finally:
        close_db(db_handle)

    _publish_processed_file(
        "REPORT_DIR", file_name, tree, user_id, view_private, token_version
    )
    return {
        "file_name": file_name,
        "file_type": file_type,
        "url": f"/api/reports/{report_id}/file/processed/{file_name}",
    }


@shared_task(bind=True)
def export_media(
    self,
    tree: str,
    user_id: str,
    view_private: bool,
    file_name: str | None = None,
    token_version: int | None = None,
) -> Dict[str, Union[str, int]]:
    """Export media files to an archive named `file_name`.

    The archive is built under a temporary name, so that concurrent exports of
    the same archive never expose a partial file.
    """
    permissions = {PERM_VIEW_PRIVATE} if view_private else set()
    _require_job_authorization(tree, user_id, token_version, permissions)
    if file_name is None:
        file_name = f"{uuid.uuid4()}.zip"
    db_handle = get_db_outside_request(
        tree=tree,
        policy=user_policy(tree, user_id, view_private),
        readonly=True,
        user_id=user_id,
    )
    try:
        media_handler = get_media_handler(db_handle, tree=tree)
        retention = current_app.config["EXPORT_RETENTION_SECONDS"]
        # with S3 too, so that archives left by an interrupted upload expire
        delete_expired_local_archives(retention)
        archive_dir = get_local_archive_dir(tree)
        os.makedirs(archive_dir, exist_ok=True)
        # expires like an archive if left behind, but can't be downloaded
        partial_filename = os.path.join(archive_dir, f"tmp-{uuid.uuid4()}.zip")
        try:
            media_handler.create_file_archive(
                db_handle=db_handle,
                zip_filename=partial_filename,
                include_private=view_private,
                progress_cb=progress_callback_count(),
            )
        except BaseException:
            if os.path.exists(partial_filename):
                os.remove(partial_filename)
            raise
    finally:
        close_db(db_handle)

    try:
        _require_job_authorization(tree, user_id, token_version, permissions)
        file_size = os.path.getsize(partial_filename)
        file_path = os.path.join(archive_dir, file_name)
        audience = Audience(user_id=user_id, tree=tree, private=view_private)
        if isinstance(media_handler, MediaHandlerS3):
            # serve the archive from object storage rather than through the API
            media_handler.upload_file_archive(
                partial_filename,
                tree=tree,
                retention=retention,
                file_name=file_name,
                audience=audience,
            )
        else:
            os.replace(partial_filename, file_path)
        _require_job_authorization(tree, user_id, token_version, permissions)
        if not isinstance(media_handler, MediaHandlerS3):
            record_artifact(file_path, audience)
    finally:
        if os.path.exists(partial_filename):
            os.remove(partial_filename)
    return {
        "file_name": file_name,
        "url": f"/api/media/archive/{file_name}",
        "file_size": file_size,
    }


@shared_task(bind=True, lock_key=LOCK_WRITE)
def import_media_archive(
    self, tree: str, user_id: str, file_name: str, delete: bool = True
):
    """Import a media archive."""
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
    )
    try:
        importer = MediaImporter(
            tree=tree,
            user_id=user_id,
            db_handle=db_handle,
            file_name=file_name,
            delete=delete,
        )
        result = importer(progress_cb=progress_callback_count())
    finally:
        close_db(db_handle)
    # media paths are indexed, and matching files by name can change them
    index_tasks: list[dict[str, str]] = []
    if importer.paths_changed:
        index_tasks = update_search_indices_after_import(tree=tree, user_id=user_id)
    return {**result, "index_tasks": index_tasks}


@shared_task()
def media_ocr(
    tree: str,
    user_id: str,
    handle: str,
    view_private: bool,
    lang: str,
    output_format: str = "string",
):
    """Perform text recognition (OCR) on a media object."""
    db_handle = get_db_outside_request(
        tree=tree,
        policy=user_policy(tree, user_id, view_private),
        readonly=True,
        user_id=user_id,
    )
    try:
        handler = get_media_handler(db_handle, tree).get_file_handler(
            handle, db_handle=db_handle
        )
        return handler.get_ocr(lang=lang, output_format=output_format)
    finally:
        close_db(db_handle)


@shared_task(bind=True, lock_key=LOCK_WRITE)
def check_repair_database(self, tree: str, user_id: str):
    """Check and repair a Gramps database (tree)"""
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
    )
    try:
        return check_database(db_handle, progress_cb=progress_callback_count())
    finally:
        close_db(db_handle)


@shared_task()
def verify_database(
    tree: str,
    user_id: str,
    options: Optional[Dict] = None,
    locale: Optional[str] = None,
):
    """Run genealogical data verification checks against a database."""
    translate = None
    if locale:
        gramps_locale = get_locale_for_language(locale, default=True)
        assert gramps_locale is not None
        translate = gramps_locale.translation.sgettext
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=True, user_id=user_id
    )
    try:
        return run_verify(db_handle, options, translate=translate)
    finally:
        close_db(db_handle)


@shared_task(bind=True, lock_key=LOCK_WRITE)
def upgrade_database_schema(self, tree: str, user_id: str):
    """Upgrade the schema of the Gramps database and the associated undo database."""
    set_progress_title(title="Upgrading Gramps database schema...")
    upgrade_gramps_database(tree=tree, user_id=user_id, task=self)
    set_progress_title(title="Upgrading undo database schema...")
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
    )
    try:
        migrate_undodb(db_handle.undodb)
    finally:
        close_db(db_handle)


@shared_task(bind=True, lock_key=LOCK_WRITE)
def delete_objects(
    self, tree: str, user_id: str, namespaces: Optional[List[str]] = None
):
    """Delete all objects of a given type."""
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
    )
    try:
        delete_all_objects(
            db_handle=db_handle,
            namespaces=namespaces,
            progress_cb=progress_callback_count(),
        )
    finally:
        close_db(db_handle)

    update_usage_people(tree=tree, user_id=user_id)
    run_task(update_media_usage_task, tree=tree, user_id=user_id)
    _search_reindex_incremental(
        tree=tree,
        user_id=user_id,
        progress_cb=progress_callback_count(title="Updating full-text search index..."),
    )


@shared_task(bind=True, lock_key=LOCK_WRITE)
def delete_objects_by_handle_task(
    self, tree: str, user_id: str, namespace: str, handles: List[str]
) -> list[dict]:
    """Delete specific objects of one type by handle, updating usage and search indices."""
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
    )
    try:
        trans_dict = delete_objects_by_handle(
            db_handle=db_handle,
            namespace=namespace,
            handles=handles,
            progress_cb=progress_callback_count(),
        )
    finally:
        close_db(db_handle)
    if namespace == GRAMPS_OBJECT_PLURAL["Person"]:
        update_usage_people(tree=tree, user_id=user_id)
    elif namespace == GRAMPS_OBJECT_PLURAL["Media"]:
        run_task(update_media_usage_task, tree=tree, user_id=user_id)
    trans_dict_to_reindex = remove_deleted_from_search_indices(tree, trans_dict)
    if trans_dict_to_reindex:
        update_search_indices_from_transaction(
            trans_dict=trans_dict_to_reindex, tree=tree, user_id=user_id
        )
    return trans_dict


@shared_task(bind=True, lock_key=LOCK_WRITE)
def edit_objects_by_handle_task(
    self,
    tree: str,
    user_id: str,
    namespace: str,
    handles: List[str],
    operations: List[dict],
) -> list[dict]:
    """Edit specific objects of one type by handle, updating search indices."""
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
    )
    try:
        trans_dict = edit_objects_by_handle(
            db_handle=db_handle,
            namespace=namespace,
            handles=handles,
            operations=operations,
            progress_cb=progress_callback_count(),
        )
    finally:
        close_db(db_handle)
    if trans_dict:
        update_search_indices_from_transaction(
            trans_dict=trans_dict, tree=tree, user_id=user_id
        )
    return trans_dict


@shared_task(bind=True)
def process_transactions(
    self,
    tree: str,
    user_id: str,
    payload: list[dict],
    force: bool,
    message: str = "Raw transaction",
    token_version: int | None = None,
    less_exact: bool = False,
    ask_less_exact: bool = False,
    guard_references: bool = False,
    approved_undo_references: list[tuple[str, str, str, str]] | None = None,
):
    """Process a set of database transactions, updating search indices as needed."""
    _require_job_authorization(
        tree, user_id, token_version, {PERM_ADD_OBJ, PERM_EDIT_OBJ, PERM_DEL_OBJ}
    )
    try:
        trans_dict = apply_transactions(
            tree=tree,
            user_id=user_id,
            payload=payload,
            force=force,
            message=message,
            guard_references=guard_references,
            approved_undo_references=approved_undo_references,
            less_exact=less_exact,
            ask_less_exact=ask_less_exact,
        )
    except ValueError as exc:
        # a rejected transaction is the client's error, as in the synchronous
        # endpoint; aborting makes the task report it as a 400 rejection
        abort_with_message(400, str(exc))
    update_search_indices_from_transaction(
        trans_dict=trans_dict, tree=tree, user_id=user_id
    )
    return trans_dict


def apply_transactions(
    tree: str,
    user_id: str,
    payload: list[dict],
    force: bool,
    message: str = "Raw transaction",
    guard_references: bool = False,
    less_exact: bool = False,
    ask_less_exact: bool = False,
    approved_undo_references: list[tuple[str, str, str, str]] | None = None,
) -> list[dict]:
    """Apply a set of database transactions without updating search indices.

    A full birth date gives way to a less exact one only if `old` has the day, so that
    the sender knew it, or with `less_exact`. This holds with `force`, too: Gramps Web
    Sync always sends it, together with the records that it has just downloaded.
    With `ask_less_exact`, only `less_exact` will do, whatever `old` says. A service that
    writes for others knows the day, but the relative who asked for the change may not.

    History undo supplies its approved external references, an empty list for
    ordinary undo. Raw transaction replay leaves this argument unset.
    """
    num_people_deleted = sum(
        item["type"] == "delete" and item["_class"] == "Person" for item in payload
    )
    num_people_added = sum(
        item["type"] == "add" and item["_class"] == "Person" for item in payload
    )
    num_people_new = num_people_added - num_people_deleted
    # adding, deleting or re-pointing a media object changes the media usage
    media_changed = any(item.get("_class") == "Media" for item in payload)
    check_quota_people(to_add=num_people_new, tree=tree, user_id=user_id)
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=False, user_id=user_id
    )
    committed = False
    history_undo = approved_undo_references is not None
    try:
        with DbTxn(message, db_handle) as trans:
            if guard_references or history_undo:
                _lock_reference_writes(db_handle)
            if approved_undo_references is not None:
                approved = {tuple(key) for key in approved_undo_references}
                conflicts = [
                    conflict
                    for conflict in undo_conflicts(db_handle, payload, force=force)
                    if conflict["conflict_type"] != "external_reference"
                    or undo_reference_key(conflict) not in approved
                ]
                if conflicts:
                    _refuse_undo(conflicts)
            default_handle = (
                db_handle.get_default_handle()
                if guard_references and num_people_deleted
                else None
            )
            deletions = _replay_deletions(payload) if guard_references else set()
            # Keep candidates from before the replay in case deleting a record
            # removes its backlinks from the map.
            referrers = {
                backlink
                for _, handle in deletions
                if not history_undo
                for backlink in db_handle.find_backlink_handles(handle)
            }
            written = set()
            for item in payload:
                try:
                    class_name = item["_class"]
                    trans_type = item["type"]
                    handle = item["handle"]
                    old_data = item["old"]
                    if not force and not old_unchanged(
                        db_handle, class_name, handle, old_data
                    ):
                        if history_undo:
                            _refuse_undo([_undo_state_conflict(db_handle, item)])
                        if num_people_added or num_people_deleted:
                            update_usage_people(tree=tree, user_id=user_id)
                        raise ValueError("Object has changed")
                    new_data = item["new"]
                    if new_data:
                        new_obj = gramps_object_from_dict(new_data)
                        missed = not less_exact and sender_missed_the_day(
                            db_handle, class_name, old_data, new_obj
                        )
                        if missed or (
                            ask_less_exact
                            and not less_exact
                            and replaces_full_date(db_handle, class_name, new_obj)
                        ):
                            if missed and not force:
                                raise ValueError("Object has changed")
                            abort_with_message(
                                409, LESS_EXACT, extra={"reason": "less_exact"}
                            )
                    if trans_type == "delete":
                        handle_delete(trans, class_name, handle)
                        if (
                            not guard_references
                            and class_name == "Person"
                            and handle == db_handle.get_default_handle()
                        ):
                            db_handle.set_default_person_handle(None)
                    elif trans_type == "add":
                        handle_add(trans, class_name, new_obj)
                    elif trans_type == "update":
                        handle_commit(trans, class_name, new_obj)
                    else:
                        if num_people_added or num_people_deleted:
                            update_usage_people(tree=tree, user_id=user_id)
                        raise ValueError("Unexpected transaction type")
                    if guard_references and trans_type in ("add", "update"):
                        written.add((class_name, new_obj.handle))
                except (KeyError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
                    if num_people_added or num_people_deleted:
                        update_usage_people(tree=tree, user_id=user_id)
                    raise ValueError("Error while processing transaction")
            if guard_references:
                _check_replay_references(
                    db_handle, deletions, referrers, written, history_undo=history_undo
                )
                if (
                    default_handle is not None
                    and ("Person", default_handle) in deletions
                    and not db_handle.has_person_handle(default_handle)
                ):
                    db_handle.set_default_person_handle(None)
            trans_dict = transaction_to_json(trans)
        committed = True
    finally:
        # Discard metadata kept in memory by Gramps if the replay rolled back.
        close_db(db_handle, update=committed)
    if num_people_new:
        update_usage_people(tree=tree, user_id=user_id)
    if media_changed:
        run_task(update_media_usage_task, tree=tree, user_id=user_id)
    return trans_dict


def _replay_deletions(payload: list[dict]) -> set[tuple[str, str]]:
    """Identify the targets that will need a final existence check."""
    try:
        return {
            (item["_class"], item["handle"])
            for item in payload
            if item["type"] == "delete"
        }
    except (KeyError, TypeError) as exc:
        raise ValueError("Error while processing transaction") from exc


def _lock_reference_writes(db: DbReadBase) -> None:
    """Serialize reference checks with database writers until commit."""
    # Acquire the writer lock before reading the map. PostgreSQL row locks
    # alone would still let another writer insert a new backlink.
    if is_sqlite(db):
        db.dbapi.execute("DELETE FROM reference WHERE 1 = 0")
    else:
        db.dbapi.execute("LOCK TABLE reference IN SHARE ROW EXCLUSIVE MODE")


def _undo_conflict(db, class_name, handle, conflict_type, description):
    conflict = {
        "object_class": class_name,
        "handle": handle,
        "conflict_type": conflict_type,
        "description": description,
    }
    obj = get_object_or_none(db, class_name, handle)
    if obj is not None:
        conflict["gramps_id"] = getattr(obj, "gramps_id", None)
    return conflict


def _undo_state_conflict(db, item):
    class_name, handle = item["_class"], item["handle"]
    if item["type"] == "add":
        return _undo_conflict(
            db,
            class_name,
            handle,
            "object_exists",
            f"Cannot undo delete: object with handle {handle} already exists",
        )
    return _undo_conflict(
        db,
        class_name,
        handle,
        "object_changed",
        f"Object {class_name} with handle {handle} has been modified since the original transaction",
    )


def _refuse_undo(conflicts: list[dict]) -> None:
    abort_with_message(
        409, "Undo conflicts with the current tree.", extra={"conflicts": conflicts}
    )


def undo_reference_key(conflict: dict) -> tuple[str, str, str, str]:
    """Identify a reference independently of changes to labels or IDs."""
    return (
        conflict["object_class"],
        conflict["handle"],
        conflict["referrer_class"],
        conflict["referrer_handle"],
    )


def _missing_undo_reference(db, target, referrer):
    return _undo_conflict(
        db,
        *target,
        "missing_reference",
        f"{referrer[0]} {referrer[1]} refers to this missing object",
    )


def _missing_undo_references(db, changes):
    """Check references the last write to each record would leave behind."""
    conflicts = []
    for referrer, item in changes.items():
        if item["type"] == "delete":
            continue
        obj = data_to_object(item["new"])
        for target in sorted(set(obj.get_referenced_handles_recursively())):
            if target in changes:
                missing = changes[target]["type"] == "delete"
            else:
                missing = not db.method("has_%s_handle", target[0])(target[1])
            if missing:
                conflicts.append(_missing_undo_reference(db, target, referrer))
    return conflicts


def undo_conflicts(
    db: DbReadBase, payload: list[dict], force: bool = False
) -> list[dict]:
    """Check the current state and incoming references for a history replay."""
    conflicts = []
    # The first change to a record must match the current state. Its last
    # change determines whether it will exist after the undo.
    changed = {(item["_class"], item["handle"]): item for item in payload}
    checked = set()
    for item in payload:
        class_name, handle = item["_class"], item["handle"]
        target = (class_name, handle)
        if target in checked:
            continue
        checked.add(target)
        if not force:
            try:
                if not old_unchanged(db, class_name, handle, item["old"]):
                    conflicts.append(_undo_state_conflict(db, item))
            except Exception as exc:
                if "No handle function found" not in str(exc):
                    conflicts.append(
                        _undo_conflict(
                            db,
                            class_name,
                            handle,
                            "check_failed",
                            f"Could not verify object state: {exc}",
                        )
                    )
        if changed[target]["type"] != "delete":
            continue
        for ref_class, ref_handle in sorted(set(db.find_backlink_handles(handle))):
            if (ref_class, ref_handle) in changed:
                continue
            referrer = get_object_or_none(db, ref_class, ref_handle)
            if (
                referrer is None
                or target not in referrer.get_referenced_handles_recursively()
            ):
                continue
            conflict = _undo_conflict(
                db,
                class_name,
                handle,
                "external_reference",
                f"{ref_class} {ref_handle} still refers to this object",
            )
            conflict.update(
                referrer_class=ref_class,
                referrer_handle=ref_handle,
                referrer_gramps_id=getattr(referrer, "gramps_id", None),
            )
            conflicts.append(conflict)
    if not force:
        conflicts.extend(_missing_undo_references(db, changed))
    return conflicts


def _check_replay_references(
    db: DbReadBase,
    deletions: set[tuple[str, str]],
    referrers: set[tuple[str, str]],
    written: set[tuple[str, str]],
    history_undo: bool = False,
) -> None:
    """Check the final links of written objects and outside referrers."""
    existence: dict[tuple[str, str], bool] = {}

    def exists(class_name: str, handle: str) -> bool:
        key = (class_name, handle)
        if key not in existence:
            existence[key] = db.method("has_%s_handle", class_name)(handle)
        return existence[key]

    def references(ref_class: str, ref_handle: str):
        getter = db.method("get_%s_from_handle", ref_class)
        try:
            obj = getter(ref_handle)
        except HandleError:
            return ()
        return obj.get_referenced_handles_recursively() if obj is not None else ()

    absent = {target for target in deletions if not exists(*target)}
    if absent:
        for ref_class, ref_handle in sorted(referrers - written):
            if any(ref in absent for ref in references(ref_class, ref_handle)):
                abort_with_message(409, f"external_reference: {ref_class}")
    conflicts = []
    for ref_class, ref_handle in sorted(written):
        for target_class, target_handle in references(ref_class, ref_handle):
            if not exists(target_class, target_handle):
                if not history_undo:
                    abort_with_message(409, f"missing_reference: {target_class}")
                conflicts.append(
                    _missing_undo_reference(
                        db, (target_class, target_handle), (ref_class, ref_handle)
                    )
                )
    if conflicts:
        _refuse_undo(conflicts)


def handle_delete(trans: DbTxn, class_name: str, handle: str) -> None:
    """Handle a delete action."""
    del_func = trans.db.method("remove_%s", class_name)
    del_func(handle, trans)


def handle_commit(trans: DbTxn, class_name: str, obj) -> None:
    """Handle an update action."""
    com_func = trans.db.method("commit_%s", class_name)
    com_func(obj, trans)


def handle_add(trans: DbTxn, class_name: str, obj) -> None:
    """Handle an add action."""
    if class_name != "Tag" and not obj.gramps_id:
        raise ValueError("Gramps ID missing")
    handle_commit(trans, class_name, obj)


def old_unchanged(db: DbReadBase, class_name: str, handle: str, old_data: Dict) -> bool:
    """Check if the "old" object is still unchanged."""
    handle_func = db.method("get_%s_from_handle", class_name)
    assert handle_func is not None, "No handle function found"
    try:
        obj = handle_func(handle)
    except HandleError:
        # absent now: unchanged only if it was absent before (old_data is None or {})
        return not old_data
    obj_dict = object_to_dict(obj)  # json.loads(to_json(obj))
    if diff_items(class_name, old_data, obj_dict):
        return False
    return _date_numbers(old_data) == _date_numbers(obj_dict)


def _date_numbers(value):
    """Every date's numbers. Gramps finds two dates equal if only these differ."""
    if isinstance(value, dict):
        if value.get("_class") == "Date":
            return [int(part or 0) for part in value.get("dateval") or ()] or [0] * 4
        return {k: d for k, v in value.items() if (d := _date_numbers(v))}
    if isinstance(value, (list, tuple)):
        return [d for v in value if (d := _date_numbers(v))]
    return None


def _index_objects(
    indexer: SearchIndexer,
    trans_dict: list[dict],
    db_handle: DbReadBase,
) -> None:
    """Bring every object touched by a transaction up to date in one search index.

    Each object is indexed or removed according to whether it currently exists
    in the database, not according to the record type: tasks for the same tree
    can run out of order, and a transaction can delete an object and add it
    back, so replaying the records would leave the index stale.

    The whole transaction shares a single task, so an object that cannot be
    indexed must not abort the loop: nothing retries this task, and every
    object after the failing one would silently stay out of the index.
    """
    objects = dict.fromkeys((item["handle"], item["_class"]) for item in trans_dict)
    for handle, class_name in objects:
        try:
            if db_handle.method("has_%s_handle", class_name)(handle):
                indexer.add_or_update_object(handle, db_handle, class_name)
            else:
                indexer.delete_object(handle, class_name)
        except Exception:
            # handle and class name are identifiers rather than tree data,
            # so they are safe to log and are needed to find the object.
            # warning, not error: skipping the object is intended here
            logging.getLogger(__name__).warning(
                "Failed to update search index for %s %s",
                class_name,
                handle,
                exc_info=True,
            )


@shared_task(lock_key=LOCK_MEDIA_USAGE)
def update_media_usage_task(tree: str, user_id: str) -> None:
    """Recompute and store the media usage for a tree.

    Recomputing scans every media object's file, so this is run as a task
    rather than inline in the request, the same way search index updates are.

    Declared with a coalescing lock key (see util/task_state.py): a dispatch
    arriving while a rescan is already running for this tree is folded into
    it rather than queuing a second one, and the running rescan re-runs once
    more before releasing the lock. Rescans of a tree therefore never run
    concurrently, and uploads arriving faster than a rescan share it; uploads
    slower than a rescan, such as a sync uploading files one by one, still
    get one rescan each. Upload endpoints add the file size to the usage
    right away, so quota checks don't wait for the rescan.
    """
    update_usage_media(tree=tree, user_id=user_id)


@shared_task(bind=True)
def update_search_indices_from_transaction(
    self, trans_dict: list[dict], tree: str, user_id: str
) -> None:
    """Update the search indices from a transaction."""
    db_handle = get_db_outside_request(
        tree=tree, policy=AccessPolicy.everything(), readonly=True, user_id=user_id
    )
    try:
        _index_objects(get_search_indexer(tree), trans_dict, db_handle)
    finally:
        close_db(db_handle)


@shared_task()
def send_telemetry_task(tree: str, payload: dict | None = None):
    """Send a telemetry payload built by the web process.

    The 24 h check, timestamp update and payload (including the server UUID)
    all happen in the web process, so a worker without access to the web
    container's persistent cache neither sends extra pings nor uses its own
    server UUID. ``tree`` is only passed for task tracking.
    """
    if payload is None:
        # task queued by an older version that built the payload in the worker
        return None
    send_telemetry(data=payload)


@shared_task(bind=True)
def process_chat(
    self,
    tree: str,
    user_id: str,
    query: str,
    include_private: bool,
    history: list | None = None,
    verbose: bool = False,
    message_history_raw: str | None = None,
    allow_write_proposals: bool = False,
    images: list[str] | None = None,
    previous_proposal: str | None = None,
    client: str | None = None,
) -> dict[str, Any]:
    """Process a chat query with the AI agent.

    If `allow_write_proposals` is true, the agent may propose changes, which
    are returned for the user to approve. `images` are base64 JPEGs as
    returned by `normalize_image`; they are not kept in the returned history.
    `previous_proposal` is "applied" if the user applied changes proposed in
    any earlier answer since the last prompt, and "not_applied" if nothing
    was applied and the previous answer had a proposal. `client` is the
    name and version of the app the user chats in, from its Gramps-Client
    header.
    """
    # import here to avoid error if AI dependencies are not installed
    from pydantic_ai import ModelMessagesTypeAdapter

    from gramps_webapi.api.llm import (
        answer_with_agent,
        clean_answer,
        extract_metadata_from_result,
        user_person_instructions,
    )
    from gramps_webapi.api.llm.deps import Proposal
    from gramps_webapi.api.llm.images import strip_images

    # Create the reporter in the main worker thread: run_sync hands off tool
    # calls to a thread-pool executor, which has no task context.
    report = progress_reporter()
    step = 0
    report({"step": 0, "tool": "", "message": "Processing your query..."})

    def progress_callback(tool_name: str, message: str) -> None:
        nonlocal step
        step += 1
        report({"step": step, "tool": tool_name, "message": message})

    proposal = Proposal() if allow_write_proposals else None
    result = answer_with_agent(
        prompt=query,
        tree=tree,
        include_private=include_private,
        user_id=user_id,
        history=history,
        progress_callback=progress_callback,
        message_history_raw=message_history_raw,
        proposal=proposal,
        images=images,
        previous_proposal=previous_proposal,
        client=client,
        user_person=user_person_instructions(tree, include_private, user_id),
    )
    # charged here rather than by the endpoint, so a chat run on the task
    # queue is charged too; each image is sent with every model request of
    # the turn, costing about as much as another message
    update_usage_ai(new=1 + len(images or []), tree=tree)

    response_text = clean_answer(
        result.response.text or "",
        tree=tree,
        include_private=include_private,
        user_id=user_id,
    )
    response_dict: dict[str, Any] = {
        "response": response_text,
        "message_history_raw": ModelMessagesTypeAdapter.dump_json(
            strip_images(result.all_messages())
        ).decode(),
    }

    if proposal and proposal.changes:
        response_dict["proposal"] = {
            "summary": proposal.summaries,
            "transaction": proposal.transaction,
        }

    if verbose:
        response_dict["metadata"] = extract_metadata_from_result(result)

    return response_dict
