"""The tables, and the migrations that make them. The Alembic revisions in `migrations/versions` own the schema
and run as their own step (`vex-gallery db upgrade`); the tables here must match what they create."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    create_engine,
)

MIGRATIONS = Path(__file__).parent / "migrations"

metadata = MetaData()

photos = Table(
    "photos",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("key", Text, nullable=False, unique=True),  # names its files, see images.py
    Column("text", Text, nullable=False),
    Column("taken_on", Date, nullable=False),  # the day it is shown under, which the owner may set to any past day
    Column("width", Integer, nullable=False),
    Column("height", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("added_by", Text),  # a Twitch user id; null: the owner, from before others could upload
    Index("photos_taken_on", "taken_on", "id"),
)

cats = Table(
    "cats",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("slug", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("born", Text),  # YYYY, YYYY-MM or YYYY-MM-DD: as much as is known
    Column("description", Text, nullable=False),
    Column("portrait_id", BigInteger, ForeignKey("photos.id", ondelete="SET NULL")),  # null: the cat's newest photo
    Column("created_at", DateTime(timezone=True), nullable=False),
)

photo_cats = Table(
    "photo_cats",
    metadata,
    Column("photo_id", BigInteger, ForeignKey("photos.id", ondelete="CASCADE"), nullable=False),
    Column("cat_id", BigInteger, ForeignKey("cats.id", ondelete="CASCADE"), nullable=False),
    PrimaryKeyConstraint("photo_id", "cat_id"),
    Index("photo_cats_cat_id", "cat_id"),
)


# What people other than the owners may do. Someone without a row may comment, and nothing else here.
people = Table(
    "people",
    metadata,
    Column("id", Text, primary_key=True),  # the Twitch user id
    Column("login", Text, nullable=False),
    Column("upload", Boolean, nullable=False),
    Column("cats", Boolean, nullable=False),
    Column("moderate", Boolean, nullable=False),
    Column("comment", Boolean, nullable=False),  # vex-auth has the same list, and is what refuses a comment
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# The Twitch names of those who change things here, as of their last pass: photos show who added them.
names = Table(
    "names",
    metadata,
    Column("id", Text, primary_key=True),
    Column("login", Text, nullable=False),
    Column("display_name", Text, nullable=False),
)

# `audit_log` is vex-platform's (vex_platform.audit).


def alembic_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))  # ConfigParser interpolation
    return cfg


def upgrade(url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(url), revision)


def downgrade(url: str, revision: str) -> None:
    command.downgrade(alembic_config(url), revision)


def current(url: str) -> tuple[str | None, str | None]:
    """(the database's revision, the newest revision this code knows)."""
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            found = MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()
    return found, ScriptDirectory.from_config(alembic_config(url)).get_current_head()
