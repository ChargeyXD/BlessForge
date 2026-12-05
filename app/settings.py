"""What the owner sets at the config address, and nowhere else.

A setting is a row in `settings`: a key and a value. This module is the
only thing that reads or writes that table, and it only knows the keys
declared in `SPECS` below, each with a type and bounds. So:

  * a key nobody declared cannot be written (a request cannot grow the
    table), and one left behind by an older version is not read;
  * a value is checked for its type and range when it is written AND when
    it is read back: a row that no longer fits its declaration reads as the
    default, it does not take a page down;
  * nothing here is a secret. Keys other services issue live in the vault
    (app/vault.py), sealed; what is here may be shown again in full.

The defaults are neutral on purpose. The business's own numbers (what a
discount may go down to, how long a late payer is given) are the owner's to
type into the config address and live only in the database. The repository
is public.

Reading is cheap and may be a few seconds stale (`peek`, for anything asked
on every page); writing is one transaction over every key in the request,
all or nothing (`write`).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app import db
from app.db.models import Setting, now as _utcnow


class SettingError(Exception):
    """Something the owner is allowed to be told."""

    def __init__(self, message: str, status: int = 400, key: str = ""):
        super().__init__(message)
        self.status = status
        self.key = key


@dataclass(frozen=True)
class Spec:
    key: str
    kind: str                       # bool | int | text | choice
    default: Any
    group: str
    label: str
    help: str = ""
    lo: int = 0
    hi: int = 0
    max_len: int = 0
    choices: tuple[str, ...] = ()
    pattern: str = ""               # for text: the whole value must match (or be empty)
    shape: str = ""                 # ...and what to say when it does not
    # Changing it needs a two-factor code in the request itself, not just an
    # unlocked session (app/unlock.py): the few switches that move money.
    code: bool = False


_SPECS = (
    # --- the shop ---------------------------------------------------------
    Spec("checkout.open", "bool", False, "shop", "Checkout is open",
         "Off, nobody can buy: the storefront shows the plans and says so."),
    Spec("discount.floor_pct", "int", 50, "shop",
         "The lowest a discount may bring a price to",
         "As a share of the list price, in percent. 100 allows no discount at all; "
         "0 allows giving a plan away.", lo=0, hi=100),
    # --- payments ---------------------------------------------------------
    Spec("stripe.mode", "choice", "test", "payments", "Stripe mode",
         "Test takes no real money. Live needs the live keys to be in place.",
         choices=("test", "live"), code=True),
    Spec("stripe.publishable.test", "text", "", "payments", "Publishable key, test",
         "Starts with pk_test_. Not a secret: the browser is given it.",
         max_len=200, pattern=r"pk_test_[A-Za-z0-9_]{8,190}",
         shape="a test publishable key starts with pk_test_."),
    Spec("stripe.publishable.live", "text", "", "payments", "Publishable key, live",
         "Starts with pk_live_. Not a secret: the browser is given it.",
         max_len=200, pattern=r"pk_live_[A-Za-z0-9_]{8,190}",
         shape="a live publishable key starts with pk_live_."),
    # --- tax --------------------------------------------------------------
    Spec("tax.collect", "bool", False, "tax", "Collect tax at checkout"),
    Spec("tax.inclusive", "bool", False, "tax", "Prices shown already include tax"),
    Spec("tax.country", "text", "", "tax", "Country the business is registered in",
         "Two letters, such as IN or DE. Empty until it is.", max_len=2,
         pattern=r"[A-Z]{2}", shape="that is two capital letters, such as IN."),
    Spec("tax.registration", "text", "", "tax", "Tax registration number",
         "Printed on invoices. Empty if there is none.", max_len=64),
    # --- a late payer -----------------------------------------------------
    Spec("timings.grace_days", "int", 3, "timings",
         "Days a failed payment is given before the server is suspended", lo=0, hi=60),
    Spec("timings.suspended_days", "int", 14, "timings",
         "Days a suspended server is kept before it is deleted", lo=1, hi=365),
    Spec("timings.warn_days", "int", 3, "timings",
         "Days before deletion that the last warning is sent",
         "Not more than the days a suspended server is kept.", lo=0, hi=30),
    # --- maintenance ------------------------------------------------------
    Spec("maintenance.on", "bool", False, "maintenance", "Maintenance mode",
         "A banner at the storefront and the console, and checkout is closed. "
         "Servers keep running."),
    Spec("maintenance.message", "text", "", "maintenance", "What the banner says",
         "One line. Empty shows a plain notice.", max_len=300),
)
SPECS: dict[str, Spec] = {spec.key: spec for spec in _SPECS}
GROUPS = ("shop", "payments", "tax", "timings", "maintenance")

# How stale `peek` may be. The owner's change is in the database at once;
# the other process (the storefront and the console run apart from config)
# sees it within this many seconds.
CACHE_SECONDS = 5.0

_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]")


def clean(key: str, value: Any) -> Any:
    """`value` as this key keeps it, or SettingError saying what is wrong."""
    spec = SPECS.get(str(key))
    if spec is None:
        raise SettingError("There is no such setting.", 404, str(key)[:64])

    def no(why: str) -> SettingError:
        return SettingError(f"{spec.label}: {why}", 400, spec.key)

    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise no("that is a switch, on or off.")
        return value
    if spec.kind == "int":
        # A boolean is an int in Python, and 1.0 is not what anybody typed.
        if isinstance(value, bool) or not isinstance(value, int):
            raise no("that takes a whole number.")
        if not spec.lo <= value <= spec.hi:
            raise no(f"that has to be from {spec.lo} to {spec.hi}.")
        return value
    if not isinstance(value, str):
        raise no("that takes text.")
    if spec.kind == "choice":
        if value not in spec.choices:
            raise no(f"that is one of: {', '.join(spec.choices)}.")
        return value
    text = value.strip()
    if _CONTROL.search(text):
        raise no("that is one line of plain text.")
    if len(text) > spec.max_len:
        raise no(f"that is too long (at most {spec.max_len} characters).")
    if text and spec.pattern and not re.fullmatch(spec.pattern, text):
        raise no(spec.shape or "that is not what one of those looks like.")
    return text


def _fits(key: str, value: Any) -> Any:
    """A stored value if it still fits its declaration, else the default."""
    try:
        return clean(key, value)
    except SettingError:
        return SPECS[key].default


def _together(values: dict[str, Any]) -> None:
    """What has to hold between settings, checked on the values as they
    would be after a write."""
    if values["timings.warn_days"] > values["timings.suspended_days"]:
        raise SettingError(
            "The last warning cannot be sent more days ahead than a suspended server "
            "is kept.", 400, "timings.warn_days")
    mode = values["stripe.mode"]
    if mode == "live" and not values["stripe.publishable.live"]:
        raise SettingError("Stripe cannot go live without the live publishable key.",
                           409, "stripe.mode")


def describe() -> list[dict[str, Any]]:
    """Every setting as a screen needs it: what it is, never what it holds."""
    return [{"key": s.key, "kind": s.kind, "group": s.group, "label": s.label,
             "help": s.help, "default": s.default, "needs_code": s.code,
             **({"min": s.lo, "max": s.hi} if s.kind == "int" else {}),
             **({"max_length": s.max_len} if s.kind == "text" else {}),
             **({"choices": list(s.choices)} if s.kind == "choice" else {})}
            for s in _SPECS]


async def _stored(s, *, lock: bool = False) -> dict[str, Setting]:
    query = select(Setting).where(Setting.key.in_(list(SPECS)))
    if lock and db.dialect() == "sqlite":
        # SQLite has no row locks: a write that changes nothing takes the
        # database's write lock before the rows are read (as app/pools.py).
        await s.execute(text("UPDATE settings SET key = key WHERE key = ''"))
    elif lock:
        # One writer at a time, also for settings that have no row yet (a
        # row lock would hold nothing then, and what must be true BETWEEN
        # settings could be broken by two first writes at once).
        await s.execute(text("SELECT pg_advisory_xact_lock(hashtext('blessforge.settings'))"))
    return {row.key: row for row in (await s.execute(query)).scalars()}


async def everything() -> dict[str, Any]:
    """Every declared setting and its value now, straight from the database."""
    async with db.session() as s:
        rows = await _stored(s)
    return {key: (_fits(key, rows[key].value) if key in rows else spec.default)
            for key, spec in SPECS.items()}


async def get(key: str) -> Any:
    """One setting, straight from the database."""
    if key not in SPECS:
        raise KeyError(key)
    async with db.session() as s:
        row = await s.get(Setting, key)
    return _fits(key, row.value) if row is not None else SPECS[key].default


_cache: tuple[float, dict[str, Any]] | None = None


def forget() -> None:
    """Drop what `peek` remembers (after a write, and between tests)."""
    global _cache
    _cache = None


async def peek(key: str) -> Any:
    """One setting, possibly a few seconds old. For what is asked on every
    page (is there a banner to show); never for a decision about money."""
    global _cache
    if key not in SPECS:
        raise KeyError(key)
    now = time.monotonic()
    if _cache is None or now - _cache[0] > CACHE_SECONDS:
        _cache = (now, await everything())
    return _cache[1][key]


async def when() -> dict[str, dict[str, Any]]:
    """Who last changed what, and when: {key: {at, by}} for settings that
    have ever been set."""
    from app.db.models import User
    async with db.session() as s:
        rows = (await s.execute(
            select(Setting.key, Setting.updated_at, User.username)
            .outerjoin(User, User.id == Setting.updated_by)
            .where(Setting.key.in_(list(SPECS))))).all()
    return {key: {"at": db.epoch(at), "by": name or ""} for key, at, name in rows}


async def write(changes: Any, *, by: int | None) -> list[dict[str, Any]]:
    """Set several settings at once: all of them, or none.

    Returns what actually changed, `[{"key", "old", "new"}]`, for the log.
    A key set to the value it already has is not a change.
    """
    if not isinstance(changes, dict) or not changes:
        raise SettingError("Nothing to change.")
    if len(changes) > len(SPECS):
        raise SettingError("There are not that many settings.")
    wanted = {str(key): clean(str(key), value) for key, value in changes.items()}
    changed: list[dict[str, Any]] = []
    try:
        async with db.session() as s:
            rows = await _stored(s, lock=True)
            before = {key: (_fits(key, rows[key].value) if key in rows else spec.default)
                      for key, spec in SPECS.items()}
            _together({**before, **wanted})
            for key, value in wanted.items():
                if before[key] == value:
                    continue
                row = rows.get(key)
                if row is None:
                    s.add(Setting(key=key, value=value, updated_by=by))
                else:
                    row.value = value
                    row.updated_at = _utcnow()
                    row.updated_by = by
                changed.append({"key": key, "old": before[key], "new": value})
            await s.flush()
    except IntegrityError:
        # Two first-ever writes of the same key at the same moment.
        raise SettingError("That was changed by somebody else just now. Look again, "
                           "then try again.", 409) from None
    finally:
        forget()
    return changed


def needs_code(keys: Any) -> list[str]:
    """Which of these keys cannot be changed on an unlocked session alone."""
    return sorted(k for k in map(str, keys or ()) if k in SPECS and SPECS[k].code)
