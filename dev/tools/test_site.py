#!/usr/bin/env python3
"""What the owner sets for the site at the config address: mail, the
sign-up switch, a few keys, the words of the mails, announcements,
maintenance, and the legal documents.

What must hold:

  * what is set at config stands in for the environment WHOLE, group by
    group, never mixed: a mail server typed at config is never sent the
    environment's password (app/overrides.py);
  * a database hiccup does not switch the mail server: the last known
    settings stand;
  * the owner's own words for a mail are used, cannot leave out the link
    the mail is for, and cannot reach into the program (app/mailtext.py);
  * an announcement is shown where and when it says, as text, with nothing
    about what else is planned; maintenance closes the till and shows a
    banner (app/notices.py);
  * a legal document is published as a new version every time and no
    version is ever changed or removed (app/legal.py);
  * all of it is the owner's, at config, and a change needs the session
    unlocked.

Offline. SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_site.py
"""
import asyncio
import json
import os
import pathlib
import re
import sys
import time

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
os.environ["MAIL_FROM"] = "Fox Hosting <hello@fox.test>"
os.environ["SMTP_HOST"] = "smtp.fox.test"
os.environ["SMTP_USER"] = "env-user"
os.environ["SMTP_PASSWORD"] = "the environment's password"
for name in ("CUSTOMER_SIGNUP", "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET",
             "BLESSFORGE_LINK_SCHEME", "REDIS_URL", "CURSEFORGE_API_KEY",
             "CURSEFORGE_API_KEY_B64", "SMTP_PORT", "SMTP_TLS"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import (access, accounts, auth, catalogue, config, curseforge, db, legal,  # noqa: E402
                 mail, mailtext, notices, overrides, surfaces, turnstile, vault)
from app import settings as st  # noqa: E402
from app import main  # noqa: E402
from app.db.models import AuditEntry, LegalVersion, OutboundMail, Setting, User  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
out = []
PW = "a fine long passphrase"


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def refused(coro):
    """(status, text) of what a call raises, else None."""
    try:
        await coro
    except st.SettingError as e:
        return e.status, str(e), e.key
    except (notices.NoticeError, legal.LegalError, vault.VaultError, auth.AuthError) as e:
        return e.status, str(e)
    return None


def bad_text(name, value):
    try:
        mailtext.tidy(name, value)
    except ValueError as e:
        return str(e)
    return None


class FakeSMTP:
    """Stands where smtplib.SMTP would: records who was spoken to and how."""
    seen: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.me = {"host": host, "port": port, "tls": "tls" if context else "", "login": None,
                   "sent": None}
        FakeSMTP.seen.append(self.me)

    def ehlo(self):
        pass

    def starttls(self, context=None):
        self.me["tls"] = "starttls"

    def login(self, user, password):
        self.me["login"] = (user, password)

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.me["sent"] = (from_addr, list(to_addrs or []), str(msg["From"]),
                           str(msg["Subject"]))

    def quit(self):
        pass


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    overrides.forget()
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
    by = owner["id"]

    async def put(changes):
        got = await st.write(changes, by=by)
        await overrides.refresh()
        return got

    # --- 1. mail: the environment's, or the config address's, never a mix --------------
    snap = await overrides.refresh()
    c = mail.conf()
    check("with nothing set at config, everything is as the environment has it",
          snap == overrides.Snapshot() and c.source == "environment"
          and (c.host, c.user, c.password) == ("smtp.fox.test", "env-user",
                                               "the environment's password")
          and mail.sender() == ("Fox Hosting", "hello@fox.test") and mail.problem() is None, c)
    r = await refused(st.write({"mail.host": "smtp.config.test"}, by=by))
    check("a mail server set at config needs its own sender: the environment's is not "
          "borrowed", r and r[0] == 400 and r[2] == "mail.from"
          and await st.get("mail.host") == "", r)
    bad = [await refused(st.write(ch, by=by)) for ch in (
        {"mail.host": "smtp.config.test", "mail.from": "not an address"},
        {"mail.host": "two words", "mail.from": "a@b.test"},
        {"mail.host": "smtp.config.test/x", "mail.from": "a@b.test"},
        {"mail.host": "-smtp.config.test", "mail.from": "a@b.test"},
        {"mail.port": 70000}, {"mail.port": -1}, {"mail.tls": "ssl"},
        {"mail.user": "two\nlines"})]
    check("a server that is not a name, a port that is not a port and a sender that is "
          "not an address are refused",
          all(b and b[0] == 400 for b in bad) and await st.get("mail.host") == "", bad)
    await vault.put("smtp.password", "the config password", by=by)
    await overrides.refresh()
    check("a password under Keys alone changes nothing: there is no server at config "
          "for it to go to",
          mail.conf().source == "environment"
          and mail.conf().password == "the environment's password")
    await put({"mail.host": "smtp.config.test", "mail.from": "Otter Hosting <mail@otter.test>",
               "mail.user": "cfg-user"})
    c = mail.conf()
    check("with a server set at config, the sender, the name and the password all come "
          "from config, and the port is the usual one",
          c.source == "config" and (c.host, c.port, c.tls, c.user, c.password)
          == ("smtp.config.test", 587, "starttls", "cfg-user", "the config password")
          and mail.sender() == ("Otter Hosting", "mail@otter.test")
          and mail.problem() is None and accounts.brand() == "Otter Hosting", c)
    await vault.clear("smtp.password")
    await put({"mail.user": ""})
    c = mail.conf()
    check("...and with no password set at config there is none: the environment's is "
          "never sent to a server typed into a page",
          c.source == "config" and c.password == "" and c.user == ""
          and "environment" not in json.dumps([c.password, c.user]), c)
    await vault.put("smtp.password", "the config password", by=by)
    await put({"mail.user": "cfg-user", "mail.tls": "tls"})
    check("encrypted from the first byte, the usual port is 465; a port that was typed "
          "is kept",
          mail.conf().port == 465
          and (await put({"mail.port": 2525})) and mail.conf().port == 2525)
    real_smtp, real_ssl = mail.smtplib.SMTP, mail.smtplib.SMTP_SSL
    mail.smtplib.SMTP = mail.smtplib.SMTP_SSL = FakeSMTP
    try:
        FakeSMTP.seen.clear()
        await asyncio.to_thread(mail._deliver, "x@example.org", "Hello", "Body\n")
        sent_tls = dict(FakeSMTP.seen[-1])
        await put({"mail.tls": "none"})
        await asyncio.to_thread(mail._deliver, "x@example.org", "Hello", "Body\n")
        sent_plain = dict(FakeSMTP.seen[-1])
        await put({"mail.host": ""})
        await asyncio.to_thread(mail._deliver, "x@example.org", "Hello", "Body\n")
        sent_env = dict(FakeSMTP.seen[-1])
    finally:
        mail.smtplib.SMTP, mail.smtplib.SMTP_SSL = real_smtp, real_ssl
    check("a mail goes out through the server set at config, signed in with config's "
          "name and password, from config's sender",
          sent_tls["host"] == "smtp.config.test" and sent_tls["port"] == 2525
          and sent_tls["login"] == ("cfg-user", "the config password")
          and sent_tls["sent"][0] == "mail@otter.test" and "Otter Hosting" in sent_tls["sent"][2],
          sent_tls)
    check("with no encryption no name or password is sent at all",
          sent_plain["host"] == "smtp.config.test" and sent_plain["login"] is None, sent_plain)
    check("with the server at config emptied, mail is the environment's again, whole",
          sent_env["host"] == "smtp.fox.test"
          and sent_env["login"] == ("env-user", "the environment's password")
          and sent_env["sent"][0] == "hello@fox.test" and mail.conf().source == "environment"
          and accounts.brand() == "Fox Hosting", sent_env)
    passwords = [m["login"] for m in FakeSMTP.seen if m["host"] == "smtp.config.test"]
    check("the environment's password never went to the server typed at config",
          passwords and all(p is None or p[1] == "the config password" for p in passwords),
          passwords)
    await put({"mail.host": "smtp.config.test", "mail.tls": "starttls", "mail.port": 0})
    kept = overrides.current()
    real_everything = st.everything

    async def broken():
        raise RuntimeError("the database is away")
    st.everything = broken
    try:
        after = await overrides.refresh()
    finally:
        st.everything = real_everything
    check("when the database cannot be read, the last known settings stand: mail is not "
          "switched back by a hiccup",
          after == kept and mail.conf().host == "smtp.config.test")
    async with db.session() as s:
        (await s.get(Setting, "mail.host")).value = "smtp.other.test"
    lazy = (await overrides.refresh(force=False)).mail.host
    forced = (await overrides.refresh()).mail.host
    check("a change made by the other process is picked up at the next read, not at "
          "every call",
          (lazy, forced) == ("smtp.config.test", "smtp.other.test")
          and overrides.REFRESH_SECONDS <= 10, (lazy, forced))
    await put({"mail.host": None, "mail.from": None, "mail.user": None, "mail.tls": None,
               "mail.port": None})
    async with db.session() as s:
        left = (await s.execute(select(Setting.key).where(Setting.key.like("mail.%")))
                ).scalars().all()
    check("a setting put back to its default leaves no row behind",
          left == [] and mail.conf().source == "environment", left)

    # --- 2. the sign-up switch ------------------------------------------------------------
    seen = {}
    for env in (False, True):
        config.CUSTOMER_SIGNUP = env
        for choice in ("environment", "open", "closed"):
            await put({"signup.open": choice})
            seen[env, choice] = (accounts.signup_switch(), accounts.signup_open())
    config.CUSTOMER_SIGNUP = False
    check("new accounts are open or closed as the owner chose at config; left alone, as "
          "the environment says",
          seen == {(False, "environment"): (False, False), (False, "open"): (True, True),
                   (False, "closed"): (False, False), (True, "environment"): (True, True),
                   (True, "open"): (True, True), (True, "closed"): (False, False)}, seen)
    await put({"signup.open": "open"})
    kept_host, config.SMTP_HOST = config.SMTP_HOST, ""
    closed_without_mail = (accounts.signup_switch(), accounts.signup_open())
    config.SMTP_HOST = kept_host
    check("...and open means nothing without a way to send the link",
          closed_without_mail == (True, False) and accounts.signup_open() is True)

    # --- 3. Turnstile and CurseForge keys -------------------------------------------------
    check("with no Turnstile keys anywhere, nobody is asked whether they are a person",
          not turnstile.enabled() and turnstile.site_key() is None
          and "challenges.cloudflare.com" not in surfaces._csp("console"))
    await put({"turnstile.site_key": "0x4AAAAAAAconfigSiteKey"})
    half = (turnstile.enabled(), overrides.current().turnstile)
    await vault.put("turnstile.secret", "0x4AAAAAAAconfigSecretKeyValue", by=by)
    await overrides.refresh()
    check("half a pair is no pair: a site key without its secret turns nothing on",
          half == (False, None))
    check("with both set at config, the console asks, with config's keys, and only the "
          "console's pages may load the widget",
          turnstile.enabled() and turnstile.site_key() == "0x4AAAAAAAconfigSiteKey"
          and turnstile._keys()[1] == "0x4AAAAAAAconfigSecretKeyValue"
          and "challenges.cloudflare.com" in surfaces._csp("console")
          and "challenges.cloudflare.com" not in surfaces._csp("config")
          and "challenges.cloudflare.com" not in surfaces._csp("panel"))
    config.TURNSTILE_SITE_KEY, config.TURNSTILE_SECRET = "env-site-key-0000", ""
    await put({"turnstile.site_key": ""})
    mixed = (turnstile.enabled(), turnstile._keys())
    config.TURNSTILE_SITE_KEY = ""
    check("the environment's site key is never paired with config's secret",
          mixed == (False, ("env-site-key-0000", "")), mixed)
    await vault.clear("turnstile.secret")
    check("with no CurseForge key anywhere there is none",
          curseforge.api_key() == "" and (await overrides.refresh()).curseforge is None)
    await vault.put("curseforge.key", "cf-config-key-000000000000", by=by)
    await overrides.refresh()
    config.CURSEFORGE_API_KEY = "cf-env-key"
    first = curseforge.api_key()
    await vault.clear("curseforge.key")
    await overrides.refresh()
    second = curseforge.api_key()
    config.CURSEFORGE_API_KEY = ""
    check("a CurseForge key set at config is the one used; taken away, the environment's "
          "is", (first, second) == ("cf-config-key-000000000000", "cf-env-key"),
          (first, second))

    read = set()
    for path in sorted((ROOT / "app").rglob("*.py")):
        read |= set(re.findall(r"""vault\.use\(\s*["']([\w.]+)["']""",
                               path.read_text(encoding="utf-8")))
    says = {e["name"]: e["used"] for e in await vault.status()}
    check("the keys page says which keys are at work and which are kept for later, and "
          "it is right about every one",
          read == {n for n, used in says.items() if used}
          and read == {"smtp.password", "turnstile.secret", "curseforge.key",
                       "stripe.secret.test", "stripe.secret.live",
                       "stripe.webhook.test", "stripe.webhook.live",
                       "alerts.discord", "backup.access_key", "backup.secret_key",
                       "backup.node_access_key", "backup.node_secret_key",
                       "backup.password"}, (read, says))

    # --- 4. the words of the mails --------------------------------------------------------
    stored = {n: await st.get(f"mail.text.{n}") for n in mailtext.BUILTIN}
    check("every mail has a built-in text that passes its own rules",
          all(mailtext.tidy(n, t) == t for n, t in mailtext.BUILTIN.items())
          and set(mailtext.BUILTIN) == set(mailtext.FIELDS) == set(mailtext.LABELS)
          and stored == mailtext.BUILTIN)
    ok = {"subject": "Hello from {brand}", "body": "Go here:\n\n{link}\n"}
    wrong = {
        "the link left out": {"subject": "Hi", "body": "No link in this one.\n"},
        "the link only in the subject": {"subject": "{link}", "body": "See above.\n"},
        "a name it does not know": {"subject": "Hi", "body": "{link} {password}\n"},
        "reaching into the program": {"subject": "Hi", "body": "{link} {link.__class__}\n"},
        "a format trick": {"subject": "Hi", "body": "{link} {0} {}\n"},
        "another mail's name": {"subject": "Hi", "body": "{link} {signin}\n"},
        "no subject": {"subject": "  ", "body": "{link}\n"},
        "a subject too long": {"subject": "x" * 151, "body": "{link}\n"},
        "a body too long": {"subject": "Hi", "body": "{link}" + "x" * 4000},
        "a control character": {"subject": "Hi", "body": "{link}\x00\n"},
        "something extra": {"subject": "Hi", "body": "{link}\n", "html": "<b>"},
        "not text": {"subject": "Hi", "body": ["{link}"]},
        "not a text at all": "{link}",
    }
    said = {why: bad_text("signup", v) for why, v in wrong.items()}
    check("the owner's own words for a mail are refused if they leave out the link the "
          "mail is for, or use a name the mail does not know",
          all(said.values()) and mailtext.tidy("signup", ok)["body"] == "Go here:\n\n{link}\n",
          [w for w, t in said.items() if not t])
    filled = mailtext.render({"subject": "A {brand} thing", "body": "{link} {brand} {later}\n"},
                             brand="Fox {link}", link="https://x.test/#/f/abc")
    check("filling a text in is plain replacement, once: what is put in is not filled in "
          "again, and a name with nothing given stays as it stands",
          filled == ("A Fox {link} thing", "https://x.test/#/f/abc Fox {link} {later}\n"),
          filled)
    r = await refused(st.write({"mail.text.reset": wrong["the link left out"]}, by=by))
    check("...refused by the setting too, with the mail named",
          r and r[0] == 400 and r[2] == "mail.text.reset", r)
    inbox = []
    mail.transport = lambda to, subject, body: inbox.append((to, subject, body))
    await put({"signup.open": "open"})
    await accounts.request_signup("new@example.org", ip="198.51.100.7")
    await mail.drain()
    builtin = inbox[-1]
    await put({"mail.text.signup": {"subject": "Welcome to {brand}!",
                                    "body": "Your den is nearly ready.\r\n\r\n{link}\r\n"}})
    await accounts.request_signup("newer@example.org", ip="198.51.100.8")
    await mail.drain()
    custom = inbox[-1]
    link = re.search(r"https://console\.bf\.test/#/finish/[\w-]{20,}", custom[2])
    check("a sign-up mail uses the built-in text until the owner writes another, and "
          "then theirs, with the link and the name filled in",
          builtin[1] == "Finish making your Fox Hosting account"
          and "choose your password" in builtin[2]
          and custom[0] == "newer@example.org" and custom[1] == "Welcome to Fox Hosting!"
          and custom[2].startswith("Your den is nearly ready.\n\n") and link is not None
          and "{" not in custom[2], custom)
    await put({"mail.text.signup": None})
    throttle_free = "third@example.org"
    await accounts.request_signup(throttle_free, ip="198.51.100.9")
    await mail.drain()
    check("put back to the built-in text, it is the built-in text again",
          inbox[-1][1] == "Finish making your Fox Hosting account", inbox[-1][1])
    async with db.session() as s:
        bodies = (await s.execute(select(OutboundMail.body))).scalars().all()
    check("a sent mail's text is not kept (it held a working link)", set(bodies) == {""})

    # --- 5. announcements and maintenance -------------------------------------------------
    now = time.time()
    notices.forget()
    quiet = await notices.current("console")
    check("with nothing written, the console shows nothing",
          quiet == {"maintenance": {"on": False, "message": ""}, "announcements": []}, quiet)
    bad = [await refused(notices.create(b, now)) for b in (
        {"text": "", "scope": "console"}, {"text": "x" * 401, "scope": "console"},
        {"text": "two\nlines", "scope": "console"}, {"text": "Hi", "scope": "panel"},
        {"text": "Hi"}, {"text": "Hi", "scope": "console", "tone": "angry"},
        {"text": "Hi", "scope": "console", "starts": "soon"},
        {"text": "Hi", "scope": "console", "starts": now + 500 * 86400},
        {"text": "Hi", "scope": "console", "starts": now + 7200, "ends": now + 3600},
        {"text": "Hi", "scope": "console", "html": True}, {"text": 5, "scope": "console"},
        None, [])]
    check("an announcement that is not one is refused",
          all(b and b[0] == 400 for b in bad), [b and b[0] for b in bad])
    a_console = await notices.create({"text": " Backups   at 02:00. ", "scope": "console"}, now)
    a_home = await notices.create({"text": "New plans soon.", "scope": "home",
                                   "tone": "info"}, now)
    a_all = await notices.create({"text": "<script>alert(1)</script> & <b>bold</b>",
                                  "scope": "all", "tone": "warning"}, now)
    a_later = await notices.create({"text": "Tomorrow's news.", "scope": "console",
                                    "starts": now + 86400}, now)
    a_over = await notices.create({"text": "Yesterday's news.", "scope": "console",
                                   "starts": now - 7200, "ends": now + 60}, now)
    at_console = await notices.current("console", now)
    at_home = await notices.current("home", now)
    check("an announcement shows where it says: the console's at the console, the "
          "storefront's at the storefront, and one for all at both, newest first",
          [n["text"] for n in at_console["announcements"]]
          == ["Yesterday's news.", "<script>alert(1)</script> & <b>bold</b>",
              "Backups at 02:00."]
          and [n["text"] for n in at_home["announcements"]]
          == ["<script>alert(1)</script> & <b>bold</b>", "New plans soon."], at_console)
    check("...when it says: not before it starts, not after it ends",
          [n["text"] for n in (await notices.current("console", now + 120))["announcements"]]
          == ["<script>alert(1)</script> & <b>bold</b>", "Backups at 02:00."]
          and "Tomorrow's news." in [n["text"] for n in (
              await notices.current("console", now + 90000))["announcements"]])
    check("what a page is given is the text and its tone, and nothing about when it "
          "ends, who wrote it or what else is planned",
          all(set(n) == {"text", "tone"} for n in at_console["announcements"])
          and "Tomorrow" not in json.dumps(at_console), at_console)
    check("an announcement is kept exactly as typed: it is text, and it is for the page "
          "to show it as text",
          at_console["announcements"][1] == {"text": "<script>alert(1)</script> & <b>bold</b>",
                                             "tone": "warning"})
    check("no other address is given announcements",
          (await notices.current("panel", now))["announcements"] == []
          and (await notices.current("config", now))["announcements"] == [])
    states = {n["text"]: n["state"] for n in await notices.everything(now)}
    check("the owner sees every one and where it stands: scheduled, showing, ended",
          states["Tomorrow's news."] == "scheduled" and states["Backups at 02:00."] == "showing"
          and {n["text"]: n["state"] for n in await notices.everything(now + 120)}
          ["Yesterday's news."] == "ended", states)
    extra = [await notices.create({"text": f"Note {n}", "scope": "console"}, now)
             for n in range(3)]
    check("at most three show at once at one address: the newest",
          [n["text"] for n in (await notices.current("console", now))["announcements"]]
          == ["Note 2", "Note 1", "Note 0"])
    for e in extra:
        await notices.delete(e["id"])
    before, changed = await notices.update(a_console["id"], {"text": "Backups at 03:00.",
                                                             "tone": "warning"}, now)
    shown_now = await notices.current("console")
    check("a change says what it was before, and is seen at once in the process that "
          "made it",
          before == {"text": "Backups at 02:00.", "tone": "info"}
          and changed["text"] == "Backups at 03:00."
          and "Backups at 03:00." in [n["text"] for n in shown_now["announcements"]],
          (before, shown_now))
    r1 = await refused(notices.update(a_console["id"], {"ends": now - 86400 * 2}, now))
    r2 = await refused(notices.update(a_later["id"], {"ends": now + 3600}, now))
    r3 = await refused(notices.update(987654, {"text": "x"}, now))
    r4 = await refused(notices.update(a_console["id"], {}, now))
    check("an end before its start, nothing to change and nobody's announcement are "
          "refused", [r and r[0] for r in (r1, r2, r3, r4)] == [400, 400, 404, 400],
          (r1, r2, r3, r4))
    keep = notices.MAX_KEPT
    notices.MAX_KEPT = 5
    r = await refused(notices.create({"text": "One more", "scope": "console"}, now))
    notices.MAX_KEPT = keep
    check("only so many are kept on the books", r and r[0] == 409, r)
    check("the till is closed until the owner opens it",
          await catalogue.selling() == {"open": False, "why": "closed"})
    await put({"checkout.open": True})
    opened = await catalogue.selling()
    await put({"maintenance.on": True, "maintenance.message": "Back at six."})
    notices.forget()
    during = await notices.current("console")
    check("maintenance shows its line at the console and the storefront, and closes the "
          "till while it is on",
          opened == {"open": True, "why": ""}
          and during["maintenance"] == {"on": True, "message": "Back at six."}
          and (await notices.current("home"))["maintenance"]["on"] is True
          and await catalogue.selling() == {"open": False, "why": "maintenance"}, during)
    await put({"maintenance.on": False})
    notices.forget()
    check("...and off again, the till is as the owner left it",
          await catalogue.selling() == {"open": True, "why": ""}
          and (await notices.current("console"))["maintenance"]["on"] is False)
    for gone in (a_home, a_all, a_later, a_over):
        await notices.delete(gone["id"])

    # --- 6. legal documents: versions, kept for good -----------------------------------
    first = await legal.overview()
    check("there are four documents, and none has been published",
          [d["document"] for d in first] == ["terms", "privacy", "acceptable-use", "refunds"]
          and all(d["current"] is None and d["versions"] == 0 for d in first)
          and await legal.current_versions() == {} and await legal.read("terms") is None)
    bad = [await refused(legal.publish(doc, title=t, body=b, note=n, by=by))
           for doc, t, b, n in (
               ("terms", "", "Text.", ""), ("terms", "T", "   ", ""),
               ("terms", "T" * 121, "Text.", ""), ("terms", "T", "x" * 200_001, ""),
               ("terms", "T", "Bell\x07.", ""), ("terms", "T", "Text.", "n" * 201),
               ("terms", None, "Text.", ""), ("terms", "T", ["Text."], ""))]
    r = await refused(legal.publish("cookies", title="T", body="Text.", by=by))
    check("a document that is not one is refused, and so is one that does not exist",
          all(b and b[0] == 400 for b in bad) and r and r[0] == 404, (bad, r))
    v1 = await legal.publish("terms", title="  Terms of   service ",
                             body="1. Be kind.\r\n2. Pay on time.\r\n", by=by)
    v2 = await legal.publish("terms", title="Terms of service",
                             body="1. Be kind.\n2. Pay on time.\n3. No griefing.\n",
                             note="Added rule 3.", by=by)
    one, two = await legal.read("terms", 1), await legal.read("terms", 2)
    check("publishing is always a new version, numbered one past the last",
          (v1["version"], v2["version"]) == (1, 2) and v1["title"] == "Terms of service"
          and two["note"] == "Added rule 3." and (await legal.read("terms"))["version"] == 2)
    check("...and the earlier version is exactly as it was published",
          one["body"] == "1. Be kind.\n2. Pay on time.\n" and one["version"] == 1
          and two["body"].endswith("3. No griefing.\n"), one)
    r = await refused(legal.publish("terms", title="Terms of service",
                                    body="1. Be kind.\n2. Pay on time.\n3. No griefing.",
                                    by=by))
    check("word for word what is already published is not published again",
          r and r[0] == 409 and len(await legal.versions("terms")) == 2, r)
    got = await asyncio.gather(*(legal.publish(
        "privacy", title="Privacy", body=f"Draft {n}.\n", by=by) for n in range(8)),
        return_exceptions=True)
    numbers = sorted(g["version"] for g in got if isinstance(g, dict))
    listed = await legal.versions("privacy")
    check("eight published at once get eight different numbers, with no gap, and none "
          "is turned away",
          numbers == list(range(1, 9)) and [v["version"] for v in listed] == list(range(8, 0, -1))
          and all("body" not in v for v in listed), got)
    seen = await legal.overview()
    check("the overview says each document's current version, who published it and how "
          "many there were, without the text",
          {d["document"]: (d["versions"], (d["current"] or {}).get("version")) for d in seen}
          == {"terms": (2, 2), "privacy": (8, 8), "acceptable-use": (0, None),
              "refunds": (0, None)}
          and seen[0]["current"]["by"] == "chief" and "body" not in seen[0]["current"]
          and await legal.current_versions() == {"terms": 2, "privacy": 8}, seen)
    check("a version that does not exist is not found, whatever is asked for",
          await legal.read("terms", 3) is None and await legal.read("terms", "2") is None
          and await legal.read("terms", True) is None)
    hits = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        src = path.read_text(encoding="utf-8")
        if re.search(r"delete\(\s*LegalVersion|update\(\s*LegalVersion|\.body\s*=[^=]", src) \
                and "LegalVersion" in src:
            hits.append(path.relative_to(ROOT).as_posix())
    check("nowhere in the app is a published version changed or removed",
          hits == [] and not [n for n in dir(legal)
                              if re.match(r"(delete|remove|update|edit|withdraw)", n)], hits)

    # --- 7. the routes: the owner's, at config, unlocked ---------------------------------
    setup = await access.begin_setup("chief", PW)
    secret = setup["secret"]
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

        main._open_state.update(open=True, at=time.monotonic())
        writes = (
            ("POST", "/api/config/notices", {"text": "Free servers!", "scope": "all"}),
            ("PUT", f"/api/config/notices/{a_console['id']}", {"text": "Hacked."}),
            ("DELETE", f"/api/config/notices/{a_console['id']}", None),
            ("POST", "/api/config/legal/terms", {"title": "Terms", "body": "Anything goes.\n"}),
            ("POST", "/api/config/mail/test", {"to": "victim@example.org"}),
            ("PUT", "/api/config/settings", {"changes": {"maintenance.on": True}}),
            ("PUT", "/api/config/settings",
             {"changes": {"mail.text.reset": {"subject": "x", "body": "{link} evil"}}}))
        reads = (("GET", "/api/config/notices", None), ("GET", "/api/config/legal", None),
                 ("GET", "/api/config/legal/terms", None))

        async def state():
            async with db.session() as s:
                n_legal = len((await s.execute(select(LegalVersion.id))).scalars().all())
            return json.dumps([await notices.everything(now), n_legal,
                               await st.get("maintenance.on"), await st.get("mail.text.reset"),
                               len(inbox)])
        was = await state()
        people = {"an admin who is not the owner": deputy, "a customer": ann,
                  **{f"{role} staff": user for role, user in staff.items()}}
        for who, user in people.items():
            seen = {}
            for door in HOSTS:
                cookie = (await sign_in(user, door)) if door != "home" else None
                for m, p, b in writes + reads:
                    seen[door, m, p] = (await call(m, p, door, cookie, b))[0]
            wrong_ = {k: v for k, v in seen.items()
                      if v != (401 if k[0] == "config" else 404)}
            check(f"{who} cannot read or write an announcement, a legal document, a mail "
                  "text or maintenance mode, nor send a test mail, from any address",
                  not wrong_ and await state() == was, wrong_)
        me = await sign_in(owner, "config")
        seen = [await call(m, p, "config", me, b) for m, p, b in writes]
        check("the owner at config with the session locked changes none of it either",
              all(s == 403 and b.get("error") == "locked" for s, b in seen)
              and await state() == was, [s for s, _ in seen])
        status, body = await call("GET", "/api/config/notices", "config", me)
        check("locked, the owner reads the announcements and what each address is showing",
              status == 200 and [n["text"] for n in body["announcements"]]
              == ["Backups at 03:00."]
              and body["showing"]["console"]["announcements"][0]["text"] == "Backups at 03:00."
              and body["showing"]["home"]["announcements"] == []
              and body["maintenance"] == {"on": False, "message": "Back at six."}, body)
        await call("POST", "/api/config/unlock", "config", me, {"code": await new_code()})
        status, body = await call("POST", "/api/config/notices", "config", me,
                                  {"text": "Welcome to the new console.", "scope": "console"})
        made = body.get("announcement", {})
        status2, body2 = await call("GET", "/api/account/options", "console")
        check("unlocked, the owner writes an announcement, and the console's page is given "
              "it before anybody signs in",
              status == 200 and made.get("state") == "showing" and status2 == 200
              and body2["notices"]["announcements"][0]
              == {"text": "Welcome to the new console.", "tone": "info"}, (body, body2))
        status, body = await call("PUT", f"/api/config/notices/{made.get('id')}", "config", me,
                                  {"scope": "home"})
        status2, body2 = await call("GET", "/api/account/options", "console")
        status3, body3 = await call("DELETE", f"/api/config/notices/{made.get('id')}",
                                    "config", me)
        check("...moves it to the storefront, so the console stops showing it, and removes "
              "it", status == 200 and body["changed"] == ["scope"]
              and "Welcome to the new console." not in json.dumps(body2) and status3 == 200,
              (body, body2, body3))
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"maintenance.on": True,
                                               "maintenance.message": "Moving house."}})
        status2, body2 = await call("GET", "/api/account/options", "console")
        check("maintenance switched on at config is on the console's page at once",
              status == 200 and body2["notices"]["maintenance"]
              == {"on": True, "message": "Moving house."}, (body, body2))
        await call("PUT", "/api/config/settings", "config", me,
                   {"changes": {"maintenance.on": False}})
        status, body = await call("POST", "/api/config/legal/refunds", "config", me,
                                  {"title": "Refunds", "body": "Within seven days.\n",
                                   "note": "First version."})
        status2, body2 = await call("GET", "/api/config/legal/refunds", "config", me)
        status3, body3 = await call("GET", "/api/config/legal/terms?version=1", "config", me)
        status4, body4 = await call("GET", "/api/config/legal/cookies", "config", me)
        status5, body5 = await call("POST", "/api/config/legal/cookies", "config", me,
                                    {"title": "C", "body": "x"})
        check("the owner publishes a document by route and reads any version of any "
              "document back",
              status == 200 and body["published"]["version"] == 1 and status2 == 200
              and body2["shown"]["body"] == "Within seven days.\n"
              and body2["versions"][0]["note"] == "First version."
              and body3["shown"]["version"] == 1
              and body3["shown"]["body"] == "1. Be kind.\n2. Pay on time.\n"
              and (status4, status5) == (404, 404), (body, body2, body3))
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"mail.text.reset": {
                                      "subject": "A new password for {brand}",
                                      "body": "Here:\n{link}\n"}}})
        async with db.session() as s:
            last = (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "config.settings").order_by(AuditEntry.id.desc())
            )).scalars().first()
        check("a mail's text is changed by route; the log says so and keeps the old words "
              "and the new",
              status == 200 and body["changed"][0]["key"] == "mail.text.reset"
              and last.detail == "mail.text.reset: the text was changed"
              and last.before["mail.text.reset"] == mailtext.BUILTIN["reset"]
              and last.after["mail.text.reset"]["subject"] == "A new password for {brand}",
              (body, last.detail))
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"mail.text.reset": None, "mail.port": None}})
        check("...and put back to the built-in text by route",
              status == 200 and await st.get("mail.text.reset") == mailtext.BUILTIN["reset"],
              body)
        n = len(inbox)
        status, body = await call("POST", "/api/config/mail/test", "config", me,
                                  {"to": " Owner@Example.org "})
        check("a test mail is sent now, to the address typed, and the reply says the "
              "server took it",
              status == 200 and body["ok"] is True and len(inbox) == n + 1
              and inbox[-1][0] == "owner@example.org"
              and inbox[-1][1] == "A test from Fox Hosting", (body, inbox[-1]))

        def failing(to, subject, body):
            raise OSError("connection refused, password hunter2")
        mail.transport = failing
        status, body = await call("POST", "/api/config/mail/test", "config", me,
                                  {"to": "owner@example.org"})
        mail.transport = lambda to, subject, body: inbox.append((to, subject, body))
        check("when the server does not take it, the reply says what kind of failure, "
              "never the server's own words",
              status == 200 and body["ok"] is False and body["problem"] == "OSError"
              and "hunter2" not in json.dumps(body), body)
        codes = [(await call("POST", "/api/config/mail/test", "config", me,
                             {"to": "owner@example.org"}))[0] for _ in range(4)]
        status, body = await call("POST", "/api/config/mail/test", "config", me,
                                  {"to": "not an address"})
        check("one mailbox is sent only a few an hour, also by the owner; and a test goes "
              "to an address or nowhere",
              429 in codes and codes[-1] == 429 and status == 400, codes)
        async with db.session() as s:
            logged = (await s.execute(select(AuditEntry).where(AuditEntry.action.in_(
                ("config.notices", "config.legal", "config.mail"))).order_by(AuditEntry.id)
            )).scalars().all()
        words = [(e.ok, e.detail) for e in logged]
        check("announcements, publications and test mails are on the record, the address "
              "masked",
              any(ok and d.startswith("wrote an announcement for console") for ok, d in words)
              and any(ok and d.startswith("removed an announcement") for ok, d in words)
              and any(ok and d.startswith("published version 1 of refunds") for ok, d in words)
              and any(ok and "test mail to o***@example.org: taken" in d for ok, d in words)
              and any(not ok and "not sent: OSError" in d for ok, d in words)
              and not any("owner@example.org" in d for _, d in words)
              and all(e.door == "config" for e in logged), words)

    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed ({_dbtest.label()})")
    return passed == len(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
