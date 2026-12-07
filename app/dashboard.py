"""The dashboard address: what the business looks like right now, read only.

Every sold server's health, the memory sold and free on each machine,
revenue, the orders that could not be set up, and the alerts. Nothing here
writes: no route of the dashboard changes a row, a server or anything at
Stripe (the guard's rules say GET only, and dev/tools/test_dashboard.py
checks the books before and after). Consoles and file contents are not
here either; a sold server is reached by its customer at the console, and
by support under that customer's grant (step 7).

Who sees what (the design's "Accounts and what they see"):

  * the owner: everything;
  * an admin: the servers, the machines and the orders that failed, no
    money;
  * billing staff: revenue and the failed orders, no servers;
  * support staff: the servers' health, nothing about money or machines.

Alerts are shown to whoever sees what they are about (`ALERTS`). Revenue
is read from what billing keeps (app/billing.py's copies of Stripe's
invoices, the subscriptions, refunds and disputes), and `compare` puts a
month of it beside what Stripe's own lists say.
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import time
from typing import Any

from sqlalchemy import and_, func, or_, select

from app import db, engine, paynotices, pools, stripeapi, vault, wall
from app.db.models import (Allowance, AuditEntry, Dispute, InvoiceCopy, Node, Order, Plan,
                           PlanPrice, Refund, Server, ServerStat, Subscription, User,
                           WebhookEvent)
from app.stripeapi import StripeError

log = logging.getLogger("blessforge.dashboard")

DAY = 86400
# The sections, and the staff roles each is shown to besides the owner.
SECTIONS: dict[str, frozenset[str]] = {
    "servers": frozenset({"admin", "support"}),
    "machines": frozenset({"admin"}),
    "revenue": frozenset({"billing"}),
    "orders": frozenset({"admin", "billing"}),
}
# Each kind of alert: what it is about (the section that must be visible to
# see it) and what it is called. Machine alerts go with the servers too:
# support answering a customer wants to know their machine is down.
ALERTS: dict[str, tuple[tuple[str, ...], str]] = {
    "orders.alert": (("revenue", "orders"), "Order"),
    "billing.alert": (("revenue",), "Billing"),
    "tax.alert": (("revenue",), "Tax"),
    "agent.crash_loop": (("servers",), "Crash loop"),
    "agent.disk_full": (("servers",), "Disk full"),
    "agent.memory_restart": (("servers",), "Restarted before memory ran out"),
    "machines.alert": (("servers", "machines"), "Machine"),
    # Support (app/support.py, app/abuse.py): a new ticket is everybody's
    # who answers tickets, billing's included; a report of abuse is about a
    # server.
    "tickets.alert": (("servers", "revenue", "orders"), "Ticket"),
    "abuse.alert": (("servers",), "Abuse report"),
}
# Server events read back for the health list, and how far.
_EVENTS = ("agent.crash", "agent.crash_loop", "agent.disk_full", "agent.memory_restart")
EVENTS_BACK = 7 * DAY
READING_FRESH = 600                 # a reading older than this is not "now"
DISK_HIGH = 0.9                     # a server this full of its disk needs a look
# Busy with nobody on: the CPU near the server's own limit for half an hour
# and not one player in that time. Mining looks like this; so does a world
# being generated ahead of time, which is why it is a look and not an alert.
BUSY_CPU = 90.0
BUSY_WINDOW = 1800
BUSY_READINGS = 20                  # of the 30 minute readings, at least
ALERTS_BACK = 30 * DAY
ALERTS_SHOWN = 200
ORDERS_BACK = 90 * DAY
ORDERS_SHOWN = 100
TREND_MONTHS = 6
LIVING = ("active", "past_due")     # paying, or late and still running
# Bills that are a whole period of a plan (not a part-period top-up after
# an upgrade): what monthly recurring revenue is read from.
_WHOLE_BILLS = ("subscription_create", "subscription_cycle")
COMPARE_MOST = 2000                 # Stripe items read for one month, per list
COMPARE_EVERY = 30                  # seconds between one person's comparisons
_MONTH = re.compile(r"(20[2-9]\d)-(0[1-9]|1[0-2])")


class DashError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- who sees what -------------------------------------------------------------------


def sections_of(user: dict | None) -> list[str]:
    """The sections this account is shown, in order. Alerts are always
    there; which alerts depends on these."""
    if not user:
        return []
    if user.get("owner"):
        return list(SECTIONS)
    role = user.get("role")
    return [name for name, roles in SECTIONS.items() if role in roles]


def may(user: dict | None, section: str) -> bool:
    return section in sections_of(user)


def alert_kinds(user: dict | None) -> list[str]:
    """The alert actions this account is shown."""
    mine = set(sections_of(user))
    return [kind for kind, (about, _label) in ALERTS.items() if mine & set(about)]


# --- small things --------------------------------------------------------------------


def _ts(value: float) -> dt.datetime:
    return db.from_epoch(value)


def month_of(value: Any, now: float | None = None) -> tuple[str, float, float]:
    """A month as asked ("2026-11"), or this one: its name and its first
    and last second (UTC; Stripe's lists are filtered the same way)."""
    now = time.time() if now is None else now
    if value in (None, ""):
        today = dt.datetime.fromtimestamp(now, dt.timezone.utc)
        year, month = today.year, today.month
    else:
        found = _MONTH.fullmatch(str(value))
        if not found:
            raise DashError("A month is written as 2026-11.")
        year, month = int(found.group(1)), int(found.group(2))
    start = dt.datetime(year, month, 1, tzinfo=dt.timezone.utc)
    after = dt.datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=dt.timezone.utc)
    return f"{year:04d}-{month:02d}", start.timestamp(), after.timestamp()


def _months_before(name: str, count: int) -> list[str]:
    year, month = int(name[:4]), int(name[5:])
    out = []
    for _ in range(count):
        out.append(f"{year:04d}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return out[::-1]


def mode_of(value: Any, default: str) -> str:
    if value in (None, ""):
        return default
    if value not in ("test", "live"):
        raise DashError("The mode is test or live.")
    return str(value)


def _limit_mb(limits: dict | None) -> int | None:
    """A sold server's disk, in MB, as its plan gave it."""
    limits = limits or {}
    for key, times in (("disk_mb", 1), ("disk_gb", 1024)):
        value = limits.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value * times
    return None


def _cur(value: Any) -> str:
    return str(value or "").upper()[:3]


def _bucket(store: dict[str, dict[str, int]], currency: str) -> dict[str, int]:
    return store.setdefault(_cur(currency), {})


def _add(store: dict[str, dict[str, int]], currency: str, name: str, value: int = 1) -> None:
    box = _bucket(store, currency)
    box[name] = box.get(name, 0) + int(value or 0)


# --- what the machines say now --------------------------------------------------------


async def machines_now() -> dict[str, dict]:
    """Each machine's agent, asked at once (4 seconds at most); a machine
    that does not answer is left out."""
    import asyncio
    async with db.session() as s:
        ids = list((await s.execute(select(Node.id))).scalars().all())
    ids = [i for i in ids if engine.is_agent(i)]
    found = await asyncio.gather(*(engine.node_live(i, timeout=4) for i in ids))
    return {i: live for i, live in zip(ids, found) if live}


# --- sold servers' health -------------------------------------------------------------


def _state(server: Server, reading: dict | None, loop_at: float | None,
           answering: bool | None) -> str:
    if server.shelved_at is not None:
        return "kept"
    if server.suspended_at is not None:
        return "suspended"
    if server.status == "installing":
        return "installing"
    up = bool(reading and reading.get("up")) or server.status == "running"
    if not up and loop_at is not None and (
            db.epoch(server.updated_at) or 0) <= loop_at + 60:
        # It crash-looped and has not been started since.
        return "crash loop"
    if answering is False:
        return "machine not answering"
    return "running" if up else "stopped"


async def servers(*, now: float | None = None, live: dict[str, dict] | None = None
                  ) -> dict[str, Any]:
    """Every sold server: whose, which plan, where, its state, players, CPU,
    memory and disk, and what went wrong with it lately."""
    now = time.time() if now is None else now
    live = await machines_now() if live is None else live
    async with db.session() as s:
        found = (await s.execute(
            select(Server, User.email, Node.name)
            .outerjoin(User, User.id == Server.owner_id)
            .outerjoin(Node, Node.id == Server.node_id)
            .where(Server.kind == wall.SOLD)
            .order_by(Server.created_at, Server.uuid))).all()
        ids = [r[0].uuid for r in found]
        # The plan: the room the server is in names it; a KEPT server has no
        # room, and the subscription it was kept from does.
        plans: dict[str, str] = {}
        if ids:
            for sid, name in (await s.execute(
                    select(Allowance.server_id, Plan.name)
                    .join(Plan, Plan.id == Allowance.plan_id)
                    .where(Allowance.server_id.in_(ids), Allowance.revoked_at.is_(None)))
            ).all():
                plans[sid] = name
            for sid, name in (await s.execute(
                    select(Server.uuid, Plan.name)
                    .join(Subscription, Subscription.id == Server.subscription_id)
                    .join(Plan, Plan.id == Subscription.plan_id)
                    .where(Server.uuid.in_(ids)))).all():
                plans.setdefault(sid, name)
        rows = [(server, email, plans.get(server.uuid), node) for server, email, node in found]
        readings: dict[str, dict] = {}
        events: dict[str, list[tuple[str, float]]] = {}
        recent: dict[str, list[tuple[float, int]]] = {}
        if ids:
            for st in (await s.execute(
                    select(ServerStat).where(
                        ServerStat.server_id.in_(ids), ServerStat.res == 1,
                        ServerStat.at >= _ts(now - max(READING_FRESH, BUSY_WINDOW)))
                    .order_by(ServerStat.at))).scalars().all():
                if st.up and st.cpu is not None:
                    recent.setdefault(st.server_id, []).append(
                        (float(st.cpu), int(st.online or 0)))
                if (db.epoch(st.at) or 0) < now - READING_FRESH:
                    continue
                readings[st.server_id] = {
                    "at": db.epoch(st.at), "up": bool(st.up), "online": st.online,
                    "max_players": st.max_players,
                    "cpu": None if st.cpu is None else round(float(st.cpu), 1),
                    "mem": st.mem, "mem_limit": st.mem_limit}
            for target, action, at in (await s.execute(
                    select(AuditEntry.target, AuditEntry.action, AuditEntry.at).where(
                        AuditEntry.action.in_(_EVENTS), AuditEntry.target.in_(ids),
                        AuditEntry.at >= _ts(now - EVENTS_BACK))
                    .order_by(AuditEntry.at).limit(20000))).all():
                events.setdefault(target, []).append((action, db.epoch(at) or 0))
    out, counts = [], {"all": 0, "running": 0, "look": 0}
    for server, email, plan, node_name in rows:
        mine = events.get(server.uuid, [])
        reading = readings.get(server.uuid)

        def last(action: str) -> float | None:
            return max((at for a, at in mine if a == action), default=None)

        def day(action: str) -> int:
            return sum(1 for a, at in mine if a == action and at >= now - DAY)

        machine = live.get(server.node_id or "")
        answering = None if not server.node_id or not engine.is_agent(server.node_id) \
            else machine is not None
        used = (machine or {}).get("disks", {}).get(server.uuid)
        limit = _limit_mb(server.limits)
        loop_at = last("agent.crash_loop")
        state = _state(server, reading, loop_at, answering)
        why = []
        if loop_at is not None and loop_at >= now - DAY:
            why.append("crash loop today")
        if day("agent.crash"):
            why.append(f"{day('agent.crash')} crash(es) today")
        if last("agent.disk_full") is not None:
            why.append("its disk filled up this week")
        elif used is not None and limit and used >= limit * DISK_HIGH:
            why.append("its disk is nearly full")
        if day("agent.memory_restart"):
            why.append("restarted before its memory ran out")
        if answering is False:
            why.append("its machine is not answering")
        busy = recent.get(server.uuid, [])
        if len(busy) >= BUSY_READINGS and not any(on for _cpu, on in busy) \
                and sum(cpu for cpu, _on in busy) / len(busy) >= BUSY_CPU:
            why.append("busy with nobody on: its CPU near its limit for half an hour, "
                       "no players (could be mining)")
        counts["all"] += 1
        counts["running"] += state == "running"
        counts["look"] += bool(why)
        fresh = reading if reading and reading.get("up") else None
        out.append({
            "id": server.uuid, "name": server.name, "customer": email or "",
            "plan": plan or "", "machine": node_name or server.node_id or "",
            "state": state, "since": db.epoch(server.updated_at),
            "players": None if fresh is None else fresh["online"],
            "max_players": None if fresh is None else fresh["max_players"],
            "cpu": None if fresh is None else fresh["cpu"],
            "mem": None if fresh is None else fresh["mem"],
            "mem_limit": None if fresh is None else fresh["mem_limit"],
            "reading_at": None if reading is None else reading["at"],
            "disk_mb": used, "disk_limit_mb": limit,
            "crashes_today": day("agent.crash"), "crash_loop_at": loop_at,
            "disk_full_at": last("agent.disk_full"),
            "memory_restarts_today": day("agent.memory_restart"),
            "kept_until": db.epoch(server.kept_until),
            "look": why})
    # What needs a look first, then by name.
    out.sort(key=lambda r: (not r["look"], r["name"].lower()))
    return {"servers": out, "counts": counts, "at": now}


# --- machines ----------------------------------------------------------------------------


async def machines(*, live: dict[str, dict] | None = None,
                   now: float | None = None) -> dict[str, Any]:
    """Each machine: whether it answers, its memory as shared out (sold,
    held for orders being paid, free) and its disk."""
    now = time.time() if now is None else now
    live = await machines_now() if live is None else live
    shared = {m["node"]: m for m in await pools.overview(live)}
    async with db.session() as s:
        nodes = (await s.execute(select(Node).order_by(Node.created_at))).scalars().all()
        sold = dict((await s.execute(
            select(Server.node_id, func.count()).where(Server.kind == wall.SOLD)
            .group_by(Server.node_id))).all())
    out = []
    for node in nodes:
        split = shared.get(node.id) or {}
        here = live.get(node.id)
        agent = engine.is_agent(node.id)
        sold_pool = (split.get("pools") or {}).get(pools.COMMERCIAL) or {}
        house_pool = (split.get("pools") or {}).get(pools.HOUSE) or {}
        out.append({
            "id": node.id, "name": node.name or node.id, "region": node.region or "",
            "answering": (here is not None) if agent else None,
            "last_seen": db.epoch(node.last_seen_at),
            "shared": node.pools_set_at is not None,
            "total_mb": split.get("live_total_mb") or split.get("total_mb"),
            "sold": {"size_mb": sold_pool.get("size_mb", 0),
                     "allotted_mb": sold_pool.get("allotted_mb", 0),
                     "promised_mb": sold_pool.get("promised_mb", 0),
                     "free_mb": sold_pool.get("free_mb", 0),
                     "running_mb": sold_pool.get("running_mb", 0)},
            "house": {"size_mb": house_pool.get("size_mb", 0),
                      "allotted_mb": house_pool.get("allotted_mb", 0),
                      "running_mb": house_pool.get("running_mb", 0)},
            "servers_sold": int(sold.get(node.id) or 0),
            "disk_total_mb": (here or {}).get("disk_total_mb"),
            "disk_free_mb": (here or {}).get("disk_free_mb"),
            # How each server's disk limit is kept there (agent/quotas.py).
            "disk_limits": (here or {}).get("disk_limits")})
    return {"machines": out, "at": now}


# --- revenue ---------------------------------------------------------------------------


async def revenue(mode: str, month: Any = None, *, now: float | None = None
                  ) -> dict[str, Any]:
    """Revenue of one mode, per currency, from what billing keeps: as it
    stands NOW (who pays, monthly recurring revenue, who is late, what is
    disputed) and for one MONTH (bills paid, subscriptions begun and lost,
    failed payments, refunds), with the paid total of the months before.

    Monthly recurring revenue is each paying subscription's last whole bill
    before tax (its first, or its last renewal: never the part-period bill
    of an upgrade), over the months that bill covers; so a discount counts
    while it lasts and a new price counts from the bill it is first on.
    """
    now = time.time() if now is None else now
    name, start, after = month_of(month, now)
    since, until = _ts(start), _ts(after)
    held: dict[str, dict[str, int]] = {}        # now
    moved: dict[str, dict[str, int]] = {}       # in the month
    async with db.session() as s:
        # Paying now: active or late, and what each last billed for a period.
        subs = (await s.execute(
            select(Subscription.id, Subscription.status, Subscription.cancel_at_period_end,
                   PlanPrice.term, PlanPrice.currency, Order.term, Order.currency)
            .outerjoin(PlanPrice, PlanPrice.id == Subscription.price_id)
            .outerjoin(Order, Order.id == Subscription.order_id)
            .where(Subscription.mode == mode, Subscription.status.in_(LIVING)))).all()
        bills: dict[int, InvoiceCopy] = {}
        if subs:
            for bill in (await s.execute(
                    select(InvoiceCopy).where(
                        InvoiceCopy.mode == mode, InvoiceCopy.status == "paid",
                        InvoiceCopy.reason.in_(_WHOLE_BILLS),
                        InvoiceCopy.subscription_id.in_([x[0] for x in subs]))
                    .order_by(InvoiceCopy.issued_at, InvoiceCopy.id))).scalars().all():
                bills[bill.subscription_id] = bill
        from app.catalogue import TERMS
        for sub_id, status, ending, term, currency, order_term, order_currency in subs:
            currency = currency or order_currency or ""
            months = TERMS.get(term or order_term or "month", 1)
            bill = bills.get(sub_id)
            _add(held, currency, "paying")
            if bill is not None:
                _add(held, bill.currency, "mrr_minor", round(bill.before_tax_minor / months))
            if status == "past_due":
                _add(held, currency, "late")
            if ending:
                _add(held, currency, "ending")
        # Owed now by those who are late: their open bills.
        for currency, owed in (await s.execute(
                select(InvoiceCopy.currency,
                       func.sum(InvoiceCopy.total_minor - InvoiceCopy.paid_minor))
                .join(Subscription, Subscription.id == InvoiceCopy.subscription_id)
                .where(InvoiceCopy.mode == mode, InvoiceCopy.status == "open",
                       Subscription.status == "past_due")
                .group_by(InvoiceCopy.currency))).all():
            _add(held, currency, "owed_minor", owed or 0)
        for currency, count, amount in (await s.execute(
                select(Dispute.currency, func.count(), func.sum(Dispute.amount_minor))
                .where(Dispute.mode == mode, Dispute.kind == "dispute",
                       Dispute.closed_at.is_(None))
                .group_by(Dispute.currency))).all():
            _add(held, currency, "disputes_open", count)
            _add(held, currency, "disputed_minor", amount or 0)
        suspended = (await s.execute(
            select(func.count()).select_from(Subscription).where(
                Subscription.mode == mode, Subscription.status == "suspended"))).scalar_one()
        waiting = dict((await s.execute(
            select(Refund.state, func.count()).where(
                Refund.mode == mode, Refund.state.in_(("due", "failed")))
            .group_by(Refund.state))).all())
        # The month: bills paid, subscriptions begun and lost.
        for currency, count, paid, before, tax in (await s.execute(
                select(InvoiceCopy.currency, func.count(), func.sum(InvoiceCopy.paid_minor),
                       func.sum(InvoiceCopy.before_tax_minor), func.sum(InvoiceCopy.tax_minor))
                .where(InvoiceCopy.mode == mode, InvoiceCopy.status == "paid",
                       InvoiceCopy.paid_at >= since, InvoiceCopy.paid_at < until)
                .group_by(InvoiceCopy.currency))).all():
            _add(moved, currency, "bills", count)
            _add(moved, currency, "paid_minor", paid or 0)
            _add(moved, currency, "before_tax_minor", before or 0)
            _add(moved, currency, "tax_minor", tax or 0)
        for currency, count, amount in (await s.execute(
                select(Refund.currency, func.count(), func.sum(Refund.amount_minor))
                .where(Refund.mode == mode, Refund.state == "done",
                       Refund.done_at >= since, Refund.done_at < until)
                .group_by(Refund.currency))).all():
            _add(moved, currency, "refunds", count)
            _add(moved, currency, "refunded_minor", amount or 0)
        begun = (await s.execute(
            select(func.count()).select_from(Subscription).where(
                Subscription.mode == mode, Subscription.status.not_in(("failed", "pending")),
                Subscription.created_at >= since, Subscription.created_at < until))
        ).scalar_one()
        lost = dict((await s.execute(
            select(Subscription.unpaid_since.is_(None), func.count())
            .where(Subscription.mode == mode, Subscription.ended_at >= since,
                   Subscription.ended_at < until,
                   Subscription.status.in_(("cancelled", "ended", "ending")))
            .group_by(Subscription.unpaid_since.is_(None)))).all())
        failed = (await s.execute(
            select(func.count(), func.count(func.distinct(WebhookEvent.object_id)))
            .where(WebhookEvent.provider == paynotices.PROVIDER, WebhookEvent.mode == mode,
                   WebhookEvent.type == "invoice.payment_failed",
                   WebhookEvent.received_at >= since, WebhookEvent.received_at < until))
        ).one()
        disputes_new = (await s.execute(
            select(func.count()).select_from(Dispute).where(
                Dispute.mode == mode, Dispute.kind == "dispute",
                Dispute.opened_at >= since, Dispute.opened_at < until))).scalar_one()
        # The months before, for the trend: what was paid in each.
        trend_names = _months_before(name, TREND_MONTHS)
        _n, first, _a = month_of(trend_names[0])
        trend: dict[str, dict[str, int]] = {}
        for paid_at, currency, paid in (await s.execute(
                select(InvoiceCopy.paid_at, InvoiceCopy.currency, InvoiceCopy.paid_minor)
                .where(InvoiceCopy.mode == mode, InvoiceCopy.status == "paid",
                       InvoiceCopy.paid_at >= _ts(first), InvoiceCopy.paid_at < until))
        ).all():
            stamp = db.epoch(paid_at) or 0
            key = dt.datetime.fromtimestamp(stamp, dt.timezone.utc).strftime("%Y-%m")
            box = trend.setdefault(_cur(currency), {})
            box[key] = box.get(key, 0) + int(paid or 0)
    held.pop("", None)
    moved.pop("", None)
    return {"mode": mode, "month": name, "from": start, "until": after,
            "now": {"currencies": {c: held[c] for c in sorted(held)},
                    "suspended": suspended,
                    "refunds_due": int(waiting.get("due") or 0),
                    "refunds_failed": int(waiting.get("failed") or 0)},
            "in_month": {"currencies": {c: moved[c] for c in sorted(moved)},
                         "begun": begun, "cancelled": int(lost.get(True) or 0),
                         "lost_unpaid": int(lost.get(False) or 0),
                         "failed_payments": int(failed[0] or 0),
                         "failed_bills": int(failed[1] or 0),
                         "disputes_new": disputes_new},
            "trend": {"months": trend_names,
                      "paid": {c: [trend[c].get(m, 0) for m in trend_names]
                               for c in sorted(trend)}},
            "at": now}


# --- side by side with Stripe ----------------------------------------------------------

_compared: dict[Any, float] = {}


def _paid_at(invoice: dict[str, Any]) -> float | None:
    moved = invoice.get("status_transitions")
    paid = moved.get("paid_at") if isinstance(moved, dict) else None
    return float(paid) if isinstance(paid, (int, float)) and not isinstance(paid, bool) \
        else None


async def compare(mode: str, month: Any = None, *, who: Any = None,
                  now: float | None = None) -> dict[str, Any]:
    """A month of bills paid and money sent back, as billing has it and as
    Stripe's own lists have it, per currency, with each bill that is on
    one side only or for a different amount. Reads Stripe; changes
    nothing. One person may ask once every COMPARE_EVERY seconds."""
    from app import billing
    now = time.time() if now is None else now
    name, start, after = month_of(month, now)
    if who is not None:
        waited = now - _compared.get(who, 0)
        if waited < COMPARE_EVERY:
            raise DashError(f"Asked a moment ago. Try again in "
                            f"{int(COMPARE_EVERY - waited) + 1} seconds.", 429)
        _compared[who] = now
    result: dict[str, Any] = {"mode": mode, "month": name, "at": now}
    if not await vault.has(f"stripe.secret.{mode}"):
        return {**result, "stripe": "not connected"}
    since, until = _ts(start), _ts(after)
    async with db.session() as s:
        ours_ids = {i for (i,) in (await s.execute(
            select(Subscription.stripe_subscription_id).where(
                Subscription.mode == mode,
                Subscription.stripe_subscription_id.is_not(None)))).all()}
        here = {row.stripe_invoice_id: row for row in (await s.execute(
            select(InvoiceCopy).where(
                InvoiceCopy.mode == mode, InvoiceCopy.status == "paid",
                InvoiceCopy.paid_at >= since, InvoiceCopy.paid_at < until))).scalars().all()}
        refunded = (await s.execute(
            select(Refund.currency, func.count(), func.sum(Refund.amount_minor))
            .where(Refund.mode == mode, Refund.state == "done",
                   Refund.done_at >= since, Refund.done_at < until)
            .group_by(Refund.currency))).all()
    sums: dict[str, dict[str, int]] = {}
    for row in here.values():
        _add(sums, row.currency, "ours_bills")
        _add(sums, row.currency, "ours_paid_minor", row.paid_minor)
    for currency, count, amount in refunded:
        _add(sums, currency, "ours_refunds", count)
        _add(sums, currency, "ours_refunded_minor", amount or 0)
    theirs: dict[str, dict[str, Any]] = {}
    other, partly = 0, False
    try:
        # A bill paid this month may have been made weeks before (a retried
        # renewal), so the list reaches back further and is cut by when it
        # was PAID, as ours is.
        seen = 0
        async for invoice in stripeapi.each(
                mode, "/v1/invoices",
                {"status": "paid", "created": {"gte": int(start - 40 * DAY),
                                               "lte": int(after) - 1}}, most=COMPARE_MOST):
            seen += 1
            paid = _paid_at(invoice)
            if paid is None or not start <= paid < after:
                continue
            if billing._sub_of(invoice) not in ours_ids:
                other += 1
                continue
            theirs[str(invoice.get("id") or "")] = invoice
            _add(sums, invoice.get("currency"), "stripe_bills")
            _add(sums, invoice.get("currency"), "stripe_paid_minor",
                 int(invoice.get("amount_paid") or 0))
        partly = seen >= COMPARE_MOST
        seen = 0
        async for refund in stripeapi.each(
                mode, "/v1/refunds", {"created": {"gte": int(start), "lte": int(after) - 1}},
                most=COMPARE_MOST):
            seen += 1
            if refund.get("status") not in ("succeeded", "pending"):
                continue
            _add(sums, refund.get("currency"), "stripe_refunds")
            _add(sums, refund.get("currency"), "stripe_refunded_minor",
                 int(refund.get("amount") or 0))
        partly = partly or seen >= COMPARE_MOST
    except StripeError as e:
        log.warning("the dashboard could not read Stripe (%s): %s", mode, e.kind)
        return {**result, "stripe": f"could not be read ({e.kind})"}
    differ = []
    for ident, invoice in theirs.items():
        mine = here.get(ident)
        if mine is None:
            differ.append({"invoice": ident, "number": str(invoice.get("number") or ""),
                           "currency": _cur(invoice.get("currency")),
                           "stripe_minor": int(invoice.get("amount_paid") or 0),
                           "ours_minor": None, "why": "paid at Stripe, not here"})
        elif int(invoice.get("amount_paid") or 0) != mine.paid_minor:
            differ.append({"invoice": ident, "number": mine.number,
                           "currency": mine.currency,
                           "stripe_minor": int(invoice.get("amount_paid") or 0),
                           "ours_minor": mine.paid_minor, "why": "a different amount"})
    for ident, mine in here.items():
        if ident not in theirs:
            differ.append({"invoice": ident, "number": mine.number,
                           "currency": mine.currency, "stripe_minor": None,
                           "ours_minor": mine.paid_minor,
                           "why": "paid here, not in Stripe's list for the month"})
    currencies = {}
    for currency in sorted(c for c in sums if c):
        box = sums[currency]
        line = {k: int(box.get(k, 0)) for k in (
            "ours_bills", "ours_paid_minor", "stripe_bills", "stripe_paid_minor",
            "ours_refunds", "ours_refunded_minor", "stripe_refunds",
            "stripe_refunded_minor")}
        line["bills_match"] = (line["ours_bills"] == line["stripe_bills"]
                               and line["ours_paid_minor"] == line["stripe_paid_minor"])
        line["refunds_match"] = line["ours_refunded_minor"] == line["stripe_refunded_minor"]
        currencies[currency] = line
    return {**result, "stripe": "read in part" if partly else "read",
            "currencies": currencies, "differ": differ[:50], "differ_count": len(differ),
            "not_ours": other,
            "match": not differ and all(c["bills_match"] and c["refunds_match"]
                                        for c in currencies.values())}


# --- orders that could not be set up --------------------------------------------------


async def failed_orders(*, now: float | None = None, money: bool = False
                        ) -> dict[str, Any]:
    """Orders paid for that no server could be made for, newest first:
    when, whose, which plan, why, and where the refund is. Amounts only
    for someone who sees money."""
    now = time.time() if now is None else now
    async with db.session() as s:
        refunded_for_setup = select(Refund.order_id).where(Refund.reason == "setup_failed")
        rows = (await s.execute(
            select(Order, User.email).outerjoin(User, User.id == Order.user_id)
            .where(Order.created_at >= _ts(now - ORDERS_BACK),
                   or_(Order.state == "setup_failed",
                       and_(Order.state == "refunded", Order.id.in_(refunded_for_setup))))
            .order_by(Order.created_at.desc(), Order.id.desc()).limit(ORDERS_SHOWN))
        ).all()
        refunds = {}
        if rows:
            for refund in (await s.execute(
                    select(Refund).where(Refund.order_id.in_([o.id for o, _e in rows]))
                    .order_by(Refund.id))).scalars().all():
                refunds[refund.order_id] = refund
    out = []
    for order, email in rows:
        refund = refunds.get(order.id)
        line = {"number": order.number, "mode": order.mode, "state": order.state,
                "customer": email or "", "plan": str((order.plan or {}).get("name") or ""),
                "paid_at": db.epoch(order.paid_at), "closed_at": db.epoch(order.closed_at),
                "why": order.note,
                "refund": None if refund is None else refund.state}
        if money:
            line["paid_minor"] = order.paid_minor
            line["currency"] = order.currency
        out.append(line)
    return {"orders": out, "days": ORDERS_BACK // DAY, "at": now}


# --- alerts -----------------------------------------------------------------------------


async def alerts(user: dict, *, now: float | None = None) -> dict[str, Any]:
    """The alerts this account may see, newest first, from the last month.
    A server's event is a sold server's only (written at the console)."""
    now = time.time() if now is None else now
    kinds = alert_kinds(user)
    if not kinds:
        return {"alerts": [], "at": now}
    async with db.session() as s:
        rows = (await s.execute(
            select(AuditEntry, Server.name)
            .outerjoin(Server, Server.uuid == AuditEntry.target)
            .where(AuditEntry.action.in_(kinds), AuditEntry.at >= _ts(now - ALERTS_BACK),
                   or_(~AuditEntry.action.startswith("agent."),
                       AuditEntry.door == "console"))
            .order_by(AuditEntry.at.desc(), AuditEntry.id.desc()).limit(ALERTS_SHOWN))
        ).all()
    from app.staffalerts import words_of
    return {"alerts": [{"at": db.epoch(a.at), "kind": a.action,
                        "label": ALERTS[a.action][1], "about": ALERTS[a.action][0][0],
                        "server": name or "", "ok": bool(a.ok),
                        "detail": words_of(a.action, a.detail, name or "", leaving=False)}
                       for a, name in rows],
            "days": ALERTS_BACK // DAY, "at": now}


async def front(user: dict, *, now: float | None = None) -> dict[str, Any]:
    """The first screen: which sections this account has, and a count of
    what needs a look in each."""
    from app import staffalerts
    now = time.time() if now is None else now
    mine = sections_of(user)
    out: dict[str, Any] = {"sections": mine, "at": now}
    if user.get("owner"):
        out["alerts_to"] = await staffalerts.where_to()
    return out
