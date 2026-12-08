#!/usr/bin/env python3
"""Payment notices: checked at the door, stored once, applied once.

What must hold (app/paynotices.py and its routes in app/main.py):

  * the notice address takes a notice only with a right and fresh signature
    over the exact bytes, made with the signing secret of the mode in the
    path, and only if the notice agrees about its mode; everything else is
    refused with the same few words and leaves nothing behind;
  * it exists at the console's address and nowhere else, needs no session,
    and a notice delivered twice (or five times at once) is one row;
  * a stored notice is applied by a worker: exactly once when all goes well,
    again with growing pauses when it does not, and left as failed after the
    last try; two notices about one customer are never in flight together,
    whichever process holds them; a claim outlives its process by minutes,
    not for ever;
  * catch-up finds what Stripe could not deliver and what it sent nowhere,
    stores each once, and asks at most once an hour however many processes
    there are;
  * the log at config is the owner's: looking needs the owner, running a
    notice again or asking Stripe needs the session unlocked;
  * what a notice said is in no reply and no log line, and is blanked after
    ninety days.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_paynotices.py
"""
import asyncio
import json
import logging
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
for name in ("MAIL_FROM", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP",
             "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME", "REDIS_URL"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

from _fakestripe import FakeStripe  # noqa: E402
from app import access, auth, db, paynotices, stripeapi, stripelink, surfaces, vault  # noqa: E402
from app import main  # noqa: E402
from app.db.models import AuditEntry, StripeRef, User, WebhookEvent  # noqa: E402

out = []
PW = "a fine long passphrase"

# Made-up keys of the right shapes. None of them was ever issued by anybody.
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
SK_LIVE = "sk_live_" + "z9Y8x7W6v5U4t3S2r1Q0pOnM"
SECRETS = ("sk_test_", "sk_live_", "whsec_")
# Planted in what notices say. It must never come back out.
PRIVATE = "ann.private@example.org"


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class Kept(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.lines = []

    def emit(self, record):
        try:
            line = f"{record.name}: {record.getMessage()}"
            if record.exc_info:         # a traceback would be written out with it
                line += "\n" + logging.Formatter().formatException(record.exc_info)
            self.lines.append(line)
        except Exception:       # noqa: BLE001
            self.lines.append(f"{record.name}: (unprintable)")


async def rows(**where):
    async with db.session() as s:
        found = (await s.execute(select(WebhookEvent).order_by(WebhookEvent.id))).scalars().all()
        return [{"id": r.id, "event": r.event_id, "mode": r.mode, "kind": r.type,
                 "about": r.object_id, "subject": r.subject, "state": r.state,
                 "attempts": r.attempts, "note": r.note, "payload": r.payload,
                 "occurred": db.epoch(r.occurred_at), "version": r.api_version,
                 "next": db.epoch(r.next_try_at), "claimed": db.epoch(r.claimed_until),
                 "done": db.epoch(r.done_at)}
                for r in found if all(getattr(r, k) == v for k, v in where.items())]


async def row(event_id):
    return next(r for r in await rows() if r["event"] == event_id)


async def wipe():
    async with db.session() as s:
        for r in (await s.execute(select(WebhookEvent))).scalars().all():
            await s.delete(r)
    paynotices._handlers.clear()


def invoice(n, customer, **more):
    return {"id": f"in_{n}", "object": "invoice", "customer": customer,
            "customer_email": PRIVATE, "status": "paid", **more}


async def main_() -> bool:
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    kept = Kept()
    logging.getLogger().addHandler(kept)
    logging.getLogger("blessforge").setLevel(logging.DEBUG)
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
        made = await auth.add_customer(s, email="ann@example.org", password=PW)
        await s.flush()
        handle = made.username
    ann = await auth.find_user(handle)

    fake.account(SK_TEST, name="Fox Hosting")
    fake.account(SK_LIVE, name="Fox Hosting")

    async def deliver(kind, obj, mode="test", now=None, **kw):
        event = fake.event(mode, kind, obj, **kw)
        body, sig = fake.signed(mode, event, at=now)
        return event, await paynotices.receive(mode, body, sig, now=now)

    async def refusal(mode, body, sig, now=None):
        try:
            await paynotices.receive(mode, body, sig, now=now)
        except paynotices.Refused as e:
            return e.status, e.why
        return None

    # --- 1. before anything is connected ----------------------------------------------
    unsigned = json.dumps({"id": "evt_x", "object": "event", "type": "invoice.paid",
                           "livemode": False, "data": {"object": invoice(0, "cus_0")}}).encode()
    got = await refusal("test", unsigned, "t=1,v1=00")
    check("with no signing secret stored, the address takes nothing: Stripe is told to "
          "come back", got is not None and got[0] == 503 and not await rows(), got)
    check("a mode that is neither test nor live has no address",
          (await refusal("sandbox", unsigned, "t=1,v1=00") or (0,))[0] == 404)

    await vault.put("stripe.secret.test", SK_TEST, by=owner["id"])
    await vault.put("stripe.secret.live", SK_LIVE, by=owner["id"])
    await stripelink.connect("test", by=owner["id"])
    await stripelink.connect("live", by=owner["id"])
    whsec = {m: await vault.use(f"stripe.webhook.{m}") for m in ("test", "live")}
    check("(connected: each mode has its own signing secret)",
          whsec["test"] and whsec["live"] and whsec["test"] != whsec["live"])

    # --- 2. a notice that is what it says ---------------------------------------------
    T = time.time()
    event, got = await deliver("invoice.paid", invoice(1, "cus_A"), created=T - 3)
    r = (await rows())[0]
    check("a notice signed with the mode's secret is stored under Stripe's id for it",
          got == {"new": True, "event": event["id"]} and r["event"] == event["id"]
          and r["mode"] == "test" and r["kind"] == "invoice.paid" and r["state"] == "received",
          (got, r))
    check("...with what it is about, whose business it is, when Stripe says it happened "
          "and in which API version",
          r["about"] == "in_1" and r["subject"] == "cus_A" and r["occurred"] == int(T - 3)
          and r["version"] == stripeapi.VERSION and r["attempts"] == 0, r)
    check("...and what it said, for the worker", r["payload"] == event)
    body, sig = fake.signed("test", event)
    again = [await paynotices.receive("test", body, sig) for _ in range(3)]
    check("the same notice delivered again is answered as taken and is still one row",
          all(a == {"new": False, "event": event["id"]} for a in again)
          and len(await rows()) == 1, again)
    both = fake.event("test", "customer.subscription.updated",
                      {"id": "sub_1", "object": "subscription", "customer": "cus_A"})
    body, sig = fake.signed("test", both)
    same = await asyncio.gather(*(paynotices.receive("test", body, sig) for _ in range(6)),
                                return_exceptions=True)
    check("delivered six times at the same moment, it is stored once and every call is "
          "answered as taken",
          sorted(a["new"] for a in same if isinstance(a, dict)) == [False] * 5 + [True]
          and len(await rows(event_id=both["id"])) == 1, same)

    # --- 3. what is refused -----------------------------------------------------------
    n = len(await rows())
    event = fake.event("test", "invoice.paid", invoice(2, "cus_B"))
    body, sig = fake.signed("test", event)
    stamp = sig.split(",")[0][2:]
    wrong_secret = fake.signed("test", event, secret="whsec_" + "0" * 32)[1]
    old = fake.signed("test", event, at=time.time() - 301)[1]
    # Half a minute past the limit, not one second: the cases below are tried
    # one after another, and on a slow machine a stamp one second too early
    # had come inside the five minutes by the time its turn came.
    early = fake.signed("test", event, at=time.time() + 330)[1]
    cases = {
        "no signature": (body, None),
        "an empty one": (body, ""),
        "one that is not in Stripe's form": (body, "sha256=" + "ab" * 32),
        "one with no time on it": (body, sig.split(",", 1)[1]),
        "one made with another secret": (body, wrong_secret),
        "the live mode's secret at the test address": (
            body, fake.signed("test", event, secret=whsec["live"])[1]),
        "a right one over a body changed by a single space": (body + b" ", sig),
        "a right one moved to another time": (body, sig.replace(stamp, str(int(stamp) + 1))),
        "one older than five minutes": (body, old),
        "one from more than five minutes ahead": (body, early),
        "one that only claims to match (the unsigned v0 and debug entries)": (
            body, f"t={stamp},v0={sig.split('v1=')[1]},payload={sig[-8:]}"),
        "one that is not plain text": (body, f"t={stamp},v1=" + "\u00e9" * 64),
    }
    seen = {name: await refusal("test", b, h) for name, (b, h) in cases.items()}
    check("a notice is refused without a right, fresh signature over the exact bytes: "
          + "; ".join(cases),
          all(v is not None and v[0] == 400 for v in seen.values()), seen)
    check("...and nothing of any of them is stored", len(await rows()) == n)
    tolerant = sig + ",v0=" + "1" * 64 + ",secret=whsec_****PzVt,destination=we_1,payload=a25aefc6"
    ok = await paynotices.receive("test", body, tolerant)
    check("entries Stripe adds for debugging (v0, secret, destination, payload) are "
          "stepped over, not tripped on", ok["new"] is True, ok)
    event = fake.event("test", "invoice.paid", invoice(3, "cus_B"))
    body, sig = fake.signed("test", event)
    rolled = sig.replace(",v1=", ",v1=" + "0" * 64 + ",v1=")
    check("while a secret is being replaced a notice carries two signatures: one right "
          "one is enough", (await paynotices.receive("test", body, rolled))["new"] is True)

    junk = b"not json at all"
    signed_junk = f"t={int(time.time())},v1=" + stripeapi.signature(
        junk, whsec["test"], int(time.time()))
    no_id = json.dumps({"object": "event", "type": "invoice.paid", "livemode": False}).encode()
    signed_no_id = f"t={int(time.time())},v1=" + stripeapi.signature(
        no_id, whsec["test"], int(time.time()))
    odd_id = json.dumps({"id": "in_1", "object": "event", "type": "invoice.paid",
                         "livemode": False, "data": {"object": {}}}).encode()
    signed_odd = f"t={int(time.time())},v1=" + stripeapi.signature(
        odd_id, whsec["test"], int(time.time()))
    n = len(await rows())
    got = [await refusal("test", junk, signed_junk), await refusal("test", no_id, signed_no_id),
           await refusal("test", odd_id, signed_odd)]
    check("even rightly signed, a body that is not one of Stripe's events is refused",
          all(g is not None and g[0] == 400 for g in got) and len(await rows()) == n, got)

    live_obj = fake.event("live", "invoice.paid", invoice(4, "cus_L"))
    crossed = json.dumps(live_obj, separators=(",", ":")).encode()
    crossed_sig = f"t={int(time.time())},v1=" + stripeapi.signature(
        crossed, whsec["test"], int(time.time()))
    got = await refusal("test", crossed, crossed_sig)
    check("a live notice at the test address is refused even when signed with the test "
          "secret: a notice has to agree about its mode",
          got is not None and got[0] == 400 and "other mode" in got[1]
          and len(await rows()) == n, got)
    body, sig = fake.signed("live", live_obj)
    check("...and is taken at the live address, as a live notice",
          (await paynotices.receive("live", body, sig))["new"] is True
          and (await row(live_obj["id"]))["mode"] == "live")

    big = b"x" * (paynotices.MAX_BYTES + 1)
    got = await refusal("test", big, sig)
    check("a body over the size limit is refused before anything is checked",
          got is not None and got[0] == 413, got)

    event, got = await deliver("payout.paid", {"id": "po_1", "object": "payout",
                                               "destination": PRIVATE})
    r = await row(event["id"])
    check("a kind Kitsuden never asked for is noted and put aside at once, and what it "
          "said is not kept",
          got["new"] is True and r["state"] == "ignored" and r["payload"] is None
          and r["done"] is not None and "not a kind" in r["note"], r)

    # --- 4. the address itself --------------------------------------------------------
    secret = (await access.begin_setup("chief", PW))["secret"]
    await access.enable("chief", access.code_at(secret, time.time()))
    owner = await auth.find_user("chief")

    async def new_code():
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
        return access.code_at(secret, time.time())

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

        async def post(door, mode, body, sig, **heads):
            headers = {"host": HOSTS[door], "content-type": "application/json", **heads}
            if sig is not None:
                headers["stripe-signature"] = sig
            r = await http.post(f"/api/hooks/stripe/{mode}", headers=headers, content=body)
            return r.status_code, r.text, r.headers

        main._open_state.update(open=True, at=time.monotonic())
        n = len(await rows())
        event = fake.event("test", "invoice.paid", invoice(5, "cus_C"))
        body, sig = fake.signed("test", event)
        status, text, heads = await post("console", "test", body, sig)
        check("Stripe posts a notice to the console's address with no session at all and "
              "is answered at once that it was received",
              status == 200 and json.loads(text) == {"received": True}
              and (await row(event["id"]))["state"] == "received", (status, text))
        check("...in an answer that is not kept anywhere and says nothing else",
              heads.get("cache-control") == "no-store" and PRIVATE not in text)
        status2, text2, _ = await post("console", "test", body, sig)
        check("...and the same when it is delivered again",
              (status2, text2) == (status, text) and len(await rows()) == n + 1)

        event = fake.event("test", "invoice.paid", invoice(6, "cus_C"))
        body, sig = fake.signed("test", event)
        elsewhere = [(await post(d, "test", body, sig))[0]
                     for d in ("home", "panel", "config", "dash", "support")]
        check("the address exists at the console and at no other address",
              elsewhere == [404] * 5 and len(await rows()) == n + 1, elsewhere)
        refused = [
            await post("console", "test", body, None),
            await post("console", "test", body, wrong_secret),
            await post("console", "test", body + b" ", sig),
            await post("console", "live", body, sig),
            await post("console", "test", body, fake.signed("test", event,
                                                            at=time.time() - 400)[1]),
        ]
        check("every refusal there reads the same: nothing about which check failed",
              [r[0] for r in refused] == [400] * 5 and len({r[1] for r in refused}) == 1
              and "signature" not in refused[0][1].lower()
              and len(await rows()) == n + 1, [(r[0], r[1]) for r in refused])
        status, _, _ = await post("console", "sandbox", body, sig)
        check("a mode that does not exist is not an address", status == 404)
        status, text, _ = await post("console", "test", b"x" * (paynotices.MAX_BYTES + 10), sig)
        check("an oversized body is turned away by its size", status == 413, status)
        forged = [await post("console", "test", body, sig, origin="https://evil.example"),
                  await post("console", "test", body, sig, **{"sec-fetch-site": "cross-site"}),
                  await post("console", "test", body, sig, **{"sec-fetch-site": "same-site"})]
        check("a browser on another site cannot be made to post one, even a rightly "
              "signed one", [f[0] for f in forged] == [403] * 3
              and len(await rows()) == n + 1, [f[0] for f in forged])
        status, _, _ = await post("console", "test", body, sig, cookie="bf_console=whatever")
        check("a cookie that comes along changes nothing: the signature is the proof",
              status == 200 and len(await rows()) == n + 2, status)
        lines = [line for line in kept.lines if "notice address was refused" in line]
        check("refusals are logged by reason at most once a minute, not once per call, "
              "and never with what was sent",
              0 < len(lines) <= 12 and len(lines) == len(set(lines))
              and not any(PRIVATE in line or "evt_" in line for line in lines), lines)

        # --- 5. the worker --------------------------------------------------------------
        await wipe()
        T = time.time()
        e1, _ = await deliver("invoice.paid", invoice(10, "cus_A"), now=T)
        done = await paynotices.drain(now=T)
        r = await row(e1["id"])
        check("a notice of a kind nothing acts on yet is put aside as having nothing to "
              "do, not left waiting",
              done["ignored"] == 1 and r["state"] == "ignored" and "nothing to do" in r["note"]
              and r["done"] is not None and r["claimed"] is None, (done, r))

        calls = []

        async def paid(notice):
            calls.append(notice)
            return "invoice marked paid"
        paynotices.on("invoice.paid")(paid)
        e2, _ = await deliver("invoice.paid", invoice(11, "cus_A"), now=T, created=T - 9)
        done = await paynotices.drain(now=T)
        r = await row(e2["id"])
        check("with a handler for its kind, a notice is handed to it and marked applied",
              done["applied"] == 1 and len(calls) == 1 and r["state"] == "applied"
              and r["note"] == "invoice marked paid" and r["done"] is not None
              and r["attempts"] == 0, (done, r))
        got = calls[0]
        check("the handler is given the notice whole: its id, mode, kind, what it is "
              "about, whose business it is, and the object as Stripe wrote it",
              (got.event_id, got.mode, got.kind, got.object_id, got.subject)
              == (e2["id"], "test", "invoice.paid", "in_11", "cus_A")
              and got.object == invoice(11, "cus_A") and got.occurred_at == int(T - 9)
              and got.attempts == 0, got)
        for _ in range(3):
            await paynotices.drain(now=T + 3600)
        check("an applied notice is never handed over again", len(calls) == 1)
        body, sig = fake.signed("test", e2)
        await paynotices.receive("test", body, sig)
        await paynotices.drain(now=T + 3600)
        check("...not even when Stripe delivers it a second time", len(calls) == 1)

        check("a handler can only be registered for a kind the address asks for, and "
              "one kind has one handler",
              _raises(lambda: paynotices.on("invoice.payed")(paid), ValueError)
              and _raises(lambda: paynotices.on("invoice.paid")(paid), ValueError))

        gates, real_gate = [], paynotices._gate

        async def counted(s):
            gates.append(1)
            await real_gate(s)
        paynotices._gate = counted
        idle = await paynotices.drain(now=T + 7200)
        e_due, _ = await deliver("invoice.paid", invoice(19, "cus_A"), now=T + 7200)
        busy = await paynotices.drain(now=T + 7200)
        paynotices._gate = real_gate
        check("a round with nothing due only looks: it takes no lock that would hold "
              "up anything else (most installs never see a notice)",
              not sum(idle.values()) and busy["applied"] == 1 and len(gates) == 1,
              (idle, busy, gates))

        # failures: tried again with growing pauses, then given up on
        await wipe()
        tries = []

        async def broken(notice):
            tries.append(notice.attempts)
            raise RuntimeError(f"could not find {PRIVATE}")
        paynotices.on("invoice.paid")(broken)
        e3, _ = await deliver("invoice.paid", invoice(12, "cus_A"), now=T)
        done = await paynotices.drain(now=T)
        r = await row(e3["id"])
        check("a notice whose handler fails stays waiting, with one try counted and the "
              "next one ten seconds off",
              done["retry"] == 1 and r["state"] == "received" and r["attempts"] == 1
              and abs(r["next"] - (T + 10)) < 0.01, (done, r))
        check("...and what is noted is the kind of failure, never the failure's own "
              "words", r["note"] == "RuntimeError", r["note"])
        await paynotices.drain(now=T + 9)
        check("it is not tried before its time", tries == [0])
        clock, pauses = T, []
        while (await row(e3["id"]))["state"] == "received":
            r = await row(e3["id"])
            pauses.append(round(r["next"] - clock))
            clock = r["next"]
            await paynotices.drain(now=clock)
        r = await row(e3["id"])
        check("the pauses grow, from seconds to a day",
              pauses == list(paynotices.RETRY_AFTER) and pauses == sorted(pauses), pauses)
        check("after the last try it is left as failed, for a person to look at, having "
              "been tried exactly twelve times over about two days",
              r["state"] == "failed" and r["attempts"] == 12 == len(tries)
              and tries == list(range(12)) and r["done"] is not None
              and 2 * 86400 < clock - T < 2.5 * 86400, (r, tries))
        await paynotices.drain(now=clock + 10 * 86400)
        check("...and is not tried again by itself", len(tries) == 12)
        check("giving up is written to the log as an error, with the notice's id and "
              "not what it said",
              any("given up on" in line and e3["id"] in line for line in kept.lines)
              and not any(PRIVATE in line for line in kept.lines))
        hit = [line for line in kept.lines if "hit RuntimeError at:" in line]
        check("each failure is logged with where in the code it happened, and without "
              "the failure's own words, which can quote a customer",
              len(hit) == 12 and all("in broken" in line and e3["id"] in line
                                     and PRIVATE not in line for line in hit),
              [line.replace("\n", " | ") for line in hit[:1]])

        await wipe()

        async def not_ours(notice):
            raise paynotices.NotOurs("no order here has that invoice")
        paynotices.on("invoice.paid")(not_ours)

        async def slow(notice):
            await asyncio.sleep(5)
        paynotices.on("invoice.voided")(slow)

        async def stripe_down(notice):
            raise stripeapi.StripeError(f"No such invoice; key {SK_TEST}", kind="invalid",
                                        status=404)
        paynotices.on("invoice.finalized")(stripe_down)
        ea, _ = await deliver("invoice.paid", invoice(13, "cus_A"), now=T)
        eb, _ = await deliver("invoice.voided", invoice(14, "cus_B"), now=T)
        ec, _ = await deliver("invoice.finalized", invoice(15, "cus_C"), now=T)
        paynotices.HANDLER_SECONDS, was = 0.05, paynotices.HANDLER_SECONDS
        done = await paynotices.drain(now=T)
        paynotices.HANDLER_SECONDS = was
        ra, rb, rc = [await row(e["id"]) for e in (ea, eb, ec)]
        check("a handler that says a notice is about nothing here has it put aside, with "
              "its reason, and not tried again",
              ra["state"] == "ignored" and ra["note"] == "no order here has that invoice", ra)
        check("a handler that takes too long is cut off and its notice tried again later",
              rb["state"] == "received" and rb["attempts"] == 1
              and rb["note"] == "it took too long", rb)
        check("when Stripe refuses a handler, Stripe's sentence is noted with any key "
              "taken out of it",
              rc["state"] == "received" and rc["note"].startswith("Stripe: No such invoice")
              and "sk_test_" not in rc["note"], rc)
        check("...and one notice failing does not hold the others up", done == {
            "applied": 0, "ignored": 1, "retry": 2, "failed": 0, "skipped": 0}, done)

        # one customer at a time
        await wipe()
        gate, entered, flying, clash = asyncio.Event(), [], set(), []

        async def held(notice):
            if notice.subject in flying:
                clash.append(notice.event_id)
            flying.add(notice.subject)
            entered.append(notice.event_id)
            await gate.wait()
            flying.discard(notice.subject)
        paynotices.on("invoice.paid", "customer.subscription.updated")(held)
        a1, _ = await deliver("invoice.paid", invoice(20, "cus_A"), now=T)
        a2, _ = await deliver("customer.subscription.updated",
                              {"id": "sub_20", "object": "subscription", "customer": "cus_A"},
                              now=T)
        b1, _ = await deliver("invoice.paid", invoice(21, "cus_B"), now=T)
        first = asyncio.create_task(paynotices.drain(now=T))
        for _ in range(400):
            if len(entered) == 2:
                break
            await asyncio.sleep(0.005)
        check("two customers' notices are worked on side by side",
              sorted(entered) == sorted([a1["id"], b1["id"]]), entered)
        second = await paynotices.drain(now=T + 1)
        check("while one of a customer's notices is in flight, another process takes "
              "none of that customer's: it finds nothing to do",
              not sum(second.values()) and len(entered) == 2, second)
        gate.set()
        done = await first
        third = await paynotices.drain(now=T + 2)
        check("...and takes the next one once the first is done, in the order they came",
              done["applied"] == 2 and third["applied"] == 1 and entered[-1] == a2["id"]
              and not clash, (done, third, entered))

        # a claim that outlives its process
        await wipe()
        hits = []

        async def count(notice):
            hits.append(notice.event_id)
            await asyncio.sleep(0.002)
        paynotices.on("invoice.paid")(count)
        d1, _ = await deliver("invoice.paid", invoice(30, "cus_D"), now=T)
        d2, _ = await deliver("invoice.paid", invoice(31, "cus_D"), now=T)
        taken = await paynotices._claim(T, 10)          # ...and that process dies here
        r = await row(d1["id"])
        check("a claim says until when: five minutes, comfortably longer than a handler "
              "may run",
              len(taken) == 1 and abs(r["claimed"] - (T + paynotices.CLAIM_SECONDS)) < 0.01
              and paynotices.CLAIM_SECONDS >= 2 * was, (taken, r))
        idle = await paynotices.drain(now=T + paynotices.CLAIM_SECONDS - 1)
        check("while it stands, nobody else works on that notice, or on that customer's "
              "next one", not sum(idle.values()) and not hits, idle)
        await paynotices.drain(now=T + paynotices.CLAIM_SECONDS + 1)
        await paynotices.drain(now=T + paynotices.CLAIM_SECONDS + 2)
        check("when the process that made it has died, the claim lapses and the notice "
              "is applied after all, and then the one behind it",
              hits == [d1["id"], d2["id"]], hits)

        # many workers, many notices
        await wipe()
        hits, flying, clash = [], set(), []

        async def busy(notice):
            if notice.subject in flying:
                clash.append(notice.event_id)
            flying.add(notice.subject)
            await asyncio.sleep(0.003)
            hits.append(notice.event_id)
            flying.discard(notice.subject)
        paynotices.on("invoice.paid")(busy)
        sent = []
        for i in range(36):
            e, _ = await deliver("invoice.paid", invoice(100 + i, f"cus_{i % 9}"), now=T)
            sent.append(e["id"])
        for _ in range(40):
            await asyncio.gather(*(paynotices.drain(limit=4, now=T + 1) for _ in range(6)))
            if len(await rows(state="applied")) == 36:
                break
        check("six workers at once over thirty-six notices of nine customers: every "
              "notice is applied exactly once",
              sorted(hits) == sorted(sent) and len(await rows(state="applied")) == 36,
              (len(hits), len(set(hits))))
        check("...and never two of one customer at the same moment", not clash, clash)

        # --- 6. catch-up ----------------------------------------------------------------
        await wipe()
        T = time.time()
        fake.worlds["test"].events.clear()
        known, _ = await deliver("invoice.paid", invoice(40, "cus_A"), delivered=True)
        lost = [fake.event("test", "invoice.paid", invoice(41 + i, "cus_A"), created=T - 60 * i)
                for i in range(3)]
        fake.event("test", "invoice.paid", invoice(50, "cus_A"), delivered=True)
        fake.event("test", "payout.paid", {"id": "po_2", "object": "payout"})
        asked = len(fake.requests)
        got = await paynotices.catch_up("test")
        params = fake.requests[asked]["params"]
        check("catch-up asks Stripe for what it has not managed to deliver",
              fake.requests[asked]["path"] == "/v1/events"
              and params.get("delivery_success") == "false" and params.get("limit") == "100"
              and "created" not in params, params)
        have = {r["event"] for r in await rows()}
        check("...stores the notices we did not have, and only those: not the ones "
              "already here, not the ones Stripe delivered, not kinds nobody asked for",
              got == {"seen": 4, "new": 3, "more": False}
              and have == {known["id"]} | {e["id"] for e in lost}, (got, have))
        again = await paynotices.catch_up("test")
        check("asked again, it finds the same and stores nothing twice",
              again == {"seen": 4, "new": 0, "more": False} and len(await rows()) == 4, again)
        body, sig = fake.signed("test", lost[0])
        late = await paynotices.receive("test", body, sig)
        check("a notice found by catch-up that then arrives the usual way is still one",
              late["new"] is False and len(await rows()) == 4)
        r = await row(lost[1]["id"])
        check("a notice from catch-up is a notice like any other: waiting, whole",
              r["state"] == "received" and r["payload"] == lost[1] and r["subject"] == "cus_A")

        gap_new = fake.event("test", "invoice.paid", invoice(60, "cus_E"),
                             created=T - 2 * 86400, delivered=True)
        gap_old = fake.event("test", "invoice.paid", invoice(61, "cus_E"),
                             created=T - 4 * 86400, delivered=True)
        old_lost = fake.event("test", "invoice.paid", invoice(62, "cus_E"),
                              created=T - 20 * 86400)
        asked = len(fake.requests)
        got = await paynotices.missed("test")
        have = {r["event"] for r in await rows()}
        second = fake.requests[asked + 1]["params"]
        check("asked by a person, it also reads the last three days in full: what "
              "Stripe had nowhere to send counts as delivered",
              gap_new["id"] in have and gap_old["id"] not in have
              and "delivery_success" not in second
              and abs(int(second["created"]["gte"]) - (T - 3 * 86400)) < 5, second)
        check("...while something Stripe gave up delivering is found however old "
              "(Stripe keeps thirty days)", old_lost["id"] in have and got["new"] == 3, got)

        await wipe()
        fake.worlds["test"].events.clear()
        for i in range(230):
            fake.event("test", "invoice.paid", invoice(1000 + i, f"cus_{i}"), created=T - i)
        asked = len(fake.requests)
        capped = await paynotices.catch_up("test", pages=1)
        check("catch-up reads so much at a time and says when there is more",
              capped == {"seen": 100, "new": 100, "more": True}
              and len(fake.requests) == asked + 1, capped)
        asked = len(fake.requests)
        rest = await paynotices.catch_up("test")
        check("...and reads on page by page when it may",
              rest == {"seen": 230, "new": 130, "more": False}
              and len(fake.requests) == asked + 3 and len(await rows()) == 230, rest)

        # the hourly round
        await wipe()
        fake.worlds["test"].events.clear()
        fake.worlds["live"].events.clear()
        async with db.session() as s:
            for ref in (await s.execute(select(StripeRef).where(
                    StripeRef.kind == "catchup"))).scalars().all():
                await s.delete(ref)
        fake.event("test", "invoice.paid", invoice(70, "cus_F"))
        fake.event("live", "invoice.paid", invoice(71, "cus_G"))
        asked = len(fake.requests)
        rounds = await asyncio.gather(*(paynotices.sweep(now=T) for _ in range(4)))
        did = [m for r in rounds for m in r]
        check("the hourly round asks each connected mode once, however many processes "
              "run it at the same moment",
              sorted(did) == ["live", "test"] and len(fake.requests) == asked + 2
              and {(r["mode"], r["about"]) for r in await rows()}
              == {("test", "in_70"), ("live", "in_71")}, (did, len(fake.requests) - asked))
        asked = len(fake.requests)
        early = await paynotices.sweep(now=T + paynotices.CATCH_UP_EVERY - 5)
        due = await paynotices.sweep(now=T + paynotices.CATCH_UP_EVERY + 5)
        check("...not again within the hour, and again after it",
              early == {} and sorted(due) == ["live", "test"]
              and len(fake.requests) == asked + 2, (early, due))
        await vault.clear("stripe.webhook.live")
        fake.fail(503, times=9)
        asked = len(fake.requests)
        down = await paynotices.sweep(now=T + 3 * paynotices.CATCH_UP_EVERY)
        check("a mode without its signing secret is left alone; and Stripe being down is "
              "noted, not raised",
              list(down) == ["test"] and down["test"].get("error") == "stripe_down", down)
        fake._script.clear()
        st = (await paynotices.status())["modes"]
        check("when Stripe was last asked, and what came of it, is kept for the screen",
              st["test"]["asked"]["error"] == "stripe_down"
              and st["test"]["asked"]["at"] == T + 3 * paynotices.CATCH_UP_EVERY
              and st["live"]["asked"]["new"] == 0, st)
        check("...and that bookkeeping does not count as business done with the "
              "account", await stripelink._business("test") == 0)
        await stripelink.connect("live", by=owner["id"])

        # --- 7. the owner's log, at config ----------------------------------------------
        await wipe()
        T = time.time()

        async def sometimes(notice):
            if notice.object_id in ("in_81", "in_82"):
                raise RuntimeError("no")
            return "ok"
        paynotices.on("invoice.paid")(sometimes)
        e80, _ = await deliver("invoice.paid", invoice(80, "cus_H"), now=T)
        e81, _ = await deliver("invoice.paid", invoice(81, "cus_I"), now=T)
        e82, _ = await deliver("invoice.paid", invoice(82, "cus_J"), now=T)
        e83, _ = await deliver("invoice.voided", invoice(83, "cus_K"), now=T)
        e84, _ = await deliver("invoice.paid", invoice(84, "cus_L"), mode="live", now=T)
        await paynotices.drain(now=T)
        async with db.session() as s:                   # 81: out of tries. 82: one try in.
            await s.execute(update(WebhookEvent).where(WebhookEvent.event_id == e81["id"])
                            .values(state="failed", attempts=12, done_at=db.from_epoch(T)))
        e85, _ = await deliver("invoice.paid", invoice(85, "cus_M"), now=T + 1)

        me = await sign_in(owner, "config")
        routes = (("GET", "/api/config/payments/notices", None),
                  ("POST", "/api/config/payments/notices/1/again", {}),
                  ("POST", "/api/config/payments/test/missed", {}))
        asked = len(fake.requests)
        elsewhere = {d: await sign_in(owner, d) for d in ("panel", "dash", "support")}
        seen = [(await call(m, p, d, elsewhere.get(d), b))[0]
                for d in ("panel", "dash", "support", "home", "console") for m, p, b in routes]
        check("the notices log exists at no other address, even for the owner signed in "
              "there", seen == [404] * 15, seen)
        check("nobody signed out reaches it at config",
              [(await call(m, p, "config", None, b))[0] for m, p, b in routes] == [401] * 3)
        others = {"an admin who is not the owner": deputy, **{
            f"{role} staff": user for role, user in staff.items()}, "a customer": ann}
        for who, user in others.items():
            cookie = await sign_in(user, "config")
            got = [(await call(m, p, "config", cookie, b))[0] for m, p, b in routes]
            check(f"{who} cannot read the notices log or act on it", got == [401] * 3, got)
        check("after all of that, Stripe was not asked and no notice was touched",
              len(fake.requests) == asked
              and (await row(e81["id"]))["state"] == "failed")

        status, body = await call("GET", "/api/config/payments/notices", "config", me)
        listed = body.get("notices", [])
        check("the owner reads the log on a locked session, newest first",
              status == 200 and [x["event"] for x in listed]
              == [e["id"] for e in (e85, e84, e83, e82, e81, e80)], (status, listed))
        by = {x["event"]: x for x in listed}
        check("each line says what kind of notice, about which thing, in which mode, "
              "and what became of it",
              (by[e80["id"]]["state"], by[e80["id"]]["note"], by[e80["id"]]["about"])
              == ("applied", "ok", "in_80")
              and by[e83["id"]]["state"] == "ignored" and by[e84["id"]]["mode"] == "live"
              and by[e85["id"]]["state"] == "received" and by[e85["id"]]["attempts"] == 0, by)
        check("...a waiting one says how many tries it has had and when the next is; "
              "only a failed one can be run again",
              by[e82["id"]]["attempts"] == 1 and by[e82["id"]]["next_try_at"] is not None
              and by[e82["id"]]["note"] == "RuntimeError"
              and [x["event"] for x in listed if x["can_run_again"]] == [e81["id"]], by)
        check("...and nothing of what a notice said: no name, no email, no content",
              PRIVATE not in json.dumps(body) and "payload" not in json.dumps(body)
              and "customer_email" not in json.dumps(body))
        st = body["status"]["modes"]
        check("with it, the counts per mode: waiting, being retried, failed",
              (st["test"]["waiting"], st["test"]["retrying"], st["test"]["failed"],
               st["test"]["applied"], st["test"]["ignored"]) == (2, 1, 1, 1, 1)
              and st["live"]["applied"] == 1 and st["test"]["last_received"] is not None, st)
        _, only = await call("GET", "/api/config/payments/notices?state=failed", "config", me)
        _, live = await call("GET", "/api/config/payments/notices?mode=live", "config", me)
        check("it can be narrowed to one state or one mode",
              [x["event"] for x in only["notices"]] == [e81["id"]]
              and [x["event"] for x in live["notices"]] == [e84["id"]])
        page1 = await paynotices.listing(limit=4)
        page2 = await paynotices.listing(limit=4, before=page1["next"])
        check("and read on in pages",
              page1["more"] and len(page1["notices"]) == 4 and not page2["more"]
              and [x["event"] for x in page2["notices"]] == [e81["id"], e80["id"]], page2)
        status, body = await call("GET", "/api/config/payments", "config", me)
        check("the Payments page carries the same counts",
              status == 200 and body["notices"]["modes"]["test"]["failed"] == 1
              and body["notices"]["keep_days"] == 90, body.get("notices"))

        fid = by[e81["id"]]["id"]
        status, body = await call("POST", f"/api/config/payments/notices/{fid}/again",
                                  "config", me, {})
        s2, b2 = await call("POST", "/api/config/payments/test/missed", "config", me, {})
        check("running a notice again, or asking Stripe for missed ones, needs the "
              "session unlocked",
              (status, body.get("error")) == (403, "locked")
              and (s2, b2.get("error")) == (403, "locked")
              and (await row(e81["id"]))["state"] == "failed" and len(fake.requests) == asked,
              (status, s2))
        await call("POST", "/api/config/unlock", "config", me, {"code": await new_code()})
        status, body = await call("POST", f"/api/config/payments/notices/{fid}/again",
                                  "config", me, {})
        r = await row(e81["id"])
        check("unlocked, the owner puts a failed notice back in the queue with a full "
              "set of tries",
              status == 200 and body["notice"]["state"] == "received"
              and r["state"] == "received" and r["attempts"] == 0 and r["done"] is None
              and r["note"] == "run again by the owner", (status, body, r))
        s1, b1 = await call("POST", f"/api/config/payments/notices/{fid}/again", "config", me, {})
        s2, _ = await call("POST", f"/api/config/payments/notices/{by[e80['id']]['id']}/again",
                           "config", me, {})
        s3, _ = await call("POST", "/api/config/payments/notices/999999/again", "config", me, {})
        check("only a failed one: not one that is waiting, not one that was applied, "
              "not one that does not exist",
              (s1, b1.get("error"), s2, s3) == (409, "not_again", 409, 404), (s1, s2, s3))
        fake.event("test", "invoice.paid", invoice(90, "cus_N"))
        status, body = await call("POST", "/api/config/payments/test/missed", "config", me, {})
        check("unlocked, the owner has Stripe asked for missed notices and is told how "
              "many were new",
              status == 200 and body["new"] >= 1 and body["seen"] >= body["new"]
              and any(r["about"] == "in_90" for r in await rows()), (status, body))
        s1, _ = await call("POST", "/api/config/payments/sandbox/missed", "config", me, {})
        fake.fail(503, times=9)
        s2, b2 = await call("POST", "/api/config/payments/test/missed", "config", me, {})
        fake._script.clear()
        check("a mode that is not one is not found; Stripe being down is said plainly",
              s1 == 404 and s2 == 502 and b2.get("error") == "stripe_down", (s1, s2, b2))

        await vault.clear("stripe.webhook.test")
        fake.event("test", "invoice.paid", invoice(91, "cus_O"), delivered=True)
        status, body = await call("POST", "/api/config/payments/test/connect", "config", me,
                                  {"code": await new_code()})
        check("connecting with a new address at once asks for what the last days held, "
              "since Stripe had nowhere to send it",
              status == 200 and body["endpoint"]["did"] == "replaced"
              and body["missed"]["new"] >= 1
              and any(r["about"] == "in_91" for r in await rows()),
              (status, body.get("endpoint"), body.get("missed")))

        async with db.session() as s:
            entries = (await s.execute(select(AuditEntry).order_by(AuditEntry.id))).scalars().all()
            words = [(e.actor, e.action, e.detail or "", e.door) for e in entries]
        mine = [w for w in words if w[1] == "config.payments"]
        check("the business log says who ran which notice again and who asked Stripe",
              any(f"ran notice {e81['id']} (invoice.paid, test) again" in w[2] for w in mine)
              and any("asked Stripe (test) for missed notices" in w[2] for w in mine)
              and all(w[0] == "chief" and w[3] == "config" for w in mine), mine[-4:])
        check("...and nothing a notice said, and no key or secret, is in it",
              not any(PRIVATE in w[2] or any(m in w[2] for m in SECRETS) for w in words))

    # --- 8. what a notice said is not kept for ever -----------------------------------
    await wipe()
    T = time.time()

    async def fine(notice):
        return None
    paynotices.on("invoice.paid")(fine)
    old, _ = await deliver("invoice.paid", invoice(200, "cus_P"), now=T)
    new, _ = await deliver("invoice.paid", invoice(201, "cus_Q"), now=T)
    await paynotices.drain(now=T)
    waiting, _ = await deliver("invoice.voided", invoice(202, "cus_R"), now=T)
    async with db.session() as s:
        await s.execute(update(WebhookEvent).where(WebhookEvent.event_id == old["id"])
                        .values(done_at=db.from_epoch(T - 91 * 86400)))
        await s.execute(update(WebhookEvent).where(WebhookEvent.event_id == new["id"])
                        .values(done_at=db.from_epoch(T - 89 * 86400)))
    cleared = await paynotices.prune(now=T)
    ro, rn, rw = [await row(e["id"]) for e in (old, new, waiting)]
    check("ninety days after a notice was dealt with, what it said is blanked; the row "
          "stays, so the notice is still known",
          cleared == 1 and ro["payload"] is None and ro["state"] == "applied"
          and ro["about"] == "in_200", (cleared, ro))
    check("...a younger one and one still waiting keep theirs",
          rn["payload"] == new and rw["payload"] == waiting)
    body, sig = fake.signed("test", old)
    check("...and Stripe delivering the old one again changes nothing",
          (await paynotices.receive("test", body, sig))["new"] is False
          and await paynotices.prune(now=T) == 0)
    async with db.session() as s:
        await s.execute(update(WebhookEvent).where(WebhookEvent.event_id == old["id"])
                        .values(state="failed"))
    try:
        await paynotices.again((await row(old["id"]))["id"])
        said = ""
    except paynotices.NotAgain as e:
        said = str(e)
    check("a failed notice whose content is gone cannot be run again, and says why",
          "too old" in said, said)

    # --- 9. the loop ------------------------------------------------------------------
    await wipe()
    for world in fake.worlds.values():      # nothing for its catch-up round to find
        world.events.clear()
    seen_by_loop = []

    async def note(notice):
        seen_by_loop.append(notice.event_id)
    paynotices.on("invoice.paid")(note)
    loop = asyncio.create_task(paynotices.run_forever())
    await asyncio.sleep(0.05)
    started = time.monotonic()
    e, _ = await deliver("invoice.paid", invoice(300, "cus_S"))
    for _ in range(400):
        if seen_by_loop:
            break
        await asyncio.sleep(0.005)
    took = time.monotonic() - started
    check("the worker's loop applies a notice as soon as it is stored, without waiting "
          "for its next round",
          seen_by_loop == [e["id"]] and took < 2 < paynotices.IDLE_SECONDS, took)
    loop.cancel()
    try:
        await loop
    except asyncio.CancelledError:
        pass
    check("...and stops cleanly when the process does", loop.cancelled() or loop.done())

    # --- 10. nothing leaks ------------------------------------------------------------
    text = "\n".join(kept.lines)
    check("in everything logged during all of the above there is no key, no signing "
          "secret and nothing a notice said",
          not any(m in text for m in SECRETS) and PRIVATE not in text
          and whsec["test"] not in text and whsec["live"] not in text,
          [line for line in kept.lines if PRIVATE in line or any(m in line for m in SECRETS)][:3])

    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


def _raises(fn, kind):
    try:
        fn()
    except kind:
        return True
    return False


if __name__ == "__main__":
    ok = asyncio.run(main_())
    sys.exit(0 if ok else 1)
