"""World backups, from the panel's side.

The work happens on the node (agent/worldbackup.py: content-addressed
snapshots, a running server saved first). This module is what the API, the
scheduler and the risky actions call: take one and wait for it, list them,
restore, delete, and the per-server settings that shape them.

Not to be confused with app/backups.py, which is undo for mod-set changes
(renames and config edits) and never copies a world.

Settings live in the server's limits under "backups":

  * keep          -- the newest N are kept, older ones pruned (default 8)
  * exclude       -- extra folders left out (logs, caches and other tools'
                     backups are always left out)
  * compress      -- zlib the stored files (worlds are mostly compressed
                     already; it mainly helps configs and datapacks)
  * before_risky  -- take one automatically before a pack version switch and
                     before a restore (default on). If that backup fails, the
                     risky action does not go ahead.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app import db, engine

log = logging.getLogger(__name__)

DEFAULTS = {"keep": 8, "exclude": [], "compress": False, "before_risky": True}
POLL = 2.0

# A sold server's backups are kept beside its folder, not in it, so its disk
# limit does not count them: how many it may keep is its plan's
# `backup_slots` (app/allowances.py copies it into the server's limits), or
# this many for room given without a plan. Zero means none at all.
SOLD_SLOTS = 3
# ...and a scheduled backup of one comes at most this often (a backup reads
# the whole folder, on a machine other customers share).
SOLD_GAP_S = 3600
NO_SLOTS = "This server's plan keeps no backups."


class BackupFailed(RuntimeError):
    pass


def human(n: int | float | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def slots_of(server: dict) -> int | None:
    """How many backups a sold server may keep; None for the house's (as many
    as its settings say)."""
    if server.get("kind") != "customer":
        return None
    slots = (server.get("limits") or {}).get("backup_slots")
    if isinstance(slots, int) and not isinstance(slots, bool) and slots >= 0:
        return slots
    return SOLD_SLOTS


def settings_of(server: dict) -> dict:
    stored = ((server.get("limits") or {}).get("backups") or {})
    out = {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}}
    slots = slots_of(server)
    if slots is not None:
        out["keep"] = max(min(int(out["keep"]), slots), 1 if slots else 0)
        out["slots"] = slots
    return out


async def settings(server_id: str) -> dict:
    return settings_of(await engine.get_server(server_id))


async def save_settings(server_id: str, changes: dict) -> dict:
    server = await engine.get_server(server_id)
    current = settings_of(server)
    slots = current.pop("slots", None)
    if "keep" in changes:
        raw = changes["keep"]
        if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) < 6:
            raw = int(raw)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError("keep is a number of backups")
        keep = raw
        top = 500 if slots is None else slots
        if slots == 0:
            raise ValueError(NO_SLOTS)
        if not 1 <= keep <= top:
            raise ValueError(f"keep is between 1 and {top}"
                             + ("" if slots is None else " (what this server's plan keeps)"))
        current["keep"] = keep
    if "exclude" in changes:
        items = changes["exclude"]
        if isinstance(items, str):
            items = [x.strip() for x in items.split(",")]
        if items is not None and not isinstance(items, list):
            raise ValueError("exclude is a list of folders, or one line of them")
        clean = []
        for item in items or []:
            rel = str(item).strip().strip("/")
            if not rel:
                continue
            if ".." in rel.split("/") or rel.startswith(("/", "\\")) or len(rel) > 200:
                raise ValueError(f"'{item}' is not a folder inside the server")
            clean.append(rel)
        current["exclude"] = clean[:64]
    for key in ("compress", "before_risky"):
        if key in changes:
            current[key] = bool(changes[key])
    await engine.update_server(server_id, {"limits": {"backups": current}})
    return current if slots is None else {**current, "slots": slots}


async def _wait(job_id: str, job=None, timeout: float = 6 * 3600) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        rec = await engine.world_backup_job(job_id)
        if job is not None and rec.get("progress") and rec["progress"] != last:
            last = rec["progress"]
            job.set_step(f"{last.get('files', 0)} files, {human(last.get('bytes'))}", 50)
        if rec.get("status") == "done":
            return rec
        if rec.get("status") == "error":
            raise BackupFailed(rec.get("error") or "the backup failed")
        await asyncio.sleep(POLL)
    raise BackupFailed("the backup did not finish in time")


async def take(server_id: str, *, reason: str = "", keep: int | None = None,
               job=None) -> dict:
    """Back the world up now and wait for it. Returns the snapshot summary."""
    server = await engine.get_server(server_id)
    opts = settings_of(server)
    slots = opts.get("slots")
    if slots == 0:
        raise BackupFailed(NO_SLOTS)
    if slots is not None:
        # However it was asked for (a schedule's own number, an old setting),
        # a sold server never keeps more than its plan does.
        keep = min(int(keep or opts["keep"]), slots)
    if job is not None:
        job.set_step("Backing up the world", 5)
    job_id = await engine.world_backup_start(server_id, {
        "reason": reason or "manual", "keep": keep or opts["keep"],
        "exclude": opts["exclude"], "compress": opts["compress"]})
    rec = await _wait(job_id, job)
    result = dict(rec.get("result") or {})
    result["size_human"] = human(result.get("size"))
    result["new_human"] = human(result.get("new_bytes"))
    for line in rec.get("log") or []:
        if job is not None:
            job.log_line(line)
    if job is not None:
        job.log_line(f"Backup {result.get('id')}: {result.get('files')} files, "
                     f"{result['size_human']} ({result['new_human']} new on disk"
                     + (f", {result.get('reused')} unchanged files not read again"
                        if result.get("reused") else "") + ")")
    try:
        from app.db.models import Backup
        async with db.session() as s:
            s.add(Backup(server_id=server_id, snapshot_id=str(result.get("id") or ""),
                         size=int(result.get("size") or 0), status="done"))
    except Exception as e:      # noqa: BLE001 -- the backup exists on the node regardless
        log.debug("could not record backup %s: %s", result.get("id"), e)
    return result


async def listing(server_id: str) -> dict:
    data = await engine.world_backups(server_id)
    snaps = []
    for s in data.get("snapshots") or []:
        snaps.append({**s, "size_human": human(s.get("size")),
                      "new_human": human(s.get("new_bytes"))})
    return {"snapshots": snaps, "store_bytes": data.get("store_bytes") or 0,
            "store_human": human(data.get("store_bytes")), "running": data.get("running") or [],
            "settings": await settings(server_id)}


async def restore(server_id: str, snapshot_id: str, *, start_after: bool = True,
                  job=None) -> dict:
    server = await engine.get_server(server_id)
    opts = settings_of(server)
    if opts.get("slots") == 0:
        opts["before_risky"] = False        # nowhere to keep the backup before it
    if job is not None:
        job.set_step(f"Restoring {snapshot_id}", 5)
        job.log_line("The server is stopped for the restore"
                     + (", and backed up as it is now first" if opts["before_risky"] else ""))
    job_id = await engine.world_backup_restore(server_id, snapshot_id, {
        "start_after": bool(start_after), "safety": bool(opts["before_risky"])})
    rec = await _wait(job_id, job)
    result = dict(rec.get("result") or {})
    if rec.get("safety_backup"):
        result["safety_backup"] = rec["safety_backup"]
        if job is not None:
            job.log_line(f"Saved the world as it was first: backup {rec['safety_backup']}")
    if job is not None:
        job.log_line(f"Restored {result.get('files')} files from {snapshot_id}")
    if opts.get("slots"):
        # The backup taken before the restore is one more than the plan keeps:
        # the oldest beyond it go (never the one just restored, or that one).
        await trim(server_id, opts["slots"],
                   keep_ids={snapshot_id, str(rec.get("safety_backup") or "")})
    return result


async def trim(server_id: str, slots: int, keep_ids: set[str] = frozenset()) -> list[str]:
    """Delete a server's oldest backups beyond `slots`, sparing `keep_ids`."""
    try:
        snaps = (await engine.world_backups(server_id)).get("snapshots") or []
    except Exception:       # noqa: BLE001 -- the next backup prunes anyway
        return []
    done = [x for x in snaps if x.get("id") and x.get("status", "done") == "done"]
    done.sort(key=lambda x: float(x.get("at") or x.get("created") or 0), reverse=True)
    spare = [x for x in done if x["id"] in keep_ids]
    room = max(int(slots) - len(spare), 0)
    others = [x for x in done if x["id"] not in keep_ids]
    gone = []
    for x in others[room:]:
        try:
            await engine.world_backup_delete(server_id, x["id"])
            gone.append(x["id"])
        except Exception:   # noqa: BLE001
            pass
    return gone


async def too_soon(server_id: str, *, gap_s: int = SOLD_GAP_S) -> float:
    """Seconds until a sold server may be backed up by a schedule again (0:
    now, and always 0 for the house's)."""
    server = await engine.get_server(server_id)
    if slots_of(server) is None:
        return 0.0
    try:
        snaps = (await engine.world_backups(server_id)).get("snapshots") or []
    except Exception:       # noqa: BLE001
        return 0.0
    newest = max((float(x.get("at") or x.get("created") or 0) for x in snaps), default=0.0)
    left = newest + gap_s - time.time()
    return max(left, 0.0)


async def delete(server_id: str, snapshot_id: str) -> None:
    await engine.world_backup_delete(server_id, snapshot_id)


async def before_risky(server_id: str, what: str, job=None) -> dict | None:
    """The automatic backup before something hard to undo. None when the
    server has it switched off. Raises if it fails: the risky action must
    not go ahead without the safety net it was promised."""
    opts = await settings(server_id)
    if not opts["before_risky"] or opts.get("slots") == 0:
        return None
    if job is not None:
        job.log_line(f"Backing up the world before {what}")
    try:
        return await take(server_id, reason=f"Before {what}", job=job)
    except Exception as e:
        raise BackupFailed(f"the backup before {what} failed ({e}), so nothing was "
                           "changed. Turn 'back up before risky changes' off in the "
                           "Backups tab to go ahead without one.") from e


async def stream(server_id: str, snapshot_id: str):
    async for chunk in engine.world_backup_stream(server_id, snapshot_id):
        yield chunk


def summary(data: dict[str, Any]) -> str:
    return f"{data.get('id')} ({human(data.get('size'))})"
