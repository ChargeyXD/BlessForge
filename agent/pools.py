"""The machine's side of the RAM pools (the panel's is app/pools.py).

The panel decides the split and refuses what does not fit when a server is
made or enlarged. This is the last check, on the machine that would have to
find the memory, and it sees every start there is: a person's, the agent's
own auto-start after a reboot, a restart after a crash, a queued boot.

What the agent knows:

  * the split, pushed by the panel (`PUT /v1/pools`) and repeated in every
    reconcile, kept in <state_dir>/pools.json so a restart with the panel
    away still holds it. No file, or `configured` false: no split, and
    nothing here refuses anything. A split that cannot be read is not taken:
    the one already held stays in force;
  * each server's pool, from its spec (`pool`), which the panel derives from
    what the server is. Anything else in the spec is ignored for this.

The rule at a start, for the server's own pool:

    the servers of that pool running, booting or queued + this one  <=  the pool

Past it, a sold server is always refused (that cannot happen while the
panel's own sums hold; if it does, something is wrong and stopping is right).
One of the house's may go past the house pool only when a person said so for
this start (`confirm`) AND the kernel is holding the pools apart
(`kernel_ok`): then the squeeze stays inside the house's own group. Without
that the start is refused -- nothing else would keep it out of sold memory.

The kernel's part (cgroup v2 only):

    blessforge.slice/
        blessforge-house.slice/         memory.max = the house pool
        blessforge-commercial.slice/    memory.max = the commercial pool

The agent never writes a cgroup, and never asks for a privileged container
to do it: its rule that no container it makes is privileged has no
exception. The machine's owner sets the groups up once, as root
(deploy/pools/install.sh): two systemd slices, and a root-owned unit that
applies the figures from <state_dir>/pools.env whenever this agent rewrites
that file. What the agent does is

  * write pools.env (four numbers, nothing else);
  * ask Docker to put each server's container under its pool's group
    (`CgroupParent`, one of exactly two names -- containers.assert_safe
    refuses any other), once the groups exist;
  * READ the groups back and believe only that: `kernel_ok` is true while
    both groups hold the split's figures and every running house server is
    inside the house's group. Anything else, and why, is in `kernel_why`.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

HOUSE, COMMERCIAL = "house", "commercial"
POOLS = (HOUSE, COMMERCIAL)
FILE = "pools.json"
# The same split for the root-owned unit on the host that applies it to the
# kernel (deploy/pools/blessforge-pools): `key=digits` lines and nothing else.
ENV_FILE = "pools.env"

# The kernel's groups: two systemd slices. Docker must arrange its cgroups
# through systemd too (its default wherever the machine runs systemd on
# cgroup v2). With Docker's other driver, cgroupfs, two managers would be
# writing the same tree, each undoing the other; that is not used here.
PARENT_SLICE = "blessforge.slice"
SLICES = {HOUSE: "blessforge-house.slice", COMMERCIAL: "blessforge-commercial.slice"}
DRIVER = "systemd"
MIB = 1024 * 1024
# Where the machine's cgroup tree is looked for: the read-only mount an agent
# in a container is given, then the agent's own view (an agent on the host).
CGROUP_ROOTS = ("/host/sys/fs/cgroup", "/sys/fs/cgroup")


def cgroup_parent(pool: str) -> str:
    """What Docker is asked to put a pool's containers under: the slice's
    name (systemd places `a-b.slice` under `a.slice` by itself)."""
    return SLICES[pool]


# Every CgroupParent a container may be given. Nothing else, ever.
ALLOWED_PARENTS = frozenset(SLICES.values())


def ceiling_bytes(mb: int) -> int:
    """A pool's memory.max. Never 0: systemd does not take a limit of 0, and
    1 MB holds nothing either."""
    return max(1, int(mb)) * MIB


def env_text(split: dict) -> str:
    """pools.env for a split. The last line says the file is whole."""
    on = bool(split.get("configured"))
    rows = [("configured", 1 if on else 0),
            ("house_mb", max(1, int(split.get("house_mb") or 0)) if on else 0),
            ("commercial_mb", max(1, int(split.get("commercial_mb") or 0)) if on else 0),
            # No swap for either side once anything is sold: a pool that
            # overflows is squeezed, not paged out over everybody's disk.
            ("no_swap", 1 if on and int(split.get("commercial_mb") or 0) > 0 else 0),
            ("house_cpu_weight", int(split.get("house_cpu_weight") or 100)),
            ("commercial_cpu_weight", int(split.get("commercial_cpu_weight") or 200)),
            ("end", 1)]
    return "".join(f"{k}={v}\n" for k, v in rows)


def find_cgroup_root(configured: str = "") -> Path | None:
    """The machine's cgroup v2 tree as this agent can see it, or None."""
    for candidate in ([configured] if configured else CGROUP_ROOTS):
        root = Path(candidate)
        if (root / "cgroup.controllers").is_file():      # v2 only has this
            return root
    return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii", errors="replace").strip()
    except OSError:
        return None


def read_group(root: Path, pool: str) -> dict | None:
    """One pool's group as the kernel has it now, or None if it is not there."""
    group = root / PARENT_SLICE / SLICES[pool]
    limit = _read(group / "memory.max")
    if limit is None:
        return None
    weight = _read(group / "cpu.weight")
    return {"memory_max": None if limit == "max" else int(limit) if limit.isdigit() else -1,
            "cpu_weight": int(weight) if weight and weight.isdigit() else None,
            "controllers": (_read(group / "cgroup.controllers") or "").split()}


def pool_of(spec: dict) -> str:
    """The pool a server's spec names; the house's unless it says commercial."""
    return COMMERCIAL if str((spec or {}).get("pool") or "") == COMMERCIAL else HOUSE


def clean(split: dict | None) -> dict | None:
    """What the panel sent, reduced to the figures used here: a split, "no
    split" (`configured` false or absent), or None for one that says it is
    a split and cannot be read as one -- which is never guessed at."""
    if not isinstance(split, dict) or not split.get("configured"):
        return {"configured": False}
    try:
        out = {"configured": True,
               "house_mb": int(split["house_mb"]),
               "commercial_mb": int(split["commercial_mb"]),
               "house_cpu_weight": int(split.get("house_cpu_weight") or 100),
               "commercial_cpu_weight": int(split.get("commercial_cpu_weight") or 200)}
    except (KeyError, TypeError, ValueError):
        return None
    if min(v for k, v in out.items() if k != "configured") < 0:
        return None
    return out


class Pools:
    """The split as this node holds it, and whether its kernel enforces it."""

    def __init__(self, state_dir: Path, cgroup_root: str = ""):
        self.path = Path(state_dir) / FILE
        self.env_path = Path(state_dir) / ENV_FILE
        self.split: dict = {"configured": False}
        # Whether the kernel holds each pool to its ceiling, and if not, why
        # (one plain sentence, shown to the owner in config). Only `verify`
        # sets these, from what it reads.
        self.kernel_ok = False
        self.kernel_why = "this node counts memory at each start; its kernel is not "\
                          "holding the pools apart"
        self._cgroup_root_setting = cgroup_root
        # What Docker says about its cgroups ({"driver", "version"}); None
        # until asked, and for a node that does not run servers in Docker.
        self.docker: dict | None = None

    # --- the kernel's groups ---------------------------------------------------------

    def set_docker(self, info: dict | None) -> None:
        self.docker = info if info and info.get("driver") else None

    def _root(self) -> Path | None:
        return find_cgroup_root(self._cgroup_root_setting)

    def _groups(self) -> tuple[dict | None, str]:
        """Both groups as the kernel has them, or None and why they cannot
        be used on this machine."""
        if self.docker is None:
            return None, "this node does not run its servers in Docker"
        if str(self.docker.get("version")) != "2":
            return None, ("this machine uses cgroup v"
                          f"{self.docker.get('version') or '1'}; holding the pools "
                          "apart needs cgroup v2")
        if self.docker["driver"] != DRIVER:
            return None, ("Docker on this machine arranges its cgroups itself (the "
                          f"{self.docker['driver']} driver); holding the pools apart "
                          "needs its systemd driver")
        root = self._root()
        mount = ("the agent cannot see this machine's cgroups: mount /sys/fs/cgroup "
                 f"read-only at {CGROUP_ROOTS[0]} in its container")
        if root is None:
            return None, mount
        found = {pool: read_group(root, pool) for pool in POOLS}
        if any(g is None or "memory" not in g["controllers"] for g in found.values()):
            if str(root) == CGROUP_ROOTS[1] and self._in_container():
                # Its own /sys/fs/cgroup is only its own corner of the tree:
                # the groups could be there and it would not see them.
                return None, (mount + ", and if the pool groups are not set up on the "
                              "machine yet, run deploy/pools/install.sh on it once, as root")
            return None, ("the pool groups are not set up on this machine: run "
                          "deploy/pools/install.sh on it once, as root")
        return found, ""

    @staticmethod
    def _in_container() -> bool:
        return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")

    def groups_exist(self) -> bool:
        """Whether this machine has the two groups at all (whatever they hold)."""
        return self._groups()[0] is not None

    def parent_for(self, pool: str) -> str | None:
        """The CgroupParent for a new container of this pool: its group, once
        the groups exist on this machine (split or no split -- a server
        already in its group needs no restart when a split is set later).
        None: Docker's default, as before pools."""
        return cgroup_parent(pool) if self.groups_exist() else None

    def verify(self, house_parents: list[str] | None = None) -> bool:
        """Read the kernel and decide whether it is holding the pools apart.

        `house_parents`: the CgroupParent of every running house server. One
        outside the house's group (started before the groups existed) is
        outside its ceiling too, so the answer is no until it is restarted.
        """
        self.kernel_ok, self.kernel_why = False, ""
        if not self.configured:
            self.kernel_why = "no split is set on this machine"
            return False
        groups, why = self._groups()
        if groups is None:
            self.kernel_why = why
            return False
        for pool in POOLS:
            want, has = ceiling_bytes(self.size_mb(pool)), groups[pool]["memory_max"]
            # The kernel rounds a limit down to whole pages.
            if has is None or not 0 <= want - has < 65536:
                say = "no limit" if has is None else f"{has // MIB} MB"
                self.kernel_why = (
                    f"the {pool} pool's group holds {say} and the split says "
                    f"{want // MIB} MB. It follows a change within moments; if it "
                    "stays like this for ten minutes, look at `systemctl status "
                    "blessforge-pools` on the machine")
                return False
        want_parent = cgroup_parent(HOUSE)
        outside = sum(1 for p in house_parents or [] if p != want_parent)
        if outside:
            self.kernel_why = (
                f"{outside} of your own servers {'was' if outside == 1 else 'were'} "
                "started before the pool groups existed and "
                f"{'is' if outside == 1 else 'are'} outside them; restart "
                f"{'it' if outside == 1 else 'them'}")
            return False
        self.kernel_ok = True
        return True

    def write_env(self) -> None:
        """pools.env, for the host's unit. Rewritten only when it would
        differ: every write is a reason for that unit to run."""
        text = env_text(self.split)
        if _read(self.env_path) == text.strip():
            return
        try:
            self.env_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.env_path.with_suffix(".env.tmp")
            tmp.write_text(text, encoding="ascii")
            # The host's unit runs as root and reads it; nobody else needs to.
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.env_path)
        except OSError as e:
            log.warning("cannot write %s: %s", self.env_path, e)

    # --- the split -------------------------------------------------------------------

    def load(self) -> None:
        try:
            held = clean(json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            held = {"configured": False}
        except (OSError, ValueError) as e:
            log.warning("cannot read %s: %s", self.path, e)
            held = None
        if held is None:
            # Nothing to go by until the panel says (it does at every
            # reconcile). The panel's own sums still hold meanwhile.
            log.warning("%s does not hold a readable split; none is in force until "
                        "the panel sends it again", self.path)
            held = {"configured": False}
        self.split = held
        self.write_env()

    def set(self, split: dict | None) -> bool:
        """Take the panel's split. True if it changed. One that cannot be
        read changes nothing: what is held stays in force."""
        new = clean(split)
        if new is None:
            log.warning("the panel sent a RAM split that cannot be read; keeping "
                        "the one in force")
            return False
        if new == self.split:
            return False
        self.split = new
        tmp = self.path.with_suffix(".tmp")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(new), encoding="utf-8")
        os.replace(tmp, self.path)
        self.write_env()
        # Until the kernel has been read again, it is not known to hold this.
        self.kernel_ok, self.kernel_why = False, "the split has just changed"
        return True

    @property
    def configured(self) -> bool:
        return bool(self.split.get("configured"))

    def size_mb(self, pool: str) -> int:
        return int(self.split.get(f"{pool}_mb") or 0)

    def verdict(self, pool: str, running_mb: int, server_mb: int,
                confirm: bool = False) -> dict | None:
        """None if this start fits its pool (or there is no split). Otherwise
        what to tell whoever asked, with `allowed` True when a confirmed
        house start may go ahead anyway."""
        if not self.configured:
            return None
        size = self.size_mb(pool)
        if running_mb + server_mb <= size:
            return None
        may_confirm = pool == HOUSE and self.kernel_ok
        return {"pool": pool, "pool_mb": size, "running_mb": int(running_mb),
                "server_mb": int(server_mb), "may_confirm": may_confirm,
                "allowed": bool(may_confirm and confirm)}

    def report(self, running: dict[str, int] | None = None) -> dict:
        """For /v1/system: what the panel shows and decides from."""
        return {"supported": True, **self.split,
                "kernel": self.kernel_ok,
                "kernel_why": None if self.kernel_ok else self.kernel_why,
                "running_mb": running or {p: 0 for p in POOLS}}


def refusal(v: dict) -> str:
    """One sentence for a start the pool does not hold."""
    gb = lambda mb: f"{round(mb / 1024, 1):g} GB"  # noqa: E731
    if v["pool"] == COMMERCIAL:
        return (f"The sold servers running on this machine hold {gb(v['running_mb'])} of "
                f"the {gb(v['pool_mb'])} set aside for them, and this one needs "
                f"{gb(v['server_mb'])}. It was not started.")
    if v["may_confirm"]:
        return (f"Your own servers running on this machine hold {gb(v['running_mb'])} of "
                f"the {gb(v['pool_mb'])} kept for them, and this one needs "
                f"{gb(v['server_mb'])}. It can start anyway: if they all use what they "
                "are allowed, Linux squeezes or stops one of YOUR servers, and sold "
                "servers are not touched.")
    return (f"Your own servers running on this machine hold {gb(v['running_mb'])} of "
            f"the {gb(v['pool_mb'])} kept for them, and this one needs "
            f"{gb(v['server_mb'])}. Stop one first, or give the house pool more in "
            "config. (This machine cannot start past the pool: nothing in its kernel "
            "would keep the overflow out of sold memory.)")
