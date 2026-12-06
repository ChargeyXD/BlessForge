"""Plan changes: a bigger plan now, a smaller one from the renewal.

A customer who has a server on one plan may move it to another plan sold
at the same currency and term. The owner may move one subscription to
another price of its own plan. This module is the whole of that, from the
console's "Change plan" to the server's new size.

The rules it keeps
------------------
**Bigger now, and paid for first.** An upgrade asks Stripe to change the
price at once and charge the difference for the time that is left, with
the change made only if that charge goes through (Stripe's "pending
updates"). Before Stripe is asked, the extra memory is HELD on the
server's own machine, so what is being paid for cannot be sold to anybody
else meanwhile. It becomes the server's when Stripe says the charge went
through. A charge that does not go through leaves an invoice the customer
can pay on Stripe's page for half an hour; then it is voided, and only
when Stripe has said it is void does the held memory go back. The server
uses its new memory from its next start: the container is made again,
with the new size, every time it starts.

**What was shown is what is charged.** The quote asks Stripe what the
change comes to if made at one moment (`proration_date`), and the change
is asked for at that same moment, so the amount cannot drift between the
two. A quote is good for ten minutes, and is checked again in full when
the customer says yes: the plan and price still on offer, nothing else
changing, room on the machine, the figure the page showed.

**Smaller from the renewal, its files checked twice.** A downgrade is set
at Stripe at once with nothing charged and nothing credited, so the next
renewal is billed at the smaller price. The server's files must fit the
smaller plan's disk when it is asked for, and again a few days before the
renewal: if they no longer do, it is called off at Stripe and its
customer is told. At the renewal the room becomes smaller. A server that
is running then is restarted once (it saves, its new size is sent to its
machine, it starts again), and until that has happened it is counted in
its pool at its OLD size, so the memory it gives back is never sold
while it still holds it.

**A discount that runs on is worked out again.** If the coupon of the
order still takes something off each renewal, it is replaced, in the
same request to Stripe, by the same coupon worked out on the new price,
for the payments it has left, and never under the floor.

**One change at a time.** A subscription has at most one change that is
being paid for or waiting for its renewal (decided under the
subscription's lock). It must be active, paid up, and not set to end.

**Stripe is asked, not believed.** What became of a change is decided by
reading the subscription, and an upgrade's invoice, from Stripe:
`follow` runs at every look at the subscription (app/billing.py
`settle`), whatever made it look: a notice, the page, the sweep.

No number in this file is the business's: plans, prices and the floor are
typed in at the config address.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import secrets as _random
import time
from typing import Any

from sqlalchemy import delete, or_, select

from app import (accounts, allowances, auth, billing, catalogue, db, mail, orders, paynotices,
                 pools, stripeapi, stripelink, surfaces, throttle)
from app.billing import BillingError
from app.db.models import (Allowance, Node, Order, Plan, PlanChange, PlanPrice, Server,
                           Subscription, now as _utcnow)
from app.stripeapi import StripeError

log = logging.getLogger("blessforge.planchange")

DAY = 86400
QUOTE_SECONDS = 10 * 60         # a quote is good for this long
PAY_SECONDS = 30 * 60           # an upgrade's charge may be finished on Stripe's page this long
HOLD_SLACK = 5 * 60             # ...and its memory is held a little longer than that
CHECK_BEFORE = 3 * DAY          # a downgrade's files are looked at again this long before
ROLLED_SLACK = 60               # a renewal Stripe has made is "at" its date within this
QUOTES_KEPT = DAY               # quotes nobody said yes to are forgotten after this
STOP_PATIENCE = 120             # a server restarted to shrink it is killed if it will not stop
STUCK_AFTER = 3600              # an alert of its own for one that cannot be moved
OPEN = ("paying", "waiting")    # what a subscription can have only one of
IN_FORCE = ("applying", "done")
STATES = ("quoted", "paying", "waiting", "applying", "done", "failed", "withdrawn")

# "Change plan" presses that ask Stripe what a change comes to.
QUOTE_ACCOUNT = throttle.Limit("billing.quote", free=30, window=3600)

_restarting: dict[str, float] = {}      # server id -> when it was asked to stop, to shrink it

clock = time.time


def _number() -> str:
    letters = catalogue._CODE_LETTERS
    return "C-" + "".join(_random.choice(letters) for _ in range(10))


def _once(mode: str, number: str, step: str) -> str:
    return f"bf:{mode}:change:{number}:{step}"


def _money(minor: int, currency: str) -> str:
    """An amount as a mail says it: the currency's code, then the figure."""
    places = catalogue.CURRENCIES.get(currency, (2, 0))[0]
    return f"{currency.upper()} {int(minor) / 10 ** places:.{places}f}"


def _per(term: str) -> str:
    return {"month": "a month", "quarter": "a quarter", "year": "a year"}.get(term, term)


# --- what a subscription pays for now ------------------------------------------------------


async def in_force(s, sub: Subscription) -> PlanChange | None:
    """The change that decides what this subscription is on now: the last
    one that took effect. None: still what its order bought."""
    return (await s.execute(select(PlanChange).where(
        PlanChange.subscription_id == sub.id, PlanChange.state.in_(IN_FORCE))
        .order_by(PlanChange.id.desc()).limit(1))).scalars().first()


async def _open(s, sub_id: int) -> PlanChange | None:
    return (await s.execute(select(PlanChange).where(
        PlanChange.subscription_id == int(sub_id), PlanChange.state.in_(OPEN))
        .order_by(PlanChange.id.desc()).limit(1))).scalars().first()


async def _terms(s, sub: Subscription, order: Order | None) -> dict[str, Any]:
    """The plan (as it was sold), the price and its Stripe name this
    subscription is on now."""
    now = await in_force(s, sub)
    if now is not None:
        return {"plan": dict(now.plan), "price_id": now.to_price_id,
                "list_minor": int(now.list_minor), "currency": now.currency,
                "term": now.term, "stripe_price": now.stripe_price}
    snap = dict(order.plan) if order is not None and isinstance(order.plan, dict) else {}
    return {"plan": snap, "price_id": sub.price_id,
            "list_minor": int(order.list_minor) if order is not None else 0,
            "currency": order.currency if order is not None else "",
            "term": order.term if order is not None else "", "stripe_price": None}


async def _stripe_price_now(s, sub: Subscription, order: Order, terms: dict[str, Any]) -> str:
    if terms["stripe_price"]:
        return terms["stripe_price"]
    known = await stripelink.ref(sub.mode, "price",
                                 f"{terms['price_id']}:{'in' if order.tax_inclusive else 'ex'}")
    return known["stripe_id"] if known is not None else ""


def _item(theirs: dict[str, Any]) -> dict[str, Any]:
    items = (theirs.get("items") or {}).get("data") if isinstance(
        theirs.get("items"), dict) else None
    return items[0] if isinstance(items, list) and len(items) == 1 \
        and isinstance(items[0], dict) else {}


def _price_of(item: dict[str, Any]) -> str:
    return billing._id_of(item.get("price"))


def _whole(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value > 0 else None


# --- a discount that runs on ---------------------------------------------------------------


def _renewals_before(period_end: float, end: float, months: int) -> int:
    """How many renewals from `period_end` on fall before `end`."""
    count = 0
    while count < 400 and orders._months_on(period_end, count * months) < end:
        count += 1
    return count


async def _discount(mode: str, theirs: dict[str, Any], order: Order, *, list_minor: int,
                    currency: str, term: str, floor_pct: int) -> dict[str, Any]:
    """What a change tells Stripe about the order's coupon on the new price.

    {"say": "keep"}: nothing (no coupon of ours runs on past the current
    term; one somebody added at Stripe stays as it is); {"say": "none"}:
    take it off (it would take nothing off the new price); {"say": "new",
    "off", "length"}: a coupon of this amount, for this long, in its place.
    `off` is what it takes off each renewal while it runs."""
    coupon = order.coupon if isinstance(order.coupon, dict) else None
    if coupon is None or int(coupon.get("payments", 1)) == 1:
        return {"say": "keep", "off": 0}
    ours = None
    for found in theirs.get("discounts") or []:
        if not isinstance(found, dict):
            continue
        source = found.get("source") if isinstance(found.get("source"), dict) else {}
        coupon_id = billing._id_of(source.get("coupon") or found.get("coupon"))
        if not coupon_id:
            continue
        made = await stripeapi.get(mode, f"/v1/coupons/{stripeapi.ident(coupon_id)}")
        if (made.get("metadata") or {}).get("blessforge_order") == order.number:
            ours = found
            break
    if ours is None:
        return {"say": "keep", "off": 0}
    months = catalogue.TERMS[term]
    end = _whole(ours.get("end"))
    left = None
    if end is not None:
        left = _renewals_before(billing._until(theirs) or clock(), end, months)
        if left == 0:
            return {"say": "keep", "off": 0}       # it is over before the next renewal
    worked = catalogue.after_discount(list_minor, kind=str(coupon.get("kind")),
                                      value=int(coupon.get("value") or 0), floor_pct=floor_pct)
    pay = int(worked["pay_minor"])
    least = catalogue.CURRENCIES[currency][1]
    if 0 < pay < least:
        pay = min(list_minor, least)
    off = list_minor - pay
    if off <= 0:
        return {"say": "none", "off": 0}
    length: dict[str, Any] = {"duration": "forever"} if left is None else {
        "duration": "repeating", "duration_in_months": left * months}
    return {"say": "new", "off": off, "length": length,
            "name": str(coupon.get("code") or "Discount")[:40]}


async def _coupon(mode: str, number: str, order: Order, worked: dict[str, Any],
                  currency: str) -> str | None:
    """The coupon a change puts in place, made at Stripe (once). None: the
    change says nothing about discounts; "": it takes them off."""
    if worked["say"] == "keep":
        return None
    if worked["say"] == "none":
        return ""
    made = await stripeapi.post(
        mode, "/v1/coupons",
        {"amount_off": worked["off"], "currency": currency, **worked["length"],
         "max_redemptions": 1, "name": worked["name"],
         "metadata": {"blessforge_order": order.number, "blessforge_change": number}},
        once=_once(mode, number, "coupon"))
    return str(made["id"])


def _discounts_param(coupon: str | None) -> dict[str, Any]:
    if coupon is None:
        return {}
    return {"discounts": ""} if coupon == "" else {"discounts": [{"coupon": coupon}]}


# --- what the customer is shown -------------------------------------------------------------


def _sizes(snap: dict[str, Any]) -> dict[str, Any]:
    """A plan as the console shows it. (Its disk is `storage_gb` here: no
    name the console reads may look like the start of a Stripe key.)"""
    return {"code": snap.get("code"), "name": snap.get("name"), "ram_mb": snap.get("ram_mb"),
            "cpu_pct": snap.get("cpu_pct"), "storage_gb": snap.get("disk_gb"),
            "backup_slots": snap.get("backup_slots")}


def view(change: PlanChange) -> dict[str, Any]:
    return {"number": change.number, "kind": change.kind, "state": change.state,
            "plan": _sizes(change.plan or {}), "was": _sizes(change.was or {}),
            "price": {"minor": int(change.list_minor), "currency": change.currency,
                      "term": change.term,
                      "decimals": catalogue.CURRENCIES.get(change.currency, (2, 0))[0]},
            # What each renewal costs from then on, while a coupon runs.
            "then_minor": int(change.list_minor) - int(change.discount_minor or 0),
            "due_minor": None if change.due_minor is None else int(change.due_minor),
            "extra_mb": int(change.extra_mb or 0),
            "applies_at": db.epoch(change.applies_at),
            "pay_until": db.epoch(change.pay_until) if change.state == "paying" else None,
            "why": change.why or "", "by": "you" if change.by == "customer" else "us",
            "created": db.epoch(change.created_at), "done": db.epoch(change.done_at)}


async def _mine(s, user: dict, number: Any):
    """One of this customer's subscriptions (billing's row), locked."""
    row = await billing._mine_one(s, user["id"], number)
    sub = await billing._lock(s, Subscription, row.sub.id)
    return row, sub


def _why_not(sub: Subscription, row) -> str | None:
    """Why this subscription's plan cannot be changed now, in the
    customer's words; None if it can."""
    if not sub.stripe_subscription_id or sub.status != "active" \
            or sub.unpaid_since is not None:
        return ("Only a subscription that is paid up can change its plan. If a payment "
                "is missing, pay it first.")
    if sub.cancel_at_period_end:
        return "This is set to end. Resume it first if you want to change its plan."
    if row.room is None or row.room.revoked_at is not None:
        return "This subscription has no room to change."
    return None


async def _offered(s, currency: str, term: str) -> list[tuple[Plan, PlanPrice]]:
    rows = (await s.execute(
        select(Plan, PlanPrice).join(PlanPrice, PlanPrice.plan_id == Plan.id).where(
            Plan.active.is_(True), PlanPrice.active.is_(True), PlanPrice.retired_at.is_(None),
            PlanPrice.currency == currency, PlanPrice.term == term)
        .order_by(Plan.position, Plan.ram_mb, Plan.id, PlanPrice.id.desc()))).all()
    seen: dict[int, tuple[Plan, PlanPrice]] = {}
    for plan, price in rows:
        seen.setdefault(plan.id, (plan, price))     # the newest price of each plan
    return list(seen.values())


def _kind(now: dict[str, Any], plan: Plan, amount: int, list_minor: int) -> str:
    ram = int(now.get("ram_mb") or 0)
    if int(plan.ram_mb) != ram:
        return "up" if int(plan.ram_mb) > ram else "down"
    return "up" if int(amount) > int(list_minor) else "down"


async def options(user: dict, number: Any) -> dict[str, Any]:
    """The plans this subscription can move to, as the "Change plan" panel
    lists them. Keeps and changes nothing."""
    async with db.session() as s:
        row = await billing._mine_one(s, user["id"], number)
        sub = row.sub
        terms = await _terms(s, sub, row.order)
        why = _why_not(sub, row) or (
            "A change is already waiting for this subscription." if await _open(s, sub.id)
            else None)
        plans = []
        node = await s.get(Node, row.room.node_id) if row.room is not None \
            and row.room.node_id else None
        free = await allowances.free_mb(s, node) if node is not None else None
        for plan, price in await _offered(s, terms["currency"], terms["term"]):
            if plan.code == terms["plan"].get("code") and price.id == terms["price_id"]:
                continue
            if plan.code == terms["plan"].get("code"):
                continue        # the same plan at another price is the owner's to move
            kind = _kind(terms["plan"], plan, price.amount_minor, terms["list_minor"])
            extra = max(0, int(plan.ram_mb) - int(terms["plan"].get("ram_mb") or 0))
            plans.append({**_sizes(catalogue.snapshot(plan)), "blurb": plan.blurb or "",
                          "kind": kind, "amount_minor": int(price.amount_minor),
                          "fits": kind == "down" or extra == 0
                          or (free is not None and free >= extra)})
    return {"order": row.order.number if row.order is not None else None,
            "current": {**_sizes(terms["plan"]), "amount_minor": terms["list_minor"]},
            "currency": terms["currency"], "term": terms["term"],
            "decimals": catalogue.CURRENCIES.get(terms["currency"], (2, 0))[0],
            "renews": db.epoch(sub.current_period_end), "why_not": why, "plans": plans}


# --- the files of a server that is to become smaller -----------------------------------------


async def _used(server_id: str | None) -> int | None:
    """Bytes in the server's folder, measured by its machine. 0 for no
    server; None if its machine could not say."""
    if not server_id:
        return 0
    from app import engine
    try:
        out = await asyncio.wait_for(engine.folder_usage(server_id), 30)
    except Exception:               # noqa: BLE001 -- "cannot be asked" is an answer
        return None
    if not isinstance(out, dict) or not isinstance(out.get("total_bytes"), int):
        return None
    return int(out["total_bytes"])


def _fits(used: int, disk_gb: Any) -> bool:
    return int(used) <= int(disk_gb or 0) * 1024 ** 3


def _too_big(used: int, disk_gb: Any) -> str:
    return (f"The server's files take {round(used / 1024 ** 3, 1):g} GB, and that plan has "
            f"{int(disk_gb or 0)} GB of disk. Make room first, then try again.")


# --- the quote ----------------------------------------------------------------------------


async def quote(user: dict, number: Any, body: Any, *, ip: str = "",
                now: float | None = None) -> dict[str, Any]:
    """What moving this subscription to the plan in `body` comes to: for a
    bigger plan, what is charged now (asked from Stripe) and from when the
    memory is there; for a smaller one, from which renewal and at what
    price. Writes the quote, which "yes" names."""
    stamp = clock() if now is None else now
    code = body.get("plan") if isinstance(body, dict) else None
    if not isinstance(code, str) or not code.strip():
        raise BillingError("Choose a plan.", 400, "plan")
    await billing._slow(QUOTE_ACCOUNT, user, stamp)
    async with db.session() as s:
        row, sub = await _mine(s, user, number)
        why = _why_not(sub, row)
        if why:
            raise BillingError(why, 409, "not_changeable")
        if await _open(s, sub.id) is not None:
            raise BillingError("A change is already waiting for this subscription.", 409,
                               "change_waiting")
        order = row.order
        terms = await _terms(s, sub, order)
        found = next(((p, pr) for p, pr in await _offered(s, terms["currency"], terms["term"])
                      if p.code == code.strip() and p.code != terms["plan"].get("code")), None)
        if found is None:
            raise BillingError("That plan is not one this can move to.", 409, "plan")
        plan, price = found
        kind = _kind(terms["plan"], plan, price.amount_minor, terms["list_minor"])
        extra = max(0, int(plan.ram_mb) - int(terms["plan"].get("ram_mb") or 0))
        if kind == "up" and extra:
            node = await s.get(Node, row.room.node_id) if row.room.node_id else None
            free = await allowances.free_mb(s, node) if node is not None else None
            if free is None or free < extra:
                raise BillingError(
                    "The machine this server is on has no room for that plan right now.",
                    409, "sold_out")
        server_id = row.room.server_id
        sub_id, mode, theirs_id = sub.id, sub.mode, sub.stripe_subscription_id
        smaller_disk = int(plan.disk_gb) < int(terms["plan"].get("disk_gb") or 0)
        snap, was = catalogue.snapshot(plan), dict(terms["plan"])
        plan_ref = {"id": plan.id, "name": plan.name, "code": plan.code}
        price_ref = {"id": price.id, "amount_minor": int(price.amount_minor),
                     "currency": price.currency, "term": price.term}
        inclusive = bool(order.tax_inclusive)
    used = None
    if smaller_disk or kind == "down":
        used = await _used(server_id)
        if used is None:
            raise BillingError("The server's files could not be measured just now, and a "
                               "smaller plan needs that. Try again in a little while.",
                               503, "machine_unavailable")
        if not _fits(used, snap["disk_gb"]):
            raise BillingError(_too_big(used, snap["disk_gb"]), 409, "files_too_big",
                               used_bytes=used)
    conf = await orders._conf()
    try:
        stripe_price = await orders.price_at_stripe(mode, plan=plan_ref, price=price_ref,
                                                    inclusive=inclusive)
        theirs = await stripeapi.get(mode, f"/v1/subscriptions/{stripeapi.ident(theirs_id)}",
                                     {"expand": ["discounts"]})
    except StripeError:
        raise billing._unavailable() from None
    item = _item(theirs)
    if theirs.get("status") != "active" or theirs.get("pending_update") \
            or billing._ends(theirs, billing._until(theirs)) is not None or not item:
        await billing._settle_quietly(sub_id)
        raise BillingError("This subscription is changing at Stripe right now. Look again "
                           "in a moment.", 409, "changed")
    number_ = _number()
    try:
        worked = await _discount(mode, theirs, order, list_minor=price_ref["amount_minor"],
                                 currency=price_ref["currency"], term=price_ref["term"],
                                 floor_pct=conf["floor_pct"])
        coupon = await _coupon(mode, number_, order, worked, price_ref["currency"])
        due = None
        if kind == "up":
            at = int(stamp)
            preview = await stripeapi.post(mode, "/v1/invoices/create_preview", {
                "customer": billing._id_of(theirs.get("customer")),
                "subscription": theirs_id,
                "subscription_details": {
                    "items": [{"id": item["id"], "price": stripe_price}],
                    "proration_behavior": "always_invoice", "proration_date": at},
                **_discounts_param(coupon)}, once=_once(mode, number_, "preview"))
            due = int(preview.get("amount_due") or 0)
    except StripeError:
        raise billing._unavailable() from None
    period_end = billing._until(theirs)
    async with db.session() as s:
        change = PlanChange(
            number=number_, subscription_id=sub_id, mode=mode, kind=kind, state="quoted",
            by="customer", from_price_id=terms["price_id"], to_plan_id=plan_ref["id"],
            to_price_id=price_ref["id"], plan=snap, was=was,
            currency=price_ref["currency"], term=price_ref["term"],
            list_minor=price_ref["amount_minor"], discount_minor=int(worked["off"]),
            due_minor=due, extra_mb=extra if kind == "up" else 0,
            stripe_price=stripe_price, stripe_coupon=coupon,
            prorate_at=db.from_epoch(int(stamp)) if kind == "up" else None,
            applies_at=db.from_epoch(period_end) if kind == "down" and period_end else None,
            ip=str(ip or "")[:64], created_at=db.from_epoch(stamp))
        s.add(change)
        await s.flush()
        out = view(change)
    if used is not None:
        out["files"] = {"used_bytes": used, "storage_gb": snap["disk_gb"]}
    out["good_until"] = stamp + QUOTE_SECONDS
    return out


# --- "yes" ------------------------------------------------------------------------------


async def _quoted(s, user: dict, number: Any, change_number: Any, stamp: float):
    row, sub = await _mine(s, user, number)
    wanted = str(change_number or "").strip().upper()[:24]
    change = (await s.execute(select(PlanChange).where(
        PlanChange.number == wanted, PlanChange.subscription_id == sub.id)
        .with_for_update())).scalars().first() if wanted else None
    if change is None or change.state != "quoted" or change.by != "customer":
        raise BillingError("That quote is not there any more. Choose the plan again.", 409,
                           "quote_gone")
    if stamp - (db.epoch(change.created_at) or 0) > QUOTE_SECONDS:
        raise BillingError("That quote is more than ten minutes old. Choose the plan again "
                           "to see what it comes to now.", 409, "quote_old")
    return row, sub, change


async def confirm(user: dict, number: Any, body: Any, *, ip: str = "",
                  now: float | None = None) -> dict[str, Any]:
    """The customer says yes to a quote (`body`: {"change", "expect"}).
    An upgrade is asked of Stripe with its charge; a downgrade is set at
    Stripe for the renewal. Returns {"change", "subscription", "url"}:
    `url` is Stripe's page for an upgrade's charge that did not go through
    by itself (the bank wants the customer, or the card was turned down)."""
    stamp = clock() if now is None else now
    body = body if isinstance(body, dict) else {}
    expect = body.get("expect") if isinstance(body.get("expect"), dict) else {}
    await billing._slow(billing.CHANGE_ACCOUNT, user, stamp)
    async with db.session() as s:
        row, sub, change = await _quoted(s, user, number, body.get("change"), stamp)
        figure = "due_minor" if change.kind == "up" else "then_minor"
        shown = view(change)[figure]
        if isinstance(expect.get(figure), bool) or expect.get(figure) != shown:
            raise BillingError("What this comes to has changed since it was shown. Look at "
                               "it again.", 409, "price_changed", change=view(change))
        server_id, kind = row.room.server_id if row.room is not None else None, change.kind
        disk = int((change.plan or {}).get("disk_gb") or 0)
        smaller_disk = disk < int((change.was or {}).get("disk_gb") or 0)
    if kind == "down" or smaller_disk:
        used = await _used(server_id)
        if used is None:
            raise BillingError("The server's files could not be measured just now. Try "
                               "again in a little while.", 503, "machine_unavailable")
        if not _fits(used, disk):
            raise BillingError(_too_big(used, disk), 409, "files_too_big", used_bytes=used)
    async with db.session() as s:
        row, sub, change = await _quoted(s, user, number, body.get("change"), stamp)
        why = _why_not(sub, row)
        if why:
            raise BillingError(why, 409, "not_changeable")
        if await _open(s, sub.id) is not None:
            raise BillingError("A change is already waiting for this subscription.", 409,
                               "change_waiting")
        terms = await _terms(s, sub, row.order)
        price = await s.get(PlanPrice, change.to_price_id) if change.to_price_id else None
        plan = await s.get(Plan, change.to_plan_id) if change.to_plan_id else None
        if price is None or plan is None or not price.active or price.retired_at is not None \
                or not plan.active or terms["price_id"] != change.from_price_id:
            raise BillingError("That plan is not on offer at that price any more. Choose "
                               "again.", 409, "plan")
        if change.kind == "up":
            change.state = "paying"
            change.pay_until = db.from_epoch(stamp + PAY_SECONDS)
            if change.extra_mb:
                node = await pools._lock(s, row.room.node_id) if row.room.node_id else None
                try:
                    if node is None:
                        raise pools.PoolError("no machine", 409)
                    hold = await allowances.hold_more(
                        s, user_id=int(row.room.user_id), node=node, size=int(change.extra_mb),
                        until=db.from_epoch(stamp + PAY_SECONDS + HOLD_SLACK),
                        note=f"upgrade {change.number}")
                except (pools.PoolError, allowances.AllowanceError):
                    raise BillingError("The machine this server is on has no room for that "
                                       "plan right now.", 409, "sold_out") from None
                change.hold_id = hold.id
        else:
            change.state = "waiting"
        change.ip = str(ip or "")[:64] or change.ip
        sub_id, mode, theirs_id = sub.id, sub.mode, sub.stripe_subscription_id
        change_id, change_number = change.id, change.number
        stripe_price, coupon = change.stripe_price, change.stripe_coupon
        at = int(db.epoch(change.prorate_at) or stamp)
        was_price = await _stripe_price_now(s, sub, row.order, terms)
    path = f"/v1/subscriptions/{stripeapi.ident(theirs_id)}"
    try:
        theirs = await stripeapi.get(mode, path)
    except StripeError:
        await _undo(change_id, "Stripe could not be asked")
        raise billing._unavailable() from None
    item = _item(theirs)
    if theirs.get("status") != "active" or theirs.get("pending_update") or not item \
            or billing._ends(theirs, billing._until(theirs)) is not None \
            or (was_price and _price_of(item) != was_price):
        await _undo(change_id, "the subscription changed at Stripe first")
        await billing._settle_quietly(sub_id)
        raise BillingError("This subscription changed at Stripe meanwhile. Look at it "
                           "again.", 409, "changed")
    asked: dict[str, Any] = {"items": [{"id": item["id"], "price": stripe_price}],
                             **_discounts_param(coupon)}
    if kind == "up":
        asked.update(proration_behavior="always_invoice",
                     payment_behavior="pending_if_incomplete", proration_date=at)
    else:
        asked.update(proration_behavior="none")
    try:
        made = await stripeapi.post(mode, path, asked, once=_once(mode, change_number, "ask"))
    except StripeError as e:
        # Refused, or the answer was lost. What the subscription is now says
        # which; if it cannot be read either, the next look at it does
        # (`follow`), and an upgrade's charge is called off when its time is up.
        made = await _safe_get(mode, path)
        if made is None:
            raise BillingError("That could not be confirmed just now. Look at Billing "
                               "again in a minute.", 503, "payments_unavailable") from None
        pending = made.get("pending_update") if isinstance(made.get("pending_update"),
                                                           dict) else {}
        moved = _price_of(_item(made)) == stripe_price or any(
            _price_of(i) == stripe_price for i in pending.get("subscription_items") or [])
        if not moved:
            await _undo(change_id, f"Stripe refused it ({e.kind or 'error'})")
            if e.kind == "card_error":
                raise BillingError("Your card was turned down. Nothing was changed.", 402,
                                   "card_declined") from None
            raise BillingError("That could not be done just now. Nothing was changed. "
                               "Please try again in a little while.", 503,
                               "payments_unavailable") from None
    if kind == "up":
        invoice_id = billing._id_of(made.get("latest_invoice"))
        async with db.session() as s:
            change = await billing._lock(s, PlanChange, change_id)
            if change.invoice_id is None and invoice_id:
                change.invoice_id = invoice_id[:64]
    await billing._settle_quietly(sub_id)
    if kind != "up":
        await _tell_set(change_id)
    async with db.session() as s:
        change = await s.get(PlanChange, change_id, populate_existing=True)
        out = view(change)
        state, invoice_id = change.state, change.invoice_id
        after = billing._view(await billing._mine_one(s, user["id"], number))
    url = None
    if state == "paying" and invoice_id:
        url = await _invoice_url(mode, invoice_id)
    await auth.audit(actor=user.get("username") or "?", action="billing.change",
                     detail=f"order {after['order']}: {_said(out)} (asked by its customer)",
                     ip=ip, door=surfaces.CONSOLE)
    return {"change": out, "subscription": after, "url": url}


def _said(out: dict[str, Any]) -> str:
    name, was = out["plan"].get("name"), out["was"].get("name")
    if out["kind"] == "up":
        return {"done": f"moved up from {was} to {name}",
                "paying": f"moving up from {was} to {name}, its charge waiting",
                }.get(out["state"], f"move up from {was} to {name}: {out['state']}")
    if out["state"] == "waiting":
        return f"moves from {was} to {name} on {billing._day(out['applies_at'])}"
    return f"move from {was} to {name}: {out['state']}"


async def _tell_set(change_id: int) -> None:
    """Its customer is mailed what a downgrade that is now waiting means."""
    texts = await accounts._texts("plan_change_set")
    async with db.session() as s:
        change = await s.get(PlanChange, int(change_id))
        if change is None or change.state != "waiting":
            return
        sub = await s.get(Subscription, change.subscription_id)
        about = await billing._about(s, sub)
        await billing._send(s, texts, about, "plan_change_set", to=change.plan["name"],
                            when=billing._day(db.epoch(change.applies_at)),
                            price=_renews(change))
    mail.kick()


def _renews(change: PlanChange) -> str:
    return _money(int(change.list_minor) - int(change.discount_minor or 0),
                  change.currency) + " " + _per(change.term)


async def _undo(change_id: int, why: str) -> None:
    """A change Stripe never made: its held memory goes back."""
    async with db.session() as s:
        change = await billing._lock(s, PlanChange, change_id)
        if change is None or change.state not in OPEN:
            return
        change.state = "failed" if change.kind == "up" else "withdrawn"
        change.why, change.done_at = why[:300], _utcnow()
        hold = await allowances.held(s, change.hold_id)
        if hold is not None:
            allowances.release(hold)


async def _invoice_url(mode: str, invoice_id: str) -> str | None:
    try:
        invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
    except StripeError:
        return None
    url = str(invoice.get("hosted_invoice_url") or "")
    return url if invoice.get("status") == "open" and url.startswith("https://") else None


async def pay_link(user: dict, number: Any, *, now: float | None = None) -> dict[str, Any]:
    """Back to Stripe's page for an upgrade's charge that has not gone
    through. `url` None: there is nothing to pay (any more)."""
    stamp = clock() if now is None else now
    async with db.session() as s:
        row = await billing._mine_one(s, user["id"], number)
        change = await _open(s, row.sub.id)
        if change is None or change.state != "paying" or not change.invoice_id:
            return {"change": view(change) if change else None, "url": None}
        mode, invoice_id, sub_id = change.mode, change.invoice_id, row.sub.id
    await billing._slow(billing.PAY_ACCOUNT, user, stamp)
    url = await _invoice_url(mode, invoice_id)
    if url is None:
        await billing._settle_quietly(sub_id)
    async with db.session() as s:
        row = await billing._mine_one(s, user["id"], number)
        change = (await s.execute(select(PlanChange).where(
            PlanChange.invoice_id == invoice_id))).scalars().first()
        return {"change": view(change) if change else None, "url": url}


# --- taking one back ----------------------------------------------------------------------


async def withdraw(user: dict, number: Any, *, ip: str = "",
                   now: float | None = None) -> dict[str, Any]:
    """"Keep my plan": a downgrade waiting for the renewal is called off;
    "Never mind": an upgrade whose charge has not gone through is too.
    Returns the subscription as it is afterwards."""
    stamp = clock() if now is None else now
    async with db.session() as s:
        row = await billing._mine_one(s, user["id"], number)
        change = await _open(s, row.sub.id)
        if change is None or change.kind == "price":
            raise BillingError("Nothing is waiting to be called off.", 409, "nothing_waiting")
        change_id = change.id
    await billing._slow(billing.CHANGE_ACCOUNT, user, stamp)
    try:
        done = await _call_off(change_id, "called off by its customer", by="customer",
                               stamp=stamp)
    except StripeError:
        raise billing._unavailable() from None
    async with db.session() as s:
        after = billing._view(await billing._mine_one(s, user["id"], number))
    await auth.audit(actor=user.get("username") or "?", action="billing.change",
                     detail=f"order {after['order']}: plan change {done}", ip=ip,
                     door=surfaces.CONSOLE)
    return after


async def _call_off(change_id: int, why: str, *, by: str, stamp: float,
                    tell: str | None = None) -> str:
    """Call off a change that is open: an upgrade's charge is voided (and
    if it was paid meanwhile, the upgrade stands); a downgrade or a move
    is undone at Stripe. `tell`: what its customer is mailed as the reason
    (nothing is mailed without it). Returns what became of it. Raises
    StripeError if Stripe could not be asked: then nothing changed here."""
    async with db.session() as s:
        change = await s.get(PlanChange, int(change_id))
        if change is None or change.state not in OPEN:
            return change.state if change is not None else "gone"
        sub = await s.get(Subscription, change.subscription_id)
        order = await s.get(Order, sub.order_id) if sub.order_id is not None else None
        terms = await _terms(s, sub, order)
        was_price = await _stripe_price_now(s, sub, order, terms) if order else ""
        mode, theirs_id, sub_id = change.mode, sub.stripe_subscription_id, sub.id
        kind, invoice_id, number = change.kind, change.invoice_id, change.number
        had_coupon = change.stripe_coupon is not None
    if kind == "up":
        if invoice_id:
            state = await billing._void(mode, invoice_id)
            if state == "paid":
                await billing.settle(sub_id)
                return "paid meanwhile, so it stands"
        else:
            theirs = await stripeapi.get(
                mode, f"/v1/subscriptions/{stripeapi.ident(theirs_id)}")
            if theirs.get("pending_update"):
                raise StripeError("a change of unknown invoice is waiting", kind="api")
        await _undo(change_id, why)
        return "called off"
    path = f"/v1/subscriptions/{stripeapi.ident(theirs_id)}"
    theirs = await stripeapi.get(mode, path, {"expand": ["discounts"]})
    if theirs.get("status") in ("active", "past_due", "trialing") and was_price:
        coupon = None
        if had_coupon:
            conf = await orders._conf()
            worked = await _discount(mode, theirs, order, list_minor=terms["list_minor"],
                                     currency=terms["currency"], term=terms["term"],
                                     floor_pct=conf["floor_pct"])
            coupon = await _coupon(mode, number + "-B", order, worked, terms["currency"])
        item = _item(theirs)
        if _price_of(item) != was_price or coupon is not None:
            await stripeapi.post(mode, path, {
                "items": [{"id": item["id"], "price": was_price}],
                "proration_behavior": "none", **_discounts_param(coupon)},
                once=_once(mode, number, "back"))
    texts = await accounts._texts("plan_change_off") if tell else None
    async with db.session() as s:
        change = await billing._lock(s, PlanChange, change_id)
        if change is None or change.state not in OPEN:
            return change.state if change is not None else "gone"
        change.state, change.why, change.done_at = "withdrawn", why[:300], _utcnow()
        if tell:
            sub = await s.get(Subscription, change.subscription_id)
            about = await billing._about(s, sub)
            await billing._send(s, texts, about, "plan_change_off", to=change.plan["name"],
                                why=tell, when=billing._day(db.epoch(change.applies_at)),
                                price=_money(terms["list_minor"], terms["currency"]) + " "
                                + _per(terms["term"]))
    if tell:
        mail.kick()
    return "called off"


# --- what Stripe says became of it ---------------------------------------------------------


async def follow(sub_id: int, theirs: dict[str, Any] | None, stamp: float) -> None:
    """Make this subscription's open change match Stripe: called at the end
    of every look at the subscription (app/billing.py `settle`), with what
    Stripe said, or None when Stripe was not asked (it has ended here).
    Raises StripeError if Stripe could not be asked."""
    async with db.session() as s:
        sub = await s.get(Subscription, int(sub_id))
        if sub is None:
            return
        changes = (await s.execute(select(PlanChange).where(
            PlanChange.subscription_id == sub.id, PlanChange.state.in_(OPEN))
            .order_by(PlanChange.id))).scalars().all()
        status = sub.status
        work = [(c.id, c.kind, c.state, c.stripe_price, c.invoice_id,
                 db.epoch(c.applies_at), c.mode) for c in changes]
    said = str((theirs or {}).get("status") or "")
    for change_id, kind, state, stripe_price, invoice_id, applies_at, mode in work:
        if status not in billing.LIVING or said in ("canceled", "incomplete_expired"):
            # Its charge must not be payable for a subscription that is over.
            # Paid first (the money got there before the end): it is owed back.
            if state == "paying" and invoice_id \
                    and await billing._void(mode, invoice_id) == "paid":
                await auth.audit(actor="stripe", action="billing.alert", ok=False,
                                 detail=f"subscription #{sub_id}: an upgrade was paid for "
                                        "as the subscription ended: refund that payment in "
                                        "Stripe.", door=surfaces.CONSOLE)
            await _undo(change_id, "the subscription ended")
            continue
        if theirs is None:
            continue
        item = _item(theirs)
        if state == "paying":
            await _follow_up(change_id, theirs, item, stripe_price, invoice_id, mode)
        elif state == "waiting":
            start = _whole(item.get("current_period_start"))
            if _price_of(item) != stripe_price:
                await _undo(change_id, "its price was changed at Stripe")
                await auth.audit(actor="stripe", action="billing.alert", ok=False,
                                 detail=f"subscription #{sub_id}: the price waiting for its "
                                        "renewal was changed at Stripe, so that change is "
                                        "called off. Look at the subscription in Stripe.",
                                 door=surfaces.CONSOLE)
            elif start is not None and applies_at is not None \
                    and start >= applies_at - ROLLED_SLACK:
                await _take_effect(change_id, stamp)


async def _follow_up(change_id: int, theirs: dict[str, Any], item: dict[str, Any],
                     stripe_price: str, invoice_id: str | None, mode: str) -> None:
    pending = theirs.get("pending_update") if isinstance(theirs.get("pending_update"),
                                                         dict) else None
    if _price_of(item) == stripe_price and pending is None:
        await _take_effect(change_id, clock())
        return
    if not invoice_id:
        if pending is not None and any(
                _price_of(i) == stripe_price for i in pending.get("subscription_items") or []):
            found = billing._id_of(theirs.get("latest_invoice"))
            async with db.session() as s:
                change = await billing._lock(s, PlanChange, change_id)
                if change.invoice_id is None and found:
                    change.invoice_id = found[:64]
        return                  # the sweep gives up on it when its time is up
    if pending is not None:
        return                  # still waiting for its charge
    invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
    if invoice.get("status") == "void":
        await _undo(change_id, "its charge did not go through")
    elif invoice.get("status") == "paid":
        # Paid, and yet Stripe's price is not the one asked for: it was
        # changed at Stripe since. What Stripe bills is what decides.
        await _undo(change_id, "paid, but its price was changed at Stripe since")
        await auth.audit(actor="stripe", action="billing.alert", ok=False,
                         detail=f"plan change #{change_id}: its charge was paid but the "
                                "subscription's price at Stripe is not the one asked for. "
                                "Look at the subscription in Stripe; the charge may be owed "
                                "back.", door=surfaces.CONSOLE)


async def _take_effect(change_id: int, stamp: float) -> None:
    """Stripe has made the change: the room, the server's limits and the
    subscription follow. A server that is to become smaller and has one
    is `applying` until it has been moved (`_shrink`)."""
    texts = await accounts._texts("plan_changed")
    server_id, said = None, None
    async with db.session() as s:
        change = await billing._lock(s, PlanChange, change_id)
        if change is None or change.state not in OPEN:
            return
        sub = await billing._lock(s, Subscription, change.subscription_id)
        about = await billing._about(s, sub, lock=True)
        room, server = about.room, about.server
        if server is not None:
            server = await s.get(Server, server.uuid, with_for_update=True,
                                 populate_existing=True)
        snap = dict(change.plan)
        sub.plan_id = change.to_plan_id or sub.plan_id
        sub.price_id = change.to_price_id or sub.price_id
        change.done_at = _utcnow()
        hold = await allowances.held(s, change.hold_id)
        if change.kind == "up" and hold is None and change.extra_mb:
            said = "its held memory was gone when the charge went through: the machine " \
                   "may now hold more than it has"
        if hold is not None:
            allowances.release(hold)
        if room is not None and change.kind != "price":
            room.memory_mb = int(snap["ram_mb"])
            room.plan_id = change.to_plan_id
            room.plan_limits = snap
        if change.kind == "up" or server is None or room is None or change.kind == "price":
            if server is not None and room is not None and change.kind == "up":
                server.limits = {**(server.limits or {}), "memory_mb": int(room.memory_mb),
                                 **allowances.server_limits(room)}
                server_id = server.uuid
            change.state = "done"
        else:
            change.state = "applying"
        if change.kind == "up":
            about.plan = snap["name"]
            await billing._send(s, texts, about, "plan_changed",
                                was=change.was.get("name", ""), price=_renews(change))
        number, kind, state = about.number, change.kind, change.state
        name, was = snap.get("name"), change.was.get("name")
    if kind == "up":
        mail.kick()
    await billing.tell_machine(server_id)
    await auth.audit(actor="stripe", action="billing.change", server_id=server_id or "",
                     detail=f"order {number}: now on {name} (was {was})"
                            + ("; its server is moved to its new size next" if
                               state == "applying" else ""), door=surfaces.CONSOLE)
    if said:
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         detail=f"order {number}: {said}.", door=surfaces.CONSOLE)


# --- a server moved to its smaller size ---------------------------------------------------


async def _shrink(change_id: int, stamp: float) -> bool:
    """Move the server of a change that took effect to its new size: if it
    is running it is stopped first (and killed if it will not stop), then
    its record is made smaller and sent to its machine, then it is started
    again if it was running. Returns True when done. Never raises."""
    from app import engine
    async with db.session() as s:
        change = await s.get(PlanChange, int(change_id))
        if change is None or change.state != "applying":
            return True
        sub = await s.get(Subscription, change.subscription_id)
        about = await billing._about(s, sub)
        server = about.server
        server_id = server.uuid if server is not None else None
        suspended = server is not None and server.suspended_at is not None
    if server_id is not None and about.room is not None:
        try:
            stats = await asyncio.wait_for(engine.get_stats(server_id), 10)
        except Exception:               # noqa: BLE001 -- the next round asks again
            return False
        asked = _restarting.get(server_id)
        if stats.get("running"):
            try:
                if asked is None:
                    _restarting[server_id] = stamp
                    await engine.power(server_id, "stop")
                elif stamp - asked >= STOP_PATIENCE:
                    await engine.power(server_id, "kill")
            except Exception as e:      # noqa: BLE001
                log.warning("server %s could not be stopped to shrink it: %s", server_id,
                            type(e).__name__)
            return False
    again = None
    async with db.session() as s:
        change = await billing._lock(s, PlanChange, change_id)
        if change is None or change.state != "applying":
            return True
        sub = await s.get(Subscription, change.subscription_id)
        about = await billing._about(s, sub, lock=True)
        server, room = about.server, about.room
        if server is not None:
            server = await s.get(Server, server.uuid, with_for_update=True,
                                 populate_existing=True)
        if server is not None and room is not None and server.uuid == server_id:
            server.limits = {**(server.limits or {}), "memory_mb": int(room.memory_mb),
                             **allowances.server_limits(room)}
            again = server_id if server_id in _restarting and not suspended else None
        change.state = "done"
    _restarting.pop(server_id or "", None)
    await billing.tell_machine(server_id)
    if again:
        try:
            await engine.power(again, "start")
        except Exception as e:          # noqa: BLE001
            log.warning("server %s could not be started after its move: %s", again,
                        type(e).__name__)
    return True


# --- the sweep ------------------------------------------------------------------------------


async def sweep(now: float | None = None) -> dict[str, int]:
    """One round, run with app/billing.py's: an upgrade whose charge did
    not go through in time is called off; a downgrade near its renewal has
    its files looked at again; a server whose change took effect is moved
    to its size; old quotes are forgotten. Never raises."""
    stamp = clock() if now is None else now
    out = {"given_up": 0, "checked": 0, "moved": 0, "failed": 0}
    try:
        async with db.session() as s:
            await s.execute(delete(PlanChange).where(
                PlanChange.state == "quoted",
                PlanChange.created_at < db.from_epoch(stamp - QUOTES_KEPT)))
            late = [i for (i,) in (await s.execute(select(PlanChange.id).where(
                PlanChange.state == "paying",
                PlanChange.pay_until < db.from_epoch(stamp)).limit(20))).all()]
            near = [i for (i,) in (await s.execute(select(PlanChange.id).where(
                PlanChange.state == "waiting", PlanChange.kind == "down",
                PlanChange.checked_at.is_(None),
                PlanChange.applies_at <= db.from_epoch(stamp + CHECK_BEFORE)).limit(20))
                ).all()]
            moving = [i for (i,) in (await s.execute(select(PlanChange.id).where(
                PlanChange.state == "applying").limit(50))).all()]
    except Exception as e:              # noqa: BLE001
        log.warning("plan changes could not be swept: %s", type(e).__name__)
        return out
    for change_id in late:
        try:
            await _call_off(change_id, "its charge was not paid in time", by="blessforge",
                            stamp=stamp)
            out["given_up"] += 1
        except Exception as e:          # noqa: BLE001
            out["failed"] += 1
            log.warning("upgrade %s could not be called off: %s", change_id, type(e).__name__)
    for change_id in near:
        try:
            out["checked"] += await _check_again(change_id, stamp)
        except Exception as e:          # noqa: BLE001
            out["failed"] += 1
            log.warning("downgrade %s could not be checked: %s", change_id, type(e).__name__)
    for change_id in moving:
        if await _shrink(change_id, stamp):
            out["moved"] += 1
    await _stuck(stamp)
    return out


async def _check_again(change_id: int, stamp: float) -> int:
    """A few days before its renewal: do the server's files still fit the
    smaller plan? If not, it is called off and its customer told. A machine
    that cannot be asked is asked again next round; one that never answers
    before the renewal does not stop the change."""
    async with db.session() as s:
        change = await s.get(PlanChange, int(change_id))
        if change is None or change.state != "waiting" or change.checked_at is not None:
            return 0
        sub = await s.get(Subscription, change.subscription_id)
        about = await billing._about(s, sub)
        server_id = about.server.uuid if about.server is not None else None
        disk = (change.plan or {}).get("disk_gb")
    used = await _used(server_id)
    if used is None:
        return 0
    if not _fits(used, disk):
        await _call_off(change_id, "the server's files no longer fit the smaller plan's disk",
                        by="blessforge", stamp=stamp,
                        tell="the server's files no longer fit the smaller plan's disk")
    async with db.session() as s:
        change = await billing._lock(s, PlanChange, change_id)
        if change is not None and change.checked_at is None:
            change.checked_at = db.from_epoch(stamp)
    return 1


_STUCK = "its server could not be moved to its new size an hour after it took effect"


async def _stuck(stamp: float) -> None:
    try:
        async with db.session() as s:
            rows = (await s.execute(select(PlanChange).where(
                PlanChange.state == "applying", PlanChange.why == "",
                PlanChange.done_at < db.from_epoch(stamp - STUCK_AFTER)).limit(20))
            ).scalars().all()
            told = []
            for change in rows:
                change.why = _STUCK
                told.append(change.subscription_id)
    except Exception as e:              # noqa: BLE001
        log.warning("stuck plan changes could not be looked for: %s", type(e).__name__)
        return
    for sub_id in told:
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         detail=f"subscription #{sub_id}: {_STUCK}: its machine could not "
                                "be reached. It is tried again every minute, and it is "
                                "counted at its old size meanwhile.", door=surfaces.CONSOLE)


@paynotices.on("customer.subscription.pending_update_applied",
               "customer.subscription.pending_update_expired")
async def _pending_notice(notice: paynotices.Notice) -> str:
    sub_id = await billing._ours(notice.mode, notice.object_id)
    if sub_id is None:
        raise paynotices.NotOurs("a subscription not kept here")
    return f"subscription {sub_id}: {await billing._noticed(sub_id)}"


# --- the owner -----------------------------------------------------------------------------


async def of_subscription(sub_id: int) -> list[dict[str, Any]]:
    """Every change of one subscription but quotes, newest first."""
    async with db.session() as s:
        rows = (await s.execute(select(PlanChange).where(
            PlanChange.subscription_id == int(sub_id), PlanChange.state != "quoted")
            .order_by(PlanChange.id.desc()).limit(50))).scalars().all()
        return [{**view(c), "by": c.by, "why": c.why or ""} for c in rows]


async def prices_for(sub_id: Any) -> dict[str, Any]:
    """The prices of its own plan the owner may move this subscription to."""
    if isinstance(sub_id, bool) or not isinstance(sub_id, int):
        raise BillingError("No such subscription.", 404, "not_found")
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        if sub is None:
            raise BillingError("No such subscription.", 404, "not_found")
        order = await s.get(Order, sub.order_id) if sub.order_id is not None else None
        terms = await _terms(s, sub, order)
        rows = (await s.execute(select(PlanPrice).where(
            PlanPrice.plan_id == sub.plan_id, PlanPrice.currency == terms["currency"],
            PlanPrice.term == terms["term"], PlanPrice.active.is_(True),
            PlanPrice.retired_at.is_(None), PlanPrice.id != terms["price_id"])
            .order_by(PlanPrice.id.desc()))).scalars().all()
        return {"current": {"price_id": terms["price_id"], "amount_minor": terms["list_minor"]},
                "currency": terms["currency"], "term": terms["term"],
                "decimals": catalogue.CURRENCIES.get(terms["currency"], (2, 0))[0],
                "prices": [{"id": p.id, "amount_minor": int(p.amount_minor)} for p in rows],
                "changes": await of_subscription(sub_id)}


async def move(sub_id: Any, price_id: Any, *, actor: str, now: float | None = None
               ) -> dict[str, Any]:
    """The owner moves one subscription to another price of its own plan,
    from its next renewal. Its customer is mailed at once."""
    stamp = clock() if now is None else now
    if isinstance(price_id, bool) or not isinstance(price_id, int):
        raise BillingError("Choose a price.", 400, "price")
    offered = await prices_for(sub_id)
    if price_id not in {p["id"] for p in offered["prices"]}:
        raise BillingError("That is not a price of this subscription's plan that is on "
                           "offer.", 409, "price")
    async with db.session() as s:
        sub = await billing._lock(s, Subscription, sub_id)
        order = await s.get(Order, sub.order_id) if sub.order_id is not None else None
        if order is None or not sub.stripe_subscription_id or sub.status != "active" \
                or sub.unpaid_since is not None or sub.cancel_at_period_end:
            raise BillingError("Only a subscription that is paid up and not set to end can "
                               "be moved.", 409, "not_changeable")
        if await _open(s, sub.id) is not None:
            raise BillingError("A change is already waiting for this subscription.", 409,
                               "change_waiting")
        terms = await _terms(s, sub, order)
        price = await s.get(PlanPrice, price_id)
        plan = await s.get(Plan, sub.plan_id)
        mode, theirs_id = sub.mode, sub.stripe_subscription_id
        plan_ref = {"id": plan.id, "name": plan.name, "code": plan.code}
        price_ref = {"id": price.id, "amount_minor": int(price.amount_minor),
                     "currency": price.currency, "term": price.term}
        inclusive, was_price = bool(order.tax_inclusive), await _stripe_price_now(
            s, sub, order, terms)
    conf = await orders._conf()
    number = _number()
    try:
        stripe_price = await orders.price_at_stripe(mode, plan=plan_ref, price=price_ref,
                                                    inclusive=inclusive)
        path = f"/v1/subscriptions/{stripeapi.ident(theirs_id)}"
        theirs = await stripeapi.get(mode, path, {"expand": ["discounts"]})
        item = _item(theirs)
        if theirs.get("status") != "active" or theirs.get("pending_update") or not item \
                or (was_price and _price_of(item) != was_price):
            raise BillingError("This subscription is changing at Stripe right now. Compare "
                               "it with Stripe first.", 409, "changed")
        worked = await _discount(mode, theirs, order, list_minor=price_ref["amount_minor"],
                                 currency=price_ref["currency"], term=price_ref["term"],
                                 floor_pct=conf["floor_pct"])
        coupon = await _coupon(mode, number, order, worked, price_ref["currency"])
    except StripeError as e:
        raise BillingError(f"Stripe could not be asked ({e.kind}). Nothing was changed.",
                           503, "payments_unavailable") from None
    texts = await accounts._texts("price_change")
    async with db.session() as s:
        sub = await billing._lock(s, Subscription, sub_id)
        if await _open(s, sub.id) is not None:
            raise BillingError("A change is already waiting for this subscription.", 409,
                               "change_waiting")
        change = PlanChange(
            number=number, subscription_id=sub.id, mode=mode, kind="price", state="waiting",
            by=str(actor)[:80], from_price_id=terms["price_id"], to_plan_id=plan_ref["id"],
            to_price_id=price_ref["id"], plan=dict(terms["plan"]), was=dict(terms["plan"]),
            currency=price_ref["currency"], term=price_ref["term"],
            list_minor=price_ref["amount_minor"], discount_minor=int(worked["off"]),
            stripe_price=stripe_price, stripe_coupon=coupon,
            applies_at=db.from_epoch(billing._until(theirs) or stamp),
            created_at=db.from_epoch(stamp))
        s.add(change)
        await s.flush()
        change_id = change.id
    try:
        await stripeapi.post(mode, path, {
            "items": [{"id": item["id"], "price": stripe_price}],
            "proration_behavior": "none", **_discounts_param(coupon)},
            once=_once(mode, number, "ask"))
    except StripeError as e:
        made = await _safe_get(mode, path)
        if made is None or _price_of(_item(made)) != stripe_price:
            await _undo(change_id, f"Stripe refused it ({e.kind or 'error'})")
            raise BillingError(f"Stripe did not take it ({e.kind}). Nothing was changed.",
                               503, "payments_unavailable") from None
    async with db.session() as s:
        change = await s.get(PlanChange, change_id)
        sub = await s.get(Subscription, change.subscription_id)
        about = await billing._about(s, sub)
        await billing._send(s, texts, about, "price_change",
                            when=billing._day(db.epoch(change.applies_at)),
                            price=_renews(change))
        out = view(change)
    mail.kick()
    return out


async def _safe_get(mode: str, path: str) -> dict[str, Any] | None:
    try:
        return await stripeapi.get(mode, path)
    except StripeError:
        return None


async def call_off_by_owner(sub_id: Any, *, actor: str, now: float | None = None
                            ) -> dict[str, Any]:
    """The owner calls off the change waiting for a subscription. Its
    customer is told."""
    stamp = clock() if now is None else now
    if isinstance(sub_id, bool) or not isinstance(sub_id, int):
        raise BillingError("No such subscription.", 404, "not_found")
    async with db.session() as s:
        change = await _open(s, sub_id)
        if change is None:
            raise BillingError("Nothing is waiting for this subscription.", 409,
                               "nothing_waiting")
        change_id = change.id
    try:
        await _call_off(change_id, f"called off by {actor}"[:300], by=actor, stamp=stamp,
                        tell="we called it off")
    except StripeError as e:
        raise BillingError(f"Stripe could not be asked ({e.kind}). Nothing was changed.",
                           503, "payments_unavailable") from None
    async with db.session() as s:
        return view(await s.get(PlanChange, change_id))
