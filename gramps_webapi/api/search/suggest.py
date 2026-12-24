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

"""Name suggestions for a search that finds nobody.

The names are read from the database the user sees, not from the search index,
so a suggestion never names a person or a private name hidden from them.
"""

from __future__ import annotations

from typing import Any, Iterator

from gramps.gen.db.base import DbReadBase
from unidecode import unidecode

from .text import tokenize

# Longer queries are not names; this also bounds the work of a request.
MAX_TOKENS = 5
MAX_TOKEN_LENGTH = 30


def allowed_distance(token: str) -> int:
    """Return how many typing mistakes a word of this length may have."""
    if len(token) < 3:
        return 0
    return 1 if len(token) < 6 else 2


def edit_distance(a: str, b: str, limit: int) -> int:
    """Count the letters added, dropped, replaced or swapped between two words.

    Anything over `limit` is returned as `limit + 1`, which ends early.
    """
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    before: list[int] = []
    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, 1):
        current = [i]
        for j, char_b in enumerate(b, 1):
            cost = min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + (char_a != char_b),
            )
            if i > 1 and j > 1 and char_a == b[j - 2] and a[i - 2] == char_b:
                cost = min(cost, before[j - 2] + 1)
            current.append(cost)
        if min(current) > limit:
            return limit + 1
        before, previous = previous, current
    return min(previous[-1], limit + 1)


def _names(person: dict[str, Any]) -> Iterator[tuple[str, frozenset[str]]]:
    """Yield each name of a person as shown, with its words."""
    for name in [person["primary_name"], *person["alternate_names"]]:
        surnames = " ".join(
            " ".join(filter(None, (part.get("prefix"), part.get("surname"))))
            for part in name.get("surname_list") or []
        )
        shown = " ".join(f"{name.get('first_name') or ''} {surnames}".split())
        if not shown:
            continue
        words = f"{shown} {name.get('call') or ''} {name.get('nick') or ''}"
        yield shown, frozenset(tokenize(unidecode(words)))


def _close_words(token: str, words: set[str]) -> dict[str, float]:
    """Return the words that may be meant, with how far off each is."""
    limit = allowed_distance(token)
    found: dict[str, float] = {}
    for word in words:
        if word == token:
            found[word] = 0
        elif len(token) > 2 and word.startswith(token):
            found[word] = 0.5
        elif limit:
            distance = edit_distance(token, word, limit)
            if distance <= limit:
                # people rarely get the first letter wrong
                found[word] = distance + (0.5 if token[0] != word[0] else 0)
    return found


def suggest_names(db_handle: DbReadBase, query: str, limit: int = 5) -> list[str]:
    """Return the visible names closest to a query, the closest first."""
    tokens = [
        token[:MAX_TOKEN_LENGTH] for token in tokenize(unidecode(query))[:MAX_TOKENS]
    ]
    if not tokens or max(map(len, tokens)) < 3:
        return []
    names = _visible_names(db_handle)
    # without a full match, a middle name may be the one that is off
    return _closest(tokens, names, limit) or (
        _closest([tokens[0], tokens[-1]], names, limit) if len(tokens) > 2 else []
    )


def _visible_names(db_handle: DbReadBase) -> dict[str, frozenset[str]]:
    """Return the names in the tree as shown, each with its words."""
    names: dict[str, frozenset[str]] = {}
    for _, person in db_handle._iter_raw_person_data():
        for shown, words in _names(person):
            names[shown] = names.get(shown, frozenset()) | words
    return names


def _closest(
    tokens: list[str], names: dict[str, frozenset[str]], limit: int
) -> list[str]:
    """Return the names that have a word close to each token."""
    vocabulary: set[str] = set().union(*names.values())
    close = [_close_words(token, vocabulary) for token in tokens]
    if not all(close):
        return []
    ranked = []
    for shown, words in names.items():
        score = 0.0
        for matches in close:
            best = min((matches[word] for word in words if word in matches), default=-1)
            if best < 0:
                break
            score += best
        else:
            ranked.append((score, shown))
    return [shown for _, shown in sorted(ranked)[:limit]]
