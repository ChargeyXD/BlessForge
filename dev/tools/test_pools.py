#!/usr/bin/env python3
"""RAM pools: whose memory is whose, and that neither side can take the other's.

What must hold (app/pools.py has the rules):

  * a server's pool comes from what it IS, never from a request;
  * sold memory is never oversubscribed: every sold container, running or
    not, fits the commercial pool -- also when two orders race for the last
    of it;
  * one of the house's servers cannot be bigger than the house pool, and a
    start past the pool is offered ("start anyway") only where the kernel
    holds the pools apart;
  * a machine with no split behaves as it always did, and nothing on it can
    be sold;
  * a pool cannot be set smaller than what its servers hold;
  * the split is the owner's alone: at the config address only, with a fresh
    two-factor code that is spent by it, a machine size the agent reports
    rather than one the request names, and a log line with the old figures
    and the new.

Offline. SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL
(see dev/tools/_dbtest.py):

    python dev/tools/test_pools.py
"""
import asyncio
import os
import sys
import time

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import access, auth, db, engine, pools, surfaces  # noqa: E402
from app import main  # noqa: E402
from app.db.models import AuditEntry, Node, Server, User  # noqa: E402
from app.engine.agent import AgentEngine, spec_of  # noqa: E402
from app.engine.base import EngineError  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""))


async def refused(coro):
    """(status, body) of the PoolError or EngineError a call raises, else None."""
    try:
        await coro
    except pools.PoolError as e:
        return e.status, e.body
    except EngineError as e:
        return e.status, e.body if isinstance(e.body, dict) else {}
    return None


async def add_node(node_id: str) -> None:
    async with db.session() as s:
        s.add(Node(id=node_id, name=node_id, fqdn=f"{node_id}.test", token_id=f"tid-{node_id}",
                   token_encrypted="x", scheme="http", state="online"))


async def add_server(node_id: str, uuid: str, mb: int, kind: str = "personal") -> None:
    async with db.session() as s:
        await pools.admit(s, node_id=node_id, kind=kind, new_mb=mb)
        s.add(Server(uuid=uuid, kind=kind, node_id=node_id, name=uuid, port=25565,
                     limits={"memory_mb": mb}))


class FakeAgent:
    """What a node's agent answers, and what it was asked."""

    def __init__(self, total_mb=16 * GB, supported=True, kernel=False, mode="hard"):
        self.total_mb, self.supported, self.kernel, self.mode = total_mb, supported, kernel, mode
        self.calls, self.active, self.down, self.power_error = [], [], False, None
        self.split = None
        # What it says about the closed network sold servers run on; None is
        # an agent from before there was one.
        self.network = {"closed": True, "enforced": True, "why": "checked", "checked": 1.0, "outside": 0}
        self.checks = 0

    async def call(self, method, path, *, timeout=60, **kw):
        self.calls.append((method, path, kw.get("json")))
        if self.down:
            raise EngineError("node is not answering", 503)
        if path == "/v1/system":
            report = ({"supported": True, "kernel": self.kernel,
                       "kernel_why": None if self.kernel else "counts only",
                       "active": list(self.active)} if self.supported else None)
            return {"ram_bytes": self.total_mb * 1048576, "memory_mode": self.mode,
                    **({"pools": report} if report else {}),
                    **({"sold_network": self.network} if self.network else {})}
        if path.startswith("/v1/sold-network"):
            if self.network is None:
                raise EngineError("Not Found", 404)
            self.checks += path.endswith("/check")
            return dict(self.network)
        if path == "/v1/pools":
            self.split = kw.get("json")
            return {"changed": True, "kernel": self.kernel, "kernel_why": None}
        if path.endswith("/power") and self.power_error is not None:
            raise self.power_error
        return {}


def drive(node_id: str, agent: FakeAgent) -> AgentEngine:
    drv = AgentEngine.__new__(AgentEngine)
    drv.node_id, drv.url, drv.header = node_id, "http://fake", "Bearer x"
    drv._call = agent.call
    return drv


async def audit_lines(action="config.pools"):
    async with db.session() as s:
        rows = (await s.execute(select(AuditEntry).where(AuditEntry.action == action)
                                .order_by(AuditEntry.id))).scalars().all()
        return [(r.ok, r.detail) for r in rows]


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()

    # --- 1. the sums, with no database -------------------------------------------
    check("a customer's server is commercial; everything else is the house's",
          pools.pool_of("customer") == "commercial"
          and [pools.pool_of(k) for k in ("personal", "staff_test", "", None, "commercial",
                                          "CUSTOMER")] == ["house"] * 6)
    check("a server counts for its whole container, and 2 GB if its record has no size",
          pools.size_of({"memory_mb": 9830, "heap_mb": 8192}) == 9830
          and pools.size_of({}) == 2048 and pools.size_of(None) == 2048)
    check("no record makes a server count for less than the node would build it at",
          [pools.size_of({"memory_mb": v}) for v in (-65536, 0, 1, "x", "512", None)]
          == [256, 2048, 256, 2048, 512, 2048])
    bare = Node(id="n", fqdn="x", token_id="t", token_encrypted="x", total_ram_mb=0,
                reserved_ram_mb=0, headroom_ram_mb=0, house_reserve_ram_mb=0,
                commercial_cpu_weight=200)
    s0 = pools.split_of(bare, live_total_mb=16 * GB)
    check("no split: the whole machine is the house's and none of it can be sold",
          s0["configured"] is False and s0["house_mb"] == 16 * GB and s0["commercial_mb"] == 0)
    bare.pools_set_at = db.from_epoch(time.time())
    bare.total_ram_mb, bare.reserved_ram_mb = 48 * GB, 2 * GB
    bare.headroom_ram_mb, bare.house_reserve_ram_mb = 4 * GB, 10 * GB
    s1 = pools.split_of(bare)
    check("a split: installed - system - headroom = shared out; house, and the rest sold",
          (s1["shareable_mb"], s1["house_mb"], s1["commercial_mb"]) == (42 * GB, 10 * GB, 32 * GB),
          s1)
    check("the agent is told the two sizes and the CPU weights, and nothing else",
          pools.for_agent(bare) == {"configured": True, "house_mb": 10 * GB,
                                    "commercial_mb": 32 * GB, "house_cpu_weight": 100,
                                    "commercial_cpu_weight": 200})

    # --- 2. a machine with no split ------------------------------------------------
    await add_node("n1")
    await add_server("n1", "h-old", 12 * GB)
    check("with no split the house is not limited (as before pools)",
          await refused(add_server("n1", "h-old2", 30 * GB)) is None)
    r = await refused(add_server("n1", "c-none", 2 * GB, kind="customer"))
    check("...and nothing can be sold on it", r and r[0] == 409 and r[1]["error"] == "no_pool", r)
    check("a start there is the old question, not the pools'",
          await pools.start_check("n1", "h-old", set()) is None
          and await pools.configured("n1") is False and await pools.configured(None) is False)

    # --- 3. setting the split --------------------------------------------------------
    async def split(node="n1", total=32 * GB, system=3 * GB, headroom=5 * GB, house=8 * GB,
                    **kw):
        return await pools.set_split(node, total_mb=total, system_mb=system,
                                     headroom_mb=headroom, house_mb=house, **kw)

    r = await refused(split(total=0))
    check("a machine that is not answering cannot be split (no size is ever typed)",
          r and r[0] == 503, r)
    check("less than 1 GB for the system is refused",
          (await refused(split(system=512)))[0] == 400)
    check("system and headroom that leave nothing are refused",
          (await refused(split(system=20 * GB, headroom=12 * GB)))[0] == 400)
    check("a house pool larger than what is shared out is refused",
          (await refused(split(house=25 * GB)))[0] == 400)
    check("nonsense and negative figures are refused, not guessed at",
          (await refused(split(house="lots")))[0] == 400
          and (await refused(split(headroom=-1)))[0] == 400
          and (await refused(split(house="-0")))[0] == 400)
    check("a CPU weight outside 25..1000 is refused",
          (await refused(split(commercial_cpu_weight=5000)))[0] == 400
          and (await refused(split(commercial_cpu_weight=1)))[0] == 400)
    check("a machine that does not exist is 404", (await refused(split(node="nope")))[0] == 404)
    r = await refused(split())
    check("a house pool smaller than one of the house's own servers is refused, naming it",
          r and r[0] == 409 and r[1]["error"] == "pool_in_use" and r[1]["pool"] == "house"
          and [x["server"] for x in r[1]["servers"]] == ["h-old2", "h-old"], r)
    async with db.session() as s:
        await s.delete(await s.get(Server, "h-old2"))
    r = await refused(split(hard_limits=False))
    check("a machine with soft memory limits cannot have a commercial pool",
          r and r[0] == 409 and r[1]["error"] == "soft_memory", r)
    check("...but may give the house everything that is shared out",
          await refused(split(house=24 * GB, hard_limits=False)) is None)
    change = await split(house=12 * GB, commercial_cpu_weight=300)
    check("the split is set, and the answer carries the old figures and the new",
          change["before"]["house_mb"] == 24 * GB and change["after"]["house_mb"] == 12 * GB
          and change["after"]["commercial_mb"] == 12 * GB
          and change["after"]["commercial_cpu_weight"] == 300 and change["after"]["set_at"])
    line = pools.describe(change)
    check("...as one line for the log", "house 24576 MB" in line and "-> system 3072 MB" in line
          and "commercial 12288 MB of 32768 MB" in line, line)

    # --- 4. at the door: create and enlarge ------------------------------------------
    await add_server("n1", "c1", 6 * GB, kind="customer")
    await add_server("n1", "c2", 4 * GB, kind="customer")
    r = await refused(add_server("n1", "c3", 3 * GB, kind="customer"))
    check("a sold server that does not fit what is left to sell is refused, with the sums",
          r and r[0] == 409 and r[1]["error"] == "pool_full" and r[1]["free_mb"] == 2 * GB
          and r[1]["allotted_mb"] == 10 * GB and r[1]["pool_mb"] == 12 * GB, r)
    check("...and one that fits exactly is taken",
          await refused(add_server("n1", "c3", 2 * GB, kind="customer")) is None)
    r = await refused(add_server("n1", "h-huge", 13 * GB))
    check("one of the house's servers cannot be bigger than the house pool",
          r and r[0] == 409 and r[1]["error"] == "pool_too_small", r)
    check("...but the house may hold more servers than could all run at once",
          await refused(add_server("n1", "h2", 10 * GB)) is None
          and await refused(add_server("n1", "h3", 10 * GB)) is None)

    async def grow(uuid, new_mb, old_mb):
        async with db.session() as s:
            row = await s.get(Server, uuid)
            await pools.admit(s, node_id="n1", kind=row.kind, new_mb=new_mb,
                              server_uuid=uuid, old_mb=old_mb)

    check("a sold server cannot grow past what is left (its own size is not counted twice)",
          (await refused(grow("c2", 5 * GB, 4 * GB)))[1]["error"] == "pool_full"
          and await refused(grow("c3", 2 * GB, 2 * GB)) is None)
    check("a server that is not growing is never refused, even one already too big",
          await refused(grow("h-old", 12 * GB, 12 * GB)) is None
          and await refused(grow("c1", 1 * GB, 6 * GB)) is None)

    # --- 5. shrinking a pool under its servers ----------------------------------------
    r = await refused(split(house=14 * GB))
    check("the commercial pool cannot be set under what is sold, and the servers are named",
          r and r[0] == 409 and r[1]["pool"] == "commercial" and r[1]["held_mb"] == 12 * GB
          and [x["server"] for x in r[1]["servers"]] == ["c1", "c2", "c3"], r)
    check("a split saved again at the same size is not a shrink: servers already "
          "running past the house pool do not block it",
          await refused(split(house=12 * GB, commercial_cpu_weight=300,
                              running={"h2", "h3", "c1"})) is None)
    r = await refused(pools.clear_split("n1"))
    check("the split cannot be taken away while sold servers live on the machine",
          r and r[0] == 409 and r[1]["error"] == "pool_in_use", r)

    # --- 6. at a start ------------------------------------------------------------------
    over = await pools.start_check("n1", "h3", {"h2", "c1", "c2", "c3"})
    check("a house start past the RUNNING house servers' pool is caught (sold ones do not count)",
          over and over["pool"] == "house" and over["running_mb"] == 10 * GB
          and over["server_mb"] == 10 * GB and over["pool_mb"] == 12 * GB, over)
    check("...and may be confirmed only where the kernel holds the pools apart",
          over["may_confirm"] is False
          and (await pools.start_check("n1", "h3", {"h2"}, kernel=True))["may_confirm"] is True)
    check("a house start that fits is not questioned",
          await pools.start_check("n1", "h3", {"c1", "c2", "c3"}) is None
          and await pools.start_check("n1", "h2", {"h2"}) is None)
    check("every sold server can run at once: none of their starts is caught",
          all([await pools.start_check("n1", c, {"c1", "c2", "c3", "h2", "h3"} - {c}) is None
               for c in ("c1", "c2", "c3")]))
    check("the words: stop one first, or (with the kernel) start anyway",
          "Stop one first" in pools.start_message(over)
          and "can start anyway" in pools.start_message({**over, "may_confirm": True}))

    # --- 7. what config and the panel are shown -----------------------------------------
    view = (await pools.overview({"n1": {"total_mb": 32 * GB, "running": {"h2", "c1"},
                                         "kernel": False, "memory_mode": "hard"}}))[0]
    check("the overview: per pool its size, what is allotted, running and free",
          view["pools"]["commercial"] == {"servers": 3, "allotted_mb": 12 * GB,
                                          "largest_mb": 6 * GB, "size_mb": 12 * GB,
                                          "running_mb": 6 * GB, "promised_mb": 0,
                                          "free_mb": 0}
          and view["pools"]["house"]["allotted_mb"] == 32 * GB
          and view["pools"]["house"]["running_mb"] == 10 * GB
          and view["pools"]["house"]["free_mb"] == 0 and view["kernel"] is False, view["pools"])

    shown = await pools.meters([
        {"node": "n1", "total_mb": 32 * GB, "committed_mb": 16 * GB, "running": 2,
         "active": ["h2", "c1"]},
        {"node": "elsewhere", "total_mb": 8 * GB, "committed_mb": GB, "running": 1,
         "active": ["x"]}])
    check("the panel's meter on a split machine is the house pool, and says nothing of sales",
          shown[0] == {"node": "n1", "pool": "house", "total_mb": 12 * GB,
                       "committed_mb": 10 * GB, "running": 1}, shown[0])
    check("...and a machine with no split keeps the meter it had",
          shown[1] == {"node": "elsewhere", "total_mb": 8 * GB, "committed_mb": GB,
                       "running": 1}, shown[1])

    # --- 8. the engine: every path that sets a size goes through the pool ---------------
    await add_node("n2")
    agent2 = FakeAgent()
    drv = drive("n2", agent2)
    engine.configure("agent", drivers={"n2": drv})
    sid = await engine.create_server(name="Mine", port=25570, memory_mb=4 * GB, node="n2")
    async with db.session() as s:
        row = await s.get(Server, sid)
        spec = spec_of(row)
    check("a server made the ordinary way is the house's, and its spec says so",
          row.kind == "personal" and spec["pool"] == "house"
          and agent2.calls[-1][2]["pool"] == "house")
    r = await refused(engine.create_server(name="Sold", port=25571, memory_mb=2 * GB,
                                           node="n2", kind="customer"))
    async with db.session() as s:
        left = (await s.execute(select(Server).where(Server.node_id == "n2"))).scalars().all()
    check("the engine refuses a sold server on a machine with no split, and leaves no row",
          r and r[0] == 409 and r[1].get("error") == "no_pool" and len(left) == 1, r)
    await pools.set_split("n2", total_mb=16 * GB, system_mb=2 * GB, headroom_mb=2 * GB,
                          house_mb=6 * GB)
    sold = await engine.create_server(name="Sold", port=25571, memory_mb=4 * GB, node="n2",
                                      kind="customer",
                                      limits={"pool": "house", "kind": "personal"})
    async with db.session() as s:
        row = await s.get(Server, sold)
        spec = spec_of(row)
    check("a sold server's pool is its kind's, whatever its limits were made to say",
          row.kind == "customer" and spec["pool"] == "commercial"
          and agent2.calls[-1][2]["pool"] == "commercial")
    r = await refused(engine.update_server(sold, {"memory_mb": 7 * GB}))
    check("enlarging past the pool is refused by memory_mb...",
          r and r[0] == 409 and r[1].get("error") == "pool_full", r)
    r = await refused(engine.update_server(sold, {"limits": {"memory_mb": 7 * GB}}))
    async with db.session() as s:
        row = await s.get(Server, sold)
    check("...and by a size hidden inside limits, and nothing was written either time",
          r and r[0] == 409 and row.limits["memory_mb"] == 4 * GB, row.limits)
    pushes = len(agent2.calls)
    await engine.update_server(sold, {"memory_mb": 6 * GB, "server_name": "Sold, larger"})
    async with db.session() as s:
        row = await s.get(Server, sold)
    check("a size that fits is written and pushed to the node",
          row.limits["memory_mb"] == 6 * GB and row.name == "Sold, larger"
          and len(agent2.calls) == pushes + 1 and agent2.calls[-1][2]["memory_mb"] == 6 * GB)
    r = await refused(engine.update_server(sid, {"memory_mb": 7 * GB}))
    check("a house server cannot be enlarged past the whole house pool",
          r and r[0] == 409 and r[1].get("error") == "pool_too_small", r)
    from app import heap
    steps = []
    for _ in range(5):
        grown, why = await heap.grow_for_oom(sid, 3 * GB, 0)
        steps.append(grown)
        if grown is None:
            break
    async with db.session() as s:
        row = await s.get(Server, sid)
    check("repair's own enlargement after an out-of-memory kill stops at the house pool",
          steps[-1] is None and steps[:-1] and max(steps[:-1]) == 6 * GB
          and row.limits["memory_mb"] == 6 * GB and "no more to give" in why,
          f"{steps} {why}")
    theirs = await engine.get_server(sold)
    check("a sold server's total is fixed: repair shrinks its heap, and never grows it",
          heap.capped(theirs) and heap.describe(theirs)["mode"] == "total"
          and not heap.capped(await engine.get_server(sid)))
    await heap.resize(sold, 7 * GB, by_user=True, mods=0, host={})
    async with db.session() as s:
        row = await s.get(Server, sold)
    check("...and a heap somebody typed does not move it either",
          row.limits["memory_mb"] == 6 * GB and row.limits["heap_mb"] == 7 * GB, row.limits)
    check("a server knows its machine when a node agent runs it",
          await engine.node_of(sid) == "n2" and await engine.node_of(sold) == "n2")
    check("what a sold server could grow to is what is left unsold plus its own",
          await pools.ceiling(sold) == 6 * GB and await pools.ceiling("c2") == 4 * GB
          and await pools.ceiling(sid) == 6 * GB
          and await pools.ceiling("h-old") == 12 * GB and await pools.ceiling("nope") is None)

    # A record that says something absurd counts as the smallest container
    # the node builds, never as negative room for somebody else.
    await engine.update_server(sold, {"limits": {"memory_mb": -60 * GB}})
    room = await refused(engine.create_server(name="Greedy", port=25572, memory_mb=6 * GB,
                                              node="n2", kind="customer"))
    check("a negative size on one record does not make room for another",
          room and room[1].get("error") == "pool_full"
          and room[1]["free_mb"] == 6 * GB - 256 and agent2.calls[-1][2]["memory_mb"] == 256,
          f"{room} {agent2.calls[-1][2]}")
    await engine.update_server(sold, {"memory_mb": 6 * GB})

    # --- 9. two orders for the last of it ------------------------------------------------
    # The machine now reports 24 GB: 14 GB to sell, 6 GB of it held, and that
    # server grows to 8 GB -- which leaves room for three orders of 2 GB.
    await pools.set_split("n2", total_mb=24 * GB, system_mb=2 * GB, headroom_mb=2 * GB,
                          house_mb=6 * GB)
    await engine.update_server(sold, {"memory_mb": 8 * GB})
    async def order(n):
        try:
            return await engine.create_server(name=f"Race {n}", port=25580 + n,
                                              memory_mb=2 * GB, node="n2", kind="customer")
        except EngineError as e:
            return e
    got = await asyncio.gather(*(order(n) for n in range(6)))
    made = [g for g in got if isinstance(g, str)]
    lost = [g for g in got if isinstance(g, EngineError)]
    async with db.session() as s:
        rows = (await s.execute(select(Server).where(Server.node_id == "n2",
                                                     Server.kind == "customer"))).scalars().all()
    total = sum(pools.size_of(r.limits) for r in rows)
    check("six orders at once for a pool with room for three: three are made, three refused",
          len(made) == 3 and len(lost) == 3 and all(e.status == 409 for e in lost)
          and all((e.body or {}).get("error") == "pool_full" for e in lost)
          and total == 14 * GB, f"made {len(made)}, refused {len(lost)}, sold {total} MB")

    # --- 10. the config address ------------------------------------------------------------
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    deputy = await auth.create_user(username="deputy", password=PW, role="admin",
                                    must_change=False)
    await add_node("n3")
    agent3 = FakeAgent(total_mb=64 * GB)
    engine.configure("agent", drivers={"n2": drv, "n3": drive("n3", agent3)})
    figures = {"system_mb": 3 * GB, "headroom_mb": 5 * GB, "house_mb": 8 * GB}
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, door="config", cookie=None, body=None):
            heads = {"host": HOSTS[door]}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads, json=body)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {}

        async def put(cookie, **body):
            return await call("PUT", "/api/config/pools/n3", "config", cookie,
                              {**figures, **body})

        cfg = await sign_in(owner, "config")
        status, body = await call("GET", "/api/config/pools", "config", cfg)
        status2, body2 = await put(cfg, code="123456")
        check("without two-factor on, the config address gives the owner nothing to read "
              "or set: only the way to turn it on",
              (status, status2) == (403, 403)
              and body.get("error") == body2.get("error") == "two_factor_required",
              (body, body2))
        setup = await access.begin_setup("chief", PW)
        secret = setup["secret"]
        first = access.code_at(secret, time.time())
        await access.enable("chief", first)
        status, body = await call("GET", "/api/config/pools", "config", cfg)
        n3 = next((n for n in body.get("nodes", []) if n["node"] == "n3"), {})
        check("the owner reads every machine's split at the config address",
              status == 200 and n3.get("configured") is False
              and n3.get("live_total_mb") == 64 * GB and body["min_system_mb"] == 1024, n3)
        panel = await sign_in(owner, "panel")
        seen = [(await call(m, p, "panel", panel, {"code": "000000", **figures}))[0]
                for m, p in (("GET", "/api/config/pools"), ("PUT", "/api/config/pools/n3"),
                             ("DELETE", "/api/config/pools/n3"))]
        check("the same owner at the panel address finds no such thing", seen == [404] * 3, seen)
        check("nobody signed out reaches it at config",
              (await call("GET", "/api/config/pools", "config"))[0] == 401)
        dep = await sign_in(deputy, "config")
        check("an admin who is not the owner has no session at config to try with",
              (await call("GET", "/api/config/pools", "config", dep))[0] == 401
              and (await put(dep, code="000000"))[0] == 401)

        # --- the fresh two-factor code ---------------------------------------------------
        status, body = await put(cfg)
        check("with no code the split is not set", status == 403, body)
        status, body = await put(cfg, code=first)
        check("the code that turned two-factor on is spent: it cannot also set the split",
              status == 403, body)

        main._open_state.update(open=False, at=0.0)     # the public addresses: open now
        seen = [(await call(m, "/api/config/pools" + tail, d, None, {"code": first}))[0]
                for d in ("home", "console", "dash", "support")
                for m, tail in (("GET", ""), ("PUT", "/n3"), ("DELETE", "/n3"))]
        check("at the other four addresses there is no such thing either",
              seen == [404] * 12, seen)

        async def new_code():
            """A code the app has not seen yet -- as if the next 30 seconds had come."""
            async with db.session() as s:
                row = (await s.execute(select(User).where(User.username == "chief"))
                       ).scalar_one()
                row.totp_last_step = None
            return access.code_at(secret, time.time())

        agent3.down = True
        status, body = await put(cfg, code=await new_code(), total_mb=999 * GB)
        check("a machine that is not answering cannot be split, whatever size the request names",
              status == 503, body)
        agent3.down, agent3.supported = False, False
        status, body = await put(cfg, code=await new_code())
        check("an agent from before pools is refused: it would not hold the split",
              status == 409 and "Update the agent" in body.get("detail", ""), body)
        agent3.supported, agent3.mode = True, "soft"
        status, body = await put(cfg, code=await new_code())
        check("a machine with soft memory limits is refused a commercial pool here too",
              status == 409 and body.get("error") == "soft_memory", body)
        agent3.mode = "hard"
        async with db.session() as s:
            row = await s.get(Node, "n3")
        check("nothing was written by any of those", row.pools_set_at is None)

        # --- the split, set ---------------------------------------------------------------
        code = await new_code()
        status, body = await put(cfg, code=code, total_mb=999 * GB)
        check("with a fresh code the owner sets the split",
              status == 200 and body["after"]["house_mb"] == 8 * GB
              and body["after"]["commercial_mb"] == 48 * GB, body)
        check("...against the size the machine reported, not the one the request named",
              body.get("after", {}).get("total_mb") == 64 * GB)
        check("...and the machine's agent is told at once",
              body.get("agent", {}).get("told") is True
              and agent3.split == {"configured": True, "house_mb": 8 * GB,
                                   "commercial_mb": 48 * GB, "house_cpu_weight": 100,
                                   "commercial_cpu_weight": 200}, agent3.split)
        status, _ = await put(cfg, code=code, house_mb=9 * GB)
        async with db.session() as s:
            row = await s.get(Node, "n3")
        check("that code is spent: the same one does not work twice",
              status == 403 and row.house_reserve_ram_mb == 8 * GB, status)
        lines = await audit_lines()
        good = [d for ok, d in lines if ok]
        check("the change is logged with the old figures and the new",
              any("n3: no split -> system 3072 MB, headroom 5120 MB, house 8192 MB, "
                  "commercial 49152 MB of 65536 MB" in d for d in good), good)
        check("...and so is every refusal, by name", sum(1 for ok, _ in lines if not ok) == 6
              and all(a == "chief" for a in await audit_actors()), lines)

        await add_server("n3", "sold-a", 40 * GB, kind="customer")
        status, body = await put(cfg, code=await new_code(), house_mb=20 * GB)
        check("shrinking the commercial pool under what is sold is refused, naming the server",
              status == 409 and body.get("error") == "pool_in_use"
              and body["servers"][0]["server"] == "sold-a", body)
        status, body = await call("DELETE", "/api/config/pools/n3", "config", cfg,
                                  {"code": await new_code()})
        check("the split cannot be removed while something sold lives there",
              status == 409 and body.get("error") == "pool_in_use", body)
        status, body = await call("DELETE", "/api/config/pools/n3", "config", cfg, {})
        check("...and removing it needs the code as well", status == 403, body)
        status, body = await call("DELETE", "/api/config/pools/n2", "config", cfg,
                                  {"code": await new_code()})
        check("a machine with only sold servers left cannot lose its split either",
              status == 409, body)

        # --- the start question at the panel ----------------------------------------------
        await add_server("n3", "big-a", 6 * GB)
        await add_server("n3", "big-b", 6 * GB)
        engine.remember("big-a", "n3")
        engine.remember("big-b", "n3")
        agent3.active = ["big-a", "sold-a"]

        friend = await auth.create_user(username="friend", password=PW, role="member",
                                        must_change=False)
        status, body = await call("GET", "/api/nodes/memory", "panel",
                                  await sign_in(friend, "panel"))
        mine = next((n for n in body.get("nodes", []) if n["node"] == "n3"), None)
        check("a friend at the panel sees the house pool's meter and no sold figure",
              status == 200 and mine == {"node": "n3", "pool": "house", "total_mb": 8 * GB,
                                         "committed_mb": 6 * GB, "running": 1}
              and not any(k in str(body) for k in ("commercial", "active", str(40 * GB),
                                                    str(48 * GB), str(64 * GB))), body)

        def powered(uuid):
            return [j for _, p, j in agent3.calls if p.endswith(f"/{uuid}/power")]

        start_b = "/api/instances/big-b/action/start_server"
        status, body = await call("POST", start_b, "panel", panel)
        check("a start past the house pool is refused at the panel, with the sums",
              status == 409 and body.get("pool", {}).get("pool") == "house"
              and body["pool"]["running_mb"] == 6 * GB and "overcommit" not in body
              and "Stop one first" in body["detail"], body)
        status, _ = await call("POST", start_b + "?confirm=true", "panel", panel)
        check("...and `confirm` does not get past it where the kernel is not holding the pools",
              status == 409 and not powered("big-b"))
        agent3.kernel = True
        status, body = await call("POST", start_b, "panel", panel)
        check("where it is, the refusal is the `start anyway` question the page knows",
              status == 409 and body.get("pool", {}).get("may_confirm") is True
              and body.get("overcommit") == {"committed_mb": 6 * GB, "server_mb": 6 * GB,
                                             "total_mb": 8 * GB}, body)
        status, body = await call("POST", start_b + "?confirm=true", "panel", panel)
        check("...and a confirmed start goes to the machine, saying a person confirmed it",
              status == 200 and powered("big-b") and powered("big-b")[-1].get("confirm") is True,
              f"{status} {powered('big-b')}")
        agent3.active = ["sold-a"]
        status, body = await call("POST", "/api/instances/big-a/action/start_server"
                                  "?confirm=true", "panel", panel)
        check("a start that fits just starts -- and a stray `confirm` is not passed on",
              status == 200 and powered("big-a") and "confirm" not in powered("big-a")[-1],
              f"{status} {powered('big-a')}")
        agent3.power_error = EngineError("the machine says no", 409, {
            "detail": "the machine says no",
            "pool": {"pool": "house", "pool_mb": 8 * GB, "running_mb": 6 * GB,
                     "server_mb": 6 * GB, "may_confirm": False, "allowed": False}})
        status, body = await call("POST", "/api/instances/big-a/action/start_server",
                                  "panel", panel)
        check("the machine's own refusal reaches the page in the same shape",
              status == 409 and body.get("pool", {}).get("pool") == "house"
              and body["detail"] == "the machine says no" and "overcommit" not in body, body)
        agent3.power_error = None

        # --- the house pool is not pulled out from under what is running -----------------
        agent3.active = ["big-a", "big-b", "sold-a"]
        status, body = await put(cfg, code=await new_code(), house_mb=7 * GB)
        check("the house pool cannot be made smaller than the house's servers running in "
              "it right now: the kernel's ceiling would come down on them at once",
              status == 409 and body.get("error") == "pool_in_use"
              and body.get("running") is True and body["held_mb"] == 12 * GB
              and {x["server"] for x in body["servers"]} == {"big-a", "big-b"}, body)
        status, body = await put(cfg, code=await new_code(), house_mb=8 * GB)
        check("...saving it at the size it has is not a shrink, and is taken",
              status == 200 and body["after"]["house_mb"] == 8 * GB, body)
        agent3.active = ["big-a", "sold-a"]
        status, body = await put(cfg, code=await new_code(), house_mb=7 * GB)
        check("...and with one of them stopped, the smaller pool holds what is running",
              status == 200 and body["after"]["house_mb"] == 7 * GB, body)
        status, body = await put(cfg, code=await new_code(), house_mb=8 * GB)
        agent3.kernel = False
        status, body = await call("GET", "/api/config/pools", "config", cfg)
        n3 = next((n for n in body.get("nodes", []) if n["node"] == "n3"), {})
        check("config is told, in the machine's own words, why its kernel is not holding "
              "the pools", n3.get("kernel") is False and n3.get("kernel_why") == "counts only",
              n3)

        # --- the closed network sold servers run on -----------------------------------------
        check("config is told what each machine's agent says about the closed network "
              "its sold servers run on",
              (n3.get("network") or {}).get("closed") is True and n3.get("answering") is True,
              n3.get("network"))
        agent3.network = {"closed": False, "enforced": True, "outside": 0, "checked": 2.0,
                          "why": "the firewall table for sold servers is not loaded on "
                                 "this machine (run `sudo sh deploy/net/install.sh` on it "
                                 "once)"}
        status, body = await call("GET", "/api/config/pools", "config", cfg)
        n3 = next((n for n in body.get("nodes", []) if n["node"] == "n3"), {})
        check("...and, when it is not closed, why, in the machine's own words",
              n3["network"]["closed"] is False and "install.sh" in n3["network"]["why"], n3)
        before = agent3.checks
        status, body = await call("POST", "/api/config/pools/n3/network", "config", cfg)
        check("the owner can have a machine look again, now",
              status == 200 and body["network"]["closed"] is False
              and agent3.checks == before + 1, body)
        seen = [(await call("POST", "/api/config/pools/n3/network", d, c))[0]
                for d, c in (("panel", panel), ("config", None), ("config", dep),
                             ("console", None))]
        check("...nobody else can, and not from any other address",
              seen == [404, 401, 401, 404] and agent3.checks == before + 1, seen)
        agent3.down = True
        status, body = await call("POST", "/api/config/pools/n3/network", "config", cfg)
        check("a machine that does not answer says so", status == 503, body)
        agent3.down = False
        agent3.network = None
        status, body = await call("GET", "/api/config/pools", "config", cfg)
        n3 = next((n for n in body.get("nodes", []) if n["node"] == "n3"), {})
        check("an agent from before the closed network reports none",
              n3.get("network") is None and n3.get("answering") is True, n3)
        status, body = await put(cfg, code=await new_code(), house_mb=8 * GB)
        async with db.session() as s:
            row = await s.get(Node, "n3")
        check("...and its memory cannot be shared out: it would put a sold server on the "
              "same network as everything else. Update the agent first",
              status == 409 and "closed network" in body.get("detail", "")
              and row.house_reserve_ram_mb == 8 * GB, body)
        check("...which is on the record",
              any(not ok and "closed network" in d for ok, d in await audit_lines()))
        status, body = await call("POST", "/api/config/pools/n3/network", "config", cfg)
        check("...and asked to look, it is said to be too old or away", status == 503, body)
        # What an agent says is shown to the owner and written to the log:
        # only the known words of it, each as what it is used as.
        agent3.network = {"closed": "yes", "enforced": None, "why": "a\nb " + "x" * 900,
                          "checked": "now", "outside": -4, "html": "<b>", "extra": {"k": 1}}
        status, body = await call("GET", "/api/config/pools", "config", cfg)
        n3 = next((n for n in body.get("nodes", []) if n["node"] == "n3"), {})
        net = n3.get("network") or {}
        check("an agent's report is reduced to the five things it may say: a closed that is "
              "not exactly true is not closed, and nothing else rides along",
              sorted(net) == ["checked", "closed", "enforced", "outside", "why"]
              and net["closed"] is False and net["enforced"] is True
              and net["checked"] is None and net["outside"] == 0
              and len(net["why"]) == 300 and "\n" not in net["why"], net)
        status, body = await call("POST", "/api/config/pools/n3/network", "config", cfg)
        check("...the same when it is asked to look",
              status == 200 and sorted(body["network"]) == sorted(net)
              and body["network"]["closed"] is False, body)
        agent3.network = {"closed": True, "enforced": True, "why": "checked",
                          "checked": 3.0, "outside": 0}

        # --- a session that guesses ----------------------------------------------------------
        async with db.session() as s:
            row = (await s.execute(select(User).where(User.username == "chief"))).scalar_one()
            row.failures, row.locked_until = 0, None
        tries = [(await put(cfg, code="000000"))[0] for _ in range(6)]
        check("a session that keeps guessing the code is ended",
              tries[:4] == [403] * 4 and tries[4:] == [401, 401], tries)
        async with db.session() as s:
            row = await s.get(Node, "n3")
        check("...with the split as it was", row.house_reserve_ram_mb == 8 * GB)

    # The in-memory engine has no machines, so nothing there asks the pools
    # (or the database) anything: repair on it must work with neither.
    engine.configure("mock")
    some = (await engine.list_servers())[0]["server_id"]
    check("a server on the in-memory engine has no machine and no pool",
          await engine.node_of(some) is None and await pools.meters([]) == [])

    failed = out.count(False)
    print(f"\n{len(out) - failed}/{len(out)} checks passed ({_dbtest.label()})")
    return 1 if failed else 0


async def audit_actors():
    async with db.session() as s:
        return list((await s.execute(select(AuditEntry.actor).where(
            AuditEntry.action == "config.pools"))).scalars().all())


if __name__ == "__main__":
    sys.exit(asyncio.run(main_()))
