"""Defer Gramps' name statistics until a tree handle uses them."""

from collections import UserDict
from contextlib import contextmanager
from functools import cached_property


class _DeferredStats(UserDict):
    """The mapping Gramps gives to GenderStats, with its original values."""

    def __init__(self, read):
        self.read = read
        self.original = None

    @cached_property
    def data(self):
        self.original = self.read()
        return self.original.copy()


@contextmanager
def defer_name_statistics(db, *, sqlite):
    """Intercept the load on this handle and save only when counts changed."""
    read = db.get_gender_stats
    save = db.save_gender_stats
    deferred = _DeferredStats(read)

    def save_changed(gender_stats):
        current = gender_stats.stats
        if current is deferred:
            original = deferred.original
            if original is None:
                return
            current = deferred.data
        else:
            # Gramps can replace the mapping, for example when rebuilding it.
            original = read()
        if original == current:
            return
        if not sqlite or not _save_sqlite_changes(db, original, current):
            save(gender_stats)
        if gender_stats.stats is deferred:
            deferred.original = current.copy()

    db.get_gender_stats = lambda: deferred
    db.save_gender_stats = save_changed
    try:
        yield
    finally:
        del db.get_gender_stats


def _save_sqlite_changes(db, original, current):
    """Save small changes and let Gramps handle larger ones."""
    changed = {
        name: counts for name, counts in current.items() if original.get(name) != counts
    }
    # A different writer may have inserted even a name absent from our snapshot.
    replaced = [*changed, *(original.keys() - current.keys())]
    if len(replaced) > 500:
        # Each filtered delete scans the unindexed table.
        return False
    placeholders = ", ".join("?" for _ in replaced)
    predicate = f"given_name IN ({placeholders})"
    if None in replaced:
        predicate += " OR given_name IS NULL"
    db._txn_begin()
    try:
        db.dbapi.execute(f"DELETE FROM gender_stats WHERE {predicate}", replaced)
        for name, counts in changed.items():
            db.dbapi.execute(
                "INSERT INTO gender_stats (given_name, female, male, unknown) "
                "VALUES (?, ?, ?, ?)",
                (name, *counts),
            )
        db._txn_commit()
    except Exception:
        db._txn_abort()
        raise
    return True
