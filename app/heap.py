"""The heap a person types is the heap the server gets, and the container
follows it.

That is how BlessForge worked before the commercial rework, and how it works
again. It advises, warns and sizes everything around the number, but never
clamps it, shrinks it or refuses it. What had gone wrong:

  * the container's memory limit was set once, at install, and nothing
    resized it: Tune's heap change only rewrote -Xmx, so a bigger heap was
    OOM-killed or flagged "does not fit the container";
  * on an OOM kill, repair shrank the heap to fit the container -- for an
    extra-large pack, a heap too small to load;
  * the install form and Tune capped the heap at what the host had free at
    that moment.

Every path that sets a heap now ends in `resize()`, which sets the container
to the heap plus what the JVM needs around it for this many mods, and
records whether a person chose the heap (`heap_set_by_user`): repair may
lower a heap BlessForge picked itself, never one a person set. `set_heap()`
writes -Xmx/-Xms too, for the paths that have not already.

The other number a person can fix (2026-11)
-------------------------------------------
A heap is not what a server uses. A JVM with an 8 GB heap holds 9.5 to 10 GB:
metaspace, the JIT's code cache, thread stacks and direct buffers all sit
outside -Xmx, and the container was sized to hold them. That is correct, and
it read as "I gave it 8 and it took 10" -- the limit shown was never the
number typed. For a host selling memory it is worse than confusing: an "8 GB"
server that holds 10 is a plan nobody can price.

So a person may fix the TOTAL instead (`limits.memory_cap`). Then the
container is exactly the number typed, and the heap is the part BlessForge
derives to fit inside it -- the same sum as before, solved for the other
unknown (`specs.heap_for_container_mb`). The two modes are one rule seen from
each end: whichever number a person fixed stays exactly as typed, and the
other follows.

  * heap fixed   -> the container follows the heap (`resize`, `set_heap`)
  * total fixed  -> the heap follows the container (`cap`, `set_memory`)

Under a cap nothing grows the container on its own. An OOM kill there means
the JVM needs more room around its heap than it was left, so repair lowers
the heap a step (`shrink_for_oom`) -- the heap is BlessForge's number in
that mode, and the cap is the person's.

A sold server is always under a cap: its total is what was bought, to the
megabyte, and nothing adds to it. What is written here for one is only the
first answer. Its node sets the heap again at every start -- for the mods
in its folder then, and for what its kills have taught -- and restarts it
before the kernel has to (agent/memory.py).
"""
from __future__ import annotations

import logging

from app import engine, specs

log = logging.getLogger(__name__)

MIN_HEAP_MB = 512
# The smallest total: the smallest heap plus the JVM's floor around it.
MIN_TOTAL_MB = 1280
# Under a fixed total, each OOM kill lowers the heap by this share (at least
# SHRINK_MIN_MB), and never below half of the total: past that the problem is
# not the split, and a smaller heap only moves the crash into the game.
SHRINK_SHARE = 0.12
SHRINK_MIN_MB = 512
# Above this share of the machine's memory a server gets a plain warning.
WARN_SHARE = 0.85
# Repair's step when the kernel kills a server for memory: a quarter more
# room around the heap, and at least a gigabyte more.
GROW_SHARE = 0.25
GROW_MIN_MB = 1024
# What repair leaves free for everything else when it grows a container.
GROW_KEEP_FREE_MB = 768


async def mod_count(server_id: str) -> int:
    try:
        return len([n for n in await engine.list_dir(server_id, "mods")
                    if n.lower().endswith(".jar")])
    except engine.EngineError:
        return 0


def _gb(value: float) -> str:
    """11.6, or 16 rather than 16.0 -- the same in every message."""
    return f"{round(float(value), 1):g}"


def host_total_mb(host: dict) -> int:
    return int(float(host.get("total_ram_gb") or 0) * 1024)


def check(heap_mb: int, host: dict) -> None:
    """The only refusals: under 512 MB, or more than the machine has."""
    if heap_mb < MIN_HEAP_MB:
        raise ValueError(f"a heap under {MIN_HEAP_MB} MB cannot run a server")
    total = host_total_mb(host)
    if total and heap_mb > total:
        raise ValueError(f"this machine has {_gb(total / 1024)} GB; a "
                         f"{_gb(heap_mb / 1024)} GB heap cannot fit on it")


def warnings(memory_mb: int, host: dict) -> list[str]:
    """Plain words about a container this size on this machine. Never a cap."""
    total = float(host.get("total_ram_gb") or 0)
    if not total:
        return []
    available = float(host.get("available_ram_gb") or 0)
    others = max(0.0, total - available) if available else 0.0
    need = memory_mb / 1024
    if need > total * WARN_SHARE:
        tail = f"; other apps use about {others:.0f}" if others >= 0.5 else ""
        return [f"This machine has {_gb(total)} GB{tail}. A server holding "
                f"{need:.1f} GB leaves little for anything else, and the kernel kills "
                "whichever process it must when memory runs out."]
    if available and need > available:
        return [f"About {available:.1f} GB is free on this machine right now and this "
                f"server will hold up to {need:.1f} GB: stop something else first, or "
                "expect it to be squeezed."]
    return []


def plan(heap_mb: int, mods: int, host: dict) -> dict:
    """What a heap means for the container, for a control to show."""
    memory = specs.container_memory_mb(heap_mb / 1024, mods)
    return {"heap_mb": int(heap_mb), "memory_mb": memory,
            "overhead_mb": memory - int(heap_mb), "mod_count": mods,
            "host_total_mb": host_total_mb(host),
            "warnings": warnings(memory, host)}


def sold(server: dict) -> bool:
    """A customer's server. Its total is what was bought: it comes out of the
    commercial pool (app/pools.py), and nothing but a change to what was
    bought moves it -- not a heap somebody typed, and not repair."""
    return server.get("kind") == "customer"


def capped(server: dict) -> bool:
    """Whether this server's total memory is fixed (the heap follows): a
    person fixed it, or it is a sold server's."""
    return bool((server.get("limits") or {}).get("memory_cap")) or sold(server)


def check_total(total_mb: int, host: dict) -> None:
    """The refusals for a total: too small to hold any heap, or more than
    the machine has."""
    if total_mb < MIN_TOTAL_MB:
        raise ValueError(f"a server needs at least {MIN_TOTAL_MB} MB in all: "
                         f"{MIN_HEAP_MB} MB of heap and room for Java around it")
    total = host_total_mb(host)
    if total and total_mb > total:
        raise ValueError(f"this machine has {_gb(total / 1024)} GB; a server "
                         f"holding {_gb(total_mb / 1024)} GB cannot fit on it")


def plan_total(total_mb: int, mods: int, host: dict) -> dict:
    """What a fixed total means for the heap inside it, for a control to show."""
    total_mb = int(total_mb)
    heap_mb = specs.heap_for_container_mb(total_mb, mods)
    return {"heap_mb": heap_mb, "memory_mb": total_mb,
            "overhead_mb": total_mb - heap_mb, "mod_count": mods,
            "host_total_mb": host_total_mb(host), "capped": True,
            "warnings": warnings(total_mb, host)}


async def resize(server_id: str, heap_mb: int, *, by_user: bool,
                 mods: int | None = None, host: dict | None = None) -> dict:
    """The container follows the heap: memory_mb = heap + overhead for its
    mods, written with the heap and who chose it.

    Unless a person fixed the total and this heap is not theirs: then the
    total stays where they put it and only the heap is recorded. A person
    typing a heap ends the cap -- the last number a person fixed is the one
    that holds.
    """
    host = host if host is not None else await specs.host_for(server_id)
    mods = mods if mods is not None else await mod_count(server_id)
    server = await engine.get_server(server_id)
    if capped(server) and (sold(server) or not by_user):
        cap_mb = int(server.get("memory_mb") or 0)
        limits = {**(server.get("limits") or {}), "heap_mb": int(heap_mb),
                  "heap_set_by_user": False}
        await engine.update_server(server_id, {"limits": limits})
        return {"heap_mb": int(heap_mb), "memory_mb": cap_mb,
                "overhead_mb": cap_mb - int(heap_mb), "mod_count": mods,
                "host_total_mb": host_total_mb(host), "capped": True,
                "warnings": warnings(cap_mb, host), "by_user": False}
    out = plan(heap_mb, mods, host)
    limits = {**(server.get("limits") or {}), "memory_mb": out["memory_mb"],
              "heap_mb": int(heap_mb), "heap_set_by_user": bool(by_user),
              "memory_cap": False}
    await engine.update_server(server_id, {"memory_mb": out["memory_mb"],
                                           "limits": limits})
    return {**out, "by_user": bool(by_user), "capped": False}


async def cap(server_id: str, total_mb: int, heap_mb: int | None = None, *,
              mods: int | None = None, host: dict | None = None) -> dict:
    """Record a total a person fixed, and the heap that fits inside it.

    Only the record: -Xmx is the caller's to write (it is already writing
    flags), or `set_memory`'s.
    """
    host = host if host is not None else await specs.host_for(server_id)
    mods = mods if mods is not None else await mod_count(server_id)
    out = plan_total(total_mb, mods, host)
    if heap_mb:
        out["heap_mb"] = int(heap_mb)
        out["overhead_mb"] = int(total_mb) - int(heap_mb)
    server = await engine.get_server(server_id)
    limits = {**(server.get("limits") or {}), "memory_mb": int(total_mb),
              "heap_mb": out["heap_mb"], "heap_set_by_user": False,
              "memory_cap": True}
    await engine.update_server(server_id, {"memory_mb": int(total_mb),
                                           "limits": limits})
    return {**out, "by_user": True}


async def set_memory(server_id: str, total_mb: int) -> dict:
    """A person fixes the total: the container is exactly this, and -Xmx/-Xms
    are rewritten to the heap that fits inside it."""
    from app import perf
    host = await specs.host_for(server_id)
    check_total(int(total_mb), host)
    mods = await mod_count(server_id)
    # The record first: perf.apply ends in resize(), which must find the cap
    # already there or it would size the container around the new heap.
    out = await cap(server_id, int(total_mb), mods=mods, host=host)
    await perf.apply(server_id, jvm_fixes=[{"set_heap_mb": out["heap_mb"]}],
                     yaml_ids=[], by_user=False)
    return out


def reading(server: dict, stats: dict) -> dict:
    """A server's memory as a person should be shown it.

    Two readings exist and they answer different questions. The node's
    resident set is what the kernel has given the process; with
    AlwaysPreTouch (one of the flags BlessForge writes) that is the whole
    heap from the first second, so it says "full" for a server with one
    player in it. The JVM's own account of its last collection
    (agent/heapstat.py) is how full the heap actually is. Where the JVM has
    said, that is the level shown; the resident set stays beside it as what
    the process holds against its limit.

    Every figure is None when nobody measured it -- never zero.
    """
    stats = stats or {}
    limits = (server or {}).get("limits") or {}
    out = {**describe(server or {}), "heap_used": None, "heap_max": None,
           "heap_percent": None, "heap_at": None, "kind": "process"}
    used = stats.get("heap_used")
    if not stats.get("running") or used is None:
        return out
    # The ceiling is -Xmx. A sold server's is set by its node at every start
    # (agent/memory.py), which then says what it was; otherwise the record
    # carries it; a server whose heap was set by hand in a file BlessForge
    # never wrote falls back to what the JVM had committed at that
    # collection (with -Xms equal to -Xmx, the same).
    top = (stats.get("heap_max") or int(limits.get("heap_mb") or 0) * 1024 * 1024
           or stats.get("heap_committed"))
    out.update(heap_used=int(used), heap_at=stats.get("heap_at"), kind="heap")
    if top:
        top = max(int(top), int(used))
        out.update(heap_max=top, heap_percent=round(int(used) / top * 100, 1))
    return out


def describe(server: dict) -> dict:
    """The two numbers and which one a person fixed, for anything that shows
    a server's memory: `mode` is "total", "heap" or "auto"."""
    limits = server.get("limits") or {}
    memory_mb = int(server.get("memory_mb") or limits.get("memory_mb") or 0)
    heap_mb = int(limits.get("heap_mb") or 0)
    mode = ("total" if capped(server)
            else "heap" if limits.get("heap_set_by_user") else "auto")
    return {"mode": mode, "memory_mb": memory_mb, "heap_mb": heap_mb or None}


async def set_heap(server_id: str, heap_mb: int, *, by_user: bool) -> dict:
    """Write -Xmx/-Xms (user_jvm_args.txt or the startup command, wherever
    the heap is set now) and resize the container to match."""
    from app import perf
    host = await specs.host_for(server_id)
    check(int(heap_mb), host)
    await perf.apply(server_id, jvm_fixes=[{"set_heap_mb": int(heap_mb)}],
                     yaml_ids=[], by_user=by_user)
    server = await engine.get_server(server_id)
    mods = await mod_count(server_id)
    return {**plan(int(heap_mb), mods, host), "by_user": bool(by_user),
            "memory_mb": int(server.get("memory_mb") or 0)}


def set_by_user(server: dict) -> bool:
    return bool((server.get("limits") or {}).get("heap_set_by_user"))


def shrink_for_oom(server: dict, heap_mb: int) -> tuple[int | None, str]:
    """After an OOM kill under a fixed total: the next heap down, or None and
    why when lowering it further would not help.

    The total is the person's and does not move. What the kill proves is that
    the JVM needed more around its heap than the split left it, so the heap
    gives some back -- a step at a time, because each step costs a boot.
    """
    limit = int(server.get("memory_mb") or 0)
    step = max(SHRINK_MIN_MB, int(heap_mb * SHRINK_SHARE))
    lower = max(MIN_HEAP_MB, (heap_mb - step) // 256 * 256)
    floor = max(MIN_HEAP_MB, limit // 2)
    if lower >= heap_mb or lower < floor:
        return None, (f"the server was killed for memory inside the {limit} MB it is "
                      f"limited to, with a {heap_mb} MB heap -- already as low as is "
                      "useful. This pack needs more memory than the limit set for it: "
                      "raise the limit in Tune, or run fewer mods")
    return lower, ""


async def grow_for_oom(server_id: str, heap_mb: int, mods: int) -> tuple[int | None, str]:
    """After an OOM kill: a container one step larger around the same heap.

    The overhead it had was measured the hard way -- the kernel killed it
    there -- so the next one gets a quarter more, and at least a gigabyte
    more, up to the machine's total. Returns the new limit, or None and why
    when the machine has no more to give.
    """
    host = await specs.host_for(server_id)
    server = await engine.get_server(server_id)
    limit = int(server.get("memory_mb") or 0)
    total = host_total_mb(host)
    overhead = max(0, limit - heap_mb)
    grown = heap_mb + max(int(overhead * (1 + GROW_SHARE)), overhead + GROW_MIN_MB)
    grown = max(grown, specs.container_memory_mb(heap_mb / 1024, mods))
    if total:
        grown = min(grown, total)
    # ...and never past the pool its memory comes from (app/pools.py): repair
    # works alone, and must not be how one side's server ends up holding the
    # other side's memory.
    # (Only a server on a node has a pool; the in-memory engine has neither.)
    from app import pools
    pool_mb = await pools.ceiling(server_id) if await engine.node_of(server_id) else None
    if pool_mb is not None and grown > pool_mb:
        if pool_mb < limit + GROW_MIN_MB // 2:
            return None, (f"the server was killed for memory in a {limit} MB container, "
                          f"and the memory this machine sets aside for servers like it "
                          f"has {pool_mb} MB for this one -- no more to give. Lower the "
                          "heap (Tune), run fewer mods, or give its pool more in config")
        grown = pool_mb
    # Repair grows a container on its own, so it only grows into memory that
    # is free right now (the killed server's own is free again by then),
    # keeping some back for everything else. "Up to the machine's total"
    # took ATM10 to 8 GB on a box with 5 GB free: swap filled, the load went
    # to 66, and every other app on it stalled. A person can still choose
    # more in Tune; that is theirs to decide, not repair's.
    if grown <= limit:
        return None, (f"the server was killed for memory in a {limit} MB container and "
                      f"this machine has {total} MB in all, so there is no more to give "
                      "it. Lower the heap (Tune), run fewer mods, or move it to a bigger "
                      "machine")
    free = int(float(host.get("available_ram_gb") or 0) * 1024)
    room = free - GROW_KEEP_FREE_MB if free else 0
    if room and grown > room:
        grown = room
        # A step too small to matter costs a whole boot for nothing.
        if grown < limit + GROW_MIN_MB // 2:
            return None, (f"the server was killed for memory in a {limit} MB container, "
                          f"and only {max(0, free)} MB is free on this machine right now -- "
                          "not enough to give it more without starving everything else. "
                          "Stop something else and boot it again, lower the heap (Tune), "
                          "or run fewer mods")
    limits = {**(server.get("limits") or {}), "memory_mb": grown}
    try:
        await engine.update_server(server_id, {"memory_mb": grown, "limits": limits})
    except engine.EngineError as e:
        if e.status == 409 and isinstance(e.body, dict) and e.body.get("pool"):
            # Its pool filled between the look above and the write.
            return None, str(e)
        raise
    return grown, ""
