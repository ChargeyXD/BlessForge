"""What the owner set at the config address that stands in for an
environment variable.

Mail, the sign-up switch, the Turnstile keys and the CurseForge key used to
be set only in the environment, which means a redeploy to change one. They
can now be set at the config address instead (app/settings.py for what may
be shown again, app/vault.py for what may not), and the environment is what
applies until they are.

A group is taken from ONE place, never mixed. If the owner has typed a mail
server at the config address, the sender, port, name and password all come
from there too -- the environment's password is never sent to a server that
was typed into a web page.

The code that reads these is not async (a page's headers, a "can mail be
sent" check), so what was set is kept here as a snapshot per process:
loaded at start, again every few seconds, and at once in the process where
the owner changed something. The other process (the storefront and the
console run apart from config) follows within `REFRESH_SECONDS`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

log = logging.getLogger("blessforge.overrides")

REFRESH_SECONDS = 5.0


@dataclass(frozen=True)
class MailConf:
    sender: str
    host: str
    port: int
    tls: str
    user: str
    password: str
    source: str = "config"


@dataclass(frozen=True)
class Snapshot:
    mail: MailConf | None = None                # None: the environment's
    signup: str = "environment"                 # environment | open | closed
    turnstile: tuple[str, str] | None = None    # (site key, secret), or the environment's
    curseforge: str | None = None               # or the environment's


_now = Snapshot()
_at = 0.0


def current() -> Snapshot:
    """What applies in this process right now. Never blocks, never raises."""
    return _now


def forget() -> None:
    """Back to the environment (between tests)."""
    global _now, _at
    _now, _at = Snapshot(), 0.0


async def refresh(force: bool = True) -> Snapshot:
    """Read what the owner set. With `force` off, only if the last read is
    older than REFRESH_SECONDS. If the database cannot be read the last
    snapshot stands: a hiccup must not switch the mail server."""
    global _now, _at
    if not force and time.monotonic() - _at < REFRESH_SECONDS:
        return _now
    from app import settings, vault
    try:
        values = await settings.everything()
        mail = None
        if values["mail.host"]:
            port = int(values["mail.port"]) or (465 if values["mail.tls"] == "tls" else 587)
            mail = MailConf(sender=values["mail.from"], host=values["mail.host"], port=port,
                            tls=values["mail.tls"], user=values["mail.user"],
                            password=(await vault.use("smtp.password")) or "")
        turnstile = None
        if values["turnstile.site_key"]:
            secret = await vault.use("turnstile.secret")
            # Half a pair is no pair: the widget without a way to check its
            # answer would wave everybody through or nobody.
            turnstile = (values["turnstile.site_key"], secret) if secret else None
        _now = Snapshot(mail=mail, signup=values["signup.open"], turnstile=turnstile,
                        curseforge=await vault.use("curseforge.key"))
        _at = time.monotonic()
    except Exception as e:      # noqa: BLE001 -- keep what was known
        log.warning("could not read what the config address set: %s", type(e).__name__)
    return _now


async def run_forever() -> None:
    """Keep this process's snapshot fresh."""
    while True:
        await refresh()
        await asyncio.sleep(REFRESH_SECONDS)
