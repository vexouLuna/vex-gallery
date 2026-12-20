"""vex-auth, the shared sign-in, from this backend's side: who handed over a code, and the likes and comments.

Uploading needs a pass: the site gets a one-time code from vex-auth and trades it here for one. A pass is signed
rather than stored, so it lasts its hour even if the user signs out meanwhile.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

log = structlog.get_logger(__name__)

PASS_SECONDS = 3600
COUNTS_SECONDS = 15  # how old the likes and comment counts may be
PEOPLE_SECONDS = 10  # and who may do what: a change on vexoul.net's permissions page takes this long
TIMEOUT_S = 5


class AuthError(Exception):
    """vex-auth couldn't be reached, or refused this service itself."""


@dataclass(frozen=True, slots=True)
class Counts:
    likes: int = 0
    comments: int = 0


@dataclass(frozen=True, slots=True)
class User:
    """A Twitch user."""

    id: str
    login: str
    display_name: str = ""  # only from vex-auth; a pass doesn't carry it


@dataclass(frozen=True, slots=True)
class Person:
    """Someone who may do more than others here, or may not comment."""

    id: str
    login: str | None
    permissions: frozenset[str] = frozenset()
    comment: bool = True


class Passes:
    """`<user id>.<login>.<expiry>.<signature>`, sent as a Bearer token. It says who; what they may do is
    looked up each time."""

    def __init__(self, secret: str, now: Callable[[], float] = time.time) -> None:
        # Its own key, so nothing else ever signed with the secret could pass for one.
        self._key = hashlib.sha256(b"vex-gallery pass\0" + secret.encode()).digest()
        self._now = now

    def _sign(self, body: str) -> str:
        return hmac.new(self._key, body.encode(), hashlib.sha256).hexdigest()

    def issue(self, user: User) -> tuple[str, int]:
        expires = int(self._now()) + PASS_SECONDS
        body = f"{user.id}.{user.login}.{expires}"
        return f"{body}.{self._sign(body)}", expires

    def read(self, value: str) -> User | None:
        """The user, unless the pass is made up or has run out."""
        body, _, signature = value.rpartition(".")
        if not hmac.compare_digest(signature.encode(), self._sign(body).encode()):
            return None
        user_id, _, rest = body.partition(".")
        login, _, expires = rest.partition(".")  # one from before passes had a login has no expiry here
        return User(user_id, login) if expires and int(expires) > self._now() else None


class VexAuth:
    def __init__(
        self,
        base: str,
        client_id: str,
        secret: str,
        redirect_uri: str,
        site: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base, auth=httpx.BasicAuth(client_id, secret), timeout=TIMEOUT_S, transport=transport
        )
        self._redirect_uri, self._site, self._clock = redirect_uri, site, clock
        self._counts: dict[str, Counts] | None = None
        self._asked_at = float("-inf")
        self._lock = asyncio.Lock()
        self._people: dict[str, Person] | None = None
        self._people_at = float("-inf")
        self._people_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            return await self._http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise AuthError(f"vex-auth unreachable: {type(exc).__name__}") from exc

    async def redeem(self, code: str) -> User | None:
        """The user behind a one-time code; None if the code is no good."""
        resp = await self._call("POST", "/v2/token", json={"code": code, "redirect_uri": self._redirect_uri})
        if resp.status_code == 400:
            return None
        if resp.status_code != 200:
            raise AuthError(f"vex-auth answered {resp.status_code} to a code")
        user = resp.json()["user"]
        return User(str(user["id"]), str(user["login"]), str(user["display_name"]))

    async def counts(self) -> dict[str, Counts] | None:
        """Likes and comments by photo id, at most COUNTS_SECONDS old; a photo with none is left out. While
        vex-auth doesn't answer, the last ones known, or None."""
        async with self._lock:  # one request, however many pages wait for it
            if self._clock() - self._asked_at < COUNTS_SECONDS:
                return self._counts
            self._asked_at = self._clock()  # also after a failure: don't keep every visitor waiting
            try:
                self._counts = await self._read_counts()
            except AuthError as exc:
                log.warning("counts.failed", error=str(exc))
            return self._counts

    async def _read_counts(self) -> dict[str, Counts]:
        found: dict[str, Counts] = {}
        cursor: str | None = None
        while True:
            params = {"limit": "500", **({"cursor": cursor} if cursor else {})}
            resp = await self._call("GET", f"/v2/social/{self._site}", params=params)
            if resp.status_code != 200:
                raise AuthError(f"vex-auth answered {resp.status_code} for the counts")
            page = resp.json()
            for item in page["items"]:
                found[item["item"]] = Counts(item["likes"], item["comments"])
            cursor = page["next_cursor"]
            if not cursor:
                return found

    async def clear(self, photo_id: int) -> None:
        """The photo is gone: so are its likes and comments."""
        resp = await self._call("DELETE", f"/v2/social/{self._site}/{photo_id}")
        if resp.status_code != 204:
            raise AuthError(f"vex-auth answered {resp.status_code} to clearing a photo")

    async def report(self, permissions: dict[str, str], admins: list[str], people: list[dict[str, Any]]) -> None:
        """What there is to give here, and who has it all. `people` counts only the first time vex-auth hears it."""
        listed = [{"id": k, "label": v} for k, v in permissions.items()]
        body = {"permissions": listed, "admins": admins, "people": people}
        resp = await self._call("PUT", "/v2/service", json=body)
        if resp.status_code != 204:
            raise AuthError(f"vex-auth answered {resp.status_code} to the permissions")

    async def people(self, *, fresh: bool = False) -> dict[str, Person]:
        """Everyone with a permission here or kept from commenting, by id. Never older than PEOPLE_SECONDS: while
        vex-auth doesn't answer this raises, rather than go on with what someone may have lost."""
        async with self._people_lock:
            if fresh or self._clock() - self._people_at >= PEOPLE_SECONDS:
                self._people, self._people_at = None, self._clock()
                resp = await self._call("GET", "/v2/service/people")
                if resp.status_code == 200:
                    self._people = {
                        p["id"]: Person(p["id"], p["login"], frozenset(p["permissions"]), p["comment"])
                        for p in resp.json()["items"]
                    }
            if self._people is None:
                raise AuthError("vex-auth didn't say who may do what")
            return self._people

    async def set_person(self, user_id: str, login: str, permissions: list[str] | None, comment: bool, by: str) -> None:
        """`permissions` None leaves those as they are."""
        body = {"login": login, "permissions": permissions, "comment": comment, "by": by}
        resp = await self._call("PUT", f"/v2/service/people/{user_id}", json=body)
        self._people_at = float("-inf")
        if resp.status_code != 204:
            raise AuthError(f"vex-auth answered {resp.status_code} to a change of permissions")

    async def remove_comment(self, comment_id: int) -> str | None:
        """Deletes it. The id of the photo it was on; None if there is no such comment."""
        resp = await self._call("DELETE", f"/v2/social/{self._site}/comments/{comment_id}")
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise AuthError(f"vex-auth answered {resp.status_code} to removing a comment")
        return str(resp.json()["item"])
