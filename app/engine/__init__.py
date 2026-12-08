"""The one door to every server: `from app import engine`.

Call sites stay short -- `await engine.read_file(server_id, "eula.txt")` --
and the routing lives here: `for_server(server_id)` finds the driver for the
node that server is on, and each wrapper below hands the call to it. Which
drivers exist is decided by `configure()`, from `ENGINE` in the environment:

  * `mock`  -- one in-memory node (`app/engine/mock.py`). Tests, and a UI
              you can click through with no node at all.
  * `agent` -- every node registered with BlessForge, each reached through
              its agent (`app/engine/agent.py`, WP-05).

A server is mapped to its node when it is listed or created. With a single
node there is nothing to look up.
"""
from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from app.engine.base import (EULA_ACCEPTED, POWER_ACTIONS, EngineError,
                             ServerEngine, java_in_command, java_of,
                             power_action, required_java_major, uptime_seconds)

__all__ = [
    "EULA_ACCEPTED", "POWER_ACTIONS", "EngineError", "ServerEngine",
    "java_in_command", "java_of", "power_action", "required_java_major",
    "uptime_seconds", "configure", "kind", "drivers", "remember", "for_server",
    "default_node", "load_nodes", "list_servers", "get_server", "get_stats", "create_server",
    "delete_server", "update_server", "power", "install", "set_runtime",
    "list_dir", "dir_exists", "read_file", "read_tail", "write_file", "delete_paths",
    "rename_path", "move_path", "create_entry", "ensure_dir", "upload_file",
    "upload_path", "upload_stream", "extract", "download_file", "stream_file", "wait_for_path",
    "walk", "search_files", "folder_usage", "node_system", "console_lines", "send_command",
    "read_manifest",
    "write_manifest",
]

_drivers: dict[str, ServerEngine] = {}
_server_node: dict[str, str] = {}
_configured: str | None = None


def configure(kind: str | None = None, *, drivers: dict[str, ServerEngine] | None = None
              ) -> None:
    """Choose the drivers. Called lazily on first use; tests call it directly.

    `drivers` installs an explicit {node_id: driver} map, which is how a test
    puts a fresh mock in place, and how the agent driver set is rebuilt when
    a node is added.
    """
    global _configured
    _drivers.clear()
    _server_node.clear()
    if drivers is not None:
        _drivers.update(drivers)
        _configured = kind or "custom"
        return
    from app import config
    kind = (kind or config.ENGINE or "mock").strip().lower()
    if kind == "mock":
        from app.engine.mock import MockEngine
        _drivers["mock"] = MockEngine(seed=config.ENGINE_MOCK_SEED)
    elif kind == "agent":
        try:
            from app.engine import agent
        except ImportError:
            raise EngineError("the agent driver is not installed in this build", 503)
        _drivers.update(agent.drivers_from_config())
    else:
        raise EngineError(f"unknown ENGINE {kind!r}; expected mock or agent")
    _configured = kind


def kind() -> str:
    _ensure()
    return _configured or ""


def drivers() -> dict[str, ServerEngine]:
    _ensure()
    return dict(_drivers)


def _ensure() -> None:
    if _configured is None:
        configure()


def remember(server_id: str, node: str) -> None:
    """Record which node a server lives on (from a listing, a create, the DB)."""
    if server_id and node:
        _server_node[server_id] = node


def for_server(server_id: str) -> ServerEngine:
    """The driver for the node holding this server."""
    _ensure()
    if not _drivers:
        raise EngineError("no node is registered, so there are no servers yet",
                          503)
    node = _server_node.get(server_id)
    if node and node in _drivers:
        return _drivers[node]
    if len(_drivers) == 1:
        return next(iter(_drivers.values()))
    raise EngineError(f"no node is known to hold server {server_id}", 404)


async def load_nodes() -> int:
    """Build an agent driver for every registered node, and map their servers.

    Only for ENGINE=agent. Called at start (API and worker) and after a node
    is registered. Returns how many nodes there are.
    """
    _ensure()
    if _configured != "agent":
        return len(_drivers)
    from sqlalchemy import select
    from app import db, nodes
    from app.db.models import Server
    from app.engine.agent import AgentEngine
    rows = await nodes.all_rows()
    fresh = {}
    tls = None
    if any(node.tls_fingerprint and node.scheme == "https" for node in rows):
        from app import nodetls
        tls = await nodetls.client_context()
    for node in rows:
        try:
            fresh[node.id] = AgentEngine(
                node, nodes.agent_url(node), nodes.token_header(node),
                tls if node.tls_fingerprint and node.scheme == "https" else None)
        except Exception as e:      # noqa: BLE001 -- one bad node is not all of them
            import logging
            logging.getLogger(__name__).warning("node %s skipped: %s", node.id, e)
    _drivers.clear()
    _drivers.update(fresh)
    async with db.session() as s:
        for sid, nid in (await s.execute(select(Server.uuid, Server.node_id))).all():
            if nid:
                remember(sid, nid)
    return len(_drivers)


async def _driver(server_id: str) -> ServerEngine:
    """for_server, falling back to the database for a server created elsewhere."""
    try:
        return for_server(server_id)
    except EngineError as e:
        if e.status != 404 or _configured != "agent":
            raise
    from app import db
    from app.db.models import Server
    async with db.session() as s:
        row = await s.get(Server, server_id)
    if row is None or not row.node_id:
        raise EngineError(f"no server {server_id}", 404)
    remember(server_id, row.node_id)
    if row.node_id not in _drivers:
        await load_nodes()
    return for_server(server_id)


def default_node() -> str:
    """Where a new server goes when the caller does not say."""
    _ensure()
    if not _drivers:
        raise EngineError("no node is configured to create a server on", 503)
    return next(iter(_drivers))


# --- servers ------------------------------------------------------------------


async def list_servers(side: str = "house") -> list[dict]:
    """The servers on every node. A node that does not answer is skipped,
    not fatal: one unplugged box must not blank the whole fleet.

    The house's own servers unless told otherwise: everything that lists
    servers was written for the people who run the house, and a sold server
    is not theirs to see (app/wall.py). `side="sold"` is the other side of
    the wall, `side="all"` both, for the few sums that are about the machine
    rather than about anybody's servers."""
    from app import wall
    _ensure()
    out: list[dict] = []
    errors: list[str] = []
    drivers = list(_drivers.items())
    # Every node at once: one slow node costs its own wait, not everyone's.
    found = await asyncio.gather(*(drv.list_servers() for _n, drv in drivers),
                                 return_exceptions=True)
    for (node, _drv), servers in zip(drivers, found):
        if isinstance(servers, EngineError):
            if len(_drivers) == 1:
                raise servers
            errors.append(f"{node}: {servers}")
            continue
        if isinstance(servers, BaseException):
            raise servers
        for s in servers:
            s.setdefault("node", node)
            remember(s.get("server_id"), node)
            out.append(s)
    return wall.side(out, side)


async def get_server(server_id: str) -> dict:
    return await (await _driver(server_id)).get_server(server_id)


async def get_stats(server_id: str) -> dict:
    return await (await _driver(server_id)).get_stats(server_id)


async def create_server(*, name: str, port: int, memory_mb: int,
                        mc_version: str = "", loader: str = "",
                        java_major: int | None = None, node: str | None = None,
                        server_id: str | None = None,
                        limits: dict | None = None,
                        kind: str = "personal",
                        allowance: dict | None = None) -> str:
    """`kind` decides the pool the server's memory comes from (app/pools.py):
    "customer" is sold memory, anything else the house's. The caller sets it
    from what the server is for -- never from a request's body.

    `allowance` is the customer's allowance the server is made in
    (app/allowances.py); only a node's agent engine can spend one."""
    _ensure()
    node = node or default_node()
    drv = _drivers.get(node)
    if drv is None:
        raise EngineError(f"unknown node {node!r}", 404)
    extra: dict = {} if kind == "personal" else {"kind": kind}
    if allowance is not None:
        from app.engine.agent import AgentEngine
        if not isinstance(drv, AgentEngine) or kind != "customer":
            raise EngineError("An allowance is spent on a sold server, on a real "
                              "machine.", 409)
        extra["allowance"] = allowance
    sid = await drv.create_server(
        name=name, port=port, memory_mb=memory_mb, mc_version=mc_version,
        loader=loader, java_major=java_major, server_id=server_id, limits=limits,
        **extra)
    remember(sid, node)
    return sid


async def delete_server(server_id: str, delete_files: bool = True) -> None:
    await (await _driver(server_id)).delete_server(server_id, delete_files)
    _server_node.pop(server_id, None)


async def update_server(server_id: str, fields: dict) -> None:
    await (await _driver(server_id)).update_server(server_id, fields)


async def refresh(server_id: str) -> None:
    """Send the server's record, as it stands, to its machine again."""
    await (await _driver(server_id)).update_server(server_id, {})


# What stops a server may always be done; everything else starts one.
_STOPS = ("stop", "kill")


async def _suspended(drv: ServerEngine, server_id: str) -> bool:
    """Whether this server's record says it is not being paid for. Only a
    sold server can be, and a sold server is only ever made on a real
    machine (`create_server` takes an allowance for no other driver). The
    mock engine writes no record of its own and runs where there is no
    database at all, so a start on it must not need one."""
    from app.engine.agent import AgentEngine
    if not isinstance(drv, AgentEngine):
        return False
    from app import allowances
    return await allowances.suspended(server_id)


async def power(server_id: str, action: str, confirm: bool = False) -> None:
    """Every start in the app comes through here (a person's, a schedule's,
    a world swap's, a jar update's), so this is where a server that is not
    being paid for is refused (app/billing.py). Its machine refuses too."""
    drv = await _driver(server_id)
    if power_action(action) not in _STOPS and await _suspended(drv, server_id):
        from app import allowances
        raise EngineError(await allowances.held_why(server_id), 409, {"error": "suspended"})
    if confirm:
        # Only a driver that knows about pools is told (the mock does not).
        await drv.power(server_id, power_action(action), confirm=True)
    else:
        await drv.power(server_id, power_action(action))


async def install(server_id: str, spec: dict, on_progress=None) -> dict:
    """`on_progress(progress)` is called as a fetch_many step moves."""
    drv = await _driver(server_id)
    if on_progress is None:
        return await drv.install(server_id, spec)
    return await drv.install(server_id, spec, on_progress=on_progress)


async def set_runtime(server_id: str, mc_version: str,
                      java_major: int | None = None) -> dict:
    """Put a server on the right Java. `java_major` from a template (which
    asked Mojang); without one, the offline table decides."""
    return await (await _driver(server_id)).set_runtime(server_id, mc_version,
                                                        java_major)


# --- files --------------------------------------------------------------------


async def list_dir(server_id: str, path: str = ".") -> dict:
    return await (await _driver(server_id)).list_dir(server_id, path)


async def dir_exists(server_id: str, path: str) -> bool:
    try:
        await list_dir(server_id, path)
        return True
    except EngineError:
        return False


async def read_file(server_id: str, path: str) -> str:
    return await (await _driver(server_id)).read_file(server_id, path)


async def read_tail(server_id: str, path: str, nbytes: int = 2 * 1024 * 1024) -> str:
    """The end of a text file, from a whole line on -- for logs past the
    size a whole read allows."""
    return await (await _driver(server_id)).read_tail(server_id, path, nbytes)


async def write_file(server_id: str, path: str, contents: str) -> None:
    await (await _driver(server_id)).write_file(server_id, path, contents)


async def delete_paths(server_id: str, rel_paths: list[str]) -> None:
    if rel_paths:
        await (await _driver(server_id)).delete_paths(server_id, rel_paths)


async def rename_path(server_id: str, path: str, new_name: str) -> None:
    await (await _driver(server_id)).rename_path(server_id, path, new_name)


async def move_path(server_id: str, path: str, dest_dir: str) -> None:
    await (await _driver(server_id)).move_path(server_id, path, dest_dir)


async def create_entry(server_id: str, parent: str, name: str,
                       directory: bool = False) -> None:
    await (await _driver(server_id)).create_entry(server_id, parent, name, directory)


async def ensure_dir(server_id: str, rel_dir: str) -> None:
    """mkdir -p: one level at a time, each one idempotent."""
    parts = [p for p in rel_dir.replace("\\", "/").split("/") if p and p != "."]
    parent = "."
    for part in parts:
        await create_entry(server_id, parent, part, directory=True)
        parent = part if parent == "." else f"{parent}/{part}"


async def upload_file(server_id: str, location: str, filename: str,
                      payload: bytes) -> None:
    await (await _driver(server_id)).upload_file(server_id, location, filename, payload)


async def upload_path(server_id: str, location: str, filename: str, src: Any) -> None:
    await (await _driver(server_id)).upload_path(server_id, location, filename, src)


async def upload_stream(server_id: str, location: str, filename: str, chunks: Any) -> None:
    """Write an upload to the node as it arrives, holding one chunk at a time."""
    await (await _driver(server_id)).upload_stream(server_id, location, filename, chunks)


async def extract(server_id: str, rel_zip_path: str) -> None:
    """Unpack a zip that is already in the server folder, into its folder.

    Finished when this returns -- unlike the controller this replaced, whose
    unzip answered "started" and left the caller to poll for the result.
    """
    await (await _driver(server_id)).extract(server_id, rel_zip_path)


async def world_backups(server_id: str) -> dict:
    return await (await _driver(server_id)).world_backups(server_id)


async def world_backup_start(server_id: str, opts: dict) -> str:
    return await (await _driver(server_id)).world_backup_start(server_id, opts)


async def world_backup_job(job_id: str) -> dict:
    """A node's backup job. Every node is asked until one knows it: job ids
    are random, and a panel with one node asks once."""
    last: Exception | None = None
    for drv in drivers().values():
        try:
            return await drv.world_backup_job(job_id)
        except EngineError as e:
            last = e
    raise last or EngineError("no such backup job", 404)


async def world_backup_restore(server_id: str, snapshot_id: str, opts: dict) -> str:
    return await (await _driver(server_id)).world_backup_restore(server_id, snapshot_id,
                                                                  opts)


async def world_backup_delete(server_id: str, snapshot_id: str) -> None:
    await (await _driver(server_id)).world_backup_delete(server_id, snapshot_id)


async def world_backup_stream(server_id: str, snapshot_id: str) -> AsyncIterator[bytes]:
    async for chunk in (await _driver(server_id)).world_backup_stream(server_id, snapshot_id):
        yield chunk


async def compress(server_id: str, rel_paths: list[str], dest_rel: str) -> str:
    """Zip files or folders into dest_rel, in the server folder, on the node."""
    return await (await _driver(server_id)).compress(server_id, rel_paths, dest_rel)


async def download_file(server_id: str, rel_path: str) -> bytes:
    return await (await _driver(server_id)).download_file(server_id, rel_path)


async def stream_file(server_id: str, rel_path: str) -> AsyncIterator[bytes]:
    async for chunk in (await _driver(server_id)).stream_file(server_id, rel_path):
        yield chunk


async def wait_for_path(server_id: str, rel_path: str, timeout: float,
                        poll: float = 3.0) -> bool:
    """Poll until `rel_path` exists. False on timeout."""
    import asyncio
    import posixpath
    parent = posixpath.dirname(rel_path.rstrip("/")) or "."
    target = posixpath.basename(rel_path.rstrip("/"))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            if target in await list_dir(server_id, parent):
                return True
        except EngineError:
            pass
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(poll)


async def search_files(server_id: str, query: str, root: str = ".",
                       limit: int = 300) -> list[dict]:
    """Entries under `root` whose name contains `query`. On the node in one
    request where the driver can; walked from here otherwise."""
    drv = await _driver(server_id)
    own = getattr(drv, "search_files", None)
    if own is not None:
        return await own(server_id, query, root, limit)
    q = query.lower()
    return [e for e in await walk(server_id, root, max_entries=8000)
            if q in e["name"].lower()][:limit]


async def node_system(server_id: str | None = None) -> dict | None:
    """What the node a server runs on (or the default node) has: RAM, CPUs,
    load. None where the driver cannot say -- the mock, or a node down."""
    drv = await _driver(server_id) if server_id else _drivers.get(default_node())
    if drv is None or not hasattr(drv, "_call"):
        return None
    try:
        return await drv._call("GET", "/v1/system", timeout=10)
    except EngineError:
        return None


async def nodes_memory() -> list[dict]:
    """Per node: the memory its running servers' limits commit, against its
    RAM -- concurrently, and a node that does not answer is just left out."""
    _ensure()

    async def one(node_id: str, drv) -> dict | None:
        if not hasattr(drv, "_call"):
            return None
        try:
            sysinfo = await drv._call("GET", "/v1/system", timeout=3)
        except EngineError:
            return None
        report = sysinfo.get("pools") if isinstance(sysinfo.get("pools"), dict) else {}
        return {"node": node_id, "total_mb": int((sysinfo.get("ram_bytes") or 0) // 1048576),
                "committed_mb": int((sysinfo.get("committed_bytes") or 0) // 1048576),
                "running": sysinfo.get("running"),
                # Which servers hold that memory, for the pools (app/pools.meters).
                "active": [str(u) for u in report.get("active") or []]}
    found = await asyncio.gather(*(one(n, d) for n, d in list(_drivers.items())))
    return [f for f in found if f]


async def node_of(server_id: str) -> str | None:
    """The machine a server lives on, when a node agent runs it -- the only
    kind of server that has a RAM pool (app/pools.py). None for the
    in-memory engine, or a server nothing is known to hold."""
    try:
        drv = await _driver(server_id)
    except EngineError:
        return None
    return getattr(drv, "node_id", None) if hasattr(drv, "_call") else None


async def node_live(node_id: str, timeout: float = 5) -> dict | None:
    """What one node's agent says now, for the RAM pools (app/pools.py):
    its memory, whether it knows about pools, whether its kernel holds them,
    and which servers are up or about to be. None if it cannot be asked."""
    _ensure()
    drv = _drivers.get(node_id)
    if drv is None or not hasattr(drv, "_call"):
        return None
    try:
        sysinfo = await drv._call("GET", "/v1/system", timeout=timeout)
    except EngineError:
        return None
    report = sysinfo.get("pools") if isinstance(sysinfo.get("pools"), dict) else None
    # The servers the agent counts as holding memory: up, booting or queued.
    running = {str(u) for u in (report or {}).get("active") or []}
    return {"total_mb": int((sysinfo.get("ram_bytes") or 0) // 1048576),
            "memory_mode": sysinfo.get("memory_mode") or "hard",
            "supported": bool(report and report.get("supported")),
            "kernel": bool(report and report.get("kernel")),
            "kernel_why": (report or {}).get("kernel_why"),
            "agent": report, "running": running,
            # The closed network sold servers run on (agent/soldnet.py), as
            # the agent knows it now. None from an agent that has not got one.
            "network": _network_report(sysinfo.get("sold_network")),
            "agent_version": sysinfo.get("agent_version"),
            # The machine's own disk, and each server's as the agent last
            # measured it (the dashboard, app/dashboard.py).
            "disk_total_mb": _mb(sysinfo.get("disk_total")),
            "disk_free_mb": _mb(sysinfo.get("disk_free")),
            "disks": _disks(sysinfo.get("disk_used_mb")),
            # How the machine keeps each server's disk limit: "kernel" or
            # "watchdog" (with why not the kernel), or None from an older agent.
            "disk_limits": _disk_limits(sysinfo.get("disk_limits")),
            # When the agent's TLS certificate ends (epoch), if it has one.
            "tls_not_after": _epoch((sysinfo.get("tls") or {}).get("not_after")
                                    if isinstance(sysinfo.get("tls"), dict) else None),
            # Backups kept off the machine: whether restic is there, and which.
            "offsite": _offsite(sysinfo.get("offsite"))}


def _offsite(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    found = value.get("restic")
    return {"restic": found[:20] if isinstance(found, str) else None,
            "busy": bool(value.get("busy"))}


def _disk_limits(value) -> dict | None:
    if not isinstance(value, dict) or value.get("mode") not in ("kernel", "watchdog", "none"):
        return None
    why = value.get("why")
    return {"mode": value["mode"], "why": str(why)[:300] if why else None}


def _epoch(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def is_agent(node_id: str) -> bool:
    """Whether this node is a machine with an agent to ask (not the
    single-box Docker engine or the test stand-in)."""
    _ensure()
    return hasattr(_drivers.get(node_id), "_call")


def _mb(value) -> int | None:
    """Bytes an agent reported, as whole MB; None if it is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value // 1048576)


def _disks(value) -> dict[str, int]:
    """An agent's per-server disk figures, kept to what they can be: a
    server's id and a whole number of MB. Anything else is dropped."""
    if not isinstance(value, dict):
        return {}
    return {str(k): int(v) for k, v in list(value.items())[:5000]
            if isinstance(k, str) and 0 < len(k) <= 64
            and isinstance(v, int) and not isinstance(v, bool) and v >= 0}


def _network_report(got) -> dict | None:
    """An agent's word on its closed network, reduced to what the panel
    uses, each in the type it is used as. It is shown to the owner and
    written to the audit log, so nothing else an agent might send rides
    along, and "closed" is only ever the literal true: anything else an
    agent says there is not closed."""
    if not isinstance(got, dict) or "closed" not in got:
        return None
    closed = got.get("closed")
    checked = got.get("checked")
    outside = got.get("outside")
    return {"closed": True if closed is True else (None if closed is None else False),
            "enforced": got.get("enforced") is not False,
            "why": " ".join(str(got.get("why") or "").split())[:300],
            "checked": float(checked) if isinstance(checked, (int, float))
            and not isinstance(checked, bool) else None,
            "outside": outside if isinstance(outside, int)
            and not isinstance(outside, bool) and outside > 0 else 0}


async def sold_network(node_id: str, *, check: bool = False,
                       timeout: float = 75) -> dict | None:
    """What a node's agent says about the closed network its sold servers
    run on: {"closed", "enforced", "why", "checked", "outside"}. It looks
    first if what it knows is stale (a few seconds), and `check` makes it
    look now whatever it knows. None if the machine cannot be asked, or its
    agent is not one that says."""
    _ensure()
    drv = _drivers.get(node_id)
    if drv is None or not hasattr(drv, "_call"):
        return None
    try:
        if check:
            got = await drv._call("POST", "/v1/sold-network/check", timeout=timeout)
        else:
            got = await drv._call("GET", "/v1/sold-network", params={"wait": "true"},
                                  timeout=timeout)
    except EngineError:
        return None
    return _network_report(got)


async def push_pools(node_id: str, split: dict) -> dict | None:
    """Tell a node's agent its RAM split. Returns what it answered, or None
    if it could not be told now -- it asks for it again whenever it starts."""
    _ensure()
    drv = _drivers.get(node_id)
    if drv is None or not hasattr(drv, "_call"):
        return None
    try:
        return await drv._call("PUT", "/v1/pools", json=split, timeout=15)
    except EngineError:
        return None


async def folder_usage(server_id: str) -> dict | None:
    """Bytes and files per top-level folder, measured on the node in one
    request -- or None where the driver cannot, and the caller walks."""
    drv = await _driver(server_id)
    own = getattr(drv, "folder_usage", None)
    return await own(server_id) if own is not None else None


async def walk(server_id: str, root: str = ".", max_entries: int = 20000) -> list[dict]:
    """Every entry under `root`, breadth first, at most `max_entries`."""
    import posixpath
    out: list[dict] = []
    queue = [root]
    seen = 0
    while queue and seen < max_entries:
        current = queue.pop(0)
        try:
            entries = await list_dir(server_id, current)
        except EngineError:
            continue
        for name, meta in entries.items():
            if not isinstance(meta, dict):
                continue
            rel = (meta.get("path") or (
                name if current == "." else posixpath.join(current, name)
            )).replace("\\", "/")
            seen += 1
            if meta.get("dir"):
                queue.append(rel)
                out.append({"path": rel, "name": name, "dir": True})
            else:
                out.append({"path": rel, "name": name, "dir": False,
                            "size": meta.get("size"),
                            "modified": meta.get("modified")})
    return out


# --- console ------------------------------------------------------------------


async def console_lines(server_id: str, *, from_file: bool = False) -> list[str]:
    return await (await _driver(server_id)).console_lines(server_id, from_file=from_file)


async def keep_in_cache(server_id: str, path: str, sha1: str) -> bool:
    """Keep a file from the server's folder in its node's download cache, for
    the next install there. False where the driver has no such cache."""
    drv = await _driver(server_id)
    fn = getattr(drv, "keep_in_cache", None)
    if fn is None:
        return False
    await fn(server_id, path, sha1)
    return True


async def host_ports(server_id: str) -> list[dict]:
    """Host ports in use on the machine that runs this server, by anything
    (other apps' containers too); empty where the driver cannot say."""
    drv = await _driver(server_id)
    fn = getattr(drv, "host_ports", None)
    return [] if fn is None else await _unnamed(await fn(server_id), server_id)


async def node_host_ports(node: str | None = None) -> list[dict]:
    """host_ports for a node rather than a server: where a new server would
    go (the default node) when no node is named."""
    _ensure()
    drv = _drivers.get(node or default_node()) if _drivers else None
    fn = getattr(drv, "host_ports", None)
    return [] if fn is None else await _unnamed(await fn(""), None)


async def _unnamed(held: list[dict], viewer: str | None) -> list[dict]:
    """A machine's held ports, as the one asking may know them.

    The node names the server behind each port, which is right between two
    of the house's own servers and wrong across the wall (app/wall.py): a
    sold server's name is not the panel's to read, and nobody else's server
    is a customer's. Those stay in the answer as a port that is taken, held
    by "another server", so nothing is offered a port it cannot have."""
    from app import wall
    if not any(p.get("server") and p.get("server") != viewer for p in held):
        return held
    try:
        sold = await wall.sold_ids()
    except Exception:       # noqa: BLE001 -- cannot tell, so nobody is named
        sold = None
    out = []
    for p in held:
        sid = p.get("server")
        if sid and sid != viewer and (sold is None or sid in sold or viewer in sold):
            p = {**p, "by": wall.SOMEBODY, "server": None}
        out.append(p)
    return out


async def console_since(server_id: str, after: int | None) -> dict | None:
    """The numbered console after `after`, or None for a driver whose
    console is not numbered (the in-memory engine)."""
    drv = await _driver(server_id)
    fn = getattr(drv, "console_since", None)
    return None if fn is None else await fn(server_id, after)


async def send_command(server_id: str, command: str) -> dict:
    line = (command or "").strip()
    if not line:
        raise ValueError("no command given")
    return await (await _driver(server_id)).send_command(server_id, line)


# --- the BlessForge manifest ----------------------------------------------------


async def read_manifest(server_id: str) -> dict:
    """Our own per-server record of what was installed and from where."""
    import json
    from app import config
    for name in (config.STUDIO_MANIFEST, *config.LEGACY_MANIFESTS):
        try:
            data = json.loads(await read_file(server_id, name))
            if isinstance(data, dict):
                return data
        except Exception:      # noqa: BLE001 -- absent or torn: try the next
            continue
    return {}


async def write_manifest(server_id: str, data: dict) -> None:
    import json
    from app import config
    await write_file(server_id, config.STUDIO_MANIFEST, json.dumps(data, indent=2))
