#!/usr/bin/env python3
"""The Stripe client: how BlessForge asks, and how it tells a real notice from a forged one.

What must hold (app/stripeapi.py):

  * a request goes out with its mode's key and no other, in one fixed API
    version; a key that belongs to the other mode is not used, and an answer
    marked as the other mode is not believed;
  * anything that makes or changes something carries a once-only key, and
    every retry of it carries the same one;
  * only what is safe to try again is tried again (a lost connection, a
    busy or failing Stripe, "that key is still running"), a refusal is not,
    and a caller can tell "refused" from "nobody knows what happened";
  * a key is never in an error, a log line or anything else that leaves;
  * a notice's signature is checked the way Stripe's own library checks it,
    on the exact bytes: a changed body, a wrong secret, an old or post-dated
    signature and a missing one are all refused.

Offline, against the stand-in Stripe (dev/tools/_fakestripe.py). SQLite in a
temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_stripeapi.py
"""
import asyncio
import io
import logging
import os
import sys

os.environ["ENGINE"] = "mock"
os.environ.pop("REDIS_URL", None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402

from _fakestripe import FakeStripe, _nest  # noqa: E402
from app import db, stripeapi, vault  # noqa: E402
from app.db.models import Secret  # noqa: E402

out = []

# Made-up keys of the right shapes. None of them was ever issued by anybody.
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
SK_LIVE = "sk_live_" + "z9Y8x7W6v5U4t3S2r1Q0pOnM"
RK_TEST = "rk_test_" + "m1N2b3V4c5X6z7L8k9J0hGfD"


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def err(coro):
    try:
        await coro
    except stripeapi.StripeError as e:
        return e
    except ValueError as e:
        return e
    return None


async def main() -> bool:
    await _dbtest.fresh()
    fake = FakeStripe()
    stripeapi.transport = fake.transport
    waits = []

    async def no_sleep(seconds):
        waits.append(seconds)
    stripeapi.sleep = no_sleep

    logs = io.StringIO()
    handler = logging.StreamHandler(logs)
    logging.getLogger("blessforge.stripe").addHandler(handler)
    logging.getLogger("blessforge.stripe").setLevel(logging.INFO)

    # --- 1. the form encoding ---------------------------------------------------------
    pairs = stripeapi.encode({"url": "https://x.example/h", "enabled_events": ["a.b", "c.d"],
                              "metadata": {"order": 7}, "on": True, "off": False,
                              "none": None, "line_items": [{"price": "p_1", "quantity": 1}]})
    check("nested things are spelled out the way Stripe reads them",
          pairs == [("url", "https://x.example/h"), ("enabled_events[0]", "a.b"),
                    ("enabled_events[1]", "c.d"), ("metadata[order]", "7"), ("on", "true"),
                    ("off", "false"), ("line_items[0][price]", "p_1"),
                    ("line_items[0][quantity]", "1")], pairs)
    check("...and the stand-in reads them back the same",
          _nest(pairs) == {"url": "https://x.example/h", "enabled_events": ["a.b", "c.d"],
                           "metadata": {"order": "7"}, "on": "true", "off": "false",
                           "line_items": [{"price": "p_1", "quantity": "1"}]}, _nest(pairs))
    check("an id is letters, digits and underscores, or it is not put in a path",
          stripeapi.ident("we_1AbC") == "we_1AbC"
          and not any(_is_ident(bad) for bad in ("", "a/b", "../x", "a b", "a?b", "x" * 200)))

    # --- 2. no key, the wrong key ---------------------------------------------------------
    e = await err(stripeapi.get("test", "/v1/account"))
    check("with no key saved, nothing is sent and the caller is told so",
          isinstance(e, stripeapi.StripeError) and e.kind == "no_key" and not fake.requests,
          e)
    acct_test = fake.account(SK_TEST)
    acct_live = fake.account(SK_LIVE, name="The real shop")
    await vault.put("stripe.secret.test", SK_TEST, by=None)
    await vault.put("stripe.secret.live", SK_LIVE, by=None)

    got = await stripeapi.get("test", "/v1/account")
    sent = fake.requests[-1]
    check("a test request goes out with the test key", sent["key"] == SK_TEST
          and got["id"] == acct_test, sent)
    check("...in the one pinned API version", sent["version"] == stripeapi.VERSION
          and stripeapi.VERSION == "2026-11-18.endive", sent["version"])
    got = await stripeapi.get("live", "/v1/account")
    check("a live request goes out with the live key, to the other world",
          fake.requests[-1]["key"] == SK_LIVE and got["id"] == acct_live != acct_test)

    # A test key that somehow sits in the live slot (the vault refuses to
    # save one; this is the database edited by hand).
    async with db.session() as s:
        row = await s.get(Secret, "stripe.secret.live")
        row.sealed = vault._seal("stripe.secret.live", SK_TEST)
    before = len(fake.requests)
    e = await err(stripeapi.get("live", "/v1/account"))
    check("a test key found in the live slot is not used: nothing is sent",
          isinstance(e, stripeapi.StripeError) and e.kind == "wrong_mode"
          and len(fake.requests) == before, e)
    await vault.put("stripe.secret.live", SK_LIVE, by=None)

    # An answer from the wrong world (Stripe would have to be wrong, or the
    # request to have gone somewhere it should not).
    fake.worlds["test"].endpoints["we_x"] = {"id": "we_x", "object": "webhook_endpoint",
                                             "livemode": True, "url": "https://a.example"}
    e = await err(stripeapi.get("test", "/v1/webhook_endpoints/we_x"))
    check("an answer marked live to a test request is refused, not used",
          isinstance(e, stripeapi.StripeError) and e.kind == "wrong_mode", e)
    del fake.worlds["test"].endpoints["we_x"]

    fake.keys.pop(SK_TEST)
    before = len(fake.requests)
    e = await err(stripeapi.get("test", "/v1/account"))
    check("a key Stripe does not know is `key_refused`, asked once",
          isinstance(e, stripeapi.StripeError) and e.kind == "key_refused" and e.status == 401
          and len(fake.requests) == before + 1, e)
    check("...and the error does not repeat the key, masked or not",
          "sk_test" not in str(e) and "(a key)" in str(e), str(e))
    fake.account(SK_TEST)

    # --- 3. what a caller may not do --------------------------------------------------------
    check("a POST without a once-only key is not sent",
          isinstance(await err(stripeapi.call("test", "POST", "/v1/webhook_endpoints", {})),
                     ValueError))
    check("a path outside /v1, or with a query or dots in it, is not sent",
          all([isinstance(await err(stripeapi.get("test", p)), ValueError)
               for p in ("/v2/x", "v1/account", "/v1/../v1/account", "/v1/account?a=1",
                         "https://evil.example/v1/account")]))
    check("a mode other than test or live is not one",
          isinstance(await err(stripeapi.get("prod", "/v1/account")), ValueError))

    # --- 4. once-only keys and retries ------------------------------------------------------
    make = {"url": "https://shop.example/hook", "enabled_events": ["invoice.paid"]}
    waits.clear()
    fake.drop(times=2)
    n = len(fake.requests)
    made = await stripeapi.post("test", "/v1/webhook_endpoints", make, once="order-1:hook")
    tries = fake.requests[n:]
    check("a connection lost twice is tried a third time, and succeeds",
          len(tries) == 3 and made["id"].startswith("we_") and len(waits) == 2, len(tries))
    check("...with the same once-only key on every try",
          {t["once"] for t in tries} == {"order-1:hook"})
    check("...waiting longer the second time", 0 < waits[0] < waits[1] <= 5.25, waits)

    # The connection dies AFTER Stripe did it: the retry must not do it twice.
    count = len(fake.worlds["test"].endpoints)
    fake.drop(times=1, after=True)
    again = await stripeapi.post("test", "/v1/webhook_endpoints", make, once="order-2:hook")
    check("a request Stripe carried out before the connection died is not carried out twice",
          len(fake.worlds["test"].endpoints) == count + 1
          and again["secret"].startswith("whsec_"), len(fake.worlds["test"].endpoints))
    same = await stripeapi.post("test", "/v1/webhook_endpoints", make, once="order-2:hook")
    check("...and asking again with that key gives the first answer back, secret and all",
          same["id"] == again["id"] and same["secret"] == again["secret"]
          and len(fake.worlds["test"].endpoints) == count + 1)
    e = await err(stripeapi.post("test", "/v1/webhook_endpoints",
                                 {**make, "url": "https://other.example/hook"},
                                 once="order-2:hook"))
    check("the same key with a different request is refused, not run",
          isinstance(e, stripeapi.StripeError) and e.kind == "invalid"
          and len(fake.worlds["test"].endpoints) == count + 1, e)

    n = len(fake.requests)
    fake.drop(times=5)
    e = await err(stripeapi.post("test", "/v1/webhook_endpoints", make, once="order-3:hook"))
    check("after three lost connections it gives up: unreachable, and outcome unknown",
          isinstance(e, stripeapi.StripeError) and e.kind == "unreachable" and e.unknown
          and len(fake.requests) - n == 3, e)
    fake._script.clear()
    e = None
    fake.drop(times=3)
    e = await err(stripeapi.get("test", "/v1/account"))
    check("...a read that got no answer is unreachable, with nothing left unknown",
          isinstance(e, stripeapi.StripeError) and e.kind == "unreachable" and not e.unknown)
    fake._script.clear()

    async def tried(status, *, method="GET", headers=None, times=5):
        fake._script.clear()
        fake.fail(status, times=times, headers=headers)
        start = len(fake.requests)
        if method == "GET":
            got = await err(stripeapi.get("test", "/v1/account"))
        else:
            got = await err(stripeapi.post("test", "/v1/webhook_endpoints", make,
                                           once=f"t-{status}-{len(fake.requests)}"))
        fake._script.clear()
        return len(fake.requests) - start, got

    n, e = await tried(400)
    check("a refusal (400) is final: asked once", n == 1 and e.kind == "invalid", (n, e))
    n, e = await tried(402, method="POST")
    check("...so is a payment that did not go through (402)", n == 1 and e.kind == "failed"
          and not e.unknown, (n, e))
    n, e = await tried(403)
    check("...and a key without the permission (403)", n == 1 and e.kind == "forbidden")
    n, e = await tried(429)
    check("too many requests (429) is tried three times", n == 3 and e.kind == "busy", (n, e))
    n, e = await tried(409, method="POST")
    check("\"that key is still running\" (409) is tried again with the same key",
          n == 3 and e.kind == "conflict", (n, e))
    n, e = await tried(503)
    check("a failing Stripe (503) is tried three times for a read",
          n == 3 and e.kind == "stripe_down" and not e.unknown, (n, e))
    n, e = await tried(503, method="POST")
    check("...and for a write, which may have happened: outcome unknown",
          n == 3 and e.kind == "stripe_down" and e.unknown, (n, e))
    n, e = await tried(500, method="POST")
    check("a 500 to a write is not asked again: Stripe would only repeat it for that key",
          n == 1 and e.kind == "stripe_down" and e.unknown, (n, e))
    n, e = await tried(500)
    check("...a 500 to a read is", n == 3, n)
    n, e = await tried(503, headers={"stripe-should-retry": "false"})
    check("Stripe saying \"do not retry\" is obeyed", n == 1, n)
    n, e = await tried(400, headers={"stripe-should-retry": "true"}, times=1)
    check("Stripe saying \"retry\" is obeyed, and the second try succeeds",
          n == 2 and e is None, (n, e))
    waits.clear()
    n, e = await tried(429, headers={"retry-after": "2"}, times=1)
    check("a wait Stripe asks for is kept (within reason)",
          n == 2 and e is None and 2 <= waits[0] <= 2.25, waits)
    waits.clear()
    n, e = await tried(429, headers={"retry-after": "3600"}, times=1)
    check("...and an unreasonable one is cut to five seconds", 5 <= waits[0] <= 5.25, waits)

    fake.garble(times=1)
    before = len(fake.requests)
    e = await err(stripeapi.post("test", "/v1/webhook_endpoints", make, once="garbled-1"))
    check("an answer that is not JSON (a gateway's error page) is tried again",
          e is None and len(fake.requests) == before + 2, e)
    fake.garble(times=5)
    e = await err(stripeapi.post("test", "/v1/webhook_endpoints", make, once="garbled-2"))
    check("...and if that is all that comes, it is Stripe being down, outcome unknown",
          isinstance(e, stripeapi.StripeError) and e.kind == "stripe_down" and e.unknown
          and "<html>" not in str(e), e)
    fake._script.clear()

    # --- 5. errors carry what is needed, and never a key ---------------------------------
    e = await err(stripeapi.get("test", "/v1/webhook_endpoints/we_nope"))
    check("an error carries Stripe's code, the parameter and the request's number",
          e.kind == "invalid" and e.status == 404 and e.code == "resource_missing"
          and e.param == "id" and e.request_id.startswith("req_"), vars(e))
    fake.account(RK_TEST)
    fake.restrict(RK_TEST, "account:read")
    await vault.put("stripe.secret.test", RK_TEST, by=None)
    e = await err(stripeapi.post("test", "/v1/webhook_endpoints", make, once="rk-1"))
    check("a restricted key without the permission is `forbidden`, naming the permission",
          e.kind == "forbidden" and "rak_webhook_endpoints_write" in str(e), str(e))
    check("...and Stripe's masked copy of the key is taken out of the sentence",
          "rk_test" not in str(e) and "(a key)" in str(e), str(e))
    await vault.put("stripe.secret.test", SK_TEST, by=None)
    check("scrubbing takes out every kind of key, whole",
          stripeapi.scrub(f"a {SK_LIVE} b whsec_abc123 c pk_live_xyz d rk_test_9*****Zz")
          == "a (a key) b (a key) c (a key) d (a key)")
    text = logs.getvalue()
    check("no key is in any log line this run wrote",
          all(k not in text for k in (SK_TEST, SK_LIVE, RK_TEST, "sk_", "rk_"))
          and "stripe test GET /v1/account" in text, text[-300:])
    check("...and no request's parameters are (they can hold names and addresses)",
          "shop.example" not in text and "enabled_events" not in text)

    # --- 6. a list, page by page ------------------------------------------------------------
    pages = [
        {"object": "list", "has_more": True, "data": [{"id": "a"}, {"id": "b"}]},
        {"object": "list", "has_more": True, "data": [{"id": "c"}]},
        {"object": "list", "has_more": False, "data": [{"id": "d"}]}]
    asked = []

    def paged(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        return httpx.Response(200, json=pages[len(asked) - 1])
    stripeapi.transport = httpx.MockTransport(paged)
    seen = [item["id"] async for item in stripeapi.each("test", "/v1/things", {"type": "x"})]
    check("a list is followed to its end, each page starting after the last item seen",
          seen == ["a", "b", "c", "d"]
          and asked == [{"type": "x", "limit": "100"},
                        {"type": "x", "limit": "100", "starting_after": "b"},
                        {"type": "x", "limit": "100", "starting_after": "c"}], asked)
    asked.clear()
    seen = [item["id"] async for item in stripeapi.each("test", "/v1/things", most=3)]
    check("...and stops at the most it was asked for", seen == ["a", "b", "c"], seen)
    stripeapi.transport = fake.transport

    # --- 7. the signature on a notice -------------------------------------------------------
    # Worked out with Stripe's own Python library (17.1.0) and checked by its
    # verifier: these are not this program agreeing with itself.
    vectors = [
        ("whsec_test_secret_for_vectors_0001", 1796500000,
         b'{"id":"evt_1","object":"event","type":"invoice.paid"}',
         "54b682fa6f31e41387d07333e265438ad7883e584007fde0b8bb211abcbddd67"),
        ("whsec_another/secret+with=chars", 1796512345,
         '{"id":"evt_2","object":"event","type":"x","note":"café ☃"}'.encode(),
         "90bd412837e94655bedd1bb1612345e281b045e1650a593c8970824e1f38dc7d"),
        ("whsec_k", 1, b"",
         "9b577cdcfebd90e6609a0224fd60950773e33e2cefb13987940345ef0792161d")]
    check("signatures come out as Stripe's own library makes them",
          all(stripeapi.signature(body, secret, t) == sig for secret, t, body, sig in vectors))
    secret, t, body, sig = vectors[0]
    head = f"t={t},v1={sig}"

    def bad(payload, header, key=secret, now=t + 10, **kw):
        try:
            stripeapi.verify(payload, header, key, now=now, **kw)
        except stripeapi.BadSignature as e:
            return e.reason
        return None

    check("a notice signed by Stripe is accepted, and says when it was signed",
          stripeapi.verify(body, head, secret, now=t + 10) == t)
    check("one changed byte in the body is refused",
          bad(body.replace(b"paid", b"pai d"), head) == "mismatch"
          and bad(body + b" ", head) == "mismatch")
    check("another secret is refused", bad(body, head, key=secret + "x") == "mismatch")
    check("a changed timestamp is refused (it is part of what is signed)",
          bad(body, f"t={t + 1},v1={sig}", now=t + 10) == "mismatch")
    check("a right signature older than five minutes is refused",
          bad(body, head, now=t + 301) == "old" and bad(body, head, now=t + 300) is None)
    check("...and one dated more than five minutes ahead",
          bad(body, head, now=t - 301) == "old" and bad(body, head, now=t - 299) is None)
    check("no header, an empty one or an enormous one is refused",
          bad(body, None) == "missing" and bad(body, "") == "missing"
          and bad(body, "t=1," + "v1=a," * 600) == "missing")
    check("a header without a time, without a signature, or with two times is refused",
          bad(body, f"v1={sig}") == "malformed" and bad(body, f"t={t}") == "malformed"
          and bad(body, f"t={t},t={t},v1={sig}") == "malformed"
          and bad(body, f"t=soon,v1={sig}") == "malformed"
          and bad(body, f"t={t},v0={sig}") == "malformed")
    check("while a secret is being replaced there are two signatures: either is enough",
          bad(body, f"t={t},v1={'0' * 64},v1={sig}") is None
          and bad(body, f"t={t}, v1={sig}, v0=whatever") is None
          and bad(body, f"t={t},v1={'0' * 64},v1={'f' * 64}") == "mismatch")
    check("a signature with characters that are not hex is simply wrong, not a crash",
          bad(body, f"t={t},v1=café") == "mismatch" and bad(body, f"t={t},v1=") == "mismatch")

    # What the stand-in signs is what this accepts: the suites that deliver
    # notices rest on that.
    fake.clock = lambda: 1796600000.0
    event = fake.event("test", "invoice.paid", {"id": "in_1", "object": "invoice"})
    hook_secret = list(fake.worlds["test"].secrets.values())[-1]
    payload, header = fake.signed("test", event)
    check("a notice the stand-in signs passes, and reads back as the event",
          stripeapi.verify(payload, header, hook_secret, now=1796600005.0) == 1796600000
          and stripeapi.parse(payload)["id"] == event["id"])
    check("...and is marked with its mode and the pinned version",
          event["livemode"] is False and "api_version" in event)
    check("a body that is not an event is not read as one",
          all(_parses(p) is False for p in (b"", b"[]", b"{}", b'{"object":"event"}',
                                           b'{"object":"charge","id":"x","type":"y"}',
                                           b"\xff\xfe")))

    logging.getLogger("blessforge.stripe").removeHandler(handler)
    stripeapi.transport = None
    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed")
    return passed == len(out)


def _is_ident(value) -> bool:
    try:
        stripeapi.ident(value)
    except ValueError:
        return False
    return True


def _parses(payload) -> bool:
    try:
        stripeapi.parse(payload)
    except ValueError:
        return False
    return True


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
