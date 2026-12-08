"""The engine driver for a node running the BlessForge agent.

One `AgentEngine` per registered node. A server's record -- name, port,
startup command, Java, limits -- lives in BlessForge's own `servers` table:
that row is the desired state, the agent's container is made from it, and
it is what the agent fetches (`/api/agent/servers`) to reconcile when it
starts. So every change is written to the row first and then pushed to the
agent (`PUT /v1/servers/{uuid}`); if the push fails, the change is still
recorded and the agent picks it up on its next reconcile.

Everything else -- power, console, files, installs -- is a call to the
agent's /v1 API with the node token.
"""
from __future__ import annotations

import asyncio
import time
import uuid as uuidlib
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from sqlalchemy import select

from app import db, pools
from app.db.models import Node, Server
from app.engine.base import EngineError, power_action, required_java_major

# Fields the rest of the app calls a record by, and the columns behind them.
_FIELD_COLUMNS = {"server_name": "name", "server_port": "port",
                  "executable": "executable", "execution_command": "execution_command",
                  "java_major": "java_major", "auto_start": "auto_start"}


def spec_of(row: Server) -> dict:
    """The desired state the agent builds a container from."""
    limits = dict(row.limits or {})
    # A sold plan's disk is in GB (app/catalogue.py); the agent's disk
    # watchdog reads MB (agent/containers.py limits_of). Without this a
    # plan's disk was never held to on its machine.
    disk_gb = limits.get("disk_gb")
    if isinstance(disk_gb, int) and not isinstance(disk_gb, bool) and disk_gb > 0:
        limits["disk_mb"] = disk_gb * 1024
    from app import config
    return {"uuid": row.uuid, "name": row.name, "port": row.port,
            "java_major": row.java_major, "execution_command": row.execution_command,
            # The same sum the pools count it at (pools.size_of).
            "memory_mb": pools.size_of(limits), "limits": limits,
            # Whose memory it draws from (app/pools.py): decided by what the
            # server is, here, and by nothing a request or a limit can say.
            "pool": pools.pool_of(row.kind),
            "auto_start": bool(row.auto_start),
            # Not being paid for (app/billing.py): the machine starts it for
            # nobody, itself included (after a crash, at boot).
            # Held for abuse (app/abuse.py) is the same to the machine.
            "suspended": row.suspended_at is not None or row.held_at is not None,
            # Port: automatic -- the node picks a free one at each start.
            "port_auto": bool(limits.get("port_auto")),
            "port_range": list(config.GAME_PORT_RANGE)}


_SET_ASIDE = ("Port {port} is set aside for another server on this machine. Pick "
              "another one, or use Port: automatic.")


async def _set_aside(s, node_id: str, port: int) -> bool:
    """Whether a sold server on this machine is set to this port. Such a
    port is that server's alone, running or not: two servers on one port is
    how the house switches between its own, and across the wall it would be
    how one server keeps another from starting."""
    return (await s.execute(select(Server.uuid).where(
        Server.node_id == node_id, Server.port == int(port),
        Server.kind == "customer").limit(1))).first() is not None


def record_of(row: Server) -> dict:
    limits = dict(row.limits or {})
    return {"server_id": row.uuid, "server_name": row.name, "server_port": row.port,
            "executable": row.executable, "execution_command": row.execution_command,
            "java_major": row.java_major,
            "memory_mb": int(limits.get("memory_mb") or 2048), "limits": limits,
            "node": row.node_id, "path": f"{row.node_id}:{row.uuid}",
            # With its zone: SQLite hands back a naive UTC time, and a browser
            # reads a zoneless ISO string as local -- a server made a minute
            # ago in India showed "added 6 h ago".
            "created": (time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                      time.gmtime(db.epoch(row.created_at)))
                        if row.created_at else ""),
            "type": "minecraft-java", "auto_start": bool(row.auto_start),
            "kind": row.kind, "status": row.status, "template": row.template,
            "mc_version": row.mc_version}


# One long-lived client per node (per event loop): a new one per call cost a
# TCP connection -- and a TLS handshake in production -- per request, five a
# second per console viewer, and building one blocks the loop for 60-100 ms.
# Keyed by URL and token rather than kept on the AgentEngine, because
# load_nodes() rebuilds the drivers whenever a node is registered.
_clients: dict[tuple, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}


def _shared(url: str, header: str, tls=None) -> httpx.AsyncClient:
    """`tls`: the panel's mutual-TLS context (app/nodetls.py) for a node
    reached that way; None for the default checks (or plain HTTP)."""
    loop = asyncio.get_running_loop()
    key = (url, header, id(tls) if tls is not None else None)
    held = _clients.get(key)
    if held and held[0] is loop and not held[1].is_closed:
        return held[1]
    made = httpx.AsyncClient(base_url=url, timeout=60, verify=tls if tls is not None else True,
                             headers={"Authorization": header})
    _clients[key] = (loop, made)
    return made


async def close_clients() -> None:
    """On shutdown: close the clients this event loop opened."""
    loop = asyncio.get_running_loop()
    for key, (owner, c) in list(_clients.items()):
        if owner is loop:
            await c.aclose()
        _clients.pop(key, None)


# The fleet page asks for every server's stats on each poll. One GET
# /v1/stats per node answers all of them (the agent reads them from its own
# sampler), kept for a moment and shared; a node that does not answer in a
# few seconds leaves its last reading, marked down, rather than holding the
# page for 15 s per server.
STATS_TTL = 2.0
NODE_TIMEOUT = 3.0
_stats: dict[str, dict] = {}


class AgentEngine:
    name = "agent"

    def __init__(self, node: Node, url: str, header: str, tls=None):
        self.node_id = node.id
        self.url = url.rstrip("/")
        self.header = header
        # The panel's mutual-TLS context when this node was given a
        # certificate by the panel's authority (app/nodetls.py).
        self.tls = tls

    # --- plumbing --------------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        """This node's one long-lived client (see _shared)."""
        return _shared(self.url, self.header, self.tls)

    async def _token_changed(self) -> bool:
        """Read this node's token again from the database. True when it is
        not the one this driver holds (and the driver now holds the new one).

        The panel gives the bundled agent a new token when its config file
        is missing (nodes.ensure_local) -- after an install was copied to a
        new place, for one. A worker that read the node a moment before that
        would otherwise be refused by the agent until it was restarted."""
        from app import nodes
        async with db.session() as s:
            node = await s.get(Node, self.node_id)
        if node is None:
            return False
        try:
            header = nodes.token_header(node)
        except Exception:       # noqa: BLE001 -- a token this process cannot read
            return False
        if header == self.header:
            return False
        self.header = header
        return True

    async def _call(self, method: str, path: str, *, timeout: float = 60, **kw) -> Any:
        try:
            r = await self._client().request(method, path, timeout=timeout, **kw)
            # Refused as "not this node's token": the token may have been
            # changed since this driver was built. Asked once more with the
            # database's token, and only when that is a different one. The
            # node refused before reading the request, so nothing ran twice.
            # A body that is read as it is sent (an upload) cannot be sent
            # again: that call fails this once and the next one has the token.
            if r.status_code == 401 and await self._token_changed() \
                    and isinstance(kw.get("content"), (bytes, str, type(None))):
                r = await self._client().request(method, path, timeout=timeout, **kw)
        except httpx.HTTPError as e:
            raise EngineError(f"node {self.node_id} is not answering ({type(e).__name__})",
                              503)
        if r.status_code >= 400:
            try:
                body = r.json()
                detail = body.get("detail")
            except ValueError:
                body, detail = None, r.text[:300]
            raise EngineError(str(detail or f"node {self.node_id} answered {r.status_code}"),
                              r.status_code, body if isinstance(body, dict) else detail)
        if not r.content:
            return None
        ctype = r.headers.get("content-type", "")
        return r.json() if "json" in ctype else r.content

    async def _row(self, s, server_id: str) -> Server:
        row = await s.get(Server, server_id)
        if row is None or row.node_id != self.node_id:
            raise EngineError(f"no server {server_id} on node {self.node_id}", 404)
        return row

    async def _push(self, row: Server) -> None:
        await self._call("PUT", f"/v1/servers/{row.uuid}", json=spec_of(row))

    # --- backups kept off the machine (app/offsite.py, agent/offsite.py) -----------

    async def offsite_start(self, kind: str, body: dict) -> dict:
        """Start a night or a drill on this machine. The body holds the
        storage's keys: it goes to the agent and nowhere else."""
        if kind not in ("night", "drill"):
            raise EngineError("no such backup run", 400)
        return await self._call("POST", f"/v1/offsite/{kind}", json=body, timeout=60)

    async def offsite_job(self, job_id: str) -> dict:
        return await self._call("GET", f"/v1/offsite/jobs/{job_id}", timeout=30)

    # --- servers ------------------------------------------------------------------

    async def list_servers(self) -> list[dict]:
        async with db.session() as s:
            rows = (await s.execute(select(Server).where(Server.node_id == self.node_id)
                                    .order_by(Server.created_at))).scalars().all()
            return [record_of(r) for r in rows]

    async def get_server(self, server_id: str) -> dict:
        async with db.session() as s:
            return record_of(await self._row(s, server_id))

    async def _node_stats(self) -> dict:
        """This node's GET /v1/stats, shared by every server on it for
        STATS_TTL seconds and fetched once however many ask at the same
        moment. A node that does not answer within NODE_TIMEOUT leaves the
        last reading in place, marked down."""
        loop = asyncio.get_running_loop()
        ent = _stats.get(self.node_id)
        if ent is None or ent["loop"] is not loop:
            ent = _stats[self.node_id] = {"loop": loop, "at": -1e9, "servers": {},
                                          "ok": None, "legacy": False, "task": None}
        if time.monotonic() - ent["at"] < STATS_TTL:
            return ent
        if ent["task"] is None or ent["task"].done():
            ent["task"] = asyncio.ensure_future(self._fetch_stats(ent))
        await asyncio.shield(ent["task"])
        return ent

    async def _fetch_stats(self, ent: dict) -> None:
        try:
            out = await self._call("GET", "/v1/stats", timeout=NODE_TIMEOUT)
            ent.update(servers=dict(out.get("servers") or {}), ok=True)
        except EngineError as e:
            ent["ok"] = False
            ent["legacy"] = e.status == 404     # an agent from before /v1/stats
        ent["at"] = time.monotonic()

    async def get_stats(self, server_id: str) -> dict:
        ent = await self._node_stats()
        known = ent["servers"].get(server_id)
        if ent["legacy"] or (ent["ok"] and known is None):
            # An older agent, or a server the last reading did not have yet.
            live = await self._call("GET", f"/v1/servers/{server_id}", timeout=NODE_TIMEOUT)
            stats = dict(live.get("stats") or {})
        elif known is not None:
            stats = dict(known)
            if not ent["ok"]:
                # The node did not answer: its last reading, marked as such.
                stats["node_down"] = True
        else:
            raise EngineError(f"node {self.node_id} is not answering", 503)
        stats.setdefault("max", None)
        stats.setdefault("world_name", "world")
        stats.setdefault("world_size", None)
        return stats

    async def create_server(self, *, name: str, port: int, memory_mb: int,
                            mc_version: str = "", loader: str = "",
                            java_major: int | None = None,
                            server_id: str | None = None,
                            limits: dict | None = None,
                            kind: str = "personal",
                            allowance: dict | None = None) -> str:
        """`allowance` ({"id", "user_id"}): the customer's allowance this
        server is made in (app/allowances.py). It is spent in the same
        transaction that writes the server, the server is that customer's
        from the first instant, and its port is one nobody else holds."""
        from app import allowances
        sid = server_id or str(uuidlib.uuid4())
        held = {"memory_mb": int(memory_mb), **(limits or {})}
        in_use: set[int] = set()
        if allowance is not None:
            # What the machine says is in use right now (other apps too), so
            # the port chosen below is not one of those. Asked before the
            # transaction: a node that is slow to answer holds no lock.
            try:
                in_use = {int(p["port"]) for p in await self.host_ports("")
                          if p.get("port")}
            except Exception:       # noqa: BLE001 -- the start itself is the last word
                in_use = set()
        try:
            async with db.session() as s:
                # Its pool must have the room, checked with the node's row
                # locked so two creations cannot share the last of it.
                await pools.admit(s, node_id=self.node_id, kind=kind,
                                  new_mb=pools.size_of(held),
                                  allowance_id=(allowance or {}).get("id"))
                room = None
                if allowance is not None:
                    room = await allowances.take(
                        s, allowance_id=allowance["id"], user_id=allowance["user_id"],
                        node_id=self.node_id, memory_mb=pools.size_of(held))
                    # Room given by a plan carries the plan's other limits
                    # (CPU, disk, backups). They are the room's, read from
                    # its row, and win over anything that was passed in.
                    held.update(allowances.server_limits(room))
                    port = await allowances.free_port(s, self.node_id, in_use)
                elif await _set_aside(s, self.node_id, int(port)):
                    raise EngineError(_SET_ASIDE.format(port=int(port)), 409)
                # The house's servers may share a port among themselves (one
                # runs at a time; the node checks at start), so a port in use
                # is not refused here. A sold server's port is never shared.
                row = Server(uuid=sid, kind=kind, node_id=self.node_id,
                             name=name[:120], port=int(port), template=loader or "",
                             mc_version=mc_version or "",
                             java_major=java_major or (required_java_major(mc_version)
                                                       if mc_version else None),
                             limits=held, status="installing")
                s.add(row)
                await s.flush()
                if room is not None:
                    allowances.bind(s, room, row)
                    await s.flush()
                spec = spec_of(row)
        except pools.PoolError as e:
            raise EngineError(str(e), e.status, dict(e.body)) from None
        except allowances.AllowanceError as e:
            raise EngineError(str(e), e.status, dict(e.body)) from None
        try:
            await self._call("PUT", f"/v1/servers/{sid}", json=spec)
        except EngineError:
            # Nothing exists on the node, so nothing is left in the panel either
            # (and an allowance it was made in is free again).
            async with db.session() as s:
                await allowances.unbind(s, sid)
                row = await s.get(Server, sid)
                if row is not None:
                    await s.delete(row)
            raise
        return sid

    async def delete_server(self, server_id: str, delete_files: bool = True) -> None:
        from app import allowances
        async with db.session() as s:
            await self._row(s, server_id)
        try:
            await self._call("DELETE", f"/v1/servers/{server_id}",
                             params={"files": "true" if delete_files else "false"},
                             timeout=120)
        except EngineError as e:
            if e.status != 404:
                raise
        async with db.session() as s:
            await allowances.unbind(s, server_id)
            row = await s.get(Server, server_id)
            if row is not None:
                await s.delete(row)

    async def update_server(self, server_id: str, fields: dict) -> None:
        try:
            spec = await self._write(server_id, fields)
        except pools.PoolError as e:
            raise EngineError(str(e), e.status, dict(e.body)) from None
        await self._call("PUT", f"/v1/servers/{server_id}", json=spec)

    async def _write(self, server_id: str, fields: dict) -> dict:
        """Record the change; returns the spec to push. Nothing is written
        if the server's pool has no room for a larger container."""
        async with db.session() as s:
            row = await self._row(s, server_id)
            was = pools.size_of(row.limits)
            port = int(fields.get("server_port") or row.port)
            if port != row.port:
                # A sold server keeps the port it was made with, and nobody
                # else's server moves onto one (app/wall.py): sharing a port
                # is how one server stops another.
                if row.kind == "customer":
                    raise EngineError("This server's port is the one it was given, "
                                      "and cannot be changed.", 409)
                if await _set_aside(s, self.node_id, port):
                    raise EngineError(_SET_ASIDE.format(port=port), 409)
            if fields.get("auto_start") or (row.auto_start and "server_port" in fields):
                other = (await s.execute(select(Server).where(
                    Server.node_id == self.node_id, Server.port == port,
                    Server.uuid != server_id, Server.auto_start.is_(True)))).scalars().first()
                if other is not None:
                    raise EngineError(
                        f"{other.name} already starts by itself on port {port}; only one "
                        "server on a port can.", 409,
                        {"conflict": {"server": other.uuid, "name": other.name,
                                      "port": port}})
            for key, value in fields.items():
                if key in _FIELD_COLUMNS:
                    setattr(row, _FIELD_COLUMNS[key],
                            int(value) if key in ("server_port", "java_major")
                            and value is not None else value)
                elif key == "memory_mb":
                    row.limits = {**(row.limits or {}), "memory_mb": int(value)}
                elif key == "limits":
                    row.limits = {**(row.limits or {}), **dict(value or {})}
                else:
                    raise EngineError(f"cannot change {key}", 400)
            if fields.get("execution_command"):
                row.status = "ready"
            # However the size was changed (memory_mb, or inside limits), the
            # pool is asked about what the row now says.
            await pools.admit(s, node_id=row.node_id or self.node_id, kind=row.kind,
                              new_mb=pools.size_of(row.limits), server_uuid=row.uuid,
                              old_mb=was)
            await s.flush()
            return spec_of(row)

    async def power(self, server_id: str, action: str, confirm: bool = False) -> None:
        """`confirm`: a person has been told this start takes the house pool
        past its size and chose to start anyway. The node decides whether
        that is allowed there (agent/pools.py)."""
        asked = {"action": power_action(action), **({"confirm": True} if confirm else {})}
        try:
            await self._call("POST", f"/v1/servers/{server_id}/power", json=asked,
                             timeout=180)
        except EngineError as e:
            if not (isinstance(e.body, dict) and e.body.get("suspended")):
                raise
            # The machine holds it suspended. Whether it is, is the record's
            # to say (app/billing.py): if the record says it is not, the
            # machine missed being told when the payment came. It is told
            # now, and asked once more.
            async with db.session() as s:
                row = await self._row(s, server_id)
                if row.suspended_at is not None or row.held_at is not None:
                    raise
                await self._push(row)
            await self._call("POST", f"/v1/servers/{server_id}/power", json=asked,
                             timeout=180)
        # Whatever the node said a moment ago is about to be wrong.
        held = _stats.get(self.node_id)
        if held is not None:
            held["at"] = -1e9

    async def install(self, server_id: str, spec: dict, on_progress=None) -> dict:
        job = await self._call("POST", f"/v1/servers/{server_id}/install", json=spec)
        deadline = time.time() + int(spec.get("timeout") or 900) + 120
        seen = None
        while time.time() < deadline:
            rec = await self._call("GET", f"/v1/servers/{server_id}/install/{job['job_id']}")
            if rec["status"] == "done":
                return {"ok": True, "files": rec.get("files") or [],
                        "output": rec.get("output") or [],
                        "fetched": rec.get("fetched"), "progress": rec.get("progress")}
            if rec["status"] == "error":
                raise EngineError(rec.get("error") or "the install failed", 500,
                                  {"output": rec.get("output") or [],
                                   "fetched": rec.get("fetched"),
                                   "failed": rec.get("failed")})
            if rec["status"] == "waiting":
                # Queued behind another install on the node: its own clock
                # starts when it does.
                deadline = time.time() + int(spec.get("timeout") or 900) + 120
            progress = rec.get("progress")
            if progress and progress != seen:
                # A pack's mods on a slow line can take longer than any fixed
                # deadline; one still moving is not stuck.
                seen = progress
                deadline = time.time() + int(spec.get("timeout") or 900) + 120
                if on_progress is not None:
                    on_progress(progress)
            await asyncio.sleep(1.0)
        raise EngineError("the install did not finish in time", 504)

    async def set_runtime(self, server_id: str, mc_version: str,
                          java_major: int | None = None) -> dict:
        want = int(java_major or required_java_major(mc_version))
        async with db.session() as s:
            row = await self._row(s, server_id)
            old = row.java_major
            row.java_major = want
            spec = spec_of(row)
        await self._call("PUT", f"/v1/servers/{server_id}", json=spec)
        return {"changed": old != want, "java_major": want,
                "java_path": f"java {want} runtime",
                **({} if old != want else {"reason": "already correct"})}

    # --- files ---------------------------------------------------------------------

    async def list_dir(self, server_id: str, path: str = ".") -> dict:
        out = await self._call("GET", f"/v1/servers/{server_id}/files",
                               params={"path": path})
        return out["entries"]

    async def folder_usage(self, server_id: str) -> dict:
        return await self._call("GET", f"/v1/servers/{server_id}/files/usage",
                                params={"path": "."})

    async def search_files(self, server_id: str, query: str, root: str,
                           limit: int) -> list[dict]:
        out = await self._call("GET", f"/v1/servers/{server_id}/files/search",
                               params={"q": query, "path": root, "limit": limit})
        return list(out.get("results") or [])[:limit]

    async def read_file(self, server_id: str, path: str) -> str:
        out = await self._call("GET", f"/v1/servers/{server_id}/files/content",
                               params={"path": path})
        return out["content"]

    async def read_tail(self, server_id: str, path: str, nbytes: int) -> str:
        out = await self._call("GET", f"/v1/servers/{server_id}/files/content",
                               params={"path": path, "tail": int(nbytes)})
        text = out["content"]
        # An agent from before `tail` returns the whole file: trim it here.
        if len(text) > nbytes:
            text = text[-nbytes:].split("\n", 1)[-1]
        return text

    async def write_file(self, server_id: str, path: str, contents: str) -> None:
        await self._call("PUT", f"/v1/servers/{server_id}/files/content",
                         params={"path": path}, json={"content": contents})

    async def delete_paths(self, server_id: str, rel_paths: list[str]) -> None:
        await self._call("POST", f"/v1/servers/{server_id}/files/delete",
                         json={"paths": rel_paths}, timeout=300)

    async def rename_path(self, server_id: str, path: str, new_name: str) -> None:
        await self._call("POST", f"/v1/servers/{server_id}/files/rename",
                         json={"path": path, "name": new_name})

    async def move_path(self, server_id: str, path: str, dest_dir: str) -> None:
        await self._call("POST", f"/v1/servers/{server_id}/files/move",
                         json={"path": path, "dest": dest_dir})

    async def create_entry(self, server_id: str, parent: str, name: str,
                           directory: bool = False) -> None:
        await self._call("POST", f"/v1/servers/{server_id}/files/"
                                 f"{'mkdir' if directory else 'create'}",
                         json={"parent": parent, "name": name})

    def _target(self, location: str, filename: str) -> str:
        loc = (location or ".").strip().strip("/")
        return filename if loc in ("", ".") else f"{loc}/{filename}"

    async def upload_file(self, server_id: str, location: str, filename: str,
                          payload: bytes) -> None:
        await self._call("PUT", f"/v1/servers/{server_id}/files/raw",
                         params={"path": self._target(location, filename)},
                         content=payload, timeout=1800)

    async def upload_path(self, server_id: str, location: str, filename: str,
                          src: Any) -> None:
        path = Path(src)

        async def body():
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        return
                    yield chunk

        await self._call("PUT", f"/v1/servers/{server_id}/files/raw",
                         params={"path": self._target(location, filename)},
                         content=body(), timeout=3600)

    async def upload_stream(self, server_id: str, location: str, filename: str,
                            chunks: Any) -> None:
        """Straight through to the node as the bytes arrive: nothing is
        spooled here (the public process's disk is memory)."""
        await self._call("PUT", f"/v1/servers/{server_id}/files/raw",
                         params={"path": self._target(location, filename)},
                         content=chunks, timeout=3600)

    async def extract(self, server_id: str, rel_zip_path: str) -> None:
        await self._call("POST", f"/v1/servers/{server_id}/files/extract",
                         json={"path": rel_zip_path}, timeout=3600)

    async def compress(self, server_id: str, rel_paths: list[str], dest_rel: str) -> str:
        """Zip files or folders on the node itself (links skipped, never
        followed) -- one archive to fetch instead of a file at a time."""
        out = await self._call("POST", f"/v1/servers/{server_id}/files/compress",
                               json={"paths": list(rel_paths), "dest": dest_rel},
                               timeout=3600)
        return (out or {}).get("path") or dest_rel

    # --- world backups (agent/worldbackup.py) ---------------------------------------

    async def world_backups(self, server_id: str) -> dict:
        return await self._call("GET", f"/v1/servers/{server_id}/backups", timeout=120)

    async def world_backup_start(self, server_id: str, opts: dict) -> str:
        out = await self._call("POST", f"/v1/servers/{server_id}/backups", json=opts)
        return out["job_id"]

    async def world_backup_job(self, job_id: str) -> dict:
        return await self._call("GET", f"/v1/backup-jobs/{job_id}")

    async def world_backup_restore(self, server_id: str, snapshot_id: str, opts: dict) -> str:
        out = await self._call("POST", f"/v1/servers/{server_id}/backups/{snapshot_id}/restore",
                               json=opts)
        return out["job_id"]

    async def world_backup_delete(self, server_id: str, snapshot_id: str) -> None:
        await self._call("DELETE", f"/v1/servers/{server_id}/backups/{snapshot_id}",
                         timeout=600)

    async def world_backup_stream(self, server_id: str, snapshot_id: str
                                  ) -> AsyncIterator[bytes]:
        async with self._client().stream(
                "GET", f"/v1/servers/{server_id}/backups/{snapshot_id}/download",
                timeout=7200) as r:
            if r.status_code >= 400:
                await r.aread()
                raise EngineError(f"backup {snapshot_id} could not be downloaded",
                                  r.status_code)
            async for chunk in r.aiter_bytes(256 * 1024):
                yield chunk

    async def download_file(self, server_id: str, rel_path: str) -> bytes:
        return await self._call("GET", f"/v1/servers/{server_id}/files/raw",
                                params={"path": rel_path}, timeout=600)

    async def stream_file(self, server_id: str, rel_path: str) -> AsyncIterator[bytes]:
        async with self._client().stream("GET", f"/v1/servers/{server_id}/files/raw",
                                         params={"path": rel_path}, timeout=1800) as r:
            if r.status_code >= 400:
                await r.aread()
                raise EngineError(f"download {rel_path} failed", r.status_code)
            async for chunk in r.aiter_bytes(256 * 1024):
                yield chunk

    # --- console ---------------------------------------------------------------------

    async def console_lines(self, server_id: str, *, from_file: bool = False
                            ) -> list[str]:
        if from_file:
            try:
                return (await self.read_file(server_id, "logs/latest.log")).splitlines()
            except EngineError as e:
                if e.status != 413:
                    return []
            # Past the whole-read limit: its end, where "Done" and the crash
            # are. 2BROKE4LORE's log passed 4 MB mid-boot; read whole, it came
            # back empty, and a server that reached "Done" was called hung.
            try:
                return (await self.read_tail(server_id, "logs/latest.log",
                                             3 * 1024 * 1024)).splitlines()
            except EngineError:
                return []
        out = await self._call("GET", f"/v1/servers/{server_id}/console",
                               params={"lines": 2000})
        return out["lines"]

    async def keep_in_cache(self, server_id: str, path: str, sha1: str) -> None:
        """A file in the server's folder into its node's download cache."""
        await self._call("POST", f"/v1/servers/{server_id}/cache",
                         json={"path": path, "sha1": sha1}, timeout=120)

    async def host_ports(self, server_id: str) -> list[dict]:
        """What holds host ports on this server's machine (GET /v1/ports)."""
        out = await self._call("GET", "/v1/ports", timeout=10)
        return list(out.get("ports") or [])

    async def console_since(self, server_id: str, after: int | None) -> dict:
        """The node's numbered console: with `after`, only the lines after
        that number ({"lines", "seq", "reset"}); without, its last 2000."""
        params = {"lines": 2000} if after is None else {"after": int(after)}
        out = await self._call("GET", f"/v1/servers/{server_id}/console",
                               params=params, timeout=10)
        return {"lines": list(out.get("lines") or []), "seq": int(out.get("seq") or 0),
                "reset": bool(out.get("reset"))}

    async def send_command(self, server_id: str, command: str) -> dict:
        await self._call("POST", f"/v1/servers/{server_id}/command",
                         json={"command": command})
        return {"sent": command}

    # --- for the browser ---------------------------------------------------------------

    def socket_url(self, server_id: str, token: str, public_base: str) -> str:
        base = public_base.replace("https://", "wss://").replace("http://", "ws://")
        return f"{base}/v1/servers/{server_id}/ws?token={token}"


def drivers_from_config() -> dict:
    """Agent drivers come from the database; `engine.load_nodes()` fills them."""
    return {}
