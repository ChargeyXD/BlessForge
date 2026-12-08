#!/usr/bin/env python3
"""The whole of a customer's first day, for real, as one run.

Step 3 of the panel restructure is done when "a test customer signs up,
receives an allowance from the owner, makes a Paper server, and can see
nothing else". Every link of that is checked on its own elsewhere
(test_accounts, test_allowances, test_wall, live_soldnet). This joins them,
with nothing pretended:

  * the panel as its own process, on six addresses, from an empty database:
    the owner is made with the setup code from its log and turns two-factor
    on, as on a new public install;
  * a node agent as its own process on the Docker runtime, started from the
    config the panel hands out when the node is registered;
  * mail over a real SMTP conversation, to a sink in this file: the links a
    customer clicks are read out of the mails as they arrive;
  * one customer who signs up, one whom the owner invites;
  * the owner shares the machine's memory out and gives the first customer
    room, each with a new two-factor code;
  * that customer makes a **Paper** server at the console. The agent
    downloads Paper, and the server's first boot (which fetches Minecraft
    itself from Mojang) happens inside the customer's container, on the
    closed network, through the public resolvers;
  * then: the server answers a Minecraft ping from outside; the customer
    reads its console and types a command; from inside that very container
    the machine cannot be reached; the other customer, and the panel, see
    nothing of it;
  * then what a customer can try: her sign-in at the other addresses, a
    request forged by another page, the other customer trying every console
    route that takes an id with each of hers, actions that are not hers to
    take, a cookie kept after signing out, guessing her password, asking
    who has an account, and from inside her server: secrets in its
    environment, writing outside her folder, running what it writes,
    gaining privilege, a namespace of its own;
  * the owner sees it at the config address and ends it.

Needs: Docker, this user able to use it and NOT root, the firewall table
(`sudo sh deploy/net/install.sh`), the server runtime image for Java 21
under the name the agent asks for, and the internet.

    python3 dev/tools/live_customer.py --base DIR [--minecraft 1.21.4]

CI runs it after live_soldnet.py, on the same machine.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import access  # noqa: E402 -- only for what a phone's code app does
from agent import memory, soldnet  # noqa: E402 -- names and sums only
from agent.ping import ping  # noqa: E402

DOORS = ("home", "console", "panel", "config", "dash", "support")
HOSTS = {d: f"{d}.bf.test" for d in DOORS}
PW = "a fine long passphrase"
GB = 1024
out: list[bool] = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra != "" else ""),
          flush=True)
    return bool(cond)


def section(title):
    print(f"\n== {title}", flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def sh(*argv, timeout=60):
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", "timed out")


class Browser:
    """One browser at one address: a cookie, and the Host it asked for."""

    def __init__(self, base, door):
        self.base, self.door, self.cookie = base, door, None

    def call(self, method, path, body=None, timeout=90, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Host", HOSTS[self.door])
        for name, value in (headers or {}).items():
            req.add_header(name, value)
        if data:
            req.add_header("content-type", "application/json")
        if self.cookie:
            req.add_header("cookie", self.cookie)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                status, heads, text = r.status, r.headers, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status, heads, text = e.code, e.headers, e.read().decode("utf-8", "replace")
        except Exception as e:      # noqa: BLE001
            return 0, {"detail": f"{type(e).__name__}: {e}"}
        raw = heads.get("set-cookie")
        if raw:
            value = raw.split(";")[0]
            self.cookie = value if value.split("=", 1)[1] else None
        try:
            return status, (json.loads(text) if text else {})
        except ValueError:
            return status, {"text": text}


class Phone:
    """The owner's code app. A code works once, so each new one is from a
    later time step than the last; it waits for the clock only when it has to."""

    def __init__(self):
        self.secret, self.last = "", 0

    async def code(self) -> str:
        step = max(int(time.time() // 30), self.last + 1)
        while step > int(time.time() // 30) + 1:
            await asyncio.sleep(1)
        self.last = step
        return access.code_at(self.secret, step * 30)


class Mailbox:
    """An SMTP server that keeps what it is given."""

    def __init__(self):
        self.mails: list[tuple[str, str]] = []
        self.port = 0

    async def start(self):
        server = await asyncio.start_server(self._talk, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        return server

    async def _talk(self, reader, writer):
        async def say(line):
            writer.write(line.encode() + b"\r\n")
            await writer.drain()
        to, body = "", []
        try:
            await say("220 sink ESMTP")
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                verb = line.upper()
                if verb.startswith(("EHLO", "HELO")):
                    writer.write(b"250-sink\r\n250 8BITMIME\r\n")
                    await writer.drain()
                elif verb.startswith("RCPT TO:"):
                    to = line[8:].strip().strip("<>").lower()
                    await say("250 ok")
                elif verb == "DATA":
                    await say("354 go on")
                    while True:
                        row = (await reader.readline()).decode("utf-8", "replace")
                        if row.rstrip("\r\n") == "." or not row:
                            break
                        body.append(row)
                    self.mails.append((to, "".join(body)))
                    body = []
                    await say("250 kept")
                elif verb == "QUIT":
                    await say("221 bye")
                    break
                else:
                    await say("250 ok")
        except Exception:       # noqa: BLE001 -- a sink does not complain
            pass
        finally:
            writer.close()

    async def link(self, address, seconds=40):
        """The link in the newest mail to `address`, once it has come."""
        import email
        import email.policy
        deadline = time.time() + seconds
        while time.time() < deadline:
            for to, raw in reversed(self.mails):
                if to != address.lower():
                    continue
                msg = email.message_from_string(raw, policy=email.policy.default)
                part = msg.get_body(preferencelist=("plain",)) or msg
                text = part.get_content() if hasattr(part, "get_content") else raw
                m = re.search(r"http://\S+#/(finish|reset)/(\S+)", text)
                if m:
                    return m.group(0), m.group(2)
            await asyncio.sleep(0.5)
        return None, None


async def until(pred, seconds, every=1.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        got = pred()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return got
        await asyncio.sleep(every)
    return None


def inside(container, host, port):
    """One try at a TCP connection from inside a running container."""
    script = ('o=$(timeout 4 bash -c "exec 3<>/dev/tcp/$1/$2" 2>&1); r=$?; '
              'if [ "$r" -eq 0 ]; then echo open; elif [ "$r" -eq 124 ]; then echo timeout; '
              'else case "$o" in *efused*) echo refused;; *) echo unreachable;; esac; fi')
    r = sh("docker", "exec", container, "bash", "-c", script, "try", str(host), str(port),
           timeout=20)
    return (r.stdout.strip().splitlines() or [f"? {r.stderr.strip()[:80]}"])[-1]


async def main(base: pathlib.Path, minecraft: str) -> int:
    api_port, agent_port = free_port(), free_port()
    api = f"http://127.0.0.1:{api_port}"
    mailbox = Mailbox()
    smtp = await mailbox.start()
    log_path = base / "procs.log"
    log = open(log_path, "ab")
    env = {
        **os.environ,
        "ENGINE": "agent",
        "DATA_DIR": str(base / "panel"), "STATE_DIR": str(base / "panel" / "state"),
        "CACHE_DIR": str(base / "panel" / "cache"),
        "DATABASE_URL": f"sqlite+aiosqlite:///{(base / 'panel.db').as_posix()}",
        "BLESSFORGE_SECRET": os.urandom(32).hex(),
        "PUBLIC_API_URL": api,
        "BLESSFORGE_HOSTS": ",".join(f"{d}={h}" for d, h in HOSTS.items()),
        "BLESSFORGE_SERVE": "all", "BLESSFORGE_LINK_SCHEME": "http",
        "MAIL_FROM": "Fox Hosting <hello@fox.example>", "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": str(mailbox.port), "SMTP_TLS": "none",
        "SMTP_USER": "", "SMTP_PASSWORD": "",
        "CUSTOMER_SIGNUP": "true", "GAME_PORT_RANGE": "25700-25720",
        "TURNSTILE_SITE_KEY": "", "TURNSTILE_SECRET": "", "TRUSTED_PROXIES": "",
        "REDIS_URL": "", "CURSEFORGE_API_KEY": "", "CURSEFORGE_API_KEY_B64": "",
        "OLLAMA_URL": "", "UPDATE_CHECK_HOURS": "0",
    }
    env.pop("TEST_DATABASE_URL", None)
    panel_secret = env["BLESSFORGE_SECRET"]
    procs: list[subprocess.Popen] = []
    made: list[str] = []            # containers to clear away at the end
    panel, config, console_a, console_b, stranger = (
        Browser(api, "panel"), Browser(api, "config"), Browser(api, "console"),
        Browser(api, "console"), Browser(api, "console"))
    phone = Phone()

    try:
        # ----------------------------------------------------------------------------------
        section("1. a new install: the owner, two-factor, and a machine")
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(api_port), "--log-level", "warning", "--no-proxy-headers"],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT))
        up = await until(lambda: Browser(api, "panel").call("GET", "/api/healthz")[0] == 200, 60)
        if not check("the panel comes up on six addresses, with nobody in it", up):
            return 1

        def setup_code():
            m = re.search(r"setup code[^\n]*\n\s*\n\s+([a-z2-7]{5}(?:-[a-z2-7]{5}){3})",
                          log_path.read_text(errors="replace"))
            return m.group(1) if m else None
        code = await until(setup_code, 20)
        status, body = panel.call("POST", "/api/auth/setup",
                                  {"code": code or "", "username": "chief", "password": PW})
        check("the setup code from its log makes the owner", status == 200
              and body.get("user", {}).get("is_owner") is True, body.get("detail"))
        status, body = console_a.call("GET", "/api/account/options")
        check("the console is shut to everybody until the owner has two-factor on",
              status != 200, status)
        status, setup = panel.call("POST", "/api/auth/2fa/setup", {"password": PW})
        phone.secret = setup.get("secret", "")
        status, body = panel.call("POST", "/api/auth/2fa/enable", {"code": await phone.code()})
        check("the owner turns two-factor on", status == 200, body.get("detail"))

        servers_root, state_dir = base / "node" / "servers", base / "node" / "state"
        servers_root.mkdir(parents=True, exist_ok=True)
        state_dir.mkdir(parents=True, exist_ok=True)
        status, node = panel.call("POST", "/api/admin/nodes", {
            "name": "Kitsune", "fqdn": "127.0.0.1", "agent_port": agent_port, "scheme": "http",
            "runtime": "docker",
            "agent": {"listen_port": agent_port, "servers_root": str(servers_root),
                      "state_dir": str(state_dir), "game_bind_ip": "0.0.0.0",
                      "container_uid": os.getuid(), "container_gid": os.getgid(),
                      "stop_timeout": 30}})
        node_id = (node.get("node") or {}).get("id")
        check("the owner registers a machine, and is handed its agent's config",
              status == 200 and node_id and "token = " in node.get("config", ""),
              node.get("detail"))
        cfg_path = base / "agent.toml"
        cfg_path.write_text(node.get("config", ""), encoding="utf-8")
        cfg_path.chmod(0o600)
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "agent.main:app", "--host", "0.0.0.0",
             "--port", str(agent_port), "--log-level", "warning"],
            cwd=ROOT, env={**env, "BLESSFORGE_AGENT_CONFIG": str(cfg_path)},
            stdout=log, stderr=subprocess.STDOUT))

        def online():
            items = panel.call("GET", "/api/admin/nodes")[1].get("items") or []
            return next((i for i in items if i["id"] == node_id and i["state"] == "online"),
                        None)
        check("its agent starts from that config on the Docker runtime and reports in",
              await until(online, 60))

        # ----------------------------------------------------------------------------------
        section("2. the owner makes the machine sellable")
        status, body = config.call("POST", "/api/auth/login",
                                   {"username": "chief", "password": PW})
        status, body = config.call("POST", "/api/auth/login/2fa", {
            "challenge": body.get("challenge"), "code": await phone.code()})
        check("the owner signs in at the config address, with a code",
              status == 200 and body.get("door") == "config", body.get("detail"))

        def machine():
            nodes = config.call("GET", "/api/config/pools")[1].get("nodes") or []
            return next((n for n in nodes if n["node"] == node_id), {})
        total = (await until(lambda: machine() if machine().get("live_total_mb") else None,
                             30) or {}).get("live_total_mb") or 0
        status, body = config.call("POST", f"/api/config/pools/{node_id}/network")
        net = body.get("network") or {}
        if not check("the machine's wall is up: its agent has proven it from inside two "
                     "containers", status == 200 and net.get("closed") is True, body):
            print("\nwithout the wall no sold server is made here "
                  "(sudo sh deploy/net/install.sh)", flush=True)
            return 1
        status, body = config.call("PUT", f"/api/config/pools/{node_id}", {
            "code": await phone.code(), "system_mb": 1 * GB, "headroom_mb": GB // 2,
            "house_mb": 1 * GB})
        check(f"its {total} MB are shared out, with a new code: what is left over may be sold",
              status == 200 and machine().get("commercial_mb", 0) >= 3 * GB,
              body.get("detail") or machine().get("commercial_mb"))

        # ----------------------------------------------------------------------------------
        section("3. two customers: one signs up, one is invited")
        ann, ben = "ann@example.org", "ben@example.org"
        status, body = console_a.call("POST", "/api/account/signup", {"email": ann})
        check("a stranger asks for an account at the console with an address and nothing "
              "else", status == 200, body)
        link, token = await mailbox.link(ann)
        check("a mail arrives over SMTP with a link to the console",
              bool(link) and link.startswith(f"http://{HOSTS['console']}/#/finish/"), link)
        status, body = console_a.call("POST", "/api/account/finish",
                                      {"token": token, "password": PW, "display": "Ann"})
        check("the page it opens is where the password is chosen: the account exists from "
              "then, signed in at the console",
              status == 200 and body.get("user", {}).get("realm") == "customer"
              and body.get("door") == "console", body.get("detail"))
        status, body = stranger.call("POST", "/api/account/finish",
                                     {"token": token, "password": PW, "display": "Eve"})
        check("the link works once", status in (400, 404, 410), (status, body))
        locked, _ = config.call("POST", "/api/config/customers/invite", {"email": ben})
        opened, _ = config.call("POST", "/api/config/unlock", {"code": await phone.code()})
        status, body = config.call("POST", "/api/config/customers/invite", {"email": ben})
        check("an invitation needs the session unlocked with a new code first",
              locked == 403 and opened == 200, (locked, opened))
        link_b, token_b = await mailbox.link(ben)
        status2, body2 = console_b.call("POST", "/api/account/finish",
                                        {"token": token_b, "password": PW, "display": "Ben"})
        check("the owner invites the second customer, who finishes the same way",
              status == 200 and status2 == 200, (body, body2.get("detail")))
        status, body = console_a.call("GET", "/api/console/overview")
        check("a new customer has nothing: no room, no server",
              status == 200 and body == {"allowances": [], "servers": []}, body)

        # ----------------------------------------------------------------------------------
        section("4. the owner gives room, and the customer makes a Paper server in it")
        status, body = config.call("GET", "/api/config/customers")
        people = {c.get("email"): c for c in body.get("customers") or []}
        status, body = config.call("POST", "/api/config/allowances", {
            "customer_id": (people.get(ann) or {}).get("id"), "node": node_id,
            "memory_mb": 2 * GB, "code": await phone.code()})
        check("room for one 2 GB server, on that machine, with a new code",
              status == 200, body.get("detail"))
        status, body = console_a.call("GET", "/api/console/overview")
        rooms = body.get("allowances") or []
        check("the customer sees the room, and not which machine it is on",
              len(rooms) == 1 and "Kitsune" not in json.dumps(body)
              and "127.0.0.1" not in json.dumps(body), body)
        status, body = console_a.call("GET", "/api/console/loaders")
        paper = next((i for i in body.get("items") or [] if i.get("key") == "paper"), {})
        versions = paper.get("versions") or []
        if minecraft not in versions:
            minecraft = next((v for v in versions if v.startswith("1.21")), minecraft)
        check(f"the console offers Paper; this run takes Minecraft {minecraft}",
              minecraft in versions, versions[:8])
        status, body = console_a.call(
            "POST", f"/api/console/allowances/{(rooms or [{}])[0].get('id')}/server",
            {"name": "Ann's Paper", "loader": "paper", "minecraft": minecraft})
        job_id = body.get("job_id")
        check("the customer asks for it: a name, a kind, a version", status == 200 and job_id,
              body)
        started = time.time()

        def job():
            got = console_a.call("GET", f"/api/console/jobs/{job_id}")[1]
            return got if got.get("status") in ("done", "failed", "error", "cancelled") else None
        done = await until(job, 600, 3) or {}
        sid = (done.get("result") or {}).get("server_id")
        if not check(f"it is built: the agent fetched Paper ({time.time() - started:.0f}s)",
                     done.get("status") == "done" and sid, done):
            return 1
        container = f"bf-{sid}"
        made.append(container)
        check("...and the job a customer follows has no log and names no machine",
              "log" not in done and "Kitsune" not in json.dumps(done)
              and str(servers_root) not in json.dumps(done), done)

        # ----------------------------------------------------------------------------------
        section("5. its first start, inside the customer's container")

        def stats():
            return console_a.call("GET", f"/api/instances/{sid}/stats")[1]

        def console_text():
            got = console_a.call("GET", f"/api/instances/{sid}/console")[1]
            return "\n".join(str(x) for x in got.get("lines") or [])
        if not stats().get("running"):
            status, body = console_a.call("POST", f"/api/instances/{sid}/action/start_server")
            check("the customer presses start", status == 200, body)
        started = time.time()
        ready = await until(lambda: "Done (" in console_text(), 900, 5)
        if not check("Paper boots: it fetched Minecraft from Mojang from inside the closed "
                     f"network, made a world, and says Done ({time.time() - started:.0f}s)",
                     ready, console_text()[-1500:]):
            return 1
        spec = json.loads(sh("docker", "inspect", container).stdout or "[{}]")[0]
        host = spec.get("HostConfig") or {}
        check("the container it runs in: a closed network of its own, public resolvers, "
              "2 GB and not a byte more, no privileges, no capabilities",
              host.get("NetworkMode") == soldnet.server_network(sid) and host.get("Dns")
              and host.get("Memory") == 2 * GB * 1024 * 1024 and host.get("Privileged") is False
              and host.get("CapDrop") == ["ALL"] and not host.get("CapAdd"),
              {k: host.get(k) for k in ("NetworkMode", "Dns", "Memory", "CapDrop")})
        made = spec.get("Config") or {}
        env = dict(e.split("=", 1) for e in made.get("Env") or [] if "=" in e)
        heap = memory.fit_heap_mb(2 * GB, 0)
        check(f"inside those 2 GB Paper runs with the heap that fits ({heap} MB), set in its "
              "own command where the JVM reads it, with a bound on Java's direct buffers "
              "beside it -- and its console says how the memory is split",
              f"-Xmx{heap}M" in (made.get("Cmd") or [])
              and f"-XX:MaxDirectMemorySize={2 * GB - heap - memory.NATIVE_FLOOR_MB}m"
              in (env.get("JAVA_TOOL_OPTIONS") or "").split()
              and env.get("MALLOC_ARENA_MAX") == "2"
              and f"Memory: {2 * GB} MB in all, {heap} MB of it for the game" in console_text(),
              (made.get("Cmd"), env.get("JAVA_TOOL_OPTIONS")))
        now = stats()
        check("...and the customer's page is given that heap, to measure how full it is "
              "against", now.get("heap_max") == heap * 1024 * 1024
              and not now.get("memory_event"),
              {k: now.get(k) for k in ("heap_max", "memory_event", "memory")})
        mine = console_a.call("GET", "/api/console/overview")[1].get("servers") or []
        port = (mine or [{}])[0].get("port") or 0
        answer = await until(lambda: ping("127.0.0.1", int(port)), 60, 3) if port else None
        check("a player's client would find it: it answers a Minecraft ping from outside, "
              "on the port the room gave it",
              bool(answer) and minecraft in str((answer or {}).get("version")), answer)
        status, body = console_a.call("POST", f"/api/instances/{sid}/command",
                                      {"command": "list"})
        check("the customer types a command and reads the answer in the console",
              status == 200 and await until(lambda: "players online" in console_text(), 20),
              console_text()[-300:])

        # ----------------------------------------------------------------------------------
        section("6. from inside that container: the machine is not there")
        net_json = json.loads(sh("docker", "network", "inspect",
                                 soldnet.server_network(sid)).stdout or "[{}]")[0]
        gateway = soldnet.gateway_of(net_json) or ""
        bridge = json.loads(sh("docker", "network", "inspect", "bridge").stdout or "[{}]")[0]
        docker0 = soldnet.gateway_of(bridge) or "172.17.0.1"
        seen = sh("docker", "run", "--rm", "--entrypoint", "bash", spec.get("Config", {})
                  .get("Image", ""), "-c",
                  f'timeout 4 bash -c "exec 3<>/dev/tcp/{docker0}/{agent_port}" && echo open',
                  timeout=60).stdout.strip()
        check("first, that the tries mean something: a container on Docker's ordinary "
              "network does reach the agent's port on this machine", seen == "open", seen)
        tries = {"the agent, by the network's gateway": inside(container, gateway, agent_port),
                 "the agent, by Docker's gateway": inside(container, docker0, agent_port),
                 "a port nothing listens on": inside(container, gateway, 9),
                 "a home network's router": inside(container, "192.168.1.1", 80),
                 "a cloud's metadata address": inside(container, "169.254.169.254", 80)}
        check("the customer's server cannot reach the agent that runs it, the machine, a "
              "private network or a metadata address: every try is silence",
              set(tries.values()) == {"timeout"}, tries)
        pair = (inside(container, soldnet.CANARY, soldnet.PORT),
                inside(container, soldnet.CONTROL, soldnet.PORT))
        check("...and sees the firewall table's own signature, as the agent's check did",
              pair == ("refused", "timeout"), pair)
        check("...while the internet it needs is there", inside(container, "1.1.1.1", 443)
              == "open")

        # ----------------------------------------------------------------------------------
        section("7. nobody else sees it")
        status, body = console_b.call("GET", "/api/console/overview")
        check("the other customer's console is empty", status == 200
              and body == {"allowances": [], "servers": []}, body)
        nowhere = "00000000-0000-4000-8000-000000000000"
        routes = (("GET", "/api/console/servers/{}"), ("GET", "/api/instances/{}/stats"),
                  ("GET", "/api/instances/{}/console"), ("GET", "/api/instances/{}/logs"),
                  ("GET", "/api/instances/{}/console/socket"),
                  ("POST", "/api/instances/{}/command"),
                  ("POST", "/api/instances/{}/action/stop_server"))
        theirs = [console_b.call(m, p.format(sid), {"command": "stop"} if m == "POST" else None)
                  for m, p in routes]
        none = [console_b.call(m, p.format(nowhere), {"command": "stop"} if m == "POST" else None)
                for m, p in routes]
        check("asking for it by its id gets the other customer exactly what a server that "
              "does not exist gets: not found, word for word",
              theirs == none and {s for s, _ in theirs} == {404}, theirs)
        check("...and it is still running", stats().get("running") is True)
        check("the other customer cannot follow the job that built it",
              console_b.call("GET", f"/api/console/jobs/{job_id}")[0] == 404)
        status, fleet = panel.call("GET", "/api/instances")
        status2, one = panel.call("GET", f"/api/instances/{sid}")
        check("the panel does not contain it, even for the owner",
              status == 200 and sid not in json.dumps(fleet) and status2 == 404,
              (status, status2))
        status, body = config.call("GET", "/api/config/customers")
        check("the owner sees that it exists, whose it is and how large, at the config "
              "address", status == 200 and "Ann's Paper" in json.dumps(body)
              and sid in json.dumps(body), status)
        status, body = stranger.call("GET", "/api/console/overview")
        check("and somebody who is not signed in sees nothing at all", status == 401, status)

        # ----------------------------------------------------------------------------------
        section("8. what a customer can try: from their account, and from their server")
        elsewhere = {}
        for door in ("home", "panel", "config", "dash", "support"):
            other_door = Browser(api, door)
            other_door.cookie = console_a.cookie
            elsewhere[door] = other_door.call("GET", "/api/auth/session")
        check("her console sign-in opens no other address: at each she is nobody (home "
              "has no sign-in at all)",
              all((st == 200 and not b.get("authenticated")) or (d == "home" and st == 404)
                  for d, (st, b) in elsewhere.items()),
              {d: (st, b.get("authenticated")) for d, (st, b) in elsewhere.items()})
        mine = console_a.call("GET", "/api/auth/session")[1]
        token = mine.get("csrf") or ""
        origin = f"http://{HOSTS['console']}"
        forged = {
            "from another site": console_a.call(
                "POST", f"/api/instances/{sid}/command", {"command": "list"},
                headers={"Origin": "http://evil.example", "X-BF-CSRF": token}),
            "from a sibling address": console_a.call(
                "POST", f"/api/instances/{sid}/command", {"command": "list"},
                headers={"Origin": f"http://{HOSTS['config']}", "X-BF-CSRF": token}),
            "from her own page, without the request token": console_a.call(
                "POST", f"/api/instances/{sid}/command", {"command": "list"},
                headers={"Origin": origin})}
        own = console_a.call("POST", f"/api/instances/{sid}/command", {"command": "list"},
                             headers={"Origin": origin, "X-BF-CSRF": token})
        check("a request her browser is made to send by another page is refused; her own "
              "page's, with its token, goes through",
              all(st == 403 for st, _b in forged.values()) and own[0] == 200,
              ({k: v[0] for k, v in forged.items()}, own[0]))

        # Every console route that takes an id, with each of her ids, as the
        # other customer: never anything but what a made-up id gets.
        from app import policy
        ids = {"server": sid, "room": (rooms or [{}])[0].get("id") or "", "job": job_id}
        # A made-up id of the same shape as each of hers (a number where hers
        # is one, letters where hers has them), and answers compared with the
        # id itself taken out (one may be said back in a refusal).
        fakes = {k: re.sub(r"[0-9]", "9", re.sub(r"[A-Za-z]", "f", str(v or "")))
                 for k, v in ids.items()}

        def same(a, b, ida, idb):
            return a[0] == b[0] and (json.dumps(a[1], sort_keys=True).replace(ida, "ID")
                                     == json.dumps(b[1], sort_keys=True).replace(idb, "ID"))
        swept, leaks = 0, []
        for rule in policy.RULES:
            if "console" not in rule.doors or "[^/]+" not in rule.pattern.pattern:
                continue
            shape = rule.pattern.pattern.strip("^$").replace("\\-", "-")
            if shape.startswith(("/api/mods/", "/api/plugins/")):
                # The catalogue: an id there names a project on CurseForge,
                # Modrinth or Hangar, nobody's thing here.
                continue
            for kind, value in ids.items():
                value = str(value or "")
                if not value:
                    continue
                path = shape.replace("[^/]+", value, 1).replace("[^/]+", "stop_server")
                fake = shape.replace("[^/]+", fakes[kind], 1).replace("[^/]+", "stop_server")
                body = {} if rule.method != "GET" else None
                theirs_ = console_b.call(rule.method, path, body, timeout=30)
                none_ = console_b.call(rule.method, fake, body, timeout=30)
                swept += 1
                if theirs_[0] < 400 or not same(theirs_, none_, value, fakes[kind]):
                    leaks.append((rule.method, shape, kind, theirs_[0], none_[0]))
        check(f"the other customer tries every console route that takes an id with each of "
              f"hers ({swept} tries): each gets exactly what a made-up id gets, never more",
              swept >= 60 and not leaks, leaks)
        check("...and her server is still running", stats().get("running") is True)
        odd = {a: console_a.call("POST", f"/api/instances/{sid}/action/{a}?confirm=true")[0]
               for a in ("switch_server", "delete_server", "update_executable",
                         "backup_server", "clone_server")}
        check("on her own server she has start, stop, restart and kill: nothing else, not "
              "the house's port switch", all(400 <= st < 500 for st in odd.values())
              and stats().get("running") is True, odd)

        second = Browser(api, "console")
        status, body = second.call("POST", "/api/auth/login", {"email": ann, "password": PW})
        before = second.cookie
        second.call("POST", "/api/auth/logout", {})
        replay = Browser(api, "console")
        replay.cookie = before
        check("a session she signs out of is over: its cookie, kept and sent again, opens "
              "nothing", status == 200 and before
              and replay.call("GET", "/api/console/overview")[0] == 401, status)
        guesser = Browser(api, "console")
        tries = [guesser.call("POST", "/api/auth/login",
                              {"email": ann, "password": f"guess-{n}"})[0] for n in range(8)]
        right = guesser.call("POST", "/api/auth/login", {"email": ann, "password": PW})[0]
        check("somebody guessing her password: a few tries, then each one waits, and the "
              "right password during the wait is turned away too",
              tries[:5] == [401] * 5 and 429 in tries[5:] and right == 429, (tries, right))
        check("...while her own session carries on", console_a.call(
            "GET", "/api/console/overview")[0] == 200)
        known = stranger.call("POST", "/api/account/signup", {"email": ann})
        unknown = stranger.call("POST", "/api/account/signup",
                                {"email": "nobody-here@example.org"})
        check("asking for an account with her address is answered exactly as with an "
              "address nobody has: the console does not tell who its customers are",
              known == unknown and known[0] == 200, (known, unknown))

        made_with = json.loads(sh("docker", "inspect", container).stdout or "[{}]")[0]
        names = [e.split("=", 1)[0] for e in (made_with.get("Config") or {}).get("Env") or []]
        values = " ".join((made_with.get("Config") or {}).get("Env") or [])
        check("her server's environment holds no secret: no key, token or password by name, "
              "and not the panel's secret by value",
              not [n for n in names if re.search(r"TOKEN|SECRET|PASSW|_KEY", n)]
              and panel_secret not in values, names)
        jail = sh("docker", "exec", container, "bash", "-c",
                  "touch /etc/x /opt/x /usr/x 2>&1; cp /bin/true /tmp/t 2>&1 && /tmp/t 2>&1;"
                  " grep NoNewPrivs /proc/self/status; unshare -r true 2>&1 || echo no-ns;"
                  " echo uid=$(id -u)").stdout
        check("inside it her code can write nothing outside her folder, run nothing it "
              "writes to /tmp, gain no privilege through a program, and make no namespace "
              "of its own",
              jail.count("Read-only file system") == 3 and "Permission denied" in jail
              and re.search(r"NoNewPrivs:\s+1", jail) and "no-ns" in jail
              and "uid=0" not in jail, jail)
        check("...and starts only so many processes", (made_with.get("HostConfig") or {})
              .get("PidsLimit", 0) > 0, (made_with.get("HostConfig") or {}).get("PidsLimit"))

        # ----------------------------------------------------------------------------------
        section("9. stopping, and the owner ending it")
        status, body = console_a.call("POST", f"/api/instances/{sid}/action/stop_server")
        stopped = await until(lambda: stats().get("running") is False, 120, 2)
        check("the customer stops it, and Paper saves and goes down cleanly",
              status == 200 and stopped and "Stopping" in console_text(), console_text()[-300:])
        room_id = (rooms or [{}])[0].get("id")
        status, body = config.call("DELETE", f"/api/config/allowances/{room_id}/server", {
            "code": await phone.code(), "confirm": "Ann's Paper"})
        gone = await until(lambda: sh("docker", "inspect", container).returncode != 0, 60, 2)
        check("the owner ends the server, with a new code and its name typed out: its "
              "container is gone from the machine", status == 200 and gone,
              body.get("detail"))
        status, body = console_a.call("GET", "/api/console/overview")
        check("...and from its customer's console", status == 200
              and not body.get("servers"), body)
    finally:
        for name in made:
            sh("docker", "rm", "-f", name)
        for p in reversed(procs):
            p.terminate()
        for p in procs:
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
        smtp.close()
        log.close()
        if not all(out):
            print("\n--- the end of what the two processes said ---", flush=True)
            print(log_path.read_text(errors="replace")[-6000:], flush=True)

    print(f"\n{sum(out)}/{len(out)} checks passed")
    return 0 if all(out) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", required=True, type=pathlib.Path,
                    help="an empty folder this user owns, for both processes' state")
    ap.add_argument("--minecraft", default="1.21.4",
                    help="the Minecraft version to make the Paper server for")
    args = ap.parse_args()
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        sys.exit("live_customer.py: run it as the user the agent runs as, not root")
    args.base.mkdir(parents=True, exist_ok=True)
    sys.exit(asyncio.run(main(args.base.resolve(), args.minecraft)))
