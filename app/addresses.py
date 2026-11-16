"""The address players type to join a server.

The panel used to show the host name the browser reached the PANEL on, with
the game port after it. That is right on a LAN and wrong almost everywhere
else. A panel behind a web tunnel has a domain that carries HTTP and nothing
else, so the address under every server's name was one no Minecraft client
could connect to -- it looked like a join address and was not a TCP endpoint
at all.

BlessForge cannot work its public game address out for itself: it depends on
a router, a tunnel or a relay it has never seen. So it is a thing a person
states, at two levels:

  * **the panel's** (`meta.join_host`): the host name or IP players reach
    this machine's game ports on. Each server's port is added to it, so it
    is typed once and every server gets a working address.
  * **a server's own** (`limits.join_address`): for the one behind its own
    relay or SRV record -- `play.example.net`, or `203.0.113.7:30412`. Shown
    exactly as typed, port and all, because a relay's port is not the
    server's.

With neither stated, the front end falls back to what it showed before (the
host the browser is on), which is still the right answer on a LAN.
"""
from __future__ import annotations

import re
import time
from typing import Any

from app import db, engine
from app.db.models import Meta

KEY = "join_host"

# A host name or an IPv4 address, optionally with :port. Deliberately not a
# URL: nothing with a scheme, a path or a space is an address a client takes.
_HOST = r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?"
_ADDRESS = re.compile(rf"^{_HOST}(?::\d{{1,5}})?$")
_HOST_ONLY = re.compile(rf"^{_HOST}$")

# The panel's default is asked for on every fleet poll; it changes when an
# admin types a new one, which clears this.
_cache: dict[str, Any] = {"at": 0.0, "value": None}
_TTL = 30.0


def clean(value: Any) -> str:
    """A join address as it will be stored, or "" for none. ValueError when
    it is not something a Minecraft client could be given."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"^[a-z]+://", "", text, flags=re.I).rstrip("/")
    if not _ADDRESS.match(text):
        raise ValueError("A join address is a host name or an IP address, "
                         "optionally followed by :port -- for example "
                         "play.example.net or 203.0.113.7:25565.")
    if ":" in text and not 1 <= int(text.rsplit(":", 1)[1]) <= 65535:
        raise ValueError("The port in a join address is 1 to 65535.")
    return text


def clean_host(value: Any) -> str:
    """The panel-wide host: no port, because each server adds its own."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"^[a-z]+://", "", text, flags=re.I).rstrip("/")
    if not _HOST_ONLY.match(text):
        raise ValueError("The address is a host name or an IP address, without a "
                         "port: each server's own port is added to it.")
    return text.lower()


# --- one server --------------------------------------------------------------------

def of(server: dict | None) -> str:
    return str(((server or {}).get("limits") or {}).get("join_address") or "")


async def set_for_server(server_id: str, value: Any) -> str:
    address = clean(value)
    server = await engine.get_server(server_id)
    limits = {**(server.get("limits") or {}), "join_address": address}
    await engine.update_server(server_id, {"limits": limits})
    return address


# --- the panel ----------------------------------------------------------------------

async def panel_default() -> str:
    if _cache["value"] is not None and time.monotonic() - _cache["at"] < _TTL:
        return _cache["value"]
    try:
        async with db.session() as s:
            row = await s.get(Meta, KEY)
            value = str((row.value or {}).get("host") or "") if row else ""
    except Exception:           # noqa: BLE001 -- the fallback is the browser's host
        value = ""
    _cache.update(at=time.monotonic(), value=value)
    return value


async def set_panel_default(value: Any) -> str:
    host = clean_host(value)
    async with db.session() as s:
        row = await s.get(Meta, KEY)
        if row is None:
            s.add(Meta(key=KEY, value={"host": host}))
        else:
            row.value = {"host": host}
    _cache.update(at=time.monotonic(), value=host)
    return host


def compose(host: str, port: Any) -> str:
    """A host and a game port as a player types them: 25565 is the default
    every client assumes, so it is left off."""
    if not host:
        return ""
    try:
        port = int(port or 0)
    except (TypeError, ValueError):
        port = 0
    return host if port in (0, 25565) else f"{host}:{port}"


async def resolve(server: dict) -> str:
    """The address for one server, or "" when nobody has stated one."""
    own = of(server)
    if own:
        return own
    return compose(await panel_default(), server.get("server_port"))
