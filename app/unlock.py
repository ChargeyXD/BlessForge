"""Ten minutes in which the owner is not asked for a code again.

Changing what the business sells and for how much should take more than a
session left open on a shared computer. So the config address asks for a
two-factor code before a change, the way it already does before the RAM
split. But a code works once, and a new one comes every thirty seconds:
asked for at every field, editing six plans would take the owner three
minutes of waiting, and they would stop reading what they confirm.

So a fresh code UNLOCKS the session it was typed into, for `WINDOW`
seconds, and the catalogue (plans, prices, coupons, texts, timings) can be
edited inside that window. The rules:

  * only a spent, fresh two-factor code opens it (`open_` checks the code
    itself, through access.fresh_code; there is no other way to set it);
  * only a session at the config address can be unlocked, and only that
    one session: another browser signed in as the same owner is still
    locked;
  * the window does not slide. Using it does not extend it; a new code
    starts a new ten minutes;
  * it ends with the session (sign-out, a password change, "sign out
    everywhere") and can be ended at once (`lock`);
  * the changes that move money or hand out access do not use it at all.
    Keys, the Stripe mode, staff and roles, the RAM split, room given to a
    customer and ending a server each take a code of their own, every time
    (main._owner_with_code).

The state lives on the session's own row (`sessions.unlocked_until`), so it
holds across processes and restarts and is gone with the row.
"""
from __future__ import annotations

import time

from sqlalchemy import select

from app import auth, db
from app.db.models import Session as SessionRow

WINDOW = 10 * 60
DOOR = "config"


class Locked(Exception):
    """This session has to be unlocked with a code first."""

    def __init__(self, what: str = ""):
        super().__init__("Type a code from your authenticator app to unlock the "
                         "settings for ten minutes.")
        self.what = what


async def _row(s, token: str, *, lock: bool = False) -> SessionRow | None:
    if not token:
        return None
    query = select(SessionRow).where(SessionRow.token_sha256 == auth._token_key(token),
                                     SessionRow.door == DOOR)
    if lock:
        query = query.with_for_update()
    row = (await s.execute(query)).scalar_one_or_none()
    if row is None or (db.epoch(row.expires_at) or 0) <= time.time():
        return None
    return row


async def open_(token: str, username: str, code: str, now: float | None = None) -> float:
    """Spend a fresh two-factor code and unlock this one session. Returns
    when the window ends (epoch seconds). Raises auth.AuthError exactly as
    access.fresh_code does; a session that is not a live config session of
    that account is a 401."""
    from app import access
    from app.db.models import User
    now = time.time() if now is None else now
    # The session is looked at before the code is spent: a code is not
    # used up on a session that could not be unlocked anyway.
    async with db.session() as s:
        row = await _row(s, token)
        owner = await s.get(User, row.user_id) if row is not None else None
    if row is None or owner is None or owner.username != username or not owner.owner \
            or owner.disabled:
        raise auth.AuthError("Sign in at the config address first.", 401)
    await access.fresh_code(username, code, now)
    until = now + WINDOW
    async with db.session() as s:
        row = await _row(s, token, lock=True)
        if row is None:
            raise auth.AuthError("Sign in at the config address first.", 401)
        row.unlocked_until = db.from_epoch(until)
    return until


async def until(token: str, now: float | None = None) -> float | None:
    """When this session's window ends, or None if it is locked."""
    now = time.time() if now is None else now
    async with db.session() as s:
        row = await _row(s, token)
    end = db.epoch(row.unlocked_until) if row is not None else None
    return end if end is not None and end > now else None


async def require(token: str, what: str = "", now: float | None = None) -> float:
    """The end of the window, or Locked."""
    end = await until(token, now)
    if end is None:
        raise Locked(what)
    return end


async def lock(token: str) -> bool:
    """End the window now. True if there was one."""
    async with db.session() as s:
        row = await _row(s, token, lock=True)
        if row is None or row.unlocked_until is None:
            return False
        row.unlocked_until = None
        return True
