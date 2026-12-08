"""Which permission each API route needs, in one place.

132 routes need gating. Doing that with a decorator per route means the
answer to "what can a guest actually reach" is spread across 2,900 lines
of `main.py` and nobody can audit it. This is the whole policy as one
ordered table, and `dev/tools/test_policy.py` asserts that every route the
app serves is matched by a rule -- so adding a route without deciding who
may call it is a test failure, not a silent hole.

Two independent questions
-------------------------
**May this user do this kind of thing at all** -- the permission.
**May they do it to THIS server** -- the scope.

They are separate because collapsing them means a permission list per
server, which nobody maintains. A rule names a permission; the server id
is pulled out of the path and checked against the user's scope by the
caller.

Fail closed
-----------
`required()` returns `DENY` for anything it does not recognise. A new
route is unreachable until someone adds a rule, which is the safe
direction to be wrong in: a locked-out admin files a bug, an open
endpoint does not.

A third question: at which door
-------------------------------
BlessForge answers on several addresses (app/surfaces.py), and a rule also
names the doors it exists at. The default is the panel alone, so a new
route is a panel route until somebody decides a customer or the public may
reach it -- the same fail-closed direction, one level up. At any other door
the route is `DENY`, and the guard answers "not found": the console does
not have an /api/admin that refuses customers, it has no /api/admin.
"""
from __future__ import annotations

import re
from typing import NamedTuple

from app import surfaces

# Sentinels. `PUBLIC` needs no session at all; `ANY` needs a session but no
# particular permission; `ADMIN` needs the admin role; `DENY` is the
# fail-closed default.
PUBLIC = "@public"
ANY = "@any"
ADMIN = "@admin"
DENY = "@deny"
# `NODE` needs no session either -- and must not have one: it is a node's
# agent calling, and the route itself checks the node token
# (app/agent_api.py). A browser cookie never opens one of these.
NODE = "@node"


# Where a rule exists. Nearly everything is the panel's and nobody else's.
PANEL_ONLY = frozenset({surfaces.PANEL})
# Signing in, out and looking after your own account: every door with a
# sign-in needs these, and each keeps its own sessions.
SIGN_IN = surfaces.SIGN_IN
CONFIG_ONLY = frozenset({surfaces.CONFIG})
CONSOLE_ONLY = frozenset({surfaces.CONSOLE})
HOME_ONLY = frozenset({surfaces.HOME})
# The dashboard's own routes (app/dashboard.py): read only, every one. Who
# may open the address is surfaces.account_allowed; which section each role
# is shown is decided in the route (dashboard.SECTIONS).
DASH_ONLY = frozenset({surfaces.DASH})
# A server's own routes that its customer has at the console as well as the
# house has at the panel. Which SERVERS each door has is not decided here
# but by the wall (app/wall.py): the panel's are the house's, the console's
# are the signed-in customer's own, and the two sets never meet. A route is
# added to this set only after it has been read for what it says about the
# machine and about other servers.
PANEL_AND_CONSOLE = frozenset({surfaces.PANEL, surfaces.CONSOLE})
# A server's routes that staff also have at the support address -- on the
# one sold server a customer's grant has let them into, and with only the
# permissions of that grant's level (app/support.py). The wall decides the
# server, as above; these say which routes exist there at all.
PANEL_CONSOLE_SUPPORT = frozenset({surfaces.PANEL, surfaces.CONSOLE, surfaces.SUPPORT})
PANEL_AND_SUPPORT = frozenset({surfaces.PANEL, surfaces.SUPPORT})
SUPPORT_ONLY = frozenset({surfaces.SUPPORT})
EVERYWHERE = frozenset(surfaces.ALL)


class Rule(NamedTuple):
    method: str          # "*" for any
    pattern: re.Pattern
    permission: str
    scoped: bool         # does the {server_id} in the path have to be in scope
    doors: frozenset[str] = PANEL_ONLY


def _r(method: str, path: str, permission: str, scoped: bool = False,
       doors: frozenset[str] = PANEL_ONLY) -> Rule:
    """Build a rule from a FastAPI-style path.

    `{name}` becomes a segment wildcard, so the table reads like the route
    table it mirrors rather than like a wall of regex.
    """
    escaped = re.escape(path)
    escaped = re.sub(r"\\\{[a-z_]+\\\}", r"[^/]+", escaped)
    return Rule(method.upper(), re.compile(f"^{escaped}$"), permission, scoped,
                frozenset(doors))


# Order matters: the first match wins, so the specific rules come before
# the catch-alls for the same prefix.
RULES: list[Rule] = [
    # --- open, because they are what the login screen itself needs ------
    _r("GET", "/api/healthz", PUBLIC, doors=EVERYWHERE),
    # The public status page: off (404) until an admin switches it on, and
    # then only the servers they chose (app/statuspage.py).
    _r("GET", "/api/status", PUBLIC,
       doors=frozenset({surfaces.PANEL, surfaces.HOME})),
    # The home page (app/storefront.py): what is for sale, the legal
    # documents' current versions, who sells. Nobody signs in there.
    _r("GET", "/api/home", PUBLIC, doors=HOME_ONLY),
    _r("GET", "/api/home/legal/{document}", PUBLIC, doors=HOME_ONLY),
    # Reporting abuse (app/abuse.py): anybody, with the "are you a person"
    # check when it is set up, and a few an hour from one network.
    _r("GET", "/api/home/report", PUBLIC, doors=HOME_ONLY),
    _r("POST", "/api/home/report", PUBLIC, doors=HOME_ONLY),
    # The dashboard (app/dashboard.py): read only. Any account the address
    # lets in; the route says which sections its role is shown.
    _r("GET", "/api/dash", ANY, doors=DASH_ONLY),
    _r("GET", "/api/dash/servers", ANY, doors=DASH_ONLY),
    _r("GET", "/api/dash/machines", ANY, doors=DASH_ONLY),
    _r("GET", "/api/dash/revenue", ANY, doors=DASH_ONLY),
    _r("GET", "/api/dash/revenue/compare", ANY, doors=DASH_ONLY),
    _r("GET", "/api/dash/orders", ANY, doors=DASH_ONLY),
    _r("GET", "/api/dash/alerts", ANY, doors=DASH_ONLY),
    # The support address (app/support.py, app/abuse.py): tickets, and a
    # customer's server under that customer's grant. Any account the address
    # lets in; each route says which roles may do what. The server itself is
    # reached through the shared server routes above, never through these.
    _r("GET", "/api/support", ANY, doors=SUPPORT_ONLY),
    _r("GET", "/api/support/tickets", ANY, doors=SUPPORT_ONLY),
    _r("GET", "/api/support/tickets/{number}", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/tickets/{number}/reply", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/tickets/{number}/set", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/tickets/{number}/ask", ANY, doors=SUPPORT_ONLY),
    # Reports of abuse: the owner and admins (app/abuse.py says so); the
    # owner's emergency access, with a fresh code each time.
    _r("GET", "/api/support/reports", ANY, doors=SUPPORT_ONLY),
    _r("GET", "/api/support/reports/{number}", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/reports/{number}/link", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/reports/{number}/decide", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/reports/{number}/release", ANY, doors=SUPPORT_ONLY),
    _r("GET", "/api/support/servers", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/emergency", ANY, doors=SUPPORT_ONLY),
    _r("POST", "/api/support/emergency/end", ANY, doors=SUPPORT_ONLY),
    # What staff see of the server a grant let them into (the guard has
    # found the grant before this is asked).
    _r("GET", "/api/instances/{server_id}/support", "server.view", True,
       doors=SUPPORT_ONLY),
    _r("POST", "/api/auth/login", PUBLIC, doors=SIGN_IN),
    # The first account, made with the setup code from the server log.
    # At the panel only: an install is not set up from a public address.
    _r("POST", "/api/auth/setup", PUBLIC),
    # the code step (challenge-bound)
    _r("POST", "/api/auth/login/2fa", PUBLIC, doors=SIGN_IN),
    # answers "are you logged in"
    _r("GET", "/api/auth/session", PUBLIC, doors=SIGN_IN),
    _r("POST", "/api/auth/logout", ANY, doors=SIGN_IN),
    # changing your OWN password
    _r("POST", "/api/auth/password", ANY, doors=SIGN_IN),
    # Your own two-factor sign-in and API tokens (app/access.py). The guard
    # refuses everything under /api/auth to an API token. Two-factor is the
    # account's, wherever it signs in; API tokens are a panel feature.
    _r("GET", "/api/auth/2fa", ANY, doors=SIGN_IN),
    _r("POST", "/api/auth/2fa/setup", ANY, doors=SIGN_IN),
    _r("POST", "/api/auth/2fa/enable", ANY, doors=SIGN_IN),
    _r("POST", "/api/auth/2fa/disable", ANY, doors=SIGN_IN),
    _r("POST", "/api/auth/2fa/recovery", ANY, doors=SIGN_IN),
    _r("GET", "/api/auth/tokens", ANY),
    _r("POST", "/api/auth/tokens", ANY),
    _r("DELETE", "/api/auth/tokens/{token_id}", ANY),
    # Where your own account is signed in, and signing a device out.
    _r("GET", "/api/auth/devices", ANY, doors=SIGN_IN),
    _r("POST", "/api/auth/devices/end-others", ANY, doors=SIGN_IN),
    _r("DELETE", "/api/auth/devices/{device_id}", ANY, doors=SIGN_IN),

    # --- a customer's account, before there is one (app/accounts.py) ----
    # Open, and at the console only: asking for an account, the emailed
    # link, a forgotten password. None of them says whether an address has
    # an account, and each is counted per network and per mailbox.
    _r("GET", "/api/account/options", PUBLIC, doors=CONSOLE_ONLY),
    _r("POST", "/api/account/signup", PUBLIC, doors=CONSOLE_ONLY),
    _r("POST", "/api/account/link", PUBLIC, doors=CONSOLE_ONLY),
    _r("POST", "/api/account/finish", PUBLIC, doors=CONSOLE_ONLY),
    _r("POST", "/api/account/reset", PUBLIC, doors=CONSOLE_ONLY),
    _r("POST", "/api/account/reset/finish", PUBLIC, doors=CONSOLE_ONLY),
    # Stripe's notices (app/paynotices.py). No session to check: the proof
    # is the signature on the body, and it is the route that checks it.
    _r("POST", "/api/hooks/stripe/{mode}", PUBLIC, doors=CONSOLE_ONLY),

    # --- the console: a customer's allowances, and making a server in one
    # (the routes look everything up as the caller's own) ----------------
    _r("GET", "/api/console/overview", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/loaders", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/allowances/{allowance_id}/server", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/servers/{server_id}", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/servers/{server_id}/start-over", ANY, doors=CONSOLE_ONLY),
    # A customer's own server, past what the house panel's routes give it:
    # its name, what happened to it, the world reset and a version change in
    # place (each looks the server up as the caller's own, and the version
    # change sizes the heap from the plan, never from the customer).
    _r("POST", "/api/console/servers/{server_id}/name", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/servers/{server_id}/activity", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/servers/{server_id}/worlds/reset", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/servers/{server_id}/version", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/jobs", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/jobs/{job_id}", ANY, doors=CONSOLE_ONLY),
    # Ordering (app/orders.py): every order is looked up as the caller's own.
    _r("GET", "/api/console/shop", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/shop/quote", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/orders", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/orders", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/orders/{number}", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/orders/{number}/pay", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/orders/{number}/cancel", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/orders/{number}/check", ANY, doors=CONSOLE_ONLY),
    # What the caller's own subscriptions are waiting for, and "Pay now"
    # (app/billing.py).
    _r("GET", "/api/console/billing", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/pay", ANY, doors=CONSOLE_ONLY),
    # Cancelling and resuming, the card on file (Stripe's portal), and the
    # invoices with their PDFs (app/billing.py). Each finds the caller's own.
    _r("POST", "/api/console/billing/{number}/cancel", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/resume", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/card", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/billing/invoices", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/invoices/{invoice_id}/pdf", ANY, doors=CONSOLE_ONLY),
    # Changing the plan (app/planchange.py): what it can move to, what a
    # move comes to, yes, Stripe's page for its charge, and taking it back.
    _r("GET", "/api/console/billing/{number}/plans", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/quote", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/change", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/change/pay", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/change/withdraw", ANY, doors=CONSOLE_ONLY),
    # Money back (app/refunds.py): the first order's refund, and withdrawal
    # under the EU's 14-day rule. Each finds the caller's own.
    _r("POST", "/api/console/billing/{number}/refund", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/billing/{number}/withdraw", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/legal/{document}", ANY, doors=CONSOLE_ONLY),
    # Support (app/support.py): the caller's own tickets, the access switch
    # on one, and what staff did on the caller's servers.
    _r("GET", "/api/console/tickets", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/tickets", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/tickets/{number}", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/tickets/{number}/reply", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/tickets/{number}/close", ANY, doors=CONSOLE_ONLY),
    _r("POST", "/api/console/tickets/{number}/access", ANY, doors=CONSOLE_ONLY),
    _r("GET", "/api/console/support-log", ANY, doors=CONSOLE_ONLY),

    # --- the node agents (node token, checked in the route) -------------
    _r("GET", "/api/agent/servers", NODE),
    _r("POST", "/api/agent/events", NODE),
    _r("POST", "/api/agent/sftp-auth", NODE),

    # --- admin only ----------------------------------------------------
    _r("*", "/api/admin/nodes", ADMIN),
    _r("GET", "/api/admin/nodes/{node_id}/system", ADMIN),
    _r("POST", "/api/admin/nodes/{node_id}/certificate", ADMIN),
    _r("*", "/api/admin/users", ADMIN),
    _r("*", "/api/admin/users/{username}", ADMIN),
    _r("*", "/api/admin/users/{username}/password", ADMIN),
    # Who owns the install. The route itself asks for an owner and their
    # password again; ADMIN here is the floor, not the whole check.
    _r("POST", "/api/admin/users/{username}/owner", ADMIN),
    _r("*", "/api/admin/users/{username}/sessions", ADMIN),
    _r("*", "/api/admin/users/{username}/2fa", ADMIN),
    _r("*", "/api/admin/users/{username}/servers", ADMIN),
    _r("*", "/api/admin/users/{username}/servers/{server_id}", ADMIN),
    _r("*", "/api/admin/tokens", ADMIN),
    _r("*", "/api/admin/tokens/{token_id}", ADMIN),
    _r("GET", "/api/instances/{server_id}/access", ADMIN),
    _r("GET", "/api/admin/audit", ADMIN),
    _r("*", "/api/admin/status-page", ADMIN),
    _r("*", "/api/admin/join-host", ADMIN),
    _r("GET", "/api/admin/audit/actions", ADMIN),
    _r("GET", "/api/admin/permissions", ADMIN),

    # --- the config address: the owner's, and nobody else's ---------------
    # The machine's RAM split (app/pools.py). ADMIN here is the floor; the
    # routes themselves ask for an owner and a fresh two-factor code.
    _r("GET", "/api/config/pools", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/pools/{node_id}", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/pools/{node_id}", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/pools/{node_id}/network", ADMIN, doors=CONFIG_ONLY),
    # Customers and their allowances. ADMIN is the floor: each route asks for
    # the owner, and the ones that change something for a fresh code.
    _r("GET", "/api/config/customers", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/customers/invite", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/customers/{user_id}/billing", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/orders", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/subscriptions", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/subscriptions/{sub_id}/compare", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/subscriptions/{sub_id}/more-time", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/subscriptions/{sub_id}/prices", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/subscriptions/{sub_id}/move", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/subscriptions/{sub_id}/call-off", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/subscriptions/{sub_id}/money", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/subscriptions/{sub_id}/refund", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/disputes", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/disputes/{dispute_id}", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/disputes/{dispute_id}/refund-and-end", ADMIN,
       doors=CONFIG_ONLY),
    _r("POST", "/api/config/allowances", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/allowances/{allowance_id}", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/allowances/{allowance_id}/server", ADMIN, doors=CONFIG_ONLY),
    # A fresh code unlocks the session for ten minutes (app/unlock.py); the
    # business's settings (app/settings.py) and the keys other services
    # issue, sealed and never read back (app/vault.py).
    _r("GET", "/api/config/unlock", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/unlock", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/unlock", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/settings", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/settings", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/keys", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/keys/{name}", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/keys/{name}", ADMIN, doors=CONFIG_ONLY),
    # Stripe: what is connected, and connecting it (app/stripelink.py).
    _r("GET", "/api/config/payments", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/payments/{mode}/check", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/payments/{mode}/connect", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/payments/{mode}/missed", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/payments/rules", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/alerts", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/alerts/test", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/backups", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/backups/start", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/backups/run", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/backups/drill", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/payments/notices", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/payments/notices/{notice_id}/again", ADMIN, doors=CONFIG_ONLY),
    # What is for sale (app/catalogue.py): plans, their prices, coupons.
    _r("GET", "/api/config/plans", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/plans", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/plans/{plan_id}", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/plans/{plan_id}", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/plans/{plan_id}/prices", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/prices/{price_id}", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/coupons", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/coupons", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/coupons/{coupon_id}", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/coupons/{coupon_id}", ADMIN, doors=CONFIG_ONLY),
    # Announcements (app/notices.py), legal documents (app/legal.py), and a
    # test of the mail settings.
    _r("GET", "/api/config/notices", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/notices", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/notices/{notice_id}", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/notices/{notice_id}", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/legal", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/legal/{document}", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/legal/{document}", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/mail/test", ADMIN, doors=CONFIG_ONLY),
    # Who works at the business addresses (app/staff.py): every change needs
    # a fresh code of its own. And the log of what was done at them.
    _r("GET", "/api/config/staff", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/staff", ADMIN, doors=CONFIG_ONLY),
    _r("PUT", "/api/config/staff/{username}", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/staff/{username}", ADMIN, doors=CONFIG_ONLY),
    _r("POST", "/api/config/staff/{username}/password", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/staff/{username}/2fa", ADMIN, doors=CONFIG_ONLY),
    _r("DELETE", "/api/config/staff/{username}/sessions", ADMIN, doors=CONFIG_ONLY),
    _r("GET", "/api/config/log", ADMIN, doors=CONFIG_ONLY),

    # --- reading the fleet ---------------------------------------------
    _r("GET", "/api/health", ANY),
    _r("GET", "/api/instances", ANY),
    _r("GET", "/api/nodes/memory", ANY),
    _r("GET", "/api/nodes/ports", ANY),
    _r("POST", "/api/fleet/seen", ANY),
    _r("GET", "/api/fleet/groups", ANY),
    _r("GET", "/api/fleet/history", ANY),      # filtered to the caller's scope
    _r("GET", "/api/fleet/events", ANY),       # filtered to the caller's scope
    _r("POST", "/api/fleet/groups", "racks.manage"),
    _r("POST", "/api/fleet/groups/plan", "racks.manage"),
    _r("DELETE", "/api/fleet/groups/{group_id}", "racks.manage"),
    _r("POST", "/api/fleet/assign", "racks.manage"),

    # --- one server: power ---------------------------------------------
    _r("GET", "/api/instances/{server_id}", "server.view", True),
    _r("DELETE", "/api/instances/{server_id}", "server.delete", True),
    _r("POST", "/api/instances/{server_id}/action/{action}", "server.power", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/stats", "server.view", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/history", "server.view", True),
    _r("GET", "/api/instances/{server_id}/jar", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/voicechat", "server.view", True),
    _r("POST", "/api/instances/{server_id}/voicechat", "config.edit", True),
    _r("POST", "/api/instances/{server_id}/jar/update", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/port", "server.view", True),
    _r("POST", "/api/instances/{server_id}/port", "tune.apply", True),
    # Every port the server opens, add-ons included (app/ports.py). Moving one
    # edits that add-on's own config file, so it is a config edit.
    _r("GET", "/api/instances/{server_id}/ports", "server.view", True),
    _r("POST", "/api/instances/{server_id}/ports", "config.edit", True),
    # The address players join by (app/addresses.py).
    _r("POST", "/api/instances/{server_id}/address", "config.edit", True),
    # Memory: the total or the heap, whichever a person fixes (app/heap.py).
    _r("POST", "/api/instances/{server_id}/memory", "tune.apply", True),
    # The world: what is there, and starting it over (app/worlds.py). The
    # permission that deletes a server is the one that deletes its world.
    _r("GET", "/api/instances/{server_id}/worlds", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/worlds/reset", "server.delete", True),

    # --- console --------------------------------------------------------
    _r("GET", "/api/instances/{server_id}/console", "console.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/console/socket", "console.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/console/stream", "console.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    # The websocket the browser follows the console on (checked in the
    # handler itself: a websocket never passes through the http guard).
    _r("GET", "/api/instances/{server_id}/console/ws", "console.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/logs", "console.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/command", "console.command", True,
       doors=PANEL_CONSOLE_SUPPORT),

    # --- files ----------------------------------------------------------
    _r("GET", "/api/instances/{server_id}/files", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/files/read", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/files/download", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/transfer", "files.read", True,
       doors=PANEL_AND_SUPPORT),
    _r("GET", "/api/instances/{server_id}/files/search", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/files/usage", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/write", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/create", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/delete", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/rename", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/extract", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/upload", "files.write", True,
       doors=PANEL_AND_SUPPORT),
    # The console's upload: the file's bytes are the request's body and go
    # straight on to the machine, never held here (the public process has
    # no disk to hold them on). The multipart upload above spools to disk,
    # and transfer hands out a link that names the machine: neither is the
    # console's.
    _r("POST", "/api/instances/{server_id}/files/upload-stream", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/move", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/files/compress", "files.write", True,
       doors=PANEL_CONSOLE_SUPPORT),

    # --- mods and plugins -----------------------------------------------
    _r("GET", "/api/instances/{server_id}/mods", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/mods/updates", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/mods/installed", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/mods/dependencies", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/mods/icons", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/mods/identify", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/mods/resolve", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/mods/add", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/mods/toggle", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/mods/bulk-toggle", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/mods/delete", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/plugins/add", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/plugins/resolve", "mods.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/plugins/audit", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/switch-pack-version", "mods.manage", True),
    _r("POST", "/api/instances/{server_id}/client-scan", "server.view", True),
    _r("POST", "/api/instances/{server_id}/client-scan/apply", "mods.manage", True),

    # --- configs --------------------------------------------------------
    _r("GET", "/api/instances/{server_id}/configs", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/configs/read", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/configs/write", "config.edit", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("GET", "/api/instances/{server_id}/properties", "files.read", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/properties", "config.edit", True,
       doors=PANEL_CONSOLE_SUPPORT),

    # --- players --------------------------------------------------------
    _r("GET", "/api/instances/{server_id}/players", "server.view", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/players/action", "players.manage", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/players/bulk", "players.manage", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/players/note", "players.manage", True,
       doors=PANEL_CONSOLE_SUPPORT),
    _r("POST", "/api/instances/{server_id}/players/whitelist-mode",
       "players.manage", True, doors=PANEL_CONSOLE_SUPPORT),

    # --- backups --------------------------------------------------------
    _r("GET", "/api/instances/{server_id}/backups", "server.view", True),
    _r("POST", "/api/instances/{server_id}/backups", "backups.make", True),
    _r("POST", "/api/instances/{server_id}/backups/{snap_id}/restore",
       "backups.restore", True),

    # --- diagnosis, tuning, repair --------------------------------------
    _r("GET", "/api/instances/{server_id}/diagnose", "server.view", True),
    _r("GET", "/api/instances/{server_id}/crash-review", "server.view", True),
    _r("POST", "/api/instances/{server_id}/deep-scan", "server.view", True),
    _r("POST", "/api/instances/{server_id}/smoke-test", "server.power", True),
    _r("POST", "/api/instances/{server_id}/repair", "mods.manage", True),
    _r("GET", "/api/instances/{server_id}/spark", "server.view", True),
    _r("GET", "/api/instances/{server_id}/perf", "server.view", True),
    _r("POST", "/api/instances/{server_id}/mods/blocked", "mods.manage", True),
    _r("POST", "/api/instances/{server_id}/perf/apply", "tune.apply", True),
    _r("POST", "/api/instances/{server_id}/cpu", "tune.apply", True),
    _r("POST", "/api/instances/{server_id}/autostart", "tune.apply", True),
    _r("GET", "/api/instances/{server_id}/lifecycle", "server.view", True),
    _r("GET", "/api/instances/{server_id}/schedules", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/schedules", "schedules.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/schedules/preset", "schedules.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("PATCH", "/api/instances/{server_id}/schedules/{schedule_id}", "schedules.manage", True,
       doors=PANEL_AND_CONSOLE),
    _r("DELETE", "/api/instances/{server_id}/schedules/{schedule_id}", "schedules.manage",
       True, doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/schedules/{schedule_id}/run", "schedules.manage",
       True, doors=PANEL_AND_CONSOLE),
    # Only works out when a cron line runs next: no server, nothing kept.
    _r("GET", "/api/schedules/preview", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/worldbackups", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/worldbackups", "backups.make", True,
       doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/worldbackups/settings", "server.view", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/worldbackups/settings", "backups.make", True,
       doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/worldbackups/{snapshot_id}/restore",
       "backups.restore", True, doors=PANEL_AND_CONSOLE),
    _r("DELETE", "/api/instances/{server_id}/worldbackups/{snapshot_id}", "backups.restore",
       True, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/instances/{server_id}/worldbackups/{snapshot_id}/download",
       "backups.make", True, doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/instances/{server_id}/lifecycle", "tune.apply", True),
    _r("POST", "/api/instances/{server_id}/perf/install", "mods.manage", True),
    _r("POST", "/api/instances/{server_id}/pregen", "console.command", True),
    _r("POST", "/api/instances/{server_id}/spark/install", "mods.manage", True),
    _r("POST", "/api/instances/{server_id}/spark/health", "console.command", True),
    _r("POST", "/api/instances/{server_id}/spark/profile", "console.command", True),
    _r("POST", "/api/instances/{server_id}/fix/dependency", "mods.manage", True),
    _r("GET", "/api/instances/{server_id}/optimize", "server.view", True),
    _r("POST", "/api/instances/{server_id}/optimize", "tune.apply", True),
    _r("POST", "/api/instances/{sid}/optimize/advice", "server.view", True),
    _r("POST", "/api/instances/{server_id}/fix/accept-eula", "config.edit", True),
    _r("POST", "/api/instances/{server_id}/fix/java", "tune.apply", True),
    _r("POST", "/api/instances/{server_id}/fix/set-ram", "tune.apply", True),
    _r("POST", "/api/instances/{server_id}/fix/versions", "mods.manage", True),
    _r("POST", "/api/instances/{server_id}/loader/reinstall", "tune.apply", True),
    _r("POST", "/api/instances/{server_id}/export", "files.read", True),
    # Reading and downloading the pack a server was rolled from is the same
    # permission as exporting it: both hand back what is installed. It is
    # deliberately NOT gated on `roulette.use` -- that is the right to spend
    # somebody's catalogue quota dealing new hands, not the right to look at
    # a server you already have.
    _r("GET", "/api/instances/{server_id}/roll", "server.view", True),
    _r("GET", "/api/instances/{server_id}/roll-export", "files.read", True),

    # The assistant can change a server, so it needs what it would change.
    _r("POST", "/api/instances/{server_id}/ai/analyse", "server.view", True),
    _r("POST", "/api/instances/{server_id}/ai/crash-review", "server.view", True),
    _r("POST", "/api/instances/{server_id}/ai/apply", "tune.apply", True),
    _r("POST", "/api/instances/{server_id}/ai/autofix", "tune.apply", True),

    # --- making servers -------------------------------------------------
    _r("POST", "/api/install/modpack", "server.create"),
    _r("POST", "/api/install/preflight", "server.create"),
    _r("POST", "/api/provision/server", "server.create"),

    # --- the catalogue: read-only, and useless without somewhere to put
    #     what you find, so any signed-in user may browse ----------------
    _r("GET", "/api/browse/modpacks", ANY),
    _r("GET", "/api/browse/mods", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/browse/plugins", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/modpacks/{mod_id}", ANY),
    _r("GET", "/api/modpacks/{mod_id}/files", ANY),
    _r("GET", "/api/modpacks/{mod_id}/description", ANY),
    _r("GET", "/api/mods/{source}/{project_id}/versions", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/mods/{source}/{project_id}/detail", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/plugins/{project_id}/versions", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/plugins/meta", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/plugins/starter", ANY, doors=PANEL_AND_CONSOLE),
    _r("GET", "/api/loaders", ANY),
    _r("GET", "/api/loaders/{family}", ANY),
    _r("GET", "/api/meta/minecraft-versions", ANY),
    _r("GET", "/api/meta/categories", ANY),
    _r("GET", "/api/host/specs", ANY),
    _r("GET", "/api/players/lookup", ANY, doors=PANEL_AND_CONSOLE),
    _r("POST", "/api/diagnose/dependency", ANY),
    _r("GET", "/api/diagnose/dependency/{mod_id}", ANY),
    _r("GET", "/api/browse/modpacks/modrinth", ANY),
    _r("GET", "/api/modpacks/{mod_id}/files/{file_id}/plan", ANY),
    _r("GET", "/api/loaders/{family}/versions", ANY),

    # --- roulette -------------------------------------------------------
    _r("GET", "/api/roulette/meta", ANY),
    _r("POST", "/api/roulette/roll", "roulette.use"),
    _r("POST", "/api/roulette/reroll", "roulette.use"),
    _r("POST", "/api/roulette/pool", "roulette.use"),
    _r("POST", "/api/roulette/export", "roulette.use"),
    _r("GET", "/api/roulette/export/{roll_id}", "roulette.use"),
    _r("POST", "/api/roulette/preview-export", "roulette.use"),
    _r("POST", "/api/roulette/install", "server.create"),

    # --- jobs: a job is followed by whoever started it, and the id is
    #     unguessable, so a session is the bar ---------------------------
    _r("GET", "/api/jobs", ANY),
    _r("GET", "/api/jobs/{job_id}", ANY),
    _r("GET", "/api/jobs/{job_id}/events", ANY),
    _r("POST", "/api/jobs/{job_id}/cancel", ANY),

    # --- uploads, exports, cache ---------------------------------------
    _r("GET", "/api/uploads", "server.create"),
    _r("POST", "/api/uploads/modpack", "server.create"),
    _r("DELETE", "/api/uploads/{upload_id}", "server.create"),
    _r("GET", "/api/exports/{filename}", ANY),
    _r("GET", "/api/cache", ADMIN),
    _r("POST", "/api/cache/prune", ADMIN),
    _r("GET", "/api/updates", ANY),
    _r("POST", "/api/updates/check", ANY),

    # --- the client-only decision list ---------------------------------
    _r("GET", "/api/whitelist", ANY),
    _r("POST", "/api/whitelist", "mods.manage"),
    _r("DELETE", "/api/whitelist/{key}", "mods.manage"),
    _r("POST", "/api/whitelist/check", ANY),
    _r("POST", "/api/whitelist/clear", "mods.manage"),
    _r("GET", "/api/whitelist/export", ANY),
    _r("POST", "/api/whitelist/import", "mods.manage"),

    # --- the assistant's own settings ----------------------------------
    _r("GET", "/api/ai/status", ANY),
    _r("GET", "/api/ai/models", ANY),
    _r("GET", "/api/ai/endpoints", ANY),
    _r("GET", "/api/ai/tuning", ANY),
    _r("POST", "/api/ai/endpoint", ADMIN),
    _r("POST", "/api/ai/pull", ADMIN),
    _r("POST", "/api/ai/warm", ADMIN),
    _r("POST", "/api/ai/tuning", ADMIN),
]

# Where the server id sits in a path, for the scope check.
_SERVER_ID = re.compile(r"^/api/instances/([^/]+)")


def server_id_of(path: str) -> str | None:
    m = _SERVER_ID.match(path or "")
    return m.group(1) if m else None


def rule_for(method: str, path: str) -> Rule | None:
    """The rule a request falls under, whatever door it came in by."""
    method = (method or "GET").upper()
    path = (path or "").rstrip("/") or "/"
    for rule in RULES:
        if rule.method not in ("*", method):
            continue
        if rule.pattern.match(path):
            return rule
    return None


def required(method: str, path: str,
             door: str | None = surfaces.PANEL) -> tuple[str, bool]:
    """(permission, scoped) for one request at one door. DENY if nothing
    matches, or if the rule that matches does not exist at that door.

    The door is checked on the FIRST rule that matches, not by searching on
    for one that allows it: a catch-all further down must not be able to
    open at the console what a specific rule kept to the panel.
    """
    rule = rule_for(method, path)
    if rule is None or door not in rule.doors:
        return DENY, False
    return rule.permission, rule.scoped


def doors_of(method: str, path: str) -> frozenset[str]:
    """The doors a route exists at; empty for a route with no rule."""
    rule = rule_for(method, path)
    return rule.doors if rule else frozenset()
