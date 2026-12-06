"""The people who work at the business addresses, as the owner keeps them
at the config address.

Two roles are staff (app/auth.py STAFF_ROLES): `billing` and `support`.
They open the dashboard and the support desk and nothing else -- not the
panel, not config -- and what each may do there is the policy table's
business. This module is who they ARE: making the account, changing which
of the two it is, switching it off, getting somebody back in who has lost
a password or a phone, and taking it away.

Only the owner does any of it, at config, with a fresh two-factor code for
every change (the routes in app/main.py). The panel's account pages neither
list staff nor touch them: an admin there who could reset the billing
clerk's password would be the billing clerk.

A NEW ACCOUNT, and one whose password the owner replaces, gets a password
this program makes up. It is shown to the owner once, to pass on by hand,
and it is a key somebody other than its user has seen, so:

  * it must be replaced at the first sign-in (the half-open door every
    must-change password gets);
  * it stops working after `PASSWORD_HOURS` if it was never replaced, and a
    session it opened ends with it;
  * and the account can do nothing at the dashboard or the support desk
    until it has two-factor sign-in on, which is the first thing those
    addresses show (app/surfaces.py TWO_FACTOR_DOORS).

One account has one role. A friend who runs house servers at the panel and
also answers tickets has a second account for the tickets.
"""
from __future__ import annotations

import secrets
import time
from typing import Any

from sqlalchemy import func, select

from app import access, auth, db, surfaces
from app.db.models import Session as SessionRow, User

PASSWORD_HOURS = 72
MAX_STAFF = 50
# No look-alikes (0 O, 1 l I), nothing to hold Shift for: it is read off one
# screen and typed into another.
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_GROUPS, _GROUP = 4, 5          # 20 symbols of 31: about 99 bits


class StaffError(Exception):
    """Something the owner is allowed to be told."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def new_password() -> str:
    return "-".join("".join(secrets.choice(_ALPHABET) for _ in range(_GROUP))
                    for _ in range(_GROUPS))


def _role(value: Any) -> str:
    if not isinstance(value, str) or value not in auth.STAFF_ROLES:
        raise StaffError("Staff are one of: " + ", ".join(sorted(auth.STAFF_ROLES)) + ".")
    return value


def _view(user: dict[str, Any], sessions: int, now: float) -> dict[str, Any]:
    waiting = bool(user.get("must_change"))
    return {
        "username": user["username"],
        "display": user.get("display") or user["username"],
        "role": user["role"],
        "owner": bool(user.get("owner")),
        # Managed here: staff. An owner is shown so the page says everybody
        # who can open a business address, and is changed at the panel, by
        # an owner, with their password (who owns the install is not a
        # staff matter).
        "managed": user["role"] in auth.STAFF_ROLES,
        "disabled": bool(user.get("disabled")),
        "two_factor": bool(user.get("two_factor")),
        # Still on the password they were handed, and until when it works.
        "waiting": waiting,
        "password_until": user.get("password_expires") if waiting else None,
        "lapsed": auth.password_lapsed(user, now),
        "locked": (user.get("locked_until") or 0) > now,
        "created": user.get("created_at"),
        "last_login": user.get("last_login"),
        "sessions": sessions,
        "opens": [door for door in surfaces.ALL
                  if door in surfaces.SIGN_IN and surfaces.account_allowed(user, door)],
    }


async def everyone(now: float | None = None) -> list[dict[str, Any]]:
    """Every account that can open a business address: the owners first,
    then staff by name."""
    now = time.time() if now is None else now
    async with db.session() as s:
        rows = (await s.execute(
            select(User).where(User.realm == surfaces.HOUSE)
            .where(User.owner.is_(True) | User.role.in_(tuple(auth.STAFF_ROLES)))
            .order_by(User.owner.desc(), User.username))).scalars().all()
        counts = dict((await s.execute(
            select(SessionRow.user_id, func.count()).group_by(SessionRow.user_id))).all())
        return [_view(auth._as_dict(r), int(counts.get(r.id, 0)), now) for r in rows]


async def one(username: Any, now: float | None = None) -> dict[str, Any]:
    user = await _staff(username)
    async with db.session() as s:
        n = (await s.execute(select(func.count()).select_from(SessionRow)
                             .where(SessionRow.user_id == user["id"]))).scalar_one()
    return _view(user, int(n), time.time() if now is None else now)


async def _staff(username: Any) -> dict[str, Any]:
    """The staff account of that name, or "no such". Anything else -- an
    owner, an admin, a friend's account, a customer -- is not here to be
    found, whatever the caller already knows about it."""
    try:
        name = auth.normalise_username(str(username or ""))
    except auth.AuthError:
        raise StaffError("No such member of staff.", 404) from None
    user = await auth.find_user(name)
    if (not user or (user.get("realm") or surfaces.HOUSE) != surfaces.HOUSE
            or user.get("owner") or user.get("role") not in auth.STAFF_ROLES):
        raise StaffError("No such member of staff.", 404)
    return user


async def create(*, username: Any, role: Any, display: Any = "") -> tuple[dict[str, Any], str]:
    """A new member of staff, and the password to pass on to them: the one
    time it is ever shown."""
    role = _role(role)
    if display is not None and not isinstance(display, str):
        raise StaffError("A name is text.")
    async with db.session() as s:
        n = (await s.execute(select(func.count()).select_from(User).where(
            User.role.in_(tuple(auth.STAFF_ROLES))))).scalar_one()
    if n >= MAX_STAFF:
        raise StaffError(f"There are already {MAX_STAFF} staff accounts.", 409)
    password = new_password()
    try:
        user = await auth.create_user(
            username=str(username or ""), password=password, role=role,
            display=display or "", permissions=[], scope=None, must_change=True,
            staff=True, good_for=PASSWORD_HOURS * 3600)
    except auth.AuthError as e:
        raise StaffError(str(e), e.status) from None
    return _view(user, 0, time.time()), password


async def change(username: Any, *, role: Any = None, display: Any = None,
                 disabled: Any = None, unlock: Any = None
                 ) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Change which role, the name shown, whether the account works, or
    clear a lock from wrong passwords. Returns (before, after, what changed).

    Switching an account off ends its sessions at once (auth.update_user);
    so does a change of role, because what a session may do was decided for
    the role it was opened under.
    """
    user = await _staff(username)
    changes: dict[str, Any] = {}
    if role is not None and _role(role) != user["role"]:
        changes["role"] = role
    if display is not None:
        if not isinstance(display, str) or not display.strip() or len(display.strip()) > 60:
            raise StaffError("A name is 1 to 60 characters.")
        if display.strip() != user.get("display"):
            changes["display"] = display.strip()
    if disabled is not None:
        if not isinstance(disabled, bool):
            raise StaffError("Switched off is yes or no.")
        if disabled != bool(user.get("disabled")):
            changes["disabled"] = disabled
    if unlock is not None:
        if unlock is not True:
            raise StaffError("Unlock is yes, or left out.")
        if (user.get("locked_until") or 0) > time.time() or user.get("failures"):
            changes["unlock"] = True
    if not changes:
        raise StaffError("Nothing to change.")
    try:
        after = await auth.update_user(user["username"], staff=True, **changes)
    except auth.AuthError as e:
        raise StaffError(str(e), e.status) from None
    if "role" in changes:
        await auth.revoke_all(user["username"])
    now = time.time()
    return (_view(user, 0, now), await one(after["username"], now), sorted(changes))


async def replace_password(username: Any) -> tuple[str, int]:
    """A new made-up password for somebody who has lost theirs, shown once.
    Every session they had ends. Returns (password, sessions ended)."""
    user = await _staff(username)
    password = new_password()
    try:
        await auth.set_password(user["username"], password, must_change=True,
                                good_for=PASSWORD_HOURS * 3600)
    except auth.AuthError as e:
        raise StaffError(str(e), e.status) from None
    return password, await auth.revoke_all(user["username"])


async def reset_two_factor(username: Any) -> tuple[bool, int]:
    """Two-factor off, for a lost phone with no recovery codes left. Their
    sessions end; the next sign-in is by password, and the address they sign
    in at shows the setup before anything else. Returns (was it on,
    sessions ended)."""
    user = await _staff(username)
    try:
        was = await access.admin_reset(user["username"])
    except auth.AuthError as e:
        raise StaffError(str(e), e.status) from None
    return was, await auth.revoke_all(user["username"])


async def end_sessions(username: Any) -> int:
    user = await _staff(username)
    return await auth.revoke_all(user["username"])


async def remove(username: Any) -> dict[str, Any]:
    """Take the account away, sessions and all. Returns what it was."""
    user = await _staff(username)
    try:
        await auth.delete_user(user["username"])
    except auth.AuthError as e:
        raise StaffError(str(e), e.status) from None
    return _view(user, 0, time.time())
