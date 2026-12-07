#!/usr/bin/env python3
"""Disk limits the kernel keeps (agent/quotas.py), offline.

The real kernel part -- XFS and ext4 with project quotas, a write refused
past the limit, a container that tries to step out of its project -- runs
on GitHub (dev/tools/live_quotas.py, the "Disk limits, live" job): this
machine's kernel may have no quotas at all. Here, with the kernel's calls
stood in for:

  * the hard limit sits a margin above the plan's disk;
  * a node without quotas says why and keeps to the watchdog, and
    disk_quota picks the way;
  * a server put, changed and deleted gets its project, its limit, and
    loses both; ids are kept across a restart and never shared;
  * the walk that gives a folder its project never follows a link, and
    covers every file and folder in it;
  * the watchdog reads the kernel's count every pass instead of walking,
    and walks again where the kernel's count failed;
  * the game containers' seccomp profile refuses exactly the requests that
    change a file's project (whatever the high bits say), allows every
    other one, and has no file_setattr; every container gets it, and a
    container without it is refused.
"""
import asyncio
import json
import os
import pathlib
import random
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from agent import containers, quotas, servers as S  # noqa: E402
from agent.config import AgentConfig  # noqa: E402

TMP = pathlib.Path(tempfile.mkdtemp(prefix="bf-disk-"))
PUB = Ed25519PrivateKey.generate().public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def cfg_for(name: str, **over) -> AgentConfig:
    return AgentConfig(node_id="node-disk", token_id="t", token="t",
                       panel_url="http://127.0.0.1:9", panel_public_key=PUB,
                       servers_root=TMP / name / "servers", state_dir=TMP / name / "state",
                       runtime="process", allow_unsafe_process_runtime=True, **over)


class FakeKernel:
    """quotas.Kernel's surface, recording what it was asked."""

    def __init__(self, root, state_dir):
        self.projects = quotas.Projects(state_dir)
        self.limits: dict[str, int] = {}
        self.counts: dict[str, int] = {}
        self.fail_used = set()
        self.calls = []

    def keep(self, uuid, folder, disk_mb):
        projid = self.projects.of(uuid)
        self.limits[uuid] = quotas.hard_mb(disk_mb) if disk_mb else 0
        self.calls.append(("keep", uuid, disk_mb))
        return {"project": projid}

    def used(self, uuid, folder):
        self.calls.append(("used", uuid))
        if uuid in self.fail_used:
            raise OSError(5, "I/O error")
        return self.counts.get(uuid, 0)

    def forget(self, uuid):
        self.projects.drop(uuid)
        self.limits.pop(uuid, None)
        self.calls.append(("forget", uuid))


class FakeRunning:
    def __init__(self):
        self.stopped = False


class Events:
    def __init__(self):
        self.sent = []

    def emit(self, kind, server=None, **data):
        self.sent.append((kind, server, data))


class Runtime:
    name = "process"

    async def remove(self, uuid):
        pass


# --- the seccomp profile, evaluated as the kernel would --------------------------------

def allowed(profile: dict, request: int) -> bool:
    """Whether `ioctl(fd, request)` passes the profile: any ALLOW rule for
    ioctl whose conditions all hold (Docker joins one rule's args with AND,
    and rules with OR); otherwise the default action."""
    for rule in profile["syscalls"]:
        if "ioctl" not in rule["names"] or rule["action"] != "SCMP_ACT_ALLOW":
            continue
        ok = True
        for a in rule.get("args") or []:
            if a["index"] != 1:
                ok = False
                break
            if a["op"] == "SCMP_CMP_MASKED_EQ":
                ok = ok and (request & a["value"]) == a["valueTwo"]
            else:
                ok = False
        if ok:
            return True
    return profile["defaultAction"] == "SCMP_ACT_ALLOW"


def test_profile():
    profile = json.loads(containers.SECCOMP_PROFILE.read_text())
    refused = (quotas.FS_IOC_FSSETXATTR, quotas.FS_IOC_SETFLAGS, quotas.FS_IOC32_SETFLAGS)
    check("the profile refuses by default, as Docker's does",
          profile["defaultAction"] == "SCMP_ACT_ERRNO")
    check("no rule allows ioctl unconditionally, and file_setattr is not allowed at all",
          not any("ioctl" in r["names"] and not r.get("args") for r in profile["syscalls"])
          and not any("file_setattr" in r["names"] for r in profile["syscalls"]))
    check("the requests that move a file out of its project are refused",
          not any(allowed(profile, r) for r in refused))
    check("...and with a high bit set, which the kernel drops, still refused",
          not any(allowed(profile, r | (1 << b)) for r in refused for b in range(32, 64)))
    rng = random.Random(7)
    sample = [rng.getrandbits(32) for _ in range(20000)]
    sample += [r + d for r in refused for d in (-2, -1, 1, 2)]
    sample += [0x5401, 0x541B, 0x801C581F, 0x80086601, 0x5421, 0x8912]   # TCGETS, FIONREAD...
    sample = [s for s in sample if s not in refused]
    check("every other 32-bit request is allowed",
          all(allowed(profile, s) for s in sample), len(sample))
    signed = [0xFFFFFFFF00000000 | s for s in sample if s & 0x80000000]
    check("...as is one with bit 31 set that a caller sign-extended from an int",
          all(allowed(profile, s) for s in signed), len(signed))
    rest = {n for r in profile["syscalls"] for n in r["names"]}
    check("the rest of Docker's profile is there (read, write, clone, futex, socket...)",
          {"read", "write", "clone", "futex", "socket", "openat", "mmap"} <= rest)

    cfg = cfg_for("profile")
    folder = TMP / "profile" / "servers" / "x"
    spec = containers.container_spec({"uuid": "aaaaaaaa-0000-0000-0000-000000000001",
                                      "port": 25565, "memory_mb": 1024, "pool": "house",
                                      "execution_command": "java -jar server.jar"},
                                     cfg, folder)
    opts = spec["HostConfig"]["SecurityOpt"]
    check("every game container is made with the profile",
          [o for o in opts if o.startswith("seccomp=")]
          and json.loads(opts[1][len("seccomp="):]) == profile)
    containers.assert_safe(spec, cfg, folder)
    for label, change in (
            ("without it", lambda o: [x for x in o if not x.startswith("seccomp")]),
            ("with Docker's default instead", lambda o: [o[0], "seccomp=builtin"]),
            ("with another profile", lambda o: [o[0], "seccomp={\"defaultAction\":"
                                                "\"SCMP_ACT_ALLOW\"}"]),
            ("unconfined", lambda o: [o[0], "seccomp=unconfined"])):
        bad = json.loads(json.dumps(spec))
        bad["HostConfig"]["SecurityOpt"] = change(list(opts))
        try:
            containers.assert_safe(bad, cfg, folder)
            ok = False
        except containers.UnsafeSpec:
            ok = True
        check(f"a container {label} is refused", ok)
    off = cfg_for("profile", game_seccomp=False)
    spec2 = containers.container_spec({"uuid": "aaaaaaaa-0000-0000-0000-000000000001",
                                       "port": 25565, "memory_mb": 1024, "pool": "house",
                                       "execution_command": "java -jar server.jar"},
                                      off, folder)
    try:
        containers.assert_safe(spec2, off, folder)
        ok = not any(o.startswith("seccomp") for o in spec2["HostConfig"]["SecurityOpt"])
    except containers.UnsafeSpec:
        ok = False
    check("game_seccomp = false leaves Docker's default (for a Docker that refuses it)", ok)


# --- the walk -------------------------------------------------------------------------

def test_walk():
    base = TMP / "walk"
    folder = base / "server"
    outside = base / "outside"
    (folder / "world" / "region").mkdir(parents=True)
    (folder / "mods").mkdir()
    outside.mkdir(parents=True)
    for rel in ("server.properties", "world/level.dat", "world/region/r.0.0.mca",
                "mods/a.jar"):
        (folder / rel).write_text("x")
    (outside / "secret.txt").write_text("not the server's")
    os.symlink(outside, folder / "escape")
    os.symlink(outside / "secret.txt", folder / "world" / "link.txt")
    os.mkfifo(folder / "pipe")
    seen = {}

    def record(fd, projid, *, inherit):
        seen[os.readlink(f"/proc/self/fd/{fd}")] = (projid, inherit)

    real = quotas._set_project
    quotas._set_project = record
    try:
        done = quotas.adopt(folder, 100_123)
    finally:
        quotas._set_project = real
    want = {str(folder), str(folder / "world"), str(folder / "world" / "region"),
            str(folder / "mods"), str(folder / "server.properties"),
            str(folder / "world" / "level.dat"), str(folder / "world" / "region" / "r.0.0.mca"),
            str(folder / "mods" / "a.jar")}
    check("the walk gives every file and folder in the server the project",
          set(seen) == want and all(p == 100_123 for p, _ in seen.values()),
          sorted(set(seen) ^ want))
    check("...folders so that what is made in them inherits it, files not",
          all(inh == os.path.isdir(p) for p, (_, inh) in seen.items()))
    check("...and never follows a link out, nor opens a pipe",
          not any(str(outside) in p for p in seen) and done["skipped"] == 3, done)


# --- the supervisor -----------------------------------------------------------------------

async def test_supervisor():
    real_probe = quotas.probe
    try:
        quotas.probe = lambda root: "project quotas are off on this filesystem"
        mode = S.disk_mode(cfg_for("m1"))
        check("without quotas, \"auto\" keeps to the watchdog and says why",
              mode == ("watchdog", "project quotas are off on this filesystem"))
        check("\"watchdog\" and \"none\" never ask the kernel",
              S.disk_mode(cfg_for("m2", disk_quota="watchdog")) == ("watchdog", None)
              and S.disk_mode(cfg_for("m3", disk_quota="none")) == ("none", None))
        quotas.probe = lambda root: None
        check("with quotas, \"auto\" and \"kernel\" have the kernel keep them",
              S.disk_mode(cfg_for("m4"))[0] == "kernel"
              and S.disk_mode(cfg_for("m5", disk_quota="xfs"))[0] == "kernel")
        try:
            AgentConfig(node_id="n", token_id="t", token="t", panel_url="x",
                        panel_public_key=PUB, disk_quota="zfs")
            from agent.config import load
            path = TMP / "bad.toml"
            path.write_text('[agent]\nnode_id="n"\ntoken_id="t"\ntoken="t"\npanel_url="x"\n'
                            'panel_public_key="k"\ndisk_quota="zfs"\n')
            load(path)
            ok = False
        except ValueError:
            ok = True
        check("a disk_quota the agent does not know is refused", ok)

        cfg = cfg_for("sup")
        real_kernel = quotas.Kernel
        quotas.Kernel = FakeKernel
        try:
            sup = S.Supervisor(cfg, Runtime(), Events())
        finally:
            quotas.Kernel = real_kernel
        kernel = sup.quotas
        check("the agent reports how it keeps disk limits",
              sup.disk_report() == {"mode": "kernel", "why": None, "problems": 0})
        a = "dddddddd-0000-0000-0000-00000000000a"
        b = "dddddddd-0000-0000-0000-00000000000b"
        sup.put(a, {"port": 25565, "limits": {"disk_mb": 2048}})
        sup.put(b, {"port": 25566, "limits": {"disk_mb": 10240}})
        await asyncio.sleep(0.2)
        check("a server put is given its project and a hard limit above its plan's disk",
              kernel.limits == {a: 2048 + 512, b: 10240 + 1024}
              and kernel.projects.known(a) != kernel.projects.known(b), kernel.limits)
        sup.put(a, {"port": 25565, "limits": {"disk_mb": 4096}})
        await asyncio.sleep(0.2)
        check("a bigger plan moves the limit", kernel.limits[a] == 4096 + 512)
        again = quotas.Projects(cfg.state_dir)
        check("project ids are kept across a restart",
              again.known(a) == kernel.projects.known(a) and again.known(b) is not None)
        fresh = quotas.Projects(pathlib.Path(cfg.state_dir) / "fresh")
        counted = {quotas.FIRST_ID, quotas.FIRST_ID + 2}
        got = [fresh.of(u, busy=lambda i: i in counted) for u in ("u1", "u2")]
        check("an id the kernel already counts files against is passed over",
              got == [quotas.FIRST_ID + 1, quotas.FIRST_ID + 3], got)

        # The watchdog: the kernel's count, every pass, no walk.
        sup.servers[a].running = FakeRunning()
        powered = []

        async def power(uuid, action, confirm=False):
            powered.append((uuid, action))
        sup.power = power
        walked = []
        real_usage = S.files.usage
        S.files.usage = lambda folder: walked.append(folder) or {"total_bytes": 0}
        try:
            kernel.counts[a] = 1000 * 1048576
            await sup.check_disks()
            await sup.check_disks()
            n_used = sum(1 for c in kernel.calls if c == ("used", a))
            check("the watchdog reads the kernel's count every pass, and walks nothing",
                  n_used == 2 and not walked and not powered, (n_used, walked))
            kernel.counts[a] = 4097 * 1048576
            await sup.check_disks()
            check("...and stops the server as soon as it is over its plan's disk",
                  powered == [(a, "stop")]
                  and any(e[0] == "disk_full" and e[1] == a for e in sup.events.sent))
            powered.clear()
            kernel.fail_used.add(a)
            kernel.counts[a] = 0
            await sup.check_disks()
            check("where the kernel's count fails, the folder is walked instead",
                  len(walked) == 1)
        finally:
            S.files.usage = real_usage

        sup.quota_problems[b] = "limit refused"
        check("a limit that could not be set is counted in the report",
              sup.disk_report()["problems"] == 1)
        await sup.delete(b, delete_files=True)
        check("a deleted server's limit is taken off and its id freed",
              b not in kernel.limits and kernel.projects.known(b) is None
              and ("forget", b) in kernel.calls)
        c = "dddddddd-0000-0000-0000-00000000000c"
        sup.put(c, {"port": 25567, "limits": {"disk_mb": 1024}})
        await asyncio.sleep(0.2)
        check("...and a new server never shares a live server's id",
              kernel.projects.known(c) != kernel.projects.known(a))

        plain = S.Supervisor(cfg_for("plain", disk_quota="watchdog"), Runtime(), Events())
        plain.put(a, {"port": 25565, "limits": {"disk_mb": 2048}})
        check("with the watchdog alone, nothing asks the kernel",
              plain.quotas is None and plain.disk_report()["mode"] == "watchdog")
    finally:
        quotas.probe = real_probe

    check("the hard limit: the plan's disk and a tenth more, at least 512 MB more",
          quotas.hard_mb(2048) == 2560 and quotas.hard_mb(20480) == 22528
          and quotas.hard_mb(100) == 612)
    real = quotas.probe(TMP)
    check("on a filesystem without project quotas, the probe says why in words",
          real is None or (isinstance(real, str) and len(real) > 20), real)


async def main():
    test_profile()
    test_walk()
    await test_supervisor()
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return all(results)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
