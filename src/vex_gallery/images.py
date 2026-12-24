"""An upload into the two JPEGs the site shows. Nothing else of the file is kept: no original, and none of its
metadata, which in a phone's photo says where it was taken."""

from __future__ import annotations

import io
import secrets
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError

LARGE, SMALL = 1600, 480  # the longest side, in pixels
PIXELS_MAX = 110_000_000  # decoded, this is about 330 MB of memory; a 108-megapixel phone photo still fits
FORMATS = ["JPEG", "PNG", "WEBP"]
Image.MAX_IMAGE_PIXELS = PIXELS_MAX  # Pillow's own guard: a warning past this, an error past twice it
EXIF_IFD, TAKEN = 0x8769, 0x9003  # DateTimeOriginal
EPOCH = date(1990, 1, 1)  # a camera whose clock was never set says something earlier


class BadImageError(Exception):
    """The file can't be used; the message says why, for people."""


@dataclass(frozen=True, slots=True)
class Saved:
    key: str
    width: int
    height: int
    taken_on: date | None  # from the file, when it says


def name_of(key: str, *, small: bool = False) -> str:
    return f"{key}{'-s' if small else ''}.jpg"


def path_of(folder: Path, key: str, *, small: bool = False) -> Path:
    return folder / name_of(key, small=small)


def taken_on(image: Image.Image) -> date | None:
    value = image.getexif().get_ifd(EXIF_IFD).get(TAKEN)
    try:
        found = datetime.strptime(str(value)[:10], "%Y:%m:%d").date()  # noqa: DTZ007 - a camera's local day
    except ValueError:
        return None
    return found if found >= EPOCH else None


def _srgb(image: Image.Image) -> Image.Image:
    """Phones save wider colours (Display P3) with a profile; without converting, dropping it would dull them."""
    profile = image.info.get("icc_profile")
    if profile and image.mode in ("RGB", "CMYK", "L"):
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(profile))
            done = ImageCms.profileToProfile(image, source, ImageCms.createProfile("sRGB"), outputMode="RGB")
            if done is not None:
                return done
        except (ImageCms.PyCMSError, OSError):
            pass  # a broken profile: take the colours as they are
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        seen = image.convert("RGBA")
        flat = Image.new("RGB", seen.size, "white")
        flat.paste(seen, mask=seen.getchannel("A"))
        return flat
    return image.convert("RGB")


def save(data: bytes, folder: Path) -> Saved:
    """Writes the two sizes of the picture in `data` into `folder`. Slow: run it in a thread."""
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as opened:
            if opened.width * opened.height > PIXELS_MAX:
                raise BadImageError(f"The picture is over {PIXELS_MAX // 1_000_000} megapixels.")
            when = taken_on(opened)
            opened.draft("RGB", (LARGE, LARGE))  # a JPEG decodes straight to the next size up
            opened.load()
            ImageOps.exif_transpose(opened, in_place=True)  # no second full-size copy
            image = _srgb(opened)
            image.thumbnail((LARGE, LARGE), Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, Image.DecompressionBombError):
        raise BadImageError("Only JPEG, PNG and WebP pictures can be uploaded.") from None
    except (OSError, ValueError, SyntaxError) as exc:  # what Pillow raises for a damaged file
        raise BadImageError("The picture is damaged or incomplete.") from exc
    image.info.clear()  # Pillow would write a JPEG's comment back out
    folder.mkdir(parents=True, exist_ok=True)
    key = secrets.token_hex(16)
    small = image.copy()
    small.thumbnail((SMALL, SMALL), Image.Resampling.LANCZOS)
    try:
        for picture, is_small in ((image, False), (small, True)):
            picture.save(path_of(folder, key, small=is_small), "JPEG", quality=85, optimize=True, progressive=True)
    except OSError:
        delete(folder, key)
        raise
    return Saved(key, image.width, image.height, when)


def delete(folder: Path, key: str) -> None:
    for small in (False, True):
        path_of(folder, key, small=small).unlink(missing_ok=True)
