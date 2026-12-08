#!/usr/bin/env python3
"""The wall: a sold server is its customer's, at the console, and nowhere else.

What must hold (app/wall.py has the rule):

  * at the console a server is there only if it is sold and the caller's
    own: another customer's, and every one of the house's, is "not found"
    on every route, before any permission is weighed;
  * at the panel a sold server is not there at all, whoever asks -- an
    admin, the owner, an API token -- on every route that names a server,
    and in every list, sum, stream, log and message that could mention it:
    the fleet, racks, activity, jobs, the status page, grants, SFTP, the
    audit log, the live event stream, "port 25570 is held by ...";
  * of a server's own routes the console has the ones test_surfaces.py pins
    (power, console, files, settings, players, mods, backups...), and what they answer
    says nothing about the machine: no node, no address, no folder, no
    pool sums, no other server;
  * a server named in a request's body gets the same questions as one named
    in its path.

This is the panel's side, in one process, on SQLite or a real Postgres. What
the machine's own agent does to keep sold servers apart is section 7.57 of
test_agent_node.py.

    python dev/tools/test_wall.py
"""
import asyncio
import json
import re
import os
import sys
import time

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
os.environ["GAME_PORT_RANGE"] = "25500-25520"
os.environ.pop("REDIS_URL", None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402
from starlette.websockets import WebSocket  # noqa: E402

from app import (access, agent_api, allowances, auth, db, engine, fleetbus,  # noqa: E402
                 fleetgroups, policy, pools, ports, statuspage, surfaces, voicechat, wall)
from app import main  # noqa: E402
from app.db.models import AuditEntry, Meta, Node, Server  # noqa: E402
from app.engine import agent as agent_engine  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402
from app.jobs import registry  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024
SECRET_NAME = "Aurora-Keep"         # a sold server's name: must never cross the wall
OTHER_NAME = "Borealis-Hold"


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    def __init__(self):
        self.calls, self.running, self.named = [], set(), {}
        self.power_error = None
        self.down = False

    async def call(self, method, path, *, timeout=60, **kw):
        self.calls.append((method, path, kw.get("json")))
        if self.down:
            raise EngineError("node n1 at http://10.9.8.7:8443 is not answering", 503)
        if path == "/v1/system":
            return {"node": "n1", "ram_bytes": 32 * GB * 1048576, "memory_mode": "hard",
                    "kernel": "6.8.0", "pools": {"supported": True, "kernel": False,
                                                 "kernel_why": "counts",
                                                 "active": sorted(self.running),
                                                 "running_mb": {"house": 1, "commercial": 2}}}
        if path == "/v1/stats":
            return {"servers": {sid: {"running": True, "state": "running", "online": 2,
                                      "max": 20, "cpu": 12.5, "started": 1.0}
                                for sid in self.running}}
        if path == "/v1/ports":
            return {"ports": [{"port": 8123, "by": "dynmap-app", "server": None}]
                    + [{"port": port, "by": name, "server": sid}
                       for sid, (name, port) in self.named.items() if sid in self.running]}
        if path.endswith("/console"):
            return {"lines": ["[12:00:00] [Server thread/INFO]: Done (1.0s)!"], "seq": 1}
        if path.endswith("/power"):
            if self.power_error is not None:
                raise self.power_error
            return {}
        return {}


def drive(node_id, agent):
    drv = AgentEngine.__new__(AgentEngine)
    drv.node_id, drv.url, drv.header = node_id, "http://10.9.8.7:8443", "Bearer x"
    drv._call = agent.call
    return drv


async def customer(email):
    async with db.session() as s:
        row = await auth.add_customer(s, email=email, password=PW)
        await s.flush()
        handle = row.username
    return await auth.find_user(handle)


async def sold_server(agent, who, name, mb=4 * GB):
    room = await allowances.grant(customer_id=who["id"], node_id="n1", memory_mb=mb)
    sid = await engine.create_server(name=name, port=1, memory_mb=mb, node="n1",
                                     kind="customer", mc_version="1.21.1", loader="paper",
                                     allowance={"id": room["id"], "user_id": who["id"]})
    async with db.session() as s:
        row = await s.get(Server, sid)
        row.status = "stopped"
        agent.named[sid] = (name, row.port)
    return sid


def socket_for(path, door, cookie):
    sent = []
    scope = {"type": "websocket", "path": path, "raw_path": path.encode(),
             "query_string": b"", "scheme": "ws", "subprotocols": [],
             "server": (HOSTS[door], 80), "client": ("203.0.113.9", 4000),
             "headers": [(b"host", HOSTS[door].encode()), (b"cookie", cookie.encode()),
                         (b"origin", f"http://{HOSTS[door]}".encode())]}

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)
    return WebSocket(scope, receive, send), sent


async def wall_log():
    async with db.session() as s:
        return list((await s.execute(select(AuditEntry).where(
            AuditEntry.action == "denied.wall").order_by(AuditEntry.id))).scalars().all())


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fleetgroups.reset_for_tests()
    async with db.session() as s:
        s.add(Node(id="n1", name="n1", fqdn="n1.test", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    agent = FakeAgent()
    engine.configure("agent", drivers={"n1": drive("n1", agent)})
    await pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    member = await auth.create_user(username="mel", password=PW, role="operator",
                                    scope={"all": True}, must_change=False)
    fenced = await auth.create_user(username="fen", password=PW, role="operator",
                                    scope={"servers": []}, permissions=["server.create"],
                                    must_change=False)
    ann, ben = await customer("ann@example.org"), await customer("ben@example.org")
    house = await engine.create_server(name="House-One", port=25510, memory_mb=2 * GB,
                                       node="n1", mc_version="1.21.1", loader="paper")
    agent.named[house] = ("House-One", 25510)
    sa = await sold_server(agent, ann, SECRET_NAME)
    sb = await sold_server(agent, ben, OTHER_NAME)
    ann, ben = await auth.find_user(ann["username"]), await auth.find_user(ben["username"])

    # --- 1. the rule itself ------------------------------------------------------------
    grid = {(door, who, sid): await wall.allows(door, user, sid)
            for door in surfaces.ALL
            for who, user in (("ann", ann), ("ben", ben), ("chief", owner), ("nobody", None))
            for sid in (sa, sb, house, "no-such-server")}
    check("at the console a server is there only if it is sold and the caller's own",
          [k for k, v in grid.items() if k[0] == "console" and v]
          == [("console", "ann", sa), ("console", "ben", sb)],
          [k for k, v in grid.items() if k[0] == "console" and v])
    check("at every other address a sold server is not there, whoever asks; everything "
          "else is, except at support, where without a customer's grant nothing is",
          all(v == (sid not in (sa, sb) and door != "support")
              for (door, _who, sid), v in grid.items() if door != "console"))
    check("an account with no id, or no account, owns nothing",
          not await wall.allows("console", {"username": "x"}, sa)
          and not await wall.allows("console", {"id": None}, sa)
          and not await wall.allows("console", None, sa))
    check("which servers are sold is read from the row, not from anything passed in",
          await wall.sold_ids() == {sa, sb} and await wall.sold_ids("n1") == {sa, sb}
          and await wall.sold_ids("elsewhere") == set() and await wall.is_sold(sa)
          and not await wall.is_sold(house) and not await wall.is_sold("")
          and await wall.owned_ids(ann["id"]) == [sa] and await wall.owned_ids(None) == [])
    listed = {side: {s["server_id"] for s in await engine.list_servers(side)}
              for side in ("house", "sold", "all")}
    check("the engine lists the house's servers unless asked for the other side by name",
          {s["server_id"] for s in await engine.list_servers()} == {house}
          and listed == {"house": {house}, "sold": {sa, sb}, "all": {house, sa, sb}}, listed)
    check("between two of the house's servers a name is a name; across the wall, and "
          "between two customers, there is only 'another server'",
          wall.label("A", "personal", "personal") == "A"
          and {wall.label("A", k, v) for k, v in (("customer", "personal"),
                                                   ("personal", "customer"),
                                                   ("customer", "customer"))}
          == {wall.SOMEBODY})

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, door, cookie=None, body=None, **headers):
            heads = {"host": HOSTS[door], **headers}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads, json=body)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {"text": r.text}

        main._open_state.update(open=True, at=time.monotonic())
        chief = await sign_in(owner, "panel")
        mel = await sign_in(member, "panel")
        fen = await sign_in(fenced, "panel")
        a, b = await sign_in(ann, "console"), await sign_in(ben, "console")

        # Every route the app has that names a server in its path.
        server_routes = sorted({
            (m, r.path) for r in main.app.routes
            if getattr(r, "path", "").startswith("/api/instances/{")
            for m in (getattr(r, "methods", None) or {"GET"}) - {"HEAD", "OPTIONS"}})

        def concrete(path, sid):
            first = path.index("}")
            path = "/api/instances/" + sid + path[first + 1:]
            while "{" in path:
                i = path.index("{")
                path = path[:i] + "x" + path[path.index("}", i) + 1:]
            return path

        async def sweep(door, cookie, sid, routes=None):
            """{(method, path): (status, body)} for every server route."""
            got = {}
            for method, path in routes or server_routes:
                got[method, path] = await call(method, concrete(path, sid), door, cookie,
                                               None if method == "GET" else {})
            return got

        # --- 2. the panel: a sold server is not there -------------------------------
        check("the app has over a hundred routes that name a server",
              len(server_routes) > 100, len(server_routes))
        before = len(await wall_log())
        got = await sweep("panel", chief, sa)
        check("as the owner at the panel, every one of them is 'not found' for a sold "
              f"server ({len(got)} routes)",
              all(v == (404, {"detail": "Not found."}) for v in got.values()),
              [(k, v) for k, v in got.items() if v != (404, {"detail": "Not found."})][:4])
        check("...the same answer as for a server that does not exist, on a route that "
              "would say more for one that does",
              got["GET", "/api/instances/{server_id}/access"]
              == (404, {"detail": "Not found."}))
        log = (await wall_log())[before:]
        # (A route that is not at the panel at all, such as the support
        # address's card of a server, is "not found" before the wall.)
        panel_routes = [k for k in got if "panel" in policy.doors_of(k[0], concrete(k[1], sa))]
        check("...and each try is in the log", len(log) == len(panel_routes)
              and {e.actor for e in log} == {"chief"} and not any(e.ok for e in log))
        calls = len(agent.calls)
        got = await sweep("panel", mel, sb)
        check("an operator with every server in scope fares the same, and the machine "
              "is never asked", all(v[0] == 404 for v in got.values())
              and len(agent.calls) == calls)
        made = await access.create_token(owner, name="script",
                                         permissions=["server.view", "console.read"])
        bearer = {"authorization": "Bearer " + made["token"]}
        st = [(await call("GET", f"/api/instances/{sid}/stats", "panel", None, None,
                          **bearer))[0] for sid in (sa, house)]
        check("an API token is behind the same wall", st[0] == 404 and st[1] != 404, st)
        before = len(await wall_log())
        st = [(await call("GET", f"/api/instances/{house}{tail}", "panel", chief))[0]
              for tail in ("", "/stats", "/console", "/access")]
        check("the house's own servers answer at the panel as they always did",
              404 not in st and 403 not in st and len(await wall_log()) == before, st)
        sock, sent = socket_for(f"/api/instances/{sa}/console/ws", "panel", chief)
        check("the live console's socket is behind the wall too",
              await main._socket_user(sock, sa) is None
              and sent and sent[-1].get("code") == 4404, sent)
        sock, sent = socket_for(f"/api/instances/{house}/console/ws", "panel", chief)
        check("...and opens for the house's own server",
              (await main._socket_user(sock, house) or {}).get("username") == "chief", sent)

        # --- 3. the panel: nothing mentions one ---------------------------------------
        agent.running = {house, sa, sb}
        agent_engine._stats.clear()
        status, body = await call("GET", "/api/instances", "panel", chief)
        check("the fleet lists the house's servers and no sold one",
              status == 200 and [i["server_id"] for i in body["items"]] == [house], body)
        seen_ids = []
        from app import history
        real_fleet = history.fleet

        async def spy(ids, hours=24, **kw):
            seen_ids.append(list(ids))
            return await real_fleet(ids, hours, **kw)
        history.fleet = spy
        status, _ = await call("GET", "/api/fleet/history", "panel", chief)
        history.fleet = real_fleet
        check("the fleet's history is summed over the house's servers only",
              status == 200 and seen_ids == [[house]], seen_ids)
        status, body = await call("POST", "/api/fleet/groups", "panel", chief,
                                  {"name": "Rack one"})
        rack = body["group"]["id"]
        status, body = await call("POST", "/api/fleet/assign", "panel", chief,
                                  {"server_ids": [house, sa, "ghost"], "group_id": rack})
        check("a sold server cannot be hung on a rack, nor an id that is nobody's",
              status == 200 and body["assign"] == {house: rack}
              and fleetgroups._load()["assign"] == {house: rack}, body)
        status, body = await call("POST", "/api/fleet/groups/plan", "panel", chief,
                                  {"groups": [{"name": "Plan", "server_ids": [sb]}]})
        check("...by a suggested layout either",
              sb not in json.dumps(fleetgroups._load()["assign"]), fleetgroups._load()["assign"])
        status, body = await call("POST", "/api/fleet/seen", "panel", chief, {"items": [
            {"server_id": house, "name": "House-One", "running": True},
            {"server_id": sa, "name": "guess", "running": True}], "full": False})
        check("what a browser says it saw is kept for the servers the account can see",
              status == 200 and set(body["servers"]) == {house}
              and sa not in fleetgroups._load()["activity"], body)
        status, body = await call("POST", "/api/fleet/seen", "panel", fen, {"items": []})
        check("...and handed back only for those: an account with no server in scope "
              "gets no names", status == 200 and body["servers"] == {}, body)
        status, body = await call("POST", "/api/admin/status-page", "panel", chief,
                                  {"enabled": True, "servers": [house, sa]})
        check("a sold server cannot be put on the public status page",
              status == 400 and "No such server" in body.get("detail", ""), body)
        async with db.session() as s:      # as if an older version had stored one
            s.add(Meta(key=statuspage.KEY, value={"enabled": True, "servers": [sa, house],
                                                  "show_players": True}))
        statuspage._cache.update(at=0.0, view=None)
        view = await statuspage.public_view()
        check("...and one stored there anyway is not shown",
              view and [s["name"] for s in view["servers"]] == ["House-One"], view)
        for who in ("mel", ann["username"]):
            status, body = await call("POST", f"/api/admin/users/{who}/servers/{sa}", "panel",
                                      chief, {"permissions": ["server.view", "files.read"]})
            check(f"nobody is given rights on a sold server from the panel ({who[:3]})",
                  status == 404, body)
        r = None
        try:
            await access.set_grant(ann["username"], house, ["server.view"])
        except auth.AuthError as e:
            r = e.status
        check("...and a customer is given none on one of the house's", r == 404, r)
        status, body = await call("GET", "/api/admin/users", "panel", chief)
        check("the panel's accounts are the house's: no customer among them",
              status == 200 and {u["username"] for u in body["items"]} == {"chief", "mel", "fen"})
        status, body = await call("GET", "/api/admin/nodes/n1/system", "panel", chief)
        check("the machine's report at the panel says nothing of what is sold",
              status == 200 and body.get("kernel") == "6.8.0" and "pools" not in body, body)

        # A server named in a request's body gets the guard's questions too.
        pack = {"mod_id": 1, "file_id": 2}
        codes = {
            "sold": (await call("POST", "/api/install/modpack", "panel", chief,
                                {**pack, "server_id": sa}))[0],
            "ghost": (await call("POST", "/api/install/modpack", "panel", chief,
                                 {**pack, "server_id": "ghost"}))[0],
            "out of scope": (await call("POST", "/api/install/modpack", "panel", fen,
                                        {**pack, "server_id": house}))[0],
        }
        jobs_before = len(await registry.list())
        check("a pack is not installed over a sold server, nor over one outside the "
              "account's scope, by naming it in the request's body",
              codes["sold"] == 404 and codes["out of scope"] == 404
              and len(await registry.list()) == jobs_before, codes)

        # Jobs the house's own machinery runs on a sold server.
        stray = registry.create("backup", f"Scheduled backup of {SECRET_NAME}",
                                server_id=sa, server_name=SECRET_NAME)
        registry.start(stray, lambda j: asyncio.sleep(0))
        own = registry.create("backup", "Scheduled backup of House-One", server_id=house,
                              server_name="House-One")
        registry.start(own, lambda j: asyncio.sleep(0))
        await asyncio.sleep(0.2)
        status, body = await call("GET", "/api/jobs", "panel", chief)
        ids = [j["id"] for j in body["items"]]
        check("a job on a sold server is not in the panel's Activity, whoever started it",
              status == 200 and own.id in ids and stray.id not in ids
              and SECRET_NAME not in json.dumps(body)
              and (await call("GET", f"/api/jobs/{stray.id}", "panel", chief))[0] == 404
              and (await call("GET", f"/api/jobs/{own.id}", "panel", chief))[0] == 200, ids)

        # What the node reports.
        got_events = []

        async def listen():
            async for chunk in fleetbus.stream(lambda sid: True):
                got_events.append(chunk.decode())
        listener = asyncio.create_task(listen())
        await asyncio.sleep(0.05)
        real_node = agent_api._node

        async def as_node(_header):
            async with db.session() as s:
                return await s.get(Node, "n1")
        agent_api._node = as_node
        try:
            await agent_api.agent_events({"events": [
                {"type": "stats", "servers": {house: {"running": True, "cpu": 1},
                                              sa: {"running": True, "cpu": 2},
                                              sb: {"running": True, "cpu": 3}}},
                {"type": "status", "server": sa, "state": "running"},
                {"type": "crash", "server": sa, "code": 1},
                {"type": "crash", "server": house, "code": 1},
                {"type": "port_changed", "server": sb, "port": 25519},
            ]}, authorization="x")
            fleetbus.publish({"type": "power", "server": sb, "action": "stop"}, sold=True)
            await asyncio.sleep(0.1)
            login = {"username": f"chief.{sa[:8]}", "password": PW}
            try:
                await agent_api.agent_sftp_auth(login, authorization="x")
                sftp_sold = 200
            except Exception as e:      # noqa: BLE001
                sftp_sold = getattr(e, "status_code", 0)
            try:
                ok = await agent_api.agent_sftp_auth(
                    {"username": f"chief.{house[:8]}", "password": PW}, authorization="x")
                sftp_house = ok.get("server")
            except Exception as e:      # noqa: BLE001
                sftp_house = getattr(e, "status_code", 0)
        finally:
            agent_api._node = real_node
            listener.cancel()
        stream = "".join(got_events)
        check("the panel's live stream hears about the house's servers and never a sold one",
              house in stream and "crash" in stream and sa not in stream and sb not in stream,
              stream[-400:])
        check("the node's numbers are still kept for a sold server, for its own customer",
              agent_api.LIVE.get(sa, {}).get("cpu") == 2)
        async with db.session() as s:
            check("a node's word does not move a sold server off its port",
                  (await s.get(Server, sb)).port == agent.named[sb][1])
        async with db.session() as s:
            crashes = {e.target: e.door for e in (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "agent.crash"))).scalars().all()}
        status, body = await call("GET", "/api/admin/audit?limit=500", "panel", chief)
        shown = json.dumps(body)
        check("a sold server's crash is written where its customer's doings are, and the "
              "panel's log shows neither it nor the server",
              crashes == {sa: "console", house: "panel"} or crashes == {sa: "console", house: ""}
              and status == 200, crashes)
        check("...while the house's own crash is in that log",
              sa not in shown and sb not in shown and SECRET_NAME not in shown
              and house in shown, shown[:300])
        check("no house account logs in to a sold server's files over SFTP",
              sftp_sold == 403 and sftp_house == house, (sftp_sold, sftp_house))

        # Ports: that one is held, and nothing about by whom.
        async with db.session() as s:
            pa, pb = (await s.get(Server, sa)).port, (await s.get(Server, sb)).port
        seen_house, seen_ann = await ports.taken(house), await ports.taken(sa)
        check("looking from a house server, a sold server's port is held by 'another server'",
              seen_house.get(pa) == wall.SOMEBODY and seen_house.get(pb) == wall.SOMEBODY
              and SECRET_NAME not in json.dumps(seen_house), seen_house)
        check("looking from a customer's server, so is everybody else's: the house's and "
              "the other customer's alike",
              seen_ann.get(25510) == wall.SOMEBODY and seen_ann.get(pb) == wall.SOMEBODY
              and "House" not in json.dumps(seen_ann) and OTHER_NAME not in json.dumps(seen_ann),
              seen_ann)
        voice = await voicechat.taken_ports(house)
        check("voice chat's own list of held ports says the same",
              voice.get(pa) == wall.SOMEBODY and SECRET_NAME not in json.dumps(voice)
              and "House-One" in json.dumps(voice), voice)
        held = await engine.host_ports(house)
        by = {p["port"]: (p["by"], p["server"]) for p in held}
        check("what the machine says holds each port is passed on with sold servers unnamed",
              by.get(pa) == (wall.SOMEBODY, None) and by.get(pb) == (wall.SOMEBODY, None)
              and by.get(8123) == ("dynmap-app", None), by)
        by = {p["port"]: (p["by"], p["server"]) for p in await engine.host_ports(sa)}
        check("...and to a customer's server, every other server unnamed",
              by.get(25510) == (wall.SOMEBODY, None) and by.get(pb) == (wall.SOMEBODY, None)
              and by.get(pa) == (SECRET_NAME, sa), by)
        by = {p["port"]: p["by"] for p in await engine.node_host_ports("n1")}
        check("...and for a new server's form, where nobody in particular is asking",
              by.get(pa) == wall.SOMEBODY and by.get(25510) == "House-One", by)

        # Every list-like route at the panel, as the owner: no sold server's id or
        # name, and no customer's address, anywhere in what comes back.
        skip = ("/api/fleet/events", "/api/healthz")
        plain = sorted({r.path for r in main.app.routes
                        if getattr(r, "path", "").startswith("/api")
                        and "{" not in r.path and "GET" in (getattr(r, "methods", None) or ())
                        and r.path not in skip})
        leaks, asked = [], 0
        for path in plain:
            try:
                r = await asyncio.wait_for(http.get(path, headers={
                    "host": HOSTS["panel"], "cookie": chief}), 20)
            except asyncio.TimeoutError:
                leaks.append(f"{path}: no answer")
                continue
            asked += 1
            for needle in (sa, sb, SECRET_NAME, OTHER_NAME, "ann@example.org",
                           ann["username"]):
                if needle in r.text:
                    leaks.append(f"{path}: {needle}")
        check(f"none of the panel's {asked} plain GET routes mentions a sold server or its "
              "customer, even to the owner", asked > 40 and not leaks, leaks[:6])

        # --- 4. the console: only your own ------------------------------------------------
        # The server routes the console shares with the panel: pinned one by one
        # in test_surfaces.py; here, what each of them answers.
        SHARED = {(m, p) for m, p in server_routes
                  if "console" in policy.doors_of(m, concrete(p, "s"))}
        check("the console shares 61 of a server's routes with the panel", len(SHARED) == 61,
              len(SHARED))
        calls = len(agent.calls)
        for label, sid in (("another customer's server", sb), ("one of the house's", house),
                           ("a server that does not exist", "no-such-server")):
            got = await sweep("console", a, sid)
            check(f"at the console, {label} is 'not found' on every route",
                  all(v == (404, {"detail": "Not found."}) for v in got.values()),
                  [(k, v) for k, v in got.items() if v[0] != 404][:4])
        check("...and the machine was never asked about any of them",
              len(agent.calls) == calls)
        others = [r for r in server_routes if r not in SHARED]
        got = await sweep("console", a, sa, others)
        check(f"on a customer's OWN server, every route but those is 'not found' "
              f"({len(others)} routes): no resize, no delete, no machine link",
              all(v[0] == 404 for v in got.values()),
              [(k, v[0]) for k, v in got.items() if v[0] != 404][:4])
        check("signed out, the console's server routes ask for a sign-in and nothing else",
              {(await call(m, concrete(p, sa), "console"))[0] for m, p in SHARED} == {401})

        agent_engine._stats.clear()
        status, body = await call("GET", f"/api/instances/{sa}/stats", "console", a)
        check("a customer reads their own server's numbers",
              status == 200 and body.get("running") is True and body.get("online") == 2, body)
        status, body = await call("GET", f"/api/instances/{sa}/console", "console", a)
        check("...and its console", status == 200 and "Done" in "".join(body.get("lines", [])),
              body)
        status, body = await call("GET", f"/api/instances/{sa}/console/socket", "console", a)
        check("...live, over the console's own address, and may type",
              status == 200 and body.get("available") and body.get("may_type")
              and body.get("path") == f"/api/instances/{sa}/console/ws" and not body.get("url"),
              body)
        sock, sent = socket_for(f"/api/instances/{sa}/console/ws", "console", a)
        mine = await main._socket_user(sock, sa)
        sock2, sent2 = socket_for(f"/api/instances/{sb}/console/ws", "console", a)
        sock3, sent3 = socket_for(f"/api/instances/{house}/console/ws", "console", a)
        check("the live socket opens for their own server and for no other",
              (mine or {}).get("username") == ann["username"]
              and await main._socket_user(sock2, sb) is None
              and await main._socket_user(sock3, house) is None
              and sent2[-1].get("code") == 4404 and sent3[-1].get("code") == 4404,
              (sent, sent2, sent3))
        status, body = await call("POST", f"/api/instances/{sa}/command", "console", a,
                                  {"command": "say hello"})
        check("a command reaches their own server",
              status == 200 and ("POST", f"/v1/servers/{sa}/command", {"command": "say hello"})
              in agent.calls, (status, body))
        agent.running.discard(sa)
        agent_engine._stats.clear()
        status, body = await call("POST", f"/api/instances/{sa}/action/start_server",
                                  "console", a, {})
        check("they start it, and are told that it started and nothing else: not the "
              "machine's Java, not its folders",
              status == 200 and body == {"ok": True, "action": "start_server"}
              and ("POST", f"/v1/servers/{sa}/power", {"action": "start"}) in agent.calls,
              (status, body))
        status, body = await call("POST", f"/api/instances/{sa}/action/switch_server",
                                  "console", a, {})
        check("'switch', which stops whichever server holds the port, is not a "
              "customer's to ask", status == 400, (status, body))
        asked_power = [c for c in agent.calls if c[1].endswith("/power")]
        status, body = await call("POST", f"/api/instances/{sa}/action/start_server?confirm=true",
                                  "console", a, {})
        check("...nor is 'start anyway'",
              all("confirm" not in (c[2] or {})
                  for c in agent.calls if c[1].endswith("/power")) and asked_power, body)

        # What the console hears when something goes wrong.
        agent.power_error = EngineError(
            "The sold servers running on this machine hold 12 GB of the 16 GB set aside "
            "for them, and this one needs 6 GB. It was not started.", 409,
            {"pool": {"pool": "commercial", "pool_mb": 16384, "running_mb": 12288,
                      "server_mb": 6144, "may_confirm": False}})
        status, body = await call("POST", f"/api/instances/{sa}/action/start_server",
                                  "console", a, {})
        check("a start the pool refuses is told as 'on our side': no sums of what is sold",
              status == 409 and set(body) == {"detail", "error"} and "GB" not in body["detail"]
              and "pool" not in json.dumps(body).lower().replace("unavailable", ""), body)
        agent.power_error = EngineError(
            "This server cannot be started just now: the machine it is on is not ready "
            "for it. That is on our side, not yours.", 409,
            {"closed_network": {"closed": False, "why": "the firewall table for sold "
                                "servers is not loaded on this machine (run `sudo sh "
                                "deploy/net/install.sh` on it once)"}})
        status, body = await call("POST", f"/api/instances/{sa}/action/start_server",
                                  "console", a, {})
        check("a start refused because the machine's wall is not up is 'on our side' too: "
              "the reason is the owner's, not the customer's",
              status == 409 and set(body) == {"detail", "error"}
              and not re.search(r"firewall|install|sudo|closed_network|table",
                                json.dumps(body), re.I), body)
        agent.power_error = EngineError(
            "Port 25510 is in use by House-One, which is running.", 409,
            {"conflict": {"server": house, "name": "House-One", "port": 25510}})
        status, body = await call("POST", f"/api/instances/{sa}/action/start_server",
                                  "console", a, {})
        check("...and a port conflict without the name of the server in the way",
              status == 409 and "House" not in json.dumps(body) and house not in json.dumps(body),
              body)
        agent.power_error = EngineError(
            "could not write /DATA/AppData/blessforge/agent/servers/x/eula.txt on "
            "http://10.9.8.7:8443/v1 (10.9.8.7:8443)", 409)
        status, body = await call("POST", f"/api/instances/{sa}/action/start_server",
                                  "console", a, {})
        check("a refusal keeps its words, minus anything that is an address or a folder",
              status == 409 and "10.9.8.7" not in body["detail"] and "/DATA" not in body["detail"]
              and "could not write" in body["detail"], body)
        agent.power_error = None
        agent.down = True
        agent_engine._stats.clear()
        status, body = await call("GET", f"/api/instances/{sa}/stats", "console", a)
        text = json.dumps(body)
        check("a machine that is not answering is 'something went wrong on our side': not "
              "its name, not its address",
              status >= 500 and body.get("error") == "unavailable" and "n1" not in text
              and "10.9.8.7" not in text and "node" not in text, (status, body))
        status, body = await call("GET", f"/api/instances/{house}/stats", "panel", chief)
        check("...while the panel still hears which machine, as it needs to",
              status >= 500 and "n1" in json.dumps(body), (status, body))
        agent.down = False
        agent_engine._stats.clear()

        # The console's own view of a server.
        agent.running.add(sa)
        status, body = await call("GET", f"/api/console/servers/{sa}", "console", a)
        srv = body.get("server", {})
        check("the console's own view of a server: what the customer chose, what it is "
              "doing, and what they may do",
              status == 200 and srv.get("name") == SECRET_NAME and srv.get("state") == "running"
              and srv.get("online") == 2 and srv.get("memory_mb") == 4 * GB
              and "console.command" in srv.get("may", []) and "tune.apply" not in srv["may"]
              and "server.delete" not in srv["may"], body)
        check("...and nothing about the machine",
              not {"node", "path", "limits", "pool", "owner_id"} & set(srv)
              and "n1" not in json.dumps(body), sorted(srv))
        check("somebody else's, and the house's, are not there",
              [(await call("GET", f"/api/console/servers/{sid}", "console", a))[0]
               for sid in (sb, house, "ghost")] == [404, 404, 404])
        status, body = await call("GET", "/api/console/overview", "console", b)
        check("the other customer's overview has their server and not a word of anybody else's",
              status == 200 and [s["server_id"] for s in body["servers"]] == [sb]
              and SECRET_NAME not in json.dumps(body) and "House" not in json.dumps(body), body)
        log = await wall_log()
        at_console = [e for e in log if e.actor == ann["username"]]
        status, body = await call("GET", "/api/admin/audit?limit=500", "panel", chief)
        check("a customer's tries at the wall are logged at the console's door, which the "
              "panel's log does not show",
              at_console and {e.door for e in at_console} == {"console"}
              and ann["username"] not in json.dumps(body), len(at_console))

        # --- 5. the panel's own lists at the console ------------------------------------
        catalogue = {"/api/browse/mods", "/api/browse/plugins", "/api/plugins/meta",
                     "/api/plugins/starter", "/api/players/lookup", "/api/schedules/preview"}
        st = {p: (await call("GET", p, "console", a))[0] for p in plain
              if not p.startswith(("/api/auth/", "/api/account/", "/api/console/"))
              and p not in catalogue}
        check("none of the panel's lists exists at the console",
              set(st.values()) == {404}, sorted((v, k) for k, v in st.items() if v != 404)[:6])

    engine.configure("mock")
    failed = out.count(False)
    print(f"\n{len(out) - failed}/{len(out)} checks passed ({_dbtest.label()})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_()))
