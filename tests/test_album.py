from __future__ import annotations

import pytest

from tests.conftest import Gallery, code


async def test_sorts(g: Gallery) -> None:
    a = await g.add(taken_on="2024-01-01")
    b = await g.add(taken_on="2026-01-01")
    c = await g.add(taken_on="2025-01-01")
    d = await g.add(taken_on="2025-01-01")  # the same day, uploaded later
    g.auth.counts = {str(a): (5, 0), str(c): (5, 1), str(b): (1, 3), "999": (50, 50)}  # 999: no such photo
    g.ticks += 60
    assert await g.ids() == [b, d, c, a]
    assert await g.ids("sort=oldest") == [a, c, d, b]
    assert await g.ids("sort=liked") == [c, a, b, d]
    assert await g.ids("sort=commented") == [b, c, d, a]
    assert set(await g.ids("sort=shuffle")) == {a, b, c, d}
    first = (await g.http.get("/api/v2/photos?sort=liked")).json()["items"][0]
    assert (first["likes"], first["comments"]) == (5, 1)
    assert await g.ids(f"ids={a},{d},999") == [d, a]
    assert code(await g.http.get("/api/v2/photos?sort=best")) == (422, "invalid")

    middle = (await g.http.get(f"/api/v2/photos/{d}")).json()
    assert (middle["newer_id"], middle["older_id"]) == (b, c)
    assert (await g.http.get(f"/api/v2/photos/{b}")).json()["newer_id"] is None


@pytest.mark.parametrize("sort", ["newest", "oldest", "liked", "commented", "shuffle"])
async def test_paging_gives_every_photo_once(g: Gallery, sort: str) -> None:
    made = [await g.add(taken_on=f"2025-01-0{1 + i % 3}") for i in range(7)]
    g.auth.counts = {str(i): (i % 2, i % 3) for i in made}
    g.ticks += 60
    seen: list[int] = []
    cursor = ""
    for _ in range(4):
        page = (await g.http.get(f"/api/v2/photos?sort={sort}&limit=2{cursor}")).json()
        seen += [p["id"] for p in page["items"]]
        cursor = f"&cursor={page['next_cursor']}"
    assert page["next_cursor"] is None
    assert len(seen) == 7
    assert set(seen) == set(made)


async def test_a_cursor_belongs_to_its_sort(g: Gallery) -> None:
    for _ in range(2):
        await g.add()
    cursor = (await g.http.get("/api/v2/photos?limit=1")).json()["next_cursor"]
    assert code(await g.http.get(f"/api/v2/photos?sort=oldest&cursor={cursor}")) == (400, "bad_cursor")
    for made_up in ("x", "WyJuZXdlc3QiLCJzIiwiYSIsMSwyXQ"):  # the second: ["newest","s","a",1,2]
        assert code(await g.http.get(f"/api/v2/photos?cursor={made_up}")) == (400, "bad_cursor")


async def test_filter_by_cats(g: Gallery) -> None:
    mochi, bean = await g.cat("Mochi"), await g.cat("Bean")
    both = await g.add(cats=[mochi, bean], taken_on="2025-01-03")
    one = await g.add(cats=[mochi], taken_on="2025-01-02")
    other = await g.add(cats=[bean], taken_on="2025-01-01")
    await g.add()
    assert await g.ids("cat=mochi") == [both, one]
    assert await g.ids("cat=bean&sort=oldest") == [other, both]
    assert await g.ids("cat=mochi&cat=bean") == [both]
    assert await g.ids("cat=mochi&cat=mochi") == [both, one]
    assert await g.ids("cat=nobody") == []


async def test_without_vex_auth_the_album_still_shows(g: Gallery) -> None:
    g.auth.down = True
    photo = await g.add()
    item = (await g.http.get("/api/v2/photos")).json()["items"][0]
    assert (item["id"], item["likes"], item["comments"]) == (photo, None, None)
    assert code(await g.http.get("/api/v2/photos?sort=liked")) == (503, "unavailable")
    g.auth.down = False
    g.auth.counts = {str(photo): (2, 0)}
    g.ticks += 60
    assert (await g.http.get("/api/v2/photos?sort=liked")).json()["items"][0]["likes"] == 2
    g.auth.down = True
    g.ticks += 60
    assert (await g.http.get("/api/v2/photos?sort=liked")).json()["items"][0]["likes"] == 2  # the last known
