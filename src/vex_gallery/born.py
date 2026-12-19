"""A cat's born date, as much of it as is known, and the age it gives."""

from __future__ import annotations

import re
from calendar import monthrange
from datetime import date

PATTERN = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")


def check(born: str, today: date) -> str:
    """`born` if it is a real YYYY, YYYY-MM or YYYY-MM-DD that isn't in the future; ValueError otherwise."""
    match = PATTERN.match(born)
    if not match:
        raise ValueError("born must be YYYY, YYYY-MM or YYYY-MM-DD")
    year, month, day = (int(p) if p else 1 for p in match.groups())
    try:
        first = date(year, month, day)
    except ValueError:
        raise ValueError("born is not a real date") from None
    if first > today:
        raise ValueError("born is in the future")
    return born


def _count(n: int, unit: str) -> str:
    return f"{n} {unit}{'' if n == 1 else 's'}"


def age(born: str, today: date) -> str:
    """ "3 years, 2 months", "5 months", "12 days"; "about 3 years" from a year alone."""
    parts = [int(p) for p in born.split("-")]
    if len(parts) == 1:
        years = today.year - parts[0]
        return f"about {_count(years, 'year')}" if years else "under a year"
    months = (today.year - parts[0]) * 12 + today.month - parts[1]
    if len(parts) == 3:
        # Born on the 31st, a shorter month's last day completes the month.
        if today.day < min(parts[2], monthrange(today.year, today.month)[1]):
            months -= 1
        if months == 0:
            return _count((today - date(*parts)).days, "day")
    elif months == 0:
        return "under a month"
    years, months = divmod(months, 12)
    return ", ".join(_count(n, unit) for n, unit in ((years, "year"), (months, "month")) if n)
