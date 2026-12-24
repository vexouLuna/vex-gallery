"""The HTTP service.

Anyone:
  GET  /api/v2/photos?sort=&cat=&ids=&cursor=   the album
  GET  /api/v2/photos/{id}                      one photo, with the ids before and after it by day
  GET  /api/v2/cats, /api/v2/cats/{slug}        the cats
  GET  /photos/{file}                           the pictures themselves
  GET  /p/{id}, /cats/{slug}                    the site's index.html with that page's link preview

  GET  /api/v2/access/{twitch id}               what that person may do

With the pass POST /api/v2/session {code} gives as a Bearer token. The owners (GALLERY_OWNER_IDS) may do all of it,
others what vex-auth says, where vexoul.net's permissions page changes the same list:
  POST /api/v2/photos, PATCH and DELETE on one  "upload", and only their own
  POST and PATCH on cats                        "cats"; DELETE is the owners'
  GET  /api/v2/people, PUT on one               "moderate", who can only change who may comment
  DELETE /api/v2/comments/{id}                  "moderate"
  GET  /api/v2/audit                            the owners'

JSON follows .conventions/API.md, through vex_platform.api. Likes and comments are vex-auth's: the site reads and
writes them there, and this service only asks it for their counts.
"""

import asyncio
import re
import secrets
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from typing import Annotated, Any, Literal

import httpx
import structlog
from fastapi import Depends, FastAPI, Path, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import AfterValidator, Field
from sqlalchemy import Row, delete, func, insert, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from vex_platform.api import (
    ApiError,
    ApiModel,
    LimitQuery,
    Page,
    RequestIdMiddleware,
    UtcDatetime,
    decode_cursor,
    encode_cursor,
    install_error_handlers,
)
from vex_platform.audit import Actor, AuditEntry, target
from vex_platform.audit.router import AuditRefusalsMiddleware, audit_router
from vex_platform.audit.sqlalchemy import record
from vex_platform.embeds import Embed, EmbedImage, with_embed

from vex_gallery import __version__, born, images
from vex_gallery.auth import AuthError, Counts, Passes, User, VexAuth
from vex_gallery.auth import Person as Held
from vex_gallery.config import Settings
from vex_gallery.db import cats, names, photo_cats, photos
from vex_gallery.order import Entry, Sort, is_key, page

log = structlog.get_logger(__name__)

UPLOAD_MAX = 40 * 1024 * 1024  # bytes
TEXT_MAX, NAME_MAX, SLUG_MAX, CATS_MAX = 2000, 60, 60, 20
HTML_MAX = 10_000  # its tags count too
BIGINT_MAX = 2**63 - 1
SHELL_SECONDS = 60  # how long a deploy of the site may take to reach /p and /cats
READY_TIMEOUT_S = 5
SESSIONS_A_MINUTE = 20  # codes tried, all visitors together: only the owners have a use for one
FILE_PATTERN = re.compile(r"^[0-9a-f]{32}(?:-s)?\.jpg$")
SLUG_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


def clean(value: str) -> str:
    """Text as it is stored: no control characters but line breaks, no space around it."""
    value.encode()  # a lone surrogate, which the database can't store, is a ValueError
    value = value.replace("\r\n", "\n")
    return "".join(ch for ch in value if ch == "\n" or unicodedata.category(ch) != "Cc").strip()


class Words(HTMLParser):
    """The text of some HTML, with its lines."""

    def __init__(self) -> None:
        super().__init__()
        self.found = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "li":
            self.found += "\n• "
        elif tag in {"p", "div", "h1", "h2", "h3", "br", "hr", "ul", "ol", "blockquote"}:
            self.found += "\n"

    def handle_data(self, data: str) -> None:
        self.found += data


def plain(value: str) -> str:
    """A cat's description without its formatting."""
    if re.match(r"<(p|div|h[1-3]|ul|ol|blockquote|hr)\b", value):
        words = Words()
        words.feed(value)
        words.close()
        return re.sub(r"\s*\n\s*", "\n", words.found).strip()
    # Until 2026-12-23 it was plain text with **bold** and *italic*, and stays so until its next save.
    value = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*(?!\*)", r"\1", value)
    return re.sub(r"\*(?=[^\s*])([^*\n]+?)(?<=\S)\*", r"\1", value)


def slugify(name: str) -> str:
    """ "Señor Bigodes" → "senor-bigodes"; empty for a name with no Latin letters or digits."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")[:SLUG_MAX].strip("-")


Text = Annotated[str, AfterValidator(clean), Field(max_length=TEXT_MAX)]
Html = Annotated[str, AfterValidator(clean), Field(max_length=HTML_MAX)]
Name = Annotated[str, AfterValidator(clean), AfterValidator(lambda v: " ".join(v.split()))]
Slug = Annotated[str, Field(pattern=SLUG_PATTERN, max_length=SLUG_MAX)]
Id = Annotated[int, Field(ge=1, le=BIGINT_MAX)]
PathId = Annotated[int, Path(ge=1, le=BIGINT_MAX)]
TwitchId = Annotated[str, Path(pattern=r"^[0-9]{1,20}$")]

# What the owners can give someone, as the permissions page shows it.
PERMISSIONS = {"upload": "Add photos", "cats": "Add and edit cats", "moderate": "Moderate comments"}
REPORT_RETRY_SECONDS = 30


# ── models ────────────────────────────────────────────────────────────────────


class Picture(ApiModel):
    url: str = Field(description="About 1600 px on its longest side")
    small_url: str = Field(description="About 480 px on its longest side")
    width: int = Field(description="Of `url`, in pixels; `small_url` has the same shape")
    height: int


class CatRef(ApiModel):
    id: int
    slug: str
    name: str


class Uploader(ApiModel):
    id: str = Field(description="Twitch user id")
    login: str
    display_name: str


class Photo(Picture):
    id: int
    text: str
    taken_on: date
    cats: list[CatRef]
    likes: int | None = Field(description="Up to 15 seconds old; null while vex-auth can't be asked")
    comments: int | None
    created_at: UtcDatetime = Field(description="When it was uploaded")
    added_by: Uploader | None = Field(description="Null until their name is known")


class PhotoDetail(Photo):
    newer_id: int | None = Field(description="The next photo by day, whatever sort the album has")
    older_id: int | None


class Cat(CatRef):
    born: str | None = Field(description="YYYY, YYYY-MM or YYYY-MM-DD")
    age: str | None = Field(description='In words: "3 years, 2 months", "about 3 years"')
    description: str = Field(description="HTML as it was sent: allow only known tags before showing it")
    portrait: Picture | None = Field(description="The one chosen, or else the cat's newest photo")
    portrait_id: int | None = Field(description="The one chosen; null when none was")
    photos: int


class CatPage(ApiModel):
    items: list[Cat]
    next_cursor: None = None


class Access(ApiModel):
    upload: bool = Field(description="Add photos, and edit and delete their own")
    cats: bool = Field(description="Add and edit cats")
    moderate: bool = Field(description="Delete comments, and say who may comment")
    owner: bool = Field(description="All of it, with anyone's photos, and who may do what")


class PersonIn(ApiModel):
    login: str = Field(pattern=r"^[A-Za-z0-9_]{1,25}$", description="Their Twitch name, to show")
    upload: bool
    cats: bool
    moderate: bool
    comment: bool = Field(description="False: they can't comment")


class OwnerOut(ApiModel):
    id: str
    login: str | None = Field(description="Null until they have changed something here")


class Person(ApiModel):
    id: str
    login: str | None
    upload: bool
    cats: bool
    moderate: bool
    comment: bool


class PersonPage(ApiModel):
    items: list[Person]
    owners: list[OwnerOut] = Field(description="From the settings, so nobody can change them")
    next_cursor: None = None


class SessionIn(ApiModel):
    code: str = Field(max_length=200)


class SessionOut(ApiModel):
    token: str = Field(description="Send as `Authorization: Bearer` on writes")
    expires_at: UtcDatetime


class PhotoPatch(ApiModel):
    text: Text = ""
    taken_on: date = date.min
    cats: list[Id] = Field([], max_length=CATS_MAX, description="Cat ids; replaces the whole list")


class CatIn(ApiModel):
    name: Name = Field(min_length=1, max_length=NAME_MAX)
    slug: Slug | None = Field(None, description="Its address. Made from the name when left out")
    born: str | None = None
    description: Html = ""


class CatPatch(ApiModel):
    name: Name = Field("", min_length=1, max_length=NAME_MAX)
    slug: Slug = ""
    born: str | None = None
    description: Html = ""
    portrait_id: Id | None = None


class Health(ApiModel):
    ok: bool
    version: str


@dataclass(frozen=True, slots=True)
class Caller:
    """Whoever sent a request with a pass, and the audit rows of what they do with it."""

    user: User
    access: Access
    actor: Actor
    request_id: str

    async def did(self, conn: AsyncConnection, action: str, on: str, **what: Any) -> None:
        await record(conn, AuditEntry(action, self.actor, on, request_id=self.request_id, **what))

    async def changed(
        self, conn: AsyncConnection, action: str, on: str, old: dict[str, Any], new: dict[str, Any], **about: Any
    ) -> None:
        """Only what differs, and `about` with it; no row when nothing does."""
        keys = [k for k in new if new[k] != old[k]]
        if keys:
            after = {**about, **{k: new[k] for k in keys}}
            await self.did(conn, action, on, before={k: old[k] for k in keys}, after=after)


# ── the service ───────────────────────────────────────────────────────────────


def invalid(loc: list[str], message: str) -> ApiError:
    errors = [{"loc": loc, "msg": message, "type": "value_error"}]
    return ApiError(422, "invalid", "The request did not validate.", errors=errors)


def shown_day(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def photo_facts(photo: Photo | Row[Any], tagged: list[CatRef]) -> dict[str, Any]:
    """The photo, for the audit log."""
    return {"text": photo.text, "taken_on": photo.taken_on, "cats": [c.name for c in tagged]}


def cat_facts(cat: Cat | Row[Any]) -> dict[str, Any]:
    return {k: getattr(cat, k) for k in ("name", "slug", "born", "description", "portrait_id")}


def counted(counts: Counts) -> list[str]:
    """What a link preview says about them: nothing about nothing."""
    likes = [f"♥ {counts.likes}"] if counts.likes else []
    return likes + ([born.count(counts.comments, "comment")] if counts.comments else [])


def create_app(
    settings: Settings,
    *,
    engine: AsyncEngine | None = None,
    auth: VexAuth | None = None,
    site: httpx.AsyncClient | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    secret = settings.auth_client_secret.get_secret_value()
    if not secret:
        raise ValueError("GALLERY_AUTH_CLIENT_SECRET is required: it also signs the upload passes")
    db = engine or create_async_engine(settings.sqlalchemy_url, pool_pre_ping=True)
    vex_auth = auth or VexAuth(
        settings.auth_url, settings.auth_client_id, secret, settings.auth_redirect_uri, settings.social_site
    )
    web = site or httpx.AsyncClient(timeout=5)
    passes = Passes(secret, lambda: clock().timestamp())
    folder = settings.data_dir / "photos"
    resizing = asyncio.Semaphore(1)  # one big photo decoded is a few hundred MB
    tried: list[float] = []
    shell, shell_at = "", float("-inf")

    def today() -> date:
        return clock().astimezone(settings.tz).date()

    async def report() -> None:
        """Tells vex-auth what can be given here and who the owners are, until it has heard."""
        while True:
            try:
                await vex_auth.report(PERMISSIONS, sorted(settings.owners))
                return
            except AuthError as exc:
                log.warning("permissions.report_failed", error=str(exc))
            except Exception:
                log.exception("permissions.report_failed")
            await asyncio.sleep(REPORT_RETRY_SECONDS)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        reporting = asyncio.create_task(report())
        yield
        reporting.cancel()
        if auth is None:
            await vex_auth.aclose()
        if site is None:
            await web.aclose()
        if engine is None:
            await db.dispose()

    app = FastAPI(title="vex-gallery", version=__version__, lifespan=lifespan)
    install_error_handlers(app)

    async def write_audit(entry: AuditEntry) -> None:
        async with db.begin() as conn:
            await record(conn, entry)

    app.add_middleware(AuditRefusalsMiddleware, write=write_audit)
    app.add_middleware(RequestIdMiddleware)

    # ── dependencies ──────────────────────────────────────────────────────────
    # The transaction commits when the endpoint returns, before the response goes out.

    async def reading() -> AsyncIterator[AsyncConnection]:
        async with db.connect() as conn:
            yield conn

    async def writing() -> AsyncIterator[AsyncConnection]:
        async with db.begin() as conn:
            yield conn

    ReadConn = Annotated[AsyncConnection, Depends(reading, scope="function")]  # noqa: N806
    WriteConn = Annotated[AsyncConnection, Depends(writing, scope="function")]  # noqa: N806

    auth_down = ApiError(503, "unavailable", "The sign-in service can't be reached, so nothing was changed. Try again.")

    async def access_of(user_id: str) -> Access:
        if user_id in settings.owners:
            return Access(upload=True, cats=True, moderate=True, owner=True)
        held = (await people_now()).get(user_id)
        return Access(owner=False, **{p: held is not None and p in held.permissions for p in PERMISSIONS})

    async def people_now(*, fresh: bool = False) -> dict[str, Held]:
        try:
            return await vex_auth.people(fresh=fresh)
        except AuthError as exc:
            log.warning("people.failed", error=str(exc))
            raise auth_down from None

    def may(what: Literal["upload", "cats", "moderate", "owner"]) -> Callable[[Request], Awaitable[Caller]]:
        async def guard(request: Request) -> Caller:
            scheme, _, value = request.headers.get("authorization", "").partition(" ")
            user = passes.read(value) if scheme.lower() == "bearer" else None
            if user is None:
                raise ApiError(401, "unauthenticated", "Sign in to do that.")
            actor = request.state.actor = Actor("user", user.id, user.login, "web")
            access = await access_of(user.id)
            if not getattr(access, what):
                raise ApiError(403, "not_allowed", "You aren't allowed to do that.")
            return Caller(user, access, actor, request.state.request_id)

        return guard

    PhotoKeeper = Annotated[Caller, Depends(may("upload"))]  # noqa: N806
    CatKeeper = Annotated[Caller, Depends(may("cats"))]  # noqa: N806
    Moderator = Annotated[Caller, Depends(may("moderate"))]  # noqa: N806
    Owner = Annotated[Caller, Depends(may("owner"))]  # noqa: N806

    def check_theirs(who: Caller, added_by: str | None) -> None:
        if not who.access.owner and added_by != who.user.id:
            raise ApiError(403, "not_yours", "That photo was added by someone else.")

    # ── shapes ────────────────────────────────────────────────────────────────

    def picture(row: Any) -> dict[str, Any]:
        return {
            "url": f"/photos/{images.name_of(row.key)}",
            "small_url": f"/photos/{images.name_of(row.key, small=True)}",
            "width": row.width,
            "height": row.height,
        }

    async def cats_in(conn: AsyncConnection, ids: Iterable[int]) -> dict[int, list[CatRef]]:
        found: dict[int, list[CatRef]] = {i: [] for i in ids}
        rows = await conn.execute(
            select(photo_cats.c.photo_id, cats.c.id, cats.c.slug, cats.c.name)
            .join(cats, cats.c.id == photo_cats.c.cat_id)
            .where(photo_cats.c.photo_id.in_(found))
            .order_by(cats.c.name, cats.c.id)
        )
        for row in rows:
            found[row.photo_id].append(CatRef(id=row.id, slug=row.slug, name=row.name))
        return found

    async def photos_json(conn: AsyncConnection, ids: list[int], counts: dict[str, Counts] | None) -> list[Photo]:
        """The photos in the order of `ids`, without any that don't exist."""
        rows = {r.id: r for r in await conn.execute(select(photos).where(photos.c.id.in_(ids)))}
        tagged = await cats_in(conn, rows)
        by = {r.added_by or settings.first_owner for r in rows.values()}
        uploaders = {r.id: Uploader(**r._mapping) for r in await conn.execute(select(names).where(names.c.id.in_(by)))}
        out = []
        for i in ids:
            if (row := rows.get(i)) is None:
                continue
            count = counts.get(str(i), Counts()) if counts is not None else None
            out.append(
                Photo(
                    id=i,
                    text=row.text,
                    taken_on=row.taken_on,
                    cats=tagged[i],
                    likes=count.likes if count else None,
                    comments=count.comments if count else None,
                    created_at=row.created_at,
                    added_by=uploaders.get(row.added_by or settings.first_owner),
                    **picture(row),
                )
            )
        return out

    async def one_photo(conn: AsyncConnection, photo_id: int, counts: dict[str, Counts] | None) -> Photo:
        found = await photos_json(conn, [photo_id], counts)
        if not found:
            raise ApiError(404, "not_found", "There is no such photo.")
        return found[0]

    async def locked_theirs(conn: AsyncConnection, photo_id: int, who: Caller) -> tuple[Row[Any], dict[str, Any]]:
        """The photo's row, locked and theirs to change, and its facts as they are."""
        row = (await conn.execute(select(photos).where(photos.c.id == photo_id).with_for_update())).first()
        if row is None:
            raise ApiError(404, "not_found", "There is no such photo.")
        check_theirs(who, row.added_by)
        return row, photo_facts(row, (await cats_in(conn, [photo_id]))[photo_id])

    async def cat_row(conn: AsyncConnection, slug: str, *, lock: bool = False) -> Row[Any]:
        query = select(cats).where(cats.c.slug == slug)
        row = (await conn.execute(query.with_for_update() if lock else query)).first()
        if row is None:
            raise ApiError(404, "not_found", "There is no such cat.")
        return row

    async def cats_json(conn: AsyncConnection, slug: str | None = None) -> list[Cat]:
        query = select(cats).order_by(cats.c.name, cats.c.id)
        rows = (await conn.execute(query.where(cats.c.slug == slug) if slug is not None else query)).all()
        ids = [r.id for r in rows]
        of_cat = photo_cats.c.cat_id.in_(ids)
        tally = select(photo_cats.c.cat_id, func.count()).where(of_cat).group_by(photo_cats.c.cat_id)
        totals = {cat_id: n for cat_id, n in await conn.execute(tally)}  # noqa: C416 - dict() of rows isn't typed
        newest = {
            r.cat_id: r
            for r in await conn.execute(
                select(photo_cats.c.cat_id, photos)
                .join(photos, photos.c.id == photo_cats.c.photo_id)
                .where(of_cat)
                .ext(distinct_on(photo_cats.c.cat_id))
                .order_by(photo_cats.c.cat_id, photos.c.taken_on.desc(), photos.c.id.desc())
            )
        }
        wanted = [r.portrait_id for r in rows if r.portrait_id]
        chosen = {r.id: r for r in await conn.execute(select(photos).where(photos.c.id.in_(wanted)))}
        out = []
        for row in rows:
            portrait = chosen.get(row.portrait_id) or newest.get(row.id)
            out.append(
                Cat(
                    id=row.id,
                    slug=row.slug,
                    name=row.name,
                    born=row.born,
                    age=born.age(row.born, today()) if row.born else None,
                    description=row.description,
                    portrait=Picture(**picture(portrait)) if portrait else None,
                    portrait_id=row.portrait_id,
                    photos=totals.get(row.id, 0),
                )
            )
        return out

    async def one_cat(conn: AsyncConnection, slug: str) -> Cat:
        found = await cats_json(conn, slug)
        if not found:
            raise ApiError(404, "not_found", "There is no such cat.")
        return found[0]

    # ── checks ────────────────────────────────────────────────────────────────

    def check_day(day: date) -> date:
        # A day's grace: the owner may be somewhere the date has already changed.
        if day > today() + timedelta(days=1):
            raise invalid(["body", "taken_on"], "the date is in the future")
        return day

    def check_born(value: str | None) -> str | None:
        try:
            return born.check(value, today()) if value else None
        except ValueError as exc:
            raise invalid(["body", "born"], str(exc)) from None

    async def tag(conn: AsyncConnection, photo_id: int, cat_ids: list[int]) -> None:
        """Makes `cat_ids` the photo's cats."""
        wanted = set(cat_ids)
        known = set(await conn.scalars(select(cats.c.id).where(cats.c.id.in_(wanted)).with_for_update(read=True)))
        if wanted - known:
            raise invalid(["body", "cats"], "there is no such cat")
        await conn.execute(delete(photo_cats).where(photo_cats.c.photo_id == photo_id))
        if wanted:
            await conn.execute(insert(photo_cats), [{"photo_id": photo_id, "cat_id": c} for c in sorted(wanted)])
        # A cat's portrait is one of its photos.
        await conn.execute(
            update(cats).where(cats.c.portrait_id == photo_id, cats.c.id.not_in(wanted)).values(portrait_id=None)
        )

    # ── ops ───────────────────────────────────────────────────────────────────

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> Health:
        return Health(ok=True, version=__version__)

    @app.get("/readyz", tags=["ops"])
    async def readyz() -> Response:
        try:
            async with asyncio.timeout(READY_TIMEOUT_S), db.connect() as conn:
                await conn.execute(text("select 1"))
        except Exception as exc:  # noqa: BLE001 - any failure means not ready
            return JSONResponse({"ok": False, "error": "database", "detail": type(exc).__name__}, status_code=503)
        return JSONResponse({"ok": True, "version": __version__})

    # ── the album ─────────────────────────────────────────────────────────────

    @app.get("/api/v2/photos", tags=["photos"])
    async def photos_index(
        conn: ReadConn,
        sort: Sort = Sort.newest,
        cat: Annotated[list[Slug], Query(max_length=CATS_MAX, description="Repeat for photos with all of them")] = [],  # noqa: B006 - FastAPI copies it
        ids: Annotated[
            str | None,
            Query(
                pattern=r"^[0-9]+(,[0-9]+)*$",
                max_length=5000,
                description="Only these photos, e.g. the ones someone liked",
            ),
        ] = None,
        limit: LimitQuery = 50,
        cursor: str | None = None,
    ) -> Page[Photo]:
        """`shuffle` picks an order on the first page, which the cursor keeps for the next ones."""
        seed, after = secrets.token_hex(4), None
        if came := decode_cursor(cursor, 5):
            if came[0] != sort or type(came[1]) is not str or not is_key(sort, came[2:]):
                raise ApiError(400, "bad_cursor", "The cursor is not one this API issued for that sort.")
            seed, after = came[1], came[2:]
        query = select(photos.c.id, photos.c.taken_on)
        if cat:
            has_all = (
                select(photo_cats.c.photo_id)
                .join(cats, cats.c.id == photo_cats.c.cat_id)
                .where(cats.c.slug.in_(cat))
                .group_by(photo_cats.c.photo_id)
                .having(func.count() == len(set(cat)))
            )
            query = query.where(photos.c.id.in_(has_all))
        if ids is not None:
            query = query.where(photos.c.id.in_([n for n in map(int, ids.split(",")) if n <= BIGINT_MAX]))
        entries = [Entry(r.id, r.taken_on) for r in await conn.execute(query)]
        counts = await vex_auth.counts()
        if counts is None and sort in (Sort.liked, Sort.commented):
            raise ApiError(503, "unavailable", "The likes and comments can't be read right now. Try another sort.")
        shown, last = page(entries, sort, counts or {}, seed, after, limit)
        return Page[Photo](
            items=await photos_json(conn, shown, counts),
            next_cursor=encode_cursor([sort, seed, *last]) if last else None,
        )

    @app.get("/api/v2/photos/{photo_id}", tags=["photos"])
    async def photo_get(photo_id: PathId, conn: ReadConn) -> PhotoDetail:
        photo = await one_photo(conn, photo_id, await vex_auth.counts())
        place, here = tuple_(photos.c.taken_on, photos.c.id), tuple_(photo.taken_on, photo.id)
        newer = select(photos.c.id).where(place > here).order_by(photos.c.taken_on, photos.c.id).limit(1)
        older = select(photos.c.id).where(place < here).order_by(photos.c.taken_on.desc(), photos.c.id.desc()).limit(1)
        return PhotoDetail(
            **photo.model_dump(exclude={"created_at"}),
            created_at=photo.created_at,
            newer_id=await conn.scalar(newer),
            older_id=await conn.scalar(older),
        )

    # ── with a pass ───────────────────────────────────────────────────────────
    # A change and its audit row land in one transaction.

    @app.get("/api/v2/access/{user_id}", tags=["people"])
    async def access_get(user_id: TwitchId) -> Access:
        """So the site knows which buttons to show. Public, so it leaves out whether they may comment."""
        return await access_of(user_id)

    @app.post("/api/v2/session", tags=["people"])
    async def session(body: SessionIn) -> SessionOut:
        """A pass to upload and edit, for a one-time code from vex-auth's `POST /v2/codes`."""
        now = time.monotonic()
        tried[:] = [t for t in tried if now - t < 60]
        if len(tried) >= SESSIONS_A_MINUTE:
            raise ApiError(429, "rate_limited", "Too many sign-ins. Wait a minute, then try again.")
        tried.append(now)
        try:
            user = await vex_auth.redeem(body.code)
        except AuthError as exc:
            log.warning("session.failed", error=str(exc))
            raise ApiError(503, "unavailable", "The sign-in service can't be reached. Try again.") from None
        if user is None:
            raise ApiError(400, "invalid_code", "The code is unknown, expired or already used.")
        access = await access_of(user.id)
        if not (access.upload or access.cats or access.moderate):
            raise ApiError(403, "not_allowed", "You aren't allowed to do that.")
        named = {"login": user.login, "display_name": user.display_name}
        async with db.begin() as conn:
            await conn.execute(
                pg_insert(names).values(id=user.id, **named).on_conflict_do_update(index_elements=["id"], set_=named)
            )
        token, expires = passes.issue(user)
        return SessionOut(token=token, expires_at=datetime.fromtimestamp(expires, UTC))

    @app.post("/api/v2/photos", status_code=201, tags=["photos"])
    async def photo_upload(request: Request, who: PhotoKeeper) -> Photo:
        """A multipart form: `file` (JPEG, PNG or WebP), and optionally `text`, `taken_on` (YYYY-MM-DD) and
        `cats` (a cat's id; repeat it for more). With no `taken_on`, the day the file says it was taken, else
        today."""
        # Read here, not declared as parameters: FastAPI would take in the whole body before checking the pass.
        async with request.form(max_files=1, max_fields=CATS_MAX + 2, max_part_size=64 * 1024) as form:
            sent = form.get("file")
            if not isinstance(sent, UploadFile):
                raise invalid(["body", "file"], "a file is required")
            if (sent.size or 0) > UPLOAD_MAX:
                raise ApiError(413, "too_large", f"A photo may be at most {UPLOAD_MAX // 1024 // 1024} MB.")
            data = await sent.read()
            raw_day = str(form.get("taken_on") or "")
            try:
                asked = date.fromisoformat(raw_day) if raw_day else None
            except ValueError:
                raise invalid(["body", "taken_on"], "must be YYYY-MM-DD") from None
            try:
                words = clean(str(form.get("text") or ""))
                cat_ids = [int(str(c)) for c in form.getlist("cats")]
            except ValueError:
                raise invalid(["body"], "text or cats can't be read") from None
        if len(words) > TEXT_MAX:
            raise invalid(["body", "text"], f"at most {TEXT_MAX} characters")
        if not all(1 <= c <= BIGINT_MAX for c in cat_ids):
            raise invalid(["body", "cats"], "there is no such cat")
        if asked:
            check_day(asked)
        try:
            async with resizing:
                saved = await asyncio.to_thread(images.save, data, folder)
        except images.BadImageError as exc:
            raise ApiError(422, "bad_image", str(exc)) from None
        from_file = saved.taken_on if saved.taken_on and saved.taken_on <= today() else None
        try:
            async with db.begin() as conn:
                photo_id = await conn.scalar(
                    insert(photos)
                    .values(
                        key=saved.key,
                        text=words,
                        taken_on=asked or from_file or today(),
                        width=saved.width,
                        height=saved.height,
                        created_at=clock(),
                        added_by=who.user.id,
                    )
                    .returning(photos.c.id)
                )
                assert photo_id is not None
                await tag(conn, photo_id, cat_ids)
                photo = await one_photo(conn, photo_id, {})
                await who.did(conn, "photo.create", target("photo", photo_id), after=photo_facts(photo, photo.cats))
        except BaseException:
            images.delete(folder, saved.key)
            raise
        log.info("photo.added", photo=photo_id)
        return photo

    @app.patch("/api/v2/photos/{photo_id}", tags=["photos"])
    async def photo_edit(photo_id: PathId, body: PhotoPatch, who: PhotoKeeper, conn: WriteConn) -> Photo:
        """Changes the fields sent and leaves the rest."""
        changes: dict[str, Any] = body.model_dump(exclude_unset=True, exclude={"cats"})
        if "taken_on" in changes:
            check_day(body.taken_on)
        counts = await vex_auth.counts()  # asked before the row is locked: it can take a while
        _, old = await locked_theirs(conn, photo_id, who)
        if changes:
            await conn.execute(update(photos).where(photos.c.id == photo_id).values(**changes))
        if "cats" in body.model_fields_set:
            await tag(conn, photo_id, body.cats)
        photo = await one_photo(conn, photo_id, counts)
        await who.changed(conn, "photo.update", target("photo", photo_id), old, photo_facts(photo, photo.cats))
        return photo

    @app.delete("/api/v2/photos/{photo_id}", status_code=204, tags=["photos"])
    async def photo_delete(photo_id: PathId, who: PhotoKeeper) -> None:
        """The picture, its likes and its comments. Copies already cached last up to a day."""
        async with db.begin() as conn:
            row, old = await locked_theirs(conn, photo_id, who)
            await conn.execute(delete(photos).where(photos.c.id == photo_id))
            await who.did(conn, "photo.delete", target("photo", photo_id), before=old)
        images.delete(folder, row.key)
        log.info("photo.deleted", photo=photo_id)
        try:
            await vex_auth.clear(photo_id)
        except AuthError as exc:
            # Harmless: ids are never used again, so nothing shows them.
            log.warning("photo.social_left", photo=photo_id, error=str(exc))

    # ── cats ──────────────────────────────────────────────────────────────────

    @app.get("/api/v2/cats", tags=["cats"])
    async def cats_index(conn: ReadConn) -> CatPage:
        return CatPage(items=await cats_json(conn))

    @app.get("/api/v2/cats/{slug}", tags=["cats"])
    async def cat_get(slug: str, conn: ReadConn) -> Cat:
        return await one_cat(conn, slug)

    taken = ApiError(409, "slug_taken", "Another cat has that address.")

    @app.post("/api/v2/cats", status_code=201, tags=["cats"])
    async def cat_add(body: CatIn, who: CatKeeper, conn: WriteConn) -> Cat:
        slug = body.slug or slugify(body.name)
        if not slug:
            raise invalid(["body", "slug"], "this name needs an address in Latin letters or digits")
        try:
            await conn.execute(
                insert(cats).values(
                    slug=slug,
                    name=body.name,
                    born=check_born(body.born),
                    description=body.description,
                    created_at=clock(),
                )
            )
        except IntegrityError:
            raise taken from None
        cat = await one_cat(conn, slug)
        await who.did(conn, "cat.create", target("cat", slug), after=cat_facts(cat))
        return cat

    @app.patch("/api/v2/cats/{slug}", tags=["cats"])
    async def cat_edit(slug: str, body: CatPatch, who: CatKeeper, conn: WriteConn) -> Cat:
        """Changes the fields sent. A new name keeps the address, so shared links go on working; send `slug`
        to change it too."""
        changes: dict[str, Any] = body.model_dump(exclude_unset=True)
        row = await cat_row(conn, slug, lock=True)
        cat_id, old = row.id, cat_facts(row)
        if "born" in changes:
            changes["born"] = check_born(body.born)
        if body.portrait_id is not None:
            theirs = select(photo_cats).where(photo_cats.c.cat_id == cat_id, photo_cats.c.photo_id == body.portrait_id)
            if (await conn.execute(theirs)).first() is None:
                raise invalid(["body", "portrait_id"], "that isn't a photo of this cat")
        if changes:
            try:
                await conn.execute(update(cats).where(cats.c.id == cat_id).values(**changes))
            except IntegrityError:
                raise taken from None
        cat = await one_cat(conn, changes.get("slug", slug))
        await who.changed(conn, "cat.update", target("cat", slug), old, cat_facts(cat))
        return cat

    @app.delete("/api/v2/cats/{slug}", status_code=204, tags=["cats"])
    async def cat_delete(slug: str, who: Owner, conn: WriteConn) -> None:
        """The cat and its tags. Its photos stay."""
        old = cat_facts(await cat_row(conn, slug))
        await conn.execute(delete(cats).where(cats.c.slug == slug))
        await who.did(conn, "cat.delete", target("cat", slug), before=old)

    # ── people, comments and the audit log ────────────────────────────────────

    def person_json(user_id: str, held: Held | None) -> Person:
        held = held or Held(user_id, None)
        may_do = {p: p in held.permissions for p in PERMISSIONS}
        return Person(id=user_id, login=held.login, comment=held.comment, **may_do)

    @app.get("/api/v2/people", tags=["people"])
    async def people_index(_: Moderator, conn: ReadConn) -> PersonPage:
        """Everyone who may do more, or less, than anyone can, and the owners."""
        held = await people_now(fresh=True)
        wanted = select(names.c.id, names.c.login).where(names.c.id.in_(settings.owners))
        logins = {r.id: r.login for r in await conn.execute(wanted)}
        return PersonPage(
            items=[person_json(i, p) for i, p in held.items() if i not in settings.owners],
            owners=[OwnerOut(id=i, login=logins.get(i)) for i in sorted(settings.owners)],
        )

    @app.put("/api/v2/people/{user_id}", tags=["people"])
    async def person_put(user_id: TwitchId, body: PersonIn, who: Moderator, conn: WriteConn) -> Person:
        """Sets all of it. Someone who may do just what anyone can is no longer listed."""
        if user_id in settings.owners:
            raise ApiError(403, "is_owner", "The owner can always do everything.")
        old = person_json(user_id, (await people_now(fresh=True)).get(user_id))
        new: Person = old.model_copy(update=body.model_dump())
        what = {*PERMISSIONS, "comment"}
        if not who.access.owner:
            if new.model_dump(include=set(PERMISSIONS)) != old.model_dump(include=set(PERMISSIONS)):
                raise ApiError(403, "not_allowed", "Only the owner can change that.")
            if old.moderate:
                raise ApiError(403, "not_allowed", "Only the owner can change a moderator.")
        login = body.login.lower()
        await who.changed(
            conn,
            "person.update",
            target("person", user_id),
            old.model_dump(include=what),
            new.model_dump(include=what),
            login=login,
        )
        # A moderator's change leaves the rest out, so it can't put back what an owner is taking away.
        given = [p for p in PERMISSIONS if getattr(new, p)] if who.access.owner else None
        try:  # last, so a failure here undoes the audit row
            await vex_auth.set_person(user_id, login, given, new.comment, who.user.id)
        except AuthError as exc:
            log.warning("person.update_failed", error=str(exc))
            raise auth_down from None
        new.login = login
        return new

    @app.delete("/api/v2/comments/{comment_id}", status_code=204, tags=["people"])
    async def comment_delete(comment_id: PathId, who: Moderator) -> None:
        try:
            photo_id = await vex_auth.remove_comment(comment_id)
        except AuthError as exc:
            log.warning("comment.delete_failed", error=str(exc))
            raise auth_down from None
        if photo_id is None:
            raise ApiError(404, "not_found", "There is no such comment.")
        # Whose it was isn't kept: vex-auth's "forget me" couldn't take it out of here.
        async with db.begin() as conn:
            await who.did(conn, "comment.delete", target("comment", comment_id), detail={"photo": photo_id})

    @asynccontextmanager
    async def raw_connection() -> AsyncIterator[Any]:
        async with db.connect() as conn:
            yield (await conn.get_raw_connection()).driver_connection

    app.include_router(audit_router(raw_connection, may("owner")), prefix="/api/v2")

    # ── pictures and pages ────────────────────────────────────────────────────

    @app.api_route("/photos/{name}", methods=["GET", "HEAD"], tags=["pages"])
    async def photo_file(name: str) -> Response:
        path = folder / name
        if not FILE_PATTERN.match(name) or not path.is_file():
            raise StarletteHTTPException(404)
        # A file never changes, but a deleted photo should leave the caches within a day.
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

    async def site_shell() -> str:
        nonlocal shell, shell_at
        if time.monotonic() - shell_at >= SHELL_SECONDS:
            shell_at = time.monotonic()
            try:
                resp = await web.get(settings.shell_url)
                resp.raise_for_status()
                if "</head>" not in resp.text:
                    raise ValueError("no </head> in it")
                shell = resp.text
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("shell.failed", error=str(exc) or type(exc).__name__)  # the last one still works
        if not shell:
            shell_at = float("-inf")  # nothing to show at all: ask again for the next visitor
            raise StarletteHTTPException(503, "The site can't be loaded right now. Try again in a minute.")
        return shell

    # Declared before a route's connection, so none is held while another server answers.
    Shell = Annotated[str, Depends(site_shell)]  # noqa: N806
    CountsNow = Annotated[dict[str, Counts] | None, Depends(vex_auth.counts)]  # noqa: N806

    def answer(page_html: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(page_html, status, headers={"Cache-Control": "no-cache"})

    def embed_image(shown: Any, alt: str) -> EmbedImage:
        return EmbedImage(settings.public_url + shown.url, shown.width, shown.height, alt)

    @app.api_route("/p/{photo_id}", methods=["GET", "HEAD"], response_class=HTMLResponse, tags=["pages"])
    async def photo_page(photo_id: str, html: Shell, counts: CountsNow, conn: ReadConn) -> Response:
        wanted = [int(photo_id)] if re.fullmatch(r"[1-9][0-9]{0,17}", photo_id) else []
        found = await photos_json(conn, wanted, counts)
        if not found:
            return answer(html, 404)  # the site draws its own "not found"
        photo = found[0]
        cat_names = " & ".join(c.name for c in photo.cats)
        told = counted(Counts(photo.likes or 0, photo.comments or 0))
        # The counts first: the end of a long text is what gets cut.
        embed = Embed(
            title=cat_names or settings.site_name,
            description=" · ".join([*told, shown_day(photo.taken_on), *([photo.text] if photo.text else [])]),
            url=f"{settings.public_url}/p/{photo.id}",
            site_name=settings.site_name,
            image=embed_image(photo, cat_names or "A cat"),
        )
        return answer(with_embed(html, embed))

    @app.api_route("/cats/{slug}", methods=["GET", "HEAD"], response_class=HTMLResponse, tags=["pages"])
    async def cat_page(slug: str, html: Shell, conn: ReadConn) -> Response:
        found = await cats_json(conn, slug)
        if not found:
            return answer(html, 404)
        cat = found[0]
        embed = Embed(
            title=cat.name,
            description=" · ".join(p for p in (cat.age, plain(cat.description)) if p),
            url=f"{settings.public_url}/cats/{cat.slug}",
            site_name=settings.site_name,
            image=embed_image(cat.portrait, cat.name) if cat.portrait else None,
        )
        return answer(with_embed(html, embed))

    return app


__all__ = ["create_app"]
