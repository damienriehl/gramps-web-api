"""Name statistics on the API's SQLite tree handles."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.lib import Note, Person

from gramps_webapi.api.util import close_db
from gramps_webapi.dbmanager import WebDbManager


@pytest.fixture
def tree(tmp_path):
    return WebDbManager(name=f"Invented name statistics {tmp_path.name}")


@pytest.fixture
def statements(monkeypatch):
    connect = sqlite3.connect
    sql = []

    def trace(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(sql.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", trace)
    return sql


@contextmanager
def opened(tree, *, readonly=False):
    db = tree.get_db(readonly=readonly).db
    try:
        yield db
    finally:
        close_db(db)


def add_person(db, txn):
    person = Person()
    person.set_handle("invented-person")
    person.get_primary_name().set_first_name("Quillwick Reed")
    person.set_gender(Person.MALE)
    db.add_person(person, txn)


def stored_rows(tree):
    with closing(sqlite3.connect(Path(tree.path) / "sqlite.db")) as connection:
        return connection.execute(
            "SELECT given_name, female, male, unknown FROM gender_stats ORDER BY given_name"
        ).fetchall()


def test_queries_only_for_used_statistics(tree, statements):
    with opened(tree) as db, DbTxn("Add an invented person", db) as txn:
        add_person(db, txn)
    before = stored_rows(tree)
    statements.clear()
    with opened(tree, readonly=True) as db:
        assert db.has_person_handle("invented-person")
        assert not any("gender_stats" in sql for sql in statements)
        assert db.genderStats.guess_gender("Quillwick") == Person.MALE
        assert sum("FROM gender_stats" in sql for sql in statements) == 1

    statements.clear()
    with opened(tree) as db, DbTxn("Add a note", db) as txn:
        db.add_note(Note("Invented note"), txn)
    assert not any("gender_stats" in sql for sql in statements)
    assert stored_rows(tree) == before


def test_name_edit_writes_only_changed_rows(tree, statements):
    with opened(tree) as db, DbTxn("Add an invented person", db) as txn:
        add_person(db, txn)
        person = Person()
        person.get_primary_name().set_first_name("Ploverwick")
        db.add_person(person, txn)

    statements.clear()
    with opened(tree) as db, DbTxn("Rename an invented person", db) as txn:
        person = db.get_person_from_handle("invented-person")
        person.get_primary_name().set_first_name("Wrenwick")
        db.commit_person(person, txn)
    writes = [
        sql
        for sql in statements
        if "gender_stats" in sql and sql.startswith(("INSERT", "UPDATE", "DELETE"))
    ]
    assert sum(sql.startswith("DELETE") for sql in writes) == 1
    assert all(
        "Ploverwick" not in sql and sql != "DELETE FROM gender_stats" for sql in writes
    )
    assert stored_rows(tree) == [
        ("Ploverwick", 0, 0, 1),
        ("Quillwick", 0, 0, 0),
        ("Wrenwick", 1, 0, 0),
    ]


@pytest.mark.parametrize("count", [500, 501])
def test_bulk_save_at_batch_limit(tree, statements, count):
    with opened(tree) as db, DbTxn("Add an invented person", db) as txn:
        add_person(db, txn)

    names = [f"Quillwisp{i:03}" for i in range(count)]
    statements.clear()
    with opened(tree) as db, DbTxn("Save invented names", db) as txn:
        for name in names:
            db.genderStats.count_name(name, Person.UNKNOWN)
        db.add_note(Note("Invented bulk update"), txn)

    deletes = [sql for sql in statements if sql.startswith("DELETE FROM gender_stats")]
    assert stored_rows(tree) == [("Quillwick", 1, 0, 0)] + [
        (name, 0, 0, 1) for name in names
    ]
    assert len(deletes) == 1
    assert (deletes[0] == "DELETE FROM gender_stats") == (count == 501)


def test_writable_close_preserves_another_handles_unrelated_counts(tree):
    with opened(tree) as first:
        assert first.genderStats.name_stats("Ploverwick") == (0, 0, 0)
        with opened(tree) as second, DbTxn("Add a second name", second) as txn:
            for name in ("Ploverwick", "Flintwick"):
                person = Person()
                person.get_primary_name().set_first_name(name)
                second.add_person(person, txn)
        with DbTxn("Add a first name", first) as txn:
            add_person(first, txn)
            person = Person()
            person.get_primary_name().set_first_name("Ploverwick")
            first.add_person(person, txn)
    assert stored_rows(tree) == [
        ("Flintwick", 0, 0, 1),
        ("Ploverwick", 0, 0, 1),
        ("Quillwick", 1, 0, 0),
    ]
