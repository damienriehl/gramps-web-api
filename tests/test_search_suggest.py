#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2026      David Straub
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

"""Tests for the names suggested when a search finds nobody."""

import time
from types import SimpleNamespace

import pytest

from gramps_webapi.api.search.suggest import edit_distance, suggest_names


def _name(first, last, private=False):
    return {
        "first_name": first,
        "call": "",
        "nick": "",
        "private": private,
        "surname_list": [{"prefix": "", "surname": last}],
    }


def _db(*people):
    rows = [
        (str(i), {"primary_name": names[0], "alternate_names": list(names[1:])})
        for i, names in enumerate(people)
    ]
    return SimpleNamespace(_iter_raw_person_data=lambda: iter(rows))


TREE = _db(
    [_name("Marguerite", "Finchley"), _name("Marguerite", "Oakhurst")],
    [_name("Zoë", "Müller")],
    [_name("Otto", "Finchley")],
    [_name("Otto", "Finchley")],
    [_name("Al", "Birch")],
)


@pytest.mark.parametrize(
    "a, b, distance",
    [
        ("finch", "finch", 0),
        ("finch", "fnich", 1),
        ("finch", "finsh", 1),
        ("finch", "fich", 1),
        ("finch", "oak", 3),
    ],
)
def test_edit_distance(a, b, distance):
    assert edit_distance(a, b, 2) == distance


@pytest.mark.parametrize(
    "query, names",
    [
        ("Margerite Finchly", ["Marguerite Finchley"]),
        # the name a woman took when she married
        ("margurite oakhurts", ["Marguerite Oakhurst"]),
        ("Marguerite Xavier Finchly", ["Marguerite Finchley"]),
        ("Fincley", ["Marguerite Finchley", "Otto Finchley"]),
        ("zoe muler*", ["Zoë Müller"]),
        ("Otto Birch", []),
        ("Wxyzq", []),
        ("Ab", []),
        ("...", []),
    ],
)
def test_suggest_names(query, names):
    assert suggest_names(TREE, query) == names


def test_suggest_names_is_quick_and_short():
    given = ["Ada", "Bertil", "Clarabelle", "Desmond", "Euphemia", "Frederick"]
    people = [
        [_name(f"{given[i % 6]} {chr(97 + i % 26) * 3}", f"Surname{i % 900}")]
        for i in range(2600)
    ]
    started = time.perf_counter()
    names = suggest_names(_db(*people), "Fredrick Sirname11")
    assert time.perf_counter() - started < 1
    assert names[0].endswith("Surname11") and len(names) <= 5
