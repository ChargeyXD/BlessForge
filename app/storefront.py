"""The home page: what is for sale, read live, for anybody.

Nobody signs in at the home address (app/surfaces.py), so everything here
is something a stranger may read: the plans on offer with their prices and
"sold out", whether an order could be placed now, the countries sold to,
the current version of each legal document, the business's own details for
"About us", and what the owner has announced. A plan or a price edited at
the config address is on this page within a few seconds, with no deploy.

What it never says: who holds a plan, what anything used to cost, how much
memory is left (only whether a plan fits), what stands between the shop
and its first order (only "closed"), or anything of Stripe's.

Home never asks for a password and never takes a payment. "Order" is a
link to the console with the plan chosen; the console signs the customer in
and works everything out again (app/orders.py).

One answer is kept for a few seconds and shared: this is the one page any
stranger can ask for as often as they like, and it should not cost a dozen
database reads each time.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from app import accounts, legal, notices, orders, settings, surfaces

CACHE_SECONDS = 5.0

_kept: tuple[float, dict[str, Any]] | None = None
_lock = asyncio.Lock()
_documents: dict[str, tuple[float, dict[str, Any] | None]] = {}


def forget() -> None:
    global _kept
    _kept = None
    _documents.clear()


async def business() -> dict[str, str]:
    """Who sells, as the owner set it (Selling, The business): `name`,
    `address`, `email`, `number`, and `tax_number` (Tax). Empty strings for
    what is not set."""
    out = {key: str(await settings.get(f"business.{key}") or "")
           for key in ("name", "address", "email", "number")}
    out["tax_number"] = str(await settings.get("tax.registration") or "")
    return out


async def _build() -> dict[str, Any]:
    shop = await orders.window()
    return {
        "brand": accounts.brand(),
        **shop,
        "legal": [{k: d[k] for k in ("document", "name", "version", "title")}
                  for d in await legal.current()],
        "business": await business(),
        "notices": await notices.current(surfaces.HOME),
        # Where "Order" and "Sign in" lead. From the settings, never from the
        # request (surfaces.origin).
        "console": surfaces.origin(surfaces.CONSOLE),
    }


async def page() -> dict[str, Any]:
    """Everything the home page shows, at most CACHE_SECONDS old."""
    global _kept
    kept = _kept
    if kept is not None and time.monotonic() - kept[0] <= CACHE_SECONDS:
        return kept[1]
    async with _lock:
        kept = _kept
        if kept is not None and time.monotonic() - kept[0] <= CACHE_SECONDS:
            return kept[1]
        built = await _build()
        _kept = (time.monotonic(), built)
        return built


async def document(name: str) -> dict[str, Any] | None:
    """The current version of one legal document, with its text, or None
    when there is no such document or it was never published. Older
    versions are the console's to show, to the customer who agreed to
    them."""
    if name not in legal.DOCUMENTS:
        return None
    kept = _documents.get(name)
    if kept is not None and time.monotonic() - kept[0] <= CACHE_SECONDS:
        return kept[1]
    try:
        shown = await legal.read(name)
    except legal.LegalError:
        shown = None
    out = None if shown is None else (
        {k: shown[k] for k in ("document", "version", "title", "body", "published")}
        | {"name": legal.DOCUMENTS[name]})
    _documents[name] = (time.monotonic(), out)
    return out
