"""Invented histories of one birth, and who may read its day by the owner's rule. The same file is in both repositories.

The companion and the API each go through all of them with their own way to the tree's history. `birth_dates.json`
holds one fingerprint of all answers, so neither side can drift away from the other without a failing test.

The rule here is written down a second time and in another way than in `birth_dates.py`: it follows who wrote each
part of the date, instead of walking back through the history.
"""

import hashlib
import random

ME, OTHER, DESK = "me", "other", "desk"
BIRTH = {"_class": "EventType", "value": 12, "string": ""}
COUNT = 6000


def event(date):
    return {
        "_class": "Event",
        "handle": "e",
        "type": BIRTH,
        "private": True,
        "date": date,
    }


def _day(date):
    if not date:
        return 0
    return int(date["text"].split()[0]) if date["text"] else date["dateval"][0]


def _parts(date):
    return date and (date["text"], date["modifier"], *date["dateval"][:3])


def histories(count=COUNT, seed=20261228):
    """Yield histories with rows (before, after, number, author), oldest first, and what stands there now."""
    rng = random.Random(seed)

    def pick(*values):
        # only `random()` gives the same numbers in every version of Python
        return values[int(rng.random() * len(values))]

    def date():
        kind = rng.random()
        if kind < 0.1:
            return None
        text = f"{pick(4, 5)} May 1990" if kind < 0.17 else ""
        numbers = [0, 0, 0] if text else [pick(0, 4, 4, 5), pick(5, 6), 1990]
        return {
            "modifier": 6 if text else pick(0, 0, 0, 3),
            "text": text,
            "dateval": [*numbers, False],
        }

    for _ in range(count):
        first = now = date() if rng.random() < 0.7 else None
        rows = []
        for number in range(1, 2 + int(rng.random() * 5)):
            new, author = date(), pick(ME, ME, ME, OTHER, DESK)
            if new is not None:
                rows.append((now, new, number, author))
                now = new
        # Sometimes the record is there already, and the history follows a moment later.
        current = date() if rng.random() < 0.05 else now
        subjects = pick(*[["p"]] * 18, ["q"], ["p", "z"])
        yield {"first": first, "rows": rows, "current": current, "subjects": subjects}


def sees(history):
    """Whether everything that is known of the day came from this one author."""
    known, date = False, history["first"]
    for _, new, _, author in history["rows"]:
        if _parts(new) == _parts(date):
            continue
        if author != ME:
            known = False
        elif _day(new) and _day(new) != _day(date):
            # Words over another day name none for sure, unless the author wrote the day before.
            known = known or not _day(date) or not (new["text"] or date["text"])
        elif not _day(new):
            known = False
        date = new
    stands = _parts(date) == _parts(history["current"]) and bool(_day(date))
    return known and stands and history["subjects"] == ["p"]


def name(row):
    """The description in the tree's history. A change that somebody made on a desktop has none."""
    return "" if row[3] == DESK else f"ft-apply-{row[2]}"


def fingerprint(answers):
    return hashlib.sha256("".join("01"[bool(a)] for a in answers).encode()).hexdigest()
