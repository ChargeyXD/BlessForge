#!/usr/bin/env python3
"""Allowances: room for one server, given to a customer by the owner.

What must hold (app/allowances.py has the rules):

  * an allowance holds its memory in the machine's commercial pool from the
    moment it is granted, so nothing is promised that could not all run at
    once -- also when six grants race for the last of the pool;
  * making the server spends the allowance in the transaction that writes
    the server: two tries at once make one server, the server is its
    customer's from the first instant, and its memory passes from promised
    to allotted without being counted twice or not at all;
  * nothing the customer sends decides the machine, the size, the port or
    whose server it is -- those are the allowance's row;
  * somebody else's allowance is "no such allowance";
  * a sold server's port is its own: nobody else's server is given it or
    moved onto it, and it is not changed;
  * granting and taking back are the owner's, at the config address, with a
    fresh two-factor code, and are in the log;
  * what a customer starts is not in the panel's Activity, nor the house's
    jobs in the console's, and a customer's view of a job has no log in it.

Offline. SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_allowances.py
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
os.environ["GAME_PORT_RANGE"] = "25500-25520"
os.environ["MAIL_FROM"] = "Fox Hosting <hello@fox.test>"
os.environ["SMTP_HOST"] = "smtp.fox.test"
for name in ("SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP", "TURNSTILE_SITE_KEY",
             "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME", "REDIS_URL"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import (access, allowances, auth, db, engine, mail, pools, provision,  # noqa: E402
                 surfaces, throttle)
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, Node, OutboundMail, Server,  # noqa: E402
                           ServerUser, User)
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402
from app.jobs import registry  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
out = []
PW = "a fine long passphrase"
GB = 1024


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def refused(coro):
    """(status, body, text) of what a call raises, else None."""
    try:
        await coro
    except (pools.PoolError, allowances.AllowanceError) as e:
        return e.status, e.body, str(e)
    except EngineError as e:
        return e.status, e.body if isinstance(e.body, dict) else {}, str(e)
    return None


class FakeAgent:
    """What a node's agent answers, and what it was asked."""

    def __init__(self, total_mb=32 * GB):
        self.total_mb = total_mb
        self.calls, self.running, self.held = [], set(), []
        self.refuse_put = False
        # What it says about the closed network sold servers run on.
        self.network = {"closed": True, "enforced": True, "why": "checked", "checked": 1.0, "outside": 0}

    async def call(self, method, path, *, timeout=60, **kw):
        self.calls.append((method, path, kw.get("json")))
        if path == "/v1/system":
            return {"ram_bytes": self.total_mb * 1048576, "memory_mode": "hard",
                    "pools": {"supported": True, "kernel": False, "kernel_why": "counts",
                              "active": sorted(self.running)},
                    **({"sold_network": self.network} if self.network else {})}
        if path.startswith("/v1/sold-network"):
            if self.network is None:
                raise EngineError("Not Found", 404)
            return dict(self.network)
        if path == "/v1/stats":
            return {"servers": {sid: {"running": True, "state": "running", "online": 0}
                                for sid in self.running}}
        if path == "/v1/ports":
            return {"ports": list(self.held)}
        if method == "PUT" and path.startswith("/v1/servers/") and self.refuse_put:
            raise EngineError("the node said no", 502)
        if method == "DELETE" and path.startswith("/v1/servers/"):
            self.running.discard(path.rsplit("/", 1)[1])
        return {}


def drive(node_id: str, agent: FakeAgent) -> AgentEngine:
    drv = AgentEngine.__new__(AgentEngine)
    drv.node_id, drv.url, drv.header = node_id, "http://fake", "Bearer x"
    drv._call = agent.call
    return drv


async def add_node(node_id: str) -> None:
    async with db.session() as s:
        s.add(Node(id=node_id, name=node_id, fqdn=f"{node_id}.test", token_id=f"tid-{node_id}",
                   token_encrypted="x", scheme="http", state="online"))


async def customer(email: str) -> dict:
    async with db.session() as s:
        row = await auth.add_customer(s, email=email, password=PW)
        await s.flush()
        handle = row.username
    return await auth.find_user(handle)


async def one(model, key):
    async with db.session() as s:
        return await s.get(model, key)


async def sums(node="n1"):
    """(allotted, promised) MB in the machine's commercial pool."""
    async with db.session() as s:
        held = pools._held(await pools._servers(s, node))[pools.COMMERCIAL]
        return held["allotted_mb"], await pools.promised(s, node)


async def settle(job_id, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        snap = await registry.snapshot(job_id)
        if snap and snap.get("status") in ("done", "failed", "cancelled", "error"):
            return snap
        await asyncio.sleep(0.05)
    return await registry.snapshot(job_id)


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    await add_node("n1")
    await add_node("n2")
    agent, agent2 = FakeAgent(), FakeAgent()
    engine.configure("agent", drivers={"n1": drive("n1", agent), "n2": drive("n2", agent2)})
    ann, ben = await customer("ann@example.org"), await customer("ben@example.org")
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    deputy = await auth.create_user(username="deputy", password=PW, role="admin",
                                    must_change=False)

    # --- 1. granting ---------------------------------------------------------------
    r = await refused(allowances.grant(customer_id=ann["id"], node_id="n1", memory_mb=4 * GB))
    check("nothing is granted on a machine with nothing set aside to sell",
          r and r[0] == 409 and r[1].get("error") == "no_pool", r)
    # 32 GB: 3 for the system, 5 headroom, 8 for the house, 16 to sell.
    await pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    bad = [await refused(allowances.grant(customer_id=ann["id"], node_id="n1", memory_mb=v))
           for v in (512, "lots", None, 300 * GB, -4096)]
    check("a size is a whole number of MB, from 1 GB to 256 GB",
          all(b and b[0] == 400 for b in bad), bad)
    r1 = await refused(allowances.grant(customer_id=ann["id"], node_id="mars", memory_mb=4 * GB))
    r2 = await refused(allowances.grant(customer_id=987654, node_id="n1", memory_mb=4 * GB))
    r3 = await refused(allowances.grant(customer_id=owner["id"], node_id="n1", memory_mb=4 * GB))
    check("no such machine, no such customer -- and a house account is not a customer",
          [r[0] for r in (r1, r2, r3)] == [404, 404, 404], (r1, r2, r3))
    first = await allowances.grant(customer_id=ann["id"], node_id="n1", memory_mb=6 * GB,
                                   note="  first   one ", granted_by=owner)
    row = await one(Allowance, first["id"])
    check("an allowance is one customer's room for one server of one size on one machine",
          first["memory_mb"] == 6 * GB and first["node"] == "n1" and not first["used"]
          and first["email"] == "ann@example.org" and first["note"] == "first one"
          and row.user_id == ann["id"] and row.granted_by == owner["id"]
          and row.server_id is None, first)
    check("its memory is held from that moment: promised, though nothing is allotted",
          await sums() == (0, 6 * GB), await sums())
    view = (await pools.overview({}))[0]["pools"]["commercial"]
    check("the owner's overview counts it: 16 GB to sell, 6 promised, 10 left",
          view["size_mb"] == 16 * GB and view["promised_mb"] == 6 * GB
          and view["free_mb"] == 10 * GB and view["allotted_mb"] == 0, view)
    r = await refused(allowances.grant(customer_id=ben["id"], node_id="n1", memory_mb=11 * GB))
    check("a grant the pool cannot hold beside what is promised is refused, with the sums",
          r and r[0] == 409 and r[1].get("error") == "pool_full"
          and r[1]["promised_mb"] == 6 * GB and r[1]["free_mb"] == 10 * GB, r)
    r = await refused(engine.create_server(name="Walk-in", port=25590, memory_mb=11 * GB,
                                           node="n1", kind="customer"))
    check("...and so is a sold server made any other way: promised room is not free room",
          r and r[0] == 409 and r[1].get("error") == "pool_full"
          and r[1]["promised_mb"] == 6 * GB and r[1]["free_mb"] == 10 * GB, r)
    r = await refused(pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB,
                                      headroom_mb=5 * GB, house_mb=19 * GB))
    check("the pool cannot be made smaller than what is promised",
          r and r[0] == 409 and r[1].get("promised_mb") == 6 * GB, r)
    r = await refused(pools.clear_split("n1"))
    check("...nor the split taken away while an allowance stands", r and r[0] == 409, r)
    second = await allowances.grant(customer_id=ben["id"], node_id="n1", memory_mb=4 * GB)
    gone = await allowances.revoke(second["id"])
    check("an unused allowance can be taken back, and its memory is free again",
          gone["revoked"] and await sums() == (0, 6 * GB)
          and (await refused(allowances.revoke(second["id"])))[0] == 404)
    async with db.session() as s:
        (await s.get(User, ben["id"])).disabled = True
    r = await refused(allowances.grant(customer_id=ben["id"], node_id="n1", memory_mb=2 * GB))
    check("a disabled account is given nothing", r and r[0] == 409, r)
    async with db.session() as s:
        (await s.get(User, ben["id"])).disabled = False
    keep = allowances.MAX_PER_CUSTOMER
    allowances.MAX_PER_CUSTOMER = 1
    r = await refused(allowances.grant(customer_id=ann["id"], node_id="n1", memory_mb=GB))
    allowances.MAX_PER_CUSTOMER = keep
    check("one customer holds only so many", r and r[0] == 409 and "at most" in r[2], r)

    # Ten GB left, and six grants of 4 GB at once: two fit.
    async def ask(n):
        try:
            return await allowances.grant(customer_id=ben["id"], node_id="n1",
                                          memory_mb=4 * GB, note=f"race {n}")
        except pools.PoolError as e:
            return e
    got = await asyncio.gather(*(ask(n) for n in range(6)))
    made = [g for g in got if isinstance(g, dict)]
    lost = [g for g in got if isinstance(g, pools.PoolError)]
    check("six grants at once for a pool with room for two: two are given, four refused",
          len(made) == 2 and len(lost) == 4 and await sums() == (0, 14 * GB)
          and all(e.body.get("error") == "pool_full" for e in lost),
          f"given {len(made)}, refused {len(lost)}, {await sums()}")
    for g in made[1:]:
        await allowances.revoke(g["id"])
    bens = made[0]

    # --- 2. spending one ------------------------------------------------------------
    room = {"id": first["id"], "user_id": ann["id"]}
    wrong = [
        await refused(engine.create_server(name="X", port=1, memory_mb=5 * GB, node="n1",
                                           kind="customer", allowance=room)),
        await refused(engine.create_server(name="X", port=1, memory_mb=6 * GB, node="n2",
                                           kind="customer", allowance=room)),
        await refused(engine.create_server(name="X", port=1, memory_mb=6 * GB, node="n1",
                                           kind="customer",
                                           allowance={"id": first["id"], "user_id": ben["id"]})),
        await refused(engine.create_server(name="X", port=1, memory_mb=4 * GB, node="n1",
                                           kind="customer",
                                           allowance={"id": second["id"], "user_id": ben["id"]})),
        await refused(engine.create_server(name="X", port=1, memory_mb=6 * GB, node="n1",
                                           kind="personal", allowance=room)),
    ]
    async with db.session() as s:
        none_made = (await s.execute(select(Server))).scalars().all() == []
    check("an allowance is spent only as exactly what it is: not another size, another "
          "machine, another customer's, one taken back, or on a server that is not sold",
          [w[0] if w else None for w in wrong] == [409, 409, 404, 404, 409] and none_made,
          [w and (w[0], w[2]) for w in wrong])
    check("...and none of those tries cost it anything", await sums() == (0, 10 * GB)
          and (await one(Allowance, first["id"])).server_id is None)
    engine.configure("mock")
    r = await refused(engine.create_server(name="X", port=1, memory_mb=6 * GB,
                                           kind="customer", allowance=room))
    engine.configure("agent", drivers={"n1": drive("n1", agent), "n2": drive("n2", agent2)})
    check("only a real machine's engine spends one", r and r[0] == 409, r)

    # A house server holds 25500, and its web map was given 25501; another
    # app on the machine holds 25502 right now.
    house = await engine.create_server(name="House one", port=25500, memory_mb=2 * GB,
                                       node="n1")
    async with db.session() as s:
        h = await s.get(Server, house)
        h.limits = {**h.limits, "ports": {"dynmap": 25501}}
    agent.held = [{"port": 25502, "by": "another-app", "server": None}]
    sid = await engine.create_server(name="Ann's world", port=25500, memory_mb=6 * GB,
                                     node="n1", kind="customer", allowance=room)
    srv, spent = await one(Server, sid), await one(Allowance, first["id"])
    async with db.session() as s:
        grant = await s.get(ServerUser, (sid, ann["id"]))
    check("the server is the customer's from the instant it exists",
          srv.kind == "customer" and srv.owner_id == ann["id"] and srv.node_id == "n1"
          and srv.limits["memory_mb"] == 6 * GB and spent.server_id == sid, srv.limits)
    check("...with a customer's rights on it and no more: nothing to resize, move or "
          "delete it with",
          grant is not None and set(grant.permissions) == set(auth.CUSTOMER_PERMISSIONS)
          and not {"tune.apply", "server.delete", "server.create"} & set(grant.permissions),
          grant and grant.permissions)
    check("its port is one nothing holds: not a server's, not an add-on's, not one the "
          "machine says is in use -- whatever port was asked for",
          srv.port == 25503, srv.port)
    check("the memory passed from promised to allotted, counted once",
          await sums() == (6 * GB, 4 * GB), await sums())
    spec = next(j for m, p, j in reversed(agent.calls) if m == "PUT" and p.endswith(sid))
    check("the node is told it is a sold server", spec.get("pool") == "commercial", spec)
    r = await refused(engine.create_server(name="Again", port=1, memory_mb=6 * GB, node="n1",
                                           kind="customer", allowance=room))
    check("an allowance makes one server", r and r[0] == 409 and r[1].get("error") == "in_use", r)
    r = await refused(allowances.revoke(first["id"]))
    check("one with a server in it is not taken back as a side effect",
          r and r[0] == 409 and r[1].get("error") == "in_use", r)

    # Two tries at once in Ben's allowance make one server.
    broom = {"id": bens["id"], "user_id": ben["id"]}

    async def build(n):
        try:
            return await engine.create_server(name=f"Ben {n}", port=1, memory_mb=4 * GB,
                                              node="n1", kind="customer", allowance=broom)
        except EngineError as e:
            return e
    got = await asyncio.gather(*(build(n) for n in range(4)))
    built = [g for g in got if isinstance(g, str)]
    async with db.session() as s:
        bens_servers = (await s.execute(select(Server).where(
            Server.owner_id == ben["id"]))).scalars().all()
    check("four tries at once in one allowance: one server",
          len(built) == 1 and len(bens_servers) == 1
          and all(isinstance(g, str) or g.status == 409 for g in got)
          and await sums() == (10 * GB, 0), f"{len(built)} made; {await sums()}")
    bsid = built[0]
    check("no two sold servers share a port",
          bens_servers[0].port not in (srv.port, 25500, 25501, 25502), bens_servers[0].port)

    # The machine refuses the new server: nothing is left behind.
    await engine.delete_server(bsid)
    check("a server that goes leaves its allowance free, holding its memory again",
          (await one(Allowance, bens["id"])).server_id is None
          and await sums() == (6 * GB, 4 * GB) and await one(Server, bsid) is None)
    async with db.session() as s:
        left = (await s.execute(select(ServerUser).where(
            ServerUser.server_id == bsid))).scalars().all()
    check("...and nobody keeps rights on a server that is gone", left == [])
    agent.refuse_put = True
    r = await refused(engine.create_server(name="Ben again", port=1, memory_mb=4 * GB,
                                           node="n1", kind="customer", allowance=broom))
    agent.refuse_put = False
    async with db.session() as s:
        after = (await s.execute(select(Server).where(
            Server.owner_id == ben["id"]))).scalars().all()
        stray = (await s.execute(select(ServerUser).where(
            ServerUser.user_id == ben["id"]))).scalars().all()
    check("if the machine refuses the new server nothing is left: no server, no rights, "
          "and the allowance is still there to use",
          r and r[0] == 502 and after == [] and stray == []
          and (await one(Allowance, bens["id"])).server_id is None
          and await sums() == (6 * GB, 4 * GB), (r, await sums()))

    # --- 3. a sold server's port is its own -------------------------------------------
    r = await refused(engine.create_server(name="House two", port=srv.port,
                                           memory_mb=2 * GB, node="n1"))
    check("one of the house's servers is not made on a sold server's port",
          r and r[0] == 409 and "set aside" in r[2] and "Ann" not in r[2], r)
    r = await refused(engine.update_server(house, {"server_port": srv.port}))
    check("...nor moved onto it", r and r[0] == 409 and "set aside" in r[2]
          and "Ann" not in r[2] and (await one(Server, house)).port == 25500, r)
    await engine.update_server(house, {"server_port": 25510})
    check("the house still moves its own servers where it likes",
          (await one(Server, house)).port == 25510)
    r = await refused(engine.update_server(sid, {"server_port": 25511}))
    check("a sold server keeps the port it was made with",
          r and r[0] == 409 and (await one(Server, sid)).port == srv.port, r)
    await engine.update_server(sid, {"server_port": srv.port, "server_name": "Ann's world"})
    check("...and writing the same port back is not a change", True)

    # --- 4. only the allowance path makes a sold server --------------------------------
    hits = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"""\bkind\s*=\s*["']customer["']|["']kind["']\s*:\s*["']customer["']""",
                             text):
            line = text.count("\n", 0, m.start()) + 1
            hits.append(f"{path.relative_to(ROOT).as_posix()}:{line}")
    makers = [h for h in hits if not h.startswith(("app/db/", "app/wall.py"))]
    check("in the app, the only thing that makes a server a sold one is the allowance path",
          len(makers) == 1 and makers[0].startswith("app/provision.py"), makers)

    # --- 5. the owner's routes, at config ----------------------------------------------
    inbox = []
    mail.transport = lambda to, subject, body: inbox.append((to, subject, body))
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
        setup = await access.begin_setup("chief", PW)
        secret = setup["secret"]
        await access.enable("chief", access.code_at(secret, time.time()))
        owner = await auth.find_user("chief")

        async def new_code():
            async with db.session() as s:
                (await s.execute(select(User).where(User.username == "chief"))
                 ).scalar_one().totp_last_step = None
            return access.code_at(secret, time.time())

        cfg = await sign_in(owner, "config")
        panel = await sign_in(owner, "panel")
        status, body = await call("GET", "/api/config/customers", "config", cfg)
        mine = next((c for c in body.get("customers", []) if c["email"] == "ann@example.org"),
                    {})
        check("the owner reads the customers and every allowance at the config address",
              status == 200 and mine.get("allowances") == 1 and mine.get("servers") == 1
              and mine.get("allowance_mb") == 6 * GB and len(body["allowances"]) == 2
              and body["signup"]["switch"] is False, body)
        grant_body = {"customer_id": ben["id"], "node": "n1", "memory_mb": 2 * GB,
                      "note": "by route"}
        routes = (("GET", "/api/config/customers", None),
                  ("POST", "/api/config/customers/invite", {"email": "x@example.org"}),
                  ("POST", "/api/config/allowances", grant_body),
                  ("DELETE", f"/api/config/allowances/{bens['id']}", {"code": "000000"}),
                  ("DELETE", f"/api/config/allowances/{first['id']}/server",
                   {"code": "000000", "confirm": "Ann's world"}))
        seen = [(await call(m, p, d, panel if d == "panel" else None, b))[0]
                for d in ("panel", "console", "home", "dash", "support") for m, p, b in routes]
        check("none of it exists at the panel or any other address, even for the owner",
              seen == [404] * 25, seen)
        check("nobody signed out reaches it at config",
              [(await call(m, p, "config", None, b))[0] for m, p, b in routes] == [401] * 5)
        dep = await sign_in(deputy, "config")
        check("an admin who is not the owner has no session at config to try with",
              [(await call(m, p, "config", dep, b))[0] for m, p, b in routes] == [401] * 5)
        status, body = await call("POST", "/api/config/allowances", "config", cfg, grant_body)
        check("an allowance is not granted without a fresh two-factor code",
              status == 403 and await sums() == (6 * GB, 4 * GB), body)
        code = await new_code()
        status, body = await call("POST", "/api/config/allowances", "config", cfg,
                                  {**grant_body, "code": code})
        routed = (body.get("allowance") or body).get("id")
        check("with one, it is: and the pool holds it",
              status == 200 and routed and await sums() == (6 * GB, 6 * GB), body)
        status, body = await call("POST", "/api/config/allowances", "config", cfg,
                                  {**grant_body, "code": code})
        check("the same code does not grant a second one",
              status == 403 and await sums() == (6 * GB, 6 * GB), body)
        status, body = await call("POST", "/api/config/allowances", "config", cfg,
                                  {**grant_body, "memory_mb": 64 * GB, "code": await new_code()})
        check("a grant past the pool is refused by the route too, with the sums",
              status == 409 and body.get("error") == "pool_full", body)
        status, body = await call("DELETE", f"/api/config/allowances/{routed}", "config", cfg,
                                  {"code": await new_code()})
        check("the owner takes an unused one back", status == 200
              and await sums() == (6 * GB, 4 * GB), body)

        # A machine whose sold servers would not start is not promised to anybody.
        open_net = {"closed": False, "enforced": True, "outside": 0, "checked": 5.0,
                    "why": "the firewall table for sold servers is not loaded on this "
                           "machine (run `sudo sh deploy/net/install.sh` on it once)"}
        closed_net = dict(agent.network)
        agent.network = open_net
        status, body = await call("POST", "/api/config/allowances", "config", cfg,
                                  {**grant_body, "code": await new_code()})
        check("room is not granted on a machine whose network for sold servers is not "
              "closed: the owner is told why, and the pool holds nothing more",
              status == 409 and "install.sh" in body.get("detail", "")
              and "Nothing was granted" in body["detail"]
              and await sums() == (6 * GB, 4 * GB), body)
        async with db.session() as s:
            last = (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "config.allowance").order_by(
                    AuditEntry.id.desc()))).scalars().first()
        check("...on the record", last is not None and not last.ok
              and "cannot run sold servers yet" in last.detail, last and last.detail)
        granted = []
        for says in ({**open_net, "enforced": False}, None, closed_net):
            agent.network = says
            status, body = await call("POST", "/api/config/allowances", "config", cfg,
                                      {**grant_body, "code": await new_code()})
            made_id = (body.get("allowance") or {}).get("id")
            granted.append(status)
            if made_id:
                await call("DELETE", f"/api/config/allowances/{made_id}", "config", cfg,
                           {"code": await new_code()})
        check("a development machine (nothing enforced), one whose agent does not say, "
              "and one that is closed are not refused here: the agent decides at each start",
              granted == [200, 200, 200] and await sums() == (6 * GB, 4 * GB), granted)
        agent.network = closed_net
        status, body = await call("DELETE", f"/api/config/allowances/{first['id']}", "config",
                                  cfg, {"code": await new_code()})
        check("...but not one with a server in it", status == 409
              and body.get("error") == "in_use", body)
        async with db.session() as s:
            log = (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "config.allowance").order_by(AuditEntry.id))).scalars().all()
        check("every grant, refusal and taking back is in the log, at the config door",
              len(log) >= 6 and {e.door for e in log} == {"config"}
              and {e.actor for e in log} == {"chief"}
              and any(e.ok for e in log) and any(not e.ok for e in log),
              [(e.ok, e.door, e.detail[:50]) for e in log])
        await auth.audit(actor="chief", action="panel.marker", door="panel")
        status, body = await call("GET", "/api/admin/audit?limit=500", "panel", panel)
        check("...which the panel's own log does not show",
              status == 200 and [e["action"] for e in body["items"]] == ["panel.marker"],
              (status, [(e["action"], e.get("door")) for e in body.get("items", [])][:12]))
        invite = {"email": "New.Person@Example.org"}
        locked = await call("POST", "/api/config/customers/invite", "config", cfg, invite)
        async with db.session() as s:
            before = (await s.execute(select(OutboundMail).where(
                OutboundMail.to_addr == "new.person@example.org"))).scalars().all()
        check("an invitation is mail in the business's name: it is not sent from a session "
              "that has not been unlocked with a fresh code",
              locked[0] == 403 and locked[1].get("error") == "locked" and not before, locked)
        opened = await call("POST", "/api/config/unlock", "config", cfg,
                            {"code": await new_code()})
        status, body = await call("POST", "/api/config/customers/invite", "config", cfg, invite)
        async with db.session() as s:
            queued = (await s.execute(select(OutboundMail).where(
                OutboundMail.to_addr == "new.person@example.org"))).scalars().all()
        check("unlocked, the owner invites an address: the link that makes an account is on "
              "its way",
              opened[0] == 200 and status == 200
              and body.get("email") == "new.person@example.org" and len(queued) == 1,
              (opened, status, body))

        # --- 6. the customer's routes, at the console ---------------------------------
        a, b = await sign_in(ann, "console"), await sign_in(ben, "console")
        status, body = await call("GET", "/api/console/overview", "console", a)
        check("a customer sees their own allowances and servers",
              status == 200 and [x["id"] for x in body["allowances"]] == [first["id"]]
              and body["allowances"][0]["used"] and body["allowances"][0]["memory_mb"] == 6 * GB
              and [x["server_id"] for x in body["servers"]] == [sid], body)
        text = str(body)
        check("...and nothing about the machine: no node, no folder, no note the owner wrote",
              "n1" not in text and "node" not in text and "first one" not in text
              and "limits" not in text, text)
        status, body = await call("GET", "/api/console/overview", "console", b)
        check("the other customer sees only theirs",
              status == 200 and [x["id"] for x in body["allowances"]] == [bens["id"]]
              and body["servers"] == [] and "Ann" not in str(body), body)
        check("signed out there is nothing",
              (await call("GET", "/api/console/overview", "console"))[0] == 401)

        async def no_loader(job, server_id, **kw):
            job.log_line("a loader would be fetched from https://node-7.internal:8443/x")
            return {"source": "test", "loader_version": "1"}
        provision.install_loader = no_loader
        want = {"name": "Ben's first", "loader": "paper", "minecraft": "1.21.1"}
        made_before = len(agent.calls)
        status, body = await call("POST", f"/api/console/allowances/{first['id']}/server",
                                  "console", b, want)
        check("somebody else's allowance is no such allowance", status == 404, body)
        status, body = await call("POST", f"/api/console/allowances/{first['id']}/server",
                                  "console", a, want)
        check("a second server is not made in a used allowance", status == 409, body)
        bad = [(await call("POST", f"/api/console/allowances/{bens['id']}/server", "console",
                           b, {**want, **over}))[0]
               for over in ({"name": ""}, {"name": "x" * 61}, {"loader": "../../etc"},
                            {"loader": "nonsense"}, {"minecraft": "latest; rm -rf"},
                            {"minecraft": ""})]
        check("a name, a kind of server and a Minecraft version are checked before "
              "anything is made", bad == [400] * 6 and len(agent.calls) == made_before, bad)
        agent.network = {"closed": False, "enforced": True, "outside": 0, "checked": 6.0,
                         "why": "the firewall table for sold servers is not loaded on this "
                                "machine (run `sudo sh deploy/net/install.sh` on it once)"}
        jobs_before = len(await registry.list())
        status, body = await call("POST", f"/api/console/allowances/{bens['id']}/server",
                                  "console", b, want)
        text = json.dumps(body)
        check("on a machine without the wall a customer's server is not made: no job, and "
              "they hear whose side it is on -- not a word about firewalls or machines",
              status == 409 and "on our side" in body.get("detail", "")
              and not re.search(r"firewall|table|install|n1|machine|network|sudo", text, re.I)
              and len(await registry.list()) == jobs_before, body)
        async with db.session() as s:
            last = (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "console.build").order_by(
                    AuditEntry.id.desc()))).scalars().first()
        check("...while the reason is on the record, at the console's door, for the owner",
              last is not None and not last.ok and last.door == "console"
              and "install.sh" in last.detail and last.actor == ben["username"],
              last and (last.door, last.detail))
        agent.network = {"closed": True, "enforced": True, "why": "checked",
                         "checked": 7.0, "outside": 0}
        status, body = await call(
            "POST", f"/api/console/allowances/{bens['id']}/server", "console", b,
            {**want, "memory_mb": 64 * GB, "memory_gb": 64, "node": "n2", "port": 25510,
             "kind": "personal", "user_id": ann["id"], "allowance": {"id": first["id"]},
             "rack_id": "r1", "join_address": "evil.example.org", "created_by": "chief"})
        job_id = body.get("job_id")
        snap = await settle(job_id) if job_id else {}
        async with db.session() as s:
            made = (await s.execute(select(Server).where(
                Server.owner_id == ben["id"]))).scalars().all()
        bsid = made[0].uuid if made else None
        check("a customer makes the server their allowance is for",
              status == 200 and snap.get("status") == "done" and len(made) == 1
              and made[0].name == "Ben's first" and made[0].kind == "customer"
              and (await one(Allowance, bens["id"])).server_id == bsid,
              (status, body, snap.get("status"), snap.get("error")))
        check("...its size, machine, port and owner are the allowance's, whatever was sent",
              made and made[0].limits["memory_mb"] == 4 * GB and made[0].node_id == "n1"
              and made[0].port == 25500      # the lowest free one, not the 25510 asked for
              and not (made[0].limits or {}).get("join_address")
              and await sums() == (10 * GB, 0),
              made and (made[0].limits, made[0].node_id, made[0].port, await sums()))
        status, body = await call("GET", f"/api/console/jobs/{job_id}", "console", b)
        check("the customer follows their own job: what it is doing and how it ended",
              status == 200 and body["status"] == "done" and body["title"] == "Create Ben's first"
              and body["result"].get("server_id") == bsid, body)
        check("...without its log, which names the house's machines",
              "log" not in body and "node-7" not in str(body) and "account" not in body, body)
        check("the other customer cannot",
              (await call("GET", f"/api/console/jobs/{job_id}", "console", a))[0] == 404
              and job_id not in str((await call("GET", "/api/console/jobs", "console", a))[1]))
        status, body = await call("GET", "/api/jobs", "panel", panel)
        seen = [(await call(m, f"/api/jobs/{job_id}{tail}", "panel", panel))[0]
                for m, tail in (("GET", ""), ("POST", "/cancel"), ("GET", "/events"))]
        check("what a customer starts is not in the panel's Activity, even for the owner",
              status == 200 and job_id not in str(body) and seen == [404] * 3, (body, seen))
        check("...and the panel's job routes are not at the console",
              [(await call("GET", p, "console", b))[0]
               for p in ("/api/jobs", f"/api/jobs/{job_id}", f"/api/jobs/{job_id}/events")]
              == [404] * 3)
        status, body = await call("POST", "/api/updates/check", "panel", panel)
        house_job = body.get("job_id")
        await settle(house_job)
        status, body = await call("GET", "/api/jobs", "panel", panel)
        check("the house's own jobs are still in its Activity, tagged with who and where",
              any(j["id"] == house_job and j["account"] == "chief" and j["door"] == "panel"
                  for j in body["items"]), body)
        check("...and never in a customer's",
              (await call("GET", f"/api/console/jobs/{house_job}", "console", b))[0] == 404
              and house_job not in str((await call("GET", "/api/console/jobs", "console",
                                                  b))[1]))

        # --- 7. starting over ------------------------------------------------------------
        over = {"confirm": "Ben's first", "loader": "paper", "minecraft": "1.21.4",
                "name": "Ben's second"}
        path = f"/api/console/servers/{bsid}/start-over"
        check("starting over is the owner of the server's: not another customer's",
              (await call("POST", path, "console", a, over))[0] == 404
              and (await call("POST", f"/api/console/servers/{house}/start-over", "console",
                              b, over))[0] == 404)
        status, body = await call("POST", path, "console", b, {**over, "confirm": "ben"})
        check("it needs the server's name typed out", status == 400, body)
        agent.running.add(bsid)
        for drv in engine.drivers().values():
            getattr(drv, "node_id", None)
        from app.engine import agent as agent_engine
        agent_engine._stats.clear()
        status, body = await call("POST", path, "console", b, over)
        check("...and the server stopped", status == 409 and await one(Server, bsid), body)
        agent.running.discard(bsid)
        agent_engine._stats.clear()
        status, body = await call("POST", path, "console", b, over)
        snap = await settle(body.get("job_id")) if body.get("job_id") else {}
        async with db.session() as s:
            made = (await s.execute(select(Server).where(
                Server.owner_id == ben["id"]))).scalars().all()
        check("the old server and its files go, and a new one is made in the same allowance",
              status == 200 and snap.get("status") == "done" and len(made) == 1
              and made[0].uuid != bsid and made[0].name == "Ben's second"
              and made[0].mc_version == "1.21.4" and await one(Server, bsid) is None
              and (await one(Allowance, bens["id"])).server_id == made[0].uuid
              and ("DELETE", f"/v1/servers/{bsid}") in [(m, p) for m, p, _ in agent.calls],
              (status, body, snap.get("status"), snap.get("error")))
        check("...the same size on the same machine, with the pool's sums unchanged",
              made and made[0].limits["memory_mb"] == 4 * GB and made[0].node_id == "n1"
              and await sums() == (10 * GB, 0), await sums())
        bsid = made[0].uuid if made else bsid

        # --- 8. ending one, by the owner -----------------------------------------------
        end = f"/api/config/allowances/{bens['id']}/server"
        status, body = await call("DELETE", end, "config", cfg,
                                  {"code": await new_code(), "confirm": "wrong name"})
        check("the owner ends a customer's server only with its name typed out",
              status == 400 and await one(Server, bsid) is not None, body)
        status, body = await call("DELETE", end, "config", cfg,
                                  {"confirm": "Ben's second"})
        check("...and a fresh code", status == 403 and await one(Server, bsid) is not None, body)
        status, body = await call("DELETE", end, "config", cfg,
                                  {"code": await new_code(), "confirm": "Ben's second"})
        check("then it is deleted, and the allowance is free to use again",
              status == 200 and await one(Server, bsid) is None
              and (await one(Allowance, bens["id"])).server_id is None
              and await sums() == (6 * GB, 4 * GB), (status, body, await sums()))

        # --- 9. not too many, too fast ---------------------------------------------------
        await throttle.clear(throttle.BUILD_ACCOUNT, ben["username"])
        codes = []
        for n in range(14):
            status, body = await call(
                "POST", f"/api/console/allowances/{bens['id']}/server", "console", b,
                {**want, "name": f"Again {n}"})
            codes.append(status)
            if status == 200:
                await settle(body["job_id"])
                async with db.session() as s:
                    cur = (await s.execute(select(Server).where(
                        Server.owner_id == ben["id"]))).scalars().first()
                if cur is not None:
                    await engine.delete_server(cur.uuid)
        check("a customer makes a dozen servers an hour and is then asked to wait",
              codes[:12] == [200] * 12 and codes[12:] == [429, 429], codes)

    mail.transport = None
    engine.configure("mock")
    failed = out.count(False)
    print(f"\n{len(out) - failed}/{len(out)} checks passed ({_dbtest.label()})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_()))
