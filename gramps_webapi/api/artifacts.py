"""Authorization for processed files and task results."""

from datetime import datetime, timedelta, timezone
from http import HTTPStatus

import sqlalchemy as sa
from flask import abort
from flask_jwt_extended import get_jwt, get_jwt_identity
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from ..auth import ArtifactAccess, user_db
from ..auth.const import CLAIM_TOKEN_VERSION, PERM_VIEW_PRIVATE
from .auth import account_authorizes, has_permissions
from .util import get_tree_from_jwt

_TABLE = ArtifactAccess.__table__


def can_access_result(
    user_id: str | None, tree: str | None, private: bool | None
) -> bool:
    """Check the recorded audience against the request and current account."""
    if private is None or not user_id or not tree:
        return False
    if user_id != get_jwt_identity() or tree != get_tree_from_jwt():
        return False
    required = {PERM_VIEW_PRIVATE} if private else set()
    return has_permissions(required) and account_authorizes(
        user_id, tree, get_jwt().get(CLAIM_TOKEN_VERSION), required
    )


def can_access_artifact(kind: str, filename: str) -> bool:
    """Check authorization for this tree's processed file."""
    tree = get_tree_from_jwt()
    if not tree:
        return False
    with user_db.engine.connect() as connection:
        row = connection.execute(
            sa.select(_TABLE.c.user_id, _TABLE.c.private).where(
                _TABLE.c.kind == kind,
                _TABLE.c.tree == tree,
                _TABLE.c.filename == filename,
            )
        ).one_or_none()
    return row is not None and can_access_result(row.user_id, tree, row.private)


def require_artifact_access(kind: str, filename: str) -> None:
    """Refuse unauthorized files, including files with no authorization record."""
    if not can_access_artifact(kind, filename):
        abort(HTTPStatus.NOT_FOUND)


def record_artifact(
    kind: str,
    tree: str,
    filename: str,
    user_id: str,
    private: bool,
    retention: int | None = None,
) -> None:
    """Publish a file's authorization after generating it."""
    with user_db.engine.begin() as connection:
        values = dict(
            kind=kind, tree=tree, filename=filename, user_id=user_id, private=private
        )
        if retention is None:
            connection.execute(sa.insert(_TABLE).values(**values))
            return
        # Archives may be rebuilt at the same name, including by concurrent
        # requests. Refresh the expiration only for the same audience.
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        expires_at = now + timedelta(seconds=retention)
        connection.execute(sa.delete(_TABLE).where(_TABLE.c.expires_at < now))
        insert = sqlite_insert if connection.dialect.name == "sqlite" else pg_insert
        result = connection.execute(
            insert(_TABLE)
            .values(**values, expires_at=expires_at)
            .on_conflict_do_update(
                index_elements=[_TABLE.c.kind, _TABLE.c.tree, _TABLE.c.filename],
                set_={"expires_at": expires_at},
                where=sa.and_(_TABLE.c.user_id == user_id, _TABLE.c.private == private),
            )
        )
        if not result.rowcount:
            abort(HTTPStatus.CONFLICT)


def discard_artifact(kind: str, filename: str) -> None:
    """Remove authorization for an export or report consumed by a download."""
    with user_db.engine.begin() as connection:
        connection.execute(
            sa.delete(_TABLE).where(
                _TABLE.c.kind == kind,
                _TABLE.c.tree == get_tree_from_jwt(),
                _TABLE.c.filename == filename,
            )
        )
