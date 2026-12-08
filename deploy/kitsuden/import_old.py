#!/usr/bin/env python3
"""Carry an old BlessForge install into Kitsuden, by copying.

The old panel keeps everything in one folder (on CasaOS,
/DATA/AppData/blessforge):

    postgres/   the database: accounts, servers, racks, schedules, history
    data/       the panel's own folder: its state, uploads, exports, undo history
    agent/      the node agent's records: one file per server, world backups
    servers/    one folder per server: the worlds, mods and configs themselves
    node/       the agent's token          (not copied: Kitsuden writes a new one)
    redis/      the job queue              (not copied: it starts empty)

This program copies the first four into Kitsuden's own folder and checks
every copied file against the original by SHA-256. It is what the `import`
service of deploy/kitsuden/docker-compose.yml runs before anything else
starts, and it can be run by hand:

    python3 import_old.py inspect --old /DATA/AppData/blessforge
    python3 import_old.py run     --old /DATA/AppData/blessforge --new /DATA/AppData/kitsuden
    python3 import_old.py verify  --old /DATA/AppData/blessforge --new /DATA/AppData/kitsuden

What it promises:

  * The old install is only ever READ. Every file is opened read-only and the
    compose file mounts the folder read-only as well. Nothing is moved,
    renamed or deleted there. Deleting it afterwards is yours to do.
  * A part (the database, one server) appears in Kitsuden only once it is
    complete and has been checked. It is copied into a staging folder first
    and moved into place in one step, so a copy that was cut short never
    looks like a server.
  * Running it again is safe. Parts already brought over are left alone; a
    part that was cut short carries on where it stopped.
  * It never copies over a Kitsuden install that is already in use.
  * The old install has to be stopped, because a database or a world that is
    being written while it is copied cannot be trusted. It refuses rather
    than guess, and only stops the old containers itself when told to
    (IMPORT_STOP_OLD=yes); it never removes them.

Standard library only, so it runs on the machine itself as well as in the
image.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import secrets
import shutil
import socket
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ImportError:                                    # pragma: no cover - Python < 3.11
    tomllib = None

# The Postgres the Kitsuden compose file runs. A data folder is only readable
# by the major version that wrote it, so anything else is refused, not tried.
POSTGRES_MAJOR = "16"
POSTGRES_UID = 70                  # the `postgres` user of postgres:16-alpine
APP_UID = 1000                     # the user the panel, the worker and the agent run as

CHUNK = 4 * 1024 * 1024
JOURNAL = "journal.json"

# Top-level folders that are rebuilt by themselves and not worth carrying.
SKIP_IN_DATA = {"cache"}
SKIP_IN_AGENT = {"cache", "restic-cache", "drill", "tls"}

# What the old compose file called its containers. The compose project label
# is the real test; the names catch an install made some other way.
OLD_NAMES = {"blessforge", "blessforge-worker", "blessforge-agent",
             "blessforge-postgres", "blessforge-redis", "blessforge-public"}
# Old settings worth knowing about, and safe to print.
PLAIN_SETTINGS = ("GAME_PORT_RANGE", "TZ", "MODRINTH_ENABLED", "OLLAMA_URL",
                  "OLLAMA_LOCAL_URL", "AI_MODEL", "AI_ENABLED", "AI_TIMEOUT",
                  "HOST_RAM_GB", "HOST_CPU_COUNT", "DOWNLOAD_CONCURRENCY",
                  "SERVER_READY_TIMEOUT", "WORKER_CONCURRENCY")


class Problem(Exception):
    """Something the person running this has to put right. The text says what."""


def say(text: str = "") -> None:
    print(text, flush=True)


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


def yes(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "yes", "true", "on")


# --- settings ----------------------------------------------------------------------


@dataclass
class Settings:
    old: Path                       # the old install's folder, as this program sees it
    new: Path                       # Kitsuden's folder, as this program sees it
    old_host: str = ""              # the same two, as the machine itself names them:
    new_host: str = ""              # what Docker reports, and what the messages say
    project: str = "blessforge"     # the old compose project
    stop_old: bool = False
    assume_stopped: bool = False
    verify: str = "full"            # full: SHA-256 of every file; size: sizes only
    skip_backups: bool = False
    db_password: str = ""           # the old database password, when Docker cannot say
    sock: str = "/var/run/docker.sock"

    def __post_init__(self) -> None:
        self.old, self.new = Path(self.old), Path(self.new)
        self.old_host = (self.old_host or str(self.old)).rstrip("/")
        self.new_host = (self.new_host or str(self.new)).rstrip("/")
        if self.verify not in ("full", "size"):
            raise Problem("IMPORT_VERIFY is 'full' or 'size'.")

    @property
    def work(self) -> Path:
        return self.new / ".import"


# --- Docker, over its socket -------------------------------------------------------


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class Docker:
    """The three calls this needs: list containers, read one, stop one."""

    def __init__(self, sock: str):
        self.sock = sock

    def available(self) -> bool:
        """True when the socket is there AND answers: a socket this user may
        not open is the same as none."""
        try:
            if not stat.S_ISSOCK(os.stat(self.sock).st_mode):
                return False
            self._call("GET", "/version", timeout=5)
            return True
        except (OSError, Problem, ValueError):
            return False

    def _call(self, method: str, path: str, timeout: float = 30):
        conn = _UnixConnection(self.sock, timeout)
        try:
            conn.request(method, path)
            resp = conn.getresponse()
            body = resp.read()
        except (http.client.HTTPException, socket.timeout) as e:
            raise Problem(f"Docker did not answer {method} {path}: {e}") from e
        finally:
            conn.close()
        if resp.status >= 400:
            raise Problem(f"Docker answered {resp.status} to {method} {path}: "
                          f"{body[:200].decode('utf-8', 'replace')}")
        return json.loads(body) if body else None

    def containers(self) -> list[dict]:
        return self._call("GET", "/containers/json?all=1") or []

    def inspect(self, ident: str) -> dict:
        return self._call("GET", f"/containers/{ident}/json") or {}

    def stop(self, ident: str, seconds: int) -> None:
        self._call("POST", f"/containers/{ident}/stop?t={seconds}", timeout=seconds + 30)


def _name(item: dict) -> str:
    names = item.get("Names") or []
    return (names[0] if names else item.get("Id", "")[:12]).lstrip("/")


def _under(path: str, root: str) -> bool:
    path, root = path.rstrip("/"), root.rstrip("/")
    return path == root or path.startswith(root + "/")


def old_containers(docker: Docker, s: Settings) -> dict:
    """The old install's containers: {"stack": [...], "games": [...]}, each
    entry {"id", "name", "running", "service"}. A game container is the old
    install's when the folder it mounts is inside the old install's folder,
    which is what tells it from one Kitsuden started."""
    stack, games = [], []
    for item in docker.containers():
        labels = item.get("Labels") or {}
        name = _name(item)
        entry = {"id": item.get("Id", ""), "name": name,
                 "running": (item.get("State") or "") in ("running", "restarting", "paused"),
                 # Its part in the old install: the compose label, or what
                 # its name says when it was started some other way.
                 "service": labels.get("com.docker.compose.service")
                 or ("blessforge" if name == "blessforge"
                     else name.removeprefix("blessforge-"))}
        if labels.get("com.docker.compose.project") == s.project or name in OLD_NAMES:
            stack.append(entry)
        elif "io.blessforge.server" in labels:
            sources = [m.get("Source", "") for m in item.get("Mounts") or []]
            if any(_under(src, s.old_host) for src in sources):
                games.append(entry)
    return {"stack": stack, "games": games}


def _env_of(info: dict) -> dict:
    out = {}
    for line in (info.get("Config") or {}).get("Env") or []:
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    return out


def old_settings(docker: Docker, found: dict) -> dict:
    """What the old containers were started with: the settings worth
    carrying, and where each of them keeps its files on this machine."""
    out = {"env": {}, "mounts": {}}
    # Which container's folder is which part. Each is asked of the one
    # service that owns it: Redis keeps its own files at /data too, and the
    # image gives every container an unnamed volume there unless a folder is
    # mounted over it.
    wanted = {("blessforge", "/data"): "data",
              ("postgres", "/var/lib/postgresql/data"): "postgres",
              ("agent", "/var/lib/blessforge-agent"): "agent"}
    for entry in found["stack"]:
        info = docker.inspect(entry["id"])
        env = _env_of(info)
        # The panel's settings win where two containers disagree.
        for key, value in env.items():
            if key not in out["env"] or entry["service"] == "blessforge":
                out["env"][key] = value
        if entry["service"] == "postgres" and env.get("POSTGRES_PASSWORD"):
            out["db_password"] = env["POSTGRES_PASSWORD"]
        for mount in info.get("Mounts") or []:
            if mount.get("Type", "bind") != "bind":
                continue
            dest = mount.get("Destination", "")
            part = wanted.get((entry["service"], dest))
            if part:
                out["mounts"][part] = mount.get("Source", "")
            elif entry["service"] == "agent" and dest == env.get("LOCAL_SERVERS_ROOT"):
                out["mounts"]["servers"] = mount.get("Source", "")
    out.setdefault("db_password", out["env"].get("POSTGRES_PASSWORD", ""))
    return out


# --- reading the old install -------------------------------------------------------


def tree_size(root: Path, skip: set[str] = frozenset(),
              unreadable: list | None = None) -> tuple[int, int]:
    """(files, bytes) under `root`, leaving out the named top-level folders.
    A folder that cannot be opened stops everything, unless `unreadable` is
    given: then it is noted there and passed over (a look without root)."""
    files = size = 0
    try:
        if not root.is_dir():
            return 0, 0
    except OSError:
        pass
    stack = [(root, True)]
    while stack:
        folder, top = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError as e:
            if unreadable is not None:
                unreadable.append(str(folder))
                continue
            raise Problem(f"{folder} cannot be read: {e.strerror}. Run this as root.") from e
        for entry in entries:
            if top and entry.name in skip:
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append((Path(entry.path), False))
            elif entry.is_file(follow_symlinks=False):
                files += 1
                size += entry.stat(follow_symlinks=False).st_size
            elif entry.is_symlink():
                files += 1
    return files, size


def read_servers(old: Path, unreadable: list | None = None) -> list[dict]:
    """Every server the old agent knows, with the size of its folder."""
    out = []
    specs = old / "agent" / "servers"
    seen = set()
    for path in sorted(specs.glob("*.json")) if specs.is_dir() else []:
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
            uuid = str(spec["uuid"])
        except (ValueError, KeyError, OSError):
            continue
        files, size = tree_size(old / "servers" / uuid, unreadable=unreadable)
        seen.add(uuid)
        out.append({"uuid": uuid, "name": str(spec.get("name") or uuid),
                    "port": spec.get("port"), "memory_mb": spec.get("memory_mb"),
                    "auto_start": bool(spec.get("auto_start")),
                    "has_folder": (old / "servers" / uuid).is_dir(),
                    "files": files, "bytes": size})
    # A folder with no record: copied all the same, and said out loud.
    root = old / "servers"
    for entry in sorted(os.scandir(root), key=lambda e: e.name) if root.is_dir() else []:
        if entry.is_dir(follow_symlinks=False) and entry.name not in seen \
                and not entry.name.startswith("."):
            files, size = tree_size(Path(entry.path), unreadable=unreadable)
            out.append({"uuid": entry.name, "name": "(a folder with no server record)",
                        "port": None, "memory_mb": None, "auto_start": False,
                        "has_folder": True, "orphan": True, "files": files, "bytes": size})
    return out


def inspect_old(s: Settings, docker: Docker | None, *, strict: bool = True) -> dict:
    """Everything there is to know before copying. Reads only. `strict`
    False is a look by somebody who is not root: what cannot be opened is
    listed instead of stopping the look."""
    old = s.old
    unreadable: list | None = None if strict else []
    rep: dict = {"old": s.old_host, "kind": "none", "servers": [], "parts": {},
                 "blockers": [], "warnings": [], "settings": {}, "running": [],
                 "unreadable": [], "docker": bool(docker and docker.available())}
    if not old.is_dir() or not any(old.iterdir()):
        return rep
    version_file = old / "postgres" / "PG_VERSION"
    major = None
    try:
        there = version_file.is_file()
        if there:
            major = version_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as e:
        # The database's folder belongs to Postgres's own user and nobody else.
        if strict:
            raise Problem(f"{old / 'postgres'} cannot be read: {e.strerror}. "
                          "Run this as root.") from e
        there, major = True, "?"
        rep["unreadable"].append(str(old / "postgres"))
    if not there:
        if (old / "data" / "state" / "users.json").is_file():
            rep["kind"] = "before-2.2"
            rep["blockers"].append(
                "This install is from before BlessForge 2.2: its servers are kept by "
                "Crafty, not by BlessForge. Move them with the Crafty import instead "
                "(README, \"Updating from 2.1\").")
        else:
            rep["kind"] = "unknown"
            rep["blockers"].append(
                f"{s.old_host} has no postgres/ folder, so it is not a BlessForge 2.2 "
                "install laid out the usual way. If the old install keeps its folders "
                "somewhere else, give the import that folder instead.")
        return rep
    rep["kind"] = "blessforge"
    rep["postgres"] = major
    if major not in (POSTGRES_MAJOR, "?"):
        rep["blockers"].append(
            f"The old database was written by Postgres {major}; Kitsuden runs Postgres "
            f"{POSTGRES_MAJOR}, which cannot open it as it is.")

    # Where the old agent says its servers are, from its own config file.
    toml_path = old / "node" / "agent.toml"
    if toml_path.is_file() and tomllib is not None:
        try:
            raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
            agent = dict(raw.get("agent") or raw)
        except (ValueError, OSError):
            agent = {}
        root = str(agent.get("servers_root") or "").rstrip("/")
        if root and root != f"{s.old_host}/servers":
            rep["blockers"].append(
                f"The old agent keeps its servers in {root}, which is not "
                f"{s.old_host}/servers. Give the import the folder that holds them.")
        if agent.get("backups_root"):
            rep["warnings"].append(
                f"World backups are kept in {agent['backups_root']}, outside the old "
                "install's folder. They are not copied; they stay where they are.")

    found = {"stack": [], "games": []}
    if rep["docker"]:
        found = old_containers(docker, s)
        facts = old_settings(docker, found)
        rep["settings"] = facts
        for part, source in sorted(facts["mounts"].items()):
            if source.rstrip("/") != f"{s.old_host}/{part}":
                rep["blockers"].append(
                    f"The old install keeps its {part} folder at {source}, not at "
                    f"{s.old_host}/{part}. Give the import the folder the old install "
                    "really uses.")
        rep["running"] = [c["name"] for c in found["games"] + found["stack"] if c["running"]]
    elif not s.assume_stopped and major != "?" \
            and (old / "postgres" / "postmaster.pid").exists():
        rep["running"] = ["the old database (postgres/postmaster.pid is there)"]
    rep["containers"] = found

    rep["servers"] = read_servers(old, unreadable)
    for server in rep["servers"]:
        if not server["has_folder"]:
            rep["warnings"].append(
                f"{server['name']} ({server['uuid']}) has a record but no folder. "
                "Its record is carried over; there are no files to copy.")
    rep["parts"] = {
        "database": tree_size(old / "postgres", unreadable=unreadable),
        "panel data": tree_size(old / "data", SKIP_IN_DATA, unreadable),
        "node records and backups": tree_size(
            old / "agent", SKIP_IN_AGENT | ({"backups"} if s.skip_backups else set()),
            unreadable),
        "servers": (sum(x["files"] for x in rep["servers"]),
                    sum(x["bytes"] for x in rep["servers"])),
    }
    rep["bytes"] = sum(size for _, size in rep["parts"].values())
    rep["unreadable"] += unreadable or []
    return rep


def print_report(rep: dict, s: Settings) -> None:
    if rep["kind"] == "none":
        say(f"There is no old install at {s.old_host}.")
        return
    say(f"The old install at {s.old_host}")
    if rep["kind"] != "blessforge":
        for line in rep["blockers"]:
            say(f"  ! {line}")
        return
    say(f"  database: Postgres {rep.get('postgres')}")
    servers = rep["servers"]
    say(f"  servers:  {len(servers)}")
    for x in servers:
        port = f"port {x['port']}" if x["port"] else "no port"
        auto = ", starts by itself" if x["auto_start"] else ""
        say(f"    {x['name']}: {x['files']} files, {human(x['bytes'])}, {port}{auto}")
        say(f"      {x['uuid']}")
    say("  to copy:")
    for part, (files, size) in rep["parts"].items():
        say(f"    {part}: {files} files, {human(size)}")
    say(f"    in all: {human(rep['bytes'])}")
    if rep["docker"]:
        state = ", ".join(rep["running"]) if rep["running"] else "nothing"
        say(f"  running now: {state}")
    else:
        say("  Docker's socket is not here, so whether the old install is running was "
            "judged from its files alone.")
    if rep["unreadable"]:
        say(f"  {len(rep['unreadable'])} folders could not be opened without root (the "
            "database's among them, usually), so the sizes above leave them out.")
    for line in rep["warnings"]:
        say(f"  note: {line}")
    for line in rep["blockers"]:
        say(f"  ! {line}")


# --- copying -----------------------------------------------------------------------


@dataclass
class Tally:
    files: int = 0
    bytes: int = 0
    kept: int = 0                    # already there from an earlier run
    special: list[str] = field(default_factory=list)


def _own(path: str, st: os.stat_result, *, link: bool = False) -> None:
    try:
        os.chown(path, st.st_uid, st.st_gid, follow_symlinks=not link)
    except (PermissionError, NotImplementedError):
        pass                         # not root: the copy is ours, which a test wants
    if not link:
        os.chmod(path, stat.S_IMODE(st.st_mode))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def _copy_file(src: str, dst: str, st: os.stat_result, hashing: bool) -> str:
    """Copy one file; the SHA-256 of what was READ, so the check afterwards
    compares the copy with the original and not with itself."""
    digest = hashlib.sha256() if hashing else None
    tmp = dst + ".kitsuden-part"
    fd = os.open(src, os.O_RDONLY)
    try:
        with os.fdopen(fd, "rb", buffering=0) as fin, open(tmp, "wb") as fout:
            while True:
                block = fin.read(CHUNK)
                if not block:
                    break
                fout.write(block)
                if digest:
                    digest.update(block)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, dst)
    _own(dst, st)
    return digest.hexdigest() if digest else ""


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY)
    with os.fdopen(fd, "rb", buffering=0) as fh:
        while True:
            block = fh.read(CHUNK)
            if not block:
                return digest.hexdigest()
            digest.update(block)


def walk(root: Path, skip: set[str]):
    """Every entry under root as (relative path, DirEntry), folders before
    what is in them, leaving out the named top-level folders."""
    stack = [("", root)]
    while stack:
        rel, folder = stack.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError as e:
            raise Problem(f"{folder} cannot be read: {e.strerror}. Run this as root.") from e
        for entry in entries:
            if not rel and entry.name in skip:
                continue
            sub = f"{rel}/{entry.name}" if rel else entry.name
            yield sub, entry
            if entry.is_dir(follow_symlinks=False):
                stack.append((sub, Path(entry.path)))


def copy_tree(src: Path, dst: Path, skip: set[str], s: Settings) -> tuple[Tally, dict]:
    """Copy src into dst. Returns the tally and {relative path: (size,
    mtime_ns, sha256 of the original)} for every regular file."""
    tally, seen = Tally(), {}
    hashing = s.verify == "full"
    dst.mkdir(parents=True, exist_ok=True)
    folders = [("", os.stat(src))]
    for rel, entry in walk(src, skip):
        target = os.path.join(dst, rel)
        st = entry.stat(follow_symlinks=False)
        if entry.is_symlink():
            link = os.readlink(entry.path)
            if os.path.lexists(target):
                os.unlink(target)
            os.symlink(link, target)
            _own(target, st, link=True)
            tally.files += 1
        elif entry.is_dir(follow_symlinks=False):
            os.makedirs(target, exist_ok=True)
            folders.append((rel, st))
        elif entry.is_file(follow_symlinks=False):
            try:
                have = os.stat(target, follow_symlinks=False)
            except OSError:
                have = None
            if (have is not None and stat.S_ISREG(have.st_mode)
                    and have.st_size == st.st_size and have.st_mtime_ns == st.st_mtime_ns):
                tally.kept += 1          # an earlier run got this far; checked below
                seen[rel] = (st.st_size, st.st_mtime_ns, "")
            else:
                seen[rel] = (st.st_size, st.st_mtime_ns,
                             _copy_file(entry.path, target, st, hashing))
            tally.files += 1
            tally.bytes += st.st_size
        else:
            tally.special.append(rel)    # a socket or a pipe: nothing to copy
    # Folders last and deepest first, so writing into one does not undo its time.
    for rel, st in sorted(folders, key=lambda f: -f[0].count("/") - bool(f[0])):
        _own(os.path.join(dst, rel) if rel else str(dst), st)
    return tally, seen


def drop_leftovers(src: Path, dst: Path, skip: set[str]) -> int:
    """Remove from the STAGING copy whatever the original does not hold: a
    half-written file from a run that was cut short, or a file the old
    install has since dropped. Only ever called on staging."""
    wanted = {rel for rel, _ in walk(src, skip)}
    extra = [rel for rel, _ in walk(dst, set()) if rel not in wanted]
    for rel in sorted(extra, key=lambda r: -r.count("/")):
        path = os.path.join(dst, rel)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.lexists(path):
            os.unlink(path)
    return len(extra)


def check_tree(src: Path, dst: Path, skip: set[str], seen: dict, s: Settings) -> list[str]:
    """Compare the copy with the original. Returns the manifest lines
    ("<sha256>  <path>"); raises Problem naming what differs."""
    wrong, manifest = [], []
    count = 0
    for rel, entry in walk(src, skip):
        target = os.path.join(dst, rel)
        st = entry.stat(follow_symlinks=False)
        if entry.is_symlink():
            if not os.path.islink(target) or os.readlink(target) != os.readlink(entry.path):
                wrong.append(f"{rel}: the link differs")
            continue
        if entry.is_dir(follow_symlinks=False):
            if not os.path.isdir(target):
                wrong.append(f"{rel}: the folder is missing")
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        count += 1
        was = seen.get(rel)
        if was is not None and (was[0], was[1]) != (st.st_size, st.st_mtime_ns):
            raise Problem(
                f"{entry.path} changed while it was being copied, so the old install is "
                "still being written to. Stop it completely and run the import again.")
        try:
            have = os.stat(target, follow_symlinks=False)
        except OSError:
            wrong.append(f"{rel}: missing from the copy")
            continue
        if have.st_size != st.st_size:
            wrong.append(f"{rel}: {have.st_size} bytes in the copy, {st.st_size} in the original")
            continue
        if s.verify == "full":
            original = (was[2] if was else "") or sha256_of(entry.path)
            copied = sha256_of(target)
            if original != copied:
                wrong.append(f"{rel}: the copy's contents differ from the original")
                continue
            manifest.append(f"{original}  {rel}")
        else:
            manifest.append(f"size:{st.st_size}  {rel}")
        if len(wrong) >= 20:
            break
    if wrong:
        raise Problem("The copy does not match the original:\n    " + "\n    ".join(wrong))
    if count != len(seen):
        raise Problem(
            f"{src} holds {count} files now and held {len(seen)} when it was copied, so "
            "the old install is still being written to. Stop it completely and run the "
            "import again.")
    return manifest


# --- the journal -------------------------------------------------------------------


def read_journal(s: Settings) -> dict:
    try:
        return json.loads((s.work / JOURNAL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _empty(path: Path) -> bool:
    return path.is_dir() and not any(path.iterdir())


@dataclass
class Part:
    key: str                         # the journal's name for it
    label: str                       # how it is spoken of
    src: Path
    dst: Path
    skip: set[str] = field(default_factory=set)
    merge: bool = False              # dst may already hold other things (the panel's folders)


def plan_parts(s: Settings, rep: dict) -> list[Part]:
    parts = [
        Part("postgres", "the database", s.old / "postgres", s.new / "postgres"),
        Part("data", "the panel's own data", s.old / "data", s.new / "data", set(SKIP_IN_DATA)),
        Part("agent", "the node's records and world backups", s.old / "agent", s.new / "agent",
             SKIP_IN_AGENT | ({"backups"} if s.skip_backups else set())),
    ]
    for server in rep["servers"]:
        if server["has_folder"]:
            parts.append(Part(f"server:{server['uuid']}", f"{server['name']}",
                              s.old / "servers" / server["uuid"],
                              s.new / "servers" / server["uuid"]))
    return [p for p in parts if p.src.is_dir()]


def bring(part: Part, s: Settings, journal: dict) -> dict:
    """Copy one part into staging, check it, and move it into place."""
    done = journal.setdefault("parts", {})
    if done.get(part.key, {}).get("state") == "done":
        if part.dst.is_dir():
            return done[part.key]
        raise Problem(
            f"{part.dst} was brought over by an earlier run and is not there any more. "
            f"If that is what you want, delete {s.new_host}/.import and run the import again.")
    if part.dst.exists() and not _empty(part.dst):
        raise Problem(
            f"{part.dst} already exists and this import did not put it there. Nothing "
            "is copied over a folder that is in use.")
    stage = s.work / "stage" / part.key.replace(":", "-")
    started = time.time()
    if stage.is_dir():
        drop_leftovers(part.src, stage, part.skip)
    tally, seen = copy_tree(part.src, stage, part.skip, s)
    os.sync()
    manifest = check_tree(part.src, stage, part.skip, seen, s)
    listing = s.work / "manifests" / (part.key.replace(":", "-") + ".sha256")
    listing.parent.mkdir(parents=True, exist_ok=True)
    listing.write_text("\n".join(sorted(manifest, key=lambda line: line.split("  ", 1)[1]))
                       + ("\n" if manifest else ""), encoding="utf-8")
    part.dst.parent.mkdir(parents=True, exist_ok=True)
    if part.dst.exists():
        part.dst.rmdir()             # empty: Docker makes mount points ahead of time
    os.replace(stage, part.dst)
    entry = {"state": "done", "files": tally.files, "bytes": tally.bytes,
             "seconds": round(time.time() - started, 1), "checked": s.verify,
             "skipped_special": tally.special[:50]}
    done[part.key] = entry
    write_json(s.work / JOURNAL, journal)
    return entry


# --- the secrets Kitsuden starts with ----------------------------------------------


def _secret_file(path: Path, value: str, uid: int, mode: int = 0o400) -> None:
    """A file only `uid` can read. The secrets folder itself has to let two
    different users in (the app's and Postgres's), so it is the files that
    are closed, one owner each."""
    if not path.parent.is_dir():
        path.parent.mkdir(parents=True)
        os.chmod(path.parent, 0o755)
    tmp = path.with_name(path.name + ".tmp")
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    try:
        os.chown(tmp, uid, uid)
    except (PermissionError, NotImplementedError):
        pass
    os.replace(tmp, path)


def write_db_password(s: Settings, value: str) -> None:
    """Two copies of one password: the panel and the worker read theirs as
    uid 1000, Postgres reads its own as its own user, and nobody else can."""
    _secret_file(s.new / "secrets" / "db-password", value, APP_UID)
    _secret_file(s.new / "secrets" / "db-password.pg", value, POSTGRES_UID)


def ensure_db_password(s: Settings) -> bool:
    """A new install with no password yet gets a random one. True if made."""
    if (s.new / "secrets" / "db-password").is_file():
        return False
    write_db_password(s, secrets.token_urlsafe(24))
    return True


def carry_settings(s: Settings, rep: dict) -> list[str]:
    """Bring over the old install's secrets, and list its other settings.
    Returns the lines for the report. No secret is ever printed."""
    env = (rep.get("settings") or {}).get("env") or {}
    lines = []
    key = (env.get("CURSEFORGE_API_KEY") or "").strip()
    packed = (env.get("CURSEFORGE_API_KEY_B64") or "").strip()
    if packed:
        try:
            key = base64.b64decode(packed, validate=True).decode("utf-8").strip() or key
        except (ValueError, UnicodeDecodeError):
            pass
    if key:
        _secret_file(s.new / "secrets" / "curseforge-key", key, APP_UID)
        lines.append("The CurseForge key was carried over (secrets/curseforge-key).")
    else:
        lines.append("No CurseForge key was found on the old install. Set "
                     "CURSEFORGE_API_KEY_B64 in the Kitsuden compose file.")
    secret = (env.get("BLESSFORGE_SECRET") or "").strip()
    if secret:
        # The old panel was given its secret as a setting. Kitsuden reads the
        # same secret from its state folder, so node tokens still decrypt.
        _secret_file(s.new / "data" / "state" / "secret.key", secret, APP_UID, 0o600)
        lines.append("The old install's app secret was carried over.")
    plain = [f"{name}={env[name]}" for name in PLAIN_SETTINGS if env.get(name)]
    if plain:
        (s.work / "old-settings.txt").write_text(
            "The old install's settings. Set any you still want in the Kitsuden "
            "compose file.\n\n" + "\n".join(plain) + "\n", encoding="utf-8")
        lines.append("The old install's other settings are listed in "
                     f"{s.new_host}/.import/old-settings.txt:")
        lines.extend(f"    {line}" for line in plain)
    if env.get("OLLAMA_API_KEY"):
        lines.append("The old install had an OLLAMA_API_KEY. Set it again in the "
                     "Kitsuden compose file if you use the assistant.")
    return lines


# --- the whole import --------------------------------------------------------------


def stop_old(docker: Docker, found: dict) -> None:
    """Stop the old install's containers: the game servers first and with
    time to save, then the panel's own. They are stopped, never removed."""
    order = {"blessforge": 0, "public": 0, "worker": 1, "agent": 2, "redis": 3, "postgres": 4}
    for entry in found["games"]:
        if entry["running"]:
            say(f"  stopping {entry['name']} (up to two minutes to save its world)")
            docker.stop(entry["id"], 120)
    for entry in sorted(found["stack"], key=lambda e: order.get(e["service"], 2)):
        if entry["running"]:
            say(f"  stopping {entry['name']}")
            docker.stop(entry["id"], 60)


def run_import(s: Settings, docker: Docker | None = None) -> int:
    docker = docker if docker is not None else Docker(s.sock)
    journal = read_journal(s)
    say("Kitsuden import")
    if journal.get("finished"):
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(journal["finished"]))
        say(f"The old install was brought over on {when}. Nothing to do.")
        return 0

    rep = inspect_old(s, docker)
    in_use = (s.new / "postgres" / "PG_VERSION").is_file()
    started_here = bool(journal.get("parts"))
    if rep["kind"] == "none":
        made = ensure_db_password(s)
        say(f"There is no old install at {s.old_host}, so there is nothing to bring over."
            + (" A database password was made for this new install." if made else ""))
        return 0
    if in_use and not started_here:
        say(f"Kitsuden already has a database of its own in {s.new_host}, so the old "
            f"install at {s.old_host} was NOT imported: nothing is copied over an "
            "install that is in use. To import it, stop Kitsuden, move "
            f"{s.new_host} out of the way and start again.")
        return 0

    print_report(rep, s)
    if rep["blockers"]:
        raise Problem("The import cannot go ahead:\n    " + "\n    ".join(rep["blockers"]))

    if rep["running"]:
        if s.stop_old and rep["docker"]:
            say("The old install is running. Stopping it, as IMPORT_STOP_OLD asks:")
            stop_old(docker, rep["containers"])
            rep = inspect_old(s, docker)
        if rep["running"]:
            raise Problem(
                "The old install is still running: " + ", ".join(rep["running"]) + ".\n"
                "    A database or a world that is being written cannot be copied safely.\n"
                "    Stop every server in the old panel, then stop the old panel itself\n"
                "    (in CasaOS, or `docker compose -p " + s.project + " stop`), and start\n"
                "    Kitsuden again. Or set IMPORT_STOP_OLD to \"yes\" and the import stops\n"
                "    them for you. Stopping deletes nothing.")

    password = s.db_password or (rep.get("settings") or {}).get("db_password") or ""
    if not password:
        raise Problem(
            "The old database's password could not be read from the old containers.\n"
            "    Set IMPORT_OLD_DB_PASSWORD to the POSTGRES_PASSWORD the old install used.")

    parts = plan_parts(s, rep)
    todo = [p for p in parts if journal.get("parts", {}).get(p.key, {}).get("state") != "done"]
    # Everything that could stand in the way is found before the first file
    # is copied, so a refusal never leaves half an install behind.
    for part in todo:
        if part.dst.exists() and not _empty(part.dst):
            raise Problem(
                f"{part.dst} already exists and this import did not put it there. Nothing "
                "is copied over a folder that is in use.")
    sizes = {p.key: tree_size(p.src, p.skip)[1] for p in todo}
    need = sum(sizes.values())
    s.work.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(s.new).free
    staged = tree_size(s.work / "stage")[1]
    if need - staged > free - 512 * 1024 * 1024:
        raise Problem(
            f"There is not enough room: {human(need - staged)} still has to be copied and "
            f"{s.new_host} has {human(free)} free. The copy is a full second copy until "
            "you delete the old install. Free some space and start again.")

    journal.setdefault("started", time.time())
    journal["old"] = s.old_host
    write_json(s.work / JOURNAL, journal)
    say("")
    say(f"Copying {human(need)} into {s.new_host}. The old install is only read.")
    for part in parts:
        if part not in todo:
            say(f"  already here: {part.label}")
            continue
        say(f"  copying {part.label} ({human(sizes[part.key])})")
        entry = bring(part, s, journal)
        check = "every file checked by SHA-256" if s.verify == "full" else "sizes checked"
        say(f"    done: {entry['files']} files, {check}")
        if entry["skipped_special"]:
            say(f"    left out {len(entry['skipped_special'])} sockets or pipes, which "
                "are not files")

    # The database is a copy of a stopped server's folder. The file that says
    # "a server is running on this folder" is the one thing that must not
    # come along if the old one did not shut down cleanly.
    try:
        (s.new / "postgres" / "postmaster.pid").unlink()
    except FileNotFoundError:
        pass
    write_db_password(s, password)
    notes = carry_settings(s, rep)

    journal["finished"] = time.time()
    journal["servers"] = [{k: x[k] for k in ("uuid", "name", "port", "files", "bytes")}
                          for x in rep["servers"]]
    write_json(s.work / JOURNAL, journal)

    servers = [x for x in rep["servers"] if not x.get("orphan")]
    say("")
    say(f"Done. {len(servers)} servers and the database are now in {s.new_host}.")
    for x in rep["servers"]:
        say(f"  {x['name']}: {x['files']} files, {human(x['bytes'])}")
    for line in notes + rep["warnings"]:
        say(f"  {line}" if not line.startswith("    ") else line)
    say("")
    say("Sign in to Kitsuden with the account you used on the old panel.")
    say(f"The old install was not changed. It is still at {s.old_host}, stopped.")
    say("Keep it until you have opened your servers in Kitsuden and they are right;")
    say("then it is yours to delete. Never start the old panel while Kitsuden runs:")
    say("both would start the same servers on the same ports.")
    return 0


def _manifest(s: Settings, part: Part) -> dict[str, str] | None:
    """What the import wrote down for a part: {path: "<sha256>" or "size:<n>"}.
    None when there is no such list (the import's notes were removed)."""
    listing = s.work / "manifests" / (part.key.replace(":", "-") + ".sha256")
    try:
        lines = listing.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return {rel: mark for mark, _, rel in (line.partition("  ") for line in lines) if rel}


def run_verify(s: Settings) -> int:
    """For the moment before the old install is deleted. Two questions, part
    by part:

    * Is every file the old install holds NOW one that was brought over and
      checked? Each is looked up in the list the import wrote down as it
      checked the copy (and read again in full unless --check size). A file
      that is not in the list, or differs from it, means the old install was
      used after the import.
    * Is what was brought over still in Kitsuden? Kitsuden has been running
      on it, so files that changed or went since are counted, not held
      against it: a database and a game server rewrite and remove their own
      files as they run. A folder that is gone is.
    """
    rep = inspect_old(s, None)
    if rep["kind"] != "blessforge":
        print_report(rep, s)
        return 1
    journal = read_journal(s)
    brought = journal.get("parts", {})
    say(f"Comparing {s.new_host} with the old install at {s.old_host}")
    bad = 0
    for part in plan_parts(s, rep):
        if not part.dst.is_dir() or _empty(part.dst):
            say(f"  MISSING  {part.label}: {part.dst} is not there")
            bad += 1
            continue
        listed = _manifest(s, part) if brought.get(part.key, {}).get("state") == "done" else None
        if listed is None:
            say(f"  MISSING  {part.label}: the import has no record of bringing it over")
            bad += 1
            continue
        strangers = changed_there = files = 0
        gone = changed_here = 0
        for rel, entry in walk(part.src, part.skip):
            if not entry.is_file(follow_symlinks=False):
                continue
            files += 1
            mark = listed.get(rel)
            size = entry.stat(follow_symlinks=False).st_size
            if mark is None:
                strangers += 1
                continue
            if mark.startswith("size:"):
                if mark != f"size:{size}":
                    changed_there += 1
                    continue
            elif s.verify == "full" and sha256_of(entry.path) != mark:
                changed_there += 1
                continue
            target = os.path.join(part.dst, rel)
            if not os.path.isfile(target):
                gone += 1
            elif os.path.getsize(target) != size or (
                    s.verify == "full" and not mark.startswith("size:")
                    and sha256_of(target) != mark):
                changed_here += 1
        if strangers or changed_there:
            what = []
            if strangers:
                what.append(f"{strangers} files that were not there when it was brought over")
            if changed_there:
                what.append(f"{changed_there} that have changed since")
            say(f"  CHANGED  {part.label}: the old install holds {' and '.join(what)}. "
                "It was used after the import, and that is not in Kitsuden.")
            bad += 1
            continue
        since = []
        if changed_here:
            since.append(f"changed {changed_here}")
        if gone:
            since.append(f"removed {gone}")
        note = (f" Kitsuden has {' and '.join(since)} since, as it runs on them."
                if since else "")
        say(f"  ok       {part.label}: all {files} files were brought over and checked.{note}")
    say("Everything the old install holds was brought over and checked." if not bad
        else "Do not delete the old install yet.")
    return 1 if bad else 0


# --- the command line --------------------------------------------------------------


def settings_from(args: argparse.Namespace) -> Settings:
    env = os.environ.get
    return Settings(
        old=args.old or env("IMPORT_OLD", "/old"),
        new=args.new or env("IMPORT_NEW", "/new"),
        old_host=args.old_host or env("IMPORT_OLD_HOST", ""),
        new_host=args.new_host or env("IMPORT_NEW_HOST", ""),
        project=env("IMPORT_OLD_PROJECT", "blessforge"),
        stop_old=args.stop_old or yes(env("IMPORT_STOP_OLD")),
        assume_stopped=yes(env("IMPORT_ASSUME_STOPPED")),
        verify=(args.check or env("IMPORT_VERIFY", "full")).lower(),
        skip_backups=yes(env("IMPORT_SKIP_BACKUPS")),
        db_password=env("IMPORT_OLD_DB_PASSWORD", ""),
        sock=env("IMPORT_DOCKER_SOCK", "/var/run/docker.sock"),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Carry an old BlessForge install into Kitsuden, by copying.")
    ap.add_argument("action", choices=("inspect", "run", "auto", "verify"),
                    help="inspect: look, change nothing. run/auto: copy and check. "
                         "verify: compare the copy with the old install again.")
    ap.add_argument("--old", help="the old install's folder (default: $IMPORT_OLD or /old)")
    ap.add_argument("--new", help="Kitsuden's folder (default: $IMPORT_NEW or /new)")
    ap.add_argument("--old-host", help="what the machine itself calls --old, when this "
                                       "runs in a container")
    ap.add_argument("--new-host", help="the same for --new")
    ap.add_argument("--stop-old", action="store_true",
                    help="stop the old install's containers if they are running")
    ap.add_argument("--check", choices=("full", "size"), help="how the copy is checked")
    ap.add_argument("--json", action="store_true", help="inspect: print JSON")
    args = ap.parse_args(argv)
    try:
        s = settings_from(args)
        if args.action == "inspect":
            rep = inspect_old(s, Docker(s.sock), strict=os.geteuid() == 0)
            if args.json:
                rep.get("settings", {}).pop("env", None)        # never print settings
                rep.get("settings", {}).pop("db_password", None)
                say(json.dumps(rep, indent=2, default=str))
            else:
                print_report(rep, s)
            return 1 if rep["blockers"] else 0
        if args.action == "verify":
            return run_verify(s)
        return run_import(s)
    except Problem as e:
        say("")
        say(f"STOPPED: {e}")
        say("Nothing in the old install was changed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
