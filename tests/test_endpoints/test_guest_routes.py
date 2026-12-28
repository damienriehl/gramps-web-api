"""A Guest may use only the listed routes, and only for records people lead to."""

import json
import re
from unittest.mock import patch

import pytest
from gramps.gen.db import DbTxn
from gramps.gen.db.utils import open_database
from gramps.gen.lib import (
    Attribute,
    Citation,
    Event,
    EventRef,
    Family,
    Media,
    MediaRef,
    Note,
    Person,
    Place,
    PlaceName,
    PlaceRef,
    RepoRef,
    Repository,
    Source,
    StyledText,
    StyledTextTag,
    StyledTextTagType,
    Surname,
    Tag,
)

from gramps_webapi.api.guest import APP_ROUTES, GUEST_ROUTES
from gramps_webapi.api.search import get_search_indexer
from gramps_webapi.app import create_app
from gramps_webapi.auth import add_user, user_db
from gramps_webapi.auth.const import ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER
from gramps_webapi.const import ENV_CONFIG_FILE, TEST_EXAMPLE_GRAMPS_AUTH_CONFIG
from gramps_webapi.dbmanager import WebDbManager
from tests import ExampleDbSQLite

TREE = "guest_routes"
PLURAL = {
    "Place": "places",
    "Source": "sources",
    "Citation": "citations",
    "Repository": "repositories",
    "Media": "media",
    "Note": "notes",
    "Event": "events",
    "Family": "families",
    "Tag": "tags",
}


def _person(db, trans, name, private=False):
    person = Person()
    surname = Surname()
    surname.set_surname(name)
    person.get_primary_name().add_surname(surname)
    person.set_privacy(private)
    db.add_person(person, trans)
    return person


def _chain(db, trans, person, mark):
    """Give a person one record of every kind, in public references."""
    made = {}
    tag = Tag()
    tag.set_name(f"{mark} tag")
    made["Tag"] = db.add_tag(tag, trans)
    repository = Repository()
    repository.set_name(f"{mark} repository")
    made["Repository"] = db.add_repository(repository, trans)
    source = Source()
    source.set_title(f"{mark} source")
    ref = RepoRef()
    ref.set_reference_handle(repository.handle)
    source.add_repo_reference(ref)
    made["Source"] = db.add_source(source, trans)
    citation = Citation()
    citation.set_page(f"{mark} page")
    citation.set_reference_handle(source.handle)
    made["Citation"] = db.add_citation(citation, trans)
    note = Note()
    note.set(f"{mark} note")
    made["Note"] = db.add_note(note, trans)
    media = Media()
    media.set_description(f"{mark} picture")
    # a loop: the media object and the source lead to each other
    media.add_citation(citation.handle)
    made["Media"] = db.add_media(media, trans)
    ref = MediaRef()
    ref.set_reference_handle(media.handle)
    source.add_media_reference(ref)
    db.commit_source(source, trans)
    around = Place()
    around.set_name(PlaceName(value=f"{mark} county"))
    db.add_place(around, trans)
    place = Place()
    place.set_name(PlaceName(value=f"{mark} place"))
    ref = PlaceRef()
    ref.set_reference_handle(around.handle)
    place.add_placeref(ref)
    made["Place"] = db.add_place(place, trans)
    event = Event()
    event.set_description(f"{mark} event")
    event.set_place_handle(place.handle)
    made["Event"] = db.add_event(event, trans)
    ref = EventRef()
    ref.set_reference_handle(event.handle)
    person.add_event_ref(ref)
    ref = MediaRef()
    ref.set_reference_handle(media.handle)
    person.add_media_reference(ref)
    person.add_note(note.handle)
    person.add_tag(tag.handle)
    db.commit_person(person, trans)
    made["around"] = around.handle
    return made


def _plant(db):
    with DbTxn("plant", db) as trans:
        public = _person(db, trans, "Shownname")
        private = _person(db, trans, "Hiddenname", private=True)
        handles = {
            "public": public.handle,
            "private": private.handle,
            "shown": _chain(db, trans, public, "Shown"),
            "hidden": _chain(db, trans, private, "Hidden"),
        }
        hidden = handles["hidden"]
        # nobody is left in this family for a Guest
        family = Family()
        family.set_father_handle(private.handle)
        hidden["Family"] = db.add_family(family, trans)
        private.add_family_handle(family.handle)
        db.commit_person(private, trans)
        family = Family()
        family.set_father_handle(public.handle)
        family.set_mother_handle(private.handle)
        handles["shown"]["Family"] = db.add_family(family, trans)
        for person in (public, private):
            person.add_family_handle(family.handle)
            db.commit_person(person, trans)
        # only a private part of a public person leads to this note
        note = Note()
        note.set("Hidden attribute note")
        handles["private_part"] = db.add_note(note, trans)
        attribute = Attribute()
        attribute.set_value("Hidden attribute")
        attribute.set_privacy(True)
        attribute.add_note(note.handle)
        public.add_attribute(attribute)
        # a private name is replaced, and what it refers to stays hidden
        named = _person(db, trans, "Hiddenother")
        note = Note()
        note.set("Hidden name note")
        handles["private_name"] = db.add_note(note, trans)
        named.get_primary_name().set_privacy(True)
        named.get_primary_name().add_note(note.handle)
        db.commit_person(named, trans)
        handles["named"] = named.handle
        # nothing uses this place at all
        place = Place()
        place.set_name(PlaceName(value="Hidden orphan"))
        handles["orphan"] = db.add_place(place, trans)
        # a link in a visible note leads to a record, too
        linked = Place()
        linked.set_name(PlaceName(value="Linked place"))
        handles["linked"] = db.add_place(linked, trans)
        note = Note()
        note.set_styledtext(
            StyledText(
                "see",
                [
                    StyledTextTag(
                        StyledTextTagType.LINK,
                        f"gramps://Place/handle/{linked.handle}",
                        [(0, 3)],
                    )
                ],
            )
        )
        public.add_note(db.add_note(note, trans))
        db.commit_person(public, trans)
        handles["ids"] = {
            (which, kind): getattr(db, f"get_{kind.lower()}_from_handle")(
                handles[which][kind]
            ).gramps_id
            for which in ("shown", "hidden")
            for kind in PLURAL
            if kind != "Tag"
        }
        handles["ids"]["private"] = private.gramps_id
        handles["ids"]["public"] = public.gramps_id
    return handles


def build_site(name):
    """Yield a function that asks the app of a synthetic tree as a role."""
    ExampleDbSQLite(name=name)
    db = open_database(name, force_unlock=True)
    handles = _plant(db)
    db.close()
    with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_EXAMPLE_GRAMPS_AUTH_CONFIG}):
        app = create_app(
            {"TESTING": True, "RATELIMIT_ENABLED": False, "TREE": name},
            config_from_env=False,
        )
    tokens = {}
    client = app.test_client()
    with app.app_context():
        user_db.create_all()
        manager = WebDbManager(name=name)
        for role in (ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER):
            add_user(f"routes{role}", "synthetic-pw", role=role, tree=manager.dirname)
        state = manager.get_db()
        get_search_indexer(manager.dirname).reindex_full(state.db)
        state.db.close()
    for role in (ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER):
        answer = client.post(
            "/api/token/",
            json={"username": f"routes{role}", "password": "synthetic-pw"},
        )
        tokens[role] = {"Authorization": f"Bearer {answer.json['access_token']}"}

    def get(path, role=ROLE_GUEST, method="GET", **options):
        return client.open(
            f"/api{path}", method=method, headers=tokens[role], **options
        )

    get.app, get.handles, get.client = app, handles, client
    yield get
    with app.app_context():
        user_db.drop_all()


@pytest.fixture(scope="module")
def site():
    yield from build_site(TREE)


def _path(rule):
    path = re.sub(r"<int:[^>]+>", "1", rule.rule)
    return re.sub(r"<[^>]+>", "x", path).removeprefix("/api")


METHODS = ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH")


def test_every_other_route_is_refused(site):
    """Fails closed for each route of the app, also for a new one."""
    refused = 0
    endpoints = set()
    for rule in site.app.url_map.iter_rules():
        endpoints.add(rule.endpoint)
        if rule.endpoint in APP_ROUTES:
            assert not rule.rule.startswith("/api")
            continue
        allowed = GUEST_ROUTES.get(rule.endpoint)
        for method in METHODS:
            wanted = "GET" if method == "HEAD" else method
            if method not in rule.methods or (allowed and wanted in allowed.methods):
                continue
            answer = site(_path(rule), method=method, json={})
            assert answer.status_code == 403, (method, rule.rule)
            refused += 1
    assert refused > 400
    # no entry for a route that is gone or renamed
    assert GUEST_ROUTES.keys() <= endpoints


def test_allowed_routes_are_these():
    """Changing the list takes a decision about what a Guest may do."""
    assert sorted(GUEST_ROUTES) == sorted(
        f"api.{name}"
        for name in (
            "token token_refresh oidcconfigresource register_config"
            " request_password_reset reset_password user change_password"
            " metadata tree_config translation translations person people"
            " person-timeline family families event events media_object"
            " media_objects note notes citation citations source repository"
            " place tag media_file get_thumbnail get_cropped"
            " get_thumbnail_cropped relation relations relation-paths search"
            " search_suggestions"
        ).split()
    )
    writes = {name for name, route in GUEST_ROUTES.items() if "POST" in route.methods}
    assert writes == {
        "api.token",
        "api.token_refresh",
        "api.request_password_reset",
        "api.reset_password",
        "api.change_password",
        "api.translation",
    }


def test_new_route_is_refused():
    with patch.dict("os.environ", {ENV_CONFIG_FILE: TEST_EXAMPLE_GRAMPS_AUTH_CONFIG}):
        app = create_app({"TESTING": True, "TREE": TREE}, config_from_env=False)
    app.add_url_rule("/api/brand-new/", "brand_new", lambda: "secret")
    with (
        patch("gramps_webapi.api.guest.is_guest_request", return_value=True),
        app.test_client() as client,
    ):
        assert client.get("/api/brand-new/").status_code == 403
        assert client.get("/ready").status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/people/",
        "/people/?filter=x",
        "/people/?gramps_id=I0001&filter=x",
        "/people/?rules=[]",
        "/people/?rules={",
        '/people/?rules={"rules":[]}',
        '/people/?rules={"rules":[{"name":"HasTag","values":["x"]}]}',
        '/people/?rules={"invert":true,"rules":[{"name":"DegreesOfSeparation","values":["I1","1"]}]}',
        "/families/",
        "/events/?dates=1990/*/*",
        "/anniversaries/home/?date=2026-05-23&locale=en",
        '/events/?handles=x&rules={"rules":[]}',
        "/notes/?page=1",
        "/citations/",
        "/media/",
        "/metadata/?surnames=1",
        "/users/owner/",
        "/trees/other/config",
    ],
)
def test_lists_and_filters_are_refused(site, path):
    assert site(path).status_code == 403


def test_own_account_is_read_only_except_for_the_password(site):
    before = site("/users/-/").json
    for change in ({"full_name": "Somebody Else"}, {"email": "new@example.invalid"}):
        assert site("/users/-/", method="PUT", json=change).status_code == 403
    assert site("/users/-/").json == before
    wrong = {"old_password": "wrong", "new_password": "synthetic-pw-2"}
    answer = site("/users/-/password/change", method="POST", json=wrong)
    # refused by the password check itself
    assert "password" in answer.json["error"]["message"].lower()
    # a Member still edits their own details
    change = {"full_name": "Member Name"}
    assert site("/users/-/", ROLE_MEMBER, "PUT", json=change).status_code == 200


@pytest.mark.parametrize("kind", PLURAL)
@pytest.mark.parametrize("query", ["", "?extend=all&profile=all&backlinks=1"])
def test_record_needs_a_visible_person(site, kind, query):
    """A record that only hidden people use looks like one that doesn't exist."""
    shown, hidden = site.handles["shown"][kind], site.handles["hidden"][kind]
    answer = site(f"/{PLURAL[kind]}/{shown}{query}")
    assert answer.status_code == 200
    assert "Hidden" not in answer.text and hidden not in answer.text
    missing = site(f"/{PLURAL[kind]}/missing{query}")
    answer = site(f"/{PLURAL[kind]}/{hidden}{query}")
    assert (answer.status_code, answer.data) == (404, missing.data)
    assert site(f"/{PLURAL[kind]}/{hidden}{query}", ROLE_MEMBER).status_code == 200


@pytest.mark.parametrize("kind", ["Citation", "Media", "Note", "Event", "Family"])
def test_lookup_by_id(site, kind):
    path = f"/{PLURAL[kind]}/?gramps_id="
    assert site(path + site.handles["ids"]["shown", kind]).status_code == 200
    hidden = site(path + site.handles["ids"]["hidden", kind])
    missing = site(path + "NOSUCH")
    assert (hidden.status_code, hidden.data) == (404, missing.data)
    handles = ",".join(site.handles[which][kind] for which in ("shown", "hidden"))
    rows = site(f"/{PLURAL[kind]}/?handles={handles},missing&extend=all&profile=all")
    assert [row["handle"] for row in rows.json] == [site.handles["shown"][kind]]


def test_other_ways_to_a_record(site):
    assert site(f"/places/{site.handles['shown']['around']}").status_code == 200
    assert site(f"/places/{site.handles['linked']}").status_code == 200
    for path in (
        f"/places/{site.handles['hidden']['around']}",
        f"/places/{site.handles['orphan']}",
        f"/notes/{site.handles['private_part']}",
        f"/notes/{site.handles['private_name']}",
    ):
        assert site(path).status_code == 404, path
    # reading the people first must not open their private parts
    with site.app.app_context():
        from gramps_webapi.api.access import AccessPolicy
        from gramps_webapi.api.util import close_db, get_db_outside_request

        db = get_db_outside_request(
            WebDbManager(name=TREE).dirname,
            AccessPolicy(view_private=False, referenced_only=True),
            True,
            "synthetic",
        )
        list(db.iter_people())
        db.get_raw_person_data(site.handles["named"])
        assert not db.has_note_handle(site.handles["private_name"])
        assert not db.has_note_handle(site.handles["private_part"])
        for kind, table in (("Place", "place"), ("Tag", "tag"), ("Media", "media")):
            found = getattr(db, f"get_{table}_handles")()
            assert site.handles["shown"][kind] in found
            assert site.handles["hidden"][kind] not in found
        assert db.get_number_of_tags() == len(db.get_tag_handles())
        close_db(db)


def test_search_finds_only_visible_people(site):
    found = site("/search/?query=Shownname")
    assert [hit["handle"] for hit in found.json] == [site.handles["public"]]
    assert found.headers["X-Total-Count"] == "1"
    for query in ("Hiddenname", "Hidden", "Shown", site.handles["ids"]["private"]):
        answer = site(f"/search/?query={query}")
        assert (answer.json, answer.headers["X-Total-Count"]) == ([], "0"), query
    for kind in ("place", "source", "place,tag"):
        answer = site(f"/search/?query=*&type={kind}")
        assert (answer.json, answer.headers["X-Total-Count"]) == ([], "0")
    everyone = site("/search/?query=*&pagesize=1000&type=person,place")
    assert {hit["object_type"] for hit in everyone.json} == {"person"}
    total = int(everyone.headers["X-Total-Count"])
    last = site(f"/search/?query=*&pagesize=10&page={(total + 9) // 10}")
    assert len(last.json) == (total - 1) % 10 + 1
    assert last.json[-1]["rank"] == total - 1
    members = site("/search/?query=Hidden&pagesize=100", ROLE_MEMBER)
    assert len({hit["object_type"] for hit in members.json}) > 5


def test_suggestions_name_only_visible_people(site):
    """A misspelled name does not reveal who is hidden."""

    def names(query, role=ROLE_GUEST):
        answer = site(f"/search/suggestions/?query={query}", role=role)
        assert answer.status_code == 200
        return [entry["name"] for entry in answer.json]

    assert any("Shownname" in name for name in names("Shwnname"))
    assert not names("Hidenname") and not names("Hidenother")
    assert any("Hiddenname" in name for name in names("Hidenname", ROLE_MEMBER))


def test_stale_index_reveals_no_count(site):
    """The index still holds a person who has just become private."""
    from gramps_webapi.api.access.db import RestrictedDb

    with patch.object(RestrictedDb, "_RestrictedDb__visible_alone", return_value=False):
        answer = site("/search/?query=Shownname")
    assert (answer.json, answer.headers["X-Total-Count"]) == ([], "0")


def test_metadata_holds_only_what_the_app_needs(site):
    answer = site("/metadata/").json
    assert set(answer) == {
        "gramps",
        "gramps_webapi",
        "locale",
        "server",
        "database",
        "default_person",
        "object_counts",
    }
    assert set(answer["object_counts"]) == {"people"}
    assert set(answer["database"]) == {"id", "name"}
    assert "researcher" in site("/metadata/", ROLE_MEMBER).json


def test_charts_and_relations_work(site):
    person = site.handles["ids"]["public"]
    for name, values in (
        ("IsLessThanNthGenerationAncestorOf", [person, 3]),
        ("IsLessThanNthGenerationDescendantOf", [person, 3]),
        ("DegreesOfSeparation", [person, 2]),
        ("ConnectionPathBetween", [person, person, "1"]),
    ):
        rules = json.dumps({"rules": [{"name": name, "values": values}]})
        answer = site(f"/people/?rules={rules}&extend=all&profile=all")
        # the example tree has no addons, so it knows only Gramps' own rules
        assert answer.status_code == (404 if name == "DegreesOfSeparation" else 200)
        assert "Hidden" not in answer.text
    public, private = site.handles["public"], site.handles["private"]
    assert site(f"/relations/{public}/{public}").status_code == 200
    hidden = site(f"/relations/{public}/{private}")
    missing = site(f"/relations/{public}/missing")
    assert hidden.status_code == missing.status_code == 404
    assert hidden.text.replace(private, "missing") == missing.text
