#!/usr/bin/env python3
"""Walk a running six-address install from the outside and say what holds.

Nothing here needs BlessForge's code or anything but Python 3.8+: copy this
one file to any machine that can reach the install and run it.

    # A real install, from inside your LAN or VPN:
    python3 deploy/doors/check.py --domain example.com

    # The same install from somewhere it should NOT let you in (a phone
    # hotspot, a rented server): panel., config., dash. and support. must
    # then answer exactly as a name that does not exist would.
    python3 deploy/doors/check.py --domain example.com --outside

    # A test box with made-up names and Caddy's own certificates:
    python3 deploy/doors/check.py --domain bf.test --ip 192.168.1.50 --insecure

Without an account it checks: every address answers over HTTPS and plain
HTTP is sent there; a name that is not one of the seven gets no answer; the
pages forbid inline script and framing; each address knows which door it is
and cannot be talked into being another; the private doors' routes do not
exist at the public addresses; and a request from another address's page is
refused.

On a NEW install (no accounts yet) it can also walk the first run, with the
one-time setup code from the log:

    docker logs blessforge 2>&1 | grep -A3 "setup code"
    python3 deploy/doors/check.py --domain bf.test --ip 192.168.1.50 --insecure \\
        --new-install-code xxxxx-xxxxx-xxxxx-xxxxx

On the install's own machine, give --ip its LAN address and not 127.0.0.1.
Docker's own proxy carries a connection to 127.0.0.1 in from an address
inside the install, and the private names never answer that one: nobody can
say where such a connection really came from.

That MAKES THE OWNER'S ACCOUNT (and prints its password and two-factor
secret at the end), so use it on an install you mean to throw away, or keep
what it prints. --throwaway leaves the account out of the output.

One thing only --outside can tell you: whether Caddy sees where a visitor
really comes from. Rootless Docker and Docker Desktop hand every connection
to the container from one internal address, and "LAN and VPN only" then
means "everyone". If --outside, run from outside, reaches the private names,
that is why: run Caddy on the host network or on the machine itself.
The same goes for IPv6. The compose file publishes the front doors on IPv4
only; if you publish them on IPv6 as well, run --outside from a machine that
reaches the install over IPv6 before you rely on it.

Exit status: 0 when everything held, 1 when something did not.
"""
import argparse
import base64
import hashlib
import hmac
import http.client
import json
import re
import secrets
import socket
import ssl
import struct
import sys
import time

PUBLIC = ("home", "www", "console")
PRIVATE = ("panel", "config", "dash", "support")
# Which door the app should say it is at each name.
DOOR = {"home": "home", "www": "home", "console": "console", "panel": "panel",
        "config": "config", "dash": "dash", "support": "support"}

results = []


def check(name, ok, extra=""):
    results.append(bool(ok))
    print(f"  {'ok  ' if ok else 'FAIL'}  {name}" + (f"   [{extra}]" if extra and not ok else ""))
    return bool(ok)


def note(text):
    print(f"  ..    {text}")


def section(title):
    print(f"\n{title}")


class Site:
    def __init__(self, args):
        self.domain = args.domain.strip().lower().rstrip(".")
        self.ip = args.ip
        self.https_port = args.https_port
        self.http_port = args.http_port
        if args.insecure:
            self.tls = ssl.create_default_context()
            self.tls.check_hostname = False
            self.tls.verify_mode = ssl.CERT_NONE
        else:
            self.tls = ssl.create_default_context(cafile=args.ca or None)

    def name(self, which):
        return self.domain if which == "home" else f"{which}.{self.domain}"

    def origin(self, which):
        port = "" if self.https_port == 443 else f":{self.https_port}"
        return f"https://{self.name(which)}{port}"

    def _connect(self, host, port):
        # --ip: every name is that machine, whatever DNS says (or does not).
        return socket.create_connection((self.ip or host, port), timeout=20)

    def request(self, which, method, path, body=None, headers=None, cookie=None,
                host=None, plain=False):
        """-> (status, headers, text). Status 0 means no HTTP answer at all,
        and `text` then says why."""
        host = host or self.name(which)
        data = json.dumps(body).encode() if body is not None else None
        heads = {"Accept": "*/*", "User-Agent": "blessforge-doors-check"}
        if data is not None:
            heads["Content-Type"] = "application/json"
        if cookie:
            heads["Cookie"] = cookie
        heads.update(headers or {})
        try:
            if plain:
                conn = http.client.HTTPConnection(host, self.http_port, timeout=20)
                conn.sock = self._connect(host, self.http_port)
            else:
                conn = http.client.HTTPSConnection(host, self.https_port, timeout=20,
                                                   context=self.tls)
                conn.sock = self.tls.wrap_socket(self._connect(host, self.https_port),
                                                 server_hostname=host)
            conn.request(method, path, body=data, headers=heads)
            r = conn.getresponse()
            text = r.read().decode("utf-8", "replace")
            out = {}
            for k, v in r.getheaders():
                k = k.lower()
                out[k] = f"{out[k]}\n{v}" if k in out else v
            conn.close()
            return r.status, out, text
        except (OSError, ssl.SSLError, http.client.HTTPException) as e:
            return 0, {}, f"{type(e).__name__}: {e}"

    def json(self, *a, **kw):
        status, heads, text = self.request(*a, **kw)
        try:
            body = json.loads(text) if text else {}
        except ValueError:
            body = {}
        return status, heads, body if isinstance(body, dict) else {"items": body}


class Jar:
    """One address's cookie, as a browser would keep it."""

    def __init__(self, site, which):
        self.site, self.which, self.cookie, self.raw, self.csrf = site, which, None, "", None

    def call(self, method, path, body=None, headers=None):
        status, heads, out = self.site.json(self.which, method, path, body=body,
                                            headers=headers, cookie=self.cookie)
        raw = heads.get("set-cookie")
        if raw:
            self.raw = raw.split("\n")[0]
            value = self.raw.split(";")[0]
            self.cookie = value if value.split("=", 1)[1] else None
        if out.get("csrf"):
            self.csrf = out["csrf"]
        return status, out, heads


def cookie_attrs(raw):
    return {p.strip().split("=")[0].lower(): (p.strip().split("=", 1) + [""])[1]
            for p in raw.split(";")[1:]}


def totp(secret, when=None):
    """RFC 6238, SHA-1, six digits, thirty seconds: what an authenticator app shows."""
    key = base64.b32decode(secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8))
    digest = hmac.new(key, struct.pack(">Q", int((when or time.time()) // 30)), hashlib.sha1).digest()
    at = digest[-1] & 0x0F
    return f"{(struct.unpack('>I', digest[at:at + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


# --- without an account ----------------------------------------------------------

def outside_checks(site, args):
    section("The seven names answer over HTTPS")
    open_now = None
    reachable = {}
    for which in PUBLIC + PRIVATE:
        status, heads, text = site.request(which, "GET", "/")
        name = site.name(which)
        if status == 0:
            check(f"{name} answers", False, text)
            continue
        if which in PUBLIC:
            if status == 503 and "Not open yet" in text:
                open_now = False if open_now is None else open_now
                check(f"{name} answers: shut until the owner has two-factor sign-in", True)
            else:
                open_now = True
                check(f"{name} answers with its page", status == 200, status)
            reachable[which] = status
        elif args.outside:
            check(f"{name} is not reachable from here", status == 404 and not text.strip(),
                  f"HTTP {status}, {len(text)} bytes")
        else:
            check(f"{name} answers with its page", status == 200,
                  f"HTTP {status}" + (": this machine is not in BF_PANEL_NETWORKS / "
                                      "BF_STAFF_NETWORKS (run with --outside if that is right), "
                                      "or you asked through 127.0.0.1 on the install's own "
                                      "machine (give --ip its LAN address)"
                                      if status == 404 else ""))
            if status == 200:
                reachable[which] = status
        if which == "home" and not args.insecure and status:
            note("the certificate is one this machine trusts")

    if site.http_port:
        section("Plain HTTP is sent to HTTPS")
        for which in ("home", "console", "panel", "config"):
            status, heads, text = site.request(which, "GET", "/", plain=True)
            check(f"http://{site.name(which)} redirects",
                  status in (301, 308) and heads.get("location", "").startswith("https://"),
                  f"HTTP {status} {text if status == 0 else heads.get('location', '')}")

    section("A name that is not one of the seven")
    stranger = f"x{secrets.token_hex(4)}.{site.domain}"
    resolves = bool(site.ip)
    if not resolves:
        try:
            socket.getaddrinfo(stranger, site.https_port)
            resolves = True
        except OSError:
            note(f"{stranger} is not in DNS, so nothing can be asked of it (good)")
    if resolves:
        status, heads, text = site.request("home", "GET", "/", host=stranger)
        check("gets no page and no sign-in", status in (0, 404, 421) and "BlessForge" not in text,
              f"HTTP {status}")
        if not args.outside and "panel" in reachable:
            # The right connection, the wrong Host: the app itself must not answer it.
            status, _, text = site.request("panel", "GET", "/api/auth/session",
                                           headers={"Host": stranger})
            # Caddy answers a Host it has no site for with nothing at all.
            check("...and asking the panel's connection for it gets nothing either",
                  not text.strip() or status in (0, 404, 421), f"HTTP {status}, {len(text)} bytes")

    section("What the pages allow")
    for which in [w for w in ("home", "console", "panel", "config") if w in reachable]:
        status, heads, text = site.request(which, "GET", "/")
        csp = heads.get("content-security-policy", "")
        name = site.name(which)
        check(f"{name}: scripts only from the address itself, and no framing",
              "script-src 'self'" in csp and "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]
              and "frame-ancestors 'none'" in csp and heads.get("x-frame-options") == "DENY",
              csp or "no content policy")
        check(f"{name}: browsers are told to stay on HTTPS and not to guess file types",
              "max-age=" in heads.get("strict-transport-security", "")
              and heads.get("x-content-type-options") == "nosniff",
              f"hsts={heads.get('strict-transport-security')!r}")
        inline = [m for m in re.findall(r"<script\b([^>]*)>", text, flags=re.I) if "src=" not in m]
        handlers = re.findall(r"<[^>]+\son[a-z]+\s*=", text, flags=re.I)
        check(f"{name}: the page itself carries no inline script", not inline and not handlers,
              f"{len(inline)} inline, {len(handlers)} handlers")

    section("Each address knows which door it is")
    for which in [w for w in ("console",) + PRIVATE if w in reachable]:
        status, heads, body = site.json(which, "GET", "/api/auth/session")
        name = site.name(which)
        if status == 503 and body.get("error") == "not_open":
            check(f"{name} is shut for now, and says only that", True)
            continue
        check(f"{name} is the {DOOR[which]} door", status == 200 and body.get("door") == DOOR[which],
              f"HTTP {status} door={body.get('door')!r}")
        check(f"{name}: answers to requests carry no page of their own",
              "sandbox" in heads.get("content-security-policy", "")
              and "no-store" in heads.get("cache-control", ""),
              heads.get("content-security-policy", ""))
    if "panel" in reachable:
        for forged in ("config", "console"):
            status, _, body = site.json("panel", "GET", "/api/auth/session", headers={
                "X-Forwarded-Host": site.name(forged), "X-Forwarded-Proto": "http",
                "X-Forwarded-For": "203.0.113.9"})
            check(f"a request cannot name itself the {forged} door with a header",
                  status == 200 and body.get("door") == "panel", f"door={body.get('door')!r}")
        status, heads, _ = site.request("panel", "GET", "/", headers={"X-Forwarded-Proto": "http"})
        check("...nor claim to have come over plain HTTP",
              "max-age=" in heads.get("strict-transport-security", ""))

    section("The private doors' routes are not at the public addresses")
    # The last one is a path that exists nowhere: it must look exactly like
    # the others, or the difference would list the panel's routes from here.
    hidden = (("GET", "/api/admin/users"), ("GET", "/api/admin/audit"),
              ("GET", "/api/nodes/memory"), ("GET", "/api/instances"),
              ("GET", "/api/auth/tokens"), ("POST", "/api/auth/setup"),
              ("GET", "/api/agent/servers"), ("POST", "/api/agent/events"),
              ("GET", "/docs"), ("GET", "/openapi.json"),
              ("GET", f"/api/{secrets.token_hex(5)}"))
    for which in [w for w in ("home", "console") if w in reachable]:
        seen = {}
        for method, path in hidden:
            status, _, text = site.request(which, method, path,
                                           body={} if method == "POST" else None)
            seen[f"{method} {path}"] = status
        want = (404,) if open_now else (404, 503)
        bad = {k: v for k, v in seen.items() if v not in want}
        check(f"{site.name(which)}: {len(hidden) - 1} private routes and one made-up path, "
              f"all equally absent", not bad, str(bad))
    if "panel" in reachable:
        status, _, _ = site.request("panel", "GET", "/api/admin/users")
        check("...while the panel has them, behind a sign-in", status == 401, status)
        for path in ("/docs", "/openapi.json", "/redoc"):
            status, _, _ = site.request("panel", "GET", path)
            check(f"the API description ({path}) is not served", status == 404, status)
        status, _, body = site.json("panel", "GET", "/api/agent/servers")
        check("a node's route without a node's token is refused", status in (401, 403), status)

    if "panel" in reachable:
        section("A request from another address's page")
        nobody = {"username": f"nobody-{secrets.token_hex(3)}", "password": "not a real password"}
        status, _, body = site.json("panel", "POST", "/api/auth/login", body=nobody, headers={
            "Origin": site.origin("console"), "Sec-Fetch-Site": "same-site"})
        check("a sign-in posted from the console's page is refused before it is looked at",
              status == 403 and body.get("error") == "cross_site", f"HTTP {status} {body}")
        status, _, body = site.json("panel", "POST", "/api/auth/login", body=nobody, headers={
            "Origin": "https://example.org", "Sec-Fetch-Site": "cross-site"})
        check("...and from a stranger's page", status == 403 and body.get("error") == "cross_site",
              f"HTTP {status}")
        status, _, body = site.json("panel", "POST", "/api/auth/login", body=nobody, headers={
            "Origin": site.origin("panel"), "Sec-Fetch-Site": "same-origin"})
        check("...while the panel's own page is answered (wrong password)", status == 401, status)
    return open_now, reachable


# --- a new install: the first run ---------------------------------------------------

def first_run(site, args, reachable):
    section("A new install: from the setup code to an owner with two-factor")
    if "panel" not in reachable:
        check("the panel is reachable from here", False, "run this from the LAN or VPN")
        return
    password = "check-" + secrets.token_urlsafe(18)
    username = args.owner_name
    panel = Jar(site, "panel")
    status, s0, _ = panel.call("GET", "/api/auth/session")
    if not check("the install is waiting to be set up", status == 200 and s0.get("setup_required") is True,
                 "it already has an account; --new-install-code is for a new install only"):
        return
    status, _, _ = panel.call("POST", "/api/auth/login", {"username": "admin", "password": "password"})
    check("admin / password does not exist", status == 401, status)
    status, _, _ = Jar(site, "config").call("POST", "/api/auth/setup", {
        "code": args.new_install_code, "username": username, "password": password})
    check("the setup cannot be run at another address", status == 404, status)
    status, _, _ = panel.call("POST", "/api/auth/setup", {
        "code": "aaaaa-bbbbb-ccccc-ddddd", "username": username, "password": password})
    check("a wrong setup code is refused", status == 403, status)
    status, body, _ = panel.call("POST", "/api/auth/setup", {
        "code": args.new_install_code, "username": username, "password": password})
    if not check("the code from the log makes the owner", status == 200
                 and body.get("user", {}).get("is_owner") is True, f"HTTP {status} {body.get('detail')}"):
        return
    made = {"username": username, "password": password}
    try:
        _walk(site, panel, made)
    finally:
        if args.throwaway:
            print("\n  The owner's account this made is not shown (--throwaway): wipe the install.")
        else:
            print("\n  The owner's account this made (keep it, or wipe the install):")
            for k, v in made.items():
                print(f"      {k}: {v}")
            print("      (the check spent the next two-factor code on purpose: "
                  "wait a minute before signing in)")


def _walk(site, panel, made):
    username, password = made["username"], made["password"]
    status, _, _ = Jar(site, "panel").call("POST", "/api/auth/setup", {
        "code": "aaaaa-bbbbb-ccccc-ddddd", "username": "second", "password": password})
    check("the setup is gone once it has been used", status == 404, status)

    a = cookie_attrs(panel.raw)
    check("the panel's cookie is __Host-bf_panel: this address only, HTTPS only",
          (panel.cookie or "").startswith("__Host-bf_panel=") and "secure" in a
          and "httponly" in a and a.get("path") == "/" and "domain" not in a, panel.raw)
    check("...and is not sent along from other sites' pages (SameSite=Lax)",
          a.get("samesite", "").lower() == "lax", panel.raw)
    token = (panel.cookie or "=").split("=", 1)[1]
    for which in ("config", "dash", "support", "console"):
        seen = []
        for cookie in (panel.cookie, f"__Host-bf_{which}={token}", f"bf_{which}={token}"):
            status, _, _ = site.request(which, "GET", "/api/auth/2fa", cookie=cookie)
            seen.append(status)
        check(f"the panel's session is not a session at {site.name(which)}",
              all(s in (401, 503) for s in seen), str(seen))

    config = Jar(site, "config")
    status, body, _ = config.call("POST", "/api/auth/login", {"username": username, "password": password})
    ca = cookie_attrs(config.raw)
    check("the owner signs in at config and gets config's own cookie",
          status == 200 and (config.cookie or "").startswith("__Host-bf_config=")
          and body.get("door") == "config", f"HTTP {status} {config.raw}")
    check("...which is never sent from another site at all (SameSite=Strict)",
          ca.get("samesite", "").lower() == "strict", config.raw)
    status, body, _ = config.call("GET", "/api/config/pools")
    status2, _, _ = config.call("GET", "/api/auth/2fa")
    check("...and config does nothing for an owner without two-factor but let it be set up",
          status == 403 and body.get("error") == "two_factor_required" and status2 == 200,
          f"HTTP {status}, {status2}")

    console = Jar(site, "console")
    status, body, _ = console.call("GET", "/api/auth/session")
    check("the console is shut: the owner has no two-factor yet",
          status == 503 and body.get("error") == "not_open", status)
    status, heads, text = site.request("home", "GET", "/")
    check("...and so is the home page, which says so plainly",
          status == 503 and "Not open yet" in text and heads.get("retry-after"), status)
    status, _, _ = site.request("console", "GET", "/api/healthz")
    check("liveness still answers there", status == 200, status)

    status, setup, _ = panel.call("POST", "/api/auth/2fa/setup", {"password": password})
    if not check("the owner starts two-factor setup", status == 200 and setup.get("secret"),
                 setup.get("detail")):
        return
    made["two-factor secret"] = setup["secret"]
    status, enabled, _ = panel.call("POST", "/api/auth/2fa/enable", {"code": totp(setup["secret"])})
    check("...and turns it on with the code an authenticator app would show", status == 200,
          enabled.get("detail"))
    if enabled.get("recovery_codes"):
        made["recovery codes"] = " ".join(enabled["recovery_codes"])

    deadline, opened, body = time.time() + 15, 0, {}
    while time.time() < deadline:
        opened, body, _ = console.call("GET", "/api/auth/session")
        if opened == 200:
            break
        time.sleep(0.5)
    check("the console opens within seconds of that", opened == 200 and body.get("door") == "console",
          opened)
    for which in ("home", "www", "console", "config", "dash", "support"):
        status, _, text = site.request(which, "GET", "/")
        script = "/static/js/home.js" if which in ("home", "www") else "/static/js/door.js"
        check(f"{site.name(which)} serves its own small page, not the panel's",
              status == 200 and script in text and "app.js" not in text, status)
    status, _, text = site.request("home", "GET", "/api/home")
    check("the home page reads what is for sale, with nobody signed in",
          status == 200 and '"plans"' in text, status)
    status, _, text = site.request("panel", "GET", "/")
    check("the panel serves the full interface", status == 200 and "/static/js/app.js" in text, status)

    status, wrong, _ = console.call("POST", "/api/auth/login", {"username": username, "password": "nope"})
    status2, right, _ = console.call("POST", "/api/auth/login", {"username": username, "password": password})
    check("the owner cannot sign in at the console, and is told only what a wrong password is told",
          status == 401 and status2 == 401 and not console.cookie
          and wrong.get("detail") == right.get("detail"), f"{status}, {status2}")
    status, _, _ = site.request("home", "POST", "/api/auth/login",
                                body={"username": username, "password": password})
    check("there is no sign-in at the home page at all", status == 404, status)

    again = Jar(site, "panel")
    status, body, _ = again.call("POST", "/api/auth/login", {"username": username, "password": password})
    check("the owner's sign-in now stops for the code",
          status == 200 and body.get("two_factor") is True and not again.cookie, status)
    spend = Jar(site, "console")
    status, _, _ = spend.call("POST", "/api/auth/login/2fa", {
        "challenge": body.get("challenge"), "code": totp(setup["secret"], time.time() + 30)})
    check("...and a half-finished sign-in from the panel does not open the console",
          status == 401 and not spend.cookie, status)

    origin = {"Origin": site.origin("panel"), "Sec-Fetch-Site": "same-origin"}
    temp = {"username": f"temp-{secrets.token_hex(3)}", "password": password, "role": "guest"}
    status, body, _ = panel.call("POST", "/api/admin/users", temp, headers=origin)
    check("a browser's change without the request token is refused",
          status == 403 and body.get("error") == "csrf", f"HTTP {status}")
    panel.call("GET", "/api/auth/session")
    status, body, _ = panel.call("POST", "/api/admin/users", temp,
                                 headers={**origin, "X-BF-CSRF": panel.csrf or ""})
    check("...and with it goes through", status == 200, body.get("detail"))
    status, body, _ = panel.call("DELETE", f"/api/admin/users/{temp['username']}", headers={
        "Origin": site.origin("console"), "Sec-Fetch-Site": "same-site",
        "X-BF-CSRF": panel.csrf or ""})
    check("the console's page cannot change a panel account, token or not",
          status == 403 and body.get("error") == "cross_site", f"HTTP {status}")
    status, _, _ = panel.call("DELETE", f"/api/admin/users/{temp['username']}",
                              headers={**origin, "X-BF-CSRF": panel.csrf or ""})
    check("the panel's own page can", status == 200, status)

    ghost = f"ghost-{secrets.token_hex(3)}"
    site.request("panel", "POST", "/api/auth/login", body={"username": ghost, "password": "x"},
                 headers={"X-Forwarded-For": "6.6.6.6", "X-Real-IP": "6.6.6.6",
                          "Forwarded": "for=6.6.6.6"})
    status, log, _ = panel.call("GET", f"/api/admin/audit?actor={ghost}&limit=5")
    ips = [e.get("ip") for e in log.get("items", [])]
    check("the audit log records the address the connection came from, not one the sender typed",
          bool(ips) and ips[0] not in ("6.6.6.6", "", None), str(ips))
    if ips:
        note(f"it recorded {ips[0]} for this machine")


def main():
    p = argparse.ArgumentParser(description="Check a running six-address BlessForge install.",
                                epilog="See the top of this file for examples.")
    p.add_argument("--domain", required=True, help="BF_DOMAIN: the name the seven addresses hang off")
    p.add_argument("--ip", help="reach every name at this address instead of asking DNS (a test box)")
    p.add_argument("--https-port", type=int, default=443)
    p.add_argument("--http-port", type=int, default=80, help="0 skips the plain-HTTP check")
    p.add_argument("--ca", help="a certificate authority file to trust (Caddy's root.crt for `tls internal`)")
    p.add_argument("--insecure", action="store_true", help="do not verify certificates (a test box only)")
    p.add_argument("--outside", action="store_true",
                   help="this machine is NOT on the LAN/VPN: the private names must not answer")
    p.add_argument("--new-install-code", metavar="CODE",
                   help="the setup code from the log of a NEW install: makes the owner and walks the first run")
    p.add_argument("--owner-name", default="owner", help="the owner's username for --new-install-code")
    p.add_argument("--throwaway", action="store_true",
                   help="with --new-install-code: the install will be wiped, so do not print the account")
    args = p.parse_args()

    site = Site(args)
    print(f"BlessForge front doors at {site.domain}"
          + (f" (every name at {args.ip})" if args.ip else "")
          + (", seen from outside" if args.outside else ", seen from the LAN/VPN"))
    open_now, reachable = outside_checks(site, args)
    if args.new_install_code:
        first_run(site, args, reachable)
    elif open_now is False:
        print("\n  The public addresses are shut because no owner has two-factor sign-in on yet.")

    failed = results.count(False)
    print(f"\n{len(results) - failed} of {len(results)} held."
          + (f" {failed} DID NOT." if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
