"""The HTTP service.

Anyone:
  GET  /api/v2/photos?sort=&cat=&ids=&cursor=   the album
  GET  /api/v2/photos/{id}                      one photo, with the ids before and after it by day
  GET  /api/v2/cats, /api/v2/cats/{slug}        the cats
  GET  /photos/{file}                           the pictures themselves
  GET  /p/{id}, /cats/{slug}                    the site's index.html with that page's link preview

The owners (GALLERY_OWNER_IDS), with the pass POST /api/v2/session {code} gives as a Bearer token:
  POST, PATCH and DELETE on photos and cats

JSON follows .conventions/API.md, through vex_platform.api. Likes and comments are vex-auth's: the site reads and
writes them there, and this service only asks it for their counts.
"""

import asyncio
import re
import secrets
import time
import unicodedata
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

import httpx
import structlog
from fastapi import Depends, FastAPI, Path, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import AfterValidator, Field
from sqlalchemy import delete, func, insert, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import distinct_on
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
from vex_platform.embeds import Embed, EmbedImage, with_embed

from vex_gallery import __version__, born, images
from vex_gallery.auth import AuthError, Counts, Passes, VexAuth
from vex_gallery.config import Settings
from vex_gallery.db import cats, photo_cats, photos
from vex_gallery.order import Entry, Sort, is_key, page

log = structlog.get_logger(__name__)

UPLOAD_MAX = 40 * 1024 * 1024  # bytes
TEXT_MAX, NAME_MAX, SLUG_MAX, CATS_MAX = 2000, 60, 60, 20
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


def slugify(name: str) -> str:
    """ "Señor Bigodes" → "senor-bigodes"; empty for a name with no Latin letters or digits."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[:SLUG_MAX].strip("-")


Text = Annotated[str, AfterValidator(clean), Field(max_length=TEXT_MAX)]
Name = Annotated[str, AfterValidator(clean), AfterValidator(lambda v: " ".join(v.split()))]
Slug = Annotated[str, Field(pattern=SLUG_PATTERN, max_length=SLUG_MAX)]
Id = Annotated[int, Field(ge=1, le=BIGINT_MAX)]
PathId = Annotated[int, Path(ge=1, le=BIGINT_MAX)]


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


class Photo(Picture):
    id: int
    text: str
    taken_on: date
    cats: list[CatRef]
    likes: int | None = Field(description="Up to 15 seconds old; null while vex-auth can't be asked")
    comments: int | None
    created_at: UtcDatetime


class PhotoDetail(Photo):
    newer_id: int | None = Field(description="The next photo by day, whatever sort the album has")
    older_id: int | None


class Cat(CatRef):
    born: str | None = Field(description="YYYY, YYYY-MM or YYYY-MM-DD")
    age: str | None = Field(description='In words: "3 years, 2 months", "about 3 years"')
    description: str
    portrait: Picture | None = Field(description="The one chosen, or else the cat's newest photo")
    portrait_id: int | None = Field(description="The one chosen; null when none was")
    photos: int


class CatPage(ApiModel):
    items: list[Cat]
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
    description: Text = ""


class CatPatch(ApiModel):
    name: Name = Field("", min_length=1, max_length=NAME_MAX)
    slug: Slug = ""
    born: str | None = None
    description: Text = ""
    portrait_id: Id | None = None


class Health(ApiModel):
    ok: bool
    version: str


# ── the service ───────────────────────────────────────────────────────────────


def invalid(loc: list[str], message: str) -> ApiError:
    errors = [{"loc": loc, "msg": message, "type": "value_error"}]
    return ApiError(422, "invalid", "The request did not validate.", errors=errors)


def shown_day(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def counted(counts: Counts) -> list[str]:
    """What a link preview says about them: nothing about nothing."""
    likes = [f"♥ {counts.likes}"] if counts.likes else []
    return likes + ([f"{counts.comments} comment{'' if counts.comments == 1 else 's'}"] if counts.comments else [])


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

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if auth is None:
            await vex_auth.aclose()
        if site is None:
            await web.aclose()
        if engine is None:
            await db.dispose()

    app = FastAPI(title="vex-gallery", version=__version__, lifespan=lifespan)
    install_error_handlers(app)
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

    async def owner(request: Request) -> str:
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        user_id = passes.read(value) if scheme.lower() == "bearer" else None
        if user_id is None:
            raise ApiError(401, "unauthenticated", "Sign in to upload or edit.")
        if user_id not in settings.owners:
            raise ApiError(403, "not_owner", "Only the owner can do that.")
        return user_id

    owners_only = [Depends(owner)]

    # ── shapes ────────────────────────────────────────────────────────────────

    def picture(row: Any) -> dict[str, Any]:
        return {
            "url": f"/photos/{row.key}.jpg",
            "small_url": f"/photos/{row.key}-s.jpg",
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
                    **picture(row),
                )
            )
        return out

    async def one_photo(conn: AsyncConnection, photo_id: int, counts: dict[str, Counts] | None) -> Photo:
        found = await photos_json(conn, [photo_id], counts)
        if not found:
            raise ApiError(404, "not_found", "There is no such photo.")
        return found[0]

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

    # ── the owner's side ──────────────────────────────────────────────────────

    @app.post("/api/v2/session", tags=["owner"])
    async def session(body: SessionIn) -> SessionOut:
        """A pass to upload and edit, for a one-time code from vex-auth's `POST /v2/codes`."""
        now = time.monotonic()
        tried[:] = [t for t in tried if now - t < 60]
        if len(tried) >= SESSIONS_A_MINUTE:
            raise ApiError(429, "rate_limited", "Too many sign-ins. Wait a minute, then try again.")
        tried.append(now)
        try:
            user_id = await vex_auth.redeem(body.code)
        except AuthError as exc:
            log.warning("session.failed", error=str(exc))
            raise ApiError(503, "unavailable", "The sign-in service can't be reached. Try again.") from None
        if user_id is None:
            raise ApiError(400, "invalid_code", "The code is unknown, expired or already used.")
        if user_id not in settings.owners:
            raise ApiError(403, "not_owner", "Only the owner can do that.")
        token, expires = passes.issue(user_id)
        return SessionOut(token=token, expires_at=datetime.fromtimestamp(expires, UTC))

    @app.post("/api/v2/photos", status_code=201, dependencies=owners_only, tags=["owner"])
    async def photo_upload(request: Request) -> Photo:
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
                    )
                    .returning(photos.c.id)
                )
                assert photo_id is not None
                await tag(conn, photo_id, cat_ids)
                photo = await one_photo(conn, photo_id, {})
        except BaseException:
            images.delete(folder, saved.key)
            raise
        log.info("photo.added", photo=photo_id)
        return photo

    @app.patch("/api/v2/photos/{photo_id}", dependencies=owners_only, tags=["owner"])
    async def photo_edit(photo_id: PathId, body: PhotoPatch, conn: WriteConn) -> Photo:
        """Changes the fields sent and leaves the rest."""
        changes: dict[str, Any] = body.model_dump(exclude_unset=True, exclude={"cats"})
        if "taken_on" in changes:
            check_day(body.taken_on)
        if await conn.scalar(select(photos.c.id).where(photos.c.id == photo_id).with_for_update()) is None:
            raise ApiError(404, "not_found", "There is no such photo.")
        if changes:
            await conn.execute(update(photos).where(photos.c.id == photo_id).values(**changes))
        if "cats" in body.model_fields_set:
            await tag(conn, photo_id, body.cats)
        return await one_photo(conn, photo_id, await vex_auth.counts())

    @app.delete("/api/v2/photos/{photo_id}", status_code=204, dependencies=owners_only, tags=["owner"])
    async def photo_delete(photo_id: PathId) -> None:
        """The picture, its likes and its comments. Copies already cached last up to a day."""
        async with db.begin() as conn:
            key = await conn.scalar(delete(photos).where(photos.c.id == photo_id).returning(photos.c.key))
        if key is None:
            raise ApiError(404, "not_found", "There is no such photo.")
        images.delete(folder, key)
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

    @app.post("/api/v2/cats", status_code=201, dependencies=owners_only, tags=["owner"])
    async def cat_add(body: CatIn, conn: WriteConn) -> Cat:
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
        return await one_cat(conn, slug)

    @app.patch("/api/v2/cats/{slug}", dependencies=owners_only, tags=["owner"])
    async def cat_edit(slug: str, body: CatPatch, conn: WriteConn) -> Cat:
        """Changes the fields sent. A new name keeps the address, so shared links go on working; send `slug`
        to change it too."""
        changes: dict[str, Any] = body.model_dump(exclude_unset=True)
        cat_id = await conn.scalar(select(cats.c.id).where(cats.c.slug == slug).with_for_update())
        if cat_id is None:
            raise ApiError(404, "not_found", "There is no such cat.")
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
        return await one_cat(conn, changes.get("slug", slug))

    @app.delete("/api/v2/cats/{slug}", status_code=204, dependencies=owners_only, tags=["owner"])
    async def cat_delete(slug: str, conn: WriteConn) -> None:
        """The cat and its tags. Its photos stay."""
        if (await conn.execute(delete(cats).where(cats.c.slug == slug))).rowcount == 0:
            raise ApiError(404, "not_found", "There is no such cat.")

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

    def answer(page_html: str, status: int = 200) -> HTMLResponse:
        return HTMLResponse(page_html, status, headers={"Cache-Control": "no-cache"})

    def embed_image(shown: Any, alt: str) -> EmbedImage:
        return EmbedImage(settings.public_url + shown.url, shown.width, shown.height, alt)

    @app.api_route("/p/{photo_id}", methods=["GET", "HEAD"], response_class=HTMLResponse, tags=["pages"])
    async def photo_page(photo_id: str, conn: ReadConn) -> Response:
        html = await site_shell()
        counts = await vex_auth.counts()
        wanted = [int(photo_id)] if re.fullmatch(r"[1-9][0-9]{0,17}", photo_id) else []
        found = await photos_json(conn, wanted, counts)
        if not found:
            return answer(html, 404)  # the site draws its own "not found"
        photo = found[0]
        names = " & ".join(c.name for c in photo.cats)
        told = counted(Counts(photo.likes or 0, photo.comments or 0))
        # The counts first: the end of a long text is what gets cut.
        embed = Embed(
            title=names or settings.site_name,
            description=" · ".join([*told, shown_day(photo.taken_on), *([photo.text] if photo.text else [])]),
            url=f"{settings.public_url}/p/{photo.id}",
            site_name=settings.site_name,
            image=embed_image(photo, names or "A cat"),
        )
        return answer(with_embed(html, embed))

    @app.api_route("/cats/{slug}", methods=["GET", "HEAD"], response_class=HTMLResponse, tags=["pages"])
    async def cat_page(slug: str, conn: ReadConn) -> Response:
        html = await site_shell()
        found = await cats_json(conn, slug)
        if not found:
            return answer(html, 404)
        cat = found[0]
        embed = Embed(
            title=cat.name,
            description=" · ".join(p for p in (cat.age, cat.description) if p),
            url=f"{settings.public_url}/cats/{cat.slug}",
            site_name=settings.site_name,
            image=embed_image(cat.portrait, cat.name) if cat.portrait else None,
        )
        return answer(with_embed(html, embed))

    return app


__all__ = ["create_app"]
