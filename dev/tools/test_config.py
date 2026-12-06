#!/usr/bin/env python3
"""The config address: settings, sealed keys, and the ten-minute unlock.

What must hold:

  * a setting is one of the declared ones, of its declared type and range,
    when it is written and when it is read back; several are written all
    together or not at all; an undeclared row is never read (app/settings.py);
  * a key another service issued is sealed, is used but never shown again,
    does not go in the wrong slot, and a sealed row moved under another name
    in the database does not open (app/vault.py);
  * only a fresh two-factor code unlocks a session, only a session at the
    config address, only that one session, for ten minutes that do not
    slide; and what moves money asks for a code of its own anyway
    (app/unlock.py);
  * all of it is the owner's, at the config address: not an admin's, not
    staff's, not a customer's, and at no other address even for the owner;
  * what was changed is in the log, with the old value and the new; a key's
    value is in no log, no reply and no other table.

Offline. SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_config.py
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
for name in ("MAIL_FROM", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP",
             "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME", "REDIS_URL"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select, text as sql  # noqa: E402

from app import access, auth, config, db, nodes, surfaces, unlock, vault  # noqa: E402
from app import settings as st  # noqa: E402
from app import main  # noqa: E402
from app.db.models import AuditEntry, Secret, Session as SessionRow, Setting, User  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
out = []
PW = "a fine long passphrase"

# Made-up keys of the right shapes. None of them was ever issued by anybody.
SK_TEST = "sk_test_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
SK_LIVE = "sk_live_" + "z9Y8x7W6v5U4t3S2r1Q0pOnM"
RK_LIVE = "rk_live_" + "m1N2b3V4c5X6z7L8k9J0hGfD"
WH_SEC = "whsec_" + "Q1w2E3r4T5y6U7i8O9p0AsDf"
PK_LIVE = "pk_live_" + "p1O2i3U4y5T6r7E8w9Q0"
PK_TEST = "pk_test_" + "q1W2e3R4t5Y6u7I8o9P0"


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def refused(coro):
    """(status, text[, key]) of what a call raises, else None."""
    try:
        await coro
    except st.SettingError as e:
        return e.status, str(e), e.key
    except vault.VaultError as e:
        return e.status, str(e)
    except auth.AuthError as e:
        return e.status, str(e)
    except unlock.Locked as e:
        return 403, str(e)
    return None


def bad_setting(key, value):
    try:
        st.clean(key, value)
    except st.SettingError as e:
        return e.status
    return None


def bad_key(name, value):
    """The refusal's text for a value that must not be kept, else None."""
    try:
        vault.check(name, value)
    except vault.VaultError as e:
        return str(e)
    return None


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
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

    # --- 1. settings: declared, typed, all or nothing ---------------------------------
    specs = st.describe()
    check("every setting is declared once, in a group the screen knows, with a default "
          "that passes its own check",
          len(specs) == len(st.SPECS) and all(
              d["group"] in st.GROUPS and d["label"] and st.clean(d["key"], d["default"])
              == d["default"] for d in specs))
    check("before anybody sets anything, every setting reads as its default",
          await st.everything() == {k: v.default for k, v in st.SPECS.items()})
    check("the defaults sell nothing and take no real money: checkout is closed, Stripe "
          "is in test, there is no maintenance",
          await st.get("checkout.open") is False and await st.get("stripe.mode") == "test"
          and await st.get("maintenance.on") is False)
    check("a switch is on or off, not a word or a number",
          [bad_setting("checkout.open", v) for v in ("true", 1, 0, None, "on")] == [400] * 5
          and st.clean("checkout.open", True) is True)
    check("a number is a whole number in its range: not true, not 1.5, not text",
          [bad_setting("discount.floor_pct", v) for v in (True, 1.5, "50", None, -1, 101,
                                                           10 ** 12)] == [400] * 7
          and st.clean("discount.floor_pct", 0) == 0
          and st.clean("discount.floor_pct", 100) == 100)
    check("a choice is one of its choices",
          [bad_setting("stripe.mode", v) for v in ("LIVE", "prod", "", 1, None)] == [400] * 5)
    check("text is one trimmed line of plain text, no longer than its limit",
          st.clean("maintenance.message", "  Back at six.  ") == "Back at six."
          and [bad_setting("maintenance.message", v)
               for v in ("a\nb", "a\x00b", "a b", "x" * 301, 5, None)] == [400] * 6)
    check("text with a shape has that shape or is empty",
          st.clean("tax.country", "IN") == "IN" and st.clean("tax.country", "") == ""
          and [bad_setting("tax.country", v) for v in ("in", "IND", "1N")] == [400] * 3
          and bad_setting("stripe.publishable.live", PK_TEST) == 400
          and bad_setting("stripe.publishable.test", PK_LIVE) == 400
          and bad_setting("stripe.publishable.live", SK_LIVE) == 400
          and st.clean("stripe.publishable.live", PK_LIVE) == PK_LIVE)
    r = await refused(st.write({"no.such.thing": 1}, by=owner["id"]))
    check("a setting nobody declared cannot be written", r and r[0] == 404, r)
    r = await refused(st.write({"timings.grace_days": 5, "discount.floor_pct": 500},
                               by=owner["id"]))
    check("several are written together or not at all: one bad value, nothing changes",
          r and r[0] == 400 and r[2] == "discount.floor_pct"
          and await st.get("timings.grace_days") == 3, r)
    check("nothing, or not a set of changes, is refused",
          [(await refused(st.write(v, by=None)))[0] for v in ({}, None, [], "x")] == [400] * 4)
    done = await st.write({"timings.grace_days": 5, "discount.floor_pct": 50,
                           "maintenance.message": " Back soon "}, by=owner["id"])
    check("a write says what actually changed, old and new: a value it already had is "
          "not a change",
          sorted((c["key"], c["old"], c["new"]) for c in done)
          == [("maintenance.message", "", "Back soon"), ("timings.grace_days", 3, 5)], done)
    seen = await st.when()
    check("...and who changed it is kept",
          seen.get("timings.grace_days", {}).get("by") == "chief"
          and "discount.floor_pct" not in seen, seen)
    check("writing the same again changes nothing",
          await st.write({"timings.grace_days": 5}, by=deputy["id"]) == []
          and (await st.when())["timings.grace_days"]["by"] == "chief")
    r = await refused(st.write({"timings.warn_days": 20}, by=owner["id"]))
    r2 = await refused(st.write({"timings.suspended_days": 2}, by=owner["id"]))
    check("the last warning cannot come more days ahead than a suspended server is kept, "
          "whichever of the two is changed",
          r and r[0] == 400 and r2 and r2[0] == 400
          and await st.get("timings.warn_days") == 3, (r, r2))
    done = await st.write({"timings.warn_days": 20, "timings.suspended_days": 30},
                          by=owner["id"])
    check("...and both can be changed together", len(done) == 2)
    r = await refused(st.write({"stripe.mode": "live"}, by=owner["id"]))
    check("Stripe does not go live without the live publishable key",
          r and r[0] == 409 and await st.get("stripe.mode") == "test", r)
    async with db.session() as s:
        s.add(Setting(key="left.behind", value={"anything": True}))
        s.add(Setting(key="discount.floor_pct", value=900))
        s.add(Setting(key="tax.country", value=["not", "text"]))
    values = await st.everything()
    check("a row nobody declares is not read, and a stored value that no longer fits "
          "reads as the default",
          "left.behind" not in values and values["discount.floor_pct"] == 50
          and values["tax.country"] == "" and await st.get("discount.floor_pct") == 50, values)
    done = await st.write({"discount.floor_pct": 60}, by=owner["id"])
    check("...and is put right by the next write",
          done == [{"key": "discount.floor_pct", "old": 50, "new": 60}]
          and await st.get("discount.floor_pct") == 60, done)
    st.forget()
    first = await st.peek("maintenance.on")
    async with db.session() as s:
        s.add(Setting(key="maintenance.on", value=True))
    stale = await st.peek("maintenance.on")
    st.forget()
    fresh = await st.peek("maintenance.on")
    check("a peek may be a few seconds old; a read straight from the database is not",
          (first, stale, fresh) == (False, False, True)
          and st.CACHE_SECONDS <= 10, (first, stale, fresh))
    await st.peek("maintenance.on")
    await st.write({"maintenance.on": False}, by=owner["id"])
    check("...and this process's own write is seen at once",
          await st.peek("maintenance.on") is False)
    got = await asyncio.gather(st.write({"tax.collect": True}, by=owner["id"]),
                               st.write({"tax.inclusive": True}, by=owner["id"]),
                               st.write({"tax.registration": "X-1"}, by=owner["id"]),
                               return_exceptions=True)
    values = await st.everything()
    check("three changes at once to three settings all land",
          all(isinstance(g, list) and len(g) == 1 for g in got)
          and values["tax.collect"] and values["tax.inclusive"]
          and values["tax.registration"] == "X-1", got)
    check("no setting holds a secret: nothing declared is named like one",
          not [k for k in st.SPECS if re.search(r"secret|password|token|webhook", k)])

    # --- 2. the vault: sealed, used, never shown --------------------------------------
    empty = await vault.status()
    check("every slot is listed, empty, with no hint",
          [e["name"] for e in empty] == list(vault.SLOTS)
          and not any(e["set"] or e["hint"] or e["readable"] for e in empty))
    check("an empty slot gives the code that needs it nothing",
          await vault.use("stripe.secret.test") is None
          and not await vault.has("stripe.secret.test"))
    done = await vault.put("stripe.secret.test", f"  {SK_TEST}\n", by=owner["id"])
    state = {e["name"]: e for e in await vault.status()}
    mine = state["stripe.secret.test"]
    check("a key is kept: its slot says set, by whom, and its last four characters",
          done == {"name": "stripe.secret.test", "replaced": False} and mine["set"]
          and mine["readable"] and mine["hint"] == SK_TEST[-4:] and mine["set_by"] == "chief"
          and mine["set_at"], mine)
    check("...and nothing the screen is given holds the key",
          SK_TEST not in json.dumps(state) and SK_TEST[:12] not in json.dumps(state))
    async with db.session() as s:
        row = await s.get(Secret, "stripe.secret.test")
        sealed = row.sealed
    check("what is stored is sealed: the key is not in the row",
          SK_TEST not in sealed and SK_TEST[8:] not in sealed and len(sealed) > 80)
    check("the code that talks to the service gets the key itself, trimmed",
          await vault.use("stripe.secret.test") == SK_TEST)
    again = vault._seal("stripe.secret.test", SK_TEST)
    check("sealing the same key twice does not give the same row",
          again != sealed and vault._open("stripe.secret.test", again) == SK_TEST)
    opened_as_node = None
    try:
        opened_as_node = nodes.decrypt(sealed)
    except Exception as e:      # noqa: BLE001
        opened_as_node = type(e).__name__
    check("the key that seals node tokens does not open it",
          opened_as_node == "NodeError", opened_as_node)
    wrong = {
        "a live key in the test slot": ("stripe.secret.test", SK_LIVE),
        "a test key in the live slot": ("stripe.secret.live", SK_TEST),
        "a publishable key": ("stripe.secret.live", PK_LIVE),
        "an organisation key": ("stripe.secret.live", "sk_org_live_" + "x" * 24),
        "no prefix": ("stripe.secret.live", "x" * 32),
        "a webhook secret as a key": ("stripe.secret.live", WH_SEC),
        "a key as a webhook secret": ("stripe.webhook.live", SK_LIVE),
        "a space inside": ("stripe.secret.live", SK_LIVE[:14] + " " + SK_LIVE[14:]),
        "a line break inside": ("curseforge.key", "abcdefgh\nijklmnop"),
        "not plain ASCII": ("curseforge.key", "abcdefghé" * 3),
        "too short": ("curseforge.key", "abc"),
        "too long": ("curseforge.key", "k" * 4097),
        "empty": ("curseforge.key", "   "),
        "not text": ("curseforge.key", 12345678901234567890),
        "a list": ("curseforge.key", ["k" * 20]),
    }
    said = {why: bad_key(n, v) for why, (n, v) in wrong.items()}
    check("a key that is not one, or is for another slot, is refused",
          all(said.values()), [w for w, t in said.items() if not t])

    def repeated(value, text):
        """Whether any six characters in a row of what was typed, past the
        prefix that names its kind, are in the refusal."""
        body = value.strip()[8:]
        return any(body[i:i + 6] in text for i in range(max(0, len(body) - 5)))

    check("...and the refusal never repeats any of what was typed",
          not [w for w, (n, v) in wrong.items()
               if isinstance(v, str) and said[w] and repeated(v, said[w])], said)
    check("(that check can fail: it finds a refusal that does quote the key)",
          repeated(SK_LIVE, f"not a key: {SK_LIVE}") and not repeated(SK_LIVE, "sk_live_ no"))
    check("a restricted key is as good as a secret key, in its own mode's slot",
          vault.check("stripe.secret.live", RK_LIVE) == RK_LIVE
          and bad_key("stripe.secret.test", RK_LIVE))
    await vault.put("smtp.password", " correct horse, bättery ", by=owner["id"])
    state = {e["name"]: e for e in await vault.status()}
    check("a password somebody chose keeps its spaces, and is never hinted at",
          await vault.use("smtp.password") == " correct horse, bättery "
          and state["smtp.password"]["set"] and state["smtp.password"]["hint"] == ""
          and bad_key("smtp.password", "two\nlines") and bad_key("smtp.password", ""))
    await vault.put("turnstile.secret", "0x4AAAAAAAshort1", by=owner["id"])
    state = {e["name"]: e for e in await vault.status()}
    check("a short key gets no hint: four characters would be too much of it",
          state["turnstile.secret"]["set"] and state["turnstile.secret"]["hint"] == "")
    r = await refused(vault.put("made.up", "k" * 32, by=owner["id"]))
    r2 = await refused(vault.use("made.up"))
    r3 = await refused(vault.clear("made.up"))
    check("there are only the declared slots", [x and x[0] for x in (r, r2, r3)] == [404] * 3)
    # Somebody with the database but not the app secret moves a sealed row.
    async with db.session() as s:
        s.add(Secret(name="stripe.secret.live", sealed=sealed, hint="xxxx"))
    state = {e["name"]: e for e in await vault.status()}
    check("a sealed row moved under another name does not open there",
          await vault.use("stripe.secret.live") is None
          and not await vault.has("stripe.secret.live")
          and state["stripe.secret.live"]["set"]
          and not state["stripe.secret.live"]["readable"]
          and state["stripe.secret.live"]["hint"] == "", state["stripe.secret.live"])
    done = await vault.put("stripe.secret.live", SK_LIVE, by=deputy["id"])
    check("...and setting the slot again puts it right",
          done["replaced"] and await vault.use("stripe.secret.live") == SK_LIVE)
    kept, config.SECRET_KEY = config.SECRET_KEY, "a different app secret entirely"
    lost = await vault.use("stripe.secret.test")
    state = {e["name"]: e for e in await vault.status()}
    config.SECRET_KEY = kept
    check("with another app secret nothing opens: unset to the code, 'set it again' to "
          "the owner",
          lost is None and state["stripe.secret.test"]["set"]
          and not state["stripe.secret.test"]["readable"]
          and await vault.use("stripe.secret.test") == SK_TEST)
    check("a key is taken away, once",
          await vault.clear("turnstile.secret") is True
          and await vault.clear("turnstile.secret") is False
          and await vault.use("turnstile.secret") is None)

    # --- 3. the unlock: one session, one code, ten minutes ----------------------------
    setup = await access.begin_setup("chief", PW)
    secret = setup["secret"]
    await access.enable("chief", access.code_at(secret, time.time()))
    owner = await auth.find_user("chief")

    async def new_code():
        """A code the owner has not used: the current one, made usable again."""
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
        return access.code_at(secret, time.time())

    async def session(user, door):
        token, _ = await auth.start_session(user, door=door)
        return token

    cfg, cfg2 = await session(owner, "config"), await session(owner, "config")
    at_panel = await session(owner, "panel")
    check("a session starts locked",
          await unlock.until(cfg) is None and (await refused(unlock.require(cfg)))[0] == 403)
    r = await refused(unlock.open_(cfg, "chief", "000000"))
    check("a wrong code unlocks nothing", r and r[0] == 403 and await unlock.until(cfg) is None, r)
    code = await new_code()
    r = await refused(unlock.open_(at_panel, "chief", code))
    r2 = await refused(unlock.open_("no-such-session", "chief", code))
    r3 = await refused(unlock.open_("", "chief", code))
    check("a session at the panel cannot be unlocked, nor one that does not exist",
          [x and x[0] for x in (r, r2, r3)] == [401] * 3
          and await unlock.until(at_panel) is None, (r, r2, r3))
    began = time.time()
    end = await unlock.open_(cfg, "chief", code)
    check("...and the code was not used up on them: it then unlocks the config session, "
          "for ten minutes",
          abs(end - (began + unlock.WINDOW)) < 5 and unlock.WINDOW == 600
          and abs((await unlock.until(cfg)) - end) < 0.01
          and abs((await unlock.require(cfg)) - end) < 0.01, end - began)
    r = await refused(unlock.open_(cfg2, "chief", code))
    check("a code unlocks once: the same one does not unlock a second session",
          r and r[0] == 403 and await unlock.until(cfg2) is None, r)
    check("only that session is unlocked: the owner's other browser is not",
          await unlock.until(cfg2) is None and await unlock.until(at_panel) is None)
    check("the ten minutes do not slide: one second before the end it is open, one "
          "second after it is not, however much it was used",
          await unlock.until(cfg, now=end - 1) is not None
          and await unlock.until(cfg, now=end + 1) is None
          and (await refused(unlock.require(cfg, now=end + 1)))[0] == 403)
    later = await unlock.open_(cfg, "chief", await new_code())
    check("a new code starts a new ten minutes", later >= end)
    check("it can be locked again at once",
          await unlock.lock(cfg) is True and await unlock.until(cfg) is None
          and await unlock.lock(cfg) is False)
    await unlock.open_(cfg2, "chief", await new_code())
    await auth.revoke(cfg2)
    check("it ends with the session", await unlock.until(cfg2) is None)
    # An admin who is not the owner cannot hold a config session; if a row
    # for one existed anyway, it still could not be unlocked.
    dep_cfg = await session(deputy, "config")
    await access.enable("deputy", access.code_at(
        (await access.begin_setup("deputy", PW))["secret"], time.time()))
    r = await refused(unlock.open_(dep_cfg, "deputy", "123456"))
    r2 = await refused(unlock.open_(dep_cfg, "chief", await new_code()))
    check("a session that is not the owner's own is not unlocked, by anybody's code",
          r and r[0] == 401 and r2 and r2[0] == 401 and await unlock.until(dep_cfg) is None,
          (r, r2))
    old = await session(owner, "config")
    async with db.session() as s:
        (await s.execute(select(SessionRow).where(
            SessionRow.token_sha256 == auth._token_key(old)))).scalar_one().expires_at = \
            db.from_epoch(time.time() - 5)
    r = await refused(unlock.open_(old, "chief", await new_code()))
    check("a session that has run out is not unlocked", r and r[0] == 401, r)
    hits = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        body = path.read_text(encoding="utf-8")
        for m in re.finditer(r"unlocked_until\s*=[^=]", body):
            hits.append(path.relative_to(ROOT).as_posix())
    check("in the app, only the unlock module ever sets a session's window",
          sorted(set(hits)) == ["app/unlock.py"], hits)
    main_src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    check("...it is opened from one place, and no route is handed a key to send back",
          len(re.findall(r"unlock\.open_\(", main_src)) == 1
          and not re.search(r"vault\.use\(|vault\._open\(|\.sealed\b", main_src))

    # --- 4. the routes: the owner's, at config ----------------------------------------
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
        routes = (("GET", "/api/config/unlock", None),
                  ("POST", "/api/config/unlock", {"code": "000000"}),
                  ("DELETE", "/api/config/unlock", None),
                  ("GET", "/api/config/settings", None),
                  ("PUT", "/api/config/settings", {"changes": {"checkout.open": True}}),
                  ("GET", "/api/config/keys", None),
                  ("PUT", "/api/config/keys/curseforge.key", {"value": "k" * 32,
                                                              "code": "000000"}),
                  ("DELETE", "/api/config/keys/curseforge.key", {"code": "000000"}))
        elsewhere = {d: await sign_in(owner, d) for d in ("panel", "dash", "support")}
        seen = [(await call(m, p, d, elsewhere.get(d), b))[0]
                for d in ("panel", "dash", "support", "home", "console") for m, p, b in routes]
        check("none of it exists at any other address, even for the owner signed in there",
              seen == [404] * 40, seen)
        check("nobody signed out reaches it at config",
              [(await call(m, p, "config", None, b))[0] for m, p, b in routes] == [401] * 8)
        others = {"an admin who is not the owner": deputy, **{
            f"{role} staff": user for role, user in staff.items()}}
        for who, user in others.items():
            cookie = await sign_in(user, "config")
            got = [(await call(m, p, "config", cookie, b))[0] for m, p, b in routes]
            check(f"{who} cannot read or change a setting or a key: there is no session "
                  "at config to try with", got == [401] * 8, got)
            for door in ("dash", "support", "panel"):
                if not surfaces.account_allowed(user, door):
                    continue
                cookie = await sign_in(user, door)
                got = [(await call(m, p, door, cookie, b))[0] for m, p, b in routes]
                check(f"...nor from the {door} address, where they do have one",
                      got == [404] * 8, got)
        ann_cookie = await sign_in(ann, "console")
        got = [(await call(m, p, d, ann_cookie, b))[0]
               for d in ("console", "config") for m, p, b in routes]
        check("a customer finds none of it at the console, and has no way in at config",
              got == [404] * 8 + [401] * 8, got)
        check("after all of that, nothing was changed and no key was set",
              await st.get("checkout.open") is False
              and await vault.use("curseforge.key") is None)

        status, body = await call("GET", "/api/config/unlock", "config", me)
        check("the owner's session at config starts locked",
              status == 200 and body == {"unlocked": False, "until": None, "window": 600,
                                         "two_factor": True}, body)
        status, body = await call("GET", "/api/config/settings", "config", me)
        check("locked, the owner still reads every setting and what it holds",
              status == 200 and body["values"]["timings.grace_days"] == 5
              and {d["key"] for d in body["settings"]} == set(st.SPECS)
              and body["unlock"]["unlocked"] is False
              and body["changed"]["timings.grace_days"]["by"] == "chief", body)
        check("...and what they amount to: whether mail can go out and from where, and "
              "whether anybody can ask for an account, with no secret in either",
              set(body["mail"]) == {"configured", "problem", "source", "waiting", "retrying",
                                    "last_error"}
              and isinstance(body["mail"]["configured"], bool)
              and set(body["signup"]) == {"open", "switch", "problem"}
              and isinstance(body["signup"]["open"], bool), (body["mail"], body["signup"]))
        change = {"changes": {"checkout.open": True, "timings.grace_days": 7}}
        status, body = await call("PUT", "/api/config/settings", "config", me, change)
        check("...but changes nothing: the reply says the session is locked, so the screen "
              "can ask for a code",
              status == 403 and body.get("error") == "locked" and body.get("window") == 600
              and await st.get("timings.grace_days") == 5, body)
        status, body = await call("POST", "/api/config/unlock", "config", me, {"code": "000000"})
        check("a wrong code does not unlock", status == 403
              and (await call("GET", "/api/config/unlock", "config", me))[1]["unlocked"] is False)
        status, body = await call("POST", "/api/config/unlock", "config", me, {})
        check("...nor does no code", status == 403, body)
        code = await new_code()
        began = time.time()
        status, body = await call("POST", "/api/config/unlock", "config", me, {"code": code})
        check("a fresh code does, for ten minutes",
              status == 200 and body["unlocked"] and abs(body["until"] - began - 600) < 5, body)
        other = await sign_in(owner, "config")
        status, body = await call("POST", "/api/config/unlock", "config", other, {"code": code})
        check("the same code does not unlock the owner's other browser", status == 403, body)
        status, body = await call("PUT", "/api/config/settings", "config", other, change)
        check("...which is still locked", status == 403 and body.get("error") == "locked")
        status, body = await call("PUT", "/api/config/settings", "config", me, change)
        check("unlocked, the change is made, and the reply says what changed",
              status == 200 and await st.get("checkout.open") is True
              and await st.get("timings.grace_days") == 7
              and sorted(c["key"] for c in body["changed"])
              == ["checkout.open", "timings.grace_days"]
              and body["values"]["checkout.open"] is True and body["unlock"]["unlocked"], body)
        async with db.session() as s:
            logged = (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "config.settings").order_by(AuditEntry.id))).scalars().all()
        last = {e.detail.split(":")[0]: e for e in logged}
        check("each change is in the log, at the config address, with the old value and "
              "the new",
              last["timings.grace_days"].before == {"timings.grace_days": 5}
              and last["timings.grace_days"].after == {"timings.grace_days": 7}
              and last["checkout.open"].ok and last["checkout.open"].door == "config"
              and last["checkout.open"].actor == "chief", [e.detail for e in logged])
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"timings.grace_days": 9, "tax.country": "in"}})
        check("one bad value among several: refused, the setting named, nothing changed",
              status == 400 and body.get("key") == "tax.country"
              and await st.get("timings.grace_days") == 7, body)
        bad = [await call("PUT", "/api/config/settings", "config", me, b)
               for b in ({}, {"changes": []}, {"changes": {}}, {"changes": {"nope": 1}})]
        check("nothing to change, or a setting that does not exist, is refused",
              [b[0] for b in bad] == [400, 400, 400, 404], bad)

        # What moves money asks for a code of its own, unlocked or not.
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"stripe.publishable.live": PK_LIVE,
                                               "stripe.publishable.test": PK_TEST}})
        check("the publishable keys are settings, not secrets: set on the unlocked session",
              status == 200 and len(body["changed"]) == 2, body)
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"stripe.mode": "live"}})
        check("switching Stripe to live is not covered by the unlock: it needs a code",
              status == 403 and body.get("error") != "locked"
              and await st.get("stripe.mode") == "test", body)
        async with db.session() as s:
            await s.execute(sql("DELETE FROM secrets WHERE name = 'stripe.secret.live'"))
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"stripe.mode": "live"}, "code": await new_code()})
        check("with a code, it is still refused while the live keys are not in place, and "
              "says which",
              status == 409 and "secret key" in body["detail"] and "webhook" in body["detail"]
              and body.get("key") == "stripe.mode" and await st.get("stripe.mode") == "test",
              body)

        # Keys.
        status, body = await call("PUT", "/api/config/keys/stripe.secret.live", "config", me,
                                  {"value": SK_LIVE})
        check("a key is not set on an unlocked session alone: it needs a code",
              status == 403 and body.get("error") != "locked"
              and await vault.use("stripe.secret.live") is None, body)
        code = await new_code()
        status, body = await call("PUT", "/api/config/keys/stripe.secret.live", "config", me,
                                  {"value": SK_TEST, "code": code})
        check("a key for the other mode is refused before the code is spent on it",
              status == 400 and "starts with" in body["detail"] and SK_TEST not in json.dumps(body),
              body)
        status, body = await call("PUT", "/api/config/keys/stripe.secret.live", "config", me,
                                  {"value": SK_LIVE, "code": code})
        mine = next((k for k in body.get("keys", []) if k["name"] == "stripe.secret.live"), {})
        check("...so the same code then sets the right one, and the reply holds no key",
              status == 200 and mine.get("set") and mine.get("hint") == SK_LIVE[-4:]
              and SK_LIVE not in json.dumps(body) and await vault.use("stripe.secret.live")
              == SK_LIVE, body)
        status, body = await call("PUT", "/api/config/keys/stripe.webhook.live", "config", me,
                                  {"value": WH_SEC, "code": code})
        check("a code sets one key, not two", status == 403
              and await vault.use("stripe.webhook.live") is None, body)
        status, body = await call("PUT", "/api/config/keys/stripe.webhook.live", "config",
                                  other, {"value": WH_SEC, "code": await new_code()})
        check("with a code a key is set from a session that is not unlocked at all",
              status == 200 and await vault.use("stripe.webhook.live") == WH_SEC, body)
        status, body = await call("PUT", "/api/config/keys/made.up", "config", me,
                                  {"value": "k" * 32, "code": await new_code()})
        check("there is no setting a key that is not a declared slot", status == 404, body)
        status, body = await call("GET", "/api/config/keys", "config", me)
        text = json.dumps(body)
        check("the owner sees which keys are in place, and never a key",
              status == 200 and {k["name"] for k in body["keys"]} == set(vault.SLOTS)
              and not any(v in text for v in (SK_LIVE, SK_TEST, WH_SEC,
                                              "correct horse", SK_LIVE[8:20]))
              and "sealed" not in text, text[:300])
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"stripe.mode": "live"}, "code": await new_code()})
        check("with the live keys in place and a code, Stripe goes live",
              status == 200 and await st.get("stripe.mode") == "live", body)
        status, body = await call("DELETE", "/api/config/keys/stripe.secret.live", "config",
                                  me, {"code": await new_code()})
        check("a key Stripe needs while live is not taken away",
              status == 409 and await vault.use("stripe.secret.live") == SK_LIVE, body)
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"stripe.publishable.live": ""}})
        check("...nor is the live publishable key cleared", status == 409
              and await st.get("stripe.publishable.live") == PK_LIVE, body)
        status, body = await call("DELETE", "/api/config/keys/smtp.password", "config", me, {})
        check("no key is taken away without a code", status == 403
              and await vault.use("smtp.password") is not None, body)
        await call("PUT", "/api/config/settings", "config", me,
                   {"changes": {"stripe.mode": "test"}, "code": await new_code()})
        status, body = await call("DELETE", "/api/config/keys/stripe.secret.live", "config",
                                  me, {"code": await new_code()})
        check("back in test, with a code, it is",
              status == 200 and body["removed"] and await st.get("stripe.mode") == "test"
              and await vault.use("stripe.secret.live") is None, body)
        async with db.session() as s:
            rows = (await s.execute(select(AuditEntry))).scalars().all()
            stored = (await s.execute(select(Setting))).scalars().all()
        everything = json.dumps([[e.action, e.detail, e.before, e.after] for e in rows]
                                + [[r.key, r.value] for r in stored])
        keys_log = [e.detail for e in rows if e.action == "config.keys"]
        check("the log says a key was set, replaced, refused or removed, and by whom",
              any(d == "set the key stripe.secret.live" for d in keys_log)
              and any(d == "removed the key stripe.secret.live" for d in keys_log)
              and any("refused" in d for d in keys_log), keys_log)
        check("...and no key, nor any part or hint of one, is in the log or in a setting",
              not any(v in everything for v in (
                  SK_LIVE, SK_TEST, WH_SEC, RK_LIVE, SK_LIVE[8:20], WH_SEC[6:18],
                  "correct horse", f'"{SK_LIVE[-4:]}"')), "found one")

        # Locking again, and wrong codes.
        status, body = await call("DELETE", "/api/config/unlock", "config", me)
        check("the owner locks the session again", status == 200 and body["unlocked"] is False)
        status, body = await call("PUT", "/api/config/settings", "config", me, change)
        check("...and it is locked", status == 403 and body.get("error") == "locked")
        victim = await sign_in(owner, "config")
        codes = []
        for _ in range(main._REAUTH_TRIES):
            codes.append((await call("POST", "/api/config/unlock", "config", victim,
                                     {"code": "000000"}))[0])
        status, _ = await call("GET", "/api/config/unlock", "config", victim)
        check("a run of wrong codes costs the session it was typed into",
              codes == [403] * (main._REAUTH_TRIES - 1) + [401] and status == 401, codes)
        status, body = await call("GET", "/api/config/unlock", "config", me)
        check("...and only that one", status == 200, body)
        async with db.session() as s:
            row = (await s.execute(select(User).where(User.username == "chief"))).scalar_one()
            row.failures, row.locked_until = 0, None
            row.totp_secret, row.totp_enabled_at = None, None
        status, body = await call("POST", "/api/config/unlock", "config", me, {"code": "123456"})
        status2, body2 = await call("GET", "/api/config/unlock", "config", me)
        status3, body3 = await call("GET", "/api/auth/2fa", "config", me)
        status4, body4 = await call("GET", "/api/auth/session", "config", me)
        check("an owner whose two-factor is off gets nothing at the config address but "
              "the way to turn it on",
              (status, status2) == (403, 403)
              and body.get("error") == body2.get("error") == "two_factor_required"
              and status3 == 200 and body4["authenticated"] is True
              and body4["two_factor_required"] is True, (body, body2, body3, body4))
        token = me.split("=", 1)[1]
        try:
            await unlock.open_(token, "chief", "123456")
            refusal = None
        except auth.AuthError as e:
            refusal = (e.status, str(e).lower())
        check("...and behind the door, an account without two-factor cannot unlock at "
              "all: the answer is to turn it on, not to skip the question",
              refusal and refusal[0] == 409 and "two-factor" in refusal[1]
              and await unlock.until(token) is None, refusal)

    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed")
    return passed == len(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
