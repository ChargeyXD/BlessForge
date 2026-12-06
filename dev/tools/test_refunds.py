#!/usr/bin/env python3
"""Money going back (app/refunds.py): the first order's refund, withdrawal,
the owner's refunds, refunds made at Stripe, chargebacks and fraud warnings.

What must hold:

  * a customer's first order can be refunded in full by its customer,
    once per customer, inside the owner's window: the subscription ends at
    once, its room goes back, its server is kept stopped with its files,
    Stripe ends it and a credit note carries the money back;
  * a consumer can withdraw from any order within 14 days with the
    two-step form: the statement is stored with its time and confirmed by
    mail at once, even while Stripe cannot be reached; what goes back
    follows the owner's rule (the days used are deducted only when the
    customer asked for the service to start at once, and never inside the
    first-order window), worked out per invoice and rounded in the
    customer's favour;
  * never more than was paid goes back, counting refunds made at Stripe;
    a lost answer does not make a second credit note; a refund Stripe
    keeps refusing is tried again and the owner is told;
  * the owner refunds any part of an invoice at config, with a fresh code,
    with or without ending the subscription;
  * a refund made in Stripe's dashboard is recorded once, as made outside
    BlessForge, and changes nothing else; our own refund's notices are not
    mistaken for one; a refund that fails later is said to the owner;
  * a chargeback suspends the server at once (its room kept), stops Stripe
    charging and stops the account ordering; won, everything is back; lost,
    the subscription ends at Stripe and the deletion clock runs with its
    last warning; an inquiry only tells the owner;
  * a fraud warning tells the owner, whose "Refund and end" gives the
    payment back, ends the subscription and stops the account ordering;
  * an open plan change is called off when a subscription ends this way;
  * nobody reaches another customer's, and no Stripe id reaches a mail.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_refunds.py
"""
import asyncio
import json
import os
import sys
import time

HOSTS = {"home": "shop.example.org", "console": "console.shop.example.org",
         "panel": "panel.shop.example.org", "config": "config.shop.example.org",
         "dash": "dash.shop.example.org", "support": "support.shop.example.org"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
os.environ["GAME_PORT_RANGE"] = "25500-25560"
os.environ["MAIL_FROM"] = "Fox Hosting <hello@fox.example.org>"
os.environ["SMTP_HOST"] = "smtp.fox.example.org"
for name in ("SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP", "TURNSTILE_SITE_KEY",
             "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME", "REDIS_URL"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import (access, auth, billing, catalogue, db, engine, legal, mail,  # noqa: E402
                 orders, paynotices, planchange, pools, refunds, settings, stripeapi,
                 stripelink, surfaces, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, Consent, Customer, Dispute,  # noqa: E402
                           InvoiceCopy, Order, OutboundMail, PlanChange, Refund, Server,
                           Subscription, User, WebhookEvent, Withdrawal)
from app.engine import agent as agent_driver  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024
DAY = 86400
HOUR = 3600
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
AGREE = {"terms": 1, "privacy": 1, "acceptable-use": 1, "minecraft-eula": "1",
         "start-now": "1"}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    """A node's agent: what it was told and what is running on it."""

    def __init__(self):
        self.network = {"closed": True, "enforced": True, "why": "checked"}
        self.specs, self.running, self.calls = {}, set(), []

    async def call(self, method, path, *, timeout=60, **kw):
        body = kw.get("json")
        self.calls.append((method, path, body))
        parts = path.strip("/").split("/")
        if path.startswith("/v1/sold-network"):
            return dict(self.network)
        if path == "/v1/system":
            return {"ram_bytes": 64 * GB * 1048576, "sold_network": dict(self.network)}
        if path == "/v1/stats":
            return {"servers": {sid: {"running": sid in self.running,
                                      "state": "running" if sid in self.running
                                      else "offline", "online": 0} for sid in self.specs}}
        if path == "/v1/ports":
            return {"ports": []}
        if parts[:2] == ["v1", "servers"] and len(parts) >= 3:
            sid = parts[2]
            if method == "GET" and parts[3:] == ["files", "usage"]:
                return {"folders": [], "total_bytes": 0}
            if method == "PUT":
                self.specs[sid] = dict(body)
                return {}
            if method == "POST" and parts[3:] == ["power"]:
                action = body["action"]
                if action in ("start", "restart"):
                    if self.specs.get(sid, {}).get("suspended"):
                        raise EngineError("This server is suspended.", 409)
                    self.running.add(sid)
                elif action in ("kill", "stop"):
                    self.running.discard(sid)
                return {}
            if method == "DELETE":
                self.running.discard(sid)
                self.specs.pop(sid, None)
                return {}
            if method == "GET":
                return {"stats": {"running": sid in self.running}}
        return {}


def drive(node_id, agent):
    drv = AgentEngine.__new__(AgentEngine)
    drv.node_id, drv.url, drv.header = node_id, "http://fake", "Bearer x"
    drv._call = agent.call
    return drv


async def refused(coro):
    """(status, error, text) of what a call is refused with, else None."""
    try:
        await coro
    except (billing.BillingError, orders.OrderError) as e:
        return e.status, e.error, str(e)
    return None


async def customer(email):
    async with db.session() as s:
        row = await auth.add_customer(s, email=email, password=PW)
        await s.flush()
        handle = row.username
    user = await auth.find_user(handle)
    await orders.set_billing(user["id"], tester=True)
    return user


async def row(model, key):
    async with db.session() as s:
        return await s.get(model, key)


async def mails(kind, to=None):
    async with db.session() as s:
        return [(m.to_addr, m.subject, m.body) for m in (await s.execute(
            select(OutboundMail).where(OutboundMail.kind == kind)
            .order_by(OutboundMail.id))).scalars().all() if to is None or m.to_addr == to]


async def audits(action, ok=None):
    async with db.session() as s:
        return [a.detail for a in (await s.execute(select(AuditEntry).where(
            AuditEntry.action == action).order_by(AuditEntry.id))).scalars().all()
            if ok is None or a.ok is ok]


async def refunds_of(sub_id):
    async with db.session() as s:
        return (await s.execute(select(Refund).where(Refund.subscription_id == sub_id)
                                .order_by(Refund.id))).scalars().all()


async def main_() -> bool:
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fake = FakeStripe()
    stripeapi.transport = fake.transport

    async def no_sleep(_):
        return None
    stripeapi.sleep = no_sleep
    mail.transport = lambda to, subject, body: None
    agent_driver.STATS_TTL = 0

    # One clock for BlessForge and for Stripe, moved by hand.
    T = {"t": float(int(time.time()))}
    billing.clock = lambda: T["t"]
    planchange.clock = lambda: T["t"]
    refunds.clock = lambda: T["t"]

    async with db.session() as s:
        from app.db.models import Node
        s.add(Node(id="n1", name="n1", fqdn="n1.example.org", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    agent = FakeAgent()
    engine.configure("agent", drivers={"n1": drive("n1", agent)})
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    fake.account(SK_TEST, name="Fox Hosting")
    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    await stripelink.connect("test", by=owner["id"])
    for doc in ("terms", "privacy", "acceptable-use", "refunds"):
        await legal.publish(doc, title=f"The {doc}", body=f"All of the {doc}.", by=owner["id"])
    await settings.write({"orders.countries": "NL", "checkout.open": True,
                          "orders.max_unpaid": 2}, by=owner["id"])
    for code, name, ram, amount in (("nut-1", "Nut", GB, 300), ("oak-2", "Oak", 2 * GB, 600)):
        made = await catalogue.create_plan({"code": code, "name": name, "ram_mb": ram,
                                            "disk_gb": 5})
        await catalogue.set_price(made["id"], currency="eur", term="month",
                                  amount_minor=amount)
    await pools.set_split("n1", total_mb=64 * GB, system_mb=4 * GB, headroom_mb=4 * GB,
                          house_mb=8 * GB)
    check("the shop is ready to take test orders", await orders.missing("test") == [],
          await orders.missing("test"))
    world = fake.worlds["test"]
    events = world.events

    async def tell(notices):
        """Deliver Stripe's notices and apply them."""
        for event in notices if isinstance(notices, list) else [notices]:
            body, sig = fake.signed("test", event, at=time.time())
            await paynotices.receive("test", body, sig)
        for _ in range(6):
            if not any((await paynotices.drain()).values()):
                break

    async def tell_since(since):
        await tell(list(events[since:]))

    async def buy(user, plan="nut-1", server=True):
        """An order, paid, and a server made (and started) in its room.
        Bought on the real clock (a payment page lives for half an hour of it)."""
        fake.clock = time.time
        asked = {"plan": plan, "term": "month", "currency": "eur"}
        q = await orders.quote(user, asked)
        placed = await orders.place(user, {**asked, "country": "NL", "agree": dict(AGREE),
                                           "expect": {"first_minor": q["first_minor"]}})
        number = placed["order"]["number"]
        await tell(fake.pay("test", fake.page("test", number)["id"]))
        fake.clock = lambda: T["t"]
        async with db.session() as s:
            order = (await s.execute(select(Order).where(Order.number == number))
                     ).scalar_one()
            sub = (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalar_one()
            room = await s.get(Allowance, sub.allowance_id)
        got = {"number": number, "id": sub.id, "theirs": sub.stripe_subscription_id,
               "room": sub.allowance_id, "user": user, "sid": None, "status": sub.status,
               "invoice": order.stripe_invoice_id, "paid": db.epoch(order.paid_at)}
        if server:
            got["sid"] = await engine.create_server(
                name=f"{user['username']}'s world", port=1, memory_mb=room.memory_mb,
                node="n1", kind="customer", allowance={"id": got["room"],
                                                       "user_id": user["id"]})
            await engine.power(got["sid"], "start")
        await billing.settle(sub.id)            # the first look (copies the invoice)
        return got

    def theirs(it):
        return world.of("subscriptions")[it["theirs"]]

    def notes_on(invoice_id):
        return [n for n in world.of("credit_notes").values() if n["invoice"] == invoice_id]

    async def sub_(it):
        return await row(Subscription, it["id"])

    async def srv_(it):
        return await row(Server, it["sid"])

    async def free_sold():
        return (await pools.overview())[0]["pools"][pools.COMMERCIAL]["free_mb"]

    async def mine(it):
        found = [x for x in await billing.mine(it["user"]) if x["order"] == it["number"]]
        return found[0] if found else None

    names = ("ann", "ben", "cat", "dan", "eve", "fay", "gus", "hal", "ivy", "jon", "kim",
             "lee", "mia", "ned", "oli", "pat", "quin", "rae", "sam", "tom", "uma", "vic",
             "wes")
    people = {n: await customer(f"{n}@example.org") for n in names}
    got = {}
    for n in names:
        got[n] = await buy(people[n])
    # The hand-moved clock starts once everything was bought: each window is
    # counted from its own order's payment, a few seconds earlier.
    T0 = T["t"] = float(int(time.time()) + 1)
    ann, ben, cat, dan, eve, fay, gus, hal, ivy, jon, kim, lee, mia, ned, oli, pat, quin, \
        rae, sam, tom, uma, vic, wes = (got[n] for n in names)
    check(f"{len(names)} first orders were paid, each with an active subscription",
          all(x["status"] == "active" for x in got.values()),
          [x["status"] for x in got.values()])

    # --- 1. the first order's refund ----------------------------------------------------------
    view = await mine(ann)
    check("the console offers a first order's refund: until 72 hours after it was paid, "
          "for everything paid", view["refund"] is not None
          and view["refund"]["until"] == ann["paid"] + 72 * HOUR
          and view["refund"]["amount_minor"] == 300, view.get("refund"))
    check("...and the withdrawal form, for 14 days, with the account's address filled in",
          view["withdraw"] is not None and view["withdraw"]["until"] == ann["paid"] + 14 * DAY
          and view["withdraw"]["email"] == "ann@example.org"
          and view["withdraw"]["contract"] == ann["number"], view.get("withdraw"))
    check("somebody else cannot refund it",
          (await refused(refunds.first_order(people["ben"], ann["number"])))[:2]
          == (404, "not_found"))
    T["t"] += 3 * HOUR
    free0 = await free_sold()
    since = len(events)
    after = await refunds.first_order(ann["user"], ann["number"], ip="203.0.113.9")
    await tell_since(since)
    s_ann, server = await sub_(ann), await srv_(ann)
    rows_ = await refunds_of(ann["id"])
    check("pressed: it has ended now, its room went back, and its server is kept stopped "
          "for the time a suspended one is",
          after["status"] == "cancelled" and s_ann.status == "cancelled"
          and await free_sold() == free0 + GB and server.shelved_at is not None
          and abs(db.epoch(server.kept_until) - (T["t"] + 14 * DAY)) < 2
          and ann["sid"] not in agent.running, (after["status"], s_ann.status))
    check("...Stripe has ended it, and a credit note carries all of it back",
          theirs(ann)["status"] == "canceled" and len(notes_on(ann["invoice"])) == 1
          and notes_on(ann["invoice"])[0]["refund_amount"] == 300
          and notes_on(ann["invoice"])[0]["metadata"]["blessforge_refund"] == str(rows_[0].id),
          (theirs(ann)["status"], notes_on(ann["invoice"])))
    check("...recorded as done: the first order's refund, 300, with Stripe's refund and "
          "its state", len(rows_) == 1 and rows_[0].reason == "first_order"
          and rows_[0].state == "done" and rows_[0].amount_minor == 300
          and rows_[0].ends and rows_[0].stripe_status == "succeeded"
          and rows_[0].stripe_refund_id and rows_[0].credit_note_id,
          [(r.reason, r.state, r.amount_minor) for r in rows_])
    letters = await mails("refunded_ended", "ann@example.org")
    check("...its customer is mailed what goes back and until when the files are kept",
          len(letters) == 1 and "EUR 3.00" in letters[0][1] + letters[0][2]
          and billing._day(db.epoch(server.kept_until)) in letters[0][2], letters)
    async with db.session() as s:
        copy = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.stripe_invoice_id == ann["invoice"]))).scalar_one()
    check("...the invoice's copy shows it credited", copy.credited_minor == 300,
          copy.credited_minor)
    async with db.session() as s:
        outside = (await s.execute(select(Refund).where(Refund.reason == "outside"))
                   ).scalars().all()
    check("...and its own notices were not taken for a refund made at Stripe",
          outside == [], [(r.subscription_id, r.amount_minor) for r in outside])
    check("pressed again: refused", (await refused(
        refunds.first_order(ann["user"], ann["number"])))[:2] == (409, "not_refundable"))
    ann2 = await buy(ann["user"])
    view = await mine(ann2)
    check("a second order by the same customer has no first-order refund, but can be "
          "withdrawn from", view["refund"] is None and view["withdraw"] is not None, view)

    T["t"] = T0 + 73 * HOUR
    view = await mine(ben)
    check("after 72 hours the refund is gone from the console, and pressing is refused",
          view["refund"] is None and (await refused(refunds.first_order(
              ben["user"], ben["number"])))[:2] == (409, "not_refundable")
          and (await sub_(ben)).status == "active", view.get("refund"))
    ben2 = await buy(ben["user"])
    T["t"] = ben2["paid"] + HOUR             # inside the second order's own window
    check("...and a customer's second order is never a first one, even unrefunded",
          (await mine(ben2))["refund"] is None and (await refused(refunds.first_order(
              ben["user"], ben2["number"])))[:2] == (409, "not_refundable"))
    await settings.write({"refunds.first_hours": 0}, by=owner["id"])
    T["t"] = T0 + 1 * HOUR
    check("the owner can switch the first-order refund off", (await mine(dan))["refund"]
          is None)
    await settings.write({"refunds.first_hours": 72}, by=owner["id"])

    # --- 2. withdrawal ----------------------------------------------------------------------
    T["t"] = cat["paid"] + 4 * DAY
    no = [await refused(refunds.withdraw(cat["user"], cat["number"], body)) for body in (
        {"email": "cat@example.org"}, {"name": "  ", "email": "cat@example.org"},
        {"name": "Cat Smith", "email": "not an address"})]
    check("a withdrawal needs a name and an address for the confirmation",
          [x[:2] for x in no] == [(400, "bad_name"), (400, "bad_name"), (400, "bad_email")],
          no)
    expected = cat_paid = 300
    view = await mine(cat)
    end = theirs(cat)["items"]["data"][0]["current_period_end"]
    used = (T["t"] - cat["paid"]) / (end - cat["paid"])
    expected = 300 - int(300 * used)
    check("the form says roughly what goes back: what was paid less the days used",
          view["withdraw"]["rule"] == "deduct"
          and view["withdraw"]["amount_minor"] == expected, (view["withdraw"], expected))
    since = len(events)
    answer = await refunds.withdraw(cat["user"], cat["number"],
                                    {"name": "Cat Smith", "email": "Cat.Smith@Example.org"},
                                    ip="198.51.100.4")
    await tell_since(since)
    async with db.session() as s:
        w = (await s.execute(select(Withdrawal).where(
            Withdrawal.subscription_id == cat["id"]))).scalar_one()
    check("confirmed: the statement is stored with its time, who, which contract and where "
          "the confirmation went", db.epoch(w.received_at) == T["t"]
          and db.epoch(w.confirmed_at) == T["t"] and w.name == "Cat Smith"
          and w.contract == cat["number"] and w.email == "cat.smith@example.org"
          and "I withdraw from this contract." in w.statement and w.ip == "198.51.100.4",
          (w.name, w.email, w.statement))
    check("...worked out as the rule says: 4 days of the month used, rounded for the "
          "customer",
          w.rule == "deduct" and w.paid_minor == cat_paid and w.refund_minor == expected
          and answer["withdrawal"]["amount_minor"] == expected
          and f"{used * 100:.1f}% of the paid time used" in w.worked,
          (w.rule, w.refund_minor, w.worked))
    letters = await mails("withdrawal")
    to = sorted(x[0] for x in letters)
    check("...the confirmation goes at once to the address given, and to the account's",
          to == ["cat.smith@example.org", "cat@example.org"], to)
    body = letters[0][2]
    check("...and repeats the statement with its date and time",
          "Cat Smith" in body and cat["number"] in body and billing._day(T["t"]) in body
          and "cat.smith@example.org" in body and f"EUR {expected / 100:.2f}" in body, body)
    check("...the contract has ended here and at Stripe, its server kept",
          (await sub_(cat)).status == "cancelled" and theirs(cat)["status"] == "canceled"
          and (await srv_(cat)).shelved_at is not None)
    rows_ = await refunds_of(cat["id"])
    check("...and the money went back as a credit note",
          len(rows_) == 1 and rows_[0].reason == "withdrawal" and rows_[0].state == "done"
          and rows_[0].amount_minor == expected
          and notes_on(cat["invoice"])[0]["refund_amount"] == expected,
          [(r.state, r.amount_minor) for r in rows_])
    check("withdrawing again is refused", (await refused(refunds.withdraw(
        cat["user"], cat["number"], {"name": "Cat", "email": "cat@example.org"})))[:2]
          == (409, "not_withdrawable"))

    T["t"] = T0 + 2 * HOUR
    await refunds.withdraw(dan["user"], dan["number"], {"name": "Dan", "email":
                                                       "dan@example.org"})
    async with db.session() as s:
        w = (await s.execute(select(Withdrawal).where(
            Withdrawal.subscription_id == dan["id"]))).scalar_one()
    check("inside the first-order window a withdrawal gets everything back",
          w.rule == "full" and w.refund_minor == 300 and "first-order window" in w.worked,
          (w.rule, w.refund_minor, w.worked))

    await settings.write({"refunds.withdrawal": "full"}, by=owner["id"])
    T["t"] = T0 + 5 * DAY
    await refunds.withdraw(eve["user"], eve["number"], {"name": "Eve", "email":
                                                       "eve@example.org"})
    check("with the owner's rule at \"full\", everything goes back on day 5",
          [r.amount_minor for r in await refunds_of(eve["id"])] == [300])
    await settings.write({"refunds.withdrawal": "deduct"}, by=owner["id"])

    async with db.session() as s:
        await s.execute(delete(Consent).where(Consent.order_id == hal["number"],
                                              Consent.document == "start-now"))
    await refunds.withdraw(hal["user"], hal["number"], {"name": "Hal", "email":
                                                       "hal@example.org"})
    check("an order that did not ask to start at once gets everything back",
          [r.amount_minor for r in await refunds_of(hal["id"])] == [300])

    async with db.session() as s:
        (await s.execute(select(Customer).where(Customer.user_id == gus["user"]["id"]))
         ).scalar_one().vat_id = "NL000099998B57"
    view = await mine(gus)
    check("a business customer (with a VAT number) is not offered the withdrawal form",
          view["withdraw"] is None and (await refused(refunds.withdraw(
              gus["user"], gus["number"], {"name": "Gus BV", "email": "gus@example.org"}))
          )[:2] == (409, "not_withdrawable"), view.get("withdraw"))

    T["t"] = T0 + 14 * DAY + 60
    check("after 14 days the form is gone, and a withdrawal is refused",
          (await mine(fay))["withdraw"] is None and (await refused(refunds.withdraw(
              fay["user"], fay["number"], {"name": "Fay", "email": "fay@example.org"})))[:2]
          == (409, "not_withdrawable"))

    # Stripe cannot be reached: the withdrawal stands, the money follows.
    T["t"] = T0 + 4 * DAY
    fake.fail(503, times=40)
    answer = await refunds.withdraw(ivy["user"], ivy["number"],
                                    {"name": "Ivy", "email": "ivy@example.org"})
    check("with Stripe out of reach the withdrawal is still received, confirmed and ended "
          "here", answer["withdrawal"]["received_at"] == T["t"]
          and len(await mails("withdrawal", "ivy@example.org")) == 1
          and (await sub_(ivy)).status == "cancelled", answer)
    rows_ = await refunds_of(ivy["id"])
    check("...its refund waits, tried again each round",
          len(rows_) == 1 and rows_[0].state == "due" and rows_[0].attempts >= 1,
          [(r.state, r.attempts) for r in rows_])
    fake._script.clear()
    await billing.sweep()
    rows_ = await refunds_of(ivy["id"])
    check("...and once Stripe answers, it is ended there and the money goes back",
          rows_[0].state == "done" and rows_[0].amount_minor > 0
          and theirs(ivy)["status"] == "canceled", (rows_[0].state, rows_[0].note))

    # A lost answer: the credit note was made, the answer never came.
    T["t"] = T0 + 1 * HOUR
    fake.drop(after=True, only="/v1/credit_notes", method="POST")
    fake.fail(503, times=2, only="/v1/credit_notes", method="POST")
    since = len(events)
    await refunds.first_order(jon["user"], jon["number"])
    rows_ = await refunds_of(jon["id"])
    check("a credit note whose answer was lost leaves its refund due",
          rows_[0].state == "due" and len(notes_on(jon["invoice"])) == 1,
          (rows_[0].state, len(notes_on(jon["invoice"]))))
    await tell_since(since)
    async with db.session() as s:
        waiting = (await s.execute(select(WebhookEvent.state).where(
            WebhookEvent.type == "refund.created").order_by(WebhookEvent.id.desc())
            .limit(1))).scalar_one()
    check("...Stripe's notices of it wait for it, and are not taken for a refund made "
          "outside", [r.reason for r in await refunds_of(jon["id"])] == ["first_order"]
          and waiting != "done", waiting)
    await refunds.sweep()
    for later in (600, 3600, 4 * 3600):
        await paynotices.drain(now=time.time() + later)
    rows_ = await refunds_of(jon["id"])
    check("...the next try finds it and records it: no second credit note, the whole "
          "amount, and its notices then match it", rows_[0].state == "done"
          and rows_[0].amount_minor == 300 and len(notes_on(jon["invoice"])) == 1
          and [r.reason for r in rows_] == ["first_order"],
          [(r.reason, r.state, r.amount_minor) for r in rows_])

    # Stripe keeps refusing: the owner is told once.
    fake.fail(400, times=40, only="/v1/credit_notes", method="POST",
              message="Something is wrong with this invoice.")
    await refunds.first_order(kim["user"], kim["number"])
    for _ in range(refunds.ALERT_TRIES + 2):
        await refunds.sweep()
    rows_ = await refunds_of(kim["id"])
    told = [a for a in await audits("billing.alert", ok=False) if kim["number"] in a
            and "has not gone through" in a]
    check("a refund Stripe keeps refusing stays due, and the owner is told once",
          rows_[0].state == "due" and rows_[0].attempts >= refunds.ALERT_TRIES
          and len(told) == 1, (rows_[0].attempts, told))
    fake._script.clear()
    await refunds.sweep()
    check("...and it goes through when Stripe takes it",
          (await refunds_of(kim["id"]))[0].state == "done")

    # --- 3. the owner's refunds -----------------------------------------------------------------
    T["t"] = T0 + 6 * DAY
    money = await refunds.money_of(lee["id"])
    check("config: a subscription's paid invoices with what is left of each",
          [{**x, "paid_at": abs(x["paid_at"] - lee["paid"]) < 2} for x in money["invoices"]]
          == [{"invoice_id": lee["invoice"], "paid_minor": 300, "left_minor": 300,
               "paid_at": True}]
          and money["can_end"] is True, money["invoices"])
    nope = [await refused(refunds.by_owner(lee["id"], body, actor=owner)) for body in (
        {"invoice_id": lee["invoice"], "amount_minor": 301},
        {"invoice_id": "in_somebody_elses", "amount_minor": 10},
        {"invoice_id": lee["invoice"], "amount_minor": 0},
        {"invoice_id": lee["invoice"], "amount_minor": -5},
        {"invoice_id": lee["invoice"], "amount_minor": "10"})]
    check("refused: more than is left, an invoice not its own, nothing at all, and an "
          "amount that is not a whole number",
          [x[:2] for x in nope] == [(400, "too_much"), (400, "bad_invoice"),
                                    (400, "nothing"), (400, "bad_amount"),
                                    (400, "bad_amount")], nope)
    since = len(events)
    money = await refunds.by_owner(lee["id"], {"invoice_id": lee["invoice"],
                                               "amount_minor": 100, "reason": "a bad day"},
                                   actor=owner)
    await tell_since(since)
    rows_ = await refunds_of(lee["id"])
    check("the owner refunds part of it: the subscription goes on, and what is left "
          "goes down", rows_[0].reason == "owner" and rows_[0].amount_minor == 100
          and rows_[0].detail == "a bad day" and rows_[0].started_by == owner["id"]
          and (await sub_(lee)).status == "active" and theirs(lee)["status"] == "active"
          and money["invoices"][0]["left_minor"] == 200, money["invoices"])
    check("...its customer is told how much",
          any("EUR 1.00" in x[1] for x in await mails("refunded", "lee@example.org")))
    check("...and no more than what is left can follow", (await refused(refunds.by_owner(
        lee["id"], {"invoice_id": lee["invoice"], "amount_minor": 201}, actor=owner)))[:2]
          == (400, "too_much"))
    money = await refunds.by_owner(lee["id"], {"amount_minor": 0, "end": True},
                                   actor=owner)
    check("ending it with nothing more back: it ends here and at Stripe, its customer is "
          "told when the files go", (await sub_(lee)).status == "cancelled"
          and theirs(lee)["status"] == "canceled" and money["can_end"] is False
          and len(await mails("sub_lapsed", "lee@example.org")) == 1)
    check("...and it cannot be ended twice", (await refused(refunds.by_owner(
        lee["id"], {"amount_minor": 0, "end": True}, actor=owner)))[:2]
          == (409, "not_running"))

    # A refund that is on its way, then fails.
    fake.refund_status = "pending"
    await refunds.by_owner(ned["id"], {"invoice_id": ned["invoice"], "amount_minor": 50},
                           actor=owner)
    fake.refund_status = "succeeded"
    rows_ = await refunds_of(ned["id"])
    check("a refund Stripe has not finished is recorded as pending",
          rows_[0].state == "done" and rows_[0].stripe_status == "pending")
    await tell(fake.refund_settles("test", rows_[0].stripe_refund_id, ok=False))
    rows_ = await refunds_of(ned["id"])
    told = [a for a in await audits("billing.alert", ok=False) if ned["number"] in a]
    check("...when it fails, it is marked failed and the owner is told",
          rows_[0].state == "failed" and rows_[0].stripe_status == "failed"
          and len(told) == 1 and "did not reach the customer" in told[0], told)
    check("...and what is left still counts it, as Stripe does (its credit note stands)",
          (await refunds.money_of(ned["id"]))["invoices"][0]["left_minor"] == 250)
    fake.refund_status = "failed"
    await refunds.by_owner(ned["id"], {"invoice_id": ned["invoice"], "amount_minor": 20},
                           actor=owner)
    fake.refund_status = "succeeded"
    check("a refund Stripe says has failed at once is recorded as failed",
          (await refunds_of(ned["id"]))[-1].state == "failed")

    # A refund asked for while Stripe is out of reach, and one made in Stripe's
    # dashboard meanwhile.
    made = fake.dashboard_refund("test", vic["invoice"], 40)
    await tell(made)
    await tell(fake.refund_settles("test", made[0]["data"]["object"]["id"], ok=False))
    check("a refund made in Stripe that then fails gives nothing back: all of it is left",
          [r.state for r in await refunds_of(vic["id"])] == ["failed"]
          and (await refunds.money_of(vic["id"]))["invoices"][0]["left_minor"] == 300)
    fake.fail(503, times=40)
    await refunds.by_owner(vic["id"], {"invoice_id": vic["invoice"], "amount_minor": 250},
                           actor=owner)
    fake._script.clear()
    await tell(fake.dashboard_refund("test", vic["invoice"], 100))
    await refunds.sweep()
    for later in (600, 3600, 4 * 3600):
        await paynotices.drain(now=time.time() + later)
    rows_ = await refunds_of(vic["id"])
    check("a refund asked for while Stripe was out of reach sends back no more than is "
          "left when it is made", sorted((r.reason, r.state, r.amount_minor)
                                         for r in rows_[1:])
          == [("outside", "done", 100), ("owner", "done", 200)]
          and sum(n["refund_amount"] for n in notes_on(vic["invoice"])) == 200,
          [(r.reason, r.state, r.amount_minor, r.note, r.attempts) for r in rows_])

    # A withdrawal from what is left after a refund.
    await refunds.by_owner(wes["id"], {"invoice_id": wes["invoice"], "amount_minor": 250},
                           actor=owner)
    await refunds.withdraw(wes["user"], wes["number"], {"name": "Wes", "email":
                                                       "wes@example.org"})
    async with db.session() as s:
        w = (await s.execute(select(Withdrawal).where(
            Withdrawal.subscription_id == wes["id"]))).scalar_one()
    check("a withdrawal after a refund gives back at most what is left",
          w.refund_minor == 50 and [r.amount_minor for r in await refunds_of(wes["id"])]
          == [250, 50], (w.refund_minor, w.worked))

    # --- 4. a refund made in Stripe's dashboard -------------------------------------------------
    await tell(fake.dashboard_refund("test", mia["invoice"], 50))
    rows_ = await refunds_of(mia["id"])
    check("a refund made in Stripe's dashboard is recorded once, as made outside "
          "BlessForge, and nothing else changes",
          len(rows_) == 1 and rows_[0].reason == "outside" and rows_[0].amount_minor == 50
          and rows_[0].state == "done" and rows_[0].started_by is None
          and (await sub_(mia)).status == "active",
          [(r.reason, r.amount_minor) for r in rows_])
    check("...it is said in the owner's log, not as an alarm",
          any(mia["number"] in a and "outside BlessForge" in a
              for a in await audits("billing.refund", ok=True)))
    check("...and it counts against what is left",
          (await refunds.money_of(mia["id"]))["invoices"][0]["left_minor"] == 250)
    n_before = len(await refunds_of(mia["id"]))
    await tell(list(e for e in events if e["type"] in ("refund.created", "charge.refunded")
                    and e["data"]["object"].get("payment_intent")
                    == fake.payment_of("test", mia["invoice"])))
    check("...the same notices again record nothing twice",
          len(await refunds_of(mia["id"])) == n_before)
    since = len(events)
    await refunds.by_owner(mia["id"], {"invoice_id": mia["invoice"], "amount_minor": 250},
                           actor=owner)
    await tell_since(since)
    rows_ = await refunds_of(mia["id"])
    check("...and the owner can still refund the rest, but not a cent more",
          [r.amount_minor for r in rows_] == [50, 250]
          and sum(n["refund_amount"] for n in notes_on(mia["invoice"])) == 250,
          [r.amount_minor for r in rows_])

    # --- 5. a chargeback, won --------------------------------------------------------------------
    T["t"] = T0 + 8 * DAY
    free_before = await free_sold()
    since = len(events)
    await tell(fake.dispute("test", oli["invoice"]))
    s_oli = await sub_(oli)
    async with db.session() as s:
        d_oli = (await s.execute(select(Dispute).where(
            Dispute.subscription_id == oli["id"]))).scalar_one()
        c_oli = (await s.execute(select(Customer).where(
            Customer.user_id == oli["user"]["id"]))).scalar_one()
    check("a chargeback: recorded with what it is about and when the bank wants an answer",
          d_oli.kind == "dispute" and d_oli.status == "needs_response"
          and d_oli.amount_minor == 300 and d_oli.reason == "fraudulent"
          and d_oli.due_by is not None and d_oli.held == "suspended",
          (d_oli.status, d_oli.held))
    check("...the server is suspended at once and stopped; its room is kept",
          s_oli.status == "suspended" and s_oli.disputed_at is not None
          and oli["sid"] not in agent.running and await free_sold() == free_before
          and agent.specs[oli["sid"]].get("suspended") is True, s_oli.status)
    try:
        await engine.power(oli["sid"], "start")
        started = True
    except Exception:
        started = False
    check("...it cannot be started", not started)
    check("...Stripe stops charging it, and the account may not order",
          theirs(oli)["pause_collection"] == {"behavior": "void", "resumes_at": None}
          and c_oli.flagged_at is not None and c_oli.flag_note == refunds.DISPUTE_FLAG)
    check("...its customer and the owner are told",
          len(await mails("disputed", "oli@example.org")) == 1
          and any(oli["number"] in a and "DISPUTED" in a
                  for a in await audits("billing.alert", ok=False)))
    view = await mine(oli)
    check("...the console says so, and offers no cancel, change, refund or withdrawal",
          view["disputed"] is True and view["can_cancel"] is False
          and view["can_change"] is False and view["refund"] is None
          and view["withdraw"] is None, view)
    T["t"] = theirs(oli)["items"]["data"][0]["current_period_end"] + 60
    fake.clock = lambda: T["t"]
    await tell(fake.renew("test", oli["theirs"]))
    await billing.settle(oli["id"])
    check("a renewal while it is disputed is not charged, and it stays suspended",
          world.of("invoices")[theirs(oli)["latest_invoice"]]["status"] == "void"
          and (await sub_(oli)).status == "suspended")
    refused_refund = await refused(refunds.by_owner(
        oli["id"], {"invoice_id": oli["invoice"], "amount_minor": 10}, actor=owner))
    rows_ = await refunds_of(oli["id"])
    check("a disputed payment cannot be refunded: Stripe says so, and the refund waits",
          refused_refund is None and rows_[-1].state == "due"
          and "invalid" in rows_[-1].note, (rows_[-1].state, rows_[-1].note))
    async with db.session() as s:
        await s.execute(delete(Refund).where(Refund.id == rows_[-1].id))
    since = len(events)
    await tell(fake.dispute_moves("test", d_oli.stripe_id, "under_review"))
    check("the dispute moving on changes nothing and tells nobody again",
          len(await mails("disputed", "oli@example.org")) == 1
          and (await sub_(oli)).status == "suspended")
    await tell(fake.dispute_moves("test", d_oli.stripe_id, "won"))
    s_oli = await sub_(oli)
    async with db.session() as s:
        d_oli = await s.get(Dispute, d_oli.id)
        c_oli = await s.get(Customer, c_oli.id)
    check("won: the server can be started again, Stripe charges it again, the account "
          "may order", s_oli.status == "active" and s_oli.disputed_at is None
          and d_oli.held == "restored" and d_oli.closed_at is not None
          and theirs(oli)["pause_collection"] is None and c_oli.flagged_at is None
          and not agent.specs[oli["sid"]].get("suspended"), (s_oli.status, d_oli.held))
    check("...and its customer is told", len(await mails("dispute_won",
                                                         "oli@example.org")) == 1)

    # --- 6. a chargeback, lost -------------------------------------------------------------------
    T["t"] = T0 + 9 * DAY
    fake.clock = lambda: T["t"]
    await tell(fake.dispute("test", pat["invoice"]))
    async with db.session() as s:
        d_pat = (await s.execute(select(Dispute).where(
            Dispute.subscription_id == pat["id"]))).scalar_one()
    await tell(fake.dispute_moves("test", d_pat.stripe_id, "lost"))
    s_pat = await sub_(pat)
    check("lost: the subscription ends at Stripe and the deletion clock runs from today",
          theirs(pat)["status"] == "canceled" and s_pat.status == "suspended"
          and s_pat.unpaid_why == "disputed"
          and db.epoch(s_pat.delete_at) == T["t"] + 14 * DAY, (s_pat.status,
                                                                s_pat.unpaid_why))
    letters = await mails("dispute_lost", "pat@example.org")
    check("...its customer is told when the server goes, and nothing else is mailed",
          len(letters) == 1 and billing._day(db.epoch(s_pat.delete_at)) in letters[0][2]
          and not await mails("sub_ended", "pat@example.org"), letters)
    view = await mine(pat)
    check("...the console shows it as a late one that cannot be paid, not as still "
          "disputed", view["unpaid"]["why"] == "disputed"
          and view["unpaid"]["can_pay"] is False and view["disputed"] is False
          and (await billing.pay_link(pat["user"], pat["number"]))["url"] is None,
          view["unpaid"])
    await billing.settle(pat["id"])
    check("...a later look at Stripe changes none of that",
          (await sub_(pat)).unpaid_why == "disputed"
          and not await mails("sub_ended", "pat@example.org"))
    T["t"] = db.epoch(s_pat.warn_at) + 60
    await billing.sweep()
    T["t"] = db.epoch(s_pat.delete_at) + 60
    await billing.sweep()
    await billing.sweep()
    check("...the last warning goes out, and then the server is deleted",
          len(await mails("last_warning", "pat@example.org")) == 1
          and (await sub_(pat)).status == "ended" and await srv_(pat) is None)

    # --- 7. an inquiry ------------------------------------------------------------------------------
    T["t"] = T0 + 10 * DAY
    await tell(fake.dispute("test", quin["invoice"], status="warning_needs_response"))
    async with db.session() as s:
        d_quin = (await s.execute(select(Dispute).where(
            Dispute.subscription_id == quin["id"]))).scalar_one()
    check("an inquiry only tells the owner: nothing is stopped",
          d_quin.held == "alerted" and (await sub_(quin)).status == "active"
          and any(quin["number"] in a and "inquiry" in a
                  for a in await audits("billing.alert", ok=False)))
    await tell(fake.dispute_moves("test", d_quin.stripe_id, "warning_under_review"))
    check("...its moving on tells nobody again",
          len([a for a in await audits("billing.alert", ok=False)
               if quin["number"] in a and "inquiry" in a]) == 1)
    await tell(fake.dispute_moves("test", d_quin.stripe_id, "warning_closed"))
    check("...closed, it is marked closed", (await row(Dispute, d_quin.id)).closed_at
          is not None)

    # --- 8. a fraud warning ----------------------------------------------------------------------
    await auth.start_session(rae["user"], door="console", ip="192.0.2.77",
                             agent="A browser")
    await engine.power(rae["sid"], "stop")
    await auth.audit(actor=rae["user"]["username"], action="server.power",
                     server_id=rae["sid"], detail="stop")
    warned = fake.fraud_warning("test", rae["invoice"])
    await tell(warned)
    await tell(fake.event("test", warned["type"], dict(warned["data"]["object"])))
    async with db.session() as s:
        d_rae = (await s.execute(select(Dispute).where(
            Dispute.subscription_id == rae["id"]))).scalar_one()
    check("a fraud warning is recorded and the owner is told; nothing is stopped",
          d_rae.kind == "warning" and d_rae.held == "alerted"
          and d_rae.status == "actionable" and (await sub_(rae)).status == "active"
          and len([a for a in await audits("billing.alert", ok=False)
                   if rae["number"] in a and "fraud" in a]) == 1)
    facts = await refunds.dispute(d_rae.id)
    check("the owner sees the facts the bank may want: the order as agreed, every box "
          "ticked with its time and address, sign-ins and the server's history",
          facts["order"]["number"] == rae["number"] and facts["email"] == "rae@example.org"
          and {c["document"] for c in facts["consents"]} == set(AGREE)
          and any(x["ip"] == "192.0.2.77" for x in facts["signins"])
          and facts["can_refund"] is True and facts["activity"], facts)
    listed = await refunds.disputes()
    check("...and every dispute and warning in one list, newest first",
          [d["id"] for d in listed["disputes"]][:1] == [d_rae.id]
          and {d["order"] for d in listed["disputes"]}
          >= {rae["number"], oli["number"], pat["number"], quin["number"]})
    since = len(events)
    done = await refunds.refund_and_end(d_rae.id, actor=owner)
    await tell_since(since)
    rows_ = await refunds_of(rae["id"])
    async with db.session() as s:
        c_rae = (await s.execute(select(Customer).where(
            Customer.user_id == rae["user"]["id"]))).scalar_one()
    check("\"Refund and end\": everything goes back as a fraud credit note, it ends, and "
          "the account may not order",
          [(r.reason, r.amount_minor, r.state) for r in rows_] == [("fraud", 300, "done")]
          and notes_on(rae["invoice"])[0]["reason"] == "fraudulent"
          and (await sub_(rae)).status == "cancelled" and theirs(rae)["status"] == "canceled"
          and c_rae.flag_note == refunds.FRAUD_FLAG and done["held"] == "refunded",
          [(r.reason, r.amount_minor, r.state) for r in rows_])
    check("...and it cannot be done twice", (await refused(refunds.refund_and_end(
        d_rae.id, actor=owner)))[:2] == (409, "not_a_warning"))
    check("...nor to a chargeback", (await refused(refunds.refund_and_end(
        d_quin.id, actor=owner)))[:2] == (409, "not_a_warning"))
    check("an account that may not order cannot order",
          (await refused(orders.place(rae["user"], {
              "plan": "nut-1", "term": "month", "currency": "eur", "country": "NL",
              "agree": dict(AGREE), "expect": {"first_minor": 300}})))[0] in (403, 409))

    # A chargeback on the payment of a subscription that has already ended.
    await tell(fake.dispute("test", ann["invoice"]))
    async with db.session() as s:
        d_ann = (await s.execute(select(Dispute).where(
            Dispute.subscription_id == ann["id"]))).scalar_one()
    check("a chargeback on a subscription that has ended only tells the owner: nothing "
          "is suspended, and Stripe is not asked to stop charging it",
          d_ann.held == "alerted" and (await sub_(ann)).status in ("cancelled", "ended")
          and (await sub_(ann)).disputed_at is None
          and theirs(ann).get("pause_collection") in (None, ""),
          (d_ann.held, (await sub_(ann)).status, (await sub_(ann)).disputed_at,
           theirs(ann).get("pause_collection")))

    # A payment that is nobody's here.
    stray = fake._invoice(world, customer="cus_stranger", currency="eur", total=500,
                          paid=True, reason="manual")
    await tell(fake.dispute("test", stray["id"]))
    async with db.session() as s:
        n_stray = (await s.execute(select(Dispute).where(
            Dispute.invoice_id == stray["id"]))).scalars().all()
        state_ = (await s.execute(select(WebhookEvent.state).where(
            WebhookEvent.type == "charge.dispute.created").order_by(WebhookEvent.id.desc())
            .limit(1))).scalar_one()
    check("a dispute about a payment that is nobody's here is put aside",
          n_stray == [] and state_ == "ignored", state_)
    await tell(fake.dashboard_refund("test", stray["id"], 100))
    async with db.session() as s:
        state_ = (await s.execute(select(WebhookEvent.state).where(
            WebhookEvent.type == "refund.created").order_by(WebhookEvent.id.desc())
            .limit(1))).scalar_one()
    check("...and so is a refund of one", state_ == "ignored", state_)

    # --- 9. an open plan change goes with the subscription -----------------------------------
    T["t"] = T0 + 2 * HOUR
    free_before = await free_sold()
    q = await planchange.quote(sam["user"], sam["number"], {"plan": "oak-2"})
    fake.charges.append("decline")
    await planchange.confirm(sam["user"], sam["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}})
    check("(an upgrade waits for its declined charge, its memory held)",
          await free_sold() == free_before - GB)
    await refunds.first_order(sam["user"], sam["number"])
    async with db.session() as s:
        change = (await s.execute(select(PlanChange).where(
            PlanChange.number == q["number"]))).scalar_one()
    upgrade_invoice = change.invoice_id
    check("a first order refunded while an upgrade waits: the upgrade is called off, its "
          "charge voided, and all the memory goes back",
          change.state == "failed" and await free_sold() == free_before + GB
          and world.of("invoices")[upgrade_invoice]["status"] == "void"
          and [r.amount_minor for r in await refunds_of(sam["id"])] == [300],
          (change.state, await free_sold() - free_before))

    # Two paid invoices, each with its own share of time used.
    T["t"] = T0 + 2 * DAY
    q = await planchange.quote(tom["user"], tom["number"], {"plan": "oak-2"})
    await planchange.confirm(tom["user"], tom["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}})
    await billing.settle(tom["id"])
    up_invoice = theirs(tom)["latest_invoice"]
    up_paid = world.of("invoices")[up_invoice]["amount_paid"]
    T["t"] = T0 + 4 * DAY
    await refunds.withdraw(tom["user"], tom["number"], {"name": "Tom", "email":
                                                       "tom@example.org"})
    end = theirs(tom)["items"]["data"][0]["current_period_end"]
    first = 300 - int(300 * (T["t"] - tom["paid"]) / (end - tom["paid"]))
    second = up_paid - int(up_paid * (2 * DAY) / (end - (T0 + 2 * DAY)))
    got_ = {r.invoice_id: r.amount_minor for r in await refunds_of(tom["id"])}
    check("a withdrawal after an upgrade: each paid invoice gives back its own unused "
          "share", got_ == {tom["invoice"]: first, up_invoice: second},
          (got_, first, second))

    # --- 10. over HTTP -----------------------------------------------------------------------------
    T["t"] = T0 + 1 * HOUR
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, door, cookie=None, body=None):
            heads = {"host": HOSTS[door]}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads, json=body)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {}

        main._open_state.update(open=True, at=time.monotonic())
        c_uma = await sign_in(people["uma"], "console")
        c_sam = await sign_in(people["sam"], "console")
        base = f"/api/console/billing/{uma['number']}"
        s_, got_ = await call("GET", "/api/console/billing", "console", c_uma)
        mine_ = [x for x in got_["subscriptions"] if x["order"] == uma["number"]][0]
        check("over HTTP: the Billing page offers the refund and the withdrawal form",
              s_ == 200 and mine_["refund"]["amount_minor"] == 300
              and mine_["withdraw"]["contract"] == uma["number"], mine_)
        s1, _b = await call("POST", f"{base}/withdraw", "console", c_sam,
                            {"name": "Sam", "email": "sam@example.org"})
        s2, _b = await call("POST", f"{base}/refund", "console", c_sam)
        check("...nobody else can withdraw from it or refund it", s1 == 404 and s2 == 404,
              (s1, s2))
        s_, got_ = await call("POST", f"{base}/withdraw", "console", c_uma,
                              {"name": "Uma", "email": "uma@example.org"})
        check("...its customer withdraws: the answer has the receipt and the subscription",
              s_ == 200 and got_["withdrawal"]["received_at"] == T["t"]
              and got_["subscription"]["status"] == "cancelled", (s_, got_))
        console_seen = json.dumps(got_) + json.dumps(mine_)
        check("...and no Stripe id is in any of it",
              not any(w in console_seen for w in ("sub_", "cus_", "in_", "re_", "cn_",
                                                  "pi_", "acct_", "stripe.com")),
              console_seen)
        seen = [await call(m, p, door, c, b) for m, p, door, c, b in (
            ("POST", f"{base}/refund", "console", None, None),
            ("POST", f"{base}/withdraw", "home", c_uma, {"name": "U", "email": "u@x.org"}),
            ("GET", "/api/config/disputes", "console", c_uma, None))]
        check("...nobody does any of it signed out or at another address",
              all(s in (401, 403, 404) for s, _b in seen), seen)

        setup = await access.begin_setup("chief", PW)
        secret = setup["secret"]
        await access.enable("chief", access.code_at(secret, time.time()))
        chief = await auth.find_user("chief")

        async def new_code():
            async with db.session() as s:
                (await s.execute(select(User).where(User.username == "chief"))
                 ).scalar_one().totp_last_step = None
            return access.code_at(secret, time.time())

        cfg = await sign_in(chief, "config")
        path = f"/api/config/subscriptions/{fay['id']}"
        s_, got_ = await call("GET", f"{path}/money", "config", cfg)
        check("the owner reads a subscription's money at config",
              s_ == 200 and got_["invoices"][0]["left_minor"] == 300, (s_, got_))
        s1, _b = await call("POST", f"{path}/refund", "config", cfg,
                            {"invoice_id": fay["invoice"], "amount_minor": 100})
        s2, _b = await call("POST", f"{path}/refund", "config", cfg,
                            {"invoice_id": fay["invoice"], "amount_minor": 100,
                             "code": "000000"})
        check("a refund at config needs a fresh two-factor code",
              s1 in (400, 403) and s2 in (400, 403)
              and await refunds_of(fay["id"]) == [], (s1, s2))
        s_, got_ = await call("POST", f"{path}/refund", "config", cfg,
                              {"invoice_id": fay["invoice"], "amount_minor": 100,
                               "reason": "goodwill", "code": await new_code()})
        check("...with one, it is made, and the owner's log says who and why",
              s_ == 200 and got_["money"]["invoices"][0]["left_minor"] == 200
              and any(fay["number"] in a and "goodwill" in a
                      for a in await audits("config.refunds")), (s_, got_))
        s_, got_ = await call("GET", "/api/config/disputes", "config", cfg)
        s2, one = await call("GET", f"/api/config/disputes/{d_oli.id}", "config", cfg)
        check("the owner reads the disputes and one with its facts",
              s_ == 200 and len(got_["disputes"]) >= 4 and s2 == 200
              and one["order"]["number"] == oli["number"], (s_, s2))
        s1, _b = await call("POST", f"/api/config/disputes/{d_oli.id}/refund-and-end",
                            "config", cfg, {})
        check("\"Refund and end\" needs a fresh code too", s1 in (400, 403), s1)
        seen = [await call(m, p, door, c, b) for m, p, door, c, b in (
            ("GET", f"{path}/money", "panel", await sign_in(chief, "panel"), None),
            ("GET", "/api/config/disputes", "config", None, None))]
        check("...and none of it is seen at another address or signed out",
              all(s in (401, 403, 404) for s, _b in seen), seen)

    # --- 11. what nobody should see -------------------------------------------------------------
    async with db.session() as s:
        letters = [m.subject + m.body for m in (await s.execute(select(OutboundMail))
                                                ).scalars().all()]
        logged = [a.detail for a in (await s.execute(select(AuditEntry))).scalars().all()]
    seen = "\n".join(letters)
    check("no Stripe id or key is in any mail",
          not any(w in seen for w in ("sub_", "cus_", "in_1", "re_", "cn_", "pi_", "du_",
                                      "issfr_", "sk_test", "whsec_")), seen[:300])
    check("no key is in the owner's log",
          not any("sk_test" in a or "whsec_" in a for a in logged))
    return all(out)


if __name__ == "__main__":
    ok = asyncio.run(main_())
    print(f"\n{sum(out)}/{len(out)} checks passed")
    sys.exit(0 if ok else 1)
