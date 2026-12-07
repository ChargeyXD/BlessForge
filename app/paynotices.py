"""Payment notices: what Stripe tells us, stored once and applied once.

Stripe reports everything that matters to an order by calling an address of
ours: a payment went through, a renewal failed, a customer cancelled, a bank
took the money back. Nothing a browser says is believed about money, so
these calls are the only thing that opens, renews or takes back a server.
That makes this the most attractive address on the site to forge a request
to, and the one where losing a request costs somebody the thing they paid
for. Hence the shape:

  * AT THE DOOR (`receive`) a notice is checked and stored, and nothing
    else. The body is capped in size before it is read. Its signature is
    checked on the exact bytes that arrived, with the signing secret of the
    mode the address belongs to, and must be fresh. Only then is it parsed,
    and it has to agree about which mode it is from. It is stored under
    Stripe's own id for it, so the same notice delivered twice is one row,
    and Stripe is answered at once.

  * A WORKER (`drain`) applies what was stored, in every process, a little
    at a time. A notice is claimed before it is worked on and the claim
    lapses if the process dies. Two notices about the same customer are
    never worked on at the same moment, in any process. What applies a
    notice (a function registered with `on`) reads the thing the notice is
    about from Stripe again and makes our records match it, so the order
    notices arrive in does not matter and running one twice changes
    nothing. A failure is tried again with growing pauses for about two
    days, then left as failed for a person to look at.

  * CATCH-UP (`catch_up`) asks Stripe what it could not deliver, every
    hour, and what it sent nowhere while no address was registered. Each
    notice found goes through the same store, so one that also arrives the
    usual way is still one row.

What is stored holds names and addresses. No route returns it, no log line
quotes it, and it is blanked after KEEP_PAYLOAD_DAYS.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
import traceback
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from sqlalchemy import func, null, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from app import auth, db, stripeapi, stripelink, surfaces, vault
from app.db.models import Meta, StripeRef, WebhookEvent

log = logging.getLogger("blessforge.paynotices")

PROVIDER = "stripe"
MODES = stripeapi.MODES
# The largest body read from a caller nobody has checked yet. Stripe's
# notices carry one object and run to tens of kilobytes; one that is ever
# larger than this is refused here and found by catch-up instead.
MAX_BYTES = 1024 * 1024
# How long one process may hold a notice before another may take it, and
# how long what applies it may run. The first has to outlast the second.
CLAIM_SECONDS = 300
HANDLER_SECONDS = 120
# The pause after each failed try. Twelve tries over about two days.
RETRY_AFTER = (10, 30, 120, 600, 1800, 3600, 2 * 3600, 4 * 3600, 8 * 3600,
               12 * 3600, 24 * 3600)
MAX_ATTEMPTS = len(RETRY_AFTER) + 1
KEEP_PAYLOAD_DAYS = 90
IDLE_SECONDS = 15
# Catch-up: how often Stripe is asked what it could not deliver, how far
# back it is asked about the time an address was missing, and the most that
# is read in one go.
CATCH_UP_EVERY = 3600
GAP_DAYS = 3
CATCH_UP_PAGES = 20

STATES = ("received", "applied", "ignored", "failed")

_wake: asyncio.Event | None = None


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def kick() -> None:
    """Something was stored: do not wait for the next round."""
    if _wake is not None:
        _wake.set()


# --- at the door ----------------------------------------------------------------------


class Refused(Exception):
    """A notice that was not taken. `why` is for our log; the caller is told
    nothing but the status."""

    def __init__(self, status: int, why: str):
        super().__init__(why)
        self.status = status
        self.why = why


_refusals: dict[str, float] = {}

# Refused calls are also COUNTED, per mode. Stripe's own notices carry a
# good signature, so a few refusals are a secret that changed or a clock
# that drifted; many in a short time are somebody trying their luck. Past
# ALERT_AFTER of them within ALERT_WINDOW seconds (in the process that took
# them) the owner is told, at most once per ALERT_EVERY. The count itself is
# added to the database by the notice worker's next round, not at each
# call: a call anybody can make must not be a write. A refusal for want of
# a signing secret (503) is ours, not a caller's, and is not counted.
ALERT_AFTER = 20
ALERT_WINDOW = 600
ALERT_EVERY = 3600
COUNTED = (400, 413)
REFUSED_KEY = "notices.refused."            # + mode: the Meta row of the count
_pending: dict[str, int] = {m: 0 for m in MODES}
_pending_first: dict[str, float] = {}
_pending_last: dict[str, float] = {}
_recent: dict[str, deque] = {m: deque(maxlen=ALERT_AFTER) for m in MODES}
_alerted: dict[str, float] = {}


def _log_refusal(mode: str, why: str) -> None:
    """Once a minute per reason: this address can be called by anybody, and
    a log that grows with every bad call is its own way in."""
    now = time.monotonic()
    key = f"{mode}:{why}"
    if now - _refusals.get(key, -1e9) >= 60:
        _refusals[key] = now
        log.warning("a call to the %s notice address was refused: %s", mode, why)


def _count(mode: str, status: int, stamp: float) -> bool:
    """Count one refused call. True when it is time to tell the owner."""
    if mode not in MODES or status not in COUNTED:
        return False
    if not _pending[mode]:
        _pending_first[mode] = stamp
    _pending[mode] += 1
    _pending_last[mode] = max(stamp, _pending_last.get(mode, stamp))
    recent = _recent[mode]
    recent.append(stamp)
    if len(recent) < ALERT_AFTER or recent[0] < stamp - ALERT_WINDOW:
        return False
    if stamp - _alerted.get(mode, float("-inf")) < ALERT_EVERY:
        return False
    _alerted[mode] = stamp
    return True


async def _add_up() -> None:
    """Add what this process has counted to the count kept in the database
    (for the Payments screen, which another process may serve). What
    cannot be written now is kept for the next round."""
    for mode in MODES:
        n, last = _pending[mode], _pending_last.get(mode)
        first = _pending_first.get(mode, last)
        if not n or last is None:
            continue
        _pending[mode] = 0
        try:
            async with db.session() as s:
                if db.dialect() == "sqlite":
                    await s.execute(text("UPDATE meta SET key = key WHERE key = ''"))
                row = await s.get(Meta, REFUSED_KEY + mode, with_for_update=True)
                if row is None:
                    s.add(Meta(key=REFUSED_KEY + mode,
                               value={"count": n, "first": first, "last": last}))
                else:
                    was = dict(row.value or {})
                    row.value = {"count": int(was.get("count") or 0) + n,
                                 "first": was.get("first") or first,
                                 "last": max(float(was.get("last") or 0), last)}
        except Exception as e:          # noqa: BLE001 -- counted again next round
            _pending[mode] += n
            log.warning("refused notices could not be counted: %s", type(e).__name__)


async def refused_counts() -> dict[str, dict[str, Any]]:
    """How many calls to each mode's address were refused, first and last."""
    async with db.session() as s:
        rows = {r.key: dict(r.value or {}) for r in (await s.execute(select(Meta).where(
            Meta.key.in_([REFUSED_KEY + m for m in MODES])))).scalars().all()}
    out = {}
    for mode in MODES:
        got = rows.get(REFUSED_KEY + mode, {})
        out[mode] = {"count": int(got.get("count") or 0) + _pending[mode],
                     "first": got.get("first") or (_pending_first.get(mode)
                                                   if _pending[mode] else None),
                     "last": max(float(got.get("last") or 0),
                                 _pending_last.get(mode, 0.0)) or None}
    return out


async def _secret(mode: str) -> str | None:
    # Named outright, not built from `mode`: which keys the code uses is
    # checked against these very lines (dev/tools/test_site.py).
    return await (vault.use("stripe.webhook.live") if mode == "live"
                  else vault.use("stripe.webhook.test"))


async def receive(mode: str, payload: bytes, header: Any, *,
                  now: float | None = None) -> dict[str, Any]:
    """Check a notice that arrived at `mode`'s address and store it.

    Returns {"new": bool, "event": id}; raises Refused. Nothing in the body
    is looked at before its signature has been checked.
    """
    if mode not in MODES:
        raise Refused(404, "mode")
    try:
        if len(payload) > MAX_BYTES:
            raise Refused(413, "too big")
        secret = await _secret(mode)
        if not secret:
            # Not connected (or the secret was taken away). Stripe tries
            # again for days, so connecting in the meantime loses nothing.
            raise Refused(503, "no signing secret is stored")
        try:
            stripeapi.verify(payload, header, secret, now=now)
        except stripeapi.BadSignature as e:
            raise Refused(400, f"signature {e.reason}") from None
        try:
            event = stripeapi.parse(payload)
        except ValueError as e:
            raise Refused(400, f"signed, but {e}") from None
        if bool(event.get("livemode")) != (mode == "live"):
            # Signed with this mode's secret and about the other mode: the
            # two addresses are wired across at Stripe.
            raise Refused(400, "it is from the other mode")
        try:
            new = await store(mode, event, now=now)
        except ValueError as e:
            raise Refused(400, f"signed, but {e}") from None
    except Refused as e:
        _log_refusal(mode, e.why)
        if _count(mode, e.status, time.time() if now is None else now):
            await auth.audit(
                actor="stripe", action="billing.alert", ok=False, door=surfaces.CONSOLE,
                detail=f"{ALERT_AFTER} calls to the {mode} address for payment notices "
                       f"were refused within {ALERT_WINDOW // 60} minutes (the last: "
                       f"{e.why}). Nothing they said was taken. Stripe's own notices "
                       "are signed, so this is somebody trying, or Stripe sending with a "
                       "signing secret that changed: if Stripe's dashboard shows failing "
                       "deliveries, press Connect again at Payments.")
        raise
    return {"new": new, "event": event["id"]}


def _subject(obj: dict[str, Any]) -> str:
    """Whose business a notice is: the customer its object belongs to, or
    failing that the payment, or the object itself."""
    if obj.get("object") == "customer" and isinstance(obj.get("id"), str):
        return obj["id"]
    for name in ("customer", "payment_intent", "charge", "id"):
        value = obj.get(name)
        if isinstance(value, dict):             # given in full rather than by id
            value = value.get("id")
        if isinstance(value, str) and value:
            return value
    return ""


async def store(mode: str, event: dict[str, Any], *, now: float | None = None) -> bool:
    """Keep one of Stripe's events as a notice. True if it is new here.

    For an event that has been authenticated: by its signature at the door,
    or by being read from Stripe with our own key (catch-up).
    """
    stamp = time.time() if now is None else now
    event_id, kind = event.get("id"), event.get("type")
    if not isinstance(event_id, str) or not event_id.startswith("evt_") \
            or len(event_id) > 128 or not event_id.isascii():
        raise ValueError("it has no usable id")
    if not isinstance(kind, str) or not kind or len(kind) > 64:
        raise ValueError("it has no usable kind")
    data = event.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    obj = obj if isinstance(obj, dict) else {}
    object_id = obj.get("id") if isinstance(obj.get("id"), str) else ""
    created = event.get("created")
    wanted = kind in stripelink.EVENTS
    row = WebhookEvent(
        provider=PROVIDER, event_id=event_id, type=kind, mode=mode,
        received_at=db.from_epoch(stamp),
        occurred_at=db.from_epoch(created) if isinstance(created, (int, float)) else None,
        api_version=str(event.get("api_version") or "")[:32],
        object_id=object_id[:128], subject=(_subject(obj) or event_id)[:128],
        attempts=0, note="")
    if wanted:
        row.state, row.payload, row.next_try_at = "received", event, db.from_epoch(stamp)
    else:
        # Not a kind the address was registered for (somebody widened the
        # list at Stripe by hand). Noted, so it is not asked about again,
        # and its content is not kept.
        row.state, row.payload, row.done_at = "ignored", null(), db.from_epoch(stamp)
        row.note = "not a kind BlessForge asks for"
    try:
        async with db.session() as s:
            known = (await s.execute(select(WebhookEvent.id).where(
                WebhookEvent.provider == PROVIDER,
                WebhookEvent.event_id == event_id))).scalar_one_or_none()
            if known is not None:
                return False
            s.add(row)
    except IntegrityError:
        # The same notice, stored a moment ago by another call -- if that
        # is what it was. Anything else must not pass for "already have it".
        async with db.session() as s:
            known = (await s.execute(select(WebhookEvent.id).where(
                WebhookEvent.provider == PROVIDER,
                WebhookEvent.event_id == event_id))).scalar_one_or_none()
        if known is None:
            raise
        return False
    if wanted:
        kick()
    return True


# --- what applies a notice ------------------------------------------------------------


@dataclass(frozen=True)
class Notice:
    """A stored notice, as handed to the function that applies it."""
    id: int
    event_id: str
    mode: str
    kind: str
    object_id: str
    subject: str
    occurred_at: float | None
    attempts: int
    event: dict[str, Any]

    @property
    def object(self) -> dict[str, Any]:
        """The object as it was when Stripe wrote the notice. It may be out
        of date by now: read it from Stripe again before acting on it."""
        data = self.event.get("data")
        obj = data.get("object") if isinstance(data, dict) else None
        return obj if isinstance(obj, dict) else {}


class NotOurs(Exception):
    """Raised by a handler: this notice is about nothing we keep (a customer
    made by hand at Stripe, say). It is put aside, not tried again."""


Handler = Callable[[Notice], Awaitable[Any]]
_handlers: dict[str, Handler] = {}


def on(*kinds: str) -> Callable[[Handler], Handler]:
    """Register the function that applies notices of these kinds.

    It is called outside any transaction, with at most one notice per
    customer in flight, and may be called again for the same notice (after
    a failure, or a crash between its work and the note that it was done).
    So it must make our records match what Stripe says NOW, and tie every
    side effect to a change in those records, never to the notice arriving.
    It returns a short note for the log, raises NotOurs to put the notice
    aside, or raises anything else to have it tried again later.
    """
    def register(fn: Handler) -> Handler:
        for kind in kinds:
            if kind not in stripelink.EVENTS:
                raise ValueError(f"{kind} is not a kind the notice address asks for")
            if kind in _handlers:
                raise ValueError(f"{kind} already has a handler")
            _handlers[kind] = fn
        return fn
    return register


async def _gate(s) -> None:
    """One claimer at a time, across processes: who may take what depends on
    what the others hold, so two must not decide at once."""
    if db.dialect() == "sqlite":
        await s.execute(text("UPDATE webhook_events SET attempts = attempts WHERE id < 0"))
    else:
        await s.execute(text(
            "SELECT pg_advisory_xact_lock(hashtext('blessforge.paynotices.claim'))"))


async def _claim(stamp: float, limit: int) -> list[int]:
    """Take up to `limit` notices that are due: the oldest of each customer
    that nobody is working on, and never two of the same customer."""
    now = db.from_epoch(stamp)
    async with db.session() as s:
        # Most rounds there is nothing due, on most installs never: look
        # before taking the gate, which is a write lock on SQLite.
        due = (await s.execute(select(WebhookEvent.id).where(
            WebhookEvent.state == "received", WebhookEvent.next_try_at <= now)
            .limit(1))).first()
    if due is None:
        return []
    async with db.session() as s:
        await _gate(s)
        busy = select(WebhookEvent.subject).where(
            WebhookEvent.state == "received", WebhookEvent.claimed_until >= now)
        first = func.min(WebhookEvent.id)
        taken = list((await s.execute(
            select(first)
            .where(WebhookEvent.state == "received",
                   WebhookEvent.next_try_at <= now,
                   or_(WebhookEvent.claimed_until.is_(None),
                       WebhookEvent.claimed_until < now),
                   WebhookEvent.subject.not_in(busy))
            .group_by(WebhookEvent.subject).order_by(first).limit(limit))).scalars().all())
        if taken:
            await s.execute(update(WebhookEvent).where(WebhookEvent.id.in_(taken))
                            .values(claimed_until=db.from_epoch(stamp + CLAIM_SECONDS)))
    return taken


def _why(e: BaseException) -> str:
    """A failure, for the notices log: its kind. Never an exception's own
    text unless it is one of ours, which is written to be shown."""
    if isinstance(e, stripeapi.StripeError):
        return stripeapi.scrub(f"Stripe: {e}")[:300]
    if isinstance(e, asyncio.TimeoutError):
        return "it took too long"
    return type(e).__name__


async def _work(row_id: int, stamp: float) -> str:
    async with db.session() as s:
        row = await s.get(WebhookEvent, row_id)
        if row is None or row.state != "received":
            return "skipped"
        notice = Notice(
            id=row.id, event_id=row.event_id, mode=row.mode, kind=row.type,
            object_id=row.object_id, subject=row.subject,
            occurred_at=db.epoch(row.occurred_at), attempts=int(row.attempts or 0),
            event=dict(row.payload or {}))
    handler = _handlers.get(notice.kind)
    outcome, note = "applied", ""
    if handler is None:
        outcome, note = "ignored", "nothing to do for this kind yet"
    else:
        try:
            said = await asyncio.wait_for(handler(notice), timeout=HANDLER_SECONDS)
            note = str(said)[:300] if isinstance(said, str) else ""
        except NotOurs as e:
            outcome, note = "ignored", (str(e) or "not about anything here")[:300]
        except asyncio.CancelledError:
            raise                       # shutting down: the claim lapses by itself
        except Exception as e:          # noqa: BLE001 -- every failure is a retry
            outcome, note = "retry", _why(e)
            if not isinstance(e, (stripeapi.StripeError, asyncio.TimeoutError)):
                # Where it went wrong, without the exception's own words:
                # those can quote a customer's name or address.
                log.error("applying notice %s (%s) hit %s at:\n%s", notice.event_id,
                          notice.kind, type(e).__name__,
                          "".join(traceback.format_tb(e.__traceback__)[-6:]).rstrip())
    async with db.session() as s:
        row = await s.get(WebhookEvent, row_id, with_for_update=True)
        if row is None or row.state != "received":
            return "skipped"
        row.claimed_until = None
        row.note = note
        if outcome in ("applied", "ignored"):
            row.state, row.done_at = outcome, db.from_epoch(stamp)
            return outcome
        row.attempts = int(row.attempts or 0) + 1
        if row.attempts < MAX_ATTEMPTS:
            row.next_try_at = db.from_epoch(stamp + RETRY_AFTER[row.attempts - 1])
            log.warning("notice %s (%s, %s) was not applied (try %d): %s",
                        row.event_id, row.type, row.mode, row.attempts, note)
            return "retry"
        row.state, row.done_at = "failed", db.from_epoch(stamp)
        log.error("notice %s (%s, %s) was given up on after %d tries: %s",
                  row.event_id, row.type, row.mode, row.attempts, note)
        kind, mode = row.type, row.mode
    # Said in the owner's log once the row is written (never from inside
    # its transaction: one database writer at a time on SQLite).
    await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                     door=surfaces.CONSOLE,
                     detail=f"payment notice #{row_id} ({kind}, {mode}) could not be "
                            f"applied in {MAX_ATTEMPTS} tries over about two days and "
                            f"was given up on: {note or 'no reason given'}. What it "
                            "should have changed has not changed. It can be run again "
                            "at Payments, Payment notices, once the cause is put right.")
    return "failed"


async def drain(limit: int = 10, now: float | None = None) -> dict[str, int]:
    """Apply what is due. Safe to run in several processes at once."""
    stamp = time.time() if now is None else now
    out = {"applied": 0, "ignored": 0, "retry": 0, "failed": 0, "skipped": 0}
    # All at once: each is another customer's, and each must be done before
    # its claim lapses, which a queue behind a slow one would not be.
    results = await asyncio.gather(
        *(_work(row_id, stamp) for row_id in await _claim(stamp, limit)),
        return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            if isinstance(result, asyncio.CancelledError):
                raise result
            log.error("the notice worker hit %s", type(result).__name__)
            result = "skipped"          # its claim lapses and it is taken again
        out[result] += 1
    return out


async def prune(now: float | None = None) -> int:
    """Blank the content of notices that were dealt with long ago. The row
    stays: that the notice was seen, and what became of it."""
    stamp = time.time() if now is None else now
    cutoff = db.from_epoch(stamp - KEEP_PAYLOAD_DAYS * 86400)
    async with db.session() as s:
        result = await s.execute(
            update(WebhookEvent)
            .where(WebhookEvent.done_at < cutoff, WebhookEvent.payload.is_not(null()))
            .values(payload=null()))
        return int(result.rowcount or 0)


# --- catch-up -------------------------------------------------------------------------


async def catch_up(mode: str, *, undelivered: bool = True, since: float | None = None,
                   pages: int = CATCH_UP_PAGES, now: float | None = None) -> dict[str, Any]:
    """Read events from Stripe and store the ones we do not have.

    `undelivered` asks only for what Stripe is still trying to deliver or
    gave up on, as far back as it keeps events (thirty days). Without it,
    everything since `since` is read: for the time no address was
    registered, when there was nowhere to deliver to and so nothing failed.
    """
    if mode not in MODES:
        raise ValueError("mode is test or live")
    asked: dict[str, Any] = {"limit": 100}
    if undelivered:
        asked["delivery_success"] = False
    if since is not None:
        asked["created"] = {"gte": int(since)}
    most = max(1, pages) * 100
    seen = new = 0
    async for event in stripeapi.each(mode, "/v1/events", asked, most=most):
        seen += 1
        if event.get("type") not in stripelink.EVENTS \
                or bool(event.get("livemode")) != (mode == "live"):
            continue
        try:
            new += bool(await store(mode, event, now=now))
        except ValueError:
            continue
    return {"seen": seen, "new": new, "more": seen >= most}


async def missed(mode: str, *, now: float | None = None) -> dict[str, Any]:
    """Both kinds of catch-up at once: what could not be delivered, and what
    the last few days held. For a person asking, and after an address is
    newly registered."""
    stamp = time.time() if now is None else now
    first = await catch_up(mode, undelivered=True, now=now)
    second = await catch_up(mode, undelivered=False, since=stamp - GAP_DAYS * 86400, now=now)
    out = {"seen": first["seen"] + second["seen"], "new": first["new"] + second["new"],
           "more": first["more"] or second["more"]}
    await _mark(mode, stamp, out)
    return out


async def _mark(mode: str, stamp: float, result: dict[str, Any]) -> None:
    """Note when Stripe was last asked and what came of it, for the screen."""
    detail = {"at": stamp, **result}
    try:
        async with db.session() as s:
            row = (await s.execute(select(StripeRef).where(
                StripeRef.mode == mode, StripeRef.kind == "catchup",
                StripeRef.local_id == "").with_for_update())).scalar_one_or_none()
            if row is None:
                s.add(StripeRef(mode=mode, kind="catchup", local_id="", stripe_id="events",
                                detail=detail, updated_at=db.from_epoch(stamp)))
            else:
                row.detail = detail
    except IntegrityError:
        pass                    # made by another process this moment; its note stands


async def _due(mode: str, stamp: float) -> bool:
    """Is it this process's turn to ask? The row is the claim: whoever moves
    its time forward first asks, and the others see that it was moved."""
    try:
        async with db.session() as s:
            if db.dialect() == "sqlite":
                await s.execute(text(
                    "UPDATE stripe_refs SET kind = kind WHERE id < 0"))
            row = (await s.execute(select(StripeRef).where(
                StripeRef.mode == mode, StripeRef.kind == "catchup",
                StripeRef.local_id == "").with_for_update())).scalar_one_or_none()
            if row is None:
                s.add(StripeRef(mode=mode, kind="catchup", local_id="", stripe_id="events",
                                detail=None, updated_at=db.from_epoch(stamp)))
                return True
            if (db.epoch(row.updated_at) or 0) > stamp - CATCH_UP_EVERY:
                return False
            row.updated_at = db.from_epoch(stamp)
            return True
    except IntegrityError:
        return False            # another process made the row this very moment


async def sweep(now: float | None = None) -> dict[str, Any]:
    """The hourly round: for each connected mode, ask Stripe what it could
    not deliver. One process asks; the rest see that somebody has."""
    stamp = time.time() if now is None else now
    out: dict[str, Any] = {}
    for mode in MODES:
        if not (await vault.has(f"stripe.secret.{mode}")
                and await vault.has(f"stripe.webhook.{mode}")):
            continue
        if not await _due(mode, stamp):
            continue
        try:
            result = await catch_up(mode, undelivered=True, now=now)
        except stripeapi.StripeError as e:
            result = {"seen": 0, "new": 0, "more": False, "error": e.kind}
            log.warning("could not ask Stripe (%s) for undelivered notices: %s",
                        mode, e.kind)
        await _mark(mode, stamp, result)
        out[mode] = result
        if result.get("new"):
            log.warning("catch-up found %d notice(s) Stripe had not delivered (%s)",
                        result["new"], mode)
    return out


# --- the owner's log ------------------------------------------------------------------


_KEPT = WebhookEvent.payload.is_not(null()).label("kept")
# Everything about a notice but what it said: the log never loads that.
_LOGGED = (WebhookEvent.id, WebhookEvent.event_id, WebhookEvent.mode, WebhookEvent.type,
           WebhookEvent.object_id, WebhookEvent.state, WebhookEvent.attempts,
           WebhookEvent.note, WebhookEvent.received_at, WebhookEvent.occurred_at,
           WebhookEvent.done_at, WebhookEvent.next_try_at, _KEPT)


def _view(row: Any) -> dict[str, Any]:
    waiting = row.state == "received"
    return {
        "id": row.id, "event": row.event_id, "mode": row.mode, "kind": row.type,
        "about": row.object_id, "state": row.state, "attempts": int(row.attempts or 0),
        "note": row.note or "", "received_at": db.epoch(row.received_at),
        "occurred_at": db.epoch(row.occurred_at), "done_at": db.epoch(row.done_at),
        "next_try_at": db.epoch(row.next_try_at) if waiting and row.attempts else None,
        "can_run_again": row.state == "failed" and bool(row.kept)}


async def listing(*, mode: str | None = None, state: str | None = None,
                  before: int | None = None, limit: int = 50) -> dict[str, Any]:
    """Notices, newest first: what each was, what became of it. Never its
    content."""
    limit = max(1, min(int(limit), 100))
    query = select(*_LOGGED).where(WebhookEvent.provider == PROVIDER)
    if mode in MODES:
        query = query.where(WebhookEvent.mode == mode)
    if state in STATES:
        query = query.where(WebhookEvent.state == state)
    if before:
        query = query.where(WebhookEvent.id < int(before))
    async with db.session() as s:
        rows = (await s.execute(
            query.order_by(WebhookEvent.id.desc()).limit(limit + 1))).all()
    views = [_view(row) for row in rows[:limit]]
    return {"notices": views, "more": len(rows) > limit,
            "next": views[-1]["id"] if len(rows) > limit else None}


async def status() -> dict[str, Any]:
    """For the Payments screen: is anything waiting or stuck, per mode, and
    when Stripe was last heard from and last asked."""
    async with db.session() as s:
        counts = (await s.execute(
            select(WebhookEvent.mode, WebhookEvent.state, func.count())
            .where(WebhookEvent.provider == PROVIDER)
            .group_by(WebhookEvent.mode, WebhookEvent.state))).all()
        last = dict((await s.execute(
            select(WebhookEvent.mode, func.max(WebhookEvent.received_at))
            .where(WebhookEvent.provider == PROVIDER)
            .group_by(WebhookEvent.mode))).all())
        retrying = dict((await s.execute(
            select(WebhookEvent.mode, func.count())
            .where(WebhookEvent.provider == PROVIDER, WebhookEvent.state == "received",
                   WebhookEvent.attempts > 0)
            .group_by(WebhookEvent.mode))).all())
    out = {}
    for mode in MODES:
        by_state = {state: 0 for state in STATES}
        for m, state, n in counts:
            if m == mode and state in by_state:
                by_state[state] = int(n)
        asked = await stripelink.ref(mode, "catchup")
        out[mode] = {
            "waiting": by_state["received"], "retrying": int(retrying.get(mode, 0)),
            "failed": by_state["failed"], "applied": by_state["applied"],
            "ignored": by_state["ignored"],
            "last_received": db.epoch(last.get(mode)),
            "asked": dict(asked["detail"]) if asked and asked["detail"] else None}
    refused = await refused_counts()
    for mode in MODES:
        out[mode]["refused"] = refused[mode]        # calls to the address turned away
    return {"modes": out, "handled": sorted(_handlers), "keep_days": KEEP_PAYLOAD_DAYS}


class NotAgain(Exception):
    """Why a notice cannot be run again, in words for the owner."""


async def again(notice_id: int, *, now: float | None = None) -> dict[str, Any]:
    """Put a failed notice back in the queue with a full set of tries."""
    stamp = time.time() if now is None else now
    async with db.session() as s:
        row = await s.get(WebhookEvent, int(notice_id), with_for_update=True)
        if row is None or row.provider != PROVIDER:
            raise LookupError("no such notice")
        if row.state != "failed":
            raise NotAgain("Only a notice that failed can be run again.")
        if row.payload is None:
            raise NotAgain("This notice is too old: what it said is no longer kept.")
        row.state, row.attempts, row.done_at = "received", 0, None
        row.next_try_at, row.claimed_until = db.from_epoch(stamp), None
        row.note = "run again by the owner"
    kick()
    async with db.session() as s:
        return _view((await s.execute(
            select(*_LOGGED).where(WebhookEvent.id == int(notice_id)))).one())


# --- the loop -------------------------------------------------------------------------


async def run_forever() -> None:
    """Apply notices as they are stored; between them, wake every little
    while for a retry coming due or a notice another process stored."""
    global _wake
    _wake = asyncio.Event()
    last_prune = last_sweep = 0.0
    while True:
        more = False
        try:
            for _ in range(20):         # keep going while there is work, then look up
                done = await drain()
                more = bool(sum(done.values()) - done["skipped"])
                if not more:
                    break
            await _add_up()
            if time.time() - last_sweep > 300:
                last_sweep = time.time()
                await sweep()
            if time.time() - last_prune > 6 * 3600:
                last_prune = time.time()
                await prune()
        except asyncio.CancelledError:
            raise
        except Exception as e:          # noqa: BLE001 -- the loop must outlive one bad round
            more = False
            log.error("the notice worker hit %s", type(e).__name__)
        if more:
            continue                    # a backlog: no pause between batches
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), timeout=IDLE_SECONDS)
        except asyncio.TimeoutError:
            pass
