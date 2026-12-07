"""One hardened container per server, and the one function that builds it.

`container_spec()` turns a server's desired state into a Docker Engine API
create body, and `assert_safe()` refuses any body that breaks the rules --
it runs before EVERY create, including the agent's own, so a bug in the
spec builder becomes a refused start rather than an escape:

  * never the Docker socket, never privileged, no added capabilities, never
    the host's network, PID or IPC namespace;
  * `Memory` equal to `MemorySwap` (no swap to hide in) -- or, only on a
    node whose agent.toml says memory_mode = "soft", a reservation and no
    hard limit -- a CPU quota, a PID limit (a fork bomb stops at it), a
    block-IO weight;
  * no cgroup parent but its own pool's group (agent/pools.py): one of two
    fixed names, never a path a spec could choose;
  * BlessForge's seccomp profile (agent/seccomp/game.json): Docker's own,
    except that a file cannot be moved out of its disk quota project
    (agent/quotas.py) -- or `game_seccomp = false` in agent.toml, for a
    Docker that refuses it;
  * every capability dropped, no-new-privileges, a read-only root
    filesystem with only /tmp writable (tmpfs, noexec). The JVM's own temp
    folder is in the server folder instead (NATIVE_TMP): libraries such as
    JNA and Netty unpack a native library there and load it, which a noexec
    /tmp refuses -- Beyond Depth would not boot;
  * an unprivileged uid, and exactly one bind mount: the server's own
    folder, at /server;
  * the game port published on the node's game address only, plus the
    ports its add-ons open (agent/addons.py) -- each on the same number on
    both sides, never below 1024, and never more than a handful;
  * one of two networks and no other: the node's game network, or -- for
    every sold server, without exception -- the closed one
    (agent/soldnet.py), with public resolvers. And no sold server is
    created at all until that network has been proven closed from inside.

The agent restarts servers itself (RestartPolicy "no"), so a crash loop is
something it can see and report rather than something Docker hides.

Two runtimes implement the same small interface:

  * `DockerRuntime` -- the real one, speaking the Docker Engine API over its
    unix socket (or tcp) with httpx; console I/O over a hijacked attach.
  * `ProcessRuntime` -- the server as a plain child process, NO isolation.
    For developing on a machine without Docker; refused by the config
    loader unless explicitly allowed.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shlex
import struct
import tarfile
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from agent import clients, pools, soldnet
from agent.config import AgentConfig

CONTAINER_PREFIX = "bf-"
# The runtime images' own Dockerfile, shipped with the agent: what it builds
# from when an image cannot be pulled.
RUNTIME_CONTEXT = Path(__file__).resolve().parent / "images"
SERVER_MOUNT = "/server"
# The JVM's temp folder, inside the server folder, emptied at each start.
NATIVE_TMP = ".blessforge-tmp"
# The game port on two protocols, and agent/addons.py's MAX_ADDON_PORTS.
MAX_PUBLISHED = 2 + 8
# Which pool a container's server draws on, on the container itself: what
# assert_safe holds a sold server's network to.
POOL_LABEL = "io.blessforge.pool"


_PORT_TAKEN = re.compile(
    r":(\d{1,5})(?: failed: port is already allocated|: bind: address already in use)")


def port_in_use(docker_error: str) -> int | None:
    """The host port a failed start could not publish, from Docker's error:
    "Bind for 0.0.0.0:8123 failed: port is already allocated" (another
    container has it) or "listen udp4 0.0.0.0:19132: bind: address already
    in use" (a program on the host does)."""
    m = _PORT_TAKEN.search(docker_error or "")
    return int(m.group(1)) if m else None


class RuntimeError_(Exception):
    def __init__(self, message: str, status: int = 500, **extra):
        super().__init__(message)
        self.status = status
        # More for the caller than a sentence: {"conflict": {...}} on a start
        # refused because another server holds the port.
        self.extra = extra


class UnsafeSpec(RuntimeError_):
    def __init__(self, message: str):
        super().__init__(f"refusing an unsafe container: {message}", 500)


# --- the spec ---------------------------------------------------------------------


def argv_of(command: str) -> list[str]:
    """The startup command as argv, run WITHOUT a shell.

    `java @user_jvm_args.txt @libraries/.../unix_args.txt nogui` needs no
    shell, and not having one means the command line cannot do anything a
    shell could -- redirect, chain, substitute -- whatever is typed into it.
    """
    argv = shlex.split(command or "")
    if not argv:
        raise RuntimeError_("this server has no startup command yet", 409)
    return argv


# glibc malloc arenas per game server (MALLOC_ARENA_MAX in its container).
MALLOC_ARENAS = 2
# A JVM flag the agent hands a server from outside: a flag, nothing else.
_JAVA_OPTION = re.compile(r"^-[A-Za-z][\w:.+=/-]*$")


def java_options_of(server: dict) -> list[str]:
    """The extra JVM flags for this start, each checked to be one flag: they
    are joined into JAVA_TOOL_OPTIONS, where a space would start another."""
    return [o for o in server.get("java_options") or []
            if isinstance(o, str) and _JAVA_OPTION.match(o)]


_CPUSET = re.compile(r"^\d{1,3}(-\d{1,3})?(,\d{1,3}(-\d{1,3})?)*$")


def cpuset_of(value) -> str:
    """A cpuset such as "0-3" or "0,2,4-5", or "" for none (or nonsense)."""
    text = str(value or "").replace(" ", "")
    return text if _CPUSET.match(text) else ""


def limits_of(spec: dict) -> dict:
    lim = dict(spec.get("limits") or {})
    memory_mb = int(spec.get("memory_mb") or lim.get("memory_mb") or 2048)
    return {
        # Under contention, CPU is shared by weight: a busy server cannot
        # starve the others of the cores they all may use. 1024 is an equal
        # share; a server given more gets proportionally more when it counts.
        "cpu_shares": min(262144, max(2, int(lim.get("cpu_shares") or 1024))),
        # Optional pinning of a big pack to specific cores.
        "cpuset": cpuset_of(lim.get("cpuset")),
        "memory_mb": max(256, memory_mb),
        # No plan limit means the node's own cores. The default used to be
        # 100 -- ONE core -- so every pack on a self-hosted node booted on a
        # single core of eight, and a 370-mod pack took a quarter of an hour.
        "cpu_pct": max(10, int(lim.get("cpu_pct") or (os.cpu_count() or 1) * 100)),
        "io_weight": min(1000, max(10, int(lim.get("io_weight") or 500))),
        "disk_mb": int(lim.get("disk_mb") or 0),
    }


def container_spec(server: dict, cfg: AgentConfig, folder: Path) -> dict:
    """The Docker create body for one server. Pure: same input, same output."""
    port = int(server["port"])
    lim = limits_of(server)
    mem = lim["memory_mb"] * 1024 * 1024
    # The game port on both protocols (query and some voice mods share it),
    # then each add-on port the agent found in the folder.
    published = [f"{port}/tcp", f"{port}/udp"]
    for extra in server.get("addon_ports") or []:
        key = f"{int(extra['port'])}/{extra['proto']}"
        if key not in published:
            published.append(key)
    ports = {k: {} for k in published}
    bindings = {k: [{"HostIp": cfg.game_bind_ip, "HostPort": k.split("/")[0]}]
                for k in published}
    # The JVM's temp folder, and a line per collection written into it so
    # the panel can show how full the heap really is (agent/heapstat.py).
    from agent import heapstat
    tool_options = " ".join([
        f"-Djava.io.tmpdir={SERVER_MOUNT}/{NATIVE_TMP}",
        *heapstat.jvm_options(server.get("java_major"), f"{SERVER_MOUNT}/{NATIVE_TMP}"),
        # What the supervisor adds for this start (agent/memory.py): the
        # bound on a sold server's memory outside its heap. Flags only, and
        # only ones the agent wrote itself.
        *java_options_of(server),
    ])
    # A sold server's network is not a setting: it follows from the pool it
    # draws on, here, for every container made for it (agent/soldnet.py).
    pool = pools.pool_of(server)
    sold = pool == pools.COMMERCIAL
    return {
        "Image": cfg.image_for(server.get("java_major")),
        "Entrypoint": ["/usr/local/bin/bf-entry"],
        "Cmd": argv_of(server.get("execution_command") or ""),
        "WorkingDir": SERVER_MOUNT,
        "User": f"{cfg.container_uid}:{cfg.container_gid}",
        "Env": [
            f"SERVER_MEMORY={lim['memory_mb']}",
            f"SERVER_PORT={port}",
            "HOME=/server",
            "TZ=UTC",
            # glibc gives every thread its own malloc arena (eight per core),
            # and each keeps what it has freed. A JVM has hundreds of
            # threads; on a big machine that is memory held outside the
            # heap, counted against the container, and used by nothing.
            f"MALLOC_ARENA_MAX={MALLOC_ARENAS}",
            # Before the command's own flags, so a pack that sets its own
            # temp folder (or its own GC log) still wins.
            f"JAVA_TOOL_OPTIONS={tool_options}",
        ],
        "OpenStdin": True, "StdinOnce": False,
        "AttachStdin": True, "AttachStdout": True, "AttachStderr": True,
        "Tty": False,
        "ExposedPorts": ports,
        "Labels": {"io.blessforge.server": server["uuid"],
                   "io.blessforge.node": cfg.node_id,
                   POOL_LABEL: pool},
        "HostConfig": {
            "Binds": [f"{folder}:{SERVER_MOUNT}:rw"],
            **({"MemoryReservation": mem} if cfg.memory_mode == "soft"
               else {"Memory": mem, "MemorySwap": mem}),
            "NanoCpus": int(lim["cpu_pct"] / 100 * 1_000_000_000),
            "CpuShares": lim["cpu_shares"],
            **({"CpusetCpus": lim["cpuset"]} if lim["cpuset"] else {}),
            "PidsLimit": cfg.pids_limit,
            "BlkioWeight": lim["io_weight"],
            "CapDrop": ["ALL"],
            "CapAdd": [],
            "SecurityOpt": ["no-new-privileges:true", *seccomp_options(cfg)],
            "ReadonlyRootfs": True,
            "Tmpfs": {"/tmp": f"rw,noexec,nosuid,nodev,size={cfg.tmp_size_mb}m"},
            "PortBindings": bindings,
            # A sold server's network is its own (agent/soldnet.py).
            "NetworkMode": soldnet.server_network(server["uuid"]) if sold
            else cfg.game_network,
            # Public resolvers, not the machine's own: a home router is the
            # usual one, and a sold server cannot reach a home router.
            **({"Dns": list(cfg.sold_dns)} if sold else {}),
            "RestartPolicy": {"Name": "no"},
            "Privileged": False,
            "IpcMode": "private",
            "PidMode": "",
            "Init": True,
            "Ulimits": [{"Name": "nofile", "Soft": 65536, "Hard": 65536}],
            "LogConfig": {"Type": "json-file",
                          "Config": {"max-size": "10m", "max-file": "2"}},
            # Its pool's group, where the machine has them (agent/pools.py).
            **({"CgroupParent": server["cgroup_parent"]}
               if server.get("cgroup_parent") else {}),
        },
    }


def installer_spec(server: dict, cfg: AgentConfig, folder: Path,
                   argv: list[str]) -> dict:
    """A short-lived container that runs a loader installer.

    The same limits and the same lock-down as the server -- it is running
    code the internet handed us -- except that it gets a network, because a
    Forge installer downloads its libraries, and publishes no port.
    """
    spec = container_spec({**server, "execution_command": shlex.join(argv)},
                          cfg, folder)
    spec["Labels"]["io.blessforge.role"] = "installer"
    spec["OpenStdin"] = spec["AttachStdin"] = False
    spec["ExposedPorts"] = {}
    spec["HostConfig"]["PortBindings"] = {}
    return spec


def probe_spec(cfg: AgentConfig, folder: Path, argv: list[str], uuid: str) -> dict:
    """One of the two short-lived containers of the closed network's check
    from inside (agent/soldnet.py): on that network exactly as a sold
    server is, locked down the same, small, and publishing nothing."""
    spec = container_spec({"uuid": uuid, "port": 1024, "pool": pools.COMMERCIAL,
                           "memory_mb": 256, "limits": {"cpu_pct": 50},
                           "execution_command": shlex.join(argv)}, cfg, folder)
    spec["Labels"]["io.blessforge.role"] = "probe"
    spec["OpenStdin"] = spec["AttachStdin"] = False
    spec["ExposedPorts"] = {}
    spec["HostConfig"]["PortBindings"] = {}
    spec["HostConfig"]["NetworkMode"] = soldnet.NETWORK
    return spec


def fresh_native_tmp(folder: Path) -> None:
    """An empty NATIVE_TMP for this start, through the jail like any other
    write into a server folder (a link planted there is removed, never
    followed)."""
    from agent import files
    try:
        files.delete(folder, [NATIVE_TMP])
    except files.JailError:
        pass
    files.mkdir(folder, ".", NATIVE_TMP)


SECCOMP_PROFILE = Path(__file__).resolve().parent / "seccomp" / "game.json"
_seccomp: str | None = None


def seccomp_options(cfg: AgentConfig) -> list[str]:
    """The game containers' seccomp profile, as Docker's API takes it: the
    JSON itself. Read once."""
    global _seccomp
    if not getattr(cfg, "game_seccomp", True):
        return []
    if _seccomp is None:
        _seccomp = json.dumps(json.loads(SECCOMP_PROFILE.read_text()), separators=(",", ":"))
    return [f"seccomp={_seccomp}"]


_FORBIDDEN_MOUNTS = ("/var/run/docker.sock", "/run/docker.sock", "/proc", "/sys",
                     "/dev", "/etc", "/root", "/home", "/var/lib/docker")


def assert_safe(spec: dict, cfg: AgentConfig, folder: Path) -> None:
    """Refuse any container that breaks the isolation rules. Never relaxed."""
    hc = spec.get("HostConfig") or {}
    if hc.get("Privileged"):
        raise UnsafeSpec("privileged")
    if hc.get("CapAdd"):
        raise UnsafeSpec(f"added capabilities {hc['CapAdd']}")
    if [c.upper() for c in hc.get("CapDrop") or []] != ["ALL"]:
        raise UnsafeSpec("capabilities are not all dropped")
    opts = [o.replace(" ", "").lower() for o in hc.get("SecurityOpt") or []]
    if not any(o.startswith("no-new-privileges") and not o.endswith("false")
               for o in opts):
        raise UnsafeSpec("no-new-privileges is not set")
    for o in opts:
        if o.endswith("unconfined") or o in ("label=disable", "label:disable"):
            raise UnsafeSpec(f"security option {o}")
    profiles = [o for o in hc.get("SecurityOpt") or [] if o.startswith("seccomp")]
    if profiles != seccomp_options(cfg):
        raise UnsafeSpec("not BlessForge's seccomp profile")
    for mode, label in ((hc.get("NetworkMode"), "network"),
                        (hc.get("PidMode"), "PID namespace"),
                        (hc.get("IpcMode"), "IPC namespace"),
                        (hc.get("UTSMode"), "UTS namespace"),
                        (hc.get("UsernsMode"), "user namespace"),
                        (hc.get("CgroupnsMode"), "cgroup namespace"),
                        (hc.get("Cgroup"), "cgroup")):
        if mode == "host":
            raise UnsafeSpec(f"the host's {label}")
        if isinstance(mode, str) and mode.startswith("container:"):
            raise UnsafeSpec(f"another container's {label}")
    # The network, by name. A sold server is on a closed network of its own
    # (the check's two containers on theirs) and looks names up through
    # public resolvers; nothing else chooses its own.
    network = hc.get("NetworkMode")
    labels = spec.get("Labels") or {}
    # Anything not marked as the house's counts as sold: a label left off
    # must never be a way out of the closed network.
    sold = labels.get(POOL_LABEL) != pools.HOUSE
    if sold:
        server = str(labels.get("io.blessforge.server") or "")
        # Only the check's two containers, by their fixed names, are on the
        # check's network: a server marked as a probe is still a server.
        probe = (labels.get("io.blessforge.role") == "probe"
                 and server in (soldnet.PROBE_UUID, soldnet.PEER_UUID))
        own = soldnet.NETWORK if probe else soldnet.server_network(server)
        if not server or network != own:
            raise UnsafeSpec("a server that is not the house's, outside its own closed "
                             "network")
        problem = soldnet.dns_problem(hc.get("Dns"))
        if problem:
            raise UnsafeSpec(problem)
    elif network != cfg.game_network:
        raise UnsafeSpec("one of the house's servers on the sold servers' network"
                         if str(network or "").startswith(soldnet.NETWORK)
                         else f"network {network!r}")
    elif hc.get("Dns"):
        raise UnsafeSpec("resolvers of its own")
    if (spec.get("NetworkingConfig") or hc.get("Links") or hc.get("ExtraHosts")
            or hc.get("DnsOptions") or hc.get("DnsSearch")):
        raise UnsafeSpec("network settings of its own")
    hard = bool(hc.get("Memory")) and hc.get("MemorySwap") == hc.get("Memory")
    # A reservation with no hard limit only where the node's owner asked for
    # it (memory_mode = "soft" in agent.toml), never by default.
    soft = (cfg.memory_mode == "soft" and not hc.get("Memory")
            and not hc.get("MemorySwap") and bool(hc.get("MemoryReservation")))
    if not (hard or soft):
        raise UnsafeSpec("memory limit missing, or swap not equal to it")
    if not hc.get("NanoCpus"):
        raise UnsafeSpec("no CPU limit")
    if not hc.get("PidsLimit") or hc["PidsLimit"] <= 0:
        raise UnsafeSpec("no PID limit")
    if not hc.get("ReadonlyRootfs"):
        raise UnsafeSpec("the root filesystem is writable")
    if hc.get("Devices") or hc.get("DeviceRequests") or hc.get("DeviceCgroupRules"):
        raise UnsafeSpec("host devices")
    if hc.get("Sysctls") or hc.get("Runtime") not in (None, "", "runc"):
        raise UnsafeSpec("sysctls or another OCI runtime")
    # A cgroup parent decides whose limits a container lives under, so it is
    # one of the two pool groups, spelled exactly, or nothing.
    if hc.get("CgroupParent") and hc["CgroupParent"] not in pools.ALLOWED_PARENTS:
        raise UnsafeSpec(f"cgroup parent {hc['CgroupParent']!r}")
    if hc.get("VolumesFrom") or hc.get("Mounts") or hc.get("Volumes"):
        raise UnsafeSpec("mounts other than the server folder")
    binds = hc.get("Binds") or []
    want = f"{folder}:{SERVER_MOUNT}:rw"
    if binds != [want]:
        raise UnsafeSpec(f"bind mounts {binds}; only {want} is allowed")
    host_side = str(folder).replace("\\", "/")
    root = str(cfg.servers_root).replace("\\", "/").rstrip("/") + "/"
    if not host_side.startswith(root) or ".." in host_side.split("/"):
        raise UnsafeSpec(f"{folder} is not under {cfg.servers_root}")
    if any(host_side.startswith(f) or host_side == f.rstrip("/")
           for f in _FORBIDDEN_MOUNTS):
        raise UnsafeSpec(f"{folder} is a system path")
    user = str(spec.get("User") or "")
    if not user or user.split(":")[0] in ("0", "root"):
        raise UnsafeSpec("it would run as root")
    bindings = hc.get("PortBindings") or {}
    if len(bindings) > MAX_PUBLISHED:
        raise UnsafeSpec(f"{len(bindings)} published ports")
    for name, binding in bindings.items():
        number, _, proto = name.partition("/")
        if proto not in ("tcp", "udp") or not number.isdigit():
            raise UnsafeSpec(f"published port {name}")
        for b in binding or []:
            if (b.get("HostIp") or "") != cfg.game_bind_ip:
                raise UnsafeSpec(f"port {name} published on {b.get('HostIp') or 'every address'}")
            if str(b.get("HostPort") or "") != number or int(number) < 1024:
                raise UnsafeSpec(f"port {name} published as {b.get('HostPort') or 'any port'}")
    tmpfs = hc.get("Tmpfs") or {}
    if set(tmpfs) - {"/tmp"}:
        raise UnsafeSpec(f"tmpfs mounts {sorted(tmpfs)}")
    if hc.get("RestartPolicy", {}).get("Name") not in (None, "", "no"):
        raise UnsafeSpec("a Docker restart policy (the agent restarts servers itself)")


# --- the runtime interface ----------------------------------------------------------

# on_output(line) and on_exit(code, info) are called by the runtime for a running
# server; `info` says how it ended where the runtime knows ({"oom": True} when
# the kernel killed it for its memory limit).
Output = Callable[[str], None]
Exited = Callable[..., Awaitable[None]]


class Running:
    """A handle on one running server."""

    async def send(self, line: str) -> None: ...
    async def stop(self, timeout: int, command: str = "stop") -> None: ...
    async def kill(self) -> None: ...
    async def stats(self) -> dict: ...


# --- Docker -------------------------------------------------------------------------


def _docker_client(cfg: AgentConfig, timeout: float = 60) -> clients.Lent:
    """The node's one Docker client, lent for an `async with` with `timeout`."""
    host = cfg.docker_host

    def make() -> httpx.AsyncClient:
        if host.startswith("unix://"):
            transport = httpx.AsyncHTTPTransport(uds=host[len("unix://"):])
            return httpx.AsyncClient(transport=transport, base_url="http://docker",
                                     timeout=60)
        return httpx.AsyncClient(base_url=host.replace("tcp://", "http://"), timeout=60)
    return clients.Lent(clients.client(f"docker:{host}", make), timeout)


# Images this process has found on the machine, pulled or built: each is
# looked up once, not at every start. One that disappears afterwards (an
# image prune) is noticed when a create cannot find it, and fetched again.
_images_ready: set[str] = set()
# One pull or build per image at a time: a start that needs an image the
# startup pre-pull is fetching waits for that fetch instead of starting a
# second one. By event loop, like agent/clients.py's clients.
_image_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _image_lock(image: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    held = _image_locks.get(image)
    if held is None or held[0] is not loop:
        held = _image_locks[image] = (loop, asyncio.Lock())
    return held[1]


def _docker_time(value: str | None) -> float | None:
    """Docker's RFC 3339 time (nanoseconds, Z) as epoch seconds."""
    if not value or value.startswith("0001-"):
        return None
    from datetime import datetime
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?", value)
    if not m:
        return None
    base = datetime.fromisoformat(m.group(1) + "+00:00").timestamp()
    return base + float(m.group(2) or 0)


def demux(buffer: bytearray) -> list[tuple[int, bytes]]:
    """Split Docker's multiplexed attach stream into (stream, payload) frames.

    Each frame is an 8-byte header -- stream type (1 stdout, 2 stderr), three
    zero bytes, a big-endian uint32 length -- then the payload. Consumes
    whole frames from `buffer` and leaves a partial one in it.
    """
    out = []
    while len(buffer) >= 8:
        stream_type = buffer[0]
        (length,) = struct.unpack(">I", bytes(buffer[4:8]))
        if len(buffer) < 8 + length:
            break
        out.append((stream_type, bytes(buffer[8:8 + length])))
        del buffer[:8 + length]
    return out


# The longest line of a server's output that is kept. A Minecraft log line is
# a few hundred bytes; a line of 32 KiB is already not for reading.
MAX_LINE = 32 * 1024
CUT = " [... the rest of this line was not kept]"


class Lines:
    """A server's output, cut into lines for its console, with a bound.

    What a server prints is its owner's to choose, and this process is
    every server's on the machine. A line is kept up to MAX_LINE bytes and
    the rest of it is dropped, up to its newline. Before, the bytes of an
    unfinished line were held until its newline came -- so a server that
    printed without ever ending a line grew this process without limit,
    and searched all of it again at every read.
    """

    def __init__(self, limit: int = MAX_LINE):
        self.limit = limit
        self.pending = bytearray()
        self.dropping = False       # past the bound, waiting for the newline

    def _line(self, cut: bool) -> str:
        text = bytes(self.pending).decode("utf-8", "replace").rstrip("\r")
        self.pending.clear()
        return text + CUT if cut else text

    def feed(self, data: bytes) -> list[str]:
        out: list[str] = []
        start = 0
        while True:
            end = data.find(b"\n", start)
            piece = data[start:] if end < 0 else data[start:end]
            if not self.dropping:
                room = self.limit - len(self.pending)
                self.pending += piece[:room]
                if len(piece) > room:
                    # Said now, not at a newline that may never come.
                    out.append(self._line(cut=True))
                    self.dropping = True
            if end < 0:
                return out
            if self.dropping:
                self.dropping = False
            else:
                out.append(self._line(cut=False))
            start = end + 1

    def end(self) -> list[str]:
        """The stream is over: a last line that never got its newline."""
        if self.dropping or not self.pending:
            self.pending.clear()
            return []
        return [self._line(cut=False)]


def held_memory(mem: dict) -> dict:
    """What a container holds that the kernel cannot take back, from
    Docker's memory reading: {"mem_hard": bytes}, or nothing when the
    reading does not say.

    The usual figure (usage less the inactive file cache) still counts the
    file cache in active use, which the kernel drops before it kills
    anything. What decides whether a server is about to be killed is the
    rest: its own pages. Both cgroup versions name the two file lists the
    same way (v1 with a `total_` twin, which is the one that counts a
    container's whole tree).
    """
    stats = mem.get("stats") or {}
    usage = mem.get("usage")
    if not isinstance(usage, int) or not stats:
        return {}
    files = 0
    for key in ("active_file", "inactive_file"):
        value = stats.get(f"total_{key}", stats.get(key))
        if not isinstance(value, int):
            return {}
        files += value
    return {"mem_hard": max(0, usage - files)}


class DockerRunning(Running):
    def __init__(self, rt: "DockerRuntime", name: str, writer, reader_task):
        self.rt = rt
        self.name = name
        self.writer = writer
        self.reader_task = reader_task
        # The cgroup parent it was created under ("" for Docker's default):
        # which pool's kernel group it is in, if any (agent/pools.py).
        self.cgroup_parent = ""
        # The Docker network it was started on (or found on, when adopted).
        self.network = ""
        # Set when the agent lets go of a server that keeps running (its
        # own shutdown): the end of the console stream is then not an exit.
        self.detached = False
        # The previous reading's (container CPU, host CPU) totals: CPU use is
        # the change between two readings.
        self._cpu_before: tuple[int, int] | None = None

    async def send(self, line: str) -> None:
        self.writer.write((line.rstrip("\n") + "\n").encode())
        await self.writer.drain()

    async def stop(self, timeout: int, command: str = "stop") -> None:
        """`stop` (or the server's own stop command) on the console, then wait
        for the server to save and exit.

        Only if it has not exited after `timeout` seconds does Docker's own
        stop follow. That is SIGTERM at once and SIGKILL ten seconds later --
        sending it straight after `stop`, as this once did, raced the two
        shutdowns, and on Paper the signal won: the world was saved by a
        JVM shutdown hook instead of by the server's own stop.
        """
        try:
            await self.send(command)
        except Exception:       # noqa: BLE001 -- the fallback below still happens
            pass
        try:
            # The pump ends when the attach stream closes -- the process is
            # gone. shield(): a timeout here must not cancel the pump.
            await asyncio.wait_for(asyncio.shield(self.reader_task), timeout)
            return
        except asyncio.TimeoutError:
            pass
        async with _docker_client(self.rt.cfg, 60) as c:
            await c.post(f"/containers/{self.name}/stop", params={"t": 10})

    async def kill(self) -> None:
        async with _docker_client(self.rt.cfg) as c:
            await c.post(f"/containers/{self.name}/kill")

    async def detach(self) -> None:
        """Let go of the console and leave the server running: the agent is
        shutting down (an update, a restart), and the next one re-adopts it."""
        self.detached = True
        try:
            self.writer.close()
        except Exception:       # noqa: BLE001
            pass
        if self.reader_task is not None:
            self.reader_task.cancel()
            try:
                await self.reader_task
            except (asyncio.CancelledError, Exception):     # noqa: BLE001
                pass

    async def stats(self) -> dict:
        """One quick reading. `one-shot`: without it Docker waits for a second
        sample of its own, 1-2 s per call. CPU is the change since this
        server's previous reading, so the first one after a start has none."""
        async with _docker_client(self.rt.cfg, 15) as c:
            r = await c.get(f"/containers/{self.name}/stats",
                            params={"stream": "false", "one-shot": "true"})
            if r.status_code >= 400:
                return {}
            s = r.json()
        return self._reading(s)

    def _reading(self, s: dict) -> dict:
        cpu = s.get("cpu_stats") or {}
        total = int(cpu.get("cpu_usage", {}).get("total_usage", 0) or 0)
        system = int(cpu.get("system_cpu_usage", 0) or 0)
        cores = cpu.get("online_cpus") or len(cpu.get("cpu_usage", {})
                                              .get("percpu_usage") or []) or 1
        before, self._cpu_before = self._cpu_before, (total, system)
        pct = None
        if before and system > before[1] and total >= before[0]:
            pct = round((total - before[0]) / (system - before[1]) * cores * 100, 1)
        mem = s.get("memory_stats") or {}
        used = mem.get("usage", 0) - (mem.get("stats") or {}).get("inactive_file", 0)
        limit = mem.get("limit") or 1
        return {"cpu": pct, "mem": int(used), "mem_percent": round(used / limit * 100, 1),
                **held_memory(mem)}


class DockerRuntime:
    name = "docker"

    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg
        # The closed network sold servers run on. It is asked here, where
        # containers are made, so no path to a sold container goes round it.
        self.soldnet = soldnet.SoldNet(cfg, self)
        # One sold network is made at a time, so two never take one block.
        self._networks = asyncio.Lock()

    def container(self, uuid: str) -> str:
        return CONTAINER_PREFIX + uuid

    async def info(self) -> dict:
        async with _docker_client(self.cfg, 10) as c:
            v = (await c.get("/version")).json()
            listed = (await c.get("/containers/json",
                                  params={"filters": json.dumps(
                                      {"label": ["io.blessforge.server"]})})).json()
        return {"docker": v.get("Version"), "api": v.get("ApiVersion"),
                "running_containers": len(listed)}

    async def cgroup_info(self) -> dict | None:
        """How this Docker arranges cgroups: {"driver": "systemd" or
        "cgroupfs", "version": "1" or "2"}. None if it will not say."""
        try:
            async with _docker_client(self.cfg, 10) as c:
                info = (await c.get("/info")).json()
        except Exception:       # noqa: BLE001 -- not knowing is "no kernel groups"
            return None
        if not info.get("CgroupDriver"):
            return None
        return {"driver": str(info["CgroupDriver"]),
                "version": str(info.get("CgroupVersion") or "1")}

    def java_name(self, image: str) -> str:
        """How a console names an image: "Java 21" for the Java 21 one."""
        majors = [m for m, i in self.cfg.images.items() if i == image]
        return f"Java {majors[0]}" if majors else image

    async def prepare(self, image: str) -> None:
        """Fetch a runtime image ahead of the first start that needs it
        (the agent's background pre-pull, Supervisor.prepare_images)."""
        async with _docker_client(self.cfg, 60) as c:
            await self._ensure_image(c, image)

    async def _ensure_image(self, c: clients.Lent, image: str,
                            announce: Callable[[], None] | None = None) -> None:
        """Have `image` on this machine: pulled, or built here when it cannot
        be. A first pull takes a while and a local build minutes, so
        `announce` is called once the image is known to be missing and
        BEFORE waiting on it -- a start never hangs saying nothing."""
        if image in _images_ready:
            return
        if (await c.get(f"/images/{image}/json")).status_code == 200:
            _images_ready.add(image)
            return
        if announce is not None:
            announce()
        async with _image_lock(image):
            # Whoever held the lock may have just fetched it.
            if image in _images_ready:
                return
            await self._fetch_image(c, image)
            _images_ready.add(image)

    async def _fetch_image(self, c: clients.Lent, image: str) -> None:
        repo, _, tag = image.rpartition(":")
        r = await c.post("/images/create", params={"fromImage": repo, "tag": tag},
                         timeout=1800)
        if r.status_code < 400 and '"error"' not in r.text:
            return
        # Not pullable (not published, or a private registry this machine is
        # not logged in to): build it here from the Dockerfile the agent
        # ships with -- a JRE on Temurin's public image, nothing else.
        java = re.fullmatch(r"java(\d+)", tag or "")
        if not java or not RUNTIME_CONTEXT.is_dir():
            raise RuntimeError_(f"could not pull {image}: {r.text[:200]}", 502)
        await self._build_runtime(c, image, int(java.group(1)))

    async def _build_runtime(self, c: clients.Lent, image: str, java: int) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for f in sorted(RUNTIME_CONTEXT.iterdir()):
                if f.is_file():
                    tar.add(f, arcname=f.name)
        r = await c.post("/build", params={"t": image, "pull": "1", "rm": "1",
                                           "buildargs": json.dumps({"JAVA": str(java)})},
                         content=buf.getvalue(),
                         headers={"Content-Type": "application/x-tar"}, timeout=1800)
        # The build streams JSON lines; a failure is a line with "error".
        failed = [ln for ln in r.text.splitlines() if '"error"' in ln]
        if r.status_code >= 400 or failed:
            raise RuntimeError_(f"could not build {image}: "
                                f"{(failed[-1] if failed else r.text)[:300]}", 502)

    async def _recreate(self, c, name: str, spec: dict, *,
                        refuse_running: bool = False,
                        announce: Callable[[], None] | None = None) -> None:
        if refuse_running:
            # A game server still running (an agent restart that did not
            # re-adopt it) is never force-deleted: that kills it unsaved.
            r = await c.get(f"/containers/{name}/json")
            if r.status_code == 200 and ((r.json() or {}).get("State") or {}).get("Running"):
                raise RuntimeError_("This server is already running.", 409)
        await c.delete(f"/containers/{name}", params={"force": "true"})
        r = await c.post("/containers/create", params={"name": name}, json=spec)
        if r.status_code == 404:
            # No such image: removed since this process found it (an image
            # prune). Fetch it again rather than refuse every start until
            # the agent restarts.
            _images_ready.discard(spec["Image"])
            await self._ensure_image(c, spec["Image"], announce)
            r = await c.post("/containers/create", params={"name": name}, json=spec)
        if r.status_code >= 400:
            raise RuntimeError_(f"Docker refused the container: {r.text[:300]}", 502)

    async def start(self, server: dict, folder: Path, on_output: Output,
                    on_exit: Exited) -> Running:
        if pools.pool_of(server) == pools.COMMERCIAL:
            await self.soldnet.require()
            await self.own_network(server["uuid"])
        fresh_native_tmp(folder)
        name = self.container(server["uuid"])
        server = {**server, "addon_ports": list(server.get("addon_ports") or [])}
        async with _docker_client(self.cfg, 120) as c:
            while True:
                spec = container_spec(server, self.cfg, folder)
                assert_safe(spec, self.cfg, folder)

                def say(image=spec["Image"]) -> None:
                    on_output(f"[BlessForge] Preparing {self.java_name(image)} "
                              "(first time only)")
                await self._ensure_image(c, spec["Image"], say)
                await self._recreate(c, name, spec, refuse_running=True, announce=say)
                reader, writer = await self._attach(name)
                r = await c.post(f"/containers/{name}/start")
                if r.status_code < 400:
                    break
                writer.close()
                taken = port_in_use(r.text)
                if taken is None:
                    raise RuntimeError_(f"Docker could not start it: {r.text[:300]}", 502)
                if taken == int(server["port"]):
                    raise RuntimeError_(
                        f"Port {taken} is already in use on this machine -- by another "
                        "program or container (Crafty publishes 25500-25600, for one). "
                        "Give this server a free port and start it again.", 409,
                        taken=taken)
                # An add-on's port: start without it rather than not at all.
                dropped = [a for a in server["addon_ports"] if int(a["port"]) == taken]
                if not dropped:
                    raise RuntimeError_(f"Docker could not start it: {r.text[:300]}", 502)
                server["addon_ports"] = [a for a in server["addon_ports"]
                                         if int(a["port"]) != taken]
                for a in dropped:
                    where = (f"in {a['from']}" if a.get("from")
                             else "in its config file, which it writes on this first start,")
                    on_output(f"[BlessForge] {a['what']} wants port {taken}/{a['proto']}, "
                              "but something else on this machine already has it, so it "
                              f"is not published. Change its port {where} to a free one.")

        running = self._follow(name, reader, writer, on_output, on_exit)
        running.cgroup_parent = spec["HostConfig"].get("CgroupParent") or ""
        running.network = spec["HostConfig"].get("NetworkMode") or ""
        return running

    def _follow(self, name: str, reader, writer, on_output: Output,
                on_exit: Exited) -> "DockerRunning":
        """A handle on a running container: its console pumped into
        on_output, and on_exit called with how it ended."""
        running = DockerRunning(self, name, writer, None)

        async def pump():
            buf = bytearray()
            lines = Lines()
            try:
                while True:
                    chunk = await reader.read(65536)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    for _stream, payload in demux(buf):
                        for ln in lines.feed(payload):
                            on_output(ln)
                for ln in lines.end():
                    on_output(ln)
            finally:
                if running.detached:
                    return
                code = None
                oom = False
                try:
                    async with _docker_client(self.cfg) as c2:
                        w = await c2.post(f"/containers/{name}/wait", timeout=30)
                        code = (w.json() or {}).get("StatusCode")
                        # Exit 137 is any SIGKILL; only Docker knows whether
                        # the kernel's OOM killer sent it. Prominence II died
                        # this way mid-boot with nothing in its own log.
                        i = await c2.get(f"/containers/{name}/json")
                        oom = bool(((i.json() or {}).get("State") or {}).get("OOMKilled"))
                except Exception:       # noqa: BLE001
                    pass
                await on_exit(code, {"oom": oom})

        running.reader_task = asyncio.create_task(pump())
        return running

    async def host_ports(self) -> dict[int, str]:
        """Host ports every running container publishes -- Crafty's whole
        range and any other app's -- by port, with who holds it."""
        async with _docker_client(self.cfg, 15) as c:
            r = await c.get("/containers/json")
            if r.status_code >= 400:
                raise RuntimeError_(f"Docker would not list containers: {r.text[:200]}", 502)
            listed = r.json() or []
        out: dict[int, str] = {}
        for item in listed:
            name = ((item.get("Names") or ["?"])[0] or "?").lstrip("/")
            for p in item.get("Ports") or []:
                if p.get("PublicPort"):
                    out.setdefault(int(p["PublicPort"]), name)
        return out

    async def running_servers(self) -> dict[str, dict]:
        """This node's game servers whose containers are running right now,
        by server id -- what an agent restart finds still going."""
        async with _docker_client(self.cfg, 15) as c:
            r = await c.get("/containers/json", params={"filters": json.dumps(
                {"label": [f"io.blessforge.node={self.cfg.node_id}"],
                 "status": ["running"]})})
            if r.status_code >= 400:
                raise RuntimeError_(f"Docker would not list containers: {r.text[:200]}", 502)
            listed = r.json() or []
        out = {}
        for item in listed:
            labels = item.get("Labels") or {}
            uuid = labels.get("io.blessforge.server")
            if not uuid or labels.get("io.blessforge.role"):
                continue            # an installer, not a server
            if f"/{self.container(uuid)}" in (item.get("Names") or []):
                out[uuid] = item
        return out

    async def adopt(self, server: dict, on_output: Output, on_exit: Exited,
                    tail: int = 2000) -> tuple["DockerRunning", float | None]:
        """Take a running server back after an agent restart, without
        touching it: its last `tail` lines go to on_output first, then the
        console follows it live and commands reach its stdin again.
        Returns the handle and when the container started."""
        name = self.container(server["uuid"])
        async with _docker_client(self.cfg, 30) as c:
            r = await c.get(f"/containers/{name}/json")
            found = (r.json() or {}) if r.status_code == 200 else {}
            state = found.get("State") or {}
            if not state.get("Running"):
                raise RuntimeError_(f"{name} is not running", 409)
            parent = (found.get("HostConfig") or {}).get("CgroupParent") or ""
            network = (found.get("HostConfig") or {}).get("NetworkMode") or ""
            logs = await c.get(f"/containers/{name}/logs",
                               params={"stdout": 1, "stderr": 1, "tail": tail})
        buf = bytearray(logs.content if logs.status_code == 200 else b"")
        text = b"".join(payload for _s, payload in demux(buf))
        for ln in text.decode("utf-8", "replace").splitlines()[-tail:]:
            on_output(ln.rstrip("\r"))
        reader, writer = await self._attach(name)
        running = self._follow(name, reader, writer, on_output, on_exit)
        running.cgroup_parent = parent
        running.network = network
        return running, _docker_time(state.get("StartedAt"))

    async def _attach(self, name: str):
        """A hijacked attach: stdin in, multiplexed stdout/stderr out."""
        host = self.cfg.docker_host
        if host.startswith("unix://"):
            reader, writer = await asyncio.open_unix_connection(host[len("unix://"):])
        else:
            hostport = host.split("://", 1)[-1]
            h, _, p = hostport.partition(":")
            reader, writer = await asyncio.open_connection(h, int(p or 2375))
        writer.write(
            f"POST /containers/{name}/attach?stream=1&stdin=1&stdout=1&stderr=1 HTTP/1.1\r\n"
            "Host: docker\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n"
            "Content-Length: 0\r\n\r\n".encode())
        await writer.drain()
        status = await reader.readline()
        if b" 101 " not in status and b" 200 " not in status:
            writer.close()
            raise RuntimeError_(f"Docker refused the console: {status!r}", 502)
        while (await reader.readline()) not in (b"\r\n", b"\n", b""):
            pass
        return reader, writer

    async def remove(self, uuid: str) -> None:
        async with _docker_client(self.cfg) as c:
            await c.delete(f"/containers/{self.container(uuid)}", params={"force": "true"})

    async def run_installer(self, server: dict, folder: Path, argv: list[str],
                            timeout: int, on_output: Output) -> int:
        if pools.pool_of(server) == pools.COMMERCIAL:
            # An installer is code from the internet running for a customer:
            # it gets the same network as the server it installs.
            await self.soldnet.require()
            await self.own_network(server["uuid"])
        spec = installer_spec(server, self.cfg, folder, argv)
        fresh_native_tmp(folder)
        assert_safe(spec, self.cfg, folder)
        name = self.container(server["uuid"]) + "-install"

        def say() -> None:
            on_output(f"preparing {self.java_name(spec['Image'])} (first time only)")
        async with _docker_client(self.cfg, timeout + 60) as c:
            await self._ensure_image(c, spec["Image"], say)
            await self._recreate(c, name, spec, announce=say)
            await c.post(f"/containers/{name}/start")
            try:
                w = await c.post(f"/containers/{name}/wait", timeout=timeout)
                code = (w.json() or {}).get("StatusCode")
            except httpx.TimeoutException:
                await c.post(f"/containers/{name}/kill")
                code = None
            logs = await c.get(f"/containers/{name}/logs",
                               params={"stdout": 1, "stderr": 1, "tail": 200})
            buf = bytearray(logs.content)
            for _s, payload in demux(buf):
                for ln in payload.decode("utf-8", "replace").splitlines():
                    on_output(ln)
            await c.delete(f"/containers/{name}", params={"force": "true"})
        if code is None:
            raise RuntimeError_(f"the installer ran past {timeout}s and was stopped", 504)
        return int(code)

    # --- the closed network (agent/soldnet.py) ---------------------------------------

    async def sold_network(self, body: dict) -> dict:
        """Docker's description of the sold servers' network, made first if
        it is not there. One that is there is never changed: soldnet decides
        whether it will do."""
        name = body["Name"]
        async with _docker_client(self.cfg, 30) as c:
            r = await c.get(f"/networks/{name}")
            if r.status_code == 404:
                made = await c.post("/networks/create", json=body)
                if made.status_code >= 400 and made.status_code != 409:
                    raise RuntimeError_(f"Docker refused the network: {made.text[:300]}",
                                        502)
                r = await c.get(f"/networks/{name}")
            if r.status_code >= 400:
                raise RuntimeError_(
                    f"Docker would not describe the network: {r.text[:200]}", 502)
            return r.json() or {}

    async def own_network(self, uuid: str) -> dict:
        """A sold server's own network, made the first time: a /29 of
        `sold_subnets` that no network on this machine overlaps. One that is
        there is never changed; one that is not as made is refused, like the
        check's network (agent/soldnet.py)."""
        name = soldnet.server_network(uuid)
        async with self._networks, _docker_client(self.cfg, 30) as c:
            r = await c.get(f"/networks/{name}")
            if r.status_code == 404:
                listed = await c.get("/networks")
                taken = [block.get("Subnet")
                         for net in (listed.json() if listed.status_code == 200 else [])
                         for block in ((net.get("IPAM") or {}).get("Config") or [])]
                for _ in range(8):
                    subnet = soldnet.free_subnet(self.cfg.sold_subnets, taken)
                    if subnet is None:
                        raise RuntimeError_(soldnet.NOT_READY, 409, closed_network={
                            "closed": False, "why": "sold_subnets has no room left for "
                            "another sold server's network: give it a larger range"})
                    made = await c.post("/networks/create",
                                        json=soldnet.server_network_body(uuid, subnet))
                    if made.status_code < 400 or made.status_code == 409:
                        break
                    # A route or a network this machine has that the list did
                    # not show: that block is taken, the next one is tried.
                    if "overlap" not in made.text.lower():
                        raise RuntimeError_(
                            f"Docker refused the server's network: {made.text[:300]}", 502)
                    taken.append(subnet)
                else:
                    raise RuntimeError_(soldnet.NOT_READY, 409, closed_network={
                        "closed": False, "why": "every free block of sold_subnets Docker "
                        "was offered overlaps a network or route of this machine: give "
                        "sold_subnets a range nothing else here uses"})
                r = await c.get(f"/networks/{name}")
            if r.status_code >= 400:
                raise RuntimeError_(
                    f"Docker would not describe the server's network: {r.text[:200]}", 502)
            found = r.json() or {}
        problem = soldnet.network_problem(found, soldnet.server_bridge(uuid),
                                          within=self.cfg.sold_subnets)
        if problem:
            raise RuntimeError_(soldnet.NOT_READY, 409, closed_network={
                "closed": False, "why": f"a Docker network named {name} exists but is not "
                f"the one BlessForge makes: {problem}. Remove it (docker network rm {name}) "
                "and it is made again"})
        return found

    async def drop_network(self, uuid: str) -> None:
        """A deleted server's network goes with it."""
        async with _docker_client(self.cfg, 30) as c:
            await c.delete(f"/networks/{soldnet.server_network(uuid)}")

    async def tidy_networks(self, known: set[str]) -> list[str]:
        """Sold servers' networks this agent has no server for (a delete cut
        short): removed. Their names."""
        gone = []
        async with _docker_client(self.cfg, 30) as c:
            r = await c.get("/networks", params={"filters": json.dumps(
                {"label": [f"{soldnet.LABEL}={soldnet.SERVER_LABEL}"]})})
            for net in (r.json() if r.status_code == 200 else []):
                uuid = (net.get("Labels") or {}).get("io.blessforge.server") or ""
                if uuid and uuid not in known and not net.get("Containers"):
                    d = await c.delete(f"/networks/{net.get('Name')}")
                    if d.status_code < 400:
                        gone.append(net.get("Name"))
        return gone

    async def _sold_address(self, c, name: str) -> str:
        """A running container's address on the sold servers' network."""
        r = await c.get(f"/containers/{name}/json")
        found = (r.json() or {}) if r.status_code == 200 else {}
        if not (found.get("State") or {}).get("Running"):
            raise RuntimeError_("the check's second container did not stay up", 502)
        nets = (found.get("NetworkSettings") or {}).get("Networks") or {}
        address = (nets.get(soldnet.NETWORK) or {}).get("IPAddress") or ""
        if not address:
            raise RuntimeError_("the check's second container has no address on "
                                "the network", 502)
        return address

    async def run_probe(self, argv_for: Callable[[str], list[str]], folder: Path,
                        wait: int) -> list[str]:
        """The closed network's check from inside: a container that only
        waits, and one that tries its connections -- the first one's address
        among them -- and prints what happened. Its output, as lines. Both
        are removed whatever happens."""
        folder.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "chown"):
            try:
                os.chown(folder, self.cfg.container_uid, self.cfg.container_gid)
            except OSError:
                pass
        fresh_native_tmp(folder)
        probe = self.container(soldnet.PROBE_UUID)
        peer = self.container(soldnet.PEER_UUID)
        waiting = probe_spec(self.cfg, folder, ["sleep", str(wait + 30)],
                             soldnet.PEER_UUID)
        assert_safe(waiting, self.cfg, folder)
        async with _docker_client(self.cfg, wait + 60) as c:
            await self._ensure_image(c, waiting["Image"])
            try:
                await self._recreate(c, peer, waiting)
                r = await c.post(f"/containers/{peer}/start")
                if r.status_code >= 400:
                    raise RuntimeError_(f"Docker could not start it: {r.text[:200]}", 502)
                address = await self._sold_address(c, peer)
                spec = probe_spec(self.cfg, folder, argv_for(address), soldnet.PROBE_UUID)
                assert_safe(spec, self.cfg, folder)
                await self._recreate(c, probe, spec)
                r = await c.post(f"/containers/{probe}/start")
                if r.status_code >= 400:
                    raise RuntimeError_(f"Docker could not start it: {r.text[:200]}", 502)
                try:
                    await c.post(f"/containers/{probe}/wait", timeout=wait)
                except httpx.TimeoutException:
                    raise RuntimeError_(f"it ran past {wait}s and was stopped", 504)
                logs = await c.get(f"/containers/{probe}/logs",
                                   params={"stdout": 1, "stderr": 1, "tail": 50})
                # The second container has to have been there, at the same
                # address, to the end: a try at one that has gone times out
                # too, and would look like a wall.
                if await self._sold_address(c, peer) != address:
                    raise RuntimeError_("the check's second container moved", 502)
            finally:
                for name in (probe, peer):
                    try:
                        await c.delete(f"/containers/{name}", params={"force": "true"})
                    except Exception:       # noqa: BLE001 -- the next check clears it
                        pass
        buf = bytearray(logs.content if logs.status_code == 200 else b"")
        text = b"".join(payload for _s, payload in demux(buf))
        return text.decode("utf-8", "replace").splitlines()


# --- a plain process (development only) ---------------------------------------------


class ProcessRunning(Running):
    def __init__(self, proc: asyncio.subprocess.Process, task):
        self.proc = proc
        self.task = task
        self._ps = None

    async def send(self, line: str) -> None:
        if self.proc.stdin is None or self.proc.returncode is not None:
            raise RuntimeError_("the server is not running", 409)
        self.proc.stdin.write((line.rstrip("\n") + "\n").encode())
        await self.proc.stdin.drain()

    async def stop(self, timeout: int, command: str = "stop") -> None:
        try:
            await self.send(command)
        except Exception:       # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(self.proc.wait(), timeout)
        except asyncio.TimeoutError:
            self.proc.kill()

    async def kill(self) -> None:
        if self.proc.returncode is None:
            self.proc.kill()

    async def stats(self) -> dict:
        return await asyncio.to_thread(self._reading)

    def _reading(self) -> dict:
        """CPU since the previous reading (no blocking interval), and memory."""
        try:
            import psutil
            if self._ps is None:
                self._ps = psutil.Process(self.proc.pid)
            p = self._ps
            mem = sum(c.memory_info().rss for c in [p, *p.children(recursive=True)])
            return {"cpu": p.cpu_percent(None), "mem": mem, "mem_percent": None}
        except Exception:       # noqa: BLE001
            return {}


class ProcessRuntime:
    """The server as a child process. NO isolation: development only."""
    name = "process"

    def __init__(self, cfg: AgentConfig):
        if not cfg.allow_unsafe_process_runtime:
            raise RuntimeError_("the process runtime is not allowed on this node")
        self.cfg = cfg

    async def info(self) -> dict:
        return {"docker": None, "runtime": "process (no isolation)",
                "running_containers": 0}

    async def host_ports(self) -> dict[int, str]:
        return {}               # no Docker to ask; a bind failure says the rest

    def _argv(self, server: dict, folder: Path, argv: list[str]) -> list[str]:
        if argv and argv[0] == "java":
            java = self.cfg.java_paths.get(int(server.get("java_major") or 21))
            if java:
                argv = [java, *argv[1:]]
        if os.name == "nt":
            # Forge/NeoForge write unix_args.txt with ':' separators, which a
            # Windows JVM reads as part of a path. They also write
            # win_args.txt beside it; use that one here.
            out = []
            for a in argv:
                if a.startswith("@") and a.endswith("unix_args.txt"):
                    alt = a[:-len("unix_args.txt")] + "win_args.txt"
                    if (folder / alt[1:]).exists():
                        a = alt
                out.append(a)
            argv = out
        return argv

    async def start(self, server: dict, folder: Path, on_output: Output,
                    on_exit: Exited) -> Running:
        argv = self._argv(server, folder, argv_of(server.get("execution_command") or ""))
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000      # CREATE_NO_WINDOW
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(folder), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs)

        async def pump():
            assert proc.stdout is not None
            # Not readline(): it raises on a line longer than its buffer,
            # and this server's exit would then never be noticed.
            lines = Lines()
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                for ln in lines.feed(chunk):
                    on_output(ln)
            for ln in lines.end():
                on_output(ln)
            await on_exit(await proc.wait())

        return ProcessRunning(proc, asyncio.create_task(pump()))

    async def remove(self, uuid: str) -> None:
        return None

    async def run_installer(self, server: dict, folder: Path, argv: list[str],
                            timeout: int, on_output: Output) -> int:
        argv = self._argv(server, folder, argv)
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(folder), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)

        async def read():
            assert proc.stdout is not None
            while True:
                line = await proc.stdout.readline()
                if not line:
                    return
                on_output(line.decode("utf-8", "replace").rstrip("\r\n"))
        try:
            await asyncio.wait_for(asyncio.gather(read(), proc.wait()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise RuntimeError_(f"the installer ran past {timeout}s and was stopped", 504)
        return int(proc.returncode or 0)


def runtime_for(cfg: AgentConfig):
    return DockerRuntime(cfg) if cfg.runtime == "docker" else ProcessRuntime(cfg)

