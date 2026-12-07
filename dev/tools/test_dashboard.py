#!/usr/bin/env python3
"""The dashboard address (app/dashboard.py) and the staff alerts
(app/staffalerts.py).

What must hold:

  * the dashboard shows every sold server's state, players, CPU, memory and
    disk, and what went wrong with it lately (a crash loop, a full disk, a
    machine that does not answer); never a house server, and never a house
    server's events;
  * each machine's memory as shared out, and its disk;
  * revenue for a month, per currency, from billing's own copies:
    monthly recurring revenue from each paying subscription's last whole
    bill before tax over the months it covers (never an upgrade's
    part-period bill), bills paid, new and lost subscriptions, failed
    payments, refunds and disputes, one mode at a time; and the same month
    side by side with Stripe's own lists, which agree, and which find a bill
    that differs or is missing on either side;
  * the orders that could not be set up, with amounts only for whoever
    sees money;
  * who sees what: the owner everything; an admin servers, machines and
    failed orders; billing revenue and failed orders; support the servers.
    Not signed in, a customer's session, a friend's account, no two-factor:
    nothing. Every dashboard route is a GET, at the dashboard only, and
    looking at all of it changes nothing here or at Stripe;
  * alerts reach a mail address and a Discord channel: once each, a burst
    as one message, no more than one message per quiet time, nothing about
    money when that is off, no customer's email address and no ping in what
    leaves; Discord is only ever Discord, a failure is tried again and given
    up on in the owner's log, and a machine that stops answering or runs
    out of disk is said once and once more when it is well.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py) and a
stand-in Discord. SQLite in a temp dir, or a real Postgres with
TEST_DATABASE_URL:

    python dev/tools/test_dashboard.py
"""
import asyncio
import datetime as _dt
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
from sqlalchemy import func, select  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import (access, auth, billing, catalogue, dashboard, db, engine,  # noqa: E402
                 legal, mail, orders, paynotices, policy, pools, refunds, settings,
                 staffalerts, stripeapi, stripelink, surfaces, unlock, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, InvoiceCopy, Meta, Node,  # noqa: E402
                           Order, OutboundMail, Refund, Server, ServerStat, Subscription,
                           WebhookEvent)
from app.engine import agent as agent_driver  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024
DAY = 86400
HOUR = 3600
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
HOOK = "https://discord.com/api/webhooks/123456789012345678/" + "Tok3n_" * 10
AGREE = {"terms": 1, "privacy": 1, "acceptable-use": 1, "minecraft-eula": "1",
         "start-now": "1"}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    """A node's agent: what it was told, what runs, and its disks."""

    def __init__(self):
        self.network = {"closed": True, "enforced": True, "why": "checked"}
        self.specs, self.running = {}, set()
        self.down = False
        self.disks = {}
        self.disk_total, self.disk_free = 500 * GB * 1048576, 300 * GB * 1048576

    async def call(self, method, path, *, timeout=60, **kw):
        if self.down:
            raise EngineError("the agent did not answer", 502)
        body = kw.get("json")
        parts = path.strip("/").split("/")
        if path.startswith("/v1/sold-network"):
            return dict(self.network)
        if path == "/v1/system":
            return {"ram_bytes": 64 * GB * 1048576, "sold_network": dict(self.network),
                    "disk_total": self.disk_total, "disk_free": self.disk_free,
                    "disk_used_mb": dict(self.disks),
                    "pools": {"active": sorted(self.running), "supported": True,
                              "kernel": True}}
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


class FakeDiscord:
    """Discord's webhook endpoint: what was posted, and what to answer."""

    def __init__(self):
        self.posts, self.answers = [], []

    def handler(self, request):
        self.posts.append({"url": str(request.url), "body": json.loads(request.content)})
        status, body = self.answers.pop(0) if self.answers else (204, None)
        return httpx.Response(status, json=body) if body is not None \
            else httpx.Response(status)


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


async def mails(kind="alert"):
    async with db.session() as s:
        return [(m.to_addr, m.subject, m.body) for m in (await s.execute(
            select(OutboundMail).where(OutboundMail.kind == kind)
            .order_by(OutboundMail.id))).scalars().all()]


async def books():
    """Everything a look at the dashboard could change, as it stands."""
    async with db.session() as s:
        return json.dumps({
            "orders": [(o.id, o.state, o.note) for o in (await s.execute(
                select(Order).order_by(Order.id))).scalars().all()],
            "subs": [(x.id, x.status, x.allowance_id) for x in (await s.execute(
                select(Subscription).order_by(Subscription.id))).scalars().all()],
            "rooms": [(a.id, str(a.revoked_at), a.server_id) for a in (await s.execute(
                select(Allowance).order_by(Allowance.id))).scalars().all()],
            "servers": [(x.uuid, x.status, str(x.updated_at)) for x in (await s.execute(
                select(Server).order_by(Server.uuid))).scalars().all()],
            "invoices": [(i.id, i.status, i.paid_minor) for i in (await s.execute(
                select(InvoiceCopy).order_by(InvoiceCopy.id))).scalars().all()],
            "refunds": (await s.execute(select(func.count()).select_from(Refund))
                        ).scalar_one(),
            "meta": [(m.key, m.value) for m in (await s.execute(
                select(Meta).order_by(Meta.key))).scalars().all()],
            "audit": (await s.execute(select(func.count()).select_from(AuditEntry))
                      ).scalar_one()})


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
    discord = FakeDiscord()
    staffalerts.transport = httpx.MockTransport(discord.handler)

    async with db.session() as s:
        s.add(Node(id="n1", name="Machine 1", fqdn="n1.example.org", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online",
                   last_seen_at=db.from_epoch(time.time())))
        s.add(Node(id="n2", name="Spare", fqdn="n2.example.org", token_id="tid-n2",
                   token_encrypted="x", scheme="http", state="pending"))
    agent = FakeAgent()
    spare = FakeAgent()
    engine.configure("agent", drivers={"n1": drive("n1", agent), "n2": drive("n2", spare)})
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
    await catalogue.set_price(made["id"], currency="eur", term="year", amount_minor=3000)
    await pools.set_split("n1", total_mb=64 * GB, system_mb=4 * GB, headroom_mb=4 * GB,
                          house_mb=8 * GB)
    check("the shop is ready to take test orders", await orders.missing("test") == [],
          await orders.missing("test"))

    async def tell(notices):
        for event in notices if isinstance(notices, list) else [notices]:
            body, sig = fake.signed("test", event, at=time.time())
            await paynotices.receive("test", body, sig)
        for _ in range(6):
            if not any((await paynotices.drain()).values()):
                break

    async def buy(user, term="month"):
        """An order, paid, and a server made in its room."""
        fake.clock = time.time
        asked = {"plan": "nut-1", "term": term, "currency": "eur"}
        q = await orders.quote(user, asked)
        number = (await orders.place(user, {**asked, "country": "NL", "agree": dict(AGREE),
                                            "expect": {"first_minor": q["first_minor"]}})
                  )["order"]["number"]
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
        await billing.settle(sub.id)
        return {"number": number, "order": order.id, "id": sub.id, "room": room.id,
                "sid": sid, "user": user, "theirs": sub.stripe_subscription_id}

    people = {n: await customer(f"{n}@example.org") for n in ("ann", "ben", "cat", "dan",
                                                               "eve")}
    ann, ben, cat, dan = [await buy(people[n]) for n in ("ann", "ben", "cat", "dan")]
    eve = await buy(people["eve"], term="year")
    house = await engine.create_server(name="The house's own", port=2, memory_mb=GB,
                                       node="n1")
    now = time.time()

    # --- 1. who sees what -----------------------------------------------------------------------
    adam = await auth.create_user(username="adam", password=PW, role="admin",
                                  must_change=False)
    bill = await auth.create_user(username="bill", password=PW, role="billing",
                                  must_change=False, staff=True)
    sue = await auth.create_user(username="sue", password=PW, role="support",
                                 must_change=False, staff=True)
    friend = await auth.create_user(username="fred", password=PW, role="operator",
                                    must_change=False)
    seen = {u["username"]: dashboard.sections_of(u) for u in (chief, adam, bill, sue, friend)}
    check("the owner sees every section; an admin the servers, machines and failed orders; "
          "billing the money and failed orders; support the servers; a friend nothing",
          seen == {"chief": ["servers", "machines", "revenue", "orders"],
                   "adam": ["servers", "machines", "orders"],
                   "bill": ["revenue", "orders"], "sue": ["servers"], "fred": []}, seen)
    kinds = {u["username"]: set(dashboard.alert_kinds(u)) for u in (adam, bill, sue)}
    check("...and the alerts about what each sees: billing no server's, support no money's",
          "agent.crash_loop" not in kinds["bill"] and "machines.alert" not in kinds["bill"]
          and "billing.alert" in kinds["bill"] and "orders.alert" in kinds["bill"]
          and not {"billing.alert", "orders.alert", "tax.alert"} & kinds["sue"]
          and "machines.alert" in kinds["sue"] and "orders.alert" in kinds["adam"]
          and "billing.alert" not in kinds["adam"], kinds)

    # --- 2. the sold servers' health -----------------------------------------------------------
    agent.running = {ann["sid"], cat["sid"], dan["sid"], house}
    async with db.session() as s:
        (await s.get(Server, ann["sid"])).status = "running"
        (await s.get(Server, ben["sid"])).status = "stopped"
        s.add(ServerStat(server_id=ann["sid"], at=db.from_epoch(now - 90), res=1, samples=1,
                         up=1, online=3, max_players=20, cpu=12.5, mem=700 * 1048576,
                         mem_limit=GB * 1048576))
        s.add(ServerStat(server_id=ann["sid"], at=db.from_epoch(now - 3 * HOUR), res=1,
                         samples=1, up=1, online=9, max_players=20, cpu=50.0, mem=1,
                         mem_limit=1))
        # Eve's last reading is from hours ago: not "now".
        s.add(ServerStat(server_id=eve["sid"], at=db.from_epoch(now - 3 * HOUR), res=1,
                         samples=1, up=1, online=7, max_players=20, cpu=50.0, mem=1,
                         mem_limit=1))
    loop_at = now + 5
    async with db.session() as s:
        s.add(AuditEntry(actor="node:n1", action="agent.crash_loop", target=ben["sid"],
                         detail="exit_code=1, code=1, oom=False", ok=False, door="console",
                         at=db.from_epoch(loop_at)))
        s.add(AuditEntry(actor="node:n1", action="agent.crash", target=ben["sid"],
                         detail="exit_code=1", ok=False, door="console",
                         at=db.from_epoch(loop_at - 30)))
        s.add(AuditEntry(actor="node:n1", action="agent.disk_full", target=dan["sid"],
                         detail="used_mb=5200, limit_mb=5120", ok=False, door="console",
                         at=db.from_epoch(now - 2 * DAY)))
        s.add(AuditEntry(actor="node:n1", action="agent.crash_loop", target=house,
                         detail="exit_code=1", ok=False, door="", at=db.from_epoch(now)))
    agent.disks = {cat["sid"]: 4700, ann["sid"]: 900, house: 100}
    got = await dashboard.servers(now=now + 10)
    rows = {r["id"]: r for r in got["servers"]}
    check("every sold server is listed, and the house's own is not",
          set(rows) == {ann["sid"], ben["sid"], cat["sid"], dan["sid"], eve["sid"]}
          and got["counts"]["all"] == 5, sorted(rows))
    a = rows[ann["sid"]]
    check("a running server: whose, which plan, which machine, and its latest reading "
          "(players, CPU, memory) and disk", a["state"] == "running"
          and a["customer"] == "ann@example.org" and a["plan"] == "Nut"
          and a["machine"] == "Machine 1" and a["players"] == 3 and a["max_players"] == 20
          and a["cpu"] == 12.5 and a["mem"] == 700 * 1048576 and a["disk_mb"] == 900
          and a["disk_limit_mb"] == 5 * GB and a["look"] == [], a)
    b = rows[ben["sid"]]
    check("a server that crash-looped and was not started since is in a crash loop, with "
          "its crash today", b["state"] == "crash loop" and b["crashes_today"] == 1
          and abs(b["crash_loop_at"] - loop_at) < 0.01 and "crash loop today" in b["look"], b)
    check("a server nearly out of its disk, and one that filled it this week, need a look",
          "its disk is nearly full" in rows[cat["sid"]]["look"]
          and "its disk filled up this week" in rows[dan["sid"]]["look"]
          and rows[dan["sid"]]["disk_full_at"] is not None, (rows[cat["sid"]]["look"],
                                                             rows[dan["sid"]]["look"]))
    check("...those come first in the list", [r["id"] for r in got["servers"]][:3]
          and {r["id"] for r in got["servers"][:3]} == {ben["sid"], cat["sid"], dan["sid"]},
          [r["name"] for r in got["servers"]])
    check("a reading older than ten minutes is not shown as now",
          rows[eve["sid"]]["players"] is None and rows[eve["sid"]]["reading_at"] is None,
          rows[eve["sid"]])
    await edit(Server, eve["sid"], suspended_at=db.from_epoch(now))
    agent.down = True
    got = await dashboard.servers(now=now + 20)
    rows = {r["id"]: r for r in got["servers"]}
    check("a suspended server says so; with its machine silent, the others say that",
          rows[eve["sid"]]["state"] == "suspended"
          and "its machine is not answering" in rows[cat["sid"]]["look"]
          and rows[cat["sid"]]["disk_mb"] is None, (rows[eve["sid"]]["state"],
                                                    rows[cat["sid"]]))
    agent.down = False
    await edit(Server, eve["sid"], suspended_at=None)

    # --- 3. the machines --------------------------------------------------------------------------
    got = (await dashboard.machines())["machines"]
    n1 = next(m for m in got if m["id"] == "n1")
    n2 = next(m for m in got if m["id"] == "n2")
    check("a machine: answering, its sold memory (size, given, free), the house's, how "
          "many sold servers, and its disk",
          n1["answering"] is True and n1["sold"]["size_mb"] == 48 * GB
          and n1["sold"]["allotted_mb"] == 5 * GB
          and n1["sold"]["free_mb"] == 48 * GB - 5 * GB and n1["house"]["size_mb"] == 8 * GB
          and n1["servers_sold"] == 5 and n1["disk_total_mb"] == 500 * GB
          and n1["disk_free_mb"] == 300 * GB, n1)
    spare.down = True
    got = (await dashboard.machines())["machines"]
    check("a machine that does not answer says so", next(
        m for m in got if m["id"] == "n2")["answering"] is False and n2["shared"] is False)
    spare.down = False

    # --- 4. revenue ---------------------------------------------------------------------------------
    async with db.session() as s:
        ann_bill = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.subscription_id == ann["id"]))).scalars().first()
        ann_bill_id, ann_total, ann_tax = ann_bill.id, ann_bill.total_minor, ann_bill.tax_minor
    await edit(InvoiceCopy, ann_bill_id, total_minor=363, tax_minor=63)   # as if taxed
    got = await dashboard.revenue("test", now=time.time())
    eur = got["now"]["currencies"].get("EUR", {})
    paid = got["in_month"]["currencies"].get("EUR", {})
    check("monthly recurring revenue: four monthly at 3.00 and one yearly at 30.00 "
          "(2.50 a month), counted before tax", eur.get("mrr_minor") == 4 * 300 + 250
          and eur.get("paying") == 5, eur)
    await edit(InvoiceCopy, ann_bill_id, total_minor=ann_total, tax_minor=ann_tax)
    check("...the month's bills paid, and five subscriptions begun",
          paid.get("bills") == 5 and paid.get("paid_minor") == 4 * 300 + 3000
          and got["in_month"]["begun"] == 5, (paid, got["in_month"]))
    async with db.session() as s:
        s.add(InvoiceCopy(mode="test", customer_id=None, subscription_id=dan["id"],
                          stripe_invoice_id="in_upgrade_part", number="X", status="paid",
                          reason="subscription_update", currency="EUR",
                          before_tax_minor=999, total_minor=999, paid_minor=999,
                          issued_at=db.from_epoch(time.time() + 60),
                          paid_at=db.from_epoch(time.time() + 60)))
        s.add(InvoiceCopy(mode="live", customer_id=None, subscription_id=None,
                          stripe_invoice_id="in_live_one", number="L", status="paid",
                          reason="subscription_create", currency="EUR",
                          before_tax_minor=5000, total_minor=5000, paid_minor=5000,
                          issued_at=db.from_epoch(time.time()),
                          paid_at=db.from_epoch(time.time())))
        _n, month_start, _a = dashboard.month_of(None, time.time())
        s.add(InvoiceCopy(mode="test", customer_id=None, subscription_id=None,
                          stripe_invoice_id="in_last_month", number="P", status="paid",
                          reason="manual", currency="EUR",
                          before_tax_minor=777, total_minor=777, paid_minor=777,
                          issued_at=db.from_epoch(month_start - 86400),
                          paid_at=db.from_epoch(month_start - 86400)))
    got = await dashboard.revenue("test", now=time.time() + 120)
    eur = got["now"]["currencies"]["EUR"]
    paid = got["in_month"]["currencies"]["EUR"]
    check("an upgrade's part-period bill is money paid but not recurring revenue; the other "
          "mode's bills and last month's are not this month's", eur["mrr_minor"] == 4 * 300 + 250
          and paid["paid_minor"] == 4 * 300 + 3000 + 999 and paid["bills"] == 6, (eur, paid))
    async with db.session() as s:
        for gone in ("in_upgrade_part", "in_last_month"):
            await s.delete(await s.get(InvoiceCopy, (await s.execute(select(
                InvoiceCopy.id).where(InvoiceCopy.stripe_invoice_id == gone))).scalar_one()))

    # Ann cancels at once; Ben's renewal fails; the owner refunds part of Cat's
    # payment; Dan's bank disputes his.
    await edit(Subscription, ann["id"], status="cancelled",
               ended_at=db.from_epoch(time.time()))
    await tell(fake.renew("test", ben["theirs"], ok=False))
    await billing.settle(ben["id"])
    async with db.session() as s:
        cat_invoice = (await s.execute(select(InvoiceCopy.stripe_invoice_id).where(
            InvoiceCopy.subscription_id == cat["id"]))).scalars().first()
        dan_invoice = (await s.execute(select(InvoiceCopy.stripe_invoice_id).where(
            InvoiceCopy.subscription_id == dan["id"]))).scalars().first()
    await refunds.by_owner(cat["id"], {"amount_minor": 100, "invoice_id": cat_invoice,
                                       "reason": "goodwill"}, actor=chief)
    for _ in range(3):
        await refunds.sweep()
        await tell([])
    await tell(fake.dispute("test", dan_invoice))
    async with db.session() as s:
        waiting = Refund(mode="test", order_id=cat["order"], subscription_id=cat["id"],
                         reason="owner",
                         currency="EUR", amount_minor=50, state="due")
        stale = InvoiceCopy(mode="test", customer_id=None, subscription_id=ann["id"],
                            stripe_invoice_id="in_open_not_late", number="O", status="open",
                            reason="subscription_cycle", currency="EUR",
                            before_tax_minor=300, total_minor=300, paid_minor=0,
                            issued_at=db.from_epoch(time.time()))
        s.add_all([waiting, stale])
    got = await dashboard.revenue("test", now=time.time() + 120)
    eur = got["now"]["currencies"]["EUR"]
    paid = got["in_month"]["currencies"]["EUR"]
    check("a cancellation stops counting and is the month's; a dispute suspends Dan's: "
          "three pay now, for 3.00 + 3.00 + 2.50 a month",
          got["in_month"]["cancelled"] == 1 and got["in_month"]["lost_unpaid"] == 0
          and eur["paying"] == 3 and eur["mrr_minor"] == 850
          and got["now"]["suspended"] == 1, (got["in_month"], eur))
    check("a failed renewal: late, what is owed (not a bill left open by someone not late), "
          "and a failed payment in the month",
          eur.get("late") == 1 and eur.get("owed_minor") == 300
          and got["in_month"]["failed_payments"] == 1
          and got["in_month"]["failed_bills"] == 1, (eur, got["in_month"]))
    check("a refund made is the month's money sent back, one not yet made is not; a "
          "dispute is open", paid.get("refunds") == 1 and paid.get("refunded_minor") == 100
          and got["now"]["refunds_due"] == 1
          and eur.get("disputes_open") == 1 and got["in_month"]["disputes_new"] == 1,
          (eur, paid, got["now"]))
    async with db.session() as s:
        await s.delete(await s.get(Refund, waiting.id))
        await s.delete(await s.get(InvoiceCopy, stale.id))
    month = got["month"]
    check("six months of money paid, ending with this one",
          len(got["trend"]["months"]) == 6 and got["trend"]["months"][-1] == month
          and got["trend"]["paid"]["EUR"][-1] == paid["paid_minor"], got["trend"])
    last_month = dashboard._months_before(month, 2)[0]
    got = await dashboard.revenue("test", last_month, now=time.time())
    check("another month has none of this month's money, and the same now",
          got["in_month"]["currencies"] == {} and got["in_month"]["begun"] == 0
          and got["now"]["currencies"]["EUR"]["paying"] == 3, got)
    for bad in ("2026-13", "26-11", "next", "2026-1"):
        try:
            await dashboard.revenue("test", bad)
            check(f"the month {bad!r} is refused", False)
        except dashboard.DashError:
            pass
    got = await dashboard.revenue("live", now=time.time())
    check("live mode is its own: none of the test money",
          got["now"]["currencies"] == {}
          and got["in_month"]["currencies"]["EUR"]["paid_minor"] == 5000, got)

    # --- 5. side by side with Stripe ---------------------------------------------------------------
    asked_before = len(fake.requests)
    got = await dashboard.compare("test", now=time.time() + 120)
    asked = fake.requests[asked_before:]
    line = got.get("currencies", {}).get("EUR", {})
    check("this month at Stripe matches billing's books: the same bills, the same money paid "
          "and sent back", got["stripe"] == "read" and got["match"] is True
          and line["stripe_bills"] == line["ours_bills"] == 5
          and line["stripe_paid_minor"] == line["ours_paid_minor"]
          and line["stripe_refunded_minor"] == line["ours_refunded_minor"] == 100, got)
    check("...Stripe was only asked, for paid invoices and refunds of the month",
          all(r["method"] == "GET" for r in asked)
          and {r["path"] for r in asked} == {"/v1/invoices", "/v1/refunds"},
          [r["method"] + " " + r["path"] for r in asked])
    fake.invoice_by_hand("test", "cus_somebody", 4200)
    _n, month_start, _a = dashboard.month_of(None, time.time())
    fake.clock = lambda: month_start - 86400           # made and paid last month
    fake.invoice_by_hand("test", "cus_earlier", 4100)
    fake.clock = time.time
    await edit(InvoiceCopy, (await db_id(InvoiceCopy, cat_invoice)), paid_minor=250)
    missing = await db_id(InvoiceCopy, dan_invoice)
    async with db.session() as s:
        gone = await s.get(InvoiceCopy, missing)
        kept = {c.name: getattr(gone, c.name) for c in InvoiceCopy.__table__.columns}
        await s.delete(gone)
    got = await dashboard.compare("test", now=time.time() + 180)
    why = {d["invoice"]: d["why"] for d in got["differ"]}
    check("a bill for a different amount and one missing here are found; a payment of "
          "no subscription of ours is counted apart, not as a difference",
          got["match"] is False and why.get(cat_invoice) == "a different amount"
          and why.get(dan_invoice) == "paid at Stripe, not here" and got["not_ours"] == 1
          and got["differ_count"] == 2, got)
    async with db.session() as s:
        s.add(InvoiceCopy(**kept))
    await edit(InvoiceCopy, (await db_id(InvoiceCopy, cat_invoice)), paid_minor=300)
    async with db.session() as s:
        s.add(InvoiceCopy(mode="test", customer_id=None, subscription_id=dan["id"],
                          stripe_invoice_id="in_only_here", number="H", status="paid",
                          reason="subscription_cycle", currency="EUR", before_tax_minor=300,
                          total_minor=300, paid_minor=300,
                          issued_at=db.from_epoch(time.time()),
                          paid_at=db.from_epoch(time.time())))
    got = await dashboard.compare("test", now=time.time() + 240)
    check("a bill paid here that Stripe's month does not have is found too",
          [d["why"] for d in got["differ"]] == ["paid here, not in Stripe's list for the "
                                                "month"], got["differ"])
    async with db.session() as s:
        await s.delete(await s.get(InvoiceCopy, await db_id(InvoiceCopy, "in_only_here")))
    got = await dashboard.compare("live", now=time.time() + 300)
    check("live, with no live key: Stripe is not connected, and nothing is compared",
          got["stripe"] == "not connected" and "currencies" not in got, got)
    fake.fail(500, times=12)
    got = await dashboard.compare("test", now=time.time() + 360)
    check("a Stripe that cannot be read says so", got["stripe"].startswith("could not be read"),
          got)
    fake._script.clear()
    first = await dashboard.compare("test", who=99, now=time.time() + 420)
    try:
        await dashboard.compare("test", who=99, now=time.time() + 425)
        check("one person can compare once every half minute", False)
    except dashboard.DashError as e:
        check("one person can compare once every half minute", e.status == 429
              and first["stripe"] == "read", (e.status, first["stripe"]))
    again = await dashboard.compare("test", who=98, now=time.time() + 425)
    check("...another may at once", again["stripe"] == "read", again["stripe"])

    # --- 6. orders that could not be set up --------------------------------------------------------
    async with db.session() as s:
        order = await s.get(Order, eve["order"])
        order.state, order.note = "setup_failed", "no machine had room"
        s.add(Refund(mode="test", order_id=order.id, subscription_id=eve["id"],
                     reason="setup_failed", currency="EUR", state="due"))
        other = await s.get(Order, ann["order"])
        other.state = "refunded"            # a refund that was not for a failed setup
    got = await dashboard.failed_orders(money=True)
    plain = await dashboard.failed_orders(money=False)
    check("an order that could not be set up is listed with whose, the plan, why and its "
          "refund; one refunded for another reason is not",
          [o["number"] for o in got["orders"]] == [eve["number"]]
          and got["orders"][0]["customer"] == "eve@example.org"
          and got["orders"][0]["plan"] == "Nut" and got["orders"][0]["refund"] == "due"
          and got["orders"][0]["why"] == "no machine had room", got)
    check("...its amount only for whoever sees money", got["orders"][0]["paid_minor"] == 3000
          and "paid_minor" not in plain["orders"][0], plain)
    await edit(Order, ann["order"], state="paid")

    # --- 7. alerts ------------------------------------------------------------------------------------
    await auth.audit(actor="stripe", action="orders.alert", ok=False, door="console",
                     detail="order X was PAID and could not be set up")
    await auth.audit(actor="blessforge", action="billing.alert", ok=False, door="console",
                     detail="Rule 2: something for ann@example.org does not add up")
    shown = {u["username"]: [x["kind"] for x in (await dashboard.alerts(u))["alerts"]]
             for u in (chief, adam, bill, sue)}
    check("the alerts list: the owner sees all, each role what is about its sections, and a "
          "house server's crash loop is nobody's here",
          set(shown["chief"]) == {"orders.alert", "billing.alert", "agent.crash_loop",
                                  "agent.disk_full"}
          and shown["chief"].count("agent.crash_loop") == 1
          and set(shown["bill"]) == {"orders.alert", "billing.alert"}
          and set(shown["sue"]) == {"agent.crash_loop", "agent.disk_full"}
          and set(shown["adam"]) == {"orders.alert", "agent.crash_loop", "agent.disk_full"},
          shown)
    named = next(x for x in (await dashboard.alerts(chief))["alerts"]
                 if x["kind"] == "agent.crash_loop")
    check("...a server's alert names the server and says what happened in words",
          named["server"].endswith("'s world") and "crashed three times" in named["detail"],
          named)

    # --- 8. over HTTP: the doors and the roles ----------------------------------------------------------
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
        secrets_ = {}
        for who in ("chief", "adam", "bill", "sue"):
            setup = await access.begin_setup(who, PW)
            await access.enable(who, access.code_at(setup["secret"], time.time()))
            secrets_[who] = setup["secret"]
        cookies = {}
        for who in ("chief", "adam", "bill", "sue"):
            _t, cookies[who] = await sign_in(await auth.find_user(who), "dash")
        routes = ["/api/dash", "/api/dash/servers", "/api/dash/machines",
                  "/api/dash/revenue", "/api/dash/revenue/compare?mode=test",
                  "/api/dash/orders", "/api/dash/alerts"]
        dashboard._compared.clear()
        before = await books()
        asked_before = len(fake.requests)
        answers = {}
        for who in ("chief", "adam", "bill", "sue"):
            answers[who] = []
            for path in routes:
                s_, _b, _t = await call("GET", path, "dash", cookies[who])
                answers[who].append(s_)
        check("over HTTP, each role is answered by its sections and refused the rest",
              answers == {"chief": [200] * 7,
                          "adam": [200, 200, 200, 403, 403, 200, 200],
                          "bill": [200, 403, 403, 200, 200, 200, 200],
                          "sue": [200, 200, 403, 403, 403, 403, 200]}, answers)
        check("...and looking at all of it changed nothing here, and only asked Stripe",
              await books() == before
              and all(r["method"] == "GET" for r in fake.requests[asked_before:]))
        s_, front, _t = await call("GET", "/api/dash", "dash", cookies["sue"])
        s2, front_owner, _t = await call("GET", "/api/dash", "dash", cookies["chief"])
        check("the first screen says which sections; only the owner is told where alerts go",
              front["sections"] == ["servers"] and "alerts_to" not in front
              and front_owner["alerts_to"]["nowhere"] is True, (front, front_owner))
        s_, orders_, _t = await call("GET", "/api/dash/orders", "dash", cookies["adam"])
        check("an admin's failed orders carry no amounts", s_ == 200 and orders_["orders"]
              and "paid_minor" not in orders_["orders"][0], orders_)
        s_, bad, _t = await call("GET", "/api/dash/revenue?month=2026-13", "dash",
                                 cookies["chief"])
        s3, bad3, _t = await call("GET", "/api/dash/revenue?mode=both", "dash",
                                  cookies["chief"])
        check("a month or mode that is not one is refused", s_ == 400 and s3 == 400,
              (s_, bad, s3, bad3))
        none_ = await call("GET", "/api/dash/servers", "dash")
        _t, c_fred = await sign_in(friend, "panel")
        fred_ = await call("GET", "/api/dash/servers", "dash",
                           f"{surfaces.cookie_name('dash', False)}={_t}")
        _t, c_ann = await sign_in(people["ann"], "console")
        ann_ = await call("GET", "/api/dash/servers", "dash",
                          f"{surfaces.cookie_name('dash', False)}={_t}")
        check("not signed in, a friend's panel session and a customer's console session are "
              "all refused at the dashboard", none_[0] == 401 and fred_[0] == 401
              and ann_[0] == 401, (none_[0], fred_[0], ann_[0]))
        nofactor = await auth.create_user(username="nora", password=PW, role="support",
                                          must_change=False, staff=True)
        _t, c_nora = await sign_in(nofactor, "dash")
        s_, nb, _t = await call("GET", "/api/dash/servers", "dash", c_nora)
        check("staff without two-factor see nothing until it is on", s_ == 403
              and nb.get("error") == "two_factor_required", (s_, nb))
        elsewhere = []
        for door in ("panel", "console", "config", "support", "home"):
            _t, c_ = await sign_in(chief, door) if door in ("panel", "config", "support") \
                else (None, None)
            s_, _b, _t = await call("GET", "/api/dash/servers", door, c_)
            elsewhere.append(s_)
        check("the dashboard's routes are nowhere but the dashboard", all(
            s_ == 404 for s_ in elsewhere), elsewhere)
        written = []
        for route in main.app.routes:
            path, methods = getattr(route, "path", ""), getattr(route, "methods", None)
            if not methods or not path.startswith("/api/"):
                continue
            probe = path.replace("{", "").replace("}", "")
            for method in methods - {"HEAD", "GET"}:
                if surfaces.DASH in policy.doors_of(method, probe) \
                        and not path.startswith("/api/auth/"):
                    written.append(f"{method} {path}")
        check("nothing at the dashboard writes: every route it has is a GET, but signing in "
              "and looking after one's own account", written == [], written)
        s_, _b, _t = await call("POST", "/api/dash/servers", "dash", cookies["chief"], {})
        check("...and a write to one of its addresses finds nothing", s_ in (404, 405), s_)

        # --- 9. alerts going out -------------------------------------------------------------------------
        # Alerts are written on the real clock (the log stamps them), so the
        # rounds here run on it too; `unquiet` stands for the quiet time
        # having passed.
        world = {k: f"{people[k]['username']}'s world" for k in people}

        async def unquiet():
            async with db.session() as s:
                row = await s.get(Meta, staffalerts.SENT_KEY)
                if row is not None:
                    row.value = {**row.value, "last": 0}

        async def logged_alert(action, detail, server="", door="console", ago=0.0):
            async with db.session() as s:
                s.add(AuditEntry(actor="test", action=action, target=server, detail=detail,
                                 ok=False, door=door, at=db.from_epoch(time.time() - ago)))

        # Nowhere to send: the round says nothing, and moves on (turning
        # alerts on later does not send a month of old ones).
        check("with nowhere to send, a round sends nothing",
              await staffalerts.collect(now=time.time()) == 0 and await mails() == []
              and discord.posts == [])
        for bad in ("http://discord.com/api/webhooks/1234567/" + "x" * 30,
                    "https://discord.com.evil.example/api/webhooks/1234567/" + "x" * 30,
                    "https://evil.example/?https://discord.com/api/webhooks/1/" + "x" * 30,
                    "https://discord.com/api/webhooks/1234567/" + "x" * 30 + "/../../x",
                    "https://discord.com/api/webhooks/"):
            try:
                await vault.put("alerts.discord", bad, by=chief["id"])
                check(f"the Discord key refuses {bad[:40]}...", False)
            except vault.VaultError:
                pass
        await vault.put("alerts.discord", HOOK, by=chief["id"])
        await settings.write({"alerts.email": "alerts@fox.example.org"}, by=chief["id"])
        check("the Discord key takes a whole webhook address of Discord's",
              await vault.has("alerts.discord")
              and (await staffalerts.where_to())["discord"] is True)
        await logged_alert("agent.crash_loop", "exit_code=1", ann["sid"], ago=5)
        got = await staffalerts.collect(now=time.time())
        sent = await mails()
        check("a crash loop goes out: one mail to the alert address, one Discord message "
              "waiting", got == 1 and len(sent) == 1 and sent[0][0] == "alerts@fox.example.org"
              and sent[0][1] == "BlessForge: 1 alert" and world["ann"] in sent[0][2]
              and "crashed three times" in sent[0][2], sent)
        pushed = await staffalerts.push(now=time.time())
        check("...posted to Discord's address, pinging nobody", pushed["posted"] == 1
              and discord.posts[-1]["url"] == HOOK
              and discord.posts[-1]["body"]["allowed_mentions"] == {"parse": []}
              and world["ann"] in discord.posts[-1]["body"]["content"], discord.posts)
        check("...and the dashboard's address is in both",
              f"https://{HOSTS['dash']}/#/alerts" in sent[0][2]
              and f"https://{HOSTS['dash']}/#/alerts" in discord.posts[-1]["body"]["content"],
              sent[0][2])
        await unquiet()
        check("said once: the next round has nothing new",
              await staffalerts.collect(now=time.time()) == 0 and len(await mails()) == 1)
        await unquiet()
        await auth.audit(actor="blessforge", action="billing.alert", ok=False,
                         door="console", detail="Rule 2: ann@example.org's order is odd")
        await edit(Server, ben["sid"], name="`@everyone` <@&12345> look")
        await logged_alert("agent.disk_full", "used_mb=5200, limit_mb=5120", ben["sid"])
        await logged_alert("agent.crash_loop", "exit_code=1", house, door="")
        # Written a moment before the last round, committed after it: a slow
        # transaction. It is still found.
        await logged_alert("orders.alert", "order Y is late", ago=40)
        got = await staffalerts.collect(now=time.time())
        body = (await mails())[-1][2]
        check("the next ones go out together: a billing alert, a full disk and one that "
              "committed late; a house server's is not sent", got == 3
              and "5200 MB of its 5120 MB" in body and "order Y is late" in body
              and "Rule 2" in body and "The house's own" not in body, body)
        check("...no customer's email address leaves", "ann@example.org" not in body
              and "(an email address)" in body, body)
        await staffalerts.push(now=time.time())
        content = discord.posts[-1]["body"]["content"]
        check("...and a server's name cannot ping or break out of the message",
              "`" not in content and discord.posts[-1]["body"]["allowed_mentions"] ==
              {"parse": []} and "@everyone" in content, content)
        await logged_alert("agent.crash_loop", "exit_code=1", cat["sid"])
        check("within the quiet time, a new alert waits",
              await staffalerts.collect(now=time.time()) == 0)
        await unquiet()
        check("...and goes in the next message once it is over",
              await staffalerts.collect(now=time.time()) == 1
              and world["cat"] in (await mails())[-1][2])
        await settings.write({"alerts.money": False}, by=chief["id"])
        await unquiet()
        await logged_alert("orders.alert", "order Z")
        await logged_alert("agent.crash_loop", "exit_code=1", dan["sid"])
        got = await staffalerts.collect(now=time.time())
        body = (await mails())[-1][2]
        check("with money alerts off, an order's alert stays on the dashboard and does not "
              "go out; a server's does", got == 1 and "order Z" not in body
              and world["dan"] in body, body)
        await settings.write({"alerts.money": True}, by=chief["id"])
        await unquiet()
        async with db.session() as s:
            for i in range(30):
                s.add(AuditEntry(actor="node:n1", action="agent.crash_loop",
                                 target=dan["sid"], detail="exit_code=1", ok=False,
                                 door="console", at=db.from_epoch(time.time() - 30 + i)))
        got = await staffalerts.collect(now=time.time())
        body = (await mails())[-1][2]
        check("a burst is one message: twenty lines and the count of the rest", got == 30
              and body.count("\n- ") == 20 and "...and 10 more." in body, body[-200:])
        await staffalerts.push(now=time.time())
        check("...and one Discord message, inside Discord's limit",
              len(discord.posts[-1]["body"]["content"]) <= 2000
              and "more." in discord.posts[-1]["body"]["content"])

        # Discord failing.
        async def one_more():
            await unquiet()
            await logged_alert("agent.crash_loop", "exit_code=1", dan["sid"])
            return await staffalerts.collect(now=time.time())

        await one_more()
        P = time.time()
        discord.answers = [(429, {"retry_after": 7.5})]
        got = await staffalerts.push(now=P)
        check("Discord asking to slow down: tried again after the wait it asked for",
              got == {"posted": 0, "waiting": 1, "given_up": 0}
              and (await staffalerts.push(now=P + 5))["posted"] == 0
              and (await staffalerts.push(now=P + 8))["posted"] == 1, got)
        await one_more()
        discord.answers = [(404, {"message": "Unknown Webhook"})]
        posts_before = len(discord.posts)
        got = await staffalerts.push(now=P + 120)
        undelivered = await audits("alerts.undelivered")
        check("a webhook that is gone: given up at once, and said in the owner's log "
              "(without its address)", got["given_up"] == 1 and len(undelivered) == 1
              and "404" in undelivered[0] and "webhooks" not in undelivered[0]
              and len(discord.posts) == posts_before + 1, (got, undelivered))
        await one_more()
        discord.answers = [(500, None)] * 10
        stamp, tries = P + 240, 0
        for _ in range(8):
            got = await staffalerts.push(now=stamp)
            tries += 1
            if got["given_up"]:
                break
            stamp += 4000
        check("a Discord that keeps failing: tried six times, then given up",
              tries == staffalerts.DISCORD_TRIES and got["given_up"] == 1
              and len(await audits("alerts.undelivered")) == 2, (tries, got))
        discord.answers = []
        posted, wait, why = await staffalerts._post(
            "https://evil.example/api/webhooks/123456/" + "x" * 30, "hello")
        check("nothing is ever posted anywhere but Discord, whatever the key holds",
              posted is False and why.startswith("that is not")
              and not any("evil" in p["url"] for p in discord.posts))
        logged = "\n".join(await audits("alerts.undelivered") + await audits("config.alerts"))
        check("the webhook's secret is in no log entry", "Tok3n_" not in logged)

        # The machines.
        W = time.time()
        agent.down = True
        first = await staffalerts.watch(now=W)
        later = await staffalerts.watch(now=W + 200)
        again_ = await staffalerts.watch(now=W + 300)
        check("a machine silent for three minutes is said once (not at once, not twice)",
              first == [] and len(later) == 1 and "Machine 1 has not answered for 3 "
              "minutes" in later[0] and again_ == [], (first, later, again_))
        agent.down = False
        back = await staffalerts.watch(now=W + 400)
        check("...and again when it answers", len(back) == 1 and "answers again" in back[0]
              and (await audits("machines.alert", ok=True))[-1] == back[0], back)
        agent.disk_free = agent.disk_total // 20
        low = await staffalerts.watch(now=W + 500)
        still = await staffalerts.watch(now=W + 560)
        agent.disk_free = agent.disk_total // 5
        ok_ = await staffalerts.watch(now=W + 620)
        check("a machine's disk running out is said once, and once more when there is room",
              len(low) == 1 and "of disk left (5%)" in low[0] and still == []
              and len(ok_) == 1 and "room on its disk again" in ok_[0], (low, still, ok_))
        spare.down = True
        check("a machine never set up is not watched",
              await staffalerts.watch(now=W + 900) == []
              and await staffalerts.watch(now=W + 1200) == [])
        await unquiet()
        got = await staffalerts.collect(now=time.time())
        body = (await mails())[-1][2]
        check("machine alerts go out too", got == 4 and "Machine:" in body
              and "has not answered" in body and "answers again" in body, body[-400:])
        shown = [x["kind"] for x in (await dashboard.alerts(sue))["alerts"]]
        check("...and support sees them on the dashboard", "machines.alert" in shown)

        # The owner's test, at config.
        await staffalerts.push(now=time.time())
        setup = secrets_["chief"]
        token, c_cfg = await sign_in(chief, "config")
        s1, locked_, _t = await call("POST", "/api/config/alerts/test", "config", c_cfg, {})
        async with db.session() as s:
            from app.db.models import User
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
        await unlock.open_(token, "chief", access.code_at(setup, time.time()))
        posts_before = len(discord.posts)
        s2, sent_, _t = await call("POST", "/api/config/alerts/test", "config", c_cfg, {})
        s3, where_, _t = await call("GET", "/api/config/alerts", "config", c_cfg)
        check("a test alert needs the owner's session unlocked, and goes to both places at "
              "once", s1 == 403 and locked_.get("error") == "locked" and s2 == 200
              and sent_["posted"] == 1 and len(discord.posts) == posts_before + 1
              and (await mails())[-1][1] == "BlessForge: a test alert"
              and s3 == 200 and where_["alerts"]["email"] == "alerts@fox.example.org",
              (s1, s2, sent_, s3))
        s4, _b, _t = await call("POST", "/api/config/alerts/test", "dash", cookies["chief"],
                                {})
        check("...and is not at the dashboard", s4 == 404, s4)
        s_, keys_, _t = await call("GET", "/api/config/keys", "config", c_cfg)
        slot = next((k for k in keys_.get("keys", []) if k["name"] == "alerts.discord"), {})
        check("the Discord key is under Keys, set, and its value is never shown",
              slot.get("set") is True and HOOK not in _t and "Tok3n_" not in _t, slot)
    return all(out)


async def db_id(model, stripe_id):
    async with db.session() as s:
        return (await s.execute(select(model.id).where(
            model.stripe_invoice_id == stripe_id))).scalar_one()


if __name__ == "__main__":
    ok = asyncio.run(main_())
    print(f"\n{sum(out)}/{len(out)} checks passed")
    sys.exit(0 if ok else 1)
