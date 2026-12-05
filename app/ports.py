"""Every port a server opens, in one place, each one assignable.

A server is more than its game port. Simple Voice Chat talks over a UDP port
of its own, Geyser listens for Bedrock players on another, and a web map
serves pages on a third. The node already publishes whatever these are set to
(agent/addons.py reads each add-on's own config at every start) -- but the
only one a person could SET from the panel was the game port, and voice chat
in a tab of its own. Everything else meant finding the right file in the
right folder and knowing which key in it was the port, and two servers with
Dynmap both wanted 8123 with nothing to say so until the second failed.

So this is the same table the node reads, with the other half added: how to
WRITE each port back into the file it came from. One screen lists them all,
says which are taken and by what, and moves any of them -- to a number
somebody types, or to the next free one.

The rules it keeps:

  * A port is changed in the add-on's own config file, because that is the
    only place the add-on looks. Nothing is remembered that the file does not
    say, except a copy in the server's record (`limits.ports`) so that
    choosing a free port for one server does not mean opening every other
    server's files.
  * An add-on that has never run has no config file to change. It is listed
    on its default port and said to be so; Simple Voice Chat is the one
    exception, because BlessForge writes its file whole (app/voicechat.py).
  * Edits are one line wide. The file is somebody's, with their comments and
    their other settings in it, so the number is replaced where it stands and
    nothing else is touched.
  * Taken means taken on this node, for this protocol's purposes: another
    server's game port (published on TCP and UDP both), another server's
    add-on port, or a port some other program on the machine holds.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from sqlalchemy import select

from app import db, engine, wall
from app.db.models import Server

MIN_PORT, MAX_PORT = 1024, 65535


class PortError(ValueError):
    """Said to the person: a 400, or a 409 for a port that is taken."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- reading and writing one number in somebody else's file -----------------------

def _flat(key: str, sep: str = r"[=:]") -> tuple[Callable, Callable]:
    """`key = 123` or `key: 123` on a line of its own."""
    rx = re.compile(rf"^(\s*{re.escape(key)}\s*{sep}\s*)(-?\d+)(\s*(?:#.*)?)$", re.M)

    def read(text: str) -> int | None:
        m = rx.search(text)
        return int(m.group(2)) if m else None

    def write(text: str, port: int) -> str | None:
        if not rx.search(text):
            return None
        return rx.sub(lambda m: f"{m.group(1)}{port}{m.group(3)}", text, count=1)
    return read, write


def _child(section: str, key: str, *, toml: bool = False) -> tuple[Callable, Callable]:
    """`key` inside a block: a YAML `section:` with indented children, or a
    TOML `[section]`. Enough structure to find one number without a parser
    that would rewrite the whole file on the way back out."""
    head = (re.compile(rf"^\[{re.escape(section)}\]\s*$") if toml
            else re.compile(rf"^{re.escape(section)}\s*:\s*(?:#.*)?$"))
    sep = "=" if toml else ":"
    line_rx = re.compile(rf"^(\s*{re.escape(key)}\s*{sep}\s*)(-?\d+)(\s*(?:#.*)?)$")

    def _find(lines: list[str]) -> int | None:
        inside = False
        for i, line in enumerate(lines):
            if head.match(line):
                inside = True
                continue
            if not inside:
                continue
            if toml and re.match(r"^\[", line):
                return None
            if not toml and line.strip() and not line[0].isspace() \
                    and not line.lstrip().startswith("#"):
                return None                 # the next top-level key
            if (toml or line[:1].isspace()) and line_rx.match(line):
                return i
        return None

    def read(text: str) -> int | None:
        lines = text.splitlines()
        i = _find(lines)
        return int(line_rx.match(lines[i]).group(2)) if i is not None else None

    def write(text: str, port: int) -> str | None:
        lines = text.splitlines()
        i = _find(lines)
        if i is None:
            return None
        m = line_rx.match(lines[i])
        lines[i] = f"{m.group(1)}{port}{m.group(3)}"
        return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    return read, write


def _off(pattern: str) -> Callable[[str], bool]:
    rx = re.compile(pattern, re.M)
    return lambda text: bool(rx.search(text))


# Each add-on: the files it may have written (one per platform), the reader
# and writer for its port, the jar-name prefixes that mean it is installed
# before it has run, and how it says "switched off".
#
# IN STEP WITH agent/addons.py -- that is the half that publishes these, and
# it reads the same files for the same keys. An add-on listed here and not
# there can be moved and is never published; one listed there and not here is
# published and cannot be moved. dev/tools/test_ports.py holds the two lists
# against each other.
_geyser = _child("bedrock", "port")
_squaremap = _child("internal-webserver", "port")
_plasmo = _child("host", "port", toml=True)
_dynmap = _flat("webserver-port", ":")
_bluemap = _flat("port")
_voice = _flat("port")
_query = _flat("query.port", "=")

ADDONS: list[dict[str, Any]] = [
    {"key": "voicechat", "name": "Simple Voice Chat", "proto": "udp", "default": 24454,
     "what": "Proximity voice. Players' clients connect to it directly.",
     "configs": ["config/voicechat/voicechat-server.properties",
                 "plugins/voicechat/voicechat-server.properties"],
     "rw": _voice, "jars": ("voicechat-", "voicechat_"), "managed": True},
    {"key": "geyser", "name": "Geyser", "proto": "udp", "default": 19132,
     "what": "Lets Bedrock Edition players join. This is the port they type.",
     "configs": ["config/Geyser-Fabric/config.yml", "config/Geyser-NeoForge/config.yml",
                 "config/geyser/config.yml", "plugins/Geyser-Spigot/config.yml"],
     "rw": _geyser, "jars": ("geyser-", "geyser.")},
    {"key": "dynmap", "name": "Dynmap", "proto": "tcp", "default": 8123,
     "what": "A live web map. Opened in a browser.",
     "configs": ["dynmap/configuration.txt", "plugins/dynmap/configuration.txt"],
     "rw": _dynmap, "jars": ("dynmap",),
     "off": _off(r"^\s*disable-webserver\s*:\s*true\b")},
    {"key": "bluemap", "name": "BlueMap", "proto": "tcp", "default": 8100,
     "what": "A 3D web map. Opened in a browser.",
     "configs": ["config/bluemap/webserver.conf", "plugins/BlueMap/webserver.conf"],
     "rw": _bluemap, "jars": ("bluemap",),
     "off": _off(r"^\s*enabled\s*[:=]\s*false\b")},
    {"key": "squaremap", "name": "squaremap", "proto": "tcp", "default": 8080,
     "what": "A flat web map. Opened in a browser.",
     "configs": ["config/squaremap/config.yml", "plugins/squaremap/config.yml"],
     "rw": _squaremap, "jars": ("squaremap",)},
    {"key": "plasmovoice", "name": "Plasmo Voice", "proto": "udp", "default": 0,
     "what": "Proximity voice. 0 means it shares the game port, which is "
             "already published.",
     "configs": ["config/plasmovoice/config.toml", "plugins/PlasmoVoice/config.toml"],
     "rw": _plasmo, "jars": ("plasmovoice", "plasmo-voice", "pv-"), "may_share": True},
    {"key": "query", "name": "Query", "proto": "udp", "default": 0,
     "what": "Server-list sites ask it who is online. Only open while "
             "enable-query is true.",
     "configs": ["server.properties"], "rw": _query, "jars": (),
     "off": lambda text: not re.search(r"^\s*enable-query\s*=\s*true\s*$", text, re.M),
     "may_share": True},
]
BY_KEY = {a["key"]: a for a in ADDONS}


# --- what is on this server ---------------------------------------------------------

async def _read(server_id: str, path: str) -> str | None:
    try:
        return await engine.read_file(server_id, path)
    except Exception:           # noqa: BLE001 -- not there
        return None


async def _jars(server_id: str) -> list[str]:
    names: list[str] = []
    for folder in ("mods", "plugins"):
        try:
            entries = await engine.list_dir(server_id, folder)
        except Exception:       # noqa: BLE001 -- no such folder
            continue
        names += [n.lower() for n, e in (entries or {}).items()
                  if n != "root_path" and isinstance(e, dict) and not e.get("dir")
                  and n.lower().endswith(".jar")]
    return names


async def _row(server_id: str) -> Server | None:
    try:
        async with db.session() as s:
            return await s.get(Server, server_id)
    except Exception:           # noqa: BLE001 -- the mock engine keeps no rows
        return None


def _stored(row: Server | None) -> dict[str, int]:
    """Add-on ports the panel set on a server, by key. Voice chat's lives
    under `voice` for the module that owns it; read here as one of the set."""
    limits = (row.limits or {}) if row else {}
    out = {str(k): int(v) for k, v in (limits.get("ports") or {}).items()
           if isinstance(v, int) and v > 0}
    voice = (limits.get("voice") or {}).get("port")
    if isinstance(voice, int) and voice > 0:
        out["voicechat"] = voice
    return out


async def _remember(server_id: str, key: str, port: int | None) -> None:
    try:
        async with db.session() as s:
            row = await s.get(Server, server_id)
            if row is None:
                return
            limits = dict(row.limits or {})
            ports = {k: v for k, v in (limits.get("ports") or {}).items() if k != key}
            if port:
                ports[key] = int(port)
            limits["ports"] = ports
            row.limits = limits
    except Exception:           # noqa: BLE001 -- the file is what counts
        pass


async def taken(server_id: str) -> dict[int, str]:
    """Ports on this server's node that something else holds, and what.

    Protocol is deliberately not part of the key. A game port is published on
    TCP and UDP both, so it is taken for either; and "8123/udp is free
    although 8123/tcp is Dynmap" is true and is not a thing to build on.
    """
    row = await _row(server_id)
    out: dict[int, str] = {}
    try:
        async with db.session() as s:
            q = select(Server)
            if row is not None and row.node_id:
                q = q.where(Server.node_id == row.node_id)
            others = (await s.execute(q)).scalars().all()
    except Exception:           # noqa: BLE001
        others = []
    mine = row.kind if row is not None else None
    for other in others:
        if other.uuid == server_id:
            continue
        # By name between two of the house's servers; across the wall, or
        # between two customers, only that a server holds it (app/wall.py).
        if wall.label(other.name, other.kind, mine) == wall.SOMEBODY:
            for port in [other.port, *_stored(other).values()]:
                if port:
                    out.setdefault(int(port), wall.SOMEBODY)
            continue
        if other.port:
            out.setdefault(int(other.port), f"{other.name}'s game port")
        for key, port in _stored(other).items():
            name = BY_KEY.get(key, {}).get("name", key)
            out.setdefault(port, f"{other.name}'s {name}")
    if not others:
        # No rows (the in-memory engine): the engine's own list still knows
        # the game ports.
        try:
            for other in await engine.list_servers():
                if other.get("server_id") != server_id and other.get("server_port"):
                    out.setdefault(int(other["server_port"]),
                                   f"{other.get('server_name')}'s game port")
        except Exception:       # noqa: BLE001
            pass
    try:
        for held in await engine.host_ports(server_id):
            port = int(held.get("port") or 0)
            if port and held.get("server") != server_id:
                out.setdefault(port, str(held.get("by") or "another program"))
    except Exception:           # noqa: BLE001 -- the node's view is a bonus
        pass
    return out


async def status(server_id: str) -> dict[str, Any]:
    """Every port this server opens: the game port, then each add-on found."""
    server = await engine.get_server(server_id)
    game = int(server.get("server_port") or 0)
    held = await taken(server_id)
    row = await _row(server_id)
    stored = _stored(row)
    jars: list[str] | None = None
    mine: dict[int, str] = {game: "this server's game port"} if game else {}
    items: list[dict[str, Any]] = []

    for addon in ADDONS:
        read, _write = addon["rw"]
        port = source = None
        off = False
        for path in addon["configs"]:
            text = await _read(server_id, path)
            if text is None:
                continue
            source = path
            off = bool(addon.get("off") and addon["off"](text))
            port = read(text)
            break
        installed = source is not None and addon["key"] != "query"
        if source is None and addon["jars"]:
            if jars is None:
                jars = await _jars(server_id)
            if any(j.startswith(addon["jars"]) for j in jars):
                installed = True
                port = stored.get(addon["key"]) or addon["default"]
        if addon["key"] == "query":
            # Always there (it is a server.properties key), only worth a row
            # when it is switched on.
            installed = source is not None and not off
        if not installed:
            continue
        shares = bool(addon.get("may_share")) and (not port or port <= 0 or port == game)
        effective = game if shares else int(port or addon["default"] or 0)
        clash = None
        if effective and not shares:
            clash = held.get(effective) or mine.get(effective)
            mine.setdefault(effective, f"this server's {addon['name']}")
        items.append({
            "key": addon["key"], "name": addon["name"], "what": addon["what"],
            "proto": addon["proto"], "port": effective or None,
            "default": addon["default"] or None,
            "source": source, "configured": source is not None,
            # No file yet means nothing to edit, unless BlessForge writes
            # the file itself.
            "editable": source is not None or bool(addon.get("managed")),
            "off": off, "shares_game_port": shares, "clash": clash,
            "published": bool(effective) and not off and not clash,
        })
    # Keep the record in step with the files. Another server choosing a port
    # reads this record, not these files -- so a Dynmap left on its default
    # 8123, never set from here, has to be written down too or the next
    # server with Dynmap is offered the same port and told it is free.
    seen = {a["key"]: a["port"] for a in items
            if a["port"] and not a["shares_game_port"] and a["key"] != "voicechat"}
    was = {k: v for k, v in stored.items() if k != "voicechat"}
    if row is not None and seen != was:
        try:
            async with db.session() as s:
                fresh = await s.get(Server, server_id)
                if fresh is not None:
                    fresh.limits = {**(fresh.limits or {}), "ports": seen}
        except Exception:       # noqa: BLE001 -- a convenience, never a failure
            pass
    return {
        "game": {"port": game or None, "proto": "tcp+udp",
                 "auto": bool((server.get("limits") or {}).get("port_auto")),
                 "clash": held.get(game) if game else None},
        "addons": items,
        "taken": [{"port": p, "by": who} for p, who in sorted(held.items())][:200],
        "range": [MIN_PORT, MAX_PORT],
    }


def _free_from(start: int, held: dict[int, str], avoid: set[int]) -> int:
    for port in range(max(MIN_PORT, start), MAX_PORT + 1):
        if port not in held and port not in avoid:
            return port
    raise PortError("There is no free port left on this machine.", 409)


async def suggest(server_id: str, key: str) -> int:
    """The next free port for one of this server's add-ons, from its default up."""
    addon = BY_KEY.get(key)
    if addon is None:
        raise PortError(f"{key!r} is not an add-on BlessForge knows the port of.")
    now = await status(server_id)
    held = await taken(server_id)
    avoid = {a["port"] for a in now["addons"] if a["key"] != key and a["port"]}
    if now["game"]["port"]:
        avoid.add(now["game"]["port"])
    # An add-on that shares the game port by default starts its own range
    # just above the voice ports, clear of the game range.
    return _free_from(addon["default"] or 24500, held, avoid)


async def set_port(server_id: str, key: str, port: Any = None, *,
                   auto: bool = False, force: bool = False) -> dict[str, Any]:
    """Move one add-on's port: to `port`, or (auto) to the next free one."""
    addon = BY_KEY.get(key)
    if addon is None:
        raise PortError(f"{key!r} is not an add-on BlessForge knows the port of.")
    if auto:
        port = await suggest(server_id, key)
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise PortError("A port is a number.")
    if not MIN_PORT <= port <= MAX_PORT:
        raise PortError(f"A port is {MIN_PORT} to {MAX_PORT}.")

    now = await status(server_id)
    game = now["game"]["port"]
    held = await taken(server_id)
    if not force:
        if port == game:
            raise PortError(
                f"{port} is this server's game port, which is published for TCP and "
                "UDP already. Give the add-on a port of its own.", 409)
        clash = held.get(port) or next(
            (f"this server's {a['name']}" for a in now["addons"]
             if a["key"] != key and a["port"] == port and not a["shares_game_port"]), None)
        if clash:
            raise PortError(f"Port {port} is already {clash}.", 409)

    if key == "voicechat":
        # Its own module: it writes the whole file where there is none, and
        # keeps the record the rest of the app reads.
        from app import voicechat
        try:
            out = await voicechat.configure(server_id, port=port)
        except voicechat.VoiceChatError as e:
            raise PortError(str(e), e.status)
        return {"key": key, "port": out.get("port"), "file": out.get("config_path"),
                "restart_required": True}

    _read_port, write = addon["rw"]
    for path in addon["configs"]:
        text = await _read(server_id, path)
        if text is None:
            continue
        new = write(text, port)
        if new is None:
            raise PortError(
                f"{addon['name']}'s config ({path}) has no port line to change. "
                "Start the server once so it writes a full config, then set it here.", 409)
        if new != text:
            await engine.write_file(server_id, path, new)
        await _remember(server_id, key, port)
        return {"key": key, "port": port, "file": path, "restart_required": True,
                "note": ("Query is only open while enable-query is true."
                         if key == "query" else None)}
    raise PortError(
        f"{addon['name']} has not written its config yet, so there is nothing to "
        f"change: it starts on {addon['default'] or 'the game port'} the first time. "
        "Start the server once, then move it here.", 409)
