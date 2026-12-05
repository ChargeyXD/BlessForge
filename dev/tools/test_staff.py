#!/usr/bin/env python3
"""Who works at the business addresses, and what those addresses ask of them.

What must hold:

  * billing and support staff are made, changed and removed by the owner,
    at the config address, with a fresh two-factor code for every change --
    the session's ten-minute unlock is not enough (app/staff.py);
  * a new member of staff gets a password the program made up, shown once;
    it must be replaced at the first sign-in, stops working if it never
    was, and takes the session it opened with it;
  * the config, dashboard and support addresses do nothing for an account
    without two-factor sign-in, except let it be set up;
  * the panel's account pages neither list staff nor touch them: an admin
    who could reset the billing clerk's password would be the billing clerk;
  * nobody but the owner reaches any of it, from any address;
  * the owner can read what was done at the business addresses, and the
    panel's log is not mixed into it.

Offline. SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_staff.py
"""
import asyncio
import json
import os
import sys
import time

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
for name in ("CUSTOMER_SIGNUP", "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET", "REDIS_URL",
             "MAIL_FROM", "SMTP_HOST"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import access, auth, db, staff, surfaces, unlock  # noqa: E402
from app import main  # noqa: E402
from app.db.models import AuditEntry, Session as SessionRow, User  # noqa: E402

out = []
PW = "a fine long passphrase"
OWN = "my own long passphrase"


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def refused(coro):
    try:
        await coro
    except (staff.StaffError, auth.AuthError) as e:
        return e.status, str(e)
    return None


async def row_of(username):
    async with db.session() as s:
        return (await s.execute(select(User).where(User.username == username))
                ).scalar_one_or_none()


async def sessions_of(username):
    async with db.session() as s:
        return len((await s.execute(
            select(SessionRow.token_sha256).join(User, User.id == SessionRow.user_id)
            .where(User.username == username))).scalars().all())


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    deputy = await auth.create_user(username="deputy", password=PW, role="admin",
                                    must_change=False)
    friend = await auth.create_user(username="friend", password=PW, role="member",
                                    must_change=False)
    async with db.session() as s:
        row = await auth.add_customer(s, email="ann@example.org", password=PW)
        await s.flush()
        handle = row.username
    ann = await auth.find_user(handle)
    setup = await access.begin_setup("chief", PW)
    secret = setup["secret"]
    await access.enable("chief", access.code_at(secret, time.time()))
    owner = await auth.find_user("chief")

    async def new_code():
        """A code the owner's app would show now, usable: the 'used once'
        memory is cleared, as thirty seconds going by would."""
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
        return access.code_at(secret, time.time())

    # --- 1. the password the program makes up ------------------------------------------
    made = [staff.new_password() for _ in range(200)]
    check("a made-up password is long, passes the password rules, has no look-alike "
          "characters and is not the same twice",
          all(len(p) == 23 and auth.password_problem(p) is None for p in made)
          and not set("".join(made)) & set("01loiIO")
          and len(set(made)) == 200 and all(p.count("-") == 3 for p in made), made[0])

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def call(method, path, door, cookie=None, body=None):
            heads = {"host": HOSTS[door]}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads, json=body)
            http.cookies.clear()
            try:
                data = r.json()
            except ValueError:
                data = {}
            return r.status_code, data, r.headers

        def cookie_from(headers):
            raw = headers.get("set-cookie") or ""
            return raw.split(";", 1)[0] if "=" in raw else None

        async def start(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{surfaces.cookie_name(door, False)}={token}"

        async def sign_in(username, password, door, secret_=None):
            """A real sign-in at that address. (status, cookie or None, body)."""
            status, body, heads = await call("POST", "/api/auth/login", door, None,
                                             {"username": username, "password": password})
            if status == 200 and body.get("two_factor") and secret_:
                status, body, heads = await call(
                    "POST", "/api/auth/login/2fa", door, None,
                    {"challenge": body["challenge"],
                     "code": access.code_at(secret_, time.time())})
            return status, cookie_from(heads) if status == 200 else None, body

        main._open_state.update(open=True, at=time.monotonic())
        me = await start(owner, "config")

        # --- 2. the owner makes a member of staff --------------------------------------
        status, body, _ = await call("GET", "/api/config/staff", "config", me)
        check("to begin with, the owner is the only one who can open a business address",
              status == 200 and [(m["username"], m["owner"], m["managed"])
                                 for m in body["staff"]] == [("chief", True, False)]
              and body["staff"][0]["opens"] == ["panel", "config", "dash", "support"]
              and set(body["roles"]) == {"billing", "support"}
              and body["addresses"] == {"dash": "https://dash.bf.test",
                                        "support": "https://support.bf.test"}, body)
        new = {"username": "Bea", "role": "support", "display": "Bea B."}
        status, body, _ = await call("POST", "/api/config/staff", "config", me, new)
        status2, body2, _ = await call("POST", "/api/config/staff", "config", me,
                                       {**new, "code": "000000"})
        await call("POST", "/api/config/unlock", "config", me, {"code": await new_code()})
        status3, body3, _ = await call("POST", "/api/config/staff", "config", me, new)
        check("without a code nobody is added: not with none, not with a wrong one, and "
              "not because the session is unlocked",
              (status, status2, status3) == (403, 403, 403) and await row_of("bea") is None
              and await unlock.until(me.split("=", 1)[1]) is not None, (body, body2, body3))
        bad = [(await call("POST", "/api/config/staff", "config", me,
                           {**b, "code": await new_code()}))[0] for b in (
            {"username": "x", "role": "support"}, {"username": "two words", "role": "support"},
            {"username": "carl", "role": "admin"}, {"username": "carl", "role": "customer"},
            {"username": "carl", "role": "owner"}, {"username": "carl"},
            {"username": "carl", "role": ["support"]})]
        check("a name that is not one, and any role but billing or support, are refused: "
              "this page makes no admins and no owners",
              bad == [400] * 7 and await row_of("carl") is None, bad)
        code = await new_code()
        status, body, heads = await call("POST", "/api/config/staff", "config", me,
                                         {**new, "code": code})
        first = body.get("password", "")
        bea = body.get("member", {})
        check("with a fresh code the owner adds a member of staff, and is shown their "
              "first password",
              status == 200 and bea.get("username") == "bea" and bea.get("role") == "support"
              and bea.get("display") == "Bea B." and auth.password_problem(first) is None
              and len(first) == 23 and body["password_hours"] == staff.PASSWORD_HOURS
              and heads.get("cache-control") == "no-store", body)
        check("...who is waiting to sign in, has no two-factor yet, and can open the "
              "dashboard and the support desk and nothing else",
              bea.get("waiting") is True and bea.get("two_factor") is False
              and bea.get("opens") == ["dash", "support"] and bea.get("managed") is True
              and abs(bea.get("password_until", 0) - time.time()
                      - staff.PASSWORD_HOURS * 3600) < 60, bea)
        status, again, _ = await call("POST", "/api/config/staff", "config", me,
                                      {**new, "code": code})
        status2, taken, _ = await call("POST", "/api/config/staff", "config", me,
                                       {**new, "code": await new_code()})
        status3, taken2, _ = await call("POST", "/api/config/staff", "config", me,
                                        {"username": "deputy", "role": "billing",
                                         "code": await new_code()})
        check("that code is spent; and a name somebody already has is not given twice",
              (status, status2, status3) == (403, 409, 409)
              and (await row_of("deputy")).role == "admin", (again, taken, taken2))
        status, body, _ = await call("GET", "/api/config/staff", "config", me)
        async with db.session() as s:
            logged = (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "config.staff").order_by(AuditEntry.id))).scalars().all()
        everything = json.dumps([body, [(e.detail, e.before, e.after) for e in logged]])
        row = await row_of("bea")
        check("the password is shown that once: it is not in the list, not in the log, and "
              "kept only as a hash",
              first not in everything and row.password_hash != first
              and first not in (row.password_hash or "")
              and any(e.ok and e.detail == "added bea to the staff as support"
                      and e.door == "config" for e in logged), everything[:300])

        # --- 3. their first sign-in: own password, then two-factor, then work ----------
        wrong_door = [(await sign_in("bea", first, door))[0] for door in ("panel", "config")]
        at_console = await call("POST", "/api/auth/login", "console", None,
                                {"email": "bea", "password": first})
        check("the password opens no door but the staff's own: not the panel, not config, "
              "not the console",
              wrong_door == [401, 401] and at_console[0] in (400, 401)
              and await sessions_of("bea") == 0, (wrong_door, at_console[:2]))
        status, bea_s, body = await sign_in("bea", first, "support")
        check("the member of staff signs in at the support address with it",
              status == 200 and bea_s and body.get("door") == "support"
              and body["user"]["must_change_password"] is True, body)
        seen = {p: (await call(m, p, "support", bea_s, b))[:2] for m, p, b in (
            ("GET", "/api/auth/devices", None), ("GET", "/api/auth/2fa", None),
            ("POST", "/api/auth/2fa/setup", {"password": first}))}
        check("...and can do nothing with it but replace it",
              all(s == 403 and b.get("error") == "password_change_required"
                  for s, b in seen.values()), seen)
        status, body, heads = await call("POST", "/api/auth/password", "support", bea_s,
                                         {"current": first, "password": OWN})
        bea_s2 = cookie_from(heads)
        row = await row_of("bea")
        check("they choose their own; the made-up one is gone, and a password of their "
              "own has no end date",
              status == 200 and bea_s2 and row.must_change is False
              and row.password_expires_at is None
              and (await sign_in("bea", first, "support"))[0] == 401, body)
        status, body, _ = await call("GET", "/api/auth/session", "support", bea_s2)
        seen = {p: (await call(m, p, "support", bea_s2))[:2] for m, p in (
            ("GET", "/api/auth/devices"), ("POST", "/api/auth/devices/end-others"),
            ("POST", "/api/auth/2fa/recovery"), ("POST", "/api/auth/2fa/disable"))}
        check("signed in with their own password, the support address still does nothing "
              "for them until two-factor is on, and says so",
              status == 200 and body["authenticated"] is True
              and body["two_factor_required"] is True
              and all(s == 403 and b.get("error") == "two_factor_required"
                      for s, b in seen.values()), (body, seen))
        dash_s = (await sign_in("bea", OWN, "dash"))[1]
        check("...nor does the dashboard",
              dash_s and (await call("GET", "/api/auth/devices", "dash", dash_s))[1].get("error")
              == "two_factor_required")
        status, setup_b, _ = await call("POST", "/api/auth/2fa/setup", "support", bea_s2,
                                        {"password": OWN})
        bea_secret = setup_b.get("secret", "")
        status2, enabled, _ = await call("POST", "/api/auth/2fa/enable", "support", bea_s2,
                                         {"code": access.code_at(bea_secret, time.time())})
        status3, devices, _ = await call("GET", "/api/auth/devices", "support", bea_s2)
        status4, session, _ = await call("GET", "/api/auth/session", "support", bea_s2)
        check("they set two-factor up right there, and then the address opens",
              (status, status2, status3) == (200, 200, 200) and enabled.get("recovery_codes")
              and session["two_factor_required"] is False
              and (await call("GET", "/api/auth/devices", "dash", dash_s))[0] == 200,
              (setup_b.get("detail"), enabled.get("detail"), devices))
        status, body, _ = await call("GET", "/api/config/staff", "config", me)
        bea = next(m for m in body["staff"] if m["username"] == "bea")
        check("the owner's list says she is set: own password, two-factor on, signed in",
              bea["waiting"] is False and bea["two_factor"] is True and bea["sessions"] >= 2
              and bea["password_until"] is None and bea["last_login"], bea)
        status, cookie, body = await sign_in("bea", OWN, "support")
        check("from now on her sign-in stops for the code",
              status == 200 and cookie is None and body.get("two_factor") is True)

        # --- 4. a made-up password that is never replaced stops working ----------------
        status, body, _ = await call("POST", "/api/config/staff", "config", me,
                                     {"username": "bill", "role": "billing",
                                      "code": await new_code()})
        bill_pw = body["password"]
        status, bill_s, _ = await sign_in("bill", bill_pw, "dash")
        half_open = (await call("GET", "/api/auth/session", "dash", bill_s))[1]
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "bill"))
             ).scalar_one().password_expires_at = db.from_epoch(time.time() - 5)
        late = await call("POST", "/api/auth/login", "dash", None,
                          {"username": "bill", "password": bill_pw})
        wrong = await call("POST", "/api/auth/login", "dash", None,
                           {"username": "bill", "password": "not the password at all"})
        check("past its date, the made-up password is a wrong password: the same answer, "
              "word for word",
              half_open["authenticated"] is True and late[0] == wrong[0] == 401
              and late[1] == wrong[1] and (await row_of("bill")).failures == 2, (late, wrong))
        gone = await call("POST", "/api/auth/password", "dash", bill_s,
                          {"current": bill_pw, "password": OWN})
        after = (await call("GET", "/api/auth/session", "dash", bill_s))[1]
        check("...and the session it opened while it was good ends with it: it cannot be "
              "used to choose a password after all",
              gone[0] == 401 and after["authenticated"] is False
              and (await row_of("bill")).must_change is True
              and not auth.verify_password((await row_of("bill")).password_hash, OWN), gone)
        status, body, _ = await call("GET", "/api/config/staff", "config", me)
        bill = next(m for m in body["staff"] if m["username"] == "bill")
        check("the owner's list says that password has lapsed",
              bill["lapsed"] is True and bill["waiting"] is True and bill["two_factor"] is False,
              bill)

        # --- 5. getting somebody back in -----------------------------------------------
        no_code = []
        for m, p, b in (
                ("PUT", "/api/config/staff/bill", {"role": "support"}),
                ("PUT", "/api/config/staff/bill", {"disabled": True, "code": "123456"}),
                ("POST", "/api/config/staff/bill/password", {}),
                ("DELETE", "/api/config/staff/bill/2fa", {}),
                ("DELETE", "/api/config/staff/bill/sessions", {}),
                ("DELETE", "/api/config/staff/bill", {"code": ""})):
            # (A run of wrong codes costs the session, which is its own
            # check in test_config; here each try starts the count again.)
            main._reauth_misses.clear()
            no_code.append((await call(m, p, "config", me, b))[0])
        main._reauth_misses.clear()
        row = await row_of("bill")
        check("every change to a member of staff needs a code of its own, though the "
              "session is unlocked",
              no_code == [403] * 6 and row is not None and row.role == "billing"
              and not row.disabled and await unlock.until(me.split("=", 1)[1]) is not None,
              no_code)
        status, body, heads = await call("POST", "/api/config/staff/bill/password", "config",
                                         me, {"code": await new_code()})
        bill_pw2 = body.get("password", "")
        check("the owner replaces a lost password with a new made-up one, shown once, good "
              "for three days again",
              status == 200 and bill_pw2 and bill_pw2 != bill_pw
              and heads.get("cache-control") == "no-store"
              and body["member"]["lapsed"] is False and body["member"]["waiting"] is True
              and (await sign_in("bill", bill_pw, "dash"))[0] == 401, body)
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "bill"))
             ).scalar_one().failures = 0
        status, bill_s, _ = await sign_in("bill", bill_pw2, "dash")
        await call("POST", "/api/auth/password", "dash", bill_s,
                   {"current": bill_pw2, "password": OWN})
        status, bill_s, _ = await sign_in("bill", OWN, "dash")
        setup_b = (await call("POST", "/api/auth/2fa/setup", "dash", bill_s,
                              {"password": OWN}))[1]
        bill_secret = setup_b["secret"]
        await call("POST", "/api/auth/2fa/enable", "dash", bill_s,
                   {"code": access.code_at(bill_secret, time.time())})
        check("...and he is in, with two-factor on",
              (await call("GET", "/api/auth/devices", "dash", bill_s))[0] == 200
              and (await row_of("bill")).totp_enabled_at is not None)
        status, body, _ = await call("DELETE", "/api/config/staff/bill/2fa", "config", me,
                                     {"code": await new_code()})
        check("a lost phone: the owner turns his two-factor off, and every session he had "
              "ends",
              status == 200 and body["was_enabled"] is True and body["sessions_ended"] >= 1
              and body["member"]["two_factor"] is False
              and (await call("GET", "/api/auth/devices", "dash", bill_s))[0] == 401, body)
        status, bill_s, body = await sign_in("bill", OWN, "dash")
        check("...his next sign-in is by password alone, and the address shows him the "
              "setup before anything else",
              status == 200 and bill_s
              and (await call("GET", "/api/auth/devices", "dash", bill_s))[1].get("error")
              == "two_factor_required"
              and (await call("GET", "/api/auth/2fa", "dash", bill_s))[0] == 200)

        # --- 6. changing and removing --------------------------------------------------
        status, body, _ = await call("PUT", "/api/config/staff/bill", "config", me,
                                     {"role": "support", "display": "Bill, support",
                                      "code": await new_code()})
        check("a change of role is made with a code, says what changed, and ends the "
              "sessions opened under the old role",
              status == 200 and body["changed"] == ["display", "role"]
              and body["member"]["role"] == "support"
              and body["member"]["display"] == "Bill, support"
              and (await call("GET", "/api/auth/2fa", "dash", bill_s))[0] == 401, body)
        bad = [(await call("PUT", "/api/config/staff/bill", "config", me,
                           {**b, "code": await new_code()}))[0] for b in (
            {"role": "admin"}, {"role": "member"}, {"role": "customer"}, {"owner": True},
            {"display": ""}, {"display": "x" * 61}, {"disabled": "yes"}, {"unlock": False},
            {"role": "support"}, {})]
        row = await row_of("bill")
        check("no change makes a member of staff an admin, an owner or anything else; and "
              "a change that changes nothing is refused",
              bad == [400] * 10 and row.role == "support" and not row.owner, bad)
        for _ in range(auth.MAX_FAILURES):
            await sign_in("bill", "wrong wrong wrong", "support")
        locked = (await sign_in("bill", OWN, "support"))[0]
        status, body, _ = await call("PUT", "/api/config/staff/bill", "config", me,
                                     {"unlock": True, "code": await new_code()})
        check("a lock from wrong passwords is cleared by the owner",
              locked == 429 and status == 200 and body["member"]["locked"] is False
              and (await sign_in("bill", OWN, "support"))[0] == 200, (locked, body))
        bill_s = (await sign_in("bill", OWN, "support"))[1]
        status, body, _ = await call("PUT", "/api/config/staff/bill", "config", me,
                                     {"disabled": True, "code": await new_code()})
        check("switched off, the account's sessions end and its password opens nothing",
              status == 200 and body["member"]["disabled"] is True
              and body["member"]["opens"] == []
              and (await call("GET", "/api/auth/2fa", "support", bill_s))[0] == 401
              and (await sign_in("bill", OWN, "support"))[0] == 401, body)
        status, body, _ = await call("PUT", "/api/config/staff/bill", "config", me,
                                     {"disabled": False, "code": await new_code()})
        bill_s = (await sign_in("bill", OWN, "support"))[1]
        status2, body2, _ = await call("DELETE", "/api/config/staff/bill/sessions", "config",
                                       me, {"code": await new_code()})
        check("switched on again he can sign in; and the owner can sign him out everywhere",
              status == 200 and bill_s and status2 == 200 and body2["sessions_ended"] >= 1
              and (await call("GET", "/api/auth/2fa", "support", bill_s))[0] == 401,
              (body, body2))
        bill_s = (await sign_in("bill", OWN, "support"))[1]
        status, body, _ = await call("DELETE", "/api/config/staff/bill", "config", me,
                                     {"code": await new_code()})
        check("removed, the account is gone, sessions and all",
              status == 200 and body == {"removed": "bill"} and await row_of("bill") is None
              and (await call("GET", "/api/auth/2fa", "support", bill_s))[0] == 401
              and (await sign_in("bill", OWN, "support"))[0] == 401, body)

        # --- 7. only staff are staff ---------------------------------------------------
        not_staff = ("chief", "deputy", "friend", handle, "nobody-at-all", "two words", "x")
        seen = {}
        for name in not_staff:
            for m, p in (("PUT", ""), ("DELETE", ""), ("POST", "/password"),
                         ("DELETE", "/2fa"), ("DELETE", "/sessions")):
                seen[name, m, p] = (await call(
                    m, f"/api/config/staff/{name}{p}", "config", me,
                    {"role": "billing", "disabled": True, "code": await new_code()}))[0]
        async with db.session() as s:
            intact = [(r.username, r.role, bool(r.owner), bool(r.disabled),
                       r.totp_enabled_at is not None)
                      for r in (await s.execute(select(User).where(User.username.in_(
                          ("chief", "deputy", "friend", handle))).order_by(User.username))
                      ).scalars().all()]
        check("the owner, an admin, a friend's account and a customer are not staff: every "
              "staff route says 'no such member of staff' and leaves them alone",
              set(seen.values()) == {404} and len(seen) == 35
              and sorted(intact) == sorted([("chief", "admin", True, False, True),
                                            ("deputy", "admin", False, False, False),
                                            ("friend", "member", False, False, False),
                                            (handle, "customer", False, False, False)])
              and await sessions_of("chief") >= 1, (seen, intact))
        keep = staff.MAX_STAFF
        staff.MAX_STAFF = 1
        status, body, _ = await call("POST", "/api/config/staff", "config", me,
                                     {"username": "dora", "role": "billing",
                                      "code": await new_code()})
        staff.MAX_STAFF = keep
        check("there is an end to how many staff accounts there can be",
              status == 409 and await row_of("dora") is None, body)

        # --- 8. the panel neither lists staff nor touches them ---------------------------
        bea_row = await row_of("bea")
        was = (bea_row.password_hash, bea_row.totp_secret, bea_row.role, bea_row.disabled)
        for who, user in (("an admin", deputy), ("the owner", owner)):
            panel = await start(user, "panel")
            status, body, _ = await call("GET", "/api/admin/users", "panel", panel)
            status2, body2, _ = await call("GET", "/api/admin/audit/actions", "panel", panel)
            names = [u["username"] for u in body.get("items", [])]
            touched = {(m, p): (await call(m, f"/api/admin/users/bea{p}", "panel", panel, b))[0]
                       for m, p, b in (
                ("POST", "", {"role": "guest"}), ("POST", "", {"disabled": True}),
                ("POST", "/password", {"password": "taken over, thank you"}),
                ("DELETE", "/2fa", None), ("DELETE", "/sessions", None),
                ("GET", "/sessions", None), ("GET", "/servers", None),
                ("POST", "/owner", {"password": PW, "owner": True}), ("DELETE", "", None))}
            now = await row_of("bea")
            check(f"at the panel, {who} does not see the staff in the list of accounts and "
                  "finds 'no such user' behind every way of changing one",
                  status == 200 and "bea" not in names and "deputy" in names
                  and "bea" not in body2.get("actors", [])
                  # (Who owns the install is an owner's question: an admin is
                  # told so whatever name they ask about, a real one or not.)
                  and touched.pop(("POST", "/owner")) == (404 if user["owner"] else 403)
                  and set(touched.values()) == {404}
                  and (now.password_hash, now.totp_secret, now.role, now.disabled) == was
                  and await sessions_of("bea") >= 1, (names, touched))
            made = [(await call("POST", "/api/admin/users", "panel", panel,
                                {"username": f"sneak{n}", "password": PW, "role": role}))[0]
                    for n, role in enumerate(("billing", "support"))]
            turned = [(await call("POST", "/api/admin/users/friend", "panel", panel,
                                  {"role": role}))[0] for role in ("billing", "support")]
            check(f"...and {who} cannot make a staff account there, nor turn a friend's "
                  "account into one",
                  made == [400, 400] and turned == [400, 400]
                  and await row_of("sneak0") is None
                  and (await row_of("friend")).role == "member", (made, turned))

        # --- 9. nobody else, from anywhere ---------------------------------------------
        writes = (("POST", "/api/config/staff", {"username": "mole", "role": "billing"}),
                  ("PUT", "/api/config/staff/bea", {"disabled": True}),
                  ("POST", "/api/config/staff/bea/password", {}),
                  ("DELETE", "/api/config/staff/bea/2fa", {}),
                  ("DELETE", "/api/config/staff/bea/sessions", {}),
                  ("DELETE", "/api/config/staff/bea", {}),
                  ("GET", "/api/config/staff", None), ("GET", "/api/config/log", None))
        bea_user = await auth.find_user("bea")
        people = {"an admin who is not the owner": deputy, "a friend": friend,
                  "a customer": ann, "a member of staff": bea_user}
        for who, user in people.items():
            seen = {}
            for door in HOSTS:
                cookie = (await start(user, door)) if door != "home" else None
                for m, p, b in writes:
                    seen[door, m, p] = (await call(m, p, door, cookie, b))[0]
            wrong_ = {k: v for k, v in seen.items()
                      if v != (401 if k[0] == "config" else 404)}
            now = await row_of("bea")
            check(f"{who} reaches no staff route and no log, from any address",
                  not wrong_ and await row_of("mole") is None
                  and (now.password_hash, now.totp_secret, now.role, now.disabled) == was,
                  wrong_)
        async with db.session() as s:
            for name in ("chief",):
                r = (await s.execute(select(User).where(User.username == name))).scalar_one()
                kept = (r.totp_secret, r.totp_enabled_at)
                r.totp_secret, r.totp_enabled_at = None, None
        cold = [(await call(m, p, "config", me, {**(b or {}), "code": "123456"}))[:2]
                for m, p, b in writes]
        at_desks = [(await call("GET", "/api/auth/devices", door,
                                await start(owner, door)))[1].get("error")
                    for door in ("dash", "support")]
        async with db.session() as s:
            r = (await s.execute(select(User).where(User.username == "chief"))).scalar_one()
            r.totp_secret, r.totp_enabled_at = kept
        check("an owner whose own two-factor is off reaches none of it either, at config, "
              "the dashboard or the support desk, until it is on again",
              all(s == 403 and b.get("error") == "two_factor_required" for s, b in cold)
              and at_desks == ["two_factor_required"] * 2, (cold, at_desks))

        # --- 10. the log ---------------------------------------------------------------
        await auth.audit(actor="deputy", action="server.start", detail="a house server",
                         door="panel")
        await auth.audit(actor="deputy", action="admin.users.update", detail="old style",
                         door="")
        status, body, _ = await call("GET", "/api/config/log?limit=500", "config", me)
        items = body.get("items", [])
        check("the owner reads what was done at the business addresses, each with its "
              "address, newest first",
              status == 200 and items and all(i["door"] in auth.BUSINESS_LOG for i in items)
              and any(i["action"] == "config.staff" and i["door"] == "config"
                      and i["detail"] == "removed bill (support) from the staff"
                      for i in items)
              and any(i["door"] in ("dash", "support") and i["action"] == "auth.login"
                      for i in items)
              and items == sorted(items, key=lambda i: -i["at"])
              and "config.staff" in body["actions"], body.get("actions"))
        check("...and the panel's own log is not mixed into it",
              not any(i["action"] in ("server.start", "admin.users.update") for i in items)
              and "server.start" not in body["actions"]
              and set(body["doors"]) == set(auth.BUSINESS_LOG)
              and "panel" not in auth.BUSINESS_LOG and "" not in auth.BUSINESS_LOG)
        status, body, _ = await call("GET", "/api/config/log?door=support&action=auth.login",
                                     "config", me)
        status2, body2, _ = await call("GET", "/api/config/log?door=panel", "config", me)
        check("it can be narrowed to one address and one kind of thing; asking for the "
              "panel's narrows nothing and shows none of the panel's",
              status == 200 and body["items"]
              and all(i["door"] == "support" and i["action"].startswith("auth.login")
                      for i in body["items"])
              and status2 == 200 and all(i["door"] != "panel" for i in body2["items"]),
              body["items"][:2])
        status, body, _ = await call("GET", "/api/config/log?limit=500", "config", me)
        status2, body2, _ = await call("GET", "/api/config/log?limit=500&bare=1", "config", me)
        plain = [i for i in body["items"] if i["action"].startswith(auth.BARE_CONFIG_REQUESTS)]
        bare = [i for i in body2["items"] if i["action"].startswith(auth.BARE_CONFIG_REQUESTS)]
        check("one change reads as one line: the bare note of each request is kept, and "
              "shown only when asked for",
              status == 200 and not plain and bare
              and not any(a.startswith(auth.BARE_CONFIG_REQUESTS) for a in body["actions"])
              and any(i["detail"] == "DELETE /api/config/staff/bill" for i in bare)
              and len(body2["items"]) > len(body["items"]), (len(plain), len(bare)))
        panel = await start(owner, "panel")
        status, body, _ = await call("GET", "/api/admin/audit?limit=2000", "panel", panel)
        check("the panel's log, for its part, holds nothing the owner did at config and "
              "nothing the staff did at their own addresses: only that one of them was "
              "turned away at the panel's door",
              status == 200 and body["items"]
              and not any(i["action"].startswith("config.") for i in body["items"])
              and [(i["action"], i["ok"]) for i in body["items"]
                   if i["actor"] in ("bea", "bill")] == [("auth.login", False)],
              [i for i in body["items"] if i["actor"] in ("bea", "bill")][:3])
        refused_log = [e for e in logged if not e.ok]
        check("a refused change to the staff is on the record too",
              any("add bea" in e.detail for e in refused_log), [e.detail for e in refused_log])

    # --- 11. the module's own rules ----------------------------------------------------
    r = [await refused(staff.create(username="eve", role="admin")),
         await refused(staff.create(username="eve", role="support", display=5)),
         await refused(staff.change("chief", disabled=True)),
         await refused(staff.replace_password("deputy")),
         await refused(staff.reset_two_factor(handle)),
         await refused(staff.remove("chief"))]
    check("called directly, the staff module makes no admins and finds no owner, admin or "
          "customer to change",
          [x and x[0] for x in r] == [400, 400, 404, 404, 404, 404]
          and await row_of("eve") is None and await row_of("chief") is not None, r)

    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed ({_dbtest.label()})")
    return passed == len(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
