"""Config browsing and editing, for mods and for plugins.

Settings are scattered. Mods use config/, defaultconfigs/, kubejs/ and a
per-world serverconfig/; a Paper server keeps its own in half a dozen YAML
files in the root; and every plugin has a folder of its own under plugins/.
This module presents all of that as one list, grouped by what owns each file,
and guards the edit path so a stray click cannot corrupt a world.

Plugins were missing from it entirely. The list was built for modded servers
-- its roots were all mod folders -- so a Paper server's Configs tab showed
server.properties and nothing else, while every plugin's config.yml sat one
folder away. Three things had to be right to add them:

  * **A plugin folder is not only config.** EssentialsX keeps a YAML file per
    player in userdata/, Dynmap keeps a tile per map square in web/, and
    LuckPerms can keep its whole database as files. Walked naively, three
    hundred player files bury the one config.yml that was wanted. So folders
    that hold data are not entered, the walk stops a few levels down, and a
    folder with more editable files than any config folder has is cut short
    and said to be.
  * **The walk is concurrent.** It used to be one request to the node per
    folder, one after another, which on a 300-mod pack was several seconds
    of spinner for a list that changes once a week.
  * **Only what can be edited is listed.** A jar, a database and a PNG are
    not configuration; they are in Files.
"""
from __future__ import annotations

import asyncio
import posixpath
import re

from app import engine

# Where configuration lives, and what kind of thing owns it. The order is
# the order the groups are shown in.
ROOTS: list[tuple[str, str]] = [
    ("plugins", "plugin"),
    ("config", "mod"),
    ("defaultconfigs", "mod"),
    ("serverconfig", "mod"),
    ("kubejs", "script"),
    ("scripts", "script"),
    ("openloader", "script"),
    ("global_packs", "script"),
    ("ftbquests", "script"),
    ("packmenu", "script"),
]
CONFIG_ROOTS = [r for r, _kind in ROOTS]

# Loose files in the server root that people legitimately edit: Minecraft's
# own, then the ones the Bukkit family adds.
ROOT_FILES = [
    "server.properties", "ops.json", "whitelist.json", "banned-players.json",
    "banned-ips.json", "eula.txt", "user_jvm_args.txt",
    "bukkit.yml", "spigot.yml", "paper.yml", "purpur.yml", "pufferfish.yml",
    "commands.yml", "permissions.yml", "help.yml",
]

EDITABLE_EXT = {
    ".toml", ".json", ".json5", ".cfg", ".conf", ".properties", ".txt", ".yaml",
    ".yml", ".snbt", ".js", ".zs", ".ini", ".xml", ".hjson", ".tsv", ".csv", ".md",
    ".lang", ".mcmeta", ".hocon",
}

# Anything here is a world/data file, not configuration -- never list it.
BLOCKED_DIRS = {"world", "world_nether", "world_the_end", "logs", "crash-reports",
                "libraries", "versions", "backups", ".mixin.out", "cache"}

# Folders inside a plugin's (or a mod's) folder that hold data, not settings.
# Not entered: one of these can hold a file per player or per map tile.
DATA_DIRS = {
    "userdata", "playerdata", "players", "player", "users", "data", "cache", "caches",
    "logs", "log", "backups", "backup", "web", "tiles", "database", "databases", "db",
    "storage", "schematics", "saves", "libs", "lib", "libraries", "updates", "update",
    "temp", "tmp", "dumps", "reports", "heads", "skins", "images", "textures",
    "regiondata", "history", "archive", "archives", "export", "exports", "node_modules",
    "generated", "pack", "resourcepack", "resource-pack", "local", "h2", "sqlite",
}

MAX_EDIT_BYTES = 2 * 1024 * 1024
# How far below a root the walk goes (plugins/<Plugin>/a/b/c is depth 4), how
# many of one folder's files are listed before it is taken for a data dump,
# and how many requests are in flight at once.
MAX_DEPTH = {"plugin": 5, "mod": 6, "script": 7}
MAX_PER_DIR = 120
MAX_FILES = 4000
WALKERS = 12


def is_editable(name: str) -> bool:
    return posixpath.splitext(name)[1].lower() in EDITABLE_EXT


def _size_to_bytes(size: str | None) -> int:
    """Bytes from whatever a listing carries: an int, or a human '4.7MB'."""
    if not size:
        return 0
    if isinstance(size, (int, float)):
        return int(size)
    m = re.match(r"([\d.]+)\s*([KMGT]?)B?", str(size).strip(), re.I)
    if not m:
        return 0
    value = float(m.group(1))
    return int(value * {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3,
                        "T": 1024**4}[m.group(2).upper()])


def guess_owner(path: str) -> str:
    """Attribute a config file to a mod or a plugin, for grouping in the UI."""
    base = posixpath.basename(path)
    stem = posixpath.splitext(base)[0]
    parts = [p for p in posixpath.dirname(path).split("/") if p]
    # plugins/<Plugin>/... : the folder IS the plugin.
    if parts and parts[0] == "plugins":
        if len(parts) >= 2:
            return parts[1]
        # A loose plugins/foo.yml: the name before any suffix a plugin adds.
        return re.split(r"[-_.]", stem)[0] or stem
    # config/<mod>/thing.toml -- the folder is the better signal.
    if len(parts) >= 2 and parts[0] in ("config", "defaultconfigs", "serverconfig"):
        return parts[1]
    if parts and parts[0] not in ("config", "defaultconfigs", "serverconfig"):
        return parts[0]
    # config/create-common.toml, config/sodium-options.json: the mod is the
    # name before the first separator.
    return re.split(r"[-_.]", stem)[0] or stem


async def _walk(server_id: str, root: str, kind: str) -> tuple[list[dict], list[str]]:
    """Editable files under one root, and the folders that were cut short.

    Breadth first, a handful of listings in flight at a time, never entering
    a data folder and never past MAX_DEPTH.
    """
    depth_cap = MAX_DEPTH.get(kind, 6)
    found: list[dict] = []
    cut: list[str] = []
    level = [root]
    depth = 1
    gate = asyncio.Semaphore(WALKERS)

    async def listing(path: str):
        async with gate:
            try:
                return path, await engine.list_dir(server_id, path)
            except Exception:       # noqa: BLE001 -- gone, or not a folder
                return path, None

    while level and depth <= depth_cap and len(found) < MAX_FILES:
        nxt: list[str] = []
        for path, entries in await asyncio.gather(*(listing(p) for p in level)):
            if not entries:
                continue
            kept = 0
            for name in sorted(entries):
                meta = entries[name]
                if name == "root_path" or not isinstance(meta, dict):
                    continue
                rel = f"{path}/{name}"
                if meta.get("dir"):
                    if name.startswith(".") or name.lower() in DATA_DIRS:
                        continue
                    nxt.append(rel)
                    continue
                if not is_editable(name):
                    continue
                if kept >= MAX_PER_DIR:
                    if path not in cut:
                        cut.append(path)
                    continue
                kept += 1
                # Paper keeps its own settings in config/ too (paper-global.yml,
                # paper-world-defaults.yml): the server's, not a mod's.
                own_kind, owner = kind, guess_owner(rel)
                if rel.startswith("config/paper-") or rel.startswith("config/purpur"):
                    own_kind, owner = "server", "server"
                found.append({
                    "path": rel, "name": name,
                    "size": meta.get("size"),
                    "bytes": _size_to_bytes(meta.get("size")),
                    "modified": meta.get("modified"),
                    "editable": True,
                    "owner": owner,
                    "root": root, "kind": own_kind,
                    "language": _language(rel),
                })
        level = nxt
        depth += 1
    return found, cut


async def _level_name(server_id: str) -> str:
    try:
        raw = await engine.read_file(server_id, "server.properties")
    except Exception:           # noqa: BLE001 -- never run
        return "world"
    m = re.search(r"^level-name\s*=\s*(.+?)\s*$", raw, re.M)
    name = (m.group(1) if m else "world").strip()
    return name if re.fullmatch(r"[A-Za-z0-9 _.()\[\]+-]{1,64}", name) else "world"


async def list_configs(server_id: str, root: str | None = None) -> dict:
    """List config files, either for one root or across all known roots."""
    wanted = [(r, k) for r, k in ROOTS if not root or r == root]
    if root and not wanted and root.split("/")[0] not in BLOCKED_DIRS:
        wanted = [(root, "mod")]
    files: list[dict] = []
    cut: list[str] = []

    try:
        top = await engine.list_dir(server_id, ".")
    except Exception:           # noqa: BLE001
        top = {}
    present = {n for n, m in (top or {}).items()
               if n != "root_path" and isinstance(m, dict) and m.get("dir")}

    walks = [_walk(server_id, r, k) for r, k in wanted if r in present or root]
    if not root:
        # Forge and NeoForge keep each world's own settings inside the world:
        # the one folder under it that is configuration, not world data.
        level = await _level_name(server_id)
        if level in present:
            walks.append(_walk(server_id, f"{level}/serverconfig", "mod"))
    for got, short in await asyncio.gather(*walks):
        files.extend(got)
        cut.extend(short)

    if not root:
        for name in ROOT_FILES:
            meta = (top or {}).get(name)
            if isinstance(meta, dict) and not meta.get("dir"):
                files.append({
                    "path": name, "name": name,
                    "size": meta.get("size"),
                    "bytes": _size_to_bytes(meta.get("size")),
                    "modified": meta.get("modified"),
                    "editable": True, "owner": "server", "root": ".",
                    "kind": "server", "language": _language(name),
                })

    order = {"server": 0, "plugin": 1, "mod": 2, "script": 3}
    groups: dict[tuple[str, str], int] = {}
    for f in files:
        key = (f["kind"], f["owner"])
        groups[key] = groups.get(key, 0) + 1

    files.sort(key=lambda f: (order.get(f["kind"], 9), f["owner"].lower(),
                              f["path"].count("/"), f["path"].lower()))
    return {
        "count": len(files),
        "files": files,
        "groups": sorted(
            ({"owner": owner, "kind": kind, "count": n}
             for (kind, owner), n in groups.items()),
            key=lambda g: (order.get(g["kind"], 9), g["owner"].lower()),
        ),
        "kinds": {k: sum(1 for f in files if f["kind"] == k) for k in order},
        # Folders with more files than a config folder has: listed in part,
        # and said so rather than passed off as the whole of it.
        "truncated": cut[:20],
        "roots": [r for r, _k in wanted],
    }


async def read_config(server_id: str, path: str) -> dict:
    _guard(path)
    content = await engine.read_file(server_id, path)
    return {
        "path": path,
        "content": content,
        "lines": content.count("\n") + 1,
        "editable": is_editable(path),
        "language": _language(path),
    }


async def write_config(server_id: str, path: str, content: str) -> dict:
    _guard(path)
    if not is_editable(path):
        raise ValueError(f"{path} is not an editable config file type")
    if len(content.encode()) > MAX_EDIT_BYTES:
        raise ValueError("file is too large to save through the editor")
    await engine.write_file(server_id, path, content)
    return {"path": path, "saved": True, "bytes": len(content.encode())}


def _guard(path: str) -> None:
    clean = path.replace("\\", "/").strip()
    if clean.startswith("/") or re.match(r"^[A-Za-z]:", clean):
        raise ValueError("invalid path")
    # Segment-wise, and every all-dots segment is rejected -- not just "..".
    # "...." is not a traversal on any filesystem we target, but it sails past
    # a ".." check and reaches the node, which would refuse it with a less
    # useful message. A config path never has a dots-only segment, so refuse
    # them here and keep the failure a 400 with a sentence in it.
    parts = clean.split("/")
    if any(p == "" or set(p) == {"."} for p in parts):
        raise ValueError("invalid path")
    top = parts[0]
    # A world's own serverconfig/ is the one thing inside a world folder
    # that is configuration (Forge and NeoForge put per-world settings there).
    if len(parts) >= 3 and parts[1] == "serverconfig" and top not in (
            "logs", "crash-reports", "libraries", "versions", "backups",
            ".mixin.out", "cache"):
        return
    if top in BLOCKED_DIRS:
        raise ValueError(f"{top}/ is not editable from the config editor")


def _language(path: str) -> str:
    ext = posixpath.splitext(path)[1].lower()
    return {
        ".json": "json", ".json5": "json", ".hjson": "json", ".mcmeta": "json",
        ".toml": "toml", ".cfg": "ini", ".ini": "ini", ".conf": "hocon",
        ".hocon": "hocon",
        ".properties": "properties", ".lang": "properties",
        ".yaml": "yaml", ".yml": "yaml",
        ".js": "javascript", ".zs": "javascript", ".snbt": "snbt",
        ".xml": "xml", ".md": "markdown",
    }.get(ext, "text")
