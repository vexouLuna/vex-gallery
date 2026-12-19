from __future__ import annotations

from datetime import date

import pytest

from tests.conftest import Gallery, code
from vex_gallery.born import age

TODAY = date(2026, 12, 19)


@pytest.mark.parametrize(
    ("born", "today", "expected"),
    [
        ("2023-10-19", TODAY, "3 years, 2 months"),
        ("2023-10-20", TODAY, "3 years, 1 month"),
        ("2023-12-19", TODAY, "3 years"),
        ("2023-12-20", TODAY, "2 years, 11 months"),
        ("2026-11-19", TODAY, "1 month"),
        ("2026-11-20", TODAY, "29 days"),
        ("2026-12-18", TODAY, "1 day"),
        ("2026-12-19", TODAY, "0 days"),
        ("2024-01-31", date(2024, 2, 29), "1 month"),
        ("2024-02-29", date(2025, 2, 28), "1 year"),
        ("2023-10", TODAY, "3 years, 2 months"),
        ("2026-12", TODAY, "under a month"),
        ("2023", TODAY, "about 3 years"),
        ("2025", TODAY, "about 1 year"),
        ("2026", TODAY, "under a year"),
    ],
)
def test_age(born: str, today: date, expected: str) -> None:
    assert age(born, today) == expected


async def test_a_cats_page(g: Gallery) -> None:
    await g.cat("Señor Bigodes", born="2023-10", description="Loud.")
    got = (await g.http.get("/api/v2/cats/senor-bigodes")).json()
    assert (got["age"], got["portrait"], got["photos"]) == ("3 years, 2 months", None, 0)
    old = await g.add(cats=[got["id"]], taken_on="2024-01-01")
    new = await g.add(cats=[got["id"]], taken_on="2025-01-01")
    stranger = await g.add()

    async def portrait() -> str:
        return str((await g.http.get("/api/v2/cats/senor-bigodes")).json()["portrait"]["url"])

    async def url(photo: int) -> str:
        return str((await g.http.get(f"/api/v2/photos/{photo}")).json()["url"])

    path = "/api/v2/cats/senor-bigodes"
    assert await portrait() == await url(new)
    assert (await g.http.patch(path, headers=g.owner, json={"portrait_id": old})).json()["photos"] == 2
    assert await portrait() == await url(old)
    assert code(await g.http.patch(path, headers=g.owner, json={"portrait_id": stranger})) == (422, "invalid")
    # No longer in that photo: no longer its portrait.
    await g.http.patch(f"/api/v2/photos/{old}", headers=g.owner, json={"cats": []})
    assert await portrait() == await url(new)


async def test_editing_cats(g: Gallery) -> None:
    mochi = await g.cat("Mochi", born="2020")
    await g.cat("Bean")
    photo = await g.add(cats=[mochi])
    assert [c["name"] for c in (await g.http.get("/api/v2/cats")).json()["items"]] == ["Bean", "Mochi"]
    assert code(await g.http.post("/api/v2/cats", headers=g.owner, json={"name": "mochi"})) == (409, "slug_taken")
    path = "/api/v2/cats/mochi"
    assert code(await g.http.patch(path, headers=g.owner, json={"slug": "bean"})) == (409, "slug_taken")
    renamed = (await g.http.patch(path, headers=g.owner, json={"name": "Mochi II", "born": None})).json()
    assert (renamed["slug"], renamed["name"], renamed["age"]) == ("mochi", "Mochi II", None)
    assert (await g.http.patch(path, headers=g.owner, json={"slug": "mo"})).json()["slug"] == "mo"
    assert (await g.http.delete("/api/v2/cats/mo", headers=g.owner)).status_code == 204
    assert code(await g.http.delete("/api/v2/cats/mo", headers=g.owner)) == (404, "not_found")
    assert (await g.http.get(f"/api/v2/photos/{photo}")).json()["cats"] == []


@pytest.mark.parametrize(
    "bad",
    [
        {"name": ""},
        {"name": "  \n "},
        {"name": "もち"},
        {"name": "A", "slug": "Not A Slug"},
        {"name": "A", "born": "2023-02-30"},
        {"name": "A", "born": "2027"},
        {"name": "A", "born": "last May"},
    ],
)
async def test_bad_cats(g: Gallery, bad: dict[str, str]) -> None:
    assert code(await g.http.post("/api/v2/cats", headers=g.owner, json=bad)) == (422, "invalid")
