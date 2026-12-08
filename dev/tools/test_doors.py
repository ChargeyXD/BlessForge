#!/usr/bin/env python3
"""Every route, at every address, as every kind of account.

`test_policy.py` proves each route has a rule. This proves the guard in
`app/main.py` applies it at each front door: the real middleware runs in
front of a stub that only says "reached", and every route the app serves is
asked for at all six addresses by nine kinds of caller -- nobody, the four
house roles, the owner, the two staff roles and a customer.

Each answer is compared with what the policy table says it should be, and
then the walls are stated outright: a customer reaches nothing that is not
the console's, staff reach nothing at the panel, nobody reaches anything at
an address a route does not belong to, and a session opened at one address
is not a session at another.

Offline. No network, no Docker. About thirteen thousand requests.

    python3 dev/tools/test_doors.py
"""
import asyncio
import os
import sys

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from sqlalchemy import select  # noqa: E402
from starlette.routing import Route  # noqa: E402

from app import auth, db, policy, surfaces  # noqa: E402
from app import main  # noqa: E402
from app.db.models import User  # noqa: E402

out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""))


async def _reached(request):
    return JSONResponse({"reached": True})


METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
probe = Starlette(routes=[Route("/{rest:path}", _reached, methods=METHODS)],
                  middleware=[Middleware(BaseHTTPMiddleware, dispatch=main.guard)])

SERVER = "aaaa1111"


def concrete(path: str) -> str:
    path = path.replace("{server_id}", SERVER)
    while "{" in path:
        a = path.index("{")
        path = path[:a] + "x" + path[path.index("}", a) + 1:]
    return path


ROUTES = sorted({(m, concrete(r.path))
                 for r in main.app.routes if getattr(r, "path", "").startswith("/api")
                 for m in (getattr(r, "methods", None) or {"GET"}) - {"HEAD", "OPTIONS"}})

PW = "a-long-enough-password"
ACCOUNTS = {
    # name:      (create_user arguments)
    "guest":    dict(role="guest"),
    "member":   dict(role="member", scope={"all": True}),
    "operator": dict(role="operator", scope={"all": True}),
    "admin":    dict(role="admin"),
    "owner":    dict(role="admin", owner=True),
    "billing":  dict(role="billing", staff=True),
    "support":  dict(role="support", staff=True),
    "customer": dict(realm="customer"),
}


def expected(method, path, door, user):
    """What the policy table says should happen: "reached" or a status."""
    rule = policy.rule_for(method, path)
    if path == "/api/healthz":
        return "reached"
    if rule.permission == policy.NODE:
        return "reached" if door == "panel" else 404
    if door not in rule.doors:
        return 404
    if rule.permission == policy.PUBLIC:
        return "reached"
    if not user or not surfaces.account_allowed(user, door):
        return 401
    if door in surfaces.TWO_FACTOR_DOORS and not user.get("two_factor") \
            and path not in main._ENROLLING:
        # The business addresses do nothing for an account without
        # two-factor sign-in except let it be set up.
        return 403
    if door in ("console", "support") and policy.server_id_of(path):
        # The wall (app/wall.py), before any permission: at the console a
        # server is there only if it is sold and the caller's own, and at
        # support only under its customer's grant; the one these requests
        # name is nobody's.
        return 404
    if rule.permission == policy.ADMIN:
        return "reached" if user["role"] == "admin" else 403
    if rule.permission == policy.ANY:
        return "reached"
    sid = policy.server_id_of(path) if rule.scoped else None
    if not auth.may(user, rule.permission, sid):
        return 403
    if rule.scoped and sid and not auth.in_scope(user, sid, main._rack_of):
        return 404
    return "reached"


async def run():
    await _dbtest.fresh()
    users = {}
    for name, args in ACCOUNTS.items():
        users[name] = await auth.create_user(username=name, password=PW,
                                             must_change=False, **args)
    check("the eight kinds of account exist", len(users) == 8)
    check("a customer's role is `customer` whatever was asked",
          users["customer"]["role"] == "customer" and users["customer"]["realm"] == "customer")

    transport = httpx.ASGITransport(app=probe)
    async with httpx.AsyncClient(transport=transport, base_url="http://probe") as http:

        async def ask(method, path, door, cookie=None, host=None, **headers):
            heads = {"host": host or HOSTS[door], **headers}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads)
            if r.status_code == 200 and r.json().get("reached"):
                return "reached"
            return r.status_code

        # --- 1. the public addresses are shut until an owner is ready ----------
        main._open_state.update(open=False, at=0.0)
        shut = [await ask("GET", p, d) for d in ("home", "console")
                for p in ("/api/auth/session", "/api/status", "/", "/static/js/core.js")]
        check("home and the console answer 503 until an owner has two-factor on",
              set(shut) == {503}, str(shut))
        check("the private addresses do not wait for that",
              await ask("GET", "/api/auth/session", "panel") == "reached"
              and await ask("GET", "/api/auth/session", "config") == "reached")
        check("liveness answers even while shut",
              await ask("GET", "/api/healthz", "console") == "reached")
        check("an owner without two-factor is not ready", not await auth.owner_ready())
        async with db.session() as s:
            row = (await s.execute(select(User).where(User.username == "owner"))).scalar_one()
            row.totp_secret = "sealed-secret-for-the-test"
            row.totp_enabled_at = db.from_epoch(1_700_000_000)
        check("an owner with two-factor on is", await auth.owner_ready())
        main._open_state.update(open=False, at=0.0)
        check("and then the console opens",
              await ask("GET", "/api/auth/session", "console") == "reached")
        # Open is recorded, not recomputed: the owner moving two-factor to a
        # new phone must not shut the shop on every customer.
        async with db.session() as s:
            row = (await s.execute(select(User).where(User.username == "owner"))).scalar_one()
            row.totp_secret, row.totp_enabled_at = None, None
        main._open_state.update(open=False, at=0.0)
        check("once open it stays open, even while the owner's two-factor is off",
              not await auth.owner_ready() and await auth.public_open()
              and await ask("GET", "/api/auth/session", "console") == "reached")

        async def two_factor(name, on):
            async with db.session() as s:
                row = (await s.execute(select(User).where(User.username == name))).scalar_one()
                row.totp_secret = "sealed-secret-for-the-test" if on else None
                row.totp_enabled_at = db.from_epoch(1_700_000_000) if on else None
            users[name] = await auth.find_user(name)

        # Whoever works at the business addresses has two-factor on: the
        # matrix is about the policy. What those addresses do for an account
        # without it has its own section below.
        for name in ("owner", "billing", "support"):
            await two_factor(name, True)

        # --- 2. sessions: one per account per door it is allowed at -------------
        sessions = {}       # (name, door) -> cookie header
        for name, user in users.items():
            for door in surfaces.SIGN_IN:
                if surfaces.account_allowed(user, door):
                    token, _ = await auth.start_session(user, door=door)
                    sessions[name, door] = f"{surfaces.cookie_name(door, False)}={token}"

        # --- 3. the whole matrix -----------------------------------------------
        wrong, asked = [], 0
        reach = {}          # (name, door) -> set of (method, path) reached
        for door in surfaces.ALL:
            for name in [None, *users]:
                user = users.get(name)
                cookie = sessions.get((name, door))
                for method, path in ROUTES:
                    got = await ask(method, path, door, cookie)
                    asked += 1
                    want = expected(method, path, door, user if cookie else None)
                    if got != want:
                        wrong.append(f"{name or 'nobody'}@{door} {method} {path}: "
                                     f"{got}, expected {want}")
                    if got == "reached":
                        reach.setdefault((name, door), set()).add((method, path))
        check(f"every route at every address as every account answers as the "
              f"policy says ({asked} requests, {len(ROUTES)} routes)",
              not wrong, f"{len(wrong)} wrong: " + "; ".join(wrong[:5]))

        # --- 4. the walls, said outright --------------------------------------
        def reached_by(name, door):
            return reach.get((name, door), set())

        # The address Stripe's notices come to is open to any caller and
        # believes none of them: what it takes is decided by a signature.
        auth_only = lambda hits: all(p.startswith(("/api/auth/", "/api/account/",  # noqa: E731
                                                   "/api/console/", "/api/hooks/stripe/"))
                                     or p == "/api/healthz" for _, p in hits)
        # The catalogue (mods and plugins to add, a player's name, when a cron
        # line runs next) is about no server, so a customer reaches it too.
        catalogue = ("/api/browse/mods", "/api/browse/plugins", "/api/plugins/meta",
                     "/api/plugins/starter", "/api/players/lookup", "/api/schedules/preview",
                     "/api/mods/", "/api/plugins/")
        own = {(m, p) for m, p in reached_by("customer", "console")
               if not p.startswith(catalogue)}
        check("a customer reaches only signing in, their own account and their own "
              "things, at the console, and the catalogue -- and no server that is not theirs",
              auth_only(own) and own
              and not [p for _, p in reached_by("customer", "console")
                       if p.startswith("/api/instances/")])
        for door in ("home", "panel", "config", "dash", "support"):
            hits = reached_by("customer", door) - reached_by(None, door)
            check(f"a customer reaches nothing at {door} that a stranger does not", not hits,
                  str(sorted(hits))[:200])
        for staff in ("billing", "support"):
            hits = reached_by(staff, "panel") - reached_by(None, "panel")
            check(f"{staff} staff reach nothing at the panel", not hits, str(sorted(hits))[:200])
            check(f"{staff} staff are not let into config",
                  not (reached_by(staff, "config") - reached_by(None, "config")))
        for house in ("guest", "member", "operator", "admin", "owner"):
            hits = reached_by(house, "console") - reached_by(None, "console")
            check(f"the house account `{house}` reaches nothing at the console", not hits,
                  str(sorted(hits))[:200])
        check("only the owner gets past the config sign-in",
              all(not (reached_by(n, "config") - reached_by(None, "config"))
                  for n in users if n != "owner")
              and ("POST", "/api/auth/logout") in reached_by("owner", "config"))
        check("nobody reaches anything at home but liveness, the status page and the home "
              "page's own (what is for sale, a legal document, reporting abuse)",
              all(p in ("/api/healthz", "/api/status", "/api/home", "/api/home/report")
                  or p.startswith("/api/home/legal/")
                  for n in [None, *users] for _, p in reached_by(n, "home")))
        check("the admin routes are reached at the panel by admins, and nowhere else by anyone",
              ("GET", "/api/admin/users") in reached_by("admin", "panel")
              and ("GET", "/api/admin/users") in reached_by("owner", "panel")
              and not any(p.startswith("/api/admin") for (n, d), hits in reach.items()
                          if d != "panel" for _, p in hits)
              and not any(p.startswith("/api/admin") for n in ("guest", "member", "operator")
                          for _, p in reached_by(n, "panel")))
        check("a node's agent routes answer at the panel and at no other door",
              ("GET", "/api/agent/servers") in reached_by(None, "panel")
              and not any(p.startswith("/api/agent") for (n, d), hits in reach.items()
                          if d != "panel" for _, p in hits))
        check("a member reaches servers at the panel (the matrix is not all refusals)",
              ("GET", f"/api/instances/{SERVER}") in reached_by("member", "panel"))

        # --- the business addresses do nothing without two-factor ------------------
        gate_wrong, let, asked_gate = [], set(), 0
        for name in ("owner", "billing", "support"):
            await two_factor(name, False)
            for door in sorted(surfaces.TWO_FACTOR_DOORS):
                cookie = sessions.get((name, door))
                if not cookie:
                    continue
                for method, path in ROUTES:
                    got = await ask(method, path, door, cookie)
                    asked_gate += 1
                    want = expected(method, path, door, users[name])
                    if got != want:
                        gate_wrong.append(f"{name}@{door} {method} {path}: {got}, "
                                          f"expected {want}")
                    if got == "reached" \
                            and policy.rule_for(method, path).permission != policy.PUBLIC:
                        let.add(path)
            await two_factor(name, True)
        check("with two-factor off, a session at config, dash or support reaches what "
              f"sets it up, changes the password or signs out, and nothing else "
              f"({asked_gate} requests)",
              not gate_wrong and asked_gate > 1000
              and let == set(main._ENROLLING) - {"/api/auth/session"},
              f"{len(gate_wrong)} wrong: " + "; ".join(gate_wrong[:5]) + f"; let: {sorted(let)}")
        check("...the panel and the console ask no such thing of anybody",
              surfaces.TWO_FACTOR_DOORS == {"config", "dash", "support"}
              and ("GET", f"/api/instances/{SERVER}") in reached_by("member", "panel")
              and not users["member"]["two_factor"] and not users["customer"]["two_factor"]
              and ("GET", "/api/auth/devices") in reached_by("customer", "console"))

        # --- 5. a session is the door's, not the account's ------------------------
        owner_panel = sessions["owner", "panel"].split("=", 1)[1]
        stray = []
        for door in ("config", "dash", "support", "console"):
            # the panel session's token, offered under the other door's cookie name
            stray.append(await ask("POST", "/api/auth/logout", door,
                                   f"{surfaces.cookie_name(door, False)}={owner_panel}"))
            # and under its own name, as a browser never would
            stray.append(await ask("POST", "/api/auth/logout", door,
                                   f"bf_panel={owner_panel}"))
        check("the owner's panel session is not a session at any other address",
              set(stray) == {401}, str(stray))
        check("...and still is one at the panel",
              await ask("POST", "/api/auth/logout", "panel", sessions["owner", "panel"]) == "reached")

        forged = []
        for name, user in users.items():
            for door in surfaces.SIGN_IN:
                if surfaces.account_allowed(user, door):
                    continue
                # A session row at a door the account may not use: what a
                # bug in a sign-in route would leave behind.
                token, _ = await auth.start_session(user, door=door)
                got = await ask("POST", "/api/auth/logout", door,
                                f"{surfaces.cookie_name(door, False)}={token}")
                if got != 401:
                    forged.append(f"{name}@{door}: {got}")
        check("a session at a door the account may not use is refused on every request",
              not forged, "; ".join(forged))

        # Taking the owner flag away ends what it opened.
        cfg = sessions["owner", "config"]
        check("the owner's config session works",
              await ask("POST", "/api/auth/logout", "config", cfg) == "reached")
        await auth.set_owner("admin", True)
        await auth.set_owner("owner", False)
        check("...and stops the moment they are not the owner",
              await ask("POST", "/api/auth/logout", "config", cfg) == 401)
        await auth.set_owner("owner", True)
        await auth.set_owner("admin", False)

        # --- 6. an address that is not ours ----------------------------------------
        check("an unlisted host gets 404 for the shell and the API alike",
              await ask("GET", "/", "panel", host="203.0.113.5") == 404
              and await ask("GET", "/api/auth/session", "panel", host="evil.example.net") == 404
              and await ask("POST", "/api/auth/login", "panel", host="evil.example.net") == 404)
        check("...but liveness answers there (Docker asks on the container's own address)",
              await ask("GET", "/api/healthz", "panel", host="127.0.0.1:8710") == "reached"
              and await ask("GET", "/healthz", "panel", host="127.0.0.1:8710") == "reached")
        check("a node's agent may call on the internal address",
              await ask("GET", "/api/agent/servers", "panel", host="panel:8710") == "reached")
        check("...and not through the console's",
              await ask("GET", "/api/agent/servers", "console") == 404)

        # A path that is no route anywhere must answer exactly as a route that
        # lives at another door does, or the difference between the two reads
        # the panel's route list out at the console.
        owner_at = {d: sessions.get(("owner", d)) for d in ("config", "dash", "support")}
        same = []
        for door in ("home", "console", "config", "dash", "support"):
            for cookie in (None, owner_at.get(door)):
                same.append((door, bool(cookie),
                             await ask("GET", "/api/no-such-thing", door, cookie),
                             await ask("POST", "/api/no/such/thing", door, cookie),
                             await ask("GET", "/api/admin/users", door, cookie)))
        check("away from the panel, a path that exists nowhere and one that exists at "
              "the panel get the same 404, signed in or not",
              all(row[2:] == (404, 404, 404) for row in same),
              str([row for row in same if row[2:] != (404, 404, 404)]))
        check("the panel still says `sign in first` to a stranger asking for a path it has "
              "no rule for, and `not found` once they have",
              await ask("GET", "/api/no-such-thing", "panel") == 401
              and await ask("GET", "/api/no-such-thing", "panel", sessions["member", "panel"]) == 404)

        # --- 7. requests a page of ours did not start --------------------------------
        cookie = sessions["member", "panel"]
        token = cookie.split("=", 1)[1]
        from app import access
        good = access.csrf_token(token)
        P = HOSTS["panel"]
        change = ("POST", "/api/auth/logout", "panel", cookie)
        check("a script with the cookie and no browser headers is not asked for a token",
              await ask(*change) == "reached")
        check("a browser without the token is refused",
              await ask(*change, origin=f"http://{P}") == 403)
        check("a browser with the token passes",
              await ask(*change, origin=f"http://{P}", **{"x-bf-csrf": good}) == "reached")
        check("the wrong token is refused",
              await ask(*change, origin=f"http://{P}", **{"x-bf-csrf": "0" * 40}) == 403)
        other = access.csrf_token(sessions["operator", "panel"].split("=", 1)[1])
        check("another session's token is refused",
              await ask(*change, origin=f"http://{P}", **{"x-bf-csrf": other}) == 403)
        check("the console's page cannot change anything at the panel, token or not",
              await ask(*change, origin=f"http://{HOSTS['console']}",
                        **{"x-bf-csrf": good}) == 403
              and await ask(*change, **{"sec-fetch-site": "same-site", "x-bf-csrf": good}) == 403)
        check("another site cannot either",
              await ask(*change, **{"sec-fetch-site": "cross-site", "x-bf-csrf": good}) == 403)
        check("a sign-in posted from another address is refused (login CSRF)",
              await ask("POST", "/api/auth/login", "panel",
                        origin=f"http://{HOSTS['console']}") == 403
              and await ask("POST", "/api/auth/login", "panel",
                            **{"sec-fetch-site": "cross-site"}) == 403)
        check("a sign-in from our own page is not",
              await ask("POST", "/api/auth/login", "panel", origin=f"http://{P}") == "reached")
        check("reading is never blocked by where it came from (the browser keeps the answer)",
              await ask("GET", "/api/auth/2fa", "panel", cookie,
                        **{"sec-fetch-site": "cross-site"}) == "reached")

        # --- 8. API tokens are a panel thing ------------------------------------------
        made = await access.create_token(users["member"], name="bot",
                                         permissions=["server.view"], expires_days=1)
        bearer = {"authorization": f"Bearer {made['token']}"}
        check("an API token works at the panel",
              await ask("GET", f"/api/instances/{SERVER}", "panel", **bearer) == "reached")
        elsewhere = [await ask("GET", "/api/auth/2fa", d, **bearer)
                     for d in ("console", "config", "dash", "support")]
        check("...and at no other address", set(elsewhere) == {401}, str(elsewhere))

        # --- 9. every answer carries the browser's instructions -----------------------
        page = await http.get("/", headers={"host": P})
        r = await http.get("/api/auth/session", headers={"host": P})
        r2 = await http.get("/nothing-here", headers={"host": "evil.example.net"})
        r3 = await http.get("/api/admin/users", headers={"host": HOSTS["console"]})
        r4 = await http.get("/api/admin/users", headers={"host": P})
        check("a page is told: scripts from this address only, no framing, no sniffing",
              "script-src 'self'" in page.headers.get("content-security-policy", "")
              and page.headers.get("x-frame-options") == "DENY"
              and page.headers.get("x-content-type-options") == "nosniff")
        for label, resp in (("an API answer", r), ("a not-found at the wrong door", r3),
                            ("a refusal to sign in", r4)):
            csp = resp.headers.get("content-security-policy", "")
            check(f"{label} is inert if a browser shows it as a page (sandboxed, nothing loads)",
                  "sandbox" in csp and "default-src 'none'" in csp
                  and resp.headers.get("x-frame-options") == "DENY"
                  and resp.headers.get("x-content-type-options") == "nosniff", csp)
        check("a refusal to an unknown host carries the headers too",
              r2.status_code == 404 and "content-security-policy" in r2.headers
              and r2.headers.get("x-frame-options") == "DENY")
        check("HSTS only when the connection really is HTTPS",
              "strict-transport-security" not in r.headers
              and "strict-transport-security" in (await http.get(
                  "/api/auth/session",
                  headers={"host": P, "x-forwarded-proto": "https"})).headers)

    await db.dispose()


asyncio.run(run())
print(f"\n{sum(out)}/{len(out)} checks passed ({_dbtest.label()})")
sys.exit(0 if all(out) else 1)
