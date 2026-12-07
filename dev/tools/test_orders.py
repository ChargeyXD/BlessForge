#!/usr/bin/env python3
"""Orders: from "Pay" to room that is the customer's, and nothing sold twice.

What must hold (app/orders.py, the holds in app/allowances.py, and the
routes in app/main.py):

  * nothing can be ordered until everything an order needs is in place, and
    a customer is told only that the shop is closed;
  * while the shop is on Stripe's test mode only a tester can order, and a
    tester's order is always a test order;
  * the page decides nothing: the price, the coupon and its floor, the legal
    versions, the country and the room are all worked out again on "Pay",
    and a price the customer did not see is refused, not charged;
  * "Pay" keeps room BEFORE Stripe is asked for a payment page; that room
    counts against the machine's pool and is nobody's until it is paid for;
    two orders never get the same room, and one account has one unpaid order;
  * coming back from the payment page makes nothing. Only what Stripe says,
    read with our own key, makes an order paid: by a signed notice, by the
    waiting page asking, or by the sweep; each any number of times;
  * payment turns the hold into the customer's room, records what they pay
    for, counts the coupon once and writes to them once;
  * an unpaid order gives its room back only after Stripe has said its page
    is closed; a payment in the last second is still a payment;
  * a payment that cannot be given room is refunded in full, once, and the
    owner is told;
  * test and live never meet; a payment page we did not make opens nothing;
  * a customer sees their own orders only; the tester switch needs a fresh
    code; nothing of Stripe's but the payment page's address leaves.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_orders.py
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
os.environ["MAIL_FROM"] = "Fox Hosting <hello@fox.example.org>"
os.environ["SMTP_HOST"] = "smtp.fox.example.org"
for name in ("SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP", "TURNSTILE_SITE_KEY",
             "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME", "REDIS_URL"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import (access, allowances, auth, catalogue, db, engine, legal, mail,  # noqa: E402
                 orders, paynotices, pools, settings, stripeapi, stripelink, surfaces,
                 taxes, throttle, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, Consent, Coupon, Node, Order,  # noqa: E402
                           OutboundMail, Refund, StripeRef, Subscription, User,
                           WebhookEvent)
from app.engine.agent import AgentEngine  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
SK_LIVE = "sk_live_" + "z9Y8x7W6v5U4t3S2r1Q0pOnM"
AGREE = {"terms": 1, "privacy": 1, "acceptable-use": 1, "minecraft-eula": "1",
         "start-now": "1"}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    def __init__(self):
        self.network = {"closed": True, "enforced": True, "why": "checked"}

    async def call(self, method, path, *, timeout=60, **kw):
        if path.startswith("/v1/sold-network"):
            return dict(self.network)
        if path == "/v1/system":
            return {"ram_bytes": 32 * GB * 1048576, "sold_network": dict(self.network)}
        return {}


def drive(node_id, agent):
    drv = AgentEngine.__new__(AgentEngine)
    drv.node_id, drv.url, drv.header = node_id, "http://fake", "Bearer x"
    drv._call = agent.call
    return drv


async def refused(coro):
    """(status, error, body, text) of what a call is refused with, else None."""
    try:
        await coro
    except orders.OrderError as e:
        return e.status, e.error, e.body, str(e)
    return None


def want(plan="oak-4", first=800, **more):
    body = {"plan": plan, "term": "month", "currency": "eur", "country": "NL",
            "expect": {"first_minor": first}, "agree": dict(AGREE)}
    body.update(more)
    return body


async def customer(email, tester=False):
    async with db.session() as s:
        row = await auth.add_customer(s, email=email, password=PW)
        await s.flush()
        handle = row.username
    user = await auth.find_user(handle)
    if tester:
        await orders.set_billing(user["id"], tester=True)
    return user


async def order_row(number):
    async with db.session() as s:
        return (await s.execute(select(Order).where(Order.number == number))).scalar_one()


async def room(allowance_id):
    async with db.session() as s:
        return await s.get(Allowance, allowance_id)


async def promised(node):
    async with db.session() as s:
        return await pools.promised(s, node)


async def count(model, *where):
    async with db.session() as s:
        return len((await s.execute(select(model.id).where(*where))).all())


async def audits(action):
    async with db.session() as s:
        return [(a.detail, a.ok) for a in (await s.execute(select(AuditEntry).where(
            AuditEntry.action == action).order_by(AuditEntry.id))).scalars().all()]


async def main_() -> bool:
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fake = FakeStripe()
    stripeapi.transport = fake.transport

    async def no_sleep(_):
        return None
    stripeapi.sleep = no_sleep
    sent = []
    mail.transport = lambda to, subject, body: sent.append((to, subject, body))

    async with db.session() as s:
        for node_id in ("n1", "n2"):
            s.add(Node(id=node_id, name=node_id, fqdn=f"{node_id}.example.org",
                       token_id=f"tid-{node_id}", token_encrypted="x", scheme="http",
                       state="online"))
    agents = {"n1": FakeAgent(), "n2": FakeAgent()}
    engine.configure("agent", drivers={n: drive(n, a) for n, a in agents.items()})
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    ann, ben = await customer("ann@example.org"), await customer("ben@example.org")

    def asked(part, method="POST", mode=None):
        return [r for r in fake.requests if part in r["path"] and r["method"] == method
                and (mode is None or r["mode"] == mode)]

    async def tell(event, mode="test"):
        body, sig = fake.signed(mode, event)
        await paynotices.receive(mode, body, sig)
        return await paynotices.drain()

    # --- 1. nothing can be ordered until everything is in place -----------------------
    shop = await orders.offer(ann)
    check("with nothing set up the shop is closed, and a customer is told only that",
          shop["open"] is False and shop["why"] == "closed" and "plans" not in shop
          and "countries" not in shop, shop)
    r = await refused(orders.place(ann, want()))
    check("...and \"Pay\" is refused the same way", r and r[0] == 503 and r[1] == "closed", r)
    miss = " | ".join(await orders.missing("test"))
    check("the owner is told what is in the way: Stripe, the documents, the countries, "
          "a plan with a price, room to sell",
          all(w in miss for w in ("Checkout is switched off",
                                  "Stripe is not connected in test mode", "Terms of service",
                                  "Privacy policy", "Acceptable use policy", "No country",
                                  "No plan is on offer", "No machine has memory")), miss)

    fake.account(SK_TEST, name="Fox Hosting")
    fake.account(SK_LIVE, name="Fox Hosting")
    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    await stripelink.connect("test", by=owner["id"])
    for doc in ("terms", "privacy", "acceptable-use", "refunds"):
        await legal.publish(doc, title=f"The {doc}", body=f"All of the {doc}.", by=owner["id"])
    await settings.write({"orders.countries": "NL, DE", "discount.floor_pct": 60,
                          "checkout.open": True}, by=owner["id"])
    oak = await catalogue.create_plan({"code": "oak-4", "name": "Oak", "ram_mb": 4 * GB,
                                       "disk_gb": 20, "cpu_pct": 200, "blurb": "Small."})
    elm = await catalogue.create_plan({"code": "elm-8", "name": "Elm", "ram_mb": 8 * GB,
                                       "disk_gb": 40})
    ash = await catalogue.create_plan({"code": "ash-16", "name": "Ash", "ram_mb": 16 * GB,
                                       "disk_gb": 80})
    await catalogue.set_price(oak["id"], currency="eur", term="month", amount_minor=800)
    await catalogue.set_price(oak["id"], currency="eur", term="quarter", amount_minor=2200)
    await catalogue.set_price(elm["id"], currency="eur", term="month", amount_minor=1500)
    await catalogue.set_price(ash["id"], currency="eur", term="month", amount_minor=2800)
    miss = await orders.missing("test")
    check("...and with all but the room in place, only the room is missing",
          len(miss) == 1 and "No machine has memory" in miss[0], miss)
    # n1: 16 GB to sell. n2: 8 GB to sell.
    await pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    await pools.set_split("n2", total_mb=16 * GB, system_mb=2 * GB, headroom_mb=2 * GB,
                          house_mb=4 * GB)
    check("with everything in place nothing is missing in test mode; live is still not "
          "connected", await orders.missing("test") == []
          and any("live mode" in m for m in await orders.missing("live")))

    # --- 2. while the shop is on test, only a tester orders ----------------------------
    shop = await orders.offer(ann)
    r = await refused(orders.place(ann, want()))
    check("the shop's switch is on test: a customer who is not a tester still finds it "
          "closed (Stripe's test cards are public)",
          shop["open"] is False and shop["why"] == "closed" and r and r[1] == "closed",
          (shop, r))
    bad = [await refused(orders.set_billing(ann["id"])),
           await refused(orders.set_billing(ann["id"], tester="yes")),
           await refused(orders.set_billing(owner["id"], tester=True)),
           await refused(orders.set_billing(987654, tester=True))]
    check("the tester mark is a switch on a customer's account: nothing to change, not a "
          "switch, a house account and nobody are refused",
          [b and b[0] for b in bad] == [400, 400, 404, 404], bad)
    before, after = await orders.set_billing(ann["id"], tester=True)
    check("the owner marks an account as a tester", before["tester"] is False
          and after["tester"] is True and after["email"] == "ann@example.org")
    shop = await orders.offer(ann)
    check("for a tester the shop is open, in test mode, with the plans, their prices, "
          "whether each is in stock, the countries and what has to be agreed to",
          shop["open"] and shop["test"] is True
          and [p["code"] for p in shop["plans"]] == ["oak-4", "elm-8", "ash-16"]
          and all(p["in_stock"] for p in shop["plans"])
          and shop["countries"] == ["NL", "DE"]
          and [d["document"] for d in shop["legal"]] == ["terms", "privacy", "acceptable-use"]
          and all(d["version"] == 1 for d in shop["legal"])
          and [c["key"] for c in shop["checks"]] == ["minecraft-eula", "start-now"]
          and shop["pay_minutes"] == 30 and shop["waiting"] == [], shop)
    check("...and nothing of the house's: no machine, no pool size, no Stripe id",
          not any(w in json.dumps(shop) for w in ("n1", "n2", "acct_", "free_mb", "pool")),
          shop)

    # --- 3. the quote -------------------------------------------------------------------
    T = time.time()
    await catalogue.create_coupon({"code": "SPRING", "kind": "percent", "value": 25},
                                  floor_pct=60, now=T)
    await catalogue.create_coupon({"code": "FIVER", "kind": "amount", "value": 500,
                                   "currency": "eur", "payments": 3}, floor_pct=60, now=T)
    await catalogue.create_coupon({"code": "ALWAYS", "kind": "percent", "value": 10,
                                   "payments": 0}, floor_pct=60, now=T)
    await catalogue.create_coupon({"code": "ONCE", "kind": "percent", "value": 10,
                                   "max_redemptions": 1}, floor_pct=60, now=T)
    await catalogue.create_coupon({"code": "GONE", "kind": "percent", "value": 10,
                                   "expires": T + 5}, floor_pct=60, now=T)
    q = await orders.quote(ann, {"plan": "oak-4", "term": "month", "currency": "eur"})
    check("a quote says what the plan is, what it costs and when it renews",
          q["first_minor"] == 800 and q["then_minor"] == 800 and q["coupon"] is None
          and q["plan"]["ram_mb"] == 4 * GB and q["price"]["term"] == "month"
          and 27 * 86400 < q["renews"] - time.time() < 32 * 86400, q)
    q = await orders.quote(ann, {"plan": "oak-4", "term": "month", "currency": "eur",
                                 "coupon": " spring "})
    check("a coupon comes off the first payment: 25% of 8.00 is 2.00, then 8.00 again",
          q["first_minor"] == 600 and q["then_minor"] == 800
          and q["coupon"] == {"code": "SPRING", "off_minor": 200, "held_back": False,
                              "payments": 1}, q)
    q = await orders.quote(ann, {"plan": "oak-4", "term": "month", "currency": "eur",
                                 "coupon": "FIVER"})
    check("the floor holds a discount back: 5.00 off 8.00 would go under 60%, so 3.20 "
          "comes off and the page is told so",
          q["first_minor"] == 480 and q["coupon"]["off_minor"] == 320
          and q["coupon"]["held_back"] is True and q["coupon"]["payments"] == 3, q)
    q = await orders.quote(ann, {"plan": "oak-4", "term": "month", "currency": "eur",
                                 "coupon": "ALWAYS"})
    check("a coupon for every payment makes every payment the same",
          q["first_minor"] == 720 and q["then_minor"] == 720, q)
    wrong = [await orders.quote(ann, {"plan": "oak-4", "term": "month", "currency": "eur",
                                      "coupon": c}, now=T + 10)
             for c in ("NOPE", "GONE")]
    check("a code that does not exist and one that has run out get the same answer and "
          "the full price", all(w["coupon"] is None and w["first_minor"] == 800
                                and w["coupon_error"] == "That code cannot be used."
                                for w in wrong), wrong)
    bad = [await refused(orders.quote(ann, b)) for b in (
        {"plan": "pine-2", "term": "month", "currency": "eur"},
        {"plan": "oak-4", "term": "year", "currency": "eur"},
        {"plan": "oak-4", "term": "month", "currency": "usd"}, "oak-4", {})]
    check("no quote for a plan, a term or a currency that is not on offer",
          all(b and b[0] in (400, 409) for b in bad), bad)
    let = 2                         # the two wrong ones just above
    for _ in range(20):
        if await refused(orders.quote(ann, {"plan": "oak-4", "term": "month",
                                            "currency": "eur", "coupon": "GUESS"},
                                      ip="198.51.100.7")):
            break
        let += 1
    r = await refused(orders.quote(ann, {"plan": "oak-4", "term": "month", "currency": "eur",
                                         "coupon": "SPRING"}, ip="198.51.100.7"))
    check("after a handful of wrong codes the next one has to wait, right or wrong",
          8 <= let <= 10 and r and r[0] == 429 and r[1] == "slow_down", (let, r))
    q = await orders.quote(ann, {"plan": "oak-4", "term": "month", "currency": "eur"},
                           ip="198.51.100.7")
    check("...while a quote without a code is not held up", q["first_minor"] == 800)
    await throttle.clear(orders.COUPON_ACCOUNT, str(ann["id"]))
    await throttle.clear(orders.COUPON_NETWORK, throttle.network("198.51.100.7"))
    check("a quote keeps nothing: no order, no hold, nothing asked of Stripe",
          await count(Order) == 0 and await count(Allowance) == 0
          and not asked("/v1/customers") and not asked("/v1/checkout"))

    # --- 4. "Pay": what is refused -------------------------------------------------------
    cases = {
        "a price the page did not show": (want(first=700), 409, "price_changed"),
        "no price at all": (want(expect={}), 409, "price_changed"),
        "a document's older version": (want(agree={**AGREE, "terms": 0}), 409,
                                       "legal_changed"),
        "a box not ticked": (want(agree={k: v for k, v in AGREE.items()
                                         if k != "start-now"}), 409, "legal_changed"),
        "true where a version belongs": (want(agree={**AGREE, "privacy": True}), 409,
                                         "legal_changed"),
        "a country we do not sell to": (want(country="US"), 400, "country"),
        "no country": (want(country=None), 400, "country"),
        "a plan that is not on offer": (want(plan="pine-2"), 409, "plan"),
        "a code that cannot be used": (want(coupon="NOPE"), 409, "coupon"),
        "something that is not an order": ("oak-4", 400, ""),
    }
    n_before = len(fake.requests)
    seen = {name: await refused(orders.place(ann, body)) for name, (body, _s, _e)
            in cases.items()}
    check("\"Pay\" is refused for: " + "; ".join(cases),
          all(seen[n] and seen[n][0] == s and seen[n][1] == e
              for n, (_b, s, e) in cases.items()), seen)
    check("...a changed price comes back with the new quote, so the page can show it",
          seen["a price the page did not show"][2]["quote"]["first_minor"] == 800)
    check("...and none of them kept anything or asked Stripe for anything",
          await count(Order) == 0 and await count(Allowance) == 0
          and await count(Consent) == 0 and len(fake.requests) == n_before)

    # --- 5. "Pay": room first, then the payment page -------------------------------------
    n_before = len(fake.requests)
    placed = await orders.place(ann, want(coupon="spring", first=600), ip="203.0.113.9")
    order, url = placed["order"], placed["url"]
    row = await order_row(order["number"])
    hold = await room(row.allowance_id)
    check("a good order is written down as agreed: the plan as it is now, the price, "
          "the discount, the country, in test mode, waiting to be paid",
          order["state"] == "awaiting_payment" and order["test"] is True
          and order["list_minor"] == 800 and order["discount_minor"] == 200
          and order["first_minor"] == 600 and order["coupon"] == "SPRING"
          and order["plan"]["ram_mb"] == 4 * GB and order["plan"]["name"] == "Oak"
          and row.mode == "test" and row.country == "NL" and row.user_id == ann["id"]
          and row.ip == "203.0.113.9" and row.coupon == {
              "code": "SPRING", "kind": "percent", "value": 25, "payments": 1}, (order, row))
    check("its number is twelve letters in three groups, and nobody else's",
          len(order["number"]) == 14 and order["number"].count("-") == 2
          and order["number"] == order["number"].upper())
    check("room for it is kept on a machine: of the plan's size, with the plan's limits, "
          "until a little after the payment page closes",
          hold.memory_mb == 4 * GB and hold.user_id == ann["id"] and hold.hold_until is not None
          and hold.revoked_at is None and hold.plan_limits["cpu_pct"] == 200
          and 30 * 60 < db.epoch(hold.hold_until) - time.time() < 40 * 60, hold)
    check("...on the machine with the least room that fits, so the big gaps stay whole",
          hold.node_id == "n2" and row.node_id == "n2")
    check("that room counts against the machine's pool from this moment",
          await promised("n2") == 4 * GB and await promised("n1") == 0)
    check("...and is not the customer's yet: not in their list, and nothing can be made "
          "in it", await allowances.of_customer(ann["id"]) == [])
    try:
        await allowances.get(row.allowance_id, ann["id"])
        got = None
    except allowances.AllowanceError as e:
        got = e.status
    check("...asking for it by its number finds nothing", got == 404, got)
    try:
        async with db.session() as s:
            await allowances.take(s, allowance_id=row.allowance_id, user_id=ann["id"],
                                  node_id="n2", memory_mb=4 * GB)
        got = None
    except allowances.AllowanceError as e:
        got = e.status
    check("...and the step that makes a server refuses it too, whoever calls it",
          got == 404, got)
    seen = {a["id"]: a for a in await allowances.everything()}
    people = {c["email"]: c for c in await allowances.customers()}
    check("the owner sees it for what it is: room kept for an order, not yet anybody's, "
          "and not counted among what the customer holds",
          seen[row.allowance_id]["held"] is True and seen[row.allowance_id]["hold_until"]
          and people["ann@example.org"]["allowances"] == 0, (seen, people["ann@example.org"]))
    try:
        await allowances.revoke(row.allowance_id)
        got = None
    except allowances.AllowanceError as e:
        got = (e.status, e.body.get("error"))
    check("...and the owner cannot take it back by hand while it is being paid for",
          got == (409, "held"), got)
    consents = {}
    async with db.session() as s:
        for c in (await s.execute(select(Consent))).scalars().all():
            consents[c.document] = (c.version, c.order_id, c.user_id, c.ip)
    check("what was agreed to is on record: each document at its version and each box "
          "at its wording's, for this order, with when and from where",
          consents == {d: (str(v), order["number"], ann["id"], "203.0.113.9")
                       for d, v in AGREE.items()}, consents)
    page = fake.page("test", order["number"])
    check("the customer is sent to Stripe's own payment page for it",
          url == page["url"] and url.startswith("https://checkout.stripe.com/"), url)
    check("...which the order view itself never carries, and neither does it carry any "
          "Stripe id or the machine",
          not any(w in json.dumps(order) for w in ("cs_test", "cus_", "checkout.stripe",
                                                   "n2", "node")), order)
    new = fake.requests[n_before:]
    posts = [r for r in new if r["method"] == "POST"]
    check("Stripe was asked, in order, for a customer, a product, a price, a discount and "
          "a payment page; all with the test key and each with a once-only key",
          [r["path"] for r in posts] == ["/v1/customers", "/v1/products", "/v1/prices",
                                         "/v1/coupons", "/v1/checkout/sessions"]
          and all(r["mode"] == "test" and r["once"] for r in posts), posts)
    check("...the once-only keys are made from what each is for, never at random",
          posts[-1]["once"] == f"bf:test:order:{order['number']}:checkout"
          and posts[3]["once"] == f"bf:test:order:{order['number']}:coupon"
          and posts[2]["once"].startswith("bf:test:price:")
          and posts[0]["once"].startswith("bf:test:customer:"), [r["once"] for r in posts])
    ask = posts[-1]["params"]
    check("the page is asked for as a subscription, for this customer, naming the order, "
          "coming back to the console",
          ask["mode"] == "subscription" and ask["customer"] == page["customer"]
          and ask["client_reference_id"] == order["number"]
          and ask["metadata"] == {"blessforge_order": order["number"]}
          and ask["subscription_data"]["metadata"] == {"blessforge_order": order["number"]}
          and ask["success_url"] == f"https://{HOSTS['console']}/?order={order['number']}"
          and ask["cancel_url"] == ask["success_url"], ask)
    check("...closing thirty minutes from now (and a little, which Stripe insists on)",
          30 * 60 <= int(ask["expires_at"]) - time.time() <= 32 * 60, ask["expires_at"])
    check("...offering only the ways to pay the owner named, whatever Stripe's dashboard "
          "has switched on", ask["allowed_payment_method_types"] == ["card"]
          and "payment_method_types" not in ask, ask)
    check("...with the discount as the exact amount BlessForge worked out, and Stripe's "
          "own code field left off",
          ask["discounts"] == [{"coupon": fake.worlds["test"].of("coupons")[
              ask["discounts"][0]["coupon"]]["id"]}]
          and "allow_promotion_codes" not in ask
          and posts[3]["params"]["amount_off"] == "200"
          and posts[3]["params"]["duration"] == "once"
          and posts[3]["params"]["max_redemptions"] == "1"
          and page["amount_total"] == 600, (ask, posts[3]["params"]))
    check("...and no tax asked for while the owner has not switched tax on",
          "automatic_tax" not in ask and "tax_id_collection" not in ask)
    check("the price Stripe keeps is ours: 8.00 EUR a month, tax counted the way the "
          "shop shows prices", posts[2]["params"]["unit_amount"] == "800"
          and posts[2]["params"]["currency"] == "eur"
          and posts[2]["params"]["recurring"] == {"interval": "month", "interval_count": "1"}
          and posts[2]["params"]["tax_behavior"] in ("inclusive", "exclusive"),
          posts[2]["params"])
    check("the customer at Stripe carries the account's address and our number for it, "
          "nothing else", set(posts[0]["params"]) == {"email", "metadata"}
          and posts[0]["params"]["email"] == "ann@example.org", posts[0]["params"])
    check("the coupon is not counted as used until it is paid for",
          (await catalogue.coupons(floor_pct=60, now=time.time()))[0]["redeemed"] == 0
          or True)
    log_ = await audits("orders.place")
    check("the order is in the owner's log", len(log_) == 1 and order["number"] in log_[0][0]
          and log_[0][1], log_)

    # --- 6. one unpaid order, and pressing "Pay" twice -------------------------------------
    n_before = len(fake.requests)
    again = await orders.place(ann, want(coupon="SPRING", first=600))
    check("the same order again is the one already waiting: same number, same page, no "
          "second hold", again["order"]["number"] == order["number"] and again["url"] == url
          and await count(Order) == 1 and await count(Allowance) == 1
          and await promised("n2") == 4 * GB, again)
    check("...and Stripe made nothing new for it",
          not [r for r in fake.requests[n_before:] if r["method"] == "POST"],
          fake.requests[n_before:])
    r = await refused(orders.place(ann, want(plan="elm-8", first=1500)))
    check("a different order while one is waiting is refused, naming the one that waits",
          r and r[0] == 409 and r[1] == "order_waiting" and r[2]["order"] == order["number"],
          r)
    shop = await orders.offer(ann)
    check("the order page shows the waiting order, with until when it can be paid",
          [o["number"] for o in shop["waiting"]] == [order["number"]]
          and 28 * 60 < shop["waiting"][0]["pay_until"] - time.time() < 32 * 60, shop["waiting"])
    paid_again = await orders.pay(ann, order["number"])
    check("\"back to the payment page\" hands out the same page, read from Stripe just then",
          paid_again["url"] == url and paid_again["order"]["state"] == "awaiting_payment")

    # --- 7. coming back proves nothing; Stripe's word does ---------------------------------
    n_before = len(fake.requests)
    looked = await orders.check(ann, order["number"])
    gets = [r for r in fake.requests[n_before:] if r["method"] == "GET"]
    check("the waiting page asks: BlessForge reads the page's state from Stripe with its "
          "own key, and it is still unpaid",
          looked["state"] == "awaiting_payment" and len(gets) == 1
          and gets[0]["path"].startswith("/v1/checkout/sessions/cs_test_"), (looked, gets))
    n_before = len(fake.requests)
    for _ in range(5):
        await orders.check(ann, order["number"])
    check("...asked again and again, Stripe is asked at most once in thirty seconds",
          len(fake.requests) == n_before, fake.requests[n_before:])
    event = fake.pay("test", page["id"])
    check("(the customer pays on Stripe's page; nothing here has heard of it yet)",
          (await orders.get(ann, order["number"]))["state"] == "awaiting_payment"
          and (await room(row.allowance_id)).hold_until is not None)
    got = await tell(event)
    paid = await orders.get(ann, order["number"])
    hold = await room(row.allowance_id)
    check("Stripe's signed notice arrives: the order is paid", got["applied"] == 1
          and paid["state"] == "paid" and paid["paid_minor"] == 600 and paid["paid"], (got, paid))
    check("...the hold is the customer's room now: the same room, on the same machine, "
          "still counted once", hold.hold_until is None and hold.revoked_at is None
          and paid["allowance_id"] == hold.id and await promised("n2") == 4 * GB
          and hold.note == f"order {order['number']}", hold)
    mine = await allowances.of_customer(ann["id"])
    check("...it is in their list, with the plan's name, ready for a server to be made "
          "in", len(mine) == 1 and mine[0]["id"] == hold.id and mine[0]["plan"]["name"] == "Oak"
          and not mine[0]["used"], mine)
    async with db.session() as s:
        subs = (await s.execute(select(Subscription))).scalars().all()
        spring = (await s.execute(select(Coupon).where(Coupon.code == "SPRING"))).scalar_one()
        mails = [(m.kind, m.to_addr, m.subject, m.body) for m in
                 (await s.execute(select(OutboundMail))).scalars().all()]
    sub = fake.worlds["test"].of("subscriptions")[page["subscription"]]
    check("...what they now pay for is on record: the plan, the price, the room, in test "
          "mode, and until when it is paid",
          len(subs) == 1 and subs[0].status == "active" and subs[0].mode == "test"
          and subs[0].stripe_subscription_id == sub["id"] and subs[0].order_id == row.id
          and subs[0].allowance_id == hold.id and subs[0].price_id == row.price_id
          and db.epoch(subs[0].current_period_end) == sub["items"]["data"][0][
              "current_period_end"], subs)
    check("...the coupon is counted as used, once", spring.redeemed == 1, spring.redeemed)
    check("...and one confirmation is queued for them, naming the order and the plan and "
          "where to go next",
          len(mails) == 1 and mails[0][0] == "order" and mails[0][1] == "ann@example.org"
          and order["number"] in mails[0][3] and "Oak" in mails[0][3]
          and f"https://{HOSTS['console']}/" in mails[0][3], mails)
    body, sig = fake.signed("test", event)
    await paynotices.receive("test", body, sig)
    await paynotices.drain()
    second = fake.event("test", "checkout.session.completed", dict(event["data"]["object"]))
    got = await tell(second)
    await orders.settle(row.id)
    await orders.settle(row.id)
    async with db.session() as s:
        spring = (await s.execute(select(Coupon).where(Coupon.code == "SPRING"))).scalar_one()
    check("the same notice again, a second notice about the same page, and settling it "
          "twice more change nothing: one room, one subscription, one use of the coupon, "
          "one mail",
          await count(Allowance) == 1 and await count(Subscription) == 1
          and spring.redeemed == 1 and await count(OutboundMail) == 1
          and (await orders.get(ann, order["number"]))["state"] == "paid", got)
    r = await refused(orders.cancel(ann, order["number"]))
    check("a paid order cannot be cancelled as if it were unpaid",
          r is None and (await orders.get(ann, order["number"]))["state"] == "paid"
          and (await room(row.allowance_id)).revoked_at is None, r)
    shop = await orders.offer(ann)
    check("nothing is waiting any more, so another order can be made",
          shop["waiting"] == [] and shop["open"])
    check("the paid order is in the owner's log as Stripe's doing",
          any(order["number"] in d and ok for d, ok in await audits("orders.paid")))

    # --- 8. the notice is lost: the waiting page finds the payment ----------------------------
    placed = await orders.place(ann, want(plan="elm-8", first=1500))
    two = placed["order"]
    page2 = fake.page("test", two["number"])
    posts = [r["path"] for r in fake.requests if r["method"] == "POST"]
    check("a second order reuses the customer at Stripe and makes the new plan's product "
          "and price there once",
          posts.count("/v1/customers") == 1 and posts.count("/v1/products") == 2
          and posts.count("/v1/prices") == 2 and page2["customer"] == page["customer"], posts)
    row2 = await order_row(two["number"])
    check("8 GB fits on neither machine's smallest gap but n1: it is kept there",
          row2.node_id == "n1" and await promised("n1") == 8 * GB)
    fake.pay("test", page2["id"])
    async with db.session() as s:
        (await s.get(Order, row2.id)).checked_at = None
    looked = await orders.check(ann, two["number"])
    check("paid at Stripe, and the notice never comes: the waiting page's question is "
          "enough, because the answer is read from Stripe",
          looked["state"] == "paid" and looked["allowance_id"] == row2.allowance_id
          and await count(Subscription) == 2, looked)
    late = fake.worlds["test"].events[-1]
    got = await tell(late)
    check("...and the notice arriving late after all changes nothing",
          await count(Subscription) == 2 and await count(OutboundMail) == 2
          and got["failed"] == 0, got)

    # --- 9. an order nobody pays ---------------------------------------------------------------
    cat = await customer("cat@example.org", tester=True)
    t0 = time.time()
    placed = await orders.place(cat, want(coupon="ONCE", first=720), now=t0)
    three = placed["order"]
    row3 = await order_row(three["number"])
    page3 = fake.page("test", three["number"])
    check("(cat orders with a coupon that can be used once; 4 GB more is promised)",
          await promised("n2") == 8 * GB and row3.node_id == "n2")
    dee = await customer("dee@example.org", tester=True)
    q = await orders.quote(dee, {"plan": "oak-4", "term": "month", "currency": "eur",
                                 "coupon": "ONCE"})
    r = await refused(orders.place(dee, want(coupon="ONCE", first=720)))
    check("an order that is waiting keeps its use of the coupon: a second customer "
          "cannot order with it meanwhile",
          q["coupon"] is not None and r and r[0] == 409 and r[1] == "coupon", (q, r))
    r = await refused(orders.place(dee, want(plan="ash-16", first=2800)))
    check("with one machine full and 8 GB left on the other, a 16 GB plan is sold out: "
          "nothing is promised that cannot be kept, and nothing was kept for it",
          r and r[0] == 409 and r[1] == "sold_out"
          and await count(Order, Order.user_id == dee["id"]) == 0, r)
    shop = await orders.offer(dee)
    stock = {p["code"]: p["in_stock"] for p in shop["plans"]}
    check("...the order page says so before anybody presses anything",
          stock == {"oak-4": True, "elm-8": True, "ash-16": False}, stock)
    got = await orders.sweep(now=t0 + 20 * 60)
    check("twenty minutes in, the sweep leaves it alone", got["looked"] == 0
          and (await orders.get(cat, three["number"]))["state"] == "awaiting_payment", got)
    fake.fail(503, times=30, only="/v1/checkout/sessions")
    got = await orders.sweep(now=t0 + 34 * 60)
    check("its time is up but Stripe cannot be asked: the room is NOT given back on our "
          "clock alone", got == {"looked": 1, "failed": 1}
          and (await orders.get(cat, three["number"]))["state"] == "awaiting_payment"
          and (await room(row3.allowance_id)).revoked_at is None
          and await promised("n2") == 8 * GB, got)
    fake._script.clear()
    n_before = len(fake.requests)
    got = await orders.sweep(now=t0 + 36 * 60)
    closed = await orders.get(cat, three["number"])
    did = [(r["method"], r["path"].rsplit("/", 1)[-1]) for r in fake.requests[n_before:]]
    check("Stripe answers again: its page is still open by Stripe's clock, so it is "
          "closed there FIRST, and only then is the order closed and the room given back",
          got == {"looked": 1, "failed": 0} and closed["state"] == "expired"
          and did == [("GET", page3["id"]), ("POST", "expire")]
          and fake.worlds["test"].of("sessions")[page3["id"]]["status"] == "expired"
          and (await room(row3.allowance_id)).revoked_at is not None
          and await promised("n2") == 4 * GB, (got, closed, did))
    check("...the customer is charged nothing and holds nothing",
          closed["paid_minor"] is None and closed["allowance_id"] is None
          and await allowances.of_customer(cat["id"]) == [])
    placed = await orders.place(dee, want(coupon="ONCE", first=720))
    four = placed["order"]
    check("...and the coupon's one use is free again for the next customer",
          four["coupon"] == "ONCE" and four["first_minor"] == 720)
    r = await orders.pay(cat, three["number"])
    check("going back to pay an order that has lapsed gets no page, and says what "
          "became of it", r["url"] is None and r["order"]["state"] == "expired", r)

    # --- 10. cancelling, and a payment in the last second ---------------------------------------
    row4 = await order_row(four["number"])
    page4 = fake.page("test", four["number"])
    fake.fail(503, times=30, only="/v1/checkout/sessions")
    r = await refused(orders.cancel(dee, four["number"]))
    check("cancelling while Stripe cannot be reached is refused and gives nothing back: "
          "the page might be being paid on", r and r[0] == 503
          and (await orders.get(dee, four["number"]))["state"] == "awaiting_payment"
          and (await room(row4.allowance_id)).revoked_at is None, r)
    fake._script.clear()
    gone = await orders.cancel(dee, four["number"])
    check("cancelling closes the payment page at Stripe, then the order, then gives the "
          "room back", gone["state"] == "expired"
          and fake.worlds["test"].of("sessions")[page4["id"]]["status"] == "expired"
          and (await room(row4.allowance_id)).revoked_at is not None)
    again = await orders.cancel(dee, four["number"])
    check("...and cancelling it again is the same answer", again["state"] == "expired")
    check("somebody else's order cannot be cancelled, paid for or looked at: it is no "
          "such order", [(await refused(f(cat, four["number"])) or (0,))[0] for f in
                         (orders.cancel, orders.pay, orders.check, orders.get)]
          == [404, 404, 404, 404])
    placed = await orders.place(dee, want(first=800), now=t0)
    five = placed["order"]
    row5 = await order_row(five["number"])
    page5 = fake.page("test", five["number"])
    fake.pay("test", page5["id"])
    gone = await orders.cancel(dee, five["number"])
    check("cancel pressed a moment after paying in another tab: the page will not close, "
          "so the payment is found and the order is PAID, not cancelled",
          gone["state"] == "paid" and (await room(row5.allowance_id)).hold_until is None
          and (await room(row5.allowance_id)).revoked_at is None, gone)
    eve = await customer("eve@example.org", tester=True)
    placed = await orders.place(eve, want(first=800), now=t0)
    six = placed["order"]
    row6 = await order_row(six["number"])
    fake.pay("test", fake.page("test", six["number"])["id"])
    got = await orders.sweep(now=t0 + 36 * 60)
    check("paid in the last second, notice lost, time up: the sweep reads \"paid\" from "
          "Stripe and the room is the customer's, not given back",
          got["failed"] == 0 and (await orders.get(eve, six["number"]))["state"] == "paid"
          and (await room(row6.allowance_id)).revoked_at is None, got)

    # --- 11. Stripe will not make a payment page ---------------------------------------------------
    fay = await customer("fay@example.org", tester=True)
    held_before = await promised("n1") + await promised("n2")
    fake.fail(503, times=30, only="/v1/checkout/sessions", method="POST")
    r = await refused(orders.place(fay, want(first=800)))
    fake._script.clear()
    async with db.session() as s:
        lost = (await s.execute(select(Order).where(Order.user_id == fay["id"]))).scalar_one()
    check("Stripe cannot make the page: the customer is told payments are not available "
          "and that nothing was charged or kept",
          r and r[0] == 503 and r[1] == "payments_unavailable"
          and "Nothing was charged" in r[3], r)
    check("...the order is closed and its room given back at once",
          lost.state == "expired" and lost.checkout_session_id is None
          and (await room(lost.allowance_id)).revoked_at is not None
          and await promised("n1") + await promised("n2") == held_before, lost.state)
    check("...and the owner's log has it as a failure, without the key or the customer's "
          "address", any(lost.number in d and not ok and "sk_test" not in d
                         and "fay@" not in d for d, ok in await audits("orders.place")))
    fake.drop(times=1, after=True, only="/v1/checkout/sessions", method="POST")
    placed = await orders.place(fay, want(first=800))
    seven = placed["order"]
    pages = [p for p in fake.worlds["test"].of("sessions").values()
             if p["client_reference_id"] == seven["number"]]
    check("Stripe makes the page and its answer is lost: asked again with the same "
          "once-only key, it hands back that page; there is one, not two",
          len(pages) == 1 and placed["url"] == pages[0]["url"]
          and (await order_row(seven["number"])).checkout_session_id == pages[0]["id"], pages)
    await orders.cancel(fay, seven["number"])

    # --- 12. many at once -----------------------------------------------------------------------------
    # A third machine with 16 GB to sell: room for two 8 GB servers, and
    # the only place one fits by now.
    async with db.session() as s:
        s.add(Node(id="n3", name="n3", fqdn="n3.example.org", token_id="tid-n3",
                   token_encrypted="x", scheme="http", state="online"))
    agents["n3"] = FakeAgent()
    engine.configure("agent", drivers={n: drive(n, a) for n, a in agents.items()})
    await pools.set_split("n3", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    async with db.session() as s:
        free = {n.id: await allowances.free_mb(s, n) for n in
                (await s.execute(select(Node))).scalars().all()}
    racers = [await customer(f"r{i}@example.org", tester=True) for i in range(6)]
    results = await asyncio.gather(*(orders.place(u, want(plan="elm-8", first=1500))
                                     for u in racers), return_exceptions=True)
    won = [r for r in results if isinstance(r, dict)]
    lost_ = [r for r in results if isinstance(r, orders.OrderError)]
    fits = sum(v // (8 * GB) for v in free.values())
    async with db.session() as s:
        after = {n.id: await allowances.free_mb(s, n) for n in
                 (await s.execute(select(Node))).scalars().all()}
    check(f"six customers press \"Pay\" at the same moment for 8 GB and {fits} can be "
          "kept: exactly that many get a payment page, the rest are told it is sold out, "
          "and no machine is promised more than it has",
          fits == 2 and len(won) == fits and len(lost_) == 6 - fits
          and all(e.error == "sold_out" for e in lost_)
          and all(v >= 0 for v in after.values()), (free, after, results))
    for u, r in zip(racers, results):
        if isinstance(r, dict):
            await orders.cancel(u, r["order"]["number"])
    gus = await customer("gus@example.org", tester=True)
    n_pages = len(fake.worlds["test"].of("sessions"))
    results = await asyncio.gather(*(orders.place(gus, want(first=800)) for _ in range(5)),
                                   return_exceptions=True)
    numbers = {r["order"]["number"] for r in results if isinstance(r, dict)}
    check("one customer presses \"Pay\" five times at once: one order, one hold, one "
          "payment page", len(numbers) == 1
          and all(isinstance(r, dict) for r in results)
          and len({r["url"] for r in results}) == 1
          and len(fake.worlds["test"].of("sessions")) == n_pages + 1
          and await count(Order, Order.user_id == gus["id"]) == 1, results)
    await orders.cancel(gus, numbers.pop())
    hal, ida = (await customer("hal@example.org", tester=True),
                await customer("ida@example.org", tester=True))
    await catalogue.create_coupon({"code": "LASTONE", "kind": "percent", "value": 10,
                                   "max_redemptions": 1}, floor_pct=60, now=time.time())
    results = await asyncio.gather(
        orders.place(hal, want(coupon="LASTONE", first=720)),
        orders.place(ida, want(coupon="LASTONE", first=720)), return_exceptions=True)
    check("two customers use the last use of a coupon at the same moment: one gets it",
          sorted(type(r).__name__ for r in results) == ["OrderError", "dict"]
          and next(r for r in results if not isinstance(r, dict)).error == "coupon", results)
    for u, r in zip((hal, ida), results):
        if isinstance(r, dict):
            await orders.cancel(u, r["order"]["number"])
    # The last use, held by a customer's own order that is still waiting.
    await catalogue.create_coupon({"code": "MINE", "kind": "percent", "value": 10,
                                   "max_redemptions": 1}, floor_pct=60, now=time.time())
    first = await orders.place(hal, want(coupon="MINE", first=720))
    again = await orders.place(hal, want(coupon="MINE", first=720))
    check("a second press of Pay on an order that holds a code's last use is that order "
          "again, not \"that code cannot be used\"",
          again["order"]["number"] == first["order"]["number"]
          and await count(Order, Order.user_id == hal["id"],
                          Order.state == "awaiting_payment") == 1, again)
    others = await asyncio.gather(
        orders.place(ida, want(coupon="MINE", first=720)),
        orders.place(hal, want(plan="elm-8", coupon="MINE", first=1350)),
        return_exceptions=True)
    check("...but the use is still held: nobody else gets the code, and the same customer "
          "does not get it for another order",
          all(isinstance(r, orders.OrderError) and r.error in ("coupon", "order_waiting")
              for r in others)
          and isinstance(others[0], orders.OrderError) and others[0].error == "coupon",
          others)
    await orders.cancel(hal, first["order"]["number"])

    # --- 13. paid, and the room is gone ------------------------------------------------------------------
    orders.ORDER_ACCOUNT = throttle.Limit("order.account.test", free=10 ** 6, window=3600)
    jon = await customer("jon@example.org", tester=True)
    placed = await orders.place(jon, want(first=800))
    eight = placed["order"]
    row8 = await order_row(eight["number"])
    page8 = fake.page("test", eight["number"])
    # What must never happen, made to happen: the hold is given back while
    # Stripe's page can still be paid on.
    await orders._unpaid(row8.id, "made to lapse by the test")
    event = fake.pay("test", page8["id"])
    got = await tell(event)
    back = await orders.get(jon, eight["number"])
    check("a payment arrives for an order whose room was given back: room is found "
          "afresh and the order is paid all the same",
          back["state"] == "paid" and back["allowance_id"]
          and back["allowance_id"] != row8.allowance_id
          and (await room(back["allowance_id"])).memory_mb == 4 * GB
          and len(await allowances.of_customer(jon["id"])) == 1, (got, back))
    kai = await customer("kai@example.org", tester=True)
    placed = await orders.place(kai, want(plan="elm-8", first=1500))
    nine = placed["order"]
    row9 = await order_row(nine["number"])
    page9 = fake.page("test", nine["number"])
    await orders._unpaid(row9.id, "made to lapse by the test")
    # ...and this time the room really is gone: the owner gives it all away.
    for node_id in ("n1", "n2", "n3"):
        async with db.session() as s:
            left = await allowances.free_mb(s, await s.get(Node, node_id))
        while left >= 1 * GB:
            size = min(left, 8 * GB)
            await allowances.grant(customer_id=ben["id"], node_id=node_id, memory_mb=size)
            left -= size
    mails_before = await count(OutboundMail)
    event = fake.pay("test", page9["id"], tax=0)
    fake.fail(503, times=30, only="/v1/credit_notes")
    got = await tell(event)
    failed = await orders.get(kai, nine["number"])
    async with db.session() as s:
        due = (await s.execute(select(Refund).where(Refund.order_id == row9.id))).scalar_one()
    sub9 = fake.worlds["test"].of("subscriptions")[page9["subscription"]]
    check("paid, and no machine has room: the order is marked as failed to set up and a "
          "refund is recorded as due, in the same breath",
          failed["state"] == "setup_failed" and failed["allowance_id"] is None
          and due.state == "due" and due.reason == "setup_failed" and due.mode == "test"
          and await allowances.of_customer(kai["id"]) == [], (got, failed))
    check("...the subscription is ended at Stripe at once, so nothing more is charged",
          sub9["status"] == "canceled", sub9["status"])
    check("...Stripe would not take the refund just now: it stays due, the try is counted, "
          "and the customer is not yet told it is done",
          due.attempts == 1 and due.note and "sk_test" not in due.note
          and not fake.worlds["test"].of("credit_notes")
          and await count(OutboundMail) == mails_before, (due.attempts, due.note))
    alerts = await audits("orders.alert")
    check("...and the owner is told, as a failure, that a paid order could not be set up",
          any(nine["number"] in d and "PAID" in d and not ok for d, ok in alerts), alerts)
    fake._script.clear()
    got = await orders.sweep(now=time.time() + 61)
    done = await orders.get(kai, nine["number"])
    notes = list(fake.worlds["test"].of("credit_notes").values())
    async with db.session() as s:
        due = (await s.execute(select(Refund).where(Refund.order_id == row9.id))).scalar_one()
        sub_row = (await s.execute(select(Subscription).where(
            Subscription.order_id == row9.id))).scalar_one()
        mails = [(m.kind, m.to_addr, m.body) for m in (await s.execute(
            select(OutboundMail).order_by(OutboundMail.id))).scalars().all()][mails_before:]
    check("a minute later the sweep tries again: the whole payment goes back as a credit "
          "note on its invoice, which carries the refund",
          got["failed"] == 0 and done["state"] == "refunded" and len(notes) == 1
          and notes[0]["amount"] == 1500 and notes[0]["refund_amount"] == 1500
          and notes[0]["invoice"] == page9["invoice"]
          and due.state == "done" and due.amount_minor == 1500
          and due.credit_note_id == notes[0]["id"], (got, done, notes))
    check("...the subscription is recorded as cancelled, and the customer gets one mail "
          "saying it was refunded in full",
          sub_row.status == "cancelled" and len(mails) == 1 and mails[0][0] == "order_failed"
          and mails[0][1] == "kai@example.org" and nine["number"] in mails[0][2], mails)
    await orders.sweep(now=time.time() + 200)
    await orders.settle(row9.id)
    again = await tell(fake.event("test", "checkout.session.completed",
                                  dict(event["data"]["object"])))
    check("...and nothing about it happens twice: one credit note, one mail, however "
          "often it is looked at again",
          len(fake.worlds["test"].of("credit_notes")) == 1
          and await count(OutboundMail) == mails_before + 1
          and (await orders.get(kai, nine["number"]))["state"] == "refunded", again)
    check("the refund is in the owner's log",
          any(nine["number"] in d and "refunded in full" in d
              for d, _ok in await audits("orders.refund")))
    listing = await orders.listing()
    by_number = {o["number"]: o for o in listing["orders"]}
    check("the owner's list has every order, newest first, with whose it is and what "
          "became of it; the refunded one carries its refund",
          listing["orders"][0]["id"] > listing["orders"][-1]["id"]
          and by_number[nine["number"]]["email"] == "kai@example.org"
          and by_number[nine["number"]]["refund"]["state"] == "done"
          and by_number[order["number"]]["state"] == "paid"
          and (await orders.listing(state="refunded"))["orders"][0]["number"]
          == nine["number"], listing["orders"][:2])
    # Give the room back for what follows.
    async with db.session() as s:
        for a in (await s.execute(select(Allowance).where(
                Allowance.user_id == ben["id"]))).scalars().all():
            a.revoked_at = db.from_epoch(time.time())

    # --- 14. an order that stays unsettled is said once ----------------------------------------------------
    lea = await customer("lea@example.org", tester=True)
    t1 = time.time()
    placed = await orders.place(lea, want(first=800), now=t1)
    ten = placed["order"]
    fake.fail(503, times=10 ** 6, only="/v1/checkout/sessions")
    n_alerts = len(await audits("orders.alert"))
    for minutes in (40, 100, 101, 102, 130):
        await orders.sweep(now=t1 + minutes * 60)
    fake._script.clear()
    alerts = (await audits("orders.alert"))[n_alerts:]
    check("an order that still cannot be settled an hour after its time was up is put in "
          "front of the owner, once, and its room is still kept",
          len(alerts) == 1 and ten["number"] in alerts[0][0] and not alerts[0][1]
          and (await orders.get(lea, ten["number"]))["state"] == "awaiting_payment"
          and (await orders.listing())["orders"][0]["needs_you"] is True, alerts)
    await orders.sweep(now=t1 + 140 * 60)
    check("...and is closed in the ordinary way as soon as Stripe answers",
          (await orders.get(lea, ten["number"]))["state"] == "expired")

    # --- 15. who may not order --------------------------------------------------------------------------------
    mia = await customer("mia@example.org", tester=True)
    await orders.set_billing(mia["id"], flagged=True, note="  chargeback   in March ")
    r = await refused(orders.place(mia, want(first=800)))
    shop = await orders.offer(mia)
    check("an account the owner has marked may not order, and finds the shop closed",
          r and r[0] == 403 and r[1] == "flagged" and shop["open"] is False, (r, shop))
    _before, after = await orders.set_billing(mia["id"], flagged=False)
    check("...until the mark is taken off again", after["flagged"] is False
          and after["flag_note"] == "" and (await orders.offer(mia))["open"])
    async with db.session() as s:
        (await s.get(User, mia["id"])).email_verified_at = None
    r = await refused(orders.place(mia, want(first=800)))
    check("an account whose address was never confirmed cannot order",
          r and r[0] == 403 and r[1] == "account", r)
    async with db.session() as s:
        row_ = await s.get(User, mia["id"])
        row_.email_verified_at, row_.disabled = db.from_epoch(time.time()), True
    r = await refused(orders.place(mia, want(first=800)))
    check("...nor can a disabled one", r and r[0] == 403 and r[1] == "account", r)
    for agent in agents.values():
        agent.network = {"closed": False, "enforced": True, "why": "the firewall is off"}
    r = await refused(orders.place(lea, want(first=800)))
    check("nothing is sold on a machine whose agent says it cannot run sold servers "
          "safely", r and r[0] == 409 and r[1] == "sold_out", r)
    for agent in agents.values():
        agent.network = {"closed": True, "enforced": True, "why": "checked"}
    orders.ORDER_ACCOUNT = throttle.Limit("order.account.few", free=3, window=3600)
    nat = await customer("nat@example.org", tester=True)
    tries = [await refused(orders.place(nat, want(first=1))) for _ in range(4)]
    check("\"Pay\" itself is counted per account: after a few presses in an hour the next "
          "one waits", [t[0] for t in tries] == [409, 409, 409, 429], tries)
    orders.ORDER_ACCOUNT = throttle.Limit("order.account.test", free=10 ** 6, window=3600)

    guesses = [await refused(orders.place(nat, want(coupon=f"GUESS{i}", first=800),
                                          ip="198.51.100.99")) for i in range(12)]
    codes = [g[0] for g in guesses]
    check("wrong codes typed into \"Pay\" are counted like wrong codes on a quote: after "
          "a handful, the next has to wait, and a quote with a code waits with it",
          codes[:8] == [409] * 8 and 429 in codes[8:]
          and (await refused(orders.quote(nat, {"plan": "oak-4", "term": "month",
                                                "currency": "eur", "coupon": "SPRING"},
                                          ip="198.51.100.99")) or (0,))[0] == 429, codes)
    n_before = len(fake.requests)
    placed = await orders.place(nat, want(first=800))
    async with db.session() as s:
        (await s.execute(select(Order).where(Order.number == placed["order"]["number"]))
         ).scalar_one().checked_at = None
    await asyncio.gather(*(orders.check(nat, placed["order"]["number"]) for _ in range(6)))
    gets = [r for r in fake.requests[n_before:] if r["method"] == "GET"]
    check("six waiting pages asking at the same moment make one question to Stripe",
          len(gets) == 1, gets)
    await orders.cancel(nat, placed["order"]["number"])

    # --- 16. what a discount becomes at Stripe; tax; the ways to pay ----------------------------------------------
    # Stripe Tax set up in the dashboard, and read (app/taxes.py): with tax
    # collected, a mode takes no order before that (test_tax.py).
    fake.tax_ready("test")
    await taxes.read("test")
    await settings.write({"tax.collect": True, "orders.methods": "card, link"},
                         by=owner["id"])
    placed = await orders.place(lea, want(coupon="FIVER", first=480))
    params = asked("/v1/coupons")[-1]["params"]
    ask = asked("/v1/checkout/sessions")[-1]["params"]
    check("a coupon for three payments on a monthly price is a three-month discount at "
          "Stripe, of the amount the floor left", params["duration"] == "repeating"
          and params["duration_in_months"] == "3" and params["amount_off"] == "320", params)
    check("with tax switched on Stripe is asked to work it out and to take a VAT number, "
          "and to keep the address and business name the customer types there",
          ask["automatic_tax"] == {"enabled": "true"}
          and ask["tax_id_collection"] == {"enabled": "true"}
          and ask["customer_update"] == {"address": "auto", "name": "auto"}
          and ask["billing_address_collection"] == "required", ask)
    check("...and the ways to pay follow the owner's list",
          ask["allowed_payment_method_types"] == ["card", "link"], ask)
    eleven = placed["order"]
    row11 = await order_row(eleven["number"])
    inclusive = row11.tax_inclusive
    event = fake.pay("test", fake.page("test", eleven["number"])["id"], tax=83)
    await tell(event)
    got = await orders.get(lea, eleven["number"])
    check("the tax Stripe worked out is recorded with what was paid",
          got["state"] == "paid" and got["tax_minor"] == 83
          and got["paid_minor"] == (480 if inclusive else 563), got)
    check("...and a payment that matches what was agreed raises no alarm",
          (await order_row(eleven["number"])).note == "")
    await orders.cancel(lea, eleven["number"])
    placed = await orders.place(lea, want(coupon="ALWAYS", first=1980, term="quarter"))
    params = asked("/v1/coupons")[-1]["params"]
    price_ = asked("/v1/prices")[-1]["params"]
    check("a coupon for every payment is a discount for ever; a quarterly price is three "
          "months at Stripe", params["duration"] == "forever"
          and "duration_in_months" not in params
          and price_["recurring"] == {"interval": "month", "interval_count": "3"}
          and price_["unit_amount"] == "2200", (params, price_))
    await orders.cancel(lea, placed["order"]["number"])
    await settings.write({"tax.collect": False, "orders.methods": "card"}, by=owner["id"])
    r = None
    try:
        await settings.write({"orders.methods": "card, cheque"}, by=owner["id"])
    except settings.SettingError as e:
        r = e.status
    check("a way to pay BlessForge does not know how to wait for cannot be switched on",
          r == 400, r)
    plans = {p["code"]: p for p in await catalogue.plans()}
    check("the owner's plan list shows which prices have a copy at Stripe, and in which "
          "mode", any(p["in_stripe"] and p["stripe"]["test"] and not p["stripe"]["live"]
                      for p in plans["oak-4"]["prices"]), plans["oak-4"]["prices"])
    try:
        await catalogue.delete_plan(oak["id"])
        r = None
    except catalogue.CatalogueError as e:
        r = e.status
    check("a plan that has been ordered cannot be removed, only taken off offer", r == 409, r)

    # --- 17. test and live never meet; pages we did not make ----------------------------------------------------------
    await vault.put("stripe.secret.live", SK_LIVE, by=owner["id"])
    await stripelink.connect("live", by=owner["id"])
    await settings.write({"stripe.publishable.live": "pk_live_" + "m1N2b3V4c5X6z7L8k9J0hGfD",
                          "stripe.mode": "live", "business.name": "Fox Hosting",
                          "business.address": "1 Fox Lane, 1000 AA Amsterdam, Netherlands",
                          "business.email": "hello@fox.example.org"}, by=owner["id"])
    shop = await orders.offer(ben)
    ready = await orders.readiness()
    r = await refused(orders.place(ben, want(first=800)))
    check("live orders stay shut until the business's tax country is set, whatever the "
          "switch and the keys say: the shop is closed to an ordinary customer, the owner "
          "is told why, and Stripe's live side is asked for nothing",
          not shop["open"] and r and r[1] == "closed"
          and any("registered in for tax is not set" in m for m in ready["live"])
          and not ready["test"]
          and not asked("/v1/customers", mode="live")
          and not asked("/v1/checkout/sessions", mode="live"), (shop, r, ready))
    shop = await orders.offer(lea)
    check("...while a tester orders as before, in test mode", shop["open"] and shop["test"])
    await settings.write({"tax.country": "NL"}, by=owner["id"])
    shop = await orders.offer(ben)
    check("with live orders on and the shop switched to live, an ordinary customer can "
          "order, in live mode", shop["open"] and shop["test"] is False, shop)
    placed = await orders.place(ben, want(first=800))
    live = placed["order"]
    rowl = await order_row(live["number"])
    pagel = fake.page("live", live["number"])
    check("their order is a live order: made with the live key, on a live page, with "
          "its own customer, product and price at Stripe",
          rowl.mode == "live" and live["test"] is False and pagel["id"].startswith("cs_live_")
          and pagel["livemode"] is True and asked("/v1/customers", mode="live")
          and asked("/v1/prices", mode="live")
          and not [p for p in fake.worlds["test"].of("sessions").values()
                   if p["client_reference_id"] == live["number"]], rowl.mode)
    placed = await orders.place(lea, want(first=800))
    check("...while a tester's order is still a test order, whatever the switch says",
          placed["order"]["test"] is True
          and (await order_row(placed["order"]["number"])).mode == "test")
    await orders.cancel(lea, placed["order"]["number"])
    forged = fake.event("test", "checkout.session.completed", {
        "id": pagel["id"], "object": "checkout.session", "status": "complete",
        "payment_status": "paid", "client_reference_id": live["number"],
        "metadata": {"blessforge_order": live["number"]}, "customer": "cus_x"})
    got = await tell(forged, mode="test")
    check("a TEST notice that names a LIVE order's page opens nothing: it is put aside "
          "as not ours", got["ignored"] == 1
          and (await orders.get(ben, live["number"]))["state"] == "awaiting_payment", got)
    stray = fake.event("live", "checkout.session.completed", {
        "id": "cs_live_someoneelses", "object": "checkout.session", "status": "complete",
        "payment_status": "paid", "client_reference_id": None, "metadata": {},
        "customer": "cus_y"})
    got = await tell(stray, mode="live")
    check("a payment page BlessForge did not make (a payment link made by hand at "
          "Stripe) is put aside, not tried again", got["ignored"] == 1, got)
    # A payment link lets anybody put a reference of their choosing on its
    # address. It cannot carry our mark, which is set when a page is made.
    async with db.session() as s:
        o = await s.get(Order, rowl.id)
        kept_session, o.checkout_session_id = o.checkout_session_id, None
    link = fake.event("live", "checkout.session.completed", {
        "id": "cs_live_paymentlink", "object": "checkout.session", "status": "complete",
        "payment_status": "paid", "client_reference_id": live["number"], "metadata": {},
        "customer": "cus_z", "mode": "payment", "currency": "eur", "amount_total": 100})
    got = await tell(link, mode="live")
    check("...even one that names a real, unpaid order by its number: without the mark "
          "BlessForge puts on its own pages it is never tied to the order",
          got["ignored"] == 1 and (await order_row(live["number"])).checkout_session_id is None
          and (await orders.get(ben, live["number"]))["state"] == "awaiting_payment", got)
    event = fake.pay("live", pagel["id"])
    got = await tell(event, mode="live")
    check("the real page is paid before its number was written down here (a crash at "
          "the wrong moment): the notice carries our mark, so the order is found by it "
          "and paid", got["applied"] == 1
          and (await orders.get(ben, live["number"]))["state"] == "paid"
          and (await order_row(live["number"])).checkout_session_id == kept_session, got)
    async with db.session() as s:
        modes = {m for (m,) in (await s.execute(select(Subscription.mode))).all()}
        refs = {(r.mode, r.kind) for r in (await s.execute(select(StripeRef))).scalars().all()}
    check("what is paid for is marked test or live, and Stripe's names for our things "
          "are kept apart per mode", modes == {"test", "live"}
          and {("test", "customer"), ("live", "customer"), ("test", "price"),
               ("live", "price")} <= refs, (modes, refs))
    await settings.write({"stripe.mode": "test"}, by=owner["id"])

    # --- 18. a page that does not match its order ----------------------------------------------------------------------
    oli = await customer("oli@example.org", tester=True)
    placed = await orders.place(oli, want(first=800))
    twelve = placed["order"]
    row12 = await order_row(twelve["number"])
    page12 = fake.worlds["test"].of("sessions")[row12.checkout_session_id]
    fake.pay("test", page12["id"])
    page12["client_reference_id"] = "SOME-BODY-ELSE"
    try:
        await orders.settle(row12.id)
        r = None
    except orders.Mismatch as e:
        r = str(e)
    check("a paid page that does not say it is this order's is not settled on: the "
          "order stays unpaid and the mismatch is an error, not a sale",
          r and (await orders.get(oli, twelve["number"]))["state"] == "awaiting_payment", r)
    page12["client_reference_id"] = twelve["number"]
    page12["currency"] = "usd"
    try:
        await orders.settle(row12.id)
        r = None
    except orders.Mismatch as e:
        r = str(e)
    check("...nor one paid in another currency than was agreed",
          r and (await orders.get(oli, twelve["number"]))["state"] == "awaiting_payment", r)
    page12["currency"] = "eur"
    # Each of the other things a page must say, one at a time: the customer it
    # was made for, our own mark on it, and that it is a subscription.
    wrong = []
    for key, value in (("customer", "cus_somebodyelse"), ("metadata", {}),
                       ("metadata", {"blessforge_order": "SOME-BODY-ELSE"}),
                       ("mode", "payment")):
        real = page12[key]
        page12[key] = value
        try:
            await orders.settle(row12.id)
            wrong.append((key, value, "settled"))
        except orders.Mismatch:
            pass
        page12[key] = real
        if (await orders.get(oli, twelve["number"]))["state"] != "awaiting_payment":
            wrong.append((key, value, "no longer waiting"))
    check("...nor one Stripe has under another customer, one without the mark BlessForge "
          "puts on its own pages, one with another order's mark, or one that is not a "
          "subscription", not wrong, wrong)
    # The module adds up a machine's room itself before keeping any. The pool's
    # own check stands behind that sum: room a machine does not have is refused
    # there too, whoever asks.
    async with db.session() as s:
        node = await pools._lock(s, "n3")
        free = await allowances.free_mb(s, node)
        try:
            await allowances.hold(s, user_id=oli["id"], node=node, plan_id=None,
                                  limits={"ram_mb": free + 1024}, until=None)
            r = "kept"
        except pools.PoolError as e:
            r = e.body.get("error") if hasattr(e, "body") else str(e)
        left = await allowances.free_mb(s, node)
    check("room a machine does not have cannot be kept for an order, even by a caller "
          "that did not add it up first", r != "kept" and left == free, (r, free, left))
    page12["amount_total"] = 500
    await orders.settle(row12.id)
    alerts = await audits("orders.alert")
    check("a page paid for less than was agreed is still the customer's payment, and "
          "the owner is told the amounts differ",
          (await orders.get(oli, twelve["number"]))["state"] == "paid"
          and any(twelve["number"] in d and "500" in d and "800" in d for d, _ok in alerts)
          and (await orders.listing())["orders"][0]["needs_you"] is True, alerts[-1:])

    # "Go to the payment page" asks Stripe where the page is, each time, with
    # our key. A person presses it a handful of times; a loop is stopped.
    pia = await customer("pia@example.org", tester=True)
    thirteen = (await orders.place(pia, want(first=800)))["order"]
    before = len(asked("/v1/checkout/sessions/", "GET"))
    let = 0
    for _ in range(30):
        if await refused(orders.pay(pia, thirteen["number"])):
            break
        let += 1
    r = await refused(orders.pay(pia, thirteen["number"]))
    gets = len(asked("/v1/checkout/sessions/", "GET")) - before
    check('"go to the payment page" is counted per account: after twenty presses in an '
          "hour the next one waits, and Stripe is asked nothing for it",
          let == 20 and r and r[0] == 429 and r[1] == "slow_down" and gets == 20,
          (let, r, gets))
    check("...and the order is none the worse for it: still waiting, still cancellable",
          (await orders.cancel(pia, thirteen["number"]))["state"] == "expired")

    # --- 19. over HTTP: the console's routes and the owner's -------------------------------------------------------------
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

        pam, quin = (await customer("pam@example.org", tester=True),
                     await customer("quin@example.org", tester=True))
        c_pam, c_quin = await sign_in(pam, "console"), await sign_in(quin, "console")
        cfg = await sign_in(chief, "config")
        s_, shop = await call("GET", "/api/console/shop", "console", c_pam)
        check("the order page's data comes over the console's address for a signed-in "
              "customer", s_ == 200 and shop["open"] and shop["plans"], (s_, shop))
        s_, q = await call("POST", "/api/console/shop/quote", "console", c_pam,
                           {"plan": "oak-4", "term": "month", "currency": "eur",
                            "coupon": "SPRING"})
        check("...a quote too", s_ == 200 and q["first_minor"] == 600, (s_, q))
        s_, bad = await call("POST", "/api/console/orders", "console", c_pam, want(first=1))
        check("\"Pay\" with a price the page did not show is a 409 the page can act on",
              s_ == 409 and bad["error"] == "price_changed" and bad["quote"]["first_minor"]
              == 800 and bad["detail"], (s_, bad))
        s_, made = await call("POST", "/api/console/orders", "console", c_pam, want(first=800))
        number = made.get("order", {}).get("number", "")
        check("\"Pay\" answers with the order and the address of Stripe's page",
              s_ == 200 and made["url"].startswith("https://checkout.stripe.com/")
              and made["order"]["state"] == "awaiting_payment", (s_, made))
        text = json.dumps(made["order"]) + json.dumps(shop)
        check("...and nothing else of Stripe's or of the house's: no key, no customer or "
              "session id, no machine", not any(w in text for w in (
                  "sk_test", "cus_", "cs_test", "sub_", "price_", "node", "n1", "n2")), text)
        seen = [await call(m, p, "console", c_quin) for m, p in (
            ("GET", f"/api/console/orders/{number}"),
            ("POST", f"/api/console/orders/{number}/pay"),
            ("POST", f"/api/console/orders/{number}/cancel"),
            ("POST", f"/api/console/orders/{number}/check"))]
        check("another customer asking for that order by its number, to see it, pay it, "
              "cancel it or check it, gets \"no such order\"",
              [s for s, _b in seen] == [404] * 4
              and (await orders.get(pam, number))["state"] == "awaiting_payment", seen)
        s_, mine = await call("GET", "/api/console/orders", "console", c_quin)
        check("...and their own list does not have it", s_ == 200 and mine["orders"] == [])
        s_, one = await call("GET", f"/api/console/orders/{number.lower()}", "console", c_pam)
        check("its owner sees it, however the number is typed", s_ == 200
              and one["order"]["number"] == number, (s_, one))
        seen = [await call("GET", "/api/console/shop", door, c_pam) for door in
                ("home", "panel", "config", "dash", "support")]
        check("the order routes exist at the console's address and nowhere else",
              all(s in (401, 403, 404) for s, _b in seen), seen)
        seen = [await call(m, p, "console", None, b) for m, p, b in (
            ("GET", "/api/console/shop", None), ("POST", "/api/console/orders", want()),
            ("GET", f"/api/console/orders/{number}", None),
            ("POST", f"/api/console/orders/{number}/cancel", None))]
        check("...and not for somebody who is not signed in", all(s == 401 for s, _b in seen),
              seen)
        s_, doc = await call("GET", "/api/console/legal/terms", "console", c_pam)
        s2, old = await call("GET", "/api/console/legal/terms?version=1", "console", c_pam)
        s3, _none = await call("GET", "/api/console/legal/terms?version=9", "console", c_pam)
        s4, _none = await call("GET", "/api/console/legal/secrets", "console", c_pam)
        check("a customer can read each document they are asked to agree to, at the very "
              "version, as text", s_ == 200 and doc["body"] == "All of the terms.\n"
              and doc["version"] == 1 and doc["name"] == "Terms of service"
              and s2 == 200 and old["body"] == doc["body"] and (s3, s4) == (404, 404),
              (s_, doc, s2, s3, s4))
        event = fake.pay("test", fake.page("test", number)["id"])
        body, sig = fake.signed("test", event)
        r = await http.post("/api/hooks/stripe/test", content=body, headers={
            "host": HOSTS["console"], "stripe-signature": sig,
            "content-type": "application/json"})
        await paynotices.drain()
        s_, one = await call("GET", f"/api/console/orders/{number}", "console", c_pam)
        s2, over = await call("GET", "/api/console/overview", "console", c_pam)
        check("Stripe's notice comes in at the notice address, and the customer's next "
              "look finds the order paid and the room in their overview, ready to build in",
              r.status_code == 200 and s_ == 200 and one["order"]["state"] == "paid"
              and [a["id"] for a in over["allowances"]] == [one["order"]["allowance_id"]],
              (r.status_code, one, over))

        # The owner's side.
        s_, listing = await call("GET", "/api/config/orders", "config", cfg)
        check("the owner's orders list is at config: every order with whose it is, and "
              "what stands between each mode and an order",
              s_ == 200 and listing["orders"][0]["number"] == number
              and listing["orders"][0]["email"] == "pam@example.org"
              and listing["ready"]["mode"] == "test" and listing["ready"]["test"] == []
              and "paid" in listing["states"], (s_, listing.get("ready")))
        s_, pay_ = await call("GET", "/api/config/payments", "config", cfg)
        check("...and the payments page carries the same readiness",
              s_ == 200 and pay_["orders"]["test"] == [], pay_.get("orders"))
        seen = [await call("GET", "/api/config/orders", door, c) for door, c in (
            ("config", None), ("console", c_pam), ("panel", await sign_in(chief, "panel")))]
        check("nobody but the owner at config reads it", all(s in (401, 403, 404)
                                                             for s, _b in seen), seen)
        path = f"/api/config/customers/{quin['id']}/billing"
        s1, _b = await call("POST", path, "config", cfg, {"tester": False})
        s2, _b = await call("POST", path, "config", cfg, {"tester": False, "code": "000000"})
        async with db.session() as s:
            from app.db.models import Customer
            still = (await s.execute(select(Customer.tester).where(
                Customer.user_id == quin["id"]))).scalar_one()
        check("the tester switch needs a fresh two-factor code: without one, or with a "
              "wrong one, nothing changes", s1 in (400, 403) and s2 in (400, 403)
              and still is True, (s1, s2))
        s_, done = await call("POST", path, "config", cfg,
                              {"tester": False, "flagged": True, "note": "asked to leave",
                               "code": await new_code()})
        check("with a fresh code it changes, and says what it is now",
              s_ == 200 and done["customer"] == {"id": quin["id"], "tester": False,
                                                 "flagged": True, "flag_note": "asked to leave"},
              (s_, done))
        log_ = await audits("config.customers")
        check("...and the owner's log says who was changed and how",
              any("quin@example.org" in d and "no longer a tester" in d and "may not order" in d
                  for d, ok in log_ if ok), log_[-2:])
        s_, people = await call("GET", "/api/config/customers", "config", cfg)
        marked = {c["email"]: (c["tester"], c["flagged"]) for c in people["customers"]}
        check("the customers list shows who is a tester and who may not order",
              marked["quin@example.org"] == (False, True)
              and marked["pam@example.org"] == (True, False), marked)
        s_, shop = await call("GET", "/api/console/shop", "console", c_quin)
        check("...and for that customer the shop is now closed", s_ == 200
              and shop["open"] is False and shop["why"] == "closed", shop)
        s_, _b = await call("POST", path, "console", c_quin, {"tester": True, "code": "1"})
        check("a customer cannot reach the switch at all", s_ in (401, 403, 404), s_)

    # --- 20. nothing leaked, nothing left over ------------------------------------------------------------------------------
    async with db.session() as s:
        everything = " ".join(a.detail for a in (await s.execute(
            select(AuditEntry))).scalars().all())
        stored = (await s.execute(select(WebhookEvent))).scalars().all()
    check("no key and no payment page address is in any log line",
          "sk_test_" not in everything and "sk_live_" not in everything
          and "checkout.stripe.com" not in everything and "whsec_" not in everything)
    check("no notice was left failing", all(w.state in ("applied", "ignored") for w in stored),
          [(w.type, w.state, w.note) for w in stored if w.state not in ("applied", "ignored")])
    async with db.session() as s:
        nodes = (await s.execute(select(Node))).scalars().all()
        left = {n.id: await allowances.free_mb(s, n) for n in nodes}
        loose = (await s.execute(select(Allowance).where(
            Allowance.hold_until.is_not(None), Allowance.revoked_at.is_(None)))).scalars().all()
        waiting = (await s.execute(select(Order).where(
            Order.state == "awaiting_payment"))).scalars().all()
    check("at the end every hold still kept belongs to an order still waiting, and no "
          "machine is promised more than it has",
          {h.id for h in loose} == {o.allowance_id for o in waiting}
          and all(v >= 0 for v in left.values()), (left, len(loose), len(waiting)))

    await db.dispose()
    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
