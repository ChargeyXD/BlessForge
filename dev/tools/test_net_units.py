#!/usr/bin/env python3
"""The one part of the closed network that runs as root: deploy/net.

`blessforge-net` is run by systemd, as root, every minute. Unlike the pools'
script it reads nothing: no file, no argument beyond one of three words, and
nothing from the agent. So what is tried here is that it stays that way, and
that the table it loads is the one the agent's check from inside expects:

  * the rules are a fixed text: about the sold networks' bridges only (the
    prefix the agent names), with the two reserved addresses the check
    tries, every private range shut, and the limits on what a server sends;
  * with a stand-in for `nft` that only writes down what it was fed: one
    load of the main table, replaced whole; a kernel without bridge
    filtering is not a failure; a failed load is, loudly;
  * anything but one known word is refused before anything runs;
  * what the installer would put on a machine (`install.sh --show`, which
    changes nothing), and that its unit can do no more than load a table.

Where this machine has nftables and may use it (root, or a CI runner's
kernel), the rules are also given to the real `nft --check`.

The real thing -- the kernel dropping a container's packets -- is the "Sold
servers, live" job in .github/workflows/tests.yml (dev/tools/live_soldnet.py).

Offline. No network, no Docker, no root.

    python3 dev/tools/test_net_units.py
"""
import ipaddress
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agent import soldnet as N  # noqa: E402

SCRIPT = ROOT / "deploy" / "net" / "blessforge-net"
INSTALL = ROOT / "deploy" / "net" / "install.sh"
TMP = pathlib.Path(tempfile.mkdtemp(prefix="bf-netunits-"))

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

text = SCRIPT.read_text()
SHELLS = [s for s in ("sh", "bash", "dash", "busybox") if shutil.which(s)]

# --- an nft that only takes notes -------------------------------------------------------------
CALLS = TMP / "calls.log"
FED = TMP / "fed"
FED.mkdir()
FAKE = TMP / "nft"
FAKE.write_text(f"""#!/bin/sh
n=$(($(cat {TMP}/n 2>/dev/null || echo 0) + 1))
echo "$n" > {TMP}/n
printf '%s\\n' "$*" >> {CALLS}
if [ "$1" = -f ]; then
    cat > {FED}/$n
    grep -q '^table bridge' {FED}/$n && [ -e {TMP}/no-bridge ] && exit 1
    grep -q '^table inet' {FED}/$n && [ -e {TMP}/no-inet ] && exit 1
    exit 0
fi
if [ "$1" = list ]; then
    [ -e {TMP}/loaded-$3 ] || exit 1
    echo "table $3 $4 {{ }}"
    exit 0
fi
exit 0
""")
FAKE.chmod(0o755)


def run(*args, shell="sh", runtime=None, nft=FAKE):
    for f in (CALLS, TMP / "n"):
        f.unlink(missing_ok=True)
    for f in FED.iterdir():
        f.unlink()
    argv = [shell, "sh", str(SCRIPT), *args] if shell == "busybox" else [shell, str(SCRIPT),
                                                                         *args]
    env = {"PATH": os.environ["PATH"], "BLESSFORGE_NFT": str(nft)}
    if runtime is not None:
        env["RUNTIME_DIRECTORY"] = str(runtime)
    r = subprocess.run(argv, capture_output=True, text=True, timeout=30, cwd=TMP, env=env)
    calls = CALLS.read_text().splitlines() if CALLS.exists() else []
    fed = [f.read_text() for f in sorted(FED.iterdir(), key=lambda p: int(p.name))]
    return r, calls, fed


def flag(name, on=True):
    path = TMP / name
    path.touch() if on else path.unlink(missing_ok=True)


# ------------------------------------------------------------------------------------------
section("1. the rules")
r, calls, fed = run("rules")
rules = r.stdout
inet = rules.split("table bridge blessforge_sold\n")[0]
bridge = rules[len(inet):]
check("`rules` prints the text and loads nothing", r.returncode == 0 and not calls
      and "table inet blessforge_sold {" in inet and "table bridge blessforge_sold {" in bridge)
ANY = N.PREFIX + "*"
check("the table, the bridges and the two reserved addresses are the agent's own: every "
      "sold network's bridge, the check's included, is named with the prefix the table "
      "matches", N.TABLE == "blessforge_sold" and f"table inet {N.TABLE} {{" in inet
      and f'iifname != "{ANY}" return' in inet
      and f"ip daddr {N.CANARY} tcp dport {N.PORT} reject with tcp reset" in inet
      and f'ibrname "{ANY}" drop' in bridge and N.BRIDGE.startswith(N.PREFIX)
      and N.server_bridge("22222222-0000-0000-0000-00000000000a").startswith(N.PREFIX)
      and len(N.server_bridge("22222222-0000-0000-0000-00000000000a")) <= 15)
chains = dict(re.findall(r"chain (\w+) \{\n(.*?)\n    \}", inet, re.S))
check("two chains, forward and input, and nothing is ever said about traffic going out "
      "of the machine itself", set(chains) == {"forward", "input"}
      and "hook output" not in rules and "hook prerouting" not in rules
      and "hook postrouting" not in rules, sorted(chains))


def body(name):
    return [ln.strip() for ln in chains[name].splitlines() if ln.strip()]


fwd, inp = body("forward"), body("input")
check("each chain lets everything through that did not come from the sold servers' "
      "bridge, as its first rule: nothing else on the machine is touched",
      fwd[1] == f'iifname != "{ANY}" return' and inp[1] == f'iifname != "{ANY}" return'
      and "policy accept" in fwd[0] and "policy accept" in inp[0]
      and all(ANY in ln or "iifname" not in ln for ln in fwd + inp), (fwd[:2], inp[:2]))
check("no rule accepts anything but answers to connections that came in from outside: "
      "the rest only drop, or refuse the one reserved address",
      [ln for ln in fwd[2:] + inp[2:] if "accept" in ln]
      == ["ct state established,related accept"] * 2
      and all(ln.endswith(("drop", "accept", "reject with tcp reset",
                           "reject with icmpx type admin-prohibited"))
              for ln in fwd[2:] + inp[2:]),
      fwd[2:] + inp[2:])
NEW = ("ct direction original ct state new update @opened4 { ip saddr limit rate over "
       "25/second burst 100 packets } reject with icmpx type admin-prohibited")
SENT = ("ct direction original update @sent4 { ip saddr limit rate over 5 mbytes/second "
        "burst 25 mbytes } drop")
check("what a sold server starts itself is limited, per server: new connections (refused "
      "at once past it) and what it sends on them; answers to its players are not counted, "
      "and the limit comes before anything is let through",
      fwd[2:4] == [NEW, SENT] and fwd[4] == "ct state established,related accept"
      and re.search(r"set opened4 \{[^}]*flags dynamic,timeout", inet)
      and re.search(r"set sent4 \{[^}]*flags dynamic,timeout", inet), fwd[2:5])
check("towards the machine itself, on any of its addresses: nothing new at all",
      inp[2:] == ["ct state established,related accept", "drop"], inp)
order = {ln: i for i, ln in enumerate(fwd)}
check("the reserved address is refused before the rule that would otherwise drop it "
      "with every other reserved address",
      order[f"ip daddr {N.CANARY} tcp dport {N.PORT} reject with tcp reset"]
      < order["ip daddr @closed4 drop"])
check("never another container: not on its own bridge, not on Docker's default, not on "
      "a network somebody made",
      all(ln in order for ln in (f'oifname "{ANY}" drop', 'oifname "docker0" drop',
                                 'oifname "br-*" drop')))
check("no IPv6, and no port 25 anywhere",
      "meta nfproto ipv6 drop" in order and "tcp dport 25 drop" in order)
elements = re.search(r"elements = \{(.*?)\}", inet, re.S).group(1)
closed = [ipaddress.ip_network(x.strip()) for x in elements.split(",")]
must = ["10.1.2.3", "172.16.0.1", "172.17.0.1", "172.31.255.254", "192.168.1.1",
        "192.168.1.50", "169.254.169.254", "100.64.0.1", "127.0.0.1", "0.0.0.0",
        "224.0.0.251", "239.255.255.250", "255.255.255.255", "240.0.0.1", "198.18.0.1",
        N.CONTROL, "198.51.100.7", "203.0.113.7", "192.0.0.1"]
missed = [a for a in must if not any(ipaddress.ip_address(a) in net for net in closed)]
check("shut: every private range (a home network, Docker's own, a VPN), link-local (a "
      "cloud's metadata address), shared, loopback, multicast, broadcast and reserved",
      not missed, missed)
open_ = ["1.1.1.1", "9.9.9.9", "8.8.8.8", "172.15.255.255", "172.32.0.1", "192.167.1.1",
         "192.169.1.1", "100.63.255.255", "100.128.0.1", "11.0.0.1", "169.253.1.1",
         "223.255.255.254", "198.17.255.255", "198.20.0.1"]
shut = [a for a in open_ if any(ipaddress.ip_address(a) in net for net in closed)]
check("open: the internet, to the edge of each of those ranges and no further", not shut, shut)
check("the agent's default resolvers are outside all of it",
      not any(ipaddress.ip_address(a) in net for a in ("1.1.1.1", "9.9.9.9") for net in closed))
check("the neighbour of the refused address is simply dropped: the pair is what the "
      "agent's check tells the table by",
      any(ipaddress.ip_address(N.CONTROL) in net for net in closed)
      and N.CONTROL not in inet.replace("192.0.2.0/24", ""))
check("each table is replaced whole, in one transaction: declared, deleted and written "
      "again in the same load",
      inet.startswith(f"table inet {N.TABLE}\ndelete table inet {N.TABLE}\n")
      and bridge.startswith(f"table bridge {N.TABLE}\ndelete table bridge {N.TABLE}\n")
      and "flush ruleset" not in rules)

# ------------------------------------------------------------------------------------------
section("2. apply, show, remove")
for shell in SHELLS:
    r, calls, fed = run("apply", shell=shell, runtime=TMP)
    check(f"[{shell}] apply: the main table in one load, then the bridge table, from the "
          "script's own text and nothing else",
          r.returncode == 0 and calls == ["-f -", "-f -"] and fed == [inet, bridge]
          and r.stderr == "", (r.returncode, calls, r.stderr))
flag("no-bridge")
note = TMP / "no-bridge-note"
note.mkdir()
for shell in SHELLS:
    (note / "no-bridge").unlink(missing_ok=True)
    r, calls, fed = run("apply", shell=shell, runtime=note)
    first = r.stderr
    r2, _c, _f = run("apply", shell=shell, runtime=note)
    check(f"[{shell}] a kernel that cannot filter inside a bridge is not a failure: the "
          "main table is loaded, it is said once, and not again a minute later",
          r.returncode == 0 and fed[0] == inet and "bridge" in first
          and r2.returncode == 0 and r2.stderr == "", (r.returncode, first, r2.stderr))
    r, calls, fed = run("apply", shell=shell, runtime=TMP / "not-there")
    check(f"[{shell}] ...and nowhere to note it down is not a failure either",
          r.returncode == 0 and fed[0] == inet, (r.returncode, r.stderr))
flag("no-bridge", False)
flag("no-inet")
for shell in SHELLS:
    r, calls, fed = run("apply", shell=shell, runtime=TMP)
    check(f"[{shell}] the main table not loading IS a failure (the unit then shows "
          "failed), and the bridge table is not tried on its own",
          r.returncode == 1 and calls == ["-f -"] and "could not be loaded" in r.stderr,
          (r.returncode, calls, r.stderr))
flag("no-inet", False)
r, calls, fed = run("apply", nft=TMP / "no-such-nft")
check("no nft at all: a failure, said", r.returncode == 1 and "could not be loaded" in r.stderr,
      r.stderr)

r, calls, fed = run("show")
check("show, with nothing loaded: says so, changes nothing",
      r.returncode == 0 and r.stdout.count("is not loaded") == 2
      and all(c.startswith("list table") for c in calls) and not fed, (r.stdout, calls))
flag("loaded-inet")
r, calls, fed = run("remove")
check("remove takes out what is there, and only its own tables",
      r.returncode == 0 and calls == ["list table inet blessforge_sold",
                                      "delete table inet blessforge_sold",
                                      "list table bridge blessforge_sold"], calls)
flag("loaded-inet", False)

# ------------------------------------------------------------------------------------------
section("3. it takes one word, and nothing else")
bad = [[], ["apply", "extra"], ["apply", "/etc/passwd"], ["load"], ["--help"], ["apply;id"],
       ["$(id)"], ["apply", "-f", "/tmp/x"], [""], ["rules", "x"], ["APPLY"]]
for shell in SHELLS:
    wrong = []
    for args in bad:
        r, calls, fed = run(*args, shell=shell)
        if r.returncode != 1 or calls or fed or "usage" not in r.stderr:
            wrong.append((args, r.returncode, calls))
    check(f"[{shell}] no word, two words, or a word it does not know: refused before "
          "anything is run", not wrong, wrong)
check("it reads no file and no variable but the two the tests and systemd set: nothing "
      "is sourced, evaluated or taken from its arguments into a command",
      not re.search(r"(^|[\s;&|])(eval|source|xargs)\s", text) and "\n. " not in text
      and "$2" not in text and "$@" not in text
      and [ln.strip() for ln in text.splitlines() if "$*" in ln]
      == ["say() { printf 'blessforge-net: %s\\n' \"$*\" >&2; }", 'die() { say "$*"; exit 1; }']
      and set(re.findall(r"\$\{(\w+)", text)) == {"BLESSFORGE_NFT", "RUNTIME_DIRECTORY"},
      set(re.findall(r"\$\{(\w+)", text)))
check("the rules are quoted text: no variable is ever expanded inside them",
      text.count("cat <<'EOF'") == 2 and "cat <<EOF" not in text)

# ------------------------------------------------------------------------------------------
section("4. what the installer puts on a machine")


def show(*args):
    return subprocess.run(["sh", str(INSTALL), "--show", *args], capture_output=True,
                          text=True, timeout=30, cwd=TMP, env={"PATH": os.environ["PATH"]})


r = show()
printed = r.stdout
check("`install.sh --show` prints everything it would install, and needs no root for it",
      r.returncode == 0 and text in printed
      and all(f"/etc/systemd/system/{u}" in printed
              for u in ("blessforge-net.service", "blessforge-net.timer"))
      and printed.count("# ---- ") == 3, r.stderr)
check("the unit runs the script with the one word, before Docker starts",
      "ExecStart=/usr/local/sbin/blessforge-net apply\n" in printed
      and "Before=docker.service\n" in printed and "Type=oneshot\n" in printed)
check("...as root with one capability, the one that loads firewall rules, and nothing "
      "else: no new privileges, the system read-only, no devices, no home",
      all(f"{k}\n" in printed for k in (
          "CapabilityBoundingSet=CAP_NET_ADMIN", "NoNewPrivileges=yes",
          "ProtectSystem=strict", "ProtectHome=yes", "PrivateDevices=yes", "PrivateTmp=yes",
          "RestrictAddressFamilies=AF_NETLINK AF_UNIX")))
check("...it must see the machine's real network, so it is not given one of its own",
      "PrivateNetwork" not in printed)
check("the timer puts the table back within a minute of anything emptying the firewall, "
      "and a start every minute can never trip systemd's start limit",
      "OnUnitActiveSec=1min\n" in printed and "OnBootSec=30s\n" in printed
      and "StartLimitIntervalSec=0\n" in printed)
check("...without a line in the journal each time it has nothing to say",
      "LogLevelMax=notice\n" in printed)
check("an option it does not know stops it",
      show("--force").returncode == 1 and show("--state", "/x").returncode == 1)
install_text = INSTALL.read_text()
check("the installer checks for root, systemd and nft before it writes anything",
      install_text.index("# ---- install") < install_text.index("\nneed_root\ncommand -v nft")
      < install_text.index("install -d"))
check("it starts the unit, not the script: what runs at every boot is what is tried, "
      "and a table that does not load is said, with the agent still refusing",
      "systemctl start blessforge-net.service || die" in install_text
      and install_text.index("systemctl start blessforge-net.service")
      < install_text.index("enable --now blessforge-net.timer"))
check("taking it out says what that means for sold servers that are running",
      "WITHOUT the wall" in install_text and '"$SBIN" remove' in install_text)
if os.geteuid() != 0:
    for args in ([], ["--remove"]):
        r = subprocess.run(["sh", str(INSTALL), *args], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"]})
        if r.returncode != 1 or "sudo" not in r.stderr:
            check(f"without root, install.sh {' '.join(args)} changes nothing", False, r.stderr)
            break
    else:
        check("without root it changes nothing and says to use sudo", True)

# ------------------------------------------------------------------------------------------
section("5. the kernel's own word on the rules, where this machine can give it")
nft = shutil.which("nft")
can = False
if nft:
    probe = subprocess.run([nft, "list", "tables"], capture_output=True, text=True)
    can = probe.returncode == 0
if not can:
    print("skipped: no nft here, or not allowed to use it (the live job loads it for real)")
else:
    r = subprocess.run([nft, "--check", "-f", "-"], input=inet, capture_output=True, text=True)
    check("nft accepts the main table as written", r.returncode == 0, r.stderr[:400])
    r = subprocess.run([nft, "--check", "-f", "-"], input=bridge, capture_output=True,
                       text=True)
    if r.returncode != 0 and "not supported" in r.stderr:
        print("      (this kernel has no bridge filtering: the bridge table is the optional one)")
    else:
        check("...and the bridge table", r.returncode == 0, r.stderr[:400])

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n{sum(out)}/{len(out)} checks passed")
sys.exit(0 if all(out) else 1)
