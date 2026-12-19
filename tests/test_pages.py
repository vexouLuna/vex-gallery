from __future__ import annotations

import html
import re

from tests.conftest import SHELL, Gallery


def tags(page: str) -> dict[str, str]:
    found = re.findall(r'<meta (?:name|property)="([^"]+)" content="([^"]*)">', page)
    return {k: html.unescape(v) for k, v in found}


async def test_a_photos_preview(g: Gallery) -> None:
    cats = [await g.cat("Mochi"), await g.cat("Bean")]
    photo = await g.add(cats=cats, text='look <b>"here"</b>', taken_on="2026-12-01")
    g.auth.counts = {str(photo): (12, 1)}
    g.ticks += 60
    got = await g.http.get(f"/p/{photo}")
    assert (got.status_code, got.headers["cache-control"]) == (200, "no-cache")
    seen = tags(got.text)
    assert seen["og:title"] == "Bean & Mochi"
    assert seen["og:description"] == '♥ 12 · 1 comment · December 1, 2026 · look <b>"here"</b>'
    assert seen["og:url"] == f"https://cats.test/p/{photo}"
    assert re.fullmatch(r"https://cats\.test/photos/[0-9a-f]{32}\.jpg", seen["og:image"])
    assert seen["twitter:card"] == "summary_large_image"
    assert "<b>" not in got.text
    assert "<div id=app></div>" in got.text
    assert (await g.http.head(f"/p/{photo}")).status_code == 200


async def test_a_photo_with_nothing_to_tell(g: Gallery) -> None:
    g.auth.down = True
    seen = tags((await g.http.get(f"/p/{await g.add()}")).text)
    assert (seen["og:title"], seen["og:description"]) == ("cats.test", "December 19, 2026")


async def test_a_cats_preview(g: Gallery) -> None:
    await g.cat("Mochi", born="2023", description="Loud.\nVery.")
    seen = tags((await g.http.get("/cats/mochi")).text)
    assert (seen["og:title"], seen["og:description"]) == ("Mochi", "about 3 years · Loud. Very.")
    assert "og:image" not in seen


async def test_unknown_pages_are_the_site_with_a_404(g: Gallery) -> None:
    for path in ("/p/1", "/p/abc", "/p/" + "9" * 40, "/cats/nobody"):
        got = await g.http.get(path)
        assert (got.status_code, got.text) == (404, SHELL), path


async def test_the_site_being_down(g: Gallery) -> None:
    photo = await g.add()
    g.site_up = False
    assert (await g.http.get(f"/p/{photo}")).status_code == 503
    g.site_up = True
    assert (await g.http.get(f"/p/{photo}")).status_code == 200


async def test_health(g: Gallery) -> None:
    assert (await g.http.get("/healthz")).json()["ok"] is True
    assert (await g.http.get("/readyz")).json()["ok"] is True
