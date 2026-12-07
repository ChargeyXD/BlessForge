"""The agent's configuration: one TOML file, written by BlessForge.

BlessForge generates this file when a node is registered (POST
/api/admin/nodes, as an admin) and the owner copies it to the node:

    /etc/blessforge-agent/agent.toml     owner root, mode 600

It holds the node's token in the clear -- the agent must present it to the
panel and check it on every request from the panel -- which is why the file
is root-only, and why a leaked one is fixed by re-registering the node
(which mints a new token) rather than by editing it.

Everything except the four identity fields has a default that is right for a
Linux node running Docker.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_PATH = Path(os.environ.get("BLESSFORGE_AGENT_CONFIG",
                                   "/etc/blessforge-agent/agent.toml"))

# The runtime image per Java major. Built from agent/images/; the tag is the
# Java major so the record's `java_major` picks one directly.
DEFAULT_IMAGES = {
    8: "ghcr.io/chargeyxd/blessforge-runtime:java8",
    17: "ghcr.io/chargeyxd/blessforge-runtime:java17",
    21: "ghcr.io/chargeyxd/blessforge-runtime:java21",
    25: "ghcr.io/chargeyxd/blessforge-runtime:java25",
}

# Where the node may download mods from itself (the fetch_many install step):
# the CurseForge and Modrinth CDNs. A CurseForge downloadUrl is on
# edge.forgecdn.net and redirects to mediafilez.forgecdn.net; Modrinth's
# files are on cdn.modrinth.com.
DEFAULT_DOWNLOAD_HOSTS = ("edge.forgecdn.net", "mediafilez.forgecdn.net",
                          "cdn.modrinth.com")
# Where the install step `fetch` (one file: a loader installer or a server
# jar, app/loaders.py) may download from: Mojang, the loaders' own sites.
DEFAULT_LOADER_HOSTS = ("piston-data.mojang.com", "launcher.mojang.com",
                        "meta.fabricmc.net", "maven.fabricmc.net",
                        "maven.minecraftforge.net", "maven.neoforged.net",
                        "fill-data.papermc.io", "api.papermc.io", "api.purpurmc.org")


@dataclass
class AgentConfig:
    # --- identity: written by BlessForge at registration --------------------
    node_id: str
    token_id: str
    token: str
    panel_url: str                       # https://api.<brand>
    panel_public_key: str                # Ed25519, PEM: verifies browser tokens

    # --- where it listens ----------------------------------------------------
    listen_host: str = "0.0.0.0"         # the WireGuard address, in production
    listen_port: int = 8443
    tls_cert: str = ""                   # blank: plain HTTP inside the tunnel
    tls_key: str = ""
    verify_panel_tls: bool = True
    # Mutual TLS (app/nodetls.py), written by the panel at registration: this
    # agent's certificate and key, and the panel's authority. With the last
    # set, a caller without a certificate from that authority -- for use as
    # a client -- is refused before a byte of HTTP is read.
    tls_cert_pem: str = ""
    tls_key_pem: str = ""
    tls_client_ca_pem: str = ""

    # --- where servers live --------------------------------------------------
    servers_root: Path = Path("/srv/blessforge/servers")
    state_dir: Path = Path("/var/lib/blessforge-agent")
    # World backups (agent/worldbackup.py). Blank: <state_dir>/backups. Put it
    # on another disk to survive the one the worlds are on failing.
    backups_root: str = ""

    # --- how they run --------------------------------------------------------
    runtime: str = "docker"              # docker | process (development only)
    docker_host: str = "unix:///var/run/docker.sock"
    images: dict[int, str] = field(default_factory=lambda: dict(DEFAULT_IMAGES))
    container_uid: int = 1000
    container_gid: int = 1000
    pids_limit: int = 512
    game_bind_ip: str = "0.0.0.0"        # the WireGuard side: the edge forwards to it
    game_network: str = "bridge"         # never "host"; see containers.assert_safe
    # The resolvers a SOLD server looks names up through (agent/soldnet.py).
    # Public addresses only: a sold server cannot reach this machine's own
    # resolver or a router on its network, by design.
    sold_dns: list[str] = field(default_factory=lambda: ["1.1.1.1", "9.9.9.9"])
    # Where each sold server's own network takes its addresses: a /29 each.
    # A private range nothing else on this machine or its network uses.
    sold_subnets: str = "10.213.0.0/16"
    tmp_size_mb: int = 256
    stop_timeout: int = 60               # seconds between "stop" and a kill
    # How each server's disk limit is kept (agent/quotas.py): "auto" -- by
    # the kernel where the servers' filesystem has project quotas on, by the
    # watchdog alone where it does not; "kernel" the same, but its absence
    # is an error in the log ("xfs" and "ext4" mean this too); "watchdog";
    # "none".
    disk_quota: str = "auto"
    # Game containers run under BlessForge's seccomp profile (Docker's own,
    # less the calls that move a file out of its disk quota). Off only for a
    # Docker that refuses it; the kernel's disk limits can then be stepped
    # around by a server's own code, and the watchdog still keeps them.
    game_seccomp: bool = True
    # "hard" (the default): each server's memory is a hard limit, swap equal
    # to it. "soft": a reservation and no hard limit, for a self-hosted box
    # whose owner wants Crafty-like behaviour -- a server may take more than
    # its share when the machine has it, and the kernel decides when it does
    # not. Never on a node that hosts anybody else.
    memory_mode: str = "hard"
    # Where the machine's cgroup v2 tree can be read, for the RAM pools'
    # kernel groups (agent/pools.py). Blank: /host/sys/fs/cgroup if it is
    # mounted there (an agent in a container), else /sys/fs/cgroup.
    cgroup_root: str = ""
    # How many servers boot at once (a slot is held from the container start
    # until "Done", an exit, or boot_timeout seconds); the rest wait their
    # turn. And how many installs -- loader installers, the node's own
    # downloads -- run at once, separately, so neither holds up the other.
    max_concurrent_boots: int = 2
    boot_timeout: int = 900
    max_concurrent_installs: int = 2
    # Starting a server that takes the node's committed memory (the sum of
    # its running servers' limits) past its RAM is warned about by the
    # panel and confirmed by a person -- not refused. A node that sells
    # servers can make it a refusal here.
    refuse_overcommit: bool = False
    # Where the agent pings its servers for who is online. Blank: the game
    # address, or -- when that is every address -- this machine, which for
    # an agent in a container (the one-box install) is host.docker.internal,
    # not 127.0.0.1: inside the container 127.0.0.1 is the container itself
    # and every ping was refused.
    ping_host: str = ""

    def ping_target(self) -> str:
        if self.ping_host:
            return self.ping_host
        if self.game_bind_ip and self.game_bind_ip not in ("0.0.0.0", "::"):
            return self.game_bind_ip
        return "host.docker.internal" if os.path.exists("/.dockerenv") else "127.0.0.1"

    # --- the node's own downloads (agent/downloads.py) ---------------------------
    # The only hosts it fetches mods from, redirects included. A panel can
    # name the files but not make the node fetch from anywhere else; a file
    # on any other host is refused, and the panel uploads that one itself.
    download_hosts: list[str] = field(default_factory=lambda: list(DEFAULT_DOWNLOAD_HOSTS))
    loader_hosts: list[str] = field(default_factory=lambda: list(DEFAULT_LOADER_HOSTS))
    download_concurrency: int = 8
    # The download cache (state_dir/cache), by SHA-1 and shared by every
    # server here: the least recently used files go once it is over this.
    download_cache_gb: float = 10

    # --- process runtime: development only -------------------------------------
    # Runs the server as a plain process with no isolation at all. Refused
    # unless explicitly allowed, and never on a node that sells servers.
    allow_unsafe_process_runtime: bool = False
    java_paths: dict[int, str] = field(default_factory=dict)

    def image_for(self, java_major: int | None) -> str:
        major = int(java_major or 21)
        if major in self.images:
            return self.images[major]
        newer = sorted(m for m in self.images if m >= major)
        return self.images[newer[0] if newer else max(self.images)]

    def tls_files(self) -> tuple[str | None, str | None, str | None]:
        """(certificate, key, client authority) as files, for the server:
        the inline PEMs written under state_dir/tls (root only), else the
        paths set by hand."""
        if not self.tls_cert_pem:
            return self.tls_cert or None, self.tls_key or None, None
        folder = self.state_dir / "tls"
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)
        out = []
        for name, pem in (("agent.crt", self.tls_cert_pem), ("agent.key", self.tls_key_pem),
                          ("panel-ca.crt", self.tls_client_ca_pem)):
            if not pem:
                out.append(None)
                continue
            path = folder / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(pem.strip() + "\n")
            out.append(str(path))
        return out[0], out[1], out[2]

    def tls_not_after(self) -> float | None:
        """When this agent's certificate ends (epoch), for the panel to warn."""
        pem = self.tls_cert_pem
        if not pem and self.tls_cert:
            try:
                pem = Path(self.tls_cert).read_text()
            except OSError:
                return None
        if not pem:
            return None
        try:
            from cryptography import x509
            return x509.load_pem_x509_certificate(pem.encode()).not_valid_after_utc.timestamp()
        except Exception:       # noqa: BLE001
            return None

    def backups_dir(self) -> Path:
        return Path(self.backups_root) if self.backups_root else self.state_dir / "backups"

    def server_dir(self, uuid: str) -> Path:
        return self.servers_root / uuid


def load(path: Path | str | None = None) -> AgentConfig:
    p = Path(path or DEFAULT_PATH)
    with open(p, "rb") as fh:
        raw = tomllib.load(fh)
    agent = dict(raw.get("agent") or raw)
    for key in ("servers_root", "state_dir"):
        if key in agent:
            agent[key] = Path(agent[key])
    if "images" in agent:
        agent["images"] = {int(k): v for k, v in agent["images"].items()}
    if "java_paths" in agent:
        agent["java_paths"] = {int(k): v for k, v in agent["java_paths"].items()}
    known = set(AgentConfig.__dataclass_fields__)
    unknown = set(agent) - known
    if unknown:
        raise ValueError(f"unknown settings in {p}: {', '.join(sorted(unknown))}")
    cfg = AgentConfig(**agent)
    if cfg.runtime not in ("docker", "process"):
        raise ValueError(f"runtime must be docker or process, not {cfg.runtime!r}")
    if cfg.disk_quota not in ("auto", "kernel", "xfs", "ext4", "watchdog", "none"):
        raise ValueError("disk_quota must be auto, kernel, watchdog or none, not "
                         f"{cfg.disk_quota!r}")
    if cfg.memory_mode not in ("hard", "soft"):
        raise ValueError(f"memory_mode must be hard or soft, not {cfg.memory_mode!r}")
    for name in ("download_hosts", "loader_hosts"):
        hosts = getattr(cfg, name)
        if not isinstance(hosts, list) or not all(isinstance(h, str) and h for h in hosts):
            raise ValueError(f"{name} must be a list of host names")
    from agent import soldnet
    problem = soldnet.dns_problem(cfg.sold_dns) or soldnet.subnets_problem(cfg.sold_subnets)
    if problem:
        raise ValueError(problem)
    if cfg.game_network == soldnet.NETWORK or cfg.game_network.startswith(
            soldnet.NETWORK + "-"):
        raise ValueError(f"game_network cannot be {soldnet.NETWORK} or a name that starts "
                         "with it: those networks are the agent's own, for sold servers")
    if bool(cfg.tls_cert_pem) != bool(cfg.tls_key_pem):
        raise ValueError("tls_cert_pem and tls_key_pem go together")
    if cfg.tls_client_ca_pem and not (cfg.tls_cert_pem or cfg.tls_cert):
        raise ValueError("tls_client_ca_pem needs this agent's own certificate too")
    if cfg.tls_cert_pem and cfg.tls_cert:
        raise ValueError("set tls_cert_pem or tls_cert, not both")
    if cfg.runtime == "process" and not cfg.allow_unsafe_process_runtime:
        raise ValueError(
            "runtime = \"process\" runs servers with NO isolation and is for "
            "development only. Set allow_unsafe_process_runtime = true to "
            "accept that, and never on a node that hosts anybody else.")
    return cfg
