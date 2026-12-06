"""A stand-in for Stripe, for tests: it answers the calls BlessForge makes.

The suites must run with no network and no keys, and must be able to make
Stripe misbehave on purpose (drop a connection, answer 503 twice, deliver a
notice three times). So this is a small model of the parts of Stripe's API
that app/stripeapi.py is used for, behind the same HTTP that the real one
speaks: requests go through `httpx.MockTransport`, so the client under test
does everything it really does (headers, form encoding, retries).

What it models, as Stripe documents it:

  * two worlds, test and live, chosen by the key; nothing is shared;
  * keys: a secret key can do everything, a restricted key only what it was
    given (`FakeStripe.restrict`), an unknown key is a 401;
  * once-only keys on POST: the same key and body is answered with the first
    answer again (`Idempotent-Replayed: true`), the same key with another
    body is refused;
  * the error body: {"error": {"type", "code", "message", "param"}};
  * notices: built in the pinned API version of the endpoint, signed with
    its secret, exactly as app/stripeapi.verify expects them.

It is NOT Stripe. A behaviour is only here because a document of Stripe's
says so; where one is modelled from memory the comment says so, and the run
against Stripe's real test mode (the step's close-out) is what settles it.

    fake = FakeStripe()
    stripeapi.transport = fake.transport
    fake.account("sk_test_...", name="A shop")      # a key that works
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Callable
from urllib.parse import parse_qsl

import httpx


def _nest(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """a[b][0]=x back into {"a": {"b": ["x"]}}."""
    root: dict[str, Any] = {}
    for key, value in pairs:
        parts = [key.split("[", 1)[0]] + [p.rstrip("]") for p in key.split("[")[1:]]
        node: Any = root
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            if last:
                node[part] = value
            else:
                node = node.setdefault(part, {})

    def lists(node: Any) -> Any:
        if not isinstance(node, dict):
            return node
        out = {k: lists(v) for k, v in node.items()}
        keys = list(out)
        if keys and all(k.isdigit() for k in keys):
            return [out[k] for k in sorted(keys, key=int)]
        if keys == [""]:                    # a[]=x
            return [out[""]]
        return out

    return lists(root)


class _World:
    """Everything one account has in one mode."""

    def __init__(self, live: bool):
        self.live = live
        self.account: dict[str, Any] = {}
        self.endpoints: dict[str, dict[str, Any]] = {}
        self.secrets: dict[str, str] = {}            # endpoint id -> signing secret
        self.replays: dict[str, tuple[str, int, dict[str, Any]]] = {}
        self.events: list[dict[str, Any]] = []


class FakeStripe:
    def __init__(self) -> None:
        self.worlds = {"test": _World(False), "live": _World(True)}
        self.keys: dict[str, str] = {}               # key -> mode
        self.allowed: dict[str, set[str]] = {}       # restricted key -> permissions
        self.requests: list[dict[str, Any]] = []     # what was asked, oldest first
        self._script: list[Callable[[httpx.Request], httpx.Response | None]] = []
        self.transport = httpx.MockTransport(self._handle)
        self.clock: Callable[[], float] = time.time
        # Take an address that is not on the internet (a suite that runs the
        # app under made-up names and is not about this refusal).
        self.any_address = False

    # --- setting the stage ----------------------------------------------------------

    def account(self, key: str, *, name: str = "A test shop", country: str = "NL",
                charges: bool = True, currency: str = "eur") -> str:
        """Make `key` a working key. Returns the account's id."""
        mode = "live" if "_live_" in key else "test"
        world = self.worlds[mode]
        if not world.account:
            world.account = {
                "id": "acct_" + secrets.token_hex(8), "object": "account",
                "country": country, "default_currency": currency,
                "charges_enabled": charges, "details_submitted": charges,
                "payouts_enabled": charges,
                "settings": {"dashboard": {"display_name": name}},
                "business_profile": {"name": name}}
        self.keys[key] = mode
        return world.account["id"]

    def restrict(self, key: str, *permissions: str) -> None:
        """Make `key` a restricted key that may only do these (e.g.
        "account:read", "webhook_endpoints:write")."""
        self.allowed[key] = set(permissions)

    def fail(self, status: int, *, times: int = 1, headers: dict[str, str] | None = None,
             message: str = "Something went wrong at Stripe.", code: str = "",
             only: str = "", method: str = "") -> None:
        """Answer the next `times` requests (to paths containing `only`, of
        this `method`) with an error instead of doing them."""
        left = [times]

        def step(request: httpx.Request) -> httpx.Response | None:
            if (only and only not in request.url.path) or \
                    (method and request.method != method):
                return None
            if left[0] <= 0:
                return None
            left[0] -= 1
            return self._error(status, message, code=code, headers=headers)
        self._script.append(step)

    def drop(self, *, times: int = 1, after: bool = False, only: str = "",
             method: str = "") -> None:
        """Lose the connection on the next `times` requests. With `after`,
        Stripe DOES the request first and the answer is what gets lost."""
        left = [times]

        def step(request: httpx.Request) -> httpx.Response | None:
            if (only and only not in request.url.path) or \
                    (method and request.method != method):
                return None
            if left[0] <= 0:
                return None
            left[0] -= 1
            if after:
                self._route(request, self._who(request))
            raise httpx.ConnectError("the connection was lost", request=request)
        self._script.append(step)

    def garble(self, *, times: int = 1) -> None:
        """Answer with something that is not JSON."""
        left = [times]

        def step(request: httpx.Request) -> httpx.Response | None:
            if left[0] <= 0:
                return None
            left[0] -= 1
            return httpx.Response(502, text="<html>Bad gateway</html>")
        self._script.append(step)

    # --- notices --------------------------------------------------------------------

    def event(self, mode: str, kind: str, obj: dict[str, Any], *, event_id: str | None = None,
              created: float | None = None, delivered: bool = False) -> dict[str, Any]:
        """An event as Stripe would build it for this account and mode. It
        counts as not yet delivered (`pending_webhooks` 1) unless said."""
        world = self.worlds[mode]
        version = next((e.get("api_version") for e in world.endpoints.values()
                        if e.get("api_version")), None) or "2026-11-18.endive"
        event = {"id": event_id or "evt_" + secrets.token_hex(12), "object": "event",
                 "api_version": version, "created": int(created or self.clock()),
                 "data": {"object": obj}, "livemode": world.live,
                 "pending_webhooks": 0 if delivered else 1,
                 "request": {"id": None, "idempotency_key": None}, "type": kind}
        world.events.append(event)
        return event

    def signed(self, mode: str, event: dict[str, Any], *, secret: str | None = None,
               at: float | None = None) -> tuple[bytes, str]:
        """(body, Stripe-Signature header) for delivering `event` to this
        mode's endpoint, signed as Stripe signs."""
        world = self.worlds[mode]
        if secret is None:
            if not world.secrets:
                raise AssertionError("no endpoint is registered in this mode")
            secret = list(world.secrets.values())[-1]
        body = json.dumps(event, separators=(",", ":")).encode()
        stamp = int(at if at is not None else self.clock())
        mac = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256)
        return body, f"t={stamp},v1={mac.hexdigest()}"

    # --- answering ------------------------------------------------------------------

    def _error(self, status: int, message: str, *, code: str = "", param: str = "",
               kind: str = "", headers: dict[str, str] | None = None) -> httpx.Response:
        kind = kind or ("api_error" if status >= 500 else "invalid_request_error")
        error: dict[str, Any] = {"type": kind, "message": message}
        if code:
            error["code"] = code
        if param:
            error["param"] = param
        out = {"request-id": "req_" + secrets.token_hex(7)}
        out.update(headers or {})
        return httpx.Response(status, json={"error": error}, headers=out)

    def _who(self, request: httpx.Request) -> tuple[str, str]:
        auth = request.headers.get("authorization", "")
        key = auth[7:] if auth.startswith("Bearer ") else ""
        return key, self.keys.get(key, "")

    def _may(self, key: str, permission: str) -> httpx.Response | None:
        if key in self.allowed and permission not in self.allowed[key]:
            # The wording follows Stripe's permission errors, which name the
            # key (masked) and the permission that would have let it through.
            masked = key[:8] + "*" * 8 + key[-4:]
            name = "rak_" + permission.replace(":", "_")
            return self._error(
                403, f"The provided key '{masked}' does not have the required permissions "
                     f"for this endpoint on account '{self.worlds[self.keys[key]].account['id']}'. "
                     f"Having the '{name}' permission would allow this request to continue.",
                code="", kind="invalid_request_error")
        return None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        key, mode = self._who(request)
        body = request.content.decode() if request.content else ""
        asked = _nest(parse_qsl(body, keep_blank_values=True)) if request.method == "POST" \
            else _nest(parse_qsl(request.url.query.decode(), keep_blank_values=True))
        self.requests.append({
            "method": request.method, "path": request.url.path, "params": asked,
            "key": key, "mode": mode, "version": request.headers.get("stripe-version"),
            "once": request.headers.get("idempotency-key")})
        for step in list(self._script):
            answer = step(request)
            if answer is not None:
                return answer
        if not mode:
            return self._error(401, f"Invalid API Key provided: {key[:8]}{'*' * 12}",
                               kind="invalid_request_error")
        return self._route(request, (key, mode))

    def _route(self, request: httpx.Request, who: tuple[str, str]) -> httpx.Response:
        key, mode = who
        world = self.worlds[mode]
        method, path = request.method, request.url.path
        body = request.content.decode() if request.content else ""
        asked = _nest(parse_qsl(body, keep_blank_values=True)) if method == "POST" \
            else _nest(parse_qsl(request.url.query.decode(), keep_blank_values=True))

        once = request.headers.get("idempotency-key")
        if method == "POST" and once:
            print_ = hashlib.sha256((path + "\n" + body).encode()).hexdigest()
            kept = world.replays.get(once)
            if kept is not None:
                if kept[0] != print_:
                    return self._error(
                        400, "Keys for idempotent requests can only be used with the same "
                             "parameters they were first used with.",
                        kind="idempotency_error")
                return httpx.Response(kept[1], json=kept[2], headers={
                    "request-id": "req_" + secrets.token_hex(7),
                    "idempotent-replayed": "true"})

        answer = self._do(world, key, method, path, asked)
        if method == "POST" and once and (answer.status_code < 400 or answer.status_code >= 500):
            world.replays[once] = (hashlib.sha256((path + "\n" + body).encode()).hexdigest(),
                                   answer.status_code, json.loads(answer.content))
        return answer

    def _ok(self, obj: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json=obj, headers={
            "request-id": "req_" + secrets.token_hex(7)})

    def _do(self, world: _World, key: str, method: str, path: str,
            asked: dict[str, Any]) -> httpx.Response:
        parts = [p for p in path.split("/") if p][1:]          # after "v1"
        if parts == ["account"] and method == "GET":
            return self._may(key, "account:read") or self._ok(dict(world.account))

        if parts[:1] == ["events"] and method == "GET":
            # https://docs.stripe.com/api/events/list: newest first, thirty
            # days back, `delivery_success=false` for what is still pending
            # or was given up on.
            refused = self._may(key, "events:read")
            if refused:
                return refused
            if len(parts) == 2:
                found = next((e for e in world.events if e["id"] == parts[1]), None)
                if found is None:
                    return self._error(404, f"No such event: '{parts[1]}'",
                                       code="resource_missing", param="id")
                return self._ok(found)
            horizon = self.clock() - 30 * 86400
            rows = [e for e in world.events if e["created"] >= horizon]
            rows.sort(key=lambda e: (e["created"], world.events.index(e)), reverse=True)
            since = asked.get("created") if isinstance(asked.get("created"), dict) else {}
            if "gte" in since:
                rows = [e for e in rows if e["created"] >= int(since["gte"])]
            if "delivery_success" in asked:
                want = asked["delivery_success"] == "true"
                rows = [e for e in rows if (e["pending_webhooks"] == 0) == want]
            if "types" in asked:
                if len(asked["types"]) > 20:
                    return self._error(400, "Too many values for `types`: at most 20.",
                                       param="types")
                rows = [e for e in rows if e["type"] in asked["types"]]
            after = asked.get("starting_after")
            if after:
                at = next((i for i, e in enumerate(rows) if e["id"] == after), None)
                if at is None:
                    return self._error(404, f"No such event: '{after}'",
                                       code="resource_missing", param="starting_after")
                rows = rows[at + 1:]
            limit = max(1, min(int(asked.get("limit", 10)), 100))
            return self._ok({"object": "list", "data": rows[:limit],
                             "has_more": len(rows) > limit, "url": "/v1/events"})

        if parts[:1] == ["webhook_endpoints"]:
            write = method in ("POST", "DELETE")
            refused = self._may(key, "webhook_endpoints:" + ("write" if write else "read"))
            if refused:
                return refused
            if len(parts) == 1 and method == "GET":
                data = [self._endpoint_view(e) for e in world.endpoints.values()]
                return self._ok({"object": "list", "data": data, "has_more": False,
                                 "url": "/v1/webhook_endpoints"})
            if len(parts) == 1 and method == "POST":
                return self._endpoint_create(world, asked)
            if len(parts) == 2:
                found = world.endpoints.get(parts[1])
                if found is None:
                    return self._error(404, f"No such webhook endpoint: '{parts[1]}'",
                                       code="resource_missing", param="id")
                if method == "GET":
                    return self._ok(self._endpoint_view(found))
                if method == "DELETE":
                    del world.endpoints[parts[1]]
                    world.secrets.pop(parts[1], None)
                    return self._ok({"id": parts[1], "object": "webhook_endpoint",
                                     "deleted": True})
                if method == "POST":
                    for name in ("url", "description"):
                        if name in asked:
                            found[name] = asked[name]
                    if "enabled_events" in asked:
                        found["enabled_events"] = list(asked["enabled_events"])
                    if "disabled" in asked:
                        found["status"] = "disabled" if asked["disabled"] == "true" \
                            else "enabled"
                    if isinstance(asked.get("metadata"), dict):
                        found["metadata"].update(asked["metadata"])
                    return self._ok(self._endpoint_view(found))
        return self._error(404, f"Unrecognized request URL ({method}: {path}).",
                           kind="invalid_request_error")

    # A webhook endpoint, as https://docs.stripe.com/api/webhook_endpoints
    # describes one: `secret` is in the answer to the create and nowhere else.

    def _endpoint_view(self, endpoint: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in endpoint.items() if k != "secret"}

    def _endpoint_create(self, world: _World, asked: dict[str, Any]) -> httpx.Response:
        url = str(asked.get("url") or "")
        events = asked.get("enabled_events")
        if not url:
            return self._error(400, "Missing required param: url.", param="url",
                               code="parameter_missing")
        if not isinstance(events, list) or not events:
            return self._error(400, "Missing required param: enabled_events.",
                               param="enabled_events", code="parameter_missing")
        if not url.startswith("https://") and (world.live or not url.startswith("http://")):
            return self._error(400, "Invalid URL: URL must be HTTPS.", param="url",
                               code="url_invalid")
        # From memory, not from a document: Stripe turns down an address that
        # is plainly not on the internet.
        host = url.split("//", 1)[1].split("/", 1)[0].split(":")[0]
        if not self.any_address and (host in ("localhost", "127.0.0.1")
                                     or host.endswith((".local", ".test"))):
            return self._error(400, "Invalid URL: URL must be publicly accessible.",
                               param="url", code="url_invalid")
        if len(world.endpoints) >= 16:
            return self._error(400, "You have reached the maximum of 16 webhook endpoints.",
                               code="webhook_endpoints_limit")
        made = {"id": "we_" + secrets.token_hex(12), "object": "webhook_endpoint",
                "api_version": asked.get("api_version"), "application": None,
                "created": int(self.clock()), "description": asked.get("description"),
                "enabled_events": list(events), "livemode": world.live,
                "metadata": dict(asked.get("metadata") or {}), "status": "enabled",
                "url": url}
        secret = "whsec_" + secrets.token_urlsafe(24).replace("-", "a").replace("_", "b")
        world.endpoints[made["id"]] = made
        world.secrets[made["id"]] = secret
        return self._ok({**made, "secret": secret})
