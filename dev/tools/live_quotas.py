#!/usr/bin/env python3
"""Disk limits on a real kernel: XFS and ext4 with project quotas.

The rest is checked offline (test_disk_limits.py). This needs a kernel with
quotas, root, Docker and two small loop filesystems, which a GitHub runner
has and a development machine may not. For each of XFS and ext4:

  1. the agent's probe says the kernel can keep limits there, and says why
     not on the same filesystem mounted without prjquota;
  2. a folder with files already in it is made a project, everything in it
     is counted, and a link in it to a file outside is not followed;
  3. the container user writing past the hard limit is refused by the
     kernel (EDQUOT), and so is a game container doing the same through
     its bind mount; the count is right;
  4. inside a container with Docker's default profile, the server's own
     user can move a file out of its project -- the hole -- and inside one
     with BlessForge's profile it cannot;
  5. a folder made later inherits the project;
  6. through the agent's own Supervisor: a put sets the limit, the
     watchdog reads the kernel's count, a delete takes the limit off.

    sudo -E env PATH="$PATH" python dev/tools/live_quotas.py --base /srv/bf-quota

It mounts two loop filesystems under --base and takes them away again.
"""
import argparse
import asyncio
import errno
import json
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from agent import containers, quotas, servers as S  # noqa: E402
from agent.config import AgentConfig  # noqa: E402

MB = 1048576
UID = 1000
IMAGE = "python:3.12-slim"
out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def sh(*argv, check_=True, **kw):
    return subprocess.run(argv, check=check_, capture_output=True, text=True, **kw)


def make_fs(base: pathlib.Path, kind: str, quota: bool = True) -> pathlib.Path:
    img = base / f"{kind}{'' if quota else '-plain'}.img"
    mnt = base / f"{kind}{'' if quota else '-plain'}"
    mnt.mkdir(parents=True, exist_ok=True)
    sh("truncate", "-s", "1G", str(img))
    if kind == "xfs":
        sh("mkfs.xfs", "-q", "-f", str(img))
    else:
        sh("mkfs.ext4", "-q", "-F", "-O", "quota,project", str(img))
    opts = "loop,prjquota" if quota else "loop"
    sh("mount", "-o", opts, str(img), str(mnt))
    return mnt


def write_as(uid: int, path: pathlib.Path, mb: int) -> tuple[int, int | None]:
    """Write mb MB as uid, in a child; (bytes written, errno it stopped on)."""
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        code = 0
        written = 0
        try:
            os.setgroups([])
            os.setresgid(UID, UID, UID)
            os.setresuid(uid, uid, uid)
            chunk = b"\0" * MB
            with open(path, "wb") as fh:
                for _ in range(mb):
                    fh.write(chunk)
                    fh.flush()
                    os.fsync(fh.fileno())
                    written += MB
        except OSError as e:
            code = e.errno
        os.write(w, json.dumps([written, code]).encode())
        os._exit(0)
    os.close(w)
    data = b""
    while True:
        part = os.read(r, 4096)
        if not part:
            break
        data += part
    os.waitpid(pid, 0)
    written, code = json.loads(data)
    return written, code or None


def in_container(folder: pathlib.Path, script: str, profile: bool) -> str:
    opts = ["--security-opt", "no-new-privileges"]
    if profile:
        opts += ["--security-opt", f"seccomp={containers.SECCOMP_PROFILE}"]
    r = sh("docker", "run", "--rm", "--user", f"{UID}:{UID}", "--cap-drop", "ALL",
           "--network", "none", *opts, "-v", f"{folder}:/server", IMAGE,
           "python", "-c", script, check_=False)
    return (r.stdout + r.stderr).strip()


MOVE_OUT = r"""
import fcntl, os, struct
F = struct.Struct("=IIIII8s")
fd = os.open("/server/mine.bin", os.O_RDWR | os.O_CREAT, 0o644)
x = F.unpack(fcntl.ioctl(fd, 0x801C581F, bytes(F.size)))
try:
    fcntl.ioctl(fd, 0x401C5820, F.pack(x[0], x[1], x[2], 0, x[4], x[5]))
    print("moved", F.unpack(fcntl.ioctl(fd, 0x801C581F, bytes(F.size)))[3])
except OSError as e:
    print("refused", e.errno)
"""

FILL = r"""
import os
n = 0
try:
    with open("/server/fill.bin", "wb") as fh:
        while True:
            fh.write(b"\0" * 1048576); fh.flush(); os.fsync(fh.fileno()); n += 1
except OSError as e:
    print("stopped", e.errno, n)
"""


def cfg_for(root: pathlib.Path, state: pathlib.Path) -> AgentConfig:
    pub = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return AgentConfig(node_id="node-quota", token_id="t", token="t",
                       panel_url="http://127.0.0.1:9", panel_public_key=pub,
                       servers_root=root, state_dir=state, runtime="process",
                       allow_unsafe_process_runtime=True)


class Events:
    def __init__(self):
        self.sent = []

    def emit(self, kind, server=None, **data):
        self.sent.append((kind, server, data))


class Runtime:
    name = "process"

    async def remove(self, uuid):
        pass


async def one(base: pathlib.Path, kind: str) -> None:
    print(f"\n--- {kind} " + "-" * 60, flush=True)
    plain = make_fs(base, kind, quota=False)
    why = quotas.probe(plain)
    check(f"{kind} without prjquota: the probe says why the kernel cannot keep limits",
          isinstance(why, str) and "prjquota" in why, why)
    sh("umount", str(plain))

    root = make_fs(base, kind)
    check(f"{kind} with prjquota: the probe says the kernel can", quotas.probe(root) is None,
          quotas.probe(root))
    servers = root / "servers"
    servers.mkdir()
    kernel = quotas.Kernel(servers, base / f"state-{kind}")
    folder = servers / "aaaaaaaa-0000-0000-0000-000000000001"
    (folder / "world").mkdir(parents=True)
    (folder / "world" / "level.dat").write_bytes(b"\0" * (3 * MB))
    (folder / "server.properties").write_text("motd=hi\n")
    outside = root / "outside.bin"
    outside.write_bytes(b"\0" * MB)
    os.symlink(outside, folder / "world" / "link.bin")
    for p in [folder, *folder.rglob("*")]:
        os.lchown(p, UID, UID)

    quotas.MARGIN_MIN_MB = 16           # small limits for a small filesystem
    done = kernel.keep(folder.name, folder, 40)
    projid = done["project"]
    check("a folder with files in it becomes a project, its hard limit above the plan's",
          done["hard_mb"] == 56 and quotas.project_of(folder) == projid
          and quotas.project_of(folder / "world") == projid, done)
    used = kernel.used(folder.name, folder)
    check("...everything already in it is counted, and the file a link points to is not",
          3 * MB <= used < 4 * MB, used // 1024)
    fd = os.open(outside, os.O_RDONLY)
    try:
        outside_project = quotas._xattr(fd)[3]
    finally:
        os.close(fd)
    check("...and the file outside keeps its own project", outside_project == 0,
          outside_project)

    # ext4 says EDQUOT; XFS says ENOSPC for a project quota (to a program
    # in the folder, the project is the whole filesystem).
    full = (errno.EDQUOT, errno.ENOSPC)
    written, code = write_as(UID, folder / "big.bin", 100)
    check("the server's user writing past the hard limit is refused by the kernel",
          code in full and 40 * MB < written <= 56 * MB,
          (written // MB, errno.errorcode.get(code)))
    check("...and the kernel's count says so at once",
          55 * MB <= kernel.used(folder.name, folder) <= 57 * MB,
          kernel.used(folder.name, folder) // MB)
    (folder / "big.bin").unlink()

    said = in_container(folder, FILL, profile=True)
    check("a game container filling its folder is stopped by the kernel too",
          any(said.startswith(f"stopped {c} ") for c in full), said)
    (folder / "fill.bin").unlink(missing_ok=True)

    said = in_container(folder, MOVE_OUT, profile=False)
    check("with Docker's default profile, the server's own user CAN move a file out of "
          "its project (the hole)", said == "moved 0", said)
    (folder / "mine.bin").unlink(missing_ok=True)
    said = in_container(folder, MOVE_OUT, profile=True)
    check("with BlessForge's profile it cannot", said == f"refused {errno.EPERM}", said)
    (folder / "mine.bin").unlink(missing_ok=True)

    said = in_container(folder, "import os; os.makedirs('/server/later/deep'); "
                                "open('/server/later/deep/f','w').write('x')", profile=True)
    check("a folder made later inherits the project",
          quotas.project_of(folder / "later" / "deep") == projid, said)

    kernel.forget(folder.name)
    written, code = write_as(UID, folder / "free.bin", 80)
    check("with the limit taken off, the same write goes through",
          code is None and written == 80 * MB, (written // MB, code))
    (folder / "free.bin").unlink()

    # Through the agent's own Supervisor.
    sup = S.Supervisor(cfg_for(servers, base / f"sup-{kind}"), Runtime(), Events())
    check("the agent picks the kernel here by itself", sup.disk_report()["mode"] == "kernel",
          sup.disk_report())
    uuid = "bbbbbbbb-0000-0000-0000-000000000002"
    sup.put(uuid, {"port": 25565, "limits": {"disk_mb": 30}})
    await asyncio.sleep(1)
    f2 = sup.folder(uuid)
    os.chown(f2, UID, UID)
    written, code = write_as(UID, f2 / "x.bin", 100)
    check("a server put through the agent gets its limit",
          code in full and written <= 46 * MB, (written // MB, code))
    check("...under a new id: the one the kernel still counts the first folder's files "
          "against is passed over", sup.quotas.projects.known(uuid) not in (None, projid),
          (sup.quotas.projects.known(uuid), projid))
    on_disk = sum(p.stat().st_blocks * 512 for p in f2.rglob("*") if p.is_file())
    seen = sup._disk_used(sup.servers[uuid])
    check("...and the watchdog reads the kernel's count: what is on the disk",
          abs(seen - on_disk) <= 2 * MB and seen <= 47 * MB, (seen // 1024, on_disk // 1024))
    await sup.delete(uuid, delete_files=True)
    check("a delete takes the limit off and frees the id",
          sup.quotas.projects.known(uuid) is None)
    sh("umount", str(root))


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit("run this as root (sudo): it mounts filesystems and sets quotas")
    base = pathlib.Path(args.base)
    base.mkdir(parents=True, exist_ok=True)
    sh("docker", "pull", "-q", IMAGE)
    try:
        for kind in ("xfs", "ext4"):
            await one(base, kind)
    finally:
        for m in sorted(base.iterdir()):
            if m.is_dir() and os.path.ismount(m):
                sh("umount", "-l", str(m), check_=False)
    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
