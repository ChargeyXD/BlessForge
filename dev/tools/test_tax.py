#!/usr/bin/env python3
"""Tax and countries (app/taxes.py, and what app/orders.py and app/billing.py
do with it).

What must hold:

  * Stripe Tax's setup is read per mode at Connect, again when Stripe says
    it changed and once a day, and kept apart from anything that counts as
    business done; a key that may not read it, an account without it and a
    Stripe that cannot be reached are each told apart;
  * with tax collection on, a mode takes no order until Stripe Tax is set
    up there, its head office is in the country the business is registered
    in, and a registration is active; a country sold to that no
    registration covers is said, and stands in nobody's way;
  * live selling waits until the business's tax country is set, and then
    opens (the old "not in this version" lock is gone);
  * an install that asks Stripe for fewer kinds of notice than it acts on
    is told to press Connect;
  * the billing country a payment came with is kept; one outside the
    countries sold to (and not the one the customer said) is refunded in
    full, with its room given back and no server made, and the customer is
    told why, by mail and on the order;
  * a business's tax number is copied from Stripe with what Stripe's check
    said of it; a number found not valid is told to the owner once; a
    business is not offered the consumer's withdrawal; taking the number
    away makes the account a consumer's again;
  * an invoice keeps why its tax is what it is (reverse charge), and the
    customer and the owner see it; prices with and without tax are charged
    as agreed, and a business's reverse charge raises no alarm;
  * the owner's screens carry all of it over HTTP, and no Stripe id or key
    reaches a customer.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_tax.py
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
from app import (access, allowances, auth, billing, catalogue, db, legal, mail,  # noqa: E402
                 mailtext, orders, paynotices, pools, settings, stripeapi, stripelink,
                 surfaces, taxes, vault)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, Customer, InvoiceCopy, Order,  # noqa: E402
                           OutboundMail, Refund, Subscription, WebhookEvent)

out = []
PW = "a fine long passphrase"
GB = 1024
DAY = 86400
HOUR = 3600
SK_TEST = "sk_test_" + "t1A2x3B4c5D6e7F8g9H0iJkL"
SK_LIVE = "sk_live_" + "L1v2E3k4E5y6F7o8R9t0AxEs"
AGREE = {"terms": 1, "privacy": 1, "acceptable-use": 1, "minecraft-eula": "1",
         "start-now": "1"}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def customer(email, *, tester=True):
    async with db.session() as s:
        row = await auth.add_customer(s, email=email, password=PW)
        await s.flush()
        handle = row.username
    user = await auth.find_user(handle)
    if tester:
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


async def cust_of(user):
    async with db.session() as s:
        return (await s.execute(select(Customer).where(Customer.user_id == user["id"]))
                ).scalar_one()


async def main_() -> bool:
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fake = FakeStripe()
    stripeapi.transport = fake.transport

    async def no_sleep(_):
        return None
    stripeapi.sleep = no_sleep
    mail.transport = lambda to, subject, body: None

    async with db.session() as s:
        from app.db.models import Node
        s.add(Node(id="n1", name="n1", fqdn="n1.example.org", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    fake.account(SK_TEST, name="Fox Hosting")
    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    for doc in ("terms", "privacy", "acceptable-use", "refunds"):
        await legal.publish(doc, title=f"The {doc}", body=f"All of the {doc}.", by=owner["id"])
    await settings.write({"orders.countries": "NL", "checkout.open": True,
                          "orders.max_unpaid": 3}, by=owner["id"])
    for code, name, ram, amount in (("nut-1", "Nut", GB, 300), ("oak-2", "Oak", 2 * GB, 600)):
        made = await catalogue.create_plan({"code": code, "name": name, "ram_mb": ram,
                                            "disk_gb": 5})
        await catalogue.set_price(made["id"], currency="eur", term="month",
                                  amount_minor=amount)
    await pools.set_split("n1", total_mb=64 * GB, system_mb=4 * GB, headroom_mb=4 * GB,
                          house_mb=8 * GB)
    world = fake.worlds["test"]
    events = world.events

    async def tell(notices, mode="test"):
        """Deliver Stripe's notices and apply them."""
        for event in notices if isinstance(notices, list) else [notices]:
            body, sig = fake.signed(mode, event, at=time.time())
            await paynotices.receive(mode, body, sig)
        for _ in range(6):
            if not any((await paynotices.drain()).values()):
                break

    def asked(path, mode="test", method=None):
        return [r for r in fake.requests if r["path"] == path and r["mode"] == mode
                and (method is None or r["method"] == method)]

    async def place(user, *, country="NL", plan="nut-1"):
        body = {"plan": plan, "term": "month", "currency": "eur"}
        q = await orders.quote(user, body)
        placed = await orders.place(user, {**body, "country": country, "agree": dict(AGREE),
                                           "expect": {"first_minor": q["first_minor"]}})
        return placed["order"]["number"]

    async def buy(user, *, mode="test", country="NL", plan="nut-1", **paid):
        """An order placed and paid on Stripe's page with these details."""
        number = await place(user, country=country, plan=plan)
        await tell(fake.pay(mode, fake.page(mode, number)["id"], **paid), mode)
        async with db.session() as s:
            order = (await s.execute(select(Order).where(Order.number == number))
                     ).scalar_one()
            sub = (await s.execute(select(Subscription).where(
                Subscription.order_id == order.id))).scalars().first()
        return {"number": number, "order": order, "sub": sub, "user": user}

    async def free_sold():
        return (await pools.overview())[0]["pools"][pools.COMMERCIAL]["free_mb"]

    # --- 1. Stripe Tax's setup, read at Connect -----------------------------------------------
    await stripelink.connect("test", by=owner["id"])
    state = await taxes.known("test")
    check("Connect reads Stripe Tax's setup too: a new account has no head office, so it is "
          "not set up, and has no registration",
          state is not None and state["status"] == "pending"
          and state["missing"] == ["head_office"] and state["registrations"] == []
          and state["error"] == "" and asked("/v1/tax/settings")
          and asked("/v1/tax/registrations"), state)
    check("...what was read is not counted as business done with that account",
          await stripelink._business("test") == 0)
    check("with tax collection off (as it starts) test mode takes orders, and nothing about "
          "tax is in the way", await orders.missing("test") == [],
          await orders.missing("test"))
    await settings.write({"tax.collect": True}, by=owner["id"])
    missing = await orders.missing("test")
    check("with it on, test mode takes no order: Stripe Tax is not set up (Stripe still "
          "needs the head office) and has no registration",
          any("Stripe Tax is not set up in test mode" in m and "head office" in m
              for m in missing)
          and any("no active registration in test mode" in m for m in missing), missing)
    shopper = await customer("ann@example.org")
    shop = await orders.offer(shopper)
    check("...and a tester finds the shop closed", not shop["open"] and shop["why"] == "closed",
          shop)

    n_reads = len(asked("/v1/tax/settings"))
    await tell(fake.tax_ready("test", "NL", (("NL", "oss_union"),)))
    state = await taxes.known("test")
    check("set up in Stripe's dashboard: Stripe's notice has it read again, with the head "
          "office and the registration", state["status"] == "active"
          and state["head_office"] == "NL"
          and state["registrations"] == [{"country": "NL", "type": "oss_union", "scheme": ""}]
          and len(asked("/v1/tax/settings")) == n_reads + 1, state)
    check("...and test mode takes orders again", await orders.missing("test") == [],
          await orders.missing("test"))
    await settings.write({"tax.country": "DE"}, by=owner["id"])
    missing = await orders.missing("test")
    check("a head office in another country than the one the business is set as registered "
          "in is in the way, and both are named",
          any("head office in test mode is in NL" in m and "registered in DE" in m
              for m in missing), missing)
    await settings.write({"tax.country": "NL"}, by=owner["id"])
    check("...the same country, and it is not", await orders.missing("test") == [],
          await orders.missing("test"))

    # What the registrations cover: a note, never in the way.
    await settings.write({"orders.countries": "NL, DE, US"}, by=owner["id"])
    ready = await orders.readiness()
    check("a country sold to that no registration covers is said beside the list (the EU's "
          "one-stop shop covers Germany, nothing covers the US), and is in nobody's way",
          ready["test"] == [] and len(ready["notes"]["test"]) == 1
          and "covers US:" in ready["notes"]["test"][0], ready)
    await tell(fake.tax_ready("test", "NL", (("NL", "standard"),)))
    ready = await orders.readiness()
    check("...a plain Dutch registration covers only the Netherlands",
          ready["test"] == [] and "covers DE, US:" in ready["notes"]["test"][0], ready)
    await tell(fake.tax_ready("test", "NL", (("NL", "standard"),), scheme="small_seller"))
    ready = await orders.readiness()
    check("...one under the EU's small-seller scheme covers the whole EU",
          "covers US:" in ready["notes"]["test"][0], ready)
    check("covers() follows the same rules for a non-EU seller in the one-stop shop",
          taxes.covers([{"country": "FR", "type": "oss_non_union", "scheme": ""}], "IT")
          and not taxes.covers([{"country": "FR", "type": "oss_non_union", "scheme": ""}],
                               "GB")
          and taxes.covers([{"country": "GB", "type": "standard", "scheme": ""}], "GB"))
    await tell(fake.tax_ready("test", "NL", (("NL", "oss_union"), ("US", "state_sales_tax"))))
    reg = next(r for r in world.of("registrations").values() if r["country"] == "US")
    await stripeapi.post("test", f"/v1/tax/registrations/{reg['id']}", {"expires_at": "now"},
                         once="expire-us")
    state = await taxes.read("test")
    check("an expired registration is not counted", [r["country"] for r in
                                                     state["registrations"]] == ["NL"], state)
    await tell(fake.tax_ready("test", "NL", (("NL", "oss_union"),)))
    await settings.write({"orders.countries": "NL, DE"}, by=owner["id"])
    check("...and with every country covered there is nothing to say",
          (await orders.readiness())["notes"]["test"] == [])

    # Four ways of not knowing.
    await stripelink.forget("test", "tax")
    missing = await orders.missing("test")
    check("never read (an install that was connected before this version): in the way, "
          "with what to press", any("has not been read in test mode" in m for m in missing),
          missing)
    await taxes.read("test")
    fake.restrict(SK_TEST, "account:read", "webhook_endpoints:read")
    state = await taxes.read("test")
    fake.allowed.pop(SK_TEST)
    missing = await orders.missing("test")
    check("a key that may not read Stripe Tax's settings: kept as such, and in the way "
          "while tax is collected, saying what to allow",
          state["error"] == "forbidden" and any("may not read Stripe Tax" in m
                                                 for m in missing), (state, missing))
    fake.fail(400, times=1, only="/v1/tax/", message="Stripe Tax is not available here.")
    state = await taxes.read("test")
    missing = await orders.missing("test")
    check("an account without Stripe Tax: Stripe's refusal is kept and said",
          state["error"] == "invalid"
          and any("would not show its tax settings" in m for m in missing), (state, missing))
    await taxes.read("test")
    before = await taxes.known("test")
    fake.fail(503, times=stripeapi.TRIES, only="/v1/tax/")
    r = None
    try:
        await taxes.read("test")
    except stripeapi.StripeError as e:
        r = e.kind
    check("Stripe that cannot be reached changes nothing that was read",
          r == "stripe_down" and await taxes.known("test") == before, r)
    fake.fail(503, times=stripeapi.TRIES, only="/v1/tax/")
    got = await stripelink.check("test")
    check("...and \"Ask Stripe again\" still reads the account, saying the tax setup "
          "could not be read", got["account"] is not None
          and "Stripe Tax's settings could not be read" in got["note"], got)
    await taxes.read("test")

    # Once a day, by itself.
    stamp = (await taxes.known("test"))["checked_at"]
    n_reads = len(asked("/v1/tax/settings"))
    await taxes.sweep(stamp + 2 * HOUR)
    quiet = len(asked("/v1/tax/settings")) == n_reads
    await taxes.sweep(stamp + DAY + 60)
    check("the setup is read again by itself once it is a day old, and not before",
          quiet and len(asked("/v1/tax/settings")) == n_reads + 1
          and (await taxes.known("test"))["checked_at"] == stamp + DAY + 60)
    check("...and never for a mode that is not connected",
          await taxes.known("live") is None and not asked("/v1/tax/settings", mode="live"))
    check("...from the billing sweep, which calls it", "taxes.sweep" in
          open(billing.__file__).read())

    # An install that asks for fewer kinds of notice than it acts on.
    endpoint = await stripelink.ref("test", "webhook_endpoint")
    await stripelink.remember("test", "webhook_endpoint", endpoint["stripe_id"],
                              detail={**endpoint["detail"],
                                      "kinds": len(stripelink.EVENTS) - 1})
    world.endpoints[endpoint["stripe_id"]]["enabled_events"].remove("tax.settings.updated")
    missing = await orders.missing("test")
    check("an address registered by an older version (fewer kinds of notice) is in the way "
          "with \"press Connect again\"", any("press Connect again" in m for m in missing),
          missing)
    await stripelink.connect("test", by=owner["id"])
    theirs = world.endpoints[endpoint["stripe_id"]]
    check("...Connect brings the list up to date at Stripe, Stripe Tax's notice with it",
          await orders.missing("test") == []
          and "tax.settings.updated" in theirs["enabled_events"], theirs["enabled_events"])
    endpoint = await stripelink.ref("test", "webhook_endpoint")
    await stripelink.remember("test", "webhook_endpoint", endpoint["stripe_id"],
                              detail={**endpoint["detail"], "kinds": 3})
    await stripelink.connect("test", by=owner["id"])
    check("...and when Stripe's list was right already, only our note of it is brought "
          "up to date", await orders.missing("test") == [], await orders.missing("test"))

    # --- 2. the billing country a payment came with ---------------------------------------------
    T0 = time.time()
    bea = await customer("bea@example.org")
    got = await buy(bea, billing="NL", tax=52)
    check("a payment from the country the customer said is kept with its billing country",
          got["order"].state == "paid" and got["order"].billing_country == "NL"
          and got["order"].tax_minor == 52, got["order"].state)
    cid = await customer("cid@example.org")
    got = await buy(cid, billing="DE")
    view = (await orders.listing())["orders"][0]
    check("one from another country that is sold to is kept too, and the owner's list says "
          "where it was billed and what the customer said",
          got["order"].state == "paid" and view["billing_country"] == "DE"
          and view["country"] == "NL" and not view["needs_you"], view)

    dot = await customer("dot@example.org")
    free0 = await free_sold()
    n_mail = len(await mails("order_country"))
    got = await buy(dot, billing="US")
    order = await row(Order, got["order"].id)
    sub = await row(Subscription, got["sub"].id)
    theirs_sub = world.of("subscriptions")[sub.stripe_subscription_id]
    notes = [n for n in world.of("credit_notes").values()
             if n["invoice"] == order.stripe_invoice_id]
    check("one from a country not sold to is refunded in full: ended at Stripe and the whole "
          "invoice credited, saying why", order.state == "refunded"
          and theirs_sub["status"] == "canceled" and len(notes) == 1
          and notes[0]["refund_amount"] == 300 and "do not sell to US" in notes[0]["memo"],
          (order.state, notes))
    async with db.session() as s:
        rooms = (await s.execute(select(Allowance).where(
            Allowance.user_id == dot["id"], Allowance.revoked_at.is_(None)))).scalars().all()
    check("...its room went back and nobody holds any: no server can be made",
          await free_sold() == free0 and rooms == [] and order.allowance_id is None
          and sub.status == "cancelled", (free0, await free_sold(), rooms))
    sent = await mails("order_country", "dot@example.org")
    check("...its customer is told by mail, naming the country and the order",
          len(await mails("order_country")) == n_mail + 1 and "US" in sent[0][2]
          and got["number"] in sent[0][1], sent)
    seen = await orders.get(dot, got["number"])
    check("...and on the order itself", seen["state"] == "refunded"
          and seen["refused_country"] == "US", seen)
    told = await audits("orders.alert", ok=False)
    listed = [o for o in (await orders.listing())["orders"] if o["number"] == got["number"]]
    check("...and the owner, in the log and on the order's line in the list",
          any(got["number"] in a and "US" in a and "not sold to" in a for a in told)
          and listed[0]["note"] == f"{taxes.REFUSED} (US)"
          and listed[0]["refused_country"] == "US", (told[-1:], listed))
    check("...a refused order is not mistaken for one that could not be set up",
          not (await mails("order_failed", "dot@example.org")))

    eli = await customer("eli@example.org")
    number = await place(eli, country="DE")
    await settings.write({"orders.countries": "NL"}, by=owner["id"])
    await tell(fake.pay("test", fake.page("test", number)["id"], billing="DE"))
    order = (await orders.get(eli, number))
    check("a payment from the country the customer said is kept even if that country was "
          "taken off the list after the order (it was sold to then)",
          order["state"] == "paid" and order["billing_country"] == "DE", order)
    await settings.write({"orders.countries": "NL, DE"}, by=owner["id"])
    fin = await customer("fin@example.org")
    got = await buy(fin)
    check("a payment page that carries no billing address refuses nothing",
          got["order"].state == "paid" and got["order"].billing_country is None)

    # --- 3. a business's tax number --------------------------------------------------------------
    gil = await customer("gil@example.org")
    got = await buy(gil, billing="DE", country="DE", name="Acme  GmbH", vat="DE123456789",
                    tax=0, reason="reverse_charge")
    theirs_cus = got["order"] and world.of("subscriptions")[
        got["sub"].stripe_subscription_id]["customer"]
    await tell(fake.customer_changed("test", theirs_cus))
    c = await cust_of(gil)
    check("Stripe's page changed the customer: their billing country, name and tax number "
          "are copied, and Stripe's check of it is still running",
          c.country == "DE" and c.legal_name == "Acme GmbH" and c.vat_id == "DE123456789"
          and c.vat_type == "eu_vat" and c.vat_state == "pending"
          and c.vat_verified_at is None, (c.country, c.legal_name, c.vat_id, c.vat_state))
    check("...the street address is not copied", c.address in ({}, None), c.address)
    rows = {c_["email"]: c_ for c_ in await allowances.customers()}
    check("...and the owner's customer list shows a business, with its number",
          rows["gil@example.org"]["tax"]["business"] is True
          and rows["gil@example.org"]["tax"]["vat_id"] == "DE123456789",
          rows["gil@example.org"]["tax"])
    await billing.settle(got["sub"].id)
    async with db.session() as s:
        copy = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.subscription_id == got["sub"].id))).scalar_one()
    check("the invoice copy keeps why it carries no tax: reverse charge",
          copy.tax_minor == 0 and copy.tax_note == "reverse_charge"
          and copy.total_minor == 300, (copy.tax_minor, copy.tax_note))
    check("...a reverse charge with prices shown before tax raises no alarm on the order",
          (await row(Order, got["order"].id)).note == "")
    bills = await billing.invoices(gil)
    check("...and the customer's invoice list carries the reason",
          bills and bills[0]["tax_note"] == "reverse_charge", bills)
    mine = [x for x in await billing.mine(gil) if x["order"] == got["number"]][0]
    check("a business is not offered the consumer's withdrawal", mine["withdraw"] is None,
          mine.get("withdraw"))
    tid = next(t["id"] for t in world.of("tax_ids").values()
               if t["value"] == "DE123456789")
    await tell(fake.tax_id_checked("test", tid, "verified"))
    c = await cust_of(gil)
    check("Stripe's check says valid: kept, with when", c.vat_state == "verified"
          and c.vat_verified_at is not None, c.vat_state)
    n_alerts = len(await audits("tax.alert"))
    await tell(fake.tax_id_checked("test", tid, "unverified"))
    await tell(fake.customer_changed("test", theirs_cus))       # read again, unchanged
    c = await cust_of(gil)
    told = await audits("tax.alert", ok=False)
    check("found not valid: kept, and the owner is told once, naming the number and the "
          "customer, and what it means", c.vat_state == "unverified"
          and len(told) == n_alerts + 1 and "DE123456789" in told[-1]
          and "gil@example.org" in told[-1] and "reverse charge" in told[-1], told[-1:])
    second = fake.tax_id("test", theirs_cus, "DE987654321", status="verified")
    await tell(second)
    c = await cust_of(gil)
    check("a second number that Stripe found valid stands for the customer instead",
          c.vat_id == "DE987654321" and c.vat_state == "verified", c.vat_id)
    await tell(fake.tax_id_removed("test", second["data"]["object"]["id"]))
    await tell(fake.tax_id_removed("test", tid))
    c = await cust_of(gil)
    mine = [x for x in await billing.mine(gil) if x["order"] == got["number"]][0]
    check("both taken away at Stripe: the account is a consumer's again, and is offered "
          "the withdrawal", c.vat_id is None and c.vat_state is None
          and c.vat_type is None and mine["withdraw"] is not None, (c.vat_id, mine["withdraw"]))
    await tell(fake.customer_changed("test", theirs_cus, country="AT"))
    c = await cust_of(gil)
    check("a billing address changed at Stripe later moves the country here too",
          c.country == "AT", c.country)
    first = fake.tax_id("test", theirs_cus, "ATU12345678", status="verified")
    await tell(first)
    was = (await cust_of(gil)).vat_verified_at
    world.of("tax_ids").pop(first["data"]["object"]["id"])
    fake.tax_id("test", theirs_cus, "ATU87654321", status="pending")
    await tell(fake.customer_changed("test", theirs_cus))
    c = await cust_of(gil)
    check("a number that replaces a checked one does not inherit its check",
          was is not None and c.vat_id == "ATU87654321" and c.vat_state == "pending"
          and c.vat_verified_at is None, (was, c.vat_id, c.vat_verified_at))
    for t in [t for t in world.of("tax_ids").values() if t["customer"] == theirs_cus]:
        await tell(fake.tax_id_removed("test", t["id"]))
    stranger = fake._made(world, "customers", "cus_", {"object": "customer", "email": None,
                                                         "name": None, "address": None,
                                                         "metadata": {}})
    event = fake.tax_id("test", stranger["id"], "FR12345678901")
    await tell(event)
    async with db.session() as s:
        kept = (await s.execute(select(WebhookEvent).where(
            WebhookEvent.event_id == event["id"]))).scalar_one()
    check("a tax number of a customer not made here is put aside",
          kept.state == "ignored", kept.state)
    rows = {c_["email"]: c_ for c_ in await allowances.customers()}
    check("the owner's customer list says where each is billed and a business's number "
          "with its check", rows["cid@example.org"]["tax"]["country"] == "DE"
          and rows["gil@example.org"]["tax"]["business"] is False
          and rows["gil@example.org"]["tax"]["country"] == "AT"
          and rows["bea@example.org"]["tax"]["vat_id"] is None, rows["gil@example.org"])

    # --- 4. what is charged, with and without tax in the price ------------------------------------
    hal = await customer("hal@example.org")
    got = await buy(hal, billing="NL", tax=63)
    check("prices before tax: Stripe adds the tax and the whole is what was charged",
          got["order"].paid_minor == 363 and got["order"].tax_minor == 63
          and not got["order"].tax_inclusive and got["order"].note == "")
    await settings.write({"tax.inclusive": True}, by=owner["id"])
    ivy = await customer("ivy@example.org")
    got = await buy(ivy, billing="NL", tax=52)
    await billing.settle(got["sub"].id)
    async with db.session() as s:
        copy = (await s.execute(select(InvoiceCopy).where(
            InvoiceCopy.subscription_id == got["sub"].id))).scalar_one()
    check("prices with tax in them: the price is what was charged, the tax inside it",
          got["order"].paid_minor == 300 and got["order"].tax_minor == 52
          and got["order"].tax_inclusive and got["order"].note == ""
          and copy.before_tax_minor == 248 and copy.tax_note == "", copy.before_tax_minor)
    price = asked("/v1/prices")[-1]["params"]
    check("...from a copy of the price at Stripe that says the tax is in it",
          price["tax_behavior"] == "inclusive", price)
    jo = await customer("jo@example.org")
    got = await buy(jo, billing="DE", country="NL", vat="DE111222333", tax=0,
                    reason="reverse_charge")
    check("a business under the reverse charge pays that same price, with no tax on it, and "
          "no alarm is raised (Stripe keeps the total, as the design expected)",
          got["order"].paid_minor == 300 and got["order"].tax_minor == 0
          and got["order"].note == "", (got["order"].paid_minor, got["order"].note))
    await settings.write({"tax.inclusive": False}, by=owner["id"])
    check("Stripe's own reasons are kept, plain rates left out",
          taxes.note_of({"total_taxes": [{"taxability_reason": "standard_rated"},
                                         {"taxability_reason": "not_collecting"},
                                         {"taxability_reason": "not_collecting"},
                                         {"taxability_reason": "reverse_charge"}]})
          == "not_collecting,reverse_charge"
          and taxes.note_of({"total_taxes": []}) == "" and taxes.note_of({}) == "")

    # --- 5. live selling ---------------------------------------------------------------------------
    fake.account(SK_LIVE, name="Fox Hosting")
    await vault.put("stripe.secret.live", SK_LIVE, by=owner["id"])
    await stripelink.connect("live", by=owner["id"])
    await settings.write({"stripe.publishable.live": "pk_live_" + "m1N2b3V4c5X6z7L8k9J0hGfD",
                          "stripe.mode": "live", "tax.country": "",
                          "business.name": "Fox Hosting",
                          "business.address": "1 Fox Lane, 1000 AA Amsterdam, Netherlands",
                          "business.email": "hello@fox.example.org"}, by=owner["id"])
    ready = await orders.readiness()
    check("live mode: the old \"not in this version\" lock is gone; what is in the way is "
          "the business's tax country, not set yet",
          not any("not switched on" in m for m in ready["live"])
          and any("registered in for tax is not set" in m for m in ready["live"]), ready)
    kay = await customer("kay@example.org", tester=False)
    shop = await orders.offer(kay)
    check("...so an ordinary customer finds the shop closed", not shop["open"], shop)
    await settings.write({"tax.country": "NL"}, by=owner["id"])
    ready = await orders.readiness()
    check("set: now Stripe Tax's live setup is what is in the way (tax is collected)",
          any("Stripe Tax is not set up in live mode" in m for m in ready["live"])
          and not any("tax is not set" in m for m in ready["live"]), ready["live"])
    await tell(fake.tax_ready("live", "NL", (("NL", "oss_union"),)), "live")
    ready = await orders.readiness()
    shop = await orders.offer(kay)
    check("...set up in Stripe's live dashboard: live mode takes orders, and an ordinary "
          "customer can order, in live mode", ready["live"] == [] and shop["open"]
          and shop["test"] is False, (ready["live"], shop.get("why")))
    got = await buy(kay, mode="live", billing="NL", tax=52)
    check("...a live order is paid with live money and kept as live",
          got["order"].mode == "live" and got["order"].state == "paid"
          and fake.page("live", got["number"])["id"].startswith("cs_live_"))
    await settings.write({"tax.collect": False}, by=owner["id"])
    ready = await orders.readiness()
    check("live with tax collection off takes orders, saying that no tax is charged",
          ready["live"] == [] and any("no tax is charged" in m
                                      for m in ready["notes"]["live"]), ready)
    await settings.write({"tax.collect": True, "stripe.mode": "test"}, by=owner["id"])

    # --- 6. over HTTP -----------------------------------------------------------------------------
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
        await access.enable("chief", access.code_at(setup["secret"], time.time()))
        chief = await auth.find_user("chief")
        cfg = await sign_in(chief, "config")
        s_, got_ = await call("GET", "/api/config/payments", "config", cfg)
        modes = {m["mode"]: m for m in got_.get("modes", [])}
        check("the owner's Payments page shows Stripe Tax's setup per mode, and what is "
              "in the way and worth knowing", s_ == 200
              and modes["test"]["tax"]["status"] == "active"
              and modes["live"]["tax"]["registrations"][0]["country"] == "NL"
              and "notes" in got_["orders"], (s_, got_.get("orders")))
        s_, got_ = await call("GET", "/api/config/customers", "config", cfg)
        rows = {c_["email"]: c_ for c_ in got_.get("customers", [])}
        check("...the customer list carries who each is for tax",
              s_ == 200 and rows["cid@example.org"]["tax"]["country"] == "DE", s_)
        s_, got_ = await call("GET", "/api/config/orders", "config", cfg)
        mine_ = [o for o in got_.get("orders", []) if o["email"] == "dot@example.org"]
        check("...and the order list, the refused order with its country",
              s_ == 200 and mine_ and mine_[0]["refused_country"] == "US", mine_)
        c_dot = await sign_in(dot, "console")
        refused_no = [o for o in (await orders.mine(dot))][0]["number"]
        s_, got_ = await call("GET", f"/api/console/orders/{refused_no}", "console", c_dot)
        seen = json.dumps(got_)
        check("the customer reads their refused order with why",
              s_ == 200 and got_["order"]["refused_country"] == "US", (s_, got_))
        c_ivy = await sign_in(ivy, "console")
        s_, got_ = await call("GET", "/api/console/billing/invoices", "console", c_ivy)
        seen += json.dumps(got_)
        check("...and their invoices over HTTP", s_ == 200, s_)
        check("...with no Stripe id in any of it",
              not any(w in seen for w in ("sub_", "cus_", "in_1", "txi_", "taxreg_",
                                          "acct_", "stripe.com")), seen[:300])
        seen = [await call(m, p, door, c, b) for m, p, door, c, b in (
            ("GET", "/api/config/payments", "console", c_dot, None),
            ("GET", "/api/config/customers", "config", None, None))]
        check("...and none of the owner's pages is seen by a customer or signed out",
              all(s in (401, 403, 404) for s, _b in seen), seen)

    # --- 7. words and what nobody should see -----------------------------------------------------
    check("the refused order's mail is a text the owner can change, and must keep the "
          "country and the order in it",
          "order_country" in mailtext.LABELS
          and mailtext.FIELDS["order_country"][0] == ("order", "country"))
    helps = {s_.key: s_.help for s_ in settings._SPECS}
    check("the tax settings say what each does: live waits for the country; with tax in "
          "the price a reverse-charged business pays the same",
          "nothing can be sold live" in helps["tax.country"]
          and "reverse charge" in helps["tax.inclusive"]
          and "Stripe Tax" in helps["tax.collect"])
    async with db.session() as s:
        letters = [m.subject + m.body for m in (await s.execute(select(OutboundMail))
                                                ).scalars().all()]
        logged = [a.detail for a in (await s.execute(select(AuditEntry))).scalars().all()]
    seen = "\n".join(letters)
    check("no Stripe id or key is in any mail",
          not any(w in seen for w in ("sub_", "cus_", "in_1", "txi_", "cn_", "sk_test",
                                      "sk_live", "whsec_")), seen[:300])
    check("no key is in the owner's log",
          not any("sk_test" in a or "sk_live" in a or "whsec_" in a for a in logged))
    del T0
    return all(out)


if __name__ == "__main__":
    ok = asyncio.run(main_())
    print(f"\n{sum(out)}/{len(out)} checks passed")
    sys.exit(0 if ok else 1)
