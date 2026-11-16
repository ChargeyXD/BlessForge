"""A server's worlds: what is there, and starting one over.

Resetting a world used to mean opening Files, knowing which folders are the
world (it depends on the server software), typing DELETE twice, and then
remembering that the seed lives in a different file. People asked for the
End to be reset and deleted the whole server's world instead.

So this knows the two layouts and offers the pieces by name:

  * Paper, Purpur, Folia, Spigot keep a folder per dimension next to each
    other: `world`, `world_nether`, `world_the_end`.
  * Vanilla, Fabric, Forge and NeoForge keep everything inside the one
    folder: the Nether is `world/DIM-1`, the End is `world/DIM1`, and a
    mod's dimension is `world/dimensions/<namespace>/<name>`.

`world` is whatever `level-name` says in server.properties.

A reset deletes what was asked for and lets the server generate it again on
its next start -- from `level-seed`, which this writes when a seed is given
or a new random one is asked for. Three things are always true:

  * a running server is stopped first (and started again after, if it was
    up): a server holding region files open writes them straight back;
  * the world is backed up first unless that is switched off for this
    server (app/worldbackups.py), and a failed backup stops the reset
    rather than going ahead without the net;
  * nothing outside the world's own folders is touched, and every path is
    built here from the level name, never taken from the request.
"""
from __future__ import annotations

import asyncio
import re
import secrets
import time
from typing import Any

from app import engine, loaders

SPLIT_FAMILIES = {"paper", "purpur", "folia", "spigot", "bukkit"}
# How long a stop may take before the reset gives up rather than deleting
# under a server that is still writing.
STOP_WAIT = 150

_LEVEL = re.compile(r"^[A-Za-z0-9 _.()\[\]+-]{1,64}$")


class WorldError(ValueError):
    """Said to the person (a 400, with the reason)."""


def _clean_level(name: str) -> str:
    """The level name as a single safe path segment."""
    name = (name or "").strip() or "world"
    if not _LEVEL.match(name) or name in (".", "..") or name.startswith("."):
        raise WorldError(f"this server's level-name ({name!r}) is not a plain folder "
                         "name, so its world is not reset from here")
    return name


async def _properties(server_id: str) -> dict[str, str]:
    try:
        raw = await engine.read_file(server_id, "server.properties")
    except Exception:           # noqa: BLE001 -- a server that has never run
        return {}
    return dict(re.findall(r"^([\w.-]+)\s*=\s*(.*?)\s*$", raw, re.M))


async def _is_dir(server_id: str, path: str) -> bool:
    try:
        await engine.list_dir(server_id, path)
        return True
    except Exception:           # noqa: BLE001
        return False


async def describe(server_id: str) -> dict[str, Any]:
    """Every part of this server's world that can be reset on its own."""
    manifest = await engine.read_manifest(server_id)
    props = await _properties(server_id)
    level = _clean_level(props.get("level-name") or "world")
    family = loaders.family_of(manifest.get("loader") or "") if manifest.get("loader") else ""
    split = family in SPLIT_FAMILIES

    sizes: dict[str, int] = {}
    try:
        usage = await engine.folder_usage(server_id)
        sizes = {d["name"]: int(d.get("bytes") or 0) for d in (usage or {}).get("folders") or []}
    except Exception:           # noqa: BLE001 -- sizes are a nicety
        pass

    parts: list[dict[str, Any]] = []

    async def add(key: str, label: str, path: str, note: str) -> None:
        if await _is_dir(server_id, path):
            parts.append({"key": key, "label": label, "path": path, "note": note,
                          "bytes": sizes.get(path) if "/" not in path else None})

    if split:
        await add("overworld", "The Overworld", level,
                  "The main world, and where players' inventories are kept.")
        await add("nether", "The Nether", f"{level}_nether", "Regenerates from the same seed.")
        await add("end", "The End", f"{level}_the_end",
                  "The dragon, the outer islands and every End city come back.")
    else:
        await add("overworld", "The whole world", level,
                  "Every dimension is inside this one folder, with players' inventories.")
        await add("nether", "The Nether", f"{level}/DIM-1", "Regenerates from the same seed.")
        await add("end", "The End", f"{level}/DIM1",
                  "The dragon, the outer islands and every End city come back.")
        # Dimensions mods add: world/dimensions/<namespace>/<name>.
        try:
            spaces = await engine.list_dir(server_id, f"{level}/dimensions")
        except Exception:       # noqa: BLE001 -- none
            spaces = {}
        for ns, meta in sorted((spaces or {}).items()):
            if ns == "root_path" or not isinstance(meta, dict) or not meta.get("dir"):
                continue
            if not _LEVEL.match(ns):
                continue
            try:
                dims = await engine.list_dir(server_id, f"{level}/dimensions/{ns}")
            except Exception:   # noqa: BLE001
                continue
            for name, dm in sorted((dims or {}).items()):
                if name == "root_path" or not isinstance(dm, dict) or not dm.get("dir"):
                    continue
                if not _LEVEL.match(name) or len(parts) >= 40:
                    continue
                parts.append({"key": f"dim:{ns}/{name}", "label": f"{ns}:{name}",
                              "path": f"{level}/dimensions/{ns}/{name}",
                              "note": "A dimension a mod adds.", "bytes": None})

    try:
        running = bool((await engine.get_stats(server_id)).get("running"))
    except Exception:           # noqa: BLE001
        running = False
    from app import worldbackups
    try:
        backs_up = bool((await worldbackups.settings(server_id)).get("before_risky"))
    except Exception:           # noqa: BLE001
        backs_up = False
    return {"level": level, "layout": "split" if split else "single",
            "seed": props.get("level-seed") or "", "level_type": props.get("level-type") or "",
            "parts": parts, "exists": bool(parts), "running": running,
            "backup_first": backs_up,
            "total_bytes": sum(p["bytes"] or 0 for p in parts if "/" not in p["path"])}


def _targets(info: dict, keys: list[str]) -> list[dict]:
    """The parts a request named, from the ones that exist. "all" is every
    top-level world folder; a part inside another that is going anyway is
    dropped, so nothing is deleted twice."""
    by_key = {p["key"]: p for p in info["parts"]}
    if "all" in keys:
        chosen = [p for p in info["parts"] if "/" not in p["path"]]
    else:
        unknown = [k for k in keys if k not in by_key]
        if unknown:
            raise WorldError(f"this server has no {unknown[0]} to reset")
        chosen = [by_key[k] for k in dict.fromkeys(keys)]
    roots = {p["path"] for p in chosen}
    return [p for p in chosen
            if not any(p["path"].startswith(r + "/") for r in roots if r != p["path"])]


def clean_seed(seed: Any) -> str:
    seed = str(seed or "").strip()
    if len(seed) > 64 or "\n" in seed or "\r" in seed:
        raise WorldError("a seed is one line, at most 64 characters")
    return seed


async def _wait_stopped(server_id: str, job) -> None:
    deadline = time.time() + STOP_WAIT
    while time.time() < deadline:
        try:
            if not (await engine.get_stats(server_id)).get("running"):
                return
        except Exception:       # noqa: BLE001 -- ask again
            pass
        await asyncio.sleep(2)
    raise WorldError(f"the server did not stop within {STOP_WAIT} seconds, so nothing "
                     "was deleted. Stop it (or kill it) and try again")


async def reset(server_id: str, *, parts: list[str], seed: Any = None,
                new_seed: bool = False, backup: bool = True, start_after: bool | None = None,
                job=None) -> dict[str, Any]:
    """Delete the named parts of the world so the next start generates them
    again. `parts` is ["all"] or any of the keys `describe` lists.

    `seed` sets level-seed; `new_seed` writes a fresh random one (a server
    with a blank seed already rolls its own, but only for a world that does
    not exist -- resetting just the Nether with a blank seed gives back the
    same Nether, which is what "regenerates from the same seed" promises).
    `start_after` None means "as it was": up again if it was up.
    """
    def step(text: str, pct: float) -> None:
        if job is not None:
            job.set_step(text, pct)

    def say(text: str, level: str = "info") -> None:
        if job is not None:
            job.log_line(text, level)

    keys = [str(k) for k in (parts or [])]
    if not keys:
        raise WorldError("nothing was chosen to reset")
    info = await describe(server_id)
    targets = _targets(info, keys)
    if not targets:
        raise WorldError("there is no world here yet: it is made the first time the "
                         "server starts")
    whole = "all" in keys or any(t["key"] == "overworld" for t in targets)
    seed_text = clean_seed(seed) if seed is not None else None
    if new_seed:
        # A signed 64-bit number, the form Minecraft itself writes.
        seed_text = str(secrets.randbits(63) * (1 if secrets.randbits(1) else -1))
    if seed_text is not None and not whole:
        raise WorldError("a new seed only takes effect on a whole new world: reset "
                         "the Overworld with it, or leave the seed as it is")

    was_running = info["running"]
    if was_running:
        step("Stopping the server", 8)
        say("The server is running: stopping it first, so nothing writes the world "
            "back while it is being removed")
        await engine.power(server_id, "stop")
        await _wait_stopped(server_id, job)

    saved = None
    if backup:
        from app import worldbackups
        step("Backing the world up first", 20)
        what = "resetting the world" if whole else \
            "resetting " + ", ".join(t["label"] for t in targets)
        # Raises if it fails: the reset does not go ahead without it.
        saved = await worldbackups.take(server_id, reason=f"Before {what}", job=job)
        say(f"Backup {saved.get('id')} holds the world as it was")

    step("Removing " + ", ".join(t["label"] for t in targets), 70)
    paths = [t["path"] for t in targets]
    await engine.delete_paths(server_id, paths)
    for t in targets:
        say(f"Removed {t['path']}/")

    if seed_text is not None:
        from app import properties
        await properties.save(server_id, {"level-seed": seed_text})
        say("Seed set" + (f" to {seed_text}" if seed_text else " to blank (the server "
                          "rolls its own)"))

    started = False
    if start_after if start_after is not None else was_running:
        step("Starting the server", 92)
        try:
            await engine.power(server_id, "start")
            started = True
            say("Started: the world is being generated")
        except Exception as e:  # noqa: BLE001 -- the reset is done either way
            say(f"The reset is done, but the server did not start: {e}", "warn")
    return {"removed": paths, "labels": [t["label"] for t in targets], "whole": whole,
            "seed": seed_text, "backup": (saved or {}).get("id"), "started": started,
            "was_running": was_running}
