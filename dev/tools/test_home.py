#!/usr/bin/env python3
"""The home page: what is for sale, read live, for anybody.

What must hold (app/storefront.py, orders.window, the routes in app/main.py):

  * the plans on offer and their prices are read from config as they are
    now: a plan edited, hidden or priced at config is on the page within a
    few seconds, with no deploy; a plan with no price, a hidden plan and a
    retired price are not shown;
  * "sold out" follows the room left for selling, and says nothing more
    than whether a plan fits;
  * when nothing can be ordered the page still shows the plans and says
    only "maintenance" or "closed": never the owner's list of what is in the
    way; while the shop is on Stripe's test mode it says so;
  * live selling also waits for the business's name, postal address and
    email, which the page shows under About us with its numbers;
  * the legal documents: the current version of each published one, and
    nothing that was never published;
  * the owner's announcements for home, and maintenance;
  * all of it at the home address only, to anybody, with nothing of
    Stripe's, no ids, nobody's holdings and no capacity figure in it; and
    home serves its own page, which loads no sign-in.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_home.py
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

from _fakestripe import FakeStripe  # noqa: E402
from app import (access, auth, catalogue, db, legal, mail, notices, orders,  # noqa: E402
                 pools, settings, storefront, stripeapi, stripelink, vault)
from app import main  # noqa: E402
from app.db.models import Node, Region  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024
SK_TEST = "sk_test_" + "t1A2x3B4c5D6e7F8g9H0iJkL"
SK_LIVE = "sk_live_" + "L1v2E3k4E5y6F7o8R9t0AxEs"
TOP_KEYS = {"brand", "open", "why", "test", "plans", "countries", "regions", "tax",
            "tax_inclusive", "legal", "business", "notices", "console"}
PLAN_KEYS = {"code", "name", "blurb", "ram_mb", "cpu_pct", "disk_gb", "backup_slots",
             "max_databases", "prices", "in_stock"}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def main_() -> bool:
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fake = FakeStripe()
    stripeapi.transport = fake.transport

    async def no_sleep(_):
        return None
    stripeapi.sleep = no_sleep
    mail.transport = lambda to, subject, body: None

    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    async with db.session() as s:
        s.add(Region(code="nl-ams", name="Amsterdam"))
        await s.flush()
        s.add(Node(id="n1", name="n1", fqdn="n1.example.org", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online", region="nl-ams"))

    async def fresh():
        storefront.forget()
        notices.forget()
        settings.forget()
        return await storefront.page()

    # --- 1. an install with nothing set up ------------------------------------------------------
    page = await fresh()
    check("an install with nothing set up: no plans, closed, and the page says only that",
          page["plans"] == [] and page["open"] is False and page["why"] == "closed"
          and page["legal"] == [] and page["countries"] == [], page)
    check("...the brand is the name mail goes out under, and Order leads to the console's "
          "address from the settings", page["brand"] == "Fox Hosting"
          and page["console"] == "https://console.shop.example.org", page)
    check("...and nothing but what the page shows is in the answer",
          set(page) == TOP_KEYS, sorted(set(page) ^ TOP_KEYS))

    # --- 2. plans and prices, live from config --------------------------------------------------
    nut = await catalogue.create_plan({"code": "nut-1", "name": "Nut", "ram_mb": GB,
                                       "disk_gb": 5, "blurb": "For a few friends."})
    oak = await catalogue.create_plan({"code": "oak-4", "name": "Oak", "ram_mb": 4 * GB,
                                       "disk_gb": 20})
    page = await fresh()
    check("a plan with no price is not on offer, so not shown", page["plans"] == [], page)
    p_nut = await catalogue.set_price(nut["id"], currency="eur", term="month", amount_minor=300)
    await catalogue.set_price(nut["id"], currency="eur", term="year", amount_minor=3000)
    await catalogue.set_price(oak["id"], currency="eur", term="month", amount_minor=1200)
    await catalogue.set_price(oak["id"], currency="usd", term="month", amount_minor=1300)
    page = await fresh()
    names = [p["name"] for p in page["plans"]]
    nut_shown = next(p for p in page["plans"] if p["code"] == "nut-1")
    check("priced plans are shown in order, with every price on offer",
          names == ["Nut", "Oak"] and nut_shown["blurb"] == "For a few friends."
          and sorted((x["term"], x["amount_minor"]) for x in nut_shown["prices"])
          == [("month", 300), ("year", 3000)], page["plans"])
    check("...each plan carries what the page shows and nothing else: no id, no holders, "
          "nothing of Stripe's, no old prices",
          all(set(p) == PLAN_KEYS for p in page["plans"])
          and all(set(x) == {"currency", "term", "amount_minor", "decimals"}
                  for p in page["plans"] for x in p["prices"]), page["plans"])

    before = await storefront.page()
    await catalogue.update_plan(nut["id"], {"name": "Nutshell"})
    check("the answer is kept a few seconds: the same answer right after an edit",
          await storefront.page() is before
          and before["plans"][0]["name"] == "Nut")
    real = storefront.time.monotonic
    storefront.time.monotonic = lambda: real() + storefront.CACHE_SECONDS + 1
    try:
        later = await storefront.page()
    finally:
        storefront.time.monotonic = real
    check("...and a few seconds later the plan edited at config is on the page, with no "
          "deploy", later["plans"][0]["name"] == "Nutshell", later["plans"][0])
    await catalogue.retire_price(p_nut["price"]["id"])
    await catalogue.update_plan(oak["id"], {"active": False})
    page = await fresh()
    check("a retired price and a hidden plan are gone from the page",
          [p["code"] for p in page["plans"]] == ["nut-1"]
          and [x["term"] for x in page["plans"][0]["prices"]] == ["year"], page["plans"])
    await catalogue.update_plan(oak["id"], {"active": True})

    # --- 3. sold out ------------------------------------------------------------------------------
    page = await fresh()
    check("with no machine set aside for selling, everything is sold out",
          all(p["in_stock"] is False for p in page["plans"]) and page["regions"] == [],
          page["plans"])
    await pools.set_split("n1", total_mb=12 * GB, system_mb=2 * GB, headroom_mb=2 * GB,
                          house_mb=5 * GB)
    page = await fresh()
    stock = {p["code"]: p["in_stock"] for p in page["plans"]}
    check("with 3 GB set aside: a 1 GB plan is in stock, a 4 GB plan is sold out",
          stock == {"nut-1": True, "oak-4": False}, stock)
    check("...the machine's region is named, and no memory figure is in the answer",
          page["regions"] == ["Amsterdam"]
          and "free_mb" not in json.dumps(page) and "3072" not in json.dumps(page), page)

    # --- 4. open or closed ------------------------------------------------------------------------
    fake.account(SK_TEST, name="Fox Hosting")
    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    await stripelink.connect("test", by=owner["id"])
    for doc in ("terms", "privacy", "acceptable-use"):
        await legal.publish(doc, title=f"The {doc}", body=f"All of the {doc}.", by=owner["id"])
    await settings.write({"orders.countries": "NL, DE, BE"}, by=owner["id"])
    page = await fresh()
    check("checkout switched off: closed, and the plans are still shown",
          page["open"] is False and page["why"] == "closed" and len(page["plans"]) == 2, page)
    await settings.write({"checkout.open": True}, by=owner["id"])
    page = await fresh()
    check("everything in place on Stripe's test mode: open, and the page knows it is the "
          "test mode", page["open"] is True and page["why"] == "" and page["test"] is True,
          page)
    check("...the countries sold to are listed", page["countries"] == ["NL", "DE", "BE"],
          page["countries"])
    await settings.write({"maintenance.on": True, "maintenance.message": "Back at noon."},
                         by=owner["id"])
    page = await fresh()
    check("maintenance: closed for maintenance, with the owner's banner",
          page["open"] is False and page["why"] == "maintenance"
          and page["notices"]["maintenance"] == {"on": True, "message": "Back at noon."}, page)
    await settings.write({"maintenance.on": False}, by=owner["id"])

    # --- 5. live, and who sells -------------------------------------------------------------------
    fake.account(SK_LIVE, name="Fox Hosting")
    await vault.put("stripe.secret.live", SK_LIVE, by=owner["id"])
    await stripelink.connect("live", by=owner["id"])
    await settings.write({"stripe.publishable.live": "pk_live_" + "m1N2b3V4c5X6z7L8k9J0hGfD",
                          "stripe.mode": "live", "tax.country": "NL"}, by=owner["id"])
    ready = await orders.readiness()
    blocking = [m for m in ready["live"] if "The business's" in m]
    check("live: the business's name, postal address and email are in the way, named "
          "together, and nothing else is", ready["live"] == blocking and len(blocking) == 1
          and "name and postal address and email address are not set" in blocking[0]
          and "Selling, The business" in blocking[0], ready["live"])
    check("...test mode never asks for them", not any("The business's" in m
                                                      for m in ready["test"]), ready["test"])
    page = await fresh()
    check("...so the home page says closed, and not why", page["open"] is False
          and page["why"] == "closed" and page["test"] is False
          and "business" not in json.dumps({k: page[k] for k in ("why", "open")}), page)
    await settings.write({"business.name": "Fox Hosting B.V.",
                          "business.address": "1 Fox Lane, 1000 AA Amsterdam, Netherlands"},
                         by=owner["id"])
    ready = await orders.readiness()
    check("with the name and address set, the email alone is named",
          any("business's email address is not set" in m and "until it is." in m
              for m in ready["live"]), ready["live"])
    await settings.write({"business.email": "hello@fox.example.org", "business.number": "12345678",
                          "tax.registration": "NL123456789B01"}, by=owner["id"])
    ready = await orders.readiness()
    page = await fresh()
    check("all set: live takes orders, and the home page is open on live",
          ready["live"] == [] and page["open"] is True and page["test"] is False,
          (ready["live"], page["why"]))
    check("About us shows who sells, with the tax number from the Tax settings",
          page["business"] == {"name": "Fox Hosting B.V.",
                               "address": "1 Fox Lane, 1000 AA Amsterdam, Netherlands",
                               "email": "hello@fox.example.org", "number": "12345678",
                               "tax_number": "NL123456789B01"}, page["business"])
    bad = None
    try:
        settings.clean("business.email", "not an address")
    except settings.SettingError as e:
        bad = e.status
    check("...an email address that is not one is refused", bad == 400)
    await settings.write({"tax.collect": False, "tax.inclusive": True}, by=owner["id"])
    page = await fresh()
    check("how tax is shown comes along", page["tax"] is False and page["tax_inclusive"] is True)

    # --- 6. the legal documents -------------------------------------------------------------------
    await legal.publish("terms", title="The terms", body="The terms, second version.",
                        by=owner["id"])
    page = await fresh()
    docs = {d["document"]: (d["version"], d["name"]) for d in page["legal"]}
    check("the published documents are listed at their current version, without their text, "
          "and one never published is not", docs == {
              "terms": (2, "Terms of service"), "privacy": (1, "Privacy policy"),
              "acceptable-use": (1, "Acceptable use policy")}
          and all("body" not in d for d in page["legal"]), page["legal"])
    shown = await storefront.document("terms")
    check("a document reads at its current version, with its text",
          shown and shown["version"] == 2 and shown["body"].strip() == "The terms, second version."
          and shown["name"] == "Terms of service" and shown["published"], shown)
    check("...one never published, and one that is no document, are not there",
          await storefront.document("refunds") is None
          and await storefront.document("../../etc/passwd") is None
          and await storefront.document("") is None)
    for junk in ("a", "b", "c"):
        await storefront.document(junk)
    check("...and a name that is no document is not even kept: what is kept is bounded by "
          "the documents there are", set(storefront._documents) <= set(legal.DOCUMENTS),
          sorted(storefront._documents))

    # --- 7. the owner's announcements -------------------------------------------------------------
    now = time.time()
    await notices.create({"scope": "home", "text": "New plans are coming.", "tone": "info"},
                         now=now)
    await notices.create({"scope": "console", "text": "Only for customers.", "tone": "info"},
                         now=now)
    await notices.create({"scope": "home", "text": "Later.", "tone": "info",
                          "starts": now + 3600}, now=now)
    page = await fresh()
    check("an announcement for home is shown; one for the console and one not started yet "
          "are not", [a["text"] for a in page["notices"]["announcements"]]
          == ["New plans are coming."], page["notices"])

    # --- 8. over HTTP: the home address only, to anybody -------------------------------------
    main._open_state.update(open=True, at=time.monotonic())
    setup = await access.begin_setup("chief", PW)
    await access.enable("chief", access.code_at(setup["secret"], time.time()))
    storefront.forget()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="https://probe") as http:
        async def get(path, door):
            return await http.get(path, headers={"host": HOSTS[door]})

        r = await get("/api/home", "home")
        body = r.json() if r.status_code == 200 else {}
        check("GET /api/home answers at the home address with no session",
              r.status_code == 200 and body.get("open") is True
              and [p["code"] for p in body.get("plans", [])] == ["nut-1", "oak-4"],
              (r.status_code, r.text[:200]))
        text = r.text
        found = [s for s in ("sk_test", "sk_live", "pk_test", "pk_live", "whsec_", "acct_",
                             "price_", "prod_", "cus_", "cs_test", '"id"', "stripe") if s in text]
        check("...and nothing of Stripe's, no key, and no plan or price id, is in it",
              not found, (found, text[:300]))
        r = await get("/api/home/legal/privacy", "home")
        check("a legal document reads at home", r.status_code == 200
              and r.json()["body"].strip() == "All of the privacy.", r.text[:200])
        r = await get("/api/home/legal/refunds", "home")
        check("...one never published is not found", r.status_code == 404, r.status_code)
        elsewhere = [(await get(p, d)).status_code for p in ("/api/home", "/api/home/legal/terms")
                     for d in ("console", "panel", "config", "dash", "support")]
        check("neither exists at any other address", set(elsewhere) == {404}, elsewhere)
        r = await get("/", "home")
        check("home serves its own page, which loads the home page's script and no sign-in",
              r.status_code == 200 and "/static/js/home.js" in r.text
              and "door.js" not in r.text and "auth.js" not in r.text, r.text[:200])
        r = await get("/", "console")
        check("...and the console still serves its own", r.status_code == 200
              and "/static/js/door.js" in r.text)
        r = await get("/api/auth/session", "home")
        check("nobody signs in at home", r.status_code == 404, r.status_code)
        r = await http.post("/api/home", headers={"host": HOSTS["home"]})
        check("the page's data is read, never written", r.status_code in (404, 405),
              r.status_code)

    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    ok = asyncio.run(main_())
    sys.exit(0 if ok else 1)
