"""Support: a customer's tickets, the conversation in each, and staff let
into that customer's server only while the customer says so.

A ticket is the customer's, at the console. Staff read and answer it at the
support address; an internal note is staff's alone. A ticket may be about
one of the customer's own sold servers, and only then can the customer
switch access on: to its console, to its console and files, or full
control. That GRANT is the only way a staff member reaches a sold server
(app/wall.py): it ends when the customer switches it off, when the ticket
closes, or after GRANT_HOURS, whichever comes first, and everything done
under it is written in words the customer reads at the console
(`support_log`).

How a grant is used: the guard (app/main.py) asks `acting_for` on every
support-address request that names a server. A live grant makes the
request's account "acting under" it, which the wall, the permission check
and the scope check all read (app/auth.py): the one server, and of its
permissions only the grant's level, whatever the staff member's role. No
grant, and the server is not there at all.

The owner's EMERGENCY ACCESS is a grant with no ticket and a written reason
(app/abuse.py makes it), for abuse and legal duties: the owner alone uses
it, the customer is mailed the reason at once, and it is logged the same.

Nothing here is shown as anything but plain text: a message is stored as
typed and drawn with textContent, so it cannot run in anybody's browser.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import secrets
import time
from typing import Any

from sqlalchemy import func, select, update

from app import auth, db, mail, surfaces, throttle, wall
from app.db.models import (AccessGrant, Customer, Plan, Server, Subscription, SupportLog,
                           Ticket, TicketMessage, User)

log = logging.getLogger(__name__)

# What each level of grant lets staff do, as permissions (app/auth.py). A
# grant never holds what a customer could not: nothing about memory or
# tuning, deleting, the machine, or another server.
LEVELS: dict[str, frozenset[str]] = {
    "console": frozenset({"server.view", "console.read", "console.command"}),
}
LEVELS["files"] = LEVELS["console"] | {"files.read", "files.write", "config.edit"}
LEVELS["full"] = LEVELS["files"] | {"server.power", "server.kill", "players.manage"}
LEVEL_WORDS = {"console": "its console", "files": "its console and files",
               "full": "full control of it"}
_RANK = {"console": 1, "files": 2, "full": 3}
GRANT_HOURS = 72
EMERGENCY_MINUTES = 60

CATEGORIES = {"server": "A server", "billing": "Billing and payments",
              "account": "My account", "other": "Something else"}
PRIORITIES = ("low", "normal", "high", "urgent")
STATUSES = ("open", "answered", "closed")
MAX_OPEN = 5                    # open tickets one customer may have at once
MAX_MESSAGES = 300              # in one ticket; then a new one is opened
SUBJECT_MAX = 120
BODY_MAX = 5000
QUEUE_MOST = 200
LOG_MOST = 300

# Roles that may be let into a customer's server; the owner too. Billing
# staff answer tickets but are never let in.
WORKERS = frozenset({"admin", "support"})

NEW_TICKETS = throttle.Limit("tickets.account", free=5, window=3600)
MESSAGES = throttle.Limit("tickets.messages", free=30, window=600)

_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
# Control characters, and the marks that turn text around (written as escapes:
# the marks themselves cannot be seen in a source file).
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")
_NUMBER = re.compile(r"[A-Z]-[A-Z0-9]{4}-[A-Z0-9]{4}")


class SupportError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- small things -------------------------------------------------------------------


def _now(now: float | None) -> float:
    return time.time() if now is None else now


def number(prefix: str = "T") -> str:
    """What a ticket (T) or a report (R) is called: two groups of four that
    nobody will guess."""
    pick = lambda: "".join(secrets.choice(_LETTERS) for _ in range(4))  # noqa: E731
    return f"{prefix}-{pick()}-{pick()}"


def _number_of(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not _NUMBER.fullmatch(text):
        raise SupportError("There is no such ticket.", 404)
    return text


def text_of(value: Any, most: int, what: str, *, line: bool = False) -> str:
    """Somebody's words as kept: control characters out (direction marks
    too, which can make a line read as something else), line ends made
    plain, trimmed. SupportError when empty or too long."""
    words = str(value if value is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    words = _CONTROL.sub("", words)
    words = " ".join(words.split()) if line else words.strip()
    if not words:
        raise SupportError(f"Write {what} first.")
    if len(words) > most:
        raise SupportError(f"That is too long: {what} has at most {most} characters.")
    return words


def is_staff(user: dict | None) -> bool:
    return bool(user) and (bool(user.get("owner"))
                           or user.get("role") in surfaces.STAFF_ROLES) \
        and (user.get("realm") or "house") == "house"


def may_work(user: dict | None) -> bool:
    """Whether this staff account may be let into a customer's server."""
    return is_staff(user) and (bool(user.get("owner")) or user.get("role") in WORKERS)


def _name(user: User | None) -> str:
    if user is None:
        return "support"
    return (user.display or user.username or "support")[:60]


def _when(stamp: float) -> str:
    return dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime("%d %b %Y, %H:%M UTC")


async def _texts(*names: str) -> dict[str, dict[str, str]]:
    from app import accounts
    return await accounts._texts(*names)


def _mail(texts: dict, name: str, **values: str) -> tuple[str, str]:
    from app import accounts
    return accounts._mail(texts, name, signin=surfaces.origin(surfaces.CONSOLE) or "",
                          **values)


async def _alert(detail: str) -> None:
    """A new ticket for the staff alerts (app/staffalerts.py)."""
    await auth.audit(actor="blessforge", action="tickets.alert", ok=False, detail=detail,
                      door=surfaces.SUPPORT)


async def _ticket(s, ticket_no: Any, *, user_id: int | None = None,
                  lock: bool = False) -> Ticket:
    q = select(Ticket).where(Ticket.number == _number_of(ticket_no))
    if user_id is not None:
        q = q.where(Ticket.user_id == int(user_id))
    if lock:
        if db.dialect() == "sqlite":
            from sqlalchemy import text
            await s.execute(text("UPDATE tickets SET id = id WHERE number = :n"),
                            {"n": _number_of(ticket_no)})
        q = q.with_for_update()
    row = (await s.execute(q)).scalar_one_or_none()
    if row is None:
        raise SupportError("There is no such ticket.", 404)
    return row


async def _own_server(s, user_id: int, server_id: Any) -> Server:
    """One of this customer's own sold servers, or SupportError."""
    row = await s.get(Server, str(server_id or ""))
    if row is None or row.kind != wall.SOLD or row.owner_id != int(user_id):
        raise SupportError("That is not one of your servers.", 404)
    return row


async def _end_grants(s, ticket: Ticket, why: str, stamp: float) -> list[AccessGrant]:
    """End every live grant on this ticket. Returns those it ended."""
    rows = (await s.execute(select(AccessGrant).where(
        AccessGrant.ticket_id == ticket.id, AccessGrant.ended_at.is_(None)))).scalars().all()
    for g in rows:
        g.ended_at, g.ended_why = db.from_epoch(stamp), why
    return list(rows)


def _live(g: AccessGrant | None, stamp: float) -> bool:
    return g is not None and g.ended_at is None and (db.epoch(g.expires_at) or 0) > stamp


def _grant_view(g: AccessGrant | None, stamp: float) -> dict | None:
    if g is None:
        return None
    return {"level": g.level, "words": LEVEL_WORDS[g.level],
            "since": db.epoch(g.created_at), "until": db.epoch(g.expires_at),
            "on": _live(g, stamp), "emergency": bool(g.emergency),
            "ended": db.epoch(g.ended_at), "ended_why": g.ended_why or (
                "" if _live(g, stamp) else "expired")}


async def _latest_grant(s, ticket_id: int) -> AccessGrant | None:
    return (await s.execute(select(AccessGrant).where(AccessGrant.ticket_id == ticket_id)
                            .order_by(AccessGrant.id.desc()).limit(1))).scalar_one_or_none()


def _logline(s, *, customer_id: int, words: str, actor: str, server: Server | None = None,
             server_id: str = "", server_name: str = "", ticket_id: int | None = None,
             grant_id: int | None = None, stamp: float | None = None) -> None:
    s.add(SupportLog(customer_id=customer_id,
                     server_id=(server.uuid if server is not None else server_id) or "",
                     server_name=((server.name if server is not None else server_name)
                                  or "")[:120],
                     ticket_id=ticket_id, grant_id=grant_id, actor=actor[:64],
                     words=words[:600], at=db.from_epoch(_now(stamp))))


async def _limit(limit: throttle.Limit, user: dict, now: float) -> None:
    wait = await throttle.attempt(limit, str(user.get("id")), now)
    if wait:
        raise SupportError("That is a lot at once. Try again "
                           f"{throttle.words(wait)}.", 429)


# --- the customer's side -------------------------------------------------------------


def _customer(user: dict | None) -> int:
    if not user or (user.get("realm") or "house") != "customer":
        raise SupportError("Only a customer has tickets.", 403)
    return int(user["id"])


async def open_ticket(user: dict, *, category: Any, subject: Any, body: Any,
                      server_id: Any = None, now: float | None = None) -> dict:
    """A customer asks a question. Staff are alerted."""
    stamp = _now(now)
    me = _customer(user)
    category = str(category or "")
    if category not in CATEGORIES:
        raise SupportError("Pick what the question is about.")
    subject = text_of(subject, SUBJECT_MAX, "a subject", line=True)
    words = text_of(body, BODY_MAX, "your question")
    await _limit(NEW_TICKETS, user, stamp)
    async with db.session() as s:
        server = await _own_server(s, me, server_id) if server_id else None
        open_now = (await s.execute(select(func.count()).select_from(Ticket).where(
            Ticket.user_id == me, Ticket.status != "closed"))).scalar_one()
        if open_now >= MAX_OPEN:
            raise SupportError(f"You have {open_now} open tickets. Close one you no longer "
                               "need, or wait for an answer, before opening another.", 409)
        ticket = Ticket(number=number("T"), user_id=me,
                        server_id=server.uuid if server else None, category=category,
                        subject=subject, status="open", priority="normal",
                        updated_at=db.from_epoch(stamp))
        s.add(ticket)
        await s.flush()
        s.add(TicketMessage(ticket_id=ticket.id, author_id=me, author_kind="customer",
                            body=words, internal=False, created_at=db.from_epoch(stamp)))
        ticket_no, server_name = ticket.number, server.name if server else ""
    await _alert(f"new ticket {ticket_no} ({CATEGORIES[category].lower()}"
                 + (f", about {server_name}" if server_name else "") + f"): {subject}")
    return await my_ticket(user, ticket_no, now=stamp)


async def my_tickets(user: dict) -> list[dict]:
    me = _customer(user)
    async with db.session() as s:
        rows = (await s.execute(
            select(Ticket, Server.name).outerjoin(Server, Server.uuid == Ticket.server_id)
            .where(Ticket.user_id == me)
            .order_by((Ticket.status == "closed"), Ticket.updated_at.desc())
            .limit(QUEUE_MOST))).all()
    return [{"number": t.number, "subject": t.subject, "category": t.category,
             "status": t.status, "server": name or "", "created": db.epoch(t.created_at),
             "updated": db.epoch(t.updated_at), "asked": t.asked_level or ""}
            for t, name in rows]


def _message_view(m: TicketMessage, author: User | None, *, staff_side: bool) -> dict:
    who = m.author_kind
    out = {"id": m.id, "who": who, "body": m.body, "at": db.epoch(m.created_at)}
    if who == "staff":
        out["name"] = _name(author)
    if staff_side:
        out["internal"] = bool(m.internal)
    return out


async def my_ticket(user: dict, ticket_no: Any, now: float | None = None) -> dict:
    """One of the customer's tickets as they see it: no internal notes, not
    even a count of them."""
    stamp = _now(now)
    me = _customer(user)
    async with db.session() as s:
        t = await _ticket(s, ticket_no, user_id=me)
        rows = (await s.execute(
            select(TicketMessage, User).outerjoin(User, User.id == TicketMessage.author_id)
            .where(TicketMessage.ticket_id == t.id, TicketMessage.internal.is_(False))
            .order_by(TicketMessage.id))).all()
        server = await s.get(Server, t.server_id) if t.server_id else None
        grant = await _latest_grant(s, t.id)
        lines = (await s.execute(select(SupportLog).where(
            SupportLog.customer_id == me, SupportLog.ticket_id == t.id)
            .order_by(SupportLog.id.desc()).limit(LOG_MOST))).scalars().all()
    return {"number": t.number, "subject": t.subject, "category": t.category,
            "status": t.status, "created": db.epoch(t.created_at),
            "updated": db.epoch(t.updated_at), "closed": db.epoch(t.closed_at),
            "server": {"id": server.uuid, "name": server.name} if server else None,
            "messages": [_message_view(m, a, staff_side=False) for m, a in rows],
            "grant": _grant_view(grant, stamp), "asked": t.asked_level or "",
            "levels": {k: LEVEL_WORDS[k] for k in LEVELS}, "hours": GRANT_HOURS,
            "log": [_log_view(x) for x in lines]}


async def customer_reply(user: dict, ticket_no: Any, body: Any,
                         now: float | None = None) -> dict:
    stamp = _now(now)
    me = _customer(user)
    async with db.session() as s:
        await _ticket(s, ticket_no, user_id=me)     # not theirs: "no such ticket", first
    words = text_of(body, BODY_MAX, "a message")
    await _limit(MESSAGES, user, stamp)
    async with db.session() as s:
        t = await _ticket(s, ticket_no, user_id=me, lock=True)
        if t.status == "closed":
            raise SupportError("This ticket is closed. Open a new one if you need more help.",
                               409)
        await _room(s, t)
        s.add(TicketMessage(ticket_id=t.id, author_id=me, author_kind="customer", body=words,
                            internal=False, created_at=db.from_epoch(stamp)))
        t.status, t.updated_at = "open", db.from_epoch(stamp)
    return await my_ticket(user, ticket_no, now=stamp)


async def _room(s, t: Ticket) -> None:
    count = (await s.execute(select(func.count()).select_from(TicketMessage).where(
        TicketMessage.ticket_id == t.id))).scalar_one()
    if count >= MAX_MESSAGES:
        raise SupportError("This ticket has as many messages as one can hold. Close it and "
                           "open a new one.", 409)


async def customer_close(user: dict, ticket_no: Any, now: float | None = None) -> dict:
    stamp = _now(now)
    me = _customer(user)
    async with db.session() as s:
        t = await _ticket(s, ticket_no, user_id=me, lock=True)
        if t.status != "closed":
            await _close(s, t, "customer", "You closed this ticket.", stamp)
    return await my_ticket(user, ticket_no, now=stamp)


async def _close(s, t: Ticket, by: str, words: str, stamp: float) -> None:
    ended = await _end_grants(s, t, "closed", stamp)
    t.status, t.closed_at, t.closed_by = "closed", db.from_epoch(stamp), by
    t.updated_at, t.asked_level = db.from_epoch(stamp), ""
    s.add(TicketMessage(ticket_id=t.id, author_id=None, author_kind="system", body=words,
                        internal=False, created_at=db.from_epoch(stamp)))
    server = await s.get(Server, t.server_id) if t.server_id else None
    for g in ended:
        _logline(s, customer_id=t.user_id, server=server, server_id=g.server_id,
                 ticket_id=t.id, grant_id=g.id, actor="BlessForge", stamp=stamp,
                 words="Support's access ended: the ticket was closed.")


async def switch(user: dict, ticket_no: Any, level: Any, now: float | None = None) -> dict:
    """The customer's access switch: a level turns it on (for GRANT_HOURS),
    None turns it off. Turning it on again, at any level, ends the grant
    that was on and makes a new one."""
    stamp = _now(now)
    me = _customer(user)
    if level is not None and level not in LEVELS:
        raise SupportError("Pick how much support may do.")
    async with db.session() as s:
        t = await _ticket(s, ticket_no, user_id=me, lock=True)
        if t.status == "closed":
            raise SupportError("This ticket is closed, so support cannot be let in through "
                               "it.", 409)
        if not t.server_id:
            raise SupportError("This ticket is not about a server.", 409)
        server = await _own_server(s, me, t.server_id)
        was = await _end_grants(s, t, "switched off" if level is None else "replaced", stamp)
        if level is None:
            if not was:
                return await my_ticket(user, ticket_no, now=stamp)
            words = "You switched support's access off."
            s.add(TicketMessage(ticket_id=t.id, author_id=None, author_kind="system",
                                body=words, internal=False, created_at=db.from_epoch(stamp)))
            _logline(s, customer_id=me, server=server, ticket_id=t.id, grant_id=was[-1].id,
                     actor="you", words="You switched support's access off.", stamp=stamp)
        else:
            until = stamp + GRANT_HOURS * 3600
            g = AccessGrant(ticket_id=t.id, server_id=server.uuid, level=level,
                            granted_by=me, emergency=False, reason="",
                            created_at=db.from_epoch(stamp), expires_at=db.from_epoch(until))
            s.add(g)
            await s.flush()
            words = (f"You let support into {server.name}: {LEVEL_WORDS[level]}, until "
                     f"{_when(until)} at the latest.")
            s.add(TicketMessage(ticket_id=t.id, author_id=None, author_kind="system",
                                body=words, internal=False, created_at=db.from_epoch(stamp)))
            _logline(s, customer_id=me, server=server, ticket_id=t.id, grant_id=g.id,
                     actor="you", words=words, stamp=stamp)
            t.asked_level = ""
        t.updated_at = db.from_epoch(stamp)
    return await my_ticket(user, ticket_no, now=stamp)


def _log_view(x: SupportLog) -> dict:
    return {"at": db.epoch(x.at), "who": x.actor, "words": x.words,
            "server": x.server_name, "server_id": x.server_id}


async def my_log(user: dict, server_id: Any = None) -> list[dict]:
    """Everything staff did on this customer's servers, newest first."""
    me = _customer(user)
    q = select(SupportLog).where(SupportLog.customer_id == me)
    if server_id:
        q = q.where(SupportLog.server_id == str(server_id))
    async with db.session() as s:
        rows = (await s.execute(q.order_by(SupportLog.id.desc()).limit(LOG_MOST))
                ).scalars().all()
    return [_log_view(x) for x in rows]


# --- the staff's side ------------------------------------------------------------------


def _staff(user: dict | None) -> dict:
    if not is_staff(user):
        raise SupportError("That is for support staff.", 403)
    return user


async def queue(user: dict, view: str = "waiting", now: float | None = None) -> dict:
    """The tickets on one list: waiting (on staff), answered (waiting on the
    customer), mine (assigned to me, not closed), closed, or all."""
    _staff(user)
    stamp = _now(now)
    q = select(Ticket, User.display, User.username, Server.name).join(
        User, User.id == Ticket.user_id).outerjoin(Server, Server.uuid == Ticket.server_id)
    if view == "waiting":
        q = q.where(Ticket.status == "open")
    elif view == "answered":
        q = q.where(Ticket.status == "answered")
    elif view == "mine":
        q = q.where(Ticket.assignee_id == int(user["id"]), Ticket.status != "closed")
    elif view == "closed":
        q = q.where(Ticket.status == "closed")
    elif view != "all":
        raise SupportError("There is no such list.")
    async with db.session() as s:
        rows = (await s.execute(q.order_by(Ticket.updated_at.desc()).limit(QUEUE_MOST))).all()
        ids = [t.id for t, *_ in rows]
        live = set()
        if ids:
            live = set((await s.execute(select(AccessGrant.ticket_id).where(
                AccessGrant.ticket_id.in_(ids), AccessGrant.ended_at.is_(None),
                AccessGrant.expires_at > db.from_epoch(stamp)))).scalars().all())
        names = await _staff_names(s)
        counts = dict((await s.execute(select(Ticket.status, func.count()).group_by(
            Ticket.status))).all())
    order = {p: i for i, p in enumerate(reversed(PRIORITIES))}
    items = [{"number": t.number, "subject": t.subject, "category": t.category,
              "status": t.status, "priority": t.priority,
              "customer": (display or username or "")[:60], "server": server or "",
              "assignee": names.get(t.assignee_id, ""), "updated": db.epoch(t.updated_at),
              "created": db.epoch(t.created_at), "access": t.id in live,
              "asked": t.asked_level or ""}
             for t, display, username, server in rows]
    if view in ("waiting", "mine"):
        # Most urgent first, then whoever has waited longest.
        items.sort(key=lambda x: (order.get(x["priority"], 9), x["updated"] or 0))
    return {"view": view, "tickets": items,
            "counts": {k: int(counts.get(k) or 0) for k in STATUSES}}


async def _staff_names(s) -> dict[int, str]:
    rows = (await s.execute(select(User.id, User.display, User.username).where(
        User.realm == "house"))).all()
    return {i: (d or u or "")[:60] for i, d, u in rows}


async def staff_list() -> list[dict]:
    """Who a ticket can be given to: house accounts that work the support
    address."""
    async with db.session() as s:
        rows = (await s.execute(select(User).where(
            User.realm == "house", User.disabled.is_(False)).order_by(User.username))
        ).scalars().all()
    out = []
    for u in rows:
        if u.owner or u.role in surfaces.STAFF_ROLES:
            out.append({"id": u.id, "name": _name(u), "role": "owner" if u.owner else u.role})
    return out


_STATE_WORDS = {"active": "paid up", "past_due": "a payment is late",
                "suspended": "suspended for a missed payment", "ending": "set to end",
                "ended": "ended", "cancelled": "cancelled", "failed": "never paid",
                "pending": "waiting for its first payment"}


async def _money_state(s, user_id: int) -> list[dict]:
    """The customer's plans and where each stands. No amounts: support is
    told whether something is paid, not what it costs."""
    rows = (await s.execute(
        select(Subscription, Plan.name).join(Customer, Customer.id == Subscription.customer_id)
        .outerjoin(Plan, Plan.id == Subscription.plan_id)
        .where(Customer.user_id == user_id,
               Subscription.status.not_in(("failed", "pending")))
        .order_by(Subscription.id.desc()).limit(20))).all()
    return [{"plan": name or "", "mode": sub.mode, "status": sub.status,
             "words": _STATE_WORDS.get(sub.status, sub.status),
             "renews": None if sub.cancel_at_period_end else db.epoch(sub.current_period_end),
             "ends": db.epoch(sub.ends_at) or (db.epoch(sub.current_period_end)
                                               if sub.cancel_at_period_end else None),
             "late_since": db.epoch(sub.unpaid_since), "disputed": sub.disputed_at is not None}
            for sub, name in rows]


async def staff_ticket(user: dict, ticket_no: Any, now: float | None = None) -> dict:
    """A ticket as staff see it: every message, internal notes too, who the
    customer is (not their address), their plans and where each stands, the
    server it is about, and whether access is on."""
    _staff(user)
    stamp = _now(now)
    async with db.session() as s:
        t = await _ticket(s, ticket_no)
        rows = (await s.execute(
            select(TicketMessage, User).outerjoin(User, User.id == TicketMessage.author_id)
            .where(TicketMessage.ticket_id == t.id).order_by(TicketMessage.id))).all()
        customer = await s.get(User, t.user_id)
        server = await s.get(Server, t.server_id) if t.server_id else None
        grant = await _latest_grant(s, t.id)
        money = await _money_state(s, t.user_id)
        others = (await s.execute(select(func.count()).select_from(Ticket).where(
            Ticket.user_id == t.user_id, Ticket.id != t.id))).scalar_one()
        names = await _staff_names(s)
        lines = (await s.execute(select(SupportLog).where(SupportLog.ticket_id == t.id)
                                 .order_by(SupportLog.id.desc()).limit(LOG_MOST))
                 ).scalars().all()
    held = server is not None and server.held_at is not None
    return {"number": t.number, "subject": t.subject, "category": t.category,
            "status": t.status, "priority": t.priority, "closed_by": t.closed_by,
            "assignee": names.get(t.assignee_id, ""), "assignee_id": t.assignee_id,
            "created": db.epoch(t.created_at), "updated": db.epoch(t.updated_at),
            "closed": db.epoch(t.closed_at), "asked": t.asked_level or "",
            "customer": {"name": _name(customer) if customer else "(gone)",
                         "since": db.epoch(customer.created_at) if customer else None,
                         "other_tickets": int(others)},
            "plans": money,
            "server": {"id": server.uuid, "name": server.name,
                       "suspended": server.suspended_at is not None,
                       "kept": server.shelved_at is not None, "held": held,
                       "held_why": server.held_why if held else ""} if server else None,
            "messages": [_message_view(m, a, staff_side=True) for m, a in rows],
            "grant": _grant_view(grant, stamp), "may_work": may_work(user),
            "log": [_log_view(x) for x in lines]}


async def staff_reply(user: dict, ticket_no: Any, body: Any, *, internal: bool = False,
                      now: float | None = None) -> dict:
    """An answer the customer is mailed about, or an internal note."""
    _staff(user)
    stamp = _now(now)
    words = text_of(body, BODY_MAX, "a message")
    texts = await _texts("ticket_reply")
    async with db.session() as s:
        t = await _ticket(s, ticket_no, lock=True)
        if t.status == "closed":
            raise SupportError("This ticket is closed. Open it again first.", 409)
        await _room(s, t)
        s.add(TicketMessage(ticket_id=t.id, author_id=int(user["id"]), author_kind="staff",
                            body=words, internal=bool(internal),
                            created_at=db.from_epoch(stamp)))
        sent = False
        if not internal:
            t.status, t.updated_at = "answered", db.from_epoch(stamp)
            customer = await s.get(User, t.user_id)
            if customer is not None and customer.email:
                subject, text = _mail(texts, "ticket_reply", ticket=t.number,
                                      topic=t.subject)
                try:
                    await mail.queue(s, to=customer.email, subject=subject, body=text,
                                     kind="ticket_reply")
                    sent = True
                except mail.MailError as e:
                    log.warning("ticket %s: the reply could not be mailed: %s", t.number, e)
        if t.assignee_id is None and not internal:
            t.assignee_id = int(user["id"])
    if sent:
        mail.kick()
    return await staff_ticket(user, ticket_no, now=stamp)


async def staff_set(user: dict, ticket_no: Any, *, priority: Any = None, assignee: Any = None,
                    status: Any = None, now: float | None = None) -> dict:
    """Priority, who has it, or closing and opening it again."""
    _staff(user)
    stamp = _now(now)
    if priority is not None and priority not in PRIORITIES:
        raise SupportError("That is not a priority.")
    if status is not None and status not in ("open", "closed"):
        raise SupportError("A ticket is closed or opened again.")
    async with db.session() as s:
        t = await _ticket(s, ticket_no, lock=True)
        if priority is not None:
            t.priority = priority
        if assignee is not None:
            if assignee in ("", 0):
                t.assignee_id = None
            else:
                asked = str(assignee)
                who = await s.get(User, int(asked)) if asked.isascii() and asked.isdigit() \
                    and int(asked) <= db.ID_MAX else None
                if who is None or who.realm != "house" or who.disabled or not (
                        who.owner or who.role in surfaces.STAFF_ROLES):
                    raise SupportError("That is not somebody who answers tickets.")
                t.assignee_id = who.id
        if status == "closed" and t.status != "closed":
            await _close(s, t, "staff", "Support closed this ticket.", stamp)
        elif status == "open" and t.status == "closed":
            t.status, t.closed_at, t.closed_by = "open", None, ""
            t.updated_at = db.from_epoch(stamp)
            s.add(TicketMessage(ticket_id=t.id, author_id=None, author_kind="system",
                                body="Support opened this ticket again.", internal=False,
                                created_at=db.from_epoch(stamp)))
    return await staff_ticket(user, ticket_no, now=stamp)


async def ask_access(user: dict, ticket_no: Any, level: Any, now: float | None = None) -> dict:
    """Ask the customer to switch access on, at a level. A line in the
    conversation; the customer decides."""
    if not may_work(user):
        raise SupportError("Your role is not let into customers' servers.", 403)
    stamp = _now(now)
    if level not in LEVELS:
        raise SupportError("Pick how much access to ask for.")
    async with db.session() as s:
        t = await _ticket(s, ticket_no, lock=True)
        if t.status == "closed" or not t.server_id:
            raise SupportError("Access can only be asked for on an open ticket about a "
                               "server.", 409)
        server = await s.get(Server, t.server_id)
        s.add(TicketMessage(
            ticket_id=t.id, author_id=int(user["id"]), author_kind="system", internal=False,
            created_at=db.from_epoch(stamp),
            body=(f"{_name(await s.get(User, int(user['id'])))} asks to be let into "
                  f"{server.name if server else 'your server'}: {LEVEL_WORDS[level]}. If "
                  "you agree, switch access on below. You can switch it off at any time.")))
        t.asked_level, t.status, t.updated_at = level, "answered", db.from_epoch(stamp)
    return await staff_ticket(user, ticket_no, now=stamp)


# --- staff in a customer's server ------------------------------------------------------


async def acting_for(user: dict | None, server_id: str | None,
                     now: float | None = None) -> dict | None:
    """The grant this staff account works on this server under now, as the
    request carries it (`acting_under`), or None. The widest level wins
    when there are two (a ticket's and the owner's emergency access)."""
    if not server_id or not may_work(user):
        return None
    stamp = _now(now)
    async with db.session() as s:
        server = await s.get(Server, str(server_id))
        if server is None or server.kind != wall.SOLD or server.owner_id is None:
            return None
        rows = (await s.execute(
            select(AccessGrant, Ticket).outerjoin(Ticket, Ticket.id == AccessGrant.ticket_id)
            .where(AccessGrant.server_id == server.uuid, AccessGrant.ended_at.is_(None),
                   AccessGrant.expires_at > db.from_epoch(stamp)))).all()
    best: tuple[AccessGrant, Ticket | None] | None = None
    for g, t in rows:
        if g.emergency:
            if not user.get("owner"):
                continue
        elif t is None or t.status == "closed" or t.user_id != server.owner_id \
                or t.server_id != server.uuid:
            continue
        if best is None or _RANK[g.level] > _RANK[best[0].level]:
            best = (g, t)
    if best is None:
        return None
    g, t = best
    return {"server": server.uuid, "server_name": server.name, "grant_id": g.id,
            "level": g.level, "perms": sorted(LEVELS[g.level]),
            "customer_id": server.owner_id, "ticket": t.number if t else None,
            "ticket_id": t.id if t else None, "emergency": bool(g.emergency),
            "until": db.epoch(g.expires_at)}


RECHECK = 15                     # seconds between checks of a long-lived look
ENDED = "The customer's access for support has ended."


async def still(user: dict, server_id: str, permission: str) -> bool:
    """Whether the grant a long-lived request (the console's socket or
    stream) started under, or one that replaced it, still holds this."""
    fresh = await acting_for(user, server_id)
    return fresh is not None and permission in fresh["perms"]


# What a request under a grant is, in the customer's words. `{path}` and the
# like come from the request; GETs marked `quiet` are written once per ten
# minutes per grant (a page that polls is one look, not a hundred).
_SHAPES: list[tuple[str, re.Pattern, str, bool]] = [
    (m, re.compile(f"^{p}$"), w, q) for m, p, w, q in (
        ("POST", r"/command", "sent the command: {command}", False),
        ("POST", r"/action/start_server", "started the server", False),
        ("POST", r"/action/stop_server", "stopped the server", False),
        ("POST", r"/action/restart_server", "restarted the server", False),
        ("POST", r"/action/kill_server", "forced the server to stop", False),
        ("GET", r"/console(/stream|/socket)?", "read the console", True),
        ("GET", r"/logs", "read the server's logs", True),
        ("GET", r"/stats", "", True),
        ("GET", r"/support", "", True),
        ("GET", r"/files", "looked at the files in {path}", True),
        ("GET", r"/files/usage", "", True),
        ("GET", r"/files/read", "opened the file {path}", True),
        ("GET", r"/files/download", "downloaded the file {path}", False),
        ("GET", r"/files/search", "searched the files for {q}", True),
        ("POST", r"/files/transfer", "asked to {mode} the file {path}", False),
        ("POST", r"/files/write", "changed the file {path}", False),
        ("POST", r"/files/create", "made {name} in {parent}", False),
        ("POST", r"/files/delete", "deleted {paths}", False),
        ("POST", r"/files/rename", "renamed {path} to {new_name}", False),
        ("POST", r"/files/extract", "unpacked {path}", False),
        ("POST", r"/files/upload", "uploaded a file to {folder}", False),
        ("GET", r"/configs", "looked at the settings files", True),
        ("GET", r"/configs/read", "opened the settings file {path}", True),
        ("POST", r"/configs/write", "changed the settings file {path}", False),
        ("GET", r"/properties", "read server.properties", True),
        ("POST", r"/properties", "changed server.properties: {updates}", False),
        ("GET", r"/players", "looked at the players", True),
        ("POST", r"/players/action", "players: {action} {name}", False),
        ("POST", r"/players/bulk", "players: {action} {names}", False),
        ("POST", r"/players/note", "wrote a note on the player {name}", False),
        ("POST", r"/players/whitelist-mode", "changed the whitelist", False),
    )]
_seen: dict[tuple[int, str], float] = {}
QUIET = 600


def _value(value: Any) -> str:
    if isinstance(value, dict):
        value = ", ".join(f"{k}" for k in list(value)[:20])
    elif isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in list(value)[:20])
    words = _CONTROL.sub("", " ".join(str(value if value is not None else "").split()))
    return words[:200] or "(nothing)"


def _fill(key: str, values: dict) -> str:
    # A folder named as "." (or not named) is the server's top folder.
    if key in ("path", "folder", "parent") and str(values.get(key) or "").strip() in (
            "", ".", "./", "/"):
        return "the top folder"
    return _value(values.get(key))


def words_for(method: str, rest: str, values: dict) -> tuple[str, bool] | None:
    """(words, quiet) for a request under a grant, `rest` being the path
    after the server's id; None for one that is not written (a poll)."""
    for m, pattern, words, quiet in _SHAPES:
        if m == method and pattern.match(rest or "/"):
            if not words:
                return None
            filled = re.sub(r"\{([a-z_]+)\}", lambda x: _fill(x.group(1), values), words)
            return filled, quiet
    return (f"did {method} {rest or '/'}", method == "GET")


async def note(acting: dict, user: dict, method: str, rest: str, values: dict,
               now: float | None = None) -> None:
    """Write one action under a grant in the customer's log. Never raises:
    the action is done; a log that cannot be written is logged here."""
    stamp = _now(now)
    found = words_for(method, rest, values)
    if found is None:
        return
    words, quiet = found
    key = (int(acting["grant_id"]), words)
    if quiet:
        if stamp - _seen.get(key, 0) < QUIET:
            return
        _seen[key] = stamp
        if len(_seen) > 5000:
            for k, at in list(_seen.items()):
                if stamp - at >= QUIET:
                    _seen.pop(k, None)
    who = (user.get("display") or user.get("username") or "support")[:60]
    try:
        async with db.session() as s:
            _logline(s, customer_id=int(acting["customer_id"]), server_id=acting["server"],
                     server_name=acting.get("server_name") or "",
                     ticket_id=acting.get("ticket_id"), grant_id=int(acting["grant_id"]),
                     actor=who + (" (emergency access)" if acting.get("emergency") else ""),
                     words=words[:1].upper() + words[1:] + ".", stamp=stamp)
    except Exception as e:      # noqa: BLE001
        log.error("could not write the support log for grant %s: %s", acting.get("grant_id"),
                  e)


async def server_card(acting: dict, now: float | None = None) -> dict:
    """The server staff are working on, under its grant: what the support
    address shows above the console."""
    async with db.session() as s:
        server = await s.get(Server, acting["server"])
        customer = await s.get(User, int(acting["customer_id"]))
        ticket = await s.get(Ticket, acting["ticket_id"]) if acting.get("ticket_id") else None
    if server is None:
        raise SupportError("That server is gone.", 404)
    return {"id": server.uuid, "name": server.name, "loader": server.template,
            "minecraft": server.mc_version, "port": server.port,
            "memory_mb": int((server.limits or {}).get("memory_mb") or 0),
            "installing": server.status == "installing",
            "suspended": server.suspended_at is not None, "held": server.held_at is not None,
            "customer": _name(customer) if customer else "(gone)",
            "ticket": {"number": ticket.number, "subject": ticket.subject} if ticket else None,
            "level": acting["level"], "words": LEVEL_WORDS[acting["level"]],
            "may": acting["perms"], "until": acting["until"],
            "emergency": bool(acting.get("emergency"))}


# --- grants running out ----------------------------------------------------------------------


async def sweep(now: float | None = None) -> int:
    """End the grants whose time is up, with a line in each customer's log.
    Returns how many. The guard never needed this to refuse them: an expired
    grant opens nothing. This only says so."""
    stamp = _now(now)
    done = 0
    async with db.session() as s:
        rows = (await s.execute(
            select(AccessGrant).where(AccessGrant.ended_at.is_(None),
                                      AccessGrant.expires_at <= db.from_epoch(stamp))
            .order_by(AccessGrant.id).limit(200).with_for_update(skip_locked=True))
        ).scalars().all()
        for g in rows:
            ended = (await s.execute(
                update(AccessGrant).where(AccessGrant.id == g.id,
                                          AccessGrant.ended_at.is_(None))
                .values(ended_at=db.from_epoch(stamp), ended_why="expired")
                .execution_options(synchronize_session=False))).rowcount
            if not ended:
                continue
            server = await s.get(Server, g.server_id)
            if server is None or server.owner_id is None:
                continue
            _logline(s, customer_id=server.owner_id, server=server, ticket_id=g.ticket_id,
                     grant_id=g.id, actor="BlessForge", stamp=stamp,
                     words=("The owner's emergency access ended." if g.emergency else
                            f"Support's access ended: its {GRANT_HOURS} hours were up."))
            done += 1
    return done


async def run_forever() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await sweep()
        except Exception as e:      # noqa: BLE001 -- tried again next minute
            log.warning("ending expired support grants failed: %s", e)
