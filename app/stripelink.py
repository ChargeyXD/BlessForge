"""Connecting BlessForge to a Stripe account, and remembering what Stripe calls things.

Two keys sit in the vault, one per mode (app/vault.py). "Connect" is what
turns a saved key into a working connection, and it is the one thing the
owner would otherwise have to do by hand in Stripe's dashboard and get
exactly right:

  1. ask Stripe whose key this is, and whether that account can take
     payments yet;
  2. register the address payment notices are to be sent to, with the exact
     list of notice kinds BlessForge acts on and the API version it reads,
     and put the signing secret Stripe answers with straight into the vault.

The signing secret is the reason this is done by the program and not by
copy and paste: Stripe shows it once, and whoever holds it can forge a
"this order was paid" notice. This way it goes from Stripe's answer into
the sealed store without ever being on a screen.

What Stripe calls a thing is kept in `stripe_refs`, always with its mode:
nothing made in test exists in live. If a key turns out to belong to a
different account than the one things here were made in, connecting is
refused rather than left to fail later one order at a time.

Connecting on a machine Stripe cannot reach (a home network, a test box)
does step 1 and says why step 2 could not be done. The signing secret can
then still be typed in by hand, for a tunnel or Stripe's own command-line
forwarder.
"""
from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
from typing import Any

from sqlalchemy import delete, select

from app import db, stripeapi, surfaces, vault
from app.db.models import StripeRef, now as _utcnow

MODES = stripeapi.MODES

# Where Stripe sends notices: one address per mode, on the console's side
# (the process that faces the internet), and nowhere else.
HOOK_PATH = "/api/hooks/stripe/{mode}"
# How BlessForge knows an endpoint at Stripe as one of its own.
MARK = "blessforge-notices"

# The kinds of notice BlessForge asks Stripe for: the ones something here
# acts on, and no others. A kind that is not asked for is never sent, so it
# cannot be forged into meaning something either.
EVENTS: tuple[str, ...] = (
    # the payment page
    "checkout.session.completed", "checkout.session.expired",
    "checkout.session.async_payment_succeeded", "checkout.session.async_payment_failed",
    # the subscription
    "customer.subscription.created", "customer.subscription.updated",
    "customer.subscription.deleted", "customer.subscription.pending_update_applied",
    "customer.subscription.pending_update_expired",
    # its invoices
    "invoice.created", "invoice.finalized", "invoice.finalization_failed", "invoice.paid",
    "invoice.payment_failed", "invoice.payment_action_required", "invoice.upcoming",
    "invoice.voided", "invoice.marked_uncollectible",
    # money going back
    "charge.refunded", "refund.created", "refund.updated", "refund.failed",
    "credit_note.created",
    "charge.dispute.created", "charge.dispute.updated", "charge.dispute.closed",
    "radar.early_fraud_warning.created",
    # who the customer is, for the invoice
    "customer.updated", "customer.tax_id.created", "customer.tax_id.updated",
    "customer.tax_id.deleted",
    # how Stripe Tax is set up (app/taxes.py)
    "tax.settings.updated",
)

_connecting: dict[str, asyncio.Lock] = {}

# Kinds of reference there is one of per mode; everything else is one per
# thing of ours (a customer, a price) and means business has been done.
_ONE_PER_MODE = ("account", "webhook_endpoint", "catchup", "portal", "tax")


class LinkError(Exception):
    """Something the owner is told as it is."""

    def __init__(self, message: str, status: int = 409, error: str = ""):
        super().__init__(message)
        self.status = status
        self.error = error


def hook_url(mode: str) -> str | None:
    """The address notices for `mode` are sent to, or None if the console
    has no address of its own (a one-address install)."""
    base = surfaces.origin(surfaces.CONSOLE)
    return base + HOOK_PATH.format(mode=mode) if base else None


# --- what things are called at Stripe ---------------------------------------------


async def ref(mode: str, kind: str, local_id: Any = "") -> dict[str, Any] | None:
    async with db.session() as s:
        row = (await s.execute(select(StripeRef).where(
            StripeRef.mode == mode, StripeRef.kind == kind,
            StripeRef.local_id == str(local_id)))).scalar_one_or_none()
        return None if row is None else {
            "stripe_id": row.stripe_id, "detail": dict(row.detail or {}),
            "updated_at": db.epoch(row.updated_at)}


async def local_of(mode: str, kind: str, stripe_id: Any) -> str | None:
    """Which thing of ours Stripe's `stripe_id` is, in `mode`; None if it
    is nothing we made."""
    if not isinstance(stripe_id, str) or not stripe_id:
        return None
    async with db.session() as s:
        return (await s.execute(select(StripeRef.local_id).where(
            StripeRef.mode == mode, StripeRef.kind == kind,
            StripeRef.stripe_id == stripe_id[:128]))).scalar_one_or_none()


async def remember(mode: str, kind: str, stripe_id: str, local_id: Any = "",
                   detail: dict[str, Any] | None = None) -> None:
    """Keep (or replace) what `kind`/`local_id` is called in `mode`."""
    if mode not in MODES:
        raise ValueError("mode is test or live")
    async with db.session() as s:
        row = (await s.execute(select(StripeRef).where(
            StripeRef.mode == mode, StripeRef.kind == kind,
            StripeRef.local_id == str(local_id)).with_for_update())).scalar_one_or_none()
        if row is None:
            s.add(StripeRef(mode=mode, kind=kind, local_id=str(local_id),
                            stripe_id=stripe_id, detail=detail))
        else:
            row.stripe_id, row.detail, row.updated_at = stripe_id, detail, _utcnow()


async def forget(mode: str, kind: str, local_id: Any = "") -> None:
    async with db.session() as s:
        await s.execute(delete(StripeRef).where(
            StripeRef.mode == mode, StripeRef.kind == kind,
            StripeRef.local_id == str(local_id)))


async def _business(mode: str) -> int:
    """How many things here were made at Stripe in this mode's account."""
    async with db.session() as s:
        rows = (await s.execute(select(StripeRef.kind).where(
            StripeRef.mode == mode, StripeRef.kind.notin_(_ONE_PER_MODE)))).scalars().all()
    return len(rows)


# --- the owner's screen -------------------------------------------------------------


async def state() -> dict[str, Any]:
    """What is connected, per mode, as last read. Asks Stripe nothing and
    holds no secret: whether a key is there, never the key."""
    modes = []
    for mode in MODES:
        account = await ref(mode, "account")
        endpoint = await ref(mode, "webhook_endpoint")
        tax = await ref(mode, "tax")
        key_at = await vault.set_at(f"stripe.secret.{mode}")
        if account is not None:
            # Read with the key that was in place THEN. If the key has been
            # replaced or taken away since, this may be about another one.
            detail = dict(account["detail"])
            stale = detail.pop("key_at", None) != key_at
            account = {"id": account["stripe_id"], **detail, "stale": stale}
        modes.append({
            "mode": mode,
            "key": await vault.has(f"stripe.secret.{mode}"),
            "notice_secret": await vault.has(f"stripe.webhook.{mode}"),
            "address": hook_url(mode),
            "account": account,
            "endpoint": None if endpoint is None else {
                "id": endpoint["stripe_id"], **endpoint["detail"]},
            # How Stripe Tax is set up there, as last read (app/taxes.py).
            "tax": None if tax is None else tax["detail"]})
    return {"modes": modes, "version": stripeapi.VERSION, "kinds": len(EVENTS)}


# --- connecting -----------------------------------------------------------------------


def _account_view(account: dict[str, Any]) -> dict[str, Any]:
    profile = account.get("business_profile") if isinstance(
        account.get("business_profile"), dict) else {}
    settings = account.get("settings") if isinstance(account.get("settings"), dict) else {}
    dashboard = settings.get("dashboard") if isinstance(settings.get("dashboard"), dict) else {}
    name = str(dashboard.get("display_name") or profile.get("name") or "")[:120]
    return {"name": name, "country": str(account.get("country") or "")[:2],
            "currency": str(account.get("default_currency") or "")[:3],
            "charges": bool(account.get("charges_enabled")),
            "details": bool(account.get("details_submitted")),
            "checked_at": time.time()}


async def check(mode: str) -> dict[str, Any]:
    """Ask Stripe whose key this is and keep the answer. Returns
    {"account": {...} | None, "note": "..."}; raises StripeError when Stripe
    cannot be asked or does not accept the key, LinkError when the key is
    another account's than the one business was done in."""
    key_at = await vault.set_at(f"stripe.secret.{mode}")
    try:
        account = await stripeapi.get(mode, "/v1/account")
    except stripeapi.StripeError as e:
        if e.kind != "forbidden":
            raise
        # A restricted key that may not read the account can still take
        # payments. Say so, and go on without the account's details.
        return {"account": None,
                "note": "This key may not read the account's own details, so they are "
                        "not shown. " + str(e)}
    acct = str(account.get("id") or "")
    if not acct:
        raise stripeapi.StripeError("Stripe did not say which account this is.",
                                    kind="stripe_down")
    known = await ref(mode, "account")
    if known is not None and known["stripe_id"] != acct:
        made = await _business(mode)
        if made:
            raise LinkError(
                f"This key belongs to another Stripe account than the one {made} "
                f"thing{'s' if made != 1 else ''} here were made in ({mode} mode). "
                "Put the earlier account's key back.", 409, "other_account")
        # Nothing was made yet: the new account simply takes over, and the
        # old one's notice address is no longer ours to know about.
        await forget(mode, "webhook_endpoint")
    view = _account_view(account)
    await remember(mode, "account", acct, detail={**view, "key_at": key_at})
    note = ""
    from app import taxes
    try:
        tax = await taxes.read(mode)
    except stripeapi.StripeError as e:
        note = f"Stripe Tax's settings could not be read just now ({e.kind}); they are " \
               "read again within a day."
    else:
        if tax.get("error") == "forbidden":
            note = "This key may not read Stripe Tax's settings."
    return {"account": {"id": acct, **view, "stale": False}, "note": note}


def _wanted(mode: str, url: str) -> dict[str, Any]:
    return {"url": url, "enabled_events": list(EVENTS), "api_version": stripeapi.VERSION,
            "description": "BlessForge payment notices", "metadata": {"made_by": MARK}}


def _matches(found: dict[str, Any], url: str) -> str:
    """"same", "events" (only the list of kinds differs) or "other"."""
    if found.get("url") != url or found.get("api_version") != stripeapi.VERSION \
            or found.get("status") != "enabled":
        return "other"
    events = found.get("enabled_events")
    return "same" if isinstance(events, list) and set(events) == set(EVENTS) else "events"


async def _register(mode: str, *, by: int | None) -> dict[str, Any]:
    """Make sure exactly one notice address of ours exists at Stripe for
    this mode, as it should be, with its signing secret in the vault."""
    url = hook_url(mode)
    if url is None:
        return {"ok": False, "why": "no_address",
                "detail": "The console has no address of its own (BLESSFORGE_HOSTS), so "
                          "there is nowhere for Stripe to send notices."}
    have_secret = await vault.has(f"stripe.webhook.{mode}")
    known = await ref(mode, "webhook_endpoint")
    found = None
    if known is not None:
        try:
            found = await stripeapi.get(
                mode, "/v1/webhook_endpoints/" + stripeapi.ident(known["stripe_id"]))
        except stripeapi.StripeError as e:
            if not (e.kind == "invalid" and e.status == 404):
                raise
            await forget(mode, "webhook_endpoint")       # deleted at Stripe's end
    if found is not None and have_secret:
        how = _matches(found, url)
        if how == "same":
            if known is not None and known["detail"].get("kinds") != len(EVENTS):
                # Right at Stripe already (brought up to date there by hand):
                # only our note of it was behind.
                await remember(mode, "webhook_endpoint", found["id"],
                               detail={**_endpoint_view(url), "registered_at":
                                       known["detail"].get("registered_at") or time.time()})
            return {"ok": True, "did": "kept", "id": found["id"], "url": url}
        if how == "events":
            # Only the list of kinds moved on (a newer BlessForge): the
            # address and its secret stay, the list is brought up to date.
            kinds = hashlib.sha256(",".join(sorted(EVENTS)).encode()).hexdigest()[:16]
            await stripeapi.post(
                mode, "/v1/webhook_endpoints/" + stripeapi.ident(found["id"]),
                {"enabled_events": list(EVENTS)}, once=f"bf-hook-{found['id']}-{kinds}")
            await remember(mode, "webhook_endpoint", found["id"], detail=_endpoint_view(url))
            return {"ok": True, "did": "updated", "id": found["id"], "url": url}

    # A new one. First note what of ours is already there (an earlier
    # address, or one left by an attempt that was cut short), to take away
    # once the new one stands: two would each be sent every notice, and the
    # older one's secret is not the one in the vault.
    stale = [e["id"] async for e in stripeapi.each(mode, "/v1/webhook_endpoints")
             if isinstance(e.get("metadata"), dict) and e["metadata"].get("made_by") == MARK]
    try:
        made = await stripeapi.post(mode, "/v1/webhook_endpoints", _wanted(mode, url),
                                    once=f"bf-hook-{mode}-{secrets.token_hex(12)}")
    except stripeapi.StripeError as e:
        if e.kind == "invalid":
            # Stripe will not send to this address (not HTTPS, not on the
            # internet). Nothing was changed.
            return {"ok": False, "why": "refused", "detail": str(e)}
        raise
    secret = made.get("secret")
    if not isinstance(secret, str) or not made.get("id"):
        raise stripeapi.StripeError("Stripe made the notice address but did not give its "
                                    "signing secret.", kind="stripe_down", unknown=True)
    try:
        await vault.put(f"stripe.webhook.{mode}", secret, by=by)
    except vault.VaultError as e:
        raise LinkError(f"The signing secret could not be stored: {e}", 500, "vault") from None
    await remember(mode, "webhook_endpoint", made["id"], detail=_endpoint_view(url))
    left = []
    for old in stale:
        if old == made["id"]:
            continue
        try:
            await stripeapi.delete(mode, "/v1/webhook_endpoints/" + stripeapi.ident(old))
        except stripeapi.StripeError:
            left.append(old)        # harmless: its notices fail their signature
    out = {"ok": True, "did": "replaced" if stale else "registered", "id": made["id"],
           "url": url}
    if left:
        out["left"] = left
    return out


def _endpoint_view(url: str) -> dict[str, Any]:
    return {"url": url, "version": stripeapi.VERSION, "kinds": len(EVENTS),
            "registered_at": time.time()}


async def connect(mode: str, *, by: int | None) -> dict[str, Any]:
    """Read the account behind this mode's key, then put the notice address
    in order. Returns {"account", "note", "endpoint", "state"}.

    Raises StripeError (Stripe could not be asked, or refused the key) or
    LinkError (the key is another account's). Safe to run again at any
    time: a connection that is already right is left exactly as it is.
    """
    if mode not in MODES:
        raise LinkError("Stripe has a test mode and a live mode.", 404, "mode")
    # One at a time per mode: two running side by side could each register
    # an address, and only one of the two secrets would be the one kept.
    async with _connecting.setdefault(mode, asyncio.Lock()):
        got = await check(mode)
        endpoint = await _register(mode, by=by)
    return {**got, "endpoint": endpoint, "state": await state()}
