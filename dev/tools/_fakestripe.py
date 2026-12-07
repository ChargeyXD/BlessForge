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
    its secret, exactly as app/stripeapi.verify expects them;
  * what an order needs (app/orders.py): customers, products, prices,
    coupons, hosted payment pages in subscription mode with their thirty
    minute rule, subscriptions, invoices and credit notes. Nobody types a
    card here: `pay` and `lapse` are what a customer, or the clock, would do
    on Stripe's page;
  * what a subscription's later life needs (app/billing.py): `renew` is the
    end of a term (the payment goes through, fails, or waits for the bank),
    `pays` is the customer paying an invoice on Stripe's page, `gives_up`
    is Stripe's retries running out, `ends` is somebody ending it in the
    dashboard; an invoice says whose it is under `parent`, as the pinned
    API version does, and can be voided;
  * what a plan change needs (app/planchange.py): a subscription's
    discounts (a coupon that runs past the first payment stays on it, and
    takes its amount off each renewal until its `end`); changing its price
    at once with the difference charged (`proration_behavior=always_invoice`
    with `payment_behavior=pending_if_incomplete`: a charge that does not
    go through leaves a `pending_update` and an open invoice, and the
    change happens only when that invoice is paid), or from the next
    renewal (`proration_behavior=none`); and a preview of that charge
    (`/v1/invoices/create_preview`). The difference is worked out as the
    flexible billing mode does: the time left, credited at what was last
    billed for it, and charged at the new price after its discount. Whether
    the next charge goes through is `charges`.
  * what money going back needs (app/refunds.py): each paid invoice has a
    payment (a PaymentIntent and its charge, named after the invoice) that
    `/v1/invoice_payments` finds either way; a credit note with a
    `refund_amount` makes a refund on that payment (`refund_status` says
    what Stripe calls it at first; `refund_settles` later); a refund made
    in the dashboard (`dashboard_refund`); refunds listed per payment or
    charge; a dispute and how it moves (`dispute`, `dispute_moves`), and a
    disputed payment refuses a refund; a card network's early fraud
    warning (`fraud_warning`); and a subscription's paused collection
    (`pause_collection[behavior]=void`: a renewal's invoice is voided at
    once and no invoice notice is sent).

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
        # customers, products, prices, coupons, sessions, subscriptions,
        # invoices, credit_notes, tax_ids, registrations: each {id: object}
        self.things: dict[str, dict[str, dict[str, Any]]] = {}
        # Stripe Tax's settings, as a new account has them: no head office,
        # so not ready (https://docs.stripe.com/tax/settings-api).
        self.tax: dict[str, Any] = {
            "object": "tax.settings", "defaults": {"tax_code": None, "tax_behavior": None},
            "head_office": None, "livemode": live, "status": "pending",
            "status_details": {"pending": {"missing_fields": ["head_office"]}}}

    def of(self, kind: str) -> dict[str, dict[str, Any]]:
        return self.things.setdefault(kind, {})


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
        # What the account's "manage failed payments" setting does with a
        # subscription whose LATEST invoice is voided while it is past due:
        # by default Stripe goes by the most recent invoice, so it is active
        # again. (From Stripe's documentation of subscription statuses; the
        # run against the real test mode settles it.)
        self.void_revives = True
        # What becomes of the next charges a subscription change makes, in
        # order: "ok", "decline" (the card is turned down) or "action" (the
        # bank wants the customer to confirm). Empty: they go through.
        self.charges: list[str] = []
        # Per subscription: what was last billed for a whole term (the
        # credit for time not used is worked out from it), and the change
        # that waits for its invoice to be paid.
        self._billed: dict[str, int] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        # What a refund is called when a credit note makes it: Stripe says
        # "succeeded" for most cards at once, "pending" for slower ways.
        self.refund_status = "succeeded"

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
        if parts[:1] == ["tax"]:
            return self._tax(world, key, method, parts[1:], asked)
        if parts[:1] and parts[0] in self._SHOP:
            return self._shop(world, key, method, parts, asked)
        return self._error(404, f"Unrecognized request URL ({method}: {path}).",
                           kind="invalid_request_error")

    # --- Stripe Tax ------------------------------------------------------------------
    #
    # As https://docs.stripe.com/tax/settings-api and .../registrations-api
    # describe them: the settings are "active" once there is a head office
    # (a preset tax code and behaviour are only needed when a price has
    # none); a registration needs a head office first, is listed with a
    # `status` filter, and is expired by setting `expires_at`.

    def _tax(self, world: _World, key: str, method: str, rest: list[str],
             asked: dict[str, Any]) -> httpx.Response:
        refused = self._may(key, "tax:" + ("write" if method != "GET" else "read"))
        if refused:
            return refused
        if rest == ["settings"] and method == "GET":
            return self._ok(dict(world.tax))
        if rest == ["settings"] and method == "POST":
            head = asked.get("head_office") if isinstance(asked.get("head_office"), dict) \
                else None
            if head is not None:
                country = str((head.get("address") or {}).get("country") or "")
                if len(country) != 2:
                    return self._error(400, "Invalid head_office address.",
                                       param="head_office[address][country]")
                world.tax["head_office"] = {"address": {"country": country}}
            defaults = asked.get("defaults") if isinstance(asked.get("defaults"), dict) else {}
            for name in ("tax_code", "tax_behavior"):
                if name in defaults:
                    world.tax["defaults"][name] = defaults[name]
            self._tax_status(world)
            return self._ok(dict(world.tax))
        regs = world.of("registrations")
        if rest == ["registrations"] and method == "GET":
            now = self.clock()
            for reg in regs.values():
                reg["status"] = self._reg_status(reg, now)
            want = asked.get("status", "all")
            rows = [r for r in regs.values() if want == "all" or r["status"] == want]
            after = asked.get("starting_after")
            if after:
                at = next((i for i, r in enumerate(rows) if r["id"] == after), None)
                rows = rows[at + 1:] if at is not None else []
            limit = max(1, min(int(asked.get("limit", 10)), 100))
            return self._ok({"object": "list", "data": rows[:limit],
                             "has_more": len(rows) > limit, "url": "/v1/tax/registrations"})
        if rest == ["registrations"] and method == "POST":
            if not world.tax["head_office"]:
                return self._error(400, "You must set a head office address before adding "
                                        "a tax registration.", param="country")
            country = str(asked.get("country") or "")
            options = asked.get("country_options") if isinstance(
                asked.get("country_options"), dict) else {}
            if len(country) != 2 or country.lower() not in options:
                return self._error(400, "Missing country_options for the country.",
                                   param="country_options")
            start = asked.get("active_from")
            start = int(self.clock()) if start == "now" else self._whole(start)
            reg = self._made(world, "registrations", "taxreg_", {
                "object": "tax.registration", "country": country,
                "country_options": options, "active_from": start, "expires_at": None,
                "status": "active"})
            reg["status"] = self._reg_status(reg, self.clock())
            return self._ok(reg)
        if len(rest) == 2 and rest[0] == "registrations" and method == "POST":
            reg = regs.get(rest[1])
            if reg is None:
                return self._missing("tax registration", rest[1])
            if "expires_at" in asked:
                end = asked["expires_at"]
                reg["expires_at"] = int(self.clock()) if end == "now" else self._whole(end)
            reg["status"] = self._reg_status(reg, self.clock())
            return self._ok(reg)
        return self._error(404, "Unrecognized request URL.", kind="invalid_request_error")

    @staticmethod
    def _tax_status(world: _World) -> None:
        if world.tax["head_office"]:
            world.tax.update(status="active", status_details={"active": {}})
        else:
            world.tax.update(status="pending",
                             status_details={"pending": {"missing_fields": ["head_office"]}})

    @staticmethod
    def _reg_status(reg: dict[str, Any], now: float) -> str:
        if reg.get("expires_at") is not None and reg["expires_at"] <= now:
            return "expired"
        return "scheduled" if (reg.get("active_from") or 0) > now else "active"

    def tax_ready(self, mode: str, home: str = "NL",
                  registrations: tuple[tuple[str, str], ...] = (("NL", "oss_union"),),
                  *, scheme: str = "") -> dict[str, Any]:
        """Set Stripe Tax up as the owner would in the dashboard: a head office
        in `home` and these registrations (country, type). Returns the notice
        Stripe sends for it (`tax.settings.updated`), not yet delivered."""
        world = self.worlds[mode]
        world.tax["head_office"] = {"address": {"country": home}}
        self._tax_status(world)
        world.of("registrations").clear()
        for country, kind in registrations:
            options: dict[str, Any] = {"type": kind}
            if kind == "standard" and scheme:
                options["standard"] = {"place_of_supply_scheme": scheme}
            self._made(world, "registrations", "taxreg_", {
                "object": "tax.registration", "country": country,
                "country_options": {country.lower(): options},
                "active_from": int(self.clock()) - 60, "expires_at": None,
                "status": "active"})
        return self.event(mode, "tax.settings.updated", dict(world.tax))

    # --- a customer's details, as Stripe's page and dashboard change them -----------

    def customer_changed(self, mode: str, customer: str, *, country: str | None = None,
                         name: str | None = None) -> dict[str, Any]:
        """The customer's billing address or name changed at Stripe (on a
        payment page with customer_update auto, or in the dashboard).
        Returns the `customer.updated` notice, not yet delivered."""
        them = self.worlds[mode].of("customers")[customer]
        if country is not None:
            them["address"] = {"country": country, "line1": "1 Some Street",
                               "postal_code": "1000", "city": "Somewhere"}
        if name is not None:
            them["name"] = name
        return self.event(mode, "customer.updated", dict(them))

    def tax_id(self, mode: str, customer: str, value: str, *, kind: str = "eu_vat",
               status: str = "pending") -> dict[str, Any]:
        """A business tax number added to the customer (typed on the payment
        page). Returns the `customer.tax_id.created` notice."""
        world = self.worlds[mode]
        made = self._made(world, "tax_ids", "txi_", {
            "object": "tax_id", "customer": customer, "type": kind, "value": value,
            "country": value[:2], "verification": {"status": status,
                                                   "verified_address": None,
                                                   "verified_name": None}})
        return self.event(mode, "customer.tax_id.created", dict(made))

    def tax_id_checked(self, mode: str, tax_id: str, status: str) -> dict[str, Any]:
        """Stripe's check of a tax number came back. Returns the
        `customer.tax_id.updated` notice."""
        found = self.worlds[mode].of("tax_ids")[tax_id]
        found["verification"]["status"] = status
        return self.event(mode, "customer.tax_id.updated", dict(found))

    def tax_id_removed(self, mode: str, tax_id: str) -> dict[str, Any]:
        found = self.worlds[mode].of("tax_ids").pop(tax_id)
        return self.event(mode, "customer.tax_id.deleted", {**found, "deleted": True})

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

    # --- what an order needs ------------------------------------------------------------
    #
    # Checked against Stripe's API reference (version 2026-11-18.endive) on
    # 2026-12-06, parameter by parameter, for what BlessForge sends:
    #   checkout/sessions create: `expires_at` "can be anywhere from 30 minutes
    #     to 24 hours after Checkout Session creation"; `discounts`: "only up
    #     to one may be specified"; `allowed_payment_method_types`;
    #     `customer_update` "can only be provided when `customer` is provided";
    #     a session's `url` is "only present when the session is active".
    #   coupons create: `duration` once | repeating (with `duration_in_months`)
    #     | forever.
    #   subscriptions: the paid-until date is on `items.data[].current_period_end`.
    #   credit_notes create: `invoice`, `amount`, `refund_amount`, `reason`, `memo`.
    # Modelled FROM MEMORY, to be settled by the run against real test mode:
    #   only an open page can be expired; `allow_promotion_codes` is refused
    #   together with `discounts`; with an existing customer, collecting a tax
    #   number needs `customer_update[name]=auto` and working tax out needs
    #   `customer_update[address]=auto`; a coupon's name holds 40 characters;
    #   cancelling a subscription that is already cancelled is a 404.

    #
    # And for the billing pages (app/billing.py), from the same documents:
    #   a subscription made in the pinned API version is in "flexible"
    #   billing mode and is set to end with `cancel_at` (a time, or
    #   `min_period_end`, which Stripe turns into one at once; "" takes it
    #   away); `cancel_at_period_end` is the older way and the two cannot be
    #   sent together; a cancelled subscription cannot be changed; when it
    #   ends it says why in `cancellation_details.reason`;
    #   a subscription made by the payment page is paid with that page's
    #   card (its own `default_payment_method`), and the portal's "update
    #   payment method" sets the CUSTOMER's `invoice_settings` default;
    #   portal configurations need `features`; a portal session needs a
    #   customer and answers with a short-lived https `url`.

    _SHOP = ("customers", "products", "prices", "coupons", "checkout", "subscriptions",
             "invoices", "credit_notes", "payment_methods", "billing_portal", "refunds",
             "invoice_payments", "disputes", "radar", "charges")
    METHODS = ("card", "link", "ideal", "sepa_debit", "bancontact", "paypal")

    def _made(self, world: _World, kind: str, prefix: str, obj: dict[str, Any]
              ) -> dict[str, Any]:
        obj = {"id": prefix + secrets.token_hex(12), "object": obj.pop("object"),
               "created": int(self.clock()), "livemode": world.live, **obj}
        world.of(kind)[obj["id"]] = obj
        return obj

    def _missing(self, what: str, ident: str, param: str = "id") -> httpx.Response:
        return self._error(404, f"No such {what}: '{ident}'", code="resource_missing",
                           param=param)

    @staticmethod
    def _whole(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _shop(self, world: _World, key: str, method: str, parts: list[str],
              asked: dict[str, Any]) -> httpx.Response:
        refused = self._may(key, parts[0] + (":write" if method != "GET" else ":read"))
        if refused:
            return refused
        head = parts[0]
        if head == "checkout":
            if parts[1:2] != ["sessions"]:
                return self._error(404, "Unrecognized request URL.")
            return self._pages(world, method, parts[2:], asked)

        if head == "customers" and parts == ["customers"] and method == "POST":
            return self._ok(self._made(world, "customers", "cus_", {
                "object": "customer", "email": asked.get("email"), "name": None,
                "address": None, "metadata": dict(asked.get("metadata") or {})}))

        if head == "products" and parts == ["products"] and method == "POST":
            if not asked.get("name"):
                return self._error(400, "Missing required param: name.", param="name",
                                   code="parameter_missing")
            return self._ok(self._made(world, "products", "prod_", {
                "object": "product", "name": asked["name"], "active": True,
                "metadata": dict(asked.get("metadata") or {})}))

        if head == "prices" and parts == ["prices"] and method == "POST":
            amount = self._whole(asked.get("unit_amount"))
            if asked.get("product") not in world.of("products"):
                return self._missing("product", str(asked.get("product")), "product")
            if amount is None or amount < 0:
                return self._error(400, "Invalid integer: unit_amount", param="unit_amount")
            recurring = asked.get("recurring") if isinstance(asked.get("recurring"), dict) \
                else None
            if recurring is not None:
                if recurring.get("interval") not in ("day", "week", "month", "year"):
                    return self._error(400, "Invalid recurring[interval]",
                                       param="recurring[interval]")
                recurring = {"interval": recurring["interval"],
                             "interval_count": self._whole(
                                 recurring.get("interval_count", 1)) or 1}
            if asked.get("tax_behavior", "unspecified") not in (
                    "inclusive", "exclusive", "unspecified"):
                return self._error(400, "Invalid tax_behavior", param="tax_behavior")
            return self._ok(self._made(world, "prices", "price_", {
                "object": "price", "product": asked["product"],
                "currency": str(asked.get("currency") or "").lower(),
                "unit_amount": amount, "recurring": recurring, "active": True,
                "type": "recurring" if recurring else "one_time",
                "tax_behavior": asked.get("tax_behavior", "unspecified"),
                "metadata": dict(asked.get("metadata") or {})}))

        if head == "coupons" and parts == ["coupons"] and method == "POST":
            duration = asked.get("duration", "once")
            off = self._whole(asked.get("amount_off"))
            if duration not in ("once", "repeating", "forever"):
                return self._error(400, "Invalid duration", param="duration")
            months = self._whole(asked.get("duration_in_months"))
            if (duration == "repeating") != (months is not None):
                return self._error(
                    400, "duration_in_months is required, and only allowed, when "
                         "duration is repeating.", param="duration_in_months")
            if off is None and asked.get("percent_off") is None:
                return self._error(400, "Either amount_off or percent_off is required.",
                                   param="amount_off")
            if off is not None and (off <= 0 or not asked.get("currency")):
                return self._error(400, "amount_off needs a positive amount and a "
                                        "currency.", param="amount_off")
            if len(str(asked.get("name") or "")) > 40:
                return self._error(400, "Invalid string: name is at most 40 characters.",
                                   param="name")
            return self._ok(self._made(world, "coupons", "cpn", {
                "object": "coupon", "amount_off": off, "percent_off": None,
                "currency": str(asked.get("currency") or "").lower() or None,
                "duration": duration, "duration_in_months": months,
                "max_redemptions": self._whole(asked.get("max_redemptions")),
                "times_redeemed": 0, "name": asked.get("name"), "valid": True,
                "metadata": dict(asked.get("metadata") or {})}))

        if head == "customers" and len(parts) == 2 and method == "GET":
            found = world.of("customers").get(parts[1])
            return self._ok(found) if found else self._missing("customer", parts[1])

        if head == "customers" and len(parts) == 3 and parts[2] == "tax_ids" \
                and method == "GET":
            if parts[1] not in world.of("customers"):
                return self._missing("customer", parts[1])
            rows = [dict(t) for t in world.of("tax_ids").values() if t["customer"] == parts[1]]
            return self._ok({"object": "list", "data": rows, "has_more": False,
                             "url": f"/v1/customers/{parts[1]}/tax_ids"})

        if head == "coupons" and len(parts) == 2 and method == "GET":
            found = world.of("coupons").get(parts[1])
            return self._ok(found) if found else self._missing("coupon", parts[1])

        if head == "invoices" and parts == ["invoices", "create_preview"] \
                and method == "POST":
            return self._preview(world, asked)

        if head == "payment_methods" and len(parts) == 2 and method == "GET":
            found = world.of("payment_methods").get(parts[1])
            return self._ok(found) if found else self._missing("payment_method", parts[1])

        if head == "billing_portal":
            return self._portal(world, method, parts[1:], asked)

        if head == "subscriptions" and len(parts) == 2:
            found = world.of("subscriptions").get(parts[1])
            if found is None:
                return self._missing("subscription", parts[1])
            if method == "GET":
                return self._ok(self._sub_view(world, found, asked.get("expand")))
            if method == "POST":
                return self._sub_update(world, found, asked)
            if method == "DELETE":
                if found["status"] == "canceled":
                    return self._missing("subscription", parts[1])
                found.update(status="canceled", canceled_at=int(self.clock()),
                             ended_at=int(self.clock()),
                             cancellation_details={"reason": "cancellation_requested",
                                                   "comment": None, "feedback": None})
                self.event(self._mode(world), "customer.subscription.deleted", dict(found))
                return self._ok(found)

        if head == "invoices" and len(parts) == 2 and method == "GET":
            found = world.of("invoices").get(parts[1])
            return self._ok(found) if found else self._missing("invoice", parts[1])

        if head == "invoices" and len(parts) == 3 and parts[2] == "void" \
                and method == "POST":
            # https://docs.stripe.com/api/invoices/void: only an open or an
            # uncollectible invoice can be voided.
            found = world.of("invoices").get(parts[1])
            if found is None:
                return self._missing("invoice", parts[1])
            if found["status"] not in ("open", "uncollectible"):
                return self._error(400, "You can only pass in open or uncollectible "
                                        "invoices.", code="invoice_not_open")
            found.update(status="void", amount_remaining=0, hosted_invoice_url=None)
            found["status_transitions"]["voided_at"] = int(self.clock())
            self.event(self._mode(world), "invoice.voided", dict(found))
            theirs = world.of("subscriptions").get(self._owner_of(found) or "")
            if theirs is not None and self._pending.get(theirs["id"], {}).get(
                    "invoice") == found["id"]:
                # https://docs.stripe.com/billing/subscriptions/pending-updates:
                # voiding the invoice cancels the pending update.
                self._pending.pop(theirs["id"])
                theirs["pending_update"] = None
                self.event(self._mode(world), "customer.subscription.updated", dict(theirs))
            if self.void_revives and theirs is not None \
                    and theirs["status"] == "past_due" \
                    and theirs["latest_invoice"] == found["id"]:
                theirs["status"] = "active"
                self.event(self._mode(world), "customer.subscription.updated", dict(theirs))
            return self._ok(found)

        if head == "credit_notes" and parts == ["credit_notes"] and method == "POST":
            invoice = world.of("invoices").get(str(asked.get("invoice")))
            if invoice is None:
                return self._missing("invoice", str(asked.get("invoice")), "invoice")
            amount = self._whole(asked.get("amount"))
            back = self._whole(asked.get("refund_amount")) or 0
            amount = invoice["total"] if amount is None else amount
            credited = sum(n["amount"] for n in world.of("credit_notes").values()
                           if n["invoice"] == invoice["id"])
            if amount <= 0 or amount + credited > invoice["total"]:
                return self._error(
                    400, "The sum of credit amounts is greater than the invoice total.",
                    param="amount")
            if back > amount or back + invoice["amount_refunded"] > invoice["amount_paid"]:
                return self._error(400, "Refund amount is more than was paid.",
                                   param="refund_amount")
            if asked.get("reason") not in (None, "duplicate", "fraudulent", "order_change",
                                           "product_unsatisfactory"):
                return self._error(400, "Invalid reason", param="reason")
            if back and self._open_dispute(world, invoice["id"]):
                # https://docs.stripe.com/api/errors/codes: charge_disputed.
                return self._error(400, "The charge you're attempting to refund has been "
                                        "charged back.", code="charge_disputed")
            invoice["amount_refunded"] += back
            invoice["post_payment_credit_notes_amount"] += amount
            refunds = []
            if back:
                refund = self._refund(world, invoice, back, status=self.refund_status)
                refunds = [{"amount_refunded": back, "refund": refund["id"],
                            "type": "refund", "payment_record_refund": None}]
            made = self._made(world, "credit_notes", "cn_", {
                "object": "credit_note", "invoice": invoice["id"], "amount": amount,
                "refund_amount": back, "currency": invoice["currency"],
                "customer": invoice["customer"], "reason": asked.get("reason"),
                "memo": asked.get("memo"), "status": "issued", "refunds": refunds,
                "post_payment_amount": amount, "pre_payment_amount": 0,
                "metadata": dict(asked.get("metadata") or {})})
            self.event(self._mode(world), "credit_note.created", dict(made))
            if refunds:
                self.event(self._mode(world), "refund.created",
                           dict(world.of("refunds")[refunds[0]["refund"]]))
                self.event(self._mode(world), "charge.refunded",
                           self._charge_of(world, invoice))
            return self._ok(made)

        if head == "credit_notes" and parts == ["credit_notes"] and method == "GET":
            rows = [n for n in world.of("credit_notes").values()
                    if not asked.get("invoice") or n["invoice"] == asked["invoice"]]
            return self._ok({"object": "list", "data": rows[::-1], "has_more": False,
                             "url": "/v1/credit_notes"})

        if head == "credit_notes" and len(parts) == 2 and method == "GET":
            found = world.of("credit_notes").get(parts[1])
            return self._ok(found) if found else self._missing("credit_note", parts[1])

        if head == "invoice_payments" and parts == ["invoice_payments"] and method == "GET":
            # https://docs.stripe.com/api/invoice-payment/list: by invoice, or
            # by the payment (payment[type]=payment_intent).
            wanted_pi = None
            if isinstance(asked.get("payment"), dict):
                if asked["payment"].get("type") != "payment_intent":
                    return self._error(400, "Invalid payment[type]", param="payment[type]")
                wanted_pi = asked["payment"].get("payment_intent")
            rows = []
            for invoice in world.of("invoices").values():
                if invoice["status"] != "paid" or not invoice["amount_paid"]:
                    continue
                if asked.get("invoice") and invoice["id"] != asked["invoice"]:
                    continue
                if wanted_pi and self._pi(invoice) != wanted_pi:
                    continue
                if asked.get("status") and asked["status"] != "paid":
                    continue
                rows.append(self._payment_view(invoice))
            return self._ok({"object": "list", "data": rows, "has_more": False,
                             "url": "/v1/invoice_payments"})

        if head == "refunds" and parts == ["refunds"] and method == "GET":
            # https://docs.stripe.com/api/refunds/list: by payment, or by
            # `created[gte|lte]` (the dashboard's month), newest first, paged.
            rows = [r for r in world.of("refunds").values()
                    if (not asked.get("payment_intent")
                        or r["payment_intent"] == asked["payment_intent"])
                    and (not asked.get("charge") or r["charge"] == asked["charge"])]
            since = asked.get("created") if isinstance(asked.get("created"), dict) else {}
            if "gte" in since:
                rows = [r for r in rows if r["created"] >= int(since["gte"])]
            if "lte" in since:
                rows = [r for r in rows if r["created"] <= int(since["lte"])]
            rows = rows[::-1]
            after = asked.get("starting_after")
            if after:
                at = next((i for i, r in enumerate(rows) if r["id"] == after), None)
                if at is None:
                    return self._missing("refund", after, "starting_after")
                rows = rows[at + 1:]
            limit = max(1, min(int(asked.get("limit", 10)), 100))
            return self._ok({"object": "list", "data": rows[:limit],
                             "has_more": len(rows) > limit, "url": "/v1/refunds"})

        if head == "refunds" and len(parts) == 2 and method == "GET":
            found = world.of("refunds").get(parts[1])
            return self._ok(found) if found else self._missing("refund", parts[1])

        if head == "disputes" and len(parts) == 2 and method == "GET":
            found = world.of("disputes").get(parts[1])
            return self._ok({k: v for k, v in found.items() if not k.startswith("_")}) \
                if found else self._missing("dispute", parts[1])

        if head in ("invoices", "charges") and len(parts) == 1 and method == "GET":
            # https://docs.stripe.com/api/invoices/list and /api/charges/list:
            # newest first, `created[gte|lte]`, `status` (invoices), paged
            # with `starting_after`. A charge is an invoice's payment, or one
            # taken by hand in the dashboard (`by_hand`).
            if head == "invoices":
                rows = list(world.of("invoices").values())
                if asked.get("status"):
                    rows = [i for i in rows if i["status"] == asked["status"]]
            else:
                rows = [self._charge_of(world, i) for i in world.of("invoices").values()
                        if i["status"] == "paid" and i["amount_paid"]]
                rows += list(world.of("charges").values())
            since = asked.get("created") if isinstance(asked.get("created"), dict) else {}
            if "gte" in since:
                rows = [r for r in rows if r["created"] >= int(since["gte"])]
            if "lte" in since:
                rows = [r for r in rows if r["created"] <= int(since["lte"])]
            rows.sort(key=lambda r: r["created"], reverse=True)
            after = asked.get("starting_after")
            if after:
                at = next((i for i, r in enumerate(rows) if r["id"] == after), None)
                if at is None:
                    return self._missing(head[:-1], after, "starting_after")
                rows = rows[at + 1:]
            limit = max(1, min(int(asked.get("limit", 10)), 100))
            return self._ok({"object": "list", "data": rows[:limit],
                             "has_more": len(rows) > limit, "url": f"/v1/{head}"})

        if head == "charges" and len(parts) == 2 and method == "GET":
            invoice = next((i for i in world.of("invoices").values()
                            if "ch_" + i["id"][3:] == parts[1]), None)
            return self._ok(self._charge_of(world, invoice)) if invoice \
                else self._missing("charge", parts[1])

        if head == "radar" and parts[1:2] == ["early_fraud_warnings"] and len(parts) == 3 \
                and method == "GET":
            found = world.of("early_fraud_warnings").get(parts[2])
            return self._ok(found) if found else \
                self._missing("radar.early_fraud_warning", parts[2])

        return self._error(404, "Unrecognized request URL.", kind="invalid_request_error")

    def _mode(self, world: _World) -> str:
        return "live" if world.live else "test"

    # --- the billing pages -------------------------------------------------------------

    def _sub_update(self, world: _World, sub: dict[str, Any], asked: dict[str, Any]
                    ) -> httpx.Response:
        if sub["status"] in ("canceled", "incomplete_expired"):
            return self._error(400, "A canceled subscription can only update its "
                                    "metadata and cancellation_details.",
                               code="resource_missing")
        if "cancel_at" in asked and "cancel_at_period_end" in asked:
            return self._error(400, "You may only specify one of these parameters: "
                                    "cancel_at, cancel_at_period_end.")
        end = sub["items"]["data"][0]["current_period_end"]
        if "cancel_at" in asked:
            value = asked["cancel_at"]
            if value == "":
                sub["cancel_at"] = None
            elif value in ("min_period_end", "max_period_end"):
                if sub.get("billing_mode", {}).get("type") != "flexible":
                    return self._error(400, "cancel_at enums need flexible billing mode.",
                                       param="cancel_at")
                sub["cancel_at"] = end
            elif self._whole(value) is not None:
                sub["cancel_at"] = self._whole(value)
            else:
                return self._error(400, "Invalid cancel_at", param="cancel_at")
            sub["cancel_at_period_end"] = False
        if "cancel_at_period_end" in asked:
            sub["cancel_at_period_end"] = asked["cancel_at_period_end"] == "true"
            if sub["cancel_at_period_end"]:
                sub["cancel_at"] = end
            else:
                sub["cancel_at"] = None
        if "pause_collection" in asked:
            # https://docs.stripe.com/billing/subscriptions/pause-payment: the
            # status stays as it is; "" resumes.
            value = asked["pause_collection"]
            if value == "":
                sub["pause_collection"] = None
            elif isinstance(value, dict) and value.get("behavior") in (
                    "void", "keep_as_draft", "mark_uncollectible"):
                sub["pause_collection"] = {"behavior": value["behavior"],
                                           "resumes_at": None}
            else:
                return self._error(400, "Invalid pause_collection[behavior]",
                                   param="pause_collection[behavior]")
        if "default_payment_method" in asked:
            chosen = asked["default_payment_method"]
            if chosen == "":
                sub["default_payment_method"] = None
            else:
                pm = world.of("payment_methods").get(chosen)
                if pm is None or pm["customer"] != sub["customer"]:
                    return self._missing("payment_method", str(chosen),
                                         "default_payment_method")
                sub["default_payment_method"] = chosen
        if "items" in asked or "discounts" in asked:
            return self._change(world, sub, asked)
        self.event(self._mode(world), "customer.subscription.updated", dict(sub))
        return self._ok(sub)

    # --- changing what a subscription is for ------------------------------------------

    def _sub_view(self, world: _World, sub: dict[str, Any], expand: Any
                  ) -> dict[str, Any]:
        wanted = expand if isinstance(expand, list) else []
        if "discounts" not in wanted:
            return sub
        return {**sub, "discounts": [world.of("discounts")[d] for d in sub["discounts"]]}

    def _active(self, world: _World, sub: dict[str, Any], at: float
                ) -> list[dict[str, Any]]:
        """The coupons of a subscription's discounts that still run at `at`."""
        out = []
        for ident in sub.get("discounts") or []:
            found = world.of("discounts")[ident]
            if found["end"] is None or at < found["end"]:
                out.append(world.of("coupons")[found["source"]["coupon"]])
        return out

    @staticmethod
    def _off(coupons: list[dict[str, Any]], unit: int) -> int:
        off = 0
        for c in coupons:
            off += c["amount_off"] if c["amount_off"] is not None \
                else unit * float(c["percent_off"] or 0) / 100
        return int(min(unit, round(off)))

    def _asked_coupons(self, world: _World, asked: dict[str, Any]
                       ) -> tuple[list[dict[str, Any]] | None, httpx.Response | None]:
        """The coupons `discounts` names: None if it says nothing (the
        subscription's own go on), [] if it is "" (none)."""
        if "discounts" not in asked:
            return None, None
        if asked["discounts"] == "":
            return [], None
        if not isinstance(asked["discounts"], list):
            return None, self._error(400, "Invalid array", param="discounts")
        out = []
        for i, d in enumerate(asked["discounts"]):
            found = world.of("coupons").get(str((d or {}).get("coupon")))
            if found is None:
                return None, self._missing("coupon", str((d or {}).get("coupon")),
                                           f"discounts[{i}][coupon]")
            if found["max_redemptions"] is not None \
                    and found["times_redeemed"] >= found["max_redemptions"]:
                return None, self._error(400, "This coupon has been used up.",
                                         code="coupon_expired")
            out.append(found)
        return out, None

    def _proration(self, world: _World, sub: dict[str, Any], price: dict[str, Any],
                   coupons: list[dict[str, Any]] | None, at: float) -> int:
        """The difference a change to `price` at `at` comes to, as the
        flexible billing mode works it out: the time left is credited at
        what was last billed for a term, and charged at the new price after
        the discounts it will have."""
        item = sub["items"]["data"][0]
        start, end = item["current_period_start"], item["current_period_end"]
        left = max(0.0, min(1.0, (end - at) / (end - start)))
        if coupons is None:
            coupons = self._active(world, sub, at)
        new = price["unit_amount"] - self._off(coupons, price["unit_amount"])
        billed = self._billed.get(sub["id"], item["price"]["unit_amount"])
        return int(round(new * left)) - int(round(billed * left))

    def _preview(self, world: _World, asked: dict[str, Any]) -> httpx.Response:
        sub = world.of("subscriptions").get(str(asked.get("subscription")))
        if sub is None:
            return self._missing("subscription", str(asked.get("subscription")),
                                 "subscription")
        details = asked.get("subscription_details") if isinstance(
            asked.get("subscription_details"), dict) else {}
        items = details.get("items") if isinstance(details.get("items"), list) else []
        item = sub["items"]["data"][0]
        if len(items) != 1 or items[0].get("id") != item["id"]:
            return self._error(400, "This stand-in previews a change of the one item.",
                               param="subscription_details[items]")
        price = world.of("prices").get(str(items[0].get("price")))
        if price is None:
            return self._missing("price", str(items[0].get("price")),
                                 "subscription_details[items][0][price]")
        if details.get("proration_behavior") != "always_invoice":
            return self._error(400, "This stand-in previews the charge of an upgrade.",
                               param="subscription_details[proration_behavior]")
        at = self._whole(details.get("proration_date"))
        if at is None or not item["current_period_start"] <= at <= item["current_period_end"]:
            return self._error(400, "proration_date must be within the current period.",
                               param="subscription_details[proration_date]")
        coupons, refused = self._asked_coupons(world, asked)
        if refused:
            return refused
        amount = max(0, self._proration(world, sub, price, coupons, at))
        return self._ok({"object": "invoice", "id": "upcoming_" + secrets.token_hex(8),
                         "customer": sub["customer"], "currency": sub["currency"],
                         "status": "draft", "billing_reason": "subscription_update",
                         "subtotal": amount, "total": amount, "amount_due": amount,
                         "total_excluding_tax": amount, "total_taxes": [],
                         "subscription_details": {"proration_date": at}})

    def _discounts(self, world: _World, sub: dict[str, Any],
                   coupons: list[dict[str, Any]]) -> list[str]:
        made = []
        for c in coupons:
            c["times_redeemed"] += 1
            if c["duration"] == "once":
                continue        # taken off the next invoice, then gone (modelled lightly)
            now = int(self.clock())
            end = None if c["duration"] == "forever" \
                else now + int(c["duration_in_months"]) * 30 * 86400
            made.append(self._made(world, "discounts", "di_", {
                "object": "discount", "source": {"type": "coupon", "coupon": c["id"]},
                "customer": sub["customer"], "start": now, "end": end,
                "subscription": sub["id"], "invoice": None, "promotion_code": None})["id"])
        return made

    def _apply(self, world: _World, sub: dict[str, Any], price: dict[str, Any],
               coupons: list[dict[str, Any]] | None, *, billed: bool) -> None:
        item = sub["items"]["data"][0]
        item["price"] = dict(price)
        if coupons is not None:
            sub["discounts"] = self._discounts(world, sub, coupons)
        if billed:
            unit = price["unit_amount"]
            self._billed[sub["id"]] = unit - self._off(
                self._active(world, sub, self.clock()), unit)

    def _change(self, world: _World, sub: dict[str, Any], asked: dict[str, Any]
                ) -> httpx.Response:
        mode = self._mode(world)
        coupons, refused = self._asked_coupons(world, asked)
        if refused:
            return refused
        if "items" not in asked:
            if coupons is not None:
                sub["discounts"] = self._discounts(world, sub, coupons)
            self.event(mode, "customer.subscription.updated", dict(sub))
            return self._ok(sub)
        items = asked["items"] if isinstance(asked["items"], list) else []
        item = sub["items"]["data"][0]
        if len(items) != 1 or items[0].get("id") != item["id"]:
            return self._error(400, "This stand-in changes the one item it has.",
                               param="items")
        price = world.of("prices").get(str(items[0].get("price")))
        if price is None:
            return self._missing("price", str(items[0].get("price")), "items[0][price]")
        if price["currency"] != sub["currency"]:
            return self._error(400, "The price's currency must match the subscription's.",
                               param="items[0][price]")
        how = asked.get("proration_behavior")
        if sub["id"] in self._pending:
            # A later change of the items takes the waiting one's place: its
            # invoice is voided (Stripe's documentation, pending updates).
            gone = world.of("invoices")[self._pending.pop(sub["id"])["invoice"]]
            gone.update(status="void", amount_remaining=0, hosted_invoice_url=None)
            sub["pending_update"] = None
        if how == "none":
            self._apply(world, sub, price, coupons, billed=False)
            self.event(mode, "customer.subscription.updated", dict(sub))
            return self._ok(sub)
        if how != "always_invoice" or asked.get("payment_behavior") != "pending_if_incomplete":
            return self._error(400, "This stand-in models two changes only: from the next "
                                    "renewal, or at once with the charge first.",
                               param="proration_behavior")
        at = self._whole(asked.get("proration_date"))
        at = int(self.clock()) if at is None else at
        if not item["current_period_start"] <= at <= item["current_period_end"]:
            return self._error(400, "proration_date must be within the current period.",
                               param="proration_date")
        amount = max(0, self._proration(world, sub, price, coupons, at))
        outcome = self.charges.pop(0) if self.charges else "ok"
        paid = outcome == "ok" or amount == 0
        invoice = self._invoice(world, customer=sub["customer"], currency=sub["currency"],
                                total=amount, paid=paid, reason="subscription_update")
        self._belongs(invoice, sub)
        sub["latest_invoice"] = invoice["id"]
        if paid:
            self._apply(world, sub, price, coupons, billed=True)
            self.event(mode, "invoice.paid", dict(invoice))
            self.event(mode, "customer.subscription.updated", dict(sub))
            return self._ok(sub)
        expires = min(int(self.clock()) + 23 * 3600, item["current_period_end"])
        self._pending[sub["id"]] = {"invoice": invoice["id"], "price": price["id"],
                                    "coupons": None if coupons is None
                                    else [c["id"] for c in coupons]}
        sub["pending_update"] = {"expires_at": expires, "subscription_items": [
            {"id": item["id"], "price": dict(price), "quantity": 1}]}
        self.event(mode, "invoice.payment_action_required" if outcome == "action"
                   else "invoice.payment_failed", dict(invoice))
        self.event(mode, "customer.subscription.updated", dict(sub))
        return self._ok(sub)

    def expire_pending(self, mode: str, sub_id: str) -> list[dict[str, Any]]:
        """The time of a change that waits for its charge runs out: Stripe
        voids its invoice and forgets it."""
        world = self.worlds[mode]
        sub = world.of("subscriptions")[sub_id]
        waiting = self._pending.pop(sub_id)
        invoice = world.of("invoices")[waiting["invoice"]]
        invoice.update(status="void", amount_remaining=0, hosted_invoice_url=None)
        sub["pending_update"] = None
        return [self.event(mode, "invoice.voided", dict(invoice)),
                self.event(mode, "customer.subscription.pending_update_expired", dict(sub))]

    def discounts_of(self, mode: str, sub_id: str) -> list[dict[str, Any]]:
        """A subscription's discounts, each with its coupon, as they stand."""
        world = self.worlds[mode]
        sub = world.of("subscriptions")[sub_id]
        return [{**world.of("discounts")[d],
                 "coupon": world.of("coupons")[world.of("discounts")[d]["source"]["coupon"]]}
                for d in sub.get("discounts") or []]

    def _portal(self, world: _World, method: str, rest: list[str], asked: dict[str, Any]
                ) -> httpx.Response:
        if rest == ["configurations"] and method == "POST":
            features = asked.get("features")
            if not isinstance(features, dict):
                return self._error(400, "Missing required param: features.",
                                   param="features", code="parameter_missing")
            made = self._made(world, "portal_configurations", "bpc_", {
                "object": "billing_portal.configuration", "active": True,
                "features": {k: {"enabled": (v or {}).get("enabled") == "true"}
                             for k, v in features.items() if isinstance(v, dict)},
                "name": asked.get("name"), "metadata": dict(asked.get("metadata") or {})})
            return self._ok(made)
        if rest == ["sessions"] and method == "POST":
            customer = asked.get("customer")
            if customer not in world.of("customers"):
                return self._missing("customer", str(customer), "customer")
            conf = asked.get("configuration")
            if conf is not None and conf not in world.of("portal_configurations"):
                return self._missing("billing_portal.configuration", str(conf),
                                     "configuration")
            flow = asked.get("flow_data") if isinstance(asked.get("flow_data"), dict) else None
            if flow is not None and flow.get("type") not in (
                    "payment_method_update", "subscription_cancel", "subscription_update",
                    "subscription_update_confirm", "customer_update", "subscription_pause"):
                return self._error(400, "Invalid flow_data[type]", param="flow_data[type]")
            if flow is not None and conf is not None and flow.get("type") == \
                    "payment_method_update" and not world.of("portal_configurations")[conf][
                        "features"].get("payment_method_update", {}).get("enabled"):
                return self._error(400, "This flow is not enabled in the configuration.",
                                   param="flow_data")
            made = self._made(world, "portal_sessions", "bps_", {
                "object": "billing_portal.session", "customer": customer,
                "configuration": conf, "flow": flow, "return_url": asked.get("return_url")})
            made["url"] = "https://billing.stripe.com/p/session/" + made["id"]
            return self._ok(made)
        return self._error(404, "Unrecognized request URL.", kind="invalid_request_error")

    def card(self, mode: str, customer: str, *, brand: str = "visa", last4: str = "4242",
             wallet: str | None = None) -> dict[str, Any]:
        """A card of this customer's, attached to them at Stripe."""
        world = self.worlds[mode]
        return self._made(world, "payment_methods", "pm_", {
            "object": "payment_method", "type": "card", "customer": customer,
            "card": {"brand": brand, "display_brand": brand, "last4": last4,
                     "exp_month": 12, "exp_year": 2030,
                     "wallet": {"type": wallet} if wallet else None}})

    def portal_card(self, mode: str, customer: str, *, brand: str = "mastercard",
                    last4: str = "4444") -> tuple[dict[str, Any], dict[str, Any]]:
        """The customer finishes the portal's "update payment method": a new
        card, made their default. Returns (the card, the notice)."""
        world = self.worlds[mode]
        made = self.card(mode, customer, brand=brand, last4=last4)
        them = world.of("customers")[customer]
        them.setdefault("invoice_settings", {})["default_payment_method"] = made["id"]
        return made, self.event(mode, "customer.updated", dict(them))

    def period_ends(self, mode: str, sub_id: str) -> list[dict[str, Any]]:
        """The term of a subscription that is set to end runs out: Stripe
        ends it. One that is not set to end renews instead (see `renew`)."""
        world = self.worlds[mode]
        sub = world.of("subscriptions")[sub_id]
        if not sub.get("cancel_at"):
            return self.renew(mode, sub_id)
        sub.update(status="canceled", canceled_at=int(self.clock()),
                   ended_at=int(self.clock()),
                   cancellation_details={"reason": "cancellation_requested",
                                         "comment": None, "feedback": None})
        return [self.event(mode, "customer.subscription.deleted", dict(sub))]

    # --- the hosted payment page ------------------------------------------------------

    def _page_view(self, page: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in page.items() if not k.startswith("_")}
        if out["status"] != "open":
            out["url"] = None
        return out

    def _tick(self, world: _World) -> None:
        """Close the pages whose time is up, as Stripe's clock does."""
        for page in world.of("sessions").values():
            if page["status"] == "open" and page["expires_at"] <= self.clock():
                page["status"] = "expired"
                self.event(self._mode(world), "checkout.session.expired",
                           self._page_view(page))

    def _pages(self, world: _World, method: str, rest: list[str],
               asked: dict[str, Any]) -> httpx.Response:
        self._tick(world)
        pages = world.of("sessions")
        if not rest and method == "POST":
            return self._page_create(world, asked)
        found = pages.get(rest[0]) if rest else None
        if found is None:
            return self._missing("checkout.session", rest[0] if rest else "")
        if len(rest) == 1 and method == "GET":
            return self._ok(self._page_view(found))
        if rest[1:] == ["expire"] and method == "POST":
            if found["status"] != "open":
                return self._error(
                    400, "Only Checkout Sessions with a status in [\"open\"] can be "
                         f"expired. This Checkout Session has a status of "
                         f"{found['status']}.")
            found["status"] = "expired"
            self.event(self._mode(world), "checkout.session.expired",
                       self._page_view(found))
            return self._ok(self._page_view(found))
        return self._error(404, "Unrecognized request URL.", kind="invalid_request_error")

    def _page_create(self, world: _World, asked: dict[str, Any]) -> httpx.Response:
        now = self.clock()
        if asked.get("mode") != "subscription":
            return self._error(400, "This stand-in only makes subscription pages.",
                               param="mode")
        for name in ("success_url",):
            if not str(asked.get(name) or "").startswith(("https://", "http://")):
                return self._error(400, f"Missing required param: {name}.", param=name,
                                   code="parameter_missing")
        items = asked.get("line_items")
        if not isinstance(items, list) or len(items) != 1:
            return self._error(400, "Missing required param: line_items.",
                               param="line_items", code="parameter_missing")
        price = world.of("prices").get(str(items[0].get("price")))
        if price is None:
            return self._missing("price", str(items[0].get("price")), "line_items[0][price]")
        if not price["recurring"]:
            return self._error(400, "You must provide at least one recurring price in "
                                    "`subscription` mode.", param="line_items")
        customer = asked.get("customer")
        if customer is not None and customer not in world.of("customers"):
            return self._missing("customer", str(customer), "customer")
        update = asked.get("customer_update") if isinstance(
            asked.get("customer_update"), dict) else {}
        if update and customer is None:
            return self._error(400, "`customer_update` can only be used with `customer`.",
                               param="customer_update")
        closes = self._whole(asked.get("expires_at"))
        if closes is None:
            closes = int(now) + 24 * 3600
        elif not now + 30 * 60 <= closes <= now + 24 * 3600:
            return self._error(
                400, "The `expires_at` timestamp must be at least 30 minutes and at most "
                     "24 hours from Checkout Session creation.", param="expires_at")
        discounts = asked.get("discounts") or []
        if len(discounts) > 1:
            return self._error(400, "Only one discount may be specified.",
                               param="discounts")
        if discounts and "allow_promotion_codes" in asked:
            return self._error(400, "You may only specify one of these parameters: "
                                    "allow_promotion_codes, discounts.")
        coupon = None
        if discounts:
            coupon = world.of("coupons").get(str(discounts[0].get("coupon")))
            if coupon is None:
                return self._missing("coupon", str(discounts[0].get("coupon")),
                                     "discounts[0][coupon]")
            if coupon["max_redemptions"] is not None \
                    and coupon["times_redeemed"] >= coupon["max_redemptions"]:
                return self._error(400, "This coupon has been used up.", code="coupon_expired")
            if coupon["amount_off"] is not None and coupon["currency"] != price["currency"]:
                return self._error(400, "The coupon's currency does not match.",
                                   param="discounts")
        methods = asked.get("allowed_payment_method_types")
        if methods is not None and (not isinstance(methods, list) or not methods or any(
                m not in self.METHODS for m in methods)):
            return self._error(400, "Invalid allowed_payment_method_types.",
                               param="allowed_payment_method_types")
        tax = (asked.get("automatic_tax") or {}).get("enabled") == "true"
        tax_id = (asked.get("tax_id_collection") or {}).get("enabled") == "true"
        if customer is not None and tax_id and update.get("name") != "auto":
            return self._error(
                400, "Tax ID collection requires updating business name on the customer. "
                     "To enable tax ID collection for an existing customer, please set "
                     "`customer_update[name]` to `auto`.", param="customer_update[name]")
        if customer is not None and tax and update.get("address") != "auto" \
                and not world.of("customers")[customer].get("address"):
            return self._error(
                400, "Automatic tax calculation in Checkout requires a valid address on "
                     "the Customer. Set `customer_update[address]` to `auto`.",
                param="customer_update[address]")
        subtotal = price["unit_amount"] * (self._whole(items[0].get("quantity", 1)) or 1)
        off = 0
        if coupon is not None:
            off = min(subtotal, coupon["amount_off"] or 0)
        page = self._made(world, "sessions", "cs_live_" if world.live else "cs_test_", {
            "object": "checkout.session", "mode": "subscription", "status": "open",
            "payment_status": "unpaid", "customer": customer,
            "client_reference_id": asked.get("client_reference_id"),
            "metadata": dict(asked.get("metadata") or {}),
            "currency": price["currency"], "amount_subtotal": subtotal,
            "amount_total": subtotal - off,
            "total_details": {"amount_discount": off, "amount_shipping": 0,
                              "amount_tax": 0},
            "automatic_tax": {"enabled": tax}, "expires_at": closes,
            "success_url": asked.get("success_url"), "cancel_url": asked.get("cancel_url"),
            "subscription": None, "invoice": None,
            "payment_method_types": list(methods or ["card"]),
            "_price": price["id"], "_coupon": coupon["id"] if coupon else None,
            "_sub_meta": dict((asked.get("subscription_data") or {}).get("metadata") or {})})
        page["url"] = "https://checkout.stripe.com/c/pay/" + page["id"]
        return self._ok(self._page_view(page))

    # --- what a customer does on that page, and what time does to it -----------------------

    def page(self, mode: str, order: str) -> dict[str, Any]:
        """The newest payment page made for this order number."""
        found = [p for p in self.worlds[mode].of("sessions").values()
                 if p["client_reference_id"] == order]
        if not found:
            raise AssertionError(f"no payment page was made for {order}")
        return found[-1]

    def pay(self, mode: str, session_id: str, *, tax: int = 0, paid: bool = True,
            delivered: bool = False, billing: str | None = None, name: str | None = None,
            vat: str | None = None, reason: str | None = None) -> dict[str, Any]:
        """The customer pays on Stripe's page. Makes the subscription and
        its first invoice, completes the page and returns the notice Stripe
        would send (`checkout.session.completed`). `tax` is what Stripe's
        tax engine worked out, and `reason` its taxability reason (such as
        reverse_charge); `paid` False is a way to pay whose money has not
        arrived yet when the page is done. `billing` is the country of the
        billing address typed there, `name` the name, `vat` a business's tax
        number: they go on the page's customer_details and, as
        customer_update auto does, on the customer (no notice is made for
        that here: see `customer_changed` and `tax_id`)."""
        world = self.worlds[mode]
        self._tick(world)
        page = world.of("sessions")[session_id]
        if page["status"] != "open":
            raise AssertionError(f"that page is {page['status']}: nobody can pay on it")
        price = world.of("prices")[page["_price"]]
        coupon = world.of("coupons").get(page["_coupon"] or "")
        if coupon is not None:
            coupon["times_redeemed"] += 1
        inclusive = price["tax_behavior"] == "inclusive"
        total = page["amount_total"] + (0 if inclusive else tax)
        now = int(self.clock())
        every = price["recurring"]
        days = {"day": 1, "week": 7, "month": 30, "year": 365}[every["interval"]]
        until = now + days * 86400 * every["interval_count"]
        invoice = self._invoice(world, customer=page["customer"], currency=page["currency"],
                                total=total, paid=paid, reason="subscription_create",
                                tax=tax, why=reason,
                                behavior="inclusive" if inclusive else "exclusive")
        if billing is not None or name is not None or vat is not None:
            page["customer_details"] = {
                "address": {"country": billing, "line1": "1 Some Street",
                            "postal_code": "1000", "city": "Somewhere"} if billing else None,
                "name": name, "email": None, "tax_exempt": "none",
                "tax_ids": [{"type": "eu_vat", "value": vat}] if vat else []}
            them = world.of("customers").get(page["customer"] or "")
            if them is not None:
                if billing:
                    them["address"] = dict(page["customer_details"]["address"])
                if name:
                    them["name"] = name
                if vat and not any(t["customer"] == them["id"] and t["value"] == vat
                                   for t in world.of("tax_ids").values()):
                    self._made(world, "tax_ids", "txi_", {
                        "object": "tax_id", "customer": them["id"], "type": "eu_vat",
                        "value": vat, "country": vat[:2],
                        "verification": {"status": "pending", "verified_address": None,
                                         "verified_name": None}})
        card = self.card(mode, page["customer"]) if page["customer"] else None
        sub = self._made(world, "subscriptions", "sub_", {
            "object": "subscription", "customer": page["customer"],
            "status": "active" if paid else "incomplete",
            "billing_mode": {"type": "flexible"}, "cancel_at": None,
            "discounts": [], "pending_update": None,
            "default_payment_method": card["id"] if card else None,
            "cancellation_details": {"reason": None, "comment": None, "feedback": None},
            "cancel_at_period_end": False, "currency": page["currency"],
            "latest_invoice": invoice["id"], "metadata": dict(page["_sub_meta"]),
            "items": {"object": "list", "data": [{
                "id": "si_" + secrets.token_hex(8), "object": "subscription_item",
                "price": dict(price), "quantity": 1, "current_period_start": now,
                "current_period_end": until}]}})
        self._belongs(invoice, sub)
        self._billed[sub["id"]] = page["amount_total"]
        if coupon is not None and coupon["duration"] != "once":
            coupon["times_redeemed"] -= 1           # counted once, above
            sub["discounts"] = self._discounts(world, sub, [coupon])
        page.update(status="complete", payment_status="paid" if paid else "unpaid",
                    subscription=sub["id"], invoice=invoice["id"], amount_total=total)
        page["total_details"]["amount_tax"] = tax
        return self.event(mode, "checkout.session.completed", self._page_view(page),
                          delivered=delivered)

    # --- a subscription's later life ---------------------------------------------------

    def _invoice(self, world: _World, *, customer: str, currency: str, total: int,
                 paid: bool, reason: str, tax: int = 0, why: str | None = None,
                 behavior: str = "exclusive") -> dict[str, Any]:
        now = int(self.clock())
        made = self._made(world, "invoices", "in_", {
            "object": "invoice", "customer": customer, "currency": currency,
            "status": "paid" if paid else "open", "total": total, "amount_due": total,
            "total_excluding_tax": total - tax,
            "total_taxes": [{"amount": tax, "tax_behavior": behavior,
                             "taxability_reason": why or "standard_rated",
                             "taxable_amount": total - tax if behavior == "exclusive"
                             else total, "type": "tax_rate_details"}]
            if tax or why else [],
            "amount_paid": total if paid else 0, "amount_remaining": 0 if paid else total,
            "amount_refunded": 0, "post_payment_credit_notes_amount": 0,
            "pre_payment_credit_notes_amount": 0, "billing_reason": reason,
            "attempt_count": 1, "attempted": True, "next_payment_attempt": None,
            "parent": None, "effective_at": now,
            "number": f"FAKE-{len(world.of('invoices')) + 1:04d}",
            "status_transitions": {"finalized_at": now, "paid_at": now if paid else None,
                                   "voided_at": None, "marked_uncollectible_at": None}})
        made["hosted_invoice_url"] = f"https://invoice.stripe.com/i/{made['id']}"
        made["invoice_pdf"] = f"https://pay.stripe.com/invoice/{made['id']}/pdf"
        return made

    @staticmethod
    def _belongs(invoice: dict[str, Any], sub: dict[str, Any]) -> None:
        # API versions from 2025-03-31 on: no top-level `subscription`.
        invoice["parent"] = {"type": "subscription_details", "quote_details": None,
                             "subscription_details": {"subscription": sub["id"],
                                                      "metadata": dict(sub["metadata"])}}

    @staticmethod
    def _owner_of(invoice: dict[str, Any]) -> str | None:
        parent = invoice.get("parent") or {}
        return (parent.get("subscription_details") or {}).get("subscription")

    def sub_of_order(self, mode: str, order: str) -> dict[str, Any]:
        """The subscription the payment page of this order number made."""
        return self.worlds[mode].of("subscriptions")[self.page(mode, order)["subscription"]]

    def renew(self, mode: str, sub_id: str, *, ok: bool = True, action: bool = False
              ) -> list[dict[str, Any]]:
        """A term ends. The subscription moves into its next one at once
        and an invoice is written for it; the payment goes through (`ok`),
        is turned down, or waits for the customer to confirm it with their
        bank (`action`). Returns the notices Stripe would send, in order."""
        world = self.worlds[mode]
        sub = world.of("subscriptions")[sub_id]
        if sub["status"] not in ("active", "past_due", "unpaid"):
            raise AssertionError(f"a subscription that is {sub['status']} does not renew")
        if sub.get("cancel_at") and sub["cancel_at"] <= \
                sub["items"]["data"][0]["current_period_end"]:
            raise AssertionError("a subscription set to end does not renew: period_ends")
        item = sub["items"]["data"][0]
        every = item["price"]["recurring"]
        days = {"day": 1, "week": 7, "month": 30, "year": 365}[every["interval"]]
        item["current_period_start"] = item["current_period_end"]
        item["current_period_end"] += days * 86400 * every["interval_count"]
        paid = ok and not action
        unit = item["price"]["unit_amount"]
        total = unit - self._off(self._active(world, sub, item["current_period_start"]), unit)
        self._billed[sub_id] = total
        invoice = self._invoice(world, customer=sub["customer"], currency=sub["currency"],
                                total=total, paid=paid, reason="subscription_cycle")
        self._belongs(invoice, sub)
        sub["latest_invoice"] = invoice["id"]
        if (sub.get("pause_collection") or {}).get("behavior") == "void":
            # Collection is paused: the invoice is voided at once, and
            # Stripe sends no invoice notices for it.
            invoice.update(status="void", amount_paid=0, amount_remaining=0,
                           hosted_invoice_url=None)
            invoice["status_transitions"]["paid_at"] = None
            invoice["status_transitions"]["voided_at"] = int(self.clock())
            return [self.event(mode, "customer.subscription.updated", dict(sub))]
        if paid:
            sub["status"] = "active"
            kinds = ["invoice.paid"]
        else:
            if sub["status"] == "active":
                sub["status"] = "past_due"
            invoice["next_payment_attempt"] = int(self.clock()) + 3 * 86400
            kinds = ["invoice.payment_action_required" if action
                     else "invoice.payment_failed"]
        return [self.event(mode, kind, dict(invoice)) for kind in kinds] \
            + [self.event(mode, "customer.subscription.updated", dict(sub))]

    def pays(self, mode: str, invoice_id: str) -> list[dict[str, Any]]:
        """The customer pays an invoice on Stripe's page for it (or a retry
        goes through). A subscription that was waiting for its latest
        invoice is active again; one that has ended stays ended."""
        world = self.worlds[mode]
        invoice = world.of("invoices")[invoice_id]
        if invoice["status"] != "open":
            raise AssertionError(f"that invoice is {invoice['status']}: nobody can pay it")
        invoice.update(status="paid", amount_paid=invoice["total"], amount_remaining=0,
                       next_payment_attempt=None)
        invoice["status_transitions"]["paid_at"] = int(self.clock())
        notices = [self.event(mode, "invoice.paid", dict(invoice))]
        sub = world.of("subscriptions").get(self._owner_of(invoice) or "")
        waiting = self._pending.get(sub["id"]) if sub is not None else None
        if waiting is not None and waiting["invoice"] == invoice_id:
            self._pending.pop(sub["id"])
            sub["pending_update"] = None
            coupons = None if waiting["coupons"] is None \
                else [world.of("coupons")[c] for c in waiting["coupons"]]
            self._apply(world, sub, world.of("prices")[waiting["price"]], coupons,
                        billed=True)
            notices.append(self.event(mode, "customer.subscription.pending_update_applied",
                                      dict(sub)))
            notices.append(self.event(mode, "customer.subscription.updated", dict(sub)))
        if sub is not None and sub["status"] in ("past_due", "unpaid") \
                and sub["latest_invoice"] == invoice_id:
            sub["status"] = "active"
            notices.append(self.event(mode, "customer.subscription.updated", dict(sub)))
        return notices

    def gives_up(self, mode: str, sub_id: str, *, to: str = "canceled"
                 ) -> list[dict[str, Any]]:
        """Stripe's retries have run out, and the account's setting says
        what then: end the subscription (`canceled`), mark it `unpaid`, or
        leave it `past_due`."""
        world = self.worlds[mode]
        sub = world.of("subscriptions")[sub_id]
        if sub["status"] != "past_due":
            raise AssertionError(f"Stripe only gives up on one that is past due")
        invoice = world.of("invoices")[sub["latest_invoice"]]
        invoice["next_payment_attempt"] = None
        if to == "past_due":
            return []
        sub["status"] = to
        if to == "canceled":
            sub.update(canceled_at=int(self.clock()), ended_at=int(self.clock()),
                       cancellation_details={"reason": "payment_failed", "comment": None,
                                             "feedback": None})
            return [self.event(mode, "customer.subscription.deleted", dict(sub))]
        return [self.event(mode, "customer.subscription.updated", dict(sub))]

    def ends(self, mode: str, sub_id: str) -> dict[str, Any]:
        """Somebody ends the subscription in Stripe's dashboard, now."""
        world = self.worlds[mode]
        sub = world.of("subscriptions")[sub_id]
        sub.update(status="canceled", canceled_at=int(self.clock()),
                   ended_at=int(self.clock()),
                   cancellation_details={"reason": "cancellation_requested",
                                         "comment": None, "feedback": None})
        return self.event(mode, "customer.subscription.deleted", dict(sub))

    def clears(self, mode: str, session_id: str, *, ok: bool = True) -> dict[str, Any]:
        """Money that was on its way arrives (or does not)."""
        world = self.worlds[mode]
        page = world.of("sessions")[session_id]
        sub = world.of("subscriptions")[page["subscription"]]
        invoice = world.of("invoices")[page["invoice"]]
        if ok:
            page["payment_status"] = "paid"
            sub["status"] = "active"
            invoice.update(status="paid", amount_paid=invoice["total"])
        else:
            sub["status"] = "incomplete_expired"
            invoice["status"] = "void"
        return self.event(mode, "checkout.session.async_payment_"
                          + ("succeeded" if ok else "failed"), self._page_view(page))

    def lapse(self, mode: str, session_id: str) -> dict[str, Any]:
        """The page's time runs out at Stripe. Returns the notice."""
        world = self.worlds[mode]
        page = world.of("sessions")[session_id]
        if page["status"] != "open":
            raise AssertionError(f"that page is already {page['status']}")
        page["status"] = "expired"
        return self.event(mode, "checkout.session.expired", self._page_view(page))

    # --- money going back ---------------------------------------------------------------

    @staticmethod
    def _pi(invoice: dict[str, Any]) -> str:
        """The PaymentIntent that paid an invoice: named after it here."""
        return "pi_" + invoice["id"][3:]

    def _payment_view(self, invoice: dict[str, Any]) -> dict[str, Any]:
        return {"id": "inpay_" + invoice["id"][3:], "object": "invoice_payment",
                "amount_paid": invoice["amount_paid"], "currency": invoice["currency"],
                "invoice": invoice["id"], "is_default": True,
                "payment": {"type": "payment_intent", "payment_intent": self._pi(invoice)},
                "status": "paid"}

    def _charge_of(self, world: _World, invoice: dict[str, Any]) -> dict[str, Any]:
        refunded = sum(r["amount"] for r in world.of("refunds").values()
                       if r["payment_intent"] == self._pi(invoice)
                       and r["status"] not in ("failed", "canceled"))
        return {"id": "ch_" + invoice["id"][3:], "object": "charge",
                "created": invoice["created"], "status": "succeeded", "paid": True,
                "amount": invoice["amount_paid"], "amount_refunded": refunded,
                "currency": invoice["currency"], "customer": invoice["customer"],
                "payment_intent": self._pi(invoice),
                "refunded": refunded >= invoice["amount_paid"] > 0,
                "disputed": self._open_dispute(world, invoice["id"])}

    def by_hand(self, mode: str, customer: str, amount: int, currency: str = "eur"
                ) -> dict[str, Any]:
        """A payment taken in Stripe's dashboard, outside any invoice: one
        BlessForge did not ask for and cannot know of."""
        world = self.worlds[mode]
        return self._made(world, "charges", "ch_", {
            "object": "charge", "amount": amount, "amount_refunded": 0,
            "currency": currency, "customer": customer, "status": "succeeded",
            "paid": True, "payment_intent": "pi_" + secrets.token_hex(12),
            "refunded": False, "disputed": False})

    def invoice_by_hand(self, mode: str, customer: str, amount: int,
                        currency: str = "eur") -> dict[str, Any]:
        """An invoice made and paid in Stripe's dashboard, of no subscription."""
        return self._invoice(self.worlds[mode], customer=customer, currency=currency,
                             total=amount, paid=True, reason="manual")

    def _refund(self, world: _World, invoice: dict[str, Any], amount: int, *,
                status: str) -> dict[str, Any]:
        return self._made(world, "refunds", "re_", {
            "object": "refund", "amount": amount, "currency": invoice["currency"],
            "payment_intent": self._pi(invoice), "charge": "ch_" + invoice["id"][3:],
            "status": status, "failure_reason": None, "reason": None, "metadata": {},
            "created": int(self.clock())})

    def _open_dispute(self, world: _World, invoice_id: str) -> bool:
        return any(d["_invoice"] == invoice_id and not d["status"].startswith("warning")
                   and d["status"] not in ("won", "prevented")
                   for d in world.of("disputes").values())

    def payment_of(self, mode: str, invoice_id: str) -> str:
        return self._pi(self.worlds[mode].of("invoices")[invoice_id])

    def dashboard_refund(self, mode: str, invoice_id: str, amount: int
                         ) -> list[dict[str, Any]]:
        """Somebody refunds part of a payment in Stripe's dashboard, with no
        credit note. Returns the notices."""
        world = self.worlds[mode]
        invoice = world.of("invoices")[invoice_id]
        if invoice["amount_refunded"] + amount > invoice["amount_paid"]:
            raise AssertionError("more than was paid")
        invoice["amount_refunded"] += amount
        refund = self._refund(world, invoice, amount, status="succeeded")
        return [self.event(mode, "refund.created", dict(refund)),
                self.event(mode, "charge.refunded", self._charge_of(world, invoice))]

    def refund_settles(self, mode: str, refund_id: str, *, ok: bool = True
                       ) -> dict[str, Any]:
        """A refund that was on its way arrives, or fails."""
        world = self.worlds[mode]
        refund = world.of("refunds")[refund_id]
        if not ok and refund["status"] != "failed":
            # The money is back in the balance: the charge no longer counts
            # it as refunded.
            refund["failure_reason"] = "expired_or_canceled_card"
            for invoice in world.of("invoices").values():
                if self._pi(invoice) == refund["payment_intent"]:
                    invoice["amount_refunded"] = max(
                        0, invoice.get("amount_refunded", 0) - refund["amount"])
        refund["status"] = "succeeded" if ok else "failed"
        return self.event(mode, "refund.updated" if ok else "refund.failed", dict(refund))

    def dispute(self, mode: str, invoice_id: str, *, status: str = "needs_response",
                reason: str = "fraudulent") -> dict[str, Any]:
        """The customer's bank questions the payment of an invoice: a
        chargeback, or (`warning_needs_response`) an inquiry."""
        world = self.worlds[mode]
        invoice = world.of("invoices")[invoice_id]
        made = self._made(world, "disputes", "du_", {
            "object": "dispute", "amount": invoice["amount_paid"],
            "currency": invoice["currency"], "charge": "ch_" + invoice["id"][3:],
            "payment_intent": self._pi(invoice), "reason": reason, "status": status,
            "is_charge_refundable": status.startswith("warning"),
            "evidence_details": {"due_by": int(self.clock()) + 7 * 86400,
                                 "has_evidence": False, "past_due": False,
                                 "submission_count": 0},
            "created": int(self.clock()), "_invoice": invoice_id})
        return self.event(mode, "charge.dispute.created",
                          {k: v for k, v in made.items() if not k.startswith("_")})

    def dispute_moves(self, mode: str, dispute_id: str, status: str) -> dict[str, Any]:
        """Where a dispute stands changes: `won`, `lost`, `warning_closed`
        and `prevented` close it."""
        world = self.worlds[mode]
        found = world.of("disputes")[dispute_id]
        found["status"] = status
        found["is_charge_refundable"] = status.startswith("warning")
        kind = "charge.dispute.closed" if status in ("won", "lost", "warning_closed",
                                                     "prevented") \
            else "charge.dispute.updated"
        return self.event(mode, kind, {k: v for k, v in found.items()
                                       if not k.startswith("_")})

    def fraud_warning(self, mode: str, invoice_id: str, *, actionable: bool = True
                      ) -> dict[str, Any]:
        """A card network's early warning that the payment of an invoice
        looks like fraud."""
        world = self.worlds[mode]
        invoice = world.of("invoices")[invoice_id]
        made = self._made(world, "early_fraud_warnings", "issfr_", {
            "object": "radar.early_fraud_warning", "actionable": actionable,
            "charge": "ch_" + invoice["id"][3:], "payment_intent": self._pi(invoice),
            "fraud_type": "made_with_stolen_card", "created": int(self.clock())})
        return self.event(mode, "radar.early_fraud_warning.created", dict(made))
