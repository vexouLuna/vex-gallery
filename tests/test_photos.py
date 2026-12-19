from __future__ import annotations

import io
from datetime import timedelta
from typing import Any

import pytest
from PIL import Image, ImageCms, PngImagePlugin

from tests.conftest import Gallery, code, jpeg
from vex_gallery.images import LARGE, SMALL


def exif(taken: str | None = None, orientation: int | None = None) -> Image.Exif:
    found = Image.Exif()
    found[0x010F] = "SecretPhoneMaker"
    if orientation:
        found[0x0112] = orientation
    if taken:
        found.get_ifd(0x8769)[0x9003] = taken
    gps = found.get_ifd(0x8825)
    gps[1], gps[2], gps[3], gps[4] = "S", (23.0, 33.0, 1.0), "W", (46.0, 38.0, 2.0)
    return found


async def files_of(g: Gallery, photo: dict[str, Any]) -> list[bytes]:
    out = []
    for url in (photo["url"], photo["small_url"]):
        got = await g.http.get(url)
        assert (got.status_code, got.headers["content-type"]) == (200, "image/jpeg")
        out.append(got.content)
    return out


async def test_nothing_of_the_files_metadata_is_kept(g: Gallery) -> None:
    xmp = b"<x:xmpmeta>secret place</x:xmpmeta>"
    data = jpeg((2000, 1000), exif=exif("2020:05:06 07:08:09"), comment=b"secret comment", xmp=xmp)
    assert b"secret comment" in data and b"secret place" in data  # so the test would notice
    got = await g.upload(data)
    photo = got.json()
    assert (got.status_code, photo["width"], photo["height"]) == (201, LARGE, LARGE // 2)
    for content, longest in zip(await files_of(g, photo), (LARGE, SMALL), strict=True):
        assert b"secret" not in content.lower()
        with Image.open(io.BytesIO(content)) as image:
            assert max(image.size) == longest
            assert not image.getexif()
            assert set(image.info) <= {
                "jfif",
                "jfif_version",
                "jfif_unit",
                "jfif_density",
                "progressive",
                "progression",
            }
    assert len(list(g.folder.iterdir())) == 2  # no original


async def test_a_sideways_photo_is_turned_upright(g: Gallery) -> None:
    photo = (await g.upload(jpeg((60, 40), exif=exif(orientation=6)))).json()
    assert (photo["width"], photo["height"]) == (40, 60)


async def test_colours_are_converted_before_their_profile_goes(g: Gallery) -> None:
    # A profile with red and blue swapped: ignoring it would leave the picture orange.
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    swapped = profile.replace(b"rXYZ", b"tmp!").replace(b"bXYZ", b"rXYZ").replace(b"tmp!", b"bXYZ")
    assert swapped != profile
    photo = (await g.upload(jpeg(icc_profile=swapped))).json()
    with Image.open(io.BytesIO((await files_of(g, photo))[0])) as image:
        pixel = image.convert("RGB").getpixel((5, 5))
        assert isinstance(pixel, tuple)
        assert all(abs(a - b) <= 8 for a, b in zip(pixel, (0, 165, 255), strict=True)), pixel


async def test_transparent_png_and_webp(g: Gallery) -> None:
    for kind in ("PNG", "WEBP"):
        out = io.BytesIO()
        Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(out, kind)
        photo = (await g.upload(out.getvalue())).json()
        with Image.open(io.BytesIO((await files_of(g, photo))[0])) as image:
            assert image.convert("RGB").getpixel((5, 5)) == (255, 255, 255)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not a picture",
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        jpeg((400, 300))[:900],
        b"GIF89a" + bytes(20),
    ],
)
async def test_bad_files(g: Gallery, data: bytes) -> None:
    assert code(await g.upload(data)) == (422, "bad_image")
    assert not g.folder.exists() or not list(g.folder.iterdir())


async def test_a_picture_with_too_many_pixels_is_refused_unread(g: Gallery) -> None:
    out = io.BytesIO()
    Image.new("1", (12_000, 10_000)).save(out, "PNG", pnginfo=PngImagePlugin.PngInfo())
    got = await g.upload(out.getvalue())
    assert code(got) == (422, "bad_image")
    assert "megapixels" in got.json()["detail"]


async def test_the_day_is_the_one_given_then_the_files_then_today(g: Gallery) -> None:
    dated = jpeg(exif=exif("2020:05:06 23:59:59"))
    assert (await g.upload(dated, taken_on="2019-01-02")).json()["taken_on"] == "2019-01-02"
    assert (await g.upload(dated)).json()["taken_on"] == "2020-05-06"
    assert (await g.upload()).json()["taken_on"] == "2026-12-19"  # the 20th in UTC
    for wrong in ("0000:00:00 00:00:00", "1980:01:01 00:00:00", "2031:01:01 00:00:00"):  # a clock never set
        assert (await g.upload(jpeg(exif=exif(wrong)))).json()["taken_on"] == "2026-12-19"
    assert (await g.upload(taken_on="2026-12-21")).status_code == 422
    assert (await g.upload(taken_on="yesterday")).status_code == 422


async def test_only_who_may_writes(g: Gallery) -> None:
    photo = await g.add()
    viewer = await g.http.post("/api/v2/session", json={"code": "viewer-code"})
    assert code(viewer) == (403, "not_allowed")
    assert code(await g.http.post("/api/v2/session", json={"code": "owner-code"})) == (400, "invalid_code")  # used
    token = g.owner["Authorization"].removeprefix("Bearer ")
    user, login, expires, signature = token.split(".")
    for bad in (
        "",
        "x",
        f"{user}.{expires}.{signature}",
        f"77.{login}.{expires}.{signature}",
        f"{user}.{login}.{int(expires) + 9999}.{signature}",
    ):
        g.owner = {"Authorization": f"Bearer {bad}"}
        assert code(await g.upload()) == (401, "unauthenticated")
    for method, path in (
        ("PATCH", f"/api/v2/photos/{photo}"),
        ("DELETE", f"/api/v2/photos/{photo}"),
        ("POST", "/api/v2/cats"),
        ("PATCH", "/api/v2/cats/x"),
        ("DELETE", "/api/v2/cats/x"),
    ):
        assert code(await g.http.request(method, path, json={})) == (401, "unauthenticated"), path
    g.owner = {"Authorization": f"Bearer {token}"}
    assert (await g.upload()).status_code == 201
    g.now += timedelta(hours=1)
    assert code(await g.upload()) == (401, "unauthenticated")


async def test_sign_in_while_vex_auth_is_down_and_too_often(g: Gallery) -> None:
    g.auth.down = True
    assert code(await g.http.post("/api/v2/session", json={"code": "c"})) == (503, "unavailable")
    g.auth.down = False
    got = [(await g.http.post("/api/v2/session", json={"code": "c"})).status_code for _ in range(19)]
    assert got == [400] * 18 + [429]


async def test_edit_and_delete(g: Gallery) -> None:
    mochi = await g.cat("Mochi")
    photo = await g.add(text=" hi\r\nthere\x07 ", cats=[mochi])
    path = f"/api/v2/photos/{photo}"
    got = (await g.http.get(path)).json()
    assert (got["text"], got["cats"]) == ("hi\nthere", [{"id": mochi, "slug": "mochi", "name": "Mochi"}])
    edited = await g.http.patch(path, headers=g.owner, json={"taken_on": "2021-02-03"})
    assert (edited.json()["taken_on"], edited.json()["text"], len(edited.json()["cats"])) == (
        "2021-02-03",
        "hi\nthere",
        1,
    )
    edited = await g.http.patch(path, headers=g.owner, json={"text": "", "cats": []})
    assert (edited.json()["text"], edited.json()["cats"]) == ("", [])
    for bad in ({"cats": [999]}, {"taken_on": "2030-01-01"}, {"titel": "x"}, {"text": None}, {"text": "x" * 2001}):
        assert code(await g.http.patch(path, headers=g.owner, json=bad)) == (422, "invalid"), bad
    assert (await g.upload(cats=[999])).status_code == 422
    assert len(list(g.folder.iterdir())) == 2  # the refused upload left nothing behind

    assert (await g.http.delete(path, headers=g.owner)).status_code == 204
    assert g.auth.cleared == [str(photo)]
    assert not list(g.folder.iterdir())
    assert code(await g.http.get(path)) == (404, "not_found")
    assert code(await g.http.delete(path, headers=g.owner)) == (404, "not_found")


async def test_a_photo_is_deleted_even_if_vex_auth_is_down(g: Gallery) -> None:
    photo = await g.add()
    g.auth.down = True
    assert (await g.http.delete(f"/api/v2/photos/{photo}", headers=g.owner)).status_code == 204


async def test_files_outside_the_folder_are_not_served(g: Gallery) -> None:
    (g.folder.parent / "secret.jpg").write_bytes(b"x")
    for name in ("..%2Fsecret.jpg", "%2e%2e/secret.jpg", "secret.jpg", "0" * 32 + ".jpg"):
        assert (await g.http.get(f"/photos/{name}")).status_code == 404
