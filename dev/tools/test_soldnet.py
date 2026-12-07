#!/usr/bin/env python3
"""The closed network sold servers run on (agent/soldnet.py), offline.

A sold server runs its customer's code. What that code can reach is held by
a Docker network of its own, a firewall table the machine's owner installs,
and a check from inside two throwaway containers that the agent believes
before it starts anything sold. What has to be true, and is tried here
against a stand-in for Docker's API:

  * every container made for a sold server -- the server, its installer --
    is on that network with public resolvers, and the safety check refuses
    any spec that is not (a label left off counts as sold);
  * the network is the agent's own make: a look-alike under its name is
    refused, never used and never changed;
  * the check's answer is read strictly: only "the one address refused, its
    neighbour dropped, the machine silent, the other container silent" is a
    wall, and every other answer -- garbage and no answer included -- is not;
  * no sold container is created until the check has passed: the refusal
    comes before Docker is asked to create anything, with a sentence a
    customer may read and the reason beside it for the owner;
  * a house server never waits on any of this;
  * the check's two containers are removed whatever happens, and a second
    container that did not stay up is a failed check, not a pass.

The real thing -- Docker, nftables, a customer's container trying to get
out -- is the "Sold servers, live" job in .github/workflows/tests.yml
(dev/tools/live_soldnet.py).

    python dev/tools/test_soldnet.py
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import pathlib
import re
import struct
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from agent import containers, pools, soldnet  # noqa: E402
from agent.config import AgentConfig  # noqa: E402
from agent.containers import RuntimeError_, UnsafeSpec  # noqa: E402

TMP = pathlib.Path(tempfile.mkdtemp(prefix="bf-soldnet-"))
NODE = {"Authorization": "Bearer tid.secret"}
PUB = Ed25519PrivateKey.generate().public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
WALL = "bfprobe canary=refused control=timeout host=timeout peer=timeout"
results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra and not cond
                                                     else ""), flush=True)


def section(title):
    print(f"\n--- {title} " + "-" * max(4, 66 - len(title)), flush=True)


def docker_cfg(name: str, **over) -> AgentConfig:
    return AgentConfig(node_id="node-test", token_id="tid", token="secret",
                       panel_url="http://127.0.0.1:9", panel_public_key=PUB,
                       servers_root=TMP / name / "servers",
                       state_dir=TMP / name / "state", game_bind_ip="127.0.0.1", **over)


def process_cfg(name: str) -> AgentConfig:
    return AgentConfig(node_id="node-test", token_id="tid", token="secret",
                       panel_url="http://127.0.0.1:9", panel_public_key=PUB,
                       servers_root=TMP / name / "servers",
                       state_dir=TMP / name / "state", runtime="process",
                       allow_unsafe_process_runtime=True)


def sold(uuid="aaaaaaaa-0000-0000-0000-000000000001", port=30101, **over) -> dict:
    return {"uuid": uuid, "name": "Theirs", "port": port, "pool": "commercial",
            "memory_mb": 1024, "execution_command": "java -jar server.jar nogui", **over}


def house(uuid="bbbbbbbb-0000-0000-0000-000000000001", port=30201, **over) -> dict:
    return {"uuid": uuid, "name": "Ours", "port": port,
            "memory_mb": 1024, "execution_command": "java -jar server.jar nogui", **over}


def refused(spec, cfg, folder) -> str:
    try:
        containers.assert_safe(spec, cfg, folder)
    except UnsafeSpec as e:
        return str(e)
    return ""


# --- Docker's API, as far as networks and short-lived containers go -------------------


def frame(text: str) -> bytes:
    """Docker's multiplexed log stream: one stdout frame."""
    data = text.encode()
    return struct.pack(">BxxxL", 1, len(data)) + data


class Engine:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.networks: dict[str, dict] = {}
        self.boxes: dict[str, dict] = {}
        self.created: list[tuple[str, dict]] = []
        self.says = WALL
        self.refuse_network = False
        self.peer_stops = False
        self.peer_moves = False
        self.hang = False
        self.no_start = ""
        self.next_ip = 2
        # Blocks taken by something `GET /networks` does not show (a route).
        self.routes: list[str] = []

    def did(self, method: str, pattern: str) -> list[str]:
        return [p for m, p in self.calls if m == method and re.search(pattern, p)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        if path.startswith("/images/"):
            return httpx.Response(200, json={})
        if path == "/networks" and method == "GET":
            listed = list(self.networks.values())
            wanted = json.loads(request.url.params.get("filters") or "{}").get("label") or []
            for item in wanted:
                key, _, value = item.partition("=")
                listed = [n for n in listed if (n.get("Labels") or {}).get(key) == value]
            return httpx.Response(200, json=listed)
        m = re.fullmatch(r"/networks/([^/]+)", path)
        if m and method == "GET":
            found = self.networks.get(m.group(1))
            return httpx.Response(200, json=found) if found else httpx.Response(
                404, json={"message": "no such network"})
        if m and method == "DELETE":
            if self.networks.pop(m.group(1), None) is None:
                return httpx.Response(404, json={"message": "no such network"})
            return httpx.Response(204)
        if path == "/networks/create":
            if self.refuse_network:
                return httpx.Response(500, json={"message": "bridge name is taken"})
            body = json.loads(request.content)
            if body["Name"] in self.networks:
                return httpx.Response(409, json={"message": "network already exists"})
            ipam = body.get("IPAM") or {
                "Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]}
            asked = [ipaddress.ip_network(c["Subnet"]) for c in ipam["Config"]]
            held = [ipaddress.ip_network(c["Subnet"]) for n in self.networks.values()
                    for c in ((n.get("IPAM") or {}).get("Config") or []) if c.get("Subnet")]
            held += [ipaddress.ip_network(r) for r in self.routes]
            if any(a.overlaps(h) for a in asked for h in held):
                return httpx.Response(403, json={
                    "message": "Pool overlaps with other one on this address space"})
            self.networks[body["Name"]] = {
                **body, "Id": "f" * 64, "Scope": "local", "IPAM": ipam, "Containers": {}}
            return httpx.Response(201, json={"Id": "f" * 64})
        if path == "/containers/create":
            name = request.url.params["name"]
            spec = json.loads(request.content)
            wanted = spec["HostConfig"].get("NetworkMode")
            if wanted not in ("bridge", "default") and wanted not in self.networks:
                return httpx.Response(404, json={"message": f"network {wanted} not found"})
            self.created.append((name, spec))
            self.boxes[name] = {"spec": spec, "running": False,
                                "ip": f"172.30.0.{self.next_ip}"}
            self.next_ip += 1
            return httpx.Response(201, json={"Id": name})
        m = re.fullmatch(r"/containers/([^/]+)(/\w+)?", path)
        if not m:
            return httpx.Response(404, json={"message": f"no route {path}"})
        name, what = m.group(1), m.group(2) or ""
        box = self.boxes.get(name)
        if method == "DELETE":
            self.boxes.pop(name, None)
            return httpx.Response(204)
        if box is None:
            return httpx.Response(404, json={"message": "no such container"})
        if what == "/start":
            if self.no_start:
                return httpx.Response(500, json={"message": self.no_start})
            box["running"] = True
            return httpx.Response(204)
        if what == "/json":
            return httpx.Response(200, json={
                "State": {"Running": box["running"]},
                "HostConfig": box["spec"].get("HostConfig") or {},
                "NetworkSettings": {"Networks": {
                    box["spec"]["HostConfig"]["NetworkMode"]: {"IPAddress": box["ip"]}}}})
        if what == "/wait":
            if self.hang:
                raise httpx.ReadTimeout("no answer", request=request)
            peer = self.boxes.get("bf-" + soldnet.PEER_UUID)
            if peer is not None and self.peer_stops:
                peer["running"] = False
            if peer is not None and self.peer_moves:
                peer["ip"] = "172.30.0.99"
            return httpx.Response(200, json={"StatusCode": 0})
        if what == "/logs":
            return httpx.Response(200, content=frame(
                "[BlessForge] Java: openjdk version \"21\"\n" + self.says + "\n"))
        if what == "/kill":
            box["running"] = False
            return httpx.Response(204)
        return httpx.Response(404, json={"message": f"no route {path}"})


class Patched:
    """containers._docker_client answered by an Engine, for the block."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def __enter__(self):
        self.real = containers._docker_client
        async def answer(request):
            # Each answer lets other tasks run first, as a real socket does.
            await asyncio.sleep(0)
            return self.engine(request)
        containers._docker_client = lambda cfg, timeout=60: httpx.AsyncClient(
            transport=httpx.MockTransport(answer), base_url="http://docker")
        containers._images_ready.clear()
        return self.engine

    def __exit__(self, *exc):
        containers._docker_client = self.real


class FakeEvents:
    def __init__(self):
        self.sent = []

    def emit(self, kind, server=None, **data):
        self.sent.append((kind, server, data))


class FakeRunning:
    def __init__(self, network=""):
        self.network = network
        self.cgroup_parent = ""

    async def send(self, line): ...
    async def stop(self, timeout, command="stop"): ...
    async def kill(self): ...

    async def stats(self):
        return {}


class CannedRuntime:
    """A runtime with a closed network whose check says what it is told to."""
    name = "docker"

    def __init__(self, cfg, says=WALL):
        self.cfg = cfg
        self.says = says
        self.probes = 0
        self.started = []
        self.installed = []
        self.dropped = []
        self.network = soldnet.network_body() | {
            "IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]}}
        self.soldnet = soldnet.SoldNet(cfg, self)
        self.gate: asyncio.Event | None = None

    async def sold_network(self, body):
        return self.network

    async def run_probe(self, argv_for, folder, wait):
        self.probes += 1
        self.argv = argv_for("172.30.0.2")
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.says, Exception):
            raise self.says
        return ["[BlessForge] Java: 21", self.says]

    async def start(self, server, folder, on_output, on_exit):
        # What the real runtime does first, for a sold server.
        if pools.pool_of(server) == pools.COMMERCIAL:
            await self.soldnet.require()
        self.started.append(server["uuid"])
        return FakeRunning(soldnet.server_network(server["uuid"])
                           if pools.pool_of(server) == pools.COMMERCIAL else "bridge")

    async def remove(self, uuid): ...

    async def drop_network(self, uuid):
        self.dropped.append(uuid)


# --- 1. the pieces ------------------------------------------------------------------------


def test_pieces():
    section("1. the network's description, the resolvers, and the check's answer")
    body = soldnet.network_body()
    check("the network the agent makes: a bridge under a fixed interface name, traffic "
          "between its containers off, NAT on, no IPv6, not internal",
          body["Name"] == "blessforge-sold" and body["Driver"] == "bridge"
          and body["Options"] == {"com.docker.network.bridge.name": "bfs-probe",
                                  "com.docker.network.bridge.enable_icc": "false",
                                  "com.docker.network.bridge.enable_ip_masquerade": "true"}
          and body["EnableIPv6"] is False and body["Internal"] is False, body)
    good = body | {"IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]}}
    check("...and Docker's description of exactly that is accepted",
          soldnet.network_problem(good) is None and soldnet.gateway_of(good) == "172.30.0.1")

    def wrong(**over):
        return soldnet.network_problem(good | over)
    icc = good | {"Options": good["Options"] | {
        "com.docker.network.bridge.enable_icc": "true"}}
    named = good | {"Options": good["Options"] | {"com.docker.network.bridge.name": "br-x"}}
    unset = good | {"Options": {k: v for k, v in good["Options"].items()
                                if not k.endswith("enable_icc")}}
    check("a look-alike is not: containers allowed to talk, another interface name (the "
          "firewall table would not match it), the option left out, IPv6 on, another "
          "driver, internal, no gateway, or no description at all",
          all([soldnet.network_problem(icc), soldnet.network_problem(named),
               soldnet.network_problem(unset), wrong(EnableIPv6=True),
               wrong(Driver="macvlan"), wrong(Internal=True), wrong(IPAM={}),
               wrong(IPAM={"Config": [{"Gateway": "fd00::1"}]}),
               soldnet.network_problem(None), soldnet.network_problem([])]),
          [soldnet.network_problem(icc), soldnet.network_problem(named)])

    # Each sold server's own network.
    a, b = sold()["uuid"], "bbbbbbbb-0000-0000-0000-000000000002"
    mine = soldnet.server_network_body(a, "10.213.0.8/29")
    check("a sold server's own network: named for it, its own bridge under the shared "
          "prefix (15 characters at most, the kernel's limit), traffic between its "
          "containers off, NAT on, no IPv6, a /29 with its gateway, labelled with its id",
          mine["Name"] == "blessforge-sold-" + a
          and mine["Options"]["com.docker.network.bridge.name"] == soldnet.server_bridge(a)
          and soldnet.server_bridge(a).startswith("bfs-")
          and len(soldnet.server_bridge(a)) <= 15
          and soldnet.server_bridge(a) != soldnet.server_bridge(b)
          and soldnet.server_bridge(a) != soldnet.BRIDGE
          and mine["Options"]["com.docker.network.bridge.enable_icc"] == "false"
          and mine["Options"]["com.docker.network.bridge.enable_ip_masquerade"] == "true"
          and mine["EnableIPv6"] is False and mine["Internal"] is False
          and mine["IPAM"]["Config"] == [{"Subnet": "10.213.0.8/29", "Gateway": "10.213.0.9"}]
          and mine["Labels"] == {"io.blessforge.network": "sold-server",
                                 "io.blessforge.server": a}, mine)
    bridge, within = soldnet.server_bridge(a), "10.213.0.0/16"
    check("...accepted as made, checked against its own bridge name and the range",
          soldnet.network_problem(mine, bridge, within) is None)
    elsewhere = mine | {"IPAM": {"Config": [{"Subnet": "192.168.1.0/29",
                                             "Gateway": "192.168.1.1"}]}}
    check("...and refused as anyone else's bridge, the check's bridge name, addresses "
          "from outside the range (a home network's, say) or none",
          soldnet.network_problem(mine, soldnet.server_bridge(b), within)
          and soldnet.network_problem(mine, soldnet.BRIDGE, within)
          and "not from" in (soldnet.network_problem(elsewhere, bridge, within) or "")
          and soldnet.network_problem(mine | {"IPAM": {"Config": [
              {"Subnet": "fd00::/64", "Gateway": "fd00::1"}, {"Subnet": "10.213.0.8/29",
                                                              "Gateway": "10.213.0.9"}]}},
              bridge, within)
          and soldnet.network_problem(mine | {"IPAM": {}}, bridge, within))
    check("the range: a private IPv4 block of /24 or larger, nothing else",
          soldnet.subnets_problem("10.213.0.0/16") is None
          and soldnet.subnets_problem("172.31.0.0/24") is None
          and all(soldnet.subnets_problem(v) for v in (
              "10.213.0.0/25", "8.8.0.0/16", "10.213.0.1/16", "fd00::/48", "", None,
              "ten", 5)))
    check("a free block: the first /29 that no network or route there overlaps",
          soldnet.free_subnet("10.213.0.0/16", []) == "10.213.0.0/29"
          and soldnet.free_subnet("10.213.0.0/16", ["10.213.0.0/29", "10.213.0.8/29"])
          == "10.213.0.16/29"
          and soldnet.free_subnet("10.213.0.0/16", ["10.213.0.0/24"]) == "10.213.1.0/29"
          and soldnet.free_subnet("10.213.0.0/16", ["10.0.0.0/8"]) is None
          and soldnet.free_subnet("10.213.0.0/24", [f"10.213.0.{n * 8}/29"
                                                    for n in range(32)]) is None
          and soldnet.free_subnet("10.213.0.0/16", ["fd00::/64", "junk", None])
          == "10.213.0.0/29")

    check("resolvers: one to three public IPv4 addresses",
          soldnet.dns_problem(["1.1.1.1"]) is None
          and soldnet.dns_problem(["1.1.1.1", "9.9.9.9", "8.8.8.8"]) is None)
    bad = [["192.168.1.1"], ["10.0.0.53"], ["127.0.0.53"], ["169.254.169.254"],
           ["100.64.0.1"], ["2606:4700:4700::1111"], ["dns.example"], [], None, "1.1.1.1",
           ["1.1.1.1"] * 4, [1], ["1.1.1.1", "172.17.0.1"], ["192.0.2.1"], ["224.0.0.1"]]
    check("...never a private, loopback, link-local, shared, reserved or IPv6 one, a name, "
          "nothing, or too many: a sold server could not reach it, or it is the router",
          all(soldnet.dns_problem(b) for b in bad),
          [b for b in bad if not soldnet.dns_problem(b)])

    argv = soldnet.probe_argv("172.30.0.1", "172.30.0.2")
    check("the check's command: bash with a fixed script; the addresses are arguments, "
          "never part of the script's text",
          argv[:2] == ["bash", "-c"] and "172.30" not in argv[2] and "192.0.2" not in argv[2]
          and argv[3:] == ["bfprobe", "192.0.2.1", "192.0.2.2", "172.30.0.1", "172.30.0.2",
                           "9"], argv[3:])
    bad_args = [("172.30.0.1; id", "172.30.0.2"), ("172.30.0.1", "$(id)"),
                ("fd00::1", "172.30.0.2"), ("", "172.30.0.2"), ("172.30.0.1", "peer")]
    raised = 0
    for g, p in bad_args:
        try:
            soldnet.probe_argv(g, p)
        except ValueError:
            raised += 1
    check("...and anything that is not an IPv4 address never reaches a command line",
          raised == len(bad_args), raised)

    check("the answer is the last line that is whole, whatever else was printed",
          soldnet.read_probe(["[BlessForge] Java: 21", WALL]) == {
              "canary": "refused", "control": "timeout", "host": "timeout",
              "peer": "timeout"}
          and soldnet.read_probe(["bfprobe canary=open control=open host=open peer=open",
                                  WALL])["canary"] == "refused")
    junk = [[], None, [""], ["bfprobe"], ["bfprobe canary=refused"],
            ["bfprobe canary=refused control=timeout host=timeout"],
            ["bfprobe canary=refused control=timeout host=timeout peer=maybe"],
            ["bfprobe canary=refused control=timeout host=timeout peer=timeout extra=1"],
            ["probe canary=refused control=timeout host=timeout peer=timeout"],
            ["bfprobe canary=refused canary=refused host=timeout peer=timeout"],
            ["bfprobe canary= control=timeout host=timeout peer=timeout"]]
    check("...and a line that is cut short, has a word of its own, or is not there at all "
          "is no answer",
          all(soldnet.read_probe(j) is None for j in junk),
          [j for j in junk if soldnet.read_probe(j) is not None])

    def says(**over):
        return soldnet.verdict({"canary": "refused", "control": "timeout",
                                "host": "timeout", "peer": "timeout"} | over)
    check("a wall is exactly: the one address refused, its neighbour dropped, the machine "
          "silent, the other container silent", says()[0] is True)
    check("...or the other container not even found: where the kernel filters the bridge "
          "itself its hardware address is never learned, and the try ends as no route",
          says(peer="unreachable")[0] is True)
    words = ("open", "refused", "timeout", "unreachable")
    walls = {("refused", "timeout", "timeout", "timeout"),
             ("refused", "timeout", "timeout", "unreachable")}
    others = [dict(canary=c, control=k, host=h, peer=p)
              for c in words for k in words for h in words for p in words
              if (c, k, h, p) not in walls]
    check(f"...and every one of the other {len(others)} answers is not, nor is no answer",
          len(others) == 254 and not any(says(**o)[0] for o in others)
          and soldnet.verdict(None)[0] is False)
    check("the machine itself is held to silence alone: no route to it is not the table",
          says(host="unreachable")[0] is False)
    check("the reason says which: no table (a network that refuses everything, or drops "
          "everything, is not the table), the machine reachable, a neighbour reachable",
          "not loaded" in says(canary="timeout")[1]
          and "not loaded" in says(control="refused")[1]
          and "deploy/net/install.sh" in says(canary="unreachable")[1]
          and "this machine itself" in says(host="refused")[1]
          and "this machine itself" in says(host="open")[1]
          and "another" in says(peer="refused")[1]
          and "ended as: refused" in says(peer="refused")[1]
          and "ended as: open" in says(host="open")[1], says(peer="refused"))


# --- 2. the spec ----------------------------------------------------------------------------


def test_spec():
    section("2. every container made for a sold server is on the closed network")
    cfg = docker_cfg("spec")
    folder = cfg.server_dir(sold()["uuid"])
    s = containers.container_spec(sold(), cfg, folder)
    h = containers.container_spec(house(), cfg, cfg.server_dir(house()["uuid"]))
    own_net = soldnet.server_network(sold()["uuid"])
    check("a sold server: a closed network of its own, public resolvers, marked as sold",
          s["HostConfig"]["NetworkMode"] == own_net
          and s["HostConfig"]["Dns"] == ["1.1.1.1", "9.9.9.9"]
          and s["Labels"]["io.blessforge.pool"] == "commercial", s["HostConfig"])
    check("one of the house's: the node's game network as before, no resolvers of its own",
          h["HostConfig"]["NetworkMode"] == "bridge" and "Dns" not in h["HostConfig"]
          and h["Labels"]["io.blessforge.pool"] == "house")
    check("a spec cannot choose: a network, resolvers or a label it names are not used",
          containers.container_spec(
              sold(network="host", NetworkMode="host", dns=["192.168.1.1"],
                   labels={"io.blessforge.pool": "house"}), cfg, folder)["HostConfig"]
          ["NetworkMode"] == own_net)
    inst = containers.installer_spec(sold(), cfg, folder, ["java", "-jar", "installer.jar"])
    check("its installer (code from the internet, run for a customer): the same network",
          inst["HostConfig"]["NetworkMode"] == own_net
          and inst["HostConfig"]["Dns"] == ["1.1.1.1", "9.9.9.9"]
          and inst["HostConfig"]["PortBindings"] == {})
    probe_folder = cfg.servers_root / soldnet.PROBE_FOLDER
    p = containers.probe_spec(cfg, probe_folder, ["sleep", "60"], soldnet.PEER_UUID)
    check("the check's own containers are on the check's network, locked down exactly "
          "as a sold server is, publish nothing, and are not mistaken for a server",
          p["HostConfig"]["NetworkMode"] == "blessforge-sold"
          and p["HostConfig"]["PortBindings"] == {} and p["ExposedPorts"] == {}
          and p["Labels"]["io.blessforge.role"] == "probe"
          and p["HostConfig"]["CapDrop"] == ["ALL"] and p["HostConfig"]["ReadonlyRootfs"]
          and p["Cmd"] == ["sleep", "60"] and not refused(p, cfg, probe_folder),
          refused(p, cfg, probe_folder))
    check("all three pass the safety check as built",
          not refused(s, cfg, folder) and not refused(inst, cfg, folder)
          and not refused(h, cfg, cfg.server_dir(house()["uuid"])))

    def bent(base, hc=None, labels=None, top=None, folder=folder):
        spec = json.loads(json.dumps(base))
        spec["HostConfig"].update(hc or {})
        for k, v in (hc or {}).items():
            if v is None:
                spec["HostConfig"].pop(k)
        spec["Labels"].update(labels or {})
        for k, v in (labels or {}).items():
            if v is None:
                spec["Labels"].pop(k)
        spec.update(top or {})
        return refused(spec, cfg, folder)

    hf = cfg.server_dir(house()["uuid"])
    other = soldnet.server_network("bbbbbbbb-0000-0000-0000-000000000002")
    check("the safety check refuses a sold server on the default bridge, on a network "
          "of another name, with no network named, on another sold server's network, on "
          "the check's network, or labelled as another server",
          all([bent(s, {"NetworkMode": "bridge"}), bent(s, {"NetworkMode": "other"}),
               bent(s, {"NetworkMode": None}), bent(s, {"NetworkMode": ""}),
               bent(s, {"NetworkMode": "none"}), bent(s, {"NetworkMode": other}),
               bent(s, {"NetworkMode": "blessforge-sold"}),
               bent(s, labels={"io.blessforge.server": "bbbbbbbb-0000-0000-0000-000000000002"}),
               bent(s, labels={"io.blessforge.server": None}),
               bent(s, {"NetworkMode": "blessforge-sold-"},
                    labels={"io.blessforge.server": None})]))
    check("...and only the check's own containers, so marked, are let on the check's "
          "network",
          not bent(p, folder=probe_folder)
          and bent(p, {"NetworkMode": own_net}, folder=probe_folder)
          and bent(s, {"NetworkMode": "blessforge-sold"},
                   labels={"io.blessforge.role": "probe"})
          and bent(p, labels={"io.blessforge.server": sold()["uuid"]}, folder=probe_folder))
    check("...with a label left off, or one that is neither pool: not marked as the "
          "house's counts as sold",
          bent(h, labels={"io.blessforge.pool": None}, folder=hf)
          and bent(h, labels={"io.blessforge.pool": "staff"}, folder=hf)
          and "closed network" in bent(h, labels={"io.blessforge.pool": None}, folder=hf))
    check("...with a private resolver, none, or too many",
          all([bent(s, {"Dns": ["192.168.1.1"]}), bent(s, {"Dns": None}),
               bent(s, {"Dns": []}), bent(s, {"Dns": ["1.1.1.1"] * 4}),
               bent(s, {"Dns": ["1.1.1.1", "10.0.0.1"]})]))
    check("...and anything with a second network, a link to another container, hosts, "
          "search domains or resolver options of its own",
          all([bent(s, top={"NetworkingConfig": {"EndpointsConfig": {"bridge": {}}}}),
               bent(s, {"Links": ["bf-x:x"]}), bent(s, {"ExtraHosts": ["panel:172.17.0.1"]}),
               bent(s, {"DnsSearch": ["lan"]}), bent(s, {"DnsOptions": ["ndots:1"]}),
               bent(h, {"Links": ["bf-x:x"]}, folder=hf)]))
    check("one of the house's is not put on the sold network, and names no resolvers",
          bent(h, {"NetworkMode": "blessforge-sold", "Dns": ["1.1.1.1"]}, folder=hf)
          and bent(h, {"NetworkMode": own_net}, folder=hf)
          and "sold servers' network" in bent(h, {"NetworkMode": own_net}, folder=hf)
          and bent(h, {"Dns": ["1.1.1.1"]}, folder=hf)
          and bent(h, {"NetworkMode": "elsewhere"}, folder=hf))
    check("the host's network and another container's stay refused for both",
          "host" in bent(s, {"NetworkMode": "host"})
          and "another container" in bent(h, {"NetworkMode": "container:bf-x"}, folder=hf))
    own = docker_cfg("spec2", game_network="games")
    check("a node with a game network of its own name: the house's go there, sold "
          "servers still only on the closed one",
          containers.container_spec(house(), own, own.server_dir(house()["uuid"]))
          ["HostConfig"]["NetworkMode"] == "games"
          and containers.container_spec(sold(), own, own.server_dir(sold()["uuid"]))
          ["HostConfig"]["NetworkMode"] == own_net)


def test_config():
    section("3. agent.toml")
    from agent import config

    def load(extra: str):
        path = TMP / "agent.toml"
        path.write_text('[agent]\nnode_id = "n"\ntoken_id = "t"\ntoken = "s"\n'
                        'panel_url = "http://p"\npanel_public_key = "k"\n' + extra)
        try:
            return config.load(path)
        except ValueError as e:
            return str(e)
    check("sold_dns defaults to two public resolvers, and can be set to others",
          load("").sold_dns == ["1.1.1.1", "9.9.9.9"]
          and load('sold_dns = ["8.8.8.8"]\n').sold_dns == ["8.8.8.8"])
    check("...but not to the router, the machine or a name: the agent does not start",
          all(isinstance(load(f"sold_dns = {v}\n"), str)
              for v in ('["192.168.1.1"]', '["127.0.0.53"]', '["dns.lan"]', "[]",
                        '"1.1.1.1"')))
    check("the game network cannot be given the closed network's name, or a sold "
          "server's",
          "blessforge-sold" in load('game_network = "blessforge-sold"\n')
          and "blessforge-sold" in load('game_network = "blessforge-sold-x"\n'))
    check("sold_subnets defaults to a private /16, can be set to another, and not to a "
          "public, small or IPv6 range",
          load("").sold_subnets == "10.213.0.0/16"
          and load('sold_subnets = "172.29.0.0/20"\n').sold_subnets == "172.29.0.0/20"
          and all(isinstance(load(f'sold_subnets = "{v}"\n'), str)
                  for v in ("1.2.0.0/16", "10.213.0.0/28", "fd00::/48", "x")))


# --- 4. the check, remembered ---------------------------------------------------------------


async def test_state():
    section("4. the check: believed for minutes when it passes, asked again when not")
    cfg = docker_cfg("state")
    rt = CannedRuntime(cfg)
    net = rt.soldnet
    check("before any check nothing is claimed", net.peek()["closed"] is None
          and net.peek()["enforced"] is True)
    got = await net.state()
    check("a wall: closed, with when it was checked",
          got["closed"] is True and got["checked"] and rt.probes == 1, got)
    check("the check was given this network's gateway and the second container's address",
          rt.argv[5:8] == ["192.0.2.2", "172.30.0.1", "172.30.0.2"], rt.argv[3:])
    await net.state()
    await net.require()
    check("asked again within minutes: the same answer, no second pair of containers",
          rt.probes == 1)
    net._at -= soldnet.GOOD_FOR + 1
    await net.require()
    check("...after that it is looked at again", rt.probes == 2)
    await net.state(force=True)
    check("...and at once when somebody asks for a check now", rt.probes == 3)

    rt.says = "bfprobe canary=timeout control=timeout host=timeout peer=timeout"
    got = await net.state(force=True)
    check("no table: not closed, and the reason names the installer",
          got["closed"] is False and "deploy/net/install.sh" in got["why"], got)
    try:
        await net.require()
        err = None
    except RuntimeError_ as e:
        err = e
    check("a start is then refused: 409, the reason beside it for the owner",
          err is not None and err.status == 409
          and err.extra["closed_network"]["closed"] is False
          and "install.sh" in err.extra["closed_network"]["why"], err)
    text = str(err)
    check("...and the sentence itself is one a customer may read: whose side it is on, "
          "and nothing about firewalls, tables, installers or addresses",
          "on our side" in text and not re.search(
              r"firewall|table|install|deploy|sudo|nft|docker|network|\d+\.\d+", text, re.I),
          text)
    before = rt.probes
    await net.state()
    check("a failed check is believed for seconds only...", rt.probes == before)
    net._at -= soldnet.BAD_FOR + 1
    rt.says = WALL
    got = await net.state()
    check("...so a machine that has just been put right starts sold servers again "
          "without anybody restarting anything",
          got["closed"] is True and rt.probes == before + 1)

    for says, word in ((RuntimeError_("Docker could not start it: no such image", 502),
                        "could not be run"),
                       (asyncio.TimeoutError(), "could not be run"),
                       ("something else entirely", "did not give an answer"),
                       (WALL.replace("peer=timeout", "peer=refused"), "another"),
                       (WALL.replace("host=timeout", "host=refused"), "machine itself")):
        rt.says = says
        got = await net.state(force=True)
        check(f"not closed: {word}", got["closed"] is False and word in got["why"], got)

    rt.says = WALL
    rt.network = rt.network | {"Options": rt.network["Options"] | {
        "com.docker.network.bridge.enable_icc": "true"}}
    before = rt.probes
    got = await net.state(force=True)
    check("a network under the agent's name that it did not make is refused without a "
          "check being run on it, and the owner is told how to clear it",
          got["closed"] is False and "docker network rm blessforge-sold" in got["why"]
          and rt.probes == before, got)
    rt.network = soldnet.network_body() | {
        "IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]}}

    async def boom(body):
        raise RuntimeError_("Docker refused the network: bridge name is taken", 502)
    real = rt.sold_network
    rt.sold_network = boom
    got = await net.state(force=True)
    check("Docker not making the network is not closed either",
          got["closed"] is False and "bridge name is taken" in got["why"])
    rt.sold_network = real

    private = docker_cfg("state2")
    private.sold_dns = ["192.168.1.1"]
    rt2 = CannedRuntime(private)
    got = await rt2.soldnet.state()
    check("resolvers changed to a private one after the agent started: not closed, and "
          "nothing is run", got["closed"] is False and rt2.probes == 0, got)

    # Many starts at once wait on one check.
    rt3 = CannedRuntime(docker_cfg("state3"))
    rt3.gate = asyncio.Event()
    waits = [asyncio.create_task(rt3.soldnet.require()) for _ in range(6)]
    await asyncio.sleep(0.05)
    rt3.gate.set()
    await asyncio.gather(*waits)
    check("six sold servers starting together cost one check, not six", rt3.probes == 1,
          rt3.probes)

    rt4 = CannedRuntime(docker_cfg("state4"))
    rt4.soldnet.look_soon()
    rt4.soldnet.look_soon()
    for _ in range(50):
        if rt4.soldnet.peek()["closed"] is not None:
            break
        await asyncio.sleep(0.01)
    check("a look in the background (for a report) fills the answer in without anybody "
          "waiting, once", rt4.soldnet.peek()["closed"] is True and rt4.probes == 1)
    rt4.says = RuntimeError("anything at all")
    rt4.soldnet._at -= soldnet.GOOD_FOR + 1
    rt4.soldnet.look_soon()
    await asyncio.sleep(0.05)
    check("...and one that goes wrong is an answer too, never an exception nobody reads",
          rt4.soldnet.peek()["closed"] is False)

    # An agent that stops while a look is half done waits for it: the look
    # removes its two containers at its end, and not if it is cut short.
    rt5 = CannedRuntime(docker_cfg("state5"))
    rt5.gate = asyncio.Event()
    rt5.soldnet.look_soon()
    await asyncio.sleep(0.02)
    stopping = asyncio.create_task(rt5.soldnet.settle())
    await asyncio.sleep(0.05)
    held = not stopping.done() and rt5.probes == 1
    rt5.gate.set()
    await asyncio.wait_for(stopping, 5)
    check("an agent that is stopping waits for a look that is under way, and has its answer",
          held and rt5.soldnet.peek()["closed"] is True, (held, rt5.soldnet.peek()))
    await asyncio.wait_for(rt5.soldnet.settle(), 1)
    await asyncio.wait_for(CannedRuntime(docker_cfg("state6")).soldnet.settle(), 1)
    check("...and with none under way, or none ever started, it does not wait at all", True)


# --- 5. the real runtime, against Docker's API ------------------------------------------------


async def test_runtime():
    section("5. the Docker runtime: the network, the two containers, and the gate")
    cfg = docker_cfg("runtime")
    with Patched(Engine()) as eng:
        rt = containers.DockerRuntime(cfg)
        found = await rt.sold_network(soldnet.network_body())
        check("no network yet: it is made, as described, and Docker's account of it is "
              "what comes back",
              eng.did("POST", "/networks/create") and soldnet.network_problem(found) is None
              and found["Options"]["com.docker.network.bridge.enable_icc"] == "false")
        eng.calls.clear()
        await rt.sold_network(soldnet.network_body())
        check("one that is there is looked at and never made again or changed",
              not eng.did("POST", "/networks") and not eng.did("DELETE", "/networks"),
              eng.calls)

        eng.calls.clear()
        eng.created.clear()
        got = await rt.soldnet.state(force=True)
        names = [n for n, _s in eng.created]
        check("the check: a waiting container, then one that tries its connections",
              got["closed"] is True and names == ["bf-net-peer", "bf-net-probe"], (got, names))
        peer, probe = (s for _n, s in eng.created)
        check("...the second is told the first one's address, the gateway and the two "
              "reserved addresses",
              probe["Cmd"][-6:] == ["bfprobe", "192.0.2.1", "192.0.2.2", "172.30.0.1",
                                    "172.30.0.2", "9"] and peer["Cmd"][0] == "sleep",
              probe["Cmd"][-6:])
        check("...both as locked down as a server: no capabilities, read-only, not root, "
              "a memory and PID limit, nothing published, on the closed network",
              all(s["HostConfig"]["CapDrop"] == ["ALL"] and s["HostConfig"]["ReadonlyRootfs"]
                  and s["HostConfig"]["Memory"] == 256 * 1048576
                  and s["HostConfig"]["PidsLimit"] > 0 and not s["HostConfig"]["PortBindings"]
                  and s["HostConfig"]["NetworkMode"] == "blessforge-sold"
                  and not s["User"].startswith("0") for s in (peer, probe)))
        check("...and both are gone afterwards", eng.boxes == {}, eng.boxes)

        for attr, value, word in (("peer_stops", True, "did not stay up"),
                                  ("peer_moves", True, "moved"),
                                  ("hang", True, "ran past"),
                                  ("no_start", "no space left on device", "could not start")):
            setattr(eng, attr, value)
            got = await rt.soldnet.state(force=True)
            check(f"a check that cannot be trusted is not a pass ({word}), and still "
                  "leaves no container behind",
                  got["closed"] is False and word in got["why"] and eng.boxes == {},
                  (got, eng.boxes))
            setattr(eng, attr, False if value is True else "")

        # --- the gate ---
        eng.says = "bfprobe canary=timeout control=timeout host=refused peer=timeout"
        await rt.soldnet.state(force=True)
        eng.calls.clear()
        eng.created.clear()
        folder = cfg.server_dir(sold()["uuid"])
        folder.mkdir(parents=True, exist_ok=True)

        async def no_exit(*a):
            ...
        try:
            await rt.start(sold(), folder, lambda line: None, no_exit)
            err = None
        except RuntimeError_ as e:
            err = e
        check("with no wall a sold server is not started: refused before Docker is asked "
              "to create anything for it",
              err is not None and err.status == 409 and "closed_network" in err.extra
              and not eng.created and not eng.did("POST", "/containers/"), (err, eng.calls))
        try:
            await rt.run_installer(sold(), folder, ["java", "-jar", "i.jar"], 60,
                                   lambda line: None)
            err = None
        except RuntimeError_ as e:
            err = e
        check("...nor is its installer",
              err is not None and "closed_network" in err.extra and not eng.created)

        # One of the house's never waits on, or is held up by, any of this.
        attached = []

        async def attach(name):
            attached.append(name)
            return asyncio.StreamReader(), type("W", (), {"close": lambda self: None})()
        rt._attach = attach
        rt._follow = lambda name, r, w, out, done: containers.DockerRunning(rt, name, w, None)
        hfolder = cfg.server_dir(house()["uuid"])
        hfolder.mkdir(parents=True, exist_ok=True)
        eng.calls.clear()
        run = await rt.start(house(), hfolder, lambda line: None, no_exit)
        check("one of the house's starts all the same, on its own network, with no look "
              "at the closed one",
              run.network == "bridge" and not eng.did("GET", "/networks")
              and [n for n, _s in eng.created] == ["bf-" + house()["uuid"]], eng.calls)

        eng.says = WALL
        rt.soldnet._at -= soldnet.BAD_FOR + 1
        eng.created.clear()
        run = await rt.start(sold(), folder, lambda line: None, no_exit)
        made = dict(eng.created)
        mine = eng.networks.get(soldnet.server_network(sold()["uuid"])) or {}
        check("with the wall proven, the sold server starts: on a closed network made for "
              "it, with public resolvers, after the check's own containers",
              run.network == soldnet.server_network(sold()["uuid"])
              and list(made) == ["bf-net-peer", "bf-net-probe", "bf-" + sold()["uuid"]]
              and made["bf-" + sold()["uuid"]]["HostConfig"]["Dns"] == ["1.1.1.1", "9.9.9.9"]
              and mine.get("Options", {}).get("com.docker.network.bridge.name")
              == soldnet.server_bridge(sold()["uuid"])
              and mine["IPAM"]["Config"][0]["Subnet"] == "10.213.0.0/29",
              (list(made), mine))

        other = sold(uuid="cccccccc-0000-0000-0000-000000000003", port=30103)
        ofolder = cfg.server_dir(other["uuid"])
        ofolder.mkdir(parents=True, exist_ok=True)
        eng.created.clear()
        code = await rt.run_installer(other, ofolder, ["java", "-jar", "i.jar"], 60,
                                      lambda line: None)
        made = dict(eng.created)
        check("a new sold server's installer runs on that server's own network, made for "
              "it first",
              code == 0 and made["bf-" + other["uuid"] + "-install"]["HostConfig"]
              ["NetworkMode"] == soldnet.server_network(other["uuid"])
              and soldnet.server_network(other["uuid"]) in eng.networks, (code, list(made)))

        # An agent restart: where a server it finds running really is.
        eng.boxes["bf-" + sold()["uuid"]]["running"] = True
        eng.boxes["bf-" + sold()["uuid"]]["spec"]["HostConfig"]["NetworkMode"] = "bridge"

        async def logs_and_attach(name):
            return asyncio.StreamReader(), type("W", (), {"close": lambda self: None})()
        rt._attach = logs_and_attach
        back, _when = await rt.adopt(sold(), lambda line: None, no_exit)
        check("a sold server found running after an agent restart is known by the network "
              "it is really on, not the one it should be on", back.network == "bridge",
              back.network)

    await own_networks()

    with Patched(Engine()) as eng:
        eng.refuse_network = True
        rt = containers.DockerRuntime(docker_cfg("runtime2"))
        got = await rt.soldnet.state()
        check("Docker refusing to make the network: not closed, nothing run",
              got["closed"] is False and "refused the network" in got["why"]
              and not eng.created, got)
    with Patched(Engine()) as eng:
        eng.networks["blessforge-sold"] = {
            "Name": "blessforge-sold", "Driver": "bridge", "Options": {},
            "IPAM": {"Config": [{"Gateway": "172.30.0.1"}]}}
        rt = containers.DockerRuntime(docker_cfg("runtime3"))
        got = await rt.soldnet.state()
        check("somebody else's network under the name: refused, not used, not removed, "
              "not remade",
              got["closed"] is False and "not the one BlessForge makes" in got["why"]
              and not eng.created and not eng.did("POST", "/networks")
              and not eng.did("DELETE", "/networks"), got)


async def own_networks():
    """Each sold server's own network: made once, from the range, never two
    on one block, a look-alike refused, removed with the server."""
    ids = [f"{n:08x}-0000-0000-0000-00000000000{n}" for n in range(1, 6)]
    with Patched(Engine()) as eng:
        cfg = docker_cfg("own")
        rt = containers.DockerRuntime(cfg)
        eng.networks["games"] = {"Name": "games", "Driver": "bridge",
                                 "IPAM": {"Config": [{"Subnet": "10.213.0.0/28"}]}}
        first = await rt.own_network(ids[0])
        check("a sold server's network: made from the range, past a network of the "
              "machine's that overlaps its first blocks",
              first["IPAM"]["Config"][0]["Subnet"] == "10.213.0.16/29"
              and soldnet.network_problem(first, soldnet.server_bridge(ids[0]),
                                          cfg.sold_subnets) is None, first.get("IPAM"))
        eng.calls.clear()
        again = await rt.own_network(ids[0])
        check("...and at its next start looked at, never made again or changed",
              again == first and not eng.did("POST", "/networks")
              and not eng.did("DELETE", "/networks"), eng.calls)
        eng.routes = ["10.213.0.24/29", "10.213.0.32/29"]
        second = await rt.own_network(ids[1])
        check("a second server's takes another block; where Docker says a block overlaps "
              "something the list did not show, the next is tried",
              second["IPAM"]["Config"][0]["Subnet"] == "10.213.0.40/29"
              and len(eng.did("POST", "/networks/create")) == 3, second.get("IPAM"))

        # Five at once: the lock keeps two from taking one block.
        eng.routes = []
        got = await asyncio.gather(*(rt.own_network(u) for u in ids[2:]))
        blocks = [g["IPAM"]["Config"][0]["Subnet"] for g in [first, second, *got]]
        check("...and servers started together never share one, nor race Docker for one",
              len(set(blocks)) == 5 and len(eng.did("POST", "/networks/create")) == 6,
              (blocks, eng.did("POST", "/networks/create")))

        name = soldnet.server_network(ids[0])
        eng.networks[name]["Options"] = dict(eng.networks[name]["Options"]) | {
            "com.docker.network.bridge.enable_icc": "true"}
        try:
            await rt.own_network(ids[0])
            err = None
        except RuntimeError_ as e:
            err = e
        check("a network under a server's name that is not as made: the server is not "
              "started, and the network is neither used nor removed",
              err is not None and err.status == 409
              and "not the one BlessForge makes" in err.extra["closed_network"]["why"]
              and name in eng.networks, err and err.extra)
        eng.networks[name]["IPAM"] = {"Config": [{"Subnet": "192.168.1.0/29",
                                                  "Gateway": "192.168.1.1"}]}
        eng.networks[name]["Options"]["com.docker.network.bridge.enable_icc"] = "false"
        try:
            await rt.own_network(ids[0])
            err = None
        except RuntimeError_ as e:
            err = e
        check("...nor one whose addresses are not from the range",
              err is not None and "not from" in err.extra["closed_network"]["why"])

        await rt.drop_network(ids[1])
        check("a deleted server's network goes with it",
              soldnet.server_network(ids[1]) not in eng.networks)
        eng.networks[soldnet.server_network(ids[2])]["Containers"] = {"x": {}}
        gone = await rt.tidy_networks({ids[4]})
        check("at the agent's start: the networks of servers it no longer has are removed, "
              "not one still in use, not a server's it has, not the check's or another",
              sorted(gone) == sorted(soldnet.server_network(u) for u in (ids[0], ids[3]))
              and soldnet.server_network(ids[2]) in eng.networks
              and soldnet.server_network(ids[4]) in eng.networks
              and "games" in eng.networks, gone)

    with Patched(Engine()) as eng:
        rt = containers.DockerRuntime(docker_cfg("own2", sold_subnets="10.213.0.0/24"))
        eng.networks["full"] = {"Name": "full", "IPAM": {"Config": [
            {"Subnet": "10.213.0.0/25"}, {"Subnet": "10.213.0.128/25"}]}}
        try:
            await rt.own_network(ids[0])
            err = None
        except RuntimeError_ as e:
            err = e
        check("a range with no room left: refused, saying so",
              err is not None and err.status == 409
              and "no room" in err.extra["closed_network"]["why"], err and err.extra)
        eng.networks.clear()
        eng.routes = [f"10.213.0.{n * 8}/29" for n in range(32)]
        try:
            await rt.own_network(ids[0])
            err = None
        except RuntimeError_ as e:
            err = e
        check("...and one where every block overlaps something of the machine's: refused "
              "after a few, not tried for ever",
              err is not None and "overlaps" in err.extra["closed_network"]["why"]
              and len(eng.did("POST", "/networks/create")) == 8, err and err.extra)


# --- 6. the supervisor ---------------------------------------------------------------------------


async def test_supervisor():
    section("6. starting, and what the machine reports")
    from agent.servers import Supervisor
    cfg = docker_cfg("sup")
    rt = CannedRuntime(cfg, says="bfprobe canary=timeout control=timeout host=timeout "
                                 "peer=timeout")
    sup = Supervisor(cfg, rt, FakeEvents())
    sid, hid = sold()["uuid"], house()["uuid"]
    check("a machine with no split and no sold server does not sell, and is not checked "
          "for a report", sup.sells() is False and sup.sold_network()["closed"] is None
          and rt.probes == 0)
    sup.put(hid, {k: v for k, v in house().items() if k != "uuid"})
    sup.put(sid, {k: v for k, v in sold().items() if k != "uuid"})
    check("with a sold server on it, it does", sup.sells() is True)
    try:
        await sup.power(sid, "start")
        err = None
    except RuntimeError_ as e:
        err = e
    lines = list(sup.servers[sid].console.lines)
    check("no wall: the sold server's start is refused, nothing is started",
          err is not None and err.status == 409 and "closed_network" in err.extra
          and rt.started == [] and sup.servers[sid].state == "offline", err)
    check("...and its own console says so in words its customer may read",
          any("on our side" in ln for ln in lines)
          and not any(re.search(r"firewall|install\.sh|nft|table", ln) for ln in lines),
          lines)
    await sup.power(hid, "start")
    check("one of the house's starts on the same machine, wall or no wall",
          rt.started == [hid])
    report = sup.sold_network()
    check("the report for the owner has the reason in full",
          report["closed"] is False and report["enforced"] is True
          and "deploy/net/install.sh" in report["why"] and report["outside"] == 0, report)

    rt.says = WALL
    rt.soldnet._at -= soldnet.BAD_FOR + 1
    await sup.power(sid, "start")
    check("the table installed: the next start goes through, nothing restarted",
          rt.started == [hid, sid] and sup.sold_network()["closed"] is True)
    sup.servers[sid].running.network = "bridge"
    check("a sold server running anywhere but on the closed network is counted in the "
          "report, wall or no wall", sup.sold_network()["outside"] == 1)
    sup.servers[sid].running.network = soldnet.NETWORK
    check("...the check's network included: each sold server belongs on its own",
          sup.sold_network()["outside"] == 1)
    sup.servers[sid].running.network = soldnet.server_network(sid)
    check("...and on its own it is not counted", sup.sold_network()["outside"] == 0)
    await sup.delete(hid, False)
    await sup.delete(sid, False)
    check("deleting a sold server removes its network; deleting one of the house's "
          "touches none", rt.dropped == [sid], rt.dropped)

    split = Supervisor(docker_cfg("sup2"), CannedRuntime(docker_cfg("sup2")), FakeEvents())
    split.pools.set({"configured": True, "house_mb": 4096, "commercial_mb": 4096,
                     "house_cpu_weight": 100, "commercial_cpu_weight": 200})
    check("a machine with memory set aside for sold servers sells, before it has one",
          split.sells() is True)
    first = split.sold_network()
    for _ in range(50):
        if split.sold_network()["closed"] is not None:
            break
        await asyncio.sleep(0.01)
    check("...so its report is checked in the background: unknown the first time it is "
          "asked, known the next, and asking never waited",
          first["closed"] is None and split.sold_network()["closed"] is True)
    split.pools.set({"configured": True, "house_mb": 8192, "commercial_mb": 0,
                     "house_cpu_weight": 100, "commercial_cpu_weight": 200})
    check("nothing set aside for sold servers: it does not sell", split.sells() is False)

    from agent.containers import ProcessRuntime
    pcfg = process_cfg("sup3")
    plain = Supervisor(pcfg, ProcessRuntime(pcfg), FakeEvents())
    report = plain.sold_network()
    check("the process runtime (development only) has no wall and says so: not closed, "
          "not enforced",
          report["closed"] is False and report["enforced"] is False
          and "development" in report["why"] and report["outside"] == 0, report)


# --- 7. the agent's own API ------------------------------------------------------------------------


async def test_api():
    section("7. what the panel is told")
    from agent.main import create_app
    cfg = docker_cfg("api")
    with Patched(Engine()) as eng:
        app = create_app(cfg)
        life = app.router.lifespan_context(app)
        await life.__aenter__()
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://agent", headers=NODE,
                                         timeout=30) as http:
                r = await http.get("/v1/system")
                check("/v1/system carries the closed network's state; a machine that does "
                      "not sell is not checked for it",
                      r.status_code == 200 and r.json()["sold_network"] == {
                          "closed": None, "enforced": True, "checked": None,
                          "why": "not checked yet", "outside": 0}
                      and not eng.created, r.json().get("sold_network"))
                r = await http.post("/v1/sold-network/check")
                check("asked to check now, it does, and says what it found",
                      r.status_code == 200 and r.json()["closed"] is True
                      and r.json()["checked"] and len(eng.created) == 2, r.text)
                eng.says = "bfprobe canary=refused control=timeout host=open peer=timeout"
                r = await http.get("/v1/sold-network", params={"wait": "true"})
                check("asked to wait, it answers from what it knows while that is fresh",
                      r.json()["closed"] is True and len(eng.created) == 2)
                r = await http.post("/v1/sold-network/check")
                check("...and a check now sees the machine reachable",
                      r.json()["closed"] is False and "machine itself" in r.json()["why"],
                      r.text)
                await http.put(f"/v1/servers/{sold()['uuid']}",
                               json={k: v for k, v in sold().items() if k != "uuid"})
                r = await http.post(f"/v1/servers/{sold()['uuid']}/power",
                                    json={"action": "start"})
                check("a start through the API: 409, the plain sentence, the reason in a "
                      "field of its own",
                      r.status_code == 409 and "on our side" in r.json()["detail"]
                      and r.json()["closed_network"]["closed"] is False, r.text)
                r = await http.get("/v1/sold-network", headers={"Authorization": "Bearer x"})
                check("none of it without the node's token", r.status_code in (401, 403),
                      r.status_code)
        finally:
            await life.__aexit__(None, None, None)

    pcfg = process_cfg("api2")
    app = create_app(pcfg)
    life = app.router.lifespan_context(app)
    await life.__aenter__()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://agent", headers=NODE,
                                     timeout=30) as http:
            r = await http.post("/v1/sold-network/check")
            check("the process runtime answers the same routes: not closed, not enforced",
                  r.status_code == 200 and r.json()["enforced"] is False
                  and r.json()["closed"] is False, r.text)
    finally:
        await life.__aexit__(None, None, None)


async def main() -> int:
    test_pieces()
    test_spec()
    test_config()
    await test_state()
    await test_runtime()
    await test_supervisor()
    await test_api()
    from agent import clients
    await clients.close_all()
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
