"""Allowances: room for one server, given to a customer.

A customer cannot make a server because they have an account. They can
make one inside an allowance: one server, of a fixed size, on one machine.
Until billing exists the owner grants an allowance by hand from the config
panel; a paid plan will grant one the same way, through `grant`.

What an allowance guarantees
----------------------------
**The room is there.** From the moment it is granted an allowance holds
its memory in the machine's commercial pool (app/pools.py `promised`),
used or not. Granting is refused if the pool cannot hold it, so nothing is
promised that could not all run at once.

**One server, that size, there.** Making the server spends the allowance
in the same transaction that writes the server (`take`, called by the
engine): the server is the customer's and carries their rights from the
instant it exists, the allowance points at it, and the memory passes from
"promised" to "allotted" without ever being counted twice or not at all.
Two tries at once make one server.

**Nothing the customer sends decides any of it.** The machine, the size,
the port and whose server it is come from the allowance's row; the request
names the allowance, a name, a loader and a version.

**The owner's alone to give.** Granting and taking back happen at the
config address, by the owner, with a fresh two-factor code, and are
written to the log (the routes in app/main.py).

**Or paid for.** An order (app/orders.py) keeps room while its customer is
on the payment page: a HOLD, which is an allowance with `hold_until` set.
It counts against the pool exactly as any allowance does, so what is being
paid for is not sold twice; but it is nobody's yet. Nothing can be made in
it, its customer is not shown it, and the owner cannot take it back by
hand: payment makes it theirs (`keep`), and no payment gives it back
(`release`). Both are the order's to call.

**Suspended when it is not being paid for.** Room whose subscription has
missed its payment for too long is SUSPENDED (app/billing.py): it still
counts against the pool, so a customer who pays has their server back at
once, but the server in it cannot be started and nothing new can be made in
it. The server's own record is marked in the same transaction (`suspend`),
because that record is what its machine is told. Room that a living
subscription pays for cannot be taken back by hand.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app import auth, config, db, pools
from app.db.models import (Allowance, Customer, Node, Server, ServerUser, Subscription,
                           User, now as _utcnow)

MIN_MB = 1024
MAX_MB = 256 * 1024
MAX_PER_CUSTOMER = 20


class AllowanceError(Exception):
    """Something the person is allowed to be told."""

    def __init__(self, message: str, status: int = 400, **body: Any):
        super().__init__(message)
        self.status = status
        self.body = body


def _view(row: Allowance, *, node_name: str = "", server_name: str | None = None,
          email: str | None = None) -> dict[str, Any]:
    out = {"id": row.id, "node": row.node_id, "node_name": node_name or row.node_id or "",
           "memory_mb": int(row.memory_mb), "note": row.note or "",
           "created": db.epoch(row.created_at), "server_id": row.server_id,
           "server_name": server_name, "used": row.server_id is not None,
           "revoked": row.revoked_at is not None,
           # Kept for an order on the payment page: not anybody's room yet.
           "held": row.hold_until is not None,
           "hold_until": db.epoch(row.hold_until),
           # Not being paid for: nothing in it starts, nothing is made in it.
           "suspended": row.suspended_at is not None}
    # Room given by a plan says which, as the plan was called then.
    snap = row.plan_limits if isinstance(row.plan_limits, dict) else None
    out["plan"] = ({"code": str(snap.get("code") or ""), "name": str(snap.get("name") or "")}
                   if snap else None)
    if email is not None:
        out["email"] = email
    return out


# What a plan fixes for a server beyond its memory, and the name each has
# among a server's limits.
_PLAN_LIMITS = {"cpu_pct": "cpu_pct", "disk_gb": "disk_gb", "backup_slots": "backup_slots",
                "max_databases": "databases"}


def server_limits(row: Allowance) -> dict[str, int]:
    """The limits a server made in this room is held to besides its memory:
    the plan's, as they were when the room was given. Nothing for room
    sized by hand."""
    snap = row.plan_limits if isinstance(row.plan_limits, dict) else {}
    out = {}
    for key, name in _PLAN_LIMITS.items():
        value = snap.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            out[name] = value
    if not out.get("cpu_pct"):
        out.pop("cpu_pct", None)        # 0 would be "no CPU at all"
    return out


async def grant(*, customer_id: int, node_id: str, memory_mb: Any = None, note: str = "",
                granted_by: dict | None = None, plan_id: Any = None) -> dict[str, Any]:
    """Give a customer room for one server: of a size typed by hand
    (`memory_mb`), or by a plan (`plan_id`), whose size it then is and whose
    limits, as they are now, are kept with the room. Raises AllowanceError,
    or pools.PoolError when the machine cannot hold it."""
    from app import catalogue
    from app.db.models import Plan
    if plan_id is not None and memory_mb is not None:
        raise AllowanceError("Give a size or a plan, not both.")
    size = 0
    if plan_id is None:
        try:
            size = int(memory_mb)
        except (TypeError, ValueError):
            raise AllowanceError("The size is a whole number of MB.")
    elif isinstance(plan_id, bool) or not isinstance(plan_id, int):
        raise AllowanceError("No such plan.", 404)
    async with db.session() as s:
        # The node's row first, always: it is the lock every sum is made under.
        node = await pools._lock(s, str(node_id))
        if node is None:
            raise AllowanceError("No such machine.", 404)
        plan = None
        if plan_id is not None:
            plan = await s.get(Plan, plan_id)
            if plan is None:
                raise AllowanceError("No such plan.", 404)
            if not plan.active:
                raise AllowanceError("That plan is not on offer any more. Put it back "
                                     "on offer first, or give a size by hand.", 409)
            size = int(plan.ram_mb)
        if not MIN_MB <= size <= MAX_MB:
            raise AllowanceError(f"A server holds between {MIN_MB // 1024} GB and "
                                 f"{MAX_MB // 1024} GB.")
        user = await s.get(User, int(customer_id))
        if user is None or user.realm != "customer":
            raise AllowanceError("No such customer.", 404)
        if user.disabled:
            raise AllowanceError("That account is disabled.", 409)
        await _one_more(s, user.id)
        await fits(s, node, size)
        row = Allowance(user_id=user.id, node_id=node.id, memory_mb=size,
                        note=" ".join(str(note or "").split())[:200],
                        granted_by=(granted_by or {}).get("id"),
                        plan_id=plan.id if plan is not None else None,
                        plan_limits=catalogue.snapshot(plan) if plan is not None else None)
        s.add(row)
        await s.flush()
        return _view(row, node_name=node.name or node.id, email=user.email)


async def _one_more(s, user_id: int) -> None:
    live = (await s.execute(select(Allowance.id).where(
        Allowance.user_id == user_id, Allowance.revoked_at.is_(None)))).all()
    if len(live) >= MAX_PER_CUSTOMER:
        raise AllowanceError(f"One customer holds at most {MAX_PER_CUSTOMER} "
                             "allowances.", 409, error="too_many")


async def _sums(s, node: Node) -> dict[str, int] | None:
    """The commercial pool of this machine: its size, what servers in it
    are given, what is promised and not yet built, and what is left. None
    if nothing on it has been set aside to sell. Call with the node's row
    locked: it is the lock every such sum is made under."""
    split = pools.split_of(node)
    if not split["configured"] or not split["commercial_mb"]:
        return None
    allotted = pools._held(await pools._servers(s, node.id))[pools.COMMERCIAL]["allotted_mb"]
    owed = await pools.promised(s, node.id)
    return {"pool_mb": split["commercial_mb"], "allotted_mb": allotted,
            "promised_mb": owed, "free_mb": split["commercial_mb"] - allotted - owed}


async def free_mb(s, node: Node) -> int | None:
    """What is left to sell on this machine, in MB; None if nothing is for
    sale on it. Call with the node's row locked."""
    sums = await _sums(s, node)
    return None if sums is None else sums["free_mb"]


async def fits(s, node: Node, size: int) -> None:
    """PoolError unless this machine can be promised `size` MB more. Call
    with the node's row locked."""
    sums = await _sums(s, node)
    if sums is None:
        raise pools.PoolError(
            "Nothing on this machine has been set aside to sell yet. Set its "
            "RAM split first.", 409, error="no_pool", pool=pools.COMMERCIAL)
    if size > sums["free_mb"]:
        raise pools.PoolError(
            f"This machine has {pools._gb(max(0, sums['free_mb']))} left to sell and "
            f"this allowance needs {pools._gb(size)}.", 409, error="pool_full",
            pool=pools.COMMERCIAL, pool_mb=sums["pool_mb"],
            allotted_mb=sums["allotted_mb"], promised_mb=sums["promised_mb"],
            free_mb=max(0, sums["free_mb"]), server_mb=size)


# --- room kept for an order (called by app/orders.py, inside its transaction) --------


async def hold(s, *, user_id: int, node: Node, plan_id: int | None, limits: dict,
               until) -> Allowance:
    """Keep room on `node` for an order, until `until`: of the size, and
    with the limits, the order was made with (`limits` is the plan as it
    was then, catalogue.snapshot). `until` None makes it the customer's room
    at once: a payment that found its hold gone is placed again this way.
    The caller has locked the node's row. Raises pools.PoolError when the
    machine cannot hold it, AllowanceError when the customer holds too many."""
    try:
        size = int(limits["ram_mb"])
    except (KeyError, TypeError, ValueError):
        raise AllowanceError("That plan's size is not one a server can have.", 409)
    if not MIN_MB <= size <= MAX_MB:
        raise AllowanceError("That plan's size is not one a server can have.", 409)
    await _one_more(s, user_id)
    await fits(s, node, size)
    row = Allowance(user_id=user_id, node_id=node.id, memory_mb=size, note="",
                    plan_id=plan_id, plan_limits=dict(limits), hold_until=until)
    s.add(row)
    await s.flush()
    return row


async def hold_more(s, *, user_id: int, node: Node, size: int, until, note: str
                    ) -> Allowance:
    """Keep `size` MB more on `node` for room a customer already has that is
    being made bigger (app/planchange.py), until `until`. It is a hold of
    its own, of no plan: when the bigger plan is paid for, the room grows
    by it and the hold goes, in one transaction, so the pool's sum never
    counts it twice or not at all. The caller has locked the node's row."""
    if isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_MB:
        raise AllowanceError("That is not an amount of memory a server can grow by.", 409)
    await fits(s, node, size)
    row = Allowance(user_id=user_id, node_id=node.id, memory_mb=size,
                    note=" ".join(str(note or "").split())[:200], plan_id=None,
                    plan_limits=None, hold_until=until)
    s.add(row)
    await s.flush()
    return row


async def held(s, allowance_id: int | None) -> Allowance | None:
    """An order's hold, locked, if it is still being kept."""
    if allowance_id is None:
        return None
    row = await s.get(Allowance, int(allowance_id), with_for_update=True,
                      populate_existing=True)
    if row is None or row.revoked_at is not None or row.hold_until is None:
        return None
    return row


def keep(row: Allowance, note: str = "") -> None:
    """Paid for: the hold is the customer's room from here on."""
    row.hold_until = None
    row.note = " ".join(str(note or "").split())[:200]


def release(row: Allowance) -> None:
    """Not paid for: the room goes back to the pool."""
    row.revoked_at = _utcnow()


async def revoke(allowance_id: int) -> dict[str, Any]:
    """Take an unused allowance back. One that holds a server is refused:
    the server is somebody's world, and ending it is its own decision
    (`end_server`), not a side effect."""
    async with db.session() as s:
        row = await s.get(Allowance, int(allowance_id), with_for_update=True)
        if row is None or row.revoked_at is not None:
            raise AllowanceError("No such allowance.", 404)
        if row.hold_until is not None:
            raise AllowanceError(
                "This is room kept for an order that is being paid for. It becomes "
                "the customer's when the payment arrives, and comes back by itself "
                "if it does not.", 409, error="held")
        if row.server_id is not None:
            raise AllowanceError(
                "A server has been made in this allowance. Taking it back would "
                "leave that server with no room that is its own.", 409,
                error="in_use", server_id=row.server_id)
        if (await s.execute(select(Subscription.id).where(
                Subscription.allowance_id == row.id,
                Subscription.status.in_(PAID_FOR)).limit(1))).first() is not None:
            raise AllowanceError(
                "This room is paid for by a subscription. Taken back by hand, its "
                "customer would go on paying for nothing.", 409, error="paid_for")
        row.revoked_at = _utcnow()
        await s.flush()
        return _view(row)


# --- room that is not being paid for (called by app/billing.py, in its transaction) ---

# A subscription in one of these states has a claim on its room.
PAID_FOR = ("active", "past_due", "suspended", "ending")


async def suspend(s, row: Allowance) -> str | None:
    """Nothing in this room starts, and nothing is made in it, from here
    on. The server in it is marked too. Returns that server's id."""
    stamp = _utcnow()
    if row.suspended_at is None:
        row.suspended_at = stamp
    server = await s.get(Server, row.server_id) if row.server_id else None
    if server is not None and server.suspended_at is None:
        server.suspended_at = stamp
    return row.server_id


async def resume(s, row: Allowance) -> str | None:
    """Paid for again: the room and the server in it are as they were.
    Returns that server's id."""
    row.suspended_at = None
    server = await s.get(Server, row.server_id) if row.server_id else None
    if server is not None:
        server.suspended_at = None
    return row.server_id


async def suspended(server_id: str) -> bool:
    """Whether this server may not be started because it is not being paid
    for. Asked at every start (app/engine `power`)."""
    async with db.session() as s:
        row = (await s.execute(select(Server.suspended_at, Server.held_at).where(
            Server.uuid == str(server_id)))).first()
    # Held by staff for abuse (app/abuse.py) stops a start the same way.
    return row is not None and (row[0] is not None or row[1] is not None)


SUSPENDED = ("This server is suspended because its payment was missed. It can be "
             "started again as soon as that is paid.")
KEPT = ("This server's subscription has ended, so it cannot be started. Its files are "
        "kept for a while: order its plan again from Billing to bring it back.")
HELD = ("This server has been stopped by us and cannot be started: {why}. If you think "
        "this is a mistake, open a ticket in Support.")


async def held_why(server_id: str) -> str:
    """What a start of a server that may not be started is refused with:
    one that is KEPT after its subscription ended (app/billing.py) says so,
    not that a payment was missed."""
    async with db.session() as s:
        row = (await s.execute(select(Server.shelved_at, Server.held_at, Server.held_why)
                               .where(Server.uuid == str(server_id)))).first()
    if row is not None and row[1] is not None:
        return HELD.format(why=(row[2] or "").rstrip(". ") or "see the mail we sent")
    return KEPT if row is not None and row[0] is not None else SUSPENDED


SUSPENDED_ROOM = ("This is suspended because its payment was missed. A server can be "
                  "made here as soon as that is paid.")


async def of_customer(user_id: int) -> list[dict[str, Any]]:
    """A customer's own live allowances, as their console shows them."""
    async with db.session() as s:
        rows = (await s.execute(
            select(Allowance, Node.name, Server.name)
            .outerjoin(Node, Node.id == Allowance.node_id)
            .outerjoin(Server, Server.uuid == Allowance.server_id)
            .where(Allowance.user_id == int(user_id), Allowance.revoked_at.is_(None),
                   Allowance.hold_until.is_(None))
            .order_by(Allowance.id))).all()
    # A customer is not told which machine: a region or a friendly name is
    # for later, and the node's id is the house's business.
    return [{k: v for k, v in _view(a, server_name=server).items()
             if k in ("id", "memory_mb", "created", "server_id", "server_name", "used",
                      "plan", "suspended")}
            for a, _node, server in rows]


async def everything() -> list[dict[str, Any]]:
    """Every live allowance with whose it is, for the owner."""
    async with db.session() as s:
        rows = (await s.execute(
            select(Allowance, Node.name, Server.name, User.email)
            .join(User, User.id == Allowance.user_id)
            .outerjoin(Node, Node.id == Allowance.node_id)
            .outerjoin(Server, Server.uuid == Allowance.server_id)
            .where(Allowance.revoked_at.is_(None)).order_by(Allowance.id))).all()
    return [_view(a, node_name=node or "", server_name=server, email=email)
            for a, node, server, email in rows]


async def customers() -> list[dict[str, Any]]:
    """Every customer account, for the owner: who they are and what they hold."""
    from app import taxes
    async with db.session() as s:
        users = (await s.execute(select(User).where(User.realm == "customer")
                                 .order_by(User.created_at))).scalars().all()
        held: dict[int, list[int]] = {}
        for uid, mb in (await s.execute(select(Allowance.user_id, Allowance.memory_mb)
                                        .where(Allowance.revoked_at.is_(None),
                                               Allowance.hold_until.is_(None)))).all():
            held.setdefault(uid, []).append(int(mb or 0))
        billing = {c.user_id: c for c in (await s.execute(select(Customer))).scalars().all()}
        servers: dict[int, int] = {}
        for (uid,) in (await s.execute(select(Server.owner_id).where(
                Server.kind == "customer", Server.owner_id.is_not(None)))).all():
            servers[uid] = servers.get(uid, 0) + 1
    return [{"id": u.id, "handle": u.username, "email": u.email, "display": u.display,
             "created": db.epoch(u.created_at), "last_login": db.epoch(u.last_login),
             "disabled": bool(u.disabled),
             "two_factor": bool(u.totp_secret and u.totp_enabled_at),
             "allowances": len(held.get(u.id, [])),
             "allowance_mb": sum(held.get(u.id, [])), "servers": servers.get(u.id, 0),
             # Pays with Stripe's test cards; may not order, and why.
             "tester": bool(u.id in billing and billing[u.id].tester),
             "flagged": bool(u.id in billing and billing[u.id].flagged_at is not None),
             "flag_note": billing[u.id].flag_note if u.id in billing else "",
             # Who they are for tax, as Stripe last said (app/taxes.py).
             "tax": taxes.view(billing.get(u.id))}
            for u in users]


# --- spending one (called by the engine, inside its transaction) ---------------------


async def free_port(s, node_id: str, avoid: set[int] | None = None) -> int:
    """The lowest game port on this node that nothing holds. Call with the
    node's row locked (pools.admit has done so): a sold server's port is its
    own, because its owner cannot be asked to stop so that somebody else can
    start.

    Nothing holds it: no server is set to it, no server's add-on (a web map,
    voice chat) was given it, and it is not among `avoid` -- what the machine
    itself said is in use just now (other apps' containers)."""
    from app import ports as addon_ports
    low, high = config.GAME_PORT_RANGE
    taken = set(avoid or ())
    for row in (await s.execute(
            select(Server).where(Server.node_id == node_id))).scalars().all():
        taken.add(int(row.port))
        taken.update(int(p) for p in addon_ports._stored(row).values() if p)
    for port in range(int(low), int(high) + 1):
        if port not in taken:
            return port
    raise AllowanceError("This machine has no free game port left.", 409, error="no_port")


async def take(s, *, allowance_id: int, user_id: int, node_id: str, memory_mb: int) -> Allowance:
    """The allowance a server is about to be made in, locked, and checked to
    be exactly what the caller says: live, unused, this customer's, on this
    machine, this size. The caller writes the server and then calls `bind`
    in the same transaction."""
    row = await s.get(Allowance, int(allowance_id), with_for_update=True,
                      populate_existing=True)
    if row is None or row.revoked_at is not None or row.user_id != int(user_id) \
            or row.hold_until is not None:      # a hold is nobody's room yet
        raise AllowanceError("No such allowance.", 404)
    if row.server_id is not None:
        raise AllowanceError("A server has already been made in this allowance.", 409,
                             error="in_use", server_id=row.server_id)
    if row.suspended_at is not None:
        raise AllowanceError(SUSPENDED_ROOM, 409, error="suspended")
    if row.node_id != node_id or int(row.memory_mb) != int(memory_mb):
        raise AllowanceError("That is not what this allowance holds.", 409)
    return row


def bind(s, row: Allowance, server: Server) -> None:
    """The server is the customer's, with a customer's rights on it, and the
    allowance is spent on it."""
    server.owner_id = row.user_id
    row.server_id = server.uuid
    s.add(ServerUser(server_id=server.uuid, user_id=row.user_id,
                     permissions=sorted(auth.CUSTOMER_PERMISSIONS)))


async def unbind(s, server_id: str) -> None:
    """A server that is going leaves its allowance free again (and holding
    its memory as a promise). The foreign keys say the same on Postgres;
    SQLite only enforces them with a pragma, so it is said here too."""
    for row in (await s.execute(select(Allowance).where(
            Allowance.server_id == server_id))).scalars().all():
        row.server_id = None
    for grant_ in (await s.execute(select(ServerUser).where(
            ServerUser.server_id == server_id))).scalars().all():
        await s.delete(grant_)


async def of_server(server_id: str) -> dict[str, Any] | None:
    """The allowance a server lives in, or None."""
    async with db.session() as s:
        row = (await s.execute(select(Allowance).where(
            Allowance.server_id == server_id, Allowance.revoked_at.is_(None)))
               ).scalar_one_or_none()
        return None if row is None else {"id": row.id, "user_id": row.user_id,
                                         "node": row.node_id,
                                         "memory_mb": int(row.memory_mb),
                                         "suspended": row.suspended_at is not None}


async def get(allowance_id: Any, user_id: int) -> dict[str, Any]:
    """One of a customer's own allowances, with the machine it is on (which
    the caller needs and the customer is not shown). 404 for anybody else's."""
    try:
        wanted = int(allowance_id)
    except (TypeError, ValueError):
        raise AllowanceError("No such allowance.", 404)
    async with db.session() as s:
        row = await s.get(Allowance, wanted)
        if row is None or row.revoked_at is not None or row.user_id != int(user_id) \
                or row.hold_until is not None:
            raise AllowanceError("No such allowance.", 404)
        return {"id": row.id, "user_id": row.user_id, "node": row.node_id,
                "memory_mb": int(row.memory_mb), "server_id": row.server_id,
                "suspended": row.suspended_at is not None}
