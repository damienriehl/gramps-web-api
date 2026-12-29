"""No route tells a relative the day on which a living person was born.

Three nets, each of which finds what the others miss:

- the canary asks every route and looks for the day in all its written forms,
- the twin trees differ in that day only, and have to give the same answers,
- the route list fails for a route that is in neither the crawl nor the exceptions.
"""

from __future__ import annotations

import datetime
import json
import re
from urllib.parse import quote

import pytest
from gramps.gen.lib import Date

from gramps_webapi.api.cache import request_cache

from .birth_date_tree import MONTH, YEAR, open_site
from .test_endpoints.test_member_limits import companion  # noqa: F401

DAY, OTHER_DAY = 23, 11
PLURALS = (
    "people families events places citations sources repositories media notes tags"
).split()
RULES = [
    ("events", {"rules": [{"name": "HasDayOfWeek", "values": ["{weekday}"]}]}),
    (
        "events",
        {"rules": [{"name": "HasEvent", "values": ["Birth", "{date}", "", "", ""]}]},
    ),
    (
        "people",
        {"rules": [{"name": "HasBirth", "values": ["{date}", "", ""]}]},
    ),
    (
        "people",
        {
            "rules": [
                {"name": "MatchesQuery", "values": ["birth.date.sortval > {sortval}"]}
            ]
        },
    ),
]
# routes that a relative can't use, or that hold nothing of the tree's records
EXCEPTIONS = {
    r"/(<path:path>)?|/ready|/static/.*|/api/(openapi.json|swagger-ui)": "static",
    r"/api/(oidc|token|register|config|trees|translations|holidays)/.*": "no records",
    r"/api/users/.*": "accounts only",
    r"/api/backups/.*|/api/transactions/.*": "editors or owners only, see below",
    r"/api/.*/merge/.*|/api/objects/.*|/api/importers/.*": "writes, editors only",
    r"/api/exporters/<string:extension>/file.*": "export right only, see below",
    r"/api/reports/<string:report_id>/file.*": "export right only, see below",
    r"/api/media/archive/.*|/api/media/<.*": "files, not covered",
    r"/api/tasks/<string:task_id>": "bound to whoever started the task",
    r"/api/chat/": "tested in test_birth_dates_chat",
    r"/api/parsers/.*|/api/guest-reading/|/api/search/index/": "no records",
    r"/api/filters/<string:namespace>/<string:name>": "names of filters",
    r"/api/name-groups/<string:surname>.*|/api/types/.*datatype.*": "no records",
    r"/api/bookmarks/<string:namespace>/<string:handle>": "writes",
    r"/api/metadata/researcher/|/api/metadata/server/": "no records",
}


def sort_value(year, month, day):
    """Gramps' day number of a date."""
    return Date(year, month, day).sortval


def written_forms(day, month=MONTH, year=YEAR):
    """Every way in which an answer could spell the date."""
    date = datetime.date(year, month, day)
    iso = date.isocalendar()
    name = date.strftime("%B")
    return {
        "ISO": rf"{year}-0?{month}-{day}(?!\d)",
        "compact": rf"{year}{month:02d}{day}(?!\d)",
        "yearly": rf"DTSTART;VALUE=DATE:\d{{4}}{month:02d}{day}",
        "words": rf"(?i)(?<!\d){day}\.? {name[:3]}",
        "American": rf"(?i){name[:3]}[a-z]* {day}(?!\d)",
        "ordinal": rf"(?i)the {day}th",
        "numbers": rf"(?<!\d)(?:{day}[./]0?{month}|0?{month}[./]{day})[./]{year}",
        "dateval": rf"\[{day},{month},{year},",
        "week": rf"{iso.year}-?W{iso.week:02d}",
        "sortval": rf"(?<!\d){sort_value(year, month, day)}(?!\d)",
        "age": rf"months?, ?{day} days",
    }


FORMS = {
    f"{year}: {name}": re.compile(pattern)
    for year in (YEAR, YEAR + 1, YEAR - 27, YEAR - 28)
    for name, pattern in written_forms(DAY, year=year).items()
}


def found(body: str) -> set[str]:
    """The forms of the canary day in an answer."""
    text = re.sub(r"([\[,:])\s+", r"\1", body)
    return {name for name, pattern in FORMS.items() if pattern.search(text)}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    return open_site("birthdays_one", DAY, tmp_path_factory.mktemp("one"))


@pytest.fixture(scope="module")
def twin(tmp_path_factory):
    return open_site("birthdays_two", OTHER_DAY, tmp_path_factory.mktemp("two"))


@pytest.fixture(autouse=True)
def fresh_lists(request):
    """Let no list get older than five minutes on a slow machine. That hides more days."""
    for name in {"site", "twin"} & set(request.fixturenames):
        request.getfixturevalue(name).list_readers()


def record_urls(tree):
    """GET URLs for single records, with every parameter that adds data."""
    full = "?extend=all&profile=all&backlinks=true"
    for handle in tree.people:
        yield f"/api/people/{handle}{full}"
        yield f"/api/people/{handle}?profile=self,events,age,span,families&precision=3"
        yield f"/api/people/{handle}?keys=primary_name,event_ref_list"
        yield (
            f"/api/people/{handle}/timeline?ratings=true&precision=3&ancestors=2"
            "&offspring=2&discard_empty=false&omit_anchor=false"
        )
        yield f"/api/people/{handle}/dna/matches"
        yield f"/api/people/{handle}/ydna"
        yield f"/api/living/{handle}"
        yield f"/api/living/{handle}/dates"
        for age in (30, 39, 40, 41, 110):
            yield f"/api/living/{handle}/dates?max_age_probably_alive={age}"
            yield f"/api/living/{handle}?max_age_probably_alive={age}"
        yield f"/api/relations/{handle}/p-child"
        yield f"/api/relations/{handle}/p-child/all"
        yield f"/api/relations/{handle}/p-child/paths"
    for handle in tree.families:
        yield f"/api/families/{handle}{full}"
        yield f"/api/families/{handle}/timeline?ratings=true"
    for handle in tree.events:
        yield f"/api/events/{handle}{full}"
        yield f"/api/events/{handle}?profile=all,ratings&locale=de"
        for other in ("e-wedding", "e-mother", "e-dead"):
            yield f"/api/events/{handle}/span/{other}?precision=3&as_age=false"
    for plural, handles in tree.others.items():
        for handle in handles:
            yield f"/api/{plural}/{handle}"
            if plural != "tags":
                yield f"/api/{plural}/{handle}?extend=all&backlinks=true"
                yield f"/api/{plural}/{handle}?extend=all&profile=all,references&backlinks=true"


def list_urls(day):
    """GET URLs for lists, filters, sorting and what is made of them.

    `day` is used in questions such as "who was born on this day".
    """
    full = "?extend=all&profile=all&backlinks=true"
    for plural in PLURALS:
        yield f"/api/{plural}/"
        yield f"/api/{plural}/{full}"
        yield f"/api/{plural}/?page=1&pagesize=7"
    yield "/api/people/?gramps_id=I9002&profile=all"
    yield "/api/events/?gramps_id=E9000&profile=all"
    today = datetime.datetime.now(datetime.timezone.utc).date()
    yield f"/api/anniversaries/home/?date={today}&locale=en&birthdays=all"
    yield "/api/events/?handles=e-child,e-twins,e-words"
    for order in ("birth", "-birth", "death", "name", "change"):
        yield f"/api/people/?sort={order}&keys=handle"
    for order in ("date", "-date", "type", "place", "gramps_id"):
        yield f"/api/events/?sort={order}&keys=handle"
        yield f"/api/events/?sort={order}&page=2&pagesize=5&keys=handle"
    for dates in (
        f"*/{MONTH}/{day}",
        f"{YEAR}/{MONTH}/{day}",
        f"{YEAR}/{MONTH}/*",
        f"*/{MONTH}/*",
        f"-{YEAR}/{MONTH}/{day}",
        f"{YEAR}/{MONTH}/{day}-",
        f"{YEAR}/{MONTH}/{day}-{YEAR}/{MONTH}/{day}",
        f"{YEAR}/{MONTH}/1-{YEAR}/{MONTH}/{day}",
    ):
        yield f"/api/events/?dates={dates}&keys=handle"
    date = datetime.date(YEAR, MONTH, day)
    for plural, rule in RULES:
        text = json.dumps(rule)
        for name, value in {
            "weekday": str(date.isoweekday() % 7),
            "date": f"{day} May {YEAR}",
            "sortval": str(sort_value(YEAR, MONTH, day) - 1),
        }.items():
            text = text.replace("{" + name + "}", value)
        yield f"/api/{plural}/?rules={quote(text)}&keys=handle"
    for query in ("Canarybird", "Carla", "Inventown", str(YEAR), "Birth", str(day)):
        yield f"/api/search/?query={quote(query)}&profile=all&locale=en"
        yield f"/api/search/suggestions/?query={quote(query)}"
    yield "/api/facts/?rank=5"
    yield "/api/facts/?living=IncludeAll&rank=9"
    yield "/api/facts/?living=ExcludeAll&rank=9"
    for kind in ("people", "families"):
        yield f"/api/timelines/{kind}/?ratings=true"
        yield f"/api/timelines/{kind}/?dates={YEAR}/{MONTH}/{day}-{YEAR}/{MONTH}/{day}"
        yield f"/api/timelines/{kind}/?dates={YEAR}/{MONTH}/{day}-"
        yield f"/api/timelines/{kind}/?dates=-{YEAR}/{MONTH}/{day}"
    for url in (
        "bookmarks/",
        "bookmarks/people",
        "metadata/?surnames=true",
        "types/",
        "types/custom/",
        "types/default/",
        "name-groups/",
        "name-formats/",
        "date-formats/",
        "news/",
        "places/coordinates/",
        "filters/",
        "filters/people",
        "tasks/",
        "exporters/",
        "exporters/gramps",
        "reports/",
        "reports/ancestor_report",
    ):
        yield f"/api/{url}"


def crawl(site, user, day, urls=None):
    """Return {url: (status, body, headers that tell something)}."""
    answers = {}
    urls = urls or [*record_urls(site.tree), *list_urls(day)]
    for url in urls:
        answer = site.get(user, url)
        answers[url] = (
            answer.status_code,
            answer.get_data(as_text=True),
            answer.headers.get("X-Total-Count"),
        )
    token = site.post(user, "/api/users/-/access-tokens/anniversaries_ics/")
    if user != "guest":
        for extra in ("", "&event_types=all&living_only=false"):
            answer = site.client.get(
                f"/api/anniversaries.ics?token={token.get_json()['token']}{extra}"
            )
            answers[f"/api/anniversaries.ics{extra}"] = (
                answer.status_code,
                answer.get_data(as_text=True),
                None,
            )
    after = {"where_expr": f"{{}} > {sort_value(YEAR, MONTH, day) - 1}"}
    for plural, select, path in (
        ("events", ["handle", "date"], "date.sortval"),
        ("people", ["handle", "birth.date", "primary_name.date"], "birth.date.sortval"),
        ("families", ["handle", "mother.birth.date"], "mother.birth.date.sortval"),
        *((plural, ["handle"], None) for plural in PLURALS),
    ):
        query = {"select": select, "limit": 100}
        if path:
            query["where_expr"] = after["where_expr"].format(path)
            query["order_by"] = [path]
        answer = site.post(user, f"/api/{plural}/query/", json=query)
        answers[f"POST /api/{plural}/query/ {path}"] = (
            answer.status_code,
            answer.get_data(as_text=True),
            answer.headers.get("X-Total-Count"),
        )
    return answers


def test_no_crash(site):
    """No route fails because the reader's database lacks something."""
    for user in ("member", "contributor", "self", "guest"):
        failed = {
            url: answer[:2]
            for url, answer in crawl(site, user, DAY).items()
            if answer[0] >= 500
        }
        assert not failed


def test_the_crawl_asks_real_questions(site):
    """A refused question proves nothing."""
    for user in ("member", "owner"):
        refused = {
            url: answer[:2]
            for url, answer in crawl(site, user, DAY).items()
            if answer[0] != 200
        }
        assert not refused


def test_day_canary(site):
    """Each form of the day appears for the owner, and never for a relative."""
    owner = crawl(site, "owner", DAY)
    seen = {url: forms for url, answer in owner.items() if (forms := found(answer[1]))}
    all_forms = set().union(*seen.values())
    # otherwise the net has a hole
    for form in ("ISO", "words", "dateval", "sortval", "ordinal", "yearly", "age"):
        assert any(name.endswith(form) for name in all_forms), form
    assert len(seen) > 100
    for user in ("member", "contributor", "claims", "guest"):
        leaks = {
            url: forms
            for url, answer in crawl(site, user, DAY).items()
            if (forms := found(answer[1]))
        }
        assert not leaks, user


def normalized(site, answers):
    """Take out what differs between two trees anyway."""
    result = {}
    for url, (status, body, count) in answers.items():
        body = body.replace(site.tree_id, "TREE")
        for user_id in site.user_ids.values():
            body = body.replace(user_id, "USER")
        body = re.sub(r"birthdays_(one|two)", "NAME", body)
        body = re.sub(r"\b[0-9a-f]{32}\b|\b1[78]\d{8}(\.\d+)?\b", "ID", body)
        result[url] = (status, body, count)
    return result


@pytest.mark.parametrize("user", ["member", "contributor", "claims", "guest"])
def test_twin_trees(site, twin, user):
    """Two trees that differ in the day only give the same answers.

    Both trees get the questions about both days, so a right guess and a wrong one
    have to look alike.
    """
    for asked in (DAY, OTHER_DAY):
        urls = [
            url
            for url in (*record_urls(site.tree), *list_urls(asked))
            if "/api/news/" not in url and "/api/tasks/" not in url
        ]
        first = normalized(site, crawl(site, user, asked, urls))
        second = normalized(twin, crawl(twin, user, asked, urls))
        different = [url for url in first if first[url] != second[url]]
        assert not different


def test_twin_trees_would_notice(site, twin):
    """The comparison finds a difference if there is one."""
    first = normalized(site, crawl(site, "owner", DAY))
    second = normalized(twin, crawl(twin, "owner", DAY))
    different = {url for url in first if first[url] != second[url]}
    assert len(different) > 100
    for url in (
        f"/api/events/?dates=*/{MONTH}/{DAY}&keys=handle",
        "/api/people/?sort=birth&keys=handle",
        "/api/events/?sort=-date&keys=handle",
        "/api/facts/?rank=5",
        "/api/anniversaries.ics",
        "POST /api/people/query/ birth.date.sortval",
        "POST /api/families/query/ mother.birth.date.sortval",
    ):
        assert url in different, url


def test_etags_do_not_tell_the_day(site, twin):
    """A plain ETag is a hash of the record, so it has to be one of the short record."""
    for handle in site.tree.events:
        tags = [
            {
                s.get(user, f"/api/events/{handle}").headers.get("ETag")
                for s in (site, twin)
            }
            for user in ("member", "guest")
        ]
        assert all(len(tag) == 1 for tag in tags), handle


class TestCompanion:
    @pytest.fixture(scope="class")
    @classmethod
    def site(cls, tmp_path_factory):
        return open_site(
            "birthdays_companion",
            DAY,
            tmp_path_factory.mktemp("companion"),
            MEMBER_LIMIT_MODE="extreme",
        )

    @pytest.mark.parametrize(
        "user,url,status",
        [
            ("member", "/api/people/p-child", 200),
            ("member", "/api/events/e-child", 200),
            ("member", "/api/events/?handles=e-child,e-twins", 200),
            ("member", "/api/events/e-child?backlinks=true", 200),
            ("member", "/api/people/p-child?profile=all", 200),
            ("member", "/api/search/?query=Carla&profile=all", 200),
            ("guest", "/api/events/e-orphan", 404),
        ],
    )
    def test_companion_same_answers(self, site, companion, user, url, status):
        storage = site.app.extensions["member_reading_storage"]
        chart = f"member-reading:{site.user_ids[user]}:chart:day"
        before = storage.get(chart)
        first = site.get(user, url, headers=companion)
        charged = storage.get(chart)
        # Give the plain read its own response while preserving cache-based ETags.
        with site.app.app_context():
            request_cache.clear()
        second = site.get(user, url)

        assert first.status_code == second.status_code == status
        assert first.data == second.data
        assert first.headers.get("ETag") == second.headers.get("ETag")
        if status == 200:
            assert first.headers["ETag"]
            assert charged > before
            assert storage.get(chart) == charged
            body = first.get_data(as_text=True)
            assert not found(body)
            assert f'"dateval":[0,{MONTH},{YEAR},false]' in re.sub(r"\s+", "", body)
        else:
            assert site.get("owner", url).status_code == 200


def test_every_route_is_known(site):
    """A new route has to be crawled, or to be named with a reason."""
    crawled = {url.split("?")[0] for url in crawl(site, "member", DAY)}
    crawled = {url.removeprefix("POST ").split(" ")[0] for url in crawled}
    unknown = []
    adapter = site.app.url_map.bind("localhost")
    reached = set()
    for url in crawled:
        for method in ("GET", "POST"):
            try:
                rule, _ = adapter.match(url, method=method, return_rule=True)
                reached.add(rule.rule)
            except Exception:  # pylint: disable=broad-except
                continue
    for rule in site.app.url_map.iter_rules():
        if rule.rule in reached:
            continue
        if not any(re.fullmatch(pattern, rule.rule) for pattern in EXCEPTIONS):
            unknown.append(rule.rule)
    assert not unknown


@pytest.mark.parametrize("user", ["member", "contributor", "self"])
def test_closed_routes_stay_closed(site, user):
    """What the exceptions above call closed is closed to a relative."""
    for url in (
        "/api/transactions/history/",
        "/api/transactions/history/1?old=true&new=true",
        "/api/transactions/history/objects/Event/e-child?old=true&new=true",
        "/api/transactions/history/users/",
        "/api/exporters/gramps/file",
        "/api/exporters/csv/file",
        "/api/reports/ancestor_report/file",
        "/api/backups/",
        "/api/media/archive/x.zip",
    ):
        assert site.get(user, url).status_code in (401, 403, 404, 405), url
    for url, body in (
        ("/api/trees/-/verify", {}),
        ("/api/exporters/gramps/file", {}),
        ("/api/reports/ancestor_report/file", {}),
        ("/api/media/archive/", {}),
        ("/api/transactions/", [{}]),
        ("/api/transactions/history/1/undo", {}),
    ):
        assert site.post(user, url, json=body).status_code in (403, 404, 405), url
    assert site.post("editor", "/api/trees/-/verify").status_code == 201
