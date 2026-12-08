#!/usr/bin/env python3
"""The front doors: which address is which panel, and who is believed.

`app/surfaces.py` decides, before any route runs, which door a request came
in by, which cookie is a session there, which accounts may hold one, and
whether the request was started by a page of ours. Every one of those is a
wall between a customer and the owner's config panel, so each is pinned
here on its own, without a server.

Also here: the public process really does not carry the private doors'
routes (checked in a child process, because the pruning happens at import).

Offline. No network, no Docker.

    python3 dev/tools/test_surfaces.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

_TMP = tempfile.mkdtemp(prefix="bf-surfaces-")
os.environ["STATE_DIR"] = _TMP
os.environ.setdefault("DATA_DIR", _TMP)
os.environ.setdefault("CACHE_DIR", str(pathlib.Path(_TMP) / "cache"))
for _name in ("BLESSFORGE_HOSTS", "BLESSFORGE_SERVE", "TRUSTED_PROXIES"):
    os.environ.pop(_name, None)

from app import policy, surfaces  # noqa: E402

out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""))


def raises(fn, *a):
    try:
        fn(*a)
    except surfaces.SurfaceConfigError:
        return True
    return False


class _Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def conn(peer="203.0.113.9", scheme="http", cookies=None, **headers):
    """A request as surfaces reads one: peer, scheme, lower-cased headers."""
    heads = {k.lower().replace("_", "-"): v for k, v in headers.items()}
    return _Obj(client=_Obj(host=peer), url=_Obj(scheme=scheme), headers=heads,
                cookies=cookies or {})


HOSTS = ("home=example.com,home=www.example.com,console=console.example.com,"
         "panel=panel.example.com,config=config.example.com,dash=dash.example.com,"
         "support=support.example.com")

# --- 1. one panel, as every install was -------------------------------------
surfaces.configure(hosts="", serve="", proxies="")
check("with no addresses set there is one door, the panel",
      surfaces.served() == frozenset({"panel"}) and not surfaces.split())
check("any host is the panel then",
      surfaces.of(conn(host="192.168.1.20:8710")) == "panel"
      and surfaces.of(conn(host="whatever.example")) == "panel")
check("the session cookie keeps its old name", surfaces.cookie_name("panel", False) == "bf_session"
      and surfaces.cookie_name("panel", True) == "bf_session")
check("a proxy on the home network is believed, as before",
      surfaces.client_ip(conn(peer="192.168.1.5", x_forwarded_for="198.51.100.7")) == "198.51.100.7")
check("a stranger's forwarded header is not, even there",
      surfaces.client_ip(conn(peer="203.0.113.9", x_forwarded_for="1.2.3.4")) == "203.0.113.9")
check("no HSTS for a home box", "Strict-Transport-Security"
      not in surfaces.security_headers("panel", True))
check("one panel behind the house's proxy: the forwarded name counts as ours",
      surfaces.cross_site(conn(peer="203.0.113.9", host="127.0.0.1:8710",
                               x_forwarded_host="mc.example.org",
                               origin="https://mc.example.org")) is None)
check("...and another site is still refused there",
      surfaces.cross_site(conn(host="192.168.1.20:8710",
                               origin="http://evil.example.net")) is not None)
check("a plain-HTTP box is reached by its own address",
      surfaces.cross_site(conn(host="192.168.1.20:8710",
                               origin="http://192.168.1.20:8710")) is None)

# --- 2. reading the settings ---------------------------------------------------
parsed = surfaces.parse_hosts(HOSTS)
check("each address has one door", parsed["console.example.com"] == "console"
      and parsed["example.com"] == "home" and parsed["www.example.com"] == "home")
check("one address for two doors is refused",
      raises(surfaces.parse_hosts, "panel=a.example.com,console=a.example.com"))
check("an unknown door is refused", raises(surfaces.parse_hosts, "admin=a.example.com"))
check("a pair with no host is refused", raises(surfaces.parse_hosts, "panel"))
check("a host that is not a host is refused", raises(surfaces.parse_hosts, "panel=http://x/"))
check("host names are compared without case, default port or trailing dot",
      surfaces.norm_host("Panel.Example.COM.") == "panel.example.com"
      and surfaces.norm_host("panel.example.com:443") == "panel.example.com")
check("serve: public is home and the console",
      surfaces.parse_serve("public") == frozenset({"home", "console"}))
check("serve: private is the other four",
      surfaces.parse_serve("private") == frozenset({"panel", "config", "dash", "support"}))
check("serve: blank is every door", surfaces.parse_serve("") == frozenset(surfaces.ALL))
check("serve: an unknown door is refused", raises(surfaces.parse_serve, "panel,nope"))
check("proxies: a bad network is refused", raises(surfaces.parse_proxies, "10.0.0.0/33"))
check("proxies: none means nobody", surfaces.parse_proxies("none") == [])
check("a process serving doors that have no address is refused at start",
      raises(surfaces.configure, "panel=panel.example.com", "public", ""))

# --- 3. which door ----------------------------------------------------------------
surfaces.configure(hosts=HOSTS, serve="all", proxies="")
check("each address opens its own door",
      [surfaces.of(conn(host=h)) for h in (
          "example.com", "console.example.com", "panel.example.com",
          "config.example.com", "dash.example.com", "support.example.com")]
      == ["home", "console", "panel", "config", "dash", "support"])
check("an address that is not listed is nobody's",
      surfaces.of(conn(host="evil.example.net")) is None
      and surfaces.of(conn(host="203.0.113.50")) is None
      and surfaces.of(conn()) is None)
check("a port on a listed name is still that name",
      surfaces.of(conn(host="panel.example.com:8443")) == "panel")
check("a stranger cannot choose the door with X-Forwarded-Host",
      surfaces.of(conn(peer="203.0.113.9", host="console.example.com",
                       x_forwarded_host="config.example.com")) == "console")
check("the proxy on this machine can",
      surfaces.of(conn(peer="127.0.0.1", host="127.0.0.1:8710",
                       x_forwarded_host="config.example.com")) == "config")

surfaces.configure(hosts=HOSTS, serve="public", proxies="")
check("the public process answers home and the console only",
      surfaces.of(conn(host="console.example.com")) == "console"
      and surfaces.of(conn(host="example.com")) == "home")
check("...and the private addresses are nobody's there",
      all(surfaces.of(conn(host=f"{d}.example.com")) is None
          for d in ("panel", "config", "dash", "support")))
surfaces.configure(hosts=HOSTS, serve="private", proxies="")
check("the private process does not answer the console",
      surfaces.of(conn(host="console.example.com")) is None
      and surfaces.of(conn(host="config.example.com")) == "config")

# --- 4. who to believe about the connection ----------------------------------------
surfaces.configure(hosts=HOSTS, serve="all", proxies="")
check("split: only this machine is a trusted proxy by default",
      surfaces.peer_trusted(conn(peer="127.0.0.1"))
      and surfaces.peer_trusted(conn(peer="::1"))
      and not surfaces.peer_trusted(conn(peer="192.168.1.5"))
      and not surfaces.peer_trusted(conn(peer="203.0.113.9")))
check("an IPv4-mapped loopback peer is this machine too",
      surfaces.peer_trusted(conn(peer="::ffff:127.0.0.1")))
check("a stranger's X-Forwarded-For is ignored",
      surfaces.client_ip(conn(peer="203.0.113.9", x_forwarded_for="1.2.3.4")) == "203.0.113.9")
check("the proxy's is read from the right: what the proxy saw, not what was typed",
      surfaces.client_ip(conn(peer="127.0.0.1",
                              x_forwarded_for="6.6.6.6, 198.51.100.7")) == "198.51.100.7")
check("a stranger cannot claim HTTPS",
      not surfaces.is_https(conn(peer="203.0.113.9", x_forwarded_proto="https")))
check("the proxy can", surfaces.is_https(conn(peer="127.0.0.1", x_forwarded_proto="https")))
check("a direct TLS connection is HTTPS", surfaces.is_https(conn(scheme="https")))

surfaces.configure(hosts=HOSTS, serve="all", proxies="172.20.0.0/16")
check("named proxies are believed and nobody else is",
      surfaces.peer_trusted(conn(peer="172.20.0.3"))
      and not surfaces.peer_trusted(conn(peer="127.0.0.1")))
check("a chain of our own proxies is walked past",
      surfaces.client_ip(conn(peer="172.20.0.3",
                              x_forwarded_for="9.9.9.9, 198.51.100.7, 172.20.0.9")) == "198.51.100.7")
surfaces.configure(hosts=HOSTS, serve="all", proxies="none")
check("TRUSTED_PROXIES=none believes nobody, this machine included",
      not surfaces.peer_trusted(conn(peer="127.0.0.1"))
      and surfaces.client_ip(conn(peer="127.0.0.1", x_forwarded_for="1.2.3.4")) == "127.0.0.1")

# --- 5. cookies ---------------------------------------------------------------------
surfaces.configure(hosts=HOSTS, serve="all", proxies="")
names = {d: surfaces.cookie_name(d, True) for d in surfaces.SIGN_IN}
check("every door has its own cookie", len(set(names.values())) == len(names))
check("over HTTPS the cookie is __Host- bound to the address",
      all(n.startswith("__Host-bf_") for n in names.values()))
check("over plain HTTP the prefix is dropped (a browser would refuse it)",
      surfaces.cookie_name("console", False) == "bf_console")
check("the staff doors use SameSite=Strict",
      all(surfaces.cookie_samesite(d) == "strict" for d in ("config", "dash", "support")))
check("the panel and the console use Lax",
      surfaces.cookie_samesite("panel") == "lax" and surfaces.cookie_samesite("console") == "lax")

# --- 6. who may come in --------------------------------------------------------------
def acct(role="member", realm="house", owner=False, disabled=False):
    return {"username": "x", "role": role, "realm": realm, "owner": owner,
            "disabled": disabled}


ALLOWED = {
    # account            console panel config dash  support
    "customer": (acct("customer", "customer"), (True, False, False, False, False)),
    "guest":    (acct("guest"),                (False, True, False, False, False)),
    "member":   (acct("member"),               (False, True, False, False, False)),
    "operator": (acct("operator"),             (False, True, False, False, False)),
    "admin":    (acct("admin"),                (False, True, False, True, True)),
    "owner":    (acct("admin", owner=True),    (False, True, True, True, True)),
    "billing":  (acct("billing"),              (False, False, False, True, True)),
    "support":  (acct("support"),              (False, False, False, True, True)),
}
DOORS = ("console", "panel", "config", "dash", "support")
for name, (user, expect) in ALLOWED.items():
    got = tuple(surfaces.account_allowed(user, d) for d in DOORS)
    check(f"{name}: allowed at exactly the right doors", got == expect,
          f"expected {expect}, got {got}")
check("nobody signs in at home",
      not any(surfaces.account_allowed(u, "home") for u, _ in ALLOWED.values()))
check("a disabled account is allowed nowhere",
      not any(surfaces.account_allowed(acct("admin", owner=True, disabled=True), d)
              for d in surfaces.ALL))
check("no account, no door", not surfaces.account_allowed(None, "panel")
      and not surfaces.account_allowed(acct(), None))
check("a customer who somehow holds the admin role is still only a customer",
      not surfaces.account_allowed(acct("admin", "customer", owner=True), "panel")
      and not surfaces.account_allowed(acct("admin", "customer", owner=True), "config"))

# --- 7. requests another address started ---------------------------------------------
P = "panel.example.com"
check("our own page is let through",
      surfaces.cross_site(conn(host=P, origin=f"https://{P}",
                               sec_fetch_site="same-origin")) is None)
check("a typed address is let through",
      surfaces.cross_site(conn(host=P, sec_fetch_site="none")) is None)
check("another site is refused",
      surfaces.cross_site(conn(host=P, origin="https://evil.example.net",
                               sec_fetch_site="cross-site")) is not None)
check("a SIBLING address is refused: the console page calling the panel",
      surfaces.cross_site(conn(host=P, origin="https://console.example.com",
                               sec_fetch_site="same-site")) is not None)
check("...by Origin alone, for a browser without Sec-Fetch-Site",
      surfaces.cross_site(conn(host=P, origin="https://console.example.com")) is not None)
check("an Origin of `null` (a sandboxed frame, a file) is refused",
      surfaces.cross_site(conn(host=P, origin="null")) is not None)
check("Sec-Fetch-Site wins over a matching Origin: cross-site is refused",
      surfaces.cross_site(conn(host=P, origin=f"https://{P}",
                               sec_fetch_site="cross-site")) is not None)
check("...and same-origin is believed even when a proxy rewrote the Host header",
      surfaces.cross_site(conn(host="127.0.0.1:8710", origin=f"https://{P}",
                               sec_fetch_site="same-origin")) is None)
check("without it, an Origin that is not the address asked for is refused",
      surfaces.cross_site(conn(host="127.0.0.1:8710", origin=f"https://{P}")) is not None)
check("not a browser: neither header, nothing to refuse",
      surfaces.cross_site(conn(host=P)) is None and not surfaces.from_browser(conn(host=P)))
check("either header marks a browser",
      surfaces.from_browser(conn(host=P, origin=f"https://{P}"))
      and surfaces.from_browser(conn(host=P, sec_fetch_site="same-origin")))
check("a stranger's X-Forwarded-Host does not make their Origin ours",
      surfaces.cross_site(conn(peer="203.0.113.9", host=P, origin="https://evil.example.net",
                               x_forwarded_host="evil.example.net")) is not None)

# --- 8. what the browser is told ---------------------------------------------------
heads = surfaces.security_headers("console", True)
csp = heads["Content-Security-Policy"]
check("scripts from this address only, none inline",
      "script-src 'self'" in csp and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
      and "'unsafe-eval'" not in csp)
check("framing is refused twice over",
      "frame-ancestors 'none'" in csp and heads["X-Frame-Options"] == "DENY")
check("no plugins, no foreign base, forms post home",
      "object-src 'none'" in csp and "base-uri 'self'" in csp and "form-action 'self'" in csp)
check("no sniffing, no referrer to other sites",
      heads["X-Content-Type-Options"] == "nosniff" and heads["Referrer-Policy"] == "same-origin")
check("HTTPS is remembered once the addresses are split",
      heads.get("Strict-Transport-Security", "").startswith("max-age="))
check("...but never promised over plain HTTP",
      "Strict-Transport-Security" not in surfaces.security_headers("console", False))
check("HSTS does not reach sibling names (the game addresses are not ours to pin)",
      "includeSubDomains" not in heads.get("Strict-Transport-Security", ""))

# --- 9. the policy knows the doors ---------------------------------------------------
check("the admin routes exist at the panel",
      policy.required("GET", "/api/admin/users", "panel")[0] == policy.ADMIN)
for door in ("home", "console", "config", "dash", "support"):
    check(f"...and do not exist at {door}",
          policy.required("GET", "/api/admin/users", door)[0] == policy.DENY)
check("signing in exists at every door with a sign-in",
      all(policy.required("POST", "/api/auth/login", d)[0] == policy.PUBLIC
          for d in surfaces.SIGN_IN))
check("...and not at home", policy.required("POST", "/api/auth/login", "home")[0] == policy.DENY)
check("first-run setup is the panel's alone",
      policy.doors_of("POST", "/api/auth/setup") == frozenset({"panel"}))
check("a door that is not a door gets nothing",
      policy.required("GET", "/api/healthz", None)[0] == policy.DENY
      and policy.required("GET", "/api/auth/session", "nope")[0] == policy.DENY)
everywhere = [r for r in policy.RULES if r.doors == frozenset(surfaces.ALL)]
check("only the liveness probe is at every door",
      [r.pattern.pattern for r in everywhere] == [policy._r("GET", "/api/healthz", policy.PUBLIC).pattern.pattern],
      f"{len(everywhere)} rule(s)")
not_panel = [r for r in policy.RULES if "panel" not in r.doors]
at_config = [r for r in not_panel if r.doors == frozenset({"config"})]
at_console = [r for r in not_panel if r.doors == frozenset({"console"})]
at_home = [r for r in not_panel if r.doors == frozenset({"home"})]
at_dash = [r for r in not_panel if r.doors == frozenset({"dash"})]
at_support = [r for r in not_panel if r.doors == frozenset({"support"})]
check("the rules away from the panel are each at one address: config's, the console's, "
      "home's, the dashboard's or support's",
      len(at_config) + len(at_console) + len(at_home) + len(at_dash) + len(at_support)
      == len(not_panel),
      f"{[(r.method, r.pattern.pattern, sorted(r.doors)) for r in not_panel]}")
check("support's own: the front, the queue, a ticket and what staff do with it; reports "
      "of abuse, finding a server, and the owner's emergency access; each for any account "
      "the address lets in (app/support.py and app/abuse.py say which roles may do what); "
      "and the card of the server a grant let a request into, behind the grant",
      sorted((r.method, r.pattern.pattern, r.permission) for r in at_support) == sorted(
          [(m, policy._r(m, p, policy.ANY).pattern.pattern, policy.ANY) for m, p in (
              ("GET", "/api/support"), ("GET", "/api/support/tickets"),
              ("GET", "/api/support/tickets/{number}"),
              ("POST", "/api/support/tickets/{number}/reply"),
              ("POST", "/api/support/tickets/{number}/set"),
              ("POST", "/api/support/tickets/{number}/ask"),
              ("GET", "/api/support/reports"), ("GET", "/api/support/reports/{number}"),
              ("POST", "/api/support/reports/{number}/link"),
              ("POST", "/api/support/reports/{number}/decide"),
              ("POST", "/api/support/reports/{number}/release"),
              ("GET", "/api/support/servers"), ("POST", "/api/support/emergency"),
              ("POST", "/api/support/emergency/end"))]
          + [("GET", policy._r("GET", "/api/instances/{server_id}/support",
                               policy.ANY).pattern.pattern, "server.view")]),
      f"{[(r.method, r.pattern.pattern, r.permission) for r in at_support]}")
check("the dashboard's own are reads, every one, for any account the address lets in "
      "(app/dashboard.py says which sections each role is shown)",
      sorted((r.method, r.pattern.pattern, r.permission) for r in at_dash) == sorted(
          ("GET", policy._r("GET", p, policy.ANY).pattern.pattern, policy.ANY) for p in (
              "/api/dash", "/api/dash/servers", "/api/dash/machines", "/api/dash/revenue",
              "/api/dash/revenue/compare", "/api/dash/orders", "/api/dash/alerts")),
      f"{[(r.method, r.pattern.pattern) for r in at_dash]}")
check("home's own are open to anybody: what is for sale, a legal document, and reporting "
      "abuse (its form, and sending it)",
      sorted((r.method, r.pattern.pattern, r.permission) for r in at_home) == sorted([
          ("GET", "^/api/home$", policy.PUBLIC),
          ("GET", "^/api/home/legal/[^/]+$", policy.PUBLIC),
          ("GET", "^/api/home/report$", policy.PUBLIC),
          ("POST", "^/api/home/report$", policy.PUBLIC)]),
      f"{[(r.method, r.pattern.pattern) for r in at_home]}")
pat = lambda method, path: (method, policy._r(method, path, policy.ANY).pattern.pattern)  # noqa: E731
CONFIG = [pat(m, p) for m, p in (
    ("GET", "/api/config/pools"), ("PUT", "/api/config/pools/{node_id}"),
    ("DELETE", "/api/config/pools/{node_id}"),
    ("POST", "/api/config/pools/{node_id}/network"),
    ("GET", "/api/config/customers"), ("POST", "/api/config/customers/invite"),
    ("POST", "/api/config/customers/{user_id}/billing"), ("GET", "/api/config/orders"),
    # Subscriptions (app/billing.py): the list, "compare with Stripe now",
    # and more time for a late one.
    ("GET", "/api/config/subscriptions"),
    ("POST", "/api/config/subscriptions/{sub_id}/compare"),
    ("POST", "/api/config/subscriptions/{sub_id}/more-time"),
    # ...and a move to another price of its plan, or calling off a change.
    ("GET", "/api/config/subscriptions/{sub_id}/prices"),
    ("POST", "/api/config/subscriptions/{sub_id}/move"),
    ("POST", "/api/config/subscriptions/{sub_id}/call-off"),
    # ...and money going back (app/refunds.py): what was paid and what has
    # gone back, a refund, and the chargebacks and fraud warnings.
    ("GET", "/api/config/subscriptions/{sub_id}/money"),
    ("POST", "/api/config/subscriptions/{sub_id}/refund"),
    ("GET", "/api/config/disputes"), ("GET", "/api/config/disputes/{dispute_id}"),
    ("POST", "/api/config/disputes/{dispute_id}/refund-and-end"),
    ("POST", "/api/config/allowances"), ("DELETE", "/api/config/allowances/{allowance_id}"),
    ("DELETE", "/api/config/allowances/{allowance_id}/server"),
    ("GET", "/api/config/unlock"), ("POST", "/api/config/unlock"),
    ("DELETE", "/api/config/unlock"),
    ("GET", "/api/config/settings"), ("PUT", "/api/config/settings"),
    ("GET", "/api/config/keys"), ("PUT", "/api/config/keys/{name}"),
    ("DELETE", "/api/config/keys/{name}"),
    ("GET", "/api/config/payments"), ("POST", "/api/config/payments/{mode}/check"),
    ("POST", "/api/config/payments/{mode}/connect"),
    ("POST", "/api/config/payments/{mode}/missed"),
    ("POST", "/api/config/payments/rules"),
    # ...and where the staff alerts go, with a test (app/staffalerts.py).
    ("GET", "/api/config/alerts"), ("POST", "/api/config/alerts/test"),
    ("GET", "/api/config/backups"), ("POST", "/api/config/backups/start"),
    ("POST", "/api/config/backups/run"), ("POST", "/api/config/backups/drill"),
    ("GET", "/api/config/payments/notices"),
    ("POST", "/api/config/payments/notices/{notice_id}/again"),
    ("GET", "/api/config/plans"), ("POST", "/api/config/plans"),
    ("PUT", "/api/config/plans/{plan_id}"), ("DELETE", "/api/config/plans/{plan_id}"),
    ("PUT", "/api/config/plans/{plan_id}/prices"),
    ("DELETE", "/api/config/prices/{price_id}"),
    ("GET", "/api/config/coupons"), ("POST", "/api/config/coupons"),
    ("PUT", "/api/config/coupons/{coupon_id}"),
    ("DELETE", "/api/config/coupons/{coupon_id}"),
    ("GET", "/api/config/notices"), ("POST", "/api/config/notices"),
    ("PUT", "/api/config/notices/{notice_id}"),
    ("DELETE", "/api/config/notices/{notice_id}"),
    ("GET", "/api/config/legal"), ("GET", "/api/config/legal/{document}"),
    ("POST", "/api/config/legal/{document}"), ("POST", "/api/config/mail/test"),
    ("GET", "/api/config/staff"), ("POST", "/api/config/staff"),
    ("PUT", "/api/config/staff/{username}"), ("DELETE", "/api/config/staff/{username}"),
    ("POST", "/api/config/staff/{username}/password"),
    ("DELETE", "/api/config/staff/{username}/2fa"),
    ("DELETE", "/api/config/staff/{username}/sessions"), ("GET", "/api/config/log"))]
check("the config address has the RAM split, the customers and their allowances, the "
      "unlock, the settings, the keys, the Stripe connection, the catalogue, "
      "announcements, legal documents, "
      "the mail test, the staff and the log, for an admin, and nothing else",
      sorted((r.method, r.pattern.pattern) for r in at_config) == sorted(CONFIG)
      and all(r.permission == policy.ADMIN and not r.scoped for r in at_config),
      f"{[(r.method, r.pattern.pattern) for r in at_config]}")
open_there = [r for r in at_console if r.permission == policy.PUBLIC]
NOTICE = "^/api/hooks/stripe/[^/]+$"
check("the console alone has a customer's account before there is one: six open routes, "
      "and a seventh that Stripe's payment notices come to",
      sorted(r.pattern.pattern for r in open_there) == sorted(
          [f"^/api/account/{tail}$" for tail in ("options", "signup", "link", "finish",
                                                  "reset", "reset/finish")] + [NOTICE])
      and [r.method for r in open_there].count("GET") == 1,
      f"{[(r.method, r.pattern.pattern) for r in open_there]}")
OWN = [pat(m, p) for m, p in (
    ("GET", "/api/console/overview"), ("GET", "/api/console/loaders"),
    ("POST", "/api/console/allowances/{allowance_id}/server"),
    ("GET", "/api/console/servers/{server_id}"),
    ("POST", "/api/console/servers/{server_id}/start-over"),
    # The server page's own: its name, what happened to it, resetting part
    # of the world and running another version in place.
    ("POST", "/api/console/servers/{server_id}/name"),
    ("GET", "/api/console/servers/{server_id}/activity"),
    ("POST", "/api/console/servers/{server_id}/worlds/reset"),
    ("POST", "/api/console/servers/{server_id}/version"),
    ("GET", "/api/console/jobs"), ("GET", "/api/console/jobs/{job_id}"),
    # Ordering (app/orders.py): the shop, a quote, "Pay", and an order of
    # the caller's own by its number.
    ("GET", "/api/console/shop"), ("POST", "/api/console/shop/quote"),
    ("GET", "/api/console/orders"), ("POST", "/api/console/orders"),
    ("GET", "/api/console/orders/{number}"),
    ("POST", "/api/console/orders/{number}/pay"),
    ("POST", "/api/console/orders/{number}/cancel"),
    ("POST", "/api/console/orders/{number}/check"),
    # What the caller's own subscriptions are waiting for, and "Pay now".
    ("GET", "/api/console/billing"), ("POST", "/api/console/billing/{number}/pay"),
    # Cancel and Resume, the card on file, the invoices and their PDFs.
    ("POST", "/api/console/billing/{number}/cancel"),
    ("POST", "/api/console/billing/{number}/resume"),
    ("POST", "/api/console/billing/{number}/card"),
    ("GET", "/api/console/billing/invoices"),
    ("POST", "/api/console/billing/invoices/{invoice_id}/pdf"),
    # Changing the plan: the plans, a quote, yes, its charge, taking it back.
    ("GET", "/api/console/billing/{number}/plans"),
    ("POST", "/api/console/billing/{number}/quote"),
    ("POST", "/api/console/billing/{number}/change"),
    ("POST", "/api/console/billing/{number}/change/pay"),
    ("POST", "/api/console/billing/{number}/change/withdraw"),
    # Money back: the first order's refund, and withdrawing from the contract.
    ("POST", "/api/console/billing/{number}/refund"),
    ("POST", "/api/console/billing/{number}/withdraw"),
    ("GET", "/api/console/legal/{document}"),
    # Support: their own tickets, the access switch on one, and the log of
    # what staff did on their servers.
    ("GET", "/api/console/tickets"), ("POST", "/api/console/tickets"),
    ("GET", "/api/console/tickets/{number}"),
    ("POST", "/api/console/tickets/{number}/reply"),
    ("POST", "/api/console/tickets/{number}/close"),
    ("POST", "/api/console/tickets/{number}/access"),
    ("GET", "/api/console/support-log"))]
signed_in = [r for r in at_console if r.permission != policy.PUBLIC]
check("...and, signed in, a customer's own things, their orders, what they owe and their "
      "tickets: forty-one routes that ask only for a session",
      sorted((r.method, r.pattern.pattern) for r in signed_in) == sorted(OWN)
      and all(r.permission == policy.ANY for r in signed_in),
      f"{[(r.method, r.pattern.pattern, r.permission) for r in signed_in]}")
# A server's own routes the console shares with the panel. The first group
# is at support too, under a grant (app/support.py); the second is the
# customer's and the house's only. Each was read for what it says about the
# machine and other servers before it was added (app/selfserve.py), so a
# route joins one of these lists on purpose, never by accident.
WITH_SUPPORT = [pat(m, f"/api/instances/{{server_id}}/{tail}") for m, tail in (
    ("POST", "action/{action}"), ("GET", "stats"), ("GET", "console"),
    ("GET", "console/socket"), ("GET", "console/stream"), ("GET", "console/ws"),
    ("GET", "logs"), ("POST", "command"),
    ("GET", "files"), ("GET", "files/read"), ("GET", "files/download"),
    ("GET", "files/search"), ("GET", "files/usage"), ("POST", "files/write"),
    ("POST", "files/create"), ("POST", "files/delete"), ("POST", "files/rename"),
    ("POST", "files/extract"), ("POST", "files/upload-stream"), ("POST", "files/move"),
    ("POST", "files/compress"),
    ("GET", "configs"), ("GET", "configs/read"), ("POST", "configs/write"),
    ("GET", "properties"), ("POST", "properties"),
    ("GET", "players"), ("POST", "players/action"), ("POST", "players/bulk"),
    ("POST", "players/note"), ("POST", "players/whitelist-mode"))]
CUSTOMER_TOO = [pat(m, f"/api/instances/{{server_id}}/{tail}") for m, tail in (
    ("GET", "jar"), ("POST", "jar/update"), ("GET", "worlds"),
    ("GET", "mods"), ("GET", "mods/updates"), ("GET", "mods/installed"),
    ("GET", "mods/dependencies"), ("POST", "mods/icons"), ("POST", "mods/identify"),
    ("POST", "mods/resolve"), ("POST", "mods/add"), ("POST", "mods/toggle"),
    ("POST", "mods/bulk-toggle"), ("POST", "mods/delete"), ("POST", "plugins/add"),
    ("POST", "plugins/resolve"), ("GET", "plugins/audit"),
    ("GET", "schedules"), ("POST", "schedules"), ("POST", "schedules/preset"),
    ("PATCH", "schedules/{schedule_id}"), ("DELETE", "schedules/{schedule_id}"),
    ("POST", "schedules/{schedule_id}/run"),
    ("GET", "worldbackups"), ("POST", "worldbackups"), ("GET", "worldbackups/settings"),
    ("POST", "worldbackups/settings"), ("POST", "worldbackups/{snapshot_id}/restore"),
    ("DELETE", "worldbackups/{snapshot_id}"),
    ("GET", "worldbackups/{snapshot_id}/download"))]
SHARED = WITH_SUPPORT + CUSTOMER_TOO
# Not about one server: searching the mod and plugin catalogues, a player's
# name, when a cron line runs next. Counted per account (app/selfserve.py).
CATALOGUE = [pat("GET", p) for p in (
    "/api/browse/mods", "/api/browse/plugins", "/api/mods/{source}/{project_id}/versions",
    "/api/mods/{source}/{project_id}/detail", "/api/plugins/{project_id}/versions",
    "/api/plugins/meta", "/api/plugins/starter", "/api/players/lookup",
    "/api/schedules/preview")]
shared = [r for r in policy.RULES if "console" in r.doors and "panel" in r.doors
          and policy.server_id_of(r.pattern.pattern.replace("[^/]+", "s", 1).lstrip("^"))]
check("a server's own routes at the console as well as the panel are the ones listed: "
      "power, numbers, console, files, settings and players (also at support, under a "
      "grant), then mods and plugins, the jar, the world, schedules and backups",
      sorted((r.method, r.pattern.pattern) for r in shared) == sorted(SHARED)
      and all(r.doors == frozenset({"panel", "console", "support"})
              for r in shared if (r.method, r.pattern.pattern) in WITH_SUPPORT)
      and all(r.doors == frozenset({"panel", "console"})
              for r in shared if (r.method, r.pattern.pattern) in CUSTOMER_TOO),
      f"{[(r.method, r.pattern.pattern, sorted(r.doors)) for r in shared]}")
catalogue = [r for r in policy.RULES if r.doors == frozenset({"panel", "console"})
             and (r.method, r.pattern.pattern) not in SHARED]
check("...and the catalogue, player look-ups and the cron preview: for any signed-in "
      "account, about no server",
      sorted((r.method, r.pattern.pattern) for r in catalogue) == sorted(CATALOGUE)
      and all(r.permission == policy.ANY and not r.scoped for r in catalogue),
      f"{[(r.method, r.pattern.pattern) for r in catalogue]}")
check("...but not a link straight to the machine, the upload that spools to disk, the "
      "house's world reset, the mod whitelist, the client scan or the old backups",
      all(policy.required(m, p, "console")[0] == policy.DENY for m, p in (
          ("POST", "/api/instances/s/files/transfer"), ("POST", "/api/instances/s/files/upload"),
          ("POST", "/api/instances/s/worlds/reset"), ("GET", "/api/whitelist"),
          ("POST", "/api/whitelist"), ("POST", "/api/instances/s/client-scan"),
          ("POST", "/api/instances/s/mods/blocked"), ("GET", "/api/instances/s/backups"),
          ("POST", "/api/instances/s/backups"), ("POST", "/api/instances/s/memory"),
          ("POST", "/api/instances/s/port"), ("POST", "/api/instances/s/switch-pack-version"),
          ("GET", "/api/instances/s/voicechat"), ("GET", "/api/instances"),
          ("POST", "/api/provision/server"), ("POST", "/api/install/modpack"),
          ("GET", "/api/browse/modpacks"), ("POST", "/api/roulette/roll"))))
from app import auth as _auth  # noqa: E402
check("...each about one server, and behind a permission a customer can hold",
      all(r.scoped and r.permission in _auth.CUSTOMER_PERMISSIONS for r in shared),
      f"{[(r.pattern.pattern, r.permission, r.scoped) for r in shared]}")
check("...and nothing a customer could resize, move, delete or tune a server with",
      not [r for r in policy.RULES if "console" in r.doors
           and r.permission in ("tune.apply", "server.delete", "server.create",
                                "racks.manage", "roulette.use", policy.ADMIN)])
check("...so the split cannot be read or set from the panel, the console or home",
      all(policy.required(m, p, d)[0] == policy.DENY
          for m, p in (("GET", "/api/config/pools"), ("PUT", "/api/config/pools/local"),
                       ("DELETE", "/api/config/pools/local"))
          for d in ("panel", "console", "home", "dash", "support")))
console_rules = [r for r in policy.RULES if "console" in r.doors]
check("everything the console can call is signing in, a customer's account and own "
      "things, the server routes listed, the catalogue, liveness, or the notice address",
      all(r.pattern.pattern.startswith(("^/api/auth/", "^/api/account/", "^/api/console/",
                                        "^/api/healthz"))
          or (r.method, r.pattern.pattern) in SHARED + CATALOGUE + [("POST", NOTICE)]
          for r in console_rules),
      f"{len(console_rules)} rules at the console")
check("...and the notice address is the console's only: a POST, there, and nothing at "
      "home or at a house address",
      [(r.method, sorted(r.doors)) for r in policy.RULES if r.pattern.pattern == NOTICE]
      == [("POST", ["console"])]
      and all(policy.required(m, "/api/hooks/stripe/test", d)[0] == policy.DENY
              for d in ("home", "panel", "config", "dash", "support")
              for m in ("POST", "GET"))
      and policy.required("GET", "/api/hooks/stripe/test", "console")[0] == policy.DENY)
check("...and none of the account routes exists at home or at a house address",
      all(policy.required(m, f"/api/account/{tail}", d)[0] == policy.DENY
          for d in ("home", "panel", "config", "dash", "support")
          for m, tail in (("GET", "options"), ("POST", "signup"), ("POST", "link"),
                          ("POST", "finish"), ("POST", "reset"), ("POST", "reset/finish"))))

# --- 10. the public process does not carry the private routes ------------------------
probe = r"""
import json, sys
from app.main import app, _PRUNED
paths = sorted({getattr(r, "path", "") for r in app.router.routes})
kinds = sorted({type(r).__name__ for r in app.router.routes})
print(json.dumps({"pruned": _PRUNED, "paths": paths, "kinds": kinds}))
"""


def routes_of(serve):
    env = {**os.environ, "BLESSFORGE_HOSTS": HOSTS, "BLESSFORGE_SERVE": serve,
           "STATE_DIR": tempfile.mkdtemp(prefix="bf-prune-"), "DATABASE_URL": "",
           "ENGINE": "mock", "PYTHONPATH": str(ROOT)}
    r = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        return {"pruned": -1, "paths": [], "error": r.stderr[-600:]}
    return json.loads(r.stdout.strip().splitlines()[-1])


public, private, whole = routes_of("public"), routes_of("private"), routes_of("all")
api = lambda view: [p for p in view["paths"] if p.startswith("/api")]  # noqa: E731
check("the three processes start", not any("error" in v for v in (public, private, whole)),
      (public.get("error") or private.get("error") or whole.get("error") or "")[-300:])
check("serving every door keeps every route", whole["pruned"] == 0)
check("the public process dropped the private doors' routes",
      public["pruned"] > 150, f"{public['pruned']} routes taken out")
check("no admin route is loaded in the public process",
      not [p for p in api(public) if p.startswith("/api/admin")])
check("no node, agent, fleet, install, upload, job or export route is loaded there either",
      not [p for p in api(public) if p.startswith((
          "/api/nodes", "/api/agent", "/api/fleet", "/api/install",
          "/api/provision", "/api/uploads", "/api/jobs", "/api/exports"))],
      ", ".join(api(public))[:300])
OPENED = sorted({f"/api/instances/{{server_id}}/{tail}" for tail in (
    "action/{action}", "stats", "console", "console/socket", "console/stream",
    "console/ws", "logs", "command", "files", "files/read", "files/download",
    "files/search", "files/usage", "files/write", "files/create", "files/delete",
    "files/rename", "files/extract", "files/upload-stream", "files/move", "files/compress",
    "configs", "configs/read", "configs/write", "properties", "players", "players/action",
    "players/bulk", "players/note", "players/whitelist-mode", "jar", "jar/update", "worlds",
    "mods", "mods/updates", "mods/installed", "mods/dependencies", "mods/icons",
    "mods/identify", "mods/resolve", "mods/add", "mods/toggle", "mods/bulk-toggle",
    "mods/delete", "plugins/add", "plugins/resolve", "plugins/audit", "schedules",
    "schedules/preset", "schedules/{schedule_id}", "schedules/{schedule_id}/run",
    "worldbackups", "worldbackups/settings", "worldbackups/{snapshot_id}",
    "worldbackups/{snapshot_id}/restore", "worldbackups/{snapshot_id}/download")})
CATALOGUE_PATHS = ["/api/browse/mods", "/api/browse/plugins",
                   "/api/mods/{source}/{project_id}/versions",
                   "/api/mods/{source}/{project_id}/detail",
                   "/api/plugins/{project_id}/versions", "/api/plugins/meta",
                   "/api/plugins/starter", "/api/players/lookup", "/api/schedules/preview"]
check("of a server's routes, only the ones the console shares are loaded there: no "
      "list of servers, no delete, no resize, no machine link",
      sorted({p for p in api(public) if p.startswith("/api/instances")}) == OPENED,
      ", ".join(p for p in api(public) if p.startswith("/api/instances")))
check("first-run setup is not reachable from the public process",
      "/api/auth/setup" not in api(public))
check("what is left there is signing in, a customer's account and own things, the "
      "server routes it shares, the catalogue, liveness, the status page, the home "
      "page's own and the notice address",
      all(p.startswith(("/api/auth/", "/api/account/", "/api/console/", "/api/healthz",
                        "/api/status", "/api/home/legal/"))
          or p in OPENED + CATALOGUE_PATHS + ["/api/hooks/stripe/{mode}", "/api/home",
                                              "/api/home/report"]
          for p in api(public)),
      ", ".join(api(public)))
check("every route in each process is one the pruning can read: none is hidden inside "
      "a router included whole",
      all(set(v.get("kinds") or ["?"]) <= {"APIRoute", "APIWebSocketRoute", "Route", "Mount"}
          for v in (public, private, whole)),
      [v.get("kinds") for v in (public, private, whole)])
check("the private process keeps the panel whole",
      "/api/admin/users" in api(private) and "/api/agent/servers" in api(private))

surfaces.configure(hosts="", serve="", proxies="")
print(f"\n{sum(out)}/{len(out)} checks passed")
sys.exit(0 if all(out) else 1)
