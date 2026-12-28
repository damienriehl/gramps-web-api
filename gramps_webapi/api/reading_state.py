#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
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


"""Store reading decisions by account, anonymous step totals and the first day.

The state file never stores pages, record identifiers, addresses, reading
amounts, or the account or date of a step crossing.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from typing import Callable, Iterator, NamedTuple

from flask import Flask, current_app
from sqlalchemy.engine import make_url

from ..auth import User, user_db

_LOG = logging.getLogger(__name__)
_VERSION = 2
_LOCAL_LOCK = Lock()
# Keep a year's decisions for review after the account can read normally again.
RETENTION = 365 * 86400


class State(NamedTuple):
    """Times are UTC seconds since the epoch."""

    state: str = "open"
    kind: str | None = None
    since: int | None = None
    until: int | None = None
    decided: int | None = None


def _path(app: Flask) -> Path | None:
    url = make_url(app.config["USER_DB_URI"])
    if (
        url.get_backend_name() == "sqlite"
        and url.database
        and url.database != ":memory:"
        and url.query.get("mode") != "memory"
    ):
        filename = Path(url.database.removeprefix("file:"))
        if not filename.is_absolute() and not url.database.startswith("file:"):
            filename = Path(app.instance_path) / filename
        return filename.with_name("member_reading.sqlite3").absolute()
    configured = app.config.get("MEMBER_READING_STATE_PATH")
    return Path(configured).absolute() if configured else None


def _connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=3)
    db.execute("PRAGMA secure_delete=ON")
    return db


def init_state(
    app: Flask,
    forget: Callable[[str], None],
    clear: Callable[[str], None] | None = None,
) -> None:
    """Keep a failed initialization visible to callers as a storage failure."""
    path = _path(app)
    app.extensions["member_reading_path"] = path
    off = app.config["MEMBER_LIMIT_MODE"] == "off"
    if path is None:
        if not off:
            _LOG.warning(
                "No member reading state path. Only cached totals are available."
            )
        return
    if off and not path.exists():
        app.extensions["member_reading_path"] = None
        return
    try:
        if not path.exists():
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        with closing(_connect(path)) as db, db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, _VERSION):
                raise sqlite3.DatabaseError("Unsupported reading state version")
            # A version number alone does not identify our schema. Check it
            # before changing permissions or switching an existing WAL file.
            if version:
                db.execute(
                    "SELECT account, state, kind, since, until, decided FROM reading LIMIT 0"
                )
            if version == _VERSION:
                db.execute("SELECT kind, step, total FROM steps LIMIT 0")
                db.execute("SELECT first_day FROM measuring LIMIT 0")
            path.chmod(0o600)
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute("""CREATE TABLE reading (
                        account TEXT PRIMARY KEY, state TEXT NOT NULL,
                        kind TEXT, since INTEGER, until INTEGER, decided INTEGER
                    )""")
            if version in (0, 1):
                db.execute("""CREATE TABLE steps (
                        kind TEXT NOT NULL, step INTEGER NOT NULL, total INTEGER NOT NULL,
                        PRIMARY KEY (kind, step)
                    )""")
                db.execute("CREATE TABLE measuring (first_day TEXT NOT NULL)")
                db.execute(f"PRAGMA user_version={_VERSION}")
            elif version != _VERSION:
                raise sqlite3.DatabaseError("Unsupported reading state version")
            # Older releases ignore this shared clock and can still read version 2.
            db.execute("CREATE TABLE IF NOT EXISTS cleanup (last_run INTEGER NOT NULL)")
            if not off:
                db.execute(
                    "INSERT INTO measuring SELECT ? WHERE NOT EXISTS (SELECT 1 FROM measuring)",
                    (datetime.now(timezone.utc).date().isoformat(),),
                )
        _schedule_cleanup(app, forget)
        if off:
            with connection(write=True) as db:
                if clear is not None:
                    for (account,) in db.execute(
                        "SELECT account FROM reading WHERE state != 'open'"
                    ):
                        try:
                            clear(account)
                        except Exception:  # pylint: disable=broad-except
                            _LOG.warning(
                                "Unable to clear reading totals", exc_info=True
                            )
                db.execute("""UPDATE reading SET state='open', kind=NULL, since=NULL,
                    until=NULL WHERE state != 'open'""")
    except (OSError, sqlite3.Error):
        _LOG.warning("Member reading state is unavailable", exc_info=True)
        app.extensions["member_reading_failed"] = True


def _schedule_cleanup(app: Flask, forget: Callable[[str], None]) -> None:
    """Only the first request after a day starts a background check."""
    next_run = time.time() + 86400
    lock = Lock()
    _cleanup(app, forget)

    @app.before_request
    def schedule() -> None:
        nonlocal next_run
        if time.time() < next_run:
            return
        with lock:
            if time.time() >= next_run:
                next_run = time.time() + 86400
                Thread(target=_cleanup, args=(app, forget), daemon=True).start()


def _cleanup(app: Flask, forget: Callable[[str], None]) -> None:
    """Claim the day across workers before looking up users outside the write lock."""
    try:
        with app.app_context():
            now = int(time.time())
            with connection(write=True) as db:
                last = db.execute("SELECT last_run FROM cleanup").fetchone()
                if last and now < last[0] + 86400:
                    return
                db.execute("DELETE FROM cleanup")
                db.execute("INSERT INTO cleanup VALUES (?)", (now,))
                db.execute(
                    """DELETE FROM reading WHERE
                    (state='open' AND max(coalesce(since, 0), coalesce(decided, 0)) <= ?)
                    OR (state='free' AND max(until, coalesce(decided, 0)) <= ?)""",
                    (now - RETENTION, now - RETENTION),
                )
                accounts = {row[0] for row in db.execute("SELECT account FROM reading")}
            if accounts:
                live = {str(uid) for (uid,) in user_db.session.query(User.id)}
                for account in accounts - live:
                    forget(account)
    except Exception:  # pylint: disable=broad-except
        _LOG.warning("Unable to clean up reading state", exc_info=True)


@contextmanager
def connection(write: bool = False) -> Iterator[sqlite3.Connection | None]:
    """Check the current row on every request, including after rendering.

    SQLite serializes a final check, the cache increments and the decision
    across processes. No locks are held while the view builds its answer.
    """
    if current_app.extensions.get("member_reading_failed"):
        raise sqlite3.DatabaseError("Reading state initialization failed")
    path = current_app.extensions["member_reading_path"]
    if path is None:
        with _LOCAL_LOCK:
            yield None
        return
    with closing(_connect(path)) as db, db:
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def read(db: sqlite3.Connection | None, account: str) -> State:
    if db is None:
        return State()
    row = db.execute(
        "SELECT state, kind, since, until, decided FROM reading WHERE account=?",
        (account,),
    ).fetchone()
    return _state(row)


def read_many(db: sqlite3.Connection | None, accounts: list[str]) -> dict[str, State]:
    if db is None or not accounts:
        return {}
    placeholders = ",".join("?" for _ in accounts)
    rows = db.execute(
        f"SELECT account, state, kind, since, until, decided FROM reading WHERE account IN ({placeholders})",
        accounts,
    )
    return {account: _state(row) for account, *row in rows}


def _state(row) -> State:
    if not row:
        return State()
    state = State(*row)
    if state.state == "free" and state.until is not None and state.until <= time.time():
        return State(decided=state.decided)
    return state


def save(db: sqlite3.Connection | None, account: str, state: State) -> None:
    if db is not None:
        db.execute(
            """INSERT INTO reading(account, state, kind, since, until, decided)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(account) DO UPDATE SET state=excluded.state,
            kind=excluded.kind, since=excluded.since, until=excluded.until,
            decided=excluded.decided""",
            (account, *state),
        )


def raise_steps(db: sqlite3.Connection, kind: str, crossed: list[int]) -> None:
    db.executemany(
        """INSERT INTO steps(kind, step, total) VALUES (?, ?, 1)
        ON CONFLICT(kind, step) DO UPDATE SET total=total+1""",
        ((kind, step) for step in crossed),
    )


def steps(db: sqlite3.Connection | None, thresholds: dict) -> dict:
    result: dict = {
        kind: dict.fromkeys(values, 0) for kind, values in thresholds.items()
    }
    result["first_day"] = None
    if db is not None:
        row = db.execute("SELECT first_day FROM measuring").fetchone()
        if row:
            result["first_day"] = row[0]
        for kind, step, total in db.execute("SELECT kind, step, total FROM steps"):
            result[kind][step] = total
    return result
