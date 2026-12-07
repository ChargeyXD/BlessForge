"""Reports of abuse, what is decided about them, and the owner's emergency
access to a sold server.

Anybody can report a sold server from the home page: illegal content, an
attack coming from it, something against the acceptable use policy. That is
the EU's "notice and action" (Digital Services Act, article 16): a report
says why and where, gives a name and an address (except for child sexual
abuse material, where nobody has to say who they are), and states that it
is made in good faith. Whoever reported it is told it arrived, and later
what was decided.

The owner and admins read reports at the support address, find which sold
server one is about, and decide: nothing to do, a warning, or a HOLD. A
held server is stopped and cannot be started (allowances.suspended reads
`held_at`, the agent refuses it too) until the hold is lifted. The customer
is mailed a statement of reasons (article 17): what was done, why, on which
ground, that no automated means decided it, and how to disagree. Each step
is written in the customer's support log.

EMERGENCY ACCESS is the owner's alone, for abuse and legal duties that
cannot wait for a customer to open a ticket: full control of one sold
server for EMERGENCY_MINUTES, after a fresh two-factor code and a written
reason, which the customer is mailed at once. It is a grant like a
customer's (app/support.py) with no ticket, so the wall, the permission
check and the log treat it the same.

A report is typed by anybody: it is kept and shown as plain text, never
mailed back to whoever reported it (the address they give could be anyone's)
and never forwarded to the customer. What the customer is told is what
staff wrote.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any

from sqlalchemy import func, or_, select

from app import auth, db, engine, mail, support, throttle, wall
from app.db.models import AccessGrant, Node, Notice, Server, User

log = logging.getLogger(__name__)

CATEGORIES = {
    "illegal": "Illegal content",
    "csam": "Child sexual abuse material",
    "attack": "Attacks, malware or phishing from a server",
    "copyright": "Copyright or trademark",
    "terms": "Something else against the acceptable use policy",
}
# Who reported it may stay unnamed for these (DSA article 16(2)(c)).
NAMELESS = frozenset({"csam"})
DECISIONS = {"no_action": "Nothing to do", "warned": "A warning to the customer",
             "held": "The server stopped until we lift it"}
GROUNDS = {"law": "the law", "terms": "our acceptable use policy"}
TARGET_MAX = 300
BODY_MAX = 5000
NAME_MAX = 120
STATEMENT_MIN = 20
STATEMENT_MAX = 3000
REASON_MIN = 20
REASON_MAX = 1000
LIST_MOST = 200
FIND_MOST = 20
EMERGENCY_MINUTES = support.EMERGENCY_MINUTES

REPORTS_NETWORK = throttle.Limit("abuse.network", free=5, window=3600)

_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


class AbuseError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _text(value: Any, most: int, what: str, *, line: bool = False,
          least: int = 1) -> str:
    try:
        words = support.text_of(value, most, what, line=line)
    except support.SupportError as e:
        raise AbuseError(str(e)) from None
    if len(words) < least:
        raise AbuseError(f"Write a little more for {what}: at least {least} characters.")
    return words


def may_handle(user: dict | None) -> bool:
    """The owner and admins: reports name people and describe what may be
    illegal, and a decision can stop a customer's server."""
    return bool(user) and (user.get("realm") or "house") == "house" and (
        bool(user.get("owner")) or user.get("role") == "admin")


def _handler(user: dict | None) -> dict:
    if not may_handle(user):
        raise AbuseError("Reports are handled by the owner and admins.", 403)
    return user


async def _alert(detail: str) -> None:
    await auth.audit(actor="abuse", action="abuse.alert", detail=detail[:500], ok=False,
                     door="support")


# --- a report, from the home page ------------------------------------------------------


def form() -> dict:
    """What the report form needs."""
    return {"categories": CATEGORIES, "nameless": sorted(NAMELESS),
            "most": {"target": TARGET_MAX, "body": BODY_MAX, "name": NAME_MAX}}


async def report(values: dict, *, ip: str = "", now: float | None = None) -> dict:
    """Anybody reports a server. Returns its number and when it arrived."""
    stamp = _now(now)
    category = str(values.get("category") or "")
    if category not in CATEGORIES:
        raise AbuseError("Pick what the report is about.")
    target = _text(values.get("target"), TARGET_MAX, "where it is", line=True)
    body = _text(values.get("body"), BODY_MAX, "what is wrong", least=10)
    name = str(values.get("name") or "").strip()
    email = str(values.get("email") or "").strip()
    name = _text(name, NAME_MAX, "your name", line=True) if name else ""
    if email and (len(email) > 254 or not _EMAIL.match(email)):
        raise AbuseError("That email address does not look right.")
    if category not in NAMELESS and (not name or not email):
        raise AbuseError("Give your name and an email address, so that we can tell you what "
                         "we decided.")
    if values.get("good_faith") is not True:
        raise AbuseError("Confirm that what you report is, as far as you know, accurate and "
                         "complete.")
    net = throttle.network(ip) if ip else ""
    if net:
        wait = await throttle.attempt(REPORTS_NETWORK, net, stamp)
        if wait:
            raise AbuseError("That is a lot of reports at once. Try again "
                             f"{throttle.words(wait)}.", 429)
    # The receipt goes to the address given, which could be anybody's: at
    # most a few to one address an hour, and it holds nothing that was typed.
    receipt = bool(email) and not await throttle.attempt(throttle.MAIL_ADDRESS, email.lower(),
                                                         stamp)
    texts = await support._texts("report_received") if receipt else {}
    async with db.session() as s:
        row = Notice(number=support.number("R"), category=category, target=target,
                     body=body, reporter_name=name, reporter_email=email.lower(),
                     state="new", created_at=db.from_epoch(stamp))
        s.add(row)
        await s.flush()
        no = row.number
        if receipt:
            subject, text = support._mail(texts, "report_received", report=no,
                                          received=support._when(stamp))
            try:
                await mail.queue(s, to=email, subject=subject, body=text,
                                 kind="report_received")
            except mail.MailError as e:
                receipt = False
                log.warning("report %s: the receipt could not be mailed: %s", no, e)
    if receipt:
        mail.kick()
    await _alert(f"new report {no} ({CATEGORIES[category].lower()}): {target[:120]}")
    return {"number": no, "received": stamp}


# --- the staff's side ----------------------------------------------------------------------


async def _server_view(s, server: Server | None) -> dict | None:
    if server is None:
        return None
    owner = await s.get(User, server.owner_id) if server.owner_id else None
    node = await s.get(Node, server.node_id) if server.node_id else None
    return {"id": server.uuid, "name": server.name, "port": server.port,
            "machine": (node.name if node else server.node_id) or "",
            "customer": support._name(owner) if owner else "(gone)",
            "held": server.held_at is not None, "held_at": db.epoch(server.held_at),
            "held_why": server.held_why or "", "suspended": server.suspended_at is not None}


def _row_view(n: Notice) -> dict:
    return {"number": n.number, "category": n.category,
            "kind": CATEGORIES.get(n.category, n.category), "target": n.target,
            "state": n.state, "decision": n.decision, "created": db.epoch(n.created_at),
            "decided": db.epoch(n.decided_at), "linked": bool(n.server_id)}


async def reports(user: dict, state: str = "new") -> dict:
    """New reports oldest first (the longest waiting at the top), decided
    ones newest first."""
    _handler(user)
    if state not in ("new", "decided"):
        raise AbuseError("There is no such list.")
    q = select(Notice).where(Notice.state == state)
    q = q.order_by(Notice.created_at if state == "new" else Notice.decided_at.desc())
    async with db.session() as s:
        rows = (await s.execute(q.limit(LIST_MOST))).scalars().all()
        counts = dict((await s.execute(select(Notice.state, func.count()).group_by(
            Notice.state))).all())
    return {"state": state, "reports": [_row_view(n) for n in rows],
            "counts": {k: int(counts.get(k) or 0) for k in ("new", "decided")}}


async def _notice(s, no: Any, *, lock: bool = False) -> Notice:
    number = support._number_of(no)
    q = select(Notice).where(Notice.number == number)
    if lock:
        q = q.with_for_update()
    row = (await s.execute(q)).scalar_one_or_none() if number else None
    if row is None:
        raise AbuseError("There is no report with that number.", 404)
    return row


async def _emergency_view(s, server_id: str | None, stamp: float) -> dict | None:
    if not server_id:
        return None
    g = (await s.execute(select(AccessGrant).where(
        AccessGrant.server_id == server_id, AccessGrant.emergency.is_(True),
        AccessGrant.ended_at.is_(None), AccessGrant.expires_at > db.from_epoch(stamp))
        .order_by(AccessGrant.id.desc()).limit(1))).scalar_one_or_none()
    return None if g is None else {"until": db.epoch(g.expires_at), "reason": g.reason,
                                   "since": db.epoch(g.created_at)}


async def one(user: dict, no: Any, now: float | None = None) -> dict:
    """A report as its handlers see it: what was reported and by whom, the
    server it was found to be about, and what was decided."""
    _handler(user)
    stamp = _now(now)
    async with db.session() as s:
        n = await _notice(s, no)
        server = await s.get(Server, n.server_id) if n.server_id else None
        by = await s.get(User, n.decided_by) if n.decided_by else None
        return {**_row_view(n), "body": n.body,
                "reporter": {"name": n.reporter_name, "email": n.reporter_email},
                "statement": n.statement, "ground": n.ground,
                "decided_by": support._name(by) if by else "",
                "released": db.epoch(n.released_at),
                "server": await _server_view(s, server),
                "emergency": await _emergency_view(s, n.server_id, stamp),
                "owner": bool(user.get("owner"))}


async def find(user: dict, text: Any) -> list[dict]:
    """Sold servers by the port players join on, or by part of the name."""
    _handler(user)
    words = str(text or "").strip()[:60]
    if not words or "\x00" in words:    # no name or port holds a NUL
        return []
    port = words.rsplit(":", 1)[-1]
    q = select(Server).where(Server.kind == wall.SOLD)
    if port.isascii() and port.isdigit() and len(port) <= 5:
        q = q.where(Server.port == int(port))
    else:
        safe = words.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        q = q.where(or_(func.lower(Server.name).like(f"%{safe.lower()}%", escape="\\")))
    async with db.session() as s:
        rows = (await s.execute(q.order_by(Server.name).limit(FIND_MOST))).scalars().all()
        return [await _server_view(s, x) for x in rows]


async def _sold(s, server_id: Any) -> Server:
    server = await s.get(Server, str(server_id or "")) if server_id else None
    if server is None or server.kind != wall.SOLD or server.owner_id is None:
        raise AbuseError("There is no sold server with that id.", 404)
    return server


async def link(user: dict, no: Any, server_id: Any, now: float | None = None) -> dict:
    """Say which sold server a report is about (or, with none, that it was
    not this one after all). Only while it is undecided."""
    _handler(user)
    async with db.session() as s:
        n = await _notice(s, no, lock=True)
        if n.state != "new":
            raise AbuseError("This report is decided; what it was about stays as it was.",
                             409)
        n.server_id = (await _sold(s, server_id)).uuid if server_id else None
    return await one(user, no, now)


async def decide(user: dict, no: Any, *, decision: Any, ground: Any = "", statement: Any,
                 now: float | None = None) -> dict:
    """Decide a report. A warning and a hold need the server it is about;
    both are mailed to its customer with the statement and its ground."""
    _handler(user)
    stamp = _now(now)
    if decision not in DECISIONS:
        raise AbuseError("Pick what was decided.")
    ground = str(ground or "")
    if decision != "no_action" and ground not in GROUNDS:
        raise AbuseError("Say what it breaks: the law, or the acceptable use policy.")
    if decision == "no_action":
        ground = ""
    words = _text(statement, STATEMENT_MAX, "the reasons", least=STATEMENT_MIN)
    names = ["report_decided"] + (["server_warned"] if decision == "warned" else []) \
        + (["server_held"] if decision == "held" else [])
    texts = await support._texts(*names)
    stop = None
    async with db.session() as s:
        n = await _notice(s, no, lock=True)
        if n.state != "new":
            raise AbuseError("This report is decided already.", 409)
        server = await s.get(Server, n.server_id) if n.server_id else None
        if decision != "no_action" and server is None:
            raise AbuseError("Find the server it is about first.", 409)
        n.state, n.decision, n.ground, n.statement = "decided", decision, ground, words
        n.decided_by, n.decided_at = int(user["id"]), db.from_epoch(stamp)
        mails = []
        if n.reporter_email:
            mails.append((n.reporter_email, "report_decided", {
                "report": n.number,
                "decision": ("We found nothing we have to act on, so nothing was done."
                             if decision == "no_action" else
                             "We acted on it: the customer was told, and "
                             + ("the server was stopped." if decision == "held"
                                else "warned."))}))
        if server is not None and decision != "no_action":
            customer = await s.get(User, server.owner_id)
            if decision == "held" and server.held_at is None:
                server.held_at, server.held_why = db.from_epoch(stamp), words[:600]
                stop = server.uuid
            if customer is not None and customer.email:
                kind = "server_held" if decision == "held" else "server_warned"
                mails.append((customer.email, kind, {
                    "server": server.name, "why": words, "ground": GROUNDS[ground]}))
            support._logline(
                s, customer_id=server.owner_id, server=server, actor="BlessForge",
                stamp=stamp,
                words=(f"We stopped this server after a report: {words}" if decision == "held"
                       else f"We warned you about this server after a report: {words}")[:600])
        for to, kind, values in mails:
            subject, text = support._mail(texts, kind, **values)
            try:
                await mail.queue(s, to=to, subject=subject, body=text, kind=kind)
            except mail.MailError as e:
                log.warning("report %s: the %s mail could not be sent: %s", n.number, kind, e)
        server_name = server.name if server is not None else ""
    if mails:
        mail.kick()
    await auth.audit(actor=user["username"], action="abuse.decided", server_id=stop or "",
                     detail=f"report {support._number_of(no)}: {decision}"
                            + (f" ({server_name})" if server_name else ""))
    if stop:
        try:
            await engine.power(stop, "stop_server")
        except Exception as e:      # noqa: BLE001 -- it cannot start again either way
            log.warning("held server %s could not be stopped now: %s", stop, e)
            await _alert(f"{server_name} is held but could not be stopped just now: stop "
                         "it from the panel's machine view if it is still running")
    return await one(user, no, now=stamp)


async def release(user: dict, no: Any, statement: Any, now: float | None = None) -> dict:
    """Lift the hold a report's decision put on its server."""
    _handler(user)
    stamp = _now(now)
    words = _text(statement, STATEMENT_MAX, "why it is lifted", least=STATEMENT_MIN)
    texts = await support._texts("server_released")
    async with db.session() as s:
        n = await _notice(s, no, lock=True)
        server = await s.get(Server, n.server_id) if n.server_id else None
        if n.decision != "held" or server is None or server.held_at is None:
            raise AbuseError("This report did not stop a server that is still stopped.", 409)
        server.held_at, server.held_why = None, ""
        n.released_at = db.from_epoch(stamp)
        customer = await s.get(User, server.owner_id)
        support._logline(s, customer_id=server.owner_id, server=server, actor="BlessForge",
                         stamp=stamp,
                         words=f"We lifted the stop on this server: {words}"[:600])
        sent = False
        if customer is not None and customer.email:
            subject, text = support._mail(texts, "server_released", server=server.name,
                                          why=words)
            try:
                await mail.queue(s, to=customer.email, subject=subject, body=text,
                                 kind="server_released")
                sent = True
            except mail.MailError as e:
                log.warning("report %s: the release could not be mailed: %s", n.number, e)
        sid = server.uuid
    if sent:
        mail.kick()
    await auth.audit(actor=user["username"], action="abuse.released", server_id=sid,
                     detail=f"report {support._number_of(no)}")
    return await one(user, no, now=stamp)


# --- the owner's emergency access ------------------------------------------------------------


async def emergency(user: dict, server_id: Any, reason: Any,
                    now: float | None = None) -> dict:
    """Full control of one sold server for EMERGENCY_MINUTES, for the owner,
    with a reason the customer is mailed. The caller has checked the owner's
    fresh two-factor code. A new one replaces one that is on."""
    if not user.get("owner"):
        raise AbuseError("Only the owner has emergency access.", 403)
    stamp = _now(now)
    words = _text(reason, REASON_MAX, "the reason", least=REASON_MIN)
    texts = await support._texts("emergency_access")
    until = stamp + EMERGENCY_MINUTES * 60
    async with db.session() as s:
        server = await _sold(s, server_id)
        await s.execute(select(Server.uuid).where(Server.uuid == server.uuid)
                        .with_for_update())
        for g in (await s.execute(select(AccessGrant).where(
                AccessGrant.server_id == server.uuid, AccessGrant.emergency.is_(True),
                AccessGrant.ended_at.is_(None)))).scalars().all():
            g.ended_at, g.ended_why = db.from_epoch(stamp), "replaced"
        g = AccessGrant(ticket_id=None, server_id=server.uuid, level="full",
                        granted_by=int(user["id"]), emergency=True, reason=words,
                        created_at=db.from_epoch(stamp), expires_at=db.from_epoch(until))
        s.add(g)
        await s.flush()
        me = await s.get(User, int(user["id"]))
        support._logline(
            s, customer_id=server.owner_id, server=server, grant_id=g.id, stamp=stamp,
            actor=f"{support._name(me)} (the owner)",
            words=(f"Opened this server with emergency access, until "
                   f"{support._when(until)} at the latest: {words}")[:600])
        customer = await s.get(User, server.owner_id)
        sent = False
        if customer is not None and customer.email:
            subject, text = support._mail(texts, "emergency_access", server=server.name,
                                          why=words, until=support._when(until))
            try:
                await mail.queue(s, to=customer.email, subject=subject, body=text,
                                 kind="emergency_access")
                sent = True
            except mail.MailError as e:
                log.warning("emergency access to %s could not be mailed: %s", server.uuid, e)
        sid, name = server.uuid, server.name
    if sent:
        mail.kick()
    await auth.audit(actor=user["username"], action="support.emergency", server_id=sid,
                     detail=f"{name}, until {support._when(until)}: {words}"[:500])
    await _alert(f"the owner used emergency access to {name}")
    return {"server": sid, "name": name, "until": until}


async def end_emergency(user: dict, server_id: Any, now: float | None = None) -> int:
    """End the owner's emergency access to a server now. Returns how many
    grants it ended (0 or 1)."""
    if not user.get("owner"):
        raise AbuseError("Only the owner has emergency access.", 403)
    stamp = _now(now)
    async with db.session() as s:
        server = await _sold(s, server_id)
        live = (await s.execute(select(AccessGrant).where(
            AccessGrant.server_id == server.uuid, AccessGrant.emergency.is_(True),
            AccessGrant.ended_at.is_(None),
            AccessGrant.expires_at > db.from_epoch(stamp)))).scalars().all()
        for g in live:
            g.ended_at, g.ended_why = db.from_epoch(stamp), "ended"
            support._logline(s, customer_id=server.owner_id, server=server, grant_id=g.id,
                             actor="BlessForge", stamp=stamp,
                             words="The owner's emergency access ended.")
    return len(live)
