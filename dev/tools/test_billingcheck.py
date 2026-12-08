#!/usr/bin/env python3
"""Billing's close-out: the checks that its rules HELD, and the last
holes of its security review (app/billingcheck.py, app/paynotices.py,
app/orders.py).

What must hold:

  * once a day, in one process, the books and Stripe are checked against
    billing's five rules: no sold room or server without a paid order or
    the owner's grant; no paid order without its room or a refund; no
    payment at Stripe that is not ours; no notice left unapplied; nothing
    of one mode in a row of the other. What does not add up is said in the
    owner's log ONCE, the day it is first found, and again only if it went
    away and came back; the day's result is one entry, and is at config;
  * the check changes nothing, here or at Stripe, and a Stripe that cannot
    be read leaves its part for the next day without losing what was found;
  * a call to the payment notice address that is not Stripe's is refused,
    logged and counted, and many in a short time tell the owner, at most
    once an hour; counting is not a write per call; a notice given up on
    after all its tries tells the owner too;
  * one network can only start so many orders an hour, whatever accounts
    it signs in to;
  * a customer reaches nothing of another's through ANY console route that
    names a thing: every such route is tried with the other's names.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_billingcheck.py
"""
import asyncio
import json
import os
import re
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
from sqlalchemy import func, select  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import (access, allowances, auth, billing, billingcheck, catalogue, db,  # noqa: E402
                 engine, legal, mail, orders, paynotices, policy, pools, settings,
                 stripeapi, stripelink, surfaces, throttle, unlock, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, InvoiceCopy, Meta, Order,  # noqa: E402
                           Refund, Server, Subscription, User, WebhookEvent)
from app.engine import agent as agent_driver  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402
from app.jobs import registry  # noqa: E402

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
        self.specs, self.running = {}, set()

    async def call(self, method, path, *, timeout=60, **kw):
        body = kw.get("json")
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
                if body["action"] in ("start", "restart"):
                    if self.specs.get(sid, {}).get("suspended"):
                        raise EngineError("This server is suspended.", 409)
                    self.running.add(sid)
                else:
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


async def customer(email):
    async with db.session() as s:
        row = await auth.add_customer(s, email=email, password=PW)
        await s.flush()
        handle = row.username
    user = await auth.find_user(handle)
    await orders.set_billing(user["id"], tester=True)
    return user


async def audits(action, ok=None):
    async with db.session() as s:
        return [a.detail for a in (await s.execute(select(AuditEntry).where(
            AuditEntry.action == action).order_by(AuditEntry.id))).scalars().all()
            if ok is None or a.ok is ok]


async def edit(model, key, **values):
    async with db.session() as s:
        row = await s.get(model, key)
        for name, value in values.items():
            setattr(row, name, value)


async def books():
    """Everything the check could change, as it stands."""
    async with db.session() as s:
        return json.dumps({
            "orders": [(o.id, o.state, o.note, o.allowance_id) for o in (await s.execute(
                select(Order).order_by(Order.id))).scalars().all()],
            "subs": [(x.id, x.status, x.allowance_id, x.order_id, x.mode) for x in (
                await s.execute(select(Subscription).order_by(Subscription.id))
            ).scalars().all()],
            "rooms": [(a.id, str(a.revoked_at), a.server_id, str(a.hold_until)) for a in (
                await s.execute(select(Allowance).order_by(Allowance.id))).scalars().all()],
            "servers": [(x.uuid, str(x.shelved_at), str(x.suspended_at)) for x in (
                await s.execute(select(Server).order_by(Server.uuid))).scalars().all()],
            "refunds": (await s.execute(select(func.count()).select_from(Refund))
                        ).scalar_one(),
            "notices": [(n.id, n.state, n.attempts) for n in (await s.execute(
                select(WebhookEvent).order_by(WebhookEvent.id))).scalars().all()]})


def keys(result):
    return sorted(f["key"] for f in (result or {}).get("findings") or [])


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

    async with db.session() as s:
        from app.db.models import Node
        s.add(Node(id="n1", name="n1", fqdn="n1.example.org", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    agent = FakeAgent()
    engine.configure("agent", drivers={"n1": drive("n1", agent)})
    chief = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    fake.account(SK_TEST, name="Fox Hosting")
    await vault.put("stripe.secret.test", SK_TEST, by=chief["id"])
    await stripelink.connect("test", by=chief["id"])
    for doc in ("terms", "privacy", "acceptable-use", "refunds"):
        await legal.publish(doc, title=f"The {doc}", body=f"All of the {doc}.", by=chief["id"])
    await settings.write({"orders.countries": "NL", "checkout.open": True,
                          "orders.max_unpaid": 2}, by=chief["id"])
    made = await catalogue.create_plan({"code": "nut-1", "name": "Nut", "ram_mb": GB,
                                        "disk_gb": 5})
    await catalogue.set_price(made["id"], currency="eur", term="month", amount_minor=300)
    await pools.set_split("n1", total_mb=64 * GB, system_mb=4 * GB, headroom_mb=4 * GB,
                          house_mb=8 * GB)
    check("the shop is ready to take test orders", await orders.missing("test") == [],
          await orders.missing("test"))
    world = fake.worlds["test"]

    async def tell(notices):
        for event in notices if isinstance(notices, list) else [notices]:
            body, sig = fake.signed("test", event, at=time.time())
            await paynotices.receive("test", body, sig)
        for _ in range(6):
            if not any((await paynotices.drain()).values()):
                break

    async def place(user, ip=""):
        asked = {"plan": "nut-1", "term": "month", "currency": "eur"}
        q = await orders.quote(user, asked)
        return await orders.place(user, {**asked, "country": "NL", "agree": dict(AGREE),
                                         "expect": {"first_minor": q["first_minor"]}}, ip=ip)

    async def buy(user):
        """An order, paid, and a server made in its room."""
        fake.clock = time.time
        number = (await place(user))["order"]["number"]
        await tell(fake.pay("test", fake.page("test", number)["id"]))
        async with db.session() as s:
            order = (await s.execute(select(Order).where(Order.number == number))
                     ).scalar_one()
            sub = (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalar_one()
            room = await s.get(Allowance, sub.allowance_id)
        sid = await engine.create_server(
            name=f"{user['username']}'s world", port=1, memory_mb=room.memory_mb,
            node="n1", kind="customer", allowance={"id": room.id, "user_id": user["id"]})
        await billing.settle(sub.id)            # the first look (copies the invoice)
        return {"number": number, "order": order.id, "id": sub.id, "room": room.id,
                "sid": sid, "user": user, "theirs": sub.stripe_subscription_id}

    people = {n: await customer(f"{n}@example.org") for n in ("ann", "ben", "cat", "dan")}
    ann, ben, cat, dan = [await buy(people[n]) for n in ("ann", "ben", "cat", "dan")]
    t0 = float(int(time.time()))

    # --- 1. the daily check, when all is well ---------------------------------------------------
    before = await books()
    asked_before = len(fake.requests)
    first = await billingcheck.run(now=t0 + 2 * HOUR)
    check("the first check: all five rules hold, test mode read at Stripe, live not "
          "connected", first is not None and first["ok"] and first["findings"] == []
          and first["stripe"] == {"test": "read", "live": "not connected"}, first)
    asked = fake.requests[asked_before:]
    lists = {(r["path"], json.dumps(r["params"], sort_keys=True)) for r in asked}
    check("...Stripe was asked for paid invoices and for charges, since three days back and "
          "up to an hour ago", any(p == "/v1/invoices" and '"status": "paid"' in q
                                   and f'"gte": "{int(t0 + 2 * HOUR - 3 * DAY)}"' in q
                                   and f'"lte": "{int(t0 + HOUR)}"' in q for p, q in lists)
          and any(p == "/v1/charges" for p, _q in lists), sorted(lists)[:4])
    check("...and only asked: nothing was changed at Stripe or here",
          all(r["method"] == "GET" for r in asked) and await books() == before,
          [r["method"] + " " + r["path"] for r in asked if r["method"] != "GET"])
    said = await audits("billing.check")
    check("...the day's result is one entry in the owner's log, and nothing is alerted",
          said == ["The daily check of the billing rules: all five hold."]
          and await audits("billing.alert") == [], said)
    check("not this process's turn again within the day",
          await billingcheck.run(now=t0 + 5 * HOUR) is None)
    shown = await billingcheck.last()
    check("the owner's screen reads when it ran, each rule, and what Stripe was",
          shown["at"] == t0 + 2 * HOUR and shown["ok"] is True
          and shown["counts"] == {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0}
          and len(shown["rules"]) == 5 and shown["stripe"]["test"] == "read", shown)
    await billing.sweep(now=t0 + 2 * HOUR + DAY + 60)
    await billing.sweep(now=t0 + 2 * HOUR + DAY + 120)
    check("billing's round runs it once a day, whichever round comes first",
          len(await audits("billing.check")) == 2, await audits("billing.check"))
    T = t0 + 2 * HOUR + DAY + 120               # the clock the forced checks below run at

    async def again(dt=60):
        nonlocal T
        T += dt
        return await billingcheck.run(now=T, force=True)

    async def alerts_since(n):
        return (await audits("billing.alert"))[n:]

    # --- 2. rule 1: no sold server without a paid order or the owner's grant --------------------
    async with db.session() as s:
        hand = Allowance(user_id=people["cat"]["id"], node_id="n1", memory_mb=GB, note="")
        s.add(hand)
        await s.flush()
        hand_id = hand.id
    granted = await allowances.grant(customer_id=people["dan"]["id"], node_id="n1",
                                     memory_mb=GB, granted_by=chief)
    await edit(Subscription, ann["id"], status="cancelled")      # and its room kept
    await edit(Allowance, ben["room"], server_id=None)           # ben's server, no room's
    fake.clock = time.time
    await place(people["dan"])                                   # a hold: nobody's yet
    n = len(await audits("billing.alert"))
    before = await books()
    got = await again()
    check("rule 1: a room nobody granted or paid for, a sold room whose subscription is "
          "over and a customer's server no room holds are found; the owner's own grant, "
          "and room held for an order being paid, are not",
          keys(got) == sorted([f"1:room:{hand_id}", f"1:room:{ann['room']}",
                               f"1:server:{ben['sid']}"])
          and f"1:room:{granted['id']}" not in keys(got), keys(got))
    new = await alerts_since(n)
    check("...each is said once in the owner's log, by its rule",
          len(new) == 3 and all(a.startswith("Rule 1 (no sold server") for a in new), new)
    check("...the check changed none of it", await books() == before)
    said = (await audits("billing.check"))[-1]
    check("...and the day's entry says how many, per rule, and that each was alerted",
          "found 3 thing(s)" in said and "rule 1: 3" in said and "3 new today" in said, said)
    first_since = {f["key"]: f["since"] for f in got["findings"]}
    got = await again()
    check("checked again: still found, not said again, found since the first time",
          len(keys(got)) == 3 and await alerts_since(n + 3) == []
          and {f["key"]: f["since"] for f in got["findings"]} == first_since, got)
    async with db.session() as s:
        (await s.get(Allowance, hand_id)).revoked_at = db.from_epoch(T)
        (await s.get(Subscription, ann["id"])).status = "active"
        (await s.get(Allowance, ben["room"])).server_id = ben["sid"]
    got = await again()
    check("put right: nothing is found", got["ok"] and keys(got) == [], keys(got))
    await edit(Subscription, ann["id"], status="cancelled")
    got = await again()
    check("...and one that comes back is said again, from now",
          keys(got) == [f"1:room:{ann['room']}"] and len(await alerts_since(n + 3)) == 1
          and got["findings"][0]["since"] == T
          and got["findings"][0]["since"] != first_since[f"1:room:{ann['room']}"], got)
    await edit(Subscription, ann["id"], status="active")

    # --- 3. rule 2: no paid order without its room, or a refund -----------------------------------
    await edit(Subscription, cat["id"], order_id=None)            # paid; no subscription
    await edit(Order, dan["order"], state="setup_failed")         # failed; no refund
    await edit(Subscription, ben["id"], allowance_id=None)        # paying; no room
    await edit(Allowance, dan["room"], revoked_at=db.from_epoch(T))  # paying; room taken
    n = len(await audits("billing.alert"))
    got = await again()
    want = [f"2:order:{cat['number']}", f"2:refund:{dan['number']}", f"2:room:{ben['id']}",
            f"2:room:{dan['id']}"]
    check("rule 2: a paid order with no subscription, a failed one with no refund and a "
          "subscription that pays for no room are found",
          all(k in keys(got) for k in want), keys(got))
    check("...(the room the third held is then nobody's, and the fourth's server is "
          "no room's: rule 1)", f"1:room:{ben['room']}" in keys(got)
          and f"1:server:{dan['sid']}" in keys(got) and len(keys(got)) == 6, keys(got))
    new = await alerts_since(n)
    check("...and said, by number, never by Stripe's ids",
          len(new) == 6 and any(cat["number"] in a for a in new)
          and not any("sub_" in a or "cs_test" in a for a in new), new)
    await edit(Subscription, cat["id"], order_id=cat["order"])
    await edit(Order, dan["order"], state="paid")
    await edit(Subscription, ben["id"], allowance_id=ben["room"])
    await edit(Allowance, dan["room"], revoked_at=None)
    check("put right: nothing is found", (await again())["ok"])

    # --- 4. rule 4: one notice changes things once ----------------------------------------------
    async with db.session() as s:
        s.add(WebhookEvent(provider="stripe", event_id="evt_stalled1", type="invoice.paid",
                           mode="test", state="received", attempts=0, note="",
                           received_at=db.from_epoch(T - 4 * DAY), payload={}))
        s.add(WebhookEvent(provider="stripe", event_id="evt_failed1", type="invoice.paid",
                           mode="test", state="failed", attempts=12, note="x",
                           received_at=db.from_epoch(T - 5 * DAY), payload={}))
        await s.flush()
        stalled_id = (await s.execute(select(WebhookEvent.id).where(
            WebhookEvent.event_id == "evt_stalled1"))).scalar_one()
    got = await again()
    check("rule 4: a notice still waiting days after it came (nothing is applying them) is "
          "found; the failed ones are counted", keys(got) == [f"4:stalled:{stalled_id}"]
          and got["failed_notices"] == 1, (keys(got), got["failed_notices"]))
    async with db.session() as s:
        (await s.get(WebhookEvent, stalled_id)).state = "applied"

    # --- 5. rule 5: test never touches live -----------------------------------------------------
    async with db.session() as s:
        copy = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.subscription_id == ann["id"]))).scalars().first()
        copy.mode = "live"
        copy_id = copy.id
        # cat's subscription goes to live: its order, and its own invoice's
        # copy, are then of the other mode than it.
        cat_copy = (await s.execute(select(InvoiceCopy.id).where(
            InvoiceCopy.subscription_id == cat["id"]))).scalars().first()
        (await s.get(Subscription, cat["id"])).mode = "live"
        (await s.get(Order, dan["order"])).checkout_session_id = "cs_live_" + "z" * 20
        refund = Refund(mode="live", order_id=ben["order"], reason="owner", currency="eur",
                        state="done", attempts=0, note="")
        s.add(refund)
        await s.flush()
        refund_id = refund.id
    got = await again()
    check("rule 5: an invoice copy, a subscription, a refund and a payment page of "
          "another mode than what they belong to are found",
          keys(got) == sorted([f"5:invoice:{copy_id}", f"5:invoice:{cat_copy}",
                               f"5:sub:{cat['number']}", f"5:page:{dan['number']}",
                               f"5:refund:{refund_id}"]),
          keys(got))
    async with db.session() as s:
        (await s.get(InvoiceCopy, copy_id)).mode = "test"
        (await s.get(Subscription, cat["id"])).mode = "test"
        (await s.get(Order, dan["order"])).checkout_session_id = "cs_test_" + "z" * 20
        await s.delete(await s.get(Refund, refund_id))
    check("put right: nothing is found", (await again())["ok"])

    # --- 6. rule 3: no payment at Stripe that is not ours ----------------------------------------
    paid_at = T + 10
    fake.clock = lambda: paid_at
    customer_id = world.of("subscriptions")[ann["theirs"]]["customer"]
    by_hand = fake.invoice_by_hand("test", customer_id, 2500)
    charge = fake.by_hand("test", customer_id, 700)
    fake.renew("test", ann["theirs"])                      # a renewal: ours
    n = len(await audits("billing.alert"))
    got = await again(1800)
    check("rule 3: paid in the last hour is not looked at yet (its notice may be on its "
          "way)", got["ok"], keys(got))
    got = await again(2 * HOUR)
    check("...looked at once it is an hour old: an invoice made by hand at Stripe and a "
          "payment taken outside any invoice are found; the renewal of a subscription of "
          "ours is not",
          keys(got) == sorted([f"3:test:invoice:{by_hand['id']}",
                               f"3:test:charge:{charge['id']}"]), keys(got))
    new = await alerts_since(n)
    check("...said once each, with what the owner needs to find it at Stripe",
          len(new) == 2 and any(by_hand["number"] in a and "EUR 25.00" in a for a in new)
          and any(charge["id"] in a and "EUR 7.00" in a for a in new), new)
    got = await again(2 * HOUR)
    check("...the next check reads on from there, and keeps them on the list unsaid",
          len(keys(got)) == 2 and await alerts_since(n + 2) == [], keys(got))
    fake.fail(500, times=50, only="/v1/invoices", method="GET")
    through = (await billingcheck.last())
    got = await again()
    said = (await audits("billing.check"))[-1]
    check("Stripe cannot be read: its part waits for the next day, the books are still "
          "checked, and what was found stays found",
          got["stripe"]["test"].startswith("could not be read") and len(keys(got)) == 2
          and "looked at again tomorrow" in said, (got["stripe"], said))
    fake._script.clear()
    got = await again()
    check("...read again once it answers", got["stripe"]["test"] == "read", got["stripe"])
    T += 8 * DAY
    got = await again()
    check("a week on, what was found at Stripe leaves the list (it stays in the log)",
          got["ok"], keys(got))
    del through

    # --- 7. the notice address: refused, logged, counted, and alerted ----------------------------
    n = len(await audits("billing.alert"))
    S = T

    async def knock(at, mode="test"):
        try:
            await paynotices.receive(mode, b'{"id": "evt_x"}', "t=1,v1=0000", now=at)
        except paynotices.Refused as e:
            return e.status
        return 200

    spaced = [await knock(S + i * 60) for i in range(20)]
    check("calls without Stripe's signature are refused (400), and twenty spread over "
          "twenty minutes do not alert", set(spaced) == {400} and await alerts_since(n) == [],
          spaced)
    async with db.session() as s:
        row = await s.get(Meta, paynotices.REFUSED_KEY + "test")
    check("...counting them is not a write per call", row is None)
    burst = [await knock(S + 2000 + i) for i in range(20)]
    new = await alerts_since(n)
    check("twenty within ten minutes tell the owner, once",
          set(burst) == {400} and len(new) == 1 and "20 calls to the test address" in new[0]
          and "whsec_" not in new[0], new)
    [await knock(S + 2100 + i) for i in range(20)]
    check("...not again within the hour", len(await alerts_since(n)) == 1)
    [await knock(S + 2000 + HOUR + 1 + i) for i in range(20)]
    check("...and again after it", len(await alerts_since(n)) == 2)
    no_secret = await knock(S + 9000, mode="live")
    check("a refusal for want of our own signing secret (503) is not counted",
          no_secret == 503, no_secret)
    await paynotices._add_up()
    status = await paynotices.status()
    check("the worker's round adds the count up for the Payments screen (any process)",
          status["modes"]["test"]["refused"]["count"] == 80
          and status["modes"]["test"]["refused"]["last"] == S + 2000 + HOUR + 20
          and status["modes"]["test"]["refused"]["first"] == S
          and status["modes"]["live"]["refused"]["count"] == 0,
          status["modes"]["test"]["refused"])
    await knock(S + 9999)
    await paynotices._add_up()
    check("...and keeps adding", (await paynotices.refused_counts())["test"]["count"] == 81)

    # A notice whose work fails every time is given up on, and the owner told.
    kind = "invoice.paid"
    kept = paynotices._handlers[kind]

    async def boom(_notice):
        raise RuntimeError("no")
    paynotices._handlers[kind] = boom
    try:
        event = fake.event("test", kind, {"id": "in_boom", "object": "invoice"})
        await paynotices.store("test", event)
        async with db.session() as s:
            row = (await s.execute(select(WebhookEvent).where(
                WebhookEvent.event_id == event["id"]))).scalar_one()
            row.attempts = paynotices.MAX_ATTEMPTS - 1
            boom_id = row.id
        n = len(await audits("billing.alert"))
        await paynotices.drain(now=time.time() + 1)
    finally:
        paynotices._handlers[kind] = kept
    new = await alerts_since(n)
    check("a notice that could not be applied in all its tries tells the owner which, and "
          "where to run it again", (await edit_state(boom_id)) == "failed" and len(new) == 1
          and f"payment notice #{boom_id} (invoice.paid, test)" in new[0]
          and "RuntimeError" in new[0] and "Run again" not in new[0]
          and "Payment notices" in new[0], new)

    # --- 8. orders from one network -----------------------------------------------------------
    orders.ORDER_NETWORK = throttle.Limit("order.network.t1", free=3, window=3600)
    crowd = [await customer(f"net{i}@example.org") for i in range(9)]
    fake.clock = time.time

    async def try_place(user, ip):
        try:
            await place(user, ip=ip)
            return 200
        except orders.OrderError as e:
            return (e.status, e.error)

    from_one = [await try_place(crowd[i], "203.0.113.7") for i in range(4)]
    check("one network starts so many orders an hour, whatever accounts it uses",
          from_one[:3] == [200] * 3 and from_one[3] == (429, "slow_down"), from_one)
    check("...another network is not held up by it",
          await try_place(crowd[3], "198.51.100.2") == 200)
    v6 = [await try_place(crowd[4 + i], f"2001:db8:5:7::{i + 1}") for i in range(4)]
    check("...an IPv6 network is its whole /64", v6[:3] == [200] * 3
          and v6[3] == (429, "slow_down"), v6)

    # --- 9. over HTTP ----------------------------------------------------------------------------
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return token, f"{surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, door, cookie=None, body=None):
            heads = {"host": HOSTS[door]}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads,
                                   json=body if method != "GET" else None)
            try:
                return r.status_code, r.json(), r.text
            except ValueError:
                return r.status_code, {}, r.text

        main._open_state.update(open=True, at=time.monotonic())

        # The owner's screen and "Check now".
        setup = await access.begin_setup("chief", PW)
        await access.enable("chief", access.code_at(setup["secret"], time.time()))
        chief = await auth.find_user("chief")
        token, cfg = await sign_in(chief, "config")
        s_, got_, _t = await call("GET", "/api/config/payments", "config", cfg)
        check("the Payments screen carries the last check and the refused calls",
              s_ == 200 and got_["check"]["rules"]["3"] == billingcheck.RULES[3]
              and got_["notices"]["modes"]["test"]["refused"]["count"] >= 81, s_)
        s1, no_, _t = await call("POST", "/api/config/payments/rules", "config", cfg, {})
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
        await unlock.open_(token, "chief", access.code_at(setup["secret"], time.time()))
        s2, now_, _t = await call("POST", "/api/config/payments/rules", "config", cfg, {})
        _t, c_ann = await sign_in(people["ann"], "console")
        s3, _b, _t = await call("POST", "/api/config/payments/rules", "console", c_ann, {})
        check("\"Check now\" needs the owner's session unlocked, runs at once, and is "
              "nowhere but config", s1 == 403 and no_.get("error") == "locked"
              and s2 == 200 and now_["check"]["at"] and s3 == 404, (s1, no_, s2, s3))

        # One network, over HTTP: the route passes the caller's address.
        orders.ORDER_NETWORK = throttle.Limit("order.network.t2", free=2, window=3600)
        many = [await customer(f"web{i}@example.org") for i in range(3)]
        seen = []
        for user in many:
            _t, cookie = await sign_in(user, "console")
            q_ = {"plan": "nut-1", "term": "month", "currency": "eur"}
            s_, quote, _t = await call("POST", "/api/console/shop/quote", "console", cookie, q_)
            s_, got_, _t = await call("POST", "/api/console/orders", "console", cookie, {
                **q_, "country": "NL", "agree": dict(AGREE),
                "expect": {"first_minor": quote.get("first_minor")}})
            seen.append((s_, got_.get("error")))
        check("over HTTP, the order route counts the caller's network",
              [s for s, _e in seen] == [200, 200, 429] and seen[2][1] == "slow_down", seen)

        # --- the two-customer sweep: every console route that names a thing ---------------------
        a_token, c_a = await sign_in(people["ann"], "console")
        _t, c_b = await sign_in(people["ben"], "console")
        s_, bills, _t = await call("GET", "/api/console/billing/invoices", "console", c_a)
        auth.audit_actor.set(people["ann"]["username"])
        auth.audit_door.set(surfaces.CONSOLE)
        job = registry.create("probe", "Ann's job")

        async def idle(_job):
            return {"ok": True}
        registry.start(job, idle)
        auth.audit_actor.set("")
        auth.audit_door.set("")
        device = next(d for d in await auth.devices(people["ann"]["id"], a_token)
                      if d["current"])
        names = {"number": ann["number"], "invoice_id": str(bills["invoices"][0]["id"]),
                 "server_id": ann["sid"], "allowance_id": str(ann["room"]),
                 "job_id": job.id, "device_id": device["id"], "action": "start_server",
                 # A backup's and a schedule's id sit under her server in the
                 # path, and the wall refuses the server before anything reads
                 # them: any id of the right shape stands in.
                 "snapshot_id": "20260101-000000", "schedule_id": "1"}
        public = {"/api/hooks/stripe/{mode}", "/api/console/legal/{document}",
                  # The catalogue: these name a project on CurseForge, Modrinth
                  # or Hangar, nobody's thing here.
                  "/api/mods/{source}/{project_id}/versions",
                  "/api/mods/{source}/{project_id}/detail",
                  "/api/plugins/{project_id}/versions"}
        # A body that passes what each route checks before whose the thing is,
        # so that what refuses the other customer is the owner check itself.
        ANY_BODY = {"name": "Probe", "loader": "paper", "minecraft": "1.21.1",
                    "plan": "nut-1", "email": "ben@example.org", "confirm": "Probe"}
        tried, unknown, leaks = [], [], []
        for route in main.app.routes:
            path, methods = getattr(route, "path", ""), getattr(route, "methods", None)
            if "{" not in path or not methods or path in public:
                continue
            params = re.findall(r"\{([a-z_]+)(?::[^}]*)?\}", path)
            for method in sorted(methods - {"HEAD"}):
                probe = re.sub(r"\{([a-z_]+)(:[^}]*)?\}", "x1", path)
                if surfaces.CONSOLE not in policy.doors_of(method, probe):
                    continue
                if any(p not in names for p in params):
                    unknown.append(f"{method} {path}")
                    continue
                concrete = re.sub(r"\{([a-z_]+)(:[^}]*)?\}",
                                  lambda m_: names[m_.group(1)], path)
                s_, _b, text_ = await call(method, concrete, "console", c_b, ANY_BODY)
                tried.append((method, path, s_))
                if s_ not in (403, 404) or ann["number"] in text_ \
                        or "ann@example.org" in text_ or ann["sid"] in text_:
                    leaks.append((method, path, s_, text_[:120]))
        check("every console route that names a thing knows its names here (a new one "
              "joins this sweep, or this check fails)", unknown == [], unknown)
        check(f"another customer is refused all {len(tried)} of them with the first one's "
              "names, and sees nothing of the first one's in any answer",
              len(tried) >= 25 and leaks == [], leaks)
        own = [await call("GET", p, "console", c_a) for p in (
            f"/api/console/orders/{ann['number']}", f"/api/console/servers/{ann['sid']}",
            f"/api/console/jobs/{job.id}", f"/api/console/billing/{ann['number']}/plans")]
        check("...while the first customer reaches their own by the same names (so the "
              "names are real)", [s for s, _b, _t in own] == [200] * 4,
              [(s, t[:80]) for s, _b, t in own])
        s_, _b, _t = await call("GET", "/api/console/overview", "console", c_a)
        check("...and the first customer is still signed in on that device", s_ == 200, s_)
        async with db.session() as s:
            mine_ = (await s.execute(select(Allowance).where(
                Allowance.user_id == people["ben"]["id"], Allowance.revoked_at.is_(None))
            )).scalars().all()
        check("...nothing was made in the first one's room by the other",
              all(r.id != ann["room"] for r in mine_)
              and (await row_of(Allowance, ann["room"])).server_id == ann["sid"])

    # --- 10. what nobody should see ------------------------------------------------------------
    logged = "\n".join(await audits("billing.alert") + await audits("billing.check"))
    check("no key or signing secret is in any of it",
          "sk_test" not in logged and "whsec_" not in logged)
    return all(out)


async def edit_state(notice_id):
    async with db.session() as s:
        return (await s.get(WebhookEvent, notice_id)).state


async def row_of(model, key):
    async with db.session() as s:
        return await s.get(model, key)


if __name__ == "__main__":
    ok = asyncio.run(main_())
    print(f"\n{sum(out)}/{len(out)} checks passed")
    sys.exit(0 if ok else 1)
