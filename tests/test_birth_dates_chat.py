"""The assistant, if a site has one, gets no more than the person who asks it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from gramps.gen.lib import Date

from gramps_webapi.api.birth_date_access import user_policy
from gramps_webapi.api.llm import tools
from gramps_webapi.api.llm.deps import AgentDeps

from .birth_date_tree import MONTH, YEAR, open_site

DAY = 23
FORMS = (f"{YEAR}-{MONTH:02d}-{DAY}", f"{DAY} days", f"{DAY}th", f"{DAY} May")


@pytest.fixture(scope="module", name="site")
def fixture_site(tmp_path_factory):
    return open_site("birthdays_chat", DAY, tmp_path_factory.mktemp("chat"))


def answers(site, user):
    """What the tools hand to the model for this user."""
    with site.app.test_request_context():
        policy = user_policy(site.tree_id, site.user_ids[user], True)
        context = SimpleNamespace(
            deps=AgentDeps(
                tree=site.tree_id,
                policy=policy,
                max_context_length=50000,
                user_id=site.user_ids[user],
            )
        )
        return [
            tools.get_person(context, "I9002"),
            tools.get_event(context, "E9000"),
            tools.get_event(context, "E9001"),
            tools.get_family(context, "F9000"),
            tools.search_genealogy_database(context, query="Canarybird"),
            tools.filter_events(
                context, query=f"date.sortval == {Date(YEAR, MONTH, DAY).sortval}"
            ),
        ]


def test_the_assistant_knows_only_the_month(site):
    for user in ("member", "claims", "contributor"):
        for text in answers(site, user):
            assert not any(form in text for form in FORMS), (user, text)
        assert "/event/" not in answers(site, user)[-1]
    owner = answers(site, "owner")
    assert "/event/E9000" in owner[-1]
    assert all(FORMS[0] in text for text in owner)
    # one's own birth, which the task finds without the request
    own = answers(site, "self")
    assert FORMS[0] in own[1] and FORMS[0] not in own[2]
