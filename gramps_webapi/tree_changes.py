"""Cross-process revision marks for SQLite trees."""

import errno
import logging
import os
import time
from fcntl import LOCK_EX, LOCK_SH, flock
from fractions import Fraction
from typing import BinaryIO

_MARK_FILE = "webapi-last-change"
_META_FILE = "meta_data.db"
_SQLITE_FILE = "sqlite.db"
_LOG = logging.getLogger(__name__)


def _mtime_ns(directory: str, filename: str) -> int | None:
    try:
        return os.stat(os.path.join(directory, filename)).st_mtime_ns
    except FileNotFoundError:
        return None


def _parse_mark(marker: BinaryIO, value: bytes, metadata: int | None) -> int | Fraction:
    try:
        return int(value)
    except ValueError:
        # An empty file can be left by an interrupted first write. Keep empty
        # and damaged revisions distinct from every integer mark.
        stat = os.fstat(marker.fileno())
        stamp = max(stat.st_mtime_ns, stat.st_ctime_ns, metadata or 0)
        return Fraction(2 * stamp + 1, 2)


def _change_times(directory: str) -> tuple[int | None, int | Fraction | None]:
    metadata = _mtime_ns(directory, _META_FILE)
    try:
        with open(os.path.join(directory, _MARK_FILE), "rb") as marker:
            flock(marker, LOCK_SH)
            return metadata, _parse_mark(marker, marker.read(), metadata)
    except FileNotFoundError:
        return metadata, None


def tree_last_change(directory: str) -> int | Fraction | None:
    """Read the latest change time in nanoseconds."""
    metadata, mark = _change_times(directory)
    # The birth-date list also has to expire if a writer commits without marking.
    sqlite_mtime = _mtime_ns(directory, _SQLITE_FILE)
    return max(
        (stamp for stamp in (metadata, mark, sqlite_mtime) if stamp is not None),
        default=None,
    )


def tree_cache_revision(
    directory: str,
) -> tuple[int | None, int | Fraction | None, int | None, int | None] | None:
    """Identify changes to the metadata, mark, or SQLite file."""
    metadata, mark = _change_times(directory)
    try:
        stat = os.stat(os.path.join(directory, _SQLITE_FILE))
        inode, sqlite_mtime = stat.st_ino, stat.st_mtime_ns
    except FileNotFoundError:
        if metadata is None and mark is None:
            return None
        inode = sqlite_mtime = None
    return metadata, mark, inode, sqlite_mtime


def mark_tree_change(directory: str) -> None:
    """Advance the SQLite revision after a successful commit."""
    try:
        fd = os.open(
            os.path.join(directory, _MARK_FILE),
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC,
            0o666,
        )
        with os.fdopen(fd, "rb") as marker:
            # Keep the inode stable so concurrent writers lock the same file.
            flock(marker, LOCK_EX)
            metadata = _mtime_ns(directory, _META_FILE) or 0
            old = marker.read()
            previous = _parse_mark(marker, old, metadata)
            mark = max(time.time_ns(), int(max(previous, metadata)) + 1)
            value = str(mark).encode("ascii")
            offset = 0
            while offset < len(value):
                written = os.pwrite(fd, value[offset:], offset)
                if not written:
                    raise OSError(errno.EIO, "Could not write revision mark")
                offset += written
            if len(old) > len(value):
                os.ftruncate(fd, len(value))
    except OSError:
        _LOG.exception("Could not mark tree change")
