"""Orders: from "Pay" to room that is the customer's.

An order is one customer buying room for one server, on a plan, at a price,
paid every month (or quarter, or year) through Stripe. This module is the
whole path between the console's "Pay" button and an allowance the
customer can make a server in (app/allowances.py).

The rules it keeps
------------------
**The page decides nothing.** What the order page shows is a quote. On
"Pay" everything is worked out again here, from the database as it is at
that moment: the plan and its price, the coupon and the floor under it,
the legal versions being agreed to, the country, whether this account may
order at all, whether a machine has room. What the page said is only
compared against (`expect`), so a customer is never charged a price they
did not see.

**Room first, then the payment page.** The order and a HOLD on the room
are written in one transaction, under the machine's lock, before Stripe is
asked for anything. A hold is an allowance that is nobody's yet; it counts
against the pool like any other, so what is being paid for cannot be sold
twice. If Stripe then cannot make a payment page, the hold is given back
at once and nothing was charged.

**Only Stripe says "paid".** Coming back from the payment page proves
nothing and makes nothing. An order becomes paid in `settle`, which reads
the payment page's state from Stripe with our own key and makes our
records match: it runs when Stripe's signed notice arrives
(app/paynotices.py), when the waiting page asks for a look, and from the
sweep. It can run any number of times, from any process, and comes to the
same place.

**Paid means room, or money back.** Payment turns the hold into the
customer's allowance, records the subscription, counts the coupon and
queues the confirmation, in one transaction. If the hold is gone by then
(it should not be: a hold is only ever given back after Stripe has said
the page is closed) room is looked for afresh; if there is none, the order
is marked failed and a refund is recorded as due in that same transaction,
and then made: the subscription is ended and the invoice credited in full.
The same happens, with the room given back, to a payment whose billing
address is in a country that is not sold to (app/taxes.py): Stripe's page
cannot be told which countries to accept, so this is where it is checked.

**Test and live never meet.** An order is in one of Stripe's two worlds
from the moment it is written, and everything asked of Stripe for it is
asked in that world. A tester's orders are always test orders. While the
shop's switch is on test, only testers can order: otherwise anybody with
Stripe's public test card numbers could have a real server for nothing.

No number in this file is the business's. Prices, the floor, the countries
sold to and the ways to pay are typed in at the config address.
"""
from __future__ import annotations

import asyncio
import logging
import secrets as _random
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError

from app import (accounts, allowances, auth, billing, catalogue, db, legal, mail, paynotices,
                 pools, settings, stripeapi, stripelink, surfaces, taxes, throttle, vault)
from app.db.models import (Allowance, Consent, Coupon, Customer, Node, Order, Plan,
                           PlanPrice, Refund, Region, Subscription, User, now as _utcnow)
from app.stripeapi import StripeError

log = logging.getLogger("blessforge.orders")

# How long a customer is told they have to pay, and what is added to it out
# of their sight. Stripe will not make a payment page that closes less than
# thirty minutes after IT makes it, so the page is asked for a little longer
# than that; and the hold outlives the page, so a payment made in the page's
# last second still finds its room.
PAY_SECONDS = 30 * 60
PAGE_SLACK = 90
HOLD_SLACK = 5 * 60
# An order that never got a payment page (the process died between writing
# it and asking Stripe) is closed after this long.
NO_PAGE_SECONDS = 150
# Stripe is asked about one order at most this often, whoever is asking.
CHECK_EVERY = 30
SWEEP_EVERY = 60
STUCK_AFTER = 3600              # an alert of its own, as the design promises
REFUND_ALERT_TRIES = 5

# The legal documents an order agrees to, by their published version...
AGREE = ("terms", "privacy", "acceptable-use")
# ...and what else is ticked. The wording is kept here, with a version, so
# what was shown is what is recorded. `start-now` is the express request the
# EU's withdrawal rules ask for before a service starts inside the fourteen
# days; its wording is a lawyer's to settle.
CHECKS: dict[str, dict[str, str]] = {
    "minecraft-eula": {
        "version": "1",
        "text": "I accept the Minecraft End User Licence Agreement.",
        "link": "https://www.minecraft.net/eula"},
    "start-now": {
        "version": "1",
        "text": "I ask for the service to start as soon as I have paid, before the "
                "14-day withdrawal period is over.",
        "link": ""},
}

STATES = ("awaiting_payment", "paid", "expired", "setup_failed", "refunded")

# Wrong coupon codes by one account and from one network: a few are typing
# mistakes, more are guesses, and each guess waits longer than the last.
COUPON_ACCOUNT = throttle.Limit("coupon.account", free=8, window=3600, base=2, cap=300)
COUPON_NETWORK = throttle.Limit("coupon.network", free=40, window=3600)
# "Pay" presses by one account: each keeps room for half an hour.
ORDER_ACCOUNT = throttle.Limit("order.account", free=12, window=3600)
# ...and from one network, across every account it signs in to: accounts
# are cheap, and room kept for orders nobody pays is room nobody can buy.
ORDER_NETWORK = throttle.Limit("order.network", free=30, window=3600)
# "Go to the payment page" presses by one account: each asks Stripe for the
# page with our key, and Stripe counts what we ask.
PAGE_ACCOUNT = throttle.Limit("order.page", free=20, window=3600)

_wake: asyncio.Event | None = None


class Mismatch(Exception):
    """What Stripe holds for an order is not what the order says. Never
    settled on: it is tried again and, if it stays so, shows as a notice
    that failed, for the owner to look at."""


class _BadCode(Exception):
    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


class OrderError(Exception):
    """Something the customer is allowed to be told."""

    def __init__(self, message: str, status: int = 400, error: str = "", **body: Any):
        super().__init__(message)
        self.status = status
        self.error = error
        self.body = body


def kick() -> None:
    if _wake is not None:
        _wake.set()


# --- small things ---------------------------------------------------------------------


def _number() -> str:
    """What an order is called: twelve letters nobody will guess, in groups
    of four. It is also the once-only key of everything asked of Stripe for
    the order, so asking twice makes one of each thing."""
    letters = catalogue._CODE_LETTERS
    return "-".join("".join(_random.choice(letters) for _ in range(4)) for _ in range(3))


def _once(mode: str, number: str, step: str) -> str:
    return f"bf:{mode}:order:{number}:{step}"


def _interval(term: str) -> dict[str, Any]:
    if term == "year":
        return {"interval": "year", "interval_count": 1}
    return {"interval": "month", "interval_count": catalogue.TERMS[term]}


def _months_on(stamp: float, months: int) -> float:
    """The same day `months` later, as the customer will read it. Stripe
    works the real date out; this is for the review page."""
    import calendar
    import datetime as dt
    at = dt.datetime.fromtimestamp(stamp, tz=dt.timezone.utc)
    index = at.month - 1 + months
    year, month = at.year + index // 12, index % 12 + 1
    day = min(at.day, calendar.monthrange(year, month)[1])
    return at.replace(year=year, month=month, day=day).timestamp()


async def _lock(s, model, key: int):
    return await catalogue._held(s, model, int(key), lock=True)


async def _conf() -> dict[str, Any]:
    """What the owner has set that an order reads, straight from the
    database: these decide money."""
    return {
        "floor_pct": int(await settings.get("discount.floor_pct")),
        "countries": settings.listed(await settings.get("orders.countries")),
        "max_unpaid": int(await settings.get("orders.max_unpaid")),
        "methods": settings.listed(await settings.get("orders.methods")),
        "tax": bool(await settings.get("tax.collect")),
        "tax_inclusive": bool(await settings.get("tax.inclusive")),
        "tax_country": str(await settings.get("tax.country") or ""),
        "live": await settings.get("stripe.mode") == "live",
        "business": {key: str(await settings.get(f"business.{key}") or "")
                     for key in ("name", "address", "email")},
    }


def _mode_for(tester: bool, live: bool) -> str | None:
    """Which of Stripe's worlds this account orders in; None when it cannot
    order at all (the shop is on test and this is not a tester)."""
    if tester:
        return "test"
    return "live" if live else None


# --- whose order ----------------------------------------------------------------------


async def _billing(user_id: int) -> dict[str, Any]:
    """This account's billing identity, made if it has none yet."""
    for _ in range(2):
        async with db.session() as s:
            row = (await s.execute(select(Customer).where(
                Customer.user_id == int(user_id)))).scalar_one_or_none()
            if row is not None:
                return {"id": row.id, "tester": bool(row.tester), "country": row.country,
                        "flagged": row.flagged_at is not None}
        try:
            async with db.session() as s:
                s.add(Customer(user_id=int(user_id), country=""))
        except IntegrityError:
            pass                    # made by another request this moment
    raise OrderError("That could not be done just now. Try again.", 503, "busy")


async def set_billing(user_id: Any, *, tester: Any = None, flagged: Any = None,
                      note: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The owner marks an account as a tester, or as one that may not order.
    Returns (what it was, what it is)."""
    try:
        key = int(user_id)
    except (TypeError, ValueError):
        raise OrderError("No such customer.", 404) from None
    for name, value in (("Tester", tester), ("May not order", flagged)):
        if value is not None and not isinstance(value, bool):
            raise OrderError(f"{name} is a switch, on or off.")
    if note is not None and (not isinstance(note, str) or len(note) > 200
                             or catalogue._CONTROL.search(note)):
        raise OrderError("The reason is one line of at most 200 characters.")
    if tester is None and flagged is None:
        raise OrderError("Nothing to change.")
    async with db.session() as s:
        user = await s.get(User, key)
        if user is None or user.realm != "customer":
            raise OrderError("No such customer.", 404)
    cust = await _billing(key)
    async with db.session() as s:
        row = await _lock(s, Customer, cust["id"])
        before = {"tester": bool(row.tester), "flagged": row.flagged_at is not None,
                  "flag_note": row.flag_note or ""}
        if tester is not None:
            row.tester = tester
        if flagged is not None:
            row.flagged_at = _utcnow() if flagged else None
            row.flag_note = " ".join((note or "").split()) if flagged else ""
        after = {"tester": bool(row.tester), "flagged": row.flagged_at is not None,
                 "flag_note": row.flag_note or "", "email": user.email, "id": key}
    return before, after


# --- is the shop open -----------------------------------------------------------------


async def missing(mode: str, conf: dict[str, Any] | None = None) -> list[str]:
    """What has to be put right before anything can be ordered in `mode`,
    in the owner's words. Empty: orders can be taken."""
    conf = conf or await _conf()
    out: list[str] = []
    sell = await catalogue.selling()
    if sell["why"] == "maintenance":
        out.append("Maintenance mode is on.")
    elif not sell["open"]:
        out.append("Checkout is switched off (Selling, the shop).")
    if surfaces.origin(surfaces.CONSOLE) is None:
        out.append("The console has no address of its own, so Stripe has nowhere to "
                   "send a customer back to.")
    if not await vault.has(f"stripe.secret.{mode}") \
            or await stripelink.ref(mode, "account") is None:
        out.append(f"Stripe is not connected in {mode} mode (Payments, Connect).")
    elif (endpoint := await stripelink.ref(mode, "webhook_endpoint")) is None \
            or not await vault.has(f"stripe.webhook.{mode}"):
        out.append(f"Stripe has no address to send {mode} payment notices to "
                   "(Payments, Connect).")
    elif endpoint["detail"].get("kinds") not in (None, len(stripelink.EVENTS)):
        out.append(f"Stripe sends {mode} notices of fewer kinds than this version acts on: "
                   "press Connect again (Payments). Nothing else changes.")
    linked = await stripelink.ref(mode, "account") is not None
    out.extend(await taxes.problems(mode, conf, linked=linked))
    if mode == "live":
        unset = [what for key, what in (("name", "name"), ("address", "postal address"),
                                        ("email", "email address"))
                 if not conf["business"].get(key)]
        if unset:
            out.append("The business's " + " and ".join(unset) + " "
                       + ("are" if len(unset) > 1 else "is")
                       + " not set (Selling, The business). A customer has to see who "
                       "they buy from before paying, so nothing is sold live until "
                       + ("they are." if len(unset) > 1 else "it is."))
    published = await legal.current_versions()
    unpublished = [legal.DOCUMENTS[d] for d in AGREE if d not in published]
    if unpublished:
        out.append("Not published yet: " + ", ".join(unpublished) + ".")
    if not conf["countries"]:
        out.append("No country to sell to has been chosen (Selling, the shop).")
    if not await catalogue.offered():
        out.append("No plan is on offer with a price.")
    if not await _rooms():
        out.append("No machine has memory set aside to sell (Memory).")
    return out


async def readiness() -> dict[str, Any]:
    """For the owner's screen: what stands between each mode and an order,
    and (`notes`) what is worth knowing without standing in the way."""
    conf = await _conf()
    return {"mode": "live" if conf["live"] else "test",
            "test": await missing("test", conf), "live": await missing("live", conf),
            "notes": {"test": await taxes.notes("test", conf),
                      "live": await taxes.notes("live", conf)}}


async def _rooms(region: str | None = None) -> list[dict[str, Any]]:
    """Machines something could be sold on, with what each has left. Read
    without a lock: good enough to say "in stock", never to sell by."""
    async with db.session() as s:
        nodes = (await s.execute(select(Node).where(Node.pools_set_at.is_not(None))
                                 .order_by(Node.id))).scalars().all()
        out = []
        for node in nodes:
            if region and node.region != region:
                continue
            free = await allowances.free_mb(s, node)
            if free is not None:
                out.append({"id": node.id, "region": node.region, "free_mb": free})
        return out


async def _closed_to_sold(node_ids: list[str]) -> set[str]:
    """Machines whose agent says, right now, that it cannot run sold
    servers: its closed network is not proven (agent/soldnet.py). Nothing
    is sold on those. A machine that cannot be asked is not counted here,
    as when a server is made: what its agent says then decides."""
    from app import engine

    async def ask(node_id: str) -> bool:
        try:
            net = await asyncio.wait_for(engine.sold_network(node_id), 6)
        except Exception:           # noqa: BLE001 -- "cannot be asked" is an answer
            return False
        return bool(net) and bool(net.get("enforced")) and not net.get("closed")
    answers = await asyncio.gather(*(ask(n) for n in node_ids))
    return {n for n, refused in zip(node_ids, answers) if refused}


# --- working a price out --------------------------------------------------------------


@dataclass
class Deal:
    plan: Plan
    price: PlanPrice
    coupon: Coupon | None
    coupon_error: str           # "", or why the code typed takes nothing off
    list_minor: int
    off_minor: int
    held_back: bool

    @property
    def first_minor(self) -> int:
        return self.list_minor - self.off_minor


_COUPON_WORDS = {
    "unknown": "That code cannot be used.",
    "currency": "That code does not apply to this price.",
    "nothing": "That code takes nothing off this price.",
}


async def _uses_waiting(s, coupon_id: int, *, but: int | None = None) -> int:
    """How many orders still waiting to be paid hold a use of the coupon
    (`but`: not counting that customer's own)."""
    q = select(func.count(Order.id)).where(Order.coupon_id == coupon_id,
                                           Order.state == "awaiting_payment")
    if but is not None:
        q = q.where(Order.user_id != but)
    return int((await s.execute(q)).scalar() or 0)


def _used_up(coupon: Coupon, waiting: int) -> bool:
    return coupon.max_redemptions is not None \
        and int(coupon.redeemed or 0) + waiting >= int(coupon.max_redemptions)


async def _deal(s, *, plan: Any, term: Any, currency: Any, coupon: Any, floor_pct: int,
                now: float, lock: bool = False, own: int | None = None) -> Deal:
    """The plan, its price on offer and what a coupon takes off, as the
    database has them now. With `lock`, the coupon's row is held and the
    orders still waiting to be paid count against its uses: everybody's but
    those of the customer `own`, which `place` looks at itself (one of them
    may be this very order, pressed a second time)."""
    code = plan.strip() if isinstance(plan, str) else ""
    row = (await s.execute(select(Plan).where(Plan.code == code, Plan.active.is_(True)))
           ).scalar_one_or_none() if code else None
    if row is None:
        raise OrderError("That plan is not on offer.", 409, "plan")
    currency = currency.strip().lower() if isinstance(currency, str) else ""
    price = (await s.execute(select(PlanPrice).where(
        PlanPrice.plan_id == row.id, PlanPrice.currency == currency,
        PlanPrice.term == (term if isinstance(term, str) else ""),
        PlanPrice.active.is_(True), PlanPrice.retired_at.is_(None))
        .order_by(PlanPrice.id.desc()))).scalars().first()
    if price is None or currency not in catalogue.CURRENCIES:
        raise OrderError("That plan is not on offer at that price any more.", 409, "plan")
    amount = int(price.amount_minor)
    typed = " ".join(coupon.split()).upper() if isinstance(coupon, str) else ""
    if not typed:
        return Deal(row, price, None, "", amount, 0, False)
    found = (await s.execute(select(Coupon).where(Coupon.code == typed[:32]))
             ).scalar_one_or_none()
    if found is not None and lock:
        found = await _lock(s, Coupon, found.id)
    why = ""
    if found is None or catalogue.coupon_state(found, now) != "on":
        why = "unknown"         # one answer for every reason: a guess learns nothing
    elif found.kind == "amount" and found.currency != currency:
        why = "currency"
    elif lock and _used_up(found, await _uses_waiting(s, found.id, but=own)):
        why = "unknown"
    if why:
        return Deal(row, price, None, why, amount, 0, False)
    worked = catalogue.after_discount(amount, kind=found.kind, value=int(found.value),
                                      floor_pct=floor_pct)
    pay, held_back = int(worked["pay_minor"]), bool(worked["held_back"])
    least = catalogue.CURRENCIES[currency][1]
    if 0 < pay < least:
        # Stripe does not take a charge this small: the discount stops there.
        pay, held_back = min(amount, least), True
    if pay >= amount:
        return Deal(row, price, None, "nothing", amount, 0, False)
    return Deal(row, price, found, "", amount, amount - pay, held_back)


def _deal_view(deal: Deal, *, tax_inclusive: bool, now: float) -> dict[str, Any]:
    months = catalogue.TERMS[deal.price.term]
    payments = int(deal.coupon.payments) if deal.coupon is not None else 0
    return {
        "plan": catalogue.snapshot(deal.plan) | {"blurb": deal.plan.blurb or ""},
        "price": {"id": deal.price.id, "currency": deal.price.currency,
                  "term": deal.price.term, "amount_minor": deal.list_minor,
                  "decimals": catalogue.CURRENCIES[deal.price.currency][0]},
        "coupon": None if deal.coupon is None else {
            "code": deal.coupon.code, "off_minor": deal.off_minor,
            "held_back": deal.held_back, "payments": payments},
        "coupon_error": _COUPON_WORDS.get(deal.coupon_error, ""),
        "first_minor": deal.first_minor,
        # What each payment after the discount has run out comes to; with a
        # coupon for every payment, the same as the first.
        "then_minor": deal.first_minor if deal.coupon is not None and payments == 0
        else deal.list_minor,
        "renews": _months_on(now, months), "tax_inclusive": tax_inclusive}


async def quote(user: dict, body: Any, *, ip: str = "", now: float | None = None
                ) -> dict[str, Any]:
    """What an order for this plan would come to. Keeps and changes
    nothing, except counting a coupon code that does not work."""
    stamp = time.time() if now is None else now
    if not isinstance(body, dict):
        raise OrderError("That is not an order.")
    conf = await _conf()
    typed = body.get("coupon")
    guessing = isinstance(typed, str) and bool(typed.strip())
    if guessing:
        wait = max(await throttle.waiting(COUPON_ACCOUNT, str(user["id"]), stamp),
                   await throttle.waiting(COUPON_NETWORK, throttle.network(ip), stamp))
        if wait:
            raise OrderError("That is a lot of codes. Try again "
                             f"{throttle.words(wait)}.", 429, "slow_down")
    async with db.session() as s:
        deal = await _deal(s, plan=body.get("plan"), term=body.get("term"),
                           currency=body.get("currency"), coupon=typed,
                           floor_pct=conf["floor_pct"], now=stamp)
        view = _deal_view(deal, tax_inclusive=conf["tax_inclusive"], now=stamp)
    if guessing and deal.coupon_error == "unknown":
        await throttle.attempt(COUPON_ACCOUNT, str(user["id"]), stamp, force=True)
        await throttle.attempt(COUPON_NETWORK, throttle.network(ip), stamp, force=True)
    return view


# --- what a customer is shown of an order -------------------------------------------------


def _view(order: Order, room: Allowance | None = None) -> dict[str, Any]:
    state = order.state
    if state == "paid" and room is not None and room.server_id is not None:
        state = "set_up"
    plan = order.plan if isinstance(order.plan, dict) else {}
    coupon = order.coupon if isinstance(order.coupon, dict) else None
    hold = db.epoch(order.hold_until)
    return {
        "number": order.number, "state": state, "test": order.mode == "test",
        "plan": {k: plan.get(k) for k in ("code", "name", "ram_mb", "cpu_pct", "disk_gb",
                                          "backup_slots", "max_databases")},
        "currency": order.currency, "term": order.term,
        "decimals": catalogue.CURRENCIES.get(order.currency, (2, 0))[0],
        "list_minor": int(order.list_minor), "discount_minor": int(order.discount_minor),
        "first_minor": int(order.list_minor) - int(order.discount_minor),
        "coupon": coupon.get("code") if coupon else None,
        "tax_inclusive": bool(order.tax_inclusive),
        "tax_minor": order.tax_minor, "paid_minor": order.paid_minor,
        "created": db.epoch(order.created_at), "paid": db.epoch(order.paid_at),
        "closed": db.epoch(order.closed_at),
        # Until when it can be paid; the hold itself runs a little longer.
        "pay_until": hold - HOLD_SLACK if hold and order.state == "awaiting_payment"
        else None,
        # The room it bought, for "choose what to install", and the server
        # once there is one.
        "allowance_id": room.id if room is not None and order.state == "paid"
        and room.revoked_at is None else None,
        "server_id": room.server_id if room is not None and order.state == "paid"
        else None,
        # The kept server it was ordered to bring back (app/billing.py).
        "bring_back": order.bring_back,
        # The country of the billing address it was paid with, and, when the
        # money went back because that country is not sold to, that country.
        "country": order.country, "billing_country": order.billing_country,
        "refused_country": order.billing_country
        if (order.note or "").startswith(taxes.REFUSED) else None}


async def _mine(s, user_id: int, number: Any) -> Order:
    text_ = number.strip().upper() if isinstance(number, str) else ""
    row = (await s.execute(select(Order).where(
        Order.number == text_[:24], Order.user_id == int(user_id)))
           ).scalar_one_or_none() if text_ else None
    if row is None:
        raise OrderError("No such order.", 404)
    return row


async def get(user: dict, number: Any) -> dict[str, Any]:
    """One of this customer's own orders. Anybody else's is no such order."""
    async with db.session() as s:
        order = await _mine(s, user["id"], number)
        room = await s.get(Allowance, order.allowance_id) if order.allowance_id else None
        return _view(order, room)


async def mine(user: dict, limit: int = 20) -> list[dict[str, Any]]:
    async with db.session() as s:
        rows = (await s.execute(
            select(Order, Allowance).outerjoin(Allowance, Allowance.id == Order.allowance_id)
            .where(Order.user_id == int(user["id"]))
            .order_by(Order.id.desc()).limit(limit))).all()
        return [_view(order, room) for order, room in rows]


# --- the order page -------------------------------------------------------------------


async def offer(user: dict) -> dict[str, Any]:
    """Everything the order page needs: whether anything can be ordered,
    what is on offer and in stock, where it is sold, what has to be agreed
    to, and this account's orders that are still waiting to be paid."""
    conf = await _conf()
    cust = await _billing(user["id"])
    mode = _mode_for(cust["tester"], conf["live"])
    sell = await catalogue.selling()
    why = "" if sell["open"] else sell["why"]
    if not why and (mode is None or cust["flagged"] or await missing(mode, conf)):
        why = "closed"
    waiting = [o for o in await mine(user) if o["state"] == "awaiting_payment"]
    out: dict[str, Any] = {"open": not why, "why": why, "waiting": waiting,
                           "test": mode == "test", "limit": conf["max_unpaid"]}
    if why:
        return out
    rooms = await _rooms()
    most = max((r["free_mb"] for r in rooms), default=0)
    plans = [p | {"in_stock": int(p["ram_mb"]) <= most} for p in await catalogue.offered()]
    async with db.session() as s:
        names = dict((await s.execute(select(Region.code, Region.name))).all())
    regions = sorted({r["region"] for r in rooms if r["region"]})
    out.update({
        "plans": plans, "countries": conf["countries"], "country": cust["country"] or "",
        "regions": [{"code": code, "name": names.get(code) or code} for code in regions]
        if len(regions) > 1 else [],
        "legal": [d for d in await legal.current() if d["document"] in AGREE],
        "checks": [{"key": key, **value} for key, value in CHECKS.items()],
        "tax": conf["tax"], "tax_inclusive": conf["tax_inclusive"],
        "pay_minutes": PAY_SECONDS // 60})
    return out


async def window() -> dict[str, Any]:
    """What the home page shows of the shop (app/storefront.py), to anybody:
    whether a stranger could order now (`open`, and `why` not: "maintenance"
    or "closed", never the owner's list of what is missing), whether the
    shop is on Stripe's test mode, the plans with "in stock" for each, the
    countries sold to, where the machines are, and how tax is shown. Plans
    are shown even while closed; the page says so beside them."""
    conf = await _conf()
    sell = await catalogue.selling()
    mode = "live" if conf["live"] else "test"
    why = "" if sell["open"] else sell["why"]
    if not why and await missing(mode, conf):
        why = "closed"
    rooms = await _rooms()
    most = max((r["free_mb"] for r in rooms), default=0)
    async with db.session() as s:
        names = dict((await s.execute(select(Region.code, Region.name))).all())
    return {
        "open": not why, "why": why, "test": mode == "test",
        "plans": [p | {"in_stock": int(p["ram_mb"]) <= most}
                  for p in await catalogue.offered()],
        "countries": conf["countries"],
        "regions": [names.get(code) or code
                    for code in sorted({r["region"] for r in rooms if r["region"]})],
        "tax": conf["tax"], "tax_inclusive": conf["tax_inclusive"],
    }


# --- "Pay" ----------------------------------------------------------------------------


def _agreed(agree: Any, versions: dict[str, int]) -> None:
    """Every box ticked, against what is published NOW. Raises OrderError."""
    agree = agree if isinstance(agree, dict) else {}
    for doc in AGREE:
        ticked = agree.get(doc)
        if isinstance(ticked, bool) or not isinstance(ticked, int) \
                or ticked != versions.get(doc):
            raise OrderError(
                "One of the documents has changed since this page was opened, or a "
                "box is not ticked. Read them again before paying.", 409, "legal_changed")
    for key, check in CHECKS.items():
        if agree.get(key) != check["version"]:
            raise OrderError("Every box has to be ticked before paying.", 409,
                             "legal_changed")


async def place(user: dict, body: Any, *, ip: str = "", now: float | None = None
                ) -> dict[str, Any]:
    """The customer pressed "Pay". Returns {"order", "url"}: the order as
    it now stands and the address of Stripe's payment page for it.

    Raises OrderError: 409 with an `error` the page acts on (`price_changed`,
    `legal_changed`, `coupon`, `sold_out`, `order_waiting`), 503 `closed` or
    `payments_unavailable`.
    """
    stamp = time.time() if now is None else now
    if not isinstance(body, dict):
        raise OrderError("That is not an order.")
    conf = await _conf()
    cust = await _billing(user["id"])
    mode = _mode_for(cust["tester"], conf["live"])
    if mode is None or await missing(mode, conf):
        raise OrderError("Orders are not open right now.", 503, "closed")
    country = body.get("country").strip().upper() if isinstance(body.get("country"), str) \
        else ""
    if country not in conf["countries"]:
        raise OrderError("We do not sell to that country yet.", 400, "country")
    region = body.get("region") if isinstance(body.get("region"), str) \
        and body.get("region") else None
    # Ordering again to bring back a server that is KEPT (app/billing.py):
    # its room has to be on that server's machine.
    back = None
    if body.get("bring_back") is not None:
        back = await billing.kept_for(user["id"], body.get("bring_back"), now=stamp)
        if back is None:
            raise OrderError("That server can no longer be brought back. You can order "
                             "a new one.", 409, "bring_back")
    # The network is counted only for a call that came over the network
    # (the console's route always passes its address).
    net = throttle.network(ip) if ip else None
    wait = (await throttle.waiting(ORDER_NETWORK, net, stamp) if net else 0) \
        or await throttle.attempt(ORDER_ACCOUNT, str(user["id"]), stamp)
    if wait:
        raise OrderError("That is a lot of orders in an hour. Try again "
                         f"{throttle.words(wait)}.", 429, "slow_down")
    wait = await throttle.attempt(ORDER_NETWORK, net, stamp) if net else 0
    if wait:
        raise OrderError("That is a lot of orders in an hour. Try again "
                         f"{throttle.words(wait)}.", 429, "slow_down")
    versions = await legal.current_versions()
    coded = isinstance(body.get("coupon"), str) and bool(body["coupon"].strip())
    if coded and max(
            await throttle.waiting(COUPON_ACCOUNT, str(user["id"]), stamp),
            await throttle.waiting(COUPON_NETWORK, throttle.network(ip), stamp)):
        raise OrderError("That is a lot of codes. Try again in a little while.", 429,
                         "slow_down")
    candidates = [r["id"] for r in await _rooms(None if back else region)]
    if back is not None:
        candidates = [n for n in candidates if n == back["node"]]
    refused = await _closed_to_sold(candidates)
    candidates = [n for n in candidates if n not in refused]

    try:
        async with db.session() as s:
            mine_ = await _lock(s, Customer, cust["id"])
            who = await s.get(User, int(user["id"]), populate_existing=True)
            if who is None or who.realm != "customer" or who.disabled or not who.email \
                    or who.email_verified_at is None:
                raise OrderError("This account cannot order.", 403, "account")
            if mine_.flagged_at is not None:
                raise OrderError("Orders are not open for this account. Please get in "
                                 "touch with us.", 403, "flagged")
            if _mode_for(bool(mine_.tester), conf["live"]) != mode:
                raise OrderError("Orders are not open right now.", 503, "closed")
            deal = await _deal(s, plan=body.get("plan"), term=body.get("term"),
                               currency=body.get("currency"), coupon=body.get("coupon"),
                               floor_pct=conf["floor_pct"], now=stamp, lock=True,
                               own=who.id)
            if coded and deal.coupon is None:
                raise _BadCode(deal.coupon_error)
            waiting = (await s.execute(select(Order).where(
                Order.user_id == who.id, Order.state == "awaiting_payment")
                .order_by(Order.id))).scalars().all()
            same = next((o for o in waiting if o.price_id == deal.price.id
                         and o.coupon_id == (deal.coupon.id if deal.coupon else None)
                         and int(o.discount_minor) == deal.off_minor
                         and o.country == country and o.mode == mode
                         and o.bring_back == (back["server_id"] if back else None)), None)
            if same is not None:
                # The same order again (a second press, a second tab): it is
                # the one that is already waiting, not another.
                again = {"id": same.id, "number": same.number, "new": False}
            elif len(waiting) >= conf["max_unpaid"]:
                raise OrderError(
                    "You have an order that is waiting to be paid. Pay it or cancel "
                    "it first.", 409, "order_waiting", order=waiting[0].number)
            else:
                # Another order, not the one waiting: this customer's own
                # waiting orders hold their uses of the code like anybody's.
                if deal.coupon is not None \
                        and _used_up(deal.coupon, await _uses_waiting(s, deal.coupon.id)):
                    raise _BadCode("unknown")
                expect = body.get("expect") if isinstance(body.get("expect"), dict) else {}
                if expect.get("first_minor") != deal.first_minor \
                        or isinstance(expect.get("first_minor"), bool):
                    raise OrderError(
                        "The price has changed since this page was opened. Look at it "
                        "again before paying.", 409, "price_changed",
                        quote=_deal_view(deal, tax_inclusive=conf["tax_inclusive"],
                                         now=stamp))
                _agreed(body.get("agree"), versions)
                node = await _choose(s, candidates, int(deal.plan.ram_mb))
                if node is None and back is not None:
                    raise OrderError(
                        f"The machine {back['name']} is on has no room for that plan "
                        "right now. A smaller one may fit.", 409, "sold_out")
                if node is None:
                    raise OrderError(
                        "That plan is sold out right now. A smaller one may not be.",
                        409, "sold_out")
                until = db.from_epoch(stamp + PAY_SECONDS + PAGE_SLACK + HOLD_SLACK)
                room = await allowances.hold(
                    s, user_id=who.id, node=node, plan_id=deal.plan.id,
                    limits=catalogue.snapshot(deal.plan), until=until)
                order = Order(
                    number=_number(), user_id=who.id, mode=mode, state="awaiting_payment",
                    plan_id=deal.plan.id, price_id=deal.price.id,
                    plan=catalogue.snapshot(deal.plan), currency=deal.price.currency,
                    term=deal.price.term, list_minor=deal.list_minor,
                    discount_minor=deal.off_minor, tax_inclusive=conf["tax_inclusive"],
                    coupon_id=deal.coupon.id if deal.coupon else None,
                    coupon=None if deal.coupon is None else {
                        "code": deal.coupon.code, "kind": deal.coupon.kind,
                        "value": int(deal.coupon.value),
                        "payments": int(deal.coupon.payments)},
                    country=country, region=node.region, node_id=node.id,
                    allowance_id=room.id, hold_until=until, ip=str(ip or "")[:64],
                    bring_back=back["server_id"] if back else None,
                    created_at=db.from_epoch(stamp), note="")
                s.add(order)
                await s.flush()
                for doc in AGREE:
                    s.add(Consent(user_id=who.id, order_id=order.number, document=doc,
                                  version=str(versions[doc]), ip=str(ip or "")[:64],
                                  accepted_at=db.from_epoch(stamp)))
                for key, check in CHECKS.items():
                    s.add(Consent(user_id=who.id, order_id=order.number, document=key,
                                  version=check["version"], ip=str(ip or "")[:64],
                                  accepted_at=db.from_epoch(stamp)))
                mine_.country = country
                again = {"id": order.id, "number": order.number, "new": True}
            email, plan_code = who.email, deal.plan.code
    except _BadCode as e:
        if e.why == "unknown":
            # Counted like a wrong code on a quote: "Pay" is not a quieter
            # way to guess.
            await throttle.attempt(COUPON_ACCOUNT, str(user["id"]), stamp, force=True)
            await throttle.attempt(COUPON_NETWORK, throttle.network(ip), stamp, force=True)
        raise OrderError(_COUPON_WORDS.get(e.why, _COUPON_WORDS["unknown"]), 409,
                         "coupon") from None
    except (pools.PoolError, allowances.AllowanceError) as e:
        if getattr(e, "body", {}).get("error") == "too_many":
            raise OrderError("This account holds as many servers as one account can.",
                             409, "too_many") from None
        raise OrderError("That plan is sold out right now. A smaller one may not be.",
                         409, "sold_out") from None

    if again["new"]:
        await auth.audit(actor=user.get("username") or "?", action="orders.place",
                         detail=f"order {again['number']} ({mode}): {plan_code}, "
                                f"room held", ip=ip, door=surfaces.CONSOLE)
    try:
        url = await _page(again["id"], email=email, conf=conf)
    except StripeError as e:
        await _unpaid(again["id"], "Stripe could not make a payment page: "
                      + (e.kind or "error"), only_without_page=True)
        await auth.audit(actor=user.get("username") or "?", action="orders.place",
                         detail=f"order {again['number']}: Stripe did not make a payment "
                                f"page ({e.kind}): {e}", ip=ip, ok=False,
                         door=surfaces.CONSOLE)
        raise OrderError("Payments are not available right now. Nothing was charged "
                         "and nothing is kept for you. Please try again in a little "
                         "while.", 503, "payments_unavailable") from None
    return {"order": await get(user, again["number"]), "url": url}


async def _choose(s, candidates: list[str], size: int) -> Node | None:
    """The machine an order's room is kept on: of those with room, the one
    with the least left, so the big gaps stay for the big plans. Each
    machine's row is locked as it is looked at, always in the same order,
    and the sum is made under that lock."""
    best: Node | None = None
    least = 0
    for node_id in sorted(candidates):
        node = await pools._lock(s, node_id)
        if node is None:
            continue
        free = await allowances.free_mb(s, node)
        if free is None or free < size:
            continue
        if best is None or free < least:
            best, least = node, free
    return best


# --- Stripe's copies of our things, and the payment page ------------------------------------


async def _named(mode: str, kind: str, local_id: Any, make) -> str:
    """What `kind`/`local_id` is called at Stripe in `mode`, making it there
    the first time it is needed."""
    known = await stripelink.ref(mode, kind, local_id)
    if known is not None:
        return known["stripe_id"]
    made = await make()
    try:
        await stripelink.remember(mode, kind, made["id"], local_id)
    except IntegrityError:
        # Another request made (and remembered) it this very moment; the
        # once-only key made both of us the same one.
        known = await stripelink.ref(mode, kind, local_id)
        if known is not None:
            return known["stripe_id"]
        raise
    return str(made["id"])


async def price_at_stripe(mode: str, *, plan: dict[str, Any], price: dict[str, Any],
                         inclusive: bool) -> str:
    """What this price of this plan is called at Stripe, making it there
    (and its plan's product) the first time it is needed. Whether a price
    has tax in it is fixed on Stripe's copy when the copy is made, so each
    way of showing it has a copy of its own."""
    product = await _named(mode, "product", plan["id"], lambda: stripeapi.post(
        mode, "/v1/products",
        {"name": plan["name"], "metadata": {"blessforge_plan": plan["code"]}},
        once=f"bf:{mode}:product:{plan['id']}"))
    copy = f"{price['id']}:{'in' if inclusive else 'ex'}"
    return await _named(mode, "price", copy, lambda: stripeapi.post(
        mode, "/v1/prices",
        {"product": product, "currency": price["currency"],
         "unit_amount": int(price["amount_minor"]), "recurring": _interval(price["term"]),
         "tax_behavior": "inclusive" if inclusive else "exclusive",
         "metadata": {"blessforge_price": str(price["id"])}},
        once=f"bf:{mode}:price:{copy}"))


async def _page(order_id: int, *, email: str, conf: dict[str, Any]) -> str:
    """The address of Stripe's payment page for this order, asking Stripe
    to make it (and the customer, the product, the price and the discount
    it names) if that has not been done yet. Every request carries a
    once-only key made from what it is for, so doing this twice makes one
    of each."""
    async with db.session() as s:
        order = await s.get(Order, int(order_id))
        if order is None or order.state != "awaiting_payment":
            raise OrderError("That order is not waiting to be paid.", 409, "not_waiting")
        cust = (await s.execute(select(Customer).where(
            Customer.user_id == order.user_id))).scalar_one()
        plan = await s.get(Plan, order.plan_id)
        price = await s.get(PlanPrice, order.price_id)
        mode, number, session_id = order.mode, order.number, order.checkout_session_id
        cust_id, plan_id, plan_name, plan_code = cust.id, plan.id, plan.name, plan.code
        price_id, amount, currency, term = (price.id, int(price.amount_minor),
                                            price.currency, price.term)
        inclusive, off = bool(order.tax_inclusive), int(order.discount_minor)
        coupon = dict(order.coupon) if isinstance(order.coupon, dict) else None
        # When the page closes is fixed by when the order was written, not by
        # when Stripe is asked: asked again (a lost answer, a second press),
        # it is the same request word for word, and Stripe hands back the
        # page it already made instead of making another.
        closes = int(db.epoch(order.created_at) or 0) + PAY_SECONDS + PAGE_SLACK

    if session_id:
        page = await stripeapi.get(mode, f"/v1/checkout/sessions/{stripeapi.ident(session_id)}")
        if page.get("status") == "open" and str(page.get("url") or "").startswith("https://"):
            return str(page["url"])
        raise OrderError("That order's payment page has closed.", 409, "not_waiting")

    base = surfaces.origin(surfaces.CONSOLE)
    customer = await _named(mode, "customer", cust_id, lambda: stripeapi.post(
        mode, "/v1/customers",
        {"email": email, "metadata": {"blessforge_customer": str(cust_id)}},
        once=f"bf:{mode}:customer:{cust_id}"))
    stripe_price = await price_at_stripe(
        mode, plan={"id": plan_id, "name": plan_name, "code": plan_code},
        price={"id": price_id, "amount_minor": amount, "currency": currency, "term": term},
        inclusive=inclusive)
    asked: dict[str, Any] = {
        "mode": "subscription", "customer": customer, "client_reference_id": number,
        "line_items": [{"price": stripe_price, "quantity": 1}],
        "success_url": f"{base}/?order={number}", "cancel_url": f"{base}/?order={number}",
        # Only these ways to pay, whatever the dashboard has switched on.
        "allowed_payment_method_types": conf["methods"],
        "billing_address_collection": "required",
        "customer_update": {"address": "auto", "name": "auto"},
        "metadata": {"blessforge_order": number},
        "subscription_data": {"metadata": {"blessforge_order": number},
                              "description": plan_name},
    }
    if conf["tax"]:
        asked["automatic_tax"] = {"enabled": True}
        asked["tax_id_collection"] = {"enabled": True}
    if off > 0:
        # BlessForge worked the discount out, floor and all; Stripe is given
        # the amount, not the code, and its own code field stays off.
        payments = int((coupon or {}).get("payments", 1))
        length: dict[str, Any] = {"duration": "once"}
        if payments == 0:
            length = {"duration": "forever"}
        elif payments > 1:
            length = {"duration": "repeating",
                      "duration_in_months": payments * catalogue.TERMS[term]}
        made = await stripeapi.post(
            mode, "/v1/coupons",
            {"amount_off": off, "currency": currency, **length, "max_redemptions": 1,
             "name": str((coupon or {}).get("code") or "Discount")[:40],
             "metadata": {"blessforge_order": number}},
            once=_once(mode, number, "coupon"))
        asked["discounts"] = [{"coupon": made["id"]}]
    asked["expires_at"] = closes
    page = await stripeapi.post(mode, "/v1/checkout/sessions", asked,
                                once=_once(mode, number, "checkout"))
    url = str(page.get("url") or "")
    if not page.get("id") or not url.startswith("https://"):
        raise StripeError("Stripe made a payment page without an address.", kind="invalid")
    closes = int(page.get("expires_at") or closes)
    async with db.session() as s:
        order = await _lock(s, Order, order_id)
        if order.checkout_session_id is None:
            order.checkout_session_id = str(page["id"])[:128]
            until = db.from_epoch(closes + HOLD_SLACK)
            order.hold_until = until
            room = await allowances.held(s, order.allowance_id)
            if room is not None:
                room.hold_until = until
    return url


async def pay(user: dict, number: Any, *, now: float | None = None) -> dict[str, Any]:
    """Back to the payment page of an order that is still waiting. Stripe is
    asked where the page is each time, so the presses are counted: a person
    needs a handful, and a loop must not spend what Stripe lets us ask."""
    stamp = time.time() if now is None else now
    async with db.session() as s:
        order = await _mine(s, user["id"], number)
        order_id, state = order.id, order.state
        email = (await s.get(User, int(user["id"]))).email
    if state == "awaiting_payment":
        wait = await throttle.attempt(PAGE_ACCOUNT, str(user["id"]), stamp)
        if wait:
            raise OrderError("That is a lot of presses. Try again "
                             f"{throttle.words(wait)}.", 429, "slow_down")
        try:
            return {"order": await get(user, number),
                    "url": await _page(order_id, email=email, conf=await _conf())}
        except OrderError:
            pass                # its page has closed: say what became of it
        except StripeError:
            raise OrderError("Payments are not available right now. Please try again "
                             "in a little while.", 503, "payments_unavailable") from None
        await _settle_quietly(order_id)
    return {"order": await get(user, number), "url": None}


async def cancel(user: dict, number: Any) -> dict[str, Any]:
    """The customer gives an unpaid order up. Its payment page is closed at
    Stripe FIRST, and the room is given back only once Stripe has said the
    page is closed: a payment made a moment ago is not lost."""
    async with db.session() as s:
        order_id = (await _mine(s, user["id"], number)).id
    try:
        await settle(order_id, expire=True)
    except StripeError:
        raise OrderError("That could not be cancelled just now. It will lapse by "
                         "itself when its time is up.", 503,
                         "payments_unavailable") from None
    return await get(user, number)


async def check(user: dict, number: Any, *, now: float | None = None) -> dict[str, Any]:
    """The waiting page asks whether the payment has arrived. Stripe is
    asked (by us, with our key) at most every CHECK_EVERY seconds for one
    order; in between, the answer is what is already known."""
    stamp = time.time() if now is None else now
    def due(order: Order) -> bool:
        return bool(order.state == "awaiting_payment" and order.checkout_session_id
                    and (db.epoch(order.checked_at) or 0) <= stamp - CHECK_EVERY)

    async with db.session() as s:
        order = await _mine(s, user["id"], number)
        ask = due(order)
        if ask:
            # Decided again with the row held: of two questions at the same
            # moment, one asks Stripe.
            order = await _lock(s, Order, order.id)
            ask = due(order)
            if ask:
                order.checked_at = db.from_epoch(stamp)
        order_id = order.id
    if ask:
        await _settle_quietly(order_id)
    return await get(user, number)


async def _settle_quietly(order_id: int) -> None:
    """For a page that only wants to know: what could not be found out now
    is found out by the sweep, or by Stripe's notice."""
    try:
        await settle(order_id)
    except StripeError as e:
        log.warning("order %s could not be checked with Stripe: %s", order_id, e.kind)
    except Exception as e:              # noqa: BLE001
        log.error("order %s could not be settled: %s", order_id, type(e).__name__)


# --- making our records match what Stripe says ----------------------------------------------


async def settle(order_id: int, *, expire: bool = False, now: float | None = None) -> str:
    """Read this order's payment page from Stripe and make the order match
    it. Returns the order's state afterwards. Safe to call at any time,
    from anywhere, any number of times.

    `expire`: close the page if it is still open (the customer cancelled).
    A page whose time is up is closed here too, whatever Stripe's clock says.
    """
    stamp = time.time() if now is None else now
    async with db.session() as s:
        order = await s.get(Order, int(order_id))
        if order is None:
            return "gone"
        state, mode, number = order.state, order.mode, order.number
        session_id = order.checkout_session_id
        created = db.epoch(order.created_at) or 0
        pay_until = (db.epoch(order.hold_until) or 0) - HOLD_SLACK
    if state == "setup_failed":
        await _refund(order_id)
        return state
    if state not in ("awaiting_payment", "expired"):
        return state
    if not session_id:
        if state == "awaiting_payment" and (expire or stamp - created > NO_PAGE_SECONDS):
            return await _unpaid(order_id, "it never got a payment page",
                                 only_without_page=True)
        return state
    path = f"/v1/checkout/sessions/{stripeapi.ident(session_id)}"
    page = await stripeapi.get(mode, path)
    if page.get("status") == "open" and state == "awaiting_payment" \
            and (expire or stamp > pay_until):
        try:
            page = await stripeapi.post(mode, path + "/expire", {},
                                        once=_once(mode, number, "expire"))
        except StripeError as e:
            if e.kind != "invalid":
                raise
            page = await stripeapi.get(mode, path)     # it closed by itself meanwhile
    status = page.get("status")
    if status == "complete":
        if page.get("payment_status") in ("paid", "no_payment_required"):
            return await _paid(order_id, page, stamp)
        # Finished, and the money has not come: a way to pay that takes its
        # time (none is offered, but Stripe decides what it is told).
        sub = page.get("subscription")
        if state == "awaiting_payment" and stamp > pay_until and sub:
            found = await stripeapi.get(
                mode, f"/v1/subscriptions/{stripeapi.ident(sub)}")
            if found.get("status") in ("incomplete_expired", "canceled"):
                return await _unpaid(order_id, "the payment did not go through")
        return state
    if status == "expired" and state == "awaiting_payment":
        return await _unpaid(order_id, "cancelled before it was paid" if expire
                             else "it was not paid in time")
    return state


async def _unpaid(order_id: int, why: str, *, only_without_page: bool = False) -> str:
    """Close an order that was not paid and give its room back."""
    async with db.session() as s:
        order = await _lock(s, Order, order_id)
        if order is None:
            return "gone"
        if order.state != "awaiting_payment" \
                or (only_without_page and order.checkout_session_id):
            return order.state
        room = await allowances.held(s, order.allowance_id)
        if room is not None:
            allowances.release(room)
        order.state, order.closed_at, order.note = "expired", _utcnow(), why[:300]
        number = order.number
    await auth.audit(actor="blessforge", action="orders.close",
                     detail=f"order {number}: {why}; its room was given back",
                     door=surfaces.CONSOLE)
    return "expired"


async def _paid(order_id: int, page: dict[str, Any], stamp: float) -> str:
    """Stripe says this order's payment page was paid. One transaction:
    the order is paid, the subscription recorded, the hold becomes the
    customer's room, the coupon is counted, the confirmation is queued."""
    async with db.session() as s:
        order = await s.get(Order, int(order_id))
        mode, number = order.mode, order.number
        cust = (await s.execute(select(Customer.id).where(
            Customer.user_id == order.user_id))).scalar_one_or_none() \
            if order.user_id is not None else None
    theirs = await stripelink.ref(mode, "customer", cust) if cust is not None else None
    meta = page.get("metadata") if isinstance(page.get("metadata"), dict) else {}
    if page.get("client_reference_id") != number or meta.get("blessforge_order") != number \
            or page.get("mode") != "subscription" \
            or (theirs is not None and page.get("customer") != theirs["stripe_id"]):
        # A page that says it is this order's and was not made as this
        # order's page was. Nothing is opened on its word.
        raise Mismatch(f"order {number}: a payment page that does not match it")
    sub_id = stripeapi.ident(page.get("subscription"))
    sub = await stripeapi.get(mode, f"/v1/subscriptions/{sub_id}")
    items = (sub.get("items") or {}).get("data") or [{}]
    paid_until = items[0].get("current_period_end") if isinstance(items[0], dict) else None
    texts = await accounts._texts("order")
    signin = surfaces.origin(surfaces.CONSOLE) or ""
    totals = page.get("total_details") if isinstance(page.get("total_details"), dict) else {}
    # Where the tax was worked out for, and whether it is a country sold to.
    billing_country = taxes.billing_country(page)
    countries = settings.listed(await settings.get("orders.countries"))

    failed = refuse = False
    async with db.session() as s:
        order = await _lock(s, Order, order_id)
        if order.state not in ("awaiting_payment", "expired"):
            return order.state
        if str(page.get("currency") or "").lower() != order.currency:
            raise Mismatch(f"order {number}: paid in another currency than agreed")
        late = order.state == "expired"
        order.billing_country = billing_country or None
        refuse = taxes.refused(billing_country, order.country, countries)
        cust = (await s.execute(select(Customer).where(
            Customer.user_id == order.user_id))).scalar_one_or_none() \
            if order.user_id is not None else None
        if cust is not None and billing_country:
            # Where they are billed now; the rest of who they are for tax comes
            # with Stripe's notice that the customer changed (app/taxes.py).
            cust.country = billing_country
        user = await s.get(User, order.user_id) if order.user_id is not None else None
        coupon = await _lock(s, Coupon, order.coupon_id) if order.coupon_id else None
        room = await allowances.held(s, order.allowance_id)
        if refuse:
            # Paid from a country that is not sold to: nothing is made, the
            # room goes back, and the money with it (below).
            if room is not None:
                allowances.release(room)
            room = None
        elif room is not None:
            allowances.keep(room, note=f"order {order.number}")
        elif cust is not None and user is not None:
            # The hold is gone. That should not be: a hold is given back only
            # after Stripe has said the page is closed. Look for room afresh.
            try:
                nodes = [n.id for n in (await s.execute(select(Node).where(
                    Node.pools_set_at.is_not(None)))).scalars().all()]
                if order.node_id in nodes:      # where it was, if it still fits
                    nodes.remove(order.node_id)
                    first = await _choose(s, [order.node_id],
                                          int(order.plan.get("ram_mb") or 0))
                else:
                    first = None
                node = first or await _choose(s, nodes, int(order.plan.get("ram_mb") or 0))
                if node is not None:
                    room = await allowances.hold(
                        s, user_id=user.id, node=node, plan_id=order.plan_id,
                        limits=dict(order.plan), until=None)
                    room.note = f"order {order.number}"
                    order.node_id, order.region = node.id, node.region
            except (pools.PoolError, allowances.AllowanceError):
                room = None
        order.paid_at = db.from_epoch(stamp)
        order.paid_minor = page.get("amount_total")
        order.tax_minor = totals.get("amount_tax")
        order.stripe_invoice_id = str(page.get("invoice") or "")[:64] or None
        agreed = int(order.list_minor) - int(order.discount_minor)
        before_tax = int(order.paid_minor or 0) - (0 if order.tax_inclusive
                                                    else int(order.tax_minor or 0))
        odd = before_tax != agreed
        made, brought = None, None
        if cust is not None:
            made = Subscription(
                customer_id=cust.id, plan_id=order.plan_id, region=order.region,
                status="active" if room is not None else "failed",
                stripe_subscription_id=sub_id[:64], stripe_status=str(sub.get("status"))[:24],
                current_period_end=db.from_epoch(paid_until),
                cancel_at_period_end=bool(sub.get("cancel_at_period_end")),
                mode=order.mode, order_id=order.id, price_id=order.price_id,
                allowance_id=room.id if room is not None else None)
            s.add(made)
        if room is not None and order.bring_back and order.user_id is not None:
            # Ordered to bring a kept server back: it moves into this room,
            # if it still can (its time not up, on this machine).
            await s.flush()
            brought = await billing.bring_back(
                s, room, order.bring_back, user_id=order.user_id,
                sub_id=made.id if made is not None else None)
            if brought is None:
                order.note = "its server could not be brought back: the room is empty"
        if room is not None:
            order.state, order.allowance_id, order.closed_at = "paid", room.id, None
            if odd or not order.note:
                order.note = (f"Stripe charged {before_tax} before tax where {agreed} "
                              "was agreed" if odd else "")
            if coupon is not None:
                coupon.redeemed = int(coupon.redeemed or 0) + 1
            if user is not None and user.email:
                subject, body_ = accounts._mail(
                    texts, "order", order=order.number,
                    plan=str(order.plan.get("name") or ""), signin=signin)
                await mail.queue(s, to=user.email, subject=subject, body=body_,
                                 kind="order")
        else:
            failed = True
            order.state, order.closed_at = "setup_failed", db.from_epoch(stamp)
            order.allowance_id = None
            order.note = f"{taxes.REFUSED} ({billing_country})" if refuse \
                else "paid, and no machine had room for it"
            s.add(Refund(mode=order.mode, order_id=order.id, reason="setup_failed",
                         currency=order.currency, state="due", attempts=0, note=""))
    mail.kick()
    if failed:
        await auth.audit(actor="stripe", action="orders.alert", ok=False,
                         detail=f"order {number} was PAID with a billing address in "
                                f"{billing_country}, a country not sold to: no server is "
                                "made and it is being refunded in full." if refuse else
                                f"order {number} was PAID and could not be set up: no "
                                "machine had room. It is being refunded in full.",
                         door=surfaces.CONSOLE)
        await _refund(order_id)
        return "setup_failed"
    if brought:
        await billing.tell_machine(brought)
    await auth.audit(actor="stripe", action="orders.paid", server_id=brought or "",
                     detail=f"order {number} ({mode}) was paid; its room is the "
                            "customer's" + (" (the hold had lapsed; room was found "
                                            "again)" if late else "")
                            + (", and the server it was ordered for is back in it"
                               if brought else ""),
                     door=surfaces.CONSOLE)
    if odd:
        await auth.audit(actor="stripe", action="orders.alert", ok=False,
                         detail=f"order {number}: Stripe charged {before_tax} before tax "
                                f"where {agreed} was agreed", door=surfaces.CONSOLE)
    return "paid"


# --- money going back -----------------------------------------------------------------


async def _refund(order_id: int) -> str:
    """Make a refund that is due for this order happen at Stripe: end the
    subscription, then credit the invoice in full, which carries the money
    back. Returns the refund's state. Asked again, it does nothing twice:
    ending an ended subscription is "already so", and the credit note
    carries a once-only key."""
    async with db.session() as s:
        row = (await s.execute(select(Refund, Order).join(Order, Order.id == Refund.order_id)
                               .where(Refund.order_id == int(order_id),
                                      Refund.reason == "setup_failed",
                                      Refund.state == "due")
                               .order_by(Refund.id))).first()
        if row is None:
            return "none"
        refund, order = row
        refund_id, mode, number = refund.id, order.mode, order.number
        invoice_id, plan_name = order.stripe_invoice_id, str(order.plan.get("name") or "")
        # Refused for where it was paid from, rather than for want of room.
        country = order.billing_country if (order.note or "").startswith(taxes.REFUSED) \
            else None
        sub = (await s.execute(select(Subscription).where(
            Subscription.order_id == order.id))).scalars().first()
        sub_id = sub.stripe_subscription_id if sub is not None else None
        user = await s.get(User, order.user_id) if order.user_id is not None else None
        email = user.email if user is not None else None
    kind = "order_country" if country else "order_failed"
    texts = await accounts._texts(kind)
    try:
        if sub_id:
            path = f"/v1/subscriptions/{stripeapi.ident(sub_id)}"
            try:
                await stripeapi.call(mode, "DELETE", path,
                                     {"invoice_now": False, "prorate": False})
            except StripeError as e:
                if e.kind != "invalid":
                    raise
                if (await stripeapi.get(mode, path)).get("status") != "canceled":
                    raise
        amount, note_id = 0, None
        if invoice_id:
            invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
            amount = int(invoice.get("amount_paid") or 0)
            if amount > 0:
                made = await stripeapi.post(
                    mode, "/v1/credit_notes",
                    {"invoice": invoice_id, "amount": amount, "refund_amount": amount,
                     "reason": "order_change",
                     "memo": f"Order {number}: we do not sell to {country} yet."
                     if country else f"Order {number} could not be set up.",
                     "metadata": {"blessforge_order": number}},
                    once=f"bf:{mode}:refund:{refund_id}")
                note_id = str(made.get("id") or "")[:64] or None
    except StripeError as e:
        async with db.session() as s:
            refund = await _lock(s, Refund, refund_id)
            refund.attempts = int(refund.attempts or 0) + 1
            refund.note = stripeapi.scrub(f"{e.kind}: {e}")[:300]
            tries = refund.attempts
        log.warning("the refund of order %s could not be made: %s", number, e.kind)
        if tries == REFUND_ALERT_TRIES:
            await auth.audit(actor="blessforge", action="orders.alert", ok=False,
                             detail=f"order {number}: its refund has not gone through "
                                    f"after {tries} tries ({e.kind}). It is tried again "
                                    "every minute; look at it in Stripe.",
                             door=surfaces.CONSOLE)
        return "due"
    async with db.session() as s:
        refund = await _lock(s, Refund, refund_id)
        if refund.state != "due":
            return refund.state
        order = await _lock(s, Order, order_id)
        refund.state, refund.done_at = "done", _utcnow()
        refund.amount_minor, refund.credit_note_id, refund.note = amount, note_id, ""
        order.state, currency = "refunded", order.currency
        for sub in (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalars().all():
            sub.status, sub.stripe_status = "cancelled", "canceled"
        if email:
            subject, body_ = accounts._mail(texts, kind, order=number, plan=plan_name,
                                            **({"country": country} if country else {}))
            await mail.queue(s, to=email, subject=subject, body=body_, kind=kind)
    mail.kick()
    await auth.audit(actor="blessforge", action="orders.refund",
                     detail=f"order {number}: refunded in full ({amount} {currency})"
                            " and its subscription ended, because "
                            + (f"it was paid from {country}, a country not sold to"
                               if country else "it could not be set up"),
                     door=surfaces.CONSOLE)
    return "done"


# --- when Stripe tells us -------------------------------------------------------------


@paynotices.on("checkout.session.completed", "checkout.session.expired",
               "checkout.session.async_payment_succeeded",
               "checkout.session.async_payment_failed")
async def _page_notice(notice: paynotices.Notice) -> str:
    """Something happened to a payment page. Which order it is for is read
    from the notice; what happened is read from Stripe."""
    obj = notice.object
    number = str(obj.get("client_reference_id") or "")
    async with db.session() as s:
        order = (await s.execute(select(Order).where(
            Order.mode == notice.mode,
            Order.checkout_session_id == notice.object_id))).scalar_one_or_none()
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        if order is None and number and meta.get("blessforge_order") == number:
            # Paid before the page's number was written down here.
            order = (await s.execute(select(Order).where(
                Order.mode == notice.mode, Order.number == number[:24],
                Order.checkout_session_id.is_(None)))).scalar_one_or_none()
            if order is not None:
                order = await _lock(s, Order, order.id)
                if order.checkout_session_id is None:
                    order.checkout_session_id = notice.object_id[:128]
        if order is None:
            raise paynotices.NotOurs("a payment page BlessForge did not make")
        order_id, number = order.id, order.number
    return f"order {number}: {await settle(order_id)}"


# --- the sweep ------------------------------------------------------------------------


async def _claim(stamp: float, limit: int = 20) -> list[int]:
    """Orders that need a look: unpaid ones whose time is up (or that never
    got a payment page), and failed ones whose refund is still due. Taking
    one moves its `checked_at`, so two processes do not both ask Stripe."""
    fresh = db.from_epoch(stamp - CHECK_EVERY)
    lapsed = db.from_epoch(stamp + HOLD_SLACK - 60)      # a minute after the page closes
    no_page = db.from_epoch(stamp - NO_PAGE_SECONDS)
    wanted = select(Order.id).where(
        or_(Order.checked_at.is_(None), Order.checked_at < fresh),
        or_(
            (Order.state == "awaiting_payment") & (Order.hold_until < lapsed),
            (Order.state == "awaiting_payment") & Order.checkout_session_id.is_(None)
            & (Order.created_at < no_page),
            (Order.state == "setup_failed") & Order.id.in_(
                select(Refund.order_id).where(Refund.state == "due",
                                              Refund.reason == "setup_failed")),
        )).order_by(Order.id).limit(limit)
    async with db.session() as s:
        if not (await s.execute(wanted.limit(1))).first():
            return []                   # nothing due: no lock is taken at all
    async with db.session() as s:
        if db.dialect() == "sqlite":
            await s.execute(text("UPDATE orders SET id = id WHERE id < 0"))
            ids = [i for (i,) in (await s.execute(wanted)).all()]
        else:
            ids = [i for (i,) in (await s.execute(
                wanted.with_for_update(skip_locked=True))).all()]
        for order in (await s.execute(select(Order).where(Order.id.in_(ids)))
                      ).scalars().all() if ids else []:
            order.checked_at = db.from_epoch(stamp)
        return ids


async def sweep(now: float | None = None) -> dict[str, int]:
    """One round: settle what is due. Never raises."""
    stamp = time.time() if now is None else now
    out = {"looked": 0, "failed": 0}
    try:
        ids = await _claim(stamp)
    except Exception as e:              # noqa: BLE001
        log.warning("orders could not be swept: %s", type(e).__name__)
        return out
    for order_id in ids:
        out["looked"] += 1
        try:
            await settle(order_id, now=stamp)
        except StripeError as e:
            out["failed"] += 1
            log.warning("order %s could not be settled: %s", order_id, e.kind)
        except Exception as e:          # noqa: BLE001
            out["failed"] += 1
            log.error("order %s could not be settled: %s", order_id, type(e).__name__)
    await _stuck(stamp)
    return out


_STUCK = "not settled an hour after its time to pay was up"


async def _stuck(stamp: float) -> None:
    """An order that is still not settled an hour after its time was up
    must not stay unnoticed: it is marked, and said once in the owner's
    log, whichever process sees it first."""
    numbers = []
    try:
        async with db.session() as s:
            ids = [i for (i,) in (await s.execute(select(Order.id).where(
                Order.state == "awaiting_payment", Order.note == "",
                Order.hold_until < db.from_epoch(stamp - STUCK_AFTER)).limit(20))).all()]
            for order_id in ids:
                order = await _lock(s, Order, order_id)
                if order.state == "awaiting_payment" and not order.note:
                    order.note = _STUCK
                    numbers.append(order.number)
    except Exception as e:              # noqa: BLE001
        log.warning("stuck orders could not be looked for: %s", type(e).__name__)
        return
    for number in numbers:
        await auth.audit(actor="blessforge", action="orders.alert", ok=False,
                         detail=f"order {number} is still not settled an hour after its "
                                "time to pay was up: Stripe could not be asked, or its "
                                "payment has not cleared. Its room is still kept.",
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
            log.warning("the order sweep failed: %s", type(e).__name__)
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), SWEEP_EVERY)
        except asyncio.TimeoutError:
            pass


# --- the owner's list -----------------------------------------------------------------


async def listing(*, state: Any = None, before: Any = None, limit: int = 50
                  ) -> dict[str, Any]:
    """Orders, newest first, for the owner: who, what, how much, and what
    became of each. `needs_you` marks the ones a person should look at."""
    query = select(Order, User.email, Allowance).outerjoin(User, User.id == Order.user_id) \
        .outerjoin(Allowance, Allowance.id == Order.allowance_id)
    if state in STATES:
        query = query.where(Order.state == state)
    if isinstance(before, int) and not isinstance(before, bool) and before > 0:
        query = query.where(Order.id < before)
    async with db.session() as s:
        rows = (await s.execute(query.order_by(Order.id.desc()).limit(limit + 1))).all()
        refunds: dict[int, Refund] = {}
        ids = [order.id for order, _email, _room in rows]
        for refund in (await s.execute(select(Refund).where(Refund.order_id.in_(ids))
                                       .order_by(Refund.id))).scalars().all() if ids else []:
            refunds[refund.order_id] = refund
        out = []
        for order, email, room in rows[:limit]:
            refund = refunds.get(order.id)
            out.append({
                **_view(order, room), "id": order.id, "email": email or "",
                "mode": order.mode, "note": order.note or "",
                "refund": None if refund is None else {
                    "state": refund.state, "amount_minor": refund.amount_minor,
                    "tries": int(refund.attempts or 0), "note": refund.note or ""},
                "needs_you": bool(order.state == "setup_failed" or (
                    order.state in ("awaiting_payment", "paid") and order.note))})
    return {"orders": out, "more": len(rows) > limit,
            "next": out[-1]["id"] if len(rows) > limit and out else None}
