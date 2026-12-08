"""What a customer does to their own server at the console, past power and the
live console: files, settings, players, mods and plugins, backups, schedules,
the world, the version it runs, its name, and the log of what happened to it.

Most of it is the house panel's own routes, opened at the console one by one
after each was read for what it says about the machine and about other
servers (app/policy.py lists which). The wall (app/wall.py) still decides
which server a request may name at all: at the console, only the caller's
own sold server. This module adds what the house never needed:

  * **The state of the server decides what is open.** A server we stopped
    after a report (`held_at`, app/abuse.py) is left exactly as it is: its
    files are neither changed nor handed out while it is looked at. A server
    that is not being paid for, or is kept after its subscription ended
    (`suspended_at`, app/billing.py), can be looked at and downloaded from,
    so its owner can take their world with them, and changes nothing.
  * **Limits that keep one customer from costing another.** Backups live
    beside the server folder, not in it, so its disk limit does not count
    them: how many are kept comes from the plan (app/worldbackups.py), and
    how often one can be taken by hand is counted here. Catalogue searches
    and player look-ups go out under the house's keys and addresses, so they
    are counted per account.
  * **The console's own routes** for what the house panel does with a
    permission no customer holds or with a job a customer cannot see:
    resetting part of the world, changing the version the server runs,
    renaming it, and its activity.

Memory, disk, CPU, the port and the machine stay the plan's: nothing here
writes any of them, and the routes the console opens do not either (heap
tuning, ports, racks and new servers stay the house's, by the owner's call).
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import or_, select

from app import db, throttle, wall
from app.db.models import AuditEntry, Server

# --- what is open, by the server's state -------------------------------------------------

# The live routes every customer has had since the console opened (power, the
# numbers, the console itself). They keep their own answers: a held or
# unpaid server is refused at its start, by the machine (app/engine/agent.py).
_LIVE = re.compile(r"^/api/instances/[^/]+/(?:action/[^/]+|stats|console"
                   r"(?:/socket|/stream|/ws)?|logs|command)$")

# Asked with a POST, but they only look: the mod list's icons.
_LOOKS = re.compile(r"^/api/instances/[^/]+/mods/icons$")

HELD = ("We have stopped this server after a report, so its files and settings stay as "
        "they are until that is looked into. Your support tickets have the details.")
READ_ONLY = ("This server is not being paid for, so nothing in it can be changed. You can "
             "still look at its files and download them and its backups.")


async def state(server_id: str) -> dict[str, bool]:
    """held / suspended (kept counts as suspended) for one server."""
    async with db.session() as s:
        row = (await s.execute(select(Server.held_at, Server.suspended_at,
                                      Server.shelved_at)
                               .where(Server.uuid == str(server_id)))).first()
    if row is None:
        return {"held": False, "suspended": False, "kept": False}
    return {"held": row[0] is not None, "suspended": row[1] is not None,
            "kept": row[2] is not None}


async def refusal(method: str, path: str, server_id: str) -> tuple[int, dict] | None:
    """Why a console request on a server's tools is refused, or None.

    Asked by the guard (app/main.py) for every console request that names a
    server, after the wall and the permission: the request is already the
    owner's, on their own server."""
    if _LIVE.match(path):
        return None
    st = await state(server_id)
    if st["held"]:
        return 409, {"detail": HELD, "error": "stopped_by_us"}
    if st["suspended"] and method not in ("GET", "HEAD") and not _LOOKS.match(path):
        return 409, {"detail": READ_ONLY, "error": "read_only"}
    return None


# --- counting ------------------------------------------------------------------------

# Searching the mod and plugin catalogues (and reading a project's page or
# versions): each goes out under the house's CurseForge key.
CATALOGUE = throttle.Limit("console.catalogue", free=300, window=600)
# Looking a player name up with Mojang, from the house's address.
LOOKUP = throttle.Limit("console.lookup", free=60, window=600)
# Backups and restores by hand, per server: each reads or writes the whole
# server folder on a machine other customers share.
BACKUP = throttle.Limit("console.backup", free=6, window=3600)
RESTORE = throttle.Limit("console.restore", free=6, window=3600)
# Changing the version a server runs: a loader download and an installer run.
VERSION = throttle.Limit("console.version", free=6, window=3600)
# Resetting part of the world.
WORLD = throttle.Limit("console.world", free=6, window=3600)
# Big uploads at once, per account (counted in this process: an upload is a
# stream through it, and two at a time is plenty for a person).
UPLOADS_AT_ONCE = 2
_uploading: dict[str, int] = {}


async def count(limit: throttle.Limit, subject: str) -> str | None:
    """None when allowed, else the words for how long to wait."""
    wait = await throttle.attempt(limit, subject)
    return f"Try again {throttle.words(wait)}." if wait else None


_CATALOGUE = re.compile(r"^/api/(?:browse/(?:mods|plugins)|mods/[^/]+/[^/]+/(?:versions|detail)"
                        r"|plugins/[^/]+/versions|plugins/starter)$")
# A server's own routes that ask Modrinth, CurseForge or Hangar on the
# house's keys: counted with the catalogue's searches.
_ASKS_OUT = re.compile(r"^/api/instances/[^/]+/(?:mods/(?:updates|dependencies|icons|identify"
                       r"|resolve)|plugins/(?:resolve|audit)|jar)$")
_TAKE = re.compile(r"^/api/instances/[^/]+/worldbackups$")
_RESTORE = re.compile(r"^/api/instances/[^/]+/worldbackups/[^/]+/restore$")


async def limited(method: str, path: str, user: dict,
                  server_id: str | None) -> tuple[int, dict] | None:
    """A console request refused because its account (or its server) has
    asked for this too often lately, or None. The guard asks for every
    console request; anything not counted answers None at once."""
    if _CATALOGUE.match(path) or _ASKS_OUT.match(path):
        limit, subject, what = CATALOGUE, user["username"], "searches"
    elif method == "GET" and path == "/api/players/lookup":
        limit, subject, what = LOOKUP, user["username"], "player look-ups"
    elif method == "POST" and server_id and _TAKE.match(path):
        limit, subject, what = BACKUP, server_id, "backups"
    elif method == "POST" and server_id and _RESTORE.match(path):
        limit, subject, what = RESTORE, server_id, "restores"
    else:
        return None
    wait = await count(limit, subject)
    if wait is None:
        return None
    return 429, {"detail": f"That is a lot of {what} in a short time. {wait}",
                 "error": "slow_down"}


class Uploading:
    """`async with Uploading(account)`: at most UPLOADS_AT_ONCE per account."""

    def __init__(self, account: str):
        self.account = account
        self.entered = False

    async def __aenter__(self) -> bool:
        if _uploading.get(self.account, 0) >= UPLOADS_AT_ONCE:
            return False
        _uploading[self.account] = _uploading.get(self.account, 0) + 1
        self.entered = True
        return True

    async def __aexit__(self, *exc) -> None:
        if self.entered:
            left = _uploading.get(self.account, 1) - 1
            if left > 0:
                _uploading[self.account] = left
            else:
                _uploading.pop(self.account, None)


# --- the name ------------------------------------------------------------------------

NAME = re.compile(r"[^\x00-\x1f\x7f]{1,60}")


def clean_name(value: Any) -> str:
    """A server's name: one line (spaces and line breaks run together), up to
    60 characters, no control characters."""
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not NAME.fullmatch(name):
        raise ValueError("Give the server a name, up to 60 characters.")
    return name


# --- the version ---------------------------------------------------------------------


def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text or "")[:3])


def older(new: str, old: str) -> bool:
    """Whether `new` is an older Minecraft than `old` (a world opened by an
    older game than the one that last saved it can be damaged)."""
    if not new or not old:
        return False
    return _version_key(new) < _version_key(old)


# --- what happened to it ---------------------------------------------------------------

# What each kind of entry is called on the customer's page. Anything not
# named here is not shown: the log holds lines that are the house's (which
# machine, what failed inside it), and a new kind of line is the house's
# until somebody decides a customer should read it.
_WORDS = {
    "server.start_server": "Started it",
    "server.stop_server": "Stopped it",
    "server.restart_server": "Restarted it",
    "server.kill_server": "Stopped it at once (kill)",
    "console.command": "Ran a console command",
    "files.write": "Saved a file",
    "files.create": "Made a file or folder",
    "files.delete": "Deleted files",
    "files.rename": "Renamed a file",
    "files.extract": "Unpacked an archive",
    "files.upload": "Uploaded a file",
    "files.compress": "Packed files into an archive",
    "config.write": "Saved a config file",
    "config.properties": "Changed its settings",
    "players.action": "Changed a player (op, whitelist, ban or kick)",
    "players.bulk": "Changed several players",
    "players.note": "Wrote a note on a player",
    "players.whitelist": "Turned the whitelist on or off",
    "schedule.create": "Made a scheduled task",
    "schedule.update": "Changed a scheduled task",
    "schedule.delete": "Deleted a scheduled task",
    "mods.add": "Added a mod or plugin",
    "mods.toggle": "Turned a mod or plugin on or off",
    "mods.bulk-toggle": "Turned several mods or plugins on or off",
    "mods.delete": "Removed mods or plugins",
    "plugins.add": "Added a plugin",
    "backup.world": "Took a backup",
    "backup.restore": "Restored a backup",
    "backup.delete": "Deleted a backup",
    "backup.settings": "Changed the backup settings",
    "server.jar_update": "Updated the server jar",
    "console.rename": "Renamed it",
    "console.version": "Changed the version it runs",
    "console.world_reset": "Reset part of the world",
    "schedule.run": "A scheduled task ran",
    "agent.crash": "It crashed",
    "agent.crash_loop": "It kept crashing, and was left stopped",
    "agent.disk_full": "Its disk filled up",
    "agent.memory_tight": "It was close to its memory limit",
    "agent.memory_restart": "It was restarted before it ran out of memory",
}
# Entries whose own text is the customer's to read (what they typed, or the
# name of their own task), with anything like an address taken out.
_SAID = {"console.rename", "console.version", "console.world_reset", "schedule.run"}
_ADDRESSY = re.compile(r"(?:[a-z][a-z0-9+.-]*://\S+)|(?:(?<![\w.])/(?:[\w.@+-]+/)+[\w.@+-]*)"
                       r"|(?:\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b)", re.I)
ACTIVITY_MOST = 200


async def activity(server_id: str, username: str, *, limit: int = ACTIVITY_MOST,
                   before: float | None = None) -> list[dict]:
    """What happened to one sold server, newest first, in words: what its
    owner did at the console, what its schedules did, and what the machine
    reported about it. Not what support did: that is the support log, which
    the customer reads beside this (app/support.py)."""
    limit = max(1, min(int(limit), ACTIVITY_MOST))
    q = (select(AuditEntry)
         .where(AuditEntry.target == str(server_id),
                AuditEntry.action.in_(sorted(_WORDS)),
                or_(AuditEntry.actor == username, AuditEntry.actor == "schedule",
                    AuditEntry.actor.like("node:%")))
         .order_by(AuditEntry.at.desc(), AuditEntry.id.desc()).limit(limit))
    if isinstance(before, (int, float)) and not isinstance(before, bool) \
            and 0 < before < 1e11:      # NaN and infinity fail both
        q = q.where(AuditEntry.at < db.from_epoch(float(before)))
    async with db.session() as s:
        rows = (await s.execute(q)).scalars().all()
    out = []
    for r in rows:
        who = ("you" if r.actor == username else "schedule" if r.actor == "schedule"
               else "server")
        if r.actor == username and r.door != "console":
            continue        # only what was done at the console is the customer's
        item = {"at": db.epoch(r.at), "who": who, "what": _WORDS[r.action],
                "ok": bool(r.ok)}
        if r.action in _SAID and r.detail:
            item["said"] = _ADDRESSY.sub("[...]", r.detail)[:300]
        out.append(item)
    return out


# --- a sold server's own facts ---------------------------------------------------------


async def own_row(server_id: str, user_id: int) -> Server | None:
    """The caller's own sold server's row, or None."""
    async with db.session() as s:
        row = (await s.execute(select(Server).where(
            Server.uuid == str(server_id), Server.kind == wall.SOLD,
            Server.owner_id == int(user_id)))).scalar_one_or_none()
        if row is not None:
            s.expunge(row)
        return row


async def set_name(server_id: str, name: str) -> None:
    async with db.session() as s:
        row = await s.get(Server, str(server_id))
        if row is not None:
            row.name = name


async def set_kind(server_id: str, *, loader: str, mc_version: str) -> None:
    """The loader and Minecraft version a server's record says it runs."""
    async with db.session() as s:
        row = await s.get(Server, str(server_id))
        if row is not None:
            row.template, row.mc_version = loader, mc_version
