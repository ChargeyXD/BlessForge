"""What is for sale, for how much, and what a coupon may take off.

Three things the owner edits at the config address, with no deploy:

PLANS. A plan is a size (memory, CPU, disk, backups) with a name. It can be
edited and retired at any time, because nobody holds "the plan": room given
by a plan remembers what the plan said THEN (`snapshot`, kept on the
allowance), so an edit reaches only what is given afterwards.

PRICES. A price is a row that is never edited. Changing what a plan costs
writes a NEW row and retires the one on offer (`set_price`); the old row
stays for good, with the day it stopped, because whoever bought at that
price keeps it until they are moved, and an invoice has to be able to say
what was agreed. One price is on offer per plan, currency and term.

COUPONS. A coupon takes a percentage or a fixed amount off, and a FLOOR
bounds every discount: `discount.floor_pct` (app/settings.py) is the lowest
share of the list price an order may be brought to. It is checked when a
coupon is made, and applied again whenever a price is worked out
(`after_discount`), with the floor as it is at that moment -- so raising
the floor later holds back coupons that already exist. What a coupon is
worth never changes after it is made; it can be switched off, limited and
dated.

Amounts are whole numbers of the currency's smallest unit (cents, paise;
yen have none). Nothing here talks to Stripe: that is checkout's job, and a
price's `stripe_price_id` is filled in there.

No number in this file is the business's: sizes, prices and the floor are
typed into the config address and live in the database.
"""
from __future__ import annotations

import re
import secrets as _random
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app import db
from app.db.models import (Allowance, Coupon, Order, Plan, PlanPrice, StripeRef,
                           Subscription, now as _utcnow)


class CatalogueError(Exception):
    """Something the owner is allowed to be told."""

    def __init__(self, message: str, status: int = 400, **body: Any):
        super().__init__(message)
        self.status = status
        self.body = body


# The currencies this build can show and charge: code -> (decimal places,
# the least Stripe takes as one charge, in the smallest unit). Only ones
# whose smallest unit is unambiguous; a currency with a special rule (ISK,
# HUF, TWD, UGX, the three-decimal ones) is left out until it is needed
# and handled on purpose. https://docs.stripe.com/currencies
CURRENCIES: dict[str, tuple[int, int]] = {
    "usd": (2, 50), "eur": (2, 50), "gbp": (2, 30), "inr": (2, 50), "aud": (2, 50),
    "cad": (2, 50), "nzd": (2, 50), "sgd": (2, 50), "hkd": (2, 400), "chf": (2, 50),
    "sek": (2, 300), "nok": (2, 300), "dkk": (2, 250), "pln": (2, 200), "czk": (2, 1500),
    "brl": (2, 50), "mxn": (2, 1000), "zar": (2, 50), "aed": (2, 200), "php": (2, 50),
    "myr": (2, 200), "thb": (2, 1000), "jpy": (0, 50), "krw": (0, 50),
}
# How long one payment covers, in months.
TERMS: dict[str, int] = {"month": 1, "quarter": 3, "year": 12}
MAX_AMOUNT = 99_999_999          # eight digits: the most a non-card payment carries

MIN_RAM_MB, MAX_RAM_MB = 1024, 256 * 1024      # as an allowance (app/allowances.py)
_BOUNDS = {"ram_mb": (MIN_RAM_MB, MAX_RAM_MB), "cpu_pct": (25, 6400),
           "disk_gb": (1, 4000), "backup_slots": (0, 100), "max_databases": (0, 100),
           "position": (0, 9999)}
_PLAN_CODE = re.compile(r"[a-z0-9][a-z0-9-]{1,30}")
_COUPON_CODE = re.compile(r"[A-Z0-9][A-Z0-9-]{2,31}")
_CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # no 0/O, 1/I
_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]")
KINDS = ("percent", "amount")
MAX_REDEMPTIONS = 1_000_000
MAX_COUPON_DAYS = 5 * 366
MAX_COUPON_PAYMENTS = 36         # past that, "every payment" is what is meant
PAST_PRICES_SHOWN = 50


# --- checking what was typed ------------------------------------------------------

def _line(value: Any, what: str, most: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise CatalogueError(f"{what} takes text.")
    text = " ".join(value.split())
    if _CONTROL.search(value.strip()) or len(text) > most:
        raise CatalogueError(f"{what} is one line of at most {most} characters.")
    if required and not text:
        raise CatalogueError(f"{what} cannot be empty.")
    return text


def _whole(value: Any, what: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CatalogueError(f"{what} takes a whole number.")
    if not lo <= value <= hi:
        raise CatalogueError(f"{what} has to be from {lo} to {hi}.")
    return value


_PLAN_WORDS = {"ram_mb": "Memory (MB)", "cpu_pct": "CPU (percent of one core)",
               "disk_gb": "Disk (GB)", "backup_slots": "Backups kept",
               "max_databases": "Databases", "position": "Place in the list"}


def _plan_fields(body: Any, *, creating: bool) -> dict[str, Any]:
    """The fields of a plan a request may set, checked. `code` only when
    creating: it is what a link or an invoice names the plan by."""
    if not isinstance(body, dict):
        raise CatalogueError("That is not a plan.")
    out: dict[str, Any] = {}
    if creating:
        code = body.get("code")
        if not isinstance(code, str) or not _PLAN_CODE.fullmatch(code.strip()):
            raise CatalogueError("A plan's code is 2 to 31 lower-case letters, digits "
                                 "and dashes, such as oak-4.")
        out["code"] = code.strip()
    elif "code" in body:
        raise CatalogueError("A plan's code is not changed once it exists.")
    if creating or "name" in body:
        out["name"] = _line(body.get("name"), "The name", 80, required=True)
    if "blurb" in body:
        out["blurb"] = _line(body.get("blurb"), "The line of text", 200)
    for key, (lo, hi) in _BOUNDS.items():
        if key in body or (creating and key in ("ram_mb", "disk_gb")):
            out[key] = _whole(body.get(key), _PLAN_WORDS[key], lo, hi)
    if "active" in body:
        if not isinstance(body["active"], bool):
            raise CatalogueError("On offer is a switch, on or off.")
        out["active"] = body["active"]
    known = {"code", "name", "blurb", "active", *_BOUNDS}
    extra = sorted(set(map(str, body)) - known)
    if extra:
        raise CatalogueError(f"A plan has no {', '.join(extra)}.")
    if not out:
        raise CatalogueError("Nothing to change.")
    return out


def snapshot(plan: Plan) -> dict[str, Any]:
    """What a plan says now, to be kept with room given by it."""
    return {"code": plan.code, "name": plan.name, "ram_mb": int(plan.ram_mb),
            "cpu_pct": int(plan.cpu_pct), "disk_gb": int(plan.disk_gb),
            "backup_slots": int(plan.backup_slots),
            "max_databases": int(plan.max_databases)}


def _currency(value: Any) -> str:
    code = value.strip().lower() if isinstance(value, str) else ""
    if code not in CURRENCIES:
        raise CatalogueError("That is not a currency BlessForge can charge in yet. It "
                             "knows: " + ", ".join(sorted(c.upper() for c in CURRENCIES))
                             + ".")
    return code


def _amount(value: Any, currency: str, what: str = "The price") -> int:
    least = CURRENCIES[currency][1]
    if isinstance(value, bool) or not isinstance(value, int):
        raise CatalogueError(f"{what} is a whole number of the currency's smallest unit.")
    if value < least:
        raise CatalogueError(f"{what} is too small: the least that can be charged in "
                             f"{currency.upper()} is {least} of its smallest unit.")
    if value > MAX_AMOUNT:
        raise CatalogueError(f"{what} is more than a payment can carry.")
    return value


# --- the floor ----------------------------------------------------------------------

def floor_minor(list_minor: int, floor_pct: int) -> int:
    """The least an order with this list price may come to. Rounded up: the
    floor is a promise to the business, so a fraction goes its way."""
    return -(-int(list_minor) * int(floor_pct) // 100)


def after_discount(list_minor: int, *, kind: str, value: int, floor_pct: int) -> dict[str, Any]:
    """What is paid for something of this list price with this discount,
    never below the floor. `held_back` says the floor took some of the
    discount away. A percentage is rounded in the business's favour."""
    list_minor, value = int(list_minor), int(value)
    if kind == "percent":
        wanted = list_minor * max(0, min(100, value)) // 100
    elif kind == "amount":
        wanted = max(0, min(value, list_minor))
    else:
        raise CatalogueError("No such kind of discount.")
    least = floor_minor(list_minor, floor_pct)
    pay = max(list_minor - wanted, least)
    return {"pay_minor": pay, "off_minor": list_minor - pay,
            "held_back": list_minor - wanted < least}


def most_percent_off(floor_pct: int) -> int:
    return 100 - int(floor_pct)


async def selling() -> dict[str, Any]:
    """Whether anything can be bought right now, and if not, why:
    `{"open", "why"}`, with why "" or "closed" or "maintenance". Read
    straight from the database: this is a decision about money."""
    from app import settings
    if await settings.get("maintenance.on"):
        return {"open": False, "why": "maintenance"}
    if not await settings.get("checkout.open"):
        return {"open": False, "why": "closed"}
    return {"open": True, "why": ""}


# --- plans --------------------------------------------------------------------------

def _price_view(row: PlanPrice, sold: dict[int, set[str]] | None = None) -> dict[str, Any]:
    modes = (sold or {}).get(row.id, set())
    return {"id": row.id, "currency": row.currency, "term": row.term,
            "amount_minor": int(row.amount_minor), "decimals": CURRENCIES.get(
                row.currency, (2, 0))[0],
            "on_offer": bool(row.active) and row.retired_at is None,
            "since": db.epoch(row.created_at), "retired": db.epoch(row.retired_at),
            # Whether a copy of it has been made at Stripe, which happens the
            # first time it is sold there, and in which of Stripe's worlds.
            "in_stripe": bool(modes),
            "stripe": {"test": "test" in modes, "live": "live" in modes}}


async def _sold(s) -> dict[int, set[str]]:
    """{price id: the modes it has a copy at Stripe in} (app/orders.py makes
    the copy, keyed "<price id>:in" or ":ex" by how tax is shown)."""
    out: dict[int, set[str]] = {}
    for mode, local in (await s.execute(select(StripeRef.mode, StripeRef.local_id).where(
            StripeRef.kind == "price"))).all():
        head = str(local).split(":", 1)[0]
        if head.isdigit():
            out.setdefault(int(head), set()).add(mode)
    return out


def _plan_view(plan: Plan, prices: list[PlanPrice], holders: int = 0,
               subscribers: int = 0, sold: dict[int, set[str]] | None = None
               ) -> dict[str, Any]:
    on = sorted((p for p in prices if p.active and p.retired_at is None),
                key=lambda p: (p.currency, TERMS.get(p.term, 99)))
    past = sorted((p for p in prices if not (p.active and p.retired_at is None)),
                  key=lambda p: -(db.epoch(p.retired_at) or db.epoch(p.created_at) or 0))
    return {"id": plan.id, **snapshot(plan), "blurb": plan.blurb or "",
            "position": int(plan.position or 0), "active": bool(plan.active),
            "prices": [_price_view(p, sold) for p in on],
            "past_prices": [_price_view(p, sold) for p in past[:PAST_PRICES_SHOWN]],
            "holders": holders, "subscribers": subscribers}


async def plans() -> list[dict[str, Any]]:
    """Every plan, on offer or retired, with its prices and how many hold it."""
    async with db.session() as s:
        rows = (await s.execute(select(Plan).order_by(Plan.position, Plan.id))).scalars().all()
        prices: dict[int, list[PlanPrice]] = {}
        for p in (await s.execute(select(PlanPrice))).scalars().all():
            prices.setdefault(p.plan_id, []).append(p)
        holders = dict((await s.execute(
            select(Allowance.plan_id, func.count(Allowance.id))
            .where(Allowance.plan_id.is_not(None), Allowance.revoked_at.is_(None),
                   Allowance.hold_until.is_(None))
            .group_by(Allowance.plan_id))).all())
        subs = dict((await s.execute(
            select(Subscription.plan_id, func.count(Subscription.id))
            .group_by(Subscription.plan_id))).all())
        sold = await _sold(s)
        return [_plan_view(r, prices.get(r.id, []), int(holders.get(r.id, 0)),
                           int(subs.get(r.id, 0)), sold) for r in rows]


async def offered() -> list[dict[str, Any]]:
    """What a storefront shows: plans on offer that have a price on offer,
    in order, with nothing about who holds them or what they used to cost."""
    out = []
    for plan in await plans():
        if plan["active"] and plan["prices"]:
            out.append({k: plan[k] for k in ("code", "name", "blurb", "ram_mb", "cpu_pct",
                                             "disk_gb", "backup_slots", "max_databases")}
                       | {"prices": [{k: p[k] for k in ("currency", "term", "amount_minor",
                                                        "decimals")}
                                     for p in plan["prices"]]})
    return out


async def _held(s, model, key: int, *, lock: bool):
    """One row by its id; with `lock`, held for this transaction. On
    Postgres a row lock; on SQLite a write that changes nothing, which takes
    the database's write lock first (as app/pools.py does for a node)."""
    if lock and db.dialect() == "sqlite":
        await s.execute(text(f"UPDATE {model.__tablename__} SET id = id WHERE id = :id"),
                        {"id": key})
        return await s.get(model, key, populate_existing=True)
    return await s.get(model, key, with_for_update=lock, populate_existing=lock)


async def _one_plan(s, plan_id: Any, *, lock: bool = False) -> Plan:
    if isinstance(plan_id, bool):
        raise CatalogueError("No such plan.", 404)
    try:
        key = int(plan_id)
    except (TypeError, ValueError):
        raise CatalogueError("No such plan.", 404) from None
    row = await _held(s, Plan, key, lock=lock)
    if row is None:
        raise CatalogueError("No such plan.", 404)
    return row


async def _view_of(s, plan: Plan) -> dict[str, Any]:
    prices = (await s.execute(select(PlanPrice).where(
        PlanPrice.plan_id == plan.id))).scalars().all()
    holders = (await s.execute(select(func.count(Allowance.id)).where(
        Allowance.plan_id == plan.id, Allowance.revoked_at.is_(None),
        Allowance.hold_until.is_(None)))).scalar() or 0
    subs = (await s.execute(select(func.count(Subscription.id)).where(
        Subscription.plan_id == plan.id))).scalar() or 0
    return _plan_view(plan, list(prices), int(holders), int(subs), await _sold(s))


async def create_plan(body: Any) -> dict[str, Any]:
    fields = _plan_fields(body, creating=True)
    try:
        async with db.session() as s:
            row = Plan(**{"cpu_pct": 100, "backup_slots": 3, "max_databases": 0,
                          "blurb": "", "position": 0, "active": True, **fields})
            s.add(row)
            await s.flush()
            return await _view_of(s, row)
    except IntegrityError:
        raise CatalogueError("There is already a plan with that code.", 409) from None


async def update_plan(plan_id: Any, body: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Change a plan. Returns (what it said before, the plan now), the first
    holding only the fields that changed. Room already given by it is not
    touched: it holds its own copy."""
    fields = _plan_fields(body, creating=False)
    async with db.session() as s:
        row = await _one_plan(s, plan_id, lock=True)
        before = {k: getattr(row, k) for k, v in fields.items() if getattr(row, k) != v}
        for key in before:
            setattr(row, key, fields[key])
        await s.flush()
        return before, await _view_of(s, row)


async def delete_plan(plan_id: Any) -> dict[str, Any]:
    """Remove a plan nobody was ever sold or given. Anything else is
    retired instead (`active` off): its prices and its past stay."""
    async with db.session() as s:
        row = await _one_plan(s, plan_id, lock=True)
        view = await _view_of(s, row)
        used = (await s.execute(select(func.count(Allowance.id)).where(
            Allowance.plan_id == row.id))).scalar() or 0
        ordered = (await s.execute(select(func.count(Order.id)).where(
            Order.plan_id == row.id))).scalar() or 0
        if used or ordered or view["subscribers"]:
            raise CatalogueError(
                "Somebody holds, held or ordered this plan, so it stays on the "
                "books. Take it off offer instead.", 409, error="in_use")
        sold = await _sold(s)
        made = (await s.execute(select(func.count(StripeRef.id)).where(
            StripeRef.kind == "product", StripeRef.local_id == str(row.id)))).scalar() or 0
        for price in (await s.execute(select(PlanPrice).where(
                PlanPrice.plan_id == row.id))).scalars().all():
            if price.stripe_price_id or price.id in sold or made:
                raise CatalogueError(
                    "One of this plan's prices exists in Stripe, so it stays on the "
                    "books. Take it off offer instead.", 409, error="in_use")
            await s.delete(price)
        await s.flush()
        await s.delete(row)
        return view


# --- prices -------------------------------------------------------------------------

async def set_price(plan_id: Any, *, currency: Any, term: Any, amount_minor: Any) -> dict[str, Any]:
    """Say what a plan costs in one currency for one term, from now on.

    Never an edit: the price on offer is retired and a new row is written.
    Returns {"price", "replaced", "plan"}; `price` is None when the amount
    is what is already on offer (nothing changes).
    """
    currency = _currency(currency)
    if term not in TERMS:
        raise CatalogueError("A term is one of: " + ", ".join(TERMS) + ".")
    amount = _amount(amount_minor, currency)
    async with db.session() as s:
        # The plan's row is the lock: two changes to one plan's prices at
        # the same moment happen one after the other.
        plan = await _one_plan(s, plan_id, lock=True)
        current = (await s.execute(select(PlanPrice).where(
            PlanPrice.plan_id == plan.id, PlanPrice.currency == currency,
            PlanPrice.term == term, PlanPrice.active.is_(True),
            PlanPrice.retired_at.is_(None)))).scalars().all()
        if len(current) == 1 and int(current[0].amount_minor) == amount:
            return {"price": None, "replaced": None, "plan": await _view_of(s, plan)}
        now = _utcnow()
        for old in current:
            old.active = False
            old.retired_at = now
        new = PlanPrice(plan_id=plan.id, currency=currency, term=term,
                        amount_minor=amount, active=True)
        s.add(new)
        await s.flush()
        return {"price": _price_view(new),
                "replaced": _price_view(current[0]) if current else None,
                "plan": await _view_of(s, plan)}


async def retire_price(price_id: Any) -> dict[str, Any]:
    """Stop offering a price, with nothing in its place. The row stays."""
    try:
        key = int(price_id)
    except (TypeError, ValueError):
        raise CatalogueError("No such price.", 404) from None
    async with db.session() as s:
        found = await s.get(PlanPrice, key)
        if found is None:
            raise CatalogueError("No such price.", 404)
        # The plan's row is the lock for its prices, here as in set_price.
        plan = await _one_plan(s, found.plan_id, lock=True)
        row = await s.get(PlanPrice, key, populate_existing=True)
        if row is None or not row.active or row.retired_at is not None:
            raise CatalogueError("That price is not on offer.", 409)
        row.active = False
        row.retired_at = _utcnow()
        await s.flush()
        return {"price": _price_view(row), "plan": await _view_of(s, plan)}


# --- coupons ------------------------------------------------------------------------

def new_code(length: int = 10) -> str:
    """A coupon code nobody will guess, in letters that are not mistaken
    for each other."""
    return "".join(_random.choice(_CODE_LETTERS) for _ in range(length))


def coupon_state(row: Coupon, now: float) -> str:
    """on, off, expired or used_up: why a coupon does or does not work."""
    if not row.active:
        return "off"
    if row.expires_at is not None and (db.epoch(row.expires_at) or 0) <= now:
        return "expired"
    if row.max_redemptions is not None and int(row.redeemed or 0) >= int(row.max_redemptions):
        return "used_up"
    return "on"


async def _on_offer(s) -> dict[str, list[int]]:
    """Every price that can be bought right now, by currency."""
    rows = (await s.execute(
        select(PlanPrice.currency, PlanPrice.amount_minor)
        .join(Plan, Plan.id == PlanPrice.plan_id)
        .where(PlanPrice.active.is_(True), PlanPrice.retired_at.is_(None),
               Plan.active.is_(True)))).all()
    listed: dict[str, list[int]] = {}
    for currency, amount in rows:
        listed.setdefault(currency, []).append(int(amount))
    return listed


def _coupon_view(row: Coupon, *, now: float, floor_pct: int,
                 listed: dict[str, list[int]] | None = None) -> dict[str, Any]:
    """`listed` (see `_on_offer`) lets an amount coupon be judged too: what
    it takes off depends on the prices it can come off."""
    held = row.kind == "percent" and int(row.value) > most_percent_off(floor_pct)
    no_price = False
    if row.kind == "amount" and listed is not None:
        prices = listed.get(row.currency or "", [])
        no_price = not prices
        held = bool(prices) and all(
            after_discount(p, kind="amount", value=int(row.value),
                           floor_pct=floor_pct)["held_back"] for p in prices)
    return {"id": row.id, "code": row.code, "kind": row.kind, "value": int(row.value),
            "currency": row.currency, "decimals": CURRENCIES.get(row.currency or "", (2, 0))[0],
            "max_redemptions": row.max_redemptions, "redeemed": int(row.redeemed or 0),
            "expires": db.epoch(row.expires_at), "active": bool(row.active),
            "note": row.note or "", "created": db.epoch(row.created_at),
            # How many payments it comes off: 1 the first only, 0 every one.
            "payments": int(row.payments if row.payments is not None else 1),
            "state": coupon_state(row, now),
            # The floor was raised, or the prices changed, since this was
            # made: it takes off less than it says, wherever it is used.
            "held_back": held,
            # An amount with nothing on offer in its currency: there is no
            # price it could come off.
            "no_price": no_price}


async def coupons(*, floor_pct: int, now: float) -> list[dict[str, Any]]:
    async with db.session() as s:
        rows = (await s.execute(select(Coupon).order_by(Coupon.id.desc()))).scalars().all()
        listed = await _on_offer(s)
        return [_coupon_view(r, now=now, floor_pct=floor_pct, listed=listed) for r in rows]


def _limits(body: dict, *, now: float, redeemed: int = 0) -> dict[str, Any]:
    """The parts of a coupon that may change after it is made."""
    out: dict[str, Any] = {}
    if "note" in body:
        out["note"] = _line(body["note"], "The note", 200)
    if "active" in body:
        if not isinstance(body["active"], bool):
            raise CatalogueError("In use is a switch, on or off.")
        out["active"] = body["active"]
    if "max_redemptions" in body:
        most = body["max_redemptions"]
        if most is not None:
            most = _whole(most, "The number of uses", 1, MAX_REDEMPTIONS)
            if most < redeemed:
                raise CatalogueError(f"It has already been used {redeemed} times.", 409)
        out["max_redemptions"] = most
    if "expires" in body:
        when = body["expires"]
        if when is not None:
            if isinstance(when, bool) or not isinstance(when, (int, float)):
                raise CatalogueError("The last day is a time, or nothing.")
            if not now < when <= now + MAX_COUPON_DAYS * 86400:
                raise CatalogueError("The last day is in the future, and within five "
                                     "years. To stop a coupon now, switch it off.")
        out["expires_at"] = db.from_epoch(when) if when is not None else None
    return out


async def create_coupon(body: Any, *, floor_pct: int, now: float) -> dict[str, Any]:
    """Make a coupon. Refused if it could take more off than the floor
    allows: a percentage past it, or an amount the floor would hold back on
    every price on offer in its currency."""
    if not isinstance(body, dict):
        raise CatalogueError("That is not a coupon.")
    extra = sorted(set(map(str, body)) - {"code", "kind", "value", "currency", "note",
                                           "active", "max_redemptions", "expires",
                                           "payments"})
    if extra:
        raise CatalogueError(f"A coupon has no {', '.join(extra)}.")
    code = body.get("code")
    if code in (None, ""):
        code = new_code()
    if not isinstance(code, str) or not _COUPON_CODE.fullmatch(code.strip().upper()):
        raise CatalogueError("A coupon's code is 3 to 32 letters, digits and dashes.")
    code = code.strip().upper()
    kind = body.get("kind")
    if kind not in KINDS:
        raise CatalogueError("A coupon takes a percentage or an amount off.")
    currency = None
    if kind == "percent":
        value = _whole(body.get("value"), "The percentage", 1, 100)
        if body.get("currency") not in (None, ""):
            raise CatalogueError("A percentage has no currency.")
        if value > most_percent_off(floor_pct):
            raise CatalogueError(
                f"No discount may bring a price below {floor_pct}% of what is listed, "
                f"so a coupon takes at most {most_percent_off(floor_pct)}% off.", 409,
                error="floor", floor_pct=floor_pct, most_percent=most_percent_off(floor_pct))
    else:
        currency = _currency(body.get("currency"))
        value = _amount(body.get("value"), currency, "The amount")
    payments = _whole(body.get("payments", 1), "The number of payments it comes off",
                      0, MAX_COUPON_PAYMENTS)
    fields = {"active": True, "note": "", "max_redemptions": None, "expires_at": None,
              "payments": payments, **_limits(body, now=now)}
    try:
        async with db.session() as s:
            if kind == "amount":
                listed = (await s.execute(
                    select(PlanPrice.amount_minor).join(Plan, Plan.id == PlanPrice.plan_id)
                    .where(PlanPrice.currency == currency, PlanPrice.active.is_(True),
                           PlanPrice.retired_at.is_(None), Plan.active.is_(True))
                )).scalars().all()
                if not listed:
                    raise CatalogueError(
                        f"Nothing is on offer in {currency.upper()}, so there is no "
                        "price this could come off.", 409, error="no_price")
                if all(after_discount(int(p), kind="amount", value=value,
                                      floor_pct=floor_pct)["held_back"] for p in listed):
                    most = max(int(p) - floor_minor(int(p), floor_pct) for p in listed)
                    raise CatalogueError(
                        f"No discount may bring a price below {floor_pct}% of what is "
                        f"listed. On every price on offer in {currency.upper()} that "
                        "would hold some of this back; the most that comes off in full "
                        f"is {most} of its smallest unit.", 409, error="floor",
                        floor_pct=floor_pct, most_minor=most)
            row = Coupon(code=code, kind=kind, value=value, currency=currency, redeemed=0,
                         **fields)
            s.add(row)
            await s.flush()
            return _coupon_view(row, now=now, floor_pct=floor_pct)
    except IntegrityError:
        raise CatalogueError("There is already a coupon with that code.", 409) from None


async def _one_coupon(s, coupon_id: Any) -> Coupon:
    try:
        key = int(coupon_id)
    except (TypeError, ValueError):
        raise CatalogueError("No such coupon.", 404) from None
    row = await _held(s, Coupon, key, lock=True)
    if row is None:
        raise CatalogueError("No such coupon.", 404)
    return row


async def update_coupon(coupon_id: Any, body: Any, *, floor_pct: int,
                        now: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """Switch a coupon on or off, limit it, date it, annotate it. What it
    is worth and what it is called do not change: make another one."""
    if not isinstance(body, dict):
        raise CatalogueError("That is not a change to a coupon.")
    fixed = sorted(set(map(str, body)) & {"code", "kind", "value", "currency", "payments"})
    if fixed:
        raise CatalogueError("What a coupon is called and what it is worth are not "
                             "changed once it exists. Switch it off and make another.")
    extra = sorted(set(map(str, body)) - {"note", "active", "max_redemptions", "expires"})
    if extra:
        raise CatalogueError(f"A coupon has no {', '.join(extra)}.")
    async with db.session() as s:
        row = await _one_coupon(s, coupon_id)
        fields = _limits(body, now=now, redeemed=int(row.redeemed or 0))
        if not fields:
            raise CatalogueError("Nothing to change.")
        before = {}
        for key, value in fields.items():
            old = getattr(row, key)
            same = (db.epoch(old) == db.epoch(value)) if key == "expires_at" else old == value
            if not same:
                before["expires" if key == "expires_at" else key] = (
                    db.epoch(old) if key == "expires_at" else old)
                setattr(row, key, value)
        await s.flush()
        return before, _coupon_view(row, now=now, floor_pct=floor_pct)


async def delete_coupon(coupon_id: Any, *, floor_pct: int, now: float) -> dict[str, Any]:
    """Remove a coupon nobody has used. A used one is switched off instead:
    an order that names it has to still find it."""
    async with db.session() as s:
        row = await _one_coupon(s, coupon_id)
        waiting = (await s.execute(select(func.count(Order.id)).where(
            Order.coupon_id == row.id, Order.state == "awaiting_payment"))).scalar() or 0
        if int(row.redeemed or 0) or row.stripe_promotion_code_id or waiting:
            raise CatalogueError("That coupon has been used, or an order that names it "
                                 "is being paid for, so it stays on the books. Switch "
                                 "it off instead.", 409, error="in_use")
        view = _coupon_view(row, now=now, floor_pct=floor_pct)
        await s.delete(row)
        return view
