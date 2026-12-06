#!/usr/bin/env python3
"""Connecting to Stripe: whose key it is, and the address payment notices come to.

What must hold (app/stripelink.py and its routes in app/main.py):

  * connecting reads the account behind a mode's key and registers ONE
    address for notices at Stripe: the console's, with exactly the kinds
    BlessForge acts on and the API version it reads; the signing secret goes
    from Stripe's answer into the sealed store and nowhere else;
  * it can be run again at any time and changes nothing that is right; it
    repairs what is not (the list of kinds moved on, the secret is gone, the
    address changed, an earlier attempt was cut short) and never leaves two
    addresses of ours at Stripe;
  * test and live are two connections with nothing in common;
  * a key that belongs to another account takes over while nothing has been
    made, and is refused once something has;
  * it is the owner's, at the config address: looking needs the owner,
    asking Stripe needs the session unlocked, connecting needs a fresh code
    of its own; nobody else reaches any of it from anywhere;
  * no key and no signing secret is in a reply, the log or the table.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_stripelink.py
"""
import asyncio
import json
import os
import sys
import time

# Addresses Stripe would accept: it will not send notices to a made-up
# top-level name such as .test.
HOSTS = {"home": "shop.example.org", "console": "console.shop.example.org",
         "panel": "panel.shop.example.org", "config": "config.shop.example.org",
         "dash": "dash.shop.example.org", "support": "support.shop.example.org"}
HOSTS_ARG = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_HOSTS"] = HOSTS_ARG
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
for name in ("MAIL_FROM", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP",
             "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME", "REDIS_URL"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import access, auth, db, stripeapi, stripelink, surfaces, vault  # noqa: E402
from app import main  # noqa: E402
from app.db.models import AuditEntry, StripeRef, User  # noqa: E402

out = []
PW = "a fine long passphrase"

# Made-up keys of the right shapes. None of them was ever issued by anybody.
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
SK_TEST_2 = "sk_test_" + "q9W8e7R6t5Y4u3I2o1P0aSdF"
SK_LIVE = "sk_live_" + "z9Y8x7W6v5U4t3S2r1Q0pOnM"
RK_TEST = "rk_test_" + "m1N2b3V4c5X6z7L8k9J0hGfD"
SECRETS = ("sk_test_", "sk_live_", "rk_test_", "whsec_")


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def err(coro):
    try:
        await coro
    except (stripeapi.StripeError, stripelink.LinkError) as e:
        return e
    return None


def hooks(fake, mode):
    return list(fake.worlds[mode].endpoints.values())


async def refs(mode=None):
    async with db.session() as s:
        rows = (await s.execute(select(StripeRef))).scalars().all()
        return sorted((r.mode, r.kind, r.local_id, r.stripe_id) for r in rows
                      if mode is None or r.mode == mode)


async def main_() -> bool:
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fake = FakeStripe()
    stripeapi.transport = fake.transport

    async def no_sleep(_):
        return None
    stripeapi.sleep = no_sleep

    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    deputy = await auth.create_user(username="deputy", password=PW, role="admin",
                                    must_change=False)
    staff = {role: await auth.create_user(username=f"s-{role}", password=PW, role=role,
                                          staff=True, must_change=False)
             for role in sorted(auth.STAFF_ROLES)}
    async with db.session() as s:
        row = await auth.add_customer(s, email="ann@example.org", password=PW)
        await s.flush()
        handle = row.username
    ann = await auth.find_user(handle)

    # --- 1. what is asked for ---------------------------------------------------------
    kinds = stripelink.EVENTS
    check("the kinds of notice asked for are a fixed list, each named once",
          len(kinds) == len(set(kinds)) == 32
          and all(k == k.lower() and "." in k and " " not in k for k in kinds), len(kinds))
    check("...and not \"everything\": a kind nothing acts on is never sent",
          "*" not in kinds and not any(k.startswith(("payout.", "account.", "issuing"))
                                       for k in kinds))
    check("the address is the console's, one per mode, built from the settings and "
          "not from any request",
          stripelink.hook_url("test") == "https://console.shop.example.org/api/hooks/stripe/test"
          and stripelink.hook_url("live").endswith("/api/hooks/stripe/live"))

    # --- 2. before anything is connected ----------------------------------------------
    st = await stripelink.state()
    check("with nothing saved, both modes read as not connected",
          [(m["mode"], m["key"], m["notice_secret"], m["account"], m["endpoint"])
           for m in st["modes"]] == [("test", False, False, None, None),
                                     ("live", False, False, None, None)], st)
    e = await err(stripelink.connect("test", by=owner["id"]))
    check("connecting without a key is refused, and Stripe is not asked",
          isinstance(e, stripeapi.StripeError) and e.kind == "no_key" and not fake.requests, e)
    e = await err(stripelink.connect("sandbox", by=owner["id"]))
    check("a mode that is neither test nor live is not one",
          isinstance(e, stripelink.LinkError) and e.status == 404)

    # --- 3. connecting -----------------------------------------------------------------
    acct = fake.account(SK_TEST, name="Fox Hosting", country="NL")
    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    done = await stripelink.connect("test", by=owner["id"])
    made = hooks(fake, "test")
    check("connecting reads the account behind the key",
          done["account"] == {**done["account"], "id": acct, "name": "Fox Hosting",
                              "country": "NL", "currency": "eur", "charges": True,
                              "details": True} and done["note"] == "", done["account"])
    check("...and registers one address at Stripe: the console's, for this mode",
          len(made) == 1 and made[0]["url"] == stripelink.hook_url("test")
          and done["endpoint"] == {"ok": True, "did": "registered", "id": made[0]["id"],
                                   "url": made[0]["url"]}, done["endpoint"])
    check("...with exactly the kinds BlessForge acts on, in the API version it reads",
          sorted(made[0]["enabled_events"]) == sorted(kinds)
          and made[0]["api_version"] == stripeapi.VERSION, made[0]["api_version"])
    check("...marked as BlessForge's own, so it can be told from anybody else's",
          made[0]["metadata"] == {"made_by": stripelink.MARK})
    signing = fake.worlds["test"].secrets[made[0]["id"]]
    check("the signing secret Stripe answered with is in the sealed store",
          await vault.use("stripe.webhook.test") == signing)
    kept_rows = json.dumps(await refs())
    check("...and nowhere else: not in what connecting returns, not in the table",
          not any(m in json.dumps(done) for m in SECRETS)
          and not any(m in kept_rows for m in SECRETS))
    check("what Stripe calls the account and the address is remembered, with the mode, "
          "beside Stripe Tax's setup as read (app/taxes.py)",
          await refs() == [("test", "account", "", acct),
                           ("test", "tax", "", "tax_settings"),
                           ("test", "webhook_endpoint", "", made[0]["id"])], await refs())
    st = (await stripelink.state())["modes"]
    check("the state says so: key and secret in place, the account, the address",
          st[0]["key"] and st[0]["notice_secret"] and st[0]["account"]["name"] == "Fox Hosting"
          and st[0]["endpoint"]["id"] == made[0]["id"] and st[0]["endpoint"]["kinds"] == 32
          and st[1]["account"] is None and st[1]["endpoint"] is None, st)

    # --- 4. connecting again -----------------------------------------------------------
    sent = len(fake.requests)
    again = await stripelink.connect("test", by=owner["id"])
    writes = [r for r in fake.requests[sent:] if r["method"] != "GET"]
    check("connecting again when all is right changes nothing at Stripe",
          again["endpoint"]["did"] == "kept" and not writes and len(hooks(fake, "test")) == 1
          and await vault.use("stripe.webhook.test") == signing, writes)

    stripelink.EVENTS = kinds + ("invoice.overdue",)
    moved = await stripelink.connect("test", by=owner["id"])
    check("when the list of kinds has moved on, the same address is brought up to date "
          "and keeps its secret",
          moved["endpoint"]["did"] == "updated" and moved["endpoint"]["id"] == made[0]["id"]
          and "invoice.overdue" in hooks(fake, "test")[0]["enabled_events"]
          and len(hooks(fake, "test")) == 1
          and await vault.use("stripe.webhook.test") == signing, moved["endpoint"])
    stripelink.EVENTS = kinds
    back = await stripelink.connect("test", by=owner["id"])
    check("...and back again", back["endpoint"]["did"] == "updated"
          and sorted(hooks(fake, "test")[0]["enabled_events"]) == sorted(kinds))

    await vault.clear("stripe.webhook.test")
    fresh = await stripelink.connect("test", by=owner["id"])
    now_ = hooks(fake, "test")
    check("with the signing secret gone, a new address is made (a secret is shown only "
          "once) and the old one is taken away: never two",
          fresh["endpoint"]["did"] == "replaced" and len(now_) == 1
          and now_[0]["id"] != made[0]["id"]
          and await vault.use("stripe.webhook.test") == fake.worlds["test"].secrets[now_[0]["id"]]
          and await vault.use("stripe.webhook.test") != signing, fresh["endpoint"])

    del fake.worlds["test"].endpoints[now_[0]["id"]]
    fake.worlds["test"].secrets.clear()
    gone = await stripelink.connect("test", by=owner["id"])
    check("an address deleted in Stripe's dashboard is registered again",
          gone["endpoint"]["did"] == "registered" and len(hooks(fake, "test")) == 1
          and await vault.use("stripe.webhook.test")
          == list(fake.worlds["test"].secrets.values())[0], gone["endpoint"])

    # Somebody else's endpoint on the same account is none of our business.
    theirs = await stripeapi.post("test", "/v1/webhook_endpoints",
                                  {"url": "https://other.example.org/hook",
                                   "enabled_events": ["charge.succeeded"]}, once="theirs-1")
    surfaces.configure(hosts=HOSTS_ARG.replace("console.shop", "play.shop"), serve="all",
                       proxies="")
    moved = await stripelink.connect("test", by=owner["id"])
    urls = sorted(h["url"] for h in hooks(fake, "test"))
    check("when the console's address changes, ours is replaced at the new one and "
          "an endpoint that is not ours is left alone",
          moved["endpoint"]["did"] == "replaced"
          and urls == ["https://other.example.org/hook",
                       "https://play.shop.example.org/api/hooks/stripe/test"], urls)
    surfaces.configure(hosts=HOSTS_ARG, serve="all", proxies="")
    await stripelink.connect("test", by=owner["id"])
    await stripeapi.delete("test", "/v1/webhook_endpoints/" + theirs["id"])

    # --- 5. an attempt cut short ---------------------------------------------------------
    real_put = vault.put

    async def broken_put(name, value, *, by):
        raise vault.VaultError("the database went away")
    await vault.clear("stripe.webhook.test")
    vault.put = broken_put
    e = await err(stripelink.connect("test", by=owner["id"]))
    vault.put = real_put
    check("if the secret cannot be stored, connecting fails and says so",
          isinstance(e, stripelink.LinkError) and e.status == 500
          and await vault.use("stripe.webhook.test") is None, e)
    check("...leaving an address at Stripe whose secret nobody has",
          len(hooks(fake, "test")) == 2)
    mended = await stripelink.connect("test", by=owner["id"])
    left = hooks(fake, "test")
    check("the next attempt clears both away and leaves exactly one, with its secret kept",
          mended["endpoint"]["did"] == "replaced" and len(left) == 1
          and await vault.use("stripe.webhook.test") == fake.worlds["test"].secrets[left[0]["id"]],
          (mended["endpoint"], len(left)))

    await vault.clear("stripe.webhook.test")
    fake.drop(times=1, after=True, only="/v1/webhook_endpoints", method="POST")
    sent = len(fake.requests)
    lost = await stripelink.connect("test", by=owner["id"])
    posts = [r for r in fake.requests[sent:] if r["method"] == "POST"]
    left = hooks(fake, "test")
    fake._script.clear()
    check("a connection lost just after Stripe made the address does not make two: the "
          "retry carries the same once-only key and gets the first answer",
          len(left) == 1 and lost["endpoint"]["ok"]
          and len({p["once"] for p in posts}) == 1 and len(posts) == 2
          and await vault.use("stripe.webhook.test") == fake.worlds["test"].secrets[left[0]["id"]],
          (len(left), posts))

    await vault.clear("stripe.webhook.test")
    both = await asyncio.gather(stripelink.connect("test", by=owner["id"]),
                                stripelink.connect("test", by=owner["id"]))
    left = hooks(fake, "test")
    check("two connects started at the same moment still leave exactly one address, "
          "and the secret kept is that one's",
          len(left) == 1 and sorted(d["endpoint"]["did"] for d in both) == ["kept", "replaced"]
          and await vault.use("stripe.webhook.test") == fake.worlds["test"].secrets[left[0]["id"]],
          [d["endpoint"] for d in both])

    fake.fail(503, times=9)
    before = await refs()
    kept = await vault.use("stripe.webhook.test")
    e = await err(stripelink.connect("test", by=owner["id"]))
    fake._script.clear()
    check("with Stripe down, connecting fails and nothing here has changed",
          isinstance(e, stripeapi.StripeError) and e.kind == "stripe_down"
          and await refs() == before and await vault.use("stripe.webhook.test") == kept, e)

    # --- 6. an address Stripe will not send to --------------------------------------------
    surfaces.configure(hosts=HOSTS_ARG.replace("shop.example.org", "bf.test"), serve="all",
                       proxies="")
    count = len(hooks(fake, "test"))
    home = await stripelink.connect("test", by=owner["id"])
    check("on an address that is not on the internet the account is still read, and "
          "the notice address is reported as refused, with Stripe's reason",
          home["account"]["id"] == acct and home["endpoint"]["ok"] is False
          and home["endpoint"]["why"] == "refused" and "publicly" in home["endpoint"]["detail"],
          home["endpoint"])
    check("...and what was registered before is not thrown away over it",
          len(hooks(fake, "test")) == count
          and await vault.use("stripe.webhook.test") == kept)
    surfaces.configure(hosts="panel=panel.shop.example.org", serve="all", proxies="")
    alone = await stripelink.connect("test", by=owner["id"])
    check("on an install with no console address there is nowhere to send notices, "
          "and it says that", alone["endpoint"] == {**alone["endpoint"], "ok": False,
                                                    "why": "no_address"}
          and stripelink.hook_url("test") is None, alone["endpoint"])
    surfaces.configure(hosts=HOSTS_ARG, serve="all", proxies="")

    # --- 7. live is another world -----------------------------------------------------------
    acct_live = fake.account(SK_LIVE, name="Fox Hosting")
    await vault.put("stripe.secret.live", SK_LIVE, by=owner["id"])
    test_before = await refs("test"), await vault.use("stripe.webhook.test")
    live = await stripelink.connect("live", by=owner["id"])
    lh = hooks(fake, "live")
    check("connecting live registers its own address, in live, at the live path",
          live["account"]["id"] == acct_live != acct and len(lh) == 1
          and lh[0]["url"].endswith("/api/hooks/stripe/live") and lh[0]["livemode"] is True)
    check("...with its own secret, and test is exactly as it was",
          await vault.use("stripe.webhook.live") == fake.worlds["live"].secrets[lh[0]["id"]]
          and await vault.use("stripe.webhook.live") != await vault.use("stripe.webhook.test")
          and (await refs("test"), await vault.use("stripe.webhook.test")) == test_before)
    check("every request was made with the key of its own mode",
          all(r["key"] == (SK_LIVE if r["mode"] == "live" else SK_TEST)
              for r in fake.requests if r["mode"]))

    # --- 8. a restricted key ------------------------------------------------------------------
    fake.account(RK_TEST)
    fake.restrict(RK_TEST, "webhook_endpoints:read", "webhook_endpoints:write")
    await vault.put("stripe.secret.test", RK_TEST, by=owner["id"])
    st = (await stripelink.state())["modes"][0]
    check("after the key is replaced, what was read about the account is marked as "
          "possibly another key's", st["account"]["stale"] is True, st["account"])
    part = await stripelink.connect("test", by=owner["id"])
    check("a restricted key that may not read the account still connects: the notice "
          "address is kept, and the note says which permission is missing",
          part["account"] is None and "rak_account_read" in part["note"]
          and part["endpoint"]["ok"] and "rk_test" not in part["note"], part)
    fake.restrict(RK_TEST, "account:read", "webhook_endpoints:read")
    await vault.clear("stripe.webhook.test")
    e = await err(stripelink.connect("test", by=owner["id"]))
    check("one that may not register an address is told so, with the permission named",
          isinstance(e, stripeapi.StripeError) and e.kind == "forbidden"
          and "rak_webhook_endpoints_write" in str(e) and "rk_test" not in str(e), e)
    st = (await stripelink.state())["modes"][0]
    check("...and reading the account again cleared the mark",
          st["account"]["stale"] is False and st["account"]["id"] == acct
          and "key_at" not in st["account"], st["account"])
    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    await stripelink.connect("test", by=owner["id"])

    # --- 9. a key from another account --------------------------------------------------------
    other = FakeStripe()
    acct2 = other.account(SK_TEST_2, name="Somebody else")
    stripeapi.transport = other.transport
    await vault.put("stripe.secret.test", SK_TEST_2, by=owner["id"])
    took = await stripelink.connect("test", by=owner["id"])
    check("while nothing has been made at Stripe, a key from another account simply "
          "takes over: its account, its own new address",
          took["account"]["id"] == acct2 and took["endpoint"]["did"] == "registered"
          and len(hooks(other, "test")) == 1
          and await refs("test") == [("test", "account", "", acct2),
                                     ("test", "tax", "", "tax_settings"),
                                     ("test", "webhook_endpoint", "",
                                      hooks(other, "test")[0]["id"])], await refs("test"))
    # Something was made in THAT account (a customer, say; orders arrive later).
    await stripelink.remember("test", "customer", "cus_123", local_id=ann["id"])
    stripeapi.transport = fake.transport
    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    before = await refs("test"), await vault.use("stripe.webhook.test")
    e = await err(stripelink.connect("test", by=owner["id"]))
    check("once something has been made, a key from another account is refused: "
          "nothing is re-pointed, nothing is registered",
          isinstance(e, stripelink.LinkError) and e.error == "other_account"
          and "1 thing" in str(e)
          and (await refs("test"), await vault.use("stripe.webhook.test")) == before, e)
    check("...live is not in the way of that: its own account is a different question",
          (await stripelink.connect("live", by=owner["id"]))["endpoint"]["did"] == "kept")
    await stripelink.forget("test", "customer", ann["id"])
    stripeapi.transport = fake.transport
    await vault.clear("stripe.webhook.test")
    await stripelink.connect("test", by=owner["id"])

    # --- 10. the routes: the owner's, at config ------------------------------------------------
    secret = (await access.begin_setup("chief", PW))["secret"]
    await access.enable("chief", access.code_at(secret, time.time()))
    owner = await auth.find_user("chief")

    async def new_code():
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
        return access.code_at(secret, time.time())

    async def session(user, door):
        token, _ = await auth.start_session(user, door=door)
        return token

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            return f"{surfaces.cookie_name(door, False)}={await session(user, door)}"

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
        me = await sign_in(owner, "config")
        routes = (("GET", "/api/config/payments", None),
                  ("POST", "/api/config/payments/test/check", {}),
                  ("POST", "/api/config/payments/test/connect", {"code": "000000"}))
        asked = len(fake.requests)
        elsewhere = {d: await sign_in(owner, d) for d in ("panel", "dash", "support")}
        seen = [(await call(m, p, d, elsewhere.get(d), b))[0]
                for d in ("panel", "dash", "support", "home", "console") for m, p, b in routes]
        check("none of it exists at any other address, even for the owner signed in there",
              seen == [404] * 15, seen)
        check("nobody signed out reaches it at config",
              [(await call(m, p, "config", None, b))[0] for m, p, b in routes] == [401] * 3)
        others = {"an admin who is not the owner": deputy, **{
            f"{role} staff": user for role, user in staff.items()}, "a customer": ann}
        for who, user in others.items():
            cookie = await sign_in(user, "config")
            got = [(await call(m, p, "config", cookie, b))[0] for m, p, b in routes]
            check(f"{who} has no way in at config to look at or change the connection",
                  got == [401] * 3, got)
            for door in ("dash", "support", "panel", "console"):
                if not surfaces.account_allowed(user, door):
                    continue
                cookie = await sign_in(user, door)
                got = [(await call(m, p, door, cookie, b))[0] for m, p, b in routes]
                check(f"...nor from the {door} address, where they do have one",
                      got == [404] * 3, got)
        check("after all of that, Stripe was not asked anything",
              len(fake.requests) == asked)

        status, body = await call("GET", "/api/config/payments", "config", me)
        check("the owner reads what is connected, on a locked session",
              status == 200 and body["active"] == "test" and body["unlock"]["unlocked"] is False
              and [m["mode"] for m in body["modes"]] == ["test", "live"]
              and body["modes"][0]["account"]["id"] == acct
              and body["modes"][1]["account"]["id"] == acct_live
              and body["version"] == stripeapi.VERSION and body["kinds"] == 32, body)
        check("...and no key or signing secret is in it",
              not any(m in json.dumps(body) for m in SECRETS))

        status, body = await call("POST", "/api/config/payments/test/check", "config", me, {})
        check("asking Stripe again needs the session unlocked",
              status == 403 and body.get("error") == "locked" and len(fake.requests) == asked,
              (status, body))
        status, body = await call("POST", "/api/config/payments/test/connect", "config", me, {})
        s2, b2 = await call("POST", "/api/config/payments/test/connect", "config", me,
                            {"code": "000000"})
        check("connecting needs a fresh code of its own: none, or a wrong one, is refused "
              "and Stripe is not asked",
              status == 403 and s2 == 403 and len(fake.requests) == asked, (status, s2))
        status, body = await call("POST", "/api/config/unlock", "config", me,
                                  {"code": await new_code()})
        s2, b2 = await call("POST", "/api/config/payments/test/connect", "config", me, {})
        check("...an unlocked session is not enough either",
              status == 200 and s2 == 403 and len(fake.requests) == asked, (status, s2))
        status, body = await call("POST", "/api/config/payments/test/check", "config", me, {})
        check("unlocked, the owner can have Stripe asked again whose key it is (and how "
              "its tax is set up: the settings and the registrations)",
              status == 200 and body["account"]["id"] == acct
              and len(fake.requests) == asked + 3, (status, body))

        await vault.clear("stripe.webhook.test")
        code = await new_code()
        status, body = await call("POST", "/api/config/payments/test/connect", "config", me,
                                  {"code": code})
        left = hooks(fake, "test")
        check("with a fresh code the owner connects: the account is read and the address "
              "put in order",
              status == 200 and body["ok"] and body["account"]["id"] == acct
              and body["endpoint"]["ok"] and len(left) == 1
              and await vault.use("stripe.webhook.test")
              == fake.worlds["test"].secrets[left[0]["id"]], (status, body))
        check("...the reply shows the secret as in place, and never the secret",
              not any(m in json.dumps(body) for m in SECRETS)
              and next(k for k in body["keys"] if k["name"] == "stripe.webhook.test")["set"]
              and body["state"]["modes"][0]["notice_secret"] is True)
        sent = len(fake.requests)
        status, body = await call("POST", "/api/config/payments/test/connect", "config", me,
                                  {"code": code})
        check("a code connects once: the same one again is refused",
              status == 403 and len(fake.requests) == sent, (status, body))

        for bad in ("sandbox", "LIVE", "test%2F..", "x" * 300):
            status, _ = await call("POST", f"/api/config/payments/{bad}/connect", "config", me,
                                   {"code": "000000"})
            out.append(status == 404)
        check("a mode that is not one is not found, whatever is put there",
              all(out[-4:]) and len(fake.requests) == sent)

        status, _ = await call("DELETE", "/api/config/keys/stripe.secret.live", "config", me,
                               {"code": await new_code()})
        code = await new_code()
        status, body = await call("POST", "/api/config/payments/live/connect", "config", me,
                                  {"code": code})
        s2, _ = await call("POST", "/api/config/unlock", "config", me, {"code": code})
        check("with no key saved for a mode, connecting says to save one first, and "
              "the code was not used up on it",
              status == 409 and body["error"] == "no_key" and s2 == 200
              and len(fake.requests) == sent, (status, body, s2))
        status, body = await call("GET", "/api/config/payments", "config", me)
        check("...and taking the key away marked what was read about that account",
              body["modes"][1]["key"] is False and body["modes"][1]["account"]["stale"] is True,
              body["modes"][1])

        fake.fail(503, times=9)
        status, body = await call("POST", "/api/config/payments/test/connect", "config", me,
                                  {"code": await new_code()})
        fake._script.clear()
        check("when Stripe cannot be asked, the owner is told which kind of failure it was",
              status == 502 and body["error"] == "stripe_down"
              and not any(m in json.dumps(body) for m in SECRETS), (status, body))
        fake.keys.pop(SK_TEST)
        status, body = await call("POST", "/api/config/payments/test/connect", "config", me,
                                  {"code": await new_code()})
        fake.account(SK_TEST)
        check("...and when Stripe does not accept the key, that it is the key",
              status == 409 and body["error"] == "key_refused"
              and "sk_test" not in json.dumps(body), (status, body))

    async with db.session() as s:
        rows = (await s.execute(select(AuditEntry).where(
            AuditEntry.action == "config.payments").order_by(AuditEntry.id))).scalars().all()
        log = [(r.actor, bool(r.ok), r.detail) for r in rows]
    good = [d for _, ok, d in log if ok]
    check("the log says who connected which mode, to which account, and what was done",
          len(good) == 1 and good[0].startswith(f"connected Stripe (test): account {acct}; "
                                               "notice address ")
          and {a for a, _, _ in log} == {"chief"}, log)
    check("...and every failed attempt, with its reason: wrong codes, Stripe down, the "
          "key refused",
          sum(1 for _, ok, _ in log if not ok) >= 5
          and any("stripe_down" in d or "Something went wrong" in d for _, ok, d in log if not ok)
          and any("Invalid API Key" in d for _, ok, d in log if not ok), log)
    check("...and no key or signing secret, in any line of it",
          not any(m in d for _, _, d in log for m in SECRETS), log)

    stripeapi.transport = None
    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed")
    return passed == len(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
