#!/usr/bin/env python3
"""The front doors, over real HTTP, on a new install with split addresses.

`test_doors.py` runs the guard in front of a stub. This runs the whole
server the way a public install starts -- BLESSFORGE_HOSTS set, no accounts,
nothing with a known password -- and walks it from the setup code in the
log to an owner with two-factor on:

  * the first account is made with the setup code and nothing else;
  * each address sets its own cookie, and one is not a session at another;
  * the right password at the wrong address is "do not match", not a hint;
  * the public addresses stay shut until the owner has two-factor on;
  * an admin cannot take over the owner, and only an owner makes an owner;
  * the pages carry no inline script, so the content policy can forbid it.

Needs the server `run_http_tests.py` starts for it (fresh state, six test
host names, BF_URL and BF_LOG in the environment):

    python dev/tools/run_http_tests.py test_doors_http
"""
import asyncio
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

BASE = os.environ.get("BF_URL", "http://127.0.0.1:8724").rstrip("/")
LOG = os.environ.get("BF_LOG", "")
HOSTS = {d: f"{d}.bf.test" for d in ("home", "console", "panel", "config", "dash", "support")}
out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""))


class Client:
    """A browser's cookie jar for ONE address, and nothing else of a browser:
    no Origin, no Sec-Fetch-Site, so the request token is not asked for
    unless a test adds those headers itself."""

    def __init__(self, door):
        self.door, self.cookie, self.raw_cookie, self.csrf = door, None, "", None

    def call(self, method, path, body=None, host=None, headers=None, cookie=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(BASE + path, data=data, method=method)
        req.add_header("Host", host or HOSTS[self.door])
        if data:
            req.add_header("content-type", "application/json")
        jar = cookie if cookie is not None else self.cookie
        if jar:
            req.add_header("cookie", jar)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                status, heads, text = r.status, r.headers, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status, heads, text = e.code, e.headers, e.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            return 0, {"detail": f"{type(e).__name__}: {e}"}, {}
        raw = heads.get("set-cookie")
        if raw and cookie is None:
            self.raw_cookie = raw
            value = raw.split(";")[0]
            self.cookie = value if value.split("=", 1)[1] else None
        try:
            parsed = json.loads(text) if text else {}
        except ValueError:
            parsed = {"text": text}
        if isinstance(parsed, dict) and parsed.get("csrf"):
            self.csrf = parsed["csrf"]
        return status, parsed, heads


def attrs(raw):
    return {p.strip().split("=")[0].lower(): (p.strip().split("=", 1) + [""])[1]
            for p in raw.split(";")[1:]}


PW = "a fine long passphrase"
panel = Client("panel")

# --- 0. the precondition: a new install, addresses split -----------------------
status, s0, _ = panel.call("GET", "/api/auth/session")
if status != 200 or not s0.get("setup_required"):
    print(f"SKIP  this needs a FRESH server started with BLESSFORGE_HOSTS (HTTP {status}, "
          f"setup_required={s0.get('setup_required')}). Use dev/tools/run_http_tests.py.")
    sys.exit(0)

# --- 1. nothing with a known password exists ------------------------------------
check("a new install says it is waiting to be set up", s0.get("setup_required") is True)
check("...and that nobody is signed in", s0.get("authenticated") is False and s0.get("door") == "panel")
status, body, _ = panel.call("POST", "/api/auth/login", {"username": "admin", "password": "password"})
check("admin / password does not exist", status == 401, status)
status, s_cfg, _ = Client("config").call("GET", "/api/auth/session")
check("the other addresses do not offer the setup", s_cfg.get("setup_required") is False)
status, _, _ = Client("config").call("POST", "/api/auth/setup",
                                     {"code": "x", "username": "eve", "password": PW})
check("...and cannot run it", status == 404, status)

log_text = pathlib.Path(LOG).read_text(errors="replace") if LOG else ""
m = re.search(r"setup code[^\n]*\n\s*\n\s+([a-z2-7]{5}(?:-[a-z2-7]{5}){3})", log_text)
check("the server log shows the setup code", bool(m), log_text[-300:] if not m else "")
code = m.group(1) if m else ""

status, body, _ = panel.call("POST", "/api/auth/setup",
                             {"code": "aaaaa-bbbbb-ccccc-ddddd", "username": "eve", "password": PW})
check("a wrong setup code is refused", status == 403, status)
status, body, _ = panel.call("POST", "/api/auth/setup",
                             {"code": code, "username": "chief", "password": "password"})
check("the right code with a weak password is refused", status == 400, body.get("detail"))
status, body, _ = panel.call("POST", "/api/auth/setup",
                             {"code": code, "username": "chief", "password": PW},
                             headers={"Origin": f"http://{HOSTS['console']}"})
check("the setup posted from another address is refused", status == 403, status)
status, body, _ = panel.call("POST", "/api/auth/setup",
                             {"code": code.upper().replace("-", " "), "username": "chief",
                              "password": PW})
check("the right code makes the owner, however it was typed", status == 200, body.get("detail"))
check("...who is an admin and the owner, signed in at the panel",
      body.get("user", {}).get("is_owner") is True and body["user"].get("is_admin") is True
      and body.get("door") == "panel" and bool(panel.cookie))
check("...with no forced password change (they just chose it)",
      body.get("user", {}).get("must_change_password") is False)
status, _, _ = Client("panel").call("POST", "/api/auth/setup",
                                    {"code": code, "username": "second", "password": PW})
check("the code works once", status == 404, status)
status, s1, _ = panel.call("GET", "/api/auth/session")
check("the install no longer asks to be set up",
      s1.get("setup_required") is False and s1.get("authenticated") is True)

# --- 2. the cookie belongs to the address ---------------------------------------
a = attrs(panel.raw_cookie)
check("the panel's cookie is bf_panel", (panel.cookie or "").startswith("bf_panel="), panel.cookie)
check("it is HttpOnly, Path=/, SameSite=Lax and has NO Domain",
      "httponly" in a and a.get("path") == "/" and a.get("samesite", "").lower() == "lax"
      and "domain" not in a, panel.raw_cookie)
check("over plain HTTP it is not marked Secure (it would never be sent)", "secure" not in a)

secure = Client("panel")
status, body, _ = secure.call("POST", "/api/auth/login", {"username": "chief", "password": PW},
                              headers={"X-Forwarded-Proto": "https"})
sa = attrs(secure.raw_cookie)
check("behind the HTTPS proxy the cookie is __Host- and Secure",
      status == 200 and (secure.cookie or "").startswith("__Host-bf_panel=") and "secure" in sa
      and "domain" not in sa, secure.raw_cookie)

token = panel.cookie.split("=", 1)[1]
for door in ("config", "dash", "support", "console"):
    other = Client(door)
    status, _, _ = other.call("GET", "/api/auth/2fa", cookie=f"bf_{door}={token}")
    status2, _, _ = other.call("GET", "/api/auth/2fa", cookie=panel.cookie)
    check(f"the panel session is not a session at {door}", status in (401, 503)
          and status2 in (401, 503), f"{status}, {status2}")

config = Client("config")
status, body, _ = config.call("POST", "/api/auth/login", {"username": "chief", "password": PW})
ca = attrs(config.raw_cookie)
check("the owner signs in at config, with config's own cookie",
      status == 200 and (config.cookie or "").startswith("bf_config=") and body.get("door") == "config")
check("the staff addresses use SameSite=Strict", ca.get("samesite", "").lower() == "strict",
      config.raw_cookie)

# --- 3. the public addresses are shut until the owner has two-factor --------------
console, home = Client("console"), Client("home")
status, body, heads = console.call("GET", "/api/auth/session")
check("the console is not open yet", status == 503 and body.get("error") == "not_open", status)
status, body, heads = home.call("GET", "/")
check("...nor is the home page, and it says so plainly",
      status == 503 and "Not open yet" in body.get("text", "") and heads.get("retry-after"), status)
status, _, _ = console.call("GET", "/api/healthz")
check("liveness still answers there", status == 200, status)

from app import access  # noqa: E402 -- only its pure TOTP arithmetic
status, setup, _ = panel.call("POST", "/api/auth/2fa/setup", {"password": PW})
check("the owner starts two-factor setup", status == 200 and setup.get("secret"), setup.get("detail"))
status, enabled, _ = panel.call("POST", "/api/auth/2fa/enable",
                                {"code": access.code_at(setup.get("secret", ""), time.time())})
check("...and turns it on", status == 200, enabled.get("detail"))

deadline, opened = time.time() + 12, 0
while time.time() < deadline:
    opened, body, _ = console.call("GET", "/api/auth/session")
    if opened == 200:
        break
    time.sleep(0.5)
check("the console opens within seconds of that", opened == 200, opened)
check("...as the console, with nobody signed in",
      body.get("door") == "console" and body.get("authenticated") is False
      and body.get("setup_required") is False and body.get("default_password_in_use") is False)

# --- 4. the right password at the wrong address -----------------------------------
status, wrong, _ = console.call("POST", "/api/auth/login", {"username": "chief", "password": "nope"})
status2, right, _ = console.call("POST", "/api/auth/login", {"username": "chief", "password": PW})
check("the owner cannot sign in at the console", status2 == 401 and not console.cookie, status2)
check("...and is told exactly what a wrong password is told",
      status == 401 and wrong.get("detail") == right.get("detail"), f"{wrong} / {right}")
status, _, _ = home.call("POST", "/api/auth/login", {"username": "chief", "password": PW})
check("there is no sign-in at home at all", status == 404, status)


def sign_in(door, username, password=PW):
    """Password, then the code if the account has two-factor."""
    c = Client(door)
    status, body, _ = c.call("POST", "/api/auth/login", {"username": username, "password": password})
    if status == 200 and body.get("two_factor"):
        status, body, _ = c.call("POST", "/api/auth/login/2fa", {
            "challenge": body["challenge"],
            "code": access.code_at(setup["secret"], time.time() + 30)})
    return c, status, body


# The panel session predates two-factor; it is still good (enabling does not
# end the session that enabled it).
for name, role in (("deputy", "admin"), ("friend", "member")):
    status, body, _ = panel.call("POST", "/api/admin/users", {
        "username": name, "password": PW, "role": role, "must_change": False})
    check(f"the owner makes the {role} `{name}`", status == 200, body.get("detail"))
status, body, _ = panel.call("POST", "/api/admin/users", {
    "username": "clerk", "password": PW, "role": "billing", "must_change": False})
check("the panel cannot hand out a staff role", status == 400, status)

deputy, status, body = sign_in("panel", "deputy")
check("the second admin signs in at the panel", status == 200 and body["user"]["is_owner"] is False)
_, status, _ = sign_in("config", "deputy")
check("...but not at config: an admin is not the owner", status == 401, status)
_, status, _ = sign_in("dash", "deputy")
check("...and may open the dashboard", status == 200, status)
_, status, _ = sign_in("dash", "friend")
check("a friend of the house may not", status == 401, status)
friend, status, _ = sign_in("panel", "friend")
check("...and uses the panel as before", status == 200, status)

# A 2FA challenge earned at one door cannot be spent at another.
c = Client("panel")
status, body, _ = c.call("POST", "/api/auth/login", {"username": "chief", "password": PW})
check("the owner's sign-in now stops for the code", status == 200 and body.get("two_factor") is True)
spend = Client("console")
status, body2, _ = spend.call("POST", "/api/auth/login/2fa", {
    "challenge": body.get("challenge"), "code": access.code_at(setup["secret"], time.time() + 60)})
check("a challenge from the panel does not open the console",
      status == 401 and not spend.cookie, status)

# --- 5. the owner is not an admin's to take ----------------------------------------
status, body, _ = deputy.call("POST", "/api/admin/users/chief/password",
                              {"password": "another long passphrase"})
check("an admin cannot reset the owner's password", status == 403, body.get("detail"))
status, _, _ = deputy.call("DELETE", "/api/admin/users/chief/2fa")
check("...nor turn the owner's two-factor off", status == 403, status)
status, _, _ = deputy.call("POST", "/api/admin/users/chief", {"disabled": True})
check("...nor suspend them", status == 403, status)
status, _, _ = deputy.call("POST", "/api/admin/users/chief", {"role": "member"})
check("...nor demote them", status == 403, status)
status, _, _ = deputy.call("DELETE", "/api/admin/users/chief")
check("...nor delete them", status == 403, status)
status, _, _ = deputy.call("DELETE", "/api/admin/users/chief/sessions")
check("...nor sign them out", status == 403, status)
status, _, _ = deputy.call("POST", "/api/admin/users/deputy/owner", {"owner": True, "password": PW})
check("an admin cannot make themselves an owner", status == 403, status)
status, _, _ = friend.call("POST", "/api/admin/users/friend/owner", {"owner": True, "password": PW})
check("a member cannot even ask", status == 403, status)
status, _, _ = deputy.call("POST", "/api/admin/users/friend/password", {"password": "new long passphrase"})
check("an admin still looks after ordinary accounts", status == 200, status)

status, _, _ = panel.call("POST", "/api/admin/users/deputy/owner", {"owner": True, "password": "wrong"})
check("making an owner needs the owner's password again", status == 403, status)
thief, status, _ = sign_in("panel", "chief")
tries = [thief.call("POST", "/api/admin/users/deputy/owner",
                    {"owner": True, "password": f"guess {n}"})[0] for n in range(6)]
check("a session that keeps guessing that password is ended",
      tries[:4] == [403] * 4 and tries[4] == 401 and tries[5] == 401, tries)
status, _, _ = panel.call("POST", "/api/admin/users/friend/owner", {"owner": True, "password": PW})
check("a member cannot be made an owner", status == 409, status)
status, body, _ = panel.call("POST", "/api/admin/users/deputy/owner", {"owner": True, "password": PW})
check("the owner can make an admin an owner", status == 200 and body["user"]["is_owner"] is True,
      body.get("detail"))
dcfg, status, _ = sign_in("config", "deputy")
check("...who can then open config", status == 200 and bool(dcfg.cookie), status)
status, _, _ = panel.call("POST", "/api/admin/users/deputy/owner", {"owner": False, "password": PW})
check("the owner can take it back", status == 200, status)
status, _, _ = dcfg.call("GET", "/api/auth/2fa")
check("...and their config session ends that moment", status == 401, status)

# --- 6. the request token, in a real browser's shape ----------------------------------
origin = {"Origin": f"http://{HOSTS['panel']}"}
status, body, _ = panel.call("POST", "/api/admin/users",
                             {"username": "temp", "password": PW, "role": "guest"}, headers=origin)
check("a browser's change without the token is refused", status == 403 and body.get("error") == "csrf")
status, body, _ = panel.call("POST", "/api/admin/users",
                             {"username": "temp", "password": PW, "role": "guest"},
                             headers={**origin, "X-BF-CSRF": panel.csrf or ""})
check("with the token from /api/auth/session it goes through", status == 200, body.get("detail"))
status, body, _ = panel.call("DELETE", "/api/admin/users/temp", headers={
    "Origin": f"http://{HOSTS['console']}", "X-BF-CSRF": panel.csrf or ""})
check("the console's page cannot delete a panel account, token or not",
      status == 403 and body.get("error") == "cross_site", body)
status, _, _ = panel.call("DELETE", "/api/admin/users/temp",
                          headers={**origin, "X-BF-CSRF": panel.csrf or ""})
check("the panel's own page can", status == 200, status)

# --- 7. who the audit log says it was ------------------------------------------------
Client("panel").call("POST", "/api/auth/login", {"username": "ghost", "password": "x"},
                     headers={"X-Forwarded-For": "6.6.6.6, 198.51.100.77"})
status, log, _ = panel.call("GET", "/api/admin/audit?actor=ghost&limit=5")
ips = [e.get("ip") for e in log.get("items", [])]
check("the audit log records the address the proxy saw, not the one that was typed",
      ips and ips[0] == "198.51.100.77", str(ips))

# --- 8. the pages -----------------------------------------------------------------
status, page, heads = panel.call("GET", "/")
check("the panel address serves the full interface",
      status == 200 and "/static/js/app.js" in page.get("text", ""))
check("...with the content policy on it",
      "script-src 'self'" in heads.get("content-security-policy", "")
      and heads.get("x-frame-options") == "DENY")
for door in ("console", "config", "dash", "support", "home"):
    status, page, heads = Client(door).call("GET", "/")
    text = page.get("text", "")
    script = "/static/js/home.js" if door == "home" else "/static/js/door.js"
    check(f"{door} serves its own small page, not the panel's",
          status == 200 and script in text and "app.js" not in text, status)
status, _, _ = Client("console").call("GET", "/status")
check("the status page is not the console's", status == 404, status)
status, _, heads = panel.call("GET", "/api/auth/session")
check("an API answer is sandboxed, should a browser ever show it as a page",
      "sandbox" in heads.get("content-security-policy", ""))
api_docs = [panel.call("GET", p)[0] for p in ("/docs", "/redoc", "/openapi.json")]
check("a public install does not publish a map of its own API", api_docs == [404] * 3, api_docs)
status, _, _ = panel.call("GET", "/", host="203.0.113.77")
check("an address that is not ours gets nothing", status == 404, status)

inline = []
for html in sorted((ROOT / "app" / "static").glob("*.html")):
    text = re.sub(r"<noscript>.*?</noscript>", "", html.read_text(), flags=re.S)
    if re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text):
        inline.append(f"{html.name}: inline <script>")
    if re.search(r"<[^>]+\son[a-z]+\s*=", text):
        inline.append(f"{html.name}: inline event handler")
    if re.search(r"javascript:", text, flags=re.I):
        inline.append(f"{html.name}: javascript: URL")
check("no page carries an inline script or handler (the policy would block it)",
      not inline, "; ".join(inline))

# --- 9. the live console socket -----------------------------------------------------
try:
    import websockets
except ImportError:
    websockets = None

if websockets:
    ws_base = BASE.replace("http://", "ws://")

    async def close_code(door, cookie=None, origin=None):
        # The socket client writes its own Host header, so the address arrives
        # the way it does behind the proxy: forwarded, from this machine.
        heads = {"X-Forwarded-Host": HOSTS[door]}
        if cookie:
            heads["Cookie"] = cookie
        try:
            async with websockets.connect(
                    f"{ws_base}/api/instances/aaaa1111/console/ws",
                    additional_headers=heads, origin=origin, open_timeout=10) as ws:
                try:
                    await asyncio.wait_for(ws.recv(), timeout=3)
                except asyncio.TimeoutError:
                    return "open"
                except websockets.ConnectionClosed as e:
                    return e.code
                return "open"
        except websockets.exceptions.InvalidStatus as e:
            return f"http {e.response.status_code}"
        except websockets.ConnectionClosed as e:
            return e.code

    async def sockets():
        return (await close_code("panel"),
                await close_code("panel", panel.cookie, f"http://{HOSTS['console']}"),
                await close_code("console", panel.cookie),
                await close_code("dash", panel.cookie),
                await close_code("panel", panel.cookie, f"http://{HOSTS['panel']}"))

    nobody, sibling, at_console, at_dash, own = asyncio.run(sockets())
    # Closed before it was accepted reaches a client as a refused handshake.
    refused = lambda got, code: got == code or got == "http 403"  # noqa: E731
    check("the panel's own page is given the console socket", own == "open", own)
    check("the console socket refuses a caller with no session", refused(nobody, 4401), nobody)
    check("...a socket opened by the console address's page", refused(sibling, 4403), sibling)
    check("...and does not exist at the console or dashboard addresses",
          refused(at_console, 4404) and refused(at_dash, 4404), f"{at_console}, {at_dash}")
else:
    print("SKIP  the socket checks need the `websockets` package")

print(f"\n{sum(out)}/{len(out)} checks passed")
sys.exit(0 if all(out) else 1)
