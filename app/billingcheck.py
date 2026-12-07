"""The daily check that billing's five rules held.

Billing keeps its rules as it goes, each where it acts (app/orders.py,
app/billing.py, app/refunds.py, app/paynotices.py). This is the check that
they HELD: once a day one process reads the books, and Stripe in each
connected mode, and says in the owner's log what does not add up:

  1. No sold server without a paid order or the owner's grant.
  2. No paid order without its room, or a refund.
  3. No payment at Stripe that BlessForge does not know of.
  4. One notice changes things once.
  5. Test never touches live.

It changes nothing, here or at Stripe. What it finds is for a person to
look at, because each finding means something went wrong that the code
did not expect, and the right answer depends on what.

Each finding is said once, as a "billing.alert" in the owner's log, the
day it is first found; the day's result is one "billing.check" entry, and
is shown at config (Payments). What was found is remembered (the `meta`
row "billing.check"): a finding that stands is not said again every day,
and one that went away and comes back is said again.

Stripe is read for what was paid since the last check (at most LOOK_BACK),
up to SETTLE ago: something paid in the last hour may not have been heard
of yet, and is looked at next time. Invoices and charges are listed;
each charge is then matched to its invoice, one question each. If Stripe
cannot be asked, its part waits for the next day and the screen says so.
"""
from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError

from app import auth, db, stripeapi, surfaces, vault
from app.db.models import (Allowance, InvoiceCopy, Meta, Order, Refund, Server,
                           Subscription, WebhookEvent)
from app.stripeapi import StripeError

log = logging.getLogger(__name__)

KEY = "billing.check"
DAY = 86400
EVERY = DAY
LOOK_BACK = 3 * DAY         # how far back Stripe is read, the first time and at most
SETTLE = 3600               # paid more recently than this: its notice may be on its way
KEEP_STRIPE = 7 * DAY       # a payment found at Stripe stays on the list this long
MOST = 300                  # invoices, and charges, read per mode in one check
SHOWN = 50                  # findings kept per rule
SAID = 20                   # new findings said one by one in a check; the rest together
# A notice still waiting this long after it came has outlived all its tries
# (about two days of them): whatever applies notices is not running.
STALLED = 3 * DAY
MODES = stripeapi.MODES

RULES = {
    1: "No sold server without a paid order or the owner's grant",
    2: "No paid order without its room, or a refund",
    3: "No payment at Stripe that BlessForge does not know of",
    4: "One notice changes things once",
    5: "Test never touches live",
}
# What still holds a room for a paying customer. `ending` is on its way
# down and gives its room back when its server is gone (billing._end).
_HOLDING = ("active", "past_due", "suspended", "ending")
_LIVING = ("active", "past_due", "suspended")


def _find(rule: int, key: str, words: str) -> dict[str, Any]:
    return {"rule": rule, "key": f"{rule}:{key}", "text": words}


def _day(stamp: Any) -> str:
    from app import billing
    return billing._day(float(stamp)) if stamp else "an unknown day"


def _money(minor: Any, currency: Any) -> str:
    from app import refunds
    try:
        return refunds.money(int(minor or 0), str(currency or ""))
    except Exception:                   # noqa: BLE001 -- an odd amount is still a finding
        return f"{minor} {currency}"


# --- the books ------------------------------------------------------------------------


async def _rule1(s) -> list[dict[str, Any]]:
    """Rooms nothing pays for, and customers' servers that no room holds and
    that are not kept."""
    out = []
    # Room is given in two ways only: by the owner, who is named on it, or
    # by a payment, which is then what holds it. A hold (an order not paid
    # yet) is neither, and comes back by itself.
    paying = select(Subscription.id).where(
        Subscription.allowance_id == Allowance.id,
        Subscription.status.in_(_HOLDING)).exists()
    for room in (await s.execute(select(Allowance).where(
            Allowance.revoked_at.is_(None), Allowance.hold_until.is_(None),
            Allowance.granted_by.is_(None), ~paying)
            .order_by(Allowance.id).limit(SHOWN))).scalars().all():
        out.append(_find(1, f"room:{room.id}",
                         f"room #{room.id} of customer #{room.user_id} ({room.memory_mb} MB"
                         + (", with a server in it" if room.server_id else "")
                         + ") is held, and nothing pays for it: no subscription of it is "
                           "running, and it is not one the owner gave by hand."))
    held = select(Allowance.id).where(Allowance.server_id == Server.uuid,
                                      Allowance.revoked_at.is_(None)).exists()
    for server in (await s.execute(select(Server).where(
            Server.kind == "customer", Server.shelved_at.is_(None), ~held)
            .order_by(Server.uuid).limit(SHOWN))).scalars().all():
        out.append(_find(1, f"server:{server.uuid}",
                         f"server \"{server.name}\" ({server.uuid}) of customer "
                         f"#{server.owner_id} is no room's: it is not a kept server, and "
                         "nothing paid for or granted holds it."))
    # (A kept server that could be started cannot be written at all: the
    # database refuses it, ck_servers_shelf.)
    return out


async def _rule2(s) -> list[dict[str, Any]]:
    """Paid and nothing for it: no subscription, no refund, or no room."""
    out = []
    for number, mode in (await s.execute(select(Order.number, Order.mode).where(
            Order.state == "paid",
            ~select(Subscription.id).where(Subscription.order_id == Order.id).exists())
            .order_by(Order.id).limit(SHOWN))).all():
        out.append(_find(2, f"order:{number}",
                         f"order {number} ({mode}) is paid and has no subscription: its "
                         "customer is not billed again, and may have nothing to show "
                         "for it."))
    for number, mode, state in (await s.execute(
            select(Order.number, Order.mode, Order.state).where(
                Order.state.in_(("setup_failed", "refunded")),
                ~select(Refund.id).where(Refund.order_id == Order.id).exists())
            .order_by(Order.id).limit(SHOWN))).all():
        out.append(_find(2, f"refund:{number}",
                         f"order {number} ({mode}) was paid and could not be set up, and "
                         "no refund of it is on record."))
    for sub_id, number, status in (await s.execute(
            select(Subscription.id, Order.number, Subscription.status)
            .outerjoin(Order, Order.id == Subscription.order_id)
            .outerjoin(Allowance, Allowance.id == Subscription.allowance_id)
            .where(Subscription.status.in_(_LIVING),
                   or_(Allowance.id.is_(None), Allowance.revoked_at.is_not(None)))
            .order_by(Subscription.id).limit(SHOWN))).all():
        out.append(_find(2, f"room:{sub_id}",
                         f"order {number or '#' + str(sub_id)} is {status.replace('_', ' ')} "
                         "and has no room: its customer pays for a server they cannot "
                         "have."))
    return out


async def _rule4(s, stamp: float) -> tuple[list[dict[str, Any]], int]:
    """Notices nobody is applying. (Each is stored once by its id, which the
    database's unique key holds; one given up on was said when it was.)"""
    out = []
    for row_id, kind, mode in (await s.execute(
            select(WebhookEvent.id, WebhookEvent.type, WebhookEvent.mode).where(
                WebhookEvent.provider == "stripe", WebhookEvent.state == "received",
                WebhookEvent.received_at < db.from_epoch(stamp - STALLED))
            .order_by(WebhookEvent.id).limit(SHOWN))).all():
        out.append(_find(4, f"stalled:{row_id}",
                         f"payment notice #{row_id} ({kind}, {mode}) came more than "
                         f"{STALLED // DAY} days ago and is still waiting: nothing is "
                         "applying notices. Is the program's background work running?"))
    failed = (await s.execute(select(func.count()).select_from(WebhookEvent).where(
        WebhookEvent.provider == "stripe", WebhookEvent.state == "failed"))).scalar_one()
    return out, int(failed or 0)


async def _rule5(s) -> list[dict[str, Any]]:
    """A row of one mode that names a thing of the other."""
    out = []
    for number, mode in (await s.execute(select(Order.number, Order.mode).where(or_(
            and_(Order.mode == "test", Order.checkout_session_id.like("cs\\_live\\_%",
                                                                      escape="\\")),
            and_(Order.mode == "live", Order.checkout_session_id.like("cs\\_test\\_%",
                                                                      escape="\\"))))
            .order_by(Order.id).limit(SHOWN))).all():
        out.append(_find(5, f"page:{number}",
                         f"order {number} is a {mode} order with a payment page of the "
                         "other mode."))
    for number, ours, theirs in (await s.execute(
            select(Order.number, Subscription.mode, Order.mode).select_from(Subscription)
            .join(Order, Order.id == Subscription.order_id)
            .where(Subscription.mode != Order.mode)
            .order_by(Subscription.id).limit(SHOWN))).all():
        out.append(_find(5, f"sub:{number}",
                         f"order {number} is {theirs} and its subscription is {ours}."))
    for refund_id, number, ours, theirs in (await s.execute(
            select(Refund.id, Order.number, Refund.mode, Order.mode)
            .join(Order, Order.id == Refund.order_id)
            .where(Refund.mode != Order.mode)
            .order_by(Refund.id).limit(SHOWN))).all():
        out.append(_find(5, f"refund:{refund_id}",
                         f"a refund of order {number} is {ours} and the order is {theirs}."))
    for copy_id, number, ours, theirs in (await s.execute(
            select(InvoiceCopy.id, InvoiceCopy.number, InvoiceCopy.mode, Subscription.mode)
            .join(Subscription, Subscription.id == InvoiceCopy.subscription_id)
            .where(InvoiceCopy.mode != Subscription.mode)
            .order_by(InvoiceCopy.id).limit(SHOWN))).all():
        out.append(_find(5, f"invoice:{copy_id}",
                         f"invoice {number or '#' + str(copy_id)} is {ours} and its "
                         f"subscription is {theirs}."))
    return out


# --- Stripe ----------------------------------------------------------------------------


async def _connected(mode: str) -> bool:
    return await (vault.has("stripe.secret.live") if mode == "live"
                  else vault.has("stripe.secret.test"))


async def _rule3(mode: str, since: float, until: float
                 ) -> tuple[list[dict[str, Any]], bool]:
    """What was paid at Stripe in [since, until] that is no subscription of
    ours, and whether there was more than one check reads (the oldest of
    them are then not looked at). Raises StripeError when Stripe cannot be
    read."""
    from app import billing
    async with db.session() as s:
        ours = {i for (i,) in (await s.execute(
            select(Subscription.stripe_subscription_id).where(
                Subscription.mode == mode,
                Subscription.stripe_subscription_id.is_not(None)))).all()}
    window = {"gte": int(since), "lte": int(until)}
    out: list[dict[str, Any]] = []
    known: set[str] = set()             # invoices seen to be ours
    told: set[str] = set()              # invoices already found not to be

    def strange(invoice: dict[str, Any]) -> None:
        ident = str(invoice.get("id") or "")
        told.add(ident)
        out.append(_find(3, f"{mode}:invoice:{ident}",
                         f"Stripe ({mode}) has a paid invoice "
                         f"{invoice.get('number') or ident} ({ident}) of "
                         f"{_money(invoice.get('amount_paid'), invoice.get('currency'))}, "
                         f"made {_day(invoice.get('created'))}, that is for no subscription "
                         "made here: nobody was given anything for it. Look at it in "
                         "Stripe's dashboard, and refund it there if it was a mistake."))

    read = {"invoices": 0, "charges": 0}
    async for invoice in stripeapi.each(mode, "/v1/invoices",
                                        {"status": "paid", "created": window}, most=MOST):
        read["invoices"] += 1
        if billing._sub_of(invoice) in ours:
            known.add(str(invoice.get("id") or ""))
        else:
            strange(invoice)
    async for charge in stripeapi.each(mode, "/v1/charges", {"created": window},
                                       most=MOST):
        read["charges"] += 1
        if charge.get("status") != "succeeded" or not charge.get("paid", True):
            continue
        intent = charge.get("payment_intent")
        intent = intent.get("id") if isinstance(intent, dict) else intent
        found = await stripeapi.get(mode, "/v1/invoice_payments", {
            "payment": {"type": "payment_intent", "payment_intent": str(intent)},
            "limit": 1}) if isinstance(intent, str) and intent else {}
        rows = found.get("data") if isinstance(found.get("data"), list) else []
        paid_for = billing._id_of(rows[0].get("invoice")) if rows and isinstance(
            rows[0], dict) else ""
        if not paid_for:
            ident = str(charge.get("id") or "")
            out.append(_find(3, f"{mode}:charge:{ident}",
                             f"Stripe ({mode}) took a payment ({ident}) of "
                             f"{_money(charge.get('amount'), charge.get('currency'))} on "
                             f"{_day(charge.get('created'))} outside any invoice: nothing "
                             "here asked for it, and nobody was given anything for it. "
                             "Look at it in Stripe's dashboard."))
            continue
        if paid_for in known or paid_for in told:
            continue
        invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(paid_for)}")
        if billing._sub_of(invoice) in ours:
            known.add(paid_for)
        else:
            strange(invoice)
    return out, max(read.values()) >= MOST


# --- a run ------------------------------------------------------------------------------


async def _claim(stamp: float, force: bool) -> dict[str, Any] | None:
    """Is it this process's turn? The row is the claim: whoever moves its
    time forward first checks; the others see that it was moved. Returns
    what the last check left, or None."""
    try:
        async with db.session() as s:
            if db.dialect() == "sqlite":
                await s.execute(text("UPDATE meta SET key = key WHERE key = ''"))
            row = await s.get(Meta, KEY, with_for_update=True)
            if row is None:
                s.add(Meta(key=KEY, value={"at": stamp}))
                return {}
            was = dict(row.value or {})
            if not force and float(was.get("at") or 0) > stamp - EVERY:
                return None
            row.value = {**was, "at": stamp}
            return was
    except IntegrityError:
        return None                 # another process made the row this very moment


async def run(now: float | None = None, *, force: bool = False) -> dict[str, Any] | None:
    """Check the five rules, if it is time (or `force`). Returns the result,
    or None when it was not this process's turn."""
    stamp = time.time() if now is None else now
    was = await _claim(stamp, force)
    if was is None:
        return None
    found: list[dict[str, Any]] = []
    async with db.session() as s:
        found += await _rule1(s)
        found += await _rule2(s)
        stalled, failed = await _rule4(s, stamp)
        found += stalled
        found += await _rule5(s)
    through = dict(was.get("through") or {})
    stripe: dict[str, str] = {}
    for mode in MODES:
        # What was paid at Stripe is read once (the window moves on), so what
        # was found there is kept on the list for a while all the same.
        prior = [f for f in was.get("findings") or []
                 if f.get("rule") == 3 and str(f.get("key", "")).startswith(f"3:{mode}:")
                 and stamp - float(f.get("since") or stamp) < KEEP_STRIPE]
        if not await _connected(mode):
            stripe[mode] = "not connected"
            continue
        until = stamp - SETTLE
        since = max(float(through.get(mode) or 0), stamp - LOOK_BACK)
        try:
            more, partly = await _rule3(mode, since, until)
        except StripeError as e:
            stripe[mode] = f"could not be read ({e.kind})"
            log.warning("the billing check could not read Stripe (%s): %s", mode, e.kind)
            found += prior
            continue
        keys = {f["key"] for f in more}
        found += more + [f for f in prior if f["key"] not in keys]
        through[mode] = until
        stripe[mode] = f"read in part (more than {MOST} payments)" if partly else "read"
    before = {f["key"]: f.get("since") for f in was.get("findings") or []}
    for f in found:
        f["since"] = before.get(f["key"]) or stamp
    new = [f for f in found if f["key"] not in before]
    counts = {str(rule): sum(1 for f in found if f["rule"] == rule) for rule in RULES}
    result = {"at": stamp, "done": time.time() if now is None else stamp, "ok": not found,
              "counts": counts, "findings": found, "through": through, "stripe": stripe,
              "failed_notices": failed}
    async with db.session() as s:
        row = await s.get(Meta, KEY, with_for_update=True)
        if row is not None:
            row.value = result
    for f in new[:SAID]:
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         door=surfaces.CONSOLE,
                         detail=f"Rule {f['rule']} ({RULES[f['rule']].lower()}): {f['text']}")
    if len(new) > SAID:
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         door=surfaces.CONSOLE,
                         detail=f"...and {len(new) - SAID} more thing(s) that do not add up "
                                "in billing, found today: all are listed at Payments.")
    await auth.audit(actor="blessforge", action="billing.check", ok=not found,
                     door=surfaces.CONSOLE, detail=_summary(result, len(new)))
    return result


def _summary(result: dict[str, Any], new: int) -> str:
    unread = [f"Stripe ({m}) {said}, and is looked at again tomorrow."
              if said.startswith("could not") else
              f"Stripe ({m}) was {said}: the oldest of them were not looked at."
              for m, said in result["stripe"].items()
              if said.startswith(("could not", "read in part"))]
    if not result["findings"]:
        head = "The daily check of the billing rules: all five hold."
    else:
        per = ", ".join(f"rule {r}: {n}" for r, n in result["counts"].items() if n)
        head = (f"The daily check of the billing rules found {len(result['findings'])} "
                f"thing(s) that do not add up ({per}); {new} new today. Each is in this "
                "log as a billing alert from the day it was first found.")
    return " ".join([head] + unread)


async def sweep(now: float | None = None) -> None:
    """From billing's round: the check, once a day. Never raises."""
    try:
        await run(now)
    except Exception as e:              # noqa: BLE001 -- tried again next day
        log.error("the billing check failed: %s", type(e).__name__)


async def last() -> dict[str, Any]:
    """The last check's result, for the owner's screen."""
    async with db.session() as s:
        row = await s.get(Meta, KEY)
        got = dict(row.value or {}) if row is not None else {}
    return {"at": got.get("done"), "ok": got.get("ok"),
            "counts": got.get("counts") or {}, "findings": got.get("findings") or [],
            "stripe": got.get("stripe") or {}, "failed_notices": got.get("failed_notices"),
            "rules": {str(k): v for k, v in RULES.items()}, "every": EVERY}
