"""Which front door a request came in by, and what that door is for.

BlessForge is one system behind several addresses. Each address is a
*door* onto one panel, and a door decides four things before any route
runs:

  * **which routes exist there** (app/policy.py lists the doors of every
    rule; a route missing from a door's list is "not found" at that door);
  * **which cookie is a session there** -- one per door, never shared, so a
    session opened at the panel is not a session at the config address;
  * **which accounts may sign in there** -- customers at the console, house
    accounts everywhere else, and the business doors only for staff;
  * **which headers the browser is given**, so a page served at one door
    cannot be framed, scripted or posted to from another.

The doors
---------
  home      the public site. Nobody signs in.
  console   customers: their own servers, billing, tickets.
  panel     the owner, admins and friends: the house servers. What every
            install was before there were doors.
  config    the owner: memory pools, plans, prices, keys, staff.
  dash      staff: every sold server's health, capacity, revenue.
  support   staff: tickets, and a customer's server under their grant.

Without BLESSFORGE_HOSTS there is exactly one door, the panel, on whatever
address the browser used. That is a box on a home network, and nothing
about it changes.

Why the address and not a path
------------------------------
A browser keeps cookies, storage and scripts apart by *origin*. Six paths
on one address are one origin: a scripting bug in the page that renders a
customer's chat message would run with the owner's config session. Six
addresses are six origins, and the browser enforces the wall for us.

It does NOT enforce it for cookies shared across a parent domain, nor does
SameSite: `console.example.com` and `config.example.com` are the same
*site*. So the cookies here are host-only (`__Host-` when the connection is
HTTPS, which also stops a sibling address from planting one), and a request
that changes anything is checked against where it says it came from
(`cross_site`).

Who to believe about the connection
-----------------------------------
Behind a reverse proxy the socket's peer is the proxy, and the browser's
address, scheme and host arrive in X-Forwarded-* headers -- which anybody
can also type by hand. They are believed only from the proxies named in
TRUSTED_PROXIES. Getting this wrong in the open direction lets a stranger
choose the address the audit log records for them and the door they are
treated as having knocked on.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit

from app import config

HOME, CONSOLE, PANEL = "home", "console", "panel"
CONFIG, DASH, SUPPORT = "config", "dash", "support"
ALL = (HOME, CONSOLE, PANEL, CONFIG, DASH, SUPPORT)

# The two processes one image runs as (config.SERVE).
PUBLIC_SIDE = frozenset({HOME, CONSOLE})
PRIVATE_SIDE = frozenset({PANEL, CONFIG, DASH, SUPPORT})

# Doors with a sign-in, and the ones only staff may use.
SIGN_IN = frozenset({CONSOLE, PANEL, CONFIG, DASH, SUPPORT})
STAFF = frozenset({CONFIG, DASH, SUPPORT})

# The kind of account each door admits. The two kinds never cross: an owner
# who wants to see the console as a customer does makes a customer account.
HOUSE, CUSTOMER = "house", "customer"
REALM = {CONSOLE: CUSTOMER, PANEL: HOUSE, CONFIG: HOUSE, DASH: HOUSE,
         SUPPORT: HOUSE}

# Roles that work the business doors. An owner (users.owner) is all of them.
STAFF_ROLES = frozenset({"admin", "billing", "support"})
# Roles that have any business at the panel: the people who run or look at
# house servers. Billing and support staff hold no server there.
PANEL_ROLES = frozenset({"admin", "operator", "member", "guest"})
# Where the business is run: the money, the customers, their servers under
# their say-so. A session at one of these does nothing until its account
# has two-factor sign-in on (the guard in app/main.py); the panel, which is
# friends and their own servers, leaves that to each account.
TWO_FACTOR_DOORS = frozenset({"config", "dash", "support"})

LEGACY_COOKIE = "bf_session"
CSRF_HEADER = "x-bf-csrf"


class SurfaceConfigError(ValueError):
    """BLESSFORGE_HOSTS, BLESSFORGE_SERVE or TRUSTED_PROXIES makes no sense.

    Raised at start rather than tolerated: a door map that half parsed is a
    door standing open on an address nobody meant.
    """


# --- reading the settings ------------------------------------------------------


def _strip_port(host: str) -> str:
    """`panel.example.com:8710` -> `panel.example.com`; `[::1]:8710` -> `[::1]`."""
    if host.endswith("]"):
        return host
    name, sep, port = host.rpartition(":")
    return name if sep and port.isdigit() and name else host


def norm_host(host: str) -> str:
    """A Host header in the one spelling the map is keyed by."""
    h = str(host or "").strip().lower().rstrip(".")
    # The default ports are not part of the name a browser means.
    for suffix in (":80", ":443"):
        if h.endswith(suffix) and not h.endswith("]"):
            h = h[: -len(suffix)]
    return h


_HOST_RE = re.compile(r"^(\[[0-9a-f:]+\]|[a-z0-9]([a-z0-9.-]*[a-z0-9])?)(:\d{1,5})?$")


def parse_hosts(raw: str) -> dict[str, str]:
    """`door=host,door=host` -> {host: door}. A door may have several
    addresses; an address has exactly one door."""
    out: dict[str, str] = {}
    for part in re.split(r"[,\s]+", str(raw or "").strip()):
        if not part:
            continue
        door, sep, host = part.partition("=")
        door, host = door.strip().lower(), norm_host(host)
        if not sep or door not in ALL:
            raise SurfaceConfigError(
                f"BLESSFORGE_HOSTS: {part!r} is not door=host, with door one of "
                f"{', '.join(ALL)}.")
        if not _HOST_RE.match(host):
            raise SurfaceConfigError(f"BLESSFORGE_HOSTS: {host!r} is not a host name.")
        if out.get(host, door) != door:
            raise SurfaceConfigError(
                f"BLESSFORGE_HOSTS: {host} is given to both {out[host]} and {door}. "
                "Two panels on one address share its cookies and its scripts, "
                "which is what the separate addresses exist to prevent.")
        out[host] = door
    return out


def parse_serve(raw: str) -> frozenset[str]:
    raw = str(raw or "").strip().lower()
    if raw in ("", "all"):
        return frozenset(ALL)
    if raw == "public":
        return PUBLIC_SIDE
    if raw == "private":
        return PRIVATE_SIDE
    doors = {d for d in re.split(r"[,\s]+", raw) if d}
    unknown = doors - set(ALL)
    if unknown:
        raise SurfaceConfigError(
            f"BLESSFORGE_SERVE: unknown door {sorted(unknown)[0]!r}. Use all, public, "
            f"private, or a list from {', '.join(ALL)}.")
    return frozenset(doors)


def parse_proxies(raw: str) -> list[Any] | None:
    """The networks whose forwarded headers are believed; None for "not
    said", which `_trusted_networks` turns into the default for the mode."""
    raw = str(raw or "").strip().lower()
    if not raw:
        return None
    if raw == "none":
        return []
    nets = []
    for part in re.split(r"[,\s]+", raw):
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            raise SurfaceConfigError(
                f"TRUSTED_PROXIES: {part!r} is not an address or a network.")
    return nets


_LOOPBACK = [ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128")]
# A home network, spelled out. Not `ip.is_private`, which also says yes to
# documentation and other special ranges that are nobody's LAN.
_HOME = _LOOPBACK + [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "fc00::/7", "fe80::/10")]

_hosts: dict[str, str] = {}
_served: frozenset[str] = frozenset(ALL)
_proxies: list[Any] | None = None


def configure(hosts: str | None = None, serve: str | None = None,
              proxies: str | None = None) -> None:
    """Read the door settings. Called once at import with the environment's;
    the tests call it again with their own."""
    global _hosts, _served, _proxies
    _hosts = parse_hosts(config.HOSTS if hosts is None else hosts)
    _served = parse_serve(config.SERVE if serve is None else serve)
    _proxies = parse_proxies(config.TRUSTED_PROXIES if proxies is None else proxies)
    if _hosts:
        named = set(_hosts.values())
        idle = sorted((_served & set(ALL)) - named)
        if not (_served & named):
            raise SurfaceConfigError(
                "BLESSFORGE_SERVE names doors that BLESSFORGE_HOSTS gives no "
                f"address ({', '.join(idle)}), so this process would answer nothing.")


def split() -> bool:
    """Whether the doors are on separate addresses (BLESSFORGE_HOSTS is set)."""
    return bool(_hosts)


def served() -> frozenset[str]:
    """The doors this process answers. One door, the panel, when the
    addresses are not split: there is nowhere else to arrive."""
    return _served if _hosts else frozenset({PANEL})


def hosts() -> dict[str, str]:
    return dict(_hosts)


def origin(door: str) -> str | None:
    """Where a door lives, as `https://host`, for a link in an email: the
    first address BLESSFORGE_HOSTS gives it. Always from the settings and
    never from the request -- a link built from the Host header is a link
    the sender of the request chose."""
    for name, d in _hosts.items():
        if d == door:
            return f"{config.LINK_SCHEME}://{name}"
    return None


# --- who to believe about the connection ----------------------------------------


def _peer(conn: Any) -> str:
    return getattr(getattr(conn, "client", None), "host", "") or ""


def peer_trusted(conn: Any) -> bool:
    """Whether the socket's other end is a proxy whose headers we believe."""
    try:
        ip = ipaddress.ip_address(_peer(conn))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if _proxies is not None:
        return any(ip in net for net in _proxies)
    if _hosts:
        return any(ip in net for net in _LOOPBACK)
    # One panel on a home network: a proxy there is on a private address,
    # and so is everything else in the house.
    return any(ip in net for net in _HOME)


def _is_proxy(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.strip().strip("[]"))
    except ValueError:
        return False
    if _proxies is not None:
        return any(ip in net for net in _proxies)
    return any(ip in net for net in _LOOPBACK)


def client_ip(conn: Any) -> str:
    """The browser's address.

    X-Forwarded-For is a list each proxy appends to, so its LEFT end is
    whatever the client chose to send. Read from the right, past our own
    proxies: the first address that is not one of them is the one a proxy
    we trust actually saw.
    """
    peer = _peer(conn)
    if peer_trusted(conn):
        chain = [p.strip() for p in conn.headers.get("x-forwarded-for", "").split(",")
                 if p.strip()]
        for address in reversed(chain):
            if not _is_proxy(address):
                return address[:60]
        if chain:
            return chain[0][:60]
    return peer


def is_https(conn: Any) -> bool:
    if peer_trusted(conn):
        proto = conn.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if proto:
            return proto in ("https", "wss")
    return getattr(conn.url, "scheme", "") in ("https", "wss")


def host(conn: Any) -> str:
    """The address the browser asked for, normalised."""
    if peer_trusted(conn):
        forwarded = conn.headers.get("x-forwarded-host", "").split(",")[0].strip()
        if forwarded:
            return norm_host(forwarded)
    return norm_host(conn.headers.get("host", ""))


# --- which door ---------------------------------------------------------------


def of_host(name: str) -> str | None:
    """The door at this address, if this process answers it."""
    if not _hosts:
        return PANEL
    h = norm_host(name)
    door = _hosts.get(h) or _hosts.get(_strip_port(h))
    return door if door in _served else None


def of(conn: Any) -> str | None:
    """The door a request or websocket came in by, or None for an address
    that is not ours to answer."""
    return of_host(host(conn))


# --- cookies ---------------------------------------------------------------------


def cookie_name(door: str, https: bool) -> str:
    """The session cookie at one door.

    `__Host-` is not decoration: a browser accepts such a cookie only over
    HTTPS, only with Path=/ and only with NO Domain -- so it is bound to
    this exact address, and a page on a sibling address cannot set one for
    us (which is how "cookie tossing" replaces a session). It needs HTTPS,
    so a test box on plain HTTP gets the unprefixed name.
    """
    if not _hosts:
        return LEGACY_COOKIE
    return f"__Host-bf_{door}" if https else f"bf_{door}"


def cookie_samesite(door: str) -> str:
    # Strict costs the staff doors nothing (nobody follows a link into the
    # config panel from another site and expects to be signed in) and means
    # the cookie is not sent on ANY request another site starts.
    return "strict" if door in STAFF else "lax"


# --- who may come in ------------------------------------------------------------


def account_allowed(user: dict | None, door: str | None) -> bool:
    """Whether this account may hold a session at this door.

    Checked when signing in AND on every request: taking a role away has to
    end what the role opened, not wait for the session to run out.
    """
    if not user or user.get("disabled") or door not in SIGN_IN:
        return False
    if (user.get("realm") or HOUSE) != REALM[door]:
        return False
    if door == CONSOLE:
        return True
    if door == CONFIG:
        return bool(user.get("owner"))
    if door in (DASH, SUPPORT):
        return bool(user.get("owner")) or user.get("role") in STAFF_ROLES
    return user.get("role") in PANEL_ROLES


# --- requests another origin started ------------------------------------------


def from_browser(conn: Any) -> bool:
    """Whether a browser sent this. Every current browser puts Origin on a
    request that changes something, and Sec-Fetch-Site on all of them; a
    script with a cookie jar sends neither, and nobody can make a victim's
    browser leave them off."""
    return bool(conn.headers.get("origin") or conn.headers.get("sec-fetch-site"))


def cross_site(conn: Any) -> str | None:
    """Why this request looks like another origin's page started it, or None.

    Two signals, both set by the browser and out of a page's hands:

      * Sec-Fetch-Site says it outright, and is believed when present:
        `same-origin` is our own page, `none` is the person at the address
        bar. `same-site` is a SIBLING address -- the console page calling
        the config panel -- and is refused along with `cross-site`, which is
        the case SameSite cookies do not cover. Browsers send it only to
        HTTPS and to localhost.
      * Origin, for a plain-HTTP box and the browsers that predate the
        other, must be the address we were asked for.

    Neither present is not a browser (see `from_browser`), and a request
    that carries no cookie has nothing to forge.
    """
    site = conn.headers.get("sec-fetch-site", "").strip().lower()
    if site:
        if site in ("same-origin", "none"):
            return None
        return f"it came from another address ({site})"
    origin = conn.headers.get("origin")
    if origin:
        netloc = norm_host(urlsplit(origin).netloc)
        ours = {host(conn)}
        if not _hosts:
            # One panel behind whatever proxy the house has: take either
            # name it was called by. A page cannot set these headers on a
            # request it forges, so this gives another origin nothing.
            ours.add(norm_host(conn.headers.get("host", "")))
            ours.add(norm_host(
                conn.headers.get("x-forwarded-host", "").split(",")[0]))
        if not netloc or netloc not in ours - {""}:
            return "it came from another address"
    return None


# --- what the browser is told ---------------------------------------------------

# Scripts from this address only, and none inline: a line of markup that
# reaches the page (a server's console, a chat message, a mod's description)
# stays text. Styles may be inline because the interface sets them from
# script all over, and an injected style cannot read a session. Images come
# from the mod catalogues; fonts from Google when there is a route to them.
_CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' data: https://fonts.gstatic.com",
    "img-src 'self' data: blob: https:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
])


def _csp(door: str | None) -> str:
    """The pages' policy at this door. One exception to "this address
    only": with Turnstile set up, the console's and the home page's pages
    may load Cloudflare's widget (its script, and the frame it draws itself
    in), because that is where a customer, or anybody reporting abuse
    (app/abuse.py), is asked whether they are a person. No other door asks,
    so no other door allows it."""
    if door not in (CONSOLE, HOME):
        return _CSP
    from app import turnstile
    if not turnstile.enabled():
        return _CSP
    return "; ".join(
        f"{part} {turnstile.ORIGIN}" if part.startswith("script-src ") else part
        for part in _CSP.split("; ")) + f"; frame-src {turnstile.ORIGIN}"


def security_headers(door: str | None, https: bool) -> dict[str, str]:
    out = {
        "Content-Security-Policy": _csp(door),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    if https:
        # A browser ignores this one over plain HTTP, and says so in the
        # console on every page load; a home box is spared the noise.
        out["Cross-Origin-Opener-Policy"] = "same-origin"
    # Only once the addresses are split: that is a public deployment, with a
    # certificate. A home box on plain HTTP that once answered HTTPS would
    # otherwise be unreachable for a year.
    if https and _hosts:
        out["Strict-Transport-Security"] = "max-age=31536000"
    return out


configure()
