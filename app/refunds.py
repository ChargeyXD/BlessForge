"""Money going back: a first order's refund, a withdrawal, a refund by the
owner, one made at Stripe, a chargeback and a fraud warning.

The rules
---------
**A refund is a credit note.** Money goes back as a credit note against the
Stripe invoice that took it, with the refund on it, so the invoice record
and the tax record stay right (Stripe's own advice). One row of `refunds`
is one such credit note: written as `due`, in the same transaction as the
reason for it, with the amount decided then; then made at Stripe and
marked `done`. Asked again, nothing is made twice: the credit note carries
a once-only key and our row's number, and is looked for before one is
made. A row that Stripe keeps refusing is tried again every minute, and the
owner is told after a few tries.

**Never more than was paid, only back where it came from.** What can still
go back from an invoice is what was paid, less every refund Stripe already
has for that payment, however it was made. Stripe sends the refund to the
card or account that paid; nothing here can name another.

**Ending now is the customer's at once.** When a subscription ends with its
refund (a first order's refund, a withdrawal, the owner's "end now", a
fraud warning), it is ended HERE in the same transaction: its room goes
back to the pool and its server is stopped and kept with its files for the
time a suspended one is kept (app/billing.py `shelve`), then deleted like
any other. Stripe is asked to end it straight after; if Stripe cannot be
reached, that is what the row's next try does first, before any money moves.

**The first-order refund.** A customer's first paid order (in its mode),
once per customer, within the owner's window (`refunds.first_hours`): the
whole of what was paid goes back and the subscription ends.

**Withdrawal (the EU's 14-day rule).** A consumer can withdraw from any
order within 14 days of paying for it, with the two-step form the rule
prescribes: a statement (name, which contract, where the confirmation goes)
and "Confirm withdrawal". The statement is stored with its time and
confirmed by mail in the same transaction, whether or not Stripe can be
reached. What goes back follows the owner's choice (`refunds.withdrawal`):
everything, or what was paid less the share of the paid time already used.
The deduction is only made when the customer asked at the order for the
service to start at once (the "start-now" box); a withdrawal inside the
first-order window always gets everything back.

**The owner's refund, and one made at Stripe.** At config, with a fresh
code: any amount up to what is left of one invoice, with or without ending
the subscription. A refund made in Stripe's own dashboard is recorded from
its notice as "made outside BlessForge" and changes nothing else.

**A chargeback stops the server, and so does nothing else in here.** When a
customer's bank opens a formal dispute about one of a subscription's
payments, the server is suspended at once (it keeps its room, like a
missed payment), Stripe is told to stop charging it, and the account may
not order. An inquiry (the step before) only tells the owner. Won: the
server is back and the charging goes on. Lost: the subscription is ended at
Stripe and the deletion clock runs from that day, with its last warning.

**A fraud warning tells the owner, who decides.** A card network's early
warning is shown at config with "Refund and end": refunding before a
chargeback arrives avoids the chargeback and its fee.

Who decides what: the customer (first-order refund, withdrawal), the owner
(any refund, at the config address only), the bank (disputes); Stripe's
word is read back from Stripe, never taken from a notice's body.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import (accounts, allowances, auth, billing, catalogue, db, mail, mailtext,
                 paynotices, settings, stripeapi, surfaces, throttle)
from app.billing import BillingError
from app.db.models import (Allowance, AuditEntry, Consent, Customer, Dispute, InvoiceCopy,
                           Order, Refund, Server, Session, Subscription, User, Withdrawal,
                           now as _utcnow)
from app.stripeapi import StripeError

log = logging.getLogger("blessforge.refunds")

DAY = 86400
HOUR = 3600
WITHDRAWAL_DAYS = 14            # the law's, not the business's
ALERT_TRIES = 5                 # the owner is told once a refund has failed this often
NAME_MAX = 200
REASON_MAX = 200
SHOWN = 50

# The customer's own presses: a refund and a withdrawal each end something,
# so a few an hour is plenty.
MONEY_ACCOUNT = throttle.Limit("billing.money", free=6, window=3600)

# Where a dispute stands, in Stripe's words.
FORMAL = ("needs_response", "under_review", "appeal_needs_response", "appeal_under_review")
INQUIRY = ("warning_needs_response", "warning_under_review")
CLOSED = ("won", "lost", "warning_closed", "prevented")

# What the start-now box is called in an order's consents (app/orders.py).
START_NOW = "start-now"
DISPUTE_FLAG = "a payment was disputed with the bank"
FRAUD_FLAG = "a card network warned that a payment looked like fraud"

clock = time.time
_busy: dict[int, list] = {}         # refund id -> [its lock, how many want it]


# --- what was paid, and what is left of it ------------------------------------------------


@dataclass
class Paid:
    """One of a subscription's paid invoices: what it took, and what has
    gone back from it already (or is about to)."""
    invoice_id: str
    paid_minor: int
    back_minor: int
    paid_at: float | None
    currency: str

    @property
    def left(self) -> int:
        return max(0, self.paid_minor - self.back_minor)


def money(minor: int, currency: str) -> str:
    places = catalogue.CURRENCIES.get(currency, (2, 0))[0]
    return f"{currency.upper()} {int(minor) / 10 ** places:.{places}f}"


async def _gone_back(s, sub_id: int) -> dict[str, int]:
    """Per invoice, what our records say has gone back or is about to: a
    done refund's amount, a due one's asked amount."""
    rows = (await s.execute(select(Refund).where(
        Refund.subscription_id == int(sub_id), Refund.state.in_(("due", "done")),
        Refund.invoice_id.is_not(None)))).scalars().all()
    out: dict[str, int] = {}
    for r in rows:
        value = r.amount_minor if r.state == "done" else r.asked_minor
        out[r.invoice_id] = out.get(r.invoice_id, 0) + int(value or 0)
    return out


async def paid_of(s, sub: Subscription, order: Order | None) -> list[Paid]:
    """The subscription's paid invoices, oldest first, from our copies of
    them (app/billing.py); its order's own first invoice from the order if
    no copy has been made yet. What has gone back is the larger of what
    Stripe's credit notes say and what our own refund rows say: a refund
    made at Stripe without a credit note is only in the second."""
    copies = (await s.execute(select(InvoiceCopy).where(
        InvoiceCopy.mode == sub.mode, InvoiceCopy.subscription_id == sub.id,
        InvoiceCopy.status == "paid", InvoiceCopy.paid_minor > 0)
        .order_by(InvoiceCopy.paid_at, InvoiceCopy.id))).scalars().all()
    rows = await _gone_back(s, sub.id)
    out = [Paid(c.stripe_invoice_id, int(c.paid_minor),
                max(int(c.credited_minor or 0), rows.get(c.stripe_invoice_id, 0)),
                db.epoch(c.paid_at) or db.epoch(c.issued_at), c.currency.lower())
           for c in copies]
    first = order.stripe_invoice_id if order is not None else None
    if first and order.paid_minor and all(p.invoice_id != first for p in out):
        out.insert(0, Paid(first, int(order.paid_minor), rows.get(first, 0),
                           db.epoch(order.paid_at), order.currency.lower()))
    return out


def worked_out(paid: list[Paid], *, full: bool, end: float | None, stamp: float
               ) -> tuple[list[tuple[str, int]], str]:
    """What goes back from each invoice in a withdrawal, and how that was
    worked out, in words for the record. `full`: all that is left. Else
    each invoice gives back the share of its time not used yet: the time
    from when it was paid to `end` (the end of the paid period) is what it
    paid for, and what is deducted is rounded down, in the customer's
    favour."""
    if full or end is None:
        return [(p.invoice_id, p.left) for p in paid if p.left > 0], "everything paid"
    out, said = [], []
    for p in paid:
        if p.left <= 0:
            continue
        start = p.paid_at if p.paid_at is not None else stamp
        span = end - start
        used = 0.0 if span <= 0 else min(1.0, max(0.0, (stamp - start) / span))
        kept = math.floor(p.paid_minor * used)
        back = max(0, min(p.left, p.paid_minor - kept))
        out.append((p.invoice_id, back))
        said.append(f"{used * 100:.1f}% of the paid time used")
    return [(i, a) for i, a in out if a > 0], "less the time used: " + "; ".join(said)


# --- who may have what back -------------------------------------------------------------------


async def _first_order_used(s, user_id: int, mode: str) -> bool:
    return (await s.execute(select(Refund.id).join(Order, Order.id == Refund.order_id).where(
        Order.user_id == int(user_id), Order.mode == mode,
        Refund.reason == "first_order").limit(1))).first() is not None


async def _is_first(s, order: Order) -> bool:
    """Whether this is its customer's first order that was ever paid for,
    in its mode."""
    earlier = (await s.execute(select(Order.id).where(
        Order.user_id == order.user_id, Order.mode == order.mode, Order.id != order.id,
        Order.paid_at.is_not(None), Order.paid_at <= order.paid_at,
        Order.id < order.id).limit(1))).first()
    return earlier is None


def _living(sub: Subscription) -> bool:
    return sub.status in billing.LIVING and bool(sub.stripe_subscription_id) \
        and sub.disputed_at is None


async def offer(s, sub: Subscription, order: Order | None, user: User | None,
                cust: Customer | None, stamp: float, *, hours: int) -> dict[str, Any]:
    """What this subscription's customer can ask for back now: `refund`
    (the first order's, until when and how much) and `withdraw` (until
    when, and how much under today's rule). Empty when neither."""
    out: dict[str, Any] = {}
    if order is None or user is None or order.paid_at is None or not _living(sub):
        return out
    paid_at = db.epoch(order.paid_at)
    paid = await paid_of(s, sub, order)
    left = sum(p.left for p in paid)
    if hours > 0 and stamp <= paid_at + hours * HOUR and left > 0 \
            and await _is_first(s, order) \
            and not await _first_order_used(s, user.id, sub.mode):
        out["refund"] = {"until": paid_at + hours * HOUR, "amount_minor": left,
                         "currency": order.currency}
    consumer = not (cust is not None and cust.vat_id)
    done = (await s.execute(select(Withdrawal.id).where(
        Withdrawal.subscription_id == sub.id).limit(1))).first() is not None
    if consumer and not done and stamp <= paid_at + WITHDRAWAL_DAYS * DAY:
        out["withdraw"] = {"until": paid_at + WITHDRAWAL_DAYS * DAY,
                           "contract": order.number, "email": user.email or "",
                           "name": (cust.legal_name if cust is not None else "") or "",
                           "currency": order.currency}
    return out


async def _withdrawal_terms(s, sub: Subscription, order: Order, stamp: float, *,
                            rule: str, window: bool) -> tuple[str, list[tuple[str, int]], str,
                                                               list[Paid]]:
    """(rule, what goes back per invoice, how it was worked out, what was
    paid) for a withdrawal now."""
    started = (await s.execute(select(Consent.id).where(
        Consent.order_id == order.number, Consent.document == START_NOW).limit(1))
               ).first() is not None
    full = rule == "full" or window or not started
    paid = await paid_of(s, sub, order)
    amounts, worked = worked_out(paid, full=full, end=db.epoch(sub.current_period_end),
                                 stamp=stamp)
    if full and rule != "full":
        worked += (" (inside the first-order window)" if window
                   else " (the order did not ask to start at once)")
    return ("full" if full else "deduct"), amounts, worked, paid


async def offers(user_id: int, rows: list[Any], stamp: float) -> dict[int, dict[str, Any]]:
    """`offer` for each of a customer's subscriptions, for the console."""
    if not rows:
        return {}
    hours = int(await settings.peek("refunds.first_hours"))
    rule = str(await settings.peek("refunds.withdrawal"))
    out = {}
    async with db.session() as s:
        user = await s.get(User, int(user_id))
        cust = (await s.execute(select(Customer).where(
            Customer.user_id == int(user_id)))).scalar_one_or_none()
        for row in rows:
            found = await offer(s, row.sub, row.order, user, cust, stamp, hours=hours)
            if "withdraw" in found:
                kind, amounts, _, _ = await _withdrawal_terms(
                    s, row.sub, row.order, stamp, rule=rule, window="refund" in found)
                found["withdraw"].update(rule=kind,
                                         amount_minor=sum(a for _, a in amounts))
            out[row.sub.id] = found
    return out


# --- asking for it ---------------------------------------------------------------------------


def _clean_name(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text or len(text) > NAME_MAX or any(ord(c) < 32 for c in text):
        raise BillingError("Please give your name, as it should stand on the statement.",
                           400, "bad_name")
    return text


def _rows(s, sub: Subscription, order: Order, amounts: list[tuple[str, int]], *,
          reason: str, by: int | None, ends: bool, detail: str, currency: str
          ) -> list[Refund]:
    """The refund rows for these amounts, added to the session. A
    subscription that ends with nothing to give back still gets one row,
    of nothing: ending it at Stripe is that row's work."""
    made = [Refund(mode=sub.mode, order_id=order.id, subscription_id=sub.id,
                   invoice_id=invoice_id[:64], asked_minor=int(amount), reason=reason,
                   currency=currency, started_by=by, ends=ends, state="due", attempts=0,
                   note="", detail=detail[:300])
            for invoice_id, amount in amounts if amount > 0]
    if not made and ends:
        made = [Refund(mode=sub.mode, order_id=order.id, subscription_id=sub.id,
                       invoice_id=None, asked_minor=0, reason=reason, currency=currency,
                       started_by=by, ends=True, state="due", attempts=0, note="",
                       detail=detail[:300])]
    for r in made:
        s.add(r)
    return made


async def _ended_here(sub_id: int, server_id: str | None, stamp: float) -> None:
    """What follows a subscription ended in a transaction that has just
    committed: its server is told and stopped, and a change of its plan
    that was open goes (app/planchange.py)."""
    from app import planchange
    mail.kick()
    if server_id:
        await billing.tell_machine(server_id)
        await billing._stop(server_id, stamp)
    try:
        await planchange.follow(sub_id, None, stamp)
    except StripeError as e:
        log.warning("an open plan change of subscription %s could not be called off: %s",
                    sub_id, e.kind)


async def first_order(user: dict, number: Any, *, ip: str = "", now: float | None = None
                      ) -> dict[str, Any]:
    """The customer's own refund of their first order, inside the window:
    everything paid goes back and the subscription ends now. Returns the
    subscription as it is afterwards."""
    stamp = clock() if now is None else now
    hours = int(await settings.get("refunds.first_hours"))
    conf = await billing._timings()
    texts = await accounts._texts("refunded_ended")
    await billing._slow(MONEY_ACCOUNT, user, stamp)
    async with db.session() as s:
        row = await billing._mine_one(s, user["id"], number)
        sub = await billing._lock(s, Subscription, row.sub.id)
        order = await s.get(Order, sub.order_id) if sub.order_id is not None else None
        the_user = await s.get(User, int(user["id"]))
        cust = await s.get(Customer, sub.customer_id)
        found = await offer(s, sub, order, the_user, cust, stamp, hours=hours)
        if "refund" not in found:
            raise BillingError("This order can no longer be refunded here. If you are "
                               "within 14 days of paying, you can still withdraw from it.",
                               409, "not_refundable")
        paid = await paid_of(s, sub, order)
        amounts = [(p.invoice_id, p.left) for p in paid if p.left > 0]
        total = sum(a for _, a in amounts)
        made = _rows(s, sub, order, amounts, reason="first_order", by=the_user.id, ends=True,
                     detail="the first order's refund: everything paid",
                     currency=order.currency)
        about = await billing._about(s, sub, lock=True)
        until = stamp + conf["kept"] * DAY
        server_id = await billing.shelve(s, sub, about, stamp, until)
        await billing._send(s, texts, about, "refunded_ended",
                            amount=money(total, order.currency), delete=billing._day(until))
        await s.flush()
        ids, sub_id, number_ = [r.id for r in made], sub.id, order.number
    await _ended_here(sub_id, server_id, stamp)
    await auth.audit(actor=user.get("username") or "?", action="billing.refund",
                     server_id=server_id or "",
                     detail=f"order {number_}: refunded in full ({money(total, order.currency)}) "
                            "at its customer's request, inside the first-order window; it "
                            "has ended", ip=ip, door=surfaces.CONSOLE)
    await run(ids)
    return await _after(user, number_)


async def _after(user: dict, number: str) -> dict[str, Any]:
    async with db.session() as s:
        row = await billing._mine_one(s, user["id"], number)
    return billing._view(row)


def _statement(name: str, contract: str, plan: str, email: str, at: str) -> str:
    return (f"Withdrawal from contract, received {at}.\n"
            f"Name: {name}\nContract: order {contract} ({plan})\n"
            f"Confirmation to: {email}\n"
            "I withdraw from this contract.")


async def withdraw(user: dict, number: Any, body: Any, *, ip: str = "",
                   now: float | None = None) -> dict[str, Any]:
    """"Confirm withdrawal": the statement (`name`, `email`; the contract is
    the subscription pressed on) is stored with its time, the contract ends
    now, the confirmation is mailed, and what goes back is worked out under
    the owner's rule. Stripe is not needed for any of that: the money goes
    back right after, or at the next try."""
    stamp = clock() if now is None else now
    body = body if isinstance(body, dict) else {}
    name = _clean_name(body.get("name"))
    try:
        email = mail.normalise(body.get("email"))
    except mail.MailError:
        raise BillingError("That is not an email address.", 400, "bad_email") from None
    hours = int(await settings.get("refunds.first_hours"))
    rule = str(await settings.get("refunds.withdrawal"))
    conf = await billing._timings()
    texts = await accounts._texts("withdrawal")
    await billing._slow(MONEY_ACCOUNT, user, stamp)
    async with db.session() as s:
        row = await billing._mine_one(s, user["id"], number)
        sub = await billing._lock(s, Subscription, row.sub.id)
        order = await s.get(Order, sub.order_id) if sub.order_id is not None else None
        the_user = await s.get(User, int(user["id"]))
        cust = await s.get(Customer, sub.customer_id)
        found = await offer(s, sub, order, the_user, cust, stamp, hours=hours)
        if "withdraw" not in found:
            raise BillingError(
                "This contract cannot be withdrawn from here: the 14 days are over, it has "
                "already ended, or it was bought as a business. Please get in touch if you "
                "think that is wrong.", 409, "not_withdrawable")
        kind, amounts, worked, paid = await _withdrawal_terms(
            s, sub, order, stamp, rule=rule, window="refund" in found)
        total = sum(a for _, a in amounts)
        about = await billing._about(s, sub, lock=True)
        at = billing._day(stamp)
        statement = _statement(name, order.number, about.plan, email, at)
        s.add(Withdrawal(mode=sub.mode, subscription_id=sub.id, order_id=order.id,
                         user_id=the_user.id, name=name, contract=order.number, email=email,
                         statement=statement, received_at=db.from_epoch(stamp),
                         confirmed_at=db.from_epoch(stamp), rule=kind,
                         currency=order.currency,
                         paid_minor=sum(p.paid_minor for p in paid), refund_minor=total,
                         worked=worked[:300], ip=str(ip or "")[:64]))
        made = _rows(s, sub, order, amounts, reason="withdrawal", by=the_user.id, ends=True,
                     detail=f"withdrawal: {worked}", currency=order.currency)
        until = stamp + conf["kept"] * DAY
        server_id = await billing.shelve(s, sub, about, stamp, until)
        values = dict(order=order.number, plan=about.plan, name=name, contract=order.number,
                      email=email, received=at, amount=money(total, order.currency),
                      delete=billing._day(until),
                      signin=surfaces.origin(surfaces.CONSOLE) or "")
        subject, text = mailtext.render(texts["withdrawal"], brand=accounts.brand(), **values)
        for to in dict.fromkeys(a for a in (email, about.email) if a):
            await mail.queue(s, to=to, subject=subject, body=text, kind="withdrawal")
        await s.flush()
        ids, sub_id, number_ = [r.id for r in made], sub.id, order.number
    await _ended_here(sub_id, server_id, stamp)
    await auth.audit(actor=user.get("username") or "?", action="billing.withdrawal",
                     server_id=server_id or "",
                     detail=f"order {number_}: withdrawal received {at}; "
                            f"{money(total, order.currency)} goes back ({worked})",
                     ip=ip, door=surfaces.CONSOLE)
    await run(ids)
    return {"withdrawal": {"received_at": stamp, "email": email, "contract": number_,
                           "amount_minor": total, "currency": order.currency, "rule": kind},
            "subscription": await _after(user, number_)}


# --- the owner ------------------------------------------------------------------------------


async def _owners(s, sub_id: Any, *, lock: bool = False):
    if isinstance(sub_id, bool) or not isinstance(sub_id, int):
        raise BillingError("No such subscription.", 404, "not_found")
    sub = await (billing._lock(s, Subscription, sub_id) if lock
                 else s.get(Subscription, sub_id))
    if sub is None:
        raise BillingError("No such subscription.", 404, "not_found")
    order = await s.get(Order, sub.order_id) if sub.order_id is not None else None
    if order is None:
        raise BillingError("This subscription has no order on record, so nothing can be "
                           "refunded here. Use Stripe's dashboard.", 409, "no_order")
    return sub, order


def _refund_view(r: Refund) -> dict[str, Any]:
    return {"id": r.id, "reason": r.reason, "state": r.state, "invoice_id": r.invoice_id,
            "asked_minor": r.asked_minor, "amount_minor": r.amount_minor,
            "currency": r.currency, "ends": bool(r.ends), "detail": r.detail or "",
            "stripe_status": r.stripe_status or "", "note": r.note or "",
            "tries": int(r.attempts or 0), "created": db.epoch(r.created_at),
            "done": db.epoch(r.done_at)}


async def money_of(sub_id: Any) -> dict[str, Any]:
    """For the owner: a subscription's paid invoices with what is left of
    each, every refund of it, its withdrawal and its disputes."""
    async with db.session() as s:
        sub, order = await _owners(s, sub_id)
        paid = await paid_of(s, sub, order)
        refunds = (await s.execute(select(Refund).where(Refund.subscription_id == sub.id)
                                   .order_by(Refund.id.desc()))).scalars().all()
        gone = (await s.execute(select(Withdrawal).where(
            Withdrawal.subscription_id == sub.id))).scalar_one_or_none()
        fights = (await s.execute(select(Dispute).where(Dispute.subscription_id == sub.id)
                                  .order_by(Dispute.id.desc()))).scalars().all()
        decimals = catalogue.CURRENCIES.get(order.currency, (2, 0))[0]
        return {
            "id": sub.id, "order": order.number, "status": sub.status,
            "can_end": sub.status in billing.LIVING, "currency": order.currency,
            "decimals": decimals,
            "invoices": [{"invoice_id": p.invoice_id, "paid_minor": p.paid_minor,
                          "left_minor": p.left, "paid_at": p.paid_at} for p in paid],
            "refunds": [_refund_view(r) for r in refunds],
            "withdrawal": None if gone is None else {
                "received_at": db.epoch(gone.received_at), "name": gone.name,
                "email": gone.email, "rule": gone.rule, "refund_minor": gone.refund_minor,
                "worked": gone.worked, "statement": gone.statement},
            "disputes": [_dispute_view(d) for d in fights]}


async def by_owner(sub_id: Any, body: Any, *, actor: dict, now: float | None = None
                   ) -> dict[str, Any]:
    """The owner's refund: `amount_minor` (0 or more, never more than is
    left) of one paid invoice (`invoice_id`), and whether the subscription
    ends now with it (`end`). `reason` is kept with it."""
    stamp = clock() if now is None else now
    body = body if isinstance(body, dict) else {}
    amount, end = body.get("amount_minor"), body.get("end") is True
    invoice_id = str(body.get("invoice_id") or "")[:64]
    why = " ".join(str(body.get("reason") or "").split())[:REASON_MAX]
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
        raise BillingError("The amount is a whole number of the currency's smallest unit, "
                           "0 or more.", 400, "bad_amount")
    if amount == 0 and not end:
        raise BillingError("Nothing to do: no amount, and not ending it.", 400, "nothing")
    conf = await billing._timings()
    texts = await accounts._texts("refunded", "refunded_ended", "sub_lapsed")
    async with db.session() as s:
        sub, order = await _owners(s, sub_id, lock=True)
        if end and sub.status not in billing.LIVING:
            raise BillingError("It is not running, so there is nothing to end.", 409,
                               "not_running")
        amounts: list[tuple[str, int]] = []
        if amount:
            paid = {p.invoice_id: p for p in await paid_of(s, sub, order)}
            one = paid.get(invoice_id)
            if one is None:
                raise BillingError("That is not one of its paid invoices.", 400,
                                   "bad_invoice")
            if amount > one.left:
                raise BillingError(f"At most {money(one.left, order.currency)} is left to "
                                   "refund from that invoice.", 400, "too_much")
            amounts = [(invoice_id, amount)]
        made = _rows(s, sub, order, amounts, reason="owner",
                     by=actor.get("id") if isinstance(actor.get("id"), int) else None,
                     ends=end, detail=why or "by the owner", currency=order.currency)
        about = await billing._about(s, sub, lock=True)
        server_id, said = None, money(amount, order.currency)
        if end:
            until = stamp + conf["kept"] * DAY
            server_id = await billing.shelve(s, sub, about, stamp, until)
            if amount:
                await billing._send(s, texts, about, "refunded_ended", amount=said,
                                    delete=billing._day(until))
            else:
                await billing._send(s, texts, about, "sub_lapsed",
                                    delete=billing._day(until))
        else:
            await billing._send(s, texts, about, "refunded", amount=said)
        await s.flush()
        ids, sub_id_ = [r.id for r in made], sub.id
    if end:
        await _ended_here(sub_id_, server_id, stamp)
    else:
        mail.kick()
    await run(ids)
    return await money_of(sub_id_)


# --- making it so at Stripe ---------------------------------------------------------------


async def _payment_of(mode: str, invoice_id: str) -> str:
    """The payment that paid this invoice (Stripe's PaymentIntent), or ""."""
    found = await stripeapi.get(mode, "/v1/invoice_payments",
                                {"invoice": invoice_id, "status": "paid", "limit": 10})
    for one in found.get("data") or []:
        pay = one.get("payment") if isinstance(one, dict) else None
        if isinstance(pay, dict) and pay.get("type") == "payment_intent":
            return billing._id_of(pay.get("payment_intent"))
    return ""


async def _invoice_of(mode: str, payment_intent: str) -> str:
    """The invoice a payment paid, or ""."""
    if not payment_intent:
        return ""
    found = await stripeapi.get(mode, "/v1/invoice_payments", {
        "payment": {"type": "payment_intent", "payment_intent": payment_intent},
        "limit": 10})
    for one in found.get("data") or []:
        if isinstance(one, dict) and one.get("status") == "paid":
            return billing._id_of(one.get("invoice"))
    return ""


async def _refunded(mode: str, payment_intent: str) -> int:
    """What Stripe has sent back, or is sending back, of this payment."""
    found = await stripeapi.get(mode, "/v1/refunds",
                                {"payment_intent": payment_intent, "limit": 100})
    return sum(int(r.get("amount") or 0) for r in found.get("data") or []
               if isinstance(r, dict) and r.get("status") not in ("failed", "canceled"))


async def _ours_already(mode: str, invoice_id: str, refund_id: int) -> dict[str, Any] | None:
    """The credit note made for this row, if one was made (an answer that
    was lost on its way back)."""
    found = await stripeapi.get(mode, "/v1/credit_notes", {"invoice": invoice_id,
                                                           "limit": 100})
    for note in found.get("data") or []:
        meta = note.get("metadata") if isinstance(note, dict) else None
        if isinstance(meta, dict) and meta.get("blessforge_refund") == str(refund_id):
            return note
    return None


def _refund_on(note: dict[str, Any]) -> str:
    for one in note.get("refunds") or []:
        if isinstance(one, dict):
            found = billing._id_of(one.get("refund"))
            if found:
                return found
    return ""


_NOTE_REASON = {"fraud": "fraudulent"}
_MEMO = {"first_order": "Refund of a first order, as the customer asked.",
         "withdrawal": "Withdrawal from the contract within 14 days.",
         "owner": "Refund.", "fraud": "Refunded after a fraud warning.",
         "setup_failed": "The order could not be set up."}


async def _stop_at_stripe(mode: str, theirs_id: str) -> None:
    """End a subscription at Stripe now: an invoice it is still waiting
    for is voided first, so nothing can be paid for what is over."""
    path = f"/v1/subscriptions/{stripeapi.ident(theirs_id)}"
    theirs = await stripeapi.get(mode, path)
    if theirs.get("status") in ("canceled", "incomplete_expired"):
        return
    latest = billing._id_of(theirs.get("latest_invoice"))
    if latest:
        await billing._void(mode, latest)
    await billing._cancel(mode, theirs_id)


async def run(ids: list[int]) -> None:
    for refund_id in ids:
        try:
            await _run(refund_id)
        except Exception as e:          # noqa: BLE001
            log.error("refund %s could not be made: %s", refund_id, type(e).__name__)


async def _run(refund_id: int) -> str:
    held = _busy.setdefault(int(refund_id), [asyncio.Lock(), 0])
    held[1] += 1
    try:
        async with held[0]:
            return await _make(int(refund_id))
    finally:
        held[1] -= 1
        if not held[1]:
            _busy.pop(int(refund_id), None)


async def _make(refund_id: int) -> str:
    """Make one due refund so at Stripe: end its subscription there first if
    it ends with it, then the credit note with the refund on it. Returns
    the row's state afterwards."""
    async with db.session() as s:
        r = await s.get(Refund, refund_id)
        if r is None or r.state != "due" or r.reason == "setup_failed":
            return "gone" if r is None else r.state
        sub = await s.get(Subscription, r.subscription_id) \
            if r.subscription_id is not None else None
        order = await s.get(Order, r.order_id)
        mode, invoice_id, asked, ends = r.mode, r.invoice_id, r.asked_minor, bool(r.ends)
        reason, number = r.reason, order.number if order is not None else "?"
        theirs_id = sub.stripe_subscription_id if sub is not None else None
        sub_id, cust_id = (sub.id, sub.customer_id) if sub is not None else (None, None)
    note_id = refund_stripe_id = None
    amount, status, said = 0, "", ""
    try:
        if ends and theirs_id:
            await _stop_at_stripe(mode, theirs_id)
        if invoice_id and (asked is None or asked > 0):
            invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
            if theirs_id and billing._sub_of(invoice) != theirs_id:
                return await _refuse(refund_id, number, "the invoice is not this "
                                     "subscription's own at Stripe")
            made = await _ours_already(mode, invoice_id, refund_id)
            if made is None:
                payment = await _payment_of(mode, invoice_id)
                gone = await _refunded(mode, payment) if payment else 0
                credited = billing._amount(invoice.get("post_payment_credit_notes_amount")) \
                    + billing._amount(invoice.get("pre_payment_credit_notes_amount"))
                left = min(billing._amount(invoice.get("amount_paid")) - gone,
                           billing._amount(invoice.get("total")) - credited)
                amount = left if asked is None else min(int(asked), left)
                if amount > 0:
                    made = await stripeapi.post(mode, "/v1/credit_notes", {
                        "invoice": invoice_id, "amount": amount, "refund_amount": amount,
                        "reason": _NOTE_REASON.get(reason, "order_change"),
                        "memo": _MEMO.get(reason, "Refund."),
                        "metadata": {"blessforge_refund": str(refund_id),
                                     "blessforge_order": number}},
                        once=f"bf:{mode}:refund:{refund_id}")
                else:
                    said = "nothing was left of that payment to refund"
            if made is not None:
                amount = billing._amount(made.get("amount"))
                note_id = billing._id_of(made.get("id"))[:64] or None
                refund_stripe_id = _refund_on(made)[:64] or None
                if refund_stripe_id:
                    try:
                        found = await stripeapi.get(
                            mode, f"/v1/refunds/{stripeapi.ident(refund_stripe_id)}")
                        status = str(found.get("status") or "")[:16]
                    except StripeError:
                        status = ""
            try:
                fresh = await stripeapi.get(mode,
                                            f"/v1/invoices/{stripeapi.ident(invoice_id)}")
                if sub_id is not None:
                    await billing._copy(mode, fresh, sub_id, cust_id)
            except StripeError as e:
                log.info("an invoice could not be read again: %s", e.kind)
    except StripeError as e:
        async with db.session() as s:
            r = await billing._lock(s, Refund, refund_id)
            r.attempts = int(r.attempts or 0) + 1
            r.note = stripeapi.scrub(f"{e.kind}: {e}")[:300]
            tries = r.attempts
        log.warning("refund %s of order %s could not be made: %s", refund_id, number, e.kind)
        if tries == ALERT_TRIES:
            await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                             detail=f"order {number}: a refund has not gone through after "
                                    f"{tries} tries ({e.kind}). It is tried again every "
                                    "minute; look at it in Stripe.",
                             door=surfaces.CONSOLE)
        return "due"
    async with db.session() as s:
        r = await billing._lock(s, Refund, refund_id)
        if r.state != "due":
            return r.state
        r.state, r.done_at = ("failed" if status in ("failed", "canceled") else "done"), \
            _utcnow()
        r.amount_minor, r.credit_note_id, r.note = amount, note_id, said
        r.stripe_refund_id, r.stripe_status = refund_stripe_id, status
        state, currency = r.state, r.currency
    if amount:
        await auth.audit(actor="blessforge", action="billing.refund",
                         detail=f"order {number}: {money(amount, currency)} refunded "
                                f"({reason})", door=surfaces.CONSOLE)
    return state


async def _refuse(refund_id: int, number: str, why: str) -> str:
    async with db.session() as s:
        r = await billing._lock(s, Refund, refund_id)
        if r.state != "due":
            return r.state
        r.state, r.note, r.done_at = "failed", why[:300], _utcnow()
    await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                     detail=f"order {number}: a refund was not made: {why}. Look at it in "
                            "Stripe.", door=surfaces.CONSOLE)
    return "failed"


async def sweep(now: float | None = None) -> dict[str, int]:
    """One round: every refund still due is tried again. Never raises."""
    out = {"tried": 0}
    try:
        async with db.session() as s:
            ids = [i for (i,) in (await s.execute(select(Refund.id).where(
                Refund.state == "due", Refund.reason != "setup_failed")
                .order_by(Refund.id).limit(20))).all()]
    except Exception as e:              # noqa: BLE001
        log.warning("refunds could not be swept: %s", type(e).__name__)
        return out
    for refund_id in ids:
        if refund_id in _busy:
            continue                    # being made right now
        out["tried"] += 1
        await run([refund_id])
    return out


# --- what Stripe tells us -----------------------------------------------------------------


class _NotYet(Exception):
    """A notice about something of ours that is still being made: it is
    tried again a little later."""


async def _ours_by_invoice(mode: str, invoice_id: str) -> tuple[int, int | None] | None:
    """(our subscription, its customer) for one of Stripe's invoices, or
    None when it is nobody's here."""
    if not invoice_id:
        return None
    async with db.session() as s:
        row = (await s.execute(select(InvoiceCopy.subscription_id, InvoiceCopy.customer_id)
                               .where(InvoiceCopy.mode == mode,
                                      InvoiceCopy.stripe_invoice_id == invoice_id[:64])
                               )).first()
        if row is not None and row[0] is not None:
            return int(row[0]), row[1]
        order = (await s.execute(select(Order).where(
            Order.mode == mode, Order.stripe_invoice_id == invoice_id[:64]))).scalars().first()
        if order is not None:
            sub = (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalars().first()
            if sub is not None:
                return sub.id, sub.customer_id
    invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
    sub_id = await billing._ours(mode, billing._sub_of(invoice))
    if sub_id is None:
        return None
    async with db.session() as s:
        sub = await s.get(Subscription, sub_id)
        return (sub_id, sub.customer_id) if sub is not None else None


async def _note_refund(mode: str, theirs: dict[str, Any]) -> str:
    """Make our record of one of Stripe's refunds match it."""
    refund_id = billing._id_of(theirs.get("id"))
    status = str(theirs.get("status") or "")[:16]
    async with db.session() as s:
        r = (await s.execute(select(Refund).where(
            Refund.stripe_refund_id == refund_id[:64]).with_for_update())).scalar_one_or_none()
        if r is not None:
            failed = status in ("failed", "canceled") and r.state != "failed"
            r.stripe_status = status
            if failed:
                r.state = "failed"
                r.note = f"Stripe says the refund {status}: " \
                         f"{str(theirs.get('failure_reason') or 'no reason given')[:60]}"
            number = (await s.get(Order, r.order_id)).number
            amount, currency = int(r.amount_minor or 0), r.currency
        else:
            number = None
    if r is not None:
        if failed:
            await auth.audit(actor="stripe", action="billing.alert", ok=False,
                             detail=f"order {number}: the refund of "
                                    f"{money(amount, currency)} did not reach the customer "
                                    f"(Stripe says {status}). Look at it in Stripe.",
                             door=surfaces.CONSOLE)
        return f"order {number}: refund {status}"
    payment = billing._id_of(theirs.get("payment_intent"))
    invoice_id = await _invoice_of(mode, payment)
    found = await _ours_by_invoice(mode, invoice_id)
    if found is None:
        raise paynotices.NotOurs("a refund of a payment BlessForge did not take")
    sub_id, cust_id = found
    async with db.session() as s:
        waiting = (await s.execute(select(Refund.id).where(
            Refund.subscription_id == sub_id, Refund.invoice_id == invoice_id[:64],
            Refund.state == "due").limit(1))).first()
    if waiting is not None:
        raise _NotYet("one of our own refunds of that invoice is still being made")
    amount = billing._amount(theirs.get("amount"))
    currency = str(theirs.get("currency") or "").lower()[:3]
    try:
        async with db.session() as s:
            sub = await s.get(Subscription, sub_id)
            if sub is None or sub.order_id is None:
                raise paynotices.NotOurs("a refund for a subscription with no order")
            if (await s.execute(select(Refund.id).where(
                    Refund.stripe_refund_id == refund_id[:64]))).first() is not None:
                return "already recorded"
            number = (await s.get(Order, sub.order_id)).number
            s.add(Refund(mode=mode, order_id=sub.order_id, subscription_id=sub_id,
                         invoice_id=invoice_id[:64], reason="outside", currency=currency,
                         asked_minor=amount, amount_minor=amount,
                         state="failed" if status in ("failed", "canceled") else "done",
                         attempts=0, note="", stripe_refund_id=refund_id[:64],
                         stripe_status=status, ends=False, done_at=_utcnow(),
                         detail="made outside BlessForge, in Stripe"))
    except IntegrityError:
        # The refund's other notice (charge.refunded beside refund.created)
        # recorded it at the same moment.
        return "already recorded"
    try:
        invoice = await stripeapi.get(mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
        await billing._copy(mode, invoice, sub_id, cust_id)
    except StripeError as e:
        log.info("an invoice could not be read again: %s", e.kind)
    await auth.audit(actor="stripe", action="billing.refund",
                     detail=f"order {number}: {money(amount, currency)} was refunded in "
                            "Stripe, outside BlessForge. Nothing else was changed.",
                     door=surfaces.CONSOLE)
    return f"order {number}: a refund made outside BlessForge was recorded"


@paynotices.on("refund.created", "refund.updated", "refund.failed")
async def _refund_notice(notice: paynotices.Notice) -> str:
    try:
        theirs = await stripeapi.get(notice.mode,
                                     f"/v1/refunds/{stripeapi.ident(notice.object_id)}")
        return await _note_refund(notice.mode, theirs)
    except _NotYet as e:
        raise RuntimeError(str(e)) from None


@paynotices.on("charge.refunded")
async def _charge_refunded(notice: paynotices.Notice) -> str:
    """The same news as the refund's own notice, from the charge's side:
    each of its refunds is made to match."""
    found = await stripeapi.get(notice.mode, "/v1/refunds",
                                {"charge": notice.object_id, "limit": 100})
    said, ours = [], False
    for theirs in found.get("data") or []:
        if not isinstance(theirs, dict):
            continue
        try:
            said.append(await _note_refund(notice.mode, theirs))
            ours = True
        except paynotices.NotOurs:
            continue
        except _NotYet as e:
            raise RuntimeError(str(e)) from None
    if not ours:
        raise paynotices.NotOurs("a charge BlessForge did not take")
    return "; ".join(said)[:300]


@paynotices.on("credit_note.created")
async def _credit_note_notice(notice: paynotices.Notice) -> str:
    """A credit note: its invoice's copy is brought up to date. The money
    on it, if any, is recorded from the refund's own notice."""
    note = await stripeapi.get(notice.mode,
                               f"/v1/credit_notes/{stripeapi.ident(notice.object_id)}")
    invoice_id = billing._id_of(note.get("invoice"))
    found = await _ours_by_invoice(notice.mode, invoice_id)
    if found is None:
        raise paynotices.NotOurs("a credit note for an invoice BlessForge did not make")
    invoice = await stripeapi.get(notice.mode, f"/v1/invoices/{stripeapi.ident(invoice_id)}")
    await billing._copy(notice.mode, invoice, found[0], found[1])
    return "its invoice's copy was brought up to date"


# --- a payment questioned by the bank -------------------------------------------------------


def _dispute_view(d: Dispute) -> dict[str, Any]:
    return {"id": d.id, "kind": d.kind, "status": d.status, "reason": d.reason,
            "amount_minor": d.amount_minor, "currency": d.currency,
            "decimals": catalogue.CURRENCIES.get(d.currency, (2, 0))[0],
            "due_by": db.epoch(d.due_by), "held": d.held, "test": d.mode == "test",
            "opened": db.epoch(d.opened_at), "closed": db.epoch(d.closed_at),
            "note": d.note or "", "subscription_id": d.subscription_id,
            "stripe_id": d.stripe_id}


async def _record(mode: str, kind: str, theirs: dict[str, Any], *, status: str,
                  reason: str) -> tuple[int, int | None, bool]:
    """Our row for one of Stripe's disputes or fraud warnings, made or
    brought up to date. Returns (row, subscription, new)."""
    payment = billing._id_of(theirs.get("payment_intent"))
    invoice_id = await _invoice_of(mode, payment)
    found = await _ours_by_invoice(mode, invoice_id)
    if found is None:
        raise paynotices.NotOurs("a payment BlessForge did not take")
    sub_id, cust_id = found
    stripe_id = billing._id_of(theirs.get("id"))[:64]
    details = theirs.get("evidence_details") if isinstance(
        theirs.get("evidence_details"), dict) else {}
    due = details.get("due_by")
    async with db.session() as s:
        row = (await s.execute(select(Dispute).where(
            Dispute.mode == mode, Dispute.stripe_id == stripe_id).with_for_update())
               ).scalar_one_or_none()
        new = row is None
        if new:
            # What it is about is fixed when it is opened; where it stands moves.
            row = Dispute(mode=mode, kind=kind, stripe_id=stripe_id, subscription_id=sub_id,
                          customer_id=cust_id, invoice_id=invoice_id[:64] or None,
                          payment_id=payment[:64], held="", note="",
                          amount_minor=billing._amount(theirs.get("amount")),
                          currency=str(theirs.get("currency") or "").lower()[:3])
            s.add(row)
        row.reason, row.status = reason[:40], status[:32]
        row.due_by = db.from_epoch(due) if isinstance(due, (int, float)) and due > 0 \
            else None
        if status in CLOSED and row.closed_at is None:
            row.closed_at = _utcnow()
        await s.flush()
        return row.id, sub_id, new


async def _flag(s, cust_id: int | None, why: str) -> None:
    cust = await s.get(Customer, cust_id, with_for_update=True) \
        if cust_id is not None else None
    if cust is not None and cust.flagged_at is None:
        cust.flagged_at, cust.flag_note = _utcnow(), why


async def _pause(mode: str, theirs_id: str, dispute_id: int, on: bool) -> None:
    """Stripe stops charging (its invoices are voided while paused), or
    starts again."""
    await stripeapi.post(mode, f"/v1/subscriptions/{stripeapi.ident(theirs_id)}",
                         {"pause_collection": {"behavior": "void"} if on else ""},
                         once=f"bf:{mode}:{'pause' if on else 'unpause'}:{dispute_id}")


async def _hold(dispute_id: int, stamp: float) -> str:
    """A formal dispute: the server is suspended now, keeping its room, the
    account may not order, and Stripe stops charging."""
    texts = await accounts._texts("disputed")
    async with db.session() as s:
        d = await billing._lock(s, Dispute, dispute_id)
        if d.held in ("ended", "refunded"):
            return d.held               # over, whatever the bank does next
        sub = await billing._lock(s, Subscription, d.subscription_id) \
            if d.subscription_id is not None else None
        await _flag(s, d.customer_id, DISPUTE_FLAG)
        if sub is None or sub.status not in billing.LIVING \
                or sub.stripe_status in ("canceled", "incomplete_expired"):
            d.held = d.held or "alerted"
            return "alerted"
        about = await billing._about(s, sub, lock=True)
        first = d.held != "suspended"
        d.held = "suspended"
        server_id = about.server.uuid if about.server is not None else None
        if sub.disputed_at is None:
            sub.disputed_at = db.from_epoch(stamp)
        if sub.status != "suspended":
            sub.status, sub.suspended_at = "suspended", db.from_epoch(stamp)
        if about.room is not None:
            await allowances.suspend(s, about.room)
        if first:
            await billing._send(s, texts, about, "disputed")
        mode, theirs_id, number = sub.mode, sub.stripe_subscription_id, about.number
    if first:
        mail.kick()
        await billing.tell_machine(server_id)
        await billing._stop(server_id, stamp)
        await auth.audit(actor="stripe", action="billing.alert", ok=False,
                         server_id=server_id or "",
                         detail=f"order {number}: a payment is DISPUTED with the customer's "
                                "bank. Its server is suspended, Stripe has stopped charging "
                                "it, and the account may not order. Answer the bank in "
                                "Stripe; the facts are under Disputes.",
                         door=surfaces.CONSOLE)
    if theirs_id:
        await _pause(mode, theirs_id, dispute_id, True)
    return "suspended"


async def _release(dispute_id: int, stamp: float) -> str:
    """Won: the server is back, if nothing else holds it, and Stripe
    charges it again."""
    texts = await accounts._texts("dispute_won")
    async with db.session() as s:
        d = await billing._lock(s, Dispute, dispute_id)
        if d.held != "suspended":
            return d.held
        sub = await billing._lock(s, Subscription, d.subscription_id) \
            if d.subscription_id is not None else None
        other = (await s.execute(select(Dispute.id).where(
            Dispute.subscription_id == d.subscription_id, Dispute.id != d.id,
            Dispute.held == "suspended").limit(1))).first() if sub is not None else None
        d.held = "restored"
        cust = await s.get(Customer, d.customer_id, with_for_update=True) \
            if d.customer_id is not None else None
        if cust is not None and cust.flag_note == DISPUTE_FLAG and other is None:
            cust.flagged_at, cust.flag_note = None, ""
        if sub is None or other is not None or sub.status != "suspended":
            return "restored"
        about = await billing._about(s, sub, lock=True)
        sub.disputed_at = None
        server_id = None
        if sub.unpaid_since is None:
            sub.status, sub.suspended_at = "active", None
            if about.room is not None:
                server_id = await allowances.resume(s, about.room)
        await billing._send(s, texts, about, "dispute_won")
        mode, theirs_id, number, sub_id = sub.mode, sub.stripe_subscription_id, \
            about.number, sub.id
    mail.kick()
    await billing.tell_machine(server_id)
    await auth.audit(actor="stripe", action="billing.dispute",
                     server_id=server_id or "",
                     detail=f"order {number}: the dispute was decided in your favour; its "
                            "server can be started again and Stripe charges it again",
                     door=surfaces.CONSOLE)
    if theirs_id:
        await _pause(mode, theirs_id, dispute_id, False)
    await billing._settle_quietly(sub_id)
    return "restored"


async def _lose(dispute_id: int, stamp: float) -> str:
    """Lost: the subscription ends at Stripe, and the deletion clock runs
    from today, with its last warning."""
    async with db.session() as s:
        d = await s.get(Dispute, dispute_id)
        sub = await s.get(Subscription, d.subscription_id) \
            if d.subscription_id is not None else None
        if d.held not in ("", "suspended", "alerted") or sub is None:
            return d.held
        mode, theirs_id, living = sub.mode, sub.stripe_subscription_id, \
            sub.status in billing.LIVING
    if theirs_id and living:
        await _stop_at_stripe(mode, theirs_id)
    conf = await billing._timings()
    texts = await accounts._texts("dispute_lost")
    async with db.session() as s:
        d = await billing._lock(s, Dispute, dispute_id)
        if d.held not in ("", "suspended", "alerted"):
            return d.held
        sub = await billing._lock(s, Subscription, d.subscription_id)
        d.held = "ended"
        if sub.status not in billing.LIVING:
            return "ended"
        about = await billing._about(s, sub, lock=True)
        if sub.unpaid_since is None:
            start = billing.dates(stamp, stamp, conf, over=True)
            sub.unpaid_since = db.from_epoch(start["since"])
            sub.suspend_at = db.from_epoch(start["suspend"])
            sub.warn_at = db.from_epoch(start["warn"])
            sub.delete_at = db.from_epoch(start["delete"])
        sub.unpaid_why = "disputed"
        sub.disputed_at = sub.disputed_at or db.from_epoch(stamp)
        sub.stripe_status = "canceled"
        if sub.status != "suspended":
            sub.status, sub.suspended_at = "suspended", db.from_epoch(stamp)
            if about.room is not None:
                await allowances.suspend(s, about.room)
        delete_at = db.epoch(sub.delete_at)
        await billing._send(s, texts, about, "dispute_lost", delete=billing._day(delete_at))
        server_id = about.server.uuid if about.server is not None else None
        number = about.number
    mail.kick()
    await billing.tell_machine(server_id)
    await billing._stop(server_id, stamp)
    await auth.audit(actor="stripe", action="billing.dispute", ok=False,
                     server_id=server_id or "",
                     detail=f"order {number}: the dispute was lost. Its subscription has "
                            f"ended at Stripe; its server is deleted on "
                            f"{billing._day(delete_at)}", door=surfaces.CONSOLE)
    return "ended"


@paynotices.on("charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed")
async def _dispute_notice(notice: paynotices.Notice) -> str:
    """Read the dispute from Stripe and do what where it stands says."""
    theirs = await stripeapi.get(notice.mode,
                                 f"/v1/disputes/{stripeapi.ident(notice.object_id)}")
    status = str(theirs.get("status") or "")
    dispute_id, sub_id, new = await _record(notice.mode, "dispute", theirs, status=status,
                                            reason=str(theirs.get("reason") or ""))
    stamp = clock()
    if status in FORMAL:
        return f"subscription #{sub_id}: {await _hold(dispute_id, stamp)}"
    if status == "won":
        return f"subscription #{sub_id}: {await _release(dispute_id, stamp)}"
    if status == "lost":
        return f"subscription #{sub_id}: {await _lose(dispute_id, stamp)}"
    async with db.session() as s:
        d = await billing._lock(s, Dispute, dispute_id)
        told = bool(d.held)
        d.held = d.held or "alerted"
        number = (await s.get(Order, (await s.get(Subscription, sub_id)).order_id)).number \
            if sub_id is not None else "?"
    if status in INQUIRY and not told:
        await auth.audit(actor="stripe", action="billing.alert", ok=False,
                         detail=f"order {number}: the customer's bank has asked about a "
                                "payment (an inquiry, not a chargeback yet). Nothing was "
                                "stopped. Answer it in Stripe; the facts are under Disputes.",
                         door=surfaces.CONSOLE)
    return f"subscription #{sub_id}: {status}"


@paynotices.on("radar.early_fraud_warning.created")
async def _fraud_notice(notice: paynotices.Notice) -> str:
    """A card network's early warning: recorded, and the owner is told."""
    theirs = await stripeapi.get(
        notice.mode, f"/v1/radar/early_fraud_warnings/{stripeapi.ident(notice.object_id)}")
    payment = billing._id_of(theirs.get("payment_intent"))
    if not payment:
        charge = billing._id_of(theirs.get("charge"))
        if charge:
            payment = billing._id_of((await stripeapi.get(
                notice.mode, f"/v1/charges/{stripeapi.ident(charge)}")).get("payment_intent"))
    invoice_id = await _invoice_of(notice.mode, payment)
    found = await _ours_by_invoice(notice.mode, invoice_id)
    if found is None:
        raise paynotices.NotOurs("a payment BlessForge did not take")
    async with db.session() as s:
        copy = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.mode == notice.mode,
            InvoiceCopy.stripe_invoice_id == invoice_id[:64]))).scalar_one_or_none()
    body = {**theirs, "payment_intent": payment,
            "amount": copy.paid_minor if copy is not None else 0,
            "currency": copy.currency if copy is not None else ""}
    status = "actionable" if theirs.get("actionable") else "not actionable"
    dispute_id, sub_id, new = await _record(notice.mode, "warning", body, status=status,
                                            reason=str(theirs.get("fraud_type") or ""))
    async with db.session() as s:
        d = await billing._lock(s, Dispute, dispute_id)
        d.held = d.held or "alerted"
        number = (await s.get(Order, (await s.get(Subscription, sub_id)).order_id)).number
    if new:
        await auth.audit(actor="stripe", action="billing.alert", ok=False,
                         detail=f"order {number}: the card network warns that a payment for "
                                "it looks like fraud. Nothing was stopped. Refunding it "
                                "before a chargeback arrives avoids the chargeback fee: "
                                "\"Refund and end\" is under Disputes.",
                         door=surfaces.CONSOLE)
    return f"subscription #{sub_id}: a fraud warning was recorded"


async def refund_and_end(dispute_id: Any, *, actor: dict, now: float | None = None
                         ) -> dict[str, Any]:
    """After a fraud warning (or any dispute row), the owner's "Refund and
    end": all that is left of that payment goes back, the subscription ends
    now if it runs, and the account may not order."""
    stamp = clock() if now is None else now
    if isinstance(dispute_id, bool) or not isinstance(dispute_id, int):
        raise BillingError("No such dispute.", 404, "not_found")
    conf = await billing._timings()
    texts = await accounts._texts("refunded_ended", "refunded")
    async with db.session() as s:
        d = await billing._lock(s, Dispute, dispute_id)
        if d is None:
            raise BillingError("No such dispute.", 404, "not_found")
        if d.kind != "warning" or d.held == "refunded":
            raise BillingError("Only a fraud warning that has not been dealt with can be "
                               "refunded and ended here. A chargeback is answered in "
                               "Stripe.", 409, "not_a_warning")
        sub, order = await _owners(s, d.subscription_id, lock=True)
        paid = {p.invoice_id: p for p in await paid_of(s, sub, order)}
        one = paid.get(d.invoice_id or "")
        amounts = [(one.invoice_id, one.left)] if one is not None and one.left > 0 else []
        end = sub.status in billing.LIVING
        made = _rows(s, sub, order, amounts, reason="fraud",
                     by=actor.get("id") if isinstance(actor.get("id"), int) else None,
                     ends=end, detail="refunded and ended after a fraud warning",
                     currency=order.currency)
        await _flag(s, sub.customer_id, FRAUD_FLAG)
        d.held = "refunded"
        about = await billing._about(s, sub, lock=True)
        total = sum(a for _, a in amounts)
        server_id = None
        if end:
            until = stamp + conf["kept"] * DAY
            server_id = await billing.shelve(s, sub, about, stamp, until)
            await billing._send(s, texts, about, "refunded_ended",
                                amount=money(total, order.currency),
                                delete=billing._day(until))
        elif total:
            await billing._send(s, texts, about, "refunded",
                                amount=money(total, order.currency))
        await s.flush()
        ids, sub_id = [r.id for r in made], sub.id
    if end:
        await _ended_here(sub_id, server_id, stamp)
    else:
        mail.kick()
    await run(ids)
    return await dispute(dispute_id)


# --- for the owner: the disputes, and the facts to answer the bank with ----------------------


async def disputes(*, before: Any = None, limit: int = SHOWN) -> dict[str, Any]:
    query = select(Dispute, Order.number, User.email) \
        .outerjoin(Subscription, Subscription.id == Dispute.subscription_id) \
        .outerjoin(Order, Order.id == Subscription.order_id) \
        .outerjoin(Customer, Customer.id == Dispute.customer_id) \
        .outerjoin(User, User.id == Customer.user_id)
    if isinstance(before, int) and not isinstance(before, bool) and before > 0:
        query = query.where(Dispute.id < before)
    async with db.session() as s:
        rows = (await s.execute(query.order_by(Dispute.id.desc()).limit(limit + 1))).all()
    out = [{**_dispute_view(d), "order": number, "email": email or ""}
           for d, number, email in rows[:limit]]
    return {"disputes": out, "more": len(rows) > limit,
            "next": out[-1]["id"] if len(rows) > limit and out else None}


async def dispute(dispute_id: Any) -> dict[str, Any]:
    """One dispute with what the bank may want to see: the order as it was
    agreed (the documents accepted, the time, the address it came from),
    the account's sign-ins, and what was done with the server."""
    if isinstance(dispute_id, bool) or not isinstance(dispute_id, int):
        raise BillingError("No such dispute.", 404, "not_found")
    async with db.session() as s:
        d = await s.get(Dispute, dispute_id)
        if d is None:
            raise BillingError("No such dispute.", 404, "not_found")
        sub = await s.get(Subscription, d.subscription_id) \
            if d.subscription_id is not None else None
        order = await s.get(Order, sub.order_id) \
            if sub is not None and sub.order_id is not None else None
        cust = await s.get(Customer, d.customer_id) if d.customer_id is not None else None
        user = await s.get(User, cust.user_id) if cust is not None else None
        consents = (await s.execute(select(Consent).where(
            Consent.order_id == order.number).order_by(Consent.id))).scalars().all() \
            if order is not None else []
        signins = (await s.execute(select(Session).where(
            Session.user_id == user.id).order_by(Session.created_at.desc()).limit(20))
                   ).scalars().all() if user is not None else []
        servers = [u for (u,) in (await s.execute(select(Server.uuid).where(
            Server.subscription_id == sub.id))).all()] if sub is not None else []
        if sub is not None and sub.allowance_id is not None:
            room = await s.get(Allowance, sub.allowance_id)
            if room is not None and room.server_id and room.server_id not in servers:
                servers.append(room.server_id)
        done = (await s.execute(select(AuditEntry).where(
            AuditEntry.target.in_(servers)).order_by(AuditEntry.at.desc()).limit(40))
                ).scalars().all() if servers else []
        paid_with = sub.pay_method if sub is not None else ""
    return {
        **_dispute_view(d),
        "order": None if order is None else {
            "number": order.number, "plan": str(order.plan.get("name") or ""),
            "created": db.epoch(order.created_at), "paid": db.epoch(order.paid_at),
            "ip": order.ip, "country": order.country, "list_minor": order.list_minor,
            "paid_minor": order.paid_minor, "currency": order.currency},
        "email": user.email if user is not None else "",
        "account_made": db.epoch(user.created_at) if user is not None else None,
        "paid_with": paid_with or "",
        "subscription": None if sub is None else {
            "id": sub.id, "status": sub.status, "paid_until": db.epoch(sub.current_period_end)},
        "consents": [{"document": c.document, "version": c.version,
                      "at": db.epoch(c.accepted_at), "ip": c.ip} for c in consents],
        "signins": [{"at": db.epoch(x.created_at), "last": db.epoch(x.last_seen), "ip": x.ip,
                     "door": x.door, "agent": x.user_agent} for x in signins],
        "activity": [{"at": db.epoch(a.at), "action": a.action, "actor": a.actor,
                      "detail": a.detail[:200], "ip": a.ip} for a in done],
        "can_refund": d.kind == "warning" and d.held != "refunded"}
