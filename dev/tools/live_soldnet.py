#!/usr/bin/env python3
"""Sold servers on a real machine: two customers, real containers, each one
trying to get out.

Everything else about the closed network is checked offline against
stand-ins (test_soldnet.py, test_net_units.py). Stand-ins cannot say whether
the kernel drops a packet. This does, with the agent's own code doing the
agent's part and a customer's code -- a small program that tries whatever
it is told to, from inside the customer's own container -- doing theirs:

  1. the installer's table is loaded and the agent's check from inside
     passes, in seconds;
  2. two customers' servers and one of the house's start through the
     agent's start path, each customer's on a network of its own; players
     reach a sold server from outside;
  3. from inside a customer's container: not this machine (by any of its
     addresses), not the other customer's server (directly, by its
     published port, or even by its name), not the house's server, not a
     link-local address; yes the internet, and names resolve. Opening
     connections faster than the limit is slowed to it, for that server
     alone. The house's own server, beside it, still reaches the machine:
     the wall is the sold servers' alone;
  4. a customer's container holds its own folder and nobody else's;
  5. the table taken away behind the agent's back: the agent sees it at
     the next look, starts no sold server, still starts the house's -- and
     the timer puts the table back by itself;
  6. an agent restart finds each server on the network it is really on;
  7. a deleted server's network goes with it, and one left behind is
     removed when the agent starts.

Needs, already done by whoever runs it (the "Sold servers, live" job in
.github/workflows/tests.yml):

    sudo sh deploy/net/install.sh
    docker build --build-arg JAVA=21 -t ghcr.io/chargeyxd/blessforge-runtime:java21 agent/images

    python3 dev/tools/live_soldnet.py --base DIR [--systemd] [--no-internet]

`--systemd` adds what only a machine with the installer's units can show
(the timer healing the table); `--no-internet` leaves out the tries that
need the internet. CI runs with the first and without the second.

It makes a few small containers (bf-...) and removes them, and removes and
reloads the sold servers' firewall table. Never run it on a machine that
has sold servers on it.
"""
import argparse
import asyncio
import json
import os
import pathlib
import shlex
import socket
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from agent import containers, soldnet  # noqa: E402
from agent.config import AgentConfig  # noqa: E402
from agent.containers import RuntimeError_  # noqa: E402
from agent.servers import Supervisor  # noqa: E402

out = []
SUDO = ["sudo", "-n"]


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def section(title):
    print(f"\n== {title}", flush=True)


def sh(*argv, timeout=60):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


async def until(pred, seconds=30.0, every=0.2):
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        got = pred()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return time.monotonic() - start
        await asyncio.sleep(every)
    return None


class Events:
    def emit(self, *a, **k):
        pass


# What a customer runs: a listener on the server's own port (as a game
# server is), and then whatever it is told on its console -- which is how a
# plugin's code would behave, with none of a plugin's manners.
CUSTOMER = r'''
mkdir -p /server/www && echo "hello from $1" > /server/www/index.html
jwebserver -b 0.0.0.0 -p "$SERVER_PORT" -d /server/www >/dev/null 2>&1 &
p() { o=$(timeout 4 bash -c "exec 3<>/dev/tcp/$1/$2" 2>&1); r=$?
      if [ "$r" -eq 0 ]; then echo open; elif [ "$r" -eq 124 ]; then echo timeout
      else case "$o" in *efused*) echo refused;; *) echo unreachable;; esac; fi; }
for _ in $(seq 60); do [ "$(p 127.0.0.1 "$SERVER_PORT")" = open ] && break; sleep 0.5; done
echo "listening"
while IFS= read -r line; do
  set -- $line
  case "$1" in
    stop)    exit 0 ;;
    try)     echo "tried $2 $3 $(p "$2" "$3")" ;;
    resolve) echo "resolved $2 $(getent ahostsv4 "$2" | head -n 1 | cut -d" " -f1)x" ;;
    find)    echo "found $2 $(find / -name "$2" -not -path "/proc/*" 2>/dev/null | wc -l)" ;;
    who)     echo "iam uid=$(id -u) caps=$(grep CapEff /proc/self/status | cut -f2)" ;;
    six)     echo "six $(grep -v " lo$" /proc/net/if_inet6 2>/dev/null | wc -l)" ;;
    mounts)  echo "mounts $(grep -c " /server " /proc/self/mountinfo) $(grep -c docker.sock /proc/self/mountinfo)" ;;
    burst)   rm -f /tmp/burst.err
             # In this shell, no process per connection (too slow under a
             # sold server's CPU limit to pass the table's): `:` with the
             # socket as a redirection, its error appended to a file.
             timeout 30 bash -c 'for _ in $(seq "$1"); do
               : 2>>/tmp/burst.err 3<>"/dev/tcp/$2/$3"; done' burst "$2" "$3" "$4"
             code=$?
             r=$(grep -c "dev/tcp.*efused" /tmp/burst.err); a=$(grep -c "dev/tcp" /tmp/burst.err)
             echo "burst $2 $3 $4 refused=$r other=$((a - r)) exit=$code"
             grep "dev/tcp" /tmp/burst.err | grep -v efused | head -n 2 ;;
  esac
done
'''


def customer(name: str) -> str:
    return shlex.join(["bash", "-c", CUSTOMER, "customer", name])


def my_address() -> str:
    """This machine's address on its own network: what a sold server must
    not be able to reach, whatever else it can."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("1.1.1.1", 53))
        return s.getsockname()[0]


async def main(base: pathlib.Path, systemd: bool, internet: bool) -> int:
    key = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    cfg = AgentConfig(
        node_id="live-net", token_id="t", token="t", panel_url="http://127.0.0.1:9",
        panel_public_key=key, servers_root=base / "servers", state_dir=base / "state",
        # On every address, so that "A cannot reach B's published port" is
        # the wall's doing and not just where the port was bound.
        game_bind_ip="0.0.0.0", max_concurrent_boots=8,
        # The folder each container writes into belongs to whoever runs this.
        container_uid=os.getuid(), container_gid=os.getgid())
    cfg.servers_root.mkdir(parents=True, exist_ok=True)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    sup = Supervisor(cfg, containers.DockerRuntime(cfg), Events())
    sup.load()
    ids = {"a": "22222222-0000-0000-0000-00000000000a",
           "b": "22222222-0000-0000-0000-00000000000b",
           "h": "22222222-0000-0000-0000-0000000000f0"}
    ports = {"a": 30711, "b": 30712, "h": 30713}

    # Something listening on this machine, on every address: it stands for
    # the agent, the panel, SSH, a database -- whatever is here.
    callers: list[str] = []

    async def answer(reader, writer):
        callers.append(writer.get_extra_info("peername")[0])
        writer.close()
    listener = await asyncio.start_server(answer, "0.0.0.0", 0)
    here = listener.sockets[0].getsockname()[1]
    mine = my_address()

    def lines(n):
        return list(sup.servers[ids[n]].console.lines)

    async def ask(n, command, word, seconds=12.0):
        """Type `command` on a server's console; the last word of its answer."""
        key = " ".join(command.split()[1:])
        before = len([ln for ln in lines(n) if ln.startswith(f"{word} {key}")])
        try:
            await sup.command(ids[n], command)
        except RuntimeError_:
            return None             # not running: no answer is the answer
        found = None

        def answered():
            nonlocal found
            got = [ln for ln in lines(n) if ln.startswith(f"{word} {key}")]
            if len(got) > before:
                found = got[-1][len(f"{word} {key}"):].strip()
                return True
            return False
        await until(answered, seconds)
        return found

    async def tried(n, host, port):
        return await ask(n, f"try {host} {port}", "tried")

    async def inspect(n):
        async with containers._docker_client(cfg, 10) as c:
            r = await c.get(f"/containers/{sup.runtime.container(ids[n])}/json")
            return r.json() if r.status_code == 200 else {}

    async def address(n):
        nets = ((await inspect(n)).get("NetworkSettings") or {}).get("Networks") or {}
        return next((v.get("IPAddress") for v in nets.values() if v.get("IPAddress")), None)

    async def start(n):
        try:
            await sup.power(ids[n], "start")
            return None
        except RuntimeError_ as e:
            return e

    def table_loaded() -> bool:
        return sh(*SUDO, "nft", "list", "table", "inet", soldnet.TABLE).returncode == 0

    try:
        # ----------------------------------------------------------------------------------
        section("1. what is on this machine, and the agent's check from inside")
        info = sh("docker", "info", "--format",
                  "docker {{.ServerVersion}}, firewall backend "
                  "{{if .FirewallBackend}}{{.FirewallBackend.Driver}}{{else}}?{{end}}")
        print(f"      {info.stdout.strip() or info.stderr.strip()}; kernel {os.uname().release}; "
              f"{sh('nft', '--version').stdout.strip()}; this machine is {mine}")
        check("the installer's table is loaded", table_loaded(),
              sh(*SUDO, "nft", "list", "tables").stdout)
        if systemd:
            check("...by its unit, which ran clean under its lock-down, and the timer that "
                  "keeps it loaded is running",
                  sh("systemctl", "is-active", "blessforge-net.timer").stdout.strip() == "active"
                  and sh("systemctl", "is-enabled", "blessforge-net.service").stdout.strip()
                  == "enabled"
                  and sh("systemctl", "show", "blessforge-net.service", "-p", "Result",
                         "-p", "ExecMainStatus").stdout.split()
                  == ["Result=success", "ExecMainStatus=0"],
                  sh("systemctl", "status", "blessforge-net.service",
                     "blessforge-net.timer").stdout[-800:])
        began = time.monotonic()
        state = await sup.soldnet.state(force=True)
        took = time.monotonic() - began
        check("the agent makes the network and proves the wall from inside two throwaway "
              "containers", state["closed"] is True, state)
        print(f"      took {took:.1f}s (the first time includes making the network)")
        net = json.loads(sh("docker", "network", "inspect", soldnet.NETWORK).stdout or "[{}]")[0]
        gateway = soldnet.gateway_of(net)
        check("the network is the one it describes: its own bridge, no traffic between its "
              "containers, no IPv6",
              soldnet.network_problem(net) is None and gateway, net.get("Options"))
        left = sh("docker", "ps", "-a", "--filter", "label=io.blessforge.role=probe",
                  "--format", "{{.Names}}").stdout.split()
        check("the check's two containers are gone", left == [], left)
        began = time.monotonic()
        await sup.soldnet.state(force=True)
        print(f"      a later check takes {time.monotonic() - began:.1f}s")

        # ----------------------------------------------------------------------------------
        section("2. two customers' servers and one of the house's, started by the agent")
        sup.pools.set({"configured": True, "house_mb": 1024, "commercial_mb": 1024,
                       "house_cpu_weight": 100, "commercial_cpu_weight": 200})
        for n, pool in (("a", "commercial"), ("b", "commercial"), ("h", "house")):
            sup.put(ids[n], {"name": f"server-{n}", "port": ports[n], "java_major": 21,
                             "memory_mb": 384, "pool": pool,
                             "execution_command": customer(n)})
        refused = [await start(n) for n in ("a", "b", "h")]
        up = await until(lambda: all("listening" in lines(n) for n in ids), 180)
        check("all three start", refused == [None, None, None] and up is not None,
              f"{refused} {[lines(n)[-4:] for n in ids]}")
        if up is None:
            print("\nnothing below can be tried without them", flush=True)
            return 1
        seen = {n: await inspect(n) for n in ids}
        hc = {n: seen[n].get("HostConfig", {}) for n in ids}
        check("each customer's container is on a closed network of its own with public "
              "resolvers; the house's is where it always was",
              hc["a"].get("NetworkMode") == soldnet.server_network(ids["a"])
              and hc["b"].get("NetworkMode") == soldnet.server_network(ids["b"])
              and hc["a"].get("Dns") == cfg.sold_dns and hc["h"].get("NetworkMode") == "bridge"
              and not hc["h"].get("Dns"), {n: hc[n].get("NetworkMode") for n in ids})
        check("...and as locked down as ever: not privileged, no capabilities, a read-only "
              "root, its memory limit",
              all(hc[n].get("Privileged") is False and hc[n].get("CapDrop") == ["ALL"]
                  and not hc[n].get("CapAdd") and hc[n].get("ReadonlyRootfs") is True
                  and hc[n].get("Memory") == 384 * 1048576 for n in ids))
        nets = {n: json.loads(sh("docker", "network", "inspect",
                                 soldnet.server_network(ids[n])).stdout or "[{}]")[0]
                for n in ("a", "b")}
        on = {n: sorted(c.get("Name") for c in (nets[n].get("Containers") or {}).values())
              for n in nets}
        check("each network is as the agent describes it: its own bridge under the prefix "
              "the table matches, no traffic between containers, no IPv6, addresses from "
              "sold_subnets, and on it that one server's container and nothing else",
              all(soldnet.network_problem(nets[n], soldnet.server_bridge(ids[n]),
                                          cfg.sold_subnets) is None
                  and on[n] == [sup.runtime.container(ids[n])]
                  and sh("ip", "link", "show", soldnet.server_bridge(ids[n])).returncode == 0
                  for n in nets),
              {n: (nets[n].get("IPAM"), nets[n].get("Options"), on[n]) for n in nets})
        gw = {n: soldnet.gateway_of(nets[n]) for n in nets}
        ip = {n: await address(n) for n in ids}
        print(f"      a={ip['a']} (gateway {gw['a']}) b={ip['b']} (gateway {gw['b']}) "
              f"h={ip['h']} check's gateway={gateway} listener on this machine: port {here}")
        async with httpx.AsyncClient(timeout=10) as http:
            got = {}
            for n in ids:
                try:
                    got[n] = (await http.get(f"http://127.0.0.1:{ports[n]}/")).text.strip()
                except httpx.HTTPError as e:
                    got[n] = repr(e)
        check("players reach each server from outside, and its answers get back out "
              "through the wall",
              got == {n: f"hello from {n}" for n in ids}, got)
        check("the agent's report: closed, nothing outside the wall",
              sup.sold_network()["closed"] is True and sup.sold_network()["outside"] == 0,
              sup.sold_network())

        # ----------------------------------------------------------------------------------
        section("3. from inside a customer's container")
        bridge = json.loads(sh("docker", "network", "inspect", "bridge").stdout or "[{}]")[0]
        docker0 = soldnet.gateway_of(bridge) or "172.17.0.1"
        control = await tried("h", docker0, here)
        check("first, that the tries mean something: the house's own server, on the "
              "default network, reaches the listener on this machine",
              control == "open" and len(callers) >= 1, f"{control} {callers}")
        callers.clear()
        to_host = {where: await tried("a", host, here)
                   for where, host in (("its gateway", gw["a"]),
                                       ("the other customer's gateway", gw["b"]),
                                       ("the check's gateway", gateway),
                                       ("the machine's own address", mine),
                                       ("Docker's default gateway", docker0))}
        check("this machine cannot be reached by any of its addresses: every try times "
              "out, and the listener never hears a thing",
              set(to_host.values()) == {"timeout"} and callers == [], f"{to_host} {callers}")
        check("...nor on a port nothing listens on (a refusal would be the machine answering)",
              await tried("a", gw["a"], 9) == "timeout")
        to_b = {"its address": await tried("a", ip["b"], ports["b"]),
                "its published port, by the machine's address": await tried("a", mine, ports["b"]),
                "its published port, by its own gateway": await tried("a", gw["a"], ports["b"]),
                "its published port, by b's gateway": await tried("a", gw["b"], ports["b"])}
        # Each on a bridge of its own now, so even the direct way goes
        # through this machine, where the table stops it: silence.
        check("the other customer's server cannot be reached: not directly, not through "
              "its published port",
              to_b["its address"] in soldnet.SHUT
              and {v for k, v in to_b.items() if k != "its address"} == {"timeout"}, to_b)
        names = (await ask("a", f"resolve {sup.runtime.container(ids['a'])}", "resolved"),
                 await ask("a", f"resolve {sup.runtime.container(ids['b'])}", "resolved"),
                 await ask("a", f"resolve {sup.runtime.container(ids['h'])}", "resolved"))
        check("its own name is known to it, and nobody else's: the other customer's "
              "server cannot even be found by name, let alone counted",
              names == (f"{ip['a']}x", "x", "x"), names)
        back = (await tried("b", ip["a"], ports["a"]), await tried("b", mine, ports["a"]))
        check("...and the same the other way round",
              back[0] in soldnet.SHUT and back[1] == "timeout", back)
        to_h = {"its address": await tried("a", ip["h"], ports["h"]),
                "its published port": await tried("a", mine, ports["h"])}
        check("the house's server cannot be reached either", set(to_h.values()) == {"timeout"},
              to_h)
        check("a link-local address (where a cloud keeps its metadata) is shut",
              await tried("a", "169.254.169.254", 80) == "timeout")
        six = await ask("a", "six", "six")
        check("it has no IPv6 address of any kind beyond its own loopback: the wall has "
              "no second side to go round", six == "0", six)
        pair = (await tried("a", soldnet.CANARY, soldnet.PORT),
                await tried("a", soldnet.CONTROL, soldnet.PORT))
        check("a customer's container sees what the agent's check saw: the one reserved "
              "address refused, its neighbour dropped", pair == ("refused", "timeout"), pair)
        if internet:
            out_ = (await tried("a", "1.1.1.1", 443), await ask("a", "resolve example.com",
                                                                "resolved"),
                    await tried("a", "example.com", 443))
            check("the internet is open, and names resolve (through the public resolvers)",
                  out_[0] == "open" and out_[1] not in (None, "x") and out_[2] == "open", out_)
            check("...but not anybody's mail port", await tried("a", "1.1.1.1", 25) != "open")
        else:
            print("      (the internet tries were left out: --no-internet)")
        sets = {name: sh(*SUDO, "nft", "list", "set", "inet", soldnet.TABLE, name).stdout
                for name in ("opened4", "sent4")}
        check("what it starts is counted against its own address in the table's two "
              "limits (new connections, and bytes sent)",
              all(ip["a"] in text for text in sets.values()), sets)
        await asyncio.sleep(5)          # a whole allowance to start from

        async def timed(n, count):
            began = time.monotonic()
            said = await ask(n, f"burst {count} {soldnet.CANARY} {soldnet.PORT}", "burst", 90)
            got = dict(kv.split("=", 1) for kv in (said or "").split() if "=" in kv)
            return time.monotonic() - began, got, said
        fast, got_fast, said_fast = await timed("a", 80)
        slow, got_slow, said_slow = await timed("a", 400)
        side, got_side, said_side = await timed("b", 80)
        print(f"      80 connections in {fast:.1f}s, then 400 more in {slow:.1f}s; the other "
              f"customer's 80 right after in {side:.1f}s")
        check("within its allowance a server opens connections as fast as it likes: 80 in a "
              "moment, every one answered",
              fast < 4 and got_fast.get("refused") == "80", (fast, said_fast))
        check("past it they are slowed to the limit, not failed: 400 more take the quarter "
              "of a minute that 25 a second allows, and every one is still answered",
              slow >= 9 and got_slow.get("refused") == "400" and got_slow.get("exit") != "124",
              (slow, said_slow, lines("a")[-3:]))
        check("...and the other customer's server, at the same moment, is not held back "
              "by it", side < 4 and got_side.get("refused") == "80", (side, said_side))
        await asyncio.sleep(5)
        check("...nor is the first, a few seconds later",
              await tried("a", soldnet.CANARY, soldnet.PORT) == "refused")
        who = await ask("a", "who", "iam", 8)
        check("the customer's code is not root and holds no capability at all",
              who is not None and "uid=0" not in who and "caps=0000000000000000" in who, who)

        # ----------------------------------------------------------------------------------
        section("4. a customer's container holds its own folder and nobody else's")
        for n in ("a", "b"):
            (sup.folder(ids[n]) / f"only-{n}.marker").write_text(n)
        found = (await ask("a", "find only-a.marker", "found", 30),
                 await ask("a", "find only-b.marker", "found", 30),
                 await ask("a", "mounts", "mounts", 8))
        check("it finds its own file, and searching its whole filesystem never finds the "
              "other customer's; one folder is mounted, and no Docker socket",
              found == ("1", "0", "1 0"), found)

        # ----------------------------------------------------------------------------------
        section("5. the table taken away behind the agent's back")
        if systemd:
            sh(*SUDO, "systemctl", "stop", "blessforge-net.timer")
        gone = sh(*SUDO, "nft", "delete", "table", "inet", soldnet.TABLE)
        sh(*SUDO, "nft", "delete", "table", "bridge", soldnet.TABLE)
        check("(the table is deleted by hand, as root)", gone.returncode == 0
              and not table_loaded(), gone.stderr)
        callers.clear()
        bare = await tried("a", gw["a"], here)
        check("without it a sold server that is already running does reach this machine: "
              "the table is what the wall is made of", bare == "open" and callers, bare)
        state = await sup.soldnet.state(force=True)
        check("the agent's next look says so, and why",
              state["closed"] is False and "not loaded" in state["why"], state)
        await sup.power(ids["b"], "stop")
        await until(lambda: sup.servers[ids["b"]].running is None, 60)
        e = await start("b")
        check("no sold server is started: refused, with a sentence a customer may read and "
              "the reason beside it for the owner",
              e is not None and e.status == 409 and "on our side" in str(e)
              and "install.sh" in e.extra["closed_network"]["why"]
              and sup.servers[ids["b"]].running is None, repr(e))
        check("...which its own console repeats, without the reason",
              any("on our side" in ln for ln in lines("b")[-3:])
              and not any("install.sh" in ln or "firewall" in ln for ln in lines("b")))
        await sup.power(ids["h"], "restart")
        back = await until(lambda: lines("h").count("listening") >= 2, 120)
        check("the house's own server restarts all the same", back is not None, lines("h")[-4:])
        if systemd:
            sh(*SUDO, "systemctl", "start", "blessforge-net.timer")
            healed = await until(table_loaded, 100, 1.0)
            check("the timer's unit puts the table back, with nobody running anything",
                  healed is not None, sh("systemctl", "status", "blessforge-net.timer",
                                         "blessforge-net.service").stdout[-600:])
            print(f"      took {healed:.0f}s" if healed is not None else "      never")
        else:
            again = sh(*SUDO, "sh", str(ROOT / "deploy" / "net" / "blessforge-net"), "apply")
            check("(no systemd here: the table is loaded again by hand)",
                  again.returncode == 0 and table_loaded(), again.stderr)
        state = await sup.soldnet.state(force=True)
        e = await start("b")
        up = await until(lambda: lines("b").count("listening") >= 2, 120)
        check("with it back the agent's check passes again and the sold server starts: "
              "nothing was restarted and nobody was told to do anything",
              state["closed"] is True and e is None and up is not None, f"{state} {e!r}")
        callers.clear()
        check("...and the server that ran through all of it is walled in again",
              await tried("a", gw["a"], here) == "timeout" and callers == [])

        if systemd:
            # Once more, with the timer simply running, as on any day: how
            # long a machine can be without its table is the timer's minute.
            sh(*SUDO, "nft", "delete", "table", "inet", soldnet.TABLE)
            began = time.monotonic()
            healed = await until(table_loaded, 100, 1.0)
            check("deleted again with the timer running: back within its minute, by itself",
                  healed is not None and healed <= 80,
                  sh("systemctl", "list-timers", "blessforge-net.timer").stdout[-400:])
            print(f"      took {time.monotonic() - began:.0f}s")
            callers.clear()
            check("...and the wall with it", await tried("a", gw["a"], here) == "timeout"
                  and callers == [])

        # ----------------------------------------------------------------------------------
        section("6. an agent restart")
        await sup.shutdown()
        again = Supervisor(cfg, containers.DockerRuntime(cfg), Events())
        again.load()
        adopted = await again.adopt_running()
        where = {n: getattr(again.servers[ids[n]].running, "network", None) for n in ids}
        check("a new agent takes back all three, each on the network it is really on",
              sorted(adopted) == sorted(ids.values())
              and where == {"a": soldnet.server_network(ids["a"]),
                            "b": soldnet.server_network(ids["b"]), "h": "bridge"},
              f"{adopted} {where}")
        check("...and reports nothing outside the wall", again.sold_network()["outside"] == 0)
        sup = again
        # That report set the new agent looking at the network. Stopping
        # waits for the look, and the look takes its containers with it.
        await sup.shutdown()
        left = sh("docker", "ps", "-a", "--format", "{{.Names}}").stdout.split()
        check("an agent that stops in the middle of a look leaves neither of its two "
              "containers behind",
              not [n for n in left if soldnet.PROBE_UUID in n or soldnet.PEER_UUID in n], left)

        # ----------------------------------------------------------------------------------
        section("7. a customer's server deleted, and a delete cut short")
        sup = Supervisor(cfg, containers.DockerRuntime(cfg), Events())
        sup.load()
        await sup.adopt_running()
        await sup.delete(ids["a"], True)
        check("its container and its network are gone with it",
              sh("docker", "network", "inspect", soldnet.server_network(ids["a"])).returncode
              != 0 and sh("docker", "inspect", sup.runtime.container(ids["a"])).returncode != 0)
        orphan = "33333333-0000-0000-0000-000000000001"
        made = await sup.runtime.own_network(orphan)
        tidied = await sup.runtime.tidy_networks(set(sup.servers))
        check("a network left behind by a server this agent no longer has is removed when "
              "the agent starts; the networks of servers it has, and the check's, stay",
              tidied == [soldnet.server_network(orphan)] and made
              and sh("docker", "network", "inspect", soldnet.server_network(orphan)).returncode
              != 0
              and sh("docker", "network", "inspect", soldnet.server_network(ids["b"])).returncode
              == 0
              and sh("docker", "network", "inspect", soldnet.NETWORK).returncode == 0, tidied)
        await sup.shutdown()
    finally:
        listener.close()
        for sid in ids.values():
            try:
                await sup.runtime.remove(sid)
                await sup.runtime.drop_network(sid)
            except Exception:       # noqa: BLE001 -- clearing up
                pass
        if not table_loaded():
            sh(*SUDO, "sh", str(ROOT / "deploy" / "net" / "blessforge-net"), "apply")
        if systemd:
            sh(*SUDO, "systemctl", "start", "blessforge-net.timer")
        from agent import clients
        await clients.close_all()

    print(f"\n{sum(out)}/{len(out)} checks passed")
    return 0 if all(out) else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, type=pathlib.Path,
                    help="a folder for the servers and the agent's state")
    ap.add_argument("--systemd", action="store_true",
                    help="the installer's units are on this machine: check them too")
    ap.add_argument("--no-internet", action="store_true",
                    help="leave out the tries that need the internet")
    args = ap.parse_args()
    if os.geteuid() == 0:
        sys.exit("run this as an ordinary user who may use Docker (and sudo, for the "
                 "firewall table): the agent never runs as root, and neither does a "
                 "server's container")
    sys.exit(asyncio.run(main(args.base.resolve(), args.systemd, not args.no_internet)))
