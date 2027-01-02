"""Old values stay with the people who look after the tree."""

import json
import re

import pytest

from gramps_webapi.auth.const import ROLE_GUEST, ROLE_MEMBER, ROLE_OWNER
from tests.test_endpoints.test_guest_routes import _path, build_site

ADDRESS = "17 Old Quarry Lane"
MAIL = "aster.finch@old.example"
PHONE = "+1 555 0100 77"
SECRETS = (ADDRESS, MAIL, PHONE)
HISTORY = "/transactions/history/"


@pytest.fixture(scope="module")
def site():
    yield from build_site("history_privacy")


@pytest.fixture(scope="module")
def changed(site):
    """A person whose address, e-mail and phone an owner has removed."""
    details = {
        "_class": "Person",
        "address_list": [{"_class": "Address", "street": ADDRESS, "phone": PHONE}],
        "urls": [{"_class": "Url", "path": f"mailto:{MAIL}"}],
    }
    added = site("/people/", ROLE_OWNER, "POST", json=details)
    assert added.status_code == 201, added.text
    handle = next(row["handle"] for row in added.json if row["_class"] == "Person")
    record = site(f"/people/{handle}", ROLE_OWNER).json
    saved = site(
        f"/people/{handle}",
        ROLE_OWNER,
        "PUT",
        json={**record, "_class": "Person", "address_list": [], "urls": []},
    )
    assert saved.status_code == 200, saved.text
    newest = site(f"{HISTORY}?old=1&new=1&sort=-id&page=1", ROLE_OWNER)
    # the owner's history does hold them, so the scan below looks for something real
    assert all(secret in newest.text for secret in SECRETS)
    return handle, newest.json[0]["id"], record["gramps_id"]


def test_history_routes_need_an_editor(site, changed):
    """Fails for a new route below the history, too."""
    handle, number, _ = changed
    seen = 0
    for rule in site.app.url_map.iter_rules():
        if "/transactions/" not in rule.rule:
            continue
        path = _path(rule).replace("/history/1", f"/history/{number}")
        path = path.replace("objects/x/x", f"objects/Person/{handle}")
        for method in {"GET", "POST"} & rule.methods:
            for role in (ROLE_GUEST, ROLE_MEMBER):
                answer = site(path, role, method, json={})
                # 405: the route writes only, or reads only
                assert answer.status_code in (403, 405), (role, method, path)
                assert not any(secret in answer.text for secret in SECRETS)
            seen += 1
    assert seen >= 7


def test_no_route_shows_a_member_the_removed_values(site, changed):
    handle, number, gramps_id = changed
    asked = 0
    for rule in site.app.url_map.iter_rules():
        if "GET" not in rule.methods or not rule.rule.startswith("/api"):
            continue
        path = re.sub(r"<int:[^>]+>", str(number), rule.rule)
        if "group" in path:
            continue  # name groups take no query and hold no record
        path = re.sub(r"<[^>]*class[^>]*>", "Person", path)
        path = re.sub(r"<[^>]+>", handle, path).removeprefix("/api")
        queries = ["", "?old=1&new=1", "?query=Quarry"]
        if path == "/people/":
            queries.append(f"?gramps_id={gramps_id}&extend=all&profile=all")
        for query in queries:
            answer = site(path + query, ROLE_MEMBER)
            assert not any(secret in answer.text for secret in SECRETS), path
            asked += answer.status_code == 200
    assert asked > 40


def test_news_name_records_and_say_nothing_else(site, changed):
    handle, _, _ = changed
    assert site("/news/", ROLE_GUEST).status_code == 403
    answer = site("/news/?pagesize=2", ROLE_MEMBER)
    assert answer.status_code == 200
    update, added = answer.json
    assert update.keys() == {
        "timestamp",
        "undo",
        "applied",
        "own",
        "user",
        "changes",
    }
    assert update["changes"] == [
        {"obj_class": "Person", "obj_handle": handle, "trans_type": 1}
    ]
    assert added["changes"][0]["trans_type"] == 0
    assert update["own"] is False and update["applied"] is False
    assert site("/news/?pagesize=1", ROLE_OWNER).json[0]["own"] is True
    assert update["user"].keys() == {"name", "full_name"}
    assert "description" not in json.dumps(answer.json)
    assert site("/news/?pagesize=1000", ROLE_MEMBER).status_code == 200
    assert site("/news/?pagesize=1001", ROLE_MEMBER).status_code == 422


def test_news_etag_changes_after_edit(site, changed):
    handle, _, _ = changed
    path = "/news/?pagesize=1000"
    before = site(path, ROLE_MEMBER)
    assert before.status_code == 200
    conditional = {"HTTP_IF_NONE_MATCH": before.headers["ETag"]}
    unchanged = site(path, ROLE_MEMBER, environ_overrides=conditional)
    assert unchanged.status_code == 304
    assert unchanged.headers["X-Total-Count"] == before.headers["X-Total-Count"]

    person = site(f"/people/{handle}", ROLE_OWNER).json
    saved = site(
        f"/people/{handle}",
        ROLE_OWNER,
        "PUT",
        json={**person, "_class": "Person", "private": True},
    )
    assert saved.status_code == 200
    after = site(path, ROLE_MEMBER, environ_overrides=conditional)
    assert after.status_code == 200
    assert after.headers["ETag"] != before.headers["ETag"]
    assert int(after.headers["X-Total-Count"]) == len(before.json) + 1
    assert site(path, ROLE_GUEST).status_code == 403
