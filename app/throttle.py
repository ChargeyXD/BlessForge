"""Counting tries, so guessing costs time.

A customer account has no hard lock: anybody can type somebody else's
address into a sign-in form, and a lock would let a stranger keep a paying
customer out of their own server for as long as they liked. What they get
instead is a wait that grows with every wrong try and never passes a
minute, plus a ceiling per network. House accounts keep their lock
(app/auth.py); there are few of them and an admin can lift it.

Every count is kept in the database (table `throttles`), so it is the same
in every process and survives a restart, under a keyed hash of what is
being counted: the table is not a list of addresses.

Two shapes, one row each:

  * a wait that grows (`base` > 0): `free` tries cost nothing, then each
    one makes the next wait twice as long, up to `cap`. Forgotten after
    `window` seconds of quiet.
  * a ceiling (`base` == 0): `free` tries in any `window` seconds, then
    nothing until the window ends.

`attempt` counts the try BEFORE it is allowed and under the row's lock, so
a hundred requests at once are a hundred tries, not one.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import time
from dataclasses import dataclass

from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from app import db
from app.db.models import Throttle


@dataclass(frozen=True)
class Limit:
    name: str
    free: int
    window: int
    base: float = 0.0
    cap: float = 0.0


# Wrong passwords for one address, whoever is typing and whether or not
# the address has an account (so the wait cannot be used to ask).
SIGNIN_ADDRESS = Limit("signin.address", free=5, window=3600, base=2, cap=60)
# ...and from one network, across every address it tries.
SIGNIN_NETWORK = Limit("signin.network", free=30, window=600)
# Asking for an account, or for a reset link, from one network.
SIGNUP_NETWORK = Limit("signup.network", free=8, window=3600)
RESET_NETWORK = Limit("reset.network", free=8, window=3600)
# Mail to one mailbox, of any kind: nobody's inbox is filled through us.
MAIL_ADDRESS = Limit("mail.address", free=3, window=3600)
# Trying a link's token, from one network.
LINK_NETWORK = Limit("link.network", free=30, window=600)
# Making a server, or starting one over, by one customer: each downloads a
# loader and runs an installer on a node.
BUILD_ACCOUNT = Limit("build.account", free=12, window=3600)


def network(ip: str) -> str:
    """What one sender is: an IPv4 address, or an IPv6 /64 (a home or a
    server is handed a whole /64, so one address of it is nobody)."""
    try:
        addr = ipaddress.ip_address(str(ip or "").strip())
    except ValueError:
        return "unknown"
    if addr.version == 6:
        if addr.ipv4_mapped:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address) + "/64"
    return str(addr)


def _key(limit: Limit, subject: str) -> str:
    from app import access
    return hmac.new(access._key("throttle"),
                    f"{limit.name}\0{subject}".encode("utf-8", "replace"),
                    hashlib.sha256).hexdigest()


def _wait_after(limit: Limit, count: int, started: float, now: float) -> float:
    """Seconds the next try must wait, once `count` have been made."""
    if count < limit.free:
        return 0.0
    if limit.base > 0:
        return min(limit.base * (2 ** min(count - limit.free, 30)), limit.cap)
    return max(started + limit.window - now, 0.0)


async def attempt(limit: Limit, subject: str, now: float | None = None,
                  *, force: bool = False) -> float:
    """Count one try. 0 when it may go ahead; otherwise the seconds to wait,
    and the try was neither made nor counted.

    `force` lets a try through a wait that is running -- the caller has
    another reason to allow it -- and counts it like any other, so the wait
    it leaves behind is the longer one."""
    now = time.time() if now is None else now
    key = _key(limit, subject)
    for _ in range(3):
        try:
            async with db.session() as s:
                if db.dialect() == "sqlite":
                    # No row locks there: a write that changes nothing takes
                    # the database's write lock before the count is read.
                    await s.execute(text("UPDATE throttles SET count = count "
                                         "WHERE key = :k"), {"k": key})
                row = (await s.execute(select(Throttle).where(Throttle.key == key)
                                       .with_for_update())).scalar_one_or_none()
                if row is None:
                    s.add(Throttle(key=key, count=1, window_start=db.from_epoch(now),
                                   until=_until(limit, 1, now, now)))
                    return 0.0
                until = db.epoch(row.until) or 0
                if until > now and not force:
                    return until - now
                started = db.epoch(row.window_start) or 0
                if now - started >= limit.window:
                    row.count, started = 0, now
                    row.window_start = db.from_epoch(now)
                row.count = int(row.count or 0) + 1
                if limit.base > 0:
                    # A growing wait remembers the last try, not the first:
                    # it is forgotten after a quiet hour, not an hour in.
                    row.window_start = db.from_epoch(now)
                row.until = _until(limit, row.count, started, now)
                return 0.0
        except IntegrityError:
            continue        # two first tries at once: the other made the row
    # Could not count it. Refuse rather than let it through uncounted.
    return 1.0


def _until(limit: Limit, count: int, started: float, now: float):
    wait = _wait_after(limit, count, started, now)
    return db.from_epoch(now + wait) if wait > 0 else None


async def waiting(limit: Limit, subject: str, now: float | None = None) -> float:
    """Seconds until a try would be allowed, without making one."""
    now = time.time() if now is None else now
    async with db.session() as s:
        row = await s.get(Throttle, _key(limit, subject))
        return max((db.epoch(row.until) or 0) - now, 0.0) if row else 0.0


async def clear(limit: Limit, subject: str) -> None:
    """Forget a count: the right password, after wrong ones."""
    async with db.session() as s:
        await s.execute(delete(Throttle).where(Throttle.key == _key(limit, subject)))


async def prune(now: float | None = None) -> int:
    """Drop rows nothing can still be waiting on. The longest window is an
    hour; a row untouched for two is finished."""
    now = time.time() if now is None else now
    async with db.session() as s:
        result = await s.execute(delete(Throttle).where(
            Throttle.window_start < db.from_epoch(now - 7200)))
        return int(result.rowcount or 0)


def words(seconds: float) -> str:
    """`in 12 seconds`, `in 4 minutes`: how long, for a person."""
    seconds = max(int(seconds + 0.999), 1)
    if seconds < 90:
        return f"in {seconds} second{'s' if seconds != 1 else ''}"
    minutes = (seconds + 59) // 60
    return f"in {minutes} minutes"
