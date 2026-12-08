#!/usr/bin/env python3
"""Customer accounts: the emailed link, signing in, a forgotten password.

What must hold (app/accounts.py says why):

  * no account and no password exist for an address until somebody who can
    read its mail has opened the link;
  * asking for an account, asking for a reset, and a wrong password each
    give one answer whether or not the address has an account;
  * a link works once, expires, and is stored only as its hash; a sent
    mail's body is blanked;
  * wrong passwords make the next try wait and never lock the account, and
    nobody at another address can lock a customer either;
  * a reset signs every device out and signs nobody in;
  * a customer is a customer at the console and nothing anywhere else, and
    holds no permission that is not a grant on a server of their own;
  * what happens at the console is not in the panel's log.

Offline. SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL
(see dev/tools/_dbtest.py):

    python dev/tools/test_accounts.py
"""
import asyncio
import os
import re
import sys
import time

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
for name in ("MAIL_FROM", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP",
             "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import access, accounts, auth, config, db, mail, surfaces, throttle, turnstile  # noqa: E402
from app import main  # noqa: E402
from app.db.models import (AccountToken, AuditEntry, OutboundMail, Server, ServerUser,  # noqa: E402
                           Session as SessionRow, Throttle, User)

out = []
PW = "a fine long passphrase"
PW2 = "another long passphrase"
T0 = 1_800_000_000.0


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def raised(coro):
    """(status, text, exception) of the AuthError or MailError a call raises."""
    try:
        await coro
    except auth.AuthError as e:
        return e.status, str(e), e
    except mail.MailError as e:
        return 400, str(e), e
    return None


class Inbox:
    """Stands where the mail server would."""

    def __init__(self):
        self.mails, self.fail = [], None

    def __call__(self, to, subject, body):
        if self.fail is not None:
            raise self.fail
        self.mails.append((to, subject, body))

    def last(self, to):
        return next(((s, b) for t, s, b in reversed(self.mails) if t == to), None)

    def token(self, to, kind):
        found = self.last(to)
        m = re.search(rf"https://console\.bf\.test/#/{kind}/([A-Za-z0-9_-]+)", found[1]) if found else None
        return m.group(1) if m else None


async def rows(model, *where):
    async with db.session() as s:
        return list((await s.execute(select(model).where(*where))).scalars().all())


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()

    # --- 1. counting tries -----------------------------------------------------------
    grow = throttle.Limit("t.grow", free=3, window=3600, base=2, cap=10)
    waits = []
    t = T0
    for _ in range(8):
        w = await throttle.attempt(grow, "sam", t)
        waits.append(round(w))
        if w:
            t += w              # wait it out, then the try is taken
            await throttle.attempt(grow, "sam", t)
    check("a growing wait: three tries free, then 2, 4, 8 and never past the cap",
          waits == [0, 0, 0, 2, 4, 8, 10, 10], waits)
    check("a try made too soon is refused and not counted",
          round(await throttle.attempt(grow, "sam", t + 1)) == 9
          and round(await throttle.attempt(grow, "sam", t + 2)) == 8)
    check("...but one that is let through anyway is counted like any other",
          await throttle.attempt(grow, "sam", t + 3, force=True) == 0
          and round(await throttle.waiting(grow, "sam", t + 3)) == 10)
    check("somebody else's count is their own", await throttle.attempt(grow, "kim", t) == 0)
    await throttle.clear(grow, "sam")
    check("the right password forgets the count", await throttle.attempt(grow, "sam", t) == 0)
    for _ in range(5):
        await throttle.attempt(grow, "old", T0, force=True)
    check("a count is forgotten after a quiet hour",
          await throttle.waiting(grow, "old", T0 + 1) > 0
          and await throttle.attempt(grow, "old", T0 + 3601) == 0
          and await throttle.waiting(grow, "old", T0 + 3601) == 0)

    roof = throttle.Limit("t.roof", free=3, window=600)
    got = [round(await throttle.attempt(roof, "net", T0 + i)) for i in range(5)]
    check("a ceiling: three in the window, then nothing until it ends",
          got == [0, 0, 0, 597, 596], got)
    check("...and a new window starts clean",
          await throttle.attempt(roof, "net", T0 + 601) == 0)
    burst = throttle.Limit("t.burst", free=4, window=600)
    answers = await asyncio.gather(*(throttle.attempt(burst, "many", T0) for _ in range(12)))
    check("twelve tries at once against a ceiling of four: four go through",
          sum(1 for a in answers if a == 0) == 4, answers)
    keys = [r.key for r in await rows(Throttle)]
    check("the table holds keyed hashes, not what was counted",
          keys and all(re.fullmatch(r"[0-9a-f]{64}", k) for k in keys)
          and not any("sam" in k or "net" in k for k in keys))
    check("one sender is an IPv4 address or an IPv6 /64",
          throttle.network("203.0.113.9") == "203.0.113.9"
          and throttle.network("2001:db8:1:2:aaaa::1") == throttle.network("2001:db8:1:2::ffff")
          and throttle.network("2001:db8:1:3::1") != throttle.network("2001:db8:1:2::1")
          and throttle.network("::ffff:203.0.113.9") == "203.0.113.9"
          and throttle.network("not an address") == "unknown")
    check("old counts are pruned", await throttle.prune(T0 + 3 * 3600) >= 4)

    # --- 2. addresses ---------------------------------------------------------------------
    good = {" Sam@Example.COM ": "sam@example.com", "a.b+tag@mail.example.org": "a.b+tag@mail.example.org",
            "o'neil@example.ie": "o'neil@example.ie"}
    check("an address is kept trimmed and lower-cased",
          all(mail.normalise(k) == v for k, v in good.items()))
    bad = ["", "sam", "sam@", "@example.com", "sam@example", "sam@@example.com",
           "sam@exa mple.com", "sam@example.com\nBcc: x@y.z", "sam@.example.com",
           "sam@example..com", ".sam@example.com", "sam.@example.com", "s..am@example.com",
           "sam@-example.com", "sam@example.123", "a" * 65 + "@example.com",
           "sam@" + "a" * 250 + ".com", '"sam"@example.com', "sam@exämple.com",
           "sam <sam@example.com>", "sam@example.com,kim@example.com", None, 7]
    refused = []
    for b in bad:
        try:
            mail.normalise(b)
            refused.append(b)
        except mail.MailError:
            pass
    check("anything that is not one plain address is refused", refused == [], refused)

    # --- 3. mail that is not set up -------------------------------------------------------
    check("with no mail settings, mail is not set up and says why",
          not mail.configured() and "MAIL_FROM" in (mail.problem() or ""))
    check("...so new accounts are closed, whatever the switch says",
          accounts.signup_open() is False)
    config.CUSTOMER_SIGNUP = True
    check("...even with the switch on", accounts.signup_open() is False
          and accounts.options() == {"signup": False, "reset": False, "turnstile": None,
                                     "brand": "Kitsuden Hosting"})
    r = await raised(accounts.request_signup("new@example.com", ip="198.51.100.1"))
    check("asking for an account is refused, and nothing is written",
          r and r[0] == 503 and not await rows(AccountToken) and not await rows(OutboundMail), r)
    config.MAIL_FROM, config.SMTP_HOST = "Fox Hosting <no-reply@fox.example>", "smtp.fox.example"
    check("MAIL_FROM and SMTP_HOST are 'set up'", mail.configured()
          and mail.sender() == ("Fox Hosting", "no-reply@fox.example"))
    config.MAIL_FROM = "not an address"
    check("a sender that is not an address is not", not mail.configured())
    config.MAIL_FROM = "Fox Hosting <no-reply@fox.example>"
    config.CUSTOMER_SIGNUP = False
    check("with mail but the switch off, new accounts are closed and resets are possible",
          accounts.options() == {"signup": False, "reset": True, "turnstile": None,
                                 "brand": "Fox Hosting"})
    config.CUSTOMER_SIGNUP = True
    check("with both, they are open", accounts.signup_open() is True)

    # --- 4. the outbox ---------------------------------------------------------------------
    inbox = Inbox()
    mail.transport = inbox
    async with db.session() as s:
        await mail.queue(s, to="Kim@Example.com", subject="Hello\r\nBcc: evil@example.com",
                         body="the body, with a link", kind="test")
    queued = (await rows(OutboundMail))[0]
    check("a queued mail's subject cannot carry a second header",
          queued.subject == "Hello Bcc: evil@example.com" and queued.to_addr == "kim@example.com")
    message = mail.build("kim@example.com", queued.subject, "the body")
    check("the message is plain text, from the sender, marked as automatic",
          message["From"] == "Fox Hosting <no-reply@fox.example>"
          and message["To"] == "kim@example.com" and message["Auto-Submitted"] == "auto-generated"
          and message.get_content_type() == "text/plain"
          and message["Message-ID"].endswith("@fox.example>"))
    try:
        mail.build("kim@example.com\nBcc: x@example.com", "s", "b")
        header_ok = False
    except ValueError:
        header_ok = True
    check("...and cannot be built with a line break in a header", header_ok)
    inbox.fail = OSError("connection refused")
    first = await mail.drain(now=T0)
    row = (await rows(OutboundMail))[0]
    check("a mail that cannot be sent is kept and tried again later",
          first == {"sent": 0, "retry": 1, "failed": 0} and row.attempts == 1
          and row.error == "OSError" and row.body and row.sent_at is None
          and round(db.epoch(row.next_try_at) - T0) == mail.RETRY_AFTER[0])
    check("...not before its time", (await mail.drain(now=T0 + 5))["retry"] == 0)
    inbox.fail = None
    again = await mail.drain(now=T0 + 31)
    row = (await rows(OutboundMail))[0]
    check("...and goes out when the server is back",
          again["sent"] == 1 and inbox.mails[-1] == ("kim@example.com", queued.subject,
                                                     "the body, with a link"))
    check("a sent mail's body is blanked; who and when stay",
          row.body == "" and row.sent_at is not None and row.to_addr == "kim@example.com")
    async with db.session() as s:
        await mail.queue(s, to="gone@example.com", subject="x", body="b", kind="test")
    inbox.fail = mail._Permanent("recipient refused (550)")
    gave_up = await mail.drain(now=T0 + 40)
    row = (await rows(OutboundMail, OutboundMail.to_addr == "gone@example.com"))[0]
    check("a mailbox that does not exist is given up on at once, body blanked",
          gave_up["failed"] == 1 and row.failed_at is not None and row.body == ""
          and "550" in row.error)
    async with db.session() as s:
        await mail.queue(s, to="slow@example.com", subject="x", body="b", kind="test")
    inbox.fail = TimeoutError()
    t = T0 + 50
    for _ in range(mail.MAX_ATTEMPTS):
        await mail.drain(now=t)
        t += 13 * 3600
    row = (await rows(OutboundMail, OutboundMail.to_addr == "slow@example.com"))[0]
    check(f"after {mail.MAX_ATTEMPTS} tries a mail is given up on",
          row.failed_at is not None and row.attempts == mail.MAX_ATTEMPTS and row.body == "")
    inbox.fail = None
    async with db.session() as s:
        for n in range(6):
            await mail.queue(s, to=f"p{n}@example.com", subject="x", body="b", kind="test")
    before = len(inbox.mails)
    results = await asyncio.gather(*(mail.drain(now=t) for _ in range(4)))
    check("four senders at once send each waiting mail exactly once",
          sum(r["sent"] for r in results) == 6 and len(inbox.mails) - before == 6
          and len({m[0] for m in inbox.mails[before:]}) == 6, results)
    state = await mail.status()
    check("the outbox reports what is waiting",
          state["configured"] and state["waiting"] == 0, state)
    check("finished mail is forgotten after 30 days",
          await mail.prune(now=t + 31 * 86400) >= 8 and not await rows(OutboundMail))
    inbox.mails.clear()

    # --- 4b. over a real SMTP conversation ---------------------------------------------------
    received = []

    async def handle(reader, writer):
        async def say(line):
            writer.write((line + "\r\n").encode())
            await writer.drain()
        seen = {"cmds": []}
        await say("220 test ESMTP")
        body, in_data = [], False
        while True:
            raw = await reader.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if in_data:
                if line == ".":
                    in_data = False
                    received.append({**seen, "data": "\n".join(body)})
                    await say("250 queued")
                else:
                    body.append(line)
                continue
            word = line.split(" ")[0].upper()
            seen["cmds"].append(word)
            if word == "EHLO":
                await say("250-test")
                await say("250 8BITMIME")       # no STARTTLS, no AUTH on offer
            elif line.upper().startswith("MAIL FROM"):
                seen["from"] = line
                await say("250 ok")
            elif line.upper().startswith("RCPT TO"):
                seen["to"] = line
                await say("550 no such mailbox" if "nobody@" in line else "250 ok")
            elif word == "DATA":
                in_data, body = True, []
                await say("354 go on")
            elif word == "QUIT":
                await say("221 bye")
                break
            else:
                received.append({**seen, "refused": word})
                await say("502 not here")
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    saved = (config.SMTP_HOST, config.SMTP_PORT, config.SMTP_TLS, config.SMTP_USER,
             config.SMTP_PASSWORD, config.SMTP_TIMEOUT)
    config.SMTP_HOST, config.SMTP_PORT, config.SMTP_TIMEOUT = "127.0.0.1", port, 5
    config.SMTP_USER, config.SMTP_PASSWORD = "mailer", "the-smtp-password"
    mail.transport = None
    t += 40 * 86400

    config.SMTP_TLS = "starttls"
    async with db.session() as s:
        await mail.queue(s, to="real@example.com", subject="Over the wire",
                         body="line one\nhttps://console.bf.test/#/finish/abc", kind="test")
    got = await mail.drain(now=t)
    row = (await rows(OutboundMail))[0]
    check("a server that does not offer encryption gets no mail, no name and no password",
          got == {"sent": 0, "retry": 1, "failed": 0} and "SMTPNotSupportedError" in row.error
          and not any("data" in r for r in received)
          and not any(c in ("AUTH", "MAIL") for r in received for c in r["cmds"]),
          (got, row.error, received))
    config.SMTP_TLS = "none"
    got = await mail.drain(now=t + 3600)
    wire = next((r for r in received if "data" in r), {})
    check("with SMTP_TLS=none (a relay on this machine) the mail goes, exactly as built",
          got["sent"] == 1 and "<no-reply@fox.example>" in wire.get("from", "")
          and "<real@example.com>" in wire.get("to", "")
          and "Subject: Over the wire" in wire["data"]
          and "https://console.bf.test/#/finish/abc" in wire["data"]
          and "Auto-Submitted: auto-generated" in wire["data"], wire)
    check("...and the name and password are never put on an unencrypted line",
          "AUTH" not in wire["cmds"] and "the-smtp-password" not in repr(received)
          and "mailer" not in repr(received))
    async with db.session() as s:
        await mail.queue(s, to="nobody@example.com", subject="x", body="b", kind="test")
    got = await mail.drain(now=t + 3700)
    row = (await rows(OutboundMail, OutboundMail.to_addr == "nobody@example.com"))[0]
    check("a mailbox the server refuses outright is not tried again",
          got["failed"] == 1 and row.failed_at is not None and "550" in row.error, (got, row.error))
    server.close()
    await server.wait_closed()
    (config.SMTP_HOST, config.SMTP_PORT, config.SMTP_TLS, config.SMTP_USER,
     config.SMTP_PASSWORD, config.SMTP_TIMEOUT) = saved
    mail.transport = inbox
    await mail.prune(now=t + 40 * 86400)

    # --- 5. asking for an account -------------------------------------------------------------
    ip = "198.51.100.7"
    kept = await accounts.request_signup("  Sam@Example.com ", ip=ip, now=T0)
    await mail.drain(now=T0)
    token = inbox.token("sam@example.com", "finish")
    check("asking for an account sends one mail with a link to the console",
          kept == "sam@example.com" and token and len(inbox.mails) == 1
          and inbox.mails[0][1] == "Finish making your Fox Hosting account")
    check("no account exists yet, and no password was asked for",
          not await rows(User, User.email == "sam@example.com"))
    link = (await rows(AccountToken))[0]
    check("the link is stored as its hash and nothing else",
          link.token_sha256 == accounts._hash(token) and token not in repr(vars(link))
          and round(db.epoch(link.expires_at) - T0) == accounts.SIGNUP_TTL)
    check("the sent mail keeps no copy of it", (await rows(OutboundMail))[0].body == "")
    info = await accounts.link_info(token, ip=ip, now=T0 + 60)
    check("the link says what it is for, to whoever holds it",
          info["purpose"] == "signup" and info["email"] == "sam@example.com")
    for wrong in ("", "x" * 43, token[:-1] + ("A" if token[-1] != "A" else "B"), token + "x"):
        r = await raised(accounts.link_info(wrong, ip=ip, now=T0 + 60))
        if not (r and r[0] == 410):
            check("a link that is not one is refused", False, wrong)
            break
    else:
        check("a link that is not one is refused", True)
    r = await raised(accounts.finish_signup(token, "short", ip=ip, now=T0 + 90))
    check("a password that will not do is refused, and the link is not spent",
          r and r[0] == 400 and (await rows(AccountToken))[0].used_at is None, r)
    r = await raised(accounts.finish_signup(token, PW, ip=ip, now=T0 + accounts.SIGNUP_TTL + 1))
    check("after two days the link is dead", r and r[0] == 410, r)

    # a second link to the same mailbox, then one is used
    await accounts.request_signup("sam@example.com", ip=ip, now=T0 + 100)
    await mail.drain(now=T0 + 100)
    token2 = inbox.token("sam@example.com", "finish")
    user = await accounts.finish_signup(token, PW, "  Sam​ <b>Fox</b>\n ", ip=ip, now=T0 + 200)
    row = (await rows(User, User.email == "sam@example.com"))[0]
    check("opening the link and choosing a password makes the account",
          user["realm"] == "customer" and user["role"] == "customer"
          and row.email_verified_at is not None and not row.must_change
          and re.fullmatch(r"c-[0-9a-f]{12}", row.username) is not None)
    check("...holding nothing: no permissions, no scope, never an owner",
          row.permissions == [] and row.scope == {"all": False, "servers": [], "racks": []}
          and row.owner is False and auth.effective_permissions(user) == set())
    check("the name is kept as plain printable text", row.display == "Sam <b>Fox</b>", row.display)
    r1 = await raised(accounts.finish_signup(token, PW2, ip=ip, now=T0 + 210))
    r2 = await raised(accounts.finish_signup(token2, PW2, ip=ip, now=T0 + 210))
    check("the link works once, and the other link to that mailbox is spent with it",
          r1 and r1[0] == 410 and r2 and r2[0] == 410
          and len(await rows(User, User.email == "sam@example.com")) == 1, (r1, r2))

    # the same answer for an address that has an account
    n_users = len(await rows(User))
    inbox.mails.clear()
    await accounts.request_signup("SAM@example.com", ip=ip, now=T0 + 4000)
    await mail.drain(now=T0 + 4000)
    check("asking again for an address that has an account makes nothing, and tells its owner",
          len(await rows(User)) == n_users and len(inbox.mails) == 1
          and inbox.mails[0][1] == "You already have a Fox Hosting account"
          and "/#/finish/" not in inbox.mails[0][2])

    # two people racing the same link
    await accounts.request_signup("race@example.com", ip=ip, now=T0 + 4100)
    await mail.drain(now=T0 + 4100)
    rt = inbox.token("race@example.com", "finish")

    async def finish(pw):
        try:
            return await accounts.finish_signup(rt, pw, ip=ip, now=T0 + 4200)
        except auth.AuthError as e:
            return e
    got = await asyncio.gather(*(finish(f"{PW} {n}") for n in range(5)))
    made = [g for g in got if isinstance(g, dict)]
    check("five uses of one link at once make one account",
          len(made) == 1 and len(await rows(User, User.email == "race@example.com")) == 1,
          [type(g).__name__ for g in got])

    # a house account's address
    await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                           must_change=False)
    async with db.session() as s:
        boss = (await s.execute(select(User).where(User.username == "chief"))).scalar_one()
        boss.email = "chief@example.com"
    inbox.mails.clear()
    await accounts.request_signup("chief@example.com", ip=ip, now=T0 + 4300)
    await mail.drain(now=T0 + 4300)
    check("a house account's address cannot become a customer, and nothing says so",
          not inbox.mails and not await rows(AccountToken, AccountToken.email == "chief@example.com"))

    # limits
    inbox.mails.clear()
    for n in range(5):
        await accounts.request_signup("flood@example.com", ip=f"198.51.100.{20 + n}",
                                      now=T0 + 5000 + n)
    await mail.drain(now=T0 + 5010)
    check("one mailbox gets at most three mails an hour, whoever asks",
          len([m for m in inbox.mails if m[0] == "flood@example.com"]) == 3)
    seen = []
    for n in range(10):
        r = await raised(accounts.request_signup(f"n{n}@example.com", ip="203.0.113.50",
                                                 now=T0 + 6000 + n))
        seen.append(r[0] if r else 200)
    check("one network may ask for eight accounts an hour, then must wait",
          seen == [200] * 8 + [429] * 2 and isinstance(
              (await raised(accounts.request_signup("z@example.com", ip="203.0.113.50",
                                                    now=T0 + 6020)))[2], accounts.Throttled), seen)
    r = await raised(accounts.request_signup("not-an-address", ip=ip, now=T0 + 6100))
    check("something that is not an address is said to be not an address",
          r and r[0] == 400 and "not an email address" in r[1], r)

    # the owner's invitation
    config.CUSTOMER_SIGNUP = False
    r = await raised(accounts.request_signup("walkin@example.com", ip=ip, now=T0 + 7000))
    check("with new accounts closed a stranger is refused", r and r[0] == 503, r)
    owner = await auth.find_user("chief")
    inbox.mails.clear()
    await accounts.request_signup("guest@example.com", ip="10.0.0.5", invited_by=owner,
                                  now=T0 + 7000)
    await mail.drain(now=T0 + 7000)
    check("...and the owner can still invite an address",
          inbox.token("guest@example.com", "finish") is not None
          and "invited" in inbox.last("guest@example.com")[1])
    r = await raised(accounts.request_signup("sam@example.com", ip="10.0.0.5",
                                             invited_by=owner, now=T0 + 9000))
    check("the owner is told plainly when an address already has an account",
          r and r[0] == 409, r)
    config.CUSTOMER_SIGNUP = True

    # --- 6. signing in -----------------------------------------------------------------------
    now = T0 + 20000
    me = await accounts.sign_in("Sam@Example.com", PW, ip=ip, now=now)
    check("the address and password sign a customer in",
          me["username"] == row.username and me["realm"] == "customer")
    answers = set()
    for email, pw in (("sam@example.com", "wrong password!"), ("nobody@example.com", PW),
                      ("not an address", PW), ("", ""), ("chief@example.com", PW),
                      ("chief", PW)):
        r = await raised(accounts.sign_in(email, pw, ip=f"192.0.2.{len(answers) + 1}", now=now))
        answers.add((r[0], r[1]) if r else None)
    check("a wrong password, an unknown address, nonsense and a house account are one answer",
          answers == {(401, accounts.NO_MATCH)}, answers)
    async with db.session() as s:
        sam = (await s.execute(select(User).where(User.email == "sam@example.com"))).scalar_one()
        sam.disabled = True
    r = await raised(accounts.sign_in("sam@example.com", PW, ip=ip, now=now))
    async with db.session() as s:
        sam = (await s.execute(select(User).where(User.email == "sam@example.com"))).scalar_one()
        sam.disabled = False
    check("a disabled account is that same answer", r and (r[0], r[1]) == (401, accounts.NO_MATCH))
    await throttle.clear(throttle.SIGNIN_ADDRESS, "sam@example.com")

    async def tries(email, n, start, addr):
        seen = []
        for i in range(n):
            r = await raised(accounts.sign_in(email, "wrong password!", ip=addr, now=start + i * 0.1))
            seen.append((r[0], round(getattr(r[2], "wait", 0))) if r else (200, 0))
        return seen
    known = await tries("sam@example.com", 7, now + 10, "192.0.2.60")
    unknown = await tries("ghost@example.com", 7, now + 10, "192.0.2.61")
    check("five wrong passwords, then a wait -- the same for an address with no account",
          known == unknown == [(401, 0)] * 5 + [(429, 2), (429, 2)], (known, unknown))
    r = await raised(accounts.sign_in("sam@example.com", PW, ip="192.0.2.62", now=now + 11))
    check("during the wait even the right password waits", r and r[0] == 429, r)
    ok = await accounts.sign_in("sam@example.com", PW, ip="192.0.2.62", now=now + 13)
    check("after it the right password works, from anywhere", ok["username"] == row.username)
    check("...and the count is forgotten",
          await throttle.waiting(throttle.SIGNIN_ADDRESS, "sam@example.com", now + 13) == 0
          and (await tries("sam@example.com", 2, now + 14, "192.0.2.63")) == [(401, 0)] * 2)
    t = now + 100
    longest = 0
    for _ in range(40):
        r = await raised(accounts.sign_in("sam@example.com", "wrong password!", ip="192.0.2.70", now=t))
        w = getattr(r[2], "wait", 0)
        longest = max(longest, w)
        t += w + 0.01
        if r[0] == 429 and (r2 := await raised(accounts.sign_in(
                "sam@example.com", "wrong password!", ip="192.0.2.71", now=t))):
            longest = max(longest, getattr(r2[2], "wait", 0))
    check("however long somebody guesses, the wait never passes a minute (no lock-out)",
          0 < longest <= 60.001, longest)
    ok = await accounts.sign_in("sam@example.com", PW, ip="192.0.2.72", now=t + 61)
    async with db.session() as s:
        sam = (await s.execute(select(User).where(User.email == "sam@example.com"))).scalar_one()
    check("...and the account itself was never locked",
          ok["username"] == row.username and sam.locked_until is None and sam.failures == 0)
    seen = []
    for n in range(32):
        r = await raised(accounts.sign_in(f"spray{n}@example.com", "wrong password!",
                                          ip="2001:db8:5:5::%x" % (n + 1), now=t + 100 + n))
        seen.append(r[0])
    check("one network trying many addresses is stopped at thirty",
          seen == [401] * 30 + [429] * 2, seen)

    # a customer's handle at the panel's sign-in
    for _ in range(auth.MAX_FAILURES + 2):
        r = await raised(auth.authenticate(row.username, "wrong password!"))
    r_right = await raised(auth.authenticate(row.username, PW))
    async with db.session() as s:
        sam = (await s.execute(select(User).where(User.email == "sam@example.com"))).scalar_one()
    check("the house sign-in does not know a customer: not with the right password",
          r_right and r_right[0] == 401 and r[0] == 401)
    check("...and wrong ones there cannot lock them", sam.locked_until is None and sam.failures == 0)

    # --- 7. a forgotten password ---------------------------------------------------------------
    now = T0 + 40000
    inbox.mails.clear()
    await accounts.request_reset("ghost@example.com", ip=ip, now=now)
    await accounts.request_reset("chief@example.com", ip=ip, now=now)
    await mail.drain(now=now)
    check("a reset for an address with no customer account sends nothing",
          not inbox.mails and not await rows(AccountToken, AccountToken.purpose == "reset"))
    s1, _ = await auth.start_session(me, door="console")
    s2, _ = await auth.start_session(me, door="console")
    await accounts.request_reset("Sam@example.com", ip=ip, now=now)
    await mail.drain(now=now)
    rtok = inbox.token("sam@example.com", "reset")
    check("for one that has, it sends a link", rtok is not None
          and inbox.last("sam@example.com")[0] == "Set a new Fox Hosting password")
    check("asking changes nothing: the old password and the sessions still work",
          (await accounts.sign_in("sam@example.com", PW, ip=ip, now=now))["id"] == me["id"]
          and await auth.session_user(s1, "console") is not None)
    r = await raised(accounts.finish_signup(rtok, PW2, ip=ip, now=now + 5))
    check("a reset link is not a sign-up link", r and r[0] == 410, r)
    r = await raised(accounts.finish_reset(rtok, PW2, ip=ip, now=now + accounts.RESET_TTL + 1))
    check("after an hour it is dead", r and r[0] == 410, r)
    await accounts.request_reset("sam@example.com", ip=ip, now=now + 10)
    await mail.drain(now=now + 10)
    rtok2 = inbox.token("sam@example.com", "reset")
    inbox.mails.clear()
    await accounts.finish_reset(rtok, PW2, ip=ip, now=now + 60)
    await mail.drain(now=now + 60)
    old = await raised(accounts.sign_in("sam@example.com", PW, ip=ip, now=now + 61))
    new = await accounts.sign_in("sam@example.com", PW2, ip=ip, now=now + 62)
    check("the link sets the new password", old and old[0] == 401 and new["id"] == me["id"])
    check("...signs every device out",
          await auth.session_user(s1, "console") is None
          and await auth.session_user(s2, "console") is None
          and not await rows(SessionRow, SessionRow.user_id == me["id"]))
    check("...and tells the mailbox",
          inbox.last("sam@example.com")[0] == "Your Fox Hosting password was changed")
    r1 = await raised(accounts.finish_reset(rtok, PW, ip=ip, now=now + 70))
    r2 = await raised(accounts.finish_reset(rtok2, PW, ip=ip, now=now + 70))
    check("it works once, and the other reset link is spent with it",
          r1 and r1[0] == 410 and r2 and r2[0] == 410, (r1, r2))
    check("links are forgotten a week after they die",
          await accounts.prune(now=now + 10 * 86400) >= 4)

    # --- 8. a customer holds nothing that is not theirs ----------------------------------------
    async with db.session() as s:
        s.add(Server(uuid="srv-mine", kind="customer", name="Mine", port=25565, owner_id=me["id"]))
        s.add(Server(uuid="srv-theirs", kind="customer", name="Theirs", port=25566))
        await s.flush()
        s.add(ServerUser(server_id="srv-mine", user_id=me["id"],
                         permissions=["server.view", "server.power", "tune.apply",
                                      "server.delete", "console.read"]))
        sam = (await s.execute(select(User).where(User.id == me["id"]))).scalar_one()
        # As if something had written a role's worth into the row.
        sam.permissions = list(auth.PERMISSIONS)
        sam.scope = {"all": True, "servers": ["srv-theirs"], "racks": ["r1"]}
    tok, _ = await auth.start_session(me, door="console")
    live = await auth.session_user(tok, "console")
    check("a customer's own session carries their address; a house account's has none",
          auth.public_user(live)["email"] == live["email"] and "@" in live["email"]
          and auth.public_user(await auth.find_user("chief"))["email"] is None,
          auth.public_user(live).get("email"))
    check("whatever a customer's row says, they hold nothing in general",
          auth.effective_permissions(live) == set() and not auth.may(live, "server.create"))
    check("...on their own server only what a customer can hold (no tuning, no deleting)",
          auth.effective_permissions(live, "srv-mine")
          == {"server.view", "server.power", "console.read"})
    check("...and nothing on anybody else's, scope or no scope",
          auth.effective_permissions(live, "srv-theirs") == set()
          and auth.in_scope(live, "srv-mine") and not auth.in_scope(live, "srv-theirs")
          and not auth.in_scope(live, "srv-theirs", lambda _sid: "r1"))
    made = await auth.create_user(username="oddone", password=PW, realm="customer",
                                  permissions=["server.view"], scope={"all": True})
    check("no way of making a customer gives them extras or a scope",
          made["permissions"] == [] and not made["scope"]["all"] and made["role"] == "customer")

    # --- 9. over HTTP ---------------------------------------------------------------------------
    await throttle.prune(time.time() + 86400)
    main._open_state.update(open=True, at=time.monotonic())
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def call(method, path, door="console", cookie=None, body=None, heads=None):
            headers = {"host": HOSTS[door], **(heads or {})}
            if cookie:
                headers["cookie"] = cookie
            r = await http.request(method, path, headers=headers, json=body)
            try:
                return r.status_code, r.json(), r
            except ValueError:
                return r.status_code, {}, r

        status, body, _ = await call("GET", "/api/account/options")
        check("the console says what it offers, and what it shows at the top of the page: "
              "that and nothing else",
              status == 200
              and body == {"signup": True, "reset": True, "turnstile": None,
                           "brand": "Fox Hosting",
                           "notices": {"maintenance": {"on": False, "message": ""},
                                       "announcements": []}}, body)
        seen = [(await call(m, p, d, None, {"email": "x@example.com", "token": "t" * 43,
                                              "password": PW}))[0]
                for d in ("home", "panel", "config", "dash", "support")
                for m, p in (("GET", "/api/account/options"), ("POST", "/api/account/signup"),
                             ("POST", "/api/account/link"), ("POST", "/api/account/finish"),
                             ("POST", "/api/account/reset"), ("POST", "/api/account/reset/finish"))]
        check("none of it exists at any other address", set(seen) <= {404, 401} and
              all(s == 404 for s in seen[:6]) and len(seen) == 30, seen)
        status, body, _ = await call("POST", "/api/account/signup", body={"email": "eve@example.com"},
                                     heads={"origin": "https://evil.example",
                                            "sec-fetch-site": "cross-site"})
        check("a form on another site cannot ask for an account", status == 403, body)

        inbox.mails.clear()
        a = await call("POST", "/api/account/signup", body={"email": "kim@example.com"})
        b = await call("POST", "/api/account/signup", body={"email": "sam@example.com"})
        check("asking answers the same for a new address and one with an account",
              a[0] == b[0] == 200 and a[1] == b[1] and a[1]["detail"] == accounts.SIGNUP_SENT,
              (a[1], b[1]))
        await mail.drain()
        ktok = inbox.token("kim@example.com", "finish")
        status, body, _ = await call("POST", "/api/account/link", body={"token": ktok})
        check("the page can ask what the link is for",
              status == 200 and body["purpose"] == "signup" and body["email"] == "kim@example.com")
        status, body, resp = await call("POST", "/api/account/finish",
                                        body={"token": ktok, "password": PW, "display": "Kim"})
        cookie_name = surfaces.cookie_name("console", False)
        jar = resp.headers.get("set-cookie", "")
        check("finishing signs the new customer in, at the console only",
              status == 200 and body["user"]["realm"] == "customer" and body["door"] == "console"
              and jar.startswith(cookie_name + "=") and "httponly" in jar.lower()
              and "domain=" not in jar.lower(), (status, jar[:60]))
        kim = f"{cookie_name}={jar.split(';')[0].split('=', 1)[1]}"
        status, body, _ = await call("GET", "/api/auth/session", cookie=kim)
        check("...as themselves", status == 200 and body["authenticated"]
              and body["user"]["display"] == "Kim" and body["user"]["permissions"] == [])
        handle = body["user"]["username"]
        ktoken = kim.split("=", 1)[1]
        seen = []
        for door in ("panel", "config", "dash", "support"):
            jar2 = f"{surfaces.cookie_name(door, False)}={ktoken}"
            seen.append((await call("GET", "/api/auth/session", door, jar2))[1].get("authenticated"))
        check("that session is not one at any other address", seen == [False] * 4, seen)

        # signing in
        status, body, _ = await call("POST", "/api/auth/login",
                                     body={"email": "kim@example.com", "password": PW})
        check("a customer signs in at the console with their address",
              status == 200 and body["user"]["username"] == handle)
        answers = set()
        for door, payload in (("panel", {"username": handle, "password": PW}),
                              ("panel", {"username": "kim@example.com", "password": PW}),
                              ("config", {"username": handle, "password": PW}),
                              ("console", {"email": "chief", "password": PW}),
                              ("console", {"username": "chief", "password": PW}),
                              ("console", {"email": "kim@example.com", "password": "nope nope nope"})):
            status, body, _ = await call("POST", "/api/auth/login", door, body=payload)
            answers.add((status, "do not match" in body.get("detail", "")))
        check("a customer at a house address, and the owner at the console, are 'do not match'",
              answers == {(401, True)}, answers)
        for _ in range(6):
            status, body, resp = await call("POST", "/api/auth/login",
                                            body={"email": "kim@example.com", "password": "nope nope nope"})
        check("too many wrong passwords: 429, how long to wait, and no challenge to offer",
              status == 429 and body["error"] == "throttled" and body["retry_after"] >= 1
              and body["challenge"] is False and resp.headers.get("retry-after"), body)

        # Turnstile, when it is set up
        config.TURNSTILE_SITE_KEY, config.TURNSTILE_SECRET = "site-key", "secret"
        asked = []

        async def fake_verify(token, ip_):
            asked.append(token)
            return token == "a-real-person"
        turnstile.verifier = fake_verify
        status, body, _ = await call("GET", "/api/account/options")
        check("with Turnstile set up the console hands out the site key (never the secret)",
              body["turnstile"] == "site-key" and "secret" not in repr(body))
        page = await http.get("/", headers={"host": HOSTS["console"]})
        policy_ = page.headers.get("content-security-policy", "")
        check("...and only then may the console's pages load Cloudflare's widget",
              "script-src 'self' https://challenges.cloudflare.com" in policy_
              and "frame-src https://challenges.cloudflare.com" in policy_, policy_)
        home = (await http.get("/", headers={"host": HOSTS["home"]})).headers.get(
            "content-security-policy", "")
        check("...and the home page's, where abuse is reported",
              "script-src 'self' https://challenges.cloudflare.com" in home, home)
        elsewhere = [(await http.get("/", headers={"host": HOSTS[d]}))
                     .headers.get("content-security-policy", "")
                     for d in ("panel", "config", "dash", "support")]
        check("...and no other address may",
              all(e and "cloudflare" not in e for e in elsewhere), elsewhere)
        check("an answer from the API stays inert there",
              "cloudflare" not in (await http.get(
                  "/api/account/options", headers={"host": HOSTS["console"]}))
              .headers.get("content-security-policy", ""))
        status, body, _ = await call("POST", "/api/auth/login",
                                     body={"email": "kim@example.com", "password": PW})
        check("the wait now offers the challenge", status == 429 and body["challenge"] is True, body)
        status, body, _ = await call("POST", "/api/auth/login",
                                     body={"email": "kim@example.com", "password": PW,
                                           "turnstile": "a-robot"})
        check("a wrong answer to it does not skip the wait", status == 429, body)
        status, body, _ = await call("POST", "/api/auth/login",
                                     body={"email": "kim@example.com", "password": PW,
                                           "turnstile": "a-real-person"})
        check("a right one does", status == 200 and body["user"]["username"] == handle, body)
        a = await call("POST", "/api/account/signup", body={"email": "lee@example.com"})
        b = await call("POST", "/api/account/reset", body={"email": "kim@example.com",
                                                           "turnstile": "a-robot"})
        check("the forms that send mail need it", a[0] == 403 and a[1]["error"] == "challenge"
              and b[0] == 403, (a[1], b[1]))
        inbox.mails.clear()
        status, body, _ = await call("POST", "/api/account/reset",
                                     body={"email": "kim@example.com", "turnstile": "a-real-person"})
        ghost = await call("POST", "/api/account/reset",
                           body={"email": "ghost@example.com", "turnstile": "a-real-person"})
        check("a reset answers the same for an address with no account",
              status == 200 and ghost[0] == 200 and body == ghost[1]
              and body["detail"] == accounts.RESET_SENT)
        config.TURNSTILE_SITE_KEY = config.TURNSTILE_SECRET = ""
        turnstile.verifier = None
        check("with Turnstile off, nothing vouches for anybody",
              await turnstile.verify("a-real-person", "198.51.100.1") is False)

        # reset over HTTP: every device out, nobody in
        await mail.drain()
        ktok = inbox.token("kim@example.com", "reset")
        status, body, resp = await call("POST", "/api/account/reset/finish",
                                        body={"token": ktok, "password": PW2})
        check("a reset sets the password and signs nobody in",
              status == 200 and "set-cookie" not in resp.headers, body)
        check("...and the session from before is gone",
              (await call("GET", "/api/auth/session", cookie=kim))[1]["authenticated"] is False)
        status, body, resp = await call("POST", "/api/auth/login",
                                        body={"email": "kim@example.com", "password": PW2})
        kim = f"{cookie_name}={resp.headers['set-cookie'].split(';')[0].split('=', 1)[1]}"

        # changing it from inside
        inbox.mails.clear()
        status, body, resp = await call("POST", "/api/auth/password", cookie=kim,
                                        body={"current": PW2, "password": PW})
        await mail.drain()
        check("changing the password from inside tells the mailbox too",
              status == 200 and inbox.last("kim@example.com")
              and "was changed" in inbox.last("kim@example.com")[0], body)
        kim = f"{cookie_name}={resp.headers['set-cookie'].split(';')[0].split('=', 1)[1]}"

        # devices
        _, _, resp = await call("POST", "/api/auth/login",
                                body={"email": "kim@example.com", "password": PW},
                                heads={"user-agent": "Phone"})
        phone = f"{cookie_name}={resp.headers['set-cookie'].split(';')[0].split('=', 1)[1]}"
        status, body, _ = await call("GET", "/api/auth/devices", cookie=kim)
        items = body.get("items", [])
        check("a customer sees where they are signed in, this device first",
              status == 200 and len(items) == 2 and items[0]["current"] is True
              and items[1]["agent"] == "Phone" and items[1]["door"] == "console"
              and all(len(i["id"]) == 16 for i in items), items)
        stored = [r.token_sha256 for r in await rows(SessionRow)]
        check("...by names that are neither the token nor its stored hash",
              not any(i["id"] in s or s.startswith(i["id"]) for i in items for s in stored)
              and ktoken not in repr(items))
        status, body, _ = await call("DELETE", f"/api/auth/devices/{items[0]['id']}", cookie=kim)
        check("this device is signed out the usual way, not from the list", status == 409, body)
        sam_tok, _ = await auth.start_session(me, door="console")
        sam_dev = (await auth.devices(me["id"]))[0]["id"]
        status, body, _ = await call("DELETE", f"/api/auth/devices/{sam_dev}", cookie=kim)
        check("nobody can sign another account's device out",
              status == 404 and await auth.session_user(sam_tok, "console") is not None)
        status, body, _ = await call("DELETE", f"/api/auth/devices/{items[1]['id']}", cookie=kim)
        check("one of their own can be signed out",
              status == 200
              and (await call("GET", "/api/auth/session", cookie=phone))[1]["authenticated"] is False
              and (await call("GET", "/api/auth/session", cookie=kim))[1]["authenticated"] is True)
        await call("POST", "/api/auth/login", body={"email": "kim@example.com", "password": PW})
        await call("POST", "/api/auth/login", body={"email": "kim@example.com", "password": PW})
        status, body, _ = await call("POST", "/api/auth/devices/end-others", cookie=kim)
        check("...or all the others at once",
              status == 200 and body["ended"] == 2
              and len((await call("GET", "/api/auth/devices", cookie=kim))[1]["items"]) == 1)
        check("signed out, there is no list",
              (await call("GET", "/api/auth/devices"))[0] == 401)

        # the log
        entries = await rows(AuditEntry)
        at_console = [e for e in entries if e.door == "console"]
        check("what happens at the console is logged as the console's",
              {"auth.login", "account.signup", "account.created", "account.reset",
               "account.password", "auth.password", "auth.devices"}
              <= {e.action for e in at_console}
              and all(e.door == "console" for e in entries
                      if e.actor == handle and e.action != "auth.login"),
              sorted({e.action for e in at_console}))
        text = " ".join(f"{e.actor} {e.detail}" for e in entries if e.door != "panel")
        check("no entry there holds a customer's address or anybody's link",
              "kim@example.com" not in text and "sam@example.com" not in text
              and ktok not in text and "k***@example.com" in text)
        owner_cookie = f"{surfaces.cookie_name('panel', False)}=" + (
            await auth.start_session(owner, door="panel"))[0]
        status, body, _ = await call("GET", "/api/admin/audit?limit=2000", "panel", owner_cookie)
        shown = body.get("items", [])
        hidden = {(round(db.epoch(e.at) or 0, 3), e.actor, e.action, e.detail) for e in at_console}
        check("the panel's log shows none of it",
              status == 200 and shown and hidden
              and not any((i["at"], i["actor"], i["action"], i["detail"]) in hidden for i in shown)
              and not any(i["action"] in ("auth.devices", "auth.password") for i in shown),
              len(shown))
        status, body, _ = await call("GET", "/api/admin/audit/actions", "panel", owner_cookie)
        check("...nor offers a customer, or what only customers did, to filter by",
              status == 200 and handle not in body["actors"] and "chief" in body["actors"]
              and "auth.devices" not in body["actions"] and "auth.login" in body["actions"], body)
        status, body, _ = await call("GET", "/api/admin/users", "panel", owner_cookie)
        check("the panel's accounts list has no customers",
              status == 200 and body["items"] and all(u["realm"] == "house" for u in body["items"])
              and handle not in [u["username"] for u in body["items"]])
        status, body, _ = await call("GET", f"/api/admin/users/{handle}/servers", "panel",
                                     owner_cookie)
        check("...and a customer's handle is 'no such user' to the panel's admin routes",
              status == 404, body)

    mail.transport = None
    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed")
    return passed == len(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
