#!/usr/bin/env python3
"""The RAM pools on a real kernel: systemd, cgroup v2, Docker, memory really used.

Everything else about the pools is checked offline against stand-ins
(test_pools.py, test_agent_node.py, test_pool_units.py). Stand-ins cannot say
whether systemd runs the unit when the agent's file changes, whether Docker
takes the agent's locked-down container with a cgroup parent, or whether
Linux, pushed, squeezes the house and leaves a sold server alone. This does,
with the agent's own code doing the agent's part:

  1. the installer's units are in place and the agent can see the groups;
  2. a split the agent takes reaches the kernel by itself, in seconds, and a
     second and third change do too;
  3. servers started through the agent's start path land in their pool's
     group, as locked down as ever;
  4. the house's servers together want more than the house pool: the kernel
     holds the house to its ceiling, and the sold servers keep every byte;
  5. a ceiling taken off behind the agent's back is noticed at once, and put
     back by the unit;
  6. no split again: both ceilings come off.

Needs, already done by whoever runs it (the "RAM pools, live" job in
.github/workflows/tests.yml):

    sudo sh deploy/pools/install.sh --state DIR     (DIR writable by this user)
    sudo sh deploy/net/install.sh                   (it starts sold servers: agent/soldnet.py)
    docker build --build-arg JAVA=21 -t ghcr.io/chargeyxd/blessforge-runtime:java21 agent/images

    python3 dev/tools/live_pools.py --state DIR

It makes six small containers (bf-...) and removes them. Never run it on a
machine whose servers matter: it sets that machine's split.
"""
import argparse
import asyncio
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from agent import containers, pools as P  # noqa: E402
from agent.config import AgentConfig  # noqa: E402
from agent.containers import RuntimeError_  # noqa: E402
from agent.servers import Supervisor  # noqa: E402

MIB = 1048576
CG = pathlib.Path("/sys/fs/cgroup")
out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


def group(pool):
    return CG / P.PARENT_SLICE / P.SLICES[pool]


def read(path):
    try:
        return pathlib.Path(path).read_text().strip()
    except OSError:
        return None


def events(pool):
    """memory.events of a pool's group: {"max": n, "oom": n, "oom_kill": n, ...}."""
    return {k: int(v) for k, v in (ln.split() for ln in (read(group(pool) / "memory.events")
                                                          or "").splitlines())}


def sh(*argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=60)


async def until(pred, seconds=30.0, every=0.1):
    """Seconds it took for pred() to hold, or None if it never did."""
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        if pred():
            return time.monotonic() - start
        await asyncio.sleep(every)
    return None


class Events:
    def emit(self, *a, **k):
        pass


def hog(mb):
    """A server that takes `mb` MB and keeps it: a file in its /tmp, which is
    memory (a tmpfs) charged to its container like any other."""
    return (f'sh -c "dd if=/dev/zero of=/tmp/fill bs=1M count={mb} 2>/dev/null '
            '&& echo filled || echo short; exec sleep 900"')


async def main(state: pathlib.Path) -> int:
    key = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    base = state.parent
    cfg = AgentConfig(
        node_id="live-pools", token_id="t", token="t", panel_url="http://127.0.0.1:9",
        panel_public_key=key, servers_root=base / "servers", state_dir=state,
        game_bind_ip="127.0.0.1", tmp_size_mb=400, max_concurrent_boots=8,
        # The folder each container writes into belongs to whoever runs this.
        container_uid=os.getuid(), container_gid=os.getgid())
    sup = Supervisor(cfg, containers.DockerRuntime(cfg), Events())
    sup.load()
    ids = {n: f"11111111-0000-0000-0000-0000000000{n.replace('h', 'a')}"
           for n in ("h1", "h2", "c1", "c2", "c3")}

    def held(sid, word="filled"):
        return any(ln.strip() == word for ln in sup.servers[sid].console.lines)

    async def inspect(sid):
        async with containers._docker_client(cfg, 10) as c:
            r = await c.get(f"/containers/{sup.runtime.container(sid)}/json")
            return r.json() if r.status_code == 200 else {}

    async def start(sid, **kw):
        try:
            await sup.power(sid, "start", **kw)
            return None
        except RuntimeError_ as e:
            return e

    try:
        # ----------------------------------------------------------------------------------
        section("1. what is on this machine")
        info = await sup.runtime.cgroup_info()
        print(f"      docker: {info}; kernel {os.uname().release}; "
              f"{sh('systemctl', '--version').stdout.splitlines()[0]}")
        check("Docker says how it arranges cgroups: systemd, on cgroup v2",
              info == {"driver": "systemd", "version": "2"}, info)
        check("the installer's units are in place and watching",
              sh("systemctl", "is-active", "blessforge-pools.path").stdout.strip() == "active"
              and sh("systemctl", "is-active", "blessforge-pools.timer").stdout.strip()
              == "active"
              and sh("systemctl", "is-enabled", "blessforge-pools.service").stdout.strip()
              == "enabled", sh("systemctl", "status", "blessforge-pools.path").stdout[-400:])
        await sup.refresh_cgroups(force=True)
        check("the agent sees both groups, and (no split yet) says the kernel holds nothing",
              sup.pools.groups_exist() and sup.kernel_verify() is False
              and "no split" in sup.pools.kernel_why, sup.pools.kernel_why)
        check("with no split neither group has a ceiling",
              read(group("house") / "memory.max") == "max"
              and read(group("commercial") / "memory.max") == "max",
              sh("/usr/local/sbin/blessforge-pools", "show").stdout)

        # ----------------------------------------------------------------------------------
        section("2. a split the agent takes reaches the kernel by itself")
        split = {"configured": True, "house_mb": 320, "commercial_mb": 600,
                 "house_cpu_weight": 100, "commercial_cpu_weight": 200}
        sup.pools.set(split)
        took = await until(sup.kernel_verify, 30)
        check("the agent writes the split; the kernel holds it seconds later, with nobody "
              "running anything (the timer would take minutes)",
              took is not None and took < 20,
              f"{took} {sup.pools.kernel_why} "
              + sh("systemctl", "status", "blessforge-pools.service").stdout[-600:])
        print(f"      took {took:.2f}s" if took is not None else "      never")
        check("the ceilings are the split's, to the byte; sold servers weigh double on a "
              "busy CPU; neither side may swap",
              read(group("house") / "memory.max") == str(320 * MIB)
              and read(group("commercial") / "memory.max") == str(600 * MIB)
              and read(group("house") / "cpu.weight") == "100"
              and read(group("commercial") / "cpu.weight") == "200"
              and read(group("house") / "memory.swap.max") in ("0", None)
              and read(group("commercial") / "memory.swap.max") in ("0", None),
              sh("/usr/local/sbin/blessforge-pools", "show").stdout)
        sup.pools.set({**split, "house_mb": 300})
        took = await until(sup.kernel_verify, 30)
        check("a second change follows the same way (the file is replaced, not edited: the "
              "watch has to survive that)",
              took is not None and took < 20
              and read(group("house") / "memory.max") == str(300 * MIB),
              f"{took} {sup.pools.kernel_why}")
        print(f"      took {took:.2f}s" if took is not None else "      never")
        # Fifteen changes back to back. (systemd's default start limit refused
        # the sixth start in ten seconds and switched the watch off for good.)
        for mb in range(301, 316):
            sup.pools.set({**split, "house_mb": mb})
        sup.pools.set({**split, "house_mb": 300})
        took = await until(sup.kernel_verify, 30)
        await asyncio.sleep(1)
        check("a burst of changes ends with the last one in the kernel, and the watch is "
              "still alive",
              took is not None and took < 20
              and read(group("house") / "memory.max") == str(300 * MIB)
              and sh("systemctl", "is-active", "blessforge-pools.path").stdout.strip()
              == "active"
              and sh("systemctl", "is-failed", "blessforge-pools.service").stdout.strip()
              != "failed",
              f"{took} {sup.pools.kernel_why} "
              + sh("systemctl", "status", "blessforge-pools.path",
                   "blessforge-pools.service").stdout[-800:])
        ran = sh("systemctl", "show", "blessforge-pools.service", "-p", "Result",
                 "-p", "ExecMainStatus").stdout.split()
        check("the unit that did it ran clean, under its lock-down",
              ran == ["Result=success", "ExecMainStatus=0"], ran)

        # ----------------------------------------------------------------------------------
        section("3. servers started by the agent land in their pool's group")
        for n, port, pool, fill in (("c1", 30601, "commercial", 150), ("h1", 30602, "house", 200),
                                    ("h2", 30603, "house", 200), ("c2", 30604, "commercial", 150),
                                    ("c3", 30605, "commercial", 10)):
            sup.put(ids[n], {"name": n, "port": port, "java_major": 21, "memory_mb": 256,
                             "pool": pool, "execution_command": hog(fill)})
        refused = [await start(ids["c1"]), await start(ids["h1"])]
        up = await until(lambda: held(ids["c1"]) and held(ids["h1"]), 120)
        check("a sold server and one of the house's start, and each takes the memory it "
              "wants", refused == [None, None] and up is not None,
              f"{refused} {list(sup.servers[ids['c1']].console.lines)[-5:]} "
              f"{list(sup.servers[ids['h1']].console.lines)[-5:]}")
        seen = {n: await inspect(ids[n]) for n in ("c1", "h1")}
        where = {n: read(f"/proc/{seen[n].get('State', {}).get('Pid')}/cgroup") or ""
                 for n in seen}
        check("each container is under its own pool's group, by the kernel's account",
              f"/{P.PARENT_SLICE}/{P.SLICES['commercial']}/docker-" in where["c1"]
              and f"/{P.PARENT_SLICE}/{P.SLICES['house']}/docker-" in where["h1"], where)
        hc = seen["h1"].get("HostConfig", {})
        check("...and is as locked down as before: not privileged, no capabilities, a "
              "read-only root, its own memory limit",
              hc.get("Privileged") is False and hc.get("CapDrop") == ["ALL"]
              and not hc.get("CapAdd") and hc.get("ReadonlyRootfs") is True
              and hc.get("Memory") == 256 * MIB and hc.get("MemorySwap") == 256 * MIB
              and hc.get("CgroupParent") == P.SLICES["house"],
              {k: hc.get(k) for k in ("Privileged", "CapDrop", "ReadonlyRootfs", "Memory",
                                      "CgroupParent")})
        check("with its house server inside the house's group, the agent says the kernel "
              "is holding the pools", sup.kernel_verify() is True, sup.pools.kernel_why)
        used = {p: int(read(group(p) / "memory.current") or 0) // MIB
                for p in ("house", "commercial")}
        check("each group's memory is what its server took",
              200 <= used["house"] < 300 and 150 <= used["commercial"] < 256, used)

        # ----------------------------------------------------------------------------------
        section("4. the house wants more than its pool: only the house is squeezed")
        before = {p: events(p) for p in ("house", "commercial")}
        e = await start(ids["h2"])
        check("a second house server would pass the house pool: refused, and offered as "
              "`start anyway` because the kernel holds the pools",
              e is not None and e.status == 409 and e.extra.get("pool", {}).get("pool")
              == "house" and e.extra["pool"]["may_confirm"] is True, repr(e))
        e = await start(ids["h2"], confirm=True)
        check("...confirmed, it starts", e is None, repr(e))
        peak, deadline = 0, time.monotonic() + 90
        while time.monotonic() < deadline:
            peak = max(peak, int(read(group("house") / "memory.current") or 0))
            now = events("house")
            squeezed = (now.get("oom_kill", 0) > before["house"].get("oom_kill", 0)
                        or now.get("max", 0) > before["house"].get("max", 0))
            if squeezed and (held(ids["h2"]) or held(ids["h2"], "short") or any(
                    sup.servers[ids[n]].running is None for n in ("h1", "h2"))):
                break
            await asyncio.sleep(0.05)
        after = {p: events(p) for p in ("house", "commercial")}
        gone = [n for n in ("h1", "h2") if sup.servers[ids[n]].running is None]
        print(f"      house events {before['house']} -> {after['house']}; peak "
              f"{peak // MIB} MB; stopped by the kernel: {gone or 'none (held at the ceiling)'}")
        check("the two house servers wanted 400 MB of a 300 MB pool: the kernel held the "
              "house to its ceiling",
              (after["house"].get("oom_kill", 0) > before["house"].get("oom_kill", 0)
               or after["house"].get("max", 0) > before["house"].get("max", 0))
              and peak <= 300 * MIB, f"{before['house']} {after['house']} peak {peak}")
        check("the sold server was not touched: still running, every byte still its own, "
              "nothing killed on its side",
              sup.servers[ids["c1"]].running is not None
              and after["commercial"].get("oom_kill", 0) == before["commercial"].get("oom_kill", 0)
              and int(read(group("commercial") / "memory.current") or 0) >= 150 * MIB,
              f"{after['commercial']} {read(group('commercial') / 'memory.current')}")
        e = await start(ids["c2"])
        up = await until(lambda: held(ids["c2"]), 120)
        check("...and a second sold server starts and takes its memory while the house is "
              "at its ceiling: what is sold is there whatever the house does",
              e is None and up is not None
              and int(read(group("commercial") / "memory.current") or 0) >= 300 * MIB
              and events("commercial").get("oom_kill", 0)
              == before["commercial"].get("oom_kill", 0),
              f"{e!r} {list(sup.servers[ids['c2']].console.lines)[-5:]}")
        e1, e2 = await start(ids["c3"]), await start(ids["c3"], confirm=True)
        check("a third would pass what is set aside for sold servers: refused, and never "
              "offered as `start anyway`",
              all(x is not None and x.status == 409
                  and x.extra["pool"]["may_confirm"] is False for x in (e1, e2)), f"{e1!r}")

        # ----------------------------------------------------------------------------------
        section("5. a ceiling taken off behind the agent's back")
        if sh("sudo", "-n", "true").returncode == 0:
            # One house server down, so there is a start past the pool to ask for.
            if sup.servers[ids["h2"]].running is not None:
                await sup.power(ids["h2"], "kill")
            await until(lambda: sup.servers[ids["h2"]].running is None, 30)
            # Straight into the kernel, past systemd: what a careless root, or
            # another tool managing cgroups, would do.
            sh("sudo", "sh", "-c", f"echo max > {group('house')}/memory.max")
            check("the agent reads the kernel, not its memory: it stops saying the pools "
                  "are held the moment they are not",
                  sup.kernel_verify() is False and "holds no limit" in sup.pools.kernel_why,
                  sup.pools.kernel_why)
            if sup.servers[ids["h1"]].running is None:      # the kernel stopped it in 4
                await start(ids["h1"])
            e = await start(ids["h2"], confirm=True)
            check("...and `start anyway` is gone with it: the confirmed start is refused",
                  e is not None and e.status == 409
                  and e.extra["pool"]["may_confirm"] is False
                  and sup.servers[ids["h2"]].running is None, repr(e))
            ran = sh("sudo", "systemctl", "start", "blessforge-pools.service")  # as the timer does
            took = await until(sup.kernel_verify, 20)
            check("the unit's next run puts the ceiling back",
                  took is not None and read(group("house") / "memory.max") == str(300 * MIB),
                  f"{ran.returncode} {ran.stderr} "
                  + sh("/usr/local/sbin/blessforge-pools", "show").stdout)
            e = await start(ids["h2"], confirm=True)
            check("...and with it the confirmed start is allowed again",
                  e is None and sup.servers[ids["h2"]].running is not None, repr(e))
        else:
            print("      (skipped: no sudo here)")

        # ----------------------------------------------------------------------------------
        section("6. no split again")
        for sid in ids.values():
            if sup.servers[sid].running is not None:
                await sup.power(sid, "kill")
        await until(lambda: all(s.running is None for s in sup.servers.values()), 30)
        sup.pools.set({"configured": False})
        took = await until(lambda: read(group("house") / "memory.max") == "max"
                           and read(group("commercial") / "memory.max") == "max", 30)
        check("taking the split away takes both ceilings off, the same way",
              took is not None and sup.kernel_verify() is False,
              sh("/usr/local/sbin/blessforge-pools", "show").stdout)
    finally:
        for sid in ids.values():
            srv = sup.servers.get(sid)
            try:
                if srv is not None and srv.running is not None:
                    await sup.power(sid, "kill")
                await sup.runtime.remove(sid)
            except Exception as e:      # noqa: BLE001 -- cleaning up; say and go on
                print(f"      cleanup of {sid}: {e}")

    failed = out.count(False)
    print(f"\n{len(out) - failed}/{len(out)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state", required=True, type=pathlib.Path,
                    help="the folder install.sh was given as --state")
    sys.exit(asyncio.run(main(ap.parse_args().state.resolve())))
