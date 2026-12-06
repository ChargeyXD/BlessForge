"""A server belongs to whoever made it.

The fault this exists for: an admin makes an account, gives it one rack and
the right to create servers, and the first server that account creates
vanishes from it the moment it exists. Scope answered "which servers may you
touch" from two lists the admin filled in -- named servers and named racks --
and a server that did not exist when the lists were written is on neither.
The route that created it then answered 404 to its own creator, because
"out of scope" is deliberately indistinguishable from "not there".

So creation claims. The moment a server exists:

  * it is recorded as owned (`servers.owner_id`), which is what a quota
    counts and what the register shows;
  * it is named in its creator's own scope, so it stays theirs however the
    racks are rearranged afterwards;
  * its creator is granted every per-server right on it (start, console,
    files, mods, backups, delete...), whatever their role -- an account that
    may make servers and is otherwise look-only could not start its own;
  * it is hung on a rack: the one the form named if the account may use it,
    else the account's only rack. An account kept to several racks and
    naming none gets the server without a rack -- guessing which team's
    wall to hang it on is worse than leaving it off.

An admin, or an account whose scope is "everything", already reaches every
server, so nothing is written for them beyond the owner.

Quotas
------
The right to create servers was all or nothing, which is not a thing a host
can hand out: one account could create until the machine was full. A quota
is two optional numbers on the account -- how many servers it may own, and
how much memory they may hold between them -- checked before anything is
made. Unset means unlimited, which is what every account has had until now.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, select

from app import auth, db, fleetgroups
from app.db.models import Server, ServerUser, User

log = logging.getLogger(__name__)

# Everything that is about one server: what its maker may do on it. The same
# list as access.GRANTABLE, written here so this module does not import the
# token and two-factor machinery to make a server.
OWNER_RIGHTS = [p for p in auth.PERMISSIONS if p not in auth.GLOBAL_PERMISSIONS]


class QuotaExceeded(ValueError):
    """Said to the person, as the reason their server was not made."""


def quota_of(user: dict | None) -> dict[str, int | None]:
    q = ((user or {}).get("scope") or {}).get("quota") or {}

    def number(key: str) -> int | None:
        try:
            value = int(q.get(key) or 0)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None
    return {"servers": number("servers"), "memory_mb": number("memory_mb")}


async def usage(username: str) -> dict[str, Any]:
    """What an account owns: how many servers, and their memory between them."""
    async with db.session() as s:
        row = await auth._row(s, username)
        if row is None:
            return {"servers": 0, "memory_mb": 0, "ids": []}
        owned = (await s.execute(
            select(Server.uuid, Server.limits).where(Server.owner_id == row.id))).all()
    return {"servers": len(owned),
            "memory_mb": sum(int((limits or {}).get("memory_mb") or 0)
                             for _sid, limits in owned),
            "ids": [sid for sid, _limits in owned]}


async def check_quota(username: str | None, *, memory_mb: int = 0) -> None:
    """Refuse a new server that would take its creator past their quota."""
    if not username:
        return
    user = await auth.find_user(username)
    if not user or user.get("role") == "admin":
        return
    quota = quota_of(user)
    if not quota["servers"] and not quota["memory_mb"]:
        return
    have = await usage(username)
    if quota["servers"] and have["servers"] + 1 > quota["servers"]:
        raise QuotaExceeded(
            f"This account may own {quota['servers']} server"
            f"{'' if quota['servers'] == 1 else 's'} and already has "
            f"{have['servers']}. Delete one, or ask an admin to raise the limit.")
    if quota["memory_mb"] and have["memory_mb"] + int(memory_mb) > quota["memory_mb"]:
        left = max(0, quota["memory_mb"] - have["memory_mb"])
        raise QuotaExceeded(
            f"This account's servers may hold {quota['memory_mb'] / 1024:g} GB between "
            f"them and {have['memory_mb'] / 1024:g} GB is taken, so a "
            f"{int(memory_mb) / 1024:g} GB server does not fit "
            f"({left / 1024:g} GB is left). Make it smaller, or ask an admin.")


def _rack_for(user: dict, wanted: str | None) -> str | None:
    """Which rack a new server hangs on for this account."""
    try:
        known = {g["id"] for g in fleetgroups.document().get("groups", [])}
    except Exception:       # noqa: BLE001 -- racks unreadable: no rack, not no server
        return None
    scope = user.get("scope") or {}
    everything = user.get("role") == "admin" or scope.get("all")
    mine = [r for r in (scope.get("racks") or []) if r in known]
    if wanted and wanted in known and (everything or wanted in mine):
        return wanted
    if not everything and len(mine) == 1:
        return mine[0]
    return None


async def _row_for(s, server_id: str) -> Server | None:
    """The panel's row for a server the engine knows and the database does
    not, written from the engine's own record."""
    from app import engine
    try:
        rec = await engine.get_server(server_id)
    except Exception:           # noqa: BLE001 -- no such server: nothing to claim
        return None
    limits = dict(rec.get("limits") or {})
    if rec.get("memory_mb") and "memory_mb" not in limits:
        limits["memory_mb"] = int(rec["memory_mb"])
    row = Server(uuid=server_id, kind="personal", node_id=None,
                 name=str(rec.get("server_name") or "")[:120],
                 port=int(rec.get("server_port") or 0), limits=limits)
    s.add(row)
    await s.flush()
    return row


async def claim(server_id: str, username: str | None, *, rack_id: str | None = None,
                job: Any = None) -> dict[str, Any]:
    """Make a new server its creator's. Never raises: a server that exists
    and could not be claimed is a line in the log, not a failed install."""
    out: dict[str, Any] = {"owner": None, "rack": None, "scoped": False}
    if not username:
        return out
    try:
        user = await auth.find_user(username)
        if not user:
            return out
        if (user.get("realm") or "house") == "customer":
            # A customer's server was made theirs in the transaction that
            # made it (app/allowances.py `bind`), with a customer's rights:
            # there is no scope to name it in and no rack to hang it on.
            out["owner"] = username
            return out
        async with db.session() as s:
            row = await s.get(Server, server_id)
            if row is None:
                # The agent engine writes this row when it makes a server; an
                # engine that keeps its servers elsewhere (the in-memory one
                # the dev panel and the tests run on) does not, and without it
                # there is nothing to own and nothing to grant on -- the
                # server is made and its maker cannot start it.
                row = await _row_for(s, server_id)
            if row is not None and row.owner_id is None:
                row.owner_id = user["id"]
            scope = dict(user.get("scope") or {})
            everything = user.get("role") == "admin" or scope.get("all")
            if not everything:
                account = await s.get(User, user["id"], with_for_update=True)
                if account is not None:
                    held = dict(account.scope or {})
                    servers = [str(x) for x in (held.get("servers") or [])]
                    if server_id not in servers:
                        servers.append(server_id)
                        account.scope = {**held, "servers": servers[-200:]}
                        out["scoped"] = True
            # Seeing a server you made is not having it: a "member" with the
            # right to create could make a server and then not start it,
            # because their role says look-only. The maker gets every
            # per-server right on what they made, as a grant an admin can trim
            # in Keepers -> Servers like any other. An admin has them already.
            if (user.get("role") != "admin" and row is not None
                    and await s.get(ServerUser, (server_id, user["id"])) is None):
                s.add(ServerUser(server_id=server_id, user_id=user["id"],
                                 permissions=list(OWNER_RIGHTS)))
                out["granted"] = True
        out["owner"] = username
        rack = _rack_for(user, rack_id)
        if rack:
            await fleetgroups.assign([server_id], rack)
            out["rack"] = rack
        if job is not None and (out["scoped"] or out["rack"]):
            job.log_line(f"This server belongs to {username}"
                         + (", and hangs on their rack" if out["rack"] else ""))
    except Exception as e:      # noqa: BLE001 -- see the docstring
        log.warning("could not claim %s for %s: %s", server_id, username, e)
        if job is not None:
            job.log_line(f"Could not record {username} as this server's owner: {e}", "warn")
    return out


async def release(server_id: str) -> None:
    """A deleted server leaves nobody's scope pointing at nothing."""
    try:
        async with db.session() as s:
            rows = (await s.execute(select(User))).scalars().all()
            for account in rows:
                held = dict(account.scope or {})
                servers = [str(x) for x in (held.get("servers") or [])]
                if server_id in servers:
                    account.scope = {**held,
                                     "servers": [x for x in servers if x != server_id]}
            # The grants go with the server. The foreign key cascades on
            # Postgres; SQLite only does so with a pragma, so say it here too.
            for grant in (await s.execute(select(ServerUser).where(
                    ServerUser.server_id == server_id))).scalars().all():
                await s.delete(grant)
    except Exception as e:      # noqa: BLE001 -- tidying, never a failed delete
        log.warning("could not release %s: %s", server_id, e)


async def owners(server_ids: list[str]) -> dict[str, str]:
    """server id -> owner's username, for the servers that have one."""
    if not server_ids:
        return {}
    async with db.session() as s:
        rows = (await s.execute(
            select(Server.uuid, User.username).join(User, User.id == Server.owner_id)
            .where(Server.uuid.in_(server_ids)))).all()
    return {sid: name for sid, name in rows}


async def summary() -> dict[str, dict[str, Any]]:
    """username -> {servers, memory_mb}, for the register."""
    async with db.session() as s:
        rows = (await s.execute(
            select(User.username, func.count(Server.uuid))
            .join(Server, Server.owner_id == User.id).group_by(User.username))).all()
        mem = (await s.execute(
            select(User.username, Server.limits)
            .join(Server, Server.owner_id == User.id))).all()
    out = {name: {"servers": int(count), "memory_mb": 0} for name, count in rows}
    for name, limits in mem:
        out.setdefault(name, {"servers": 0, "memory_mb": 0})
        out[name]["memory_mb"] += int((limits or {}).get("memory_mb") or 0)
    return out
