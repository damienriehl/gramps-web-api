"""Anonymous reset delivery losses in an internal configuration row."""

import json
from time import time

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite

from ..auth import Config, user_db

RETENTION = 30 * 86400
MAX_LOSSES = 500
_KEY = "RESET_MAIL_LOSS"
_KINDS = ("certificate", "login", "refused", "timeout", "other")
_table = Config.__table__
_row = _table.c.key == _KEY
_select_value = sa.select(_table.c.value).where(_row)


def _recent_losses(value: str | None, now: int) -> list[tuple[int, str]]:
    try:
        entries = json.loads(value or "[]")
    except (TypeError, ValueError, RecursionError):
        return []
    if not isinstance(entries, list):
        return []
    losses = []
    for entry in entries:
        if not isinstance(entry, list) or len(entry) != 2:
            return []
        at, kind = entry
        if type(at) is not int or kind not in _KINDS:
            return []
        if at > now - RETENTION:
            losses.append((at, kind))
    return losses


def record_loss(kind: str) -> None:
    """Store the final failure independently of the task's account session."""
    if kind not in _KINDS:
        raise ValueError("Unknown reset mail loss kind.")
    with user_db.engine.begin() as connection:
        # The insert takes SQLite's write lock before the read. On PostgreSQL
        # it resolves concurrent first inserts, then FOR UPDATE locks the row.
        dialect = postgresql if connection.dialect.name == "postgresql" else sqlite
        connection.execute(
            dialect.insert(_table)
            .values(key=_KEY, value="[]")
            .on_conflict_do_nothing(index_elements=[_table.c.key])
        )
        value = connection.execute(_select_value.with_for_update()).scalar_one()
        now = int(time())
        losses = _recent_losses(value, now)
        losses.append((now, kind))
        newest = sorted(losses, key=lambda loss: loss[0])[-MAX_LOSSES:]
        connection.execute(
            _table.update()
            .where(_row)
            .values(value=json.dumps(newest, separators=(",", ":")))
        )


def loss_summary() -> dict:
    """Return one snapshot of the current count and latest loss."""
    with user_db.engine.connect() as connection:
        value = connection.execute(_select_value).scalar_one_or_none()
    losses = _recent_losses(value, int(time()))
    last_at, kind = max(
        reversed(losses), key=lambda loss: loss[0], default=(None, None)
    )
    return {"lost": len(losses), "last_at": last_at, "kind": kind}
