"""Talking to Stripe: one small client, and the check on what Stripe sends back.

BlessForge asks Stripe for a handful of things (who a key belongs to, a
payment page for one order, a refund) and is told the rest by signed
notices. This module is both ends of that and nothing else: it knows how to
ask and how to tell a real notice from a forged one. What is asked FOR, and
what a notice then changes, is the business of the modules that call it.

The rules it keeps, so no caller has to remember them:

  * Every request names its mode, test or live, and is sent with that
    mode's key and no other. A key is read from the vault for the length of
    one call (app/vault.py) and is never logged, returned or put in an
    error. An answer marked as the other mode is refused, not used.
  * Every request carries one fixed API version. Stripe changes what its
    answers look like between versions; pinning it means such a change
    arrives here when it has been tested here, not on Stripe's timetable.
  * A request that makes or changes something (a POST) must come with a
    once-only key, and is retried only with that same key. A connection can
    drop after Stripe has acted and before we hear: without the key, trying
    again could charge somebody twice.
  * Only what is safe to try again is tried again: a dropped connection, a
    busy Stripe, "another request with this key is still running". A refusal
    (a wrong parameter, a declined card, a key without the permission) is
    final and is raised as it is.

Nothing here is Stripe's own library. It is the dozen or so calls
BlessForge makes, over the HTTP client the app already uses.
https://docs.stripe.com/api  https://docs.stripe.com/error-low-level
https://docs.stripe.com/webhooks#verify-manually
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import random
import re
import time
from typing import Any, AsyncIterator

import httpx

from app import vault

log = logging.getLogger("blessforge.stripe")

API = "https://api.stripe.com"
# The version every request is made in and every notice is asked to be
# written in. Raised on purpose, with the test suite and a run against
# Stripe's test mode, never by Stripe moving the account's default.
VERSION = "2026-11-18.endive"
MODES = ("test", "live")

TIMEOUT = 20.0                  # seconds for one try, connecting and answering
TRIES = 3                       # the first, and two more
TOLERANCE = 300                 # seconds a notice's signature stays good

# What a key for each mode starts with. The vault refuses a key in the wrong
# slot when it is saved; this is the same check made again at the moment of
# use, because the cost of being wrong is real money in a test or the reverse.
_KEY_STARTS = {"test": ("sk_test_", "rk_test_"), "live": ("sk_live_", "rk_live_")}

# For tests: what to send requests through in place of the network, and how
# to wait between tries.
transport: httpx.AsyncBaseTransport | None = None
sleep = asyncio.sleep

_SECRET = re.compile(r"\b(?:sk|rk|pk|whsec)_[A-Za-z0-9_*.]+")
_ID = re.compile(r"[A-Za-z0-9_]{1,128}")


class StripeError(Exception):
    """Stripe said no, or could not be asked.

    `kind` is what a caller branches on:
      no_key       no usable key is saved for this mode
      wrong_mode   a key or an answer belongs to the other mode
      key_refused  Stripe does not accept the key (401)
      forbidden    the key lacks a permission (403)
      invalid      the request was refused as it stands (400, 404)
      failed       it was understood and did not go through (402)
      conflict     it collides with another request (409)
      busy         too many requests (429)
      stripe_down  Stripe failed (5xx) or answered something unreadable
      unreachable  no answer came (the network, a timeout)

    `unknown` is True when something may have been done at Stripe although
    no answer says so: the same request, with the same once-only key, is
    the only safe way to find out.

    The text is Stripe's own sentence with anything shaped like a key taken
    out. It is for the owner and the log, never for a customer.
    """

    def __init__(self, message: str, *, kind: str, status: int = 0, code: str = "",
                 param: str = "", request_id: str = "", unknown: bool = False):
        super().__init__(scrub(message))
        self.kind = kind
        self.status = status
        self.code = code
        self.param = param
        self.request_id = request_id
        self.unknown = unknown


def scrub(text: Any) -> str:
    """`text` with anything that looks like a key replaced, cut to a length
    a log line can hold."""
    return _SECRET.sub("(a key)", str(text or ""))[:300]


def ident(value: Any) -> str:
    """A Stripe id that is safe to put in a path, or ValueError. An id is
    letters, digits and underscores; anything else is not one."""
    text = str(value or "")
    if not _ID.fullmatch(text):
        raise ValueError("that is not a Stripe id")
    return text


# --- asking -----------------------------------------------------------------------


def encode(params: dict[str, Any] | None) -> list[tuple[str, str]]:
    """Stripe's form encoding: {"a": {"b": [1, 2]}} is a[b][0]=1&a[b][1]=2.
    True and False are the words; None is left out (send "" to clear)."""
    out: list[tuple[str, str]] = []

    def walk(prefix: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                walk(f"{prefix}[{k}]" if prefix else str(k), v)
        elif isinstance(value, (list, tuple)):
            for i, v in enumerate(value):
                walk(f"{prefix}[{i}]", v)
        elif isinstance(value, bool):
            out.append((prefix, "true" if value else "false"))
        else:
            out.append((prefix, str(value)))

    walk("", params or {})
    return out


def _kind(status: int) -> str:
    return {400: "invalid", 404: "invalid", 401: "key_refused", 403: "forbidden",
            402: "failed", 409: "conflict", 429: "busy"}.get(
                status, "stripe_down" if status >= 500 else "invalid")


def _again(method: str, status: int, header: str) -> bool:
    """Whether a refused request is worth sending again as it is."""
    if header in ("true", "false"):         # Stripe's own word, when it gives one
        return header == "true"
    if status in (409, 429):
        return True
    if method == "POST":
        # A 500 to a POST with a once-only key is kept by Stripe and handed
        # back again for that key: asking again learns nothing.
        return status in (502, 503, 504)
    return status >= 500


def _pause(attempt: int, header: str) -> float:
    try:
        told = float(header)
    except (TypeError, ValueError):
        told = 0.0
    return min(5.0, max(told, 0.5 * (2 ** attempt))) + random.uniform(0, 0.25)


async def _key(mode: str) -> str:
    if mode not in MODES:
        raise ValueError("mode is test or live")
    # Named in full, not built from `mode`: the keys page says which keys
    # are at work by finding exactly these words (dev/tools/test_site.py).
    secret = await (vault.use("stripe.secret.live") if mode == "live"
                    else vault.use("stripe.secret.test"))
    if secret is None:
        raise StripeError(f"No Stripe secret key is saved for {mode} mode.",
                          kind="no_key", status=409)
    if not secret.startswith(_KEY_STARTS[mode]):
        raise StripeError(f"The key saved for {mode} mode is not a {mode} key.",
                          kind="wrong_mode", status=409)
    return secret


async def call(mode: str, method: str, path: str, params: dict[str, Any] | None = None, *,
               once: str | None = None, timeout: float = TIMEOUT) -> dict[str, Any]:
    """One request to Stripe in `mode`; the answer as a dict, or StripeError.

    `once` is the once-only key and is required for a POST: make it from
    the thing being done (an order's number and the step), not at random,
    so a second attempt after a crash is recognised as the same request.
    """
    method = method.upper()
    if method not in ("GET", "POST", "DELETE"):
        raise ValueError("GET, POST or DELETE")
    if not path.startswith("/v1/") or ".." in path or "?" in path or "#" in path:
        raise ValueError("a path under /v1/, with its query given as params")
    if method == "POST" and not once:
        raise ValueError("a POST to Stripe needs a once-only key")
    secret = await _key(mode)
    headers = {"Authorization": f"Bearer {secret}", "Stripe-Version": VERSION}
    if method == "POST":
        headers["Idempotency-Key"] = str(once)[:255]
    pairs = encode(params)
    started = time.monotonic()
    last: StripeError | None = None
    told_to_wait = ""
    async with httpx.AsyncClient(base_url=API, transport=transport, timeout=timeout,
                                 follow_redirects=False) as client:
        for attempt in range(TRIES):
            if attempt:
                await sleep(_pause(attempt - 1, told_to_wait))
                told_to_wait = ""
            try:
                if method == "POST":
                    resp = await client.post(path, data=dict_pairs(pairs), headers=headers)
                else:
                    resp = await client.request(method, path, params=pairs, headers=headers)
            except httpx.HTTPError as e:
                # Nothing came back. For a POST that may still have happened.
                last = StripeError(f"Stripe could not be reached ({type(e).__name__}).",
                                   kind="unreachable", unknown=method == "POST")
                continue
            request_id = resp.headers.get("request-id", "")
            try:
                body = resp.json()
            except ValueError:
                body = None
            if 200 <= resp.status_code < 300 and isinstance(body, dict):
                live = body.get("livemode")
                if isinstance(live, bool) and live != (mode == "live"):
                    raise StripeError(
                        f"Stripe answered a {mode} request with something from its other "
                        "mode. It was not used.", kind="wrong_mode", status=resp.status_code,
                        request_id=request_id)
                log.info("stripe %s %s %s -> %d in %dms (%s)%s", mode, method, path,
                         resp.status_code, (time.monotonic() - started) * 1000, request_id,
                         " replayed" if resp.headers.get("idempotent-replayed") == "true"
                         else "")
                return body
            err = body.get("error") if isinstance(body, dict) else None
            err = err if isinstance(err, dict) else {}
            status = resp.status_code
            unreadable = not err
            last = StripeError(
                str(err.get("message") or f"Stripe answered {status} with nothing readable."),
                kind="stripe_down" if unreadable and status < 400 else _kind(status),
                status=status, code=str(err.get("code") or ""),
                param=str(err.get("param") or ""), request_id=request_id,
                unknown=method == "POST" and (status >= 500 or unreadable))
            told_to_wait = resp.headers.get("retry-after", "")
            if not _again(method, status, resp.headers.get("stripe-should-retry", "")):
                break
    assert last is not None
    log.warning("stripe %s %s %s failed: %s %s (%s) %s", mode, method, path, last.kind,
                last.status or "", last.request_id, last)
    raise last


def dict_pairs(pairs: list[tuple[str, str]]) -> dict[str, str]:
    """The pairs as httpx wants a form body. Keys are unique by construction
    (a list is spelled out with its positions), so nothing is lost."""
    return dict(pairs)


async def get(mode: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return await call(mode, "GET", path, params)


async def post(mode: str, path: str, params: dict[str, Any] | None = None, *,
               once: str) -> dict[str, Any]:
    return await call(mode, "POST", path, params, once=once)


async def delete(mode: str, path: str) -> dict[str, Any]:
    return await call(mode, "DELETE", path)


async def each(mode: str, path: str, params: dict[str, Any] | None = None, *,
               most: int = 1000) -> AsyncIterator[dict[str, Any]]:
    """Every item of one of Stripe's lists, page by page, up to `most`."""
    asked = dict(params or {})
    asked.setdefault("limit", 100)
    seen = 0
    while True:
        page = await get(mode, path, asked)
        items = page.get("data") if isinstance(page.get("data"), list) else []
        for item in items:
            if isinstance(item, dict):
                yield item
                seen += 1
                if seen >= most:
                    return
        if not page.get("has_more") or not items or not isinstance(items[-1], dict) \
                or not items[-1].get("id"):
            return
        asked["starting_after"] = items[-1]["id"]


# --- being told ---------------------------------------------------------------------


class BadSignature(Exception):
    """A notice that cannot be shown to be Stripe's. `reason` is for the log
    (missing, malformed, mismatch, old); the sender is told nothing."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def signature(payload: bytes, secret: str, stamp: int) -> str:
    """What Stripe's signature of `payload` at `stamp` is, in hex."""
    return hmac.new(secret.encode(), str(int(stamp)).encode() + b"." + payload,
                    hashlib.sha256).hexdigest()


def verify(payload: bytes, header: Any, secret: str, *, now: float | None = None,
           tolerance: int = TOLERANCE) -> int:
    """Check a notice's Stripe-Signature header against the exact bytes that
    arrived. Returns the time it was signed, or raises BadSignature.

    The header is `t=<seconds>,v1=<hex>[,v1=<hex>...]`: the signature is an
    HMAC-SHA256, keyed with the endpoint's signing secret, of the timestamp,
    a dot and the body. There can be more than one v1 while a secret is
    being replaced; any one matching is enough. A signature older (or
    newer) than `tolerance` is refused even if it is right, so a notice
    somebody recorded cannot be played back later.

    Stripe adds other entries as it pleases (`v0` on test notices, and
    `secret`, `destination` and `payload` to help with debugging). None of
    them is signed, so none of them is read: only `t` and `v1` count.
    """
    if not isinstance(header, str) or not header or len(header) > 2048:
        raise BadSignature("missing")
    stamp: int | None = None
    given: list[str] = []
    for part in header.split(","):
        name, _, value = part.strip().partition("=")
        if name == "t":
            # Plain digits only: "²" and "٣" are digits to isdigit(), and the
            # first is not a number to int().
            if stamp is not None or not (value.isascii() and value.isdigit()) \
                    or len(value) > 12:
                raise BadSignature("malformed")
            stamp = int(value)
        elif name == "v1":
            given.append(value)
    if stamp is None or not given:
        raise BadSignature("malformed")
    # Compared as bytes: a header can carry any character, and comparing
    # text that is not plain ASCII is an error rather than a "no".
    expected = signature(payload, secret, stamp).encode()
    matched = False
    for value in given:                      # every one is compared: no early way out
        matched |= hmac.compare_digest(expected, value.encode("utf-8", "replace"))
    if not matched:
        raise BadSignature("mismatch")
    clock = time.time() if now is None else now
    if abs(clock - stamp) > tolerance:
        raise BadSignature("old")
    return stamp


def parse(payload: bytes) -> dict[str, Any]:
    """A notice's body as a dict, or ValueError. Only called after `verify`."""
    try:
        event = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        raise ValueError("not JSON") from None
    if not isinstance(event, dict) or event.get("object") != "event" \
            or not isinstance(event.get("id"), str) or not isinstance(event.get("type"), str):
        raise ValueError("not an event")
    return event
