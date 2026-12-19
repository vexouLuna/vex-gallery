"""Settings, from the environment (`GALLERY_*`) or from secrets files.

`.env.example` lists the settings and `secrets.example/` the secrets. A secret is a file named like its
variable, lowercased, in `/run/secrets` or `GALLERY_SECRETS_DIR`. A variable set in the environment wins.
"""

from __future__ import annotations

import os
from functools import cached_property
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SECRETS_DIR = Path(os.environ.get("GALLERY_SECRETS_DIR", "/run/secrets"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GALLERY_",
        env_file=".env",
        extra="ignore",
        secrets_dir=SECRETS_DIR if SECRETS_DIR.is_dir() else None,
    )

    database_url: str = "postgresql://postgres:dev@127.0.0.1:55434/vex_gallery"
    data_dir: Path = Path("data")  # the pictures
    # The site as people reach it: what link previews point at. No trailing slash.
    public_url: str = "http://localhost:5173"
    site_name: str = "cat pictures"
    # The site's built index.html, which /p/{id} and /cats/{slug} answer with their own preview tags in it.
    shell_url: str = "http://localhost:5173/index.html"
    # Twitch user ids, comma separated, that may upload and edit.
    owner_ids: str = ""
    # Decides which day "today" is, for a photo with no date and for ages.
    timezone: str = "UTC"
    # vex-auth: who is signed in, and the likes and comments. This service is one of its clients, with
    # `social_site` there the same as here and `auth_redirect_uri` its first redirect URI.
    auth_url: str = "http://127.0.0.1:8090"
    auth_client_id: str = "gallery"
    auth_client_secret: SecretStr = SecretStr("")
    auth_redirect_uri: str = "http://localhost:5173/"
    social_site: str = "cats"
    host: str = "0.0.0.0"
    port: int = 8091

    @field_validator("public_url", "auth_url")
    @classmethod
    def _no_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @cached_property
    def owners(self) -> frozenset[str]:
        return frozenset(i.strip() for i in self.owner_ids.split(",") if i.strip())

    @property
    def first_owner(self) -> str:
        """Who added the photos from before that was kept."""
        return self.owner_ids.split(",")[0].strip()

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def sqlalchemy_url(self) -> str:
        """The URL with the psycopg driver named, whatever form it was given in."""
        for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
            if self.database_url.startswith(prefix):
                return "postgresql+psycopg://" + self.database_url[len(prefix) :]
        return self.database_url
