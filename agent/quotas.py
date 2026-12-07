"""Disk limits the kernel enforces: project quotas.

On XFS mounted with `prjquota`, or ext4 with its `project` and `quota`
features and mounted with `prjquota`, every server folder is a quota
PROJECT of its own:

  * the agent gives the folder a project id (kept in state_dir, one per
    server, never reused while the server exists), marks it so everything
    made inside inherits that id, and gives the id to whatever is already
    there;
  * it sets the project's HARD limit a little above the plan's disk
    (`hard_mb`): past it the kernel refuses to write. That is the backstop
    that keeps one server from ever filling the machine. The plan's own
    limit is still kept the gentle way, by the watchdog in agent/servers.py,
    which warns in the console and stops the server -- now reading the
    kernel's count, which is instant, instead of walking the folder;
  * on a delete the limit is taken off and the id freed.

A process that owns a file may change its project id, and so step out of
the quota, unless it is stopped. Game containers are: their seccomp profile
(agent/seccomp.py) refuses the two ioctls that do it, and the newer
file_setattr call is not allowed there at all. Writes by the agent itself
(root) are bounded by the agent's own checks; ext4 lets root past a limit.

Nothing here follows a link: the tree is walked by file descriptor, each
entry opened with O_NOFOLLOW relative to its parent, so a folder swapped for
a link while it is walked is skipped, never followed out of the server.

Linux 5.14 or newer (quotactl_fd). Anything missing -- the kernel, the
filesystem's support, the mount option, the right to set limits -- is said
in plain words by `probe()`, and the agent keeps to the watchdog alone.
"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import json
import os
import platform
import struct
import threading
from pathlib import Path

# <linux/fs.h>
FS_IOC_FSGETXATTR = 0x801C581F
FS_IOC_FSSETXATTR = 0x401C5820
FS_IOC_SETFLAGS = 0x40086602          # what chattr uses; can clear the inheritance
FS_IOC32_SETFLAGS = 0x40046602
FS_XFLAG_PROJINHERIT = 0x00000200
_FSXATTR = struct.Struct("=IIII I 8s")   # xflags, extsize, nextents, projid, cowextsize, pad

# <linux/quota.h>
Q_GETQUOTA = 0x800007
Q_SETQUOTA = 0x800008
PRJQUOTA = 2
QIF_BLIMITS = 1
QIF_ILIMITS = 4
QIF_DQBLKSIZE = 1024
Q_XGETQSTAT = 0x5805                  # <linux/dqblk_xfs.h>: XQM_CMD(5), every filesystem
FS_QUOTA_PDQ_ENFD = 1 << 5            # project limits enforced (not only counted)

# quotactl_fd: the same number on x86_64 and arm64 (asm-generic).
_SYS_QUOTACTL_FD = {"x86_64": 443, "aarch64": 443, "arm64": 443}

FIRST_ID = 100_000          # project ids this agent hands out start here
PROBE_ID = 99_999           # set to "no limit" to learn whether limits can be set
MARGIN_PCT = 10             # the hard limit sits this far above the plan's disk...
MARGIN_MIN_MB = 512         # ...and at least this far
WALK_MOST = 2_000_000       # entries walked when a folder is first given its id


class _Dqblk(ctypes.Structure):
    _fields_ = [("bhardlimit", ctypes.c_uint64), ("bsoftlimit", ctypes.c_uint64),
                ("curspace", ctypes.c_uint64), ("ihardlimit", ctypes.c_uint64),
                ("isoftlimit", ctypes.c_uint64), ("curinodes", ctypes.c_uint64),
                ("btime", ctypes.c_uint64), ("itime", ctypes.c_uint64),
                ("valid", ctypes.c_uint32)]


class QuotaError(Exception):
    pass


def hard_mb(disk_mb: int) -> int:
    """The kernel's limit for a plan's disk: a margin above it, so the
    watchdog's gentle stop at the plan's limit comes first."""
    return int(disk_mb) + max(int(disk_mb) * MARGIN_PCT // 100, MARGIN_MIN_MB)


def _qcmd(cmd: int, kind: int) -> int:
    return ((cmd << 8) | (kind & 0xFF)) & 0xFFFFFFFF


_libc = None


def _quotactl_fd(fd: int, cmd: int, qid: int, dq) -> None:
    global _libc
    number = _SYS_QUOTACTL_FD.get(platform.machine())
    if number is None:
        raise QuotaError(f"this agent does not know quotactl_fd on {platform.machine()}")
    if _libc is None:
        _libc = ctypes.CDLL(None, use_errno=True)
    ctypes.set_errno(0)
    if _libc.syscall(ctypes.c_long(number), ctypes.c_uint(fd),
                     ctypes.c_uint(_qcmd(cmd, PRJQUOTA)), ctypes.c_uint(qid),
                     ctypes.byref(dq) if isinstance(dq, ctypes.Structure) else dq) != 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))


def _xattr(fd: int) -> tuple:
    raw = fcntl.ioctl(fd, FS_IOC_FSGETXATTR, bytes(_FSXATTR.size))
    return _FSXATTR.unpack(raw)


def _set_project(fd: int, projid: int, *, inherit: bool) -> None:
    xflags, extsize, nextents, old, cow, pad = _xattr(fd)
    want = (xflags | FS_XFLAG_PROJINHERIT) if inherit else xflags
    if old == projid and want == xflags:
        return
    fcntl.ioctl(fd, FS_IOC_FSSETXATTR,
                _FSXATTR.pack(want, extsize, nextents, projid, cow, pad))


def project_of(path: Path) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return _xattr(fd)[3]
    finally:
        os.close(fd)


QUOTAS_OFF = ("project quotas are off on this filesystem: mount it with prjquota (XFS), "
              "or turn on ext4's project and quota features and mount it with prjquota")


def _new_enough() -> bool:
    try:
        major, minor = (int(x) for x in platform.release().split(".")[:2])
    except ValueError:
        return True
    return (major, minor) >= (5, 14)


_REASONS = {
    errno.ESRCH: QUOTAS_OFF,
    errno.ENOSYS: "this kernel has no quotactl_fd (Linux 5.14 or newer is needed)",
    errno.EPERM: "the agent may not set quotas here: it has to run as root (a container "
                 "needs CAP_SYS_ADMIN)",
    errno.EACCES: "the agent may not set quotas here: it has to run as root",
    errno.ENOTTY: "this filesystem has no project quotas (XFS or ext4 have them)",
    errno.EOPNOTSUPP: "this filesystem has no project quotas (XFS or ext4 have them)",
    errno.EINVAL: "this filesystem has no project quotas (XFS or ext4 have them)",
    errno.ENOENT: "this filesystem has no project quota file",
}


def probe(root: Path) -> str | None:
    """None if the kernel can keep disk limits under `root`; else why not."""
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        return f"{root} cannot be opened ({e.strerror})"
    try:
        try:
            _xattr(fd)
        except OSError as e:
            return _REASONS.get(e.errno, f"project ids cannot be read here ({e.strerror})")
        try:
            # Counted is not kept: ext4 with the quota feature counts every
            # project, and refuses nothing unless mounted with prjquota.
            state = ctypes.create_string_buffer(256)
            _quotactl_fd(fd, Q_XGETQSTAT, 0, state)
            flags = struct.unpack_from("=H", state.raw, 2)[0]
            if not flags & FS_QUOTA_PDQ_ENFD:
                return QUOTAS_OFF
            _quotactl_fd(fd, Q_SETQUOTA, PROBE_ID, _Dqblk(valid=QIF_BLIMITS))
        except QuotaError as e:
            return str(e)
        except OSError as e:
            if e.errno == errno.ENOSYS and _new_enough():
                return QUOTAS_OFF       # XFS says ENOSYS when its quotas are off
            return _REASONS.get(e.errno, f"quotas cannot be set here ({e.strerror})")
        return None
    finally:
        os.close(fd)


def _limit(folder: Path, projid: int, hard_kb: int) -> None:
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _quotactl_fd(fd, Q_SETQUOTA, projid,
                     _Dqblk(bhardlimit=hard_kb, bsoftlimit=0, valid=QIF_BLIMITS))
    finally:
        os.close(fd)


def used_bytes(folder: Path, projid: int) -> int:
    """What the kernel counts against the project: instant, no walk."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        dq = _Dqblk()
        _quotactl_fd(fd, Q_GETQUOTA, projid, dq)
        return int(dq.curspace)
    finally:
        os.close(fd)


def adopt(folder: Path, projid: int) -> dict:
    """Give the folder and everything in it the project id; new entries
    inherit it. Walked by descriptor, never through a link. Returns what
    was done: entries given the id, entries skipped."""
    done = skipped = 0
    top = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    _set_project(top, projid, inherit=True)
    done += 1
    stack = [top]
    try:
        while stack:
            dfd = stack.pop()
            try:
                try:
                    with os.scandir(dfd) as it:
                        entries = [(e.name, e.is_dir(follow_symlinks=False),
                                    e.is_file(follow_symlinks=False)) for e in it]
                except OSError:
                    skipped += 1
                    continue
                for name, is_dir, is_file in entries:
                    if done + skipped >= WALK_MOST:
                        raise QuotaError(f"more than {WALK_MOST} files; not all were "
                                         "given the folder's project")
                    if not (is_dir or is_file):
                        skipped += 1        # links, sockets, pipes: never opened
                        continue
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (
                        os.O_DIRECTORY if is_dir else 0)
                    try:
                        fd = os.open(name, flags, dir_fd=dfd)
                    except OSError:
                        skipped += 1        # changed under us (a link now): not followed
                        continue
                    try:
                        _set_project(fd, projid, inherit=is_dir)
                        done += 1
                    except OSError:
                        skipped += 1
                    if is_dir:
                        stack.append(fd)
                    else:
                        os.close(fd)
            finally:
                os.close(dfd)
    finally:
        for fd in stack:
            os.close(fd)
    return {"given": done, "skipped": skipped}


class Projects:
    """Which project id each server folder has: state_dir/quota-projects.json."""

    def __init__(self, state_dir: Path):
        self.path = Path(state_dir) / "quota-projects.json"
        self.lock = threading.Lock()
        try:
            self.ids = {str(k): int(v) for k, v in json.loads(self.path.read_text()).items()}
        except (OSError, ValueError):
            self.ids = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.ids, sort_keys=True))
        os.replace(tmp, self.path)

    def of(self, uuid: str, busy=None) -> int:
        """The folder's id, a new one the first time. `busy(projid)` says
        whether the kernel already counts something against an id -- an id
        left on files by an earlier install, or by another tool -- and such
        an id is passed over, or the server would be charged for those files."""
        with self.lock:
            if uuid in self.ids:
                return self.ids[uuid]
            taken = set(self.ids.values())
            projid = FIRST_ID
            while projid in taken or (busy is not None and busy(projid)):
                projid += 1
                if projid > FIRST_ID + WALK_MOST:
                    raise QuotaError("no free project id: the kernel counts files "
                                     "against every one tried")
            self.ids[uuid] = projid
            self._save()
            return projid

    def known(self, uuid: str) -> int | None:
        return self.ids.get(uuid)

    def drop(self, uuid: str) -> int | None:
        with self.lock:
            projid = self.ids.pop(uuid, None)
            if projid is not None:
                self._save()
            return projid


class Kernel:
    """The kernel's disk limits for this node's server folders."""

    def __init__(self, root: Path, state_dir: Path):
        self.root = Path(root)
        self.projects = Projects(state_dir)

    def busy(self, projid: int) -> bool:
        """Whether the kernel counts any file or byte against the id."""
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            dq = _Dqblk()
            try:
                _quotactl_fd(fd, Q_GETQUOTA, projid, dq)
            except OSError as e:
                if e.errno in (errno.ENOENT, errno.ESRCH):
                    return False      # XFS: no record for the id at all
                raise
            return bool(dq.curinodes or dq.curspace)
        finally:
            os.close(fd)

    def keep(self, uuid: str, folder: Path, disk_mb: int) -> dict:
        """Make the folder its own project (walking it the first time) and
        set its hard limit; 0 MB is no limit."""
        projid = self.projects.of(uuid, busy=self.busy)
        walked = None
        if project_of(folder) != projid:
            walked = adopt(folder, projid)
        _limit(folder, projid, hard_mb(disk_mb) * 1024 if disk_mb else 0)
        return {"project": projid, "hard_mb": hard_mb(disk_mb) if disk_mb else 0,
                "walked": walked}

    def used(self, uuid: str, folder: Path) -> int | None:
        projid = self.projects.known(uuid)
        if projid is None:
            return None
        return used_bytes(folder, projid)

    def forget(self, uuid: str) -> None:
        """A server deleted: its limit off, its id free. The folder may be
        gone already; the limit is taken off through the root."""
        projid = self.projects.drop(uuid)
        if projid is None:
            return
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            _quotactl_fd(fd, Q_SETQUOTA, projid, _Dqblk(valid=QIF_BLIMITS))
        except OSError:
            pass
        finally:
            os.close(fd)
