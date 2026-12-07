"""restic, run for BlessForge's backups kept off the machine.

The node agent (agent/offsite.py) backs up its server folders with it and
the panel (app/offsite.py) its database and its own files, each into a
repository of its own. This module is the part they share, and holds
nothing of either, so the panel can use it from the same image.

Why restic: it encrypts before anything leaves the machine, so the storage
company holds only noise; it keeps each file's unchanged pieces once, so a
night's backup of a world costs what changed that day; it writes to any
S3-compatible storage; and in a disaster the owner can use it by hand, with
nothing of BlessForge running, to get everything back (README.md, "When a
machine is lost").

Secrets travel in restic's environment only -- never as an argument, which
every user of the machine can read in the process list, and never in a
file. Whatever restic says back is scrubbed of them before it is kept or
shown.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BINARY = os.environ.get("RESTIC_BINARY", "restic")
# 0.14 brought compression and the repository format this writes; Debian 12
# ships 0.14, Ubuntu 24.04 0.16.
MIN_VERSION = (0, 14)
# Where a repository may be: S3-compatible storage (any of the providers
# the owner may pick), or a folder -- storage mounted on every machine at
# the same path, or a test.
# Plain http only to this machine itself (a test, or a gateway beside it):
# the storage keys go with every request.
S3 = re.compile(r"s3:(https://[A-Za-z0-9.\-]{1,253}|http://(127\.0\.0\.1|localhost))(:\d{1,5})?"
                r"/[A-Za-z0-9._\-]{3,63}(/[A-Za-z0-9_\-][A-Za-z0-9._\-]{0,99}){0,8}")
FOLDER = re.compile(r"(/[A-Za-z0-9_\-][A-Za-z0-9._\-]{0,99}){1,16}")
REGION = re.compile(r"[A-Za-z0-9\-]{1,40}")
PART = re.compile(r"[A-Za-z0-9._\-]{1,100}")
SAID = 600              # characters of what restic said that are kept
QUICK = 600             # seconds for the quick commands
LONG = 6 * 3600         # ...and for a backup, a check or a prune


class ResticError(Exception):
    """kind: missing (no restic), old, password (the key does not open it),
    absent (nothing kept there yet), failed, timeout."""

    def __init__(self, message: str, kind: str = "failed", status: int = 502):
        super().__init__(message)
        self.kind = kind
        self.status = status


def shape_ok(repository: str) -> bool:
    """Whether a repository's address is one this program writes to. The
    whole of it must match: nothing in it reaches a shell, but restic reads
    other kinds of address (sftp, rclone) that run programs."""
    if ".." in repository.split("/"):
        return False
    return bool(S3.fullmatch(repository) or FOLDER.fullmatch(repository))


def join(base: str, part: str) -> str:
    """The repository `part` under `base`: each machine has its own."""
    if not PART.fullmatch(part) or part in (".", ".."):
        raise ResticError("that is not a name for a place under the storage", status=400)
    return base.rstrip("/") + "/" + part


@dataclass
class Where:
    """A repository and what opens it. Repr shows none of the secrets."""
    repository: str
    password: str = field(repr=False)
    access_key: str = field(default="", repr=False)
    secret_key: str = field(default="", repr=False)
    region: str = ""
    cache: Path | None = None

    def __post_init__(self) -> None:
        if not shape_ok(self.repository):
            raise ResticError("the storage's address is not one BlessForge writes to: "
                              "s3:https://<endpoint>/<bucket>, or a folder's full path",
                              status=400)
        if len(self.password or "") < 16:
            raise ResticError("the backups' key is too short", status=400)
        if self.region and not REGION.fullmatch(self.region):
            raise ResticError("that is not a storage region's name", status=400)

    def secrets(self) -> list[str]:
        return [x for x in (self.password, self.access_key, self.secret_key) if x]

    def env(self) -> dict[str, str]:
        # The process's own environment (PATH, a proxy, the CA bundle), less
        # anything of restic's or the storage's that it might already hold.
        base = {k: v for k, v in os.environ.items()
                if not k.startswith(("RESTIC_", "AWS_", "B2_", "AZURE_", "GOOGLE_"))}
        env = {**base, "RESTIC_REPOSITORY": self.repository,
               "RESTIC_PASSWORD": self.password}
        if self.access_key:
            env["AWS_ACCESS_KEY_ID"] = self.access_key
        if self.secret_key:
            env["AWS_SECRET_ACCESS_KEY"] = self.secret_key
        if self.cache is not None:
            env["RESTIC_CACHE_DIR"] = str(self.cache)
        return env

    def options(self) -> list[str]:
        if self.region and self.repository.startswith("s3:"):
            return ["-o", f"s3.region={self.region}"]
        return []

    def scrub(self, text: str) -> str:
        for secret in self.secrets():
            text = text.replace(secret, "***")
        return text


def version() -> tuple[int, int, int] | None:
    """restic's version on this machine, or None when it is not there."""
    path = shutil.which(BINARY)
    if path is None:
        return None
    try:
        out = subprocess.run([path, "version"], capture_output=True, text=True,
                             timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"restic (\d+)\.(\d+)\.(\d+)", out)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def version_text() -> str | None:
    v = version()
    return ".".join(map(str, v)) if v else None


def require() -> None:
    v = version()
    if v is None:
        raise ResticError("restic is not installed on this machine", "missing", 503)
    if v[:2] < MIN_VERSION:
        raise ResticError(f"restic {'.'.join(map(str, v))} is too old: "
                          f"{'.'.join(map(str, MIN_VERSION))} or newer is needed", "old", 503)


def last_line(text: str) -> str:
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    for line in lines:
        if line.startswith("Fatal:"):
            return line[len("Fatal:"):].strip()[:SAID]
    return (lines[-1] if lines else "")[:SAID]


async def run(where: Where, *args: str, stdin: Path | None = None,
              timeout: float = QUICK) -> tuple[int, bytes, str]:
    """(exit code, what it wrote, what it said -- scrubbed). Never through
    a shell; the secrets are in its environment only."""
    path = shutil.which(BINARY)
    if path is None:
        raise ResticError("restic is not installed on this machine", "missing", 503)
    handle = open(stdin, "rb") if stdin is not None else None
    try:
        proc = await asyncio.create_subprocess_exec(
            path, *where.options(), *args, env=where.env(),
            stdin=handle if handle is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise ResticError(f"restic {args[0]} took longer than {int(timeout)} seconds",
                              "timeout") from None
        except asyncio.CancelledError:
            proc.kill()
            await proc.wait()
            raise
    finally:
        if handle is not None:
            handle.close()
    return proc.returncode or 0, out, where.scrub(err.decode(errors="replace"))


async def must(where: Where, *args: str, stdin: Path | None = None,
               timeout: float = QUICK) -> bytes:
    code, out, err = await run(where, *args, stdin=stdin, timeout=timeout)
    if code != 0:
        if "wrong password" in err.lower():
            raise ResticError("the key does not open the backups kept there", "password")
        raise ResticError(f"restic {args[0]}: {last_line(err) or f'exit {code}'}")
    return out


async def ready(where: Where, *, make: bool) -> str:
    """Open the repository, or make it when there is none and `make`.
    "opened" or "made"; ResticError says which of the ways it went wrong."""
    code, _out, err = await run(where, "cat", "config")
    if code == 0:
        return "opened"
    low = err.lower()
    if code == 12 or "wrong password" in low or "no key found" in low:
        raise ResticError("the key does not open the backups kept there", "password")
    absent = (code == 10 or "is there a repository at the following location" in low
              or "repository does not exist" in low)
    if not absent:
        raise ResticError(f"the storage could not be read: {last_line(err) or f'exit {code}'}")
    if not make:
        raise ResticError("there are no backups kept there yet", "absent", 404)
    await must(where, "init")
    return "made"


def lines(out: bytes) -> list[dict[str, Any]]:
    found = []
    for raw in out.decode(errors="replace").splitlines():
        raw = raw.strip()
        if raw.startswith("{"):
            try:
                found.append(json.loads(raw))
            except ValueError:
                pass
    return found


def summary(out: bytes) -> dict[str, Any]:
    """The summary of `backup --json`: its snapshot, what it added."""
    for item in reversed(lines(out)):
        if item.get("message_type") == "summary":
            return {"snapshot": str(item.get("snapshot_id") or "")[:64],
                    "files": int(item.get("total_files_processed") or 0),
                    "bytes": int(item.get("total_bytes_processed") or 0),
                    "added": int(item.get("data_added") or 0),
                    "seconds": round(float(item.get("total_duration") or 0), 1)}
    raise ResticError("restic did not say what it backed up")


async def snapshots(where: Where, *args: str) -> list[dict[str, Any]]:
    out = await must(where, "snapshots", "--json", *args)
    try:
        got = json.loads(out.decode() or "[]")
    except ValueError:
        raise ResticError("restic's list of backups could not be read") from None
    return got if isinstance(got, list) else []


def retention(daily: int, weekly: int, monthly: int) -> list[str]:
    """forget's policy: each server (each of the panel's kinds) is its own group."""
    return ["--group-by", "host,tags", "--keep-daily", str(max(1, int(daily))),
            "--keep-weekly", str(max(0, int(weekly))),
            "--keep-monthly", str(max(0, int(monthly)))]
