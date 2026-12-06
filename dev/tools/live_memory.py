#!/usr/bin/env python3
"""A sold server's memory on a real kernel: Docker, a real limit, memory
really taken, and the kernel really killing.

Everything else about a sold server's memory is checked offline against
stand-ins (test_memory.py). Stand-ins cannot say what Docker's memory
reading really holds, whether a JVM really takes the heap the agent hands
it, or what the kernel does to a container that asks for more than it
has. This does, with the agent's own code doing the agent's part and a
small program standing for the game: it takes memory when it is told to,
on its console, and stops when it is told to stop.

  1. the wall is up (it starts sold servers: agent/soldnet.py);
  2. a sold server's container is exactly the memory that was bought, and
     the JVM inside really has the heap that fits it and the bound on its
     direct buffers -- from its command, and from outside for a script;
  3. the file cache is not the server's memory: a gigabyte of it is in
     the container's account and the agent's reading does not count it;
  4. little left: said, once. Almost none: the players are told, the
     server is stopped the way a person stops it, and started again with
     a smaller heap -- nothing is killed;
  5. memory taken in one gulp: the kernel kills it, the agent says so in
     plain words, takes the lesson and starts it again by itself;
  6. one of the house's servers is told as before and left as it was;
  7. a server that prints 64 MB without ending the line costs the agent a
     line of 32 KiB, not 64 MB;
  8. an agent restart keeps what the kills taught.

Needs, already done by whoever runs it (the "Sold servers, live" job in
.github/workflows/tests.yml):

    sudo sh deploy/net/install.sh
    docker build --build-arg JAVA=21 -t ghcr.io/chargeyxd/blessforge-runtime:java21 agent/images

    python3 dev/tools/live_memory.py --base DIR

It makes a few containers (bf-...) that between them take about 2 GB for
a minute, and removes them. One thing is not as in production: the guard
waits three minutes after a start before it acts, and here it waits three
seconds.
"""
import argparse
import asyncio
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from agent import containers, memory  # noqa: E402
from agent.config import AgentConfig  # noqa: E402
from agent.containers import RuntimeError_  # noqa: E402
from agent.servers import Supervisor  # noqa: E402

MIB = 1048576
out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


def sh(*argv, timeout=60):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


async def until(pred, seconds=30.0, every=0.2):
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        got = pred()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return time.monotonic() - start
        await asyncio.sleep(every)
    return None


class Events:
    def __init__(self):
        self.sent = []

    def emit(self, kind, server=None, **data):
        self.sent.append((kind, server, data))

    def of(self, kind, server=None):
        return [d for k, u, d in self.sent if k == kind and server in (None, u)]


# What stands for the game. It says it is up the way a Minecraft server
# does, and then does what its console is told: takes memory that cannot be
# given back (a file in /tmp, which is memory charged to the container),
# fills the file cache (which can), asks the JVM what it was given, eats
# memory until something stops it, prints one very long line, or saves and
# stops.
GAME = r'''
n=0
take() { n=$((n+1)); if dd if=/dev/zero of=/tmp/take$n bs=1M count="$1" 2>/dev/null
         then echo "took $1"; else echo "short $1"; fi; }
[ "${1:-0}" -gt 0 ] && take "$1"
echo 'Done (1.0s)! For help, type "help"'
while IFS= read -r line; do
  set -- $line
  case "${1:-}" in
    stop)  echo "saved the world"; exit 0 ;;
    say)   echo "players heard: $line" ;;
    take)  take "$2" ;;
    cache) dd if=/dev/zero of=/server/cache.bin bs=1M count="$2" 2>/dev/null
           cat /server/cache.bin >/dev/null; echo "cached $2" ;;
    java)  java -XX:+PrintFlagsFinal -version 2>/dev/null \
             | grep -E " (MaxHeapSize|MaxDirectMemorySize) " | tr -s " "
           echo "java said" ;;
    gulp)  echo "gulping"; exec perl -e 'my @a; push @a, q(a) x 1048576 while 1' ;;
    flood) echo "flooding"; head -c "$2" /dev/zero | tr '\0' x; echo; echo "flooded" ;;
  esac
done
'''


def game(fill: int = 0) -> str:
    return shlex.join(["bash", "-c", GAME, "game", str(fill)])


async def main(base: pathlib.Path) -> int:
    key = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    cfg = AgentConfig(
        node_id="live-memory", token_id="t", token="t", panel_url="http://127.0.0.1:9",
        panel_public_key=key, servers_root=base / "servers", state_dir=base / "state",
        game_bind_ip="127.0.0.1", max_concurrent_boots=8,
        # Room in /tmp for the game to take all of a 2 GB server with.
        tmp_size_mb=2300,
        # The folder each container writes into belongs to whoever runs this.
        container_uid=os.getuid(), container_gid=os.getgid())
    cfg.servers_root.mkdir(parents=True, exist_ok=True)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    events = Events()
    sup = Supervisor(cfg, containers.DockerRuntime(cfg), events)
    sup.load()
    # Production waits three minutes after a start before the guard acts.
    memory.MIN_UP = 3
    a, j, h = ("33333333-0000-0000-0000-00000000000a", "33333333-0000-0000-0000-00000000000b",
               "33333333-0000-0000-0000-0000000000f0")
    limit = 2048

    def lines(sid):
        return list(sup.servers[sid].console.lines)

    def said(sid, text, times=1):
        return sum(text in ln for ln in lines(sid)) >= times

    async def inspect(sid):
        async with containers._docker_client(cfg, 10) as c:
            r = await c.get(f"/containers/{sup.runtime.container(sid)}/json")
            return r.json() if r.status_code == 200 else {}

    async def given(sid):
        """What the container was made with: its limit and its environment."""
        got = await inspect(sid)
        env = dict(e.split("=", 1) for e in (got.get("Config") or {}).get("Env") or []
                   if "=" in e)
        return (got.get("HostConfig") or {}), env, (got.get("Config") or {}).get("Cmd")

    async def raw_usage(sid):
        """The container's memory by Docker's own account, file cache and all."""
        async with containers._docker_client(cfg, 15) as c:
            r = await c.get(f"/containers/{sup.runtime.container(sid)}/stats",
                            params={"stream": "false", "one-shot": "true"})
            return int(((r.json() or {}).get("memory_stats") or {}).get("usage") or 0) // MIB

    async def sampled(sid, times=1, every=1.0):
        """The agent's own sampler, run by hand: what is left, by its account."""
        for _ in range(times):
            await sup.sample()
            await asyncio.sleep(every)
        return sup.servers[sid].guard.left_mb

    async def start(sid):
        try:
            await sup.power(sid, "start")
            return None
        except RuntimeError_ as e:
            return e

    try:
        # ----------------------------------------------------------------------------------
        section("1. what is on this machine")
        info = await sup.runtime.cgroup_info()
        print(f"      docker: {info}; kernel {os.uname().release}")
        state = await sup.soldnet.state(force=True)
        check("the wall around sold servers is up, by the agent's own check from inside",
              state["closed"] is True, state)
        if state["closed"] is not True:
            print("      nothing below can run without it (sudo sh deploy/net/install.sh)",
                  flush=True)
            return 1
        sup.pools.set({"configured": True, "house_mb": 2048, "commercial_mb": 6144,
                       "house_cpu_weight": 100, "commercial_cpu_weight": 200})

        # ----------------------------------------------------------------------------------
        section("2. exactly what was bought, and Java really inside it")
        sup.put(a, {"name": "sold", "port": 30811, "java_major": 21, "memory_mb": limit,
                    "pool": "commercial", "execution_command": game()})
        refused = await start(a)
        up = await until(lambda: sup.servers[a].state == "running", 120)
        check("a sold server starts", refused is None and up is not None,
              f"{refused!r} {lines(a)[-6:]}")
        host, env, _cmd = await given(a)
        check("its container is the memory that was bought, to the byte, with no swap "
              "beside it", host.get("Memory") == limit * MIB == host.get("MemorySwap"),
              (host.get("Memory"), host.get("MemorySwap")))
        heap = memory.fit_heap_mb(limit, 0)
        direct = limit - heap - memory.NATIVE_FLOOR_MB
        options = (env.get("JAVA_TOOL_OPTIONS") or "").split()
        check(f"a server whose command is a script is handed its heap ({heap} MB) and the "
              f"bound on direct buffers ({direct} MB) from outside",
              f"-Xmx{heap}M" in options and f"-XX:MaxDirectMemorySize={direct}m" in options
              and env.get("MALLOC_ARENA_MAX") == "2", (options, env.get("MALLOC_ARENA_MAX")))
        check("...and its console says how the memory is split",
              said(a, f"Memory: {limit} MB in all, {heap} MB of it for the game"),
              lines(a)[:6])
        await sup.command(a, "java")
        await until(lambda: said(a, "java said"), 60)
        flags = {m.group(1): int(m.group(2)) for ln in lines(a)
                 if (m := re.search(r" (MaxHeapSize|MaxDirectMemorySize) = (\d+) ", ln))}
        check("the JVM in that container says the same: that heap, that bound",
              flags == {"MaxHeapSize": heap * MIB, "MaxDirectMemorySize": direct * MIB},
              flags or lines(a)[-6:])

        # A startup command that is a java line, asking for twice the server.
        sup.put(j, {"name": "java line", "port": 30812, "java_major": 21,
                    "memory_mb": limit, "pool": "commercial",
                    "limits": {"crash_restart": False},
                    "execution_command": "java -Xms4G -Xmx4G -XshowSettings:vm -version"})
        refused = await start(j)
        await until(lambda: sup.servers[j].running is None and said(j, "Max. Heap Size"), 60)
        size = f"{heap / 1024:.2f}G"
        check("a java line that asks for more than the server has is corrected where the "
              f"JVM reads it: Java reports a {size} heap, the whole of it up front",
              refused is None and said(j, f"Max. Heap Size: {size}")
              and said(j, f"Min. Heap Size: {size}")
              and said(j, f"Java's heap is now {heap} MB (it was set to 4096 MB)"),
              lines(j)[:12])
        await sup.delete(j, True)

        # ----------------------------------------------------------------------------------
        section("3. the file cache is not the server's memory")
        before = await sampled(a, 2)
        await sup.command(a, "cache 1200")
        await until(lambda: said(a, "cached 1200"), 120)
        left = await sampled(a, 4)
        usage = await raw_usage(a)
        print(f"      Docker's account {usage} MB of {limit}; the agent's: {limit - left} MB "
              f"held, {left} MB left (before the cache: {before} MB left)")
        check("1200 MB of file cache is in the container's account",
              usage >= 1000, usage)
        check("...and the agent does not count it: the kernel gives the cache back before "
              "it kills anything, so nothing is said",
              left is not None and before is not None and left >= before - 200
              and not events.of("memory_tight"), (before, left))
        shutil.rmtree(sup.folder(a) / "cache.bin", ignore_errors=True)
        (sup.folder(a) / "cache.bin").unlink(missing_ok=True)

        # ----------------------------------------------------------------------------------
        section("4. little left is said; almost none is a proper restart")
        left = await sampled(a, 1)
        await sup.command(a, f"take {left - 72}")
        await until(lambda: said(a, "took "), 120)
        for _ in range(8):
            now = await sampled(a, 1)
            if events.of("memory_tight", a):
                break
        print(f"      {now} MB left of {limit}")
        tight = events.of("memory_tight", a)
        check("with about 70 MB left of 2048 the console says so, once, and what will "
              "happen", len(tight) == 1 and said(a, "close to its memory limit")
              and said(a, "If it runs out it is restarted.")
              and sup.servers[a].memory_task is None, (now, tight, lines(a)[-3:]))
        first = sup.runtime.container(a)
        born = ((await inspect(a)).get("State") or {}).get("StartedAt")
        await sup.command(a, "take 40")
        await until(lambda: said(a, "took 40"), 60)
        for _ in range(8):
            now = await sampled(a, 1)
            if sup.servers[a].memory_task is not None:
                break
        print(f"      {now} MB left of {limit}")
        task = sup.servers[a].memory_task
        check("with about 30 MB left the agent restarts it before the kernel has to",
              task is not None, (now, lines(a)[-3:]))
        if task is not None:
            await asyncio.wait_for(task, 180)
        await until(lambda: sup.servers[a].state == "running", 120)
        check("the players were told first", said(a, "players heard: say Restarting"),
              lines(a)[-12:])
        check("...the server was stopped the way a person stops it and saved its world: "
              "nothing was killed",
              said(a, "saved the world") and said(a, "[BlessForge] Stopped (exit code 0)")
              and not events.of("crash", a) and not sup.servers[a].crashes, lines(a)[-12:])
        host, env, _cmd = await given(a)
        again = ((await inspect(a)).get("State") or {}).get("StartedAt")
        step = memory.step_mb(limit)
        options = (env.get("JAVA_TOOL_OPTIONS") or "").split()
        check(f"...and it is up again in a new container, its heap one step ({step} MB) "
              "smaller and the room around it that much larger",
              sup.servers[a].state == "running" and again and again != born
              and sup.runtime.container(a) == first
              and f"-Xmx{heap - step}M" in options
              and f"-XX:MaxDirectMemorySize={direct + step}m" in options
              and host.get("Memory") == limit * MIB, options)
        told = events.of("memory_restart", a)
        check("the panel is told what was done, with the heap before and after",
              len(told) == 1 and told[0].get("heap_before_mb") == heap
              and told[0].get("heap_after_mb") == heap - step, told)

        # ----------------------------------------------------------------------------------
        section("5. memory taken in one gulp: the kernel's kill")
        starts = sum("Done (" in ln for ln in lines(a))
        await sup.command(a, "gulp")
        died = await until(lambda: events.of("crash", a), 120)
        crash = (events.of("crash", a) or [{}])[0]
        check("the kernel kills it, and the agent knows it was for memory",
              died is not None and crash.get("oom") is True and crash.get("code") == 137,
              (died, crash, lines(a)[-6:]))
        check("the console says what happened in words a customer can act on",
              said(a, "ran out of memory and the system stopped it")
              and said(a, f"Java's heap goes from {heap - step} MB to {heap - 2 * step} MB")
              and not said(a, "raise the limit"), lines(a)[-6:])
        back = await until(lambda: sum("Done (" in ln for ln in lines(a)) > starts
                           and sup.servers[a].state == "running", 120)
        _host, env, _cmd = await given(a)
        options = (env.get("JAVA_TOOL_OPTIONS") or "").split()
        check("it is started again by itself, with a heap another step smaller",
              back is not None and f"-Xmx{heap - 2 * step}M" in options, (back, options))
        if back is not None:
            print(f"      back {back:.1f}s after the kill")
        stats = await sup.stats(a)
        check("...and what happened is there for whoever opens its page afterwards",
              (stats.get("memory_event") or {}).get("kind") == "kill"
              and stats.get("heap_max") == (heap - 2 * step) * MIB, stats.get("memory_event"))

        # ----------------------------------------------------------------------------------
        section("6. one of the house's servers")
        sup.put(h, {"name": "house", "port": 30813, "java_major": 21, "memory_mb": 512,
                    "execution_command": game()})
        refused = await start(h)
        await until(lambda: sup.servers[h].state == "running", 120)
        _host, env, _cmd = await given(h)
        check("it is handed no heap and no bound: its memory is its owner's to set",
              refused is None and "-Xmx" not in (env.get("JAVA_TOOL_OPTIONS") or "")
              and "MaxDirectMemorySize" not in (env.get("JAVA_TOOL_OPTIONS") or ""),
              env.get("JAVA_TOOL_OPTIONS"))
        await sup.command(h, "gulp")
        died = await until(lambda: events.of("crash", h), 120)
        await asyncio.sleep(1)
        check("killed for its memory, it is told as before and left as it was: no lesson "
              "taken, not started again unless it is set to be",
              died is not None and said(h, "lower the heap or raise the limit")
              and sup.trims.of(h, 512) == 0 and sup.servers[h].restart_task is None
              and sup.servers[h].running is None, lines(h)[-4:])

        # ----------------------------------------------------------------------------------
        section("7. a line that does not end")
        import resource
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
        await sup.command(a, f"flood {64 * MIB}")
        done = await until(lambda: said(a, "flooded"), 120)
        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
        longest = max(len(ln) for ln in lines(a))
        print(f"      this process peaked at {before} MB before and {after} MB after; the "
              f"longest line kept is {longest} characters")
        check("64 MB printed as one line reaches the console as one line of 32 KiB, and "
              "the rest of it is said to be gone",
              done is not None and longest <= containers.MAX_LINE + len(containers.CUT)
              and any(ln.endswith(containers.CUT) for ln in lines(a)), (done, longest))
        check("...and did not pass through this process's memory on the way",
              after - before < 32, (before, after))

        # ----------------------------------------------------------------------------------
        section("8. an agent restart")
        await sup.shutdown()
        again = Supervisor(cfg, containers.DockerRuntime(cfg), Events())
        again.load()
        check("what the restart and the kill taught is kept: two steps, for this size of "
              "server", again.trims.of(a, limit) == 2 * step
              and again.trims.of(a, limit * 2) == 0, again.trims.held)
        sup = again
    finally:
        for sid in (a, j, h):
            try:
                await sup.runtime.remove(sid)
            except Exception:       # noqa: BLE001 -- clearing up
                pass
        try:
            await sup.shutdown()
        except Exception:           # noqa: BLE001 -- clearing up
            pass
        from agent import clients
        await clients.close_all()

    print(f"\n{sum(out)}/{len(out)} checks passed")
    return 0 if all(out) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", required=True, type=pathlib.Path,
                    help="a folder for the servers and the agent's state")
    args = ap.parse_args()
    if os.geteuid() == 0:
        sys.exit("run this as an ordinary user who may use Docker: the agent never runs "
                 "as root, and neither does a server's container")
    args.base.mkdir(parents=True, exist_ok=True)
    sys.exit(asyncio.run(main(args.base.resolve())))
