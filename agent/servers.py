"""The servers on this node: their state, their consoles, their lifecycles.

The panel says what each server should be (`put`), and this keeps it so:
the folder exists and belongs to the container user, the spec is on disk so
an agent restart remembers it, and start/stop/kill do what they say.

Lifecycle rules worth knowing:

  * **Stop is graceful.** "stop" is typed into the console, the server gets
    `stop_timeout` seconds to save and exit, and only then is it killed.
  * **A crash is seen, not hidden.** An exit nobody asked for is a crash: it
    is reported, and an auto-start server is started again after 5, then 15,
    then 45 seconds. Three crashes inside ten minutes is a crash loop: it is
    reported as one and the server is left stopped, because restarting a
    server that dies on boot forever only fills a log.
  * **The disk limit is enforced.** With project quotas (xfs/ext4) the
    kernel enforces it; with "watchdog" the folder is measured every minute
    and a server over its limit is warned in its own console, then stopped.
  * **Memory is watched, not just limited.** A sold server starts with a
    heap that fits what was bought (agent/memory.py), is warned when little
    is left, is restarted the proper way when almost nothing is, and after
    a kill comes back by itself with a smaller heap.
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import os
import re
import time
import uuid as uuidlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from agent import addons, downloads, files, memory, pools, quotas, soldnet
from agent.config import AgentConfig
from agent.containers import RuntimeError_, argv_of, limits_of

log = logging.getLogger("blessforge.agent")

CONSOLE_LINES = 2000
# ...and no more than this many characters of them, in the ring and again in
# each follower's queue. Two thousand ordinary lines are a tenth of it; two
# thousand of the longest a server can print (agent/containers.py MAX_LINE)
# would be 64 MB a server, and this process is every server's.
CONSOLE_CHARS = 4 * 1024 * 1024
CRASH_BACKOFF = (5, 15, 45)
CRASH_LOOP_WINDOW = 600
CRASH_LOOP_COUNT = 3
# World backups: blocking disk work, a couple at a time across the node.
_BACKUP_POOL = ThreadPoolExecutor(2, thread_name_prefix="bf-backup")
# How long a running server gets to finish `save-all flush` before the copy
# goes ahead anyway (and says so).
SAVE_WAIT = 180
# How long players are given to read "restarting" before the memory guard
# stops a server. Short: it acts when the kernel is an allocation away.
GUARD_NOTICE = 5
_SAVED = re.compile(r"Saved the game|Saved the world|All dimensions are saved|"
                    r"ThreadedAnvilChunkStorage.*All chunks are saved")


def lifecycle_of(spec: dict, default_timeout: int) -> dict:
    """How this server stops and what counts as a crash, from its limits.

      * stop_command -- what is typed to stop it: `stop` for a game server,
        `end` for BungeeCord, `shutdown` for Velocity. One line, no slash.
      * stop_timeout -- seconds to save and exit before it is killed. The
        node's one value (60 s) killed big packs mid-save.
      * ignored_exits -- exit codes that are a clean stop, not a crash, for a
        server that was up. 0 by default: someone typing /stop in the game is
        not a crash to be restarted. Some restart scripts and mods exit with
        another code. A server that never came up has crashed, whatever its
        code -- a failed modded boot exits 0.
      * crash_restart -- start it again after a crash. Its own switch; unset,
        it follows auto_start, as before -- except for a sold server, which
        is started again unless its record says otherwise: a customer whose
        server died at 3 am should find it running in the morning. The
        crash loop rule still ends it after three in ten minutes.
    """
    lim = spec.get("limits") or {}
    command = str(lim.get("stop_command") or "stop").strip().lstrip("/")
    if not command or len(command.splitlines()) != 1 or len(command) > 64:
        command = "stop"
    try:
        timeout = int(lim.get("stop_timeout") or default_timeout)
    except (TypeError, ValueError):
        timeout = default_timeout
    ignored = lim.get("ignored_exits")
    if ignored is None:
        ignored = [0]
    codes = set()
    for code in ignored if isinstance(ignored, (list, tuple)) else str(ignored).split(","):
        try:
            codes.add(int(str(code).strip()))
        except ValueError:
            continue
    restart = lim.get("crash_restart")
    return {"stop_command": command, "stop_timeout": max(10, min(1800, timeout)),
            "ignored_exits": sorted(codes),
            "crash_restart": (bool(spec.get("auto_start")) or _sold(spec))
            if restart is None else bool(restart)}


MAX_DOWNLOAD = 1024 * 1024 * 1024

_UUID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,63}$")
_DONE = re.compile(r'Done \([0-9.]+s\)! For help')
_JOINED = re.compile(r"\]: ([A-Za-z0-9_]{2,16}) joined the game")
_LEFT = re.compile(r"\]: ([A-Za-z0-9_]{2,16}) left the game")
# The reply to `list`, both shapes:
#   There are 2 of a max of 20 players online: Alice, Bob     (1.13+)
#   There are 2/20 players online:                            (1.12 and older;
#   Alice, Bob                                                 names on the next line)
_LIST = re.compile(r"There are (\d+) ?(?:of a max(?: of)? (\d+)|/ ?(\d+)) players online:?(.*)$",
                   re.I)
_LIST_NAMES = re.compile(r"\]:\s*(.*)$")
_PLAYER = re.compile(r"^[A-Za-z0-9_]{1,16}$")
PING_EVERY = 30        # seconds between server list pings
# How often the sampler reads every running server's CPU and memory. Requests
# read its last reading; none of them waits on Docker.
SAMPLE_EVERY = 5
SAMPLE_TIMEOUT = 10
LIST_EVERY = 120       # the most often `list` is sent to settle a disagreement


# What a server on the other side of the wall is called (the panel's
# app/wall.py): that it is there, and nothing about it.
SOMEBODY = "another server on this machine"


def _sold(spec: dict) -> bool:
    """A sold server: it draws on the commercial pool, and is kept apart
    from every other server here -- its port is its own, nobody is told its
    name, and nobody's "switch" stops it."""
    return pools.pool_of(spec) == pools.COMMERCIAL


def count_mods(folder: Path) -> int:
    """The jars in a server's mods folder, through the jail: what its heap
    is sized for (agent/memory.py). None there, or no such folder: 0."""
    try:
        listed = files.list_dir(folder, memory.MODS_DIR)
    except (files.JailError, OSError):
        return 0
    return sum(1 for name, e in listed.items()
               if not e.get("dir") and not e.get("link") and name.lower().endswith(".jar"))


def _port_range(value) -> list[int]:
    try:
        lo, hi = (int(v) for v in value)
    except (TypeError, ValueError):
        return [25500, 25600]
    return [lo, hi] if 1024 <= lo <= hi <= 65535 else [25500, 25600]


def _ram_mb() -> int:
    try:
        import psutil
        return int(psutil.virtual_memory().total // 1048576)
    except Exception:       # noqa: BLE001
        return 0


def set_properties_port(folder: Path, old: int, new: int) -> None:
    """server-port (and a query.port that followed it) set to `new`, in the
    server's own server.properties, through the jail."""
    try:
        text = files.read_text(folder, "server.properties")
    except (files.JailError, OSError):
        text = ""
    out, seen = [], False
    for line in text.splitlines():
        key = line.split("=", 1)[0].strip()
        if key == "server-port":
            line, seen = f"server-port={new}", True
        elif key == "query.port" and line.split("=", 1)[-1].strip() in ("", str(old)):
            line = f"query.port={new}"
        out.append(line)
    if not seen:
        out.append(f"server-port={new}")
    files.write_bytes(folder, "server.properties", ("\n".join(out) + "\n").encode())


def check_uuid(value: str) -> str:
    if not _UUID.match(value or ""):
        raise RuntimeError_(f"{value!r} is not a server id", 400)
    return value


class _Follower(asyncio.Queue):
    """A follower's queue that also knows how much is waiting in it."""

    def _init(self, maxsize: int) -> None:
        super()._init(maxsize)
        self.waiting = 0

    def _put(self, item) -> None:
        super()._put(item)
        self.waiting += len(item[1])

    def _get(self):
        item = super()._get()
        self.waiting -= len(item[1])
        return item


class Console:
    """A ring buffer of output lines and the websockets following it.

    Every line is numbered: `seq` is the number of the newest, counting from
    1 since the agent started. A follower that knows the last number it saw
    asks for what came after it (`since`), so a full ring no longer means
    the whole ring again on every poll -- only when the follower has fallen
    so far behind that its line has left the ring.
    """

    def __init__(self):
        self.lines: collections.deque[str] = collections.deque(maxlen=CONSOLE_LINES)
        self.chars = 0              # in the ring now
        self.subscribers: set[asyncio.Queue] = set()
        self.seq = 0
        # A follower too slow to keep up loses lines rather than holding the
        # server up: counted, and that follower is sent the ring afresh.
        self.dropped = 0
        self.overflowed: set[asyncio.Queue] = set()

    def since(self, after: int) -> tuple[list[str], bool]:
        """The lines numbered after `after`, and whether the follower has to
        start over (its line has left the ring, or it is from before a
        restart of the agent and ahead of the count)."""
        new = self.seq - after
        if after < 0 or new < 0 or new > len(self.lines):
            return list(self.lines), True
        return (list(self.lines)[-new:] if new else []), False

    def feed(self, line: str) -> None:
        if len(self.lines) == self.lines.maxlen:
            self.chars -= len(self.lines[0])        # the append drops it
        self.lines.append(line)
        self.chars += len(line)
        # The newest line always stays, however long it is.
        while self.chars > CONSOLE_CHARS and len(self.lines) > 1:
            self.chars -= len(self.lines.popleft())
        self.seq += 1
        for q in list(self.subscribers):
            try:
                if q.waiting + len(line) > CONSOLE_CHARS and not q.empty():
                    raise asyncio.QueueFull
                q.put_nowait((self.seq, line))
            except asyncio.QueueFull:
                self.dropped += 1
                self.overflowed.add(q)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = _Follower(maxsize=5000)
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subscribers.discard(q)
        self.overflowed.discard(q)


class Server:
    def __init__(self, uuid: str, spec: dict):
        self.uuid = uuid
        self.spec = spec
        self.state = "offline"      # offline starting running stopping crashed installing
        self.running = None
        self.console = Console()
        self.started_at: float | None = None
        self.stopping = False
        self.crashes: collections.deque[float] = collections.deque(maxlen=10)
        self.players: set[str] = set()
        # When each online player joined, as seen by this agent. A player
        # found by a ping or a `list` rather than a join line gets the time
        # they were found, flagged as such.
        self.sessions: dict[str, dict] = {}
        self.player_source = "log"
        self.ping: dict | None = None
        self.pinged_at = 0.0
        self.listed_at = 0.0
        self.list_names_next = False
        self.restart_task: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        # The host ports it holds while it runs: the game port and its
        # add-ons'. Servers may share a port; only one may hold it at once.
        self.published: set[int] = set()
        # Port: automatic -- ports a bind was refused on this start, and how
        # many times it has moved on.
        self.refused_ports: set[int] = set()
        self.port_tries = 0
        # How it last ended: {"code", "oom", "at", "asked"} -- asked is True
        # when someone stopped it. Kept until the next start.
        self.last_exit: dict | None = None
        # A person was told this start takes the house pool past its size and
        # chose to start anyway. For that one start (agent/pools.py).
        self.over_pool = False
        # Set by the pool check when THIS start goes past the house pool: it
        # is then only made inside the house's kernel group (_launch).
        self.past_pool = False
        # Memory (agent/memory.py). The heap this start was given and the
        # mods it was sized for (a sold server's; None for the house's,
        # whose heap is whatever its owner typed); what is left before its
        # limit, reading by reading; and the last time memory stopped or
        # restarted it -- kept across the restart, so it can still be said.
        self.heap_mb: int | None = None
        self.mods = 0
        self.guard = memory.Guard()
        self.memory_event: dict | None = None
        self.memory_task: asyncio.Task | None = None

    def set_players(self, names: set[str], source: str) -> None:
        now = time.time()
        for gone in self.players - names:
            self.sessions.pop(gone, None)
        for name in names - self.players:
            self.sessions[name] = {"since": now, "exact": False}
        self.players = set(names)
        self.player_source = source

    def clear_players(self) -> None:
        self.players.clear()
        self.sessions.clear()
        self.ping = None


def disk_mode(cfg: AgentConfig) -> tuple[str, str | None]:
    """How disk limits are kept on this node, and why not by the kernel
    when they are not (agent/quotas.py)."""
    wanted = cfg.disk_quota
    if wanted in ("watchdog", "none"):
        return wanted, None
    try:
        cfg.servers_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    why = quotas.probe(cfg.servers_root)
    if why is None:
        return "kernel", None
    if wanted != "auto":
        log.error("disk_quota = %r, but the kernel cannot keep the limits here: %s. "
                  "The watchdog keeps them meanwhile.", wanted, why)
    return "watchdog", why


class Supervisor:
    def __init__(self, cfg: AgentConfig, runtime, events):
        self.cfg = cfg
        self.runtime = runtime
        self.events = events
        self.servers: dict[str, Server] = {}
        self.installs: dict[str, dict] = {}
        self.backup_jobs: dict[str, dict] = {}
        self.backup_locks: dict[str, asyncio.Lock] = {}
        # Backups kept off the machine (agent/offsite.py), started by the panel.
        from agent.offsite import Offsite
        self.offsite = Offsite(self)
        self.specs_dir = cfg.state_dir / "servers"
        # The sampler's latest CPU and memory reading per running server.
        self.samples: dict[str, dict] = {}
        # The disk watchdog's last measure per server: (bytes, when).
        self.disk_seen: dict[str, tuple[int, float]] = {}
        # The boot queue (see _start): servers booting now, each holding a
        # slot, and servers waiting for one.
        self.boot_slots = asyncio.Semaphore(max(1, int(cfg.max_concurrent_boots)))
        self.install_slots = asyncio.Semaphore(max(1, int(cfg.max_concurrent_installs)))
        self.booting: dict[str, asyncio.Task] = {}
        self.queued: dict[str, asyncio.Task] = {}
        # Mods the node downloads itself, by SHA-1, shared by every server.
        self.cache = downloads.Cache(cfg.state_dir / "cache", cfg.download_cache_gb)
        # The RAM split the panel set for this machine (agent/pools.py), and
        # when Docker was last asked how it arranges cgroups.
        self.pools = pools.Pools(cfg.state_dir, cfg.cgroup_root)
        self._cgroups_asked = 0.0
        # The closed network sold servers run on (agent/soldnet.py). None on
        # the process runtime, which isolates nothing.
        self.soldnet = getattr(runtime, "soldnet", None)
        # What each sold server's heap has given back after a kill
        # (agent/memory.py).
        self.trims = memory.Trims(cfg.state_dir)
        # How disk limits are kept: by the kernel (agent/quotas.py) where it
        # can, else by the watchdog alone; and why not, when not.
        self.disk_mode, self.disk_why = disk_mode(cfg)
        self.quotas = (quotas.Kernel(cfg.servers_root, cfg.state_dir)
                       if self.disk_mode == "kernel" else None)
        self.quota_problems: dict[str, str] = {}

    # --- desired state -----------------------------------------------------------

    def load(self) -> None:
        self.specs_dir.mkdir(parents=True, exist_ok=True)
        self.pools.load()
        self.trims.load()
        for path in self.specs_dir.glob("*.json"):
            try:
                spec = json.loads(path.read_text(encoding="utf-8"))
                self.servers[spec["uuid"]] = Server(spec["uuid"], spec)
            except (ValueError, KeyError) as e:
                log.warning("ignoring %s: %s", path, e)

    async def prepare_images(self) -> None:
        """Fetch the runtime image of each Java version this node's servers
        use, in the background and one at a time, so a server's first start
        does not wait on a pull -- or minutes on a local build. Only those
        versions: a node of Java 21 packs never fetches Java 8. A start that
        comes while one is fetching waits for that fetch, and says so."""
        prepare = getattr(self.runtime, "prepare", None)
        if prepare is None:
            return              # the process runtime uses the node's own Java
        for image in sorted({self.cfg.image_for(s.spec.get("java_major"))
                             for s in self.servers.values()}):
            try:
                await prepare(image)
            except Exception as e:      # noqa: BLE001 -- the start tries again, and says why
                log.warning("could not prepare %s: %s", image, e)

    def folder(self, uuid: str) -> Path:
        return self.cfg.server_dir(check_uuid(uuid))

    def get(self, uuid: str) -> Server:
        srv = self.servers.get(check_uuid(uuid))
        if srv is None:
            raise RuntimeError_(f"no server {uuid} on this node", 404)
        return srv

    def put(self, uuid: str, spec: dict, *, strict: bool = True) -> dict:
        """Create or update a server's spec. Idempotent.

        `strict` False is the agent's own reconcile: a record the panel
        already holds is never refused here (the boot picks one auto-start
        server per port instead), or a server could drop off its node."""
        uuid = check_uuid(uuid)
        clean = {
            "uuid": uuid,
            "name": str(spec.get("name") or uuid)[:120],
            "port": int(spec["port"]),
            "java_major": int(spec["java_major"]) if spec.get("java_major") else None,
            "execution_command": str(spec.get("execution_command") or ""),
            "memory_mb": int(spec.get("memory_mb") or 2048),
            "limits": dict(spec.get("limits") or {}),
            # Whose memory it draws on: one of two words, and the house's
            # for anything else (agent/pools.py).
            "pool": pools.pool_of(spec),
            "auto_start": bool(spec.get("auto_start")),
            # The panel says this server is not being paid for. It is
            # started for nobody: not for a request, and not by this agent
            # after a crash or at boot (`_checks`).
            "suspended": bool(spec.get("suspended")),
            # "Port: automatic": at each start, the last port if it is free,
            # otherwise the first free one in port_range (the panel's
            # GAME_PORT_RANGE). Written into server.properties and reported.
            "port_auto": bool(spec.get("port_auto")),
            "port_range": _port_range(spec.get("port_range")),
        }
        if not 1024 <= clean["port"] <= 65535:
            raise RuntimeError_("the port must be between 1024 and 65535", 400)
        # Several servers may share a port (one public address, switched
        # between); one runs at a time, checked at start. Only one of them
        # may start by itself, or which one comes up would be a race.
        if clean["auto_start"] and strict:
            for other in self.servers.values():
                if (other.uuid != uuid and other.spec.get("port") == clean["port"]
                        and other.spec.get("auto_start")):
                    if _sold(other.spec) or _sold(clean):
                        raise RuntimeError_(
                            f"{SOMEBODY.capitalize()} already starts by itself on "
                            f"port {clean['port']}.", 409)
                    raise RuntimeError_(
                        f"{other.spec.get('name')} already starts by itself on port "
                        f"{clean['port']}; only one server on a port can.", 409,
                        conflict=self._who(other, clean["port"]))
        folder = self.folder(uuid)
        folder.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "chown"):
            try:
                os.chown(folder, self.cfg.container_uid, self.cfg.container_gid)
            except PermissionError:
                pass            # a non-root dev agent; the container user is us
        self.specs_dir.mkdir(parents=True, exist_ok=True)
        self._save(uuid, clean)
        srv = self.servers.get(uuid)
        if srv is None:
            srv = self.servers[uuid] = Server(uuid, clean)
        else:
            srv.spec = clean
        self._keep_disk_later(uuid)
        return self.describe(srv)

    # --- the kernel's disk limits (agent/quotas.py) ---------------------------------

    def keep_disk(self, uuid: str) -> dict | None:
        """The server's folder made its own quota project and its hard limit
        set from its spec. Blocking (the first time it walks the folder):
        run on a thread. None when the kernel does not keep limits here."""
        srv = self.servers.get(uuid)
        if self.quotas is None or srv is None:
            return None
        try:
            done = self.quotas.keep(uuid, self.folder(uuid), limits_of(srv.spec)["disk_mb"])
        except (OSError, quotas.QuotaError) as e:
            self.quota_problems[uuid] = str(e)
            log.warning("disk limit of %s not set by the kernel: %s", uuid, e)
            return None
        self.quota_problems.pop(uuid, None)
        return done

    def _keep_disk_later(self, uuid: str) -> None:
        if self.quotas is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.keep_disk(uuid)
            return
        loop.create_task(asyncio.to_thread(self.keep_disk, uuid))

    async def keep_disks(self) -> None:
        """At start: every server's folder given its project and limit (the
        first start after quotas came on walks each folder once)."""
        for uuid in list(self.servers):
            await asyncio.to_thread(self.keep_disk, uuid)

    def disk_report(self) -> dict:
        return {"mode": self.disk_mode, "why": self.disk_why,
                "problems": len(self.quota_problems)}

    async def delete(self, uuid: str, delete_files: bool) -> None:
        srv = self.get(uuid)
        waiting = self.queued.pop(uuid, None)
        if waiting is not None:
            waiting.cancel()
        # Nothing this agent meant to do to it later may still happen: a
        # restart after a crash would start a server that is gone.
        self._call_off(srv)
        if srv.running is not None:
            srv.stopping = True
            await srv.running.kill()
        await self.runtime.remove(uuid)
        if _sold(srv.spec) and hasattr(self.runtime, "drop_network"):
            try:
                await self.runtime.drop_network(uuid)
            except Exception as e:      # noqa: BLE001 -- tidied at the next start
                log.warning("server %s's network was not removed: %s", uuid, e)
        self.servers.pop(uuid, None)
        self.trims.forget(uuid)
        try:
            (self.specs_dir / f"{uuid}.json").unlink()
        except FileNotFoundError:
            pass
        if delete_files:
            folder = self.folder(uuid)
            if folder.exists():
                import shutil
                shutil.rmtree(folder)
        if self.quotas is not None:
            await asyncio.to_thread(self.quotas.forget, uuid)
        self.disk_seen.pop(uuid, None)

    def describe(self, srv: Server) -> dict:
        return {**srv.spec, "state": srv.state,
                "running": srv.running is not None,
                "started_at": srv.started_at,
                "players": sorted(srv.players),
                "sessions": {n: srv.sessions.get(n) for n in sorted(srv.players)},
                # Sockets following its console; the panel relays one per
                # server however many people are watching.
                "console_followers": len(srv.console.subscribers),
                "console_dropped": srv.console.dropped}

    # --- power ------------------------------------------------------------------

    @staticmethod
    def _who(other: "Server", port: int) -> dict:
        return {"server": other.uuid, "name": other.spec.get("name"), "port": port,
                "state": other.state}

    def holders(self, srv: Server, ports: set[int]) -> list[tuple[Server, int]]:
        """The other servers on this node running on any of these ports."""
        out = []
        for other in self.servers.values():
            if other.uuid == srv.uuid or other.running is None:
                continue
            shared = ports & (other.published or {int(other.spec["port"])})
            if shared:
                out.append((other, min(shared)))
        return out

    async def taken_ports(self, srv: Server) -> dict[int, str]:
        """Host ports in use right now by anything but this server: every
        container's published ports (Crafty's range, other apps), the other
        BlessForge servers running here, and any a bind was refused on."""
        taken: dict[int, str] = {}
        try:
            mine = self.runtime.container(srv.uuid) if hasattr(self.runtime, "container") \
                else None
            for port, who in (await self.runtime.host_ports()).items():
                if who != mine:
                    taken[port] = who
        except Exception as e:      # noqa: BLE001 -- the start's bind is the last word
            log.warning("could not list host ports: %s", e)
        for other in self.servers.values():
            if other.uuid == srv.uuid:
                continue
            # Named between two of the house's own servers; across the wall
            # only "another server" (the name is not this one's to read).
            who = SOMEBODY if _sold(other.spec) or _sold(srv.spec) \
                else other.spec.get("name") or other.uuid
            if other.running is not None:
                for port in other.published or {int(other.spec["port"])}:
                    taken[port] = who
            elif _sold(other.spec):
                # A sold server's port is its own, running or not.
                taken.setdefault(int(other.spec["port"]), who)
        for port in srv.refused_ports:
            taken.setdefault(port, "a program on this machine")
        return taken

    async def next_free_port(self, srv: Server, taken: dict[int, str] | None = None
                             ) -> int | None:
        """The first free port: in this server's range if any is free there,
        otherwise the nearest free one above it, then below it -- preferring
        ports no other server on this node is set to.

        Only inside the range used to count. Crafty publishes all of
        25500-25600 whether its servers use them or not, which is also
        BlessForge's default range, so on a machine still running Crafty
        there was never a port to offer and Port: automatic always failed.
        A port outside the range runs; whether players outside can reach it
        is a forwarding question, and the console says so."""
        taken = taken if taken is not None else await self.taken_ports(srv)
        lo, hi = srv.spec.get("port_range") or [25500, 25600]
        assigned = {int(o.spec["port"]) for o in self.servers.values() if o.uuid != srv.uuid}
        for ports in (range(lo, hi + 1), range(hi + 1, 65536), range(lo - 1, 1023, -1)):
            free = [p for p in ports if p not in taken]
            if free:
                return next((p for p in free if p not in assigned), free[0])
        return None

    def outside_range(self, srv: Server, port: int) -> bool:
        lo, hi = srv.spec.get("port_range") or [25500, 25600]
        return not lo <= port <= hi

    async def _choose_port(self, srv: Server) -> None:
        """Port: automatic. The last port if it is free, otherwise the first
        free one in the range, written into server.properties through the
        jail and reported (port_changed) so the panel updates its record."""
        taken = await self.taken_ports(srv)
        current = int(srv.spec["port"])
        if current not in taken:
            return
        chosen = await self.next_free_port(srv, taken)
        if chosen is None:
            raise RuntimeError_("Every port from 1024 up is in use on this machine.", 409)
        await asyncio.to_thread(set_properties_port, self.folder(srv.uuid), current, chosen)
        srv.spec = {**srv.spec, "port": chosen}
        self._save(srv.uuid, srv.spec)
        lo, hi = srv.spec.get("port_range") or [25500, 25600]
        srv.console.feed(f"[BlessForge] Port {current} is taken (by {taken[current]}); "
                         f"this server runs on {chosen} instead."
                         + (f" That is outside {lo}-{hi}, the ports forwarded to this "
                            "machine: forward it too for players outside your network."
                            if self.outside_range(srv, chosen) else ""))
        self.events.emit("port_changed", srv.uuid, port=chosen, previous=current)

    def _save(self, uuid: str, spec: dict) -> None:
        tmp = self.specs_dir / f"{uuid}.json.tmp"
        tmp.write_text(json.dumps(spec, indent=1), encoding="utf-8")
        tmp.replace(self.specs_dir / f"{uuid}.json")

    async def _ports_of(self, srv: Server) -> tuple[list[dict], set[int]]:
        game_port = int(srv.spec["port"])
        if _sold(srv.spec):
            # A sold server opens the one port it was given. An add-on's port
            # is whatever a file in its folder says, and its customer writes
            # that file: publishing it would let them take any free port on
            # the machine, another customer's among them.
            return [], {game_port}
        # Reads config files out of the folder: on a thread, like all file work.
        extra = await asyncio.to_thread(addons.detect, self.folder(srv.uuid), game_port)
        return extra, {game_port} | {int(a["port"]) for a in extra}

    async def power(self, uuid: str, action: str, confirm: bool = False) -> dict:
        srv = self.get(uuid)
        if action == "switch":
            # Stop whichever server holds this one's port -- the normal stop,
            # with its save timeout -- wait for it to exit, then start this.
            _extra, ports = await self._ports_of(srv)
            holders = self.holders(srv, ports)
            if _sold(srv.spec) or any(_sold(o.spec) for o, _p in holders):
                # Switching stops somebody else's server. Between the house's
                # own that is the point; across the wall it is never right.
                raise RuntimeError_(
                    f"{SOMEBODY.capitalize()} holds that port, and it is not "
                    "this server's to stop.", 409)
            for other, _port in holders:
                await self.power(other.uuid, "stop")
            action = "start"
        if action in ("start", "restart"):
            srv.refused_ports.clear()
            srv.port_tries = 0
        try:
            async with srv.lock:
                if action in ("start", "restart"):
                    # "Start anyway" is this request's and this start's: set
                    # with the lock held, so it cannot leak into another
                    # request's start, and taken away again below.
                    srv.over_pool = bool(confirm)
                if action == "start":
                    await self._start(srv)
                elif action == "stop":
                    await self._stop(srv)
                elif action == "restart":
                    await self._stop(srv)
                    await self._start(srv)
                elif action == "kill":
                    if srv.running is not None:
                        srv.stopping = True
                        await srv.running.kill()
                else:
                    raise RuntimeError_(f"unknown power action {action!r}", 400)
        finally:
            # A start that is waiting for a boot slot keeps the answer until
            # it has started or failed (_start_queued). Anything later -- a
            # restart after a crash, an auto-start -- never inherits it.
            if action in ("start", "restart") and srv.uuid not in self.queued:
                srv.over_pool = False
        return self.describe(srv)

    async def _start(self, srv: Server) -> None:
        """Start it now if a boot slot is free, otherwise queue it.

        Five modded JVMs booting at once saturate the CPU and the disk of a
        small box, and every one of them boots slower than it would one
        after another. A node boots at most `max_concurrent_boots` servers
        at a time: a slot is held from the container start until the server
        says "Done" (or exits, or `boot_timeout` passes). A start with no
        free slot is queued -- the request answers at once, the console says
        it is waiting -- and the server starts when one frees up. Every
        refusal (no command, a port another server holds) still comes back
        on the request itself, checked before it queues.
        """
        if srv.running is not None or srv.uuid in self.queued:
            return
        await self._checks(srv)
        if self.boot_slots.locked():
            # Locked means every slot is held. Counting `booting` said "0
            # servers booting" when the holders were still mid-launch.
            n = max(1, int(self.cfg.max_concurrent_boots))
            srv.state = "queued"
            srv.console.feed(f"[BlessForge] Waiting to start ({n} server"
                             f"{'' if n == 1 else 's'} booting)")
            self.events.emit("status", srv.uuid, state="queued")
            self.queued[srv.uuid] = asyncio.create_task(self._start_queued(srv))
            return
        await self.boot_slots.acquire()
        try:
            await self._launch(srv)
        except BaseException:
            self.boot_slots.release()
            raise
        self._hold_slot(srv)

    async def _start_queued(self, srv: Server) -> None:
        try:
            await self.boot_slots.acquire()
        except asyncio.CancelledError:
            return
        self.queued.pop(srv.uuid, None)
        held = False
        try:
            async with srv.lock:
                if srv.state != "queued" or srv.running is not None:
                    return
                try:
                    await self._checks(srv)     # things may have moved meanwhile
                    await self._launch(srv)
                    held = True
                except Exception as e:      # noqa: BLE001 -- nobody is waiting on it
                    srv.state = "offline"
                    srv.console.feed(f"[BlessForge] Could not start: {e}")
                    self.events.emit("status", srv.uuid, state="offline", error=str(e))
        finally:
            srv.over_pool = False       # one start's answer, now used
            if held:
                self._hold_slot(srv)
            else:
                self.boot_slots.release()

    def _hold_slot(self, srv: Server) -> None:
        """Keep the boot slot until it is up (or gone, or slow past the
        timeout), then hand it to the next server waiting."""
        async def hold():
            deadline = time.time() + self.cfg.boot_timeout
            try:
                while srv.state == "starting" and srv.running is not None \
                        and time.time() < deadline:
                    await asyncio.sleep(0.25)
            finally:
                self.booting.pop(srv.uuid, None)
                self.boot_slots.release()
        self.booting[srv.uuid] = asyncio.create_task(hold())

    async def refresh_cgroups(self, force: bool = False) -> None:
        """Ask Docker how it arranges cgroups (driver, version): what decides
        whether the pools' kernel groups can be used here. Asked again every
        few minutes -- it changes only when Docker is reconfigured."""
        ask = getattr(self.runtime, "cgroup_info", None)
        if ask is None:
            return                  # the process runtime: no containers, no groups
        if not force and time.monotonic() - self._cgroups_asked < 300:
            return
        self._cgroups_asked = time.monotonic()
        try:
            self.pools.set_docker(await asyncio.wait_for(ask(), 10))
        except Exception as e:      # noqa: BLE001 -- not knowing means no kernel groups
            log.warning("could not ask Docker about its cgroups: %s", e)
            self.pools.set_docker(None)

    def kernel_verify(self) -> bool:
        """Whether the kernel is holding the pools apart, read now."""
        return self.pools.verify([
            getattr(s.running, "cgroup_parent", "") for s in self.servers.values()
            if s.running is not None and pools.pool_of(s.spec) == pools.HOUSE])

    def placed(self, srv: Server) -> dict:
        """The server's spec with its pool's kernel group, where this
        machine has them, for the container about to be made."""
        parent = self.pools.parent_for(pools.pool_of(srv.spec))
        # Decided here and nowhere else: a spec never names its own group.
        spec = {k: v for k, v in srv.spec.items() if k != "cgroup_parent"}
        return {**spec, **({"cgroup_parent": parent} if parent else {})}

    def committed_mb(self, but: str | None = None, pool: str | None = None) -> int:
        """The memory this node has promised: the limits of every server
        running, booting or waiting to boot -- of one pool, if named."""
        return sum(limits_of(s.spec)["memory_mb"] for s in self.servers.values()
                   if s.uuid != but and (s.running is not None or s.uuid in self.queued)
                   and (pool is None or pools.pool_of(s.spec) == pool))

    async def _pool_check(self, srv: Server) -> None:
        """Refuse a start its pool does not hold (agent/pools.py)."""
        pool = pools.pool_of(srv.spec)
        srv.past_pool = False
        # What the kernel holds is read now, not remembered: "start anyway"
        # is allowed on that reading alone.
        await self.refresh_cgroups()
        self.kernel_verify()
        if pool == pools.COMMERCIAL and self.cfg.memory_mode == "soft":
            # The panel does not sell on such a node; if its mode was changed
            # afterwards, this is where that is caught.
            raise RuntimeError_(
                "This machine gives its servers no hard memory limit (memory_mode = "
                "\"soft\" in agent.toml), so nothing would hold a sold server to its "
                "size. It was not started.", 409)
        verdict = self.pools.verdict(pool, self.committed_mb(but=srv.uuid, pool=pool),
                                     limits_of(srv.spec)["memory_mb"],
                                     confirm=srv.over_pool)
        if verdict is None:
            return
        if verdict["allowed"]:
            srv.past_pool = True
            srv.console.feed("[BlessForge] Started past the house pool, as asked: "
                             f"{verdict['running_mb'] + verdict['server_mb']} MB of "
                             f"{verdict['pool_mb']} MB")
            return
        raise RuntimeError_(pools.refusal(verdict), 409, pool=verdict)

    def sells(self) -> bool:
        """Whether this machine has, or may be given, a sold server: a
        commercial pool is set for it, or a sold server is already here."""
        split = self.pools.split or {}
        return bool(split.get("configured") and int(split.get("commercial_mb") or 0) > 0) \
            or any(_sold(s.spec) for s in self.servers.values())

    def sold_network(self) -> dict:
        """What is known about the closed network, for the panel: never
        waits. A machine that sells is looked at in the background, so the
        answer is there the next time this is asked."""
        report = soldnet.peek(self.soldnet)
        if self.soldnet is not None and self.sells():
            self.soldnet.look_soon()
        # Sold servers running somewhere else than on it: started before
        # this agent knew the network, and open until they are restarted.
        report["outside"] = sum(
            1 for s in self.servers.values()
            if s.running is not None and _sold(s.spec) and self.soldnet is not None
            and getattr(s.running, "network", soldnet.server_network(s.uuid))
            != soldnet.server_network(s.uuid))
        return report

    async def _network_check(self, srv: Server) -> None:
        """Refuse to start a sold server on a network that is not proven
        closed (agent/soldnet.py). The runtime asks again where the
        container is made; asked here first, the refusal comes before the
        boot queue, with a line in the server's own console."""
        if not _sold(srv.spec) or self.soldnet is None:
            return
        try:
            await self.soldnet.require()
        except RuntimeError_:
            srv.console.feed("[BlessForge] " + soldnet.NOT_READY)
            raise

    async def _checks(self, srv: Server) -> None:
        if srv.spec.get("suspended"):
            # Every start passes here: a request's, a queued one, a restart
            # after a crash, an auto-start at boot.
            srv.console.feed("[BlessForge] Not started: this server is suspended.")
            raise RuntimeError_("This server is suspended.", 409, suspended=True)
        if srv.state == "installing":
            raise RuntimeError_("an install is running on this server", 409)
        await self._network_check(srv)
        await self._pool_check(srv)
        if self.cfg.refuse_overcommit:
            total = _ram_mb()
            need = self.committed_mb(but=srv.uuid) + limits_of(srv.spec)["memory_mb"]
            if total and need > total:
                raise RuntimeError_(
                    f"Starting this server would commit {need} MB of this node's "
                    f"{total} MB, and this node does not overcommit.", 409,
                    overcommit={"committed_mb": need - limits_of(srv.spec)["memory_mb"],
                                "server_mb": limits_of(srv.spec)["memory_mb"],
                                "total_mb": total})
        argv_of(srv.spec.get("execution_command") or "")      # 409 if none
        if srv.spec.get("port_auto"):
            await self._choose_port(srv)
        # Another server on this node holding its port (or an add-on's)
        # refuses the start, naming it -- servers may share a port, one at
        # a time.
        _extra, ports = await self._ports_of(srv)
        for other in self.servers.values():
            # A port a sold server is set to is that server's, running or
            # not: nobody else starts on it (and no two sold servers are
            # ever given the same one).
            if other.uuid != srv.uuid and _sold(other.spec) \
                    and int(other.spec["port"]) in ports:
                port = int(other.spec["port"])
                srv.console.feed(f"[BlessForge] Port {port} is set aside for "
                                 f"{SOMEBODY}.")
                raise RuntimeError_(
                    f"Port {port} is set aside for {SOMEBODY}. Give this server "
                    "another port.", 409)
        held = self.holders(srv, ports)
        if held and (_sold(srv.spec) or _sold(held[0][0].spec)):
            port = held[0][1]
            srv.console.feed(f"[BlessForge] Port {port} is in use by {SOMEBODY}.")
            raise RuntimeError_(f"Port {port} is in use by {SOMEBODY}.", 409)
        if held:
            other, port = held[0]
            srv.console.feed(f"[BlessForge] Port {port} is in use by "
                             f"{other.spec.get('name')}, which is running.")
            raise RuntimeError_(
                f"Port {port} is in use by {other.spec.get('name')}, which is running. "
                "Only one of them can run at a time: switch to this server to stop it "
                "and start this one.", 409, conflict=self._who(other, port))

    async def _launch(self, srv: Server) -> None:
        """The container start itself, with a boot slot held."""
        # The ports its add-ons open (Geyser, Voice Chat, a web map), read
        # from the folder at every start so a mod added since is picked up.
        extra, ports = await self._ports_of(srv)
        srv.stopping = False
        srv.last_exit = None
        srv.state = "starting"
        srv.clear_players()
        srv.console.feed(f"[BlessForge] Starting {srv.spec.get('name')}")
        on_output, on_exit = self._handlers(srv)

        for a in extra:
            srv.console.feed(f"[BlessForge] Publishing {a['what']} on port "
                             f"{a['port']}/{a['proto']} "
                             f"({a['from'] or 'its default; it has not run yet'})")
        spec = self.placed(srv)
        if srv.past_pool and not spec.get("cgroup_parent"):
            # Allowed past the house pool a moment ago because the kernel
            # holds the pools -- and now there is no group to put it in.
            srv.state = "offline"
            raise RuntimeError_(
                "This machine's pool groups went away while this server was starting, "
                "so it was not started past the house pool.", 409)
        srv.guard.reset()
        fitted = await self._fit_memory(srv)
        try:
            srv.running = await self.runtime.start({**spec, **fitted, "addon_ports": extra},
                                                   self.folder(srv.uuid),
                                                   on_output, on_exit)
        except RuntimeError_ as e:
            srv.state = "offline"
            taken = e.extra.get("taken")
            if taken and srv.spec.get("port_auto") and srv.port_tries < 5:
                # A program on the host (not a container) holds it: only the
                # bind could say so. The next free one, then.
                srv.port_tries += 1
                srv.refused_ports.add(int(taken))
                await self._checks(srv)
                return await self._launch(srv)
            if taken:
                nxt = await self.next_free_port(srv)
                if nxt:
                    e.extra["next_free"] = nxt
                    e.args = (f"{e} The next free port is {nxt}"
                              + (" (outside the forwarded range)"
                                 if self.outside_range(srv, nxt) else "") + ".",)
            raise
        except Exception:
            srv.state = "offline"
            raise
        srv.started_at = time.time()
        srv.published = ports
        self.events.emit("status", srv.uuid, state="starting")

    # --- memory (agent/memory.py) ------------------------------------------------

    def _holds_memory(self, srv: Server) -> bool:
        """Whether this server has a hard memory limit to live inside."""
        return self.cfg.memory_mode == "hard"

    async def _fit_memory(self, srv: Server) -> dict:
        """A sold server's heap, set for this start to what fits the memory
        that was bought: the startup command and its argument files are
        corrected, and what Java may take outside the heap is bounded.
        Returns what this start's container is made with instead of the
        spec's own; nothing for one of the house's, whose heap is whatever
        its owner typed (the container follows it there: app/heap.py)."""
        srv.heap_mb = None
        if not _sold(srv.spec) or not self._holds_memory(srv):
            return {}
        folder = self.folder(srv.uuid)
        limit = limits_of(srv.spec)["memory_mb"]
        command = srv.spec.get("execution_command") or ""

        def read(path: str) -> str | None:
            try:
                return files.read_text(folder, path)
            except (files.JailError, OSError):
                return None

        def write(path: str, text: str) -> None:
            files.write_bytes(folder, path, text.encode())

        trim, own = self.trims.of(srv.uuid, limit), self.trims.own(srv.uuid)

        def work() -> tuple[int, dict]:
            mods = count_mods(folder)
            return mods, memory.fit(command, memory.target_mb(limit, mods, trim),
                                    read, write, own)

        try:
            srv.mods, out = await asyncio.to_thread(work)
            if out["chosen"]:
                self.trims.chose(srv.uuid, limit, out["heap_mb"], out["was_mb"])
            else:
                self.trims.theirs(srv.uuid)
        except Exception as e:      # noqa: BLE001 -- the limit still holds it
            log.warning("could not fit the heap of %s: %s", srv.uuid, e)
            srv.console.feed("[BlessForge] Could not check Java's heap against this "
                             "server's memory; starting it as it is set.")
            return {}
        srv.heap_mb = heap = out["heap_mb"]
        if out["changed"] and out["was_mb"] and out["was_mb"] != heap:
            srv.console.feed(f"[BlessForge] Java's heap is now {heap} MB (it was set to "
                             f"{out['was_mb']} MB). This server has {limit} MB in all, and "
                             "Java needs the rest of it for itself.")
        srv.console.feed(f"[BlessForge] Memory: {limit} MB in all, {heap} MB of it for the "
                         "game (Java's heap).")
        return {"execution_command": out["command"],
                "java_options": [*out["options"], *memory.native_options(limit, heap)]}

    def _watch_memory(self, srv: Server, reading: dict) -> None:
        """One memory reading of a running server, given to its guard."""
        hard = reading.get("mem_hard")
        if hard is None or not self._holds_memory(srv):
            return
        limit = limits_of(srv.spec)["memory_mb"]
        left = limit - int(hard) // 1048576
        sold = _sold(srv.spec)
        verdict = srv.guard.read(
            left, limit, mode=memory.guard_mode(srv.spec, sold),
            up_for=time.time() - (srv.started_at or time.time()),
            settled=srv.state == "running" and not srv.stopping)
        if verdict == memory.WARN:
            srv.console.feed(
                f"[BlessForge] This server is close to its memory limit: {max(0, left)} MB "
                f"left of {limit} MB. "
                + ("If it runs out it is restarted." if sold else
                   "If it runs out the kernel stops it: lower the heap, or give it "
                   "more room in Tune."))
            self.events.emit("memory_tight", srv.uuid, left_mb=max(0, left), limit_mb=limit)
        elif verdict == memory.RESTART:
            if srv.memory_task is None or srv.memory_task.done():
                srv.memory_task = asyncio.create_task(self._memory_restart(srv, left, limit))

    async def _memory_restart(self, srv: Server, left: int, limit: int) -> None:
        """The guard's restart: the players are told, the server is stopped
        the way a person would stop it (its world saved), and started again
        -- a sold server with a heap one step smaller, so that it is not
        back at the same edge in an hour."""
        async with srv.lock:
            running = srv.running
            if running is None or srv.state != "running" or srv.stopping:
                return
            srv.console.feed(
                f"[BlessForge] Almost out of memory: {max(0, left)} MB left of {limit} MB. "
                "Restarting it now, the proper way, with the world saved first -- "
                "rather than letting the system stop it mid-save.")
            try:
                await running.send("say Restarting in a few seconds to free memory. "
                                   "You can rejoin right after.")
            except Exception:       # noqa: BLE001 -- the restart still happens
                pass
            await asyncio.sleep(GUARD_NOTICE)
            if srv.running is not running or srv.stopping:
                return              # it went by itself, or somebody stopped it
            event = {"kind": "guard", "at": time.time(), "left_mb": max(0, left),
                     "limit_mb": limit}
            await self._stop(srv)
            if srv.running is not None:
                return              # it would not stop; the limit still holds it
            if (srv.last_exit or {}).get("oom"):
                # The kernel got there first, while it was saving: that is a
                # kill, said and learned from as one (_killed_for_memory).
                event = dict(srv.memory_event or event)
            elif _sold(srv.spec):
                event.update(self._learn(srv, limit))
            srv.memory_event = event
            self.events.emit("memory_restart", srv.uuid,
                             **{k: v for k, v in event.items() if k not in ("kind", "at")})
            try:
                await self._start(srv)
            except Exception as e:      # noqa: BLE001 -- nobody is waiting on it
                srv.console.feed(f"[BlessForge] Not restarted: {e}")
                self.events.emit("status", srv.uuid, state="offline", error=str(e))

    def _learn(self, srv: Server, limit: int) -> dict:
        """A sold server ran out, or all but: its heap gives a step back
        from the next start on. What it had and what it gets, for the
        console and the panel."""
        target_before, target_after, floor = self.trims.more(srv.uuid, limit, srv.mods)
        # What it really ran with: a smaller heap somebody chose stays
        # theirs until the sum comes down past it.
        before = srv.heap_mb or target_before
        return {"heap_before_mb": before, "heap_after_mb": min(before, target_after),
                "at_floor": floor}

    def _killed_for_memory(self, srv: Server) -> None:
        """The kernel stopped it for its limit: say so in words its owner
        can act on, and (a sold server) take the lesson."""
        limit = limits_of(srv.spec)["memory_mb"]
        event = {"kind": "kill", "at": time.time(), "limit_mb": limit}
        if not _sold(srv.spec) or not self._holds_memory(srv):
            srv.memory_event = event
            srv.console.feed(f"[BlessForge] The kernel killed the server: it used more than "
                             f"its {limit} MB memory limit. Java needs room beyond its heap; "
                             "lower the heap or raise the limit.")
            return
        learned = self._learn(srv, limit)
        srv.memory_event = {**event, **learned}
        before, after = learned["heap_before_mb"], learned["heap_after_mb"]
        if after < before:
            srv.console.feed(
                f"[BlessForge] The server ran out of memory and the system stopped it: "
                f"what it held came to more than its {limit} MB. Java's heap goes from "
                f"{before} MB to {after} MB, which leaves Java more room for itself.")
        elif learned["at_floor"]:
            srv.console.feed(
                f"[BlessForge] The server ran out of memory and the system stopped it: "
                f"what it held came to more than its {limit} MB. Its heap is already as "
                f"small as is useful ({after} MB), so the split is not the problem: what "
                "this server runs needs more memory than it has. Fewer or lighter mods "
                "and plugins, a shorter view distance, or a bigger server.")
        else:
            # A heap somebody set lower than the sum: it stays theirs until
            # the sum comes down past it.
            srv.console.feed(
                f"[BlessForge] The server ran out of memory and the system stopped it: "
                f"what it held came to more than its {limit} MB. Java's heap stays at the "
                f"{after} MB it is set to.")

    def _handlers(self, srv: Server):
        """The on_output and on_exit a runtime calls for this server."""
        def on_output(line: str) -> None:
            srv.console.feed(line)
            if srv.state == "starting" and _DONE.search(line):
                srv.state = "running"
                self.events.emit("status", srv.uuid, state="running")
            self._track_players(srv, line)

        async def on_exit(code: int | None, info: dict | None = None) -> None:
            await self._exited(srv, code, info or {})
        return on_output, on_exit

    # --- an agent restart --------------------------------------------------------

    async def adopt_running(self) -> list[str]:
        """Take back every server that kept running while the agent was away.

        The game servers are containers of their own, so an agent update or
        restart leaves them running. Before this, the agent knew nothing of
        them: an auto-start server was "started" again, which force-deleted
        its running container (killed unsaved), and the rest ran on with no
        console, shown as offline. Each one is re-attached, its console
        seeded from its last 2000 lines, and its state set from them.
        """
        find = getattr(self.runtime, "running_servers", None)
        if find is None:
            return []           # the process runtime: its children died with it
        try:
            found = await find()
        except Exception as e:      # noqa: BLE001 -- reported; nothing is touched
            log.warning("could not look for running servers: %s", e)
            return []
        adopted = []
        for uuid in sorted(found):
            srv = self.servers.get(uuid)
            if srv is None:
                self.events.emit("drift", uuid, problem="a container is running for a "
                                 "server this node has no spec for; left alone")
                continue
            if srv.running is not None:
                continue
            async with srv.lock:
                srv.state = "starting"
                srv.stopping = False
                srv.clear_players()
                srv.console.feed("[BlessForge] The agent restarted; this server kept "
                                 "running. Its console from before:")
                on_output, on_exit = self._handlers(srv)
                try:
                    srv.running, started = await self.runtime.adopt(srv.spec, on_output,
                                                                    on_exit)
                except Exception as e:      # noqa: BLE001
                    srv.state = "offline"
                    self.events.emit("drift", uuid, problem=f"could not re-attach: {e}")
                    continue
                srv.started_at = started or time.time()
                srv.console.feed("[BlessForge] Console re-attached.")
                if srv.state == "starting" and not self.boot_slots.locked():
                    # Still booting: it counts against the boot queue too.
                    await self.boot_slots.acquire()
                    self._hold_slot(srv)
            self.events.emit("status", uuid, state=srv.state, adopted=True)
            adopted.append(uuid)
        return adopted

    async def shutdown(self) -> None:
        """The agent is stopping. Docker servers are let go and keep running
        (the next agent re-adopts them); a process runtime's children would
        die with the agent, so those are stopped properly first."""
        if self.soldnet is not None:
            # A look at the closed network that is half done: let it finish
            # and take its two containers away with it.
            await self.soldnet.settle()
        for srv in list(self.servers.values()):
            self._call_off(srv)
            running = srv.running
            if running is None:
                continue
            detach = getattr(running, "detach", None)
            if detach is not None:
                try:
                    await detach()
                except Exception:       # noqa: BLE001
                    pass
                continue
            srv.stopping = True
            try:
                life = lifecycle_of(srv.spec, self.cfg.stop_timeout)
                await running.stop(min(life["stop_timeout"], 30), life["stop_command"])
            except Exception:       # noqa: BLE001
                pass

    def _call_off(self, srv: Server) -> None:
        """Whatever this agent was going to do to the server by itself --
        start it again after a crash, restart it for its memory -- is not
        done after all."""
        for name in ("restart_task", "memory_task"):
            task = getattr(srv, name)
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()
                setattr(srv, name, None)

    async def _stop(self, srv: Server) -> None:
        waiting = self.queued.pop(srv.uuid, None)
        if waiting is not None:
            waiting.cancel()
            srv.state = "offline"
            srv.console.feed("[BlessForge] No longer waiting to start")
            self.events.emit("status", srv.uuid, state="offline")
            return
        if srv.running is None:
            # Down after a crash and about to be started again by itself:
            # somebody pressing stop means "stay down".
            pending = srv.restart_task
            if pending is not None and not pending.done():
                self._call_off(srv)
                if srv.state == "crashed":
                    srv.console.feed("[BlessForge] It will not be restarted by itself: "
                                     "it was stopped.")
            return
        srv.stopping = True
        srv.state = "stopping"
        srv.console.feed("[BlessForge] Stopping")
        running = srv.running
        life = lifecycle_of(srv.spec, self.cfg.stop_timeout)
        await running.stop(life["stop_timeout"], life["stop_command"])
        for _ in range(100):
            if srv.running is None:
                return
            await asyncio.sleep(0.1)
        await running.kill()

    async def _exited(self, srv: Server, code: int | None, info: dict | None = None) -> None:
        # Up (it had logged "Done") before it exited: only then can an exit
        # code be a clean stop. A modded server that fails to start logs
        # "Failed to start the minecraft server" and exits 0.
        was_up = srv.state == "running"
        srv.running = None
        srv.started_at = None
        self.samples.pop(srv.uuid, None)
        srv.clear_players()
        oom = bool((info or {}).get("oom"))
        srv.last_exit = {"code": code, "oom": oom, "at": time.time(), "asked": srv.stopping}
        srv.guard.reset()
        if oom:
            self._killed_for_memory(srv)
        if srv.stopping:
            srv.state = "offline"
            srv.console.feed(f"[BlessForge] Stopped (exit code {code})")
            self.events.emit("status", srv.uuid, state="offline", exit_code=code)
            return
        life = lifecycle_of(srv.spec, self.cfg.stop_timeout)
        if was_up and code is not None and not oom and code in life["ignored_exits"]:
            # It stopped itself cleanly: /stop typed in the game, or a script
            # that exits with a code this server counts as clean.
            srv.state = "offline"
            srv.last_exit["asked"] = True
            srv.console.feed(f"[BlessForge] The server stopped itself (exit code {code}, "
                             "a clean stop for this server)")
            self.events.emit("status", srv.uuid, state="offline", exit_code=code)
            return
        now = time.time()
        srv.crashes.append(now)
        recent = [t for t in srv.crashes if now - t < CRASH_LOOP_WINDOW]
        srv.state = "crashed"
        srv.console.feed(f"[BlessForge] The server exited on its own (code {code})")
        if len(recent) >= CRASH_LOOP_COUNT:
            srv.console.feed("[BlessForge] It has crashed "
                             f"{len(recent)} times in {CRASH_LOOP_WINDOW // 60} minutes; "
                             "it will not be restarted until someone starts it.")
            self.events.emit("crash_loop", srv.uuid, exit_code=code, code=code, oom=oom,
                             crashes=len(recent))
            return
        # `code` and `oom` are what the panel passes on to whoever is
        # watching (app/agent_api.py); exit_code is the older name.
        self.events.emit("crash", srv.uuid, exit_code=code, code=code, oom=oom,
                         crashes=len(recent))
        if life["crash_restart"]:
            delay = CRASH_BACKOFF[min(len(recent) - 1, len(CRASH_BACKOFF) - 1)]
            srv.console.feed(f"[BlessForge] Restarting in {delay}s")

            async def later():
                await asyncio.sleep(delay)
                async with srv.lock:
                    if srv.running is None and srv.state == "crashed":
                        try:
                            await self._start(srv)
                        except Exception as e:      # noqa: BLE001 -- nobody is waiting
                            # Its pool has no room any more, its port is
                            # taken: say so where somebody will look.
                            srv.console.feed(f"[BlessForge] Not restarted: {e}")
                            self.events.emit("status", srv.uuid, state="crashed",
                                             error=str(e))
            srv.restart_task = asyncio.create_task(later())

    async def command(self, uuid: str, line: str) -> None:
        srv = self.get(uuid)
        line = (line or "").strip()
        if not line:
            raise RuntimeError_("no command given", 400)
        if "\n" in line or "\r" in line:
            raise RuntimeError_("one command at a time", 400)
        if srv.running is None:
            raise RuntimeError_("the server is not running, so it cannot accept "
                                "commands", 409)
        srv.console.feed(f"> {line}")
        await srv.running.send(line)

    # --- who is online -------------------------------------------------------------

    def _track_players(self, srv: Server, line: str) -> None:
        """Join and leave lines: the instant signal. `list` replies: the fix."""
        if srv.list_names_next:
            srv.list_names_next = False
            m = _LIST_NAMES.search(line)
            names = {n.strip() for n in (m.group(1) if m else "").split(",")}
            srv.set_players({n for n in names if _PLAYER.match(n)}, "list")
            return
        m = _JOINED.search(line)
        if m:
            srv.players.add(m.group(1))
            srv.sessions[m.group(1)] = {"since": time.time(), "exact": True}
            self._players_moved(srv)
            return
        m = _LEFT.search(line)
        if m:
            srv.players.discard(m.group(1))
            srv.sessions.pop(m.group(1), None)
            self._players_moved(srv)
            return
        m = _LIST.search(line)
        if m:
            count = int(m.group(1))
            tail = (m.group(4) or "").strip()
            if count and not tail:
                srv.list_names_next = True      # 1.12: the names follow
                return
            names = {n.strip() for n in tail.split(",") if n.strip()}
            srv.set_players({n for n in names if _PLAYER.match(n)}, "list")

    @staticmethod
    def _players_moved(srv: Server) -> None:
        """Someone joined or left: the last ping's count is now wrong. It
        is marked stale, and the next look asks the server again. Kept, it read
        "0 online" for up to 30 seconds beside the names of two players."""
        if srv.ping:
            # Its slots and version still hold; only its count is stale.
            srv.ping = {**srv.ping, "stale": True}
        srv.pinged_at = 0.0
        srv.player_source = "log"

    async def _reconcile_players(self, srv: Server) -> None:
        """Ask the server itself, and settle any drift from missed join lines."""
        now = time.time()
        if srv.state != "running" or now - srv.pinged_at < PING_EVERY:
            return
        srv.pinged_at = now
        host = self.cfg.ping_target()
        from agent.ping import ping
        result = await ping(host, int(srv.spec.get("port") or 25565))
        if result is None:
            return
        srv.ping = result
        if result["online"] == 0:
            if srv.players:
                srv.set_players(set(), "ping")
            srv.player_source = "ping"
        elif len(result["sample"]) == result["online"]:
            if set(result["sample"]) != srv.players:
                srv.set_players(set(result["sample"]), "ping")
            # The server agrees with what the log said: confirmed, either way.
            srv.player_source = "ping"
        elif result["online"] == len(srv.players):
            srv.player_source = "ping"      # the count agrees; the names are the log's
        elif now - srv.listed_at > LIST_EVERY:
            # The ping names only some (a dozen at most, or none where the
            # owner hides them); `list` names everyone. Sent straight to the
            # server, not echoed as a command, and at most every two minutes.
            srv.listed_at = now
            try:
                await srv.running.send("list")
            except Exception:       # noqa: BLE001
                pass

    # --- the sampler ------------------------------------------------------------

    async def sample_loop(self) -> None:
        while True:
            try:
                await self.sample()
            except Exception as e:      # noqa: BLE001 -- the next pass tries again
                log.warning("stats sampler: %s", e)
            await asyncio.sleep(SAMPLE_EVERY)

    async def sample(self) -> None:
        """One pass: every running server's CPU and memory, read at once, and
        its players checked against a ping. A reading that takes too long is
        skipped, so one stuck container cannot hold up the rest."""
        async def one(srv: Server) -> None:
            running = srv.running
            try:
                await self._reconcile_players(srv)
            except Exception:       # noqa: BLE001 -- the reading still counts
                pass
            try:
                got = await asyncio.wait_for(running.stats(), SAMPLE_TIMEOUT)
            except Exception:       # noqa: BLE001
                return
            # How full the heap really is, from the JVM's own account of its
            # last collection: the resident set above is pinned at the top by
            # AlwaysPreTouch and says nothing (agent/heapstat.py). The end of
            # a small file, read off the loop; absent until the first
            # collection, and absent for good on a server that logs its own.
            try:
                from agent import heapstat
                from agent.containers import NATIVE_TMP
                heap = await asyncio.wait_for(asyncio.to_thread(
                    heapstat.read, self.folder(srv.uuid), NATIVE_TMP), SAMPLE_TIMEOUT)
            except Exception:       # noqa: BLE001 -- the reading still counts
                heap = None
            if srv.running is running and got:
                self.samples[srv.uuid] = {**got, **(heap or {}),
                                          "sampled_at": time.time()}
                try:
                    self._watch_memory(srv, got)
                except Exception as e:      # noqa: BLE001 -- the reading still counts
                    log.warning("memory guard, %s: %s", srv.uuid, e)

        running = [s for s in self.servers.values() if s.running is not None]
        await asyncio.gather(*(one(s) for s in running))
        for uuid in list(self.samples):
            srv = self.servers.get(uuid)
            if srv is None or srv.running is None:
                self.samples.pop(uuid, None)

    async def stats(self, uuid: str) -> dict:
        """What the panel shows for one server: never waits on Docker -- the
        CPU and memory are the sampler's last reading."""
        srv = self.get(uuid)
        ping = srv.ping or {}
        online = (len(srv.players) if not ping or ping.get("stale")
                  else ping.get("online", len(srv.players)))
        if srv.ping and srv.ping["online"] != len(srv.players) and srv.player_source == "list":
            online = len(srv.players)       # a fresh `list` beats an older ping
        out: dict[str, Any] = {"running": srv.running is not None,
                               "state": srv.state, "crashed": srv.state == "crashed",
                               "started": srv.started_at, "online": online,
                               "max": (srv.ping or {}).get("max") or None,
                               "players": sorted(srv.players),
                               "sessions": {n: srv.sessions.get(n) for n in sorted(srv.players)},
                               "player_source": srv.player_source,
                               "version": (srv.ping or {}).get("version"),
                               "last_exit": srv.last_exit}
        if srv.running is not None:
            out.update(self.samples.get(uuid) or {})
        if out.get("cpu") is not None:
            # The runtimes count 100 per busy core; the panel shows a share
            # with "busy" at 60 and "straining" at 85. Raw, a 2-core server
            # flat out read 200% "straining" and a boot on 16 cores 1223%.
            # As a share of the cores this server may use, with the counts
            # kept for the detail.
            allowance = limits_of(srv.spec)["cpu_pct"]
            out["cpu_cores"] = round(out["cpu"] / 100, 2)
            out["cpu_allowance"] = round(allowance / 100, 2)
            out["cpu"] = round(min(100.0, out["cpu"] / allowance * 100), 1)
        if out.get("mem") is not None:
            out["mem_limit"] = limits_of(srv.spec)["memory_mb"] * 1024 * 1024
        if out.get("mem_percent") is None and out.get("mem"):
            out["mem_percent"] = round(out["mem"] / out["mem_limit"] * 100, 1)
        if srv.running is not None and srv.heap_mb:
            # The heap this start was really given (agent/memory.py): the
            # ceiling "how full is the heap" is measured against.
            out["heap_max"] = srv.heap_mb * 1024 * 1024
        if srv.running is not None and srv.guard.left_mb is not None:
            out["mem_left"] = max(0, srv.guard.left_mb) * 1024 * 1024
        if srv.memory_event:
            out["memory_event"] = srv.memory_event
        return out

    # --- world backups ---------------------------------------------------------------

    def backup_store(self, uuid: str):
        from agent.worldbackup import Store
        return Store(self.cfg.backups_dir(), check_uuid(uuid))

    def _backup_lock(self, uuid: str) -> asyncio.Lock:
        return self.backup_locks.setdefault(uuid, asyncio.Lock())

    async def backups(self, uuid: str) -> dict:
        self.get(uuid)
        store = self.backup_store(uuid)
        loop = asyncio.get_running_loop()
        size = await loop.run_in_executor(_BACKUP_POOL, store.store_bytes)
        busy = [{k: j.get(k) for k in ("id", "kind", "status", "started", "progress")}
                for j in self.backup_jobs.values()
                if j.get("server") == uuid and j.get("status") == "running"]
        return {"snapshots": store.index(), "store_bytes": size, "running": busy}

    async def _flush_saves(self, srv: Server, out) -> bool:
        """save-off and save-all flush; True once the server says it saved."""
        q = srv.console.subscribe()
        try:
            await srv.running.send("save-off")
            await srv.running.send("save-all flush")
            deadline = time.time() + SAVE_WAIT
            while time.time() < deadline:
                try:
                    _seq, line = await asyncio.wait_for(q.get(), 5)
                except asyncio.TimeoutError:
                    if srv.running is None:
                        return False
                    continue
                if _SAVED.search(line):
                    return True
            out(f"the server did not confirm its save within {SAVE_WAIT}s; copying anyway")
            return False
        finally:
            srv.console.unsubscribe(q)

    def start_backup(self, uuid: str, opts: dict) -> str:
        srv = self.get(uuid)
        job_id = uuidlib.uuid4().hex[:12]
        record = {"id": job_id, "server": uuid, "kind": "backup", "status": "running",
                  "started": time.time(), "progress": None, "result": None, "error": None,
                  "log": []}
        self.backup_jobs[job_id] = record
        asyncio.create_task(self._backup(srv, opts, record))
        return job_id

    async def _backup(self, srv: Server, opts: dict, record: dict) -> None:
        def out(line: str) -> None:
            record["log"].append(line)
            del record["log"][:-50]

        def progress(n: int, size: int) -> None:
            record["progress"] = {"files": n, "bytes": size}

        store = self.backup_store(srv.uuid)
        loop = asyncio.get_running_loop()
        saving_off = False
        try:
            async with self._backup_lock(srv.uuid):
                if srv.running is not None and srv.state == "running":
                    srv.console.feed("[BlessForge] Backing up the world: saving first")
                    saving_off = True
                    if await self._flush_saves(srv, out):
                        out("the server saved everything to disk")
                result = await loop.run_in_executor(
                    _BACKUP_POOL, lambda: store.take(
                        self.folder(srv.uuid), reason=str(opts.get("reason") or ""),
                        exclude=opts.get("exclude") or (), compress=bool(opts.get("compress")),
                        progress=progress))
                keep = opts.get("keep")
                if keep:
                    gone = await loop.run_in_executor(_BACKUP_POOL, store.keep_only, int(keep))
                    if gone:
                        out(f"kept the newest {keep}; removed {len(gone)} older")
                        result["pruned"] = gone
                record["result"] = result
                record["status"] = "done"
                self.events.emit("backup", srv.uuid, phase="done", id=result["id"],
                                 size=result["size"], new_bytes=result["new_bytes"])
        except Exception as e:      # noqa: BLE001 -- reported on the record
            record["status"] = "error"
            record["error"] = str(e)[:300]
            self.events.emit("backup", srv.uuid, phase="error", error=str(e)[:300])
        finally:
            if saving_off and srv.running is not None:
                try:
                    await srv.running.send("save-on")
                    srv.console.feed("[BlessForge] Backup done; saving is back on")
                except Exception:       # noqa: BLE001
                    pass
            record["finished"] = time.time()

    def start_restore(self, uuid: str, snap_id: str, opts: dict) -> str:
        srv = self.get(uuid)
        self.backup_store(uuid).manifest(snap_id)       # 404 before anything moves
        job_id = uuidlib.uuid4().hex[:12]
        record = {"id": job_id, "server": uuid, "kind": "restore", "status": "running",
                  "started": time.time(), "progress": None, "result": None, "error": None,
                  "log": []}
        self.backup_jobs[job_id] = record
        asyncio.create_task(self._restore(srv, snap_id, opts, record))
        return job_id

    async def _restore(self, srv: Server, snap_id: str, opts: dict, record: dict) -> None:
        def progress(n: int, size: int) -> None:
            record["progress"] = {"files": n, "bytes": size}

        store = self.backup_store(srv.uuid)
        loop = asyncio.get_running_loop()
        was_running = False
        try:
            async with srv.lock, self._backup_lock(srv.uuid):
                was_running = srv.running is not None
                if was_running:
                    srv.console.feed(f"[BlessForge] Restoring backup {snap_id}: stopping")
                    await self._stop(srv)
                if srv.running is not None:
                    raise RuntimeError_("the server would not stop, so nothing was restored",
                                        409)
                if opts.get("safety", True):
                    safety = await loop.run_in_executor(
                        _BACKUP_POOL, lambda: store.take(
                            self.folder(srv.uuid), reason=f"Before restoring {snap_id}"))
                    record["safety_backup"] = safety["id"]
                result = await loop.run_in_executor(
                    _BACKUP_POOL, lambda: store.restore(self.folder(srv.uuid), snap_id,
                                                        progress=progress))
                srv.console.feed(f"[BlessForge] Restored backup {snap_id} "
                                 f"({result['files']} files)")
                record["result"] = result
                record["status"] = "done"
                self.events.emit("backup", srv.uuid, phase="restored", id=snap_id)
                if was_running and opts.get("start_after", True):
                    await self._start(srv)
        except Exception as e:      # noqa: BLE001
            record["status"] = "error"
            record["error"] = str(e)[:300]
            self.events.emit("backup", srv.uuid, phase="error", error=str(e)[:300])
        finally:
            record["finished"] = time.time()

    async def delete_backup(self, uuid: str, snap_id: str) -> None:
        self.get(uuid)
        store = self.backup_store(uuid)
        async with self._backup_lock(uuid):
            await asyncio.get_running_loop().run_in_executor(_BACKUP_POOL, store.delete,
                                                             snap_id)

    # --- installs -----------------------------------------------------------------

    def start_install(self, uuid: str, spec: dict) -> str:
        srv = self.get(uuid)
        if srv.running is not None:
            raise RuntimeError_("stop the server before installing into it", 409)
        if "fetch_many" in spec:
            # A bad list is the request's 400, not an install that fails later.
            spec = {**spec, "fetch_many": downloads.check_entries(spec["fetch_many"])}
        job_id = uuidlib.uuid4().hex[:12]
        record = {"id": job_id, "status": "running", "output": [], "error": None,
                  "started": time.time()}
        self.installs[job_id] = record
        asyncio.create_task(self._install(srv, spec, record))
        return job_id

    async def _install(self, srv: Server, spec: dict, record: dict) -> None:
        def out(line: str) -> None:
            record["output"].append(line)
            del record["output"][:-400]
            srv.console.feed(f"[install] {line}")

        srv.state = "installing"
        self.events.emit("install", srv.uuid, phase="start")
        folder = self.folder(srv.uuid)
        # Installs (downloads, loader installer containers) take turns on a
        # pool of their own, apart from the boot queue: an install never
        # holds up a start, and a start never holds up an install.
        if self.install_slots.locked():
            record["status"] = "waiting"
            out("waiting for another install on this node to finish")
        async with self.install_slots:
            record["status"] = "running"
            await self._install_now(srv, spec, record, folder, out)

    async def _install_now(self, srv: Server, spec: dict, record: dict, folder: Path,
                           out) -> None:
        try:
            fetch = spec.get("fetch")
            if fetch:
                await self._download(folder, fetch, out)
            many = spec.get("fetch_many")
            if many:
                got = await downloads.fetch_many(
                    self.cache, folder, many, self.cfg.download_hosts,
                    self.cfg.download_concurrency, out, record)
                # The panel checks the count: an agent from before fetch_many
                # would have ignored the step and still said "done".
                record["fetched"] = got["fetched"]
                if got["failed"]:
                    # The rest are in place; the panel sends these itself.
                    record["failed"] = got["failed"]
                    raise RuntimeError_(f"{len(got['failed'])} of {len(many)} files "
                                        "could not be fetched", 502)
            run = spec.get("run")
            if run:
                if not isinstance(run, list) or not all(isinstance(a, str) for a in run):
                    raise RuntimeError_("run must be a list of strings", 400)
                # In its pool's kernel group too: an installer runs with the
                # server's own memory limit, and counts against the same side.
                await self.refresh_cgroups()
                server = {**self.placed(srv), "java_major": spec.get("java_major")
                          or srv.spec.get("java_major")}
                out(f"running {' '.join(run)}")
                code = await self.runtime.run_installer(
                    server, folder, run, int(spec.get("timeout") or 900), out)
                if code != 0:
                    raise RuntimeError_(f"the installer exited with code {code}", 500)
            for name in spec.get("remove_after") or []:
                try:
                    files.delete(folder, [name])
                except files.JailError:
                    pass
            record["files"] = sorted(files.list_dir(folder, "."))
            record["status"] = "done"
            self.events.emit("install", srv.uuid, phase="done")
        except Exception as e:          # noqa: BLE001 -- reported on the record
            record["status"] = "error"
            record["error"] = str(e)
            out(f"failed: {e}")
            self.events.emit("install", srv.uuid, phase="error", error=str(e))
        finally:
            record["finished"] = time.time()
            if srv.state == "installing":
                srv.state = "offline"

    async def _download(self, folder: Path, fetch: dict, out) -> None:
        url = str(fetch.get("url") or "")
        if not url.startswith(("https://", "http://")):
            raise RuntimeError_("only http(s) downloads are allowed", 400)
        name = files.check_name(fetch.get("filename") or url.rsplit("/", 1)[-1])
        out(f"downloading {name} from {url}")
        sha1, sha256 = hashlib.sha1(), hashlib.sha256()
        got = 0
        # Streamed into the jail's temp file; the checksum is compared before
        # the file is renamed into place, so a corrupt download never lands.
        # Only from Mojang and the loaders' own sites (loader_hosts), every
        # redirect checked too: a panel that has been taken over cannot use
        # this step to make the node fetch from anywhere it likes.
        allowed = {h.lower().rstrip(".") for h in self.cfg.loader_hosts}
        target = httpx.URL(url)
        with files.open_file(folder, name, "wb") as fh:
            for _hop in range(downloads.MAX_REDIRECTS + 1):
                if not downloads.host_allowed(target, allowed):
                    raise RuntimeError_(f"{target.host or target} is not a loader host this "
                                        "node allows (loader_hosts in agent.toml)", 403)
                async with downloads.client().stream("GET", target,
                                                     follow_redirects=False) as r:
                    if r.is_redirect:
                        target = target.join(r.headers["location"])
                        continue
                    if r.status_code != 200:
                        raise RuntimeError_(f"{url} answered {r.status_code}", 502)
                    async for chunk in r.aiter_bytes(1024 * 1024):
                        got += len(chunk)
                        if got > MAX_DOWNLOAD:
                            raise RuntimeError_("that download is over 1 GB", 413)
                        sha1.update(chunk)
                        sha256.update(chunk)
                        fh.write(chunk)
                break
            else:
                raise RuntimeError_(f"{url}: more than {downloads.MAX_REDIRECTS} redirects", 502)
            for algo, h in (("sha1", sha1), ("sha256", sha256)):
                want = (fetch.get(algo) or "").lower()
                if want and h.hexdigest() != want:
                    raise RuntimeError_(f"{name} is corrupt: its {algo} does not match",
                                        502)
        out(f"downloaded {name} ({got / 1048576:.1f} MB)")

    # --- the disk watchdog --------------------------------------------------------

    async def watch_disks(self) -> None:
        if self.disk_mode == "none":
            return
        while True:
            await asyncio.sleep(60)
            await self.check_disks()

    def _disk_used(self, srv: Server) -> int:
        """A server folder's bytes: the kernel's count where it keeps one
        (instant), else a walk of the folder."""
        if self.quotas is not None and srv.uuid not in self.quota_problems:
            try:
                used = self.quotas.used(srv.uuid, self.folder(srv.uuid))
                if used is not None:
                    return used
            except OSError:
                pass
        return files.usage(self.folder(srv.uuid))["total_bytes"]

    async def check_disks(self) -> list[str]:
        """One pass: stop every running server over its disk limit.

        Where the kernel keeps the limits (agent/quotas.py) its count is read
        every pass, which costs nothing; the kernel's own hard limit sits a
        little above the plan's, so this gentle stop comes first. Elsewhere a
        big pack's folder is a long walk, so it runs on a thread -- it used
        to run on the event loop every minute for every server -- and a server
        far from its limit is walked less often: every 10 minutes while under
        half of it, every 2 under 90%, every pass beyond.
        """
        stopped = []
        now = time.monotonic()
        for srv in list(self.servers.values()):
            limit = limits_of(srv.spec)["disk_mb"]
            if not limit or srv.running is None:
                continue
            seen = self.disk_seen.get(srv.uuid)
            counted = self.quotas is not None and srv.uuid not in self.quota_problems
            if seen and not counted:
                share = seen[0] / (limit * 1048576)
                every = 600 if share < 0.5 else 120 if share < 0.9 else 0
                if now - seen[1] < every:
                    continue
            try:
                used = await asyncio.to_thread(self._disk_used, srv)
            except Exception:       # noqa: BLE001
                continue
            self.disk_seen[srv.uuid] = (used, now)
            if used > limit * 1048576:
                srv.console.feed(f"[BlessForge] This server uses {used // 1048576} MB "
                                 f"of its {limit} MB disk. Stopping it.")
                self.events.emit("disk_full", srv.uuid, used_mb=used // 1048576,
                                 limit_mb=limit)
                await self.power(srv.uuid, "stop")
                stopped.append(srv.uuid)
        return stopped
