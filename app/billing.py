"""The clock: what a customer has follows what they pay for.

An order (app/orders.py) ends with a subscription, and Stripe charges for
it again every term. This module keeps BlessForge's record of each
subscription in step with Stripe's, and decides what becomes of the server
when a payment is missed.

The rules
---------
**Stripe is asked; a notice is not believed.** A notice (app/paynotices.py)
only says which subscription to look at. `settle` reads the subscription
from Stripe with our key and makes our record match what it says NOW. It
runs when a notice arrives, when the sweep finds a date has come, and once
a day for every living subscription whether anything was heard or not. It
can run any number of times, from any process, and comes to the same place.

**BlessForge's clock, not Stripe's.** When a payment is missed the
subscription is given three dates: when its server is suspended, when the
last warning goes out, and when the server is deleted. They are worked out
ONCE, from the owner's timings as they are that day, stored, and told to
the customer in the mail that says the payment failed. A date that was told
never comes sooner, whatever the settings become. Only the owner's hand
moves one, only later, and the customer is told the new one (`more_time`).

**Nothing is taken away while Stripe cannot be asked.** Suspending and
deleting both happen inside a `settle` that has just read the subscription
from Stripe. If Stripe cannot be reached, both wait.

**Paying puts everything back.** Until its server is deleted, a customer
who pays has the subscription, the room and the server again, at once: a
suspended server keeps its room in the pool for exactly that reason.

**Suspended means it cannot be started, by anybody or anything.** The room
is marked and so is the server in it (app/allowances.py `suspend`). The
panel refuses to start it (app/engine `power`), the machine refuses too (it
restarts crashed servers and starts servers at boot by itself, so it is
told with the rest of what it knows about the server), nothing new can be
made in the room, and the sweep stops a suspended server that is running.
The customer keeps their files: they may want to take their world away.

**Deleting is a one-way door, and its steps cannot take money for
nothing.** A subscription whose time is up is marked `ending`, and from
there it is only ever taken down. First the invoice that was waiting is
voided at Stripe, so nobody can pay for a server that is going. If it
turns out to have been paid in that last moment, the door is not gone
through: the subscription goes back to where it was and is settled as paid.
Then the subscription is ended at Stripe, then the server and its files
are deleted, and last, in one transaction, the room goes back to the pool,
the record says `ended` and the mail is queued. Every step is "make it so",
so a crash between any two is finished by the next run.

**Only the sweep takes a server down.** A notice makes the record match
Stripe, and can start the clock, suspend, or bring everything back; the
steps that delete are the sweep's, a minute later at most. A machine that
is down while a server is being deleted is then the sweep's to come back
to, and not a reason for Stripe's notice to be tried again for two days.

**Nothing is deleted without its last warning.** If BlessForge was not
running when the warning was due, it goes out when BlessForge is back, and
the deletion waits a day more.

**When Stripe ends a subscription, it cannot be paid for again.** The
server is suspended (on the date already told, if one was) and deleted
after the time a suspended server is kept; the invoice that was waiting is
voided at once; and the owner is told in the log. Stripe should be set to
leave an unpaid subscription "past due" (README), so that this clock, with
its "Pay now", is the one that runs.

No number in this file is the business's: the three timings are settings.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import or_, select, text

from app import (accounts, allowances, auth, catalogue, db, mail, paynotices, settings,
                 stripeapi, stripelink, surfaces, throttle)
from app.db.models import (Allowance, Customer, Order, Server, Subscription, User,
                           now as _utcnow)
from app.stripeapi import StripeError

log = logging.getLogger("blessforge.billing")

DAY = 86400
# A late payer is told at least this long before the server is suspended
# (when the owner gives any grace at all), however late we heard.
GRACE_NOTICE = DAY
# ...and the last warning is never less than this ahead of the deletion.
WARN_NOTICE = DAY
CHECK_EVERY = 60                # a step that could not be taken is tried again after this
COMPARE_EVERY = DAY             # every living subscription is read from Stripe this often
SWEEP_EVERY = 60
STOP_PATIENCE = 120             # a suspended server that will not stop is killed after this
STUCK_AFTER = 3600              # an alert of its own for one that cannot be taken down
HELD_FOR_OWNER = 7 * DAY        # what the owner is given to look at one that went wrong
MORE_TIME_MAX = 60              # days, in one go

LIVING = ("active", "past_due", "suspended")
STATES = ("active", "past_due", "suspended", "ending", "ended", "failed", "cancelled")

# "Pay now" asks Stripe where the invoice is, each time.
PAY_ACCOUNT = throttle.Limit("billing.pay", free=20, window=3600)

# What time it is. Swapped by the tests, which run weeks in seconds.
clock = time.time

_wake: asyncio.Event | None = None
_busy: dict[int, list] = {}         # subscription id -> [its lock, how many want it]
_asked_to_stop: dict[str, float] = {}


class BillingError(Exception):
    """Something the person is allowed to be told."""

    def __init__(self, message: str, status: int = 400, error: str = "", **body: Any):
        super().__init__(message)
        self.status = status
        self.error = error
        self.body = body


def kick() -> None:
    if _wake is not None:
        _wake.set()


# --- small things ---------------------------------------------------------------------


def _day(stamp: float | None) -> str:
    """A moment as a mail says it. The reader's own clock is not known, so
    it says whose clock this is."""
    if not stamp:
        return ""
    at = dt.datetime.fromtimestamp(float(stamp), tz=dt.timezone.utc)
    return f"{at.day} {at.strftime('%B %Y')} at {at.strftime('%H:%M')} UTC"


def _id_of(value: Any) -> str:
    """Stripe names another object by its id, or hands the object itself."""
    if isinstance(value, dict):
        value = value.get("id")
    return str(value) if isinstance(value, str) and value else ""


def _sub_of(invoice: dict[str, Any]) -> str:
    """The subscription an invoice is for, where Stripe says it."""
    parent = invoice.get("parent") if isinstance(invoice.get("parent"), dict) else {}
    details = parent.get("subscription_details")
    found = details.get("subscription") if isinstance(details, dict) else None
    return _id_of(found or invoice.get("subscription"))


def _until(theirs: dict[str, Any]) -> float | None:
    """Until when Stripe says a subscription runs."""
    items = (theirs.get("items") or {}).get("data") if isinstance(
        theirs.get("items"), dict) else None
    first = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) \
        else {}
    value = first.get("current_period_end") or theirs.get("current_period_end")
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


async def _lock(s, model, key: int):
    return await catalogue._held(s, model, int(key), lock=True)


async def _timings() -> dict[str, int]:
    """The owner's three timings, straight from the database: they decide
    when somebody's server stops."""
    return {"grace": int(await settings.get("timings.grace_days")),
            "kept": int(await settings.get("timings.suspended_days")),
            "warn": int(await settings.get("timings.warn_days"))}


def dates(due: float, stamp: float, conf: dict[str, int], *, over: bool = False
          ) -> dict[str, float]:
    """The clock of a subscription whose payment, due at `due`, is found
    missing at `stamp`. `over`: Stripe has ended it, so there is nothing to
    wait for and it is suspended now."""
    due = min(float(due), float(stamp))
    if over or conf["grace"] <= 0:
        suspend = float(stamp)
    else:
        suspend = max(due + conf["grace"] * DAY, stamp + GRACE_NOTICE)
    delete = suspend + conf["kept"] * DAY
    warn = max(suspend, delete - conf["warn"] * DAY)
    return {"since": due, "suspend": suspend, "warn": warn, "delete": delete}


@dataclass
class _About:
    """What a mail and the log say about a subscription."""
    number: str
    plan: str
    email: str | None
    room: Allowance | None
    server: Server | None


async def _about(s, sub: Subscription, *, lock: bool = False) -> _About:
    order = await s.get(Order, sub.order_id) if sub.order_id is not None else None
    cust = await s.get(Customer, sub.customer_id)
    user = await s.get(User, cust.user_id) if cust is not None else None
    room = None
    if sub.allowance_id is not None:
        room = await s.get(Allowance, sub.allowance_id, with_for_update=lock,
                           populate_existing=lock)
        if room is not None and room.revoked_at is not None:
            room = None
    server = await s.get(Server, room.server_id) \
        if room is not None and room.server_id else None
    snap = order.plan if order is not None and isinstance(order.plan, dict) else {}
    return _About(number=order.number if order is not None else f"#{sub.id}",
                  plan=str(snap.get("name") or ""), email=user.email if user else None,
                  room=room, server=server)


async def _send(s, texts: dict, about: _About, name: str, **values: str) -> None:
    if not about.email:
        return
    subject, body = accounts._mail(texts, name, order=about.number, plan=about.plan,
                                   signin=surfaces.origin(surfaces.CONSOLE) or "", **values)
    await mail.queue(s, to=about.email, subject=subject, body=body, kind=name)


def _clear(sub: Subscription) -> None:
    sub.unpaid_since = sub.suspend_at = sub.warn_at = sub.delete_at = None
    sub.suspended_at = sub.warned_at = None
    sub.unpaid_why, sub.latest_invoice_id, sub.note = "", None, ""


# --- the machine -----------------------------------------------------------------------


async def _tell_machine(server_id: str | None) -> None:
    """Send the server's record to its machine again: it says whether the
    server is suspended. If the machine is not answering it learns when it
    is back (it asks for every record then), and the panel's own refusal
    holds meanwhile."""
    if not server_id:
        return
    from app import engine
    try:
        await engine.refresh(server_id)
    except Exception as e:              # noqa: BLE001
        log.warning("the machine of server %s could not be told: %s", server_id,
                    type(e).__name__)


async def _stop(server_id: str | None, stamp: float) -> bool:
    """A suspended server that is running is asked to stop (it saves), and
    killed if it has not STOP_PATIENCE later. Says whether it was running.
    Never raises."""
    if not server_id:
        return False
    from app import engine
    try:
        stats = await asyncio.wait_for(engine.get_stats(server_id), 10)
    except Exception:                   # noqa: BLE001 -- the next round asks again
        return False
    if not stats.get("running"):
        _asked_to_stop.pop(server_id, None)
        return False
    asked = _asked_to_stop.get(server_id)
    try:
        if asked is not None and stamp - asked >= STOP_PATIENCE:
            await engine.power(server_id, "kill")
        elif asked is None:
            _asked_to_stop[server_id] = stamp
            await _tell_machine(server_id)
            await engine.power(server_id, "stop")
    except Exception as e:              # noqa: BLE001
        log.warning("suspended server %s could not be stopped: %s", server_id,
                    type(e).__name__)
    return True


async def _enforce(stamp: float) -> int:
    """Every suspended server that is running is stopped. Returns how many
    were found running. Never raises."""
    try:
        async with db.session() as s:
            ids = [i for (i,) in (await s.execute(select(Server.uuid).where(
                Server.suspended_at.is_not(None)).order_by(Server.uuid).limit(200))).all()]
    except Exception as e:              # noqa: BLE001
        log.warning("suspended servers could not be looked for: %s", type(e).__name__)
        return 0
    for gone in set(_asked_to_stop) - set(ids):
        _asked_to_stop.pop(gone, None)
    running = 0
    for server_id in ids:
        running += await _stop(server_id, stamp)
    return running


# --- asking Stripe ---------------------------------------------------------------------


async def _void(mode: str, invoice_id: str) -> str:
    """Make an invoice that is waiting impossible to pay. Returns what the
    invoice is afterwards: "void"; "paid" if the money got there first; or
    whatever else it already was. Raises if it could not be voided and is
    still payable."""
    path = f"/v1/invoices/{stripeapi.ident(invoice_id)}"
    state = str((await stripeapi.get(mode, path)).get("status") or "")
    if state not in ("open", "uncollectible"):
        return state
    try:
        made = await stripeapi.post(mode, path + "/void", {},
                                    once=f"bf:{mode}:void:{invoice_id}")
    except StripeError:
        # Refused, or the answer was lost. What the invoice is now says
        # which: paid or voided meanwhile (and that is the answer), or
        # still payable, and then nothing may go on.
        made = await stripeapi.get(mode, path)
        if made.get("status") in ("open", "uncollectible"):
            raise
    return str(made.get("status") or "")


async def _cancel(mode: str, theirs_id: str) -> None:
    """End a subscription at Stripe, charging nothing more. Already ended
    is "so it is"."""
    path = f"/v1/subscriptions/{stripeapi.ident(theirs_id)}"
    try:
        await stripeapi.call(mode, "DELETE", path, {"invoice_now": False, "prorate": False})
    except StripeError as e:
        if e.kind != "invalid":
            raise
        if (await stripeapi.get(mode, path)).get("status") != "canceled":
            raise               # it ended between the two looks, or it did not


# --- making our record match what Stripe says ----------------------------------------------


async def settle(sub_id: int, *, why: str | None = None, now: float | None = None,
                 take_down: bool = True) -> str:
    """Read this subscription from Stripe and make our record, the room and
    the server match it; then do what the clock says is due. Returns its
    status afterwards. Safe to call at any time, from anywhere, any number
    of times. Raises StripeError when Stripe could not be asked: nothing was
    taken away.

    `why`: what a notice said went wrong ("failed", "action").
    `take_down` False: one whose time is up is marked `ending` and left for
    the sweep to take down (what a notice asks for)."""
    stamp = clock() if now is None else now
    # One at a time for one subscription in this process; another process
    # doing the same at the same moment is harmless (every step is "make it
    # so"), only wasteful.
    held = _busy.setdefault(int(sub_id), [asyncio.Lock(), 0])
    held[1] += 1
    try:
        async with held[0]:
            return await _settle(int(sub_id), why, stamp, take_down=take_down)
    finally:
        held[1] -= 1
        if not held[1]:
            _busy.pop(int(sub_id), None)


async def _settle(sub_id: int, why: str | None, stamp: float, take_down: bool = True) -> str:
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        if sub is None:
            return "gone"
        status, mode, theirs_id = sub.status, sub.mode, sub.stripe_subscription_id
    if status == "ending":
        return await _end(sub_id, stamp) if take_down else status
    if status not in LIVING or not theirs_id:
        return status
    theirs = await stripeapi.get(mode, f"/v1/subscriptions/{stripeapi.ident(theirs_id)}")
    said = str(theirs.get("status") or "")
    if said in ("active", "trialing"):
        return await _paid(sub_id, theirs, stamp)
    if said in ("past_due", "unpaid"):
        out = await _unpaid(sub_id, theirs, stamp, why=why, over=False)
    elif said in ("canceled", "incomplete_expired"):
        out = await _unpaid(sub_id, theirs, stamp, why="ended", over=True)
    else:
        return await _odd(sub_id, said)
    if out == "ending" and take_down:
        return await _end(sub_id, stamp)
    return out


async def _odd(sub_id: int, said: str) -> str:
    """Stripe says something this clock has no rule for (paused, or waiting
    for a first payment). Nothing is changed; the owner is told once."""
    note = f"Stripe calls it \"{said[:24]}\", which BlessForge has no rule for"
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status not in LIVING:
            return "gone" if sub is None else sub.status
        about = await _about(s, sub)
        sub.stripe_status = said[:24]
        told, sub.note, status = sub.note == note, note, sub.status
    if not told:
        await auth.audit(actor="stripe", action="billing.alert", ok=False,
                         detail=f"order {about.number}: {note}. Nothing was changed; "
                                "look at the subscription in Stripe.",
                         door=surfaces.CONSOLE)
    return status


async def _paid(sub_id: int, theirs: dict[str, Any], stamp: float) -> str:
    """Stripe says it is being paid for. A subscription that was late has
    everything back."""
    texts = await accounts._texts("paid_again")
    until = _until(theirs)
    back, server_id = None, None
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status not in LIVING:
            return "gone" if sub is None else sub.status
        about = await _about(s, sub, lock=True)
        sub.stripe_status = str(theirs.get("status") or "")[:24]
        sub.cancel_at_period_end = bool(theirs.get("cancel_at_period_end"))
        if until:
            sub.current_period_end = db.from_epoch(until)
        sub.checked_at = db.from_epoch(stamp)
        if sub.status != "active" or sub.unpaid_since is not None:
            back = sub.status
            sub.status = "active"
            _clear(sub)
            if about.room is not None:
                server_id = await allowances.resume(s, about.room)
            await _send(s, texts, about, "paid_again")
        elif sub.note:
            sub.note = ""
    if back is None:
        return "active"
    mail.kick()
    await _tell_machine(server_id)
    await auth.audit(actor="stripe", action="billing.paid", server_id=server_id or "",
                     detail=f"order {about.number}: paid again"
                            + (", and its server can be started again"
                               if back == "suspended" else ""),
                     door=surfaces.CONSOLE)
    return "active"


async def _unpaid(sub_id: int, theirs: dict[str, Any], stamp: float, *, why: str | None,
                  over: bool) -> str:
    """Stripe says it is not being paid for (`over`: and has ended it).
    Starts the clock if it is not running, then does what the clock says is
    due by `stamp`. Returns the status afterwards; "ending" means the caller
    takes it down."""
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        if sub is None:
            return "gone"
        mode, was_waiting = sub.mode, sub.latest_invoice_id
    said = str(theirs.get("status") or "")
    invoice_id = _id_of(theirs.get("latest_invoice"))
    due, waiting, for_nothing = None, False, False
    if invoice_id:
        if over:
            # Ended at Stripe: an invoice still waiting leads nowhere now,
            # and must not be payable. If the one we were waiting for was
            # paid AFTER Stripe ended the subscription, that money bought
            # nothing: the owner has to give it back.
            for_nothing = await _void(mode, invoice_id) == "paid" \
                and was_waiting == invoice_id
        else:
            invoice = await stripeapi.get(
                mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
            state = str(invoice.get("status") or "")
            if state == "paid":
                # Its latest invoice is paid, whatever Stripe calls the
                # subscription this second (or because of an older invoice
                # that is Stripe's to chase). Paid is paid: nothing is taken
                # from a customer whose last bill is settled.
                return await _paid(sub_id, theirs, stamp)
            waiting = state in ("open", "uncollectible")
            made = invoice.get("created")
            if waiting and isinstance(made, (int, float)) and made > 0:
                due = float(made)       # the renewal it was written for
    conf = await _timings()
    texts = await accounts._texts("payment_failed", "payment_action", "sub_ended",
                                  "suspended", "last_warning")
    did: list[str] = []
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status not in LIVING:
            return "gone" if sub is None else sub.status
        about = await _about(s, sub, lock=True)
        sub.stripe_status = said[:24]
        first = sub.unpaid_since is None
        if first:
            start = dates(due or stamp, stamp, conf, over=over)
            sub.unpaid_since = db.from_epoch(start["since"])
            sub.suspend_at = db.from_epoch(start["suspend"])
            sub.warn_at = db.from_epoch(start["warn"])
            sub.delete_at = db.from_epoch(start["delete"])
            sub.status = "past_due"
            sub.unpaid_why = "ended" if over else (why if why in ("failed", "action")
                                                   else "failed")
            did.append("ended" if over else "unpaid")
        elif over and sub.unpaid_why != "ended":
            sub.unpaid_why = "ended"
            did.append("ended")
        elif not over and why in ("failed", "action") and sub.unpaid_why != "ended":
            sub.unpaid_why = why
        sub.latest_invoice_id = invoice_id[:64] if waiting else None
        sub.checked_at = db.from_epoch(stamp)
        if for_nothing and sub.note != _FOR_NOTHING:
            sub.note = _FOR_NOTHING
            sub.delete_at = db.from_epoch(max(db.epoch(sub.delete_at) or 0,
                                              stamp + HELD_FOR_OWNER))
            did.append("for nothing")
        did += await _tick(s, sub, about, stamp)
        told = {"suspend": _day(db.epoch(sub.suspend_at)),
                "delete": _day(db.epoch(sub.delete_at))}
        # One mail for one moment: the one that says most.
        if "ended" in did:
            await _send(s, texts, about, "sub_ended", **told)
        elif "unpaid" in did:
            await _send(s, texts, about, "payment_action" if sub.unpaid_why == "action"
                        else "payment_failed", **told)
        if "warned" in did:
            await _send(s, texts, about, "last_warning", **told)
        elif "suspended" in did and "ended" not in did and "unpaid" not in did:
            await _send(s, texts, about, "suspended", **told)
        status, quiet = sub.status, bool(sub.cancel_at_period_end)
        server_id = about.server.uuid if about.server is not None else None
        suspend_at, delete_at = db.epoch(sub.suspend_at), db.epoch(sub.delete_at)
    if not did:
        return status
    mail.kick()
    if "suspended" in did:
        await _tell_machine(server_id)
        await _stop(server_id, stamp)
    if "unpaid" in did:
        await auth.audit(actor="stripe", action="billing.unpaid", server_id=server_id or "",
                         detail=f"order {about.number}: a payment was missed. Its server "
                                f"is suspended on {_day(suspend_at)} and deleted on "
                                f"{_day(delete_at)} unless it is paid",
                         door=surfaces.CONSOLE)
    if "ended" in did:
        await auth.audit(actor="stripe", action="billing.ended" if quiet else "billing.alert",
                         ok=quiet, server_id=server_id or "",
                         detail=f"order {about.number}: Stripe has ended its subscription, "
                                "and it cannot be paid for any more. Its server is "
                                f"suspended on {_day(suspend_at)} and deleted on "
                                f"{_day(delete_at)}."
                                + ("" if quiet else " If this was Stripe giving up on a "
                                   "missed payment: set Stripe to leave unpaid "
                                   "subscriptions past due (README)."),
                         door=surfaces.CONSOLE)
    if "suspended" in did:
        await auth.audit(actor="blessforge", action="billing.suspend",
                         server_id=server_id or "",
                         detail=f"order {about.number}: suspended; deleted on "
                                f"{_day(delete_at)} unless it is paid",
                         door=surfaces.CONSOLE)
    if "for nothing" in did:
        await auth.audit(actor="stripe", action="billing.alert", ok=False,
                         server_id=server_id or "",
                         detail=f"order {about.number}: its last invoice was PAID after "
                                "Stripe had ended the subscription. That money bought "
                                "nothing: refund it in Stripe. Its server is kept until "
                                f"{_day(delete_at)} so that you can look.",
                         door=surfaces.CONSOLE)
    if "warned" in did:
        await auth.audit(actor="blessforge", action="billing.warn",
                         server_id=server_id or "",
                         detail=f"order {about.number}: the last warning was sent; deleted "
                                f"on {_day(delete_at)}", door=surfaces.CONSOLE)
    return status


async def _tick(s, sub: Subscription, about: _About, stamp: float) -> list[str]:
    """Do what this subscription's clock says is due by `stamp`, inside the
    caller's transaction, right after Stripe said it is still unpaid."""
    did = []
    if sub.status == "past_due" and stamp >= (db.epoch(sub.suspend_at) or 0):
        sub.status, sub.suspended_at = "suspended", db.from_epoch(stamp)
        if about.room is not None:
            await allowances.suspend(s, about.room)
        did.append("suspended")
    if sub.status == "suspended":
        warn_at, delete_at = db.epoch(sub.warn_at) or 0, db.epoch(sub.delete_at) or 0
        if sub.warned_at is None and warn_at < delete_at and stamp >= warn_at:
            if delete_at - stamp < WARN_NOTICE / 2:
                # The warning is late (BlessForge was not running when it
                # was due): the deletion waits for it.
                delete_at = stamp + WARN_NOTICE
                sub.delete_at = db.from_epoch(delete_at)
            sub.warned_at = db.from_epoch(stamp)
            did.append("warned")
        if stamp >= delete_at:
            sub.status = "ending"
            did.append("ending")
    return did


# --- taking one down ---------------------------------------------------------------------


async def _end(sub_id: int, stamp: float) -> str:
    """Take down a subscription whose time is up: see the module's rules
    for the order of the steps. Raises when a step could not be taken; the
    sweep comes back to it."""
    from app import engine, ownership
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        if sub is None:
            return "gone"
        if sub.status != "ending":
            return sub.status
        about = await _about(s, sub)
        mode, theirs_id, invoice_id = sub.mode, sub.stripe_subscription_id, \
            sub.latest_invoice_id
        server_id = about.server.uuid if about.server is not None else None
        number = about.number
    if theirs_id:
        # Stripe is read again at the door, every time it is come to.
        theirs = await stripeapi.get(
            mode, f"/v1/subscriptions/{stripeapi.ident(theirs_id)}")
        over = theirs.get("status") in ("canceled", "incomplete_expired")
        # What could still be paid: the invoice we kept, and (unless Stripe
        # has ended it, when its invoices were dealt with as that was
        # learnt) whatever Stripe now calls its latest.
        payable = [invoice_id] if over else [invoice_id,
                                             _id_of(theirs.get("latest_invoice"))]
        for one_ in dict.fromkeys(i for i in payable if i):
            if await _void(mode, one_) == "paid":
                return await _turn_back(sub_id, stamp)
        if not over:
            await _cancel(mode, theirs_id)
    if server_id:
        try:
            try:
                if (await engine.get_stats(server_id)).get("running"):
                    await engine.power(server_id, "kill")
            except Exception:           # noqa: BLE001 -- the delete below stops it too
                pass
            await engine.delete_server(server_id, delete_files=True)
        except engine.EngineError as e:
            if e.status != 404:
                raise
        await ownership.release(server_id)
        _asked_to_stop.pop(server_id, None)
    texts = await accounts._texts("server_deleted")
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status != "ending":
            return "gone" if sub is None else sub.status
        about = await _about(s, sub, lock=True)
        if about.server is not None:
            # Its server is still on record: it was not deleted. Not now.
            raise RuntimeError(f"order {number}: its server is still there")
        if about.room is not None:
            about.room.server_id = None
            about.room.revoked_at = _utcnow()
        sub.status, sub.ended_at = "ended", db.from_epoch(stamp)
        sub.stripe_status, sub.latest_invoice_id, sub.note = "canceled", None, ""
        await _send(s, texts, about, "server_deleted")
    mail.kick()
    await auth.audit(actor="blessforge", action="billing.end", server_id=server_id or "",
                     detail=f"order {number}: its time was up. Its subscription was ended "
                            "at Stripe, " + ("its server and files were deleted, "
                                             if server_id else "")
                            + "and its room went back to the pool",
                     door=surfaces.CONSOLE)
    return "ended"


async def _turn_back(sub_id: int, stamp: float) -> str:
    """An invoice turned out to be paid when it was to be voided. Nothing
    has been taken down yet, so nothing is: the subscription goes back to
    suspended and is settled again as what Stripe now says it is (paid, and
    everything comes back; or ended, and the owner is told the money bought
    nothing). What that settling decides is not acted on in this same run:
    if it is "take it down" after all, the sweep comes to it afresh."""
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status != "ending":
            return "gone" if sub is None else sub.status
        sub.status = "suspended"
    return await _settle(sub_id, None, stamp, take_down=False)


# --- when Stripe tells us -------------------------------------------------------------


async def _ours(mode: str, theirs_id: str) -> int | None:
    async with db.session() as s:
        return (await s.execute(select(Subscription.id).where(
            Subscription.mode == mode,
            Subscription.stripe_subscription_id == theirs_id[:64]))).scalar_one_or_none()


@paynotices.on("invoice.paid", "invoice.payment_failed", "invoice.payment_action_required",
               "invoice.voided", "invoice.marked_uncollectible")
async def _invoice_notice(notice: paynotices.Notice) -> str:
    """Something happened to an invoice. Whose it is, is read from the
    notice; what is true now is read from Stripe."""
    theirs_id = _sub_of(notice.object)
    sub_id = await _ours(notice.mode, theirs_id) if theirs_id else None
    if sub_id is None:
        # Also the first invoice of an order that is being paid right now:
        # the order (app/orders.py) is what opens that one.
        raise paynotices.NotOurs("an invoice of no subscription kept here")
    why = {"invoice.payment_failed": "failed",
           "invoice.payment_action_required": "action"}.get(notice.kind)
    return f"subscription {sub_id}: {await _noticed(sub_id, why)}"


async def _noticed(sub_id: int, why: str | None = None) -> str:
    status = await settle(sub_id, why=why, take_down=False)
    if status == "ending":
        kick()                  # the sweep takes it down
    return status


@paynotices.on("customer.subscription.updated", "customer.subscription.deleted")
async def _subscription_notice(notice: paynotices.Notice) -> str:
    sub_id = await _ours(notice.mode, notice.object_id)
    if sub_id is None:
        raise paynotices.NotOurs("a subscription not kept here")
    return f"subscription {sub_id}: {await _noticed(sub_id)}"


# --- the sweep ------------------------------------------------------------------------


async def _claim(stamp: float, limit: int = 20) -> list[int]:
    """Subscriptions that need a look: one whose date has come, one that is
    being taken down, and every living one once a day. Taking one moves its
    `checked_at`, so two processes do not both ask Stripe about it."""
    S = Subscription
    at, fresh = db.from_epoch(stamp), db.from_epoch(stamp - CHECK_EVERY)
    daily = db.from_epoch(stamp - COMPARE_EVERY)
    wanted = select(S.id).where(
        S.stripe_subscription_id.is_not(None),
        or_(S.checked_at.is_(None), S.checked_at < fresh),
        or_(
            S.status == "ending",
            (S.status == "past_due") & (S.suspend_at <= at),
            (S.status == "suspended") & (S.delete_at <= at),
            (S.status == "suspended") & S.warned_at.is_(None) & (S.warn_at <= at)
            & (S.warn_at < S.delete_at),
            S.status.in_(LIVING) & or_(S.checked_at.is_(None), S.checked_at < daily),
        )).order_by(S.id).limit(limit)
    async with db.session() as s:
        if not (await s.execute(wanted.limit(1))).first():
            return []                   # nothing due: no lock is taken at all
    async with db.session() as s:
        if db.dialect() == "sqlite":
            await s.execute(text("UPDATE subscriptions SET id = id WHERE id < 0"))
            ids = [i for (i,) in (await s.execute(wanted)).all()]
        else:
            ids = [i for (i,) in (await s.execute(
                wanted.with_for_update(skip_locked=True))).all()]
        for sub in (await s.execute(select(S).where(S.id.in_(ids)))).scalars().all() \
                if ids else []:
            sub.checked_at = at
        return ids


async def sweep(now: float | None = None) -> dict[str, int]:
    """One round: settle what is due, stop what is suspended and running.
    Never raises."""
    stamp = clock() if now is None else now
    out = {"looked": 0, "failed": 0, "running": 0}
    try:
        ids = await _claim(stamp)
    except Exception as e:              # noqa: BLE001
        log.warning("subscriptions could not be swept: %s", type(e).__name__)
        ids = []
    for sub_id in ids:
        out["looked"] += 1
        try:
            await settle(sub_id, now=stamp)
        except StripeError as e:
            out["failed"] += 1
            log.warning("subscription %s could not be settled: %s", sub_id, e.kind)
        except Exception as e:          # noqa: BLE001
            out["failed"] += 1
            log.error("subscription %s could not be settled: %s", sub_id,
                      type(e).__name__)
    out["running"] = await _enforce(stamp)
    await _stuck(stamp)
    return out


_STUCK = "could not be taken down an hour after its time was up"
_FOR_NOTHING = "paid after Stripe had ended it: refund that payment in Stripe"


async def _stuck(stamp: float) -> None:
    """One that is still being taken down an hour after its time was up
    must not stay unnoticed: it is marked, and said once in the owner's log."""
    numbers = []
    try:
        async with db.session() as s:
            ids = [i for (i,) in (await s.execute(select(Subscription.id).where(
                Subscription.status == "ending", Subscription.note == "",
                Subscription.delete_at < db.from_epoch(stamp - STUCK_AFTER)).limit(20))
                                  ).all()]
            for sub_id in ids:
                sub = await _lock(s, Subscription, sub_id)
                if sub.status == "ending" and not sub.note:
                    sub.note = _STUCK
                    numbers.append((await _about(s, sub)).number)
    except Exception as e:              # noqa: BLE001
        log.warning("stuck subscriptions could not be looked for: %s", type(e).__name__)
        return
    for number in numbers:
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         detail=f"order {number}: its time was up an hour ago and it has "
                                "still not been taken down: Stripe or its machine could "
                                "not be reached. It is tried again every minute.",
                         door=surfaces.CONSOLE)


async def run_forever() -> None:
    global _wake
    _wake = asyncio.Event()
    while True:
        try:
            await sweep()
        except asyncio.CancelledError:
            raise
        except Exception as e:          # noqa: BLE001
            log.warning("the subscription sweep failed: %s", type(e).__name__)
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), SWEEP_EVERY)
        except asyncio.TimeoutError:
            pass


# --- what the customer is shown ----------------------------------------------------------


def _view(sub: Subscription, order: Order | None, room: Allowance | None,
          server_name: str | None) -> dict[str, Any]:
    snap = order.plan if order is not None and isinstance(order.plan, dict) else {}
    late = sub.unpaid_since is not None and sub.status in ("past_due", "suspended", "ending")
    return {
        "order": order.number if order is not None else None,
        "plan": str(snap.get("name") or ""), "status": sub.status,
        "test": sub.mode == "test",
        "paid_until": None if late else db.epoch(sub.current_period_end),
        "server_id": room.server_id if room is not None else None,
        "server_name": server_name,
        "unpaid": None if not late else {
            "since": db.epoch(sub.unpaid_since), "why": sub.unpaid_why or "failed",
            "suspend_at": db.epoch(sub.suspend_at), "delete_at": db.epoch(sub.delete_at),
            "suspended": sub.status != "past_due",
            # There is an invoice to pay, and paying it brings the server back.
            "can_pay": bool(sub.status in ("past_due", "suspended")
                            and sub.unpaid_why != "ended" and sub.latest_invoice_id)}}


def _theirs(user_id: int):
    return select(Subscription, Order, Allowance, Server.name) \
        .join(Customer, Customer.id == Subscription.customer_id) \
        .outerjoin(Order, Order.id == Subscription.order_id) \
        .outerjoin(Allowance, (Allowance.id == Subscription.allowance_id)
                   & Allowance.revoked_at.is_(None)) \
        .outerjoin(Server, Server.uuid == Allowance.server_id) \
        .where(Customer.user_id == int(user_id))


async def mine(user: dict) -> list[dict[str, Any]]:
    """This customer's own subscriptions that are running or late, oldest
    first, as their console shows them."""
    async with db.session() as s:
        rows = (await s.execute(_theirs(user["id"]).where(
            Subscription.status.in_(LIVING + ("ending",))).order_by(Subscription.id))).all()
        return [_view(sub, order, room, name) for sub, order, room, name in rows]


async def _mine_one(s, user_id: int, number: Any):
    """One of the caller's own, by its order's number. Anybody else's, and
    one that is not there, are the same answer."""
    wanted = str(number or "").strip().upper()[:24]
    row = (await s.execute(_theirs(user_id).where(
        Order.number == wanted, Order.user_id == int(user_id)))).first() if wanted else None
    if row is None:
        raise BillingError("No such subscription.", 404, "not_found")
    return row


async def pay_link(user: dict, number: Any, *, now: float | None = None) -> dict[str, Any]:
    """"Pay now": where Stripe's page for the invoice that is waiting is.
    Stripe is asked each time (the address is Stripe's to give), so the
    presses are counted. `url` None says there is nothing to pay any more,
    and `subscription` says what became of it."""
    stamp = clock() if now is None else now
    async with db.session() as s:
        sub, order, room, name = await _mine_one(s, user["id"], number)
        view = _view(sub, order, room, name)
        sub_id, mode, invoice_id = sub.id, sub.mode, sub.latest_invoice_id
        theirs_id, cust_id = sub.stripe_subscription_id, sub.customer_id
    if not (view["unpaid"] and view["unpaid"]["can_pay"]):
        return {"subscription": view, "url": None}
    wait = await throttle.attempt(PAY_ACCOUNT, str(user["id"]), stamp)
    if wait:
        raise BillingError(f"That is a lot of presses. Try again {throttle.words(wait)}.",
                           429, "slow_down")
    known = await stripelink.ref(mode, "customer", cust_id)
    try:
        invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
    except StripeError:
        raise BillingError("Payments are not available right now. Please try again in a "
                           "little while.", 503, "payments_unavailable") from None
    url = str(invoice.get("hosted_invoice_url") or "")
    if _sub_of(invoice) != theirs_id or known is None \
            or _id_of(invoice.get("customer")) != known["stripe_id"]:
        # An invoice that is not this subscription's own. Nobody is sent to it.
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         detail=f"order {view['order']}: the invoice kept for it is not "
                                "its own at Stripe. \"Pay now\" was refused.",
                         door=surfaces.CONSOLE)
        raise BillingError("That cannot be paid here just now. This is on our side: "
                           "please get in touch.", 409, "not_payable")
    if invoice.get("status") == "open" and url.startswith("https://"):
        return {"subscription": view, "url": url}
    await _settle_quietly(sub_id)       # paid meanwhile, or no longer payable
    async with db.session() as s:
        sub, order, room, name = await _mine_one(s, user["id"], number)
        return {"subscription": _view(sub, order, room, name), "url": None}


async def _settle_quietly(sub_id: int) -> None:
    try:
        await settle(sub_id)
    except StripeError as e:
        log.warning("subscription %s could not be checked with Stripe: %s", sub_id, e.kind)
    except Exception as e:              # noqa: BLE001
        log.error("subscription %s could not be settled: %s", sub_id, type(e).__name__)


# --- the owner ---------------------------------------------------------------------------


def _owner_view(sub: Subscription, order: Order | None, room: Allowance | None,
                server_name: str | None, email: str | None) -> dict[str, Any]:
    return {**_view(sub, order, room, server_name), "id": sub.id, "email": email or "",
            "mode": sub.mode, "stripe_status": sub.stripe_status or "",
            "stripe_id": sub.stripe_subscription_id or "",
            "paid_until": db.epoch(sub.current_period_end),
            "created": db.epoch(sub.created_at), "checked": db.epoch(sub.checked_at),
            "warned": db.epoch(sub.warned_at), "ended": db.epoch(sub.ended_at),
            "note": sub.note or "",
            "needs_you": bool(sub.note) or bool(
                sub.unpaid_why == "ended" and sub.status in ("past_due", "suspended")
                and not sub.cancel_at_period_end)}


def _everyones():
    return select(Subscription, Order, Allowance, Server.name, User.email) \
        .join(Customer, Customer.id == Subscription.customer_id) \
        .outerjoin(User, User.id == Customer.user_id) \
        .outerjoin(Order, Order.id == Subscription.order_id) \
        .outerjoin(Allowance, (Allowance.id == Subscription.allowance_id)
                   & Allowance.revoked_at.is_(None)) \
        .outerjoin(Server, Server.uuid == Allowance.server_id)


async def listing(*, status: Any = None, before: Any = None, limit: int = 50
                  ) -> dict[str, Any]:
    """Subscriptions, newest first, for the owner: whose, what, until when
    it is paid, and where its clock stands if it is late."""
    query = _everyones()
    if status in STATES:
        query = query.where(Subscription.status == status)
    if isinstance(before, int) and not isinstance(before, bool) and before > 0:
        query = query.where(Subscription.id < before)
    async with db.session() as s:
        rows = (await s.execute(query.order_by(Subscription.id.desc()).limit(limit + 1))
                ).all()
        out = [_owner_view(*row) for row in rows[:limit]]
    return {"subscriptions": out, "more": len(rows) > limit,
            "next": out[-1]["id"] if len(rows) > limit and out else None}


async def one(sub_id: Any) -> dict[str, Any]:
    if isinstance(sub_id, bool) or not isinstance(sub_id, int):
        raise BillingError("No such subscription.", 404, "not_found")
    async with db.session() as s:
        row = (await s.execute(_everyones().where(Subscription.id == sub_id))).first()
        if row is None:
            raise BillingError("No such subscription.", 404, "not_found")
        return _owner_view(*row)


async def compare(sub_id: Any) -> dict[str, Any]:
    """The owner asks for one to be read from Stripe now."""
    before = await one(sub_id)
    try:
        await settle(before["id"])
    except StripeError as e:
        raise BillingError(f"Stripe could not be asked ({e.kind}). Nothing was changed.",
                           503, "payments_unavailable") from None
    return await one(sub_id)


async def more_time(sub_id: Any, days: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Move a late subscription's dates `days` later, and tell its customer
    the new ones. Dates only ever move this way: later, by the owner's
    hand. Returns (before, after)."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MORE_TIME_MAX:
        raise BillingError(f"More time is between 1 and {MORE_TIME_MAX} days.", 400,
                           "bad_days")
    before = await one(sub_id)
    texts = await accounts._texts("more_time")
    stamp, add = clock(), days * DAY
    async with db.session() as s:
        sub = await _lock(s, Subscription, before["id"])
        if sub is None or sub.status not in ("past_due", "suspended") \
                or sub.unpaid_since is None:
            raise BillingError("Only a subscription that is late, and not yet being "
                               "taken down, has dates to move.", 409, "not_late")
        about = await _about(s, sub)
        if sub.status == "past_due":
            sub.suspend_at = db.from_epoch(db.epoch(sub.suspend_at) + add)
        sub.warn_at = db.from_epoch(db.epoch(sub.warn_at) + add)
        sub.delete_at = db.from_epoch(db.epoch(sub.delete_at) + add)
        if sub.warned_at is not None and db.epoch(sub.warn_at) > stamp:
            sub.warned_at = None        # the last warning will be for the new date
        if sub.note == _STUCK:
            sub.note = ""
        await _send(s, texts, about, "more_time", suspend=_day(db.epoch(sub.suspend_at)),
                    delete=_day(db.epoch(sub.delete_at)))
    mail.kick()
    return before, await one(sub_id)
