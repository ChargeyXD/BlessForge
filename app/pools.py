"""Whose memory is whose: the house pool and the commercial pool.

A machine's RAM is shared out once, by its owner, in config:

    installed, as Linux reports it        total_ram_mb
    - kept for the system                 reserved_ram_mb
    - safety headroom                     headroom_ram_mb
    = left to share out
        the house pool (your servers)     house_reserve_ram_mb
        the commercial pool (sold)        whatever is left

Which pool a server draws from is decided by what it IS (`Server.kind`: a
customer's server is commercial, everything else is the house's) and never
by anything a request says.

The rules, and where each is kept:

  * A server counts for its whole container (`limits.memory_mb`), not its
    Java heap: an "8 GB" heap holds nearer 9.6 GB on the machine, and
    counting heaps would sell memory that is not there.
  * Sold memory is never oversubscribed. The sum of every commercial
    server's container, running or not, stays within the commercial pool --
    checked when one is created or enlarged (`admit`), so every sold server
    can run at once, and a start never has to be refused.
  * The house may promise itself more than it has: its servers are rarely all
    up. What is checked is each server against the pool (`admit`) and, at
    start, the servers RUNNING against it (`start_check`). Past the pool, a
    person may start anyway only on a machine whose kernel holds the pool's
    ceiling (the agent says so): there the squeeze stays inside the house's
    own group. Without it the start is refused, because nothing else would
    keep it out of sold memory.
  * A pool cannot be set smaller than what its servers already hold
    (`set_split`), and the reply names the servers in the way.

A machine nobody has set a split for (`pools_set_at` NULL) behaves as it
always did -- the whole of it is the house's, with the old "start anyway"
question against its RAM -- and nothing on it can be sold.

Every check that reserves memory runs inside the caller's transaction with
the node's row locked (`_lock`), so two orders for the last gigabyte cannot
both fit.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app import db
from app.db.models import Allowance, Node, Server

HOUSE, COMMERCIAL = "house", "commercial"
POOLS = (HOUSE, COMMERCIAL)

# What a split may not go under. Linux, Docker, the agent and (on a one-box
# install) the panel, its database and its queue live in "kept for the system".
MIN_SYSTEM_MB = 1024
HOUSE_CPU_WEIGHT = 100
CPU_WEIGHT_RANGE = (25, 1000)
# A server whose record carries no size is built at this, and none is ever
# built smaller than MIN_SERVER_MB (agent/containers.limits_of) -- so none is
# counted smaller either, whatever its record says.
DEFAULT_SERVER_MB = 2048
MIN_SERVER_MB = 256


class PoolError(Exception):
    """A refusal a person can act on. `body` goes out with the answer."""

    def __init__(self, message: str, status: int = 409, **body: Any):
        super().__init__(message)
        self.status = status
        self.body = body


def pool_of(kind: str | None) -> str:
    """customer -> commercial; personal, staff_test and anything else -> house."""
    return COMMERCIAL if str(kind or "") == "customer" else HOUSE


def size_of(limits: dict | None) -> int:
    """A server's container, in MB: the figure every pool sum is made of.

    It is the size the node builds, not just the number on the record: a
    record that says 0, something negative or nothing at all must not make
    a server count for less than the memory it will hold.
    """
    try:
        mb = int((limits or {}).get("memory_mb") or 0)
    except (TypeError, ValueError):
        mb = 0
    return max(MIN_SERVER_MB, mb or DEFAULT_SERVER_MB)


def _gb(mb: float) -> str:
    return f"{round(float(mb) / 1024, 1):g} GB"


def split_of(node: Node, live_total_mb: int = 0) -> dict:
    """The machine's memory, shared out. Pure: the row in, the figures out."""
    total = int(node.total_ram_mb or live_total_mb or 0)
    if node.pools_set_at is None:
        return {"configured": False, "total_mb": total, "system_mb": 0, "headroom_mb": 0,
                "shareable_mb": total, "house_mb": total, "commercial_mb": 0,
                "commercial_cpu_weight": int(node.commercial_cpu_weight or 200),
                "house_cpu_weight": HOUSE_CPU_WEIGHT, "set_at": None}
    system, headroom = int(node.reserved_ram_mb or 0), int(node.headroom_ram_mb or 0)
    shareable = max(0, total - system - headroom)
    house = min(max(0, int(node.house_reserve_ram_mb or 0)), shareable)
    return {"configured": True, "total_mb": total, "system_mb": system,
            "headroom_mb": headroom, "shareable_mb": shareable, "house_mb": house,
            "commercial_mb": shareable - house,
            "commercial_cpu_weight": int(node.commercial_cpu_weight or 200),
            "house_cpu_weight": HOUSE_CPU_WEIGHT, "set_at": db.epoch(node.pools_set_at)}


def for_agent(node: Node) -> dict:
    """The split as the node's own agent is told it (agent/pools.py)."""
    split = split_of(node)
    if not split["configured"]:
        return {"configured": False}
    return {k: split[k] for k in ("configured", "house_mb", "commercial_mb",
                                  "house_cpu_weight", "commercial_cpu_weight")}


async def _lock(s: AsyncSession, node_id: str) -> Node | None:
    """The node's row, held for this transaction. On Postgres a row lock; on
    SQLite a write that changes nothing, which takes the database's write
    lock first (its driver opens the transaction at the first write)."""
    if db.dialect() == "sqlite":
        await s.execute(text("UPDATE nodes SET id = id WHERE id = :id"), {"id": node_id})
        return await s.get(Node, node_id, populate_existing=True)
    return (await s.execute(select(Node).where(Node.id == node_id)
                            .with_for_update())).scalar_one_or_none()


async def _servers(s: AsyncSession, node_id: str) -> list[Server]:
    """The servers on a node that hold memory in its pools. A KEPT server
    (app/billing.py: its subscription is over, it is stopped and cannot be
    started) does not: its memory went back to the pool when its room did."""
    return list((await s.execute(select(Server).where(
        Server.node_id == node_id, Server.shelved_at.is_(None))
        .order_by(Server.created_at))).scalars().all())


def _held(rows: list[Server], but: str | None = None) -> dict:
    """Per pool: how many servers, what their containers add up to, and the
    largest of them."""
    out = {p: {"servers": 0, "allotted_mb": 0, "largest_mb": 0} for p in POOLS}
    for row in rows:
        if row.uuid == but:
            continue
        slot, size = out[pool_of(row.kind)], size_of(row.limits)
        slot["servers"] += 1
        slot["allotted_mb"] += size
        slot["largest_mb"] = max(slot["largest_mb"], size)
    return out


async def promised(s: AsyncSession, node_id: str, but: int | None = None) -> int:
    """Sold memory on this node that is promised and not yet built: every
    allowance (app/allowances.py) that is live and has no server in it. It
    counts against the commercial pool exactly as a server would, so what a
    customer was given can always be made. `but`: the allowance a server is
    being made in right now, whose room is the server's to take."""
    rows = (await s.execute(select(Allowance.id, Allowance.memory_mb).where(
        Allowance.node_id == node_id, Allowance.revoked_at.is_(None),
        Allowance.server_id.is_(None)))).all()
    return sum(int(mb or 0) for aid, mb in rows if aid != but)


async def admit(s: AsyncSession, *, node_id: str, kind: str, new_mb: int,
                server_uuid: str | None = None, old_mb: int = 0,
                allowance_id: int | None = None) -> None:
    """May a server on this node hold `new_mb`? Raises PoolError if not.

    Call it inside the transaction that writes the server's row, before the
    write. A size that is not growing is never refused: a record that is
    already over (made before the split was) must still be renamable, and
    shrinkable. `allowance_id`: the allowance this server is being made in,
    whose own promise does not count against it.
    """
    new_mb = int(new_mb)
    if server_uuid is not None and new_mb <= int(old_mb or 0):
        return
    node = await _lock(s, node_id)
    if node is None:
        return                      # no such node: the caller's own error to raise
    split = split_of(node)
    pool = pool_of(kind)
    if not split["configured"]:
        if pool == COMMERCIAL:
            raise PoolError(
                "Nothing on this machine has been set aside to sell yet. Its owner "
                "sets the RAM split in config first.", 409, error="no_pool", pool=pool)
        return
    held = _held(await _servers(s, node_id), but=server_uuid)[pool]
    size = split[f"{pool}_mb"]
    if pool == COMMERCIAL:
        owed = await promised(s, node_id, but=allowance_id)
        free = size - held["allotted_mb"] - owed
        if new_mb > free:
            raise PoolError(
                f"This machine has {_gb(max(0, free))} left to sell and this server "
                f"needs {_gb(new_mb)}.", 409, error="pool_full", pool=pool,
                pool_mb=size, allotted_mb=held["allotted_mb"], promised_mb=owed,
                free_mb=max(0, free), server_mb=new_mb)
        return
    if new_mb > size:
        raise PoolError(
            f"This machine keeps {_gb(size)} for your own servers, and one server "
            f"cannot hold {_gb(new_mb)} of it. Make the server smaller, or give the "
            "house pool more in config.", 409, error="pool_too_small", pool=pool,
            pool_mb=size, server_mb=new_mb)


async def start_check(node_id: str, server_uuid: str, running: set[str],
                      kernel: bool = False) -> dict | None:
    """Would starting this server take the RUNNING servers of its pool past
    the pool? None if not (or if the machine has no split: the caller's old
    question against the machine's RAM applies there).

    `running`: the servers the node says are up or about to be. `kernel`:
    whether the node's kernel holds the pools' ceilings. The answer's
    `may_confirm` says whether a person may start anyway.
    """
    async with db.session() as s:
        node = await s.get(Node, node_id)
        if node is None or node.pools_set_at is None:
            return None
        rows = await _servers(s, node_id)
        split = split_of(node)
    mine = next((r for r in rows if r.uuid == server_uuid), None)
    if mine is None:
        return None
    pool = pool_of(mine.kind)
    up = sum(size_of(r.limits) for r in rows
             if r.uuid in running and r.uuid != server_uuid and pool_of(r.kind) == pool)
    need, size = size_of(mine.limits), split[f"{pool}_mb"]
    if up + need <= size:
        return None
    return {"pool": pool, "pool_mb": size, "running_mb": up, "server_mb": need,
            "may_confirm": pool == HOUSE and bool(kernel)}


async def ceiling(server_uuid: str) -> int | None:
    """The largest container this server could hold where it is: the house
    pool for one of the house's, what is left unsold (its own size included)
    for a sold one. None where no split limits it."""
    async with db.session() as s:
        row = await s.get(Server, server_uuid)
        if row is None or not row.node_id:
            return None
        node = await s.get(Node, row.node_id)
        if node is None or node.pools_set_at is None:
            return None
        split = split_of(node)
        if pool_of(row.kind) == HOUSE:
            return split["house_mb"]
        others = _held(await _servers(s, row.node_id), but=row.uuid)[COMMERCIAL]
        owed = await promised(s, row.node_id)
        return max(0, split["commercial_mb"] - others["allotted_mb"] - owed)


async def configured(node_id: str | None) -> bool:
    """Whether this machine has a split at all (one read, no agent)."""
    if not node_id:
        return False
    async with db.session() as s:
        node = await s.get(Node, node_id)
        return bool(node is not None and node.pools_set_at is not None)


def start_message(over: dict) -> str:
    """One sentence for a start the pool does not hold (the machine's own
    words for the same thing are agent/pools.refusal)."""
    held = f"{_gb(over['running_mb'])} of the {_gb(over['pool_mb'])}"
    if over["pool"] == COMMERCIAL:
        return (f"The sold servers running on this machine hold {held} set aside for "
                f"them, and this one needs {_gb(over['server_mb'])}. It was not started.")
    if over["may_confirm"]:
        return (f"Your own servers running on this machine hold {held} kept for them, "
                f"and this one needs {_gb(over['server_mb'])}. It can start anyway: if "
                "they all use what they are allowed, Linux squeezes or stops one of YOUR "
                "servers, and sold servers are not touched.")
    return (f"Your own servers running on this machine hold {held} kept for them, and "
            f"this one needs {_gb(over['server_mb'])}. Stop one first, or give the house "
            "pool more in config. (This machine cannot start past the pool: nothing in "
            "its kernel would keep the overflow out of sold memory.)")


async def overview(live: dict[str, dict] | None = None) -> list[dict]:
    """Every node: its split and what each pool holds. `live` maps a node id
    to what its agent reports now ({"total_mb", "running": set, "kernel": ...})."""
    live = live or {}
    out = []
    async with db.session() as s:
        nodes = (await s.execute(select(Node).order_by(Node.created_at))).scalars().all()
        for node in nodes:
            now = live.get(node.id) or {}
            split = split_of(node, int(now.get("total_mb") or 0))
            rows = await _servers(s, node.id)
            held = _held(rows)
            running = set(now.get("running") or ())
            owed = await promised(s, node.id)
            for pool in POOLS:
                held[pool]["size_mb"] = split[f"{pool}_mb"]
                held[pool]["running_mb"] = sum(
                    size_of(r.limits) for r in rows
                    if r.uuid in running and pool_of(r.kind) == pool)
                # Promised and not built yet: held, as a server would hold it.
                held[pool]["promised_mb"] = owed if pool == COMMERCIAL else 0
                held[pool]["free_mb"] = max(0, split[f"{pool}_mb"] - held[pool]["allotted_mb"]
                                            - held[pool]["promised_mb"])
            out.append({"node": node.id, "name": node.name or node.id, **split,
                        "live_total_mb": int(now.get("total_mb") or 0) or None,
                        "kernel": now.get("kernel"), "kernel_why": now.get("kernel_why"),
                        "memory_mode": now.get("memory_mode"),
                        # The closed network sold servers run on, as the
                        # machine's agent knows it (None: it does not say).
                        "network": now.get("network"),
                        "answering": bool(now),
                        "pools": held})
    return out


async def meters(nodes: list[dict]) -> list[dict]:
    """The panel's memory meter, per machine (`engine.nodes_memory()` in).

    On a machine with a split the house's meter is the house pool: its own
    running servers against what is kept for them. What is sold, and how
    much of it, is the business's and is not shown at the panel at all
    (config and the dashboard have it). A machine with no split keeps the
    meter it always had: everything running against its RAM.
    """
    out = []
    if not nodes:
        return out
    async with db.session() as s:
        for seen in nodes:
            seen = dict(seen)
            active = set(seen.pop("active", None) or ())
            node = await s.get(Node, seen.get("node"))
            if node is None or node.pools_set_at is None:
                out.append(seen)
                continue
            rows = [r for r in await _servers(s, node.id) if pool_of(r.kind) == HOUSE]
            up = [r for r in rows if r.uuid in active]
            out.append({"node": seen.get("node"), "pool": HOUSE,
                        "total_mb": split_of(node)["house_mb"],
                        "committed_mb": sum(size_of(r.limits) for r in up),
                        "running": len(up)})
    return out


def _whole(value: Any, name: str) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise PoolError(f"{name} must be a whole number of MB.", 400)
    if n < 0 or str(value).strip().startswith("-"):
        raise PoolError(f"{name} cannot be negative.", 400)
    return n


async def set_split(node_id: str, *, total_mb: int, system_mb: Any, headroom_mb: Any,
                    house_mb: Any, commercial_cpu_weight: Any = None,
                    hard_limits: bool = True, running: Any = ()) -> dict:
    """Share a machine's memory out. Returns {"before", "after"} for the log.

    `total_mb` is what the machine reports NOW (the caller asks its agent):
    a split is never made against a figure somebody typed. `hard_limits`
    False -- a node whose containers have only a reservation -- may keep a
    house pool but cannot have a commercial one: nothing would hold a sold
    server to its size. `running`: the servers the agent says are up now.
    The house pool is not made smaller than what is running in it: where the
    kernel holds the pools, that ceiling would come down on running servers
    at once, and Linux would stop one of them to fit.
    """
    total_mb = int(total_mb or 0)
    if total_mb <= 0:
        raise PoolError("This machine is not answering, so its memory cannot be "
                        "shared out right now. Try again when its agent is online.", 503)
    system = _whole(system_mb, "The memory kept for the system")
    headroom = _whole(headroom_mb, "The safety headroom")
    house = _whole(house_mb, "The house pool")
    if system < MIN_SYSTEM_MB:
        raise PoolError(f"Keep at least {_gb(MIN_SYSTEM_MB)} for the system: Linux, "
                        "Docker and the agent need it whatever else runs.", 400)
    shareable = total_mb - system - headroom
    if shareable <= 0:
        raise PoolError(f"This machine has {_gb(total_mb)}; {_gb(system)} for the system "
                        f"and {_gb(headroom)} of headroom leave nothing to share out.", 400)
    if house > shareable:
        raise PoolError(f"{_gb(shareable)} is left to share out, and the house pool "
                        f"cannot be {_gb(house)} of it.", 400)
    commercial = shareable - house
    async with db.session() as s:
        node = await _lock(s, node_id)
        if node is None:
            raise PoolError("No such machine.", 404)
        weight = (int(node.commercial_cpu_weight or 200) if commercial_cpu_weight is None
                  else _whole(commercial_cpu_weight, "The CPU weight"))
        if not CPU_WEIGHT_RANGE[0] <= weight <= CPU_WEIGHT_RANGE[1]:
            raise PoolError(f"The CPU weight is between {CPU_WEIGHT_RANGE[0]} and "
                            f"{CPU_WEIGHT_RANGE[1]}; the house's is {HOUSE_CPU_WEIGHT}.", 400)
        if commercial and not hard_limits:
            raise PoolError(
                "This machine's servers have no hard memory limit (memory_mode = "
                "\"soft\" in its agent.toml), so nothing would hold a sold server to "
                "its size. Give the house everything that is shared out, or set the "
                "machine to hard limits first.", 409, error="soft_memory")
        rows = await _servers(s, node_id)
        held = _held(rows)
        # Sold memory: everything allotted must still fit. The house: each of
        # its servers must (it may promise itself more than it has).
        owed = await promised(s, node_id)
        sold = held[COMMERCIAL]["allotted_mb"] + owed
        if sold > commercial:
            raise PoolError(
                f"Sold servers on this machine already hold {_gb(sold)}"
                + (f" ({_gb(owed)} of it promised to customers and not built yet)"
                   if owed else "")
                + f", and this leaves the commercial pool {_gb(commercial)}. Move or "
                "shrink these first.", 409, error="pool_in_use", pool=COMMERCIAL,
                held_mb=sold, promised_mb=owed, pool_mb=commercial,
                servers=_biggest(rows, COMMERCIAL))
        if held[HOUSE]["largest_mb"] > house:
            raise PoolError(
                f"One of your own servers holds {_gb(held[HOUSE]['largest_mb'])}, and "
                f"this leaves the house pool {_gb(house)}. Shrink it first, or give "
                "the house pool more.", 409, error="pool_in_use", pool=HOUSE,
                held_mb=held[HOUSE]["largest_mb"], pool_mb=house,
                servers=[x for x in _biggest(rows, HOUSE) if x["memory_mb"] > house])
        before = split_of(node)
        up = [r for r in rows if pool_of(r.kind) == HOUSE and r.uuid in set(running or ())]
        up_mb = sum(size_of(r.limits) for r in up)
        if up_mb > house and (not before["configured"] or house < before["house_mb"]):
            raise PoolError(
                f"Your own servers running on this machine hold {_gb(up_mb)} right now, "
                f"and this leaves the house pool {_gb(house)}. Stop some of them "
                "first, or keep the house pool at least that large: a pool smaller "
                "than what is running in it would have Linux stop one to fit.", 409,
                error="pool_in_use", pool=HOUSE, held_mb=up_mb, pool_mb=house,
                running=True, servers=_biggest(up, HOUSE))
        node.total_ram_mb = total_mb
        node.reserved_ram_mb, node.headroom_ram_mb = system, headroom
        node.house_reserve_ram_mb = house
        node.commercial_cpu_weight = weight
        node.pools_set_at = dt.datetime.now(dt.timezone.utc)
        await s.flush()
        after = split_of(node)
    return {"before": before, "after": after}


async def clear_split(node_id: str) -> dict:
    """Back to no split: everything is the house's again. Refused while
    anything sold lives on the machine -- its memory would be nobody's."""
    async with db.session() as s:
        node = await _lock(s, node_id)
        if node is None:
            raise PoolError("No such machine.", 404)
        rows = await _servers(s, node_id)
        sold = _held(rows)[COMMERCIAL]
        if sold["servers"]:
            raise PoolError(
                f"{sold['servers']} sold server{'s' if sold['servers'] != 1 else ''} "
                "live on this machine. Its split stays until they have moved or ended.",
                409, error="pool_in_use", pool=COMMERCIAL,
                servers=_biggest(rows, COMMERCIAL))
        owed = await promised(s, node_id)
        if owed:
            raise PoolError(
                f"{_gb(owed)} on this machine is promised to customers who have not "
                "made their server yet. Its split stays until those allowances are "
                "used or taken back.", 409, error="pool_in_use", pool=COMMERCIAL,
                promised_mb=owed, servers=[])
        before = split_of(node)
        node.pools_set_at = None
        await s.flush()
        after = split_of(node)
    return {"before": before, "after": after}


def _biggest(rows: list[Server], pool: str, n: int = 8) -> list[dict]:
    mine = sorted((r for r in rows if pool_of(r.kind) == pool),
                  key=lambda r: -size_of(r.limits))
    return [{"server": r.uuid, "name": r.name, "memory_mb": size_of(r.limits)}
            for r in mine[:n]]


def describe(change: dict) -> str:
    """One line for the audit log: the old figures and the new."""
    def line(x: dict) -> str:
        if not x["configured"]:
            return "no split"
        return (f"system {x['system_mb']} MB, headroom {x['headroom_mb']} MB, house "
                f"{x['house_mb']} MB, commercial {x['commercial_mb']} MB of "
                f"{x['total_mb']} MB, commercial CPU weight {x['commercial_cpu_weight']}")
    return f"{line(change['before'])} -> {line(change['after'])}"
