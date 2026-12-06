#!/usr/bin/env python3
"""The one part of the RAM pools that runs as root: deploy/pools.

`blessforge-pools` is run by systemd, as root, on a file the node agent
writes. The agent runs as an ordinary user and holds the Docker socket; this
script must not turn "can write that file" into anything more than "can say
how large the two ceilings are". So every way the file can be wrong is tried
here, with a stand-in for systemctl that only writes down what it was asked:
a refused file must reach it with nothing, and must never be echoed.

Also here: what a right file becomes (the agent's own writer feeds it, so the
two cannot drift apart), that nothing is set twice, and what the installer
would put on a machine (`install.sh --show`, which changes nothing).

The real thing -- systemd, the kernel, containers that eat memory -- is the
"RAM pools, live" job in .github/workflows/tests.yml (dev/tools/live_pools.py).

Offline. No network, no Docker, no root.

    python3 dev/tools/test_pool_units.py
"""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agent import pools as P  # noqa: E402

SCRIPT = ROOT / "deploy" / "pools" / "blessforge-pools"
INSTALL = ROOT / "deploy" / "pools" / "install.sh"
TMP = pathlib.Path(tempfile.mkdtemp(prefix="bf-poolunits-"))
MIB = 1048576

out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}"
          + (f"  — {extra}" if extra and not cond else ""))


def section(title):
    print(f"\n== {title}")


if os.name == "nt" or not shutil.which("sh"):
    print("skipped: these are shell scripts for a Linux host, and there is no sh here")
    print("\n0/0 checks passed")
    sys.exit(0)

# --- a systemctl that only takes notes ----------------------------------------------------
CALLS = TMP / "calls.log"
FAKE = TMP / "systemctl"
FAKE.write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> {CALLS}
# The agent changing its mind while the script is at work: once ...
if [ "$1" = set-property ] && [ -e {TMP}/next.env ]; then
    mv {TMP}/next.env {TMP}/state/pools.env
fi
# ... or every time it looks.
if [ "$1" = start ] && [ -e {TMP}/churn ]; then
    n=$(($(cat {TMP}/churn) + 1))
    echo "$n" > {TMP}/churn
    printf 'configured=1\\nhouse_mb=%s\\ncommercial_mb=4096\\nno_swap=1\\nhouse_cpu_weight=100\\ncommercial_cpu_weight=200\\nend=1\\n' "$n" > {TMP}/state/pools.env
fi
[ -e {TMP}/systemctl-fails ] && [ "$1" = set-property ] && exit 1
exit 0
""")
FAKE.chmod(0o755)
CANARY = TMP / "canary"
SHELLS = [s for s in ("sh", "bash", "dash", "busybox") if shutil.which(s)]


def cgroups(name, house=None, commercial=None, swap="0", weights=(100, 200)):
    """A folder shaped like the machine's cgroup tree. A figure of None: that
    group is not there."""
    root = TMP / "cg" / name
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    for pool, value, weight in (("house", house, weights[0]),
                                ("commercial", commercial, weights[1])):
        if value is None:
            continue
        group = root / "blessforge.slice" / f"blessforge-{pool}.slice"
        group.mkdir(parents=True)
        (group / "memory.max").write_text(f"{value}\n")
        (group / "cpu.weight").write_text(f"{weight}\n")
        (group / "memory.current").write_text("0\n")
        if swap is not None:
            (group / "memory.swap.max").write_text(f"{swap}\n")
    return root


def apply(content, shell="sh", tree=None, target=None):
    """Run `blessforge-pools apply` on a file holding `content` (bytes or
    text; None: no file). Returns (exit status, what it said, what reached
    systemctl)."""
    path = TMP / "state" / "pools.env"
    shutil.rmtree(path.parent, ignore_errors=True)
    path.parent.mkdir(parents=True)
    if target is not None:
        path.symlink_to(target)
    elif content is not None:
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    CALLS.unlink(missing_ok=True)
    argv = ["busybox", "sh"] if shell == "busybox" else [shell]
    r = subprocess.run(
        [*argv, str(SCRIPT), "apply", str(path)], capture_output=True, text=True,
        timeout=30, cwd=TMP,
        env={"PATH": os.environ["PATH"], "BLESSFORGE_SYSTEMCTL": str(FAKE),
             "BLESSFORGE_CGROUP_ROOT": str(tree or TMP / "cg" / "none")})
    calls = CALLS.read_text().splitlines() if CALLS.exists() else []
    return r.returncode, r.stdout + r.stderr, calls


SPLIT = {"configured": True, "house_mb": 3072, "commercial_mb": 4096,
         "house_cpu_weight": 100, "commercial_cpu_weight": 200}
GOOD = P.env_text(SPLIT)
START = "start blessforge-house.slice blessforge-commercial.slice"

# ------------------------------------------------------------------------------------------
section("1. a right file becomes two ceilings, and nothing else")
for shell in SHELLS:
    code, said, calls = apply(GOOD, shell)
    check(f"[{shell}] the agent's own file sets both slices to the split, to the byte",
          code == 0 and calls == [
              START,
              f"set-property blessforge-house.slice MemoryMax={P.ceiling_bytes(3072)} "
              "MemorySwapMax=0 CPUWeight=100",
              f"set-property blessforge-commercial.slice MemoryMax={P.ceiling_bytes(4096)} "
              "MemorySwapMax=0 CPUWeight=200"], f"{code} {said} {calls}")
code, said, calls = apply(P.env_text({"configured": False}))
check("no split takes both ceilings off (it does not set ceilings of zero)",
      code == 0 and calls[1:] == [
          "set-property blessforge-house.slice MemoryMax=infinity MemorySwapMax=infinity "
          "CPUWeight=100",
          "set-property blessforge-commercial.slice MemoryMax=infinity "
          "MemorySwapMax=infinity CPUWeight=200"], calls)
code, said, calls = apply(P.env_text({**SPLIT, "house_mb": 0}))
check("a pool of nothing is a 1 MB ceiling, the same figure the agent reads back for",
      code == 0 and f"MemoryMax={P.ceiling_bytes(0)} " in calls[1] and P.ceiling_bytes(0) == MIB,
      calls)
code, said, calls = apply(P.env_text({**SPLIT, "commercial_mb": 0}))
check("with nothing sold, swap is left alone",
      code == 0 and "MemorySwapMax=infinity" in calls[1]
      and f"MemoryMax={MIB} MemorySwapMax=infinity" in calls[2], calls)
code, said, calls = apply(P.env_text({**SPLIT, "commercial_cpu_weight": 350}))
check("the commercial side's share of a busy CPU follows the split",
      code == 0 and calls[2].endswith("CPUWeight=350") and calls[1].endswith("CPUWeight=100"))
code, said, calls = apply(None)
check("no file changes nothing and is not an error (a disk not mounted yet must not "
      "take the ceilings off)", code == 0 and calls == [] and "nothing was changed" in said,
      f"{code} {calls}")

# ------------------------------------------------------------------------------------------
section("2. what the kernel already holds is not set again")
held = cgroups("held", 3072 * MIB, 4096 * MIB)
code, said, calls = apply(GOOD, tree=held)
check("both groups already right: systemd is asked for nothing but that they exist",
      code == 0 and calls == [START], calls)
code, said, calls = apply(GOOD, tree=cgroups("one", 2048 * MIB, 4096 * MIB))
check("one of them wrong: that one is set, the other left alone",
      code == 0 and len(calls) == 2 and "blessforge-house.slice MemoryMax=3221225472"
      in calls[1], calls)
code, said, calls = apply(GOOD, tree=cgroups("max", "max", "max", swap="max"))
check("ceilings off in the kernel while the split is on: both are set",
      code == 0 and len(calls) == 3, calls)
code, said, calls = apply(GOOD, tree=cgroups("swapon", 3072 * MIB, 4096 * MIB, swap="max"))
check("swap still allowed where the split forbids it: set", code == 0 and len(calls) == 3)
code, said, calls = apply(GOOD, tree=cgroups("noswap", 3072 * MIB, 4096 * MIB, swap=None))
check("a kernel that does not account swap has nothing to compare: not set again",
      code == 0 and calls == [START], calls)
code, said, calls = apply(GOOD, tree=cgroups("weight", 3072 * MIB, 4096 * MIB,
                                             weights=(100, 100)))
check("a CPU weight that drifted is put back", code == 0 and len(calls) == 2
      and "blessforge-commercial.slice" in calls[1], calls)
code, said, calls = apply(P.env_text({"configured": False}),
                          tree=cgroups("off", "max", "max", swap="max"))
check("no split, and no ceilings in the kernel: nothing to do",
      code == 0 and calls == [START], calls)

# systemd does not start the unit again for a change that lands while it runs.
(TMP / "next.env").write_text(P.env_text({**SPLIT, "house_mb": 2048}))
code, said, calls = apply(GOOD)
check("a change that lands while it is at work is not lost: it looks again and applies "
      "what the file says now",
      code == 0 and len(calls) == 6 and "MemoryMax=3221225472" in calls[1]
      and calls[3] == START and "blessforge-house.slice MemoryMax=2147483648" in calls[4],
      f"{code} {said} {calls}")
(TMP / "churn").write_text("100")
code, said, calls = apply(GOOD)
(TMP / "churn").unlink()
check("a file that never stops changing does not keep it going round for ever",
      code == 0 and calls.count(START) == 3 and "keeps changing" in said,
      f"{code} {said} {calls}")

# ------------------------------------------------------------------------------------------
section("3. a file that is not exactly what the agent writes changes nothing")
SECRET = "root:$6$verysecret$hash:19000:0:99999:7:::"
lines = GOOD.splitlines()


def without(key):
    return "\n".join(ln for ln in lines if not ln.startswith(key + "=")) + "\n"


def with_(key, value):
    return "\n".join(f"{key}={value}" if ln.startswith(key + "=") else ln
                     for ln in lines) + "\n"


BAD = {
    "cut short (no `end=1`)": without("end"),
    "half written": GOOD[: len(GOOD) // 2],
    "empty": "",
    "something after the end": GOOD + "house_mb=1\n",
    "end is not 1": with_("end", "0"),
    "a name it does not know": GOOD.replace("end=1", "memory_high=5\nend=1"),
    "a name twice": GOOD.replace("end=1", "house_mb=1\nend=1"),
    "a missing figure": without("commercial_mb"),
    "a command where a number goes": with_("house_mb", f"$(touch {CANARY})"),
    "backticks": with_("house_mb", f"`touch {CANARY}`"),
    "a second command": with_("house_mb", f"1; touch {CANARY}"),
    "a value that is an option": with_("house_mb", "--runtime"),
    "a negative": with_("house_mb", "-5"),
    "hex": with_("house_mb", "0x10"),
    "a leading zero (octal to a shell)": with_("house_mb", "0100"),
    "a decimal point": with_("house_mb", "10.5"),
    "ten digits": with_("house_mb", "1234567890"),
    "more memory than exists": with_("house_mb", "16777217"),
    "a CPU weight of 0": with_("house_cpu_weight", "0"),
    "a CPU weight past systemd's range": with_("commercial_cpu_weight", "10001"),
    "configured=2": with_("configured", "2"),
    "no_swap=7": with_("no_swap", "7"),
    "a blank line": GOOD.replace("no_swap", "\nno_swap"),
    "spaces around the equals sign": with_("house_mb", " 5").replace("house_mb=", "house_mb ="),
    "a trailing space": with_("house_mb", "5 "),
    "Windows line ends": GOOD.replace("\n", "\r\n"),
    "a line with no equals sign": GOOD.replace("end=1", "end"),
    "an empty value": with_("house_mb", ""),
    "a property smuggled into a value": with_("house_mb", "5 MemoryMax=infinity"),
    "a slice smuggled into a name": GOOD.replace("house_mb=", "docker.service house_mb="),
    "longer than it can be": GOOD.replace("end=1\n", "") + "house_mb=1\n" * 60 + "end=1\n",
    "bytes that are not text": b"\x00\xff\xfe" + GOOD.encode(),
    "a NUL inside a number": GOOD.encode().replace(b"3072", b"30\x0072"),
    "somebody else's file": SECRET + "\n",
}
for shell in SHELLS:
    wrong = []
    for name, content in BAD.items():
        code, said, calls = apply(content, shell)
        echoed = any(piece in said for piece in ("touch", "verysecret", "smuggled",
                                                 "docker.service", "--runtime", "1234567890"))
        if code == 0 or calls or echoed or "nothing was changed" not in said:
            wrong.append(f"{name}: exit {code}, calls {calls}, said {said!r}")
    check(f"[{shell}] {len(BAD)} wrong files: each is refused, nothing reaches systemd, "
          "and what was in the file is never printed", not wrong, " | ".join(wrong))
check("...and nothing written in one of them was ever run", not CANARY.exists())

secret = TMP / "shadow"
secret.write_text(SECRET + "\n")
code, said, calls = apply(None, target=secret)
check("a link in the file's place is refused without being followed or quoted",
      code == 1 and calls == [] and "verysecret" not in said and "link" in said, said)
real = TMP / "real.env"
real.write_text(GOOD)
code, said, calls = apply(None, target=real)
check("...even a link to a file that would be right", code == 1 and calls == [], said)
code, said, calls = apply(None, target=TMP / "nowhere")
check("...and a link to nothing", code == 1 and calls == [], said)
path = TMP / "state" / "pools.env"
shutil.rmtree(path.parent, ignore_errors=True)
path.mkdir(parents=True)
CALLS.unlink(missing_ok=True)
r = subprocess.run(["sh", str(SCRIPT), "apply", str(path)], capture_output=True, text=True,
                   env={"PATH": os.environ["PATH"], "BLESSFORGE_SYSTEMCTL": str(FAKE)})
check("a folder in the file's place is refused", r.returncode == 1 and not CALLS.exists())

(TMP / "systemctl-fails").write_text("")
code, said, calls = apply(GOOD)
(TMP / "systemctl-fails").unlink()
check("systemd refusing a ceiling is a failure, said plainly (the unit then shows failed)",
      code == 1 and "did not take the ceiling" in said, said)
for argv in ([], ["apply"], ["apply", "a", "b"], ["source", "x"], ["--help"]):
    r = subprocess.run(["sh", str(SCRIPT), *argv], capture_output=True, text=True,
                       env={"PATH": os.environ["PATH"], "BLESSFORGE_SYSTEMCTL": str(FAKE)})
    if r.returncode != 1 or "usage" not in r.stderr:
        check(f"called wrongly ({argv}) it says how it is called", False, r.stderr)
        break
else:
    check("called wrongly, it says how it is called and does nothing", True)
r = subprocess.run(["sh", str(SCRIPT), "show"], capture_output=True, text=True,
                   env={"PATH": os.environ["PATH"], "BLESSFORGE_CGROUP_ROOT": str(held)})
check("`show` prints what the kernel holds for each group",
      r.returncode == 0 and f"blessforge-house.slice  memory.max={3072 * MIB}" in r.stdout
      and "blessforge-commercial.slice" in r.stdout, r.stdout)

text = SCRIPT.read_text()
code_lines = [ln.split("#")[0] for ln in text.splitlines() if not ln.lstrip().startswith("#")]
check("the script never evaluates, sources or executes anything it read",
      not any(word in ln.split() for ln in code_lines
              for word in ("eval", "source", ".", "exec", "sh", "bash", "xargs"))
      and '$(cat "$file")' not in text)

# ------------------------------------------------------------------------------------------
section("4. the script, the installer and the agent name the same things")
check("the two slices and their parent are spelled as the agent spells them",
      f"HOUSE={P.SLICES['house']}\n" in text and f"COMMERCIAL={P.SLICES['commercial']}\n" in text
      and f"PARENT={P.PARENT_SLICE}\n" in text)
check("the agent asks Docker for exactly those two names, and reads them under the parent",
      P.ALLOWED_PARENTS == set(P.SLICES.values())
      and all(s.startswith(P.PARENT_SLICE.removesuffix(".slice") + "-")
              for s in P.SLICES.values()))
compose = (ROOT / "docker-compose.yml").read_text()
check("the bundled agent is given the machine's cgroups to read, and only to read",
      f"- /sys/fs/cgroup:{P.CGROUP_ROOTS[0]}:ro" in compose
      and P.CGROUP_ROOTS == ("/host/sys/fs/cgroup", "/sys/fs/cgroup"))


def show(*args):
    return subprocess.run(["sh", str(INSTALL), "--show", *args], capture_output=True,
                          text=True, timeout=30, cwd=TMP,
                          env={"PATH": os.environ["PATH"]})


r = show("--state", "/srv/bf/agent/")
printed = r.stdout
check("`install.sh --show` prints everything it would install, and needs no root for it",
      r.returncode == 0 and text in printed
      and all(f"/etc/systemd/system/{u}" in printed for u in (
          "blessforge-house.slice", "blessforge-commercial.slice",
          "blessforge-pools.service", "blessforge-pools.path", "blessforge-pools.timer")),
      r.stderr)
check("the units watch and read the agent's file, at the folder given (and nowhere else)",
      f"PathChanged=/srv/bf/agent/{P.ENV_FILE}\n" in printed
      and printed.count(f"/srv/bf/agent/{P.ENV_FILE}") == 2
      and f"ExecStart=/usr/local/sbin/blessforge-pools apply /srv/bf/agent/{P.ENV_FILE}\n"
      in printed and "RequiresMountsFor=/srv/bf/agent\n" in printed, printed[-1500:])
check("the unit that runs as root is locked down: no new privileges, the system read-only, "
      "no network, no devices",
      all(f"{k}\n" in printed for k in (
          "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=read-only",
          "PrivateNetwork=yes", "PrivateDevices=yes", "PrivateTmp=yes", "Type=oneshot")))
check("a burst of changes cannot switch the watch off: the unit has no start limit of "
      "its own (systemd's default refuses the sixth start in ten seconds, for good)",
      "StartLimitIntervalSec=0\n" in printed and "PathModified" not in printed)
check("with no --state it is the standard install's folder",
      "apply /DATA/AppData/blessforge/agent/pools.env" in show().stdout)
bad_states = ["relative/path", "/", "/srv/bf agent", "/srv/bf;reboot", "/srv/$(id)",
              "/srv/`id`", "/srv/100%", "/srv/../etc", "/srv//agent", "/srv/./agent",
              "/srv/agent\nExecStartPre=/bin/true", "/srv/a'b", '/srv/a"b', "/srv/a\\b",
              "/srv/a*b", "/srv/..", "-state", "/tmp/agent", "/var/tmp/x/agent", "/tmp"]
kept = [s for s in bad_states if show("--state", s).returncode == 0]
check("a folder that could mean something else inside a unit file is refused: spaces, "
      "quotes, %, $, ;, a new line, `..` -- and one under /tmp, which the unit cannot see",
      not kept, repr(kept))
kept = [s for s in bad_states if show(f"--state={s}").returncode == 0]
check("...written as --state=DIR too", not kept, repr(kept))
check("an option it does not know stops it", show("--force").returncode == 1)
install_text = INSTALL.read_text()
check("the installer checks for root, systemd, cgroup v2 and Docker's driver before it "
      "writes anything",
      install_text.index("need_root\ncheck_state") < install_text.index("install -d")
      and install_text.index("cgroup.controllers") < install_text.index("install -d")
      and install_text.index("CgroupDriver") < install_text.index("install -d"))
if os.geteuid() != 0:
    for args in (["--state", str(ROOT)], ["--remove"]):
        r = subprocess.run(["sh", str(INSTALL), *args], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"]})
        if r.returncode != 1 or "sudo" not in r.stderr:
            check(f"without root, install.sh {args[0]} changes nothing", False, r.stderr)
            break
    else:
        check("without root it changes nothing and says to use sudo", True)

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{sum(out)}/{len(out)} checks passed")
sys.exit(0 if all(out) else 1)
