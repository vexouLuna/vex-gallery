"""The album's sorts. Each gives every photo a key, smallest first; a page's cursor is the key it ended on.

shortcut: the app loads every matching photo's id and day to sort them, fine for tens of thousands of photos; past
that, sort in SQL (the counts live in vex-auth, so that needs a copy of them here).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from vex_gallery.auth import Counts


class Sort(StrEnum):
    newest = "newest"
    oldest = "oldest"
    liked = "liked"
    commented = "commented"
    shuffle = "shuffle"


@dataclass(frozen=True, slots=True)
class Entry:
    id: int
    taken_on: date


NONE = Counts()


def key(sort: Sort, entry: Entry, counts: Mapping[str, Counts], seed: str) -> tuple[int | str, int, int]:
    """Always (one value, a day, an id), so a cursor has one shape. Ties go to the newest photo."""
    day = entry.taken_on.toordinal()
    if sort is Sort.oldest:
        return (0, day, entry.id)
    if sort is Sort.shuffle:
        return (hashlib.sha256(f"{seed}:{entry.id}".encode()).hexdigest(), 0, entry.id)
    count = counts.get(str(entry.id), NONE)
    first = {Sort.liked: -count.likes, Sort.commented: -count.comments}.get(sort, 0)
    return (first, -day, -entry.id)


def is_key(sort: Sort, value: list[Any]) -> bool:
    """Whether a cursor's key has the types `key` makes, so comparing them can't fail."""
    first = str if sort is Sort.shuffle else int
    return len(value) == 3 and type(value[0]) is first and type(value[1]) is int and type(value[2]) is int


def page(
    entries: list[Entry],
    sort: Sort,
    counts: Mapping[str, Counts],
    seed: str,
    after: list[Any] | None,
    limit: int,
) -> tuple[list[int], list[Any] | None]:
    """The ids of one page and, when there are more, the key to go on from."""
    keyed = sorted((key(sort, e, counts, seed), e.id) for e in entries)
    if after:
        keyed = [k for k in keyed if k[0] > tuple(after)]
    shown = keyed[:limit]
    return [i for _, i in shown], list(shown[-1][0]) if len(keyed) > limit else None
