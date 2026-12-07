"""The wall between the house's own servers and the ones that are sold.

A sold server (`Server.kind == "customer"`) is its customer's. It is reached
at the console, by the customer who owns it, and nowhere else: not at the
panel, not by an admin, not through a grant, a rack, a job, a list or a
"port 25570 is held by ..." message. Staff reach one through the support
address, while its customer's grant lets them (app/support.py). Everything
else is the house's, and is never reachable at the console or the support
address.

This stands beside the permission system, not inside it. Permissions say
what somebody may do, and one mistaken grant there would be one leaked
server. The wall says which servers exist at a door at all, from two columns
no request can set: `kind` and `owner_id`, both written in the transaction
that makes a server in a customer's allowance (app/allowances.py) and never
changed afterwards.

Where it is applied:
  * the guard (app/main.py), on every path that names a server, and the
    websocket's own copy of it;
  * `engine.list_servers`, which hands out the house's servers unless a
    caller asks for the other side by name;
  * the places that take a server id some other way (a request's body, a
    rack, the status page, SFTP), each through `allows` or `is_sold`;
  * anything that names another server on the same machine (`label`).
"""
from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import select

from app import db, surfaces
from app.db.models import Server

SOLD = "customer"
# What a server on the other side of the wall is called when its port or its
# memory has to be mentioned: that it is there, and nothing about it.
SOMEBODY = "another server on this machine"


async def facts(server_id: str | None) -> tuple[str, int | None] | None:
    """(kind, owner's account id) of a server, or None when no row has it
    (the in-memory engine's servers, and ids that do not exist)."""
    if not server_id:
        return None
    async with db.session() as s:
        row = (await s.execute(select(Server.kind, Server.owner_id).where(
            Server.uuid == str(server_id)))).first()
    return (row[0], row[1]) if row else None


async def is_sold(server_id: str | None) -> bool:
    found = await facts(server_id)
    return found is not None and found[0] == SOLD


async def allows(door: str | None, user: dict[str, Any] | None,
                 server_id: str | None) -> bool:
    """May this server be reached at this door by this account at all.

    The console: only a sold server, and only its owner's. The support
    address: only the sold server a customer's grant let this request into.
    Every other door: only a server that is not sold. An id nothing knows is not sold, so the
    panel answers for it as it always did (the route says "no such server"),
    and the console answers "not found" before any route is asked.
    """
    found = await facts(server_id)
    sold = found is not None and found[0] == SOLD
    if door == surfaces.CONSOLE:
        mine = (user or {}).get("id")
        return bool(sold and mine is not None and found[1] == mine)
    if door == surfaces.SUPPORT:
        # Only the one sold server a customer's grant has let this request
        # into (app/support.py `acting_for`, set by the guard from the
        # database, never from the request), and never one of the house's.
        acting = (user or {}).get("acting_under") or {}
        return bool(sold and acting.get("server") == str(server_id)
                    and acting.get("customer_id") == found[1])
    return not sold


async def sold_ids(node_id: str | None = None) -> set[str]:
    """Every sold server's id (on one machine, or everywhere)."""
    q = select(Server.uuid).where(Server.kind == SOLD)
    if node_id is not None:
        q = q.where(Server.node_id == node_id)
    async with db.session() as s:
        return set((await s.execute(q)).scalars().all())


async def owned_ids(user_id: int | None) -> list[str]:
    """The sold servers one customer owns, oldest first."""
    if user_id is None:
        return []
    async with db.session() as s:
        return list((await s.execute(
            select(Server.uuid).where(Server.kind == SOLD, Server.owner_id == user_id)
            .order_by(Server.created_at, Server.uuid))).scalars().all())


def side(records: Iterable[dict[str, Any]], which: str = "house") -> list[dict[str, Any]]:
    """Engine records of one side: "house" (the default), "sold", or "all".
    A record that states no kind is the house's (the in-memory engine)."""
    if which == "all":
        return list(records)
    if which not in ("house", "sold"):
        raise ValueError(f"side is house, sold or all, not {which!r}")
    return [r for r in records if (r.get("kind") == SOLD) == (which == "sold")]


def label(name: str | None, kind: str | None, viewer_kind: str | None) -> str:
    """What to call another server on the same machine, to somebody looking
    from a server of `viewer_kind`: its name between two of the house's own
    servers, and nothing but "another server" across the wall or between two
    customers."""
    if kind == SOLD or viewer_kind == SOLD:
        return SOMEBODY
    return name or SOMEBODY
