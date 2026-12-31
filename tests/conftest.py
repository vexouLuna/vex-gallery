from __future__ import annotations

import asyncio
import io
import json
import os
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from PIL import Image
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from vex_gallery.app import create_app
from vex_gallery.auth import VexAuth
from vex_gallery.config import Settings
from vex_gallery.db import downgrade, metadata, upgrade

ADMIN = "postgresql://postgres:postgres@127.0.0.1:55432/postgres"
DB_NAME = "vex_gallery_test"
OWNER, VIEWER = "38", "77"
SHELL = "<!doctype html><html><head><title>site</title></head><body><div id=app></div></body></html>"

if sys.platform == "win32":

    def pytest_asyncio_loop_factories(config: pytest.Config, item: pytest.Item) -> dict[str, object]:
        # psycopg's async driver can't use Windows' proactor loop.
        return {"selector": asyncio.SelectorEventLoop}


@pytest.fixture(scope="session")
def db_url() -> Iterator[str]:
    admin = os.environ.get("TEST_DATABASE_URL", ADMIN)
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DB_NAME}")
    url = admin.rsplit("/", 1)[0].replace("postgresql://", "postgresql+psycopg://") + f"/{DB_NAME}"
    # Every revision must go both ways: up, all the way down, and up again.
    upgrade(url)
    downgrade(url, "base")
    upgrade(url)
    yield url
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")


@pytest.fixture(scope="session")
async def engine(db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(db_url)
    yield eng
    await eng.dispose()


@dataclass
class FakeVexAuth:
    """vex-auth as this service sees it."""

    codes: dict[str, str] = field(default_factory=lambda: {"owner-code": OWNER, "viewer-code": VIEWER})
    counts: dict[str, tuple[int, int]] = field(default_factory=dict)
    cleared: list[str] = field(default_factory=list)
    people: dict[str, dict[str, Any]] = field(default_factory=dict)  # as GET /v2/service/people has them
    changes: list[dict[str, Any]] = field(default_factory=list)  # what this service sent, in order
    reports: list[dict[str, Any]] = field(default_factory=list)
    comments: dict[str, str] = field(default_factory=dict)  # comment id: photo id
    down: bool = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down")
        assert request.headers["authorization"] == httpx.BasicAuth("gallery", "s3cret")._auth_header
        path = request.url.path
        if path == "/v2/token":
            body = json.loads(request.content)
            assert body["redirect_uri"] == "http://cats.test/"
            user = self.codes.pop(body["code"], None)
            body = {"user": {"id": user, "login": f"user{user}", "display_name": f"User{user}"}}
            return httpx.Response(200, json=body) if user else httpx.Response(400, json={})
        if path == "/v2/service":
            self.reports.append(json.loads(request.content))
            return httpx.Response(204)
        if path == "/v2/service/people":
            return httpx.Response(200, json={"items": list(self.people.values())})
        if path.startswith("/v2/service/people/"):
            user, body = path.rsplit("/", 1)[1], json.loads(request.content)
            self.changes.append(body)
            held = self.people.pop(user, {"permissions": []})
            given = held["permissions"] if body["permissions"] is None else body["permissions"]
            if given or not body["comment"]:
                kept = {"login": body["login"], "permissions": given, "comment": body["comment"]}
                self.people[user] = {"id": user, "display_name": None, **kept}
            return httpx.Response(204)
        if path.startswith("/v2/social/cats/comments/"):
            item = self.comments.pop(path.rsplit("/", 1)[1], None)
            return httpx.Response(200, json={"item": item}) if item else httpx.Response(404, json={})
        if request.method == "DELETE":
            self.cleared.append(path.removeprefix("/v2/social/cats/"))
            return httpx.Response(204)
        assert path == "/v2/social/cats"
        items = [{"item": k, "likes": v[0], "comments": v[1]} for k, v in sorted(self.counts.items())]
        # One item a page, so reading them all is tested too.
        at = int(request.url.params.get("cursor", "0"))
        more = str(at + 1) if at + 1 < len(items) else None
        return httpx.Response(200, json={"items": items[at : at + 1], "next_cursor": more})


@dataclass
class Gallery:
    http: httpx.AsyncClient
    auth: FakeVexAuth
    folder: Path
    now: datetime
    app: FastAPI
    ticks: float = 0  # vex-auth's counts are asked for again once this has moved on
    site_up: bool = True
    owner: dict[str, str] = field(default_factory=dict)

    async def headers_for(self, code: str) -> dict[str, str]:
        got = await self.http.post("/api/v2/session", json={"code": code})
        return {"Authorization": f"Bearer {got.json()['token']}"}

    async def sign_in(self) -> None:
        self.owner = await self.headers_for("owner-code")

    @property
    def blocked(self) -> set[str]:
        return {i for i, p in self.auth.people.items() if not p["comment"]}

    async def let(self, user_id: str, **what: bool) -> httpx.Response:
        """Sets what someone may do, as the owner."""
        body = {"login": f"user{user_id}", "upload": False, "cats": False, "moderate": False, "comment": True, **what}
        return await self.http.put(f"/api/v2/people/{user_id}", headers=self.owner, json=body)

    async def as_viewer(self) -> dict[str, str]:
        self.auth.codes["viewer-code"] = VIEWER
        return await self.headers_for("viewer-code")

    async def upload(
        self, data: bytes | None = None, *, headers: dict[str, str] | None = None, **fields: Any
    ) -> httpx.Response:
        files = {"file": ("cat.jpg", data if data is not None else jpeg(), "image/jpeg")}
        return await self.http.post("/api/v2/photos", headers=headers or self.owner, files=files, data=fields)

    async def add(self, **fields: Any) -> int:
        got = await self.upload(**fields)
        assert got.status_code == 201, got.text
        return int(got.json()["id"])

    async def cat(self, name: str, **fields: Any) -> int:
        got = await self.http.post("/api/v2/cats", headers=self.owner, json={"name": name, **fields})
        assert got.status_code == 201, got.text
        return int(got.json()["id"])

    async def ids(self, query: str = "") -> list[int]:
        got = await self.http.get(f"/api/v2/photos?{query}")
        assert got.status_code == 200, got.text
        return [p["id"] for p in got.json()["items"]]


def jpeg(size: tuple[int, int] = (40, 30), **save: Any) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, "orange").save(out, "JPEG", **save)
    return out.getvalue()


def code(resp: httpx.Response) -> tuple[int, str]:
    return resp.status_code, resp.json()["code"]


@pytest.fixture
async def g(engine: AsyncEngine, tmp_path: Path) -> AsyncIterator[Gallery]:
    names = ", ".join([*(t.name for t in metadata.sorted_tables), "audit_log"])
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        data_dir=tmp_path,
        public_url="https://cats.test/",
        site_name="cats.test",
        owner_ids=f"1, {OWNER}",
        timezone="America/Sao_Paulo",
        auth_client_secret="s3cret",  # type: ignore[arg-type]
    )
    fake = FakeVexAuth()
    gallery: Gallery

    def page(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=SHELL) if gallery.site_up else httpx.Response(502, text="bad gateway")

    auth = VexAuth(
        "http://auth.test",
        "gallery",
        "s3cret",
        "http://cats.test/",
        "cats",
        transport=httpx.MockTransport(fake),
        clock=lambda: gallery.ticks,
    )
    site = httpx.AsyncClient(transport=httpx.MockTransport(page))
    app = create_app(settings, engine=engine, auth=auth, site=site, clock=lambda: gallery.now)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cats.test") as http:
        # 01:00 UTC on the 20th: still the 19th in São Paulo.
        gallery = Gallery(http, fake, tmp_path / "photos", datetime(2026, 12, 20, 1, tzinfo=UTC), app)
        await gallery.sign_in()
        yield gallery
    await auth.aclose()
    await site.aclose()
