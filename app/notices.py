"""What a customer is told at the top of the page: maintenance, and
announcements.

MAINTENANCE is two settings (app/settings.py): a switch and a line of text.
While it is on, the storefront and the console show a banner and nothing
can be bought (app/catalogue.py `selling`). Servers keep running: it is a
notice and a closed till, not an outage.

An ANNOUNCEMENT is a line of text the owner writes, shown at the console,
the storefront or both, from a time until a time. It is text and only
text: the pages put it on screen as characters, never as markup, so
whatever is typed here cannot become a link or a script on a customer's
page.

Both are read on every page load, so `current` answers from a copy a few
seconds old; a change is seen at once in the process that made it and
within `CACHE_SECONDS` in the other.
"""
from __future__ import annotations

import re
import time
from typing import Any

from sqlalchemy import func, select

from app import db
from app import settings as bizsettings
from app.db.models import Announcement

SCOPES = ("console", "home", "all")      # where one is shown
TONES = ("info", "warning")
MAX_TEXT = 400
MAX_KEPT = 50             # on the books at once, shown or not
MAX_SHOWN = 3             # at one address at one time: the newest
MAX_DAYS = 366
CACHE_SECONDS = 5.0
_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]")


class NoticeError(Exception):
    """Something the owner is allowed to be told."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _state(row: Announcement, now: float) -> str:
    if row.starts_at is not None and (db.epoch(row.starts_at) or 0) > now:
        return "scheduled"
    if row.ends_at is not None and (db.epoch(row.ends_at) or 0) <= now:
        return "ended"
    return "showing"


def _view(row: Announcement, now: float) -> dict[str, Any]:
    return {"id": row.id, "scope": row.scope, "text": row.text, "tone": row.tone,
            "starts": db.epoch(row.starts_at), "ends": db.epoch(row.ends_at),
            "created": db.epoch(row.created_at), "state": _state(row, now)}


_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def forget() -> None:
    _cache.clear()
    bizsettings.forget()


async def current(door: str, now: float | None = None) -> dict[str, Any]:
    """What this address shows right now: `{"maintenance": {"on",
    "message"}, "announcements": [{"text", "tone"}]}`. Nothing in it says
    when a notice ends, who wrote it or what else is planned."""
    stamp = time.monotonic()
    kept = _cache.get(door)
    if now is None and kept is not None and stamp - kept[0] <= CACHE_SECONDS:
        return kept[1]
    when = time.time() if now is None else now
    async with db.session() as s:
        rows = (await s.execute(
            select(Announcement).where(Announcement.scope.in_((door, "all")))
            .order_by(Announcement.id.desc()))).scalars().all()
    shown = [{"text": r.text, "tone": r.tone if r.tone in TONES else "info"}
             for r in rows if _state(r, when) == "showing"][:MAX_SHOWN]
    out = {"maintenance": {"on": bool(await bizsettings.peek("maintenance.on")),
                           "message": await bizsettings.peek("maintenance.message")},
           "announcements": shown if door in ("console", "home") else []}
    if now is None:
        _cache[door] = (stamp, out)
    return out


async def everything(now: float | None = None) -> list[dict[str, Any]]:
    """Every announcement on the books, newest first, for the owner."""
    when = time.time() if now is None else now
    async with db.session() as s:
        rows = (await s.execute(select(Announcement)
                                .order_by(Announcement.id.desc()))).scalars().all()
    return [_view(r, when) for r in rows]


def _when(value: Any, what: str, now: float) -> Any:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise NoticeError(f"{what} is a time, or nothing.")
    if not now - 86400 <= value <= now + MAX_DAYS * 86400:
        raise NoticeError(f"{what} is within a year from now.")
    return db.from_epoch(value)


def _fields(body: Any, *, creating: bool, now: float) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise NoticeError("That is not an announcement.")
    extra = sorted(set(map(str, body)) - {"scope", "text", "tone", "starts", "ends"})
    if extra:
        raise NoticeError(f"An announcement has no {', '.join(extra)}.")
    out: dict[str, Any] = {}
    if creating or "text" in body:
        text = body.get("text")
        if not isinstance(text, str) or _CONTROL.search(text.strip()):
            raise NoticeError("An announcement is one line of plain text.")
        text = " ".join(text.split())
        if not text or len(text) > MAX_TEXT:
            raise NoticeError(f"An announcement has from 1 to {MAX_TEXT} characters.")
        out["text"] = text
    if creating or "scope" in body:
        if body.get("scope") not in SCOPES:
            raise NoticeError("An announcement is shown at: " + ", ".join(SCOPES) + ".")
        out["scope"] = body["scope"]
    if creating or "tone" in body:
        tone = body.get("tone", "info")
        if tone not in TONES:
            raise NoticeError("An announcement is one of: " + ", ".join(TONES) + ".")
        out["tone"] = tone
    if "starts" in body:
        out["starts_at"] = _when(body["starts"], "When it starts", now)
    if "ends" in body:
        out["ends_at"] = _when(body["ends"], "When it ends", now)
    if not out:
        raise NoticeError("Nothing to change.")
    return out


def _in_order(starts: Any, ends: Any) -> None:
    if starts is not None and ends is not None \
            and (db.epoch(ends) or 0) <= (db.epoch(starts) or 0):
        raise NoticeError("An announcement ends after it starts.")


async def create(body: Any, now: float | None = None) -> dict[str, Any]:
    when = time.time() if now is None else now
    fields = _fields(body, creating=True, now=when)
    _in_order(fields.get("starts_at"), fields.get("ends_at"))
    async with db.session() as s:
        count = (await s.execute(select(func.count(Announcement.id)))).scalar() or 0
        if count >= MAX_KEPT:
            raise NoticeError(f"There are already {MAX_KEPT} announcements on the books. "
                              "Remove some that have ended first.", 409)
        row = Announcement(**fields)
        s.add(row)
        await s.flush()
        view = _view(row, when)
    forget()
    return view


async def _one(s, notice_id: Any) -> Announcement:
    try:
        key = int(notice_id)
    except (TypeError, ValueError):
        raise NoticeError("No such announcement.", 404) from None
    row = await s.get(Announcement, key)
    if row is None:
        raise NoticeError("No such announcement.", 404)
    return row


async def update(notice_id: Any, body: Any,
                 now: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Change an announcement. Returns (what changed, as it was; it now)."""
    when = time.time() if now is None else now
    fields = _fields(body, creating=False, now=when)
    async with db.session() as s:
        row = await _one(s, notice_id)
        _in_order(fields.get("starts_at", row.starts_at), fields.get("ends_at", row.ends_at))
        before = {}
        for key, value in fields.items():
            old = getattr(row, key)
            timed = key.endswith("_at")
            if (db.epoch(old) != db.epoch(value)) if timed else (old != value):
                before[key[:-3] if timed else key] = db.epoch(old) if timed else old
                setattr(row, key, value)
        await s.flush()
        view = _view(row, when)
    forget()
    return before, view


async def delete(notice_id: Any, now: float | None = None) -> dict[str, Any]:
    when = time.time() if now is None else now
    async with db.session() as s:
        row = await _one(s, notice_id)
        view = _view(row, when)
        await s.delete(row)
    forget()
    return view
