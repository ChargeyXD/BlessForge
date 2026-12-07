"""The database: Postgres in production, SQLite when nothing else is set.

`DATABASE_URL` names it (`postgresql+asyncpg://user:pass@host/db`). Left
blank, BlessForge falls back to a SQLite file under STATE_DIR so a node-less
dev run and the offline tests work with nothing installed -- the shipped
compose files always set a Postgres URL, and `/api/health` says which one is
in use so the fallback can never be mistaken for production.

The schema is owned by Alembic (`alembic/`). `init()` runs every migration
up to head on start, inside the app, so an upgrade is "pull the new image".

    from app import db
    async with db.session() as s:
        ...
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import pathlib
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (AsyncEngine, AsyncSession,
                                    async_sessionmaker, create_async_engine)

from app import config

log = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).resolve().parents[2]

_engine: AsyncEngine | None = None
_maker: async_sessionmaker[AsyncSession] | None = None
_url: str | None = None
_ready = False
_init_lock = asyncio.Lock()


# The largest id a row can have (Postgres INTEGER). A larger number names no
# row; where one is read from a request it is refused before a query sees it.
ID_MAX = 2 ** 31 - 1

# What Postgres says when it refuses a value for what it is (SQLSTATE class
# 22, "data exception"): 22000 is also what the driver says before sending a
# number that does not fit its column or text that is not Unicode.
_VALUE_STATES = frozenset({
    "22000",        # the driver: a number out of its column's range, half a character
    "22001",        # text longer than its column
    "22003",        # a number out of range
    "22007", "22008",   # not a date, a date out of range
    "22021",        # a character the encoding has no place for (a NUL byte)
    "22P02",        # text that is not the type asked for
    "22P05",        # a character that cannot be stored
})


def refused_value(exc: BaseException) -> bool:
    """Whether `exc` is the database, or its driver, refusing a VALUE for
    what it is: a number too large for its column, text with a NUL byte or
    half a character in it. No query of ours makes such a value, so it came
    in with a request, and that request is answered 400 rather than 500
    (app/main.py). Anything else the database says -- a constraint, a broken
    query, a lost connection -- is not this, and stays an error.

    SQLite refuses fewer things than Postgres and says so differently: its
    driver raises OverflowError and UnicodeEncodeError themselves.
    """
    if isinstance(exc, (OverflowError, UnicodeEncodeError)):
        return True
    if isinstance(exc, DBAPIError):
        orig = exc.orig
        state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        return str(state or "") in _VALUE_STATES \
            or isinstance(orig, (OverflowError, UnicodeEncodeError))
    return False


def default_url() -> str:
    if config.DATABASE_URL:
        return config.DATABASE_URL
    path = config.STATE_DIR / "blessforge.db"
    return f"sqlite+aiosqlite:///{path.as_posix()}"


def url() -> str:
    return _url or default_url()


def dialect() -> str:
    """"postgresql" or "sqlite"."""
    return url().split("+", 1)[0].split(":", 1)[0]


def redacted_url() -> str:
    """The URL with any password removed, for logs and the health check."""
    u = url()
    if "@" in u and "://" in u:
        scheme, rest = u.split("://", 1)
        creds, host = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"
    return u


def configure(database_url: str | None = None) -> None:
    """Create the engine. Idempotent for the same URL; replaces it otherwise."""
    global _engine, _maker, _url, _ready
    wanted = database_url or default_url()
    if _engine is not None and wanted == _url:
        return
    _url = wanted
    _ready = False
    kwargs: dict = {"pool_pre_ping": True}
    if wanted.startswith("sqlite"):
        pathlib.Path(wanted.split("///", 1)[-1]).parent.mkdir(parents=True,
                                                             exist_ok=True)
    else:
        kwargs.update(pool_size=10, max_overflow=10)
    _engine = create_async_engine(wanted, **kwargs)
    if wanted.startswith("sqlite"):
        @event.listens_for(_engine.sync_engine, "connect")
        def _sqlite_pragmas(conn, _record):      # pragma: no cover - driver hook
            cur = conn.cursor()
            # SQLite ignores foreign keys unless asked, and its default
            # journal makes a reader wait on every writer.
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.close()
    _maker = async_sessionmaker(_engine, expire_on_commit=False)


def engine() -> AsyncEngine:
    if _engine is None:
        configure()
    assert _engine is not None
    return _engine


@asynccontextmanager
async def session() -> AsyncIterator[AsyncSession]:
    """A session that commits on success and rolls back on any error."""
    if not _ready:
        await init()
    assert _maker is not None
    async with _maker() as s:
        try:
            yield s
            await s.commit()
        except BaseException:
            await s.rollback()
            raise


def _alembic_config(connection=None):
    from alembic.config import Config
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.attributes["connection"] = connection
    return cfg


def _upgrade(connection) -> None:
    from alembic import command
    command.upgrade(_alembic_config(connection), "head")


# Held for the length of a migration, so the panel and the worker -- which
# both migrate on start, at the same moment on a fresh install -- take turns.
# Racing, one crashed creating alembic_version beside the other, Docker
# restarted it, and `docker compose up --wait` (how CasaOS installs) caught
# the restart and failed the install with "container is unhealthy".
MIGRATE_LOCK = 0x426C657373467267     # "BlessFrg"


@asynccontextmanager
async def _sqlite_turn() -> AsyncIterator[None]:
    """SQLite has no advisory lock, and its DDL runs outside a transaction,
    so two processes migrating one new file both create the first table and
    one dies ("table ... already exists"). A lock file beside the database
    makes them take turns, as the advisory lock does on Postgres. Both
    processes are on one machine (a SQLite file has to be)."""
    u = url()
    path = u.split("///", 1)[1].split("?", 1)[0] if "///" in u else ""
    try:
        import fcntl
    except ImportError:                       # pragma: no cover - not POSIX
        fcntl = None
    if dialect() != "sqlite" or not path or path.startswith(":memory:") or fcntl is None:
        yield
        return
    fd = os.open(path + ".migrate.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        await asyncio.to_thread(fcntl.flock, fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)                          # closing lets the lock go


async def migrate() -> None:
    """Run every migration up to head, on this app's own connection. One
    process at a time: the second finds nothing left to do."""
    async with _sqlite_turn():
        async with engine().begin() as conn:
            if dialect() == "postgresql":
                await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                                   {"key": MIGRATE_LOCK})
            await conn.run_sync(_upgrade)


async def init(database_url: str | None = None) -> None:
    """Configure, migrate, and mark ready. Safe to call more than once."""
    global _ready
    async with _init_lock:
        configure(database_url)
        if _ready:
            return
        try:
            await migrate()
        except Exception as e:
            if "password authentication failed" in str(e):
                log.error(
                    "The database refused the password. Postgres keeps the "
                    "password it was first created with, so POSTGRES_PASSWORD "
                    "has to be the same value on the postgres service, the "
                    "panel (blessforge) and the worker -- set all three to "
                    "the original password, or reset it inside Postgres.")
            raise
        _ready = True
        log.info("database ready: %s", redacted_url())


async def dispose() -> None:
    """Close every pooled connection -- a test's "restart", or shutdown."""
    global _engine, _maker, _ready, _url
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _maker = None
    _ready = False
    _url = None


async def ping() -> dict:
    """For the health check: which database, and is it answering."""
    try:
        async with engine().connect() as conn:
            await conn.execute(text("select 1"))
        return {"ok": True, "dialect": dialect(), "url": redacted_url(),
                "production_ready": dialect() == "postgresql"}
    except Exception as e:      # noqa: BLE001 -- reported, not raised
        return {"ok": False, "dialect": dialect(), "url": redacted_url(),
                "error": str(e)[:300]}


# --- time at the boundary ------------------------------------------------------
#
# The app and the front end speak epoch seconds; the database speaks
# timezone-aware timestamps. These two are the only place the two meet.


def epoch(value: dt.datetime | None) -> float | None:
    if value is None:
        return None
    if value.tzinfo is None:            # SQLite returns naive; it was UTC
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.timestamp()


def from_epoch(value: float | int | None) -> dt.datetime | None:
    if not value:
        return None
    return dt.datetime.fromtimestamp(float(value), tz=dt.timezone.utc)
