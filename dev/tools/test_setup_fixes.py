#!/usr/bin/env python3
"""The 2026-11 pass: memory that means what was typed, the heap as it really
is, servers that belong to who made them, every port assignable, worlds that
can be started over, and plugin configs.

    python dev/tools/test_setup_fixes.py
    TEST_DATABASE_URL=postgresql+asyncpg://... python dev/tools/test_setup_fixes.py

Offline: a fresh database and the in-memory engine. Each section holds down
one thing that was reported broken, in the terms it was reported in.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dev" / "tools"))

import _dbtest  # noqa: E402 -- a temp STATE_DIR and database

from app import (addresses, auth, configs, db, engine, fleetgroups, heap,  # noqa: E402
                 optimizer, ownership, ports, specs, worlds)
from app.db.models import Server, ServerUser  # noqa: E402
from app.engine.mock import MockEngine  # noqa: E402

results: list[bool] = []
JAR = b"PK" + bytes([5, 6]) + bytes(18)
HOST = {"total_ram_gb": 32.0, "available_ram_gb": 24.0, "cpu_count": 8}


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  -- {extra}" if extra else ""),
          flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


async def make(name: str, port: int, *, loader: str = "fabric", row: bool = True,
               command: str = "java -Xms1G -Xmx2G -jar server.jar nogui") -> str:
    sid = await engine.create_server(name=name, port=port, memory_mb=2816,
                                     mc_version="1.21.1", loader=loader)
    await engine.update_server(sid, {"executable": "server.jar",
                                     "execution_command": command})
    await engine.write_manifest(sid, {"schema": 1, "complete": True, "loader": loader,
                                      "minecraft": "1.21.1", "mods": []})
    if row:
        async with db.session() as s:
            s.add(Server(uuid=sid, name=name, port=port, node_id=None,
                         limits={"memory_mb": 2816}))
    return sid


async def put(sid: str, rel: str, text: str = "") -> None:
    folder, _, name = rel.rpartition("/")
    await engine.upload_file(sid, folder or ".", name, text.encode() if text else JAR)


# ================================================================== the heap, read
def test_heapstat():
    section("1. how full the heap really is (agent/heapstat.py)")
    from agent import heapstat
    mb = 1024 * 1024
    g1 = "[12.345s] GC(7) Pause Young (Normal) (G1 Evacuation Pause) 3210M->1180M(8192M) 14.2ms"
    got = heapstat.parse(g1)
    check("a G1 pause gives used, before and committed",
          got == {"heap_used": 1180 * mb, "heap_before": 3210 * mb,
                  "heap_committed": 8192 * mb}, got)
    z = heapstat.parse("[0.265s] GC(0) Garbage Collection (Warmup) 18M(28%)->8M(12%)")
    check("ZGC's shape is read too, and has no committed figure",
          z and z["heap_used"] == 8 * mb and z["heap_committed"] is None, z)
    gz = heapstat.parse("[0.257s] GC(2) Major Collection (Warmup) 20M(31%)->12M(19%) 0.020s")
    check("...and generational ZGC's", gz and gz["heap_used"] == 12 * mb, gz)
    j8 = heapstat.parse("0.250: [GC (Allocation Failure)  1635K->837K(4032K), 0.0009649 secs]")
    check("Java 8's line is the same three numbers",
          j8 and j8["heap_used"] == 837 * 1024 and j8["heap_committed"] == 4032 * 1024, j8)
    two = heapstat.parse("[1.0s] GC(1) Pause Young 900M->400M(2048M) 3ms\n"
                         "[2.0s] GC(2) Pause Young 950M->410M(2048M) 3ms\n")
    check("the newest collection is the reading", two["heap_used"] == 410 * mb)
    check("a log with no collection yet is no reading, not zero",
          heapstat.parse("[0.036s] Using G1\n") is None and heapstat.parse("") is None)

    opts21 = heapstat.jvm_options(21, "/server/.blessforge-tmp")
    check("Java 9+ gets unified logging into the scratch folder",
          len(opts21) == 1 and opts21[0].startswith(
              "-Xlog:gc:file=/server/.blessforge-tmp/gc.log:uptime:filecount=1"), opts21)
    opts8 = heapstat.jvm_options(8, "/server/.blessforge-tmp")
    check("Java 8 gets -Xloggc with rotation",
          opts8[0] == "-Xloggc:/server/.blessforge-tmp/gc.log"
          and "-XX:+UseGCLogFileRotation" in opts8, opts8)
    check("an unknown Java gets NO flag: a flag a JVM does not know stops it starting",
          heapstat.jvm_options(None, "/t") == [] and heapstat.jvm_options("x", "/t") == []
          and heapstat.jvm_options(0, "/t") == [])
    check("no option carries a space (JAVA_TOOL_OPTIONS splits on them)",
          not any(" " in o for o in opts21 + opts8))

    with tempfile.TemporaryDirectory() as tmp:
        folder = pathlib.Path(tmp)
        (folder / ".blessforge-tmp").mkdir()
        check("a server that has not collected yet has no reading",
              heapstat.read(folder, ".blessforge-tmp") is None)
        (folder / ".blessforge-tmp" / "gc.log").write_text("[0.1s] Using G1\n" + g1 + "\n")
        got = heapstat.read(folder, ".blessforge-tmp")
        check("the reading comes off the end of the log, with when it was written",
              got and got["heap_used"] == 1180 * mb and got.get("heap_at"), got)

    try:
        from agent.config import AgentConfig
        from agent.containers import container_spec
        cfg = AgentConfig(node_id="n1", token_id="t", token="t", panel_url="http://x",
                          panel_public_key="x",
                          servers_root=pathlib.PurePosixPath("/srv/blessforge/servers"),
                          game_bind_ip="10.8.0.2")
        base = {"uuid": "11111111-1111-4111-8111-111111111111", "port": 25565,
                "memory_mb": 2560,
                "execution_command": "java -Xms2G -Xmx2G -jar server.jar nogui"}
        folder = cfg.server_dir(base["uuid"])

        def tool(java):
            env = container_spec({**base, "java_major": java}, cfg, folder)["Env"]
            return next(e for e in env if e.startswith("JAVA_TOOL_OPTIONS="))
        check("the container asks a Java 21 server to log its collections",
              "-Xlog:gc:file=/server/.blessforge-tmp/gc.log" in tool(21)
              and "-Djava.io.tmpdir=/server/.blessforge-tmp" in tool(21), tool(21))
        check("...a Java 8 one the Java 8 way", "-Xloggc:/server/.blessforge-tmp/gc.log" in tool(8))
        check("...and one of unknown Java nothing but its temp folder",
              tool(None) == "JAVA_TOOL_OPTIONS=-Djava.io.tmpdir=/server/.blessforge-tmp",
              tool(None))
    except Exception as e:      # noqa: BLE001 -- said, not hidden
        check("the container spec could be built", False, repr(e))


# ============================================================ memory, both ways
async def test_memory():
    section("2. memory that means what was typed (app/heap.py)")
    plan = heap.plan_total(8192, 300, HOST)
    check("a total of 8 GB is a container of exactly 8 GB",
          plan["memory_mb"] == 8192 and plan["capped"] is True, plan)
    check("...with the heap derived inside it, and nothing left over",
          plan["heap_mb"] + plan["overhead_mb"] == 8192
          and plan["heap_mb"] == specs.heap_for_container_mb(8192, 300), plan)
    check("...and that heap is one the container can really hold",
          specs.container_memory_mb(plan["heap_mb"] / 1024, 300) <= 8192,
          specs.container_memory_mb(plan["heap_mb"] / 1024, 300))
    old = heap.plan(8192, 300, HOST)
    check("the old way is still there: an 8 GB HEAP makes the server bigger than 8",
          old["heap_mb"] == 8192 and old["memory_mb"] > 9000, old)
    try:
        heap.check_total(512, HOST)
        refused = False
    except ValueError:
        refused = True
    check("a total too small to hold any heap is refused", refused)
    try:
        heap.check_total(64 * 1024, HOST)
        refused = False
    except ValueError:
        refused = True
    check("...and so is one bigger than the machine", refused)

    sid = await make("Capped", 25570)
    real = specs.host_for
    specs.host_for = lambda *_a, **_k: _async(HOST)        # a 32 GB machine, wherever this runs
    try:
        out = await optimizer.apply(sid, {"memory_gb": 4, "flags": []})
        rec = await engine.get_server(sid)
        fit = specs.heap_for_container_mb(4096, 0)
        check("Tune's total is applied exactly",
              rec["memory_mb"] == 4096 and rec["limits"].get("memory_cap") is True,
              {k: rec[k] for k in ("memory_mb", "limits")})
        check("...and -Xmx is the heap that fits, in megabytes",
              f"-Xmx{fit}M" in rec["execution_command"] and f"-Xms{fit}M" in rec["execution_command"],
              rec["execution_command"])
        check("...and the answer says both numbers",
              out["memory"]["memory_mb"] == 4096 and out["memory"]["heap_mb"] == fit, out["memory"])
        check("the record reads as 'the total was fixed'",
              heap.describe(rec) == {"mode": "total", "memory_mb": 4096, "heap_mb": fit})

        await heap.resize(sid, 1024, by_user=False)
        rec = await engine.get_server(sid)
        check("a heap nobody typed does not move a total somebody did",
              rec["memory_mb"] == 4096 and rec["limits"]["heap_mb"] == 1024
              and rec["limits"]["memory_cap"] is True, rec["limits"])

        await optimizer.apply(sid, {"heap_gb": 6, "flags": []}, by_user=False)
        rec = await engine.get_server(sid)
        check("an automatic heap inside a fixed total is held to what fits",
              rec["memory_mb"] == 4096 and f"-Xmx{fit}M" in rec["execution_command"],
              rec["execution_command"])

        await optimizer.apply(sid, {"heap_gb": 2, "flags": []})
        rec = await engine.get_server(sid)
        check("a person typing a heap ends the cap, and the server follows the heap",
              rec["limits"]["memory_cap"] is False and rec["limits"]["heap_set_by_user"] is True
              and rec["memory_mb"] == specs.container_memory_mb(2, 0), rec["limits"])
        check("...which reads as 'the heap was fixed'", heap.describe(rec)["mode"] == "heap")

        out = await heap.set_memory(sid, 3072)
        rec = await engine.get_server(sid)
        fit3 = specs.heap_for_container_mb(3072, 0)
        check("set_memory writes the cap and the heap in one go",
              rec["memory_mb"] == 3072 and rec["limits"]["memory_cap"] is True
              and f"-Xmx{fit3}M" in rec["execution_command"], rec["execution_command"])
    finally:
        specs.host_for = real

    lower, why = heap.shrink_for_oom({"memory_mb": 8192}, 6656)
    check("an OOM kill under a cap lowers the heap a step, not the cap",
          lower == 5632 and not why, (lower, why))
    lower, why = heap.shrink_for_oom({"memory_mb": 8192}, 4096)
    check("...and stops lowering at half the total, saying the limit is the problem",
          lower is None and "raise the limit" in why, why)

    server = {"memory_mb": 7372, "limits": {"heap_mb": 6144, "heap_set_by_user": True}}
    touched = {"running": True, "mem": 7_050_000_000, "mem_percent": 91.2,
               "heap_used": 2_210_000_000, "heap_committed": 6144 * 1024 * 1024}
    r = heap.reading(server, touched)
    check("a pre-touched server reads by its heap, not by its resident set",
          r["kind"] == "heap" and r["heap_max"] == 6144 * 1024 * 1024
          and 30 < r["heap_percent"] < 40, r)
    r = heap.reading(server, {"running": True, "mem": 7_050_000_000, "mem_percent": 91.2})
    check("with no word from the JVM the reading is the process, and says so",
          r["kind"] == "process" and r["heap_used"] is None and r["heap_percent"] is None, r)
    r = heap.reading(server, {"running": False, "heap_used": 5})
    check("a stopped server has no heap reading, whatever is left in the stats",
          r["heap_used"] is None)
    r = heap.reading({"memory_mb": 4096, "limits": {}},
                     {"running": True, "heap_used": 100, "heap_committed": 1000})
    check("a heap set outside BlessForge is measured against what the JVM committed",
          r["heap_max"] == 1000 and r["heap_percent"] == 10.0, r)


async def _async(value):
    return value


# ================================================================== ownership
async def test_ownership():
    section("3. a server belongs to whoever made it (app/ownership.py)")
    await auth.bootstrap()
    doc = await fleetgroups.save_group(None, "Team A", "sakura")
    rack_a = doc["group"]["id"]
    doc = await fleetgroups.save_group(None, "Team B", "torii")
    rack_b = doc["group"]["id"]

    def rack_of(sid):
        return fleetgroups.document().get("assign", {}).get(sid)

    await auth.create_user(username="tenant", password="a long passphrase here",
                           role="operator", permissions=["server.create"],
                           scope={"racks": [rack_a]}, must_change=False)
    shown = auth.public_user(await auth.find_user("tenant"))
    check("the register sends what was given on top of the role on its own, so the "
          "editor cannot save the role's rights back as extras",
          shown["extra_permissions"] == ["server.create"]
          and "server.power" in shown["permissions"], shown["extra_permissions"])
    sid = await make("Tenant's first", 25571)
    user = await auth.find_user("tenant")
    check("THE BUG: before a claim, the creator cannot reach their own server",
          auth.in_scope(user, sid, rack_of) is False)

    got = await ownership.claim(sid, "tenant")
    user = await auth.find_user("tenant")
    check("after it, they can", auth.in_scope(user, sid, rack_of) is True, got)
    check("...it is named in their own scope, so re-racking cannot take it away",
          sid in (user["scope"].get("servers") or []))
    check("...it hangs on their one rack", rack_of(sid) == rack_a and got["rack"] == rack_a)
    async with db.session() as s:
        row = await s.get(Server, sid)
    check("...and it is recorded as owned", row.owner_id == user["id"])
    await fleetgroups.assign([sid], None)
    check("taken off the rack, it is still theirs",
          auth.in_scope(await auth.find_user("tenant"), sid, rack_of) is True)

    # A look-only account that may create: it must be able to RUN what it made.
    await auth.create_user(username="looker", password="a long passphrase here",
                           role="guest", permissions=["server.create"],
                           scope={"racks": [rack_a]}, must_change=False)
    sl = await make("Looker's own", 25579)
    got = await ownership.claim(sl, "looker")
    looker = await auth.find_user("looker")
    async with db.session() as s:          # as a signed-in session reads it
        looker["grants"] = await auth._grants_of(s, looker["id"])
    mine = auth.effective_permissions(looker, sl)
    check("a guest who made a server may start, edit and delete it",
          {"server.power", "files.write", "mods.manage", "server.delete"} <= mine
          and got.get("granted"), sorted(mine))
    check("...but only that one: on another server it is still a guest",
          "server.power" not in auth.effective_permissions(looker, sid))
    await ownership.release(sl)
    async with db.session() as s:
        left = await s.get(ServerUser, (sl, looker["id"]))
    check("deleting the server takes the maker's grant with it", left is None)

    # An engine that keeps no row of its own (the in-memory one): the claim
    # writes it, or there is nothing to own and nothing to grant on.
    bare = await make("No row yet", 25580, row=False)
    got = await ownership.claim(bare, "looker")
    async with db.session() as s:
        row = await s.get(Server, bare)
        grant = await s.get(ServerUser, (bare, looker["id"]))
    check("a server with no panel row is claimed all the same: owned, and granted",
          row is not None and row.owner_id == looker["id"] and grant is not None
          and int((row.limits or {}).get("memory_mb") or 0) == 2816, got)
    await engine.update_server(bare, {"memory_mb": 4096, "limits": {"memory_mb": 4096}})
    check("...and its memory is kept in step, for the quota",
          (await ownership.usage("looker"))["memory_mb"] >= 4096)
    await engine.delete_server(bare)
    await ownership.release(bare)

    await auth.create_user(username="twin", password="a long passphrase here",
                           role="operator", permissions=["server.create"],
                           scope={"racks": [rack_a, rack_b]}, must_change=False)
    s2 = await make("Twin one", 25572)
    got = await ownership.claim(s2, "twin")
    check("an account kept to two racks, naming neither, gets the server and no rack",
          got["scoped"] and got["rack"] is None and rack_of(s2) is None, got)
    s3 = await make("Twin two", 25573)
    got = await ownership.claim(s3, "twin", rack_id=rack_b)
    check("...and the rack it names, when it may use it", rack_of(s3) == rack_b, got)
    s4 = await make("Tenant reaching", 25574)
    got = await ownership.claim(s4, "tenant", rack_id=rack_b)
    check("a rack outside an account's scope is not one it can hang servers on",
          rack_of(s4) == rack_a, got)

    s5 = await make("Admin's", 25575)
    got = await ownership.claim(s5, "admin")
    admin = await auth.find_user("admin")
    check("an admin reaches everything already: owner recorded, scope untouched",
          got["owner"] == "admin" and not got["scoped"]
          and s5 not in (admin["scope"].get("servers") or []), got)
    got = await ownership.claim(s5, "nobody-here")
    check("a creator that is not an account is not an error", got["owner"] is None)
    got = await ownership.claim(s5, None)
    check("...and nor is no creator at all (an API without a session)", got["owner"] is None)

    # --- quotas ---------------------------------------------------------------
    await auth.update_user("tenant", scope={"racks": [rack_a], "servers": [sid, s4],
                                            "quota": {"servers": 2}})
    try:
        await ownership.check_quota("tenant", memory_mb=2048)
        refused = ""
    except ownership.QuotaExceeded as e:
        refused = str(e)
    check("an account at its server count is told before anything is made",
          "may own 2 servers" in refused, refused)
    await auth.update_user("tenant", scope={"racks": [rack_a], "servers": [sid, s4],
                                            "quota": {"memory_mb": 8192}})
    try:
        await ownership.check_quota("tenant", memory_mb=4096)
        refused = ""
    except ownership.QuotaExceeded as e:
        refused = str(e)
    check("...and at its memory, with what is left said in the refusal",
          "does not fit" in refused and "2.5 GB is left" in refused, refused)
    await ownership.check_quota("tenant", memory_mb=2048)
    check("a server that fits the quota is let through", True)
    await ownership.check_quota("admin", memory_mb=10 ** 9)
    check("an admin has no quota", True)

    await auth.update_user("tenant", scope={"racks": [rack_a], "servers": [sid]})
    kept = (await auth.find_user("tenant"))["scope"].get("quota")
    check("a client that says nothing about the quota does not lift it",
          kept == {"memory_mb": 8192}, kept)
    await auth.update_user("tenant", scope={"racks": [rack_a], "servers": [sid], "quota": {}})
    check("...and an explicit empty one clears it",
          "quota" not in (await auth.find_user("tenant"))["scope"])
    check("nonsense in a quota is not stored",
          auth._clean_scope({"quota": {"servers": "lots", "memory_mb": -5}}).get("quota") is None)

    await ownership.release(sid)
    check("a deleted server leaves nobody's scope pointing at it",
          sid not in ((await auth.find_user("tenant"))["scope"].get("servers") or []))
    summary = await ownership.summary()
    check("the register can say what each account owns",
          summary.get("twin", {}).get("servers") == 2, summary)


# ====================================================================== ports
def test_port_files():
    section("4a. one number, changed where it stands (app/ports.py)")
    geyser = ("# Geyser\nbedrock:\n  # The port Bedrock players join on\n  port: 19132\n"
              "  clone-remote-port: false\nremote:\n  address: auto\n  port: 25565\n")
    read, write = ports.BY_KEY["geyser"]["rw"]
    out = write(geyser, 19140)
    check("Geyser: the bedrock port is read, not the remote one", read(geyser) == 19132)
    check("...and only that line changes",
          out == geyser.replace("  port: 19132", "  port: 19140") and "port: 25565" in out, out)

    plasmo = '[host]\nip = "0.0.0.0"\nport = 0\n\n[host.public]\nport = 0\n\n[voice]\nmtu = 1024\n'
    read, write = ports.BY_KEY["plasmovoice"]["rw"]
    out = write(plasmo, 24500)
    check("Plasmo Voice: the [host] port, not the one in the next table",
          read(plasmo) == 0 and out.count("port = 24500") == 1 and "[host.public]\nport = 0" in out,
          out)

    dynmap = "# Dynmap\nwebserver-bindaddress: 0.0.0.0\nwebserver-port: 8123  # the map\nother: 1\n"
    read, write = ports.BY_KEY["dynmap"]["rw"]
    out = write(dynmap, 8200)
    check("Dynmap: the trailing comment survives", read(dynmap) == 8123
          and "webserver-port: 8200  # the map" in out and "other: 1" in out, out)
    check("...and 'disable-webserver: true' reads as switched off",
          ports.BY_KEY["dynmap"]["off"]("disable-webserver: true\n")
          and not ports.BY_KEY["dynmap"]["off"](dynmap))

    bluemap = "# The webserver\nenabled: true\nip: \"0.0.0.0\"\nport: 8100\n"
    read, write = ports.BY_KEY["bluemap"]["rw"]
    check("BlueMap", read(bluemap) == 8100 and "port: 8101" in write(bluemap, 8101))
    square = "settings:\n  internal-webserver:\n    port: 8080\ninternal-webserver:\n  enabled: true\n  port: 8080\n"
    read, write = ports.BY_KEY["squaremap"]["rw"]
    out = write(square, 8090)
    check("squaremap: the top-level block, not a nested one of the same name",
          read(square) == 8080 and out.endswith("  enabled: true\n  port: 8090\n")
          and "    port: 8080" in out, out)
    props = "enable-query=true\nquery.port=25565\nserver-port=25565\n"
    read, write = ports.BY_KEY["query"]["rw"]
    check("the query port, and not the game port beside it",
          read(props) == 25565 and write(props, 25600) ==
          "enable-query=true\nquery.port=25600\nserver-port=25565\n")
    check("a file with no port line is not invented into one",
          ports.BY_KEY["dynmap"]["rw"][1]("# nothing here\n", 8123) is None)

    from agent import addons as node_side
    mine = {frozenset(a["configs"]): a for a in ports.ADDONS}
    wrong = []
    for theirs in node_side.ADDONS:
        me = mine.get(frozenset(theirs["configs"]))
        if me is None or me["proto"] != theirs["proto"] or me["default"] != theirs["default"]:
            wrong.append(theirs["what"])
    check("every add-on the node publishes is one the panel can move, on the same "
          "files, protocol and default", not wrong and len(mine) == len(node_side.ADDONS),
          wrong or f"{len(mine)} vs {len(node_side.ADDONS)}")


async def test_ports():
    section("4b. every port, assignable")
    a = await make("Alpha", 25580, loader="paper")
    b = await make("Beta", 25581, loader="paper")
    for sid in (a, b):
        await put(sid, "plugins/Dynmap-3.7.jar")
        await put(sid, "plugins/dynmap/configuration.txt",
                  "webserver-bindaddress: 0.0.0.0\nwebserver-port: 8123\n")
    await put(a, "plugins/Geyser-Spigot/config.yml", "bedrock:\n  port: 19132\n")
    await put(a, "plugins/BlueMap-5.4-paper.jar")           # installed, never run
    await put(a, "server.properties", "server-port=25580\nenable-query=false\nquery.port=25580\n")

    st = await ports.status(a)
    keys = {x["key"]: x for x in st["addons"]}
    check("the game port and each add-on found are listed",
          st["game"]["port"] == 25580 and set(keys) == {"geyser", "dynmap", "bluemap"},
          sorted(keys))
    check("...each with its port, protocol and the file it came from",
          keys["dynmap"]["port"] == 8123 and keys["dynmap"]["proto"] == "tcp"
          and keys["dynmap"]["source"] == "plugins/dynmap/configuration.txt"
          and keys["geyser"]["port"] == 19132 and keys["geyser"]["proto"] == "udp")
    check("an add-on that has never run is on its default, and says it cannot be moved yet",
          keys["bluemap"]["port"] == 8100 and keys["bluemap"]["configured"] is False
          and keys["bluemap"]["editable"] is False, keys["bluemap"])
    check("query is not listed while it is switched off", "query" not in keys)

    st_b = await ports.status(b)
    clash = next(x for x in st_b["addons"] if x["key"] == "dynmap")["clash"]
    check("two servers on Dynmap's default: the second is told who has it",
          clash == "Alpha's Dynmap", clash)
    free = await ports.suggest(b, "dynmap")
    check("...and offered the next free one", free == 8124, free)
    out = await ports.set_port(b, "dynmap", auto=True)
    text = await engine.read_file(b, "plugins/dynmap/configuration.txt")
    check("'pick a free one' writes it into Dynmap's own file, and nothing else",
          out["port"] == 8124 and text == "webserver-bindaddress: 0.0.0.0\nwebserver-port: 8124\n",
          text)
    st_b = await ports.status(b)
    check("...after which nothing clashes",
          next(x for x in st_b["addons"] if x["key"] == "dynmap")["clash"] is None)

    for bad, why in ((25580, "game port"), (25581, "Beta's game port"), (8124, "Beta's Dynmap")):
        try:
            await ports.set_port(a, "geyser", bad)
            said = ""
        except ports.PortError as e:
            said = f"{e.status} {e}"
        check(f"a port that is {why} is refused, naming it",
              said.startswith("409") and str(bad) in said, said)
    for bad in (80, 70000, "abc"):
        try:
            await ports.set_port(a, "geyser", bad)
            ok = False
        except ports.PortError as e:
            ok = e.status == 400
        check(f"{bad!r} is not a port", ok)
    try:
        await ports.set_port(a, "bluemap", 8200)
        said = ""
    except ports.PortError as e:
        said = str(e)
    check("moving an add-on with no config yet says to start the server once",
          "Start the server once" in said, said)
    try:
        await ports.set_port(a, "teamspeak", 9987)
        said = ""
    except ports.PortError as e:
        said = str(e)
    check("an add-on BlessForge does not know is refused, not guessed at", "not an add-on" in said)

    await ports.set_port(a, "geyser", 19140)
    check("a typed port is written",
          (await engine.read_file(a, "plugins/Geyser-Spigot/config.yml")) == "bedrock:\n  port: 19140\n")

    await put(a, "plugins/voicechat-bukkit-2.5.26.jar")
    out = await ports.set_port(a, "voicechat", 24460)
    cfg = await engine.read_file(a, "plugins/voicechat/voicechat-server.properties")
    check("Simple Voice Chat gets its file written even before its first start",
          out["port"] == 24460 and "port=24460" in cfg, cfg)
    st = await ports.status(a)
    voice = next(x for x in st["addons"] if x["key"] == "voicechat")
    check("...and is listed with the rest", voice["port"] == 24460 and voice["proto"] == "udp")

    from app import properties
    res = await properties.set_port(a, 31000)
    check("a game port outside the automatic range is no longer called unreachable",
          not any("will not be reachable" in w or "edge forwards" in w for w in res["warnings"]),
          res["warnings"])


# ===================================================================== worlds
async def test_worlds():
    section("5. worlds that can be started over (app/worlds.py)")
    p = await make("Paper", 25590, loader="paper")
    await put(p, "server.properties", "level-name=world\nlevel-seed=12345\nserver-port=25590\n")
    for rel in ("world/level.dat", "world/region/r.0.0.mca", "world_nether/level.dat",
                "world_nether/DIM-1/region/r.0.0.mca", "world_the_end/level.dat"):
        await put(p, rel)
    info = await worlds.describe(p)
    check("a Paper server's three folders are found by name",
          info["layout"] == "split" and [(x["key"], x["path"]) for x in info["parts"]] ==
          [("overworld", "world"), ("nether", "world_nether"), ("end", "world_the_end")],
          info["parts"])
    check("...with the seed it has", info["seed"] == "12345")

    f = await make("Modded", 25591, loader="neoforge")
    for rel in ("world/level.dat", "world/DIM-1/region/r.0.0.mca", "world/DIM1/region/r.0.0.mca",
                "world/dimensions/twilightforest/twilight_forest/region/r.0.0.mca"):
        await put(f, rel)
    info_f = await worlds.describe(f)
    check("a modded server's dimensions are found inside its one folder, mods' included",
          info_f["layout"] == "single" and
          [x["path"] for x in info_f["parts"]] ==
          ["world", "world/DIM-1", "world/DIM1",
           "world/dimensions/twilightforest/twilight_forest"], info_f["parts"])

    out = await worlds.reset(p, parts=["end"], backup=False)
    left = await engine.list_dir(p, ".")
    check("resetting the End removes the End and nothing else",
          out["removed"] == ["world_the_end"] and "world_the_end" not in left
          and "world" in left and "world_nether" in left, sorted(left))
    try:
        await worlds.reset(p, parts=["nether"], seed="999", backup=False)
        said = ""
    except worlds.WorldError as e:
        said = str(e)
    check("a new seed with only the Nether is refused: it would not take effect",
          "whole new world" in said, said)
    try:
        await worlds.reset(p, parts=["moon"], backup=False)
        said = ""
    except worlds.WorldError as e:
        said = str(e)
    check("a part this server does not have is refused", "no moon" in said, said)
    try:
        await worlds.reset(p, parts=[], backup=False)
        said = ""
    except worlds.WorldError as e:
        said = str(e)
    check("...and so is nothing at all", "nothing was chosen" in said)

    out = await worlds.reset(f, parts=["dim:twilightforest/twilight_forest", "overworld"],
                             backup=False)
    check("a dimension inside a folder that is going anyway is not deleted twice",
          out["removed"] == ["world"], out["removed"])

    await engine.power(p, "start")
    out = await worlds.reset(p, parts=["all"], new_seed=True, backup=True)
    left = await engine.list_dir(p, ".")
    props = await engine.read_file(p, "server.properties")
    seed = props.split("level-seed=")[1].split("\n")[0]
    check("a whole reset of a running server stops it, backs it up, removes it all",
          out["was_running"] and out["backup"] and "world" not in left
          and "world_nether" not in left, (out, sorted(left)))
    check("...writes the new seed, and leaves every other line of the file alone",
          seed.lstrip("-").isdigit() and seed != "12345" and "server-port=25590" in props, props)
    check("...and starts it again, because it was up",
          out["started"] and (await engine.get_stats(p)).get("running") is True)
    try:
        await worlds.reset(p, parts=["all"], backup=False)
        said = ""
    except worlds.WorldError as e:
        said = str(e)
    check("a server with no world yet says so", "no world here yet" in said, said)

    bad = await make("Odd", 25592, loader="paper")
    await put(bad, "server.properties", "level-name=../../etc\n")
    try:
        await worlds.describe(bad)
        said = ""
    except worlds.WorldError as e:
        said = str(e)
    check("a level-name that is a path is never turned into one", "not a plain folder" in said)
    for seed, ok in (("hello world", True), ("x" * 65, False), ("a\nb", False)):
        try:
            worlds.clean_seed(seed)
            passed = True
        except worlds.WorldError:
            passed = False
        check(f"seed {seed[:12]!r}... is {'accepted' if ok else 'refused'}", passed == ok)


# ==================================================================== configs
async def test_configs():
    section("6. plugin configs (app/configs.py)")
    p = await make("Plugins", 25595, loader="paper")
    for rel, text in (
        ("server.properties", "motd=x\n"), ("bukkit.yml", "a: 1\n"), ("spigot.yml", "a: 1\n"),
        ("config/paper-global.yml", "a: 1\n"),
        ("plugins/Essentials/config.yml", "a: 1\n"), ("plugins/Essentials/kits.yml", "a: 1\n"),
        ("plugins/Essentials/userdata/069a79f4.yml", "a: 1\n"),
        ("plugins/Essentials/userdata/ec561538.yml", "a: 1\n"),
        ("plugins/LuckPerms/config.yml", "a: 1\n"),
        ("plugins/WorldGuard/worlds/world/config.yml", "a: 1\n"),
        ("plugins/dynmap/web/tiles/world/t.yml", "a: 1\n"),
    ):
        await put(p, rel, text)
    await put(p, "plugins/Essentials-2.21.jar")
    await put(p, "plugins/LuckPerms/luckperms-h2.mv.db")
    data = await configs.list_configs(p)
    paths = {f["path"] for f in data["files"]}
    check("THE BUG: a Paper server's plugin configs are listed",
          {"plugins/Essentials/config.yml", "plugins/Essentials/kits.yml",
           "plugins/LuckPerms/config.yml"} <= paths, sorted(paths))
    check("...with Paper's own files beside server.properties",
          {"server.properties", "bukkit.yml", "spigot.yml", "config/paper-global.yml"} <= paths)
    check("a file per player is not configuration, and is not listed",
          not any("userdata" in x for x in paths))
    check("...nor a map's tiles", not any("tiles" in x for x in paths))
    check("...nor a jar, nor a database", not any(x.endswith((".jar", ".db")) for x in paths))
    check("a plugin's per-world settings are still found, three folders down",
          "plugins/WorldGuard/worlds/world/config.yml" in paths)
    owners = {(g["kind"], g["owner"]): g["count"] for g in data["groups"]}
    check("each file is grouped under the plugin that owns it",
          owners.get(("plugin", "Essentials")) == 2 and owners.get(("plugin", "LuckPerms")) == 1
          # server.properties, bukkit.yml, spigot.yml -- and config/paper-global.yml,
          # which is Paper's own and so the server's, not a mod's.
          and owners.get(("server", "server")) == 4, owners)
    check("...and the groups come server first, then plugins, then mods",
          [g["kind"] for g in data["groups"]] == sorted(
              (g["kind"] for g in data["groups"]),
              key=["server", "plugin", "mod", "script"].index), [g["kind"] for g in data["groups"]])
    check("every file says what language it is, for the editor",
          all(f.get("language") for f in data["files"])
          and next(f for f in data["files"] if f["name"] == "bukkit.yml")["language"] == "yaml")

    for i in range(configs.MAX_PER_DIR + 30):
        await put(p, f"plugins/Shop/shops/shop-{i:03d}.yml", "a: 1\n")
    data = await configs.list_configs(p)
    shop = [f for f in data["files"] if f["path"].startswith("plugins/Shop/shops/")]
    check("a folder with more files than a config folder has is cut short, and says so",
          len(shop) == configs.MAX_PER_DIR and "plugins/Shop/shops" in data["truncated"],
          (len(shop), data["truncated"]))

    f = await make("Forge", 25596, loader="neoforge")
    await put(f, "server.properties", "level-name=world\n")
    await put(f, "world/level.dat")
    await put(f, "world/serverconfig/create-server.toml", "[x]\n")
    await put(f, "config/create-common.toml", "[x]\n")
    await put(f, "config/jei/jei-server.ini", "[x]\n")
    data = await configs.list_configs(f)
    paths = {x["path"] for x in data["files"]}
    check("a world's own serverconfig/ is listed; the world itself is not",
          "world/serverconfig/create-server.toml" in paths and "world/level.dat" not in paths,
          sorted(paths))
    for path, ok in (("world/serverconfig/create-server.toml", True),
                     ("world/level.dat", False), ("world/region/r.0.0.mca", False),
                     ("plugins/Essentials/config.yml", True), ("../etc/passwd", False),
                     ("logs/serverconfig/x.toml", False)):
        try:
            configs._guard(path)
            passed = True
        except ValueError:
            passed = False
        check(f"the editor {'opens' if ok else 'refuses'} {path}", passed == ok)
    for path, owner in (("plugins/Essentials/config.yml", "Essentials"),
                        ("plugins/WorldGuard/worlds/world/config.yml", "WorldGuard"),
                        ("config/create-common.toml", "create"),
                        ("config/jei/jei-server.ini", "jei"),
                        ("kubejs/server_scripts/a.js", "kubejs")):
        check(f"{path} belongs to {owner}", configs.guess_owner(path) == owner,
              configs.guess_owner(path))


# ================================================================== addresses
async def test_addresses():
    section("7. the address players join by (app/addresses.py)")
    for raw, want in (("play.example.net", "play.example.net"),
                      ("  203.0.113.7:30412 ", "203.0.113.7:30412"),
                      ("https://play.example.net/", "play.example.net"), ("", "")):
        check(f"{raw!r} is kept as {want!r}", addresses.clean(raw) == want, addresses.clean(raw))
    for raw in ("not a host!", "a b", "host:99999", "host:0", "-bad.example", "x/y"):
        try:
            addresses.clean(raw)
            ok = False
        except ValueError:
            ok = True
        check(f"{raw!r} is refused", ok)
    try:
        addresses.clean_host("play.example.net:25565")
        ok = False
    except ValueError:
        ok = True
    check("the panel-wide address takes no port: each server adds its own", ok)
    check("25565 is left off, any other port is shown",
          addresses.compose("mc.example.net", 25565) == "mc.example.net"
          and addresses.compose("mc.example.net", 25570) == "mc.example.net:25570"
          and addresses.compose("", 25570) == "")

    sid = await make("Addressed", 25599)
    server = await engine.get_server(sid)
    check("with nothing stated there is no address to show", await addresses.resolve(server) == "")
    await addresses.set_panel_default("MC.Example.net")
    check("the panel's address gives every server one, with its port",
          await addresses.resolve(server) == "mc.example.net:25599")
    await addresses.set_for_server(sid, "relay.example.org:41234")
    server = await engine.get_server(sid)
    check("a server's own address wins, exactly as typed",
          await addresses.resolve(server) == "relay.example.org:41234"
          and addresses.of(server) == "relay.example.org:41234")
    await addresses.set_for_server(sid, "")
    check("clearing it goes back to the panel's",
          await addresses.resolve(await engine.get_server(sid)) == "mc.example.net:25599")
    await addresses.set_panel_default("")


async def main():
    test_heapstat()
    await _dbtest.fresh()
    fleetgroups.reset_for_tests()
    await fleetgroups.load()
    mock = MockEngine(seed=False)
    engine.configure("mock", drivers={"local": mock})
    await test_memory()
    await test_ownership()
    test_port_files()
    await test_ports()
    await test_worlds()
    await test_configs()
    await test_addresses()
    await db.dispose()
    print(f"\n{sum(results)}/{len(results)} checks passed ({_dbtest.label()})")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
