"""Who may do what, moderation, and the audit log."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.conftest import OWNER, VIEWER, Gallery, code, jpeg
from vex_gallery.db import people


async def audit(g: Gallery, query: str = "") -> list[dict[str, Any]]:
    got = await g.http.get(f"/api/v2/audit?{query}", headers=g.owner)
    assert got.status_code == 200, got.text
    return list(got.json()["items"])


async def access(g: Gallery, user_id: str = VIEWER) -> dict[str, bool]:
    return dict((await g.http.get(f"/api/v2/access/{user_id}")).json())


async def test_access(g: Gallery) -> None:
    assert await access(g, OWNER) == {"upload": True, "cats": True, "moderate": True, "owner": True}
    nothing = {"upload": False, "cats": False, "moderate": False, "owner": False}
    assert await access(g) == nothing
    assert (await g.let(VIEWER, upload=True)).status_code == 200
    assert await access(g) == {**nothing, "upload": True}
    listed = (await g.http.get("/api/v2/people", headers=g.owner)).json()["items"]
    assert [(p["id"], p["login"], p["upload"]) for p in listed] == [(VIEWER, "user77", True)]
    owners = (await g.http.get("/api/v2/people", headers=g.owner)).json()["owners"]
    assert owners == [{"id": "1", "login": None}, {"id": OWNER, "login": "user38"}]
    await g.let(VIEWER)  # the same as anyone: off the list
    assert (await g.http.get("/api/v2/people", headers=g.owner)).json()["items"] == []
    assert code(await g.let(OWNER)) == (403, "is_owner")


async def test_an_uploader_has_only_their_own_photos(g: Gallery, engine: AsyncEngine) -> None:
    owners = await g.add()
    await g.let(VIEWER, upload=True)
    theirs = await g.as_viewer()
    files = {"file": ("cat.jpg", jpeg(), "image/jpeg")}
    mine = (await g.http.post("/api/v2/photos", headers=theirs, files=files)).json()
    assert mine["added_by"] == {"id": VIEWER, "login": "user77", "display_name": "User77"}
    async with engine.begin() as conn:  # as photos from before this was kept
        await conn.execute(text("UPDATE photos SET added_by = NULL WHERE id = :id"), {"id": owners})
    seen = (await g.http.get(f"/api/v2/photos/{owners}")).json()
    assert (seen["added_by"], seen["created_at"]) == (None, "2026-12-20T01:00:00Z")  # the first owner, not seen yet
    g.auth.codes["first"] = "1"
    await g.http.post("/api/v2/session", json={"code": "first"})
    assert (await g.http.get(f"/api/v2/photos/{owners}")).json()["added_by"]["display_name"] == "User1"
    path = f"/api/v2/photos/{mine['id']}"
    assert (await g.http.patch(path, headers=theirs, json={"text": "a"})).status_code == 200
    for method in ("PATCH", "DELETE"):
        refused = await g.http.request(method, f"/api/v2/photos/{owners}", headers=theirs, json={"text": "b"})
        assert code(refused) == (403, "not_yours")
    assert code(await g.http.post("/api/v2/cats", headers=theirs, json={"name": "X"})) == (403, "not_allowed")
    assert (await g.http.patch(path, headers=g.owner, json={"text": "c"})).status_code == 200

    await g.let(VIEWER)  # taken away: their pass stops working at once
    assert code(await g.http.delete(path, headers=theirs)) == (403, "not_allowed")
    assert (await g.http.delete(path, headers=g.owner)).status_code == 204


async def test_a_cat_keeper_adds_and_edits_but_does_not_delete(g: Gallery) -> None:
    await g.let(VIEWER, cats=True)
    theirs = await g.as_viewer()
    assert (await g.http.post("/api/v2/cats", headers=theirs, json={"name": "Mochi"})).status_code == 201
    assert (await g.http.patch("/api/v2/cats/mochi", headers=theirs, json={"born": "2020"})).status_code == 200
    assert code(await g.http.delete("/api/v2/cats/mochi", headers=theirs)) == (403, "not_allowed")
    files = {"file": ("cat.jpg", jpeg(), "image/jpeg")}
    assert code(await g.http.post("/api/v2/photos", headers=theirs, files=files)) == (403, "not_allowed")


async def test_a_moderator(g: Gallery) -> None:
    await g.let(VIEWER, moderate=True)
    await g.let("5", moderate=True)
    await g.let("6", upload=True)
    theirs = await g.as_viewer()
    blocked = {"login": "Someone", "upload": False, "cats": False, "moderate": False, "comment": False}

    async def put(who: str, **what: bool) -> int:
        return (await g.http.put(f"/api/v2/people/{who}", headers=theirs, json={**blocked, **what})).status_code

    assert await put("9") == 200
    assert g.blocked == {"9"}
    assert await put("6", upload=True) == 200
    assert g.auth.changes[-1]["permissions"] is None  # so it can't give back what was just taken away
    assert await put("9", comment=True) == 200
    assert g.blocked == {"6"}
    # Nothing else about people: not for themselves, someone new, an uploader, another moderator or the owner.
    assert await put(VIEWER, moderate=True, comment=True, upload=True) == 403
    assert await put("9", comment=True, upload=True) == 403
    assert await put("6") == 403
    assert await put("5", moderate=True) == 403
    assert await put(OWNER) == 403
    assert g.blocked == {"6"}

    g.auth.comments = {"12": "3"}
    assert (await g.http.delete("/api/v2/comments/12", headers=theirs)).status_code == 204
    assert code(await g.http.delete("/api/v2/comments/12", headers=theirs)) == (404, "not_found")
    (row,) = await audit(g, "action=comment.delete")
    assert (row["actor_login"], row["target"], row["detail"]) == ("user77", "comment:12", {"photo": "3"})
    assert code(await g.http.get("/api/v2/audit", headers=theirs)) == (403, "not_allowed")


async def test_a_change_made_on_the_permissions_page(g: Gallery) -> None:
    theirs = {"id": VIEWER, "login": "user77", "permissions": ["upload"], "comment": True}
    g.auth.people[VIEWER] = theirs
    g.ticks += 10
    headers = await g.as_viewer()
    files = {"file": ("cat.jpg", jpeg(), "image/jpeg")}
    assert (await g.http.post("/api/v2/photos", headers=headers, files=files)).status_code == 201
    g.auth.people.clear()
    g.ticks += 10
    assert code(await g.http.post("/api/v2/photos", headers=headers, files=files)) == (403, "not_allowed")


async def test_without_vex_auth_only_the_owner_goes_on(g: Gallery) -> None:
    await g.let(VIEWER, cats=True)
    headers = await g.as_viewer()
    g.auth.down = True
    g.ticks += 10
    assert code(await g.http.post("/api/v2/cats", headers=headers, json={"name": "A"})) == (503, "unavailable")
    assert (await g.http.post("/api/v2/cats", headers=g.owner, json={"name": "A"})).status_code == 201


async def test_the_report(g: Gallery, engine: AsyncEngine) -> None:
    """At a start: what can be given, the owners, and who had what before vex-auth kept it."""
    async with engine.begin() as conn:
        row = {"id": VIEWER, "login": "user77", "upload": True, "cats": False, "moderate": True, "comment": True}
        await conn.execute(insert(people).values(**row, updated_at=g.now))
    async with g.app.router.lifespan_context(g.app):
        async with asyncio.timeout(5):
            while not g.auth.reports:
                await asyncio.sleep(0.01)
    (report,) = g.auth.reports
    assert [p["id"] for p in report["permissions"]] == ["upload", "cats", "moderate"]
    assert report["admins"] == ["1", OWNER]
    assert report["people"] == [{"id": VIEWER, "login": "user77", "permissions": ["upload", "moderate"]}]


async def test_a_block_vex_auth_did_not_take_is_not_kept(g: Gallery) -> None:
    g.auth.down = True
    assert code(await g.let(VIEWER, comment=False)) == (503, "unavailable")
    g.auth.down = False
    assert (await g.http.get("/api/v2/people", headers=g.owner)).json()["items"] == []
    assert await audit(g, "action=person.update") == []


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "people"), ("PUT", "people/9"), ("DELETE", "comments/1"), ("GET", "audit"), ("DELETE", "cats/x")],
)
async def test_needs_a_pass(g: Gallery, method: str, path: str) -> None:
    body = {"login": "x", "upload": True, "cats": True, "moderate": True, "comment": True}
    assert code(await g.http.request(method, f"/api/v2/{path}", json=body)) == (401, "unauthenticated")


async def test_audit(g: Gallery) -> None:
    photo = await g.add(text="one", taken_on="2026-12-01")
    path = f"/api/v2/photos/{photo}"
    await g.http.patch(path, headers=g.owner, json={"text": "two", "taken_on": "2026-12-01"})
    await g.http.patch(path, headers=g.owner, json={"text": "two"})  # changes nothing
    await g.cat("Mochi")
    await g.http.delete("/api/v2/cats/mochi", headers=g.owner)
    await g.let(VIEWER, upload=True)
    await g.http.delete(path, headers=g.owner)
    theirs = await g.as_viewer()
    await g.http.delete("/api/v2/cats/mochi", headers=theirs)

    rows = await audit(g)
    assert [r["action"] for r in rows] == [
        "request.denied",
        "photo.delete",
        "person.update",
        "cat.delete",
        "cat.create",
        "photo.update",
        "photo.create",
    ]
    assert (rows[0]["actor_login"], rows[0]["outcome"]) == ("user77", "denied")
    assert (rows[2]["target"], rows[2]["before"], rows[2]["after"]) == (
        f"person:{VIEWER}",
        {"upload": False},
        {"login": "user77", "upload": True},
    )
    assert (rows[5]["before"], rows[5]["after"]) == ({"text": "one"}, {"text": "two"})
    assert rows[6]["actor_id"] == OWNER and rows[6]["request_id"]
    page = (await g.http.get("/api/v2/audit?limit=5", headers=g.owner)).json()
    assert [r["id"] for r in await audit(g, f"cursor={page['next_cursor']}")] == [r["id"] for r in rows[5:]]
