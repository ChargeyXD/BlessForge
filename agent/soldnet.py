"""The closed network a sold server runs on.

A sold server runs code its customer chose: every plugin and mod is a
program. What that program can reach over the network is decided here, not
by what the customer installs.

What a sold server may reach: the internet (Mojang's sign-in, a plugin's
update check), through this machine's NAT, and the players who connect to
its published game port. What it may not reach:

  * another server on this machine, sold or the house's;
  * this machine itself: the agent, the panel, SSH, a database, Docker;
  * the network this machine sits on: a home LAN, a VPN, a cloud provider's
    metadata address -- every private and link-local range;
  * anybody's mail server on port 25.

Three pieces hold that, and each is checked by the next:

1. **A Docker network of its own** for each sold server
   (`server_network`, on a bridge named `PREFIX` and a hash of the id, a
   /29 out of `sold_subnets`), made by the agent with traffic between its
   containers switched off. With one container on it, Docker's name
   service there knows that container and nobody else's. The house's
   servers are not on any of them. The agent never trusts a network of
   such a name it did not make: one with other options is refused, not
   used. The check below runs on one more (`NETWORK`, bridge `BRIDGE`).

2. **A firewall table of its own** (`table inet blessforge_sold`), loaded by
   a root-owned unit the machine's owner installs once
   (deploy/net/install.sh). It drops what arrives from any `PREFIX`
   bridge for this machine, for another bridge and for every private
   range, limits what a server starts itself (new connections a second,
   bytes a second, per server address), and lets answers to connections
   that came in from outside go back out. The agent never loads firewall
   rules and never makes a privileged container to do it; like the pool
   groups (agent/pools.py), root's part is installed by the owner and is a
   fixed text with nothing of the agent's in it.

   It is nftables, in a table of its own, on purpose: Docker's rules are
   iptables on most machines and nftables on some, and a drop in a separate
   table holds whichever Docker uses and whatever Docker accepts -- an
   "accept" elsewhere does not undo it. Docker restarting does not touch it.

3. **A probe from inside.** Before a sold server starts, two throwaway
   containers on that network, locked down like any other, and the agent
   believes only what the first one sees when it tries four connections:

     * to `CANARY`, an address that exists nowhere (it is reserved for
       documentation). The table answers that one address with an
       immediate refusal;
     * to `CONTROL`, its neighbour, which the table drops like every other
       reserved address: it has to time out. The two together are what
       nothing but the table does -- a network that refuses everything
       unknown refuses both, one that drops everything drops both. A table
       is loaded whole or not at all, so this pair means all of it is in
       force for traffic from every bridge it matches;
     * to this machine, at the network's own gateway address. It has to
       time out: connected, or refused by the machine, means the machine
       could be reached;
     * to the second container, on a port nothing listens on. Nothing may
       come back: a refusal would be the other container answering. Where
       the kernel can filter the bridge itself (the table's second half)
       not even the neighbour's hardware address is learned, and the try
       ends as "no route" instead of silence; both are a closed door, and
       the agent checks afterwards that the neighbour really was there.

   A good result is remembered for a few minutes; a bad one is asked again
   at the next start. No sold server is started on a machine where the
   probe has not passed, and the reason is reported to the panel in words.

Names are looked up through public resolvers (`sold_dns` in agent.toml),
not the machine's own: a home router is the usual resolver, and a home
router is exactly what a sold server must not be able to talk to.

On the process runtime (development only, no isolation of any kind) none of
this exists and nothing is enforced; the report says so.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)

# The network the agent's check from inside runs on. Each sold server has a
# network of its own besides (`server_network`): one container on it, so
# Docker's name service there knows that one container and nobody else's.
NETWORK = "blessforge-sold"
# What every sold network's bridge interface is called: the firewall table
# matches the prefix (`iifname "bfs-*"`), so it is fixed here and in
# deploy/net/blessforge-net, and never read from anywhere. The check's own
# network is one of them, so its passing is the table's holding for all.
PREFIX = "bfs-"
BRIDGE = PREFIX + "probe"
TABLE = "blessforge_sold"
# Each server's network is a /29 (itself, its gateway, room for its
# installer) out of `sold_subnets` in agent.toml.
SERVER_PREFIXLEN = 29
SERVER_LABEL = "sold-server"
# TEST-NET-1 (RFC 5737): reserved for documentation, routed nowhere.
CANARY = "192.0.2.1"
CONTROL = "192.0.2.2"
# "discard": nothing listens on it on a machine worth hosting on, so an
# answer of any kind is the machine (or the neighbour) being reached.
PORT = 9
LABEL = "io.blessforge.network"
PROBE_FOLDER = ".blessforge-probe"
PROBE_UUID = "net-probe"
PEER_UUID = "net-peer"
GOOD_FOR = 300.0        # seconds a passed probe is believed
BAD_FOR = 20.0          # ...and a failed one, so a fix shows quickly
PROBE_WAIT = 30         # the longest the probe container may run

INSTALL_HINT = "run `sudo sh deploy/net/install.sh` on it once"

def _options(bridge: str) -> dict:
    return {"com.docker.network.bridge.name": bridge,
            "com.docker.network.bridge.enable_icc": "false",
            "com.docker.network.bridge.enable_ip_masquerade": "true"}


_OPTIONS = _options(BRIDGE)


def network_body() -> dict:
    """The Docker create body of the check's network. IPv4 only: with no
    IPv6 address there is no IPv6 way out to hold shut."""
    return {"Name": NETWORK, "Driver": "bridge", "Internal": False,
            "Attachable": False, "EnableIPv6": False,
            "Options": dict(_OPTIONS), "Labels": {LABEL: "sold"}}


def server_network(uuid: str) -> str:
    """The Docker network of one sold server (and its installer)."""
    return f"{NETWORK}-{uuid}"


def server_bridge(uuid: str) -> str:
    """Its bridge's interface name: the prefix and a hash of the server's id
    (an interface name has 15 characters at most)."""
    import hashlib
    return PREFIX + hashlib.sha256(uuid.encode()).hexdigest()[:11]


def server_network_body(uuid: str, subnet: str) -> dict:
    net = ipaddress.IPv4Network(subnet)
    return {"Name": server_network(uuid), "Driver": "bridge", "Internal": False,
            "Attachable": False, "EnableIPv6": False,
            "Options": _options(server_bridge(uuid)),
            "IPAM": {"Driver": "default",
                     "Config": [{"Subnet": str(net), "Gateway": str(net[1])}]},
            "Labels": {LABEL: SERVER_LABEL, "io.blessforge.server": uuid}}


def subnets_problem(value) -> str | None:
    """Why `sold_subnets` will not do, or None: a private IPv4 range with
    room for at least 32 servers."""
    try:
        net = ipaddress.IPv4Network(str(value), strict=True)
    except ValueError:
        return f"sold_subnets: {value!r} is not an IPv4 range such as 10.213.0.0/16"
    if not net.is_private or net.prefixlen > SERVER_PREFIXLEN - 5:
        return ("sold_subnets must be a private IPv4 range of /24 or larger (each sold "
                "server takes a /29 of it)")
    return None


def free_subnet(within: str, taken: list[str]) -> str | None:
    """The first /29 of `within` that overlaps none of `taken`."""
    used = []
    for item in taken:
        try:
            used.append(ipaddress.ip_network(str(item), strict=False))
        except ValueError:
            continue
    used = [u for u in used if u.version == 4]
    for block in ipaddress.IPv4Network(within).subnets(new_prefix=SERVER_PREFIXLEN):
        if not any(block.overlaps(u) for u in used):
            return str(block)
    return None


def network_problem(found: dict | None, bridge: str = BRIDGE,
                    within: str | None = None) -> str | None:
    """Why a network Docker has under one of our names is not the one this
    agent makes, or None when it is. `within`: the range its addresses must
    come from (a server's own network)."""
    if not isinstance(found, dict):
        return "Docker did not describe the network"
    if found.get("Driver") != "bridge":
        return f"it is a {found.get('Driver') or 'unknown'} network, not a bridge"
    if found.get("EnableIPv6"):
        return "it has IPv6 switched on"
    if found.get("Internal"):
        return "it is an internal network (no way out to the internet)"
    options = found.get("Options") or {}
    for key, want in _options(bridge).items():
        if str(options.get(key, "")).lower() != want:
            return f"its option {key.rsplit('.', 1)[-1]} is not {want}"
    if gateway_of(found) is None:
        return "it has no IPv4 gateway address"
    if within is not None:
        blocks = [b.get("Subnet") for b in ((found.get("IPAM") or {}).get("Config") or [])]
        try:
            inside = blocks and all(ipaddress.ip_network(str(b)).subnet_of(
                ipaddress.IPv4Network(within)) for b in blocks)
        except (ValueError, TypeError):
            inside = False
        if not inside:
            return f"its addresses are not from {within}"
    return None


def gateway_of(found: dict) -> str | None:
    """The network's IPv4 gateway (this machine, as its containers see it)."""
    for block in ((found.get("IPAM") or {}).get("Config") or []):
        try:
            addr = ipaddress.ip_address(str(block.get("Gateway") or ""))
        except ValueError:
            continue
        if addr.version == 4:
            return str(addr)
    return None


def dns_problem(servers) -> str | None:
    """Why `sold_dns` will not do, or None. Public IPv4 resolvers only: a
    private one is behind the wall a sold server is kept inside."""
    if not isinstance(servers, list) or not 1 <= len(servers) <= 3:
        return "sold_dns must list one to three resolver addresses"
    for item in servers:
        if not isinstance(item, str):
            return "sold_dns must list addresses as text"
        try:
            addr = ipaddress.ip_address(item)
        except ValueError:
            return f"sold_dns: {item!r} is not an IP address"
        if (addr.version != 4 or not addr.is_global or addr.is_multicast
                or addr.is_reserved or addr.is_private or addr.is_loopback
                or addr.is_link_local or addr.is_unspecified):
            return (f"sold_dns: {item} is not a public IPv4 address, and a sold "
                    "server cannot reach any other kind")
    return None


# One line of answer: `bfprobe canary=<word> control=<word> host=<word>
# peer=<word>`, each word one of _WORDS. The four tries run side by side, so
# the whole thing takes as long as one timeout. The addresses arrive as
# arguments -- checked as IPv4 addresses first -- never inside this text.
_SCRIPT = (
    'p() { o=$(timeout 4 bash -c "exec 3<>/dev/tcp/$1/$2" 2>&1); r=$?; '
    'if [ "$r" -eq 0 ]; then echo open; elif [ "$r" -eq 124 ]; then echo timeout; '
    'else case "$o" in *efused*) echo refused;; *) echo unreachable;; esac; fi; }; '
    'd=$(mktemp -d) || exit 3; '
    'p "$1" "$5" >"$d/a" & p "$2" "$5" >"$d/b" & p "$3" "$5" >"$d/c" & '
    'p "$4" "$5" >"$d/d" & wait; '
    'echo "bfprobe canary=$(cat "$d/a") control=$(cat "$d/b") '
    'host=$(cat "$d/c") peer=$(cat "$d/d")"')
_WORDS = ("open", "refused", "timeout", "unreachable")
# What a try at a NEIGHBOUR on the same bridge may end as. Silence, where
# Docker's own rule or the inet table drops the packet; "no route", where
# the bridge table drops the frames themselves and the neighbour's hardware
# address is never learned (a real kernel with bridge filtering: found on
# GitHub's machines, not in a sandbox without it). "refused" and "open" are
# the neighbour answering. The machine itself is held to silence alone: the
# table's own drop comes before anything that could answer for it.
SHUT = ("timeout", "unreachable")
_KEYS = ("canary", "control", "host", "peer")


def probe_argv(gateway: str, peer: str) -> list[str]:
    for address in (gateway, peer):
        ipaddress.IPv4Address(address)      # ValueError for anything else
    return ["bash", "-c", _SCRIPT, "bfprobe", CANARY, CONTROL, gateway, peer, str(PORT)]


def read_probe(lines: list[str]) -> dict | None:
    """{"canary": word, "control": word, "host": word, "peer": word} from
    the probe's output, or None if it did not say."""
    for line in reversed(lines or []):
        parts = str(line).strip().split()
        if len(parts) != 1 + len(_KEYS) or parts[0] != "bfprobe":
            continue
        got = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
        if all(got.get(k) in _WORDS for k in _KEYS):
            return {k: got[k] for k in _KEYS}
    return None


def verdict(result: dict | None) -> tuple[bool, str]:
    """(closed, why) from what the probe saw."""
    if result is None:
        return False, "the check from inside did not give an answer"
    if result["canary"] != "refused" or result["control"] != "timeout":
        return False, ("the firewall table for sold servers is not loaded on this "
                       f"machine ({INSTALL_HINT})")
    if result["host"] != "timeout":
        return False, ("the firewall table is loaded, but a sold server could still "
                       f"reach this machine itself (its try ended as: {result['host']})")
    if result["peer"] not in SHUT:
        return False, ("the firewall table is loaded, but one sold server could still "
                       f"reach another (its try ended as: {result['peer']})")
    return True, "checked from inside a container on it"


def _said(e: BaseException) -> str:
    """An exception in words, for a reason somebody will read: its own, or
    at least its name (a timeout has no words of its own)."""
    return str(e) or type(e).__name__


NOT_READY = ("This server cannot be started just now: the machine it is on is not "
             "ready for it. That is on our side, not yours.")

NOT_ENFORCED = {"closed": False, "enforced": False, "checked": None,
                "why": "this machine runs servers as plain processes (development "
                       "only): nothing about them is isolated"}


def peek(net: "SoldNet | None") -> dict:
    """What is known right now about a machine's closed network, without
    asking: for a report that must not wait on a container."""
    return dict(NOT_ENFORCED) if net is None else net.peek()


class SoldNet:
    """One machine's closed network: made on demand, proven by probe.

    `runtime` makes the containers: `sold_network(body)` gives Docker's
    description of the network (making it first if it is not there), and
    `run_probe(argv_for, folder, wait)` runs the two containers and gives
    the first one's output, with `argv_for(peer_address)` its command."""

    def __init__(self, cfg, runtime):
        self.cfg = cfg
        self.runtime = runtime
        self._state: dict | None = None
        self._at = 0.0
        self._lock: asyncio.Lock | None = None
        self._loop = None
        self._task: asyncio.Task | None = None

    def _the_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock, self._loop = asyncio.Lock(), loop
        return self._lock

    def _fresh(self) -> bool:
        if self._state is None:
            return False
        age = time.monotonic() - self._at
        return age < (GOOD_FOR if self._state["closed"] else BAD_FOR)

    def peek(self) -> dict:
        if self._state is None:
            return {"closed": None, "enforced": True, "checked": None,
                    "why": "not checked yet"}
        return dict(self._state)

    def look_soon(self) -> None:
        """Start a check in the background if what is known is stale: for a
        report, which shows what is known now and the answer next time."""
        if self._fresh() or (self._task is not None and not self._task.done()):
            return
        self._task = asyncio.get_running_loop().create_task(self._quietly())

    async def _quietly(self) -> None:
        try:
            await self.state()
        except Exception as e:      # noqa: BLE001 -- a background look never raises
            log.warning("could not check the sold-server network: %s", e)

    async def settle(self) -> None:
        """Wait for a background look that is under way (the agent is
        stopping). A look removes its two containers at its end; one cut
        short would leave them standing until the next agent's first look
        clears them."""
        task = self._task
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), PROBE_WAIT + 15)
        except Exception:       # noqa: BLE001 -- stopping goes on regardless
            pass

    async def state(self, force: bool = False) -> dict:
        """The network's state, probing if what is known is stale."""
        async with self._the_lock():
            if force or not self._fresh():
                closed, why = await self._check()
                changed = self._state is None or self._state["closed"] != closed
                self._state = {"closed": closed, "enforced": True, "why": why,
                               "checked": time.time()}
                self._at = time.monotonic()
                if not closed:
                    log.warning("the sold-server network is not closed: %s", why)
                elif changed:
                    log.info("the sold-server network is closed (%s)", why)
            return dict(self._state)

    async def _check(self) -> tuple[bool, str]:
        problem = dns_problem(self.cfg.sold_dns)
        if problem:
            return False, problem
        try:
            found = await self.runtime.sold_network(network_body())
        except Exception as e:      # noqa: BLE001 -- not knowing is "not closed"
            return False, f"Docker could not make or describe the network: {_said(e)}"
        problem = network_problem(found)
        if problem:
            return False, (f"a Docker network named {NETWORK} exists but is not the "
                           f"one BlessForge makes: {problem}. Remove it "
                           f"(docker network rm {NETWORK}) and it is made again")
        gateway = gateway_of(found)
        folder = Path(self.cfg.servers_root) / PROBE_FOLDER
        try:
            lines = await self.runtime.run_probe(
                lambda peer: probe_argv(gateway, peer), folder, PROBE_WAIT)
        except Exception as e:      # noqa: BLE001
            return False, f"the check from inside could not be run: {_said(e)}"
        return verdict(read_probe(lines))

    async def require(self) -> None:
        """Raise unless the network is proven closed. Called before a sold
        server (or its installer) is started."""
        got = await self.state()
        if not got["closed"]:
            from agent.containers import RuntimeError_
            # The sentence is one a customer may read (it ends up on their
            # start button or their install): it says whose side this is on
            # and nothing about the machine. The reason is beside it, for
            # the panel's config address, and in this agent's log.
            raise RuntimeError_(NOT_READY, 409,
                                closed_network={"closed": False, "why": got["why"]})
