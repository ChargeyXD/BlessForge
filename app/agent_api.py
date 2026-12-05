"""/api/agent/*: what the node agents call.

Authenticated by the node token (`Authorization: Bearer <token_id>.<token>`),
never by a session: these routes are `NODE` in app/policy.py, which the
session middleware lets through and `_node()` below then checks. A request
with no valid node token gets a 401 and nothing else.

  GET  /api/agent/servers    every server on this node, as desired state
  POST /api/agent/events     status changes, crashes, installs, stats
  POST /api/agent/sftp-auth  check an SFTP login (the SFTP server is WP-11)
"""
from __future__ import annotations

import datetime as dt
import logging
import re
import time

from fastapi import APIRouter, Body, Header, HTTPException
from sqlalchemy import select

from app import auth, db, nodes, pools, wall
from app.db.models import Node, Server
from app.engine.agent import spec_of

log = logging.getLogger(__name__)
router = APIRouter()

# The latest numbers each server's agent reported, for the fleet and the
# Overview. Live state, so memory rather than the database; WP-15 keeps
# history.
LIVE: dict[str, dict] = {}

# Events worth a line in the audit log -- the operator needs to be able to
# find out afterwards that a server crash-looped at 3am.
_AUDITED = {"crash", "crash_loop", "disk_full", "drift", "agent_started",
            "port_changed", "events_dropped",
            # The memory guard (agent/memory.py): a server close to its limit,
            # and one restarted before the kernel stopped it. Rare by design,
            # and the first thing to look for when a plan is too small for
            # what its customer runs.
            "memory_tight", "memory_restart"}
# What the fleet page is told the moment it happens (app/fleetbus.py), and
# the numbers it shows live.
_PUSHED = {"status", "crash", "crash_loop", "port_changed", "disk_full"}
_LIVE_KEYS = ("running", "state", "cpu", "mem", "mem_percent", "mem_limit",
              "heap_used", "heap_committed", "heap_at", "online", "max")
_STATUS = {"starting": "running", "running": "running", "offline": "stopped",
           # Waiting for a boot slot on its node: it will start by itself.
           "queued": "running"}


async def _node(authorization: str | None) -> Node:
    try:
        return await nodes.verify_agent(authorization)
    except nodes.NodeError as e:
        raise HTTPException(e.status, str(e))


@router.get("/api/agent/servers")
async def agent_servers(authorization: str | None = Header(None)) -> dict:
    node = await _node(authorization)
    async with db.session() as s:
        rows = (await s.execute(select(Server).where(Server.node_id == node.id)))\
            .scalars().all()
        # With the machine's RAM split, so an agent that was down when it
        # was set still learns it (agent/pools.py).
        fresh = await s.get(Node, node.id)
        return {"node": node.id, "servers": [spec_of(r) for r in rows],
                "pools": pools.for_agent(fresh or node)}


@router.post("/api/agent/events")
async def agent_events(body: dict = Body(...),
                       authorization: str | None = Header(None)) -> dict:
    node = await _node(authorization)
    events = body.get("events") or []
    if not isinstance(events, list):
        raise HTTPException(400, "events must be a list")
    from app import fleetbus, surfaces
    # Which of this machine's servers are sold: their events are not the
    # panel's (its fleet page, its log), so they are told apart once, here,
    # where every event arrives.
    sold = await wall.sold_ids(node.id)
    statuses: dict[str, str] = {}
    moved: dict[str, int] = {}
    version = None
    for ev in events[:1000]:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("type") or "")
        server = ev.get("server")
        if kind == "stats" and isinstance(ev.get("servers"), dict):
            for sid, stats in ev["servers"].items():
                if isinstance(stats, dict):
                    LIVE[str(sid)] = {**stats, "at": ev.get("at") or time.time(),
                                      "node": node.id}
            fleetbus.publish({"type": "stats", "node": node.id, "servers": {
                str(sid): {k: st.get(k) for k in _LIVE_KEYS if k in st}
                for sid, st in ev["servers"].items()
                if isinstance(st, dict) and str(sid) not in sold}}, sold=False)
        elif kind == "status" and server:
            statuses[str(server)] = _STATUS.get(str(ev.get("state")), "stopped")
        elif kind == "port_changed" and server and isinstance(ev.get("port"), int):
            # Port: automatic chose another port at this start.
            moved[str(server)] = int(ev["port"])
        elif kind == "agent_started":
            version = str(ev.get("version") or "")[:32]
        if kind in _PUSHED and server:
            fleetbus.publish({"type": kind, "server": str(server), "node": node.id,
                              **{k: ev[k] for k in ("state", "port", "code", "oom")
                                 if k in ev}}, sold=str(server) in sold)
        if kind in _AUDITED:
            detail = ", ".join(f"{k}={v}" for k, v in ev.items()
                               if k not in ("type", "server", "at"))[:400]
            # A sold server's crash is written where its customer's own
            # doings are, which the panel's log does not show.
            await auth.audit(actor=f"node:{node.id}", action=f"agent.{kind}",
                             server_id=str(server or ""), detail=detail,
                             ok=kind not in ("crash", "crash_loop", "disk_full",
                                             "memory_restart"),
                             door=surfaces.CONSOLE if str(server or "") in sold else None)
    async with db.session() as s:
        row = await s.get(Node, node.id)
        row.last_seen_at = dt.datetime.now(dt.timezone.utc)
        if row.state == "pending":
            row.state = "online"
        if version:
            row.agent_version = version
        for sid, status in statuses.items():
            srv = await s.get(Server, sid)
            if srv is not None and srv.node_id == node.id and srv.status != "installing":
                srv.status = status
        for sid, port in moved.items():
            srv = await s.get(Server, sid)
            # Never a sold server's: its port is the one it was made with,
            # which nobody else is given (app/allowances.py), and "Port:
            # automatic" is not something a sold server has.
            if srv is not None and srv.node_id == node.id and 1024 <= port <= 65535 \
                    and srv.kind != wall.SOLD:
                srv.port = port
    return {"accepted": len(events)}


_SFTP_USER = re.compile(r"^([a-z0-9._-]{2,32})\.([0-9a-f]{8})$")


@router.post("/api/agent/sftp-auth")
async def agent_sftp_auth(body: dict = Body(...),
                          authorization: str | None = Header(None)) -> dict:
    """An SFTP login: `<account>.<first 8 of the server id>` plus a password.

    Answers with the server and what the account may do on it, or 403. Key
    logins arrive with the SFTP server itself (WP-11), when accounts can hold
    keys; until then only passwords are checked.
    """
    node = await _node(authorization)
    m = _SFTP_USER.match(str(body.get("username") or "").lower())
    if not m or not body.get("password"):
        raise HTTPException(403, "that login is not accepted")
    password = str(body["password"])
    if password.startswith("bf_"):
        # An API token as the password: how an account with two-factor
        # sign-in uses SFTP, and it brings the token's limits with it.
        from app import access
        user = await access.token_user(password)
        if not user or user["username"] != m.group(1):
            raise HTTPException(403, "that login is not accepted")
    else:
        try:
            user = await auth.authenticate(m.group(1), password)
        except auth.AuthError:
            raise HTTPException(403, "that login is not accepted")
        if user.get("two_factor"):
            # A password alone would walk round the second factor.
            raise HTTPException(403, "this account uses two-factor sign-in: log in to "
                                     "SFTP with an API token as the password")
        async with db.session() as s:
            user["grants"] = await auth._grants_of(s, user["id"])
    async with db.session() as s:
        rows = (await s.execute(select(Server).where(
            Server.node_id == node.id, Server.uuid.startswith(m.group(2))))).scalars().all()
    # SFTP is the house's for now: a sold server is behind the wall
    # (app/wall.py) and no house account, whatever it was granted, logs in to
    # one. (Customers have no SFTP login yet: auth.authenticate does not know
    # them.)
    if len(rows) != 1 or rows[0].kind == wall.SOLD \
            or not auth.in_scope(user, rows[0].uuid) \
            or not auth.may(user, "files.read", rows[0].uuid):
        raise HTTPException(403, "that login is not accepted")
    perms = [p for p in ("files.read", "files.write") if auth.may(user, p, rows[0].uuid)]
    await auth.audit(actor=user["username"], action="sftp.login",
                     server_id=rows[0].uuid, detail=f"node {node.id}")
    return {"server": rows[0].uuid, "permissions": perms}
