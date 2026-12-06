"""Cloudflare Turnstile: "is somebody actually there", when it is set up.

Asked for with a sign-up and a password reset (the two forms that make
BlessForge send mail to an address a stranger typed), and with a sign-in
once wrong passwords have piled up, where a valid answer stands in for the
wait. Off, and never asked, unless both TURNSTILE_SITE_KEY and
TURNSTILE_SECRET are set.

The check is one POST to Cloudflare with the secret and the browser's
token. Anything but a clear yes is a no: no answer, a slow answer, a
malformed one. A token works once and for five minutes, which Cloudflare
enforces.
"""
from __future__ import annotations

import logging
from typing import Awaitable, Callable

import httpx

from app import config

log = logging.getLogger("blessforge.turnstile")

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_TOKEN = 2048
ORIGIN = "https://challenges.cloudflare.com"


def _keys() -> tuple[str, str]:
    """(site key, secret): the pair set at the config address if there is
    one, else the environment's. Never one from each (app/overrides.py)."""
    from app import overrides
    return overrides.current().turnstile or (config.TURNSTILE_SITE_KEY,
                                             config.TURNSTILE_SECRET)


def enabled() -> bool:
    return all(_keys())


def site_key() -> str | None:
    return _keys()[0] if enabled() else None


# Tests put their own function here instead of Cloudflare.
verifier: Callable[[str, str], Awaitable[bool]] | None = None


async def verify(token: str | None, ip: str = "") -> bool:
    """Whether Cloudflare vouches for this token. False when Turnstile is
    off: a caller asks `enabled()` first, and must not read "off" as "yes"."""
    token = str(token or "").strip()
    if not enabled() or not token or len(token) > MAX_TOKEN:
        return False
    if verifier is not None:
        return bool(await verifier(token, ip))
    data = {"secret": _keys()[1], "response": token}
    if ip:
        data["remoteip"] = ip
    try:
        async with httpx.AsyncClient(timeout=6, follow_redirects=False) as client:
            answer = await client.post(VERIFY_URL, data=data)
        body = answer.json()
    except Exception as e:      # noqa: BLE001 -- no answer is a no
        log.warning("Turnstile could not be asked: %s", type(e).__name__)
        return False
    ok = isinstance(body, dict) and body.get("success") is True
    if not ok and isinstance(body, dict):
        codes = body.get("error-codes")
        if isinstance(codes, list) and any("secret" in str(c) for c in codes):
            log.error("Turnstile refused the secret key.")
    return ok
