"""An invented tree whose living people have birth dates that must not come out.

`build` makes the same tree each time, except for the day of the birth dates. Two such
trees have to give a relative exactly the same answers.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from unittest.mock import patch

from gramps.cli.clidbman import CLIDbManager
from gramps.gen.const import USER_DIRLIST
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import open_database
from gramps.gen.dbstate import DbState
from gramps.gen.lib import (
    Attribute,
    AttributeType,
    ChildRef,
    Citation,
    Date,
    Event,
    EventRef,
    EventRoleType,
    EventType,
    Family,
    FamilyRelType,
    Name,
    NameType,
    Note,
    Person,
    Place,
    RepoRef,
    Repository,
    Source,
    PlaceName,
    Surname,
    Tag,
)

from gramps_webapi.api.search import get_search_indexer
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, modify_user, user_db
from gramps_webapi.auth.const import (
    ROLE_CONTRIBUTOR,
    ROLE_EDITOR,
    ROLE_GUEST,
    ROLE_MEMBER,
    ROLE_OWNER,
)
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_EXAMPLE_GRAMPS_AUTH_CONFIG
from gramps_webapi.dbmanager import WebDbManager

CHANGED = 1_700_000_000
MONTH, YEAR = 5, 1987
ROLES = {
    "owner": ROLE_OWNER,
    "editor": ROLE_EDITOR,
    "contributor": ROLE_CONTRIBUTOR,
    "member": ROLE_MEMBER,
    # confirmed relatives are Members, too
    "self": ROLE_MEMBER,
    "mother": ROLE_MEMBER,
    # says "This is me", and nobody confirmed it
    "claims": ROLE_MEMBER,
    "guest": ROLE_GUEST,
}
# user name -> handle of the person whom the account names
LINKS = {"self": "p-child", "mother": "p-mother", "claims": "p-child"}


def _add(db, trans, kind, obj, handle, gramps_id):
    obj.set_handle(handle)
    obj.set_gramps_id(gramps_id)
    getattr(db, f"add_{kind}")(obj, trans)
    # the same change time in each tree
    getattr(db, f"commit_{kind}")(obj, trans, CHANGED)
    return obj


def _date(*value, modifier=Date.MOD_NONE, text=""):
    date = Date()
    if modifier == Date.MOD_TEXTONLY:
        date.set_as_text(text)
    else:
        date.set(modifier=modifier, value=value, text=text)
    return date


class Tree:
    """Handles of what `build` planted."""

    def __init__(self, day: int):
        self.day = day
        self.people: list[str] = []
        self.families: list[str] = []
        self.events: list[str] = []
        # events that a relative never gets with the day
        self.hidden_events: list[str] = []
        # plural in URLs -> handles
        self.others: dict[str, list[str]] = {}


def build(name: str, day: int) -> Tree:
    """Create the tree in the test database folder."""
    for path in USER_DIRLIST:
        os.makedirs(path, exist_ok=True)
    CLIDbManager(DbState()).create_new_db_cli(name, dbid="sqlite")
    db = open_database(name, force_unlock=True)
    tree = Tree(day)
    with DbTxn("plant births", db) as trans:
        place = Place()
        place_name = PlaceName()
        place_name.set_value("Inventown")
        place.set_name(place_name)
        _add(db, trans, "place", place, "pl-town", "P9001")
        note = Note("The family met in Inventown.")
        _add(db, trans, "note", note, "n-town", "N9001")
        repository = Repository()
        repository.set_name("Inventown archive")
        _add(db, trans, "repository", repository, "r-town", "R9001")
        source = Source()
        source.set_title("Inventown register")
        ref = RepoRef()
        ref.set_reference_handle("r-town")
        source.add_repo_reference(ref)
        _add(db, trans, "source", source, "s-town", "S9001")
        citation = Citation()
        citation.set_reference_handle("s-town")
        _add(db, trans, "citation", citation, "c-town", "C9001")
        tag = Tag()
        tag.set_handle("t-town")
        tag.set_name("Inventown")
        db.add_tag(tag, trans)
        db.commit_tag(tag, trans, CHANGED)
        tree.others = {
            "places": ["pl-town"],
            "notes": ["n-town"],
            "repositories": ["r-town"],
            "sources": ["s-town"],
            "citations": ["c-town"],
            "tags": ["t-town"],
        }

        def event(handle, kind, date, hidden=True, age=None):
            obj = Event()
            obj.set_type(kind)
            obj.set_date_object(date)
            obj.set_place_handle("pl-town")
            obj.add_note("n-town")
            obj.add_citation("c-town")
            obj.add_tag("t-town")
            if age:
                obj.add_attribute(_age(age))
            _add(db, trans, "event", obj, handle, f"E9{len(tree.events):03d}")
            tree.events.append(handle)
            if hidden:
                tree.hidden_events.append(handle)
            return handle

        def person(handle, first, events=(), gender=Person.UNKNOWN):
            obj = Person()
            name_obj = Name()
            name_obj.set_first_name(first)
            surname = Surname()
            surname.set_surname("Canarybird")
            name_obj.add_surname(surname)
            obj.set_primary_name(name_obj)
            obj.set_gender(gender)
            for item in events:
                handle_, role, *age = item if isinstance(item, tuple) else (item, 1)
                ref = EventRef()
                ref.set_reference_handle(handle_)
                ref.set_role(EventRoleType(role))
                if age:
                    ref.add_attribute(_age(age[0]))
                obj.add_event_ref(ref)
                found = db.get_event_from_handle(handle_)
                if role == 1 and found.get_type() == EventType.BIRTH:
                    if obj.get_birth_ref() is None:
                        obj.set_birth_ref(ref)
                if role == 1 and found.get_type() == EventType.DEATH:
                    obj.set_death_ref(ref)
            _add(db, trans, "person", obj, handle, f"I9{len(tree.people):03d}")
            tree.people.append(handle)
            return obj

        def _age(text):
            attribute = Attribute()
            attribute.set_type(AttributeType.AGE)
            attribute.set_value(text)
            return attribute

        born = (day, MONTH, YEAR, False)
        span = (day, MONTH, YEAR, False, day + 2, MONTH, YEAR, False)
        event("e-child", EventType.BIRTH, _date(*born))
        event("e-twins", EventType.BIRTH, _date(*born, text=f"the {day}th of May"))
        event("e-about", EventType.BIRTH, _date(*born, modifier=Date.MOD_ABOUT))
        event("e-range", EventType.BIRTH, _date(*span, modifier=Date.MOD_RANGE))
        event("e-baptism", EventType.BAPTISM, _date(*born))
        event("e-naming", (EventType.CUSTOM, "Naming ceremony"), _date(*born))
        event("e-orphan", EventType.BIRTH, _date(*born))
        event(
            "e-words",
            EventType.BIRTH,
            _date(modifier=Date.MOD_TEXTONLY, text=f"{day} May {YEAR}, a Thursday"),
        )
        event("e-mother", EventType.BIRTH, _date(day, MONTH, YEAR - 27, False))
        event("e-father", EventType.BIRTH, _date(day, MONTH, YEAR - 28, False))
        event("e-cousin", EventType.BIRTH, _date(day, MONTH, YEAR + 1, False))
        # open for everybody
        event("e-dead", EventType.BIRTH, _date(11, 2, 1931, False), hidden=False)
        # between the days of the twin trees, so that sorting could tell them apart
        event("e-middle", EventType.BIRTH, _date(17, MONTH, YEAR, False), hidden=False)
        event("e-end", EventType.DEATH, _date(2, 2, 2001, False), hidden=False)
        event("e-death", EventType.DEATH, _date(9, 3, 1999, False), hidden=False)
        event("e-old", EventType.BIRTH, _date(13, 8, 1880, False), hidden=False)
        event("e-wedding", EventType.MARRIAGE, _date(21, 6, 2014, False), hidden=False)
        event("e-school", EventType.GRADUATION, _date(3, 7, 2009, False), hidden=False)

        exact = f"22 years, 1 month, {day} days"
        person("p-mother", "Mira", ["e-mother"], Person.FEMALE)
        person("p-father", "Falk", ["e-father"], Person.MALE)
        child = person("p-child", "Carla", ["e-child", ("e-school", 1, exact)])
        child.primary_name.set_date_object(_date(*born))
        other = Name(child.primary_name)
        other.set_type(NameType.AKA)
        child.add_alternate_name(other)
        db.commit_person(child, trans, CHANGED)
        person("p-twin1", "Tina", ["e-twins"])
        person("p-twin2", "Tom", ["e-twins", ("e-death", EventRoleType.WITNESS)])
        person("p-about", "Abel", ["e-about"])
        person("p-range", "Ria", ["e-range"])
        person("p-baptism", "Bela", ["e-baptism"])
        person("p-naming", "Nora", ["e-naming"])
        person("p-words", "Willa", ["e-words"])
        person("p-cousin", "Cato", ["e-cousin"], Person.MALE)
        person("p-dead", "Dora", ["e-dead", "e-death"])
        person("p-middle", "Mats", ["e-middle", "e-end"])
        person("p-old", "Otto", ["e-old"])

        def family(handle, father, mother, children, events=()):
            obj = Family()
            obj.set_father_handle(father)
            obj.set_mother_handle(mother)
            obj.set_relationship(FamilyRelType(FamilyRelType.MARRIED))
            for item in children:
                ref = ChildRef()
                ref.set_reference_handle(item)
                obj.add_child_ref(ref)
            for handle_, age in events:
                ref = EventRef()
                ref.set_reference_handle(handle_)
                ref.set_role(EventRoleType(EventRoleType.FAMILY))
                attribute = Attribute()
                attribute.set_type(AttributeType.MOTHER_AGE)
                attribute.set_value(age)
                ref.add_attribute(attribute)
                obj.add_event_ref(ref)
            _add(db, trans, "family", obj, handle, f"F9{len(tree.families):03d}")
            tree.families.append(handle)
            for parent in (father, mother):
                record = db.get_person_from_handle(parent)
                record.add_family_handle(handle)
                db.commit_person(record, trans, CHANGED)
            for item in children:
                record = db.get_person_from_handle(item)
                record.add_parent_family_handle(handle)
                db.commit_person(record, trans, CHANGED)

        family(
            "f-home",
            "p-father",
            "p-mother",
            ["p-child", "p-twin1", "p-twin2"],
            [("e-wedding", exact)],
        )
        family("f-couple", "p-cousin", "p-child", [])
    db.close()
    return tree


def write_readers(
    path,
    user_ids,
    written_at=None,
    deaths=None,
    spouses=None,
    unproven=None,
    typed=None,
    **blocked,
):
    """Write the companion's list with `self` and `mother` as confirmed relatives.

    `unproven` changes the part about entries that nobody vouches for. With False, there is
    no such part, as in the list of an older companion.
    """
    readers = {
        user_ids[name]: {
            "person": LINKS[name],
            "families": [],
            "children": {},
            "parents": {},
            "pairs": {},
            "closed": False,
        }
        for name in ("self", "mother")
    }
    for name, entry in blocked.items():
        readers[user_ids[name]].update(entry)
    document = {
        "version": 3,
        "written_at": time.time() if written_at is None else written_at,
        "readers": readers,
        "typed": {user_ids[name]: births for name, births in (typed or {}).items()},
        "deaths": {"events": [], "people": []} if deaths is None else deaths,
    }
    if unproven is not False:
        document["unproven"] = {
            "events": {},
            "families": [],
            "children": {},
            "parents": {},
            "pairs": {},
            "closed": False,
            **(unproven or {}),
        }
    if spouses is not None:
        document["spouses"] = spouses
    temporary = f"{path}.new"
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(document, file)
    os.replace(temporary, path)


class Site:
    """The API with one tree and an account of each kind."""

    def __init__(self, app, client, tree_id, planted, readers_path):
        self.app, self.client, self.tree_id = app, client, tree_id
        self.tree, self.readers_path = planted, readers_path
        self.user_ids: dict[str, str] = {}
        self.headers: dict[str, dict[str, str]] = {}

    def login(self, name):
        """Get a new token, for example after a change of role."""
        answer = self.client.post(
            "/api/token/", json={"username": name, "password": f"{name}-password"}
        )
        self.headers[name] = {
            "Authorization": f"Bearer {answer.get_json()['access_token']}"
        }

    def get(self, name, url, **kwargs):
        """Send a GET request as this account."""
        headers = {**self.headers[name], **kwargs.pop("headers", {})}
        return self.client.get(url, headers=headers, **kwargs)

    def post(self, name, url, **kwargs):
        """Send a POST request as this account."""
        return self.client.post(url, headers=self.headers[name], **kwargs)

    @contextmanager
    def database(self):
        """Open the tree itself, without any limit."""
        with self.app.app_context():
            state = WebDbManager(dirname=self.tree_id).get_db(
                readonly=False, user_id=self.user_ids["owner"]
            )
            try:
                yield state.db
            finally:
                state.db.close()

    def stored(self, table, handle):
        """Return a record as the database holds it, byte for byte."""
        with self.database() as db:
            db.dbapi.execute(
                f"SELECT json_data FROM {table} WHERE handle = ?", [handle]
            )
            return db.dbapi.fetchone()[0]

    def list_readers(self, /, **kwargs):
        """Let the companion's list be fresh again."""
        write_readers(self.readers_path, self.user_ids, **kwargs)


def open_site(name, day, folder, **config) -> Site:
    """Build a tree and an API in front of it."""
    planted = build(name, day)
    readers_path = str(folder / f"{name}-readers.json")
    with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_EXAMPLE_GRAMPS_AUTH_CONFIG}):
        app = create_app(
            config={
                "TESTING": True,
                "PROPAGATE_EXCEPTIONS": False,
                "RATELIMIT_ENABLED": False,
                "MEDIA_BASE_DIR": str(folder),
                "USER_DB_URI": f"sqlite:///{folder}/{name}-users.sqlite",
                "LIVING_BIRTH_DATES": "month",
                "LIVING_YEARS": "100",
                "BIRTH_READERS_PATH": readers_path,
                "REQUEST_CACHE_CONFIG": {
                    "CACHE_TYPE": "FileSystemCache",
                    "CACHE_DIR": str(folder / f"{name}-cache"),
                    "CACHE_DEFAULT_TIMEOUT": 0,
                },
                **config,
            },
            config_from_env=False,
        )
    client = app.test_client()
    with app.app_context():
        user_db.create_all()
        manager = WebDbManager(name=name, create_if_missing=False)
        for user, role in ROLES.items():
            add_user(
                name=user, password=f"{user}-password", role=role, tree=manager.dirname
            )
        for user, handle in LINKS.items():
            modify_user(name=user, person_handle=handle)
        site = Site(app, client, manager.dirname, planted, readers_path)
        from gramps_webapi.auth import get_guid

        site.user_ids = {user: str(get_guid(user)) for user in ROLES}
        state = manager.get_db()
        get_search_indexer(manager.dirname).reindex_full(state.db)
        state.db.close()
    for user in ROLES:
        site.login(user)
    site.list_readers()
    return site
