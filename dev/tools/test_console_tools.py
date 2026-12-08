#!/usr/bin/env python3
"""A customer's tools for their own server at the console (app/selfserve.py):
files, settings, players, mods and plugins, backups, schedules, the world,
the version it runs, its name and what happened to it.

What must hold:

  * every one of those routes answers for the caller's own sold server and
    is "not found" for anybody else's, before any work is done;
  * a server we stopped after a report is left exactly as it is: no file is
    read, changed or handed out; a server that is not being paid for can be
    looked at and downloaded from, and changes nothing;
  * the plan holds: backups kept are capped by its slots (none for a plan
    without), a backup or restore by hand, a version change and a world
    reset are counted per hour, catalogue searches and player look-ups per
    account, two uploads at a time;
  * an upload is the request's own body, counted as it passes, refused past
    the limit and into world folders, and never held whole in the process;
  * nothing at the console sizes the heap, opens a port or makes a server:
    a version change works the heap out from the plan, as a new server does;
  * a schedule step cannot point at itself, at a step of its own chain, or
    at another server's schedule; a scheduled backup on a sold server waits
    an hour after the last;
  * the activity log is the server's own: what its owner did at the
    console, what its schedules and its machine did, and nothing staff did
    at the panel, in words, without machine addresses or folders.

SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_console_tools.py
"""
import asyncio
import datetime as dt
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
os.environ["GAME_PORT_RANGE"] = "25500-25520"
os.environ.pop("REDIS_URL", None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import (allowances, auth, db, engine, files, fleetgroups, players,  # noqa: E402
                 pools, provision, schedules, selfserve, throttle, worldbackups)
from app import main  # noqa: E402
from app.db.models import AuditEntry, Node, Schedule, Server  # noqa: E402
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.mock import MockEngine  # noqa: E402
from app.jobs import registry  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    """Only for making the sold servers' rows the way a real machine does."""

    async def call(self, method, path, *, timeout=60, **kw):
        if path == "/v1/system":
            return {"node": "n1", "ram_bytes": 32 * GB * 1048576, "memory_mode": "hard",
                    "kernel": "6.8.0", "pools": {"supported": True, "kernel": False,
                                                 "kernel_why": "counts", "active": [],
                                                 "running_mb": {}}}
        if path == "/v1/stats":
            return {"servers": {}}
        if path == "/v1/ports":
            return {"ports": []}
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


async def sold_server(who, name, mb=4 * GB):
    room = await allowances.grant(customer_id=who["id"], node_id="n1", memory_mb=mb)
    sid = await engine.create_server(name=name, port=1, memory_mb=mb, node="n1",
                                     kind="customer", mc_version="1.21.1", loader="paper",
                                     allowance={"id": room["id"], "user_id": who["id"]})
    async with db.session() as s:
        (await s.get(Server, sid)).status = "stopped"
    return sid


async def set_row(sid, **fields):
    async with db.session() as s:
        row = await s.get(Server, sid)
        for k, v in fields.items():
            setattr(row, k, v)


async def wait_job(job_id, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        snap = await registry.snapshot(job_id)
        if snap and snap.get("status") in ("done", "failed", "cancelled"):
            return snap
        await asyncio.sleep(0.05)
    return await registry.snapshot(job_id)


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fleetgroups.reset_for_tests()
    async with db.session() as s:
        s.add(Node(id="n1", name="n1", fqdn="n1.test", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    engine.configure("agent", drivers={"n1": drive("n1", FakeAgent())})
    await pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    ann, ben = await customer("ann@example.org"), await customer("ben@example.org")
    sa = await sold_server(ann, "Aurora")
    sb = await sold_server(ben, "Borealis")
    sc = await sold_server(ann, "Cirrus")
    house = "house-one"

    # From here the machine is a stand-in with real files, for the same servers.
    mock = MockEngine(seed=False, node="n1")
    for sid, name in ((sa, "Aurora"), (sb, "Borealis"), (sc, "Cirrus"), (house, "House")):
        await mock.create_server(name=name, port=25501, memory_mb=4 * GB,
                                 mc_version="1.21.1", loader="paper", server_id=sid)
        mock.servers[sid]["kind"] = "personal" if sid == house else "customer"
        mock._put(sid, ".", "server.properties", b"motd=hello\nmax-players=20\n")
        mock._put(sid, "config", "paper-global.yml", b"a: 1\n")
        mock._put(sid, "world", "level.dat", b"\x00" * 64)
    engine.configure("agent", drivers={"n1": mock})
    for sid in (sa, sb, sc):
        engine.remember(sid, "n1")
    ann, ben = await auth.find_user(ann["username"]), await auth.find_user(ben["username"])

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{main.surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, cookie, body=None, door="console", content=None,
                       **headers):
            heads = {"host": HOSTS[door], "cookie": cookie, **headers}
            if content is not None:
                r = await http.request(method, path, headers=heads, content=content)
            else:
                r = await http.request(method, path, headers=heads, json=body)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {"text": r.text}

        main._open_state.update(open=True, at=time.monotonic())
        a, b = await sign_in(ann, "console"), await sign_in(ben, "console")
        chief = await sign_in(owner, "panel")

        # --- 1. the routes, on your own and on anybody else's -----------------------------
        reads = [("GET", "files?path=."), ("GET", "files/read?path=server.properties"),
                 ("GET", "files/download?path=server.properties"), ("GET", "configs"),
                 ("GET", "properties"), ("GET", "players"), ("GET", "schedules"),
                 ("GET", "worldbackups"), ("GET", "worldbackups/settings"),
                 ("GET", "mods/installed"), ("GET", "worlds"), ("GET", "files/usage")]
        got = {p: (await call(m, f"/api/instances/{sa}/{p}", a))[0] for m, p in reads}
        check("a customer reads their own server's files, settings, players, schedules, "
              "backups, mods and world", set(got.values()) == {200},
              {k: v for k, v in got.items() if v != 200})
        writes = [("POST", "files/write", {"path": "notes.txt", "content": "hi"}),
                  ("POST", "files/create", {"parent": ".", "name": "extra", "directory": True}),
                  ("POST", "properties", {"updates": {"motd": "Mine"}}),
                  ("POST", "schedules", {"action": "say", "cron": "0 * * * *",
                                         "payload": {"message": "hello"}})]
        for sid, cookie, label in ((sb, a, "another customer's server"),
                                   (house, a, "one of the house's"),
                                   ("ghost", a, "a server that does not exist")):
            got = [(await call(m, f"/api/instances/{sid}/{p}", cookie))
                   for m, p in reads] + \
                  [(await call(m, f"/api/instances/{sid}/{p}", cookie, body))
                   for m, p, body in writes]
            check(f"...and {label} is 'not found' on every one of them",
                  all(g == (404, {"detail": "Not found."}) for g in got),
                  [g for g in got if g[0] != 404][:3])
        console_own = [("POST", "name", {"name": "X"}), ("GET", "activity", None),
                       ("POST", "worlds/reset", {"parts": ["all"]}),
                       ("POST", "version", {"loader": "fabric", "minecraft": "1.21.1"})]
        got = [await call(m, f"/api/console/servers/{sid}/{p}", a, body)
               for sid in (sb, house, "ghost") for m, p, body in console_own]
        check("the console's own server routes are 'not found' for any server not theirs",
              all(g[0] == 404 for g in got), [g for g in got if g[0] != 404][:3])
        check("...and the house panel's world reset, heap and port are not at the console",
              [(await call("POST", f"/api/instances/{sa}/{p}", a, body))[0] for p, body in (
                  ("worlds/reset", {"parts": ["all"]}), ("memory", {"total_mb": 8192}),
                  ("port", {"port": 25600}), ("files/transfer", {"path": "x"}),
                  ("client-scan", {}))] == [404] * 5)

        status, body = await call("POST", f"/api/instances/{sa}/files/write", a,
                                  {"path": "notes.txt", "content": "hello"})
        check("a customer writes a file on their own server", status == 200, body)
        status, body = await call("GET", f"/api/instances/{sa}/files/read?path=notes.txt", a)
        check("...and reads it back", status == 200 and "hello" in json.dumps(body), body)
        check("...with no undo copy kept by the console's process (its disk is memory)",
              not (await call("GET", f"/api/instances/{sa}/files?path=.", a))[1]
              .get("snapshot"))
        status, body = await call("GET", f"/api/instances/{sa}/files/read?path=../{sb}/x", a)
        check("a path out of the server folder is refused, not followed", status == 400, body)

        # --- 2. uploads -----------------------------------------------------------------
        status, body = await call("POST", f"/api/instances/{sa}/files/upload-stream"
                                  "?folder=plugins&name=a.jar", a, content=b"PK" + b"x" * 5000,
                                  **{"content-type": "application/octet-stream"})
        check("an upload is the request's body, written as it comes",
              status == 200 and body.get("bytes") == 5002 and body.get("path") == "plugins/a.jar",
              body)
        status, body = await call("POST", f"/api/instances/{sa}/files/upload-stream"
                                  "?folder=world&name=x.dat", a, content=b"x",
                                  **{"content-type": "application/octet-stream"})
        check("...not into a world folder", status == 400 and "world" in body.get("detail", ""),
              body)
        status, body = await call("POST", f"/api/instances/{sa}/files/upload-stream"
                                  "?folder=.&name=..%2F..%2Fescape", a, content=b"x",
                                  **{"content-type": "application/octet-stream"})
        check("...nor under a name that climbs out", status == 400, body)
        status, _ = await call("POST", f"/api/instances/{sa}/files/upload-stream"
                               "?folder=.&name=big.zip", a, content=b"x",
                               **{"content-type": "application/octet-stream",
                                  "content-length": str(files.MAX_UPLOAD_BYTES + 1)})
        check("...and a body declared past the limit is refused before a byte is read",
              status == 413)
        seen = []

        async def chunks():
            for _ in range(4):
                seen.append(1)
                yield b"y" * 1000
        try:
            await files.upload_direct(sa, ".", "big.bin", chunks(), limit=2500)
            stopped = False
        except files.FileError as e:
            stopped = "limit" in str(e)
        check("...or past it while it streams: counted as it passes, and cut off there",
              stopped and len(seen) == 3, len(seen))
        status, body = await call("POST", f"/api/instances/{sa}/files/upload-stream"
                                  "?folder=.&name=empty.txt", a, content=b"",
                                  **{"content-type": "application/octet-stream"})
        check("an empty upload is refused", status == 400, body)
        async with selfserve.Uploading(ann["username"]) as one, \
                selfserve.Uploading(ann["username"]) as two:
            status, body = await call("POST", f"/api/instances/{sa}/files/upload-stream"
                                      "?folder=.&name=third.txt", a, content=b"z",
                                      **{"content-type": "application/octet-stream"})
        check("two uploads at a time per account; a third waits", one and two and status == 429,
              (status, body))
        async with selfserve.Uploading(ann["username"]):
            pass
        check("...and the count goes back down", selfserve._uploading.get(ann["username"], 0) == 0)

        status, body = await call("POST", f"/api/instances/{sa}/files/create", a,
                                  {"parent": ".", "name": "extra", "directory": True})
        check("a customer makes a folder", status == 200, body)
        status, body = await call("POST", f"/api/instances/{sa}/files/compress", a,
                                  {"paths": ["config", "notes.txt"], "name": "mine"})
        check("files are packed into a zip on the machine", status == 200
              and body.get("path") == "mine.zip", body)
        status, body = await call("POST", f"/api/instances/{sa}/files/move", a,
                                  {"paths": ["mine.zip"], "dest": "extra"})
        check("...and moved into another folder", status == 200
              and body.get("moved") == ["extra/mine.zip"], body)
        status, body = await call("POST", f"/api/instances/{sa}/files/move", a,
                                  {"paths": ["extra"], "dest": "extra/inner"})
        check("...not into itself", status == 400, body)
        status, body = await call("POST", f"/api/instances/{sa}/files/move", a,
                                  {"paths": ["world"], "dest": "extra"})
        check("...and the world is not moved without the override", status == 400, body)
        status, body = await call("POST", f"/api/instances/{sa}/files/compress", a,
                                  {"paths": "notes.txt", "name": 5})
        check("wrong-typed fields are a 400, not a 500", status == 400, body)

        # --- 3. players: one line of text --------------------------------------------------
        sent = []
        real_command = engine.send_command

        async def spy(server_id, command):
            sent.append(command)
            return {}
        engine.send_command = spy
        mock.stats[sa] = {**mock.stats[sa], "running": True, "state": "running"}
        try:
            await players.kick(sa, "Steve", reason="bye\nop Mallory")
        except Exception:       # noqa: BLE001 -- only what was sent matters here
            pass
        engine.send_command = real_command
        mock.stats[sa] = {**mock.stats[sa], "running": False, "state": "stopped"}
        check("a reason typed with a line break is sent as one line: no second command",
              sent and all("\n" not in c for c in sent) and len(sent) == 1, sent)

        # --- 4. backups: the plan's slots ----------------------------------------------------
        status, body = await call("GET", f"/api/instances/{sa}/worldbackups/settings", a)
        check("a sold server's backup settings say how many its plan keeps",
              status == 200 and body.get("slots") == worldbackups.SOLD_SLOTS, body)
        status, body = await call("POST", f"/api/instances/{sa}/worldbackups/settings", a,
                                  {"keep": 50})
        check("...and keeping more than that is refused", status == 400, body)
        status, body = await call("POST", f"/api/instances/{sa}/worldbackups/settings", a,
                                  {"keep": "lots"})
        check("...and a keep that is not a number is a 400", status == 400, body)
        got = [(await call("POST", f"/api/instances/{sa}/{p}", a, body))[0] for p, body in (
            ("worldbackups/settings", {"exclude": 5}),
            ("plugins/resolve", {"project_id": {"x": 1}}))]
        check("...and so are other wrong-typed fields the console can send", got == [400, 400],
              got)
        ids = []
        for i in range(worldbackups.SOLD_SLOTS + 1):
            saved = await worldbackups.take(sa, reason=f"by hand {i}")
            ids.append(saved.get("id"))
        held = (await engine.world_backups(sa)).get("snapshots") or []
        check("taking more than the plan's slots keeps only the newest of them",
              len(held) <= worldbackups.SOLD_SLOTS, len(held))
        mock.servers[sc]["limits"] = {**mock.servers[sc].get("limits", {}), "backup_slots": 0}
        status, body = await call("POST", f"/api/instances/{sc}/worldbackups", a, {})
        check("a plan with no backups takes none", status == 409
              and body.get("detail") == worldbackups.NO_SLOTS, body)
        check("...and promises none before a risky change",
              await worldbackups.before_risky(sc, "testing") is None)
        throttle_limit = selfserve.BACKUP
        selfserve.BACKUP = throttle.Limit("console.backup.test", free=2, window=3600)
        codes = [(await call("POST", f"/api/instances/{sa}/worldbackups", a, {}))[0]
                 for _ in range(3)]
        selfserve.BACKUP = throttle_limit
        check("backups by hand are counted per server: past the hour's allowance, 429",
              codes[-1] == 429 and codes[0] != 429, codes)
        check("a scheduled backup waits an hour after the last one on a sold server",
              await worldbackups.too_soon(sa) > 0)

        # --- 5. schedules --------------------------------------------------------------------
        first = await schedules.create(sa, action="say", cron="0 * * * *",
                                       payload={"message": "one"})
        second = await schedules.create(sa, action="say", payload={
            "message": "two", "parent": first["id"]})
        theirs = await schedules.create(sb, action="say", cron="0 * * * *",
                                        payload={"message": "ben"})
        status, body = await call("PATCH", f"/api/instances/{sa}/schedules/{first['id']}", a,
                                  {"payload": {"parent": second["id"]}})
        check("a schedule step cannot follow a step of its own chain", status == 400, body)
        status, body = await call("PATCH", f"/api/instances/{sa}/schedules/{first['id']}", a,
                                  {"payload": {"parent": first["id"]}})
        check("...nor itself", status == 400, body)
        status, body = await call("POST", f"/api/instances/{sa}/schedules", a,
                                  {"action": "say", "payload": {"message": "x",
                                                                "parent": theirs["id"]}})
        check("...nor another server's schedule", status in (400, 404), body)
        status, body = await call("PATCH", f"/api/instances/{sa}/schedules/{theirs['id']}", a,
                                  {"enabled": False})
        check("another server's schedule cannot be changed through yours",
              status in (400, 404), body)
        status, body = await call("POST", f"/api/instances/{sa}/schedules", a,
                                  {"action": "say", "cron": "0 * * * *",
                                   "payload": {"message": "x", "delay": "²"}})
        check("odd numbers in a schedule are a 400, never a 500", status in (200, 400), body)
        async with db.session() as s:
            row = await s.get(Schedule, theirs["id"])
        check("...and the other server's schedule is as it was", row.enabled)

        # --- 6. the server's state --------------------------------------------------------
        await set_row(sc, suspended_at=dt.datetime.now(dt.timezone.utc))
        got = {p: (await call("GET", f"/api/instances/{sc}/{p}", a))[0]
               for p in ("files?path=.", "files/download?path=server.properties",
                         "worldbackups", "properties")}
        check("a server not paid for can still be looked at and downloaded from",
              set(got.values()) == {200}, got)
        refused = [await call("POST", f"/api/instances/{sc}/{p}", a, body) for p, body in (
            ("files/write", {"path": "x.txt", "content": "x"}), ("properties", {"updates": {}}),
            ("players/action", {"action": "op", "name": "Steve"}),
            ("schedules", {"action": "say", "cron": "0 * * * *", "payload": {"message": "x"}}),
            ("mods/delete", {"files": ["x.jar"]}))]
        check("...and changes nothing", all(r == (409, {"detail": selfserve.READ_ONLY,
                                                        "error": "read_only"})
                                            for r in refused), refused[:2])
        check("...nor is renamed, reset or changed to another version",
              [(await call("POST", f"/api/console/servers/{sc}/{p}", a, body))[0]
               for p, body in (("name", {"name": "New"}), ("worlds/reset", {"parts": ["all"]}),
                               ("version", {"loader": "paper", "minecraft": "1.20.4"}))]
              == [409, 409, 409])
        await set_row(sc, suspended_at=None, held_at=dt.datetime.now(dt.timezone.utc),
                      held_why="a report")
        got = [await call(m, f"/api/instances/{sc}/{p}", a) for m, p in (
            ("GET", "files?path=."), ("GET", "files/download?path=server.properties"),
            ("GET", "worldbackups"), ("POST", "worldbackups"))]
        check("a server we stopped after a report is left alone: not even read",
              all(g[0] == 409 and g[1].get("error") == "stopped_by_us" for g in got), got[:2])
        status, body = await call("GET", f"/api/console/servers/{sc}/activity", a)
        check("...though its owner still sees what happened to it", status == 200, body)
        await set_row(sc, held_at=None, held_why="")

        # --- 7. rename --------------------------------------------------------------------
        status, body = await call("POST", f"/api/console/servers/{sa}/name", a,
                                  {"name": "  Aurora   Keep "})
        check("a customer renames their own server", status == 200
              and body == {"name": "Aurora Keep"}, body)
        async with db.session() as s:
            check("...and the record says so", (await s.get(Server, sa)).name == "Aurora Keep")
        bad = [(await call("POST", f"/api/console/servers/{sa}/name", a, {"name": n}))[0]
               for n in ("", "   ", "x" * 61, "bell\x07", 5, None, ["x"])]
        check("an empty, long, control-character or wrong-typed name is refused",
              bad == [400] * 7, bad)
        status, body = await call("POST", f"/api/console/servers/{sa}/name", a,
                                  {"name": "Aurora\nKeep"})
        check("...and a line break in one runs together as a space",
              status == 200 and body == {"name": "Aurora Keep"}, body)

        # --- 8. a version change ----------------------------------------------------------
        status, body = await call("POST", f"/api/console/servers/{sa}/version", a,
                                  {"loader": "paper", "minecraft": "1.21.1"})
        check("changing to what it already runs is refused", status == 409, body)
        status, body = await call("POST", f"/api/console/servers/{sa}/version", a,
                                  {"loader": "paper", "minecraft": "1.20.4"})
        check("an older Minecraft than the world is refused unless asked for by name",
              status == 409 and body.get("error") == "older", body)
        status, body = await call("POST", f"/api/console/servers/{sa}/version", a,
                                  {"loader": "nonsense", "minecraft": "1.21.1"})
        check("...and a kind of server that cannot be made here is a 400", status == 400, body)
        mock.stats[sa] = {**mock.stats[sa], "running": True, "state": "running"}
        status, body = await call("POST", f"/api/console/servers/{sa}/version", a,
                                  {"loader": "fabric", "minecraft": "1.21.1"})
        mock.stats[sa] = {**mock.stats[sa], "running": False, "state": "stopped"}
        check("...and a running server is stopped first", status == 409, body)

        installed = []

        async def fake_install(job, server_id, *, family, mc_version, loader_version=""):
            installed.append((server_id, family, mc_version))
            await engine.update_server(server_id, {"executable": "fabric-server.jar",
                                                   "execution_command": "java -Xmx2G -jar "
                                                   "fabric-server.jar nogui"})
            return {"ok": True, "loader_version": "0.16.0", "repairs": []}
        real_install = provision.install_loader
        provision.install_loader = fake_install
        memory_before = mock.servers[sa]["memory_mb"]
        status, body = await call("POST", f"/api/console/servers/{sa}/version", a,
                                  {"loader": "fabric", "minecraft": "1.21.1"})
        snap = await wait_job(body.get("job_id")) if status == 200 else {}
        provision.install_loader = real_install
        check("a stopped server changes to another loader in place, as a job",
              status == 200 and (snap or {}).get("status") == "done"
              and installed == [(sa, "fabric", "1.21.1")], (status, body, snap))
        async with db.session() as s:
            row = await s.get(Server, sa)
        check("...its record says what it runs now", (row.template, row.mc_version)
              == ("fabric", "1.21.1"), (row.template, row.mc_version))
        check("...its memory is still the plan's, and its heap fits inside it",
              mock.servers[sa]["memory_mb"] == memory_before
              and "-Xmx" in mock.servers[sa]["execution_command"]
              and "-Xmx2G" not in mock.servers[sa]["execution_command"],
              (mock.servers[sa]["memory_mb"], mock.servers[sa]["execution_command"]))
        status, job = await call("GET", f"/api/console/jobs/{body.get('job_id')}", a)
        check("...and the job is the customer's to follow, without its log",
              status == 200 and "log" not in job, job)
        status, _ = await call("GET", f"/api/console/jobs/{body.get('job_id')}", b)
        check("...and nobody else's", status == 404)
        limit = selfserve.VERSION
        selfserve.VERSION = throttle.Limit("console.version.test", free=1, window=3600)
        await throttle.attempt(selfserve.VERSION, ann["username"])
        status, body = await call("POST", f"/api/console/servers/{sa}/version", a,
                                  {"loader": "paper", "minecraft": "1.21.4"})
        selfserve.VERSION = limit
        check("version changes are counted per account", status == 429, body)

        # --- 9. world reset ---------------------------------------------------------------
        bad = [(await call("POST", f"/api/console/servers/{sa}/worlds/reset", a, body))[0]
               for body in ({"parts": []}, {"parts": "all"}, {"parts": [5]},
                            {"parts": ["all"] * 11}, {"parts": ["all"], "seed": "a\nb"})]
        check("a world reset needs a short list of parts and a one-line seed",
              bad == [400] * 5, bad)
        status, body = await call("POST", f"/api/console/servers/{sa}/worlds/reset", a,
                                  {"parts": ["all"], "new_seed": True})
        snap = await wait_job(body.get("job_id")) if status == 200 else {}
        check("a customer resets their own world, as a job they can follow",
              status == 200 and (snap or {}).get("account") == ann["username"]
              and (snap or {}).get("door") == "console", (status, body))
        limit = selfserve.WORLD
        selfserve.WORLD = throttle.Limit("console.world.test", free=1, window=3600)
        await throttle.attempt(selfserve.WORLD, sa)
        status, _ = await call("POST", f"/api/console/servers/{sa}/worlds/reset", a,
                               {"parts": ["all"]})
        selfserve.WORLD = limit
        check("...counted per server", status == 429)

        # --- 10. catalogue and look-ups ---------------------------------------------------
        async def fake_profile(name, online_mode=True):
            return {"name": name, "uuid": "0" * 32}
        real_profile = players.resolve_profile
        players.resolve_profile = fake_profile
        limit = selfserve.LOOKUP
        selfserve.LOOKUP = throttle.Limit("console.lookup.test", free=2, window=600)
        codes = [(await call("GET", "/api/players/lookup?name=Steve", a))[0] for _ in range(3)]
        other = (await call("GET", "/api/players/lookup?name=Steve", b))[0]
        selfserve.LOOKUP = limit
        players.resolve_profile = real_profile
        check("player look-ups are counted per account", codes == [200, 200, 429]
              and other == 200, (codes, other))
        status, body = await call("GET", "/api/schedules/preview?cron=0%20*%20*%20*%20*", a)
        check("the cron preview is at the console", status == 200 and body.get("next"), body)

        # --- 11. activity -----------------------------------------------------------------
        await auth.audit(actor="chief", action="files.write", server_id=sa,
                         detail="staff note", door="panel")
        await auth.audit(actor="node:n1", action="agent.crash", server_id=sa,
                         detail="crashed at /srv/blessforge/servers/x on 10.9.8.7:8443")
        await auth.audit(actor="schedule", action="schedule.run", server_id=sa,
                         detail="Say hello")
        await auth.audit(actor=ann["username"], action="files.write", server_id=sb,
                         detail="elsewhere", door="console")
        status, body = await call("GET", f"/api/console/servers/{sa}/activity", a)
        items = body.get("items") or []
        text = json.dumps(items)
        check("the activity log has the owner's own changes, in words",
              status == 200 and any(i["who"] == "you" and i["what"] for i in items), items[:3])
        check("...and what its schedules and its machine did",
              {"schedule", "server"} <= {i["who"] for i in items}, {i["who"] for i in items})
        check("...but nothing staff did at the panel, and nothing of another server",
              "staff note" not in text and "elsewhere" not in text and "chief" not in text)
        check("...and no machine address or folder",
              "10.9.8.7" not in text and "/srv/" not in text, text[:300])
        older = (await call("GET", f"/api/console/servers/{sa}/activity?before="
                            f"{items[-1]['at'] if items else 0}", a))[1].get("items")
        check("...a page at a time", isinstance(older, list))
        status, _ = await call("GET", f"/api/console/servers/{sa}/activity", chief, door="panel")
        check("the activity route is the console's alone", status == 404)

        # --- 12. the overview says what the plan holds ------------------------------------
        status, body = await call("GET", "/api/console/overview", a)
        mine = {s["server_id"]: s for s in body.get("servers", [])}
        check("the console's list of servers says what each plan keeps besides memory",
              status == 200 and mine.get(sa, {}).get("plan", {}).get("backup_slots")
              == worldbackups.SOLD_SLOTS, mine.get(sa))
        check("...and nothing about the machine", "n1" not in json.dumps(body)
              and "/srv/" not in json.dumps(body))

    engine.configure("mock")
    failed = out.count(False)
    print(f"\n{len(out) - failed}/{len(out)} checks passed ({_dbtest.label()})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_()))
