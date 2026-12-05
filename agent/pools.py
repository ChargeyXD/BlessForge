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

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / FILE
        self.split: dict = {"configured": False}
        # Whether the kernel holds each pool to its ceiling, and if not, why
        # (one plain sentence, shown to the owner in config).
        self.kernel_ok = False
        self.kernel_why = "this node counts memory at each start; its kernel is not "\
                          "holding the pools apart"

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
