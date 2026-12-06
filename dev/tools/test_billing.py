#!/usr/bin/env python3
"""The clock: a subscription that renews, one that misses a payment, and
what becomes of its server (app/billing.py has the rules).

What must hold:

  * a renewal that is paid just moves "paid until"; nobody is mailed;
  * a missed payment starts a clock of three dates, worked out once from the
    owner's timings, told to the customer, and never moved by a notice
    arriving twice or by the settings changing;
  * paying, at any time before the server is deleted, puts everything back;
  * nothing is suspended and nothing is deleted while Stripe cannot be
    asked;
  * a suspended server cannot be started: not through the panel, not by its
    machine, not by making another in its room, and one that is running is
    stopped (and killed if it will not stop);
  * the last warning goes out once, and nothing is deleted without it;
  * taking a subscription down is a one-way door whose steps go in an order
    that cannot take money for nothing: the invoice is voided first, and a
    payment that got there first turns the whole thing back;
  * a crash, a machine that is down or a Stripe that is down in the middle
    of it is finished by the next round, and nothing is done twice;
  * when Stripe ends a subscription the owner is told and the customer
    cannot be charged for it again;
  * only the owner moves a date, only later, with a fresh code, and the
    customer is told;
  * "Pay now" is the caller's own subscription's own invoice, or nothing.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_billing.py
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
from sqlalchemy import select  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import (access, allowances, auth, billing, catalogue, db, engine, legal,  # noqa: E402
                 mail, orders, paynotices, pools, settings, stripeapi, stripelink,
                 surfaces, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, Node, Order, OutboundMail,  # noqa: E402
                           Server, Subscription, User, WebhookEvent)
from app.engine import agent as agent_driver  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402
from app.stripeapi import StripeError  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024
DAY = 86400
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
AGREE = {"terms": 1, "privacy": 1, "acceptable-use": 1, "minecraft-eula": "1",
         "start-now": "1"}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    """A node's agent: what it was told, what is running on it, and the
    one rule of its own that matters here: it starts nothing whose record
    says suspended."""

    def __init__(self):
        self.network = {"closed": True, "enforced": True, "why": "checked"}
        self.specs, self.running, self.deleted, self.calls = {}, set(), [], []
        self.down = False           # the machine does not answer
        self.deaf = False           # a server on it will not stop when asked
        self.no_delete = False      # its disk refuses the delete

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
            if method == "PUT":
                self.specs[sid] = dict(body)
                return {}
            if method == "POST" and parts[3:] == ["power"]:
                action = body["action"]
                if action in ("start", "restart"):
                    if self.specs.get(sid, {}).get("suspended"):
                        raise EngineError("This server is suspended.", 409,
                                          {"detail": "This server is suspended.",
                                           "suspended": True})
                    self.running.add(sid)
                elif action == "kill" or (action == "stop" and not self.deaf):
                    self.running.discard(sid)
                return {}
            if method == "DELETE":
                if self.no_delete:
                    raise EngineError("the disk said no", 500)
                self.running.discard(sid)
                self.specs.pop(sid, None)
                self.deleted.append((sid, (kw.get("params") or {}).get("files")))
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
    except EngineError as e:
        body = e.body if isinstance(e.body, dict) else {}
        return e.status, body.get("error"), str(e)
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


async def main_() -> bool:
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fake = FakeStripe()
    stripeapi.transport = fake.transport

    async def no_sleep(_):
        return None
    stripeapi.sleep = no_sleep
    mail.transport = lambda to, subject, body: None
    agent_driver.STATS_TTL = 0          # every reading of the machine is a fresh one

    # One clock for BlessForge and for Stripe, moved by hand.
    T = {"t": float(int(time.time()))}
    billing.clock = lambda: T["t"]

    def later(days=0.0, seconds=0.0):
        T["t"] += days * DAY + seconds
        return T["t"]

    async with db.session() as s:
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
    await settings.write({"orders.countries": "NL", "checkout.open": True}, by=owner["id"])
    nut = await catalogue.create_plan({"code": "nut-1", "name": "Nut", "ram_mb": GB,
                                       "disk_gb": 5})
    await catalogue.set_price(nut["id"], currency="eur", term="month", amount_minor=300)
    await pools.set_split("n1", total_mb=64 * GB, system_mb=4 * GB, headroom_mb=4 * GB,
                          house_mb=8 * GB)             # 48 GB to sell
    check("the shop is ready to take test orders", await orders.missing("test") == [],
          await orders.missing("test"))

    async def tell(events):
        """Deliver Stripe's notices and apply them."""
        for event in events if isinstance(events, list) else [events]:
            body, sig = fake.signed("test", event, at=time.time())
            await paynotices.receive("test", body, sig)
        total = {}
        for _ in range(6):
            done = await paynotices.drain()
            for k, v in done.items():
                total[k] = total.get(k, 0) + v
            if not any(done.values()):
                break
        return total

    async def buy(user, server=True):
        """An order, paid; and a server made in its room. Bought on the
        real clock (a payment page lives for half an hour of it)."""
        fake.clock = time.time
        placed = await orders.place(user, {
            "plan": "nut-1", "term": "month", "currency": "eur", "country": "NL",
            "expect": {"first_minor": 300}, "agree": dict(AGREE)})
        number = placed["order"]["number"]
        await tell(fake.pay("test", fake.page("test", number)["id"]))
        fake.clock = lambda: T["t"]
        async with db.session() as s:
            order = (await s.execute(select(Order).where(Order.number == number))).scalar_one()
            sub = (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalar_one()
            got = {"number": number, "id": sub.id, "theirs": sub.stripe_subscription_id,
                   "room": sub.allowance_id, "user": user, "sid": None,
                   "status": sub.status}
        if server:
            got["sid"] = await engine.create_server(
                name=f"{user['username']}'s world", port=1, memory_mb=GB, node="n1",
                kind="customer", allowance={"id": got["room"], "user_id": user["id"]})
            await engine.power(got["sid"], "start")
        return got

    async def sub_(it):
        return await row(Subscription, it["id"])

    def theirs(it):
        return fake.worlds["test"].of("subscriptions")[it["theirs"]]

    def invoice(it):
        return fake.worlds["test"].of("invoices")[theirs(it)["latest_invoice"]]

    def asked(part, method=None, since=0):
        return [r for r in fake.requests[since:] if part in r["path"]
                and (method is None or r["method"] == method)]

    async def miss(it, action=False):
        """This subscription's term ends and the payment does not go through."""
        return await tell(fake.renew("test", it["theirs"], ok=False, action=action))

    names = ("ann", "ben", "cat", "dan", "eve", "fay", "gus", "hal", "ivy", "jon", "kim",
             "lee", "mia")
    people = {n: await customer(f"{n}@example.org") for n in names}
    ann = await buy(people["ann"])
    ben = await buy(people["ben"], server=False)
    cat, dan, eve, fay, gus, hal, ivy, jon, kim, lee = [
        await buy(people[n]) for n in ("cat", "dan", "eve", "fay", "gus", "hal", "ivy",
                                       "jon", "kim", "lee")]
    everyone = [ann, ben, cat, dan, eve, fay, gus, hal, ivy, jon, kim, lee]
    check("twelve orders were paid: twelve subscriptions, each active with its room",
          all(x["status"] == "active" and x["room"] for x in everyone),
          [x["status"] for x in everyone])
    T["t"] = float(int(time.time())) + 5

    # --- 1. a subscription that is paid just renews -------------------------------------
    mine = await billing.mine(people["ann"])
    check("a customer sees their subscription: the order, the plan, until when it is "
          "paid, and nothing to pay",
          len(mine) == 1 and mine[0]["order"] == ann["number"] and mine[0]["plan"] == "Nut"
          and mine[0]["status"] == "active" and mine[0]["unpaid"] is None
          and 29 * DAY < mine[0]["paid_until"] - T["t"] < 31 * DAY
          and mine[0]["server_id"] == ann["sid"], mine)
    check("...and nothing of Stripe's or of the house's is in it",
          not any(w in json.dumps(mine) for w in ("sub_", "in_", "cus_", "n1", "acct_")), mine)
    n0 = len(fake.requests)
    swept = await billing.sweep()
    check("the sweep reads every subscription it has not compared with Stripe yet, once",
          swept == {"looked": 12, "failed": 0, "running": 0}
          and len(asked("/v1/subscriptions/", "GET", n0)) == 12, swept)
    n0 = len(fake.requests)
    swept = await billing.sweep()
    check("...and not again a moment later: Stripe is asked nothing",
          swept["looked"] == 0 and len(fake.requests) == n0, swept)
    later(days=1, seconds=60)
    swept = await billing.sweep()
    check("a day later each is compared again (a notice that never came is found this "
          "way)", swept["looked"] == 12 and swept["failed"] == 0, swept)
    before = (await sub_(ann)).current_period_end
    later(days=29)
    done = await tell(fake.renew("test", ann["theirs"]))
    after = await sub_(ann)
    check("a renewal that is paid moves \"paid until\" a term on and changes nothing else",
          done.get("applied") == 2 and after.status == "active"
          and 29 * DAY < db.epoch(after.current_period_end) - db.epoch(before) < 31 * DAY
          and after.unpaid_since is None, (done, after.status))
    check("...and nobody is mailed about it by BlessForge (the receipt is Stripe's)",
          await mails("paid_again") == [] and await mails("payment_failed") == [])
    stray = fake.event("test", "invoice.payment_failed", {
        "id": "in_stray", "object": "invoice", "customer": "cus_somebody",
        "parent": {"subscription_details": {"subscription": "sub_not_ours"}}})
    done = await tell(stray)
    check("a notice about a subscription BlessForge does not keep is put aside, not "
          "retried", done.get("ignored") == 1 and not done.get("retry"), done)

    # --- 2. a missed payment starts the clock ---------------------------------------------
    later(days=30)
    due = T["t"]
    n_mail = len(await mails("payment_failed"))
    done = await miss(ann)
    late = await sub_(ann)
    d = {k: db.epoch(getattr(late, k)) for k in ("unpaid_since", "suspend_at", "warn_at",
                                                 "delete_at")}
    check("a payment that fails makes the subscription late, with the invoice to pay "
          "kept and the reason",
          late.status == "past_due" and late.unpaid_why == "failed"
          and late.latest_invoice_id == invoice(ann)["id"] and late.stripe_status == "past_due",
          (late.status, late.unpaid_why, late.latest_invoice_id))
    check("its clock is worked out once from the owner's timings: suspended 3 days after "
          "the payment was due, deleted 14 days after that, the last warning 3 days "
          "before deletion",
          d["unpaid_since"] == due and d["suspend_at"] == due + 3 * DAY
          and d["delete_at"] == due + 17 * DAY and d["warn_at"] == due + 14 * DAY, d)
    sent = await mails("payment_failed", "ann@example.org")
    check("the customer is mailed once, with both dates, the plan, the order and where "
          "to pay",
          len(sent) == n_mail + 1 and billing._day(d["suspend_at"]) in sent[-1][2]
          and billing._day(d["delete_at"]) in sent[-1][2] and ann["number"] in sent[-1][2]
          and "Nut" in sent[-1][2] and "https://console.shop.example.org/" in sent[-1][2]
          and "UTC" in sent[-1][2], sent[-1:])
    check("...and the owner's log says the same", any(
        ann["number"] in a and "a payment was missed" in a
        for a in await audits("billing.unpaid")), await audits("billing.unpaid"))
    again = fake.event("test", "invoice.payment_failed", dict(invoice(ann)))
    await tell(again)
    await billing.settle(ann["id"])
    await settings.write({"timings.grace_days": 10, "timings.suspended_days": 30},
                         by=owner["id"])
    await billing.settle(ann["id"])
    same = await sub_(ann)
    check("the same news again, and the owner changing the timings, move no date and "
          "send no second mail",
          all(db.epoch(getattr(same, k)) == v for k, v in d.items())
          and len(await mails("payment_failed", "ann@example.org")) == n_mail + 1)
    await settings.write({"timings.grace_days": 3, "timings.suspended_days": 14},
                         by=owner["id"])
    mine = (await billing.mine(people["ann"]))[0]
    check("the console is told what is waiting: late since when, the two dates, not "
          "suspended yet, and that it can be paid",
          mine["status"] == "past_due" and mine["paid_until"] is None
          and mine["unpaid"] == {"since": due, "why": "failed", "suspend_at": due + 3 * DAY,
                                 "delete_at": due + 17 * DAY, "suspended": False,
                                 "can_pay": True}, mine)
    await engine.power(ann["sid"], "restart")
    check("until the suspension date nothing is taken away: the server runs and can be "
          "restarted", ann["sid"] in agent.running)

    # --- 3. "Pay now" ------------------------------------------------------------------------
    link = await billing.pay_link(people["ann"], ann["number"])
    check("\"Pay now\" answers with the address of Stripe's page for that invoice",
          link["url"] == f"https://invoice.stripe.com/i/{invoice(ann)['id']}"
          and link["subscription"]["order"] == ann["number"], link)
    link = await billing.pay_link(people["ann"], ann["number"].lower())
    check("...whatever case the number is typed in", bool(link["url"]))
    wrong = [await refused(billing.pay_link(people["ben"], ann["number"])),
             await refused(billing.pay_link(people["ann"], "AAAA-BBBB-CCCC")),
             await refused(billing.pay_link(people["ann"], "")),
             await refused(billing.pay_link(people["ann"], None))]
    check("somebody else's subscription, a number that does not exist and no number are "
          "all the same \"no such subscription\"",
          all(w and w[0] == 404 and w[1] == "not_found" for w in wrong), wrong)
    link = await billing.pay_link(people["ben"], ben["number"])
    check("a subscription that is paid has nothing to pay: no address, and Stripe is not "
          "asked", link["url"] is None and link["subscription"]["unpaid"] is None, link)
    fake.fail(503, times=6, only="/v1/invoices/")
    r = await refused(billing.pay_link(people["ann"], ann["number"]))
    fake._script.clear()
    check("with Stripe unreachable \"Pay now\" says payments are not available, and "
          "nothing else", r and r[0] == 503 and r[1] == "payments_unavailable", r)
    real = dict(invoice(ann)["parent"])
    invoice(ann)["parent"] = {"subscription_details": {"subscription": cat["theirs"]}}
    r1 = await refused(billing.pay_link(people["ann"], ann["number"]))
    invoice(ann)["parent"] = real
    held = invoice(ann)["customer"]
    invoice(ann)["customer"] = invoice(cat)["customer"] if theirs(cat).get("latest_invoice") \
        else "cus_other"
    r2 = await refused(billing.pay_link(people["ann"], ann["number"]))
    invoice(ann)["customer"] = held
    check("an invoice that turns out to be another subscription's, or another customer's, "
          "is sent to nobody, and the owner is told",
          r1 and r1[0] == 409 and r1[1] == "not_payable" and r2 and r2[1] == "not_payable"
          and sum("is not its own at Stripe" in a
                  for a in await audits("billing.alert", ok=False)) == 2,
          (r1, r2, await audits("billing.alert")))
    presses = 0
    for _ in range(40):
        try:
            await billing.pay_link(people["ann"], ann["number"])
            presses += 1
        except billing.BillingError as e:
            slow = (e.status, e.error)
            break
    else:
        slow = None
    check("the presses are counted: twenty an hour for one account (Stripe is asked each "
          "time), then \"slow down\"",
          slow == (429, "slow_down") and presses == 20 - 5, (slow, presses))
    T["t"] += 3700          # the hour passes

    # --- 4. paying puts everything back -------------------------------------------------------
    n_back = len(await mails("paid_again"))
    done = await tell(fake.pays("test", invoice(ann)["id"]))
    back = await sub_(ann)
    check("the customer pays on Stripe's page: the subscription is active again and its "
          "clock is gone, every part of it",
          back.status == "active" and back.unpaid_since is None and back.suspend_at is None
          and back.warn_at is None and back.delete_at is None and back.unpaid_why == ""
          and back.latest_invoice_id is None and back.suspended_at is None,
          (back.status, back.unpaid_since))
    sent = await mails("paid_again", "ann@example.org")
    check("...and they are thanked, once", len(sent) == n_back + 1
          and ann["number"] in sent[-1][2], sent[-1:])
    link = await billing.pay_link(people["ann"], ann["number"])
    check("...with nothing more to pay", link["url"] is None
          and link["subscription"]["status"] == "active", link)

    # --- 5. nothing is taken away while Stripe cannot be asked; then: suspended ---------------
    later(days=30)
    due = T["t"]
    await miss(ann)
    await miss(ben)
    later(days=3, seconds=120)
    fake.fail(503, times=40, only="/v1/subscriptions/")
    swept = await billing.sweep()
    fake._script.clear()
    still = await sub_(ann)
    check("on the suspension date, with Stripe unreachable, nothing is suspended",
          swept["failed"] >= 2 and still.status == "past_due"
          and (await row(Allowance, ann["room"])).suspended_at is None
          and ann["sid"] in agent.running, (swept, still.status))
    n_calls = len(agent.calls)
    later(seconds=90)
    swept = await billing.sweep()
    gone = await sub_(ann)
    room, server = await row(Allowance, ann["room"]), await row(Server, ann["sid"])
    check("when Stripe answers (and says it is still unpaid) the subscription is "
          "suspended: its room and its server are both marked",
          gone.status == "suspended" and gone.suspended_at is not None
          and room.suspended_at is not None and server.suspended_at is not None
          and room.revoked_at is None, (gone.status, room.suspended_at))
    check("...the room still counts against the pool: paying must find it there",
          (await allowances.of_customer(people["ann"]["id"]))[0]["suspended"] is True)
    told = [b for m, p, b in agent.calls[n_calls:] if m == "PUT" and p.endswith(ann["sid"])]
    check("...its machine is told with the rest of the server's record, and the running "
          "server is asked to stop (not killed: it saves first)",
          told and told[-1]["suspended"] is True and ann["sid"] not in agent.running
          and agent.asked(ann["sid"])[-1] == "stop", (told[-1:], agent.asked(ann["sid"])))
    sent = await mails("suspended", "ann@example.org")
    check("...and the customer is mailed that it is suspended, with the deletion date",
          len(sent) == 1 and billing._day(due + 17 * DAY) in sent[0][2], sent)
    starts = [await refused(engine.power(ann["sid"], a))
              for a in ("start", "restart", "switch", "start_server")]
    check("a suspended server is not started, restarted or switched to through the "
          "panel's one way of starting anything",
          all(r and r[0] == 409 and r[1] == "suspended" for r in starts), starts)
    await engine.power(ann["sid"], "stop")
    await engine.power(ann["sid"], "kill")
    check("...and stopping it is always allowed", True)
    agent.specs[ann["sid"]]["suspended"] = True
    r = None
    try:
        await agent.call("POST", f"/v1/servers/{ann['sid']}/power", json={"action": "start"})
    except EngineError as e:
        r = e.status
    check("its machine refuses too, whoever asks it", r == 409 and ann["sid"] not in agent.running)
    r = await refused(engine.create_server(
        name="Another", port=1, memory_mb=GB, node="n1", kind="customer",
        allowance={"id": ben["room"], "user_id": people["ben"]["id"]}))
    async with db.session() as s:
        made = (await s.execute(select(Server).where(
            Server.owner_id == people["ben"]["id"]))).scalars().all()
    check("no server can be made in suspended room", r and r[0] == 409
          and r[1] == "suspended" and made == []
          and (await row(Subscription, ben["id"])).status == "suspended", r)
    r1 = await refused(allowances.revoke(ben["room"]))
    r2 = await refused(allowances.revoke(cat["room"]))
    check("room a subscription pays for cannot be taken back by hand: its customer would "
          "go on paying for nothing",
          r1 and r1[0] == 409 and r1[1] == "paid_for" and r2 and r2[0] == 409, (r1, r2))
    mine = (await billing.mine(people["ann"]))[0]
    link = await billing.pay_link(people["ann"], ann["number"])
    check("the console says it is suspended, and \"Pay now\" still leads to the invoice",
          mine["status"] == "suspended" and mine["unpaid"]["suspended"] is True
          and mine["unpaid"]["can_pay"] is True and bool(link["url"]), (mine, link))

    # A server that will not stop; and one its machine started again.
    agent.running.add(ann["sid"])
    agent.deaf = True
    later(seconds=61)
    swept = await billing.sweep()
    check("the sweep finds a suspended server running, tells its machine again and asks "
          "it to stop", swept["running"] == 1 and agent.asked(ann["sid"])[-1] == "stop"
          and agent.specs[ann["sid"]]["suspended"] is True, (swept, agent.asked(ann["sid"])[-3:]))
    later(seconds=61)
    await billing.sweep()
    check("...a minute later it is still given time", agent.asked(ann["sid"])[-1] == "stop"
          and ann["sid"] in agent.running)
    later(seconds=61)
    await billing.sweep()
    agent.deaf = False
    check("...and after two minutes it is killed",
          agent.asked(ann["sid"])[-1] == "kill" and ann["sid"] not in agent.running,
          agent.asked(ann["sid"])[-3:])

    # --- 6. paying while suspended ---------------------------------------------------------------
    n_back = len(await mails("paid_again", "ann@example.org"))
    agent.down = True               # the machine misses the news
    await tell(fake.pays("test", invoice(ann)["id"]))
    agent.down = False
    back = await sub_(ann)
    room, server = await row(Allowance, ann["room"]), await row(Server, ann["sid"])
    check("the customer pays while suspended: active again, the room and the server "
          "unmarked, and thanked",
          back.status == "active" and back.unpaid_since is None and room.suspended_at is None
          and server.suspended_at is None
          and len(await mails("paid_again", "ann@example.org")) == n_back + 1, back.status)
    check("...the server is not started for them: that is theirs to do",
          ann["sid"] not in agent.running)
    check("the machine was down and still holds it suspended",
          agent.specs[ann["sid"]]["suspended"] is True)
    await engine.power(ann["sid"], "start")
    check("...so when the customer starts it and the machine refuses, the panel sends the "
          "record again and the start goes through",
          ann["sid"] in agent.running and agent.specs[ann["sid"]]["suspended"] is False)
    await tell(fake.pays("test", invoice(ben)["id"]))
    made = await engine.create_server(
        name="Ben's world", port=1, memory_mb=GB, node="n1", kind="customer",
        allowance={"id": ben["room"], "user_id": people["ben"]["id"]})
    check("...and room that is paid for again takes a server again", bool(made))
    ben["sid"] = made

    # --- 7. the last warning, and deletion -------------------------------------------------------
    later(days=30)
    due = T["t"]
    await miss(ann)
    later(days=3, seconds=120)
    await billing.sweep()
    check("ann misses a payment again and is suspended three days later",
          (await sub_(ann)).status == "suspended")
    later(days=10, seconds=3600)        # day 13 and an hour: the warning is not due yet
    await billing.sweep()
    check("a day before the warning is due, none is sent",
          await mails("last_warning", "ann@example.org") == [])
    later(days=1)
    await billing.sweep()
    later(seconds=120)
    await billing.sweep()
    sent = await mails("last_warning", "ann@example.org")
    warned = await sub_(ann)
    check("three days before deletion the last warning goes out, once, with the date and "
          "that it cannot be undone",
          len(sent) == 1 and billing._day(due + 17 * DAY) in sent[0][2]
          and "cannot be undone" in sent[0][2] and warned.warned_at is not None
          and db.epoch(warned.delete_at) == due + 17 * DAY, sent)
    later(days=3)
    fake.fail(503, times=40, only="/v1/subscriptions/")
    swept = await billing.sweep()
    fake._script.clear()
    check("on the deletion date, with Stripe unreachable, nothing is deleted",
          (await sub_(ann)).status == "suspended" and agent.deleted == []
          and await row(Server, ann["sid"]) is not None, swept)
    # The machine refuses the delete: the door has been gone through, and
    # stays gone through.
    agent.no_delete = True
    n0 = len(fake.requests)
    later(seconds=90)
    swept = await billing.sweep()
    half = await sub_(ann)
    order_ = [(r["method"], r["path"].rsplit("/", 1)[-1] if r["method"] == "POST"
               else r["path"].split("/")[2]) for r in fake.requests[n0:]
              if r["method"] in ("POST", "DELETE")]
    check("when Stripe answers, the subscription is taken down: first the waiting invoice "
          "is voided, then the subscription is ended at Stripe",
          order_ == [("POST", "void"), ("DELETE", "subscriptions")]
          and invoice(ann)["status"] == "void" and theirs(ann)["status"] == "canceled",
          order_)
    check("...its machine refused the delete, so it is not ended yet: the server, the "
          "room and the record all still stand",
          half.status == "ending" and swept["failed"] == 1
          and await row(Server, ann["sid"]) is not None
          and (await row(Allowance, ann["room"])).revoked_at is None
          and await mails("server_deleted") == [], (half.status, swept))
    # Voiding the invoice made Stripe call the subscription "active" for a
    # moment, and it told us so. That must not bring anything back.
    flips = [e for e in fake.worlds["test"].events
             if e["type"] == "customer.subscription.updated"
             and e["data"]["object"]["id"] == ann["theirs"]
             and e["data"]["object"]["status"] == "active"][-1:]
    done = await tell(flips + [fake.event("test", "invoice.voided", dict(invoice(ann)))])
    check("a notice that it is \"active\" (Stripe's word, for a moment, after the void) "
          "brings nothing back: there is no way back through that door",
          (await sub_(ann)).status == "ending"
          and (await row(Allowance, ann["room"])).suspended_at is not None, done)
    r = await refused(billing.more_time(ann["id"], 5))
    check("...and more time cannot be given to one that is being taken down",
          r and r[0] == 409 and r[1] == "not_late", r)
    link = await billing.pay_link(people["ann"], ann["number"])
    check("...nor can it be paid any more", link["url"] is None
          and link["subscription"]["unpaid"]["can_pay"] is False, link)
    later(seconds=3700)
    await billing.sweep()
    await billing.sweep(now=T["t"] + 61)
    stuck = [a for a in await audits("billing.alert", ok=False) if "still not been taken" in a]
    check("an hour on and still not taken down, the owner is told, once",
          len(stuck) == 1 and ann["number"] in stuck[0]
          and (await sub_(ann)).note == billing._STUCK, stuck)
    agent.no_delete = False
    promised = None
    async with db.session() as s:
        promised = await pools.promised(s, "n1")
    later(seconds=200)
    n0 = len(fake.requests)
    swept = await billing.sweep()
    ended = await sub_(ann)
    room = await row(Allowance, ann["room"])
    check("when the machine obeys, the server and its files are deleted, the room goes "
          "back to the pool and the subscription is ended",
          ended.status == "ended" and ended.ended_at is not None and ended.note == ""
          and agent.deleted == [(ann["sid"], "true")] and await row(Server, ann["sid"]) is None
          and room.revoked_at is not None and room.server_id is None,
          (ended.status, agent.deleted, room.revoked_at))
    check("...nothing was asked of Stripe twice that changes anything",
          [r["method"] for r in fake.requests[n0:] if r["method"] != "GET"] in ([], ["DELETE"]),
          [(r["method"], r["path"]) for r in fake.requests[n0:]])
    sent = await mails("server_deleted", "ann@example.org")
    check("...the customer is told, once, and the owner's log has it",
          len(sent) == 1 and ann["number"] in sent[0][2]
          and any(ann["number"] in a and "files were deleted" in a
                  for a in await audits("billing.end")), sent)
    check("...and the customer's console no longer lists it",
          await billing.mine(people["ann"]) == []
          and await allowances.of_customer(people["ann"]["id"]) == [])
    n_calls, n_mail = len(agent.calls), len(await mails("server_deleted"))
    done = await tell(fake.event("test", "customer.subscription.deleted", dict(theirs(ann))))
    await billing.settle(ann["id"])
    later(days=2)
    await billing.sweep()
    check("an ended subscription is left alone: by a late notice, by being settled again, "
          "by the sweep",
          (await sub_(ann)).status == "ended" and len(await mails("server_deleted")) == n_mail
          and not [c for c in agent.calls[n_calls:] if c[0] == "DELETE"], done)

    # --- 8. paid in the last moment ---------------------------------------------------------------
    later(days=30)
    await miss(cat)
    later(days=17, seconds=300)
    # (Not swept in between: BlessForge was "down" for the whole of it.)
    await billing.settle(cat["id"])
    behind = await sub_(cat)
    sent = await mails("last_warning", "cat@example.org")
    check("BlessForge was not running from before the suspension date until after the "
          "deletion date: when it is back the server is suspended and the last warning "
          "goes out, and the deletion WAITS a day for it",
          behind.status == "suspended" and len(sent) == 1
          and db.epoch(behind.delete_at) == T["t"] + DAY
          and billing._day(T["t"] + DAY) in sent[0][2]
          and await mails("suspended", "cat@example.org") == []
          and await row(Server, cat["sid"]) is not None, (behind.status, sent))
    later(days=1, seconds=60)

    def pays_first(request):
        """The customer pays in the instant before the invoice is voided."""
        if request.method == "POST" and request.url.path.endswith("/void"):
            fake._script.remove(pays_first)
            late_notices.extend(fake.pays("test", invoice(cat)["id"]))
        return None
    late_notices = []
    fake._script.append(pays_first)
    n_del = len(agent.deleted)
    status = await billing.settle(cat["id"])
    saved = await sub_(cat)
    check("the customer pays in the instant before the invoice would be voided: the "
          "void is refused, nothing is taken down, and the subscription is settled as "
          "what it now is, paid",
          status == "active" and saved.status == "active" and saved.unpaid_since is None
          and theirs(cat)["status"] == "active" and len(agent.deleted) == n_del
          and await row(Server, cat["sid"]) is not None
          and (await row(Allowance, cat["room"])).suspended_at is None
          and len(await mails("paid_again", "cat@example.org")) == 1
          and await mails("server_deleted", "cat@example.org") == [],
          (status, saved.status, theirs(cat)["status"]))
    done = await tell(late_notices)
    check("...and Stripe's own notices of that payment change nothing more",
          (await sub_(cat)).status == "active"
          and len(await mails("paid_again", "cat@example.org")) == 1, done)

    # --- 9. when Stripe ends it -------------------------------------------------------------------
    later(days=30)
    due = T["t"]
    await miss(dan)
    later(days=1)
    n_alert = len(await audits("billing.alert", ok=False))
    done = await tell(fake.gives_up("test", dan["theirs"], to="canceled"))
    over = await sub_(dan)
    check("Stripe gives up on a missed payment and ends the subscription: the dates the "
          "customer was told stand, and the server runs until the suspension date",
          over.status == "past_due" and over.unpaid_why == "ended"
          and db.epoch(over.suspend_at) == due + 3 * DAY
          and db.epoch(over.delete_at) == due + 17 * DAY and dan["sid"] in agent.running,
          (over.status, over.unpaid_why))
    check("...the invoice that was waiting is voided at once: nobody can pay for a "
          "subscription that cannot come back",
          invoice(dan)["status"] == "void" and over.latest_invoice_id is None)
    mine = (await billing.mine(people["dan"]))[0]
    link = await billing.pay_link(people["dan"], dan["number"])
    check("...so the console offers nothing to pay", mine["unpaid"]["can_pay"] is False
          and mine["unpaid"]["why"] == "ended" and link["url"] is None, (mine, link))
    sent = await mails("sub_ended", "dan@example.org")
    alerts = (await audits("billing.alert", ok=False))[n_alert:]
    check("...the customer is told it has ended, with both dates, and the owner is told "
          "what to change at Stripe",
          len(sent) == 1 and billing._day(due + 3 * DAY) in sent[0][2]
          and billing._day(due + 17 * DAY) in sent[0][2] and len(alerts) == 1
          and dan["number"] in alerts[0] and "past due" in alerts[0], (sent, alerts))
    await billing.settle(dan["id"])
    check("...once", len(await mails("sub_ended", "dan@example.org")) == 1
          and len(await audits("billing.alert", ok=False)) == n_alert + 1)
    later(days=2, seconds=120)
    await billing.sweep()
    check("on the date it was told, it is suspended", (await sub_(dan)).status == "suspended"
          and dan["sid"] not in agent.running
          and len(await mails("suspended", "dan@example.org")) == 1)
    later(days=14, seconds=120)
    await billing.sweep()                # the last warning went out days ago? no: do it now
    later(days=1, seconds=120)
    n0 = len(fake.requests)
    await billing.sweep()
    check("...and deleted in its turn; ending what Stripe already ended is \"so it is\"",
          (await sub_(dan)).status == "ended" and await row(Server, dan["sid"]) is None
          and len(await mails("last_warning", "dan@example.org")) == 1
          and len(await mails("server_deleted", "dan@example.org")) == 1,
          ((await sub_(dan)).status, [(r["method"], r["path"]) for r in fake.requests[n0:]]))

    n_alert = len(await audits("billing.alert", ok=False))
    n_stop = len(agent.asked(eve["sid"], "stop"))
    await tell(fake.ends("test", eve["theirs"]))
    over = await sub_(eve)
    kept = await row(Server, eve["sid"])
    sent = await mails("sub_lapsed", "eve@example.org")
    check("somebody ends a PAID subscription in Stripe's dashboard: that is a "
          "cancellation, not a missed payment. Its room goes back to the pool at once, "
          "and its server is stopped and kept, with its files, for the time a suspended "
          "server is kept",
          over.status == "cancelled" and over.unpaid_since is None
          and (await row(Allowance, eve["room"])).revoked_at is not None
          and kept.shelved_at is not None and kept.suspended_at is not None
          and db.epoch(kept.kept_until) == T["t"] + 14 * DAY
          and len(agent.asked(eve["sid"], "stop")) == n_stop + 1
          and eve["sid"] not in agent.running, (over.status, over.unpaid_why))
    check("...one mail says until when; and the owner is told it was not the customer's "
          "own Cancel",
          len(sent) == 1 and billing._day(T["t"] + 14 * DAY) in sent[0][2]
          and await mails("suspended", "eve@example.org") == []
          and await mails("sub_ended", "eve@example.org") == []
          and len(await audits("billing.alert", ok=False)) == n_alert + 1, sent)
    check("...its last invoice was paid long ago and is left alone",
          invoice(eve)["status"] == "paid")

    # Paid after Stripe had ended it: money for nothing.
    later(days=30)
    await miss(fay)
    waiting = invoice(fay)["id"]
    fake.gives_up("test", fay["theirs"], to="canceled")        # ...and we are not told
    n_alert = len(await audits("billing.alert", ok=False))
    await tell(fake.pays("test", waiting))
    odd = await sub_(fay)
    alerts = (await audits("billing.alert", ok=False))[n_alert:]
    check("an invoice paid AFTER Stripe ended its subscription bought nothing: the owner "
          "is told to refund it, and the server is kept a week so that they can look",
          odd.unpaid_why == "ended" and odd.note == billing._FOR_NOTHING
          and db.epoch(odd.delete_at) >= T["t"] + 7 * DAY
          and any("refund it in Stripe" in a and fay["number"] in a for a in alerts)
          and theirs(fay)["status"] == "canceled", (odd.note, alerts))
    await billing.settle(fay["id"])
    check("...told once", len([a for a in (await audits("billing.alert", ok=False))[n_alert:]
                               if "refund it in Stripe" in a]) == 1)
    listed = await billing.listing(status="past_due")
    check("...and it is marked for the owner in the list",
          [x["needs_you"] for x in listed["subscriptions"] if x["order"] == fay["number"]]
          == [True], listed)

    await miss(gus)
    await tell(fake.gives_up("test", gus["theirs"], to="unpaid"))
    marked = await sub_(gus)
    check("Stripe marking a subscription \"unpaid\" (its other setting) is a missed "
          "payment like any other: the clock runs, and it can still be paid",
          marked.status == "past_due" and marked.unpaid_why == "failed"
          and marked.stripe_status == "unpaid" and marked.latest_invoice_id is not None,
          (marked.status, marked.stripe_status))
    theirs(hal)["status"] = "paused"
    n_alert = len(await audits("billing.alert", ok=False))
    s1 = await billing.settle(hal["id"])
    s2 = await billing.settle(hal["id"])
    odd = await sub_(hal)
    check("a word of Stripe's this clock has no rule for changes nothing, and the owner "
          "is told once",
          s1 == s2 == "active" and odd.status == "active" and "paused" in odd.note
          and len(await audits("billing.alert", ok=False)) == n_alert + 1
          and (await billing.listing())["subscriptions"] and odd.stripe_status == "paused",
          (s1, odd.note))
    theirs(hal)["status"] = "active"
    await billing.settle(hal["id"])
    check("...and when Stripe calls it active again the note goes",
          (await sub_(hal)).note == "")

    # Paid is paid, whatever Stripe calls the subscription this second.
    later(days=30)
    await miss(hal)
    later(days=3, seconds=120)
    await billing.sweep()
    check("hal misses a payment and is suspended", (await sub_(hal)).status == "suspended")
    invoice(hal).update(status="paid", amount_paid=300, amount_remaining=0)
    status = await billing.settle(hal["id"])            # ...and Stripe still says past_due
    paid = await sub_(hal)
    check("its latest invoice is paid while Stripe still calls the subscription past "
          "due: paid is paid, and everything is back",
          status == "active" and paid.status == "active" and paid.unpaid_since is None
          and paid.stripe_status == "past_due"
          and (await row(Server, hal["sid"])).suspended_at is None
          and len(await mails("paid_again", "hal@example.org")) == 1,
          (status, paid.stripe_status))
    theirs(hal)["status"] = "active"
    later(days=30)
    await miss(hal)
    async with db.session() as s:
        forced = await s.get(Subscription, hal["id"])
        forced.status, forced.latest_invoice_id = "ending", None
        await allowances.suspend(s, await s.get(Allowance, hal["room"]))
    invoice(hal).update(status="paid", amount_paid=300, amount_remaining=0)
    n0, n_del = len(fake.requests), len(agent.deleted)
    status = await billing.settle(hal["id"])
    check("one that is about to be taken down is read from Stripe again at the door: its "
          "latest invoice turns out to be paid, so nothing is ended at Stripe, nothing "
          "is deleted, and it is active",
          status == "active" and (await sub_(hal)).status == "active"
          and not asked("/v1/subscriptions/", "DELETE", n0) and len(agent.deleted) == n_del
          and await row(Server, hal["sid"]) is not None
          and (await row(Allowance, hal["room"])).suspended_at is None,
          (status, [(r["method"], r["path"]) for r in fake.requests[n0:]]))
    theirs(hal)["status"] = "active"

    # --- 10. the dates themselves -----------------------------------------------------------------
    conf = {"grace": 3, "kept": 14, "warn": 3}
    D = billing.dates
    check("the dates: 3 days of grace from when the payment was due, 14 kept, warned 3 "
          "before", D(1000, 1000, conf) == {"since": 1000, "suspend": 1000 + 3 * DAY,
                                            "warn": 1000 + 14 * DAY,
                                            "delete": 1000 + 17 * DAY})
    heard_late = D(1000, 1000 + 5 * DAY, conf)
    check("heard five days late (BlessForge was down): the customer still gets a full day "
          "between being told and being suspended",
          heard_late["suspend"] == 1000 + 6 * DAY and heard_late["delete"] == 1000 + 20 * DAY
          and heard_late["since"] == 1000, heard_late)
    check("no grace at all is the owner's to choose: suspended as soon as it is known",
          D(1000, 1500, {**conf, "grace": 0})["suspend"] == 1500)
    check("ended at Stripe: suspended now, whatever the grace",
          D(1000, 1500, conf, over=True)["suspend"] == 1500)
    check("a due date in the future (a clock that disagrees) is not believed",
          D(9000, 1000, conf)["since"] == 1000)
    short = D(1000, 1000, {"grace": 1, "kept": 1, "warn": 1})
    check("the warning is never before the suspension, and never after the deletion",
          short["suspend"] == short["warn"] < short["delete"]
          and D(0, 0, {"grace": 1, "kept": 2, "warn": 0})["warn"]
          == D(0, 0, {"grace": 1, "kept": 2, "warn": 0})["delete"], short)

    await settings.write({"timings.grace_days": 0}, by=owner["id"])
    n_stop = len(agent.asked(ivy["sid"], "stop"))
    await miss(ivy, action=True)
    at_once = await sub_(ivy)
    check("with no grace, a failed payment suspends in the same step",
          at_once.status == "suspended" and at_once.unpaid_why == "action"
          and len(agent.asked(ivy["sid"], "stop")) == n_stop + 1, at_once.status)
    sent = await mails("payment_action", "ivy@example.org")
    check("...and one mail says so (the bank wants the payment confirmed), not two",
          len(sent) == 1 and "confirm" in sent[0][2]
          and await mails("suspended", "ivy@example.org") == []
          and await mails("payment_failed", "ivy@example.org") == [], sent)
    await settings.write({"timings.grace_days": 3}, by=owner["id"])
    await tell(fake.pays("test", invoice(ivy)["id"]))
    check("...paying brings it straight back", (await sub_(ivy)).status == "active"
          and (await row(Server, ivy["sid"])).suspended_at is None)

    # A notice that never came.
    later(days=30)
    fake.renew("test", jon["theirs"], ok=False)            # nobody tells us
    later(days=1, seconds=120)
    await billing.sweep()
    found = await sub_(jon)
    check("a failed payment whose notice never arrived is found by the daily comparison, "
          "and the customer still has a full day before suspension",
          found.status == "past_due"
          and db.epoch(found.suspend_at) >= T["t"] + DAY - 1
          and len(await mails("payment_failed", "jon@example.org")) == 1,
          (found.status, db.epoch(found.suspend_at) - T["t"]))

    # --- 11. more time -----------------------------------------------------------------------------
    was = {k: db.epoch(getattr(found, k)) for k in ("suspend_at", "warn_at", "delete_at")}
    before, after = await billing.more_time(jon["id"], 5)
    moved = await sub_(jon)
    check("the owner gives a late customer five more days: every date moves five days "
          "later",
          all(db.epoch(getattr(moved, k)) == v + 5 * DAY for k, v in was.items())
          and before["unpaid"]["delete_at"] == was["delete_at"]
          and after["unpaid"]["delete_at"] == was["delete_at"] + 5 * DAY, (was, after))
    sent = await mails("more_time", "jon@example.org")
    check("...and the customer is mailed the new ones",
          len(sent) == 1 and billing._day(was["suspend_at"] + 5 * DAY) in sent[0][2]
          and billing._day(was["delete_at"] + 5 * DAY) in sent[0][2], sent)
    later(days=was["suspend_at"] / DAY - T["t"] / DAY + 1)       # the OLD date has passed
    await billing.sweep()
    check("...the old suspension date passes and nothing happens",
          (await sub_(jon)).status == "past_due" and jon["sid"] in agent.running)
    later(days=5)
    await billing.sweep()
    later(days=11, seconds=300)
    await billing.sweep()
    later(seconds=120)
    await billing.sweep()
    warned = await sub_(jon)
    check("...on the new one it is suspended, and later warned",
          warned.status == "suspended" and warned.warned_at is not None
          and len(await mails("last_warning", "jon@example.org")) == 1, warned.status)
    held = db.epoch(warned.suspend_at)
    await billing.more_time(jon["id"], 7)
    more = await sub_(jon)
    check("more time for one that is suspended and already warned: the suspension is "
          "history and stays, the deletion moves, and it will be warned again",
          db.epoch(more.suspend_at) == held and more.status == "suspended"
          and db.epoch(more.delete_at) == db.epoch(warned.delete_at) + 7 * DAY
          and more.warned_at is None, (more.warned_at, more.status))
    later(days=7, seconds=300)
    await billing.sweep()
    later(seconds=120)
    await billing.sweep()
    check("...as it is, for the new date",
          len(await mails("last_warning", "jon@example.org")) == 2
          and billing._day(db.epoch(more.delete_at))
          in (await mails("last_warning", "jon@example.org"))[-1][2])
    gone = await sub_(eve)
    check("meanwhile the server kept from the subscription that was ended in the "
          "dashboard has been warned and deleted in its turn, and its customer was told "
          "that its time was up, not that it went unpaid",
          gone.status == "ended" and await row(Server, eve["sid"]) is None
          and len(await mails("files_warning", "eve@example.org")) == 1
          and len(await mails("files_deleted", "eve@example.org")) == 1
          and await mails("server_deleted", "eve@example.org") == [], gone.status)
    bad = [await refused(billing.more_time(jon["id"], n)) for n in (0, 61, "3", True, None, 2.5)]
    bad += [await refused(billing.more_time(kim["id"], 3)),
            await refused(billing.more_time(987654, 3)),
            await refused(billing.more_time(ann["id"], 3)),
            await refused(billing.more_time("1", 3))]
    check("more time is 1 to 60 whole days, for a subscription that is late: anything "
          "else, an active one, an ended one and no such one are refused",
          [b and b[0] for b in bad] == [400] * 6 + [409, 404, 409, 404], bad)

    # --- 12. the sweep, twice at once; and what is not the clock's ---------------------------------
    later(days=1, seconds=120)
    n0 = len(fake.requests)
    two = await asyncio.gather(billing.sweep(), billing.sweep())
    looked = two[0]["looked"] + two[1]["looked"]
    async with db.session() as s:
        living = len((await s.execute(select(Subscription.id).where(
            Subscription.status.in_(billing.LIVING)))).all())
    check("two sweeps at the same moment share the work: each living subscription is "
          "looked at once", looked == living
          and len(asked("/v1/subscriptions/", "GET", n0)) == living, (two, living))
    async with db.session() as s:
        dead = Subscription(customer_id=(await sub_(kim)).customer_id,
                            plan_id=nut["id"], status="failed", mode="test",
                            stripe_subscription_id="sub_refunded_long_ago")
        s.add(dead)
        await s.flush()
        dead_id = dead.id
    check("a subscription that never got its room (refunded in part c) is not the "
          "clock's: settled, it is left exactly as it is, and Stripe is not asked",
          await billing.settle(dead_id) == "failed"
          and await billing.settle(987654) == "gone")

    # --- 13. the owner's list ------------------------------------------------------------------------
    listing = await billing.listing()
    by = {x["order"]: x for x in listing["subscriptions"]}
    check("the owner's list has every subscription, newest first, with whose it is, "
          "Stripe's word for it and where its clock stands",
          by[jon["number"]]["email"] == "jon@example.org"
          and by[jon["number"]]["status"] == "suspended"
          and by[jon["number"]]["unpaid"]["delete_at"] == db.epoch(more.delete_at)
          and by[ann["number"]]["status"] == "ended" and by[ann["number"]]["ended"]
          and by[kim["number"]]["status"] == "active" and by[kim["number"]]["paid_until"]
          and by[kim["number"]]["stripe_status"] == "active"
          and [x["id"] for x in listing["subscriptions"]]
          == sorted((x["id"] for x in listing["subscriptions"]), reverse=True),
          {k: v["status"] for k, v in by.items()})
    only = await billing.listing(status="ended")
    paged = await billing.listing(limit=5)
    rest = await billing.listing(limit=50, before=paged["next"])
    check("...filtered by state, and in pages",
          {x["status"] for x in only["subscriptions"]} == {"ended"}
          and len(paged["subscriptions"]) == 5 and paged["more"] is True
          and len(rest["subscriptions"]) == len(listing["subscriptions"]) - 5
          and (await billing.listing(status="nonsense"))["subscriptions"], paged["next"])
    fake.fail(503, times=6, only="/v1/subscriptions/")
    r = await refused(billing.compare(kim["id"]))
    fake._script.clear()
    same = await billing.compare(kim["id"])
    check("\"compare with Stripe now\" says when Stripe could not be asked, and otherwise "
          "what the subscription is", r and r[0] == 503 and same["status"] == "active"
          and same["order"] == kim["number"], (r, same["status"]))

    # --- 14. over HTTP -------------------------------------------------------------------------------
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
        setup = await access.begin_setup("chief", PW)
        secret = setup["secret"]
        await access.enable("chief", access.code_at(secret, time.time()))
        chief = await auth.find_user("chief")

        async def new_code():
            async with db.session() as s:
                (await s.execute(select(User).where(User.username == "chief"))
                 ).scalar_one().totp_last_step = None
            return access.code_at(secret, time.time())

        c_jon = await sign_in(people["jon"], "console")
        c_kim = await sign_in(people["kim"], "console")
        cfg = await sign_in(chief, "config")
        s_, got = await call("GET", "/api/console/billing", "console", c_jon)
        check("a customer's console reads their own subscriptions, and only theirs",
              s_ == 200 and [x["order"] for x in got["subscriptions"]] == [jon["number"]]
              and got["subscriptions"][0]["unpaid"]["can_pay"] is True, (s_, got))
        s_, link = await call("POST", f"/api/console/billing/{jon['number']}/pay", "console",
                              c_jon)
        check("\"Pay now\" over HTTP answers with Stripe's address for the invoice",
              s_ == 200 and link["url"].startswith("https://invoice.stripe.com/i/"), (s_, link))
        check("...and nothing else of Stripe's: no id of a customer, a subscription or an "
              "invoice outside that address",
              not any(w in json.dumps({**link, "url": ""}) + json.dumps(got)
                      for w in ("sub_", "cus_", "in_", "acct_", "sk_")))
        s_, nope = await call("POST", f"/api/console/billing/{jon['number']}/pay", "console",
                              c_kim)
        check("...somebody else's is not found", s_ == 404 and nope["error"] == "not_found",
              (s_, nope))
        seen = [await call("GET", "/api/console/billing", door, c) for door, c in (
            ("console", None), ("config", cfg), ("panel", await sign_in(chief, "panel")),
            ("home", c_jon))]
        check("...and nobody reads it signed out, or at another address",
              all(s in (401, 403, 404) for s, _b in seen), seen)
        k0 = len(agent.calls)
        s_, no = await call("POST", f"/api/instances/{jon['sid']}/action/start_server",
                            "console", c_jon)
        check("starting a suspended server from the console is a 409 the page can act "
              "on: it says why, in words for a customer",
              s_ == 409 and no.get("error") == "suspended" and "payment" in no["detail"]
              and jon["sid"] not in agent.running, (s_, no))
        touched = [(m, p) for m, p, _b in agent.calls[k0:] if p != "/v1/stats"]
        check("...and nothing was prepared on its machine for a start that was never going "
              "to happen (its Java, its EULA): the refusal comes first, and the machine is "
              "only asked whether it is running", touched == [], touched)
        s_, no = await call("POST", f"/api/instances/{jon['sid']}/action/restart_server",
                            "console", c_jon)
        check("...restarting it too", s_ == 409 and no.get("error") == "suspended", (s_, no))
        s_, ok_ = await call("POST", f"/api/instances/{jon['sid']}/action/stop_server",
                             "console", c_jon)
        check("...stopping it is fine", s_ == 200, (s_, ok_))
        s_, no = await call("POST", f"/api/console/servers/{jon['sid']}/start-over",
                            "console", c_jon, {"confirm": "x", "loader": "paper",
                                               "minecraft": "1.21.4"})
        check("...and it cannot be started over (that deletes one server and builds "
              "another)", s_ == 409 and no.get("error") == "suspended"
              and await row(Server, jon["sid"]) is not None, (s_, no))
        s_, over_ = await call("GET", "/api/console/overview", "console", c_jon)
        mine_ = [x for x in over_.get("servers", []) if x["server_id"] == jon["sid"]]
        check("the console's own list of servers says which is suspended",
              s_ == 200 and mine_ and mine_[0]["suspended"] is True
              and over_["allowances"][0]["suspended"] is True, (s_, over_))

        # The owner's side.
        s_, listing = await call("GET", "/api/config/subscriptions", "config", cfg)
        check("the owner's list is at config", s_ == 200
              and len(listing["subscriptions"]) == len(by)
              and "suspended" in listing["states"] and listing["more_time_max"] == 60,
              (s_, listing.get("states")))
        s_, some = await call("GET", "/api/config/subscriptions?status=suspended", "config",
                              cfg)
        check("...filtered", s_ == 200 and some["subscriptions"]
              and {x["status"] for x in some["subscriptions"]} == {"suspended"}, s_)
        seen = [await call("GET", "/api/config/subscriptions", door, c) for door, c in (
            ("config", None), ("console", c_jon), ("panel", await sign_in(chief, "panel")))]
        check("...and nobody but the owner at config reads it",
              all(s in (401, 403, 404) for s, _b in seen), seen)
        path = f"/api/config/subscriptions/{jon['id']}/more-time"
        was = db.epoch((await sub_(jon)).delete_at)
        s1, _b = await call("POST", path, "config", cfg, {"days": 3})
        s2, _b = await call("POST", path, "config", cfg, {"days": 3, "code": "000000"})
        check("more time needs a fresh two-factor code: without one, or with a wrong one, "
              "no date moves", s1 in (400, 403) and s2 in (400, 403)
              and db.epoch((await sub_(jon)).delete_at) == was, (s1, s2))
        s_, done = await call("POST", path, "config", cfg, {"days": 3,
                                                           "code": await new_code()})
        check("with one, the dates move and the answer says what they are now",
              s_ == 200 and done["subscription"]["unpaid"]["delete_at"] == was + 3 * DAY,
              (s_, done))
        log_ = await audits("config.subscriptions")
        check("...and the owner's log says whose, by how much, and until when",
              any(jon["number"] in a and "jon@example.org" in a and "3 more days" in a
                  for a in log_), log_[-2:])
        s_, bad = await call("POST", path, "config", cfg, {"days": 99,
                                                          "code": await new_code()})
        check("...a refusal is a refusal the page can show",
              s_ == 400 and bad["error"] == "bad_days", (s_, bad))
        s_, _b = await call("POST", path, "console", c_jon, {"days": 30, "code": "1"})
        check("a customer cannot reach it at all", s_ in (401, 403, 404), s_)
        path = f"/api/config/subscriptions/{kim['id']}/compare"
        s_, locked = await call("POST", path, "config", cfg)
        check("\"compare with Stripe now\" needs the session unlocked",
              s_ == 403 and locked.get("error") == "locked", (s_, locked))
        s_, _b = await call("POST", "/api/config/unlock", "config", cfg,
                            {"code": await new_code()})
        s2, compared = await call("POST", path, "config", cfg)
        check("...unlocked, it reads the subscription from Stripe and answers with it",
              s_ == 200 and s2 == 200 and compared["subscription"]["status"] == "active"
              and compared["subscription"]["order"] == kim["number"], (s_, s2, compared))

        # A customer with suspended room and no server in it.
        await miss(lee)
        await engine.delete_server(lee["sid"])
        later(days=3, seconds=120)
        await billing.sweep()
        c_lee = await sign_in(people["lee"], "console")
        s_, no = await call("POST", f"/api/console/allowances/{lee['room']}/server",
                            "console", c_lee, {"name": "Again", "loader": "paper",
                                               "minecraft": "1.21.4"})
        check("a server cannot be made in suspended room from the console either",
              s_ == 409 and no.get("error") == "suspended"
              and (await row(Allowance, lee["room"])).server_id is None, (s_, no))

    # --- 15. guards that only a broken one shows ----------------------------------------------
    # Each check here was written after the guard it covers was removed on
    # purpose and the rest of this suite still passed.
    d = billing.dates(1000.0, 1000.0, {"grace": 3, "kept": 2, "warn": 5})
    d0 = billing.dates(1000.0, 1000.0, {"grace": 3, "kept": 0, "warn": 3})
    check("the last warning is never before the suspension, even when the owner's warning "
          "time is longer than a suspended server is kept",
          d["warn"] == d["suspend"] < d["delete"] and d0["warn"] == d0["delete"], (d, d0))
    hand = Subscription(status="suspended", mode="test", unpaid_since=db.from_epoch(1000),
                        unpaid_why="ended", latest_invoice_id="in_kept")
    check("one that Stripe has ended is never offered to be paid, whatever invoice is kept",
          billing._view(billing._Row(hand, None, None, None, None))["unpaid"]["can_pay"]
          is False)
    more = {n: await customer(f"{n}@example.org") for n in ("nia", "oli", "pam")}
    nia, oli, pam = [await buy(more[n]) for n in ("nia", "oli", "pam")]
    check("a notice is matched to a subscription of its own mode only",
          await billing._ours("test", nia["theirs"]) == nia["id"]
          and await billing._ours("live", nia["theirs"]) is None)
    theirs(nia)["status"] = "trialing"
    got = await billing.settle(nia["id"])
    check("Stripe's \"trialing\" is paid for: nothing changes and nobody is told",
          got == "active" and (await sub_(nia)).note == "", (got, (await sub_(nia)).note))
    theirs(nia)["status"] = "active"
    n0, k0 = len(fake.requests), len(agent.deleted)
    got = await billing._end(nia["id"], T["t"])
    check("taking one down starts by looking: one that is not being taken down is left "
          "alone, and Stripe is asked nothing",
          got == "active" and len(fake.requests) == n0 and len(agent.deleted) == k0
          and await row(Server, nia["sid"]) is not None, got)
    gone = await sub_(ann)
    r1 = await billing._paid(ann["id"], {"status": "active"}, T["t"])
    r2 = await billing._unpaid(ann["id"], {"status": "past_due"}, T["t"], why="failed",
                               over=False)
    now_ = await sub_(ann)
    check("an answer from Stripe that arrives after the subscription was ended (another "
          "process got there first) changes nothing: each step looks again under its lock",
          gone.status == "ended" and r1 == r2 == "ended" and now_.status == "ended"
          and now_.stripe_status == gone.stripe_status
          and now_.checked_at == gone.checked_at
          and (await row(Allowance, ann["room"])).revoked_at is not None,
          (gone.status, r1, r2, now_.status, now_.stripe_status))

    # "Pay now" against an invoice that is no longer the one to pay.
    await miss(oli)
    fake.pays("test", invoice(oli)["id"])          # its notices are late
    link = await billing.pay_link(more["oli"], oli["number"])
    check("\"Pay now\" on an invoice that was paid a moment ago (Stripe's news not here "
          "yet) sends nobody to pay again: it finds it paid, and everything is back",
          link["url"] is None and link["subscription"]["status"] == "active"
          and link["subscription"]["unpaid"] is None, link)
    await miss(pam)
    kept_url = invoice(pam)["hosted_invoice_url"]
    links = []
    for odd in ("http://invoice.stripe.com/i/x", "javascript:alert(1)"):
        invoice(pam)["hosted_invoice_url"] = odd
        links.append((await billing.pay_link(more["pam"], pam["number"]))["url"])
    invoice(pam)["hosted_invoice_url"] = kept_url
    good = (await billing.pay_link(more["pam"], pam["number"]))["url"]
    check("...and nobody is sent anywhere but to an https address",
          links == [None, None] and good == kept_url, (links, good))

    # The sweep does not ask Stripe about one it has just asked about.
    later(days=3, seconds=120)
    fake.fail(503, times=100, only=f"/v1/subscriptions/{pam['theirs']}")
    await billing.sweep()
    n0 = len(fake.requests)
    await billing.sweep()
    again_ = asked(pam["theirs"], since=n0)
    later(seconds=61)
    await billing.sweep()
    after_ = asked(pam["theirs"], since=n0)
    fake._script.clear()
    check("one whose date has come but Stripe did not answer is asked about again a "
          "minute later, not at every round in between",
          again_ == [] and after_ and (await sub_(pam)).status == "past_due",
          (len(again_), len(after_)))
    later(seconds=61)
    await billing.sweep()
    check("...and is suspended once Stripe answers", (await sub_(pam)).status == "suspended")
    k0 = len(agent.asked(pam["sid"], "start"))
    r = await refused(drive("n1", agent).power(pam["sid"], "start"))
    check("asked straight, its machine's driver takes the machine's \"suspended\" as the "
          "answer when the record says so too: it does not send the record and ask again",
          r and r[0] == 409 and len(agent.asked(pam["sid"], "start")) == k0 + 1, r)

    # Its time runs out, and every step of the door is made to fail once.
    later(days=11)
    await billing.sweep()
    later(days=3, seconds=120)
    first = invoice(pam)["id"]
    fake.fail(500, times=10, only="/void", method="POST")
    await billing.sweep()
    fake._script.clear()
    n0 = len(fake.requests)
    link = await billing.pay_link(more["pam"], pam["number"])

    async def standing():
        sub = await sub_(pam)
        return (sub.status == "ending" and theirs(pam)["status"] != "canceled"
                and await row(Server, pam["sid"]) is not None
                and (await row(Allowance, pam["room"])).revoked_at is None
                and pam["sid"] not in [x for x, _f in agent.deleted])
    check("the invoice could not be voided (Stripe failed): nothing else is done, the "
          "subscription is not ended at Stripe, the server stands",
          await standing() and fake.worlds["test"].of("invoices")[first]["status"] == "open",
          (await sub_(pam)).status)
    check("...and one being taken down offers nothing to pay, without asking Stripe",
          link["url"] is None and len(fake.requests) == n0, link)
    # Meanwhile, at Stripe: a newer invoice whose notice never came, and the
    # customer pays the older one from its mail.
    world = fake.worlds["test"]
    newer = fake._invoice(world, customer=theirs(pam)["customer"],
                          currency=theirs(pam)["currency"], total=invoice(pam)["total"],
                          paid=False, reason="subscription_cycle")
    fake._belongs(newer, theirs(pam))
    theirs(pam)["latest_invoice"] = newer["id"]
    fake.pays("test", first)
    later(seconds=61)
    await billing.sweep()
    check("at the door, the kept invoice turns out paid: the door is not gone through in "
          "that round, and the next one starts from the newer invoice still waiting",
          await standing() and (await sub_(pam)).latest_invoice_id == newer["id"]
          and newer["status"] == "open", ((await sub_(pam)).status, newer["status"]))
    fake.fail(400, times=10, only="/void", method="POST",
              message="This invoice cannot be voided right now.")
    later(seconds=61)
    await billing.sweep()
    fake._script.clear()
    check("Stripe refusing the void of an invoice that is still open is not \"so it is\": "
          "nothing goes on", await standing() and newer["status"] == "open")
    fake.fail(400, times=10, only=f"/v1/subscriptions/{pam['theirs']}", method="DELETE")
    later(seconds=61)
    await billing.sweep()
    fake._script.clear()
    check("Stripe refusing to end a subscription it still calls living is not \"so it "
          "is\" either: the server is not deleted", await standing()
          and newer["status"] == "void", theirs(pam)["status"])
    real_delete = engine.delete_server

    async def says_done(*_a, **_k):
        return None
    engine.delete_server = says_done
    later(seconds=61)
    try:
        await billing.sweep()
    finally:
        engine.delete_server = real_delete
    sub = await sub_(pam)
    check("a machine that says it deleted the server while its record is still there: "
          "the room is not given back and the subscription is not ended",
          sub.status == "ending" and await row(Server, pam["sid"]) is not None
          and (await row(Allowance, pam["room"])).revoked_at is None
          and await mails("server_deleted", "pam@example.org") == [], sub.status)
    later(seconds=61)
    await billing.sweep()
    sub = await sub_(pam)
    check("...and the next round finishes it, once",
          sub.status == "ended" and await row(Server, pam["sid"]) is None
          and theirs(pam)["status"] == "canceled"
          and (await row(Allowance, pam["room"])).revoked_at is not None
          and len(await mails("server_deleted", "pam@example.org")) == 1, sub.status)

    # --- 16. nothing leaked, nothing left over --------------------------------------------------------
    async with db.session() as s:
        everything = " ".join(a.detail for a in (await s.execute(
            select(AuditEntry))).scalars().all())
        letters = " ".join(m.body + m.subject for m in (await s.execute(
            select(OutboundMail))).scalars().all())
        stored = (await s.execute(select(WebhookEvent))).scalars().all()
        subs = (await s.execute(select(Subscription))).scalars().all()
        rooms = {a.id: a for a in (await s.execute(select(Allowance))).scalars().all()}
        servers = (await s.execute(select(Server))).scalars().all()
    check("no key, no Stripe id and no invoice address is in any log line or any mail",
          not any(w in everything + letters for w in (
              "sk_test_", "whsec_", "invoice.stripe.com", "sub_", "in_", "cus_")),
          [w for w in ("sk_test_", "whsec_", "invoice.stripe.com", "sub_", "in_", "cus_")
           if w in everything + letters])
    check("no mail names a machine", "n1" not in letters and "example.org:" not in letters)
    check("no notice was left failing", all(w.state in ("applied", "ignored") for w in stored),
          [(w.type, w.state, w.note) for w in stored if w.state not in ("applied", "ignored")])
    marks_ok = all(
        (rooms[x.allowance_id].suspended_at is not None) == (x.status in ("suspended", "ending"))
        for x in subs if x.status in billing.LIVING + ("ending",) and x.allowance_id in rooms)
    check("at the end, room is marked suspended exactly where its subscription is",
          marks_ok, [(x.id, x.status) for x in subs])
    check("...every ended subscription's room has gone back, and no server is left in one",
          all(rooms[x.allowance_id].revoked_at is not None for x in subs
              if x.status == "ended" and x.allowance_id in rooms)
          and all(not any(a.server_id == srv.uuid and a.revoked_at is not None
                          for a in rooms.values()) for srv in servers))
    check("...and a server is marked exactly when its room is",
          all((srv.suspended_at is not None) == any(
              a.server_id == srv.uuid and a.suspended_at is not None for a in rooms.values())
              for srv in servers))
    clock_ok = all((x.unpaid_since is None) == (x.status in ("active", "failed"))
                   for x in subs if x.status != "ended")
    check("...and a clock exists exactly for the ones that are late (an ended one keeps "
          "its dates, as history)", clock_ok,
          [(x.id, x.status, x.unpaid_since) for x in subs])

    await db.dispose()
    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
