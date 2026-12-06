"""A sold server's memory is the memory that was bought, and Java lives inside it.

The rule, for every server that draws on the commercial pool:

    the container's limit  ==  the plan's memory, exactly
    the Java heap          ==  the largest that leaves Java room around it

Nothing is added on top. A "4 GB" server holds 4 GB of this machine and not
a megabyte more: that is what the pool counted when the room was given
(agent/pools.py), and it is what the customer was told. The heap is the
part of it the game gets. The rest is Java's own -- metaspace, the JIT's
code cache, thread stacks, the collector's tables, network buffers -- which
sits outside -Xmx and which a JVM cannot run without.

Three things went wrong with only the panel deciding the split:

  * it was decided once, when the server was made, for an empty server. A
    heap that fits a server with no mods does not fit the same server with
    two hundred;
  * nothing held it. The heap is a line in a file in the server's own
    folder; a line that says more than the container holds starts a JVM
    the kernel then kills, with no Java error anywhere;
  * a kill taught nothing. The same heap came back at the next start, to be
    killed the same way.

So this is decided where the container is made, at every start:

  * `fit_heap_mb` is the panel's own sum (app/specs.py
    `heap_for_container_mb`; dev/tools/test_memory.py holds the two equal)
    for the mods in the folder now;
  * `Trims` remembers what a kill proved. Each time the kernel stops a
    sold server for its limit -- or the guard below restarts one just
    before -- its heap gives a step back to the room around it, down to
    half of what was bought. Learned for one size: a server moved to a
    bigger plan starts again from the sum;
  * `fit` writes the answer where the JVM reads it: every -Xmx/-Xms in the
    startup command and in the argument files it names. The last -Xmx on a
    Java command line wins and nothing set from outside can come after it,
    so the flags themselves are corrected rather than overridden;
  * `native_options` bounds what Java may take outside the heap in direct
    buffers, which by default is as much again as the heap.

And the guard, for every server with a hard limit (`Guard`): the sampler
already reads each server's memory every few seconds. What is left before
the limit is watched, and

  * when little is left, the console says so (once, not every five
    seconds), and the panel is told;
  * when almost nothing is left, a sold server is restarted the proper way
    -- the players are told, the world is saved, the server stops and
    starts -- instead of being killed in the middle of a tick with whatever
    it had not yet written. One of the house's is warned and left alone
    unless its owner asks for the same (`limits.memory_guard`).

A kill can still happen: memory taken in one gulp is gone before any
sampler sees it. Then the server is started again by itself, with a heap
one step smaller, and its console says what happened in words a customer
can act on.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import time
from pathlib import Path
from typing import Callable, Iterable

log = logging.getLogger(__name__)

# --- the sum (the same as app/specs.py) ---------------------------------------------

OVERHEAD_MIN_MB = 768
OVERHEAD_SHARE = 0.20
OVERHEAD_PER_MOD_MB = 2.5
OVERHEAD_MODS_MAX_MB = 3072
MIN_HEAP_MB = 512
# The directory whose jars are counted, as the panel counts them (app/heap.py).
MODS_DIR = "mods"


def fit_heap_mb(limit_mb: int, mods: int = 0) -> int:
    """The largest heap, in MB, that fits inside a container of `limit_mb`
    with this many mods: app/specs.py `heap_for_container_mb`, to the MB."""
    limit_mb = int(limit_mb)
    by_mods = min(OVERHEAD_MODS_MAX_MB,
                  int(OVERHEAD_MIN_MB + OVERHEAD_PER_MOD_MB * max(0, int(mods))))
    heap = min(limit_mb - by_mods, int(limit_mb / (1 + OVERHEAD_SHARE)))
    return max(MIN_HEAP_MB, heap // 256 * 256)


def step_mb(limit_mb: int) -> int:
    """What a heap gives back after one kill: a sixteenth of the server,
    between 128 MB and 512 MB, in 64s. Small enough that a 2 GB server is
    not gutted by one bad night; large enough that a big one does not need
    six kills to settle."""
    return max(128, min(512, int(limit_mb) // 16 // 64 * 64))


def floor_mb(limit_mb: int) -> int:
    """The least a heap is ever lowered to: half of the server. Past that
    the split is not what is wrong -- what the server runs needs more
    memory than it has -- and a smaller heap only moves the failure into
    the game."""
    return max(MIN_HEAP_MB, int(limit_mb) // 2 // 64 * 64)


def target_mb(limit_mb: int, mods: int, trim_mb: int = 0) -> int:
    """The heap a sold server starts with: the sum, less what its kills
    have taught, never under the floor."""
    fit = fit_heap_mb(limit_mb, mods)
    return max(min(fit, floor_mb(limit_mb)), fit - max(0, int(trim_mb)))


def at_floor(limit_mb: int, mods: int, trim_mb: int) -> bool:
    """Whether another kill would have nothing left to take."""
    fit = fit_heap_mb(limit_mb, mods)
    return fit - max(0, int(trim_mb)) <= min(fit, floor_mb(limit_mb))


# Java's own floor outside the heap: what a JVM running a game server holds
# in metaspace, compiled code, stacks and the collector before it has
# allocated one direct buffer.
NATIVE_FLOOR_MB = 256
MIN_DIRECT_MB = 128


def native_options(limit_mb: int, heap_mb: int) -> list[str]:
    """Flags that bound what the JVM takes outside its heap.

    Only direct buffers have a ceiling worth setting. Left alone it is the
    heap's size again -- a "4 GB" server may then ask the kernel for 3 GB of
    buffers beside a 3 GB heap. Bounded at the room there really is, a
    runaway becomes a Java error in the server's own log, where its owner
    can read which plugin did it, instead of a kill with no log at all. It
    is never set below what a busy server's network uses, and anything this
    refuses would not have fitted the container anyway.

    Metaspace is deliberately left unbounded: a large pack needs what it
    needs, and a ceiling there turns a server that would have run into one
    that will not start.
    """
    direct = max(MIN_DIRECT_MB, int(limit_mb) - int(heap_mb) - NATIVE_FLOOR_MB)
    return [f"-XX:MaxDirectMemorySize={direct}m"]


# --- the flags ------------------------------------------------------------------------

_UNIT = {"": 1 / (1024 * 1024), "k": 1 / 1024, "m": 1, "g": 1024, "t": 1024 * 1024}
# -Xmx4G, -Xms512m, -XX:MaxHeapSize=4g, -XX:InitialHeapSize=1g: one argument
# each, never split across two.
_HEAP_FLAG = re.compile(
    r"(?<!\S)(-Xmx|-Xms|-XX:MaxHeapSize=|-XX:InitialHeapSize=)(\d+)([kKmMgGtT]?)(?!\S)")
_MAX_FLAGS = ("-Xmx", "-XX:MaxHeapSize=")
# An argument file is a few lines of flags. Anything bigger is not one.
MAX_ARGFILE_BYTES = 256 * 1024
MAX_ARGFILES = 8


def _mb(number: str, unit: str) -> int:
    return int(int(number) * _UNIT[unit.lower()])


def _scan(text: str) -> list[tuple[str, int]]:
    """Every heap flag in a piece of text: (which, MB). Comments skipped."""
    found = []
    for line in text.splitlines():
        for m in _HEAP_FLAG.finditer(line.split("#", 1)[0]):
            found.append((m.group(1), _mb(m.group(2), m.group(3))))
    return found


def _rewrite(text: str, heap_mb: int, pin_min: bool) -> str:
    """`text` with every maximum set to `heap_mb`, and every minimum set to
    it too (`pin_min`: the server ran with the two equal) or held under it.
    Everything else -- other flags, comments, spacing -- byte for byte."""
    def swap(m: re.Match) -> str:
        flag, now = m.group(1), _mb(m.group(2), m.group(3))
        if flag in _MAX_FLAGS:
            new = heap_mb
        else:
            new = heap_mb if pin_min else min(now, heap_mb)
        return m.group(0) if new == now else f"{flag}{new}M"

    out = []
    for line in text.split("\n"):
        code, hash_, comment = line.partition("#")
        out.append(_HEAP_FLAG.sub(swap, code) + hash_ + comment)
    return "\n".join(out)


def argfiles(argv: list[str]) -> list[str]:
    """The argument files a command names (`@user_jvm_args.txt`), as paths
    relative to the server folder. `@@x` is a literal argument, not a file."""
    out = []
    for a in argv[1:]:
        if a.startswith("@") and not a.startswith("@@") and len(a) > 1:
            out.append(a[1:])
    return out[:MAX_ARGFILES]


def is_java(argv: list[str]) -> bool:
    return bool(argv) and os.path.basename(argv[0]).lower() in ("java", "java.exe")


def fit(command: str, heap_mb: int, read: Callable[[str], str | None],
        write: Callable[[str, str], None], own: Iterable[int] = ()) -> dict:
    """Make a startup command start a JVM whose heap fits: `heap_mb`, the
    largest that does -- or the smaller one somebody chose.

    A heap that is set lower than what fits is left alone, unless it is one
    of this agent's `own`: the number it set itself last time (an argument
    file keeps what was written to it), or the number it found there when
    it did (a startup command is corrected for one start and stays as it
    was on record). Then it follows the sum, up as well as down, which is
    how a server moved to a bigger plan gets the bigger heap without
    anybody editing a file. A heap set higher than what fits is always
    brought down to it.

    `read(path)` returns an argument file's text (None if it is not there
    or is not a small text file) and `write(path, text)` replaces it; both
    go through the file jail, so a file that is really a link somewhere
    else is neither read nor written.

    Returns {"command", "heap_mb", "was_mb", "chosen", "changed":
    [where...], "options": [...]}: the command to run, the heap in force,
    the heap it was set to before (None if nothing said), whether the heap
    in force is this agent's choice, where it was corrected, and flags to
    hand the JVM from outside when the command is not a `java` line this
    can edit.
    """
    argv = shlex.split(command or "")
    heap_mb = int(heap_mb)
    texts = {}
    for path in argfiles(argv):
        text = read(path)
        if text is not None and len(text) <= MAX_ARGFILE_BYTES:
            texts[path] = text
    # In the order the JVM reads them: a file's arguments stand where its
    # @name stands. The last maximum is the one in force.
    seen: list[tuple[str, int]] = []
    for a in argv[1:]:
        if a.startswith("@") and a[1:] in texts:
            seen.extend(_scan(texts[a[1:]]))
        else:
            seen.extend(_scan(a))
    maxes = [mb for flag, mb in seen if flag in _MAX_FLAGS]
    mins = [mb for flag, mb in seen if flag not in _MAX_FLAGS]
    was = maxes[-1] if maxes else None
    if was is not None and MIN_HEAP_MB <= was < heap_mb and was not in set(own):
        # Somebody chose less than what fits. It fits; it is theirs.
        return {"command": shlex.join(argv), "heap_mb": was, "was_mb": was,
                "chosen": False, "changed": [], "options": []}
    # Minimum equal to (or over) the maximum is "the whole heap up front",
    # which is how BlessForge writes it; that stays true at the new size.
    pin_min = bool(mins and was is not None and mins[-1] >= was)
    changed: list[str] = []
    options: list[str] = []

    new_argv = [argv[0]] if argv else []
    for a in argv[1:]:
        fixed = _rewrite(a, heap_mb, pin_min) if not a.startswith("@") else a
        if fixed != a:
            changed.append("command")
        new_argv.append(fixed)
    for path, text in texts.items():
        fixed = _rewrite(text, heap_mb, pin_min)
        if fixed != text:
            write(path, fixed)
            changed.append(path)
    if not maxes:
        # No heap is set at all: Java would take a quarter of the container.
        if is_java(new_argv):
            new_argv.insert(1, f"-Xmx{heap_mb}M")
            changed.append("command")
        else:
            # A script: its own flags, if it has any, still win over this.
            options.append(f"-Xmx{heap_mb}M")
    return {"command": shlex.join(new_argv) if new_argv else "", "heap_mb": heap_mb,
            "was_mb": was, "chosen": True, "changed": sorted(set(changed)),
            "options": options}


# --- what a kill taught ---------------------------------------------------------------

FILE = "memory.json"


class Trims:
    """How much each sold server's heap has given back, kept in
    <state_dir>/memory.json so an agent restart does not forget it.

    One entry per server: {"limit_mb", "trim_mb", "kills", "at",
    "auto_mb", "seen_mb"}. The trim is about one size of server: read for
    another limit, it is nothing. `auto_mb` is the heap this agent last
    chose for the server by itself and `seen_mb` the heap its command said
    when it did: that is how it tells a number that is there because
    nobody touched it from one a person typed since (`fit`).
    """

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / FILE
        self.held: dict[str, dict] = {}

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for uuid, entry in raw.items():
            try:
                self.held[str(uuid)] = {"limit_mb": int(entry["limit_mb"]),
                                        "trim_mb": max(0, int(entry["trim_mb"])),
                                        "kills": max(0, int(entry.get("kills") or 0)),
                                        "at": float(entry.get("at") or 0),
                                        "auto_mb": int(entry.get("auto_mb") or 0),
                                        "seen_mb": int(entry.get("seen_mb") or 0)}
            except (KeyError, TypeError, ValueError):
                continue

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.held, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:        # the trim still holds for this run
            log.warning("could not save %s: %s", self.path, e)

    def of(self, uuid: str, limit_mb: int) -> int:
        entry = self.held.get(uuid)
        if not entry or entry["limit_mb"] != int(limit_mb):
            return 0
        return entry["trim_mb"]

    def own(self, uuid: str) -> tuple[int, ...]:
        """The heaps that are in this server's command because this agent,
        not a person, left them there: the one it set last and the one it
        found when it did."""
        entry = self.held.get(uuid) or {}
        return tuple(v for v in (entry.get("auto_mb"), entry.get("seen_mb")) if v)

    def chose(self, uuid: str, limit_mb: int, heap_mb: int, was_mb: int | None = None) -> None:
        """This start's heap is the agent's own choice: remember which, and
        what the command said before."""
        entry = self.held.get(uuid)
        if entry is None or entry["limit_mb"] != int(limit_mb):
            # Another size of server: what the old one's kills taught is
            # about the old one.
            entry = {"limit_mb": int(limit_mb), "trim_mb": 0, "kills": 0, "at": 0.0}
        new = {**entry, "auto_mb": int(heap_mb), "seen_mb": int(was_mb or 0)}
        if new != self.held.get(uuid):
            self.held[uuid] = new
            self._save()

    def theirs(self, uuid: str) -> None:
        """This start's heap is one a person set: no number in the command
        is this agent's any more."""
        entry = self.held.get(uuid)
        if entry and (entry.get("auto_mb") or entry.get("seen_mb")):
            self.held[uuid] = {**entry, "auto_mb": 0, "seen_mb": 0}
            self._save()

    def more(self, uuid: str, limit_mb: int, mods: int) -> tuple[int, int, bool]:
        """One step more for this server, after a kill or a restart by the
        guard. Returns (heap before, heap from now on, whether that is as
        low as it goes). At the floor nothing more is taken."""
        limit_mb = int(limit_mb)
        trim = self.of(uuid, limit_mb)
        before = target_mb(limit_mb, mods, trim)
        entry = self.held.get(uuid)
        kills = (entry["kills"] if entry and entry["limit_mb"] == limit_mb else 0) + 1
        if not at_floor(limit_mb, mods, trim):
            trim += step_mb(limit_mb)
        after = target_mb(limit_mb, mods, trim)
        # Never more than brings it to the floor: the figure kept is what
        # was really taken, so it reads true in a report.
        trim = max(0, fit_heap_mb(limit_mb, mods) - after)
        self.held[uuid] = {"limit_mb": limit_mb, "trim_mb": trim, "kills": kills,
                           "at": time.time(), "auto_mb": (entry or {}).get("auto_mb") or 0,
                           "seen_mb": (entry or {}).get("seen_mb") or 0}
        self._save()
        return before, after, at_floor(limit_mb, mods, trim)

    def forget(self, uuid: str) -> None:
        if self.held.pop(uuid, None) is not None:
            self._save()


# --- the guard -------------------------------------------------------------------------

RESTART, WARN, OFF = "restart", "warn", "off"
# Readings in a row (the sampler's, every few seconds) before anything is
# said or done: one reading is a spike, three are a level.
WARN_READINGS = 3
ACT_READINGS = 2
# A warning is news once. Said again only if it is still true this much later.
WARN_EVERY = 1800
# A server that is this close to its limit this soon after starting is not
# helped by a restart: the kernel's verdict, and the smaller heap that
# follows it, is. And never twice within this long: a restart that did not
# help is not tried again at once.
MIN_UP = 180
ACT_EVERY = 900


def guard_mode(spec: dict, sold: bool) -> str:
    """What the guard does for this server: its own setting if it has one
    (`limits.memory_guard`), otherwise restart for a sold server and a
    warning for one of the house's."""
    value = str((spec.get("limits") or {}).get("memory_guard") or "").strip().lower()
    if value in (RESTART, WARN, OFF):
        return value
    return RESTART if sold else WARN


def warn_below_mb(limit_mb: int) -> int:
    """Less than this left: say so. 3% of the server, at least 96 MB."""
    return max(96, int(limit_mb) * 3 // 100)


def act_below_mb(limit_mb: int) -> int:
    """Less than this left: the kernel is one allocation away. 1.5% of the
    server, at least 48 MB."""
    return max(48, int(limit_mb) * 3 // 200)


class Guard:
    """One server's readings, and what they add up to.

    `read(left_mb, ...)` is called with each sample and answers "warn",
    "restart" or None. It only counts; the supervisor does what it says.
    """

    def __init__(self):
        self.low = 0            # readings in a row under the warning line
        self.critical = 0       # readings in a row under the acting line
        self.warned_at = 0.0
        self.acted_at = 0.0
        self.left_mb: int | None = None

    def reset(self) -> None:
        self.low = self.critical = 0
        self.left_mb = None

    def read(self, left_mb: int, limit_mb: int, *, mode: str, up_for: float,
             settled: bool, now: float | None = None) -> str | None:
        now = time.time() if now is None else now
        self.left_mb = int(left_mb)
        if mode == OFF:
            self.low = self.critical = 0
            return None
        self.low = self.low + 1 if left_mb < warn_below_mb(limit_mb) else 0
        self.critical = self.critical + 1 if left_mb < act_below_mb(limit_mb) else 0
        if (mode == RESTART and settled and self.critical >= ACT_READINGS
                and up_for >= MIN_UP and now - self.acted_at >= ACT_EVERY):
            self.acted_at = now
            self.warned_at = now        # the restart's own line says it
            self.low = self.critical = 0
            return RESTART
        if self.low >= WARN_READINGS and now - self.warned_at >= WARN_EVERY:
            self.warned_at = now
            return WARN
        return None
