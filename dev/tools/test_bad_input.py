"""Input that makes no sense is refused, never "the server failed".

A request can carry anything: a number larger than any row's id, text with
a NUL byte or half a character in it, digits of another script, a header
that is not plain ASCII. None of it may be answered with a 500. A 500 is
what a real fault looks like: it pages the owner, it hides real faults among
noise, and at the address Stripe calls it is not counted as the refusal it
is.

What has to hold, on both databases (Postgres refuses more than SQLite: a
number past its column, a NUL in text):

  * the address Stripe calls refuses a signature whose time is not plain
    digits ("t=²"), and counts it;
  * a two-factor code typed in another script's digits is the same code;
    one that is not a number is "not right";
  * a sign-in challenge that was not made here is "expired or not valid",
    whatever it holds, at every address, with nobody signed in;
  * a request token or a device id that is not plain ASCII is a "no";
  * an id too large for the database, a NUL in a path or in typed text, and
    half a character in typed text are answered 400 or 404 at the console,
    config and support addresses, also where the guard itself reads them;
  * what the database says that is NOT about a value (a broken rule, a lost
    connection) is still an error.

    python dev/tools/test_bad_input.py
"""
import asyncio
import sys
import time

import test_refunds as tr  # noqa: E402 -- sets the environment and a temp database
import _dbtest  # noqa: E402,F401 -- the same temp database; marks a database suite

import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app import (abuse, access, auth, db, mail, paynotices, schedules,  # noqa: E402
                 stripeapi, stripelink, support, surfaces, throttle, unlock, vault)
from app import main  # noqa: E402
from app.db.models import Meta, User  # noqa: E402

check, out, PW, HOSTS, SK_TEST = tr.check, tr.out, tr.PW, tr.HOSTS, tr.SK_TEST
HUGE = "99999999999999999999999"        # past any integer a database holds
PAST_INT = "3000000000"                 # past a row's id on Postgres, not on SQLite
ARABIC = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
WIDE = str.maketrans("0123456789", "０１２３４５６７８９")


async def main_():
    print(f"(database: {tr._dbtest.label()})")
    await tr._dbtest.fresh()
    fake = tr.FakeStripe()
    stripeapi.transport = fake.transport
    mail.transport = lambda to, subject, body: None

    # --- the pieces on their own -------------------------------------------------------
    said = []
    for header in ("t=²,v1=abc", "t=١٢٣,v1=abc", "t=,v1=abc", "t=1" + "0" * 12 + ",v1=abc"):
        try:
            stripeapi.verify(b"{}", header, "whsec_x")
            said.append("taken")
        except stripeapi.BadSignature as e:
            said.append(str(e))
        except Exception as e:      # noqa: BLE001 -- what this suite is about
            said.append(type(e).__name__)
    check("a notice whose signature time is not plain digits is a bad signature, not an "
          "error", said == ["malformed"] * 4, said)

    secret = "JBSWY3DPEHPK3PXP" * 2
    now = time.time()
    code = access.code_at(secret, now)
    step = access.match_code(secret, code, now)
    check("a two-factor code typed in another script's digits is the same code",
          step is not None and access.match_code(secret, code.translate(ARABIC), now) == step
          and access.match_code(secret, code.translate(WIDE), now) == step
          and access.match_code(secret, f" {code[:3]} {code[3:]} ", now) == step)
    wrong = str((int(code) + 1) % 1000000).zfill(6)
    check("...one that is not the code, or not a number at all, is no code",
          access.match_code(secret, wrong.translate(ARABIC), now) is None
          and access.match_code(secret, "²²²²²²", now) is None
          and access.match_code(secret, "１２３", now) is None)
    token = "a-session-token"
    check("a request token that is not plain ASCII is a no, the right one a yes",
          access.csrf_ok(token, "é" * 40) is False and access.csrf_ok(token, "‮") is False
          and access.csrf_ok(token, access.csrf_token(token)) is True)
    cron = []
    for text in ("*/² * * * *", "*/٥ * * * *", "*/5 * * * *"):
        try:
            schedules._field(text.split()[0], 0)
            cron.append("taken")
        except schedules.ScheduleError:
            cron.append("refused")
        except Exception as e:      # noqa: BLE001
            cron.append(type(e).__name__)
    check("a schedule's step in digits that are not a number is refused as a bad step",
          cron[0] == "refused" and cron[1] == "refused" and cron[2] == "taken", cron)

    # --- people, signed in -------------------------------------------------------------
    async def none(*a, **k):
        return 0
    throttle.attempt = none             # this is not about waiting
    throttle.waiting = none
    await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                           must_change=False)
    setup = await access.begin_setup("chief", PW)
    await access.enable("chief", access.code_at(setup["secret"], time.time()))
    chief = await auth.find_user("chief")
    await auth.create_user(username="sue", password=PW, role="support", display="Sue",
                           must_change=False, staff=True)
    sue_setup = await access.begin_setup("sue", PW)
    await access.enable("sue", access.code_at(sue_setup["secret"], time.time()))
    sue = await auth.find_user("sue")
    ann = await tr.customer("ann@example.org")
    fake.account(SK_TEST, name="Fox Hosting")
    await vault.put("stripe.secret.test", SK_TEST, by=chief["id"])
    await stripelink.connect("test", by=chief["id"])
    main._open_state.update(open=True, at=time.monotonic())

    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app,
                                                           raise_app_exceptions=False),
                             base_url="http://app")
    cookies, tokens = {}, {}
    for door, who in (("console", ann), ("config", chief), ("support", sue),
                      ("panel", chief)):
        tokens[door], _ = await auth.start_session(who, door=door)
        cookies[door] = f"{surfaces.cookie_name(door, False)}={tokens[door]}"

    async def far(*a, **k):
        return time.time() + 600
    unlock.require = far                # the owner's session, unlocked

    async def call(door, method, path, *, body=None, raw=None, headers=None, anon=False):
        # A header is bytes on the wire, read back as Latin-1.
        h = {"host": HOSTS[door], **{k: v if v.isascii() else v.encode("latin-1")
                                     for k, v in (headers or {}).items()}}
        if not anon and door in cookies:
            h["cookie"] = cookies[door]
        if raw is not None:
            h["content-type"] = "application/json"
            r = await http.request(method, path, content=raw, headers=h)
        else:
            r = await http.request(method, path, json=body, headers=h)
        try:
            detail = r.json()
        except ValueError:
            detail = {}
        return r.status_code, detail if isinstance(detail, dict) else {}

    def fine(results, allowed=(400, 401, 403, 404, 405, 409, 410, 422)):
        return all(status in allowed for status, _ in results)

    # --- the address Stripe calls --------------------------------------------------------
    before = (await paynotices.refused_counts())["test"]["count"]
    got = [await call("console", "POST", "/api/hooks/stripe/test", raw=b"{}", anon=True,
                      headers={"stripe-signature": sig})
           for sig in ("t=²,v1=abc", "t=¹²³,v1=abc")]
    after = (await paynotices.refused_counts())["test"]["count"]
    check("the address Stripe calls answers a signature time that is not plain digits "
          "with 400, and counts it as a refused call",
          [s for s, _ in got] == [400, 400] and after - before == 2, (got, before, after))

    # --- signing in ------------------------------------------------------------------------
    real = access.make_challenge(chief)[0]
    forged = ["²." + real.split(".", 1)[1], "1.²." + ".".join(real.split(".")[2:]),
              ".".join(real.split(".")[:3]) + ".é", ".".join(real.split(".")[:3]) + ".‮",
              f"{HUGE}.9999999999.x.y", f"{PAST_INT}.9999999999.x.y",
              "1.9999999999999999999999.x.y", "", "....", "\x00.1.x.y"]
    got = []
    for door in ("config", "console", "panel"):
        for challenge in forged:
            got.append(await call(door, "POST", "/api/auth/login/2fa", anon=True,
                                  body={"challenge": challenge, "code": "123456"}))
    half = ".".join(real.split(".")[:3]).encode() + b".\\ud800"
    got.append(await call("config", "POST", "/api/auth/login/2fa", anon=True,
                          raw=b'{"challenge": "' + half + b'", "code": "123456"}'))
    check("a sign-in challenge that was not made here is refused as expired or not valid, "
          "whatever it holds, at every address",
          all(s == 401 for s, _ in got), sorted({s for s, _ in got}))

    async def fresh_step():
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
    await fresh_step()
    status, first = await call("config", "POST", "/api/auth/login", anon=True,
                               body={"username": "chief", "password": PW})
    challenge = first.get("challenge") or ""
    typed = access.code_at(setup["secret"], time.time()).translate(ARABIC)
    signed = await call("config", "POST", "/api/auth/login/2fa", anon=True,
                        body={"challenge": challenge, "code": typed})
    check("the owner signs in with the code typed on a keyboard of another script",
          status == 200 and bool(challenge) and signed[0] == 200, (status, signed))
    not_a_code = await call("config", "POST", "/api/auth/login/2fa", anon=True,
                            body={"challenge": access.make_challenge(chief)[0],
                                  "code": "²²²²²²"})
    check("...and digits that are no number are a wrong code", not_a_code[0] == 401,
          not_a_code)

    # --- a device, the request token ---------------------------------------------------
    got = [await call("console", "DELETE", "/api/auth/devices/" + bad)
           for bad in ("%C3%A9", "%E2%80%AE", "x" * 300, "%00")]
    devices = await auth.devices(ann["id"], None)
    check("a device id that is not plain ASCII names no device, and nobody is signed out",
          fine(got, (400, 404)) and len(devices) == 1, got)
    browser = {"origin": f"http://{HOSTS['console']}", "sec-fetch-site": "same-origin"}
    got = await call("console", "POST", "/api/console/shop/quote", body={},
                     headers={**browser, surfaces.CSRF_HEADER: "é" * 40})
    good = await call("console", "POST", "/api/console/shop/quote", body={},
                      headers={**browser,
                               surfaces.CSRF_HEADER: access.csrf_token(tokens["console"])})
    check("a request token that is not plain ASCII is refused as an out-of-date page",
          got[0] == 403 and got[1].get("error") == "csrf" and good[0] != 403, (got, good))

    # --- numbers and text the database cannot hold ------------------------------------
    paths = [("GET", "/api/console/orders/%00"), ("POST", "/api/console/orders/%00/pay"),
             ("POST", "/api/console/orders/%00/cancel"),
             ("GET", "/api/console/billing/%00"), ("POST", "/api/console/billing/%00/refund"),
             ("GET", f"/api/console/billing/invoices/{HUGE}/pdf"),
             ("GET", f"/api/console/billing/invoices/{PAST_INT}/pdf"),
             ("POST", f"/api/console/allowances/{HUGE}/server"),
             ("POST", f"/api/console/allowances/{PAST_INT}/server"),
             ("GET", f"/api/console/legal/terms?version={HUGE}"),
             ("GET", f"/api/console/legal/terms?version={PAST_INT}"),
             ("GET", "/api/console/support/tickets/%00"),
             # Where the guard itself looks the server up, before any route.
             ("GET", "/api/instances/%00/status"), ("POST", "/api/instances/%00/command"),
             ("GET", "/api/instances/a%00b/files")]
    got = [await call("console", m, p, body={} if m == "POST" else None) for m, p in paths]
    check("at the console, an id too large for the database or a NUL in a path is refused, "
          "also where the guard reads it",
          fine(got), [(p, s) for (m, p), (s, _) in zip(paths, got) if s >= 500 or s == 200])
    typed = [b'{"plan": "a\\u0000b", "term": "month", "currency": "eur"}',
             b'{"plan": "\\ud800", "term": "month", "currency": "eur"}',
             b'{"plan": "nut-1", "term": "month", "currency": "eur", "coupon": "\\u0000"}',
             b'{"plan": "nut-1", "term": "month", "currency": "eur", "coupon": "\\udfff"}']
    got = [await call("console", "POST", "/api/console/shop/quote", raw=raw) for raw in typed]
    got += [await call("console", "POST", "/api/console/support/tickets",
                       raw=b'{"category": "other", "subject": "half \\ud83d", "body": '
                           b'"a \\u0000 and half a character \\ud83d here"}')]
    check("...and typed text with a NUL or half a character in it",
          all(s < 500 for s, _ in got), got)
    # The older routes of a server (its console, files and players), which a
    # customer and support under a grant reach too: a field of the wrong kind.
    wrong = [("command", {"command": {"a": 1}}), ("command", {"command": [1]}),
             ("command", {"command": 5}),
             ("configs/write", {"path": {"a": 1}, "content": "x"}),
             ("configs/write", {"path": "server.properties", "content": [1]}),
             ("files/write", {"path": {"a": 1}, "content": "x"}),
             ("files/write", {"path": "a.txt", "content": {"a": 1}}),
             ("files/create", {"parent": {"a": 1}, "name": "x"}),
             ("files/create", {"parent": ".", "name": 5}),
             ("files/rename", {"path": {"a": 1}, "new_name": "x"}),
             ("files/rename", {"path": "a", "new_name": [1]}),
             ("files/delete", {"path": 5}), ("files/delete", {"paths": [{"a": 1}]}),
             ("files/delete", {"paths": "a.txt"}),
             ("files/extract", {"path": {"a": 1}}),
             ("players/action", {"action": {"a": 1}, "name": "x"}),
             ("players/action", {"action": "op", "name": [1]}),
             ("players/action", {"action": "op", "name": "x", "level": {"a": 1}}),
             ("players/action", {"action": "ban-ip", "ip": 5}),
             ("players/bulk", {"action": "ban", "names": [{"a": 1}]}),
             ("players/bulk", {"action": "ban", "names": "x"}),
             ("players/note", {"name": {"a": 1}, "note": "x"}),
             ("players/note", {"name": "x", "note": [1]}),
             # A long text where a list of files goes was read letter by
             # letter, each letter an error that quoted the rest back: one
             # request could use up the memory of the whole process.
             ("mods/bulk-toggle", {"files": "x" * 70000, "directory": "x" * 70000}),
             ("mods/bulk-toggle", {"files": ["a.jar"] * 5001}),
             ("mods/bulk-toggle", {"files": ["a.jar"], "directory": {"a": 1}}),
             ("mods/delete", {"files": "x" * 70000}),
             ("fix/versions", {"files": "x" * 70000}),
             ("client-scan/apply", {"files": "x" * 70000, "directory": "x" * 70000})]
    got = [await call("panel", "POST", f"/api/instances/x/{what}", body=body)
           for what, body in wrong]
    check("a field of the wrong kind sent to a server's console, files or players is "
          "refused as a bad request, without a word of the program's own",
          all(s == 400 and "object" not in str(d.get("detail")) for s, d in got),
          [(w, s, d.get("detail")) for (w, _), (s, d) in zip(wrong, got) if s != 400])

    paths = [("GET", f"/api/config/disputes/{HUGE}"), ("GET", f"/api/config/disputes/{PAST_INT}"),
             ("POST", f"/api/config/disputes/{PAST_INT}/refund-and-end"),
             ("DELETE", f"/api/config/plans/{HUGE}"), ("DELETE", f"/api/config/plans/{PAST_INT}"),
             ("PUT", f"/api/config/plans/{PAST_INT}")]
    got = [await call("config", m, p, body={} if m != "GET" else None) for m, p in paths]
    check("at config, an id too large for the database names nothing",
          fine(got), [(p, s) for (m, p), (s, _) in zip(paths, got)])

    await abuse.report({"category": "terms", "target": "play.example.org",
                        "body": "This server is doing something bad to us all.",
                        "name": "Rep Orter", "email": "rep@example.net",
                        "good_faith": True})
    ticket = await support.open_ticket(ann, category="other", subject="A question",
                                       body="Hello there")
    cookies["support"] = f"{surfaces.cookie_name('support', False)}=" + (
        await auth.start_session(chief, door="support"))[0]
    found = []
    for find in ("²", "play:²", HUGE, "play:" + HUGE, "٢٥٥٦٥", "%00"):
        found.append(await call("support", "GET", f"/api/support/servers?find={find}"))
    check("looking a sold server up by a port that is no number finds nothing, quietly",
          all(s == 200 and d.get("servers") == [] for s, d in found), found)
    got = [await call("support", "POST", f"/api/support/tickets/{ticket['number']}/set",
                      body={"assignee": who}) for who in ("²", HUGE, PAST_INT, "١")]
    check("...and a ticket cannot be given to somebody who is no number",
          all(s == 400 for s, _ in got), got)

    # --- what is not about a value stays an error --------------------------------------
    try:
        async with db.session() as s:
            s.add(Meta(key="twice", value={}))
            await s.flush()
            s.add(Meta(key="twice", value={}))
            await s.flush()
        broken = None
    except IntegrityError as e:
        broken = e
    request = main.Request({"type": "http", "method": "GET", "path": "/api/x",
                            "headers": [], "query_string": b""})
    raised = []
    for exc in (broken, ValueError("x"), RuntimeError("x")):
        try:
            await main._refused_value(request, exc)
            raised.append(False)
        except Exception as e:      # noqa: BLE001
            raised.append(e is exc)
    answered = await main._refused_value(request, OverflowError("too large"))
    check("a rule of the database broken, or any other fault, is not taken for a bad "
          "value: it is still an error",
          broken is not None and db.refused_value(broken) is False
          and db.refused_value(ValueError("x")) is False and raised == [True, True, True]
          and answered.status_code == 400 and db.refused_value(OverflowError()) is True)

    await http.aclose()
    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    ok = asyncio.run(main_())
    sys.exit(0 if ok else 1)
