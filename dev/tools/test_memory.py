#!/usr/bin/env python3
"""A sold server's memory: exactly what was bought, with Java inside it.

What has to be true (agent/memory.py, and the panel's side in app/heap.py):

  * the node's sum for the heap that fits a container is the panel's sum,
    to the megabyte, for every size and every count of mods;
  * a sold server's container is the plan's memory and nothing is added to
    it; its heap is set at every start, in the startup command and in the
    argument files it names, to what fits for the mods in its folder then;
  * a heap somebody chose that is smaller than what fits is left alone, one
    that is larger is brought down, and one this agent set itself follows
    the sum up again when the server gets a bigger plan;
  * one of the house's servers is never touched: its heap is whatever its
    owner typed, and the container follows it;
  * what Java may take outside its heap in direct buffers is bounded for a
    sold server, and every game container runs with two malloc arenas;
  * the guard: little memory left is said once, almost none restarts a sold
    server the proper way (told, saved, stopped, started) with a heap one
    step smaller; one of the house's is only warned unless it asks;
  * a kill: the lesson is taken (a step, down to half the server and no
    further), the console says what happened in words a customer can act
    on, the panel is told it was memory, and a sold server comes back by
    itself;
  * what a kill taught is kept across an agent restart, belongs to one size
    of server, and goes when the server does;
  * the panel: under a fixed total, "the heap does not fit" is fixed by
    lowering the heap; repair leaves a sold server's heap to its node; the
    gauge measures against the heap the node really started it with;
  * the agent's own memory: a server that prints without ever ending the
    line costs it one line of bounded length, not everything printed.

Offline: the supervisor's own code with a stand-in for Docker.

    python dev/tools/test_memory.py
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agent import containers, memory, servers  # noqa: E402
from agent.config import AgentConfig  # noqa: E402

TMP = pathlib.Path(tempfile.mkdtemp(prefix="bf-memory-"))
results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def section(title):
    print(f"\n--- {title} " + "-" * max(4, 66 - len(title)), flush=True)


# --- stand-ins ---------------------------------------------------------------------


class FakeRunning:
    """A running server: `stop` ends it the way a real one ends, by calling
    the supervisor's on_exit."""

    def __init__(self, on_exit):
        self.calls = []
        self.on_exit = on_exit
        self.reading: dict = {}
        self.ends = (0, {})         # how a stop ends it

    async def send(self, line):
        self.calls.append(("send", line))

    async def stop(self, timeout, command="stop"):
        self.calls.append(("stop", timeout, command))
        await self.on_exit(*self.ends)

    async def kill(self):
        self.calls.append(("kill",))
        await self.on_exit(137, {})

    async def stats(self):
        return dict(self.reading)


class FakeRuntime:
    name = "docker"

    def __init__(self):
        self.started: list[dict] = []
        self.handles: list[FakeRunning] = []

    async def start(self, server, folder, on_output, on_exit):
        self.started.append(dict(server))
        handle = FakeRunning(on_exit)
        self.handles.append(handle)
        return handle

    async def remove(self, uuid):
        pass

    async def host_ports(self):
        return {}


class FakeEvents:
    def __init__(self):
        self.sent = []

    def emit(self, kind, server=None, **data):
        self.sent.append((kind, server, data))

    def of(self, kind):
        return [d for k, _u, d in self.sent if k == kind]


def cfg_for(name: str, **over) -> AgentConfig:
    return AgentConfig(node_id="node-test", token_id="tid", token="secret",
                       panel_url="http://127.0.0.1:9", panel_public_key="",
                       servers_root=TMP / name / "servers", state_dir=TMP / name / "state",
                       **over)


def supervisor(name: str, **over):
    cfg = cfg_for(name, **over)
    cfg.servers_root.mkdir(parents=True, exist_ok=True)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    runtime, events = FakeRuntime(), FakeEvents()
    sup = servers.Supervisor(cfg, runtime, events)
    sup.load()
    return sup, runtime, events


SOLD = {"pool": "commercial"}
JAVA = "java -Xms{0}M -Xmx{0}M -XX:+UseG1GC -jar server.jar nogui"


def console(srv) -> str:
    return "\n".join(srv.console.lines)


def mods(sup, sid: str, n: int) -> None:
    folder = sup.folder(sid) / "mods"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.jar"):
        old.unlink()
    for i in range(n):
        (folder / f"mod{i:03d}.jar").write_bytes(b"PK")


# --- 1. the sum ----------------------------------------------------------------------


def test_sum():
    section("1. the node's sum is the panel's sum")
    from app import specs
    grid = [(limit, n) for limit in (1280, 1536, 2048, 3072, 4096, 6144, 8192, 12288, 16384,
                                     24576, 32768)
            for n in (0, 1, 40, 150, 300, 450, 900, 2000)]
    wrong = [(lim, n, memory.fit_heap_mb(lim, n), specs.heap_for_container_mb(lim, n))
             for lim, n in grid
             if memory.fit_heap_mb(lim, n) != specs.heap_for_container_mb(lim, n)]
    check("for every size and every count of mods, the same heap to the megabyte",
          not wrong, wrong[:3])
    check("...and the same constants behind it",
          (memory.OVERHEAD_MIN_MB, memory.OVERHEAD_SHARE, memory.OVERHEAD_PER_MOD_MB,
           memory.OVERHEAD_MODS_MAX_MB) == (
              specs.CONTAINER_OVERHEAD_MIN_MB, specs.CONTAINER_OVERHEAD_SHARE,
              specs.CONTAINER_OVERHEAD_PER_MOD_MB, specs.CONTAINER_OVERHEAD_MODS_MAX_MB))
    inside = [(lim, n) for lim, n in grid if memory.fit_heap_mb(lim, n) >= lim]
    check("the heap is always inside the server, never the whole of it", not inside, inside)
    check("a 4 GB server with no mods: 3328 MB of heap, 768 MB left for Java itself",
          memory.fit_heap_mb(4096, 0) == 3328)
    check("...with 200 mods the heap is smaller: Java needs more around it",
          memory.fit_heap_mb(4096, 200) == 2816, memory.fit_heap_mb(4096, 200))

    check("a step is a sixteenth of the server, at least 128 MB and at most 512 MB",
          [memory.step_mb(m) for m in (1536, 2048, 4096, 8192, 32768)]
          == [128, 128, 256, 512, 512],
          [memory.step_mb(m) for m in (1536, 2048, 4096, 8192, 32768)])
    check("the floor is half the server", memory.floor_mb(4096) == 2048
          and memory.floor_mb(2048) == 1024)
    check("the target is the sum less what was learned, never under the floor",
          memory.target_mb(4096, 0, 0) == 3328 and memory.target_mb(4096, 0, 512) == 2816
          and memory.target_mb(4096, 0, 99999) == 2048)
    check("...and where the sum is already under half the server (a huge pack in a "
          "small one), the sum is the floor",
          memory.target_mb(2048, 400, 0) == 512 and memory.target_mb(2048, 400, 512) == 512
          and memory.at_floor(2048, 400, 0))
    check("direct buffers are bounded at the room there is, and never under 128 MB",
          memory.native_options(4096, 3328) == ["-XX:MaxDirectMemorySize=512m"]
          and memory.native_options(8192, 6656) == ["-XX:MaxDirectMemorySize=1280m"]
          and memory.native_options(2048, 1792) == ["-XX:MaxDirectMemorySize=128m"],
          memory.native_options(4096, 3328))


# --- 2. the flags ----------------------------------------------------------------------


def test_flags():
    section("2. the heap is set where the JVM reads it")
    files: dict[str, str] = {}
    written: dict[str, str] = {}

    def read(path):
        return files.get(path)

    def write(path, text):
        written[path] = text
        files[path] = text

    out = memory.fit(JAVA.format(4096), 3328, read, write)
    check("a heap larger than fits is brought down, in the command itself",
          out["command"] == JAVA.format(3328) and out["was_mb"] == 4096
          and out["heap_mb"] == 3328 and out["changed"] == ["command"] and out["chosen"],
          out)
    out = memory.fit("java -Xms1G -Xmx8G -jar server.jar nogui", 3328, read, write)
    check("...in any unit, and a smaller minimum stays the minimum it was",
          out["command"] == "java -Xms1G -Xmx3328M -jar server.jar nogui"
          and out["was_mb"] == 8192, out["command"])
    out = memory.fit("java -Xms6G -Xmx4G -jar server.jar nogui", 3328, read, write)
    check("...a minimum at or over the maximum is 'the whole heap up front', and stays so",
          out["command"] == "java -Xms3328M -Xmx3328M -jar server.jar nogui", out["command"])
    out = memory.fit("java -XX:InitialHeapSize=6g -XX:MaxHeapSize=6g -jar s.jar", 2048,
                     read, write)
    check("...the long spellings count too",
          out["command"] == "java -XX:InitialHeapSize=2048M -XX:MaxHeapSize=2048M -jar s.jar",
          out["command"])

    out = memory.fit("java -jar server.jar nogui", 3328, read, write)
    check("no heap set at all: one is added, first, where the JVM reads it",
          out["command"] == "java -Xmx3328M -jar server.jar nogui" and out["was_mb"] is None,
          out["command"])
    out = memory.fit("sh run.sh", 3328, read, write)
    check("...and for a command that is not a java line, it is handed over from outside",
          out["command"] == "sh run.sh" and out["options"] == ["-Xmx3328M"], out)

    files["user_jvm_args.txt"] = ("# Managed by BlessForge -- edit through the Optimize tab.\n"
                                  "-Xms6144M\n-Xmx6144M\n-XX:+UseG1GC  # collector\n"
                                  "# -Xmx9G is what the pack asked for\n")
    files["libraries/net/neoforged/neoforge/21.1.1/unix_args.txt"] = (
        "-p libraries/a.jar --add-modules ALL-MODULE-PATH\nnet.neoforged.Main\n")
    forge = ("java @user_jvm_args.txt "
             "@libraries/net/neoforged/neoforge/21.1.1/unix_args.txt nogui")
    written.clear()
    out = memory.fit(forge, 3328, read, write)
    check("a heap in an argument file is corrected in the file",
          out["command"] == forge and out["changed"] == ["user_jvm_args.txt"]
          and "-Xms3328M\n-Xmx3328M\n" in files["user_jvm_args.txt"] and out["was_mb"] == 6144,
          (out, files["user_jvm_args.txt"]))
    check("...its other lines and its comments are left byte for byte",
          files["user_jvm_args.txt"] == (
              "# Managed by BlessForge -- edit through the Optimize tab.\n"
              "-Xms3328M\n-Xmx3328M\n-XX:+UseG1GC  # collector\n"
              "# -Xmx9G is what the pack asked for\n"), files["user_jvm_args.txt"])
    check("...and a file with no heap in it is not written at all",
          list(written) == ["user_jvm_args.txt"], list(written))
    written.clear()
    out = memory.fit(forge, 3328, read, write)
    check("a start that finds everything right writes nothing",
          not written and out["changed"] == [] and out["heap_mb"] == 3328, (written, out))

    out = memory.fit("java @user_jvm_args.txt -Xmx9G -jar s.jar", 3328, read, write)
    check("the last maximum on the line is the one in force, and every one is corrected",
          out["was_mb"] == 9216 and out["command"] == "java @user_jvm_args.txt -Xmx3328M -jar s.jar",
          out)
    out = memory.fit("java @missing.txt -jar s.jar", 3328, read, write)
    check("an argument file that cannot be read is left alone, and a heap is still set",
          out["command"] == "java -Xmx3328M @missing.txt -jar s.jar", out["command"])
    out = memory.fit("java @@literal -Xmx9G -jar s.jar", 3328, read, write)
    check("@@name is an argument, not a file", out["command"]
          == "java @@literal -Xmx3328M -jar s.jar", out["command"])
    odd = "java -Dname=-Xmx9G -Xmx9Gx '-Xmx9G extra' -jar s.jar"
    out = memory.fit(odd, 3328, read, write)
    check("only a whole heap flag is a heap flag",
          "-Dname=-Xmx9G" in out["command"] and "-Xmx9Gx" in out["command"], out["command"])

    # Somebody's own, smaller heap.
    out = memory.fit(JAVA.format(2048), 3328, read, write)
    check("a heap somebody set lower than what fits is theirs, and is left alone",
          out["command"] == JAVA.format(2048) and out["heap_mb"] == 2048
          and not out["chosen"] and not out["changed"], out)
    out = memory.fit(JAVA.format(2048), 3328, read, write, own=(2048,))
    check("...unless it is one of this agent's own numbers: then it follows the sum up "
          "(a server moved to a bigger plan)",
          out["command"] == JAVA.format(3328) and out["chosen"], out)
    out = memory.fit(JAVA.format(2048), 3328, read, write, own=(1024, 3072))
    check("......and only then", out["command"] == JAVA.format(2048) and not out["chosen"],
          out)
    out = memory.fit(JAVA.format(256), 3328, read, write)
    check("a heap too small to run a server is not anybody's choice",
          out["heap_mb"] == 3328, out)


# --- 3. what a kill taught ----------------------------------------------------------------


def test_trims():
    section("3. what a kill taught is kept, for one size of server")
    state = TMP / "trims"
    t = memory.Trims(state)
    t.load()
    check("nothing learned, nothing taken", t.of("a", 4096) == 0 and t.own("a") == ())
    got = t.more("a", 4096, 0)
    check("one kill: one step back from the sum", got == (3328, 3072, False)
          and t.of("a", 4096) == 256, got)
    t.chose("a", 4096, 3072, 3328)
    again = memory.Trims(state)
    again.load()
    check("an agent restart does not forget it, nor which heaps were its own: the one "
          "it set and the one it found",
          again.of("a", 4096) == 256 and again.own("a") == (3072, 3328)
          and again.held["a"]["kills"] == 1, again.held)
    steps = [again.more("a", 4096, 0) for _ in range(6)]
    check("each kill takes a step, down to half the server and no further",
          [s[1] for s in steps] == [2816, 2560, 2304, 2048, 2048, 2048]
          and [s[2] for s in steps] == [False, False, False, True, True, True], steps)
    check("...and what is kept is what was really taken",
          again.of("a", 4096) == 3328 - 2048, again.of("a", 4096))
    check("another size of server starts from the sum again",
          again.of("a", 8192) == 0 and again.more("a", 8192, 0)[:2] == (6656, 6144))
    check("...its own heaps are still known as its own", again.own("a") == (3072, 3328))
    again.theirs("a")
    check("a heap a person set since: no number there is the agent's any more, and "
          "the lesson stays", again.own("a") == () and again.of("a", 8192) == 512,
          again.held)
    again.chose("b", 2048, 1280)
    again.forget("a")
    last = memory.Trims(state)
    last.load()
    check("a deleted server's entry goes with it", "a" not in last.held and "b" in last.held)
    (state / memory.FILE).write_text("{not json", encoding="utf-8")
    broken = memory.Trims(state)
    broken.load()
    check("a file that cannot be read is nothing learned, not a refusal",
          broken.held == {} and broken.of("b", 2048) == 0)


# --- 4. the guard -----------------------------------------------------------------------


def test_guard():
    section("4. the guard: said once, acted on when it is nearly gone")
    check("the lines: 3% left is little (at least 96 MB), 1.5% is almost none (48 MB)",
          (memory.warn_below_mb(2048), memory.act_below_mb(2048),
           memory.warn_below_mb(8192), memory.act_below_mb(8192)) == (96, 48, 245, 122))
    check("a sold server is restarted, one of the house's is warned, unless it says "
          "otherwise",
          memory.guard_mode({}, True) == "restart" and memory.guard_mode({}, False) == "warn"
          and memory.guard_mode({"limits": {"memory_guard": "restart"}}, False) == "restart"
          and memory.guard_mode({"limits": {"memory_guard": "off"}}, True) == "off"
          and memory.guard_mode({"limits": {"memory_guard": "nonsense"}}, True) == "restart")

    t0 = 1_700_000_000.0

    def run(lefts, *, mode="restart", up_for=3600.0, settled=True, limit=4096, start=t0,
            every=5.0, guard=None):
        g = guard or memory.Guard()
        return g, [g.read(left, limit, mode=mode, up_for=up_for, settled=settled,
                          now=start + i * every) for i, left in enumerate(lefts)]

    _g, said = run([500, 400, 300, 200])
    check("plenty left: nothing is said", said == [None] * 4, said)
    _g, said = run([100, 500, 100, 100, 500])
    check("one low reading is a spike, not a level", said == [None] * 5, said)
    g, said = run([100, 100, 100, 100, 100, 100])
    check("three low readings in a row: said, once", said == [None, None, "warn", None,
                                                              None, None], said)
    _g, soon = run([100] * 20, guard=g, start=t0 + 60)
    _g, later = run([100] * 3, guard=g, start=t0 + memory.WARN_EVERY + 60)
    check("...and again only if it is still true half an hour later",
          "warn" not in soon and later.count("warn") == 1, (soon, later))
    _g, said = run([100, 100, 40, 40])
    check("two readings with almost none left: restart, having warned on the way",
          said == [None, None, "warn", "restart"], said)
    _g, said = run([40, 40, 40, 40], mode="warn")
    check("a server that is only to be warned is warned, never restarted",
          said == [None, None, "warn", None], said)
    _g, said = run([40, 40, 40, 40], mode="off")
    check("...and one whose guard is off hears nothing", said == [None] * 4, said)
    _g, said = run([40, 40, 40, 40], up_for=30.0)
    check("a server this close this soon after starting is not restarted: the kernel's "
          "verdict and the smaller heap after it are what helps", "restart" not in said, said)
    _g, said = run([40, 40, 40, 40], settled=False)
    check("...nor one that is still booting, or already stopping", "restart" not in said, said)
    g, said = run([40, 40])
    _g, more = run([40, 40, 40, 40], guard=g, start=t0 + 100)
    check("a restart that did not help is not tried again at once",
          said[-1] == "restart" and "restart" not in more, (said, more))
    _g, more = run([40, 40], guard=g, start=t0 + memory.ACT_EVERY + 60)
    check("...but is, a quarter of an hour on", more.count("restart") == 1, more)

    v2 = {"usage": 4000 * 2**20, "limit": 4096 * 2**20,
          "stats": {"anon": 3500 * 2**20, "file": 480 * 2**20, "active_file": 300 * 2**20,
                    "inactive_file": 150 * 2**20, "shmem": 30 * 2**20}}
    check("what a container holds that cannot be taken back: its use less the file "
          "cache, active and inactive (cgroup v2)",
          containers.held_memory(v2) == {"mem_hard": 3550 * 2**20}, containers.held_memory(v2))
    v1 = {"usage": 4000 * 2**20, "stats": {"active_file": 1, "inactive_file": 1,
                                           "total_active_file": 300 * 2**20,
                                           "total_inactive_file": 150 * 2**20}}
    check("...and on cgroup v1, from the totals of its whole tree",
          containers.held_memory(v1) == {"mem_hard": 3550 * 2**20}, containers.held_memory(v1))
    check("a reading that does not say is no reading, never a zero",
          containers.held_memory({}) == {} and containers.held_memory({"usage": 5}) == {}
          and containers.held_memory({"usage": 5, "stats": {"active_file": 1}}) == {})


# --- 5. the container -------------------------------------------------------------------


def test_container():
    section("5. the container: what was bought, and Java bounded inside it")
    cfg = cfg_for("spec")
    folder = cfg.servers_root / "abc"
    sold = {"uuid": "abc", "port": 25565, "memory_mb": 4096, "pool": "commercial",
            "execution_command": JAVA.format(3328), "java_major": 21,
            "java_options": ["-XX:MaxDirectMemorySize=512m", "-Xmx1G; rm -rf /",
                             "not-a-flag", 7, "-Dok=1 -Dsecond=2"]}
    spec = containers.container_spec(sold, cfg, folder)
    hc = spec["HostConfig"]
    check("a sold server's container is the plan's memory, with no swap beside it and "
          "nothing added", hc["Memory"] == 4096 * 2**20 == hc["MemorySwap"],
          (hc["Memory"], hc["MemorySwap"]))
    env = dict(e.split("=", 1) for e in spec["Env"])
    check("the direct-buffer bound reaches the JVM",
          "-XX:MaxDirectMemorySize=512m" in env["JAVA_TOOL_OPTIONS"].split(),
          env["JAVA_TOOL_OPTIONS"])
    check("...and only whole flags do: nothing with a space, nothing that is not a flag",
          "rm" not in env["JAVA_TOOL_OPTIONS"] and "not-a-flag" not in env["JAVA_TOOL_OPTIONS"]
          and "-Dsecond=2" not in env["JAVA_TOOL_OPTIONS"], env["JAVA_TOOL_OPTIONS"])
    check("every game container runs with two malloc arenas",
          env.get("MALLOC_ARENA_MAX") == "2", env.get("MALLOC_ARENA_MAX"))
    try:
        containers.assert_safe(spec, cfg, folder)
        safe = True
    except containers.UnsafeSpec as e:
        safe = str(e)
    check("the container still passes every isolation rule", safe is True, safe)
    house = containers.container_spec({"uuid": "abc", "port": 25565, "memory_mb": 4096,
                                       "execution_command": JAVA.format(3328)}, cfg, folder)
    env = dict(e.split("=", 1) for e in house["Env"])
    check("one of the house's gets no flag it did not ask for",
          "MaxDirectMemorySize" not in env["JAVA_TOOL_OPTIONS"]
          and env.get("MALLOC_ARENA_MAX") == "2", env["JAVA_TOOL_OPTIONS"])


# --- 6. a sold server's start ---------------------------------------------------------------


async def test_start():
    section("6. a sold server starts with a heap that fits what was bought")
    sup, runtime, _events = supervisor("start")
    sid = "50000000-0000-0000-0000-000000000001"
    sup.put(sid, {"name": "Theirs", "port": 30001, "memory_mb": 4096, **SOLD,
                  "execution_command": JAVA.format(4096),
                  "limits": {"memory_mb": 4096, "heap_mb": 4096}})
    srv = sup.servers[sid]
    await sup.power(sid, "start")
    made = runtime.started[-1]
    check("a heap that was the whole server is brought inside it",
          made["execution_command"] == JAVA.format(3328) and srv.heap_mb == 3328,
          made["execution_command"])
    check("...the container is still exactly the server", made["memory_mb"] == 4096)
    check("...direct buffers are bounded at the room that is left",
          made["java_options"] == ["-XX:MaxDirectMemorySize=512m"], made.get("java_options"))
    check("...and the console says both, in megabytes a customer was sold",
          "Java's heap is now 3328 MB (it was set to 4096 MB)" in console(srv)
          and "Memory: 4096 MB in all, 3328 MB of it for the game" in console(srv),
          console(srv))
    check("the spec on disk is the panel's, untouched: the fit is this start's",
          json.loads((sup.specs_dir / f"{sid}.json").read_text())["execution_command"]
          == JAVA.format(4096))
    stats = await sup.stats(sid)
    check("the node says which heap it started it with", stats.get("heap_max") == 3328 * 2**20,
          stats.get("heap_max"))

    await sup.power(sid, "stop")
    mods(sup, sid, 200)
    await sup.power(sid, "start")
    check("mods added since: the next start's heap is smaller, by the same sum",
          runtime.started[-1]["execution_command"] == JAVA.format(2816) and srv.mods == 200,
          runtime.started[-1]["execution_command"])
    await sup.power(sid, "stop")
    mods(sup, sid, 0)
    await sup.power(sid, "start")
    check("...and taken away again: the heap comes back",
          runtime.started[-1]["execution_command"] == JAVA.format(3328),
          runtime.started[-1]["execution_command"])
    await sup.power(sid, "stop")

    # A bigger plan: the panel changes the size; nobody edits a flag.
    sup.put(sid, {**srv.spec, "memory_mb": 8192, "limits": {"memory_mb": 8192}})
    await sup.power(sid, "start")
    check("a server moved to a bigger plan gets the bigger heap at its next start",
          runtime.started[-1]["execution_command"] == JAVA.format(6656)
          and runtime.started[-1]["java_options"] == ["-XX:MaxDirectMemorySize=1280m"],
          runtime.started[-1]["execution_command"])
    await sup.power(sid, "stop")

    # The same, for a server made the way the panel makes one: its command
    # already holds the heap that fitted the plan it was made on, and mods
    # came and went in between.
    pid = "50000000-0000-0000-0000-000000000005"
    sup.put(pid, {"name": "Grew", "port": 30005, "memory_mb": 4096, **SOLD,
                  "execution_command": JAVA.format(3328)})
    await sup.power(pid, "start")
    quiet = "Java's heap is now" not in console(sup.servers[pid])
    await sup.power(pid, "stop")
    mods(sup, pid, 200)
    await sup.power(pid, "start")
    smaller = runtime.started[-1]["execution_command"]
    await sup.power(pid, "stop")
    sup.put(pid, {**sup.servers[pid].spec, "memory_mb": 8192})
    await sup.power(pid, "start")
    grown = memory.fit_heap_mb(8192, 200)
    check("a heap that already fits is started as it is, with nothing to say", quiet)
    check("...and the heap the panel wrote for the old plan is nobody's choice: on the "
          "bigger plan it grows, whatever the mods did to it in between",
          smaller == JAVA.format(2816) and grown > 3328
          and runtime.started[-1]["execution_command"] == JAVA.format(grown),
          (smaller, runtime.started[-1]["execution_command"]))
    await sup.power(pid, "stop")

    # Forge and NeoForge keep the heap in a file in the server's folder.
    fid = "50000000-0000-0000-0000-000000000002"
    forge = "java @user_jvm_args.txt @libraries/net/neoforged/unix_args.txt nogui"
    sup.put(fid, {"name": "Forge", "port": 30002, "memory_mb": 6144, **SOLD,
                  "execution_command": forge})
    (sup.folder(fid) / "user_jvm_args.txt").write_text(
        "# Managed by BlessForge\n-Xms6144M\n-Xmx6144M\n-XX:+UseG1GC\n", encoding="utf-8")
    await sup.power(fid, "start")
    text = (sup.folder(fid) / "user_jvm_args.txt").read_text(encoding="utf-8")
    check("a heap kept in user_jvm_args.txt is corrected there, and nothing else in it",
          text == "# Managed by BlessForge\n-Xms5120M\n-Xmx5120M\n-XX:+UseG1GC\n"
          and runtime.started[-1]["execution_command"] == forge, text)
    await sup.power(fid, "stop")
    args = sup.folder(fid) / "user_jvm_args.txt"
    mods(sup, fid, 200)
    await sup.power(fid, "start")
    with_mods = args.read_text(encoding="utf-8")
    await sup.power(fid, "stop")
    mods(sup, fid, 0)
    await sup.power(fid, "start")
    check("...down with the mods and up again without them: the number in the file "
          "was the agent's own, not somebody's smaller choice",
          "-Xmx4864M\n" in with_mods
          and "-Xmx5120M\n" in args.read_text(encoding="utf-8"),
          (with_mods, args.read_text(encoding="utf-8")))
    await sup.power(fid, "stop")
    args.write_text("# Managed by BlessForge\n-Xms4096M\n-Xmx4096M\n", encoding="utf-8")
    await sup.power(fid, "start")
    check("...and a smaller number somebody has typed there since is theirs",
          "-Xmx4096M\n" in args.read_text(encoding="utf-8")
          and sup.servers[fid].heap_mb == 4096 and sup.trims.own(fid) == (),
          args.read_text(encoding="utf-8"))
    await sup.power(fid, "stop")
    args.write_text("# Managed by BlessForge\n-Xms6144M\n-Xmx6144M\n", encoding="utf-8")
    link = sup.folder(fid) / "user_jvm_args.txt"
    link.unlink()
    outside = TMP / "start" / "outside.txt"
    outside.write_text("-Xmx9000M\n", encoding="utf-8")
    link.symlink_to(outside)
    await sup.power(fid, "start")
    check("an argument file that is a link out of the folder is neither read nor written",
          outside.read_text(encoding="utf-8") == "-Xmx9000M\n"
          and runtime.started[-1]["execution_command"].startswith("java -Xmx5120M @user"),
          runtime.started[-1]["execution_command"])
    await sup.power(fid, "stop")

    # Somebody's own smaller heap.
    oid = "50000000-0000-0000-0000-000000000003"
    sup.put(oid, {"name": "Small on purpose", "port": 30003, "memory_mb": 4096, **SOLD,
                  "execution_command": JAVA.format(2048)})
    await sup.power(oid, "start")
    check("a heap somebody set smaller than what fits is left as they set it",
          runtime.started[-1]["execution_command"] == JAVA.format(2048)
          and sup.servers[oid].heap_mb == 2048
          and runtime.started[-1]["java_options"] == ["-XX:MaxDirectMemorySize=1792m"],
          runtime.started[-1])
    await sup.power(oid, "stop")

    # The house's.
    hid = "50000000-0000-0000-0000-000000000004"
    sup.put(hid, {"name": "Ours", "port": 30004, "memory_mb": 4096,
                  "execution_command": JAVA.format(4096)})
    await sup.power(hid, "start")
    made = runtime.started[-1]
    check("one of the house's servers is never touched: its heap is what its owner typed",
          made["execution_command"] == JAVA.format(4096) and "java_options" not in made
          and sup.servers[hid].heap_mb is None and "Memory:" not in console(sup.servers[hid]),
          made)
    check("...and says nothing about a heap it was not given",
          "heap_max" not in await sup.stats(hid))
    await sup.power(hid, "stop")

    check("restart after a crash: a sold server's default, the house's follows auto-start",
          servers.lifecycle_of({**SOLD}, 60)["crash_restart"] is True
          and servers.lifecycle_of({}, 60)["crash_restart"] is False
          and servers.lifecycle_of({"auto_start": True}, 60)["crash_restart"] is True
          and servers.lifecycle_of({**SOLD, "limits": {"crash_restart": False}}, 60)
          ["crash_restart"] is False)


# --- 7. a kill ---------------------------------------------------------------------------


async def test_kill():
    section("7. killed for memory: the lesson is taken, and it comes back by itself")
    sup, runtime, events = supervisor("kill")
    sid = "70000000-0000-0000-0000-000000000001"
    sup.put(sid, {"name": "Theirs", "port": 30011, "memory_mb": 4096, **SOLD,
                  "execution_command": JAVA.format(3328)})
    srv = sup.servers[sid]
    await sup.power(sid, "start")
    srv.state = "running"
    events.sent.clear()
    await sup._exited(srv, 137, {"oom": True})
    restarting = srv.restart_task is not None
    check("the console says what happened, in words a customer can act on -- not "
          "'lower the heap or raise the limit', which they cannot do",
          "ran out of memory and the system stopped it" in console(srv)
          and "heap goes from 3328 MB to 3072 MB" in console(srv)
          and "raise the limit" not in console(srv), console(srv))
    crash = events.of("crash")
    check("the panel is told it was memory", len(crash) == 1 and crash[0].get("oom") is True
          and crash[0].get("code") == 137, crash)
    check("it is started again by itself, although nobody set it to auto-start", restarting)
    check("what happened is kept for whoever looks later",
          srv.memory_event and srv.memory_event["kind"] == "kill"
          and srv.memory_event["heap_before_mb"] == 3328
          and srv.memory_event["heap_after_mb"] == 3072 and not srv.memory_event["at_floor"],
          srv.memory_event)
    if restarting:
        srv.restart_task.cancel()
    await sup.power(sid, "start")
    check("the next start has the smaller heap, and more room for Java around it",
          runtime.started[-1]["execution_command"] == JAVA.format(3072)
          and runtime.started[-1]["java_options"] == ["-XX:MaxDirectMemorySize=768m"],
          runtime.started[-1]["execution_command"])
    stats = await sup.stats(sid)
    check("...and the restart does not erase what happened",
          (stats.get("memory_event") or {}).get("kind") == "kill", stats.get("memory_event"))

    again, _r, _e = supervisor("kill")
    check("an agent restart keeps the lesson", again.trims.of(sid, 4096) == 256,
          again.trims.held)

    # Down to the floor.
    for _ in range(8):
        srv.state = "running"
        srv.crashes.clear()
        await sup._exited(srv, 137, {"oom": True})
        if srv.restart_task:
            srv.restart_task.cancel()
        await sup.power(sid, "start")
    check("kill after kill, the heap stops at half the server",
          runtime.started[-1]["execution_command"] == JAVA.format(2048),
          runtime.started[-1]["execution_command"])
    check("...and then the console says the split is not the problem: it needs more "
          "memory than it has", "needs more memory than it has" in console(srv)
          and srv.memory_event["at_floor"], console(srv)[-400:])

    # Three in ten minutes is still a crash loop.
    srv.crashes.clear()
    events.sent.clear()
    for _ in range(3):
        srv.state = "running"
        await sup._exited(srv, 137, {"oom": True})
        if srv.restart_task:
            srv.restart_task.cancel()
            srv.restart_task = None
        if srv.state == "crashed" and not events.of("crash_loop"):
            await sup.power(sid, "start")
    loop = events.of("crash_loop")
    check("three kills in ten minutes: left stopped, and reported as memory",
          len(loop) == 1 and loop[0].get("oom") is True and srv.restart_task is None, loop)

    sup.put(sid, {**srv.spec, "memory_mb": 8192})
    check("a bigger plan starts from the sum again: the old size's lesson was about "
          "the old size", sup.trims.of(sid, 8192) == 0)

    # A heap somebody set lower than the sum.
    oid = "70000000-0000-0000-0000-000000000003"
    sup.put(oid, {"name": "Small on purpose", "port": 30013, "memory_mb": 4096, **SOLD,
                  "execution_command": JAVA.format(3000)})
    own = sup.servers[oid]
    await sup.power(oid, "start")
    own.state = "running"
    await sup._exited(own, 137, {"oom": True})
    if own.restart_task:
        own.restart_task.cancel()
    check("a heap somebody set lower stays theirs after a kill, and the console says "
          "so rather than naming a change that is not made",
          "Java's heap stays at the 3000 MB it is set to" in console(own)
          and own.memory_event["heap_after_mb"] == 3000, console(own))
    own.state = "running"
    own.crashes.clear()
    await sup._exited(own, 137, {"oom": True})
    if own.restart_task:
        own.restart_task.cancel()
    await sup.power(oid, "start")
    check("...until the sum comes down past it: then the sum is what it gets",
          runtime.started[-1]["execution_command"] == JAVA.format(2816),
          runtime.started[-1]["execution_command"])
    await sup.delete(sid, True)
    check("a deleted server's lesson goes with it", sid not in sup.trims.held)

    # Coming back by itself is an offer, not an order.
    servers.CRASH_BACKOFF = (0.05,) * len(servers.CRASH_BACKOFF)
    wid = "70000000-0000-0000-0000-000000000004"
    sup.put(wid, {"name": "Stopped by hand", "port": 30014, "memory_mb": 4096, **SOLD,
                  "execution_command": JAVA.format(3328)})
    wanted = sup.servers[wid]
    await sup.power(wid, "start")
    wanted.state = "running"
    await sup._exited(wanted, 137, {"oom": True})
    await asyncio.sleep(0.2)
    check("left alone, it is running again a moment after the kill",
          wanted.running is not None and len([m for m in runtime.started
                                              if m["uuid"] == wid]) == 2)
    wanted.state = "running"
    servers.CRASH_BACKOFF = (0.2,) * len(servers.CRASH_BACKOFF)
    await sup._exited(wanted, 137, {"oom": True})
    await sup.power(wid, "stop")
    await asyncio.sleep(0.4)
    check("somebody who presses stop while it is down means it: it is not started "
          "again behind their back",
          wanted.running is None and wanted.restart_task is None
          and "It will not be restarted by itself" in console(wanted)
          and len([m for m in runtime.started if m["uuid"] == wid]) == 2, console(wanted))
    await sup.power(wid, "start")
    wanted.state = "running"
    await sup._exited(wanted, 137, {"oom": True})
    await sup.delete(wid, True)
    await asyncio.sleep(0.4)
    check("...and a server deleted while it is down is not started as a ghost",
          wid not in sup.servers
          and len([m for m in runtime.started if m["uuid"] == wid]) == 3)

    # The house's.
    hid = "70000000-0000-0000-0000-000000000002"
    sup.put(hid, {"name": "Ours", "port": 30012, "memory_mb": 6144,
                  "execution_command": JAVA.format(5120)})
    house = sup.servers[hid]
    await sup.power(hid, "start")
    house.state = "running"
    await sup._exited(house, 137, {"oom": True})
    check("one of the house's is told as before, its heap is left alone, and it is not "
          "restarted unless it is set to be",
          "lower the heap or raise the limit" in console(house)
          and hid not in sup.trims.held and house.restart_task is None
          and house.memory_event["kind"] == "kill", console(house))
    await sup.power(hid, "start")
    check("...its next start is the command as typed",
          runtime.started[-1]["execution_command"] == JAVA.format(5120))


# --- 8. the guard, on a server ---------------------------------------------------------------


async def test_guard_restart():
    section("8. almost out of memory: restarted the proper way, before the kernel has to")
    servers.GUARD_NOTICE = 0.01
    sup, runtime, events = supervisor("guard")
    sid = "80000000-0000-0000-0000-000000000001"
    sup.put(sid, {"name": "Theirs", "port": 30021, "memory_mb": 4096, **SOLD,
                  "execution_command": JAVA.format(3328)})
    srv = sup.servers[sid]
    await sup.power(sid, "start")
    srv.state = "running"
    srv.started_at = time.time() - 3600
    first = runtime.handles[-1]

    def reading(left_mb: int) -> dict:
        return {"mem": 1, "mem_hard": (4096 - left_mb) * 2**20}

    for _ in range(3):
        sup._watch_memory(srv, reading(100))
    tight = events.of("memory_tight")
    check("little left: the console says so, once, and the panel is told",
          console(srv).count("close to its memory limit: 100 MB left of 4096 MB") == 1
          and len(tight) == 1 and tight[0] == {"left_mb": 100, "limit_mb": 4096}, tight)
    check("...in words about what will happen, not about settings a customer has not got",
          "If it runs out it is restarted." in console(srv) and "Tune" not in console(srv))
    stats = await sup.stats(sid)
    check("what is left is in its numbers", stats.get("mem_left") == 100 * 2**20,
          stats.get("mem_left"))

    for _ in range(2):
        sup._watch_memory(srv, reading(30))
    check("almost none left: a restart is under way", srv.memory_task is not None)
    await asyncio.wait_for(srv.memory_task, 10)
    said = [c for c in first.calls if c[0] == "send"]
    check("the players are told first", len(said) == 1 and said[0][1].startswith("say ")
          and "free memory" in said[0][1], said)
    check("...then it is stopped the way a person stops it, not killed",
          any(c[0] == "stop" for c in first.calls) and not any(c[0] == "kill"
                                                                for c in first.calls),
          first.calls)
    check("...and started again, with a heap one step smaller",
          len(runtime.started) == 2 and srv.running is runtime.handles[-1]
          and runtime.started[-1]["execution_command"] == JAVA.format(3072),
          runtime.started[-1]["execution_command"])
    check("the console says why, plainly",
          "Almost out of memory: 30 MB left of 4096 MB. Restarting it now, the proper way"
          in console(srv), console(srv)[-500:])
    told = events.of("memory_restart")
    check("the panel is told, with the heap before and after",
          len(told) == 1 and told[0]["heap_before_mb"] == 3328
          and told[0]["heap_after_mb"] == 3072 and told[0]["left_mb"] == 30, told)
    check("it does not count as a crash", not events.of("crash") and not srv.crashes)
    stats = await sup.stats(sid)
    check("what happened is kept across the restart",
          (stats.get("memory_event") or {}).get("kind") == "guard", stats.get("memory_event"))

    # At once again: not twice in a row.
    srv.state = "running"
    srv.started_at = time.time() - 3600
    srv.memory_task = None
    for _ in range(4):
        sup._watch_memory(srv, reading(30))
    check("a restart that did not help is not repeated at once",
          srv.memory_task is None and len(runtime.started) == 2)

    # Somebody stops it while the players are being told.
    servers.GUARD_NOTICE = 0.2
    sup2, runtime2, events2 = supervisor("guard2")
    sup2.put(sid, {"name": "Theirs", "port": 30022, "memory_mb": 4096, **SOLD,
                   "execution_command": JAVA.format(3328)})
    srv2 = sup2.servers[sid]
    await sup2.power(sid, "start")
    srv2.state = "running"
    srv2.started_at = time.time() - 3600
    for _ in range(2):
        sup2._watch_memory(srv2, reading(30))
    await asyncio.sleep(0.05)
    await runtime2.handles[-1].on_exit(1, {})        # it crashed by itself meanwhile
    if srv2.restart_task:
        srv2.restart_task.cancel()
    await asyncio.wait_for(srv2.memory_task, 10)
    check("a server that went by itself meanwhile is not stopped or started by the guard",
          len(runtime2.started) == 1 and not events2.of("memory_restart")
          and sup2.trims.of(sid, 4096) == 0, (len(runtime2.started), sup2.trims.held))
    servers.GUARD_NOTICE = 0.01

    # The kernel gets there first, while the server is saving.
    sup3, runtime3, events3 = supervisor("guard3")
    sup3.put(sid, {"name": "Theirs", "port": 30025, "memory_mb": 4096, **SOLD,
                   "execution_command": JAVA.format(3328)})
    srv3 = sup3.servers[sid]
    await sup3.power(sid, "start")
    srv3.state = "running"
    srv3.started_at = time.time() - 3600
    runtime3.handles[-1].ends = (137, {"oom": True})
    for _ in range(2):
        sup3._watch_memory(srv3, reading(30))
    await asyncio.wait_for(srv3.memory_task, 10)
    check("killed by the kernel in the middle of the guard's stop: one lesson, not two, "
          "told as the kill it was, and started again all the same",
          sup3.trims.of(sid, 4096) == 256 and srv3.memory_event["kind"] == "kill"
          and "ran out of memory and the system stopped it" in console(srv3)
          and len(runtime3.started) == 2
          and runtime3.started[-1]["execution_command"] == JAVA.format(3072),
          (sup3.trims.held, srv3.memory_event))

    # The house's: warned, not restarted, unless it asks.
    hid = "80000000-0000-0000-0000-000000000002"
    sup.put(hid, {"name": "Ours", "port": 30023, "memory_mb": 4096,
                  "execution_command": JAVA.format(3328)})
    house = sup.servers[hid]
    await sup.power(hid, "start")
    house.state = "running"
    house.started_at = time.time() - 3600
    for _ in range(4):
        sup._watch_memory(house, reading(30))
    check("one of the house's is warned, with what its owner can do, and left running",
          house.memory_task is None and "give it more room in Tune" in console(house)
          and len(events.of("memory_tight")) == 2, console(house))
    sup.put(hid, {**house.spec, "limits": {"memory_guard": "restart"}})
    house.guard = memory.Guard()
    for _ in range(2):
        sup._watch_memory(house, reading(30))
    check("...unless its owner asked for the restart too", house.memory_task is not None)
    if house.memory_task:
        await asyncio.wait_for(house.memory_task, 10)
    check("......and then its heap is still left as typed",
          runtime.started[-1]["execution_command"] == JAVA.format(3328)
          and hid not in sup.trims.held, runtime.started[-1]["execution_command"])

    # No hard limit, no guard.
    soft, _r, soft_events = supervisor("soft", memory_mode="soft")
    soft.put(hid, {"name": "Soft", "port": 30024, "memory_mb": 4096,
                   "execution_command": JAVA.format(3328)})
    await soft.power(hid, "start")
    soft.servers[hid].state = "running"
    for _ in range(4):
        soft._watch_memory(soft.servers[hid], reading(30))
    check("a machine that gives its servers no hard limit has nothing to guard",
          not soft_events.of("memory_tight") and soft.servers[hid].guard.left_mb is None)

    # The sampler is what feeds it.
    srv.state = "running"
    srv.guard = memory.Guard()
    runtime.handles[1].reading = {"cpu": 1.0, "mem": 5, "mem_percent": 1.0,
                                  "mem_hard": (4096 - 77) * 2**20}
    await sup.sample()
    check("the sampler's reading reaches the guard", srv.guard.left_mb == 77, srv.guard.left_mb)


# --- 9. the panel's side ---------------------------------------------------------------------


async def test_panel():
    section("9. the panel agrees")
    from app import engine, heap, perf, repair
    from app.engine.mock import MockEngine

    def findings(cmd, **kw):
        return perf.check_jvm(perf.jvm_args(cmd, None)["args"], java=21, cpus=None, **kw)

    tight = JAVA.format(4096)
    loose = [f for f in findings(tight, container_mb=4096, mod_count=0)
             if "does not fit" in f["title"]]
    capped = [f for f in findings(tight, container_mb=4096, mod_count=0, capped=True)
              if "does not fit" in f["title"]]
    check("a heap that does not fit: where the container follows the heap, the fix "
          "keeps the heap", len(loose) == 1 and loose[0]["fix"] == {"set_heap_mb": 4096},
          loose)
    check("...under a fixed total the fix lowers the heap to what fits, and says the "
          "limit stays", len(capped) == 1 and capped[0]["fix"] == {"set_heap_mb": 3328}
          and "leaves the limit at 4096 MB" in capped[0]["detail"], capped)
    check("a heap that fits is no finding either way",
          not [f for f in findings(JAVA.format(3328), container_mb=4096, capped=True)
               if "does not fit" in f["title"]])

    server = {"kind": "customer", "memory_mb": 4096, "limits": {"heap_mb": 3328}}
    stats = {"running": True, "heap_used": 1536 * 2**20, "heap_max": 3072 * 2**20}
    read = heap.reading(server, stats)
    check("how full the heap is, is measured against the heap the node really started "
          "it with", read["heap_max"] == 3072 * 2**20 and read["heap_percent"] == 50.0, read)
    read = heap.reading(server, {"running": True, "heap_used": 1664 * 2**20})
    check("...and against the record where the node does not say (an older agent)",
          read["heap_percent"] == 50.0, read)
    check("a sold server's total is fixed, whatever its limits say",
          heap.capped({"kind": "customer", "limits": {}})
          and not heap.capped({"kind": "personal", "limits": {}}))

    mock = MockEngine(seed=False)
    engine.configure("mock", drivers={"local": mock})
    sid = await engine.create_server(name="Theirs", port=25800, memory_mb=4096,
                                     mc_version="1.21.4", loader="paper")
    mock.servers[sid]["kind"] = "customer"
    await engine.update_server(sid, {"execution_command": JAVA.format(3328)})
    mock.stats[sid]["memory_event"] = {"kind": "kill", "heap_before_mb": 3328,
                                       "heap_after_mb": 3072, "at_floor": False}
    tried: set = set()
    actions, unresolved = await repair._fit_memory(sid, 0, tried)
    check("repair leaves a sold server's heap to its node: nothing is written, the boot "
          "is tried again", [a["do"] for a in actions] == ["node_fit"] and not unresolved
          and "3072 MB" in actions[0]["why"], (actions, unresolved))
    record = await engine.get_server(sid)
    check("...the container is still what was bought, and the command is untouched",
          record["memory_mb"] == 4096 and record["execution_command"] == JAVA.format(3328),
          record)
    tried.add(("node_fit", "3072"))
    actions, unresolved = await repair._fit_memory(sid, 0, tried)
    check("...once per heap: the same kill at the same heap is not tried for ever",
          not actions and "needs more memory than it has" in unresolved[0], unresolved)
    mock.stats[sid]["memory_event"] = {"kind": "kill", "heap_before_mb": 2048,
                                       "heap_after_mb": 2048, "at_floor": True}
    actions, unresolved = await repair._fit_memory(sid, 0, set())
    check("...and at the floor it says what is true: it needs more memory than it has",
          not actions and "needs more memory than it has" in unresolved[0], unresolved)

    from app import agent_api
    check("the guard's two events are kept in the log",
          {"memory_tight", "memory_restart"} <= agent_api._AUDITED)


def test_lines():
    section("10. the agent's own memory: a line that does not end")
    from agent.containers import CUT, MAX_LINE, Lines
    cut = Lines()
    got = cut.feed(b"[12:00:01] [Server thread/INFO]: Done (3.2s)! For help\r\nhalf a ")
    got += cut.feed(b"line\n\nlast words")
    check("output is cut at its newlines, across reads, as before",
          got == ["[12:00:01] [Server thread/INFO]: Done (3.2s)! For help", "half a line", ""],
          got)
    check("...and a last line that never got its newline is not lost when the server "
          "exits", cut.end() == ["last words"] and cut.end() == [])
    flood = Lines()
    out, held = [], 0
    for _ in range(4096):                   # 256 MB, in the reads it arrives in
        out += flood.feed(b"x" * 65536)
        held = max(held, len(flood.pending))
    check("a server that prints 256 MB without ending the line: one line is said, cut, "
          "at the bound -- at once, not at a newline that may never come",
          len(out) == 1 and out[0] == "x" * MAX_LINE + CUT, (len(out), len(out[0])))
    check("...and no more than the bound was ever held (before: all of it, searched "
          "again at every read)", held <= MAX_LINE, held)
    after = flood.feed(b"still the same line\n[12:00:02] back to normal\n")
    check("...the rest of that line is dropped up to its newline, and the next line is "
          "whole", after == ["[12:00:02] back to normal"], after)
    exact = Lines(8)
    check("a line of exactly the bound is not cut",
          exact.feed(b"12345678\n123456789\n") == ["12345678", "12345678" + CUT])
    # What is kept of them: the ring, and each follower's queue.
    console = servers.Console()
    q = console.subscribe()
    for i in range(3000):
        console.feed(f"line {i}")
    check("the console keeps its last 2000 lines, as before",
          len(console.lines) == 2000 and console.lines[0] == "line 1000"
          and console.chars == sum(map(len, console.lines)) and q.qsize() == 3000)
    long = "x" * MAX_LINE
    for _ in range(2000):
        console.feed(long)
    check("...and of the longest lines a server can print, only what fits 4 MB -- not "
          "2000 of them, which was 64 MB a server",
          console.chars <= servers.CONSOLE_CHARS and 100 < len(console.lines) < 200
          and console.chars == sum(map(len, console.lines)) and console.lines[-1] == long,
          (console.chars, len(console.lines)))
    check("...a follower that is not reading is owed no more than that either: the "
          "rest is counted as dropped, and it is sent the ring afresh",
          q.waiting <= servers.CONSOLE_CHARS and q in console.overflowed
          and console.dropped > 1800, (q.waiting, console.dropped))
    got = 0
    while not q.empty():
        got += len(q.get_nowait()[1])
    check("...and what it is owed is counted down as it reads", q.waiting == 0 and got > 0,
          q.waiting)
    console.feed("y" * (servers.CONSOLE_CHARS + 5))
    check("one line longer than all of it is still shown, alone",
          list(console.lines) == ["y" * (servers.CONSOLE_CHARS + 5)] and q.qsize() == 1)
    console.feed("after")
    check("...and gives way to the next", list(console.lines) == ["after"]
          and console.chars == 5)
    odd = Lines(3)
    check("a cut in the middle of a character is a replacement mark, not an error",
          odd.feed("ééé\n".encode()) == ["é\ufffd" + CUT])


async def main():
    test_sum()
    test_flags()
    test_trims()
    test_guard()
    test_container()
    await test_start()
    await test_kill()
    await test_guard_restart()
    await test_panel()
    test_lines()
    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed")
    return passed == len(results)


if __name__ == "__main__":
    ok = asyncio.run(main())
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(0 if ok else 1)
