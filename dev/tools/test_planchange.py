#!/usr/bin/env python3
"""Plan changes: a bigger plan now, a smaller one from the renewal
(app/planchange.py).

What must hold:

  * the console lists the plans a subscription can move to, at its own
    currency and term, and says which are bigger and which have no room;
  * a quote asks Stripe what an upgrade comes to at one moment, and the
    upgrade is charged at that same moment, so what was shown is what is
    charged; a quote is good for ten minutes and is checked again in full;
  * an upgrade's extra memory is HELD on the server's machine before Stripe
    is asked, becomes the room's only when Stripe says the charge went
    through, and goes back when it did not (declined, never paid in half
    an hour, Stripe's own time ran out, "Never mind", the subscription
    ended); one paid meanwhile stands;
  * a server grows on its next start: its record and its machine are told
    the new size when the upgrade is paid;
  * a downgrade is set at Stripe at once with nothing charged, its files
    are measured when it is asked for and again days before the renewal,
    and at the renewal the room shrinks and a running server is restarted
    once (killed if it will not stop), counted at its OLD size until then;
  * a coupon that runs on is worked out again on the new price, for as
    long as it had left, never under the floor;
  * one change at a time; only the subscription's customer; the owner
    moves a subscription to another price of its plan with a fresh code;
  * no Stripe id, address or key ends up in a log line or a mail.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_planchange.py
"""
import asyncio
import datetime as dt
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
from sqlalchemy import select  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import (access, allowances, auth, billing, catalogue, db, engine, legal,  # noqa: E402
                 mail, orders, paynotices, planchange, pools, settings, stripeapi,
                 stripelink, surfaces, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, OutboundMail, PlanChange,  # noqa: E402
                           Server, Subscription, User, WebhookEvent)
from app.engine import agent as agent_driver  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from agent.containers import limits_of  # noqa: E402 -- what the machine reads

out = []
PW = "a fine long passphrase"
GB = 1024
BYTES_GB = 1024 ** 3
DAY = 86400
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
AGREE = {"terms": 1, "privacy": 1, "acceptable-use": 1, "minecraft-eula": "1",
         "start-now": "1"}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    """A node's agent: what it was told, what is running on it, and how
    much its servers' folders hold."""

    def __init__(self):
        self.network = {"closed": True, "enforced": True, "why": "checked"}
        self.specs, self.running, self.calls = {}, set(), []
        self.usage = {}             # server id -> bytes in its folder
        self.down = False           # the machine does not answer
        self.deaf = set()           # servers that will not stop when asked

    async def call(self, method, path, *, timeout=60, **kw):
        if self.down:
            raise EngineError("node n1 is not answering (ConnectError)", 503)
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
                return {"folders": [], "total_bytes": int(self.usage.get(sid, 0))}
            if method == "PUT":
                self.specs[sid] = dict(body)
                return {}
            if method == "POST" and parts[3:] == ["power"]:
                action = body["action"]
                if action in ("start", "restart"):
                    if self.specs.get(sid, {}).get("suspended"):
                        raise EngineError("This server is suspended.", 409)
                    self.running.add(sid)
                elif action == "kill" or (action == "stop" and sid not in self.deaf):
                    self.running.discard(sid)
                return {}
            if method == "DELETE":
                self.running.discard(sid)
                self.specs.pop(sid, None)
                return {}
            if method == "GET":
                return {"stats": {"running": sid in self.running}}
        return {}

    def asked(self, sid, action=None):
        return [b["action"] for m, p, b in self.calls
                if p == f"/v1/servers/{sid}/power" and (action is None or b["action"] == action)]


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
    except allowances.AllowanceError as e:
        return e.status, e.body.get("error"), str(e)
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


async def change_of(number):
    async with db.session() as s:
        return (await s.execute(select(PlanChange).where(
            PlanChange.number == number))).scalar_one()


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
                          "discount.floor_pct": 60}, by=owner["id"])
    plans = {}
    for code, name, ram, disk, amount in (
            ("nut-1", "Nut", GB, 5, 300), ("oak-2", "Oak", 2 * GB, 10, 600),
            ("elm-2", "Elm", 2 * GB, 10, 900), ("pip-1", "Pip", GB, 5, 400),
            ("whale", "Whale", 30 * GB, 100, 5000), ("gem-1", "Gem", GB, 5, 900000)):
        made = await catalogue.create_plan({"code": code, "name": name, "ram_mb": ram,
                                            "disk_gb": disk})
        await catalogue.set_price(made["id"], currency="eur", term="month",
                                  amount_minor=amount)
        plans[code] = made
    stamp0 = time.time()
    await catalogue.create_coupon({"code": "ALWAYS", "kind": "percent", "value": 10,
                                   "payments": 0}, floor_pct=60, now=stamp0)
    await catalogue.create_coupon({"code": "BIG", "kind": "amount", "value": 250,
                                   "currency": "eur", "payments": 3}, floor_pct=60,
                                  now=stamp0)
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

    async def buy(user, plan="nut-1", coupon=None, server=True):
        """An order, paid, and a server made (and started) in its room.
        Bought on the real clock (a payment page lives for half an hour of it)."""
        fake.clock = time.time
        asked = {"plan": plan, "term": "month", "currency": "eur"}
        if coupon:
            asked["coupon"] = coupon
        q = await orders.quote(user, asked)
        placed = await orders.place(user, {**asked, "country": "NL", "agree": dict(AGREE),
                                           "expect": {"first_minor": q["first_minor"]}})
        number = placed["order"]["number"]
        await tell(fake.pay("test", fake.page("test", number)["id"]))
        fake.clock = lambda: T["t"]
        async with db.session() as s:
            from app.db.models import Order
            order = (await s.execute(select(Order).where(Order.number == number))
                     ).scalar_one()
            sub = (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalar_one()
            room = await s.get(Allowance, sub.allowance_id)
        got = {"number": number, "id": sub.id, "theirs": sub.stripe_subscription_id,
               "room": sub.allowance_id, "user": user, "sid": None, "status": sub.status}
        if server:
            got["sid"] = await engine.create_server(
                name=f"{user['username']}'s world", port=1, memory_mb=room.memory_mb,
                node="n1", kind="customer", allowance={"id": got["room"],
                                                       "user_id": user["id"]})
            await engine.power(got["sid"], "start")
        return got

    def theirs(it):
        return world.of("subscriptions")[it["theirs"]]

    def item_of(it):
        return theirs(it)["items"]["data"][0]

    def end_of(it):
        return item_of(it)["current_period_end"]

    def price_now(it):
        return item_of(it)["price"]["unit_amount"]

    async def sub_(it):
        return await row(Subscription, it["id"])

    async def room_(it):
        return await row(Allowance, it["room"])

    async def srv_(it):
        return await row(Server, it["sid"])

    async def free_sold():
        return (await pools.overview())[0]["pools"][pools.COMMERCIAL]["free_mb"]

    async def mine(it):
        return [x for x in await billing.mine(it["user"]) if x["order"] == it["number"]][0]

    async def up(it, code="oak-2", charge=None):
        """A quote and a yes to it, with the figure the quote showed."""
        q = await planchange.quote(it["user"], it["number"], {"plan": code})
        if charge:
            fake.charges.append(charge)
        since = len(events)
        done = await planchange.confirm(it["user"], it["number"], {
            "change": q["number"], "expect": {"due_minor": q["due_minor"]}})
        return q, done, since

    async def down(it, code="nut-1"):
        q = await planchange.quote(it["user"], it["number"], {"plan": code})
        done = await planchange.confirm(it["user"], it["number"], {
            "change": q["number"], "expect": {"then_minor": q["then_minor"]}})
        return q, done

    names = ("ann", "ben", "cat", "dan", "eve", "fay", "gus", "hal", "ivy", "jon", "kim",
             "lee", "mia", "ned", "oli", "pat", "quin", "rae", "sam", "tom", "uma", "vic")
    people = {n: await customer(f"{n}@example.org") for n in names}
    ann, ben, cat, dan, eve, fay = [await buy(people[n]) for n in (
        "ann", "ben", "cat", "dan", "eve", "fay")]
    gus, hal, ivy = [await buy(people[n], "oak-2") for n in ("gus", "hal", "ivy")]
    jon = await buy(people["jon"], "oak-2", server=False)
    kim = await buy(people["kim"], "oak-2")
    lee = await buy(people["lee"])
    mia = await buy(people["mia"], coupon="ALWAYS")
    ned = await buy(people["ned"], "oak-2", coupon="BIG")
    oli = await buy(people["oli"], "oak-2")
    pat = await buy(people["pat"])
    quin, rae = [await buy(people[n], "pip-1") for n in ("quin", "rae")]
    sam, tom = [await buy(people[n]) for n in ("sam", "tom")]
    uma = await buy(people["uma"], coupon="ALWAYS")
    vic = await buy(people["vic"], "pip-1")
    everyone = [ann, ben, cat, dan, eve, fay, gus, hal, ivy, jon, kim, lee, mia, ned, oli,
                pat, quin, rae, sam, tom, uma, vic]
    check("twenty-two orders were paid, each with an active subscription",
          all(x["status"] == "active" for x in everyone), [x["status"] for x in everyone])
    T["t"] = float(int(time.time())) + 5
    await billing.sweep()                     # the first look at each

    # --- 1. what can be moved to ----------------------------------------------------------
    opts = await planchange.options(ann["user"], ann["number"])
    by_code = {p["code"]: p for p in opts["plans"]}
    check("the plans a subscription can move to: the others at its currency and term, "
          "each saying whether it is bigger and whether there is room for it",
          opts["why_not"] is None and opts["current"]["code"] == "nut-1"
          and opts["current"]["amount_minor"] == 300 and opts["currency"] == "eur"
          and opts["term"] == "month" and "nut-1" not in by_code
          and by_code["oak-2"]["kind"] == "up" and by_code["oak-2"]["fits"] is True
          and by_code["oak-2"]["amount_minor"] == 600
          and by_code["whale"]["kind"] == "up" and by_code["whale"]["fits"] is False
          and by_code["pip-1"]["kind"] == "up", opts)
    opts = await planchange.options(gus["user"], gus["number"])
    by_code = {p["code"]: p for p in opts["plans"]}
    check("...from a bigger plan, a smaller one is a move down, and one of the same memory "
          "at a higher price is a move up",
          by_code["nut-1"]["kind"] == "down" and by_code["nut-1"]["fits"] is True
          and by_code["elm-2"]["kind"] == "up" and "oak-2" not in by_code, by_code)
    check("...and nothing of the machine is shown (no node, no pool)",
          not any(w in json.dumps(opts) for w in ("n1", "pool", "free_mb", "node")), opts)
    view = await mine(ann)
    check("the Billing page says a plan can be changed, and nothing is waiting",
          view["can_change"] is True and view["change"] is None, view)
    check("somebody else's subscription has no plans to show",
          (await refused(planchange.options(people["ben"], ann["number"])))[:2]
          == (404, "not_found"))

    # --- 2. an upgrade paid at once ----------------------------------------------------------
    free0 = await free_sold()
    q = await planchange.quote(ann["user"], ann["number"], {"plan": "oak-2"})
    left = (end_of(ann) - T["t"]) / (end_of(ann) - item_of(ann)["current_period_start"])
    check("an upgrade's quote: what is charged now, worked out by Stripe for the time "
          "left, and what each renewal costs after",
          q["kind"] == "up" and q["state"] == "quoted" and 0 < q["due_minor"] <= 300
          and abs(q["due_minor"] - round(300 * left)) <= 1 and q["then_minor"] == 600
          and q["extra_mb"] == GB and q["plan"]["name"] == "Oak"
          and q["was"]["name"] == "Nut" and q["good_until"] == T["t"] + 600
          and "files" not in q, q)
    check("...and asking costs nothing: no memory held, nothing changed at Stripe",
          await free_sold() == free0 and price_now(ann) == 300
          and theirs(ann)["pending_update"] is None)
    no = await refused(planchange.confirm(ann["user"], ann["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"] + 1}}))
    check("a yes to a figure other than the quote's is refused, and nothing happens",
          no[:2] == (409, "price_changed") and price_now(ann) == 300, no)
    no = await refused(planchange.confirm(ann["user"], ann["number"], {
        "change": "C-NOTAQUOTE", "expect": {"due_minor": q["due_minor"]}}))
    no2 = await refused(planchange.confirm(people["ben"], ann["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}}))
    check("...so is a quote that is not there, and somebody else's subscription",
          no[:2] == (409, "quote_gone") and no2[:2] == (404, "not_found"), (no, no2))
    T["t"] += 601
    no = await refused(planchange.confirm(ann["user"], ann["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}}))
    check("...and a quote more than ten minutes old", no[:2] == (409, "quote_old"), no)
    q, done, since = await up(ann)
    paid = world.of("invoices")[theirs(ann)["latest_invoice"]]
    check("yes to an upgrade: Stripe charged exactly what the quote said, at once",
          paid["status"] == "paid" and paid["total"] == q["due_minor"]
          and paid["billing_reason"] == "subscription_update" and price_now(ann) == 600
          and done["url"] is None, (paid["total"], q["due_minor"], done["url"]))
    a_room, a_srv, a_sub = await room_(ann), await srv_(ann), await sub_(ann)
    check("...and the room, the server's record and the subscription are on the new plan",
          done["change"]["state"] == "done" and a_room.memory_mb == 2 * GB
          and a_room.plan_id == plans["oak-2"]["id"]
          and a_room.plan_limits["disk_gb"] == 10
          and a_srv.limits["memory_mb"] == 2 * GB and a_srv.limits["disk_gb"] == 10
          and a_sub.plan_id == plans["oak-2"]["id"],
          (done["change"], a_room.memory_mb, a_srv.limits))
    check("...its machine is told the new size (it takes it at the next start), its disk "
          "in the unit the machine's watchdog reads",
          agent.specs[ann["sid"]]["memory_mb"] == 2 * GB
          and agent.specs[ann["sid"]]["limits"]["disk_gb"] == 10
          and limits_of(agent.specs[ann["sid"]])["disk_mb"] == 10 * 1024
          and ann["sid"] in agent.running and agent.asked(ann["sid"]) == ["start"],
          agent.specs[ann["sid"]])
    check("...the pool counts it at its new size, and no hold is left over",
          await free_sold() == free0 - GB, (await free_sold(), free0))
    async with db.session() as s:
        holds = (await s.execute(select(Allowance).where(
            Allowance.hold_until.is_not(None), Allowance.revoked_at.is_(None)))
        ).scalars().all()
    check("...(no hold of any change is still being kept)", holds == [],
          [(h.id, h.note) for h in holds])
    view = await mine(ann)
    check("the Billing page shows the new plan and its price",
          view["plan"] == "Oak" and view["price"]["minor"] == 600
          and view["change"] is None and view["can_change"] is True, view)
    letters = await mails("plan_changed", "ann@example.org")
    check("...and its customer is mailed once: the new plan, the old one, what it renews at",
          len(letters) == 1 and "Oak" in letters[0][2] and "Nut" in letters[0][2]
          and "EUR 6.00" in letters[0][2], letters)
    no = await refused(planchange.confirm(ann["user"], ann["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}}))
    check("a quote said yes to once cannot be said yes to again",
          no[:2] == (409, "quote_gone"), no)
    await tell_since(since)
    check("Stripe's notices of it change nothing more",
          len(await mails("plan_changed", "ann@example.org")) == 1
          and (await room_(ann)).memory_mb == 2 * GB)
    opts = await planchange.options(ann["user"], ann["number"])
    check("...and from there, the plan it came from is a move down",
          {p["code"]: p["kind"] for p in opts["plans"]}.get("nut-1") == "down"
          and opts["current"]["code"] == "oak-2", opts)

    # --- 3. an upgrade whose charge does not go through at once ----------------------------
    free0 = await free_sold()
    q, done, since = await up(ben, charge="decline")
    b = await change_of(q["number"])
    check("a declined charge: the change waits for it, with Stripe's page to pay it on",
          done["change"]["state"] == "paying" and b.invoice_id
          and done["url"] == world.of("invoices")[b.invoice_id]["hosted_invoice_url"]
          and done["change"]["pay_until"] == T["t"] + 1800
          and theirs(ben)["pending_update"] is not None and price_now(ben) == 300, done)
    check("...its extra memory is held on the machine meanwhile, and the room is as it was",
          await free_sold() == free0 - GB and (await room_(ben)).memory_mb == GB
          and (await srv_(ben)).limits["memory_mb"] == GB, (await free_sold(), free0))
    view = await mine(ben)
    check("...the Billing page shows it waiting, and no other change can be asked",
          view["change"]["state"] == "paying" and view["can_change"] is False
          and (await refused(planchange.quote(ben["user"], ben["number"],
                                              {"plan": "elm-2"})))[:2]
          == (409, "change_waiting"), view)
    link = await planchange.pay_link(ben["user"], ben["number"])
    check("\"Pay\" asks Stripe for the page again", link["url"] == done["url"]
          and link["change"]["state"] == "paying", link)
    await tell_since(since)
    check("Stripe's notice that it failed changes nothing",
          (await change_of(q["number"])).state == "paying")
    since = len(events)
    await tell(fake.pays("test", b.invoice_id))
    check("paid on Stripe's page: Stripe applies the change, and so does BlessForge",
          (await change_of(q["number"])).state == "done" and price_now(ben) == 600
          and (await room_(ben)).memory_mb == 2 * GB
          and (await srv_(ben)).limits["memory_mb"] == 2 * GB
          and await free_sold() == free0 - GB
          and len(await mails("plan_changed", "ben@example.org")) == 1,
          (await change_of(q["number"])).state)

    # Never paid: called off when its half hour is up.
    free0 = await free_sold()
    q_cat, done, since = await up(cat, charge="action")
    c_inv = (await change_of(q_cat["number"])).invoice_id
    check("a charge the bank wants the customer for waits the same way",
          done["change"]["state"] == "paying" and done["url"]
          and await free_sold() == free0 - GB, done)
    # Dan's is declined too, then paid on Stripe's page, and that notice is lost.
    q_dan, done_dan, _s = await up(dan, charge="decline")
    d_inv = (await change_of(q_dan["number"])).invoice_id
    fake.pays("test", d_inv)
    T["t"] += 1799
    await billing.sweep()
    check("not before its half hour is up", (await change_of(q_cat["number"])).state
          == "paying")
    T["t"] += 2
    await billing.sweep()
    c = await change_of(q_cat["number"])
    check("then it is called off: the charge voided at Stripe, the held memory back, the "
          "plan as it was",
          c.state == "failed" and world.of("invoices")[c_inv]["status"] == "void"
          and theirs(cat)["pending_update"] is None and price_now(cat) == 300
          and (await room_(cat)).memory_mb == GB, (c.state, c.why))
    d = await change_of(q_dan["number"])
    check("one paid meanwhile (its notice lost) is not called off: the sweep finds it paid "
          "and it stands", d.state == "done" and (await room_(dan)).memory_mb == 2 * GB
          and price_now(dan) == 600, (d.state, d.why))
    check("...and the pool is back to what it was, plus dan's GB",
          await free_sold() == free0 - GB, (await free_sold(), free0))

    # Stripe's own time for it runs out.
    q_eve, done, since = await up(eve, charge="decline")
    free1 = await free_sold()
    await tell(fake.expire_pending("test", eve["theirs"]))
    e = await change_of(q_eve["number"])
    check("Stripe forgets a change whose charge was not paid: it fails here too, and its "
          "memory goes back", e.state == "failed" and await free_sold() == free1 + GB
          and (await room_(eve)).memory_mb == GB, (e.state, e.why))

    # "Never mind".
    q_fay, done, since = await up(fay, charge="decline")
    f_inv = (await change_of(q_fay["number"])).invoice_id
    after = await planchange.withdraw(fay["user"], fay["number"])
    f = await change_of(q_fay["number"])
    check("\"Never mind\": the charge is voided, its memory goes back, and another change "
          "can be asked", f.state == "failed" and "customer" in f.why
          and world.of("invoices")[f_inv]["status"] == "void"
          and after["change"] is None and after["can_change"] is True
          and theirs(fay)["pending_update"] is None, (f.state, after))
    check("...and there is nothing more to call off",
          (await refused(planchange.withdraw(fay["user"], fay["number"])))[:2]
          == (409, "nothing_waiting"))

    # A subscription that ends while an upgrade waits for its charge.
    q_pat, done, since = await up(pat, charge="decline")
    p_inv = (await change_of(q_pat["number"])).invoice_id
    free1 = await free_sold()
    await tell(fake.ends("test", pat["theirs"]))
    p = await change_of(q_pat["number"])
    check("a subscription ended at Stripe while its upgrade waits: the upgrade fails, its "
          "charge is voided, its memory goes back",
          p.state == "failed" and world.of("invoices")[p_inv]["status"] == "void"
          and (await sub_(pat)).status == "cancelled" and await free_sold() >= free1 + GB,
          (p.state, p.why, (await sub_(pat)).status))

    # --- 4. what an upgrade cannot do --------------------------------------------------------
    no = await refused(planchange.quote(lee["user"], lee["number"], {"plan": "whale"}))
    check("a plan the machine has no room for is refused at the quote",
          no[:2] == (409, "sold_out"), no)
    no = await refused(planchange.quote(lee["user"], lee["number"], {"plan": "nut-1"}))
    no2 = await refused(planchange.quote(lee["user"], lee["number"], {"plan": "nope"}))
    no3 = await refused(planchange.quote(lee["user"], lee["number"], {}))
    check("...so is its own plan, one not on offer, and none",
          no[:2] == (409, "plan") and no2[:2] == (409, "plan") and no3[:2] == (400, "plan"),
          (no, no2, no3))
    q = await planchange.quote(lee["user"], lee["number"], {"plan": "oak-2"})
    async with db.session() as s:
        hog = await allowances.hold_more(
            s, user_id=people["tom"]["id"], node=await pools._lock(s, "n1"),
            size=await allowances.free_mb(s, await s.get(__import__(
                "app.db.models", fromlist=["Node"]).Node, "n1")),
            until=db.from_epoch(T["t"] + 3600), note="test: the rest of the pool")
        hog_id = hog.id
    no = await refused(planchange.confirm(lee["user"], lee["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}}))
    check("room taken between the quote and the yes: refused at the yes, and Stripe is "
          "not asked", no[:2] == (409, "sold_out") and price_now(lee) == 300
          and (await change_of(q["number"])).state == "quoted", no)
    async with db.session() as s:
        allowances.release(await s.get(Allowance, hog_id))
    q = await planchange.quote(lee["user"], lee["number"], {"plan": "gem-1"})
    await catalogue.update_plan(plans["gem-1"]["id"], {"active": False})
    no = await refused(planchange.confirm(lee["user"], lee["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}}))
    await catalogue.update_plan(plans["gem-1"]["id"], {"active": True})
    check("a plan taken off sale between the quote and the yes: refused",
          no[:2] == (409, "plan") and price_now(lee) == 300, no)
    q = await planchange.quote(lee["user"], lee["number"], {"plan": "gem-1"})
    T["t"] += 300
    done = await planchange.confirm(lee["user"], lee["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}})
    paid = world.of("invoices")[theirs(lee)["latest_invoice"]]
    check("said yes to five minutes after the quote: charged what the quote said, worked "
          "out for the moment it was shown", done["change"]["state"] == "done"
          and paid["total"] == q["due_minor"], (paid["total"], q["due_minor"]))

    # --- 5. a move down, from the renewal ----------------------------------------------------
    agent.usage[gus["sid"]] = 3 * BYTES_GB
    since = len(events)
    q, done = await down(gus)
    g = await change_of(q["number"])
    check("a downgrade's quote says from which renewal, at what price, and how big the "
          "files are", q["kind"] == "down" and q["due_minor"] is None
          and q["then_minor"] == 300 and q["applies_at"] == end_of(gus)
          and q["files"] == {"used_bytes": 3 * BYTES_GB, "storage_gb": 5}, q)
    check("yes to it: set at Stripe at once, with nothing charged or credited",
          done["change"]["state"] == "waiting" and price_now(gus) == 300
          and theirs(gus)["latest_invoice"] == world.of("subscriptions")[gus["theirs"]][
              "latest_invoice"] and not [e for e in events[since:]
                                         if e["type"].startswith("invoice.")]
          and done["url"] is None, done)
    check("...and until the renewal nothing here changes: the room, the server, the price "
          "shown", (await room_(gus)).memory_mb == 2 * GB
          and (await srv_(gus)).limits["memory_mb"] == 2 * GB
          and done["subscription"]["price"]["minor"] == 600
          and done["subscription"]["change"]["state"] == "waiting", done["subscription"])
    letters = await mails("plan_change_set", "gus@example.org")
    check("...its customer is mailed what it means: the plan, the date, the price",
          len(letters) == 1 and "Nut" in letters[0][2] and "EUR 3.00" in letters[0][2]
          and billing._day(g.applies_at.timestamp() if False else db.epoch(g.applies_at))
          in letters[0][2], letters)
    after = await planchange.withdraw(gus["user"], gus["number"])
    check("\"Keep my plan\": undone at Stripe, nothing waits",
          price_now(gus) == 600 and after["change"] is None
          and (await change_of(q["number"])).state == "withdrawn", after)
    q_gus, done = await down(gus)
    check("...and it can be asked for again", done["change"]["state"] == "waiting")

    q = await planchange.quote(kim["user"], kim["number"], {"plan": "elm-2"})
    check("same memory at a higher price is a move up with nothing to hold",
          q["kind"] == "up" and q["extra_mb"] == 0 and q["due_minor"] > 0, q)
    await catalogue.set_price(plans["elm-2"]["id"], currency="eur", term="month",
                              amount_minor=950)
    no = await refused(planchange.confirm(kim["user"], kim["number"], {
        "change": q["number"], "expect": {"due_minor": q["due_minor"]}}))
    check("a price retired between the quote and the yes: refused, and Stripe is not asked",
          no[:2] == (409, "plan") and price_now(kim) == 600, no)

    agent.usage[kim["sid"]] = 7 * BYTES_GB
    no = await refused(planchange.quote(kim["user"], kim["number"], {"plan": "nut-1"}))
    check("files bigger than the smaller plan's disk: refused, saying how big they are",
          no[:2] == (409, "files_too_big") and "7 GB" in no[2] and "5 GB" in no[2], no)
    agent.usage[kim["sid"]] = 3 * BYTES_GB
    q = await planchange.quote(kim["user"], kim["number"], {"plan": "nut-1"})
    agent.usage[kim["sid"]] = 6 * BYTES_GB
    no = await refused(planchange.confirm(kim["user"], kim["number"], {
        "change": q["number"], "expect": {"then_minor": 300}}))
    check("...measured again at the yes", no[:2] == (409, "files_too_big")
          and price_now(kim) == 600, no)
    agent.down = True
    no = await refused(planchange.quote(kim["user"], kim["number"], {"plan": "nut-1"}))
    agent.down = False
    check("...and a machine that cannot say: try again later",
          no[:2] == (503, "machine_unavailable"), no)
    agent.usage[kim["sid"]] = 3 * BYTES_GB
    oak_at_stripe = item_of(kim)["price"]["id"]
    q_kim, _d = await down(kim)
    since = len(events)
    await stripeapi.post("test", f"/v1/subscriptions/{kim['theirs']}", {
        "items": [{"id": item_of(kim)["id"], "price": oak_at_stripe}],
        "proration_behavior": "none"}, once="test:somebody-at-stripe:1")
    await tell_since(since)
    k = await change_of(q_kim["number"])
    check("a waiting downgrade whose price somebody changed at Stripe is called off, and "
          "the owner is told", k.state == "withdrawn" and "Stripe" in k.why
          and any("changed at Stripe" in a for a in await audits("billing.alert")),
          (k.state, k.why))

    agent.usage[hal["sid"]] = GB * 1048576
    agent.usage[ivy["sid"]] = GB * 1048576
    q_hal, _d = await down(hal)
    q_ivy, _d = await down(ivy)
    q_jon, _d = await down(jon)
    agent.usage[oli["sid"]] = 0
    q_oli, _d = await down(oli)
    await billing.cancel(oli["user"], oli["number"])
    check("a subscription with a downgrade waiting can still be cancelled",
          (await mine(oli))["ends_at"] == end_of(oli))
    check("...and one set to end cannot ask for a change",
          (await refused(planchange.quote(oli["user"], oli["number"], {"plan": "elm-2"})))[:2]
          == (409, "not_changeable"))

    # A coupon that runs on, worked out again on the new price.
    m_before = fake.discounts_of("test", mia["theirs"])
    q_mia, done, since = await up(mia)
    m_after = fake.discounts_of("test", mia["theirs"])
    check("a coupon of every payment, on an upgrade: the same coupon worked out on the new "
          "price takes the old one's place, at Stripe and on the page",
          len(m_before) == 1 and m_before[0]["coupon"]["amount_off"] == 30
          and q_mia["then_minor"] == 540 and len(m_after) == 1
          and m_after[0]["coupon"]["amount_off"] == 60
          and m_after[0]["coupon"]["duration"] == "forever"
          and m_after[0]["coupon"]["metadata"]["blessforge_order"] == mia["number"]
          and done["change"]["state"] == "done", (m_before, q_mia, m_after))
    paid = world.of("invoices")[theirs(mia)["latest_invoice"]]
    check("...and the upgrade is charged on the discounted price, as quoted",
          paid["total"] == q_mia["due_minor"] and 0 < q_mia["due_minor"] < 270,
          (paid["total"], q_mia["due_minor"]))
    foreign = await stripeapi.post("test", "/v1/coupons", {
        "amount_off": 50, "currency": "eur", "duration": "forever"},
        once="test:somebody-at-stripe:2")
    await stripeapi.post("test", f"/v1/subscriptions/{uma['theirs']}", {
        "discounts": [{"coupon": foreign["id"]}]}, once="test:somebody-at-stripe:3")
    q_uma, done, since = await up(uma)
    u_after = fake.discounts_of("test", uma["theirs"])
    check("a coupon somebody put on at Stripe is not ours to work out again: it stays",
          done["change"]["state"] == "done" and len(u_after) == 1
          and u_after[0]["coupon"]["id"] == foreign["id"] and q_uma["then_minor"] == 600,
          (q_uma, u_after))
    n_before = fake.discounts_of("test", ned["theirs"])
    agent.usage[ned["sid"]] = 0
    q_ned, done = await down(ned)
    n_after = fake.discounts_of("test", ned["theirs"])
    expected_left = planchange._renewals_before(end_of(ned), n_before[0]["end"], 1)
    check("a coupon of a few payments, on a downgrade: worked out on the smaller price, "
          "never under the floor, for the renewals it had left",
          n_before[0]["coupon"]["amount_off"] == 240 and q_ned["then_minor"] == 180
          and len(n_after) == 1 and n_after[0]["coupon"]["amount_off"] == 120
          and n_after[0]["coupon"]["duration"] == "repeating"
          and n_after[0]["coupon"]["duration_in_months"] == expected_left >= 1,
          (n_before, q_ned, n_after, expected_left))
    utc = dt.timezone.utc
    start = dt.datetime(2027, 1, 6, tzinfo=utc).timestamp()
    check("renewals left before a coupon ends are counted in calendar months",
          planchange._renewals_before(dt.datetime(2027, 2, 6, tzinfo=utc).timestamp(),
                                      dt.datetime(2027, 4, 6, tzinfo=utc).timestamp(), 1)
          == 2
          and planchange._renewals_before(dt.datetime(2027, 2, 6, tzinfo=utc).timestamp(),
                                          dt.datetime(2027, 4, 6, 0, 0, 1,
                                                      tzinfo=utc).timestamp(), 1) == 3
          and planchange._renewals_before(start + DAY, start, 1) == 0)

    # --- 6. the owner moves a subscription to another price ---------------------------------
    pip = plans["pip-1"]["id"]
    await catalogue.set_price(pip, currency="eur", term="month", amount_minor=450)
    offered = await planchange.prices_for(quin["id"])
    new_price = offered["prices"][0]["id"] if offered["prices"] else None
    check("the owner sees the other prices of its own plan it can be moved to",
          [p["amount_minor"] for p in offered["prices"]] == [450]
          and offered["current"]["amount_minor"] == 400, offered)
    moved = await planchange.move(quin["id"], new_price, actor="chief")
    check("moved: set at Stripe from the renewal, nothing charged now",
          moved["kind"] == "price" and moved["state"] == "waiting"
          and moved["applies_at"] == end_of(quin) and price_now(quin) == 450, moved)
    letters = await mails("price_change", "quin@example.org")
    check("...and its customer is told at once, with the date and the new price",
          len(letters) == 1 and "EUR 4.50" in letters[0][2] and "chief" not in letters[0][2],
          letters)
    check("...its customer cannot call off what the owner decided",
          (await refused(planchange.withdraw(quin["user"], quin["number"])))[:2]
          == (409, "nothing_waiting"))
    await billing.cancel(vic["user"], vic["number"])
    check("...one set to end is not moved",
          (await refused(planchange.move(vic["id"], new_price, actor="chief")))[:2]
          == (409, "not_changeable"))
    check("...a second move while one waits is refused",
          (await refused(planchange.move(quin["id"], new_price, actor="chief")))[:2]
          == (409, "change_waiting"))
    check("...as is a price of another plan, or nonsense",
          (await refused(planchange.move(rae["id"], plans["nut-1"]["id"], actor="chief")))[:2]
          == (409, "price")
          and (await refused(planchange.move(rae["id"], "1", actor="chief")))[:2]
          == (400, "price"))

    # --- 7. over HTTP ----------------------------------------------------------------------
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
        c_sam = await sign_in(people["sam"], "console")
        c_tom = await sign_in(people["tom"], "console")
        base = f"/api/console/billing/{sam['number']}"
        s_, got = await call("GET", f"{base}/plans", "console", c_sam)
        check("over HTTP: the plans, for the subscription's own customer",
              s_ == 200 and {p["code"] for p in got["plans"]} >= {"oak-2", "elm-2"}, (s_, got))
        s_, nope = await call("GET", f"{base}/plans", "console", c_tom)
        check("...somebody else's is not found", s_ == 404 and nope["error"] == "not_found",
              (s_, nope))
        s_, got = await call("POST", f"{base}/quote", "console", c_sam, {"plan": "oak-2"})
        quote_ = got.get("quote", {})
        check("...a quote", s_ == 200 and quote_.get("kind") == "up"
              and quote_.get("due_minor", 0) > 0, (s_, got))
        s_, nope = await call("POST", f"{base}/change", "console", c_tom,
                              {"change": quote_["number"],
                               "expect": {"due_minor": quote_["due_minor"]}})
        check("...nobody else can say yes to it", s_ == 404, (s_, nope))
        fake.charges.append("decline")
        s_, got = await call("POST", f"{base}/change", "console", c_sam,
                             {"change": quote_["number"],
                              "expect": {"due_minor": quote_["due_minor"]}})
        check("...yes, declined: the answer has Stripe's page and the subscription as it is",
              s_ == 200 and got["change"]["state"] == "paying"
              and got["url"].startswith("https://invoice.stripe.com/")
              and got["subscription"]["change"]["state"] == "paying", (s_, got))
        s_, link = await call("POST", f"{base}/change/pay", "console", c_sam)
        check("...\"Pay\" again", s_ == 200 and link["url"] == got["url"], (s_, link))
        s_, after = await call("POST", f"{base}/change/withdraw", "console", c_sam)
        check("...\"Never mind\"", s_ == 200 and after["subscription"]["change"] is None,
              (s_, after))
        console_seen = json.dumps(got["change"]) + json.dumps(got["subscription"]) \
            + json.dumps(quote_) + json.dumps(after)
        check("...and no Stripe id is in any of it",
              not any(w in console_seen for w in ("sub_", "cus_", "in_", "price_1", "si_",
                                                  "di_", "acct_", "stripe.com")),
              console_seen)
        seen = [await call(m, p, door, c, b) for m, p, door, c, b in (
            ("GET", f"{base}/plans", "console", None, None),
            ("POST", f"{base}/quote", "console", None, {"plan": "oak-2"}),
            ("POST", f"{base}/quote", "home", c_sam, {"plan": "oak-2"}),
            ("POST", f"{base}/change/withdraw", "panel", await sign_in(owner, "panel"),
             None))]
        check("...nobody does any of it signed out, or at another address",
              all(s in (401, 403, 404) for s, _b in seen), seen)

        # The owner.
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
        path = f"/api/config/subscriptions/{rae['id']}"
        s_, got = await call("GET", f"{path}/prices", "config", cfg)
        check("the owner reads a subscription's prices at config",
              s_ == 200 and [p["amount_minor"] for p in got["prices"]] == [450], (s_, got))
        s1, _b = await call("POST", f"{path}/move", "config", cfg, {"price_id": new_price})
        s2, _b = await call("POST", f"{path}/move", "config", cfg,
                            {"price_id": new_price, "code": "000000"})
        check("moving one needs a fresh two-factor code", s1 in (400, 403)
              and s2 in (400, 403) and price_now(rae) == 400, (s1, s2))
        s_, got = await call("POST", f"{path}/move", "config", cfg,
                             {"price_id": new_price, "code": await new_code()})
        check("...with one, it is moved, and the answer says to what and from when",
              s_ == 200 and got["change"]["state"] == "waiting"
              and got["subscription"]["change"]["kind"] == "price"
              and price_now(rae) == 450, (s_, got))
        s1, _b = await call("POST", f"{path}/call-off", "config", cfg, {})
        s_, got = await call("POST", f"{path}/call-off", "config", cfg,
                             {"code": await new_code()})
        check("calling it off needs one too, and puts the price back at Stripe",
              s1 in (400, 403) and s_ == 200 and got["change"]["state"] == "withdrawn"
              and price_now(rae) == 400, (s1, s_, got))
        letters = await mails("plan_change_off", "rae@example.org")
        check("...its customer is told it was called off by us, not by whom",
              len(letters) == 1 and "we called it off" in letters[0][2]
              and "chief" not in letters[0][2], letters)
        log_ = await audits("config.subscriptions")
        check("...and the owner's log says who did both",
              sum(rae["number"] in a for a in log_) >= 2, log_[-3:])
        seen = [await call(m, p, door, c, b) for m, p, door, c, b in (
            ("GET", f"{path}/prices", "console", c_sam, None),
            ("POST", f"{path}/move", "console", c_sam, {"price_id": new_price, "code": "1"}),
            ("POST", f"{path}/call-off", "panel", await sign_in(chief, "panel"),
             {"code": "1"}))]
        check("...and nobody else reaches either", all(s in (401, 403, 404)
                                                       for s, _b in seen), seen)

    # --- 8. presses are counted --------------------------------------------------------------
    presses = 0
    for _ in range(30):
        presses += (await refused(planchange.quote(tom["user"], tom["number"],
                                                   {"plan": "oak-2"}))) is None
    async with db.session() as s:
        two = [c.number for c in (await s.execute(select(PlanChange).where(
            PlanChange.subscription_id == tom["id"], PlanChange.state == "quoted")
            .order_by(PlanChange.id).limit(2))).scalars().all()]
    first = await change_of(two[0])
    fake.charges.append("decline")
    done = await planchange.confirm(tom["user"], tom["number"], {
        "change": two[0], "expect": {"due_minor": first.due_minor}})
    no = await refused(planchange.confirm(tom["user"], tom["number"], {
        "change": two[1], "expect": {"due_minor": first.due_minor}}))
    check("two quotes, and a yes to each: the second is refused while the first waits",
          done["change"]["state"] == "paying" and no[:2] == (409, "change_waiting")
          and (await change_of(two[1])).state == "quoted", no)
    await planchange.withdraw(tom["user"], tom["number"])
    check("quotes ask Stripe: thirty an hour, then slow down",
          presses == 30 and (await refused(planchange.quote(
              tom["user"], tom["number"], {"plan": "oak-2"})))[:2] == (429, "slow_down"),
          presses)

    # --- 9. days before the renewal: the files again ------------------------------------------
    E = min(end_of(x) for x in (gus, hal, ivy, jon, ned, quin))
    T["t"] = E - 2 * DAY
    agent.usage[gus["sid"]] = 6 * BYTES_GB
    await billing.sweep()
    g = await change_of(q_gus["number"])
    letters = await mails("plan_change_off", "gus@example.org")
    check("files that have grown past the smaller disk: called off days before, at "
          "Stripe too, and its customer told why",
          g.state == "withdrawn" and price_now(gus) == 600 and len(letters) == 1
          and "no longer fit" in letters[0][2], (g.state, g.why, letters))
    h = await change_of(q_hal["number"])
    check("files that still fit: looked at once, and the change still waits",
          h.state == "waiting" and h.checked_at is not None, h.state)

    # --- 10. the renewal ---------------------------------------------------------------------
    T["t"] = max(end_of(x) for x in everyone if theirs(x)["status"] == "active") + 60
    for it in everyone:
        if theirs(it)["status"] == "active" and theirs(it).get("cancel_at"):
            await tell(fake.period_ends("test", it["theirs"]))
    await billing.settle(jon["id"])             # looked at a moment ago
    free0 = await free_sold()
    agent.deaf.add(ivy["sid"])
    renewed = {}
    for it in everyone:
        if theirs(it)["status"] != "active":
            continue
        notices = fake.renew("test", it["theirs"], ok=it is not sam)
        renewed[it["number"]] = world.of("invoices")[theirs(it)["latest_invoice"]]["total"]
        if it is not jon:                       # jon's notices never come
            await tell(notices)
    check("a subscription whose payment is missing cannot change its plan",
          (await refused(planchange.quote(sam["user"], sam["number"], {"plan": "oak-2"})))[:2]
          == (409, "not_changeable") and (await mine(sam))["can_change"] is False)
    check("each renewal is billed at what was said: a downgrade at the smaller price, a "
          "moved price at the new one, a coupon worked out again as it was",
          renewed[hal["number"]] == 300 and renewed[quin["number"]] == 450
          and renewed[ned["number"]] == 180 and renewed[mia["number"]] == 540
          and renewed[ann["number"]] == 600 and renewed[rae["number"]] == 400, renewed)
    h, i_ = await change_of(q_hal["number"]), await change_of(q_ivy["number"])
    check("at the renewal the room is smaller at once, and a server that has one is moved "
          "to its new size next",
          h.state == "applying" and (await room_(hal)).memory_mb == GB
          and (await srv_(hal)).limits["memory_mb"] == 2 * GB, h.state)
    check("...counted in its pool at its OLD size until then",
          await free_sold() == free0, (await free_sold(), free0))
    check("a moved price takes effect at the renewal: the subscription is on it",
          (await change_of(moved["number"])).state == "done"
          and (await sub_(quin)).price_id == new_price
          and (await mine(quin))["price"]["minor"] == 450)
    o = await change_of(q_oli["number"])
    check("one that ended instead of renewing: its downgrade is called off",
          o.state == "withdrawn" and (await sub_(oli)).status == "cancelled", (o.state, o.why))
    T["t"] += 61
    await billing.sweep()
    check("the sweep asks a running server to stop first",
          agent.asked(hal["sid"])[-1:] == ["stop"] and hal["sid"] not in agent.running
          and (await change_of(q_hal["number"])).state == "applying",
          agent.asked(hal["sid"]))
    j = await change_of(q_jon["number"])
    check("one whose renewal notice never came is found by the sweep; with no server it is "
          "done at once", j.state == "done" and (await room_(jon)).memory_mb == GB,
          (j.state, j.why))
    T["t"] += 30
    await billing.sweep()
    h = await change_of(q_hal["number"])
    check("stopped: its record and its machine get the new size, it is started again, "
          "and the memory it gave back is free",
          h.state == "done" and (await srv_(hal)).limits["memory_mb"] == GB
          and (await srv_(hal)).limits["disk_gb"] == 5
          and agent.specs[hal["sid"]]["memory_mb"] == GB
          and limits_of(agent.specs[hal["sid"]])["disk_mb"] == 5 * 1024
          and agent.asked(hal["sid"])[-1:] == ["start"] and hal["sid"] in agent.running,
          (h.state, agent.asked(hal["sid"])))
    check("...one that will not stop is not killed before its time",
          (await change_of(q_ivy["number"])).state == "applying"
          and agent.asked(ivy["sid"], "kill") == [] and ivy["sid"] in agent.running)
    T["t"] += 120
    await billing.sweep()
    T["t"] += 30
    await billing.sweep()
    i_ = await change_of(q_ivy["number"])
    check("...then it is killed, moved, and started again",
          agent.asked(ivy["sid"], "kill") == ["kill"] and i_.state == "done"
          and (await srv_(ivy)).limits["memory_mb"] == GB and ivy["sid"] in agent.running,
          (i_.state, agent.asked(ivy["sid"])))
    agent.deaf.clear()
    sold = (await pools.overview())[0]["pools"][pools.COMMERCIAL]
    async with db.session() as s:
        servers = (await s.execute(select(Server))).scalars().all()
    counted = sum(pools.size_of(x.limits) for x in servers
                  if x.kind == "customer" and x.shelved_at is None)
    check("the pool's sum is what its servers are, nothing held twice or lost",
          sold["allotted_mb"] == counted, (sold, counted))

    # --- 11. nothing leaked, nothing left over --------------------------------------------
    async with db.session() as s:
        everything = " ".join(a.detail for a in (await s.execute(
            select(AuditEntry))).scalars().all())
        letters = " ".join(m.body + m.subject for m in (await s.execute(
            select(OutboundMail))).scalars().all())
        stored = (await s.execute(select(WebhookEvent))).scalars().all()
        open_ = (await s.execute(select(PlanChange).where(
            PlanChange.state.in_(("paying", "waiting", "applying"))))).scalars().all()
        holds = (await s.execute(select(Allowance).where(
            Allowance.hold_until.is_not(None), Allowance.revoked_at.is_(None)))
        ).scalars().all()
    words = ("sk_test_", "whsec_", "stripe.com", "sub_", "in_", "cus_", "pm_", "price_",
             "si_", "di_")
    check("no key, no Stripe id and no Stripe address is in any log line or any mail",
          not any(w in everything + letters for w in words),
          [w for w in words if w in everything + letters])
    check("no notice was left failing",
          all(w.state in ("applied", "ignored") for w in stored),
          [(w.type, w.state, w.note) for w in stored if w.state not in ("applied", "ignored")])
    check("no change is left open, and no hold is left kept",
          open_ == [] and holds == [], ([(c.number, c.state) for c in open_],
                                        [(h.id, h.note) for h in holds]))

    await db.dispose()
    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
