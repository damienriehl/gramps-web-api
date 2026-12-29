"""Cross-process revision marks for SQLite trees."""

import logging
import os
import time
from fcntl import LOCK_EX, LOCK_SH, flock
from fractions import Fraction
from typing import BinaryIO

_MARK_FILE = "webapi-last-change"
_META_FILE = "meta_data.db"
_LOG = logging.getLogger(__name__)


def _mtime_ns(directory: str, filename: str) -> int | None:
    try:
        return os.stat(os.path.join(directory, filename)).st_mtime_ns
    except FileNotFoundError:
        return None


def _read_mark(marker: BinaryIO, metadata: int | None) -> int | Fraction | None:
    marker.seek(0)
    value = marker.read()
    try:
        return int(value) if value else None
    except ValueError:
        # Keep damaged revisions distinct from every integer mark, even when
        # the filesystem timestamps repeat or metadata is newer than the mark.
        stat = os.fstat(marker.fileno())
        stamp = max(stat.st_mtime_ns, stat.st_ctime_ns, metadata or 0)
        return Fraction(2 * stamp + 1, 2)


def _change_times(directory: str) -> tuple[int | None, int | Fraction | None]:
    metadata = _mtime_ns(directory, _META_FILE)
    try:
        with open(os.path.join(directory, _MARK_FILE), "rb") as marker:
            flock(marker, LOCK_SH)
            return metadata, _read_mark(marker, metadata)
    except FileNotFoundError:
        return metadata, None


def tree_last_change(directory: str) -> int | Fraction | None:
    """Read the latest change time in nanoseconds."""
    return max(
        (stamp for stamp in _change_times(directory) if stamp is not None), default=None
    )


def tree_cache_revision(
    directory: str,
) -> tuple[int | None, int | Fraction | None, int | None] | None:
    """Identify changes to either timestamp or replacement of the SQLite file."""
    metadata, mark = _change_times(directory)
    if metadata is None and mark is None:
        return None
    try:
        inode = os.stat(os.path.join(directory, "sqlite.db")).st_ino
    except FileNotFoundError:
        inode = None
    return metadata, mark, inode


def mark_tree_change(directory: str) -> None:
    """Advance the SQLite revision after a successful commit."""
    try:
        with open(os.path.join(directory, _MARK_FILE), "a+b") as marker:
            # Keep the inode stable so concurrent writers lock the same file.
            flock(marker, LOCK_EX)
            metadata = _mtime_ns(directory, _META_FILE) or 0
            previous = _read_mark(marker, metadata) or 0
            mark = max(time.time_ns(), int(max(previous, metadata)) + 1)
            marker.truncate(0)
            marker.write(str(mark).encode("ascii"))
    except OSError:
        _LOG.exception("Could not mark tree change")
