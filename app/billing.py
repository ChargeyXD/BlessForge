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

**Cancelling is the customer's, and so is changing their mind.** "Cancel"
asks Stripe to end the subscription when its paid time is up; the server
runs until then and "Resume" takes it back. Nothing here decides the
date: it is what Stripe says (`ends_at`), read back after asking.

**A cancellation gives the memory back; a missed payment does not.** When
Stripe ends a subscription that was paid up (its customer cancelled, or
somebody ended it at Stripe), it is `cancelled`: its room goes back to the
pool at once, and its server is KEPT, stopped, with its files, for the
time a suspended server is kept (`servers.kept_until`). A kept server
cannot be started and counts against no pool. It gets the same last
warning as a suspended one, and is then deleted through the same one-way
door (`ending`). Ordering again before then moves it into the new order's
room (`bring_back`): same server, same files, same port. It is not taken
down while such an order waits to be paid, so an order placed before its
date can be paid after it.

**Stripe keeps the invoices; BlessForge keeps a copy.** Each of a
subscription's invoices has a copy (`invoices`), re-read from Stripe at
every invoice notice and at every look at the subscription while it is
not settled. The link to an invoice's PDF is asked from Stripe at each
press and never kept.

**The card on file is changed on Stripe's page.** "Change" opens Stripe's
own portal, set up for one thing: a new payment method. The card the
customer chooses there becomes the one every one of their servers is paid
with, if they opened the portal from here in the last day; what is shown
is read back from Stripe (`pay_method`), never typed here.

**Money going back is app/refunds.py's.** A first order taken back, a
withdrawal, or the owner's refund with "end it" ends a subscription here at
once through `shelve` (the same end as a cancellation: room back, server
kept); Stripe is told straight after, and a refund that cannot reach Stripe
yet is tried again by the sweep. A payment disputed with the bank holds the
subscription suspended (`disputed_at`) whatever else is paid, until the
dispute is won; lost, it runs on the missed-payment clock with the reason
"disputed", which Stripe ending it does not overwrite and which cannot be
paid.

No number in this file is the business's: the three timings are settings.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import aliased

from app import (accounts, allowances, auth, catalogue, db, mail, paynotices, settings,
                 stripeapi, stripelink, surfaces, taxes, throttle)
from app.db.models import (Allowance, Customer, InvoiceCopy, Order, PlanChange, Server,
                           Subscription, User, now as _utcnow)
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
# So does every invoice's PDF, and the card page; and Cancel and Resume each
# ask Stripe to change the subscription.
PDF_ACCOUNT = throttle.Limit("billing.pdf", free=60, window=3600)
CARD_ACCOUNT = throttle.Limit("billing.card", free=10, window=3600)
CHANGE_ACCOUNT = throttle.Limit("billing.change", free=12, window=3600)
# A card chosen in Stripe's portal is made the one every server of the
# customer's is paid with only if they opened the portal from here within
# this long: a change made some other way (in Stripe's dashboard) is not
# spread by BlessForge.
PORTAL_WINDOW = DAY
INVOICES_SHOWN = 50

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


async def _kept(s, sub_id: int, *, lock: bool = False) -> Server | None:
    """The server KEPT from this subscription, if it still is."""
    query = select(Server).where(Server.subscription_id == int(sub_id),
                                 Server.shelved_at.is_not(None)).order_by(Server.uuid)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await s.execute(query.limit(1))).scalars().first()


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
    if server is None and room is None:
        # Its room went back when it was cancelled; its server may be kept.
        server = await _kept(s, sub.id, lock=lock)
    snap = order.plan if order is not None and isinstance(order.plan, dict) else {}
    # A plan change that took effect (app/planchange.py) says what it is on now.
    now = (await s.execute(select(PlanChange.plan).where(
        PlanChange.subscription_id == sub.id, PlanChange.state.in_(("applying", "done")))
        .order_by(PlanChange.id.desc()).limit(1))).scalar_one_or_none()
    if isinstance(now, dict):
        snap = now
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


async def tell_machine(server_id: str | None) -> None:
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
            await tell_machine(server_id)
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


_BRANDS = {"amex": "American Express", "cartes_bancaires": "Cartes Bancaires",
           "diners": "Diners Club", "discover": "Discover", "eftpos_au": "eftpos",
           "jcb": "JCB", "mastercard": "Mastercard", "unionpay": "UnionPay",
           "visa": "Visa", "link": "Link"}
_KINDS = {"card": "Card", "link": "Link", "sepa_debit": "SEPA Direct Debit",
          "ideal": "iDEAL", "bancontact": "Bancontact", "paypal": "PayPal",
          "revolut_pay": "Revolut Pay", "amazon_pay": "Amazon Pay", "klarna": "Klarna"}
_WALLETS = {"apple_pay": "Apple Pay", "google_pay": "Google Pay", "link": "Link",
            "samsung_pay": "Samsung Pay"}


def _label(method: dict[str, Any]) -> str:
    """A payment method as its owner knows it: "Visa ending 4242". Only
    what Stripe shows anybody: a brand, a wallet and four digits."""
    kind = str(method.get("type") or "")
    inner = method.get(kind) if isinstance(method.get(kind), dict) else {}
    name = _KINDS.get(kind) or kind.replace("_", " ").strip().capitalize() or "Payment method"
    if kind == "card":
        brand = str(inner.get("display_brand") or inner.get("brand") or "")
        name = _BRANDS.get(brand) or brand.replace("_", " ").title() or "Card"
    last4 = str(inner.get("last4") or "")
    out = f"{name} ending {last4}" if last4.isdigit() and len(last4) == 4 else name
    wallet = inner.get("wallet") if isinstance(inner.get("wallet"), dict) else {}
    if wallet.get("type") in _WALLETS:
        out += f" ({_WALLETS[wallet['type']]})"
    return out[:60]


async def _pay_with(mode: str, theirs: dict[str, Any], known: str | None
                    ) -> tuple[str | None, str | None]:
    """(id, label) of what Stripe charges for this subscription: its own
    payment method if it has one, else its customer's. The label is None
    when the id is the one already `known` (nothing to read). Best effort:
    if Stripe cannot be asked, it is "as it was"."""
    try:
        found = _id_of(theirs.get("default_payment_method"))
        if not found and _id_of(theirs.get("customer")):
            them = await stripeapi.get(
                mode, f"/v1/customers/{stripeapi.ident(_id_of(theirs['customer']))}")
            found = _id_of((them.get("invoice_settings") or {}).get("default_payment_method")
                           if isinstance(them.get("invoice_settings"), dict) else None)
        if not found:
            return None, ""
        if found == known:
            return found, None
        method = await stripeapi.get(
            mode, f"/v1/payment_methods/{stripeapi.ident(found)}")
        return found, _label(method)
    except StripeError as e:
        log.info("the payment method of a subscription could not be read: %s", e.kind)
        return known, None


def _amount(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


async def _copy(mode: str, invoice: dict[str, Any], sub_id: int, cust_id: int | None
                ) -> None:
    """Make our copy of one of Stripe's invoices match it."""
    theirs_id = _id_of(invoice.get("id"))
    status = str(invoice.get("status") or "")
    if not theirs_id or status not in ("draft", "open", "paid", "void", "uncollectible"):
        return
    total = _amount(invoice.get("total"))
    before = invoice.get("total_excluding_tax")
    before = _amount(before) if isinstance(before, int) else total
    moved = invoice.get("status_transitions") if isinstance(
        invoice.get("status_transitions"), dict) else {}
    issued = invoice.get("effective_at") or moved.get("finalized_at") or invoice.get("created")
    paid = moved.get("paid_at")
    fields = dict(
        number=str(invoice.get("number") or "")[:64], status=status,
        reason=str(invoice.get("billing_reason") or "")[:40],
        currency=str(invoice.get("currency") or "").upper()[:3],
        before_tax_minor=before, tax_minor=max(0, total - before), total_minor=total,
        tax_note=taxes.note_of(invoice),
        paid_minor=_amount(invoice.get("amount_paid")),
        credited_minor=_amount(invoice.get("post_payment_credit_notes_amount"))
        + _amount(invoice.get("pre_payment_credit_notes_amount")),
        issued_at=db.from_epoch(issued) if isinstance(issued, (int, float)) and issued > 0
        else None,
        paid_at=db.from_epoch(paid) if isinstance(paid, (int, float)) and paid > 0 else None)
    async with db.session() as s:
        row = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.mode == mode, InvoiceCopy.stripe_invoice_id == theirs_id[:64])
            .with_for_update())).scalar_one_or_none()
        if row is None:
            s.add(InvoiceCopy(mode=mode, stripe_invoice_id=theirs_id[:64],
                              subscription_id=sub_id, customer_id=cust_id, **fields))
        else:
            for key, value in fields.items():
                setattr(row, key, value)


async def _copies(mode: str, sub_id: int, cust_id: int | None, theirs_id: str,
                  latest: str, have: dict[str, Any] | None = None) -> None:
    """Our copies of this subscription's invoices, brought up to date: its
    latest, unless it is already `have` (just read) or settled here; and
    every other copy that was still waiting to be settled when last read.
    Best effort: what cannot be read now is read at the next look."""
    async with db.session() as s:
        rows = (await s.execute(select(InvoiceCopy.stripe_invoice_id, InvoiceCopy.status)
                                .where(InvoiceCopy.mode == mode,
                                       InvoiceCopy.subscription_id == sub_id))).all()
    known = dict(rows)
    wanted = [i for i, st in known.items() if st in ("draft", "open")]
    if latest and known.get(latest) not in ("paid", "void", "uncollectible"):
        wanted.append(latest)
    for invoice_id in list(dict.fromkeys(wanted))[:6]:
        try:
            invoice = have if have and _id_of(have.get("id")) == invoice_id else \
                await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
            if _sub_of(invoice) != theirs_id:
                continue            # not this subscription's: never copied under it
            await _copy(mode, invoice, sub_id, cust_id)
        except StripeError as e:
            log.info("an invoice could not be read: %s", e.kind)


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
    out, theirs = await _settle_one(sub_id, why, stamp, take_down)
    # What became of a change of its plan (app/planchange.py) is decided by
    # the same look.
    from app import planchange
    await planchange.follow(sub_id, theirs, stamp)
    return out


async def _settle_one(sub_id: int, why: str | None, stamp: float, take_down: bool
                      ) -> tuple[str, dict[str, Any] | None]:
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        if sub is None:
            return "gone", None
        status, mode, theirs_id = sub.status, sub.mode, sub.stripe_subscription_id
    if status == "ending":
        return (await _end(sub_id, stamp) if take_down else status), None
    if status == "cancelled":
        out = await _keep(sub_id, stamp)
        return (await _end(sub_id, stamp) if out == "ending" and take_down else out), None
    if status not in LIVING or not theirs_id:
        return status, None
    theirs = await stripeapi.get(mode, f"/v1/subscriptions/{stripeapi.ident(theirs_id)}")
    said = str(theirs.get("status") or "")
    if said in ("active", "trialing"):
        return await _paid(sub_id, theirs, stamp), theirs
    if said in ("past_due", "unpaid"):
        out = await _unpaid(sub_id, theirs, stamp, why=why, over=False)
    elif said == "canceled" and status == "active" and await _paid_up(mode, theirs):
        return await _lapse(sub_id, theirs, stamp), theirs
    elif said in ("canceled", "incomplete_expired"):
        out = await _unpaid(sub_id, theirs, stamp, why="ended", over=True)
    else:
        return await _odd(sub_id, said), theirs
    if out == "ending" and take_down:
        return await _end(sub_id, stamp), theirs
    return out, theirs


def _ends(theirs: dict[str, Any], until: float | None) -> float | None:
    """When Stripe will end a subscription that is set to end, else None.
    Subscriptions made in the pinned API version say it with `cancel_at`;
    older ones with `cancel_at_period_end`."""
    at = theirs.get("cancel_at")
    if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0:
        return float(at)
    return until if theirs.get("cancel_at_period_end") and until else None


async def _paid_up(mode: str, theirs: dict[str, Any]) -> bool:
    """Whether a subscription Stripe has ended was paid for to its end: it
    was cancelled (by its customer, or somebody at Stripe), not given up on
    for a payment that never came."""
    details = theirs.get("cancellation_details") if isinstance(
        theirs.get("cancellation_details"), dict) else {}
    if details.get("reason") in ("payment_failed", "payment_disputed"):
        return False
    invoice_id = _id_of(theirs.get("latest_invoice"))
    if not invoice_id:
        return True
    invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
    if invoice.get("status") not in ("open", "uncollectible"):
        return True
    # The charge of an upgrade that never took effect (app/planchange.py) is
    # not a term left unpaid: what was paid for was had.
    async with db.session() as s:
        return (await s.execute(select(PlanChange.id).where(
            PlanChange.invoice_id == invoice_id[:64]).limit(1))).first() is not None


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


async def _looked_up(sub_id: int, theirs: dict[str, Any], latest: str,
                     have: dict[str, Any] | None = None) -> tuple[str | None, str | None]:
    """What a look at Stripe brings besides the subscription's state: its
    invoices' copies, brought up to date, and what it is paid with."""
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        if sub is None:
            return None, None
        mode, cust_id, theirs_id, known = sub.mode, sub.customer_id, \
            sub.stripe_subscription_id or "", sub.pay_method_id
    await _copies(mode, sub_id, cust_id, theirs_id, latest, have)
    return await _pay_with(mode, theirs, known)


def _pay_method(sub: Subscription, found: tuple[str | None, str | None]) -> None:
    method_id, label = found
    if label is not None:
        sub.pay_method_id, sub.pay_method = method_id, label


async def _paid(sub_id: int, theirs: dict[str, Any], stamp: float) -> str:
    """Stripe says it is being paid for. A subscription that was late has
    everything back."""
    texts = await accounts._texts("paid_again", "cancelled", "resumed")
    until = _until(theirs)
    ends = _ends(theirs, until)
    found = await _looked_up(sub_id, theirs, _id_of(theirs.get("latest_invoice")))
    back, server_id, turned = None, None, None
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status not in LIVING:
            return "gone" if sub is None else sub.status
        about = await _about(s, sub, lock=True)
        sub.stripe_status = str(theirs.get("status") or "")[:24]
        was_ending = bool(sub.cancel_at_period_end)
        sub.cancel_at_period_end = ends is not None
        sub.ends_at = db.from_epoch(ends) if ends is not None else None
        _pay_method(sub, found)
        if until:
            sub.current_period_end = db.from_epoch(until)
        sub.checked_at = db.from_epoch(stamp)
        # Set to end, or not any more: its customer is told, whoever did it.
        if ends is not None and not was_ending:
            turned = "cancelled"
            await _send(s, texts, about, "cancelled", ends=_day(ends))
        elif ends is None and was_ending:
            turned = "resumed"
            await _send(s, texts, about, "resumed")
        if sub.disputed_at is not None:
            # A payment of it is disputed with the bank (app/refunds.py): it
            # stays suspended, whatever is paid, until the dispute is won.
            if sub.unpaid_since is not None:
                kept_since = sub.suspended_at
                _clear(sub)
                sub.suspended_at = kept_since
        elif sub.status != "active" or sub.unpaid_since is not None:
            back = sub.status
            sub.status = "active"
            _clear(sub)
            if about.room is not None:
                server_id = await allowances.resume(s, about.room)
            await _send(s, texts, about, "paid_again")
        elif sub.note:
            sub.note = ""
        status = sub.status
    if turned:
        mail.kick()
    if back is None:
        return status
    mail.kick()
    await tell_machine(server_id)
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
    due, waiting, for_nothing, invoice = None, False, False, None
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
    found = await _looked_up(sub_id, theirs, invoice_id, invoice)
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
        _pay_method(sub, found)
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
        elif over and sub.unpaid_why not in ("ended", "disputed"):
            sub.unpaid_why = "ended"
            did.append("ended")
        elif not over and why in ("failed", "action") \
                and sub.unpaid_why not in ("ended", "disputed"):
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
        await tell_machine(server_id)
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


# --- cancelled: the memory goes back, the server is kept ------------------------------


async def _lapse(sub_id: int, theirs: dict[str, Any], stamp: float) -> str:
    """Stripe has ended a subscription that was paid up: it was cancelled.
    In one transaction its room goes back to the pool and its server is
    KEPT, stopped, with its files, until a date worked out now from the
    owner's timings and told to the customer."""
    conf = await _timings()
    texts = await accounts._texts("sub_lapsed", "sub_over")
    until = stamp + conf["kept"] * DAY
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status != "active":
            return "gone" if sub is None else sub.status
        about = await _about(s, sub, lock=True)
        asked = bool(sub.cancel_at_period_end)
        server_id = await shelve(s, sub, about, stamp, until)
        sub.stripe_status = str(theirs.get("status") or "canceled")[:24]
        if server_id:
            await _send(s, texts, about, "sub_lapsed", delete=_day(until))
        else:
            await _send(s, texts, about, "sub_over")
    mail.kick()
    if server_id:
        await tell_machine(server_id)
        await _stop(server_id, stamp)
    kept = (f"Its server is stopped and kept, with its files, until {_day(until)}; "
            if server_id else "No server had been made in it; ")
    await auth.audit(
        actor="stripe", action="billing.cancelled" if asked else "billing.alert", ok=asked,
        server_id=server_id or "",
        detail=f"order {about.number}: " + ("ended on the date it was set to end on. "
                                            if asked else
                                            "ended at Stripe while it was paid up, not by "
                                            "its customer's Cancel here. ")
        + kept + "its room went back to the pool.", door=surfaces.CONSOLE)
    return "cancelled"


async def shelve(s, sub: Subscription, about: _About, stamp: float, until: float
                 ) -> str | None:
    """Inside the caller's transaction, with `sub` and `about` locked: the
    subscription is over now, not for a missed payment (cancelled, or
    refunded). Its room goes back to the pool and its server is KEPT,
    stopped, with its files, until `until`. Returns the kept server's id;
    the caller tells its machine and stops it once this has committed."""
    server_id = None
    if about.room is not None:
        server = await s.get(Server, about.room.server_id, with_for_update=True,
                             populate_existing=True) if about.room.server_id else None
        if server is not None:
            at = db.from_epoch(stamp)
            server.shelved_at, server.kept_until = at, db.from_epoch(until)
            server.shelf_warned_at = None
            server.suspended_at = server.suspended_at or at
            server.subscription_id = sub.id
            server_id = server.uuid
        about.room.server_id = None
        about.room.revoked_at = _utcnow()
    sub.status, sub.ended_at = "cancelled", db.from_epoch(stamp)
    sub.latest_invoice_id, sub.note = None, ""
    sub.checked_at = db.from_epoch(stamp)
    return server_id


async def _keep(sub_id: int, stamp: float) -> str:
    """The clock of a cancelled subscription's KEPT server: the last
    warning, then `ending`, when the server is taken down like any other.
    Returns the status afterwards."""
    conf = await _timings()
    texts = await accounts._texts("files_warning")
    did = []
    async with db.session() as s:
        sub = await _lock(s, Subscription, sub_id)
        if sub is None or sub.status != "cancelled":
            return "gone" if sub is None else sub.status
        server = await _kept(s, sub.id, lock=True)
        if server is None:
            return sub.status           # brought back, or there never was one
        about = await _about(s, sub)
        kept = db.epoch(server.kept_until) or stamp
        warn_at = max(db.epoch(server.shelved_at) or stamp, kept - conf["warn"] * DAY)
        warns = warn_at < kept
        if warns and server.shelf_warned_at is None and stamp >= warn_at:
            if kept - stamp < WARN_NOTICE / 2:
                # The warning is late (BlessForge was not running when it
                # was due): the deletion waits for it.
                kept = stamp + WARN_NOTICE
                server.kept_until = db.from_epoch(kept)
            server.shelf_warned_at = db.from_epoch(stamp)
            await _send(s, texts, about, "files_warning", delete=_day(kept))
            did.append("warned")
        if (not warns or server.shelf_warned_at is not None) and stamp >= kept:
            # Not while an order to bring it back is being paid for: its
            # payment page closes within the order's hold, and then this
            # goes on (`bring_back`).
            waiting = (await s.execute(select(Order.id).where(
                Order.bring_back == server.uuid, Order.state == "awaiting_payment",
                Order.hold_until > db.from_epoch(stamp)).limit(1))).first()
            if waiting is None:
                sub.status = "ending"
                did.append("ending")
        sub.checked_at = db.from_epoch(stamp)
        status, server_id = sub.status, server.uuid
    if "warned" in did:
        mail.kick()
        await auth.audit(actor="blessforge", action="billing.warn", server_id=server_id,
                         detail=f"order {about.number}: the last warning was sent; its kept "
                                f"server is deleted on {_day(kept)}", door=surfaces.CONSOLE)
    return status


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
    texts = await accounts._texts("server_deleted", "files_deleted")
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
        # A cancelled one never missed a payment: its customer is told that
        # the time it was kept is over, not that it was not paid for.
        unpaid = sub.unpaid_since is not None
        if unpaid:
            sub.ended_at = db.from_epoch(stamp)
        sub.status = "ended"
        sub.stripe_status, sub.latest_invoice_id, sub.note = "canceled", None, ""
        if unpaid or server_id:
            await _send(s, texts, about, "server_deleted" if unpaid else "files_deleted")
    mail.kick()
    await auth.audit(actor="blessforge", action="billing.end", server_id=server_id or "",
                     detail=f"order {number}: " + (
                         "its time was up. Its subscription was ended at Stripe, "
                         if unpaid else "the time its server was kept is over: ")
                     + ("its server and files were deleted, " if server_id else "")
                     + ("and its room went back to the pool" if unpaid else "and that is "
                        "the end of it"),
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
               "invoice.voided", "invoice.marked_uncollectible", "invoice.finalized")
async def _invoice_notice(notice: paynotices.Notice) -> str:
    """Something happened to an invoice. Whose it is, is read from the
    notice; what is true now is read from Stripe: the invoice (for our
    copy of it) and its subscription."""
    theirs_id = _sub_of(notice.object)
    sub_id = await _ours(notice.mode, theirs_id) if theirs_id else None
    if sub_id is None:
        # Also the first invoice of an order that is being paid right now:
        # the order (app/orders.py) is what opens that one, and the first
        # look at its subscription copies it.
        raise paynotices.NotOurs("an invoice of no subscription kept here")
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        cust_id = sub.customer_id if sub is not None else None
    invoice = await stripeapi.get(notice.mode,
                                  f"/v1/invoices/{stripeapi.ident(notice.object_id)}")
    if _sub_of(invoice) == theirs_id:
        await _copy(notice.mode, invoice, sub_id, cust_id)
    if notice.kind == "invoice.finalized":
        return f"subscription {sub_id}: invoice copied"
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


async def _claim(stamp: float, limit: int = 20, warn_days: int = 0) -> list[int]:
    """Subscriptions that need a look: one whose date has come, one that is
    being taken down, one whose end its customer asked for has come, one
    whose kept server is due its warning or its end, and every living one
    once a day. Taking one moves its `checked_at`, so two processes do not
    both ask Stripe about it."""
    S, K = Subscription, Server
    at, fresh = db.from_epoch(stamp), db.from_epoch(stamp - CHECK_EVERY)
    daily = db.from_epoch(stamp - COMPARE_EVERY)
    kept_due = select(K.subscription_id).where(
        K.shelved_at.is_not(None), K.subscription_id.is_not(None),
        or_(K.kept_until <= at,
            K.shelf_warned_at.is_(None)
            & (K.kept_until <= db.from_epoch(stamp + max(0, warn_days) * DAY))))
    wanted = select(S.id).where(
        S.stripe_subscription_id.is_not(None),
        or_(S.checked_at.is_(None), S.checked_at < fresh),
        or_(
            S.status == "ending",
            (S.status == "past_due") & (S.suspend_at <= at),
            (S.status == "suspended") & (S.delete_at <= at),
            (S.status == "suspended") & S.warned_at.is_(None) & (S.warn_at <= at)
            & (S.warn_at < S.delete_at),
            (S.status == "active") & S.cancel_at_period_end & (S.ends_at <= at),
            (S.status == "cancelled") & S.id.in_(kept_due),
            # A plan change waiting for a renewal that has come (app/planchange.py).
            S.status.in_(LIVING) & S.id.in_(select(PlanChange.subscription_id).where(
                PlanChange.state == "waiting", PlanChange.applies_at <= at)),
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
        ids = await _claim(stamp, warn_days=(await _timings())["warn"])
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
    from app import billingcheck, planchange, refunds
    await planchange.sweep(stamp)
    await refunds.sweep(stamp)
    await taxes.sweep(stamp)
    await billingcheck.sweep(stamp)         # once a day, in one process
    return out


_STUCK = "could not be taken down an hour after its time was up"
_FOR_NOTHING = "paid after Stripe had ended it: refund that payment in Stripe"


async def _stuck(stamp: float) -> None:
    """One that is still being taken down an hour after its time was up
    must not stay unnoticed: it is marked, and said once in the owner's log."""
    numbers = []
    late = db.from_epoch(stamp - STUCK_AFTER)
    # A cancelled subscription has no deletion date of its own: its time is
    # its kept server's.
    kept_late = select(Server.subscription_id).where(
        Server.shelved_at.is_not(None), Server.subscription_id.is_not(None),
        Server.kept_until < late)
    try:
        async with db.session() as s:
            ids = [i for (i,) in (await s.execute(select(Subscription.id).where(
                Subscription.status == "ending", Subscription.note == "",
                or_(Subscription.delete_at < late, Subscription.id.in_(kept_late))).limit(20))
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

_Kept = aliased(Server)
_Now = aliased(PlanChange)          # the change that decides what it is on now
_Next = aliased(PlanChange)         # the change being paid for, or waiting for the renewal


def _change_id(states: tuple[str, ...]):
    return select(func.max(PlanChange.id)).where(
        PlanChange.subscription_id == Subscription.id, PlanChange.state.in_(states)) \
        .correlate(Subscription).scalar_subquery()


@dataclass
class _Row:
    """One subscription with what the console says about it."""
    sub: Subscription
    order: Order | None
    room: Allowance | None
    server_name: str | None
    kept: Server | None
    now: PlanChange | None = None
    next: PlanChange | None = None


def _view(row: _Row, now: float | None = None, money: dict[str, Any] | None = None
          ) -> dict[str, Any]:
    """What the console shows of one subscription. `money`: what its
    customer can ask for back (app/refunds.py `offers`), where known."""
    from app import planchange
    stamp = clock() if now is None else now
    sub, order, room = row.sub, row.order, row.room
    money = money or {}
    # Under dispute with the bank; once lost, it is a late one like any other
    # (its reason "disputed"), with its dates.
    disputed = sub.disputed_at is not None and sub.status in LIVING \
        and sub.unpaid_why != "disputed"
    snap = order.plan if order is not None and isinstance(order.plan, dict) else {}
    terms = None if order is None else (order.list_minor, order.currency, order.term)
    if row.now is not None:
        snap = row.now.plan if isinstance(row.now.plan, dict) else snap
        terms = (row.now.list_minor, row.now.currency, row.now.term)
    late = sub.unpaid_since is not None and sub.status in ("past_due", "suspended", "ending")
    living = sub.status in LIVING and bool(sub.stripe_subscription_id)
    ends = db.epoch(sub.ends_at) if sub.status == "active" and sub.cancel_at_period_end \
        else None
    kept = row.kept if sub.status == "cancelled" else None
    return {
        "order": order.number if order is not None else None,
        "plan": str(snap.get("name") or ""), "status": sub.status,
        "test": sub.mode == "test",
        # What each renewal costs, before tax, as it was sold (or changed to).
        "price": None if terms is None else {
            "minor": int(terms[0]), "currency": terms[1], "term": terms[2],
            "decimals": catalogue.CURRENCIES.get(terms[1], (2, 0))[0]},
        "paid_until": None if late else db.epoch(sub.current_period_end),
        # Set to end on this date, as its customer (or somebody at Stripe) asked.
        "ends_at": ends,
        "pay_method": (sub.pay_method or None) if living else None,
        "can_cancel": bool(living and sub.status == "active" and not late
                           and not sub.cancel_at_period_end and not disputed),
        "can_resume": bool(living and ends is not None and ends > stamp),
        "can_change_card": living,
        # A change of its plan (app/planchange.py): one that can be asked
        # for, and one that is being paid for or waits for the renewal.
        "can_change": bool(living and sub.status == "active" and not late
                           and not sub.cancel_at_period_end and room is not None
                           and row.next is None and not disputed),
        # A payment of it is disputed with the customer's bank: it is
        # suspended until the bank decides (app/refunds.py).
        "disputed": disputed,
        # Money back (app/refunds.py): the first order's refund, and the
        # withdrawal form, each until when and roughly how much.
        "refund": money.get("refund"),
        "withdraw": money.get("withdraw"),
        "change": planchange.view(row.next) if row.next is not None else None,
        "server_id": room.server_id if room is not None
        else (kept.uuid if kept is not None else None),
        "server_name": row.server_name or (kept.name if kept is not None else None),
        "ended_at": db.epoch(sub.ended_at) if sub.status == "cancelled" else None,
        # Cancelled: its server is kept, stopped, until this date.
        "kept": None if kept is None else {
            "server_id": kept.uuid, "name": kept.name, "until": db.epoch(kept.kept_until)},
        "unpaid": None if not late else {
            "since": db.epoch(sub.unpaid_since), "why": sub.unpaid_why or "failed",
            "suspend_at": db.epoch(sub.suspend_at), "delete_at": db.epoch(sub.delete_at),
            "suspended": sub.status != "past_due",
            # There is an invoice to pay, and paying it brings the server back.
            "can_pay": bool(sub.status in ("past_due", "suspended")
                            and sub.unpaid_why not in ("ended", "disputed")
                            and sub.latest_invoice_id)}}


def _theirs(user_id: int):
    return select(Subscription, Order, Allowance, Server.name, _Kept, _Now, _Next) \
        .join(Customer, Customer.id == Subscription.customer_id) \
        .outerjoin(Order, Order.id == Subscription.order_id) \
        .outerjoin(Allowance, (Allowance.id == Subscription.allowance_id)
                   & Allowance.revoked_at.is_(None)) \
        .outerjoin(Server, Server.uuid == Allowance.server_id) \
        .outerjoin(_Kept, (_Kept.subscription_id == Subscription.id)
                   & _Kept.shelved_at.is_not(None)) \
        .outerjoin(_Now, _Now.id == _change_id(("applying", "done"))) \
        .outerjoin(_Next, _Next.id == _change_id(("paying", "waiting"))) \
        .where(Customer.user_id == int(user_id))


async def mine(user: dict) -> list[dict[str, Any]]:
    """This customer's own subscriptions that are running, late, or
    cancelled with a server still kept, oldest first, as their console
    shows them."""
    from app import refunds
    stamp = clock()
    async with db.session() as s:
        rows = [_Row(*row) for row in (await s.execute(_theirs(user["id"]).where(or_(
            Subscription.status.in_(LIVING + ("ending",)),
            (Subscription.status == "cancelled") & _Kept.uuid.is_not(None)))
            .order_by(Subscription.id))).all()]
    try:
        money = await refunds.offers(user["id"], rows, stamp)
    except Exception as e:              # noqa: BLE001
        log.warning("what can be asked back could not be worked out: %s", type(e).__name__)
        money = {}
    return [_view(row, stamp, money.get(row.sub.id)) for row in rows]


async def _mine_one(s, user_id: int, number: Any) -> _Row:
    """One of the caller's own, by its order's number. Anybody else's, and
    one that is not there, are the same answer."""
    wanted = str(number or "").strip().upper()[:24]
    row = (await s.execute(_theirs(user_id).where(
        Order.number == wanted, Order.user_id == int(user_id)))).first() if wanted else None
    if row is None:
        raise BillingError("No such subscription.", 404, "not_found")
    return _Row(*row)


def _unavailable() -> BillingError:
    return BillingError("Payments are not available right now. Please try again in a "
                        "little while.", 503, "payments_unavailable")


async def _slow(limit: throttle.Limit, user: dict, stamp: float) -> None:
    wait = await throttle.attempt(limit, str(user["id"]), stamp)
    if wait:
        raise BillingError(f"That is a lot of presses. Try again {throttle.words(wait)}.",
                           429, "slow_down")


async def pay_link(user: dict, number: Any, *, now: float | None = None) -> dict[str, Any]:
    """"Pay now": where Stripe's page for the invoice that is waiting is.
    Stripe is asked each time (the address is Stripe's to give), so the
    presses are counted. `url` None says there is nothing to pay any more,
    and `subscription` says what became of it."""
    stamp = clock() if now is None else now
    async with db.session() as s:
        row = await _mine_one(s, user["id"], number)
        view = _view(row, stamp)
        sub_id, mode, invoice_id = row.sub.id, row.sub.mode, row.sub.latest_invoice_id
        theirs_id, cust_id = row.sub.stripe_subscription_id, row.sub.customer_id
    if not (view["unpaid"] and view["unpaid"]["can_pay"]):
        return {"subscription": view, "url": None}
    await _slow(PAY_ACCOUNT, user, stamp)
    known = await stripelink.ref(mode, "customer", cust_id)
    try:
        invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
    except StripeError:
        raise _unavailable() from None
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
        return {"subscription": _view(await _mine_one(s, user["id"], number)), "url": None}


# --- cancelling, and changing one's mind ----------------------------------------------------


async def cancel(user: dict, number: Any, *, ip: str = "", now: float | None = None
                 ) -> dict[str, Any]:
    """"Cancel": ask Stripe to end this subscription when its paid time is
    up. Returns the subscription as it is afterwards."""
    return await _set_end(user, number, True, ip=ip, now=now)


async def resume(user: dict, number: Any, *, ip: str = "", now: float | None = None
                 ) -> dict[str, Any]:
    """"Resume": a subscription set to end goes on after all."""
    return await _set_end(user, number, False, ip=ip, now=now)


async def _set_end(user: dict, number: Any, end: bool, *, ip: str, now: float | None
                   ) -> dict[str, Any]:
    stamp = clock() if now is None else now
    async with db.session() as s:
        row = await _mine_one(s, user["id"], number)
        view = _view(row, stamp)
        sub_id, mode, theirs_id = row.sub.id, row.sub.mode, row.sub.stripe_subscription_id
    if end and not view["can_cancel"]:
        raise BillingError(
            "This is already set to end." if view["ends_at"] else
            "Only a subscription that is paid up can be cancelled here. If a payment is "
            "missing, its server ends on the date you were given unless it is paid.",
            409, "not_cancellable", subscription=view)
    if not end and not view["can_resume"]:
        raise BillingError("This is not set to end, or its time is already up.", 409,
                           "not_resumable", subscription=view)
    await _slow(CHANGE_ACCOUNT, user, stamp)
    path = f"/v1/subscriptions/{stripeapi.ident(theirs_id)}"
    try:
        theirs = await stripeapi.get(mode, path)
    except StripeError:
        raise _unavailable() from None
    if theirs.get("status") not in ("active", "trialing"):
        await _settle_quietly(sub_id)       # it changed meanwhile: say what it is now
        async with db.session() as s:
            fresh = _view(await _mine_one(s, user["id"], number))
        raise BillingError("That cannot be changed any more.", 409, "changed",
                           subscription=fresh)
    if end:
        classic = isinstance(theirs.get("billing_mode"), dict) \
            and theirs["billing_mode"].get("type") == "classic"
        # The pinned API version makes subscriptions "flexible", which end
        # at a date (`cancel_at`); the period's end is Stripe's to work out.
        asked = {"cancel_at_period_end": True} if classic \
            else {"cancel_at": "min_period_end"}
    else:
        asked = {"cancel_at_period_end": False} if theirs.get("cancel_at_period_end") \
            else {"cancel_at": ""}
    try:
        # A key of its own for every press: cancel, resume, cancel again
        # are three different asks, and a replay must not stand for one.
        await stripeapi.post(mode, path, asked,
                             once=f"bf:{mode}:{'end' if end else 'keep'}:{sub_id}:"
                                  f"{secrets.token_hex(8)}")
    except StripeError:
        await _settle_quietly(sub_id)       # the answer may have been lost on the way
        raise BillingError("That could not be done just now. Please try again in a "
                           "little while.", 503, "payments_unavailable") from None
    await _settle_quietly(sub_id)
    async with db.session() as s:
        after = _view(await _mine_one(s, user["id"], number))
    await auth.audit(actor=user.get("username") or "?",
                     action="billing.cancel" if end else "billing.resume",
                     detail=f"order {after['order']}: " + (
                         f"set to end on {_day(after['ends_at'])}" if after["ends_at"]
                         else "goes on") + " (asked by its customer)",
                     ip=ip, door=surfaces.CONSOLE)
    return after


# --- the card on file, through Stripe's portal ---------------------------------------------

_portal_busy: dict[str, asyncio.Lock] = {}
PORTAL_FEATURES = {
    # One thing only: a new payment method. Reading invoices is on
    # BlessForge's own page; cancelling and changing plan are too, because
    # they need the capacity check and the withdrawal rule.
    "payment_method_update": {"enabled": True},
    "invoice_history": {"enabled": False},
    "customer_update": {"enabled": False},
    "subscription_cancel": {"enabled": False},
    "subscription_update": {"enabled": False}}


async def _portal(mode: str, *, fresh: bool = False) -> str:
    """Stripe's portal set up as BlessForge wants it, in `mode`: made the
    first time it is needed, and kept. `fresh`: the one kept is gone."""
    async with _portal_busy.setdefault(mode, asyncio.Lock()):
        known = await stripelink.ref(mode, "portal")
        if known is not None and not fresh:
            return known["stripe_id"]
        made = await stripeapi.post(
            mode, "/v1/billing_portal/configurations",
            {"features": PORTAL_FEATURES, "name": "BlessForge: payment method",
             "metadata": {"made_by": stripelink.MARK}},
            once=f"bf:{mode}:portal:{secrets.token_hex(8)}")
        if not isinstance(made.get("id"), str):
            raise StripeError("Stripe did not say what it made.", kind="stripe_down",
                              unknown=True)
        await stripelink.remember(mode, "portal", made["id"],
                                  detail={"made_at": time.time()})
        return made["id"]


async def card_link(user: dict, number: Any, *, now: float | None = None) -> dict[str, Any]:
    """"Change" beside the payment method: the address of Stripe's page for
    a new one, for this subscription's customer. Asked from Stripe at each
    press; the page leads back to the console's Billing."""
    stamp = clock() if now is None else now
    async with db.session() as s:
        row = await _mine_one(s, user["id"], number)
        view = _view(row, stamp)
        mode, cust_id = row.sub.mode, row.sub.customer_id
    if not view["can_change_card"]:
        raise BillingError("This subscription is over: there is nothing to pay with.",
                           409, "not_living")
    await _slow(CARD_ACCOUNT, user, stamp)
    known = await stripelink.ref(mode, "customer", cust_id)
    base = surfaces.origin(surfaces.CONSOLE)
    if known is None or not base:
        raise BillingError("That cannot be changed here just now. This is on our side: "
                           "please get in touch.", 409, "no_customer")
    back = f"{base}/?billing=card"
    try:
        for attempt in (0, 1):
            try:
                page = await stripeapi.post(mode, "/v1/billing_portal/sessions", {
                    "customer": known["stripe_id"],
                    "configuration": await _portal(mode, fresh=bool(attempt)),
                    "return_url": back,
                    "flow_data": {"type": "payment_method_update",
                                  "after_completion": {"type": "redirect",
                                                       "redirect": {"return_url": back}}}},
                    once=f"bf:{mode}:card:{cust_id}:{secrets.token_hex(8)}")
                break
            except StripeError as e:
                # The setup that was kept has gone at Stripe: make it again, once.
                if attempt or e.kind != "invalid" or e.param != "configuration":
                    raise
    except StripeError:
        raise _unavailable() from None
    url = str(page.get("url") or "")
    if not url.startswith("https://"):
        raise _unavailable()
    # The card chosen there is the one every server of theirs is paid with
    # (`_card_notice`), if it comes back from this.
    await stripelink.remember(mode, "customer", known["stripe_id"], cust_id,
                              detail={**known["detail"], "portal_at": stamp})
    return {"url": url}


@paynotices.on("customer.updated")
async def _card_notice(notice: paynotices.Notice) -> str:
    """Something about one of our customers changed at Stripe; perhaps the
    card they pay with. If they chose a new one in the portal opened from
    here, it becomes the one every one of their subscriptions in this mode
    is paid with (a subscription made by Stripe's payment page keeps its
    own card otherwise). Then each is read again, for what it shows."""
    local = await stripelink.local_of(notice.mode, "customer", notice.object_id)
    if local is None or not local.isdigit():
        raise paynotices.NotOurs("a customer not made here")
    cust_id, mode = int(local), notice.mode
    known = await stripelink.ref(mode, "customer", cust_id)
    them = await stripeapi.get(mode, f"/v1/customers/{stripeapi.ident(notice.object_id)}")
    settings_ = them.get("invoice_settings") if isinstance(
        them.get("invoice_settings"), dict) else {}
    chosen = _id_of(settings_.get("default_payment_method"))
    detail = dict(known["detail"]) if known else {}
    opened = detail.get("portal_at")
    async with db.session() as s:
        ids = [(i, t) for i, t in (await s.execute(
            select(Subscription.id, Subscription.stripe_subscription_id).where(
                Subscription.customer_id == cust_id, Subscription.mode == mode,
                Subscription.status.in_(LIVING),
                Subscription.stripe_subscription_id.is_not(None)))).all()]
    moved = 0
    if chosen and chosen != detail.get("default_pm") and isinstance(opened, (int, float)) \
            and clock() - opened <= PORTAL_WINDOW:
        for sub_id, theirs_id in ids:
            path = f"/v1/subscriptions/{stripeapi.ident(theirs_id)}"
            own = _id_of((await stripeapi.get(mode, path)).get("default_payment_method"))
            if own and own != chosen:
                await stripeapi.post(mode, path, {"default_payment_method": chosen},
                                     once=f"bf:{mode}:card:{sub_id}:{chosen}")
                moved += 1
    if chosen != detail.get("default_pm"):
        await stripelink.remember(mode, "customer", notice.object_id, cust_id,
                                  detail={**detail, "default_pm": chosen or None})
    # Who they are for tax (their billing country, a business's number),
    # which Stripe's payment page may just have changed (app/taxes.py).
    tax = await taxes.copy_customer(mode, notice.object_id, cust_id, them)
    for sub_id, _theirs in ids:
        await settle(sub_id, take_down=False)
    return f"customer {cust_id}: {len(ids)} looked at" + (
        f", {moved} now paid with the card chosen in the portal" if moved else "") + (
        f"; {tax.split(': ', 1)[-1]}")


# --- invoices ----------------------------------------------------------------------------


def _invoice_view(copy: InvoiceCopy, number: str | None) -> dict[str, Any]:
    return {"id": copy.id, "number": copy.number, "order": number,
            "status": copy.status, "reason": copy.reason, "test": copy.mode == "test",
            "currency": copy.currency,
            "decimals": catalogue.CURRENCIES.get(copy.currency.lower(), (2, 0))[0],
            "before_tax_minor": int(copy.before_tax_minor),
            "tax_minor": int(copy.tax_minor), "total_minor": int(copy.total_minor),
            "tax_note": copy.tax_note or "",
            "paid_minor": int(copy.paid_minor), "credited_minor": int(copy.credited_minor),
            "issued": db.epoch(copy.issued_at), "paid": db.epoch(copy.paid_at)}


def _invoices_of(user_id: int):
    return select(InvoiceCopy, Order.number) \
        .join(Customer, Customer.id == InvoiceCopy.customer_id) \
        .outerjoin(Subscription, Subscription.id == InvoiceCopy.subscription_id) \
        .outerjoin(Order, Order.id == Subscription.order_id) \
        .where(Customer.user_id == int(user_id), InvoiceCopy.status != "draft")


async def invoices(user: dict) -> list[dict[str, Any]]:
    """This customer's own invoices, newest first. A draft is Stripe's
    work in progress, and is not shown."""
    async with db.session() as s:
        rows = (await s.execute(_invoices_of(user["id"]).order_by(
            InvoiceCopy.issued_at.desc(), InvoiceCopy.id.desc()).limit(INVOICES_SHOWN))).all()
    return [_invoice_view(copy, number) for copy, number in rows]


async def invoice_pdf(user: dict, invoice_id: Any, *, now: float | None = None
                      ) -> dict[str, Any]:
    """Where Stripe's PDF of one of this customer's invoices is, asked from
    Stripe now (the address is Stripe's to give, and is not kept)."""
    stamp = clock() if now is None else now
    if isinstance(invoice_id, bool) or not isinstance(invoice_id, int):
        raise BillingError("No such invoice.", 404, "not_found")
    async with db.session() as s:
        row = (await s.execute(_invoices_of(user["id"]).where(
            InvoiceCopy.id == invoice_id))).first()
        if row is None:
            raise BillingError("No such invoice.", 404, "not_found")
        copy = row[0]
        mode, theirs_id, cust_id = copy.mode, copy.stripe_invoice_id, copy.customer_id
    await _slow(PDF_ACCOUNT, user, stamp)
    known = await stripelink.ref(mode, "customer", cust_id)
    try:
        invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(theirs_id)}")
    except StripeError:
        raise _unavailable() from None
    url = str(invoice.get("invoice_pdf") or "")
    if known is None or _id_of(invoice.get("customer")) != known["stripe_id"]:
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         detail=f"invoice copy #{invoice_id}: Stripe's invoice is not its "
                                "customer's own. Its PDF was not given.",
                         door=surfaces.CONSOLE)
        raise BillingError("That cannot be shown here just now. This is on our side: "
                           "please get in touch.", 409, "not_theirs")
    if not url.startswith("https://"):
        raise BillingError("Stripe has no PDF of this invoice yet.", 409, "no_pdf")
    return {"url": url}


# --- a kept server comes back -----------------------------------------------------------


async def kept_for(user_id: int, server_id: Any, *, now: float | None = None
                   ) -> dict[str, Any] | None:
    """One of this customer's KEPT servers that an order can bring back:
    {"server_id", "node", "name", "until"}; None for anything else (gone,
    somebody else's, not kept, its time up)."""
    stamp = clock() if now is None else now
    if not isinstance(server_id, str) or not 0 < len(server_id) <= 36:
        return None
    async with db.session() as s:
        server = await s.get(Server, server_id)
        if server is None or server.shelved_at is None or server.owner_id != int(user_id) \
                or server.kind != "customer" or not server.node_id \
                or (db.epoch(server.kept_until) or 0) <= stamp:
            return None
        return {"server_id": server.uuid, "node": server.node_id, "name": server.name,
                "until": db.epoch(server.kept_until)}



async def bring_back(s, room: Allowance, server_id: str | None, *, user_id: int,
                     sub_id: int | None) -> str | None:
    """Move this customer's KEPT server into `room`, freshly paid for, inside
    the caller's transaction (the order's, app/orders.py). Returns the
    server's id, or None if it cannot come back (gone, somebody else's,
    being taken down, or on another machine): then the room is left empty
    for a new one. Its machine is the caller's to tell, after the commit.

    Its date does not decide this: a kept server is not taken down while an
    order to bring it back waits to be paid (`_keep`), so an order placed
    before the date may be paid after it. What decides is that its old
    subscription is still `cancelled`, not `ending`: read under the same
    locks, in the same order (subscription, then server), as `_keep` takes
    to move it on."""
    if not server_id:
        return None
    found = await s.get(Server, str(server_id)[:36])
    old_id = found.subscription_id if found is not None else None
    if old_id is None:
        return None
    old = await _lock(s, Subscription, old_id)
    server = await s.get(Server, str(server_id)[:36], with_for_update=True,
                         populate_existing=True)
    if old is None or old.status != "cancelled" or server is None \
            or server.shelved_at is None or server.subscription_id != old_id \
            or server.owner_id != int(user_id) or server.kind != "customer" \
            or server.node_id != room.node_id \
            or room.server_id is not None or room.user_id != int(user_id):
        return None
    # It takes the size of the room it comes back into: the plan just paid for.
    server.limits = {**(server.limits or {}), "memory_mb": int(room.memory_mb),
                     **allowances.server_limits(room)}
    server.shelved_at = server.kept_until = server.shelf_warned_at = None
    server.suspended_at = None
    server.subscription_id = sub_id
    room.server_id = server.uuid
    return server.uuid


async def _settle_quietly(sub_id: int) -> None:
    try:
        await settle(sub_id)
    except StripeError as e:
        log.warning("subscription %s could not be checked with Stripe: %s", sub_id, e.kind)
    except Exception as e:              # noqa: BLE001
        log.error("subscription %s could not be settled: %s", sub_id, type(e).__name__)


# --- the owner ---------------------------------------------------------------------------


def _owner_view(sub: Subscription, order: Order | None, room: Allowance | None,
                server_name: str | None, kept: Server | None, now: PlanChange | None,
                nxt: PlanChange | None, email: str | None) -> dict[str, Any]:
    view = _view(_Row(sub, order, room, server_name, kept, now, nxt))
    disputed = view["disputed"]
    return {**view, "id": sub.id, "email": email or "",
            "mode": sub.mode, "stripe_status": sub.stripe_status or "",
            "stripe_id": sub.stripe_subscription_id or "",
            "paid_until": db.epoch(sub.current_period_end),
            "created": db.epoch(sub.created_at), "checked": db.epoch(sub.checked_at),
            "warned": db.epoch(sub.warned_at), "ended": db.epoch(sub.ended_at),
            "pay_method": sub.pay_method or None,
            "change": None if nxt is None else {**view["change"], "by": nxt.by},
            "note": sub.note or "",
            "needs_you": bool(sub.note) or disputed or bool(
                sub.unpaid_why == "ended" and sub.status in ("past_due", "suspended")
                and not sub.cancel_at_period_end)}


def _everyones():
    return select(Subscription, Order, Allowance, Server.name, _Kept, _Now, _Next,
                  User.email) \
        .join(Customer, Customer.id == Subscription.customer_id) \
        .outerjoin(User, User.id == Customer.user_id) \
        .outerjoin(Order, Order.id == Subscription.order_id) \
        .outerjoin(Allowance, (Allowance.id == Subscription.allowance_id)
                   & Allowance.revoked_at.is_(None)) \
        .outerjoin(Server, Server.uuid == Allowance.server_id) \
        .outerjoin(_Kept, (_Kept.subscription_id == Subscription.id)
                   & _Kept.shelved_at.is_not(None)) \
        .outerjoin(_Now, _Now.id == _change_id(("applying", "done"))) \
        .outerjoin(_Next, _Next.id == _change_id(("paying", "waiting")))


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
