#!/usr/bin/env python3
"""The billing pages: what a customer does with their own subscription
(app/billing.py, "cancelling", "the card on file", "invoices", "a kept
server comes back").

What must hold:

  * "Cancel" asks Stripe to end the subscription when its paid time is up,
    in the way the subscription's billing mode understands, and nothing
    else; "Resume" takes it back while there is time. Only the
    subscription's own customer can do either, only when it makes sense,
    and the customer is mailed once for each change, whoever made it;
  * when Stripe ends a subscription that was paid up, its memory goes back
    to the pool at once and its server is KEPT: stopped, unable to start,
    files untouched, until a date told to the customer;
  * a kept server gets its last warning and is then deleted, never sooner,
    and never while an order to bring it back is waiting to be paid;
  * ordering again before then brings that very server back into the new
    room, on its own machine, startable; nobody brings back anybody
    else's, and nothing comes back after its date;
  * invoices are copies of Stripe's, only ever under their own
    subscription; a customer sees and downloads only their own, and the
    address of a PDF is asked from Stripe at each press and kept nowhere;
  * "Change" opens Stripe's portal set up for one thing; the card chosen
    there pays for every server of theirs, if they came from here;
  * no Stripe id, address or key ends up in a log line or a mail.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_billing_pages.py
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
from app import (allowances, auth, billing, catalogue, db, engine, legal,  # noqa: E402
                 mail, orders, paynotices, pools, settings, stripeapi, stripelink,
                 surfaces, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, InvoiceCopy, Node, Order,  # noqa: E402
                           OutboundMail, Server, Subscription, WebhookEvent)
from app.engine import agent as agent_driver  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402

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
    agent_driver.STATS_TTL = 0

    # One clock for BlessForge and for Stripe, moved by hand.
    T = {"t": float(int(time.time()))}
    billing.clock = lambda: T["t"]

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

    def order_body(back=None):
        body = {"plan": "nut-1", "term": "month", "currency": "eur", "country": "NL",
                "expect": {"first_minor": 300}, "agree": dict(AGREE)}
        if back is not None:
            body["bring_back"] = back
        return body

    async def paid_order(number):
        async with db.session() as s:
            order = (await s.execute(select(Order).where(Order.number == number))
                     ).scalar_one()
            sub = (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalar_one_or_none()
        return order, sub

    async def buy(user, server=True):
        """An order, paid, and a server made in its room. Bought on the real
        clock (a payment page lives for half an hour of it)."""
        fake.clock = time.time
        placed = await orders.place(user, order_body())
        number = placed["order"]["number"]
        await tell(fake.pay("test", fake.page("test", number)["id"]))
        fake.clock = lambda: T["t"]
        order, sub = await paid_order(number)
        got = {"number": number, "id": sub.id, "theirs": sub.stripe_subscription_id,
               "room": sub.allowance_id, "user": user, "sid": None, "status": sub.status,
               "cust": sub.customer_id}
        if server:
            got["sid"] = await engine.create_server(
                name=f"{user['username']}'s world", port=1, memory_mb=GB, node="n1",
                kind="customer", allowance={"id": got["room"], "user_id": user["id"]})
            await engine.power(got["sid"], "start")
        return got

    async def place_at(user, back, stamp):
        """An order placed at `stamp` on the shared clock (to bring `back`)."""
        fake.clock = lambda: T["t"]
        return await orders.place(user, order_body(back), now=stamp)

    def theirs(it):
        return world.of("subscriptions")[it["theirs"]]

    def end_of(it):
        return theirs(it)["items"]["data"][0]["current_period_end"]

    def asked(part, method=None, since=0):
        return [r for r in fake.requests[since:] if part in r["path"]
                and (method is None or r["method"] == method)]

    async def sub_(it):
        return await row(Subscription, it["id"])

    async def free_sold():
        return (await pools.overview())[0]["pools"][pools.COMMERCIAL]["free_mb"]

    names = ("ann", "ben", "cat", "dan", "eve", "fay", "gus", "hal", "ivy", "jon", "kim",
             "lee", "mia", "ned")
    people = {n: await customer(f"{n}@example.org") for n in names}
    ann, ben, cat, dan, eve, fay, gus = [await buy(people[n]) for n in (
        "ann", "ben", "cat", "dan", "eve", "fay", "gus")]
    hal = await buy(people["hal"], server=False)
    ivy, jon, kim, lee, mia, ned = [await buy(people[n]) for n in (
        "ivy", "jon", "kim", "lee", "mia", "ned")]
    everyone = [ann, ben, cat, dan, eve, fay, gus, hal, ivy, jon, kim, lee, mia, ned]
    check("fourteen orders were paid, each with an active subscription",
          all(x["status"] == "active" for x in everyone), [x["status"] for x in everyone])
    T["t"] = float(int(time.time())) + 5
    await billing.sweep()                     # the first look at each

    # --- 1. what the Billing page shows ----------------------------------------------------
    mine = await billing.mine(people["ann"])
    one_ = mine[0] if mine else {}
    check("a paid-up subscription shows its price, what it is paid with, and what can be "
          "done: cancel, change the card",
          len(mine) == 1 and one_["price"] == {"minor": 300, "currency": "eur",
                                                "term": "month", "decimals": 2}
          and one_["pay_method"] == "Visa ending 4242" and one_["can_cancel"] is True
          and one_["can_resume"] is False and one_["can_change_card"] is True
          and one_["ends_at"] is None and one_["kept"] is None, mine)
    bills = await billing.invoices(people["ann"])
    check("...and its first invoice, copied from Stripe: paid, its amount, its number, "
          "under its order",
          len(bills) == 1 and bills[0]["status"] == "paid" and bills[0]["total_minor"] == 300
          and bills[0]["tax_minor"] == 0 and bills[0]["number"].startswith("FAKE-")
          and bills[0]["order"] == ann["number"] and bills[0]["test"] is True
          and bills[0]["reason"] == "subscription_create" and bills[0]["paid"], bills)
    check("...and nothing of Stripe's: no id of an invoice, a customer or a subscription, "
          "no address",
          not any(w in json.dumps(mine) + json.dumps(bills) for w in (
              "sub_", "cus_", "in_", "pm_", "acct_", "stripe.com")),
          json.dumps(mine) + json.dumps(bills))
    check("each customer sees only their own invoices",
          [b["order"] for b in await billing.invoices(people["gus"])] == [gus["number"]])

    # --- 2. cancel and resume --------------------------------------------------------------
    n0 = len(fake.requests)
    after = await billing.cancel(people["ann"], ann["number"])
    sent = asked(f"/v1/subscriptions/{ann['theirs']}", "POST", n0)
    check("Cancel asks Stripe to end the subscription at the end of the paid time: "
          "`cancel_at=min_period_end` (the pinned version's flexible billing), once, "
          "with a key of its own",
          len(sent) == 1 and sent[0]["params"] == {"cancel_at": "min_period_end"}
          and (sent[0]["once"] or "").startswith(f"bf:test:end:{ann['id']}:"), sent)
    check("...and the page says what Stripe now says: set to end at the end of the paid "
          "time, which can be taken back, and not cancelled twice",
          after["ends_at"] == end_of(ann) and after["can_cancel"] is False
          and after["can_resume"] is True and after["status"] == "active"
          and theirs(ann)["cancel_at"] == end_of(ann), after)
    got = await mails("cancelled", "ann@example.org")
    check("...its customer is mailed once, with the date it ends",
          len(got) == 1 and billing._day(end_of(ann)) in got[0][2], got)
    check("...and the log says who asked",
          any(ann["number"] in d and "asked by its customer" in d
              for d in await audits("billing.cancel")))
    await tell(events[-1:])                    # Stripe's own word on the change, later
    check("Stripe's notice of the same change mails nobody again",
          len(await mails("cancelled", "ann@example.org")) == 1)
    check("Cancel again is refused: it is already set to end",
          (await refused(billing.cancel(people["ann"], ann["number"])))[:2]
          == (409, "not_cancellable"))
    check("somebody else's subscription is not found, for cancelling or resuming",
          (await refused(billing.cancel(people["gus"], ann["number"])))[:2]
          == (404, "not_found")
          and (await refused(billing.resume(people["gus"], ann["number"])))[:2]
          == (404, "not_found")
          and theirs(gus)["cancel_at"] is None)
    for it in (dan, hal, kim, mia):
        await billing.cancel(it["user"], it["number"])
    check("four more cancelled, each told once",
          all([len(await mails("cancelled", f"{n}@example.org")) == 1
               for n in ("dan", "hal", "kim", "mia")]))

    await billing.cancel(people["ben"], ben["number"])
    n0 = len(fake.requests)
    after = await billing.resume(people["ben"], ben["number"])
    sent = asked(f"/v1/subscriptions/{ben['theirs']}", "POST", n0)
    check("Resume takes it back: `cancel_at` emptied at Stripe",
          len(sent) == 1 and sent[0]["params"] == {"cancel_at": ""}
          and (sent[0]["once"] or "").startswith(f"bf:test:keep:{ben['id']}:")
          and theirs(ben)["cancel_at"] is None, sent)
    check("...and the page goes back to how it was, the customer told once",
          after["ends_at"] is None and after["can_cancel"] is True
          and after["can_resume"] is False
          and len(await mails("resumed", "ben@example.org")) == 1, after)
    check("Resume again is refused: it is not set to end",
          (await refused(billing.resume(people["ben"], ben["number"])))[:2]
          == (409, "not_resumable"))

    theirs(cat)["billing_mode"] = {"type": "classic"}
    n0 = len(fake.requests)
    after = await billing.cancel(people["cat"], cat["number"])
    await billing.resume(people["cat"], cat["number"])
    sent = asked(f"/v1/subscriptions/{cat['theirs']}", "POST", n0)
    check("a subscription in Stripe's classic billing mode is asked in its own words: "
          "`cancel_at_period_end` true, then false",
          [r["params"] for r in sent] == [{"cancel_at_period_end": "true"},
                                           {"cancel_at_period_end": "false"}]
          and after["ends_at"] == end_of(cat) and theirs(cat)["cancel_at"] is None,
          [r["params"] for r in sent])

    # Set to end by somebody at Stripe, not here.
    theirs(eve)["cancel_at"] = end_of(eve)
    await tell(fake.event("test", "customer.subscription.updated", dict(theirs(eve))))
    view = (await billing.mine(people["eve"]))[0]
    check("set to end at Stripe's dashboard: the customer is told as if they had "
          "pressed Cancel, and can resume it here",
          view["ends_at"] == end_of(eve) and view["can_resume"] is True
          and len(await mails("cancelled", "eve@example.org")) == 1
          and not any(eve["number"] in d for d in await audits("billing.cancel")), view)
    # ...and then ended there at once; the notice has not come yet.
    fake.ends("test", eve["theirs"])
    no = await refused(billing.resume(people["eve"], eve["number"]))
    check("Resume when Stripe has meanwhile ended it: refused, and the subscription is "
          "settled as what it now is (over, its server kept)",
          no is not None and no[:2] == (409, "changed")
          and (await sub_(eve)).status == "cancelled", (no, (await sub_(eve)).status))

    # Stripe cannot be asked; Stripe did it and the answer was lost.
    fake.fail(500, times=20, only=f"/v1/subscriptions/{gus['theirs']}", method="POST")
    no = await refused(billing.cancel(people["gus"], gus["number"]))
    check("Stripe failing: \"try again in a little while\", and nothing changed",
          no is not None and no[:2] == (503, "payments_unavailable")
          and theirs(gus)["cancel_at"] is None
          and (await sub_(gus)).cancel_at_period_end is False, no)
    fake._script.clear()
    fake.drop(times=20, after=True, only=f"/v1/subscriptions/{lee['theirs']}",
              method="POST")
    no = await refused(billing.cancel(people["lee"], lee["number"]))
    view = (await billing.mine(people["lee"]))[0]
    check("Stripe doing it but the answer lost on the way: the page reads back what "
          "Stripe has, and the customer is told",
          no is not None and no[0] == 503 and view["ends_at"] == end_of(lee)
          and len(await mails("cancelled", "lee@example.org")) == 1, (no, view))
    fake._script.clear()
    await billing.resume(people["lee"], lee["number"])

    # A payment missed: not cancellable here, but the card can be changed.
    await tell(fake.renew("test", ivy["theirs"], ok=False))
    check("a late subscription cannot be cancelled or resumed here (its own clock "
          "runs), but its card can be changed",
          (await sub_(ivy)).status == "past_due"
          and (await refused(billing.cancel(people["ivy"], ivy["number"])))[:2]
          == (409, "not_cancellable")
          and (await refused(billing.resume(people["ivy"], ivy["number"])))[:2]
          == (409, "not_resumable")
          and (await billing.card_link(people["ivy"], ivy["number"]))["url"]
          .startswith("https://"))
    await tell(fake.pays("test", theirs(ivy)["latest_invoice"]))
    check("...and paid again, it is as before", (await sub_(ivy)).status == "active")

    pressed = 0
    for _ in range(12):
        pressed += (await refused(billing.cancel(people["ned"], ned["number"]))) is None
        pressed += (await refused(billing.resume(people["ned"], ned["number"]))) is None
    check("cancel and resume are counted together: twelve presses an hour, then slow "
          "down", pressed == 12
          and (await refused(billing.cancel(people["ned"], ned["number"])))[:2]
          == (429, "slow_down"), pressed)

    # --- 3. the card on file -----------------------------------------------------------------
    n0 = len(fake.requests)
    link = await billing.card_link(people["fay"], fay["number"])
    made = asked("/v1/billing_portal/configurations", "POST")     # ivy's press made it
    opened = asked("/v1/billing_portal/sessions", "POST", n0)
    conf = made[0]["params"] if made else {}
    check("Change opens Stripe's portal: an address of Stripe's",
          link["url"].startswith("https://billing.stripe.com/p/session/"), link)
    check("...set up the first time for one thing only: a new payment method",
          len(made) == 1 and conf["features"]["payment_method_update"]["enabled"] == "true"
          and all(conf["features"][k]["enabled"] == "false" for k in (
              "invoice_history", "customer_update", "subscription_cancel",
              "subscription_update")), conf)
    page = opened[0]["params"] if opened else {}
    back = surfaces.origin(surfaces.CONSOLE) + "/?billing=card"
    check("...for this customer only, straight to that one step, and back to Billing",
          len(opened) == 1 and page["customer"] == theirs(fay)["customer"]
          and page["configuration"] == list(world.of("portal_configurations"))[0]
          and page["flow_data"]["type"] == "payment_method_update"
          and page["flow_data"]["after_completion"]["redirect"]["return_url"] == back
          and page["return_url"] == back, page)
    n0 = len(fake.requests)
    await billing.card_link(people["fay"], fay["number"])
    check("...and that setup is made once, not at each press",
          not asked("/v1/billing_portal/configurations", "POST", n0)
          and len(asked("/v1/billing_portal/sessions", "POST", n0)) == 1)
    world.of("portal_configurations").clear()       # removed at Stripe
    n0 = len(fake.requests)
    again = await billing.card_link(people["fay"], fay["number"])
    check("...unless it has gone at Stripe: made again, once, and the press still works",
          again["url"].startswith("https://billing.stripe.com/")
          and len(asked("/v1/billing_portal/configurations", "POST", n0)) == 1)
    card, notice = fake.portal_card("test", theirs(fay)["customer"])
    n0 = len(fake.requests)
    await tell(notice)
    moved = asked(f"/v1/subscriptions/{fay['theirs']}", "POST", n0)
    check("the card chosen in the portal pays for their subscription from now on",
          theirs(fay)["default_payment_method"] == card["id"] and len(moved) == 1
          and moved[0]["once"] == f"bf:test:card:{fay['id']}:{card['id']}", moved)
    check("...and the page shows it, as read back from Stripe",
          (await billing.mine(people["fay"]))[0]["pay_method"] == "Mastercard ending 4444")
    n0 = len(fake.requests)
    await tell(fake.event("test", "customer.updated",
                          dict(world.of("customers")[theirs(fay)["customer"]])))
    check("another notice about the same customer moves nothing again",
          not asked("/v1/subscriptions/", "POST", n0))
    first = theirs(gus)["default_payment_method"]
    card2, notice = fake.portal_card("test", theirs(gus)["customer"], brand="amex",
                                     last4="0005")
    await tell(notice)
    check("a customer's default changed at Stripe, not from here: their subscription "
          "keeps the card it has, and the page says so",
          theirs(gus)["default_payment_method"] == first
          and (await billing.mine(people["gus"]))[0]["pay_method"] == "Visa ending 4242")
    await billing.card_link(people["lee"], lee["number"])    # the portal, opened today
    stranger = fake.event("test", "customer.updated",
                          {"id": "cus_" + "0" * 24, "object": "customer",
                           "invoice_settings": {"default_payment_method": None}})
    await tell(stranger)
    async with db.session() as s:
        state = (await s.execute(select(WebhookEvent.state).where(
            WebhookEvent.event_id == stranger["id"]))).scalar_one_or_none()
    check("a notice about a customer not made here is put aside", state == "ignored", state)
    check("somebody else's subscription has no card to change",
          (await refused(billing.card_link(people["gus"], fay["number"])))[:2]
          == (404, "not_found"))
    presses = sum([(await refused(billing.card_link(people["jon"], jon["number"]))) is None
                   for _ in range(10)])
    check("the card page is asked from Stripe at each press: ten an hour, then slow down",
          presses == 10
          and (await refused(billing.card_link(people["jon"], jon["number"])))[:2]
          == (429, "slow_down"), presses)

    # --- 4. over HTTP --------------------------------------------------------------------------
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
        c_mia = await sign_in(people["mia"], "console")
        c_gus = await sign_in(people["gus"], "console")
        c_eve = await sign_in(people["eve"], "console")
        base = f"/api/console/billing/{mia['number']}"
        s1, got1 = await call("POST", f"{base}/resume", "console", c_mia)
        s2, got2 = await call("POST", f"{base}/cancel", "console", c_mia)
        check("over HTTP: Resume and Cancel answer with the subscription as it now is",
              s1 == 200 and got1["subscription"]["ends_at"] is None
              and s2 == 200 and got2["subscription"]["ends_at"] == end_of(mia),
              (s1, got1, s2, got2))
        s_, nope = await call("POST", f"{base}/resume", "console", c_gus)
        check("...somebody else's is not found", s_ == 404 and nope["error"] == "not_found",
              (s_, nope))
        s_, no = await call("POST", f"{base}/cancel", "console", c_mia)
        check("...a refusal says why, and what the subscription is",
              s_ == 409 and no["error"] == "not_cancellable"
              and no["subscription"]["order"] == mia["number"], (s_, no))
        s_, link = await call("POST", f"{base}/card", "console", c_mia)
        check("...Change answers with Stripe's address and nothing else of Stripe's",
              s_ == 200 and set(link) == {"url"}
              and link["url"].startswith("https://billing.stripe.com/"), (s_, link))
        s_, bills = await call("GET", "/api/console/billing/invoices", "console", c_mia)
        check("...the invoices are the caller's own",
              s_ == 200 and [b["order"] for b in bills["invoices"]] == [mia["number"]],
              (s_, bills))
        mine_id = bills["invoices"][0]["id"]
        s_, pdf = await call("POST", f"/api/console/billing/invoices/{mine_id}/pdf",
                             "console", c_mia)
        check("...a PDF is Stripe's address for that invoice, asked now",
              s_ == 200 and pdf["url"].startswith("https://pay.stripe.com/invoice/"),
              (s_, pdf))
        s_, nope = await call("POST", f"/api/console/billing/invoices/{mine_id}/pdf",
                              "console", c_gus)
        s2, nope2 = await call("POST", "/api/console/billing/invoices/x1/pdf", "console",
                               c_mia)
        check("...somebody else's invoice is not found, and nonsense is refused",
              s_ == 404 and nope["error"] == "not_found" and s2 == 422, (s_, nope, s2))
        seen = [await call(m, p, door, c) for m, p, door, c in (
            ("POST", f"{base}/cancel", "console", None),
            ("GET", "/api/console/billing/invoices", "console", None),
            ("POST", f"/api/console/billing/invoices/{mine_id}/pdf", "console", None),
            ("POST", f"{base}/card", "home", c_mia),
            ("GET", "/api/console/billing/invoices", "panel",
             await sign_in(owner, "panel")))]
        check("...and nobody does any of it signed out, or at another address",
              all(s in (401, 403, 404) for s, _b in seen), seen)
        s_, no = await call("POST", f"/api/instances/{eve['sid']}/action/start_server",
                            "console", c_eve)
        check("a kept server's start is refused, and says its subscription ended (not "
              "that a payment was missed)",
              s_ == 409 and no.get("detail") == allowances.KEPT, (s_, no))

    # --- 5. the paid time ends ----------------------------------------------------------------
    P = end_of(ann)
    T["t"] = P - 300
    await billing.settle(kim["id"])                 # looked at a moment ago
    await engine.power(dan["sid"], "stop")          # dan's is not running when it ends
    T["t"] = P + 60
    L = T["t"]
    free_before = await free_sold()
    sizes = {}
    for it in (ann, dan, kim, mia):
        sizes[it["sid"]] = pools.size_of((await row(Server, it["sid"])).limits)
    hal_room = (await row(Allowance, hal["room"])).memory_mb
    for it in (ann, dan, hal, mia):
        await tell(fake.period_ends("test", it["theirs"]))
    fake.period_ends("test", kim["theirs"])          # its notice never comes
    await tell(fake.period_ends("test", ben["theirs"]))
    at_once = {"running": ann["sid"] in agent.running,
               "told": agent.specs.get(ann["sid"], {}).get("suspended"),
               "told_stopped": agent.specs.get(dan["sid"], {}).get("suspended")}
    # Ended at Stripe while a payment was owed, none of it heard of here:
    # cat's renewal failed and somebody then cancelled it in Stripe's
    # dashboard; ivy's payment was disputed, and Stripe ended it for that.
    fake.renew("test", cat["theirs"], ok=False)
    fake.ends("test", cat["theirs"])
    theirs(ivy).update(status="canceled", cancellation_details={
        "reason": "payment_disputed", "comment": None, "feedback": None})
    await tell(fake.event("test", "customer.subscription.deleted", dict(theirs(ivy))))
    view = (await billing.mine(people["kim"]))[0]
    check("its date passed and Stripe has not said it ended yet: too late to resume",
          view["can_resume"] is False
          and (await refused(billing.resume(people["kim"], kim["number"])))[:2]
          == (409, "not_resumable"), view)
    swept = await billing.sweep()
    check("the sweep finds the one whose notice never came, at the date it was set to "
          "end", (await sub_(kim)).status == "cancelled" and swept["failed"] == 0, swept)
    a_sub, a_room, a_srv = await sub_(ann), await row(Allowance, ann["room"]), \
        await row(Server, ann["sid"])
    check("a cancelled subscription whose time is up: over, and its room back to the "
          "pool",
          a_sub.status == "cancelled" and a_sub.ended_at is not None
          and a_room.revoked_at is not None and a_room.server_id is None,
          (a_sub.status, a_room.revoked_at))
    check("...its server KEPT, stopped, with its files, until a date worked out from "
          "the owner's timings",
          a_srv is not None and a_srv.shelved_at is not None
          and a_srv.suspended_at is not None and a_srv.subscription_id == ann["id"]
          and abs(db.epoch(a_srv.kept_until) - (L + 14 * DAY)) < 2
          and not at_once["running"]
          and not any(sid == ann["sid"] for sid, _f in agent.deleted),
          (a_srv.kept_until if a_srv else None, at_once))
    check("...its machine is told it may not start it, there and then (one that was "
          "not running too, so that nothing starts it at boot)",
          at_once["told"] is True and at_once["told_stopped"] is True, at_once)
    c_sub, i_sub = await sub_(cat), await sub_(ivy)
    check("one Stripe ended while a payment was owed (cancelled with an invoice open, "
          "or ended for a dispute) is not a cancellation: its clock runs, its room and "
          "its server are kept as for a missed payment",
          c_sub.status in ("past_due", "suspended") and c_sub.unpaid_why == "ended"
          and i_sub.status in ("past_due", "suspended") and i_sub.unpaid_why == "ended"
          and (await row(Allowance, cat["room"])).revoked_at is None
          and (await row(Allowance, ivy["room"])).revoked_at is None
          and (await row(Server, cat["sid"])).shelved_at is None
          and (await row(Server, ivy["sid"])).shelved_at is None,
          (c_sub.status, c_sub.unpaid_why, i_sub.status, i_sub.unpaid_why))
    no = await refused(engine.power(ann["sid"], "start"))
    check("...and nothing starts it: refused, and why",
          no is not None and no[0] == 409 and no[2] == allowances.KEPT, no)
    freed = await free_sold() - free_before
    check("its memory is back in the pool at once: every kept server's, and the empty "
          "room's", freed == sum(sizes.values()) + hal_room,
          (freed, sizes, hal_room))
    got = await mails("sub_lapsed", "ann@example.org")
    check("its customer is told, once, until when the server is kept",
          len(got) == 1 and billing._day(L + 14 * DAY) in got[0][2], got)
    check("...and not that a payment was missed, nor that anything was deleted",
          not any([await mails(k, "ann@example.org") for k in (
              "suspended", "server_deleted", "sub_ended", "files_deleted", "payment_failed")]))
    check("the log says it ended on the date it was set to end on, and the room went "
          "back", any(ann["number"] in d and "kept" in d
                      for d in await audits("billing.cancelled", ok=True)))
    check("one with no server in it: over, room back, told so",
          (await sub_(hal)).status == "cancelled"
          and (await row(Allowance, hal["room"])).revoked_at is not None
          and len(await mails("sub_over", "hal@example.org")) == 1
          and await billing.mine(people["hal"]) == [])
    view = await billing.mine(people["ann"])
    check("the Billing page shows the kept server and its date, and nothing to press "
          "but ordering again",
          len(view) == 1 and view[0]["status"] == "cancelled"
          and view[0]["kept"] == {"server_id": ann["sid"], "name": a_srv.name,
                                  "until": db.epoch(a_srv.kept_until)}
          and not view[0]["can_cancel"] and not view[0]["can_resume"]
          and not view[0]["can_change_card"] and view[0]["pay_method"] is None, view)
    check("...and its card cannot be changed, nor it cancelled or resumed",
          (await refused(billing.card_link(people["ann"], ann["number"])))[:2]
          == (409, "not_living")
          and (await refused(billing.resume(people["ann"], ann["number"])))[:2]
          == (409, "not_resumable"))
    await billing.settle(ann["id"])
    await tell(fake.event("test", "customer.subscription.deleted", dict(theirs(ann))))
    check("looking at it again changes nothing and mails nobody",
          len(await mails("sub_lapsed", "ann@example.org")) == 1
          and not await mails("files_warning", "ann@example.org")
          and (await sub_(ann)).status == "cancelled")
    b_bills = await billing.invoices(people["ben"])
    check("a subscription that renews: its new invoice is copied, newest first",
          [b["reason"] for b in b_bills] == ["subscription_cycle", "subscription_create"]
          and all(b["status"] == "paid" for b in b_bills), b_bills)

    # eve's kept date passed while nothing was running: warned late, then deleted.
    e_srv = await row(Server, eve["sid"])
    got = await mails("files_warning", "eve@example.org")
    check("a kept server whose warning was never sent: sent now, and its date moved a "
          "day on, not deleted at once",
          e_srv is not None and len(got) == 1
          and abs(db.epoch(e_srv.kept_until) - (L + DAY)) < 2
          and billing._day(L + DAY) in got[0][2], got)
    T["t"] = L + DAY + 60
    await billing.sweep()
    check("...and a day later it is deleted, files and all, its customer told",
          await row(Server, eve["sid"]) is None
          and (eve["sid"], "true") in agent.deleted
          and len(await mails("files_deleted", "eve@example.org")) == 1
          and not await mails("server_deleted", "eve@example.org")
          and (await sub_(eve)).status == "ended", agent.deleted)

    card3, notice = fake.portal_card("test", theirs(lee)["customer"])
    await tell(notice)
    check("a card chosen in the portal a month after it was opened from here moves "
          "nothing", theirs(lee)["default_payment_method"] != card3["id"])

    # --- 6. ordering again brings a kept server back ---------------------------------------
    T["t"] = L + 2 * DAY
    # A second machine, with less room left than the first: a new order's
    # room would be kept there.
    async with db.session() as s:
        s.add(Node(id="n2", name="n2", fqdn="n2.example.org", token_id="tid-n2",
                   token_encrypted="x", scheme="http", state="online"))
    engine.configure("agent", drivers={"n1": drive("n1", agent),
                                       "n2": drive("n2", FakeAgent())})
    await pools.set_split("n2", total_mb=16 * GB, system_mb=4 * GB, headroom_mb=4 * GB,
                          house_mb=4 * GB)
    async with db.session() as s:
        pick = await orders._choose(s, ["n1", "n2"], GB)
    check("(a second machine, where a new order's room would now be kept)",
          pick is not None and pick.id == "n2")
    check("somebody else's kept server cannot be ordered back, nor a server that is not "
          "kept, nor one that is not there",
          (await refused(place_at(people["gus"], kim["sid"], T["t"])))[:2]
          == (409, "bring_back")
          and (await refused(place_at(people["ben"], ben["sid"], T["t"])))[:2]
          == (409, "bring_back")
          and (await refused(place_at(people["ann"], "nope", T["t"])))[:2]
          == (409, "bring_back")
          and (await refused(place_at(people["ann"], 7, T["t"])))[:2]
          == (409, "bring_back"))
    kim_kept = db.epoch((await row(Server, kim["sid"])).kept_until)
    check("...nor anything after its date",
          await billing.kept_for(people["kim"]["id"], kim["sid"], now=kim_kept + 1) is None
          and (await refused(place_at(people["kim"], kim["sid"], kim_kept + 1)))[:2]
          == (409, "bring_back"))
    free_before = await free_sold()
    placed = await place_at(people["ann"], ann["sid"], T["t"])
    number = placed["order"]["number"]
    check("ann orders again to bring hers back: the order says which server",
          placed["order"]["bring_back"] == ann["sid"], placed["order"])
    await tell(fake.pay("test", fake.page("test", number)["id"]))
    order, new = await paid_order(number)
    srv, room = await row(Server, ann["sid"]), await row(Allowance, order.allowance_id)
    check("paid: the same server is in the new room, no longer kept, and belongs to the "
          "new subscription",
          new is not None and new.status == "active" and room.server_id == ann["sid"]
          and srv.shelved_at is None and srv.kept_until is None
          and srv.suspended_at is None and srv.subscription_id == new.id
          and room.node_id == srv.node_id and order.note == "",
          (new.status if new else None, room.server_id, srv.shelved_at, order.note))
    check("...sized by the plan just paid for", int(srv.limits["memory_mb"]) == room.memory_mb,
          srv.limits)
    check("...its memory counted in the pool again",
          free_before - await free_sold() == pools.size_of(srv.limits),
          (free_before, await free_sold()))
    await engine.power(ann["sid"], "start")
    check("...and it starts: the machine was told",
          ann["sid"] in agent.running
          and agent.specs[ann["sid"]].get("suspended") is False)
    view = await billing.mine(people["ann"])
    check("the Billing page has the new subscription with the server, and not the old "
          "one", [(v["order"], v["server_id"]) for v in view] == [(number, ann["sid"])],
          view)
    check("...and the log says the server is back",
          any(number in d and "back" in d for d in await audits("orders.paid")))
    check("...and nothing brings it back twice",
          (await refused(place_at(people["ann"], ann["sid"], T["t"])))[:2]
          == (409, "bring_back"))
    async with db.session() as s:
        stray = Allowance(user_id=people["kim"]["id"], node_id="n2", memory_mb=GB)
        check("a kept server never moves to a room on another machine",
              await billing.bring_back(s, stray, kim["sid"], user_id=people["kim"]["id"],
                                       sub_id=None) is None
              and (await s.get(Server, kim["sid"])).shelved_at is not None)
        full = Allowance(user_id=people["kim"]["id"], node_id="n1", memory_mb=GB,
                         server_id=ann["sid"])
        check("...nor into a room that already has a server",
              await billing.bring_back(s, full, kim["sid"], user_id=people["kim"]["id"],
                                       sub_id=None) is None)
        await s.rollback()
    async with db.session() as s:
        old = await s.get(Subscription, kim["id"])
        old.status = "ending"               # as the sweep leaves it, taking it down
        await s.flush()
        room_ = Allowance(user_id=people["kim"]["id"], node_id="n1", memory_mb=GB)
        check("...nor once it is being taken down",
              await billing.bring_back(s, room_, kim["sid"], user_id=people["kim"]["id"],
                                       sub_id=None) is None)
        await s.rollback()

    # --- 7. the last warning, and the end ----------------------------------------------
    T["t"] = L + 10 * DAY
    await billing.sweep()
    check("nothing is warned before its warning date",
          not any([await mails("files_warning", f"{n}@example.org")
                   for n in ("dan", "kim", "mia")]))
    T["t"] = L + 11 * DAY + 60
    await billing.sweep()
    await billing.sweep()
    got = {n: await mails("files_warning", f"{n}@example.org") for n in ("dan", "kim", "mia")}
    check("the last warning goes out on its date, once each, with the date of deletion",
          all(len(g) == 1 and billing._day(L + 14 * DAY) in g[0][2] for g in got.values()),
          got)
    check("...and the log has it", sum(1 for d in await audits("billing.warn")
                                       if "kept server" in d) >= 3)

    # kim and mia order theirs back ten minutes before the date; only kim pays.
    T["t"] = L + 14 * DAY - 600
    kim_order = (await place_at(people["kim"], kim["sid"], T["t"]))["order"]["number"]
    mia_order = (await place_at(people["mia"], mia["sid"], T["t"]))["order"]["number"]
    mia_hold = db.epoch((await paid_order(mia_order))[0].hold_until)
    T["t"] = L + 14 * DAY + 60
    await billing.sweep()
    check("at its date a kept server is deleted, files and all, its customer told",
          await row(Server, dan["sid"]) is None and (dan["sid"], "true") in agent.deleted
          and (await sub_(dan)).status == "ended"
          and len(await mails("files_deleted", "dan@example.org")) == 1
          and not await mails("server_deleted", "dan@example.org"))
    check("...but not one whose order to bring it back is waiting to be paid",
          await row(Server, kim["sid"]) is not None
          and await row(Server, mia["sid"]) is not None
          and (await sub_(kim)).status == "cancelled"
          and (await sub_(mia)).status == "cancelled")
    await tell(fake.pay("test", fake.page("test", kim_order)["id"]))
    order, new = await paid_order(kim_order)
    srv = await row(Server, kim["sid"])
    check("...and that order, paid after the date, still brings it back",
          srv is not None and srv.shelved_at is None and new is not None
          and srv.subscription_id == new.id
          and (await row(Allowance, order.allowance_id)).server_id == kim["sid"],
          (srv.shelved_at if srv else None, order.note))
    # Its machine does not answer when its time is over: it cannot be deleted yet.
    agent.down = True
    T["t"] = mia_hold + 60
    await billing.sweep()
    check("a kept server whose machine does not answer at its date is still there, being "
          "taken down",
          await row(Server, mia["sid"]) is not None and (await sub_(mia)).status == "ending")
    T["t"] += billing.STUCK_AFTER + 120
    await billing.sweep()
    await billing.sweep()
    stuck = [d for d in await audits("billing.alert") if "still not been taken down" in d]
    check("...and an hour on the owner is told, once, though a cancelled subscription has "
          "no deletion date of its own",
          len(stuck) == 1 and mia_order not in stuck[0]
          and (await sub_(mia)).note == billing._STUCK, stuck)
    agent.down = False
    T["t"] += billing.CHECK_EVERY + 5
    await billing.sweep()
    check("an order that is never paid holds nothing up once its time is over: deleted",
          await row(Server, mia["sid"]) is None and (await sub_(mia)).status == "ended"
          and len(await mails("files_deleted", "mia@example.org")) == 1)
    check("a deleted server cannot be ordered back",
          (await refused(place_at(people["dan"], dan["sid"], T["t"])))[:2]
          == (409, "bring_back"))
    check("the server brought back is left alone by every sweep since",
          await row(Server, ann["sid"]) is not None and ann["sid"] in agent.running)

    # --- 8. invoices ----------------------------------------------------------------------------
    bills = await billing.invoices(people["ben"])
    newest = bills[0]["id"]
    got = await billing.invoice_pdf(people["ben"], newest)
    async with db.session() as s:
        copy = await s.get(InvoiceCopy, newest)
    check("a PDF is Stripe's address for that very invoice",
          got["url"] == f"https://pay.stripe.com/invoice/{copy.stripe_invoice_id}/pdf", got)
    check("...somebody else's, or an id that is not a number, is not found",
          (await refused(billing.invoice_pdf(people["gus"], newest)))[:2]
          == (404, "not_found")
          and (await refused(billing.invoice_pdf(people["ben"], str(newest))))[:2]
          == (404, "not_found")
          and (await refused(billing.invoice_pdf(people["ben"], True)))[:2]
          == (404, "not_found"))
    theirs_inv = world.of("invoices")[copy.stripe_invoice_id]
    theirs_inv["customer"] = theirs(gus)["customer"]
    no = await refused(billing.invoice_pdf(people["ben"], newest))
    theirs_inv["customer"] = theirs(ben)["customer"]
    check("...an invoice Stripe says is somebody else's is not given, and the owner is "
          "told", no is not None and no[:2] == (409, "not_theirs")
          and any(f"#{newest}" in d for d in await audits("billing.alert", ok=False)), no)
    theirs_inv["invoice_pdf"] = None
    no = await refused(billing.invoice_pdf(people["ben"], newest))
    theirs_inv["invoice_pdf"] = f"https://pay.stripe.com/invoice/{theirs_inv['id']}/pdf"
    check("...and one Stripe has no PDF of yet says so",
          no is not None and no[:2] == (409, "no_pdf"), no)
    ned_bill = (await billing.invoices(people["ned"]))[0]["id"]
    presses = sum([(await refused(billing.invoice_pdf(people["ned"], ned_bill))) is None
                   for _ in range(60)])
    check("sixty PDFs an hour, then slow down", presses == 60
          and (await refused(billing.invoice_pdf(people["ned"], ned_bill)))[:2]
          == (429, "slow_down"), presses)

    taxed = fake._invoice(world, customer=theirs(ben)["customer"], currency="eur",
                          total=363, paid=False, reason="manual", tax=63)
    fake._belongs(taxed, theirs(ben))
    await tell(fake.event("test", "invoice.finalized", dict(taxed)))
    shown = next((b for b in await billing.invoices(people["ben"])
                  if b["number"] == taxed["number"]), None)
    check("an invoice Stripe finalises is copied at once, with its tax",
          shown is not None and shown["status"] == "open"
          and (shown["before_tax_minor"], shown["tax_minor"], shown["total_minor"])
          == (300, 63, 363) and shown["paid_minor"] == 0, shown)
    stray = fake._invoice(world, customer=theirs(gus)["customer"], currency="eur",
                          total=999, paid=False, reason="manual")
    fake._belongs(stray, theirs(gus))
    lie = dict(stray)
    lie["parent"] = {"type": "subscription_details", "quote_details": None,
                     "subscription_details": {"subscription": ben["theirs"],
                                              "metadata": {}}}
    await tell(fake.event("test", "invoice.finalized", lie))
    async with db.session() as s:
        kept = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.stripe_invoice_id == stray["id"]))).scalars().all()
    check("a notice that puts an invoice under the wrong subscription copies nothing: "
          "what Stripe says when asked decides", kept == [], kept)
    was = theirs(ben)["latest_invoice"]
    theirs(ben)["latest_invoice"] = stray["id"]          # Stripe answering nonsense
    await billing.settle(ben["id"])
    theirs(ben)["latest_invoice"] = was
    async with db.session() as s:
        kept = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.stripe_invoice_id == stray["id"]))).scalars().all()
    check("...nor does a look at a subscription whose latest invoice is not its own",
          kept == [], kept)
    draft = dict(fake._invoice(world, customer=theirs(ben)["customer"], currency="eur",
                               total=5, paid=False, reason="manual"))
    draft["status"] = "draft"
    fake._belongs(draft, theirs(ben))
    before = len(await billing.invoices(people["ben"]))
    await billing._copy("test", draft, ben["id"], ben["cust"])
    check("a draft is Stripe's work in progress: kept, not shown",
          len(await billing.invoices(people["ben"])) == before)

    # --- 9. the owner's list -------------------------------------------------------------------
    listed = {x["order"]: x for x in (await billing.listing(limit=100))["subscriptions"]}
    check("the owner sees what each is paid with, and where a cancelled one stands",
          listed[fay["number"]]["pay_method"] == "Mastercard ending 4444"
          and listed[ann["number"]]["status"] == "cancelled"
          and listed[ann["number"]]["kept"] is None
          and listed[dan["number"]]["status"] == "ended"
          and listed[cat["number"]]["ends_at"] is None, listed.get(ann["number"]))

    # --- 10. nothing leaked, nothing left over ----------------------------------------------
    async with db.session() as s:
        everything = " ".join(a.detail for a in (await s.execute(
            select(AuditEntry))).scalars().all())
        letters = " ".join(m.body + m.subject for m in (await s.execute(
            select(OutboundMail))).scalars().all())
        stored = (await s.execute(select(WebhookEvent))).scalars().all()
        servers = (await s.execute(select(Server))).scalars().all()
        subs = (await s.execute(select(Subscription))).scalars().all()
    words = ("sk_test_", "whsec_", "stripe.com", "sub_", "in_", "cus_", "pm_", "bpc_",
             "bps_")
    check("no key, no Stripe id and no Stripe address is in any log line or any mail",
          not any(w in everything + letters for w in words),
          [w for w in words if w in everything + letters])
    check("no notice was left failing",
          all(w.state in ("applied", "ignored") for w in stored),
          [(w.type, w.state, w.note) for w in stored if w.state not in ("applied", "ignored")])
    check("a server is kept exactly when its subscription is cancelled, and a kept one is "
          "marked so it cannot start",
          all((srv.shelved_at is not None) == any(
              x.id == srv.subscription_id and x.status == "cancelled" for x in subs)
              for srv in servers if srv.subscription_id is not None)
          and all(srv.suspended_at is not None for srv in servers
                  if srv.shelved_at is not None))
    split = (await pools.overview())[0]["pools"][pools.COMMERCIAL]
    counted = sum(pools.size_of(srv.limits) for srv in servers
                  if srv.kind == "customer" and srv.shelved_at is None)
    check("...and no kept server holds memory in the pool",
          split["allotted_mb"] == counted, (split, counted))

    await db.dispose()
    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
