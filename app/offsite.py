"""Backups kept off the machine, and the drill that proves they come back.

The launch gate's third part. Until now every backup lived on the disk it
was backing up: a dead disk, a fire or a hosting company closing the
account took the servers and their backups together. Now, every night at
the owner's hour:

  * the panel puts its database (pg_dump, or SQLite's own copy), its own
    folder (DATA_DIR, less the download cache) and its secret into the
    panel's repository, <storage>/panel;
  * each machine's agent (agent/offsite.py) puts every server folder into
    that machine's repository, <storage>/node-<id>;
  * old backups are let go by the owner's rule: so many days, weeks and
    months. On Sundays what was let go leaves the storage (prune).

Everything is encrypted before it leaves (restic, agent/restic.py). The
panel's repository opens with the RECOVERY KEY, made when the owner starts
backups and shown that once; each machine's opens with a key made from it
for that machine alone (`node_password`), so a machine that is broken into
cannot open the panel's backups or another machine's. The recovery key is
the one thing to keep somewhere else: with it and the storage, everything
comes back, without the panel (README.md, "When a machine is lost"). The
panel's secret is in its own backup, so the keys sealed in the database
(app/vault.py) come back with it.

Once a month, after a good night, the DRILL: the newest database copy is
read back and put into a scratch database (or checked, on SQLite), the
panel's secret is read back and compared, the panel's settings folder is
brought back, each machine brings one server back and checks it byte by
byte, and a different twelfth of every repository is read back and
checked. The owner can run either at any time from config, Backups.

Anything that goes wrong is a "backups.alert" (app/staffalerts.py): a part
of a night or a drill that failed, a machine without restic, and nights
with nothing done for STALE_HOURS.
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import hashlib
import hmac
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agent import restic
from agent.offsite import GONE_DAYS
from app import auth, config, db, engine, settings, surfaces, vault
from app.db.models import Meta

log = logging.getLogger("blessforge.offsite")

EVERY = 300                     # seconds between looks at the clock
STALE_HOURS = 36                # nothing done for this long is said
DRILL_DAYS = 30                 # a drill this long after the last
PRUNE_DAY = 6                   # Sunday (UTC): what was let go leaves the storage
POLL = 15                       # seconds between asking a machine how its run goes
NODE_SILENT = 900               # a machine that has not answered for this long is given up
PANEL_HOST = "panel"
DUMP_PG, DUMP_SQLITE, SECRET_FILE = "blessforge.pgdump", "blessforge.sqlite3", "blessforge-secret"
STATUS_KEY, DRILL_KEY, NIGHT_KEY, STARTED_KEY = (
    "offsite.status", "offsite.drill", "offsite.night", "offsite.started")
SLOTS = ("backup.access_key", "backup.secret_key", "backup.node_access_key",
         "backup.node_secret_key", "backup.password")

_lock = asyncio.Lock()


class OffsiteError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- keys ----------------------------------------------------------------------


def recovery_key() -> str:
    """32 letters and digits in eight groups (160 bits): written down or
    kept in a password manager, and typed back in a disaster."""
    raw = base64.b32encode(secrets.token_bytes(20)).decode().lower()
    return "-".join(raw[i:i + 4] for i in range(0, 32, 4))


def node_password(recovery: str, node_id: str) -> str:
    """The key to one machine's repository, made from the recovery key. One
    machine's key says nothing of the recovery key or another's. By hand:
    printf 'blessforge node <id>' | openssl dgst -sha256 -hmac '<recovery key>'"""
    return hmac.new(recovery.encode(), f"blessforge node {node_id}".encode(),
                    hashlib.sha256).hexdigest()


async def _keys() -> dict[str, str | None]:
    # Each by name, so the Keys page can tell (from the code itself) which
    # slots are at work.
    return {"backup.access_key": await vault.use("backup.access_key"),
            "backup.secret_key": await vault.use("backup.secret_key"),
            "backup.node_access_key": await vault.use("backup.node_access_key"),
            "backup.node_secret_key": await vault.use("backup.node_secret_key"),
            "backup.password": await vault.use("backup.password")}


# --- what the owner set ------------------------------------------------------------


async def conf() -> dict[str, Any]:
    v = {key: await settings.get(key) for key in (
        "backup.repository", "backup.region", "backup.hour", "backup.on",
        "backup.keep_daily", "backup.keep_weekly", "backup.keep_monthly")}
    return {"repository": v["backup.repository"], "region": v["backup.region"],
            "hour": v["backup.hour"], "on": v["backup.on"],
            "keep": {"daily": v["backup.keep_daily"], "weekly": v["backup.keep_weekly"],
                     "monthly": v["backup.keep_monthly"]}}


def _cache() -> Path:
    return config.CACHE_DIR / "restic"


def _where(c: dict, keys: dict, part: str, password: str, *, nodes: bool = False
           ) -> restic.Where:
    access, secret = keys["backup.access_key"] or "", keys["backup.secret_key"] or ""
    if nodes and keys["backup.node_access_key"] and keys["backup.node_secret_key"]:
        access, secret = keys["backup.node_access_key"], keys["backup.node_secret_key"]
    return restic.Where(restic.join(c["repository"], part), password, access, secret,
                        c["region"], cache=_cache())


def missing(c: dict, keys: dict, *, started: bool | None) -> list[str]:
    """What stands between the owner and nightly backups, in words.
    `started` None: they are being started now."""
    out = []
    if not c["repository"]:
        out.append("where to keep them: the storage's address")
    elif c["repository"].startswith("s3:") and not (
            keys["backup.access_key"] and keys["backup.secret_key"]):
        out.append("the storage's access key and secret key (under Keys)")
    if restic.version() is None:
        out.append("restic on the panel's machine")
    if started is False:
        out.append("starting them here, which makes the recovery key")
    elif started and not keys["backup.password"]:
        out.append("the recovery key, under Keys (it was taken away after backups started)")
    return out


# --- small state -----------------------------------------------------------------------


async def _get(key: str) -> dict[str, Any]:
    async with db.session() as s:
        row = await s.get(Meta, key)
        return dict(row.value or {}) if row is not None else {}


async def _put(key: str, value: dict[str, Any]) -> None:
    async with db.session() as s:
        row = await s.get(Meta, key, with_for_update=True)
        if row is None:
            s.add(Meta(key=key, value=value))
        else:
            row.value = value


async def _alert(words: str) -> None:
    await auth.audit(actor="blessforge", action="backups.alert", ok=False, detail=words,
                     door=surfaces.DASH)


# --- starting ----------------------------------------------------------------------


async def start(*, by: int | None, username: str) -> dict[str, Any]:
    """Open the panel's repository, or make it. The first time, the recovery
    key is made and returned (the only time it is): otherwise the one under
    Keys is used, and it must open what is already kept there."""
    c, keys = await conf(), await _keys()
    left = missing(c, keys, started=None)
    if left:
        raise OffsiteError("Backups cannot start yet. Missing: " + "; ".join(left) + ".")
    recovery, made_key = keys["backup.password"], False
    if not recovery:
        recovery, made_key = recovery_key(), True
    try:
        how = await restic.ready(_where(c, keys, PANEL_HOST, recovery), make=True)
    except restic.ResticError as e:
        if e.kind == "password":
            raise OffsiteError(
                "This storage already holds backups made with another recovery key. Type "
                "that key under Keys (Backup recovery key), then start again." if made_key
                else "The recovery key under Keys does not open the backups kept in this "
                "storage.", 409) from None
        raise OffsiteError(f"The storage could not be used: {e}", 502) from None
    if made_key:
        await vault.put("backup.password", recovery, by=by)
    await _put(STARTED_KEY, {"at": time.time(), "by": username, "storage": how})
    await auth.audit(actor=username, action="config.backups",
                     detail=f"started backups kept off the machine (the storage was {how}"
                            + ("; a recovery key was made and shown once)" if made_key
                               else "; the recovery key under Keys opens it)"))
    return {"storage": how, "recovery_key": recovery if made_key else None}


# --- a night -----------------------------------------------------------------------


async def _claim_night(day: str) -> bool:
    """Whether tonight's run is this process's: the row moves to today once."""
    try:
        async with db.session() as s:
            if db.dialect() == "sqlite":
                await s.execute(text("UPDATE meta SET key = key WHERE key = ''"))
            row = await s.get(Meta, NIGHT_KEY, with_for_update=True)
            if row is None:
                s.add(Meta(key=NIGHT_KEY, value={"day": day}))
                return True
            if (row.value or {}).get("day") == day:
                return False
            row.value = {"day": day}
            return True
    except IntegrityError:
        return False


def _pg_parts() -> dict[str, Any]:
    from sqlalchemy.engine import make_url
    u = make_url(db.url())
    return {"host": u.host or "127.0.0.1", "port": str(u.port or 5432),
            "user": u.username or "", "password": u.password or "", "db": u.database or ""}


async def _program(*argv: str, env: dict | None = None, timeout: float = 3600,
                   keep: int = restic.SAID) -> tuple[int, str]:
    """A program, never through a shell: (exit code, the last `keep`
    characters of what it said)."""
    path = shutil.which(argv[0])
    if path is None:
        raise OffsiteError(f"{argv[0]} is not installed on the panel's machine", 503)
    proc = await asyncio.create_subprocess_exec(
        path, *argv[1:], env={**os.environ, **(env or {})},
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise OffsiteError(f"{argv[0]} took longer than {int(timeout)} seconds", 504) from None
    return proc.returncode or 0, out.decode(errors="replace")[-keep:]


# The panel's image carries a newer pg_restore than the database may be:
# a newer one sets a parameter first that an older server does not know.
# That refusal alone is not a failed restore; any other error is.
_NEWER_CLIENT = re.compile(r'unrecognized configuration parameter "transaction_timeout"')


def restore_failed(code: int, said: str) -> str | None:
    """Why pg_restore did not put the copy back, or None when it did."""
    if code == 0:
        return None
    ignored = re.search(r"errors ignored on restore: (\d+)", said)
    known = len(_NEWER_CLIENT.findall(said))
    if ignored and known and int(ignored.group(1)) == known:
        return None
    other = [ln.strip() for ln in said.splitlines()
             if "error:" in ln and not _NEWER_CLIENT.search(ln)]
    return (other[0] if other else restic.last_line(said)) or f"exit {code}"


def _pg_env(p: dict) -> dict[str, str]:
    # The password in the environment, not the command line; never a prompt.
    return {"PGPASSWORD": p["password"], "PGCONNECT_TIMEOUT": "20"}


async def _dump(folder: Path) -> Path:
    """The database, copied whole into `folder` while it runs."""
    if db.dialect() == "sqlite":
        target = folder / DUMP_SQLITE
        source = db.url().split("///", 1)[1].split("?", 1)[0]

        def copy() -> None:
            src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
            dst = sqlite3.connect(target)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        await asyncio.to_thread(copy)
        return target
    p = _pg_parts()
    target = folder / DUMP_PG
    # -Z 0: restic compresses, and an uncompressed dump lets it keep the
    # tables that did not change once.
    code, said = await _program(
        "pg_dump", "--format=custom", "--compress=0", "--no-password",
        "-h", p["host"], "-p", p["port"], "-U", p["user"], "-f", str(target), p["db"],
        env=_pg_env(p))
    if code != 0:
        raise OffsiteError("pg_dump: " + (restic.last_line(said) or f"exit {code}"), 502)
    return target


async def _secret_file(folder: Path) -> Path:
    from app import nodes
    path = folder / SECRET_FILE
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(nodes._secret())
    return path


async def _panel(c: dict, keys: dict, prune: bool) -> dict[str, Any]:
    """The panel's three: the database, its folder, its secret."""
    where = _where(c, keys, PANEL_HOST, keys["backup.password"] or "")
    out: dict[str, Any] = {"ok": False}
    await restic.ready(where, make=True)
    await restic.run(where, "unlock")
    folder = Path(tempfile.mkdtemp(prefix="bf-offsite-"))
    try:
        for part, make in (("db", _dump), ("keys", _secret_file)):
            try:
                path = await make(folder)
                got = await restic.must(
                    where, "backup", "--stdin", "--stdin-filename", path.name, "--json",
                    "--host", PANEL_HOST, "--tag", part, stdin=path, timeout=restic.LONG)
                out[part] = {**restic.summary(got), "ok": True}
            except (restic.ResticError, OffsiteError, OSError, sqlite3.Error) as e:
                out[part] = {"ok": False, "error": str(e)[:restic.SAID]}
            finally:
                for leftover in folder.iterdir():
                    leftover.unlink(missing_ok=True)
        excludes = ["--exclude", str(config.CACHE_DIR)]
        if db.dialect() == "sqlite":
            live = db.url().split("///", 1)[1].split("?", 1)[0]
            excludes += ["--exclude", live + "*"]
        try:
            got = await restic.must(where, "backup", str(config.DATA_DIR), "--json",
                                    "--host", PANEL_HOST, "--tag", "files", *excludes,
                                    timeout=restic.LONG)
            out["files"] = {**restic.summary(got), "ok": True}
        except restic.ResticError as e:
            out["files"] = {"ok": False, "error": str(e)[:restic.SAID]}
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    k = c["keep"]
    await restic.must(where, "forget", *restic.retention(k["daily"], k["weekly"], k["monthly"]),
                      timeout=restic.LONG)
    if prune:
        await restic.must(where, "prune", timeout=restic.LONG)
        out["pruned"] = True
    out["ok"] = all(out[p]["ok"] for p in ("db", "keys", "files"))
    return out


def _agents() -> dict[str, Any]:
    return {nid: d for nid, d in engine.drivers().items() if hasattr(d, "offsite_start")}


async def _on_node(nid: str, driver, kind: str, body: dict) -> dict[str, Any]:
    """Start a run on one machine and wait for it. Never raises."""
    try:
        job = str((await driver.offsite_start(kind, body) or {}).get("job_id") or "")
    except Exception as e:              # noqa: BLE001 -- said on the result
        return {"ok": False, "error": f"could not be started: {str(e)[:300]}"}
    if not re.fullmatch(r"[0-9a-f]{12}", job):
        return {"ok": False, "error": "the machine did not say which run it started"}
    silent_since = None
    while True:
        await asyncio.sleep(POLL)
        try:
            record = await driver.offsite_job(job)
            silent_since = None
        except engine.EngineError as e:
            if e.status == 404:
                return {"ok": False, "error": "the machine's agent restarted during the run"}
            silent_since = silent_since or time.time()
            if time.time() - silent_since > NODE_SILENT:
                return {"ok": False, "error": "the machine stopped answering during the run"}
            continue
        if record.get("status") == "running":
            continue
        if record.get("status") == "done":
            result = dict(record.get("result") or {})
            result["ok"] = bool(result.get("ok"))
            if not result["ok"] and kind == "night":
                bad = [s for s in result.get("servers") or [] if not s.get("ok")]
                result["error"] = f"{len(bad)} server(s) could not be backed up: " + \
                    "; ".join(str(s.get("error") or "")[:120] for s in bad[:3])
            return result
        return {"ok": False, "error": str(record.get("error") or "it failed")[:restic.SAID]}


def _node_body(c: dict, keys: dict, nid: str, **more: Any) -> dict[str, Any]:
    where = _where(c, keys, f"node-{nid}", node_password(keys["backup.password"] or "", nid),
                   nodes=True)
    return {"repository": where.repository, "password": where.password,
            "access_key": where.access_key, "secret_key": where.secret_key,
            "region": where.region, **more}


async def _nodes(c: dict, keys: dict, kind: str, **more: Any) -> dict[str, dict]:
    agents = _agents()
    results = await asyncio.gather(*(
        _on_node(nid, d, kind, _node_body(c, keys, nid, **more)) for nid, d in agents.items()))
    return dict(zip(agents, results))


async def night(now: float | None = None, *, force: bool = False) -> dict[str, Any] | None:
    """Tonight's backups, if it is time and this process's turn (or `force`).
    The result, or None when nothing ran."""
    stamp = time.time() if now is None else now
    if _lock.locked():
        return None
    async with _lock:
        day = dt.datetime.fromtimestamp(stamp, dt.timezone.utc)
        if not force and not await _claim_night(day.date().isoformat()):
            return None
        c, keys = await conf(), await _keys()
        was = await _get(STATUS_KEY)
        left = missing(c, keys, started=True)
        if left:
            result = {**was, "at": stamp, "finished": stamp, "ok": False, "running": False,
                      "error": "not set up: " + "; ".join(left)}
            result.pop("panel", None)
            result.pop("nodes", None)
            await _put(STATUS_KEY, result)
            await _alert("Tonight's backups did not run. Missing: " + "; ".join(left) + ".")
            return result
        await _put(STATUS_KEY, {**was, "running": True, "since": stamp})
        prune = day.weekday() == PRUNE_DAY
        result: dict[str, Any] = {"at": stamp, "running": False, "pruned": prune}
        try:
            result["panel"] = await _panel(c, keys, prune)
        except (restic.ResticError, OffsiteError, OSError) as e:
            result["panel"] = {"ok": False, "error": str(e)[:restic.SAID]}
        result["nodes"] = await _nodes(c, keys, "night", keep=c["keep"], prune=prune)
        result["finished"] = time.time()
        result["ok"] = result["panel"]["ok"] and all(n["ok"] for n in result["nodes"].values())
        result["last_ok"] = result["finished"] if result["ok"] else was.get("last_ok")
        result["stale_said"] = None if result["ok"] else was.get("stale_said")
        await _put(STATUS_KEY, result)
        for words in _failures(result):
            await _alert(words)
        return result


def _failures(result: dict[str, Any]) -> list[str]:
    said = []
    panel = result.get("panel") or {}
    if not panel.get("ok"):
        parts = [f"{name} ({panel[p].get('error')})" for p, name in (
            ("db", "the database"), ("files", "the panel's folder"), ("keys", "its secret"))
            if isinstance(panel.get(p), dict) and not panel[p].get("ok")]
        said.append("Tonight's backup of the panel failed: " + (
            "; ".join(parts) if parts else str(panel.get("error") or "")) + ".")
    for nid, n in (result.get("nodes") or {}).items():
        if not n.get("ok"):
            said.append(f"Tonight's backup of machine {nid} failed: {n.get('error')}.")
    return said


# --- the drill -----------------------------------------------------------------------


async def _db_check(path: Path) -> dict[str, Any]:
    """Whether the copy of the database comes back as a database."""
    if path.name == DUMP_SQLITE:
        def look() -> dict[str, Any]:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                fine = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                version = con.execute("SELECT version_num FROM alembic_version").fetchone()
                users = con.execute("SELECT count(*) FROM users").fetchone()[0]
            finally:
                con.close()
            return {"restored": fine, "schema": version[0] if version else None,
                    "accounts": users}
        got = await asyncio.to_thread(look)
        if not got["restored"]:
            raise OffsiteError("the database copy is damaged (SQLite's own check)", 500)
        return got
    p = _pg_parts()
    code, said = await _program("pg_restore", "--list", str(path), timeout=600)
    if code != 0:
        raise OffsiteError("the database copy cannot be read: "
                           + (restic.last_line(said) or f"exit {code}"), 500)
    scratch = f"bf_drill_{secrets.token_hex(4)}"
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.engine import make_url
    admin = create_async_engine(db.url(), isolation_level="AUTOCOMMIT")
    try:
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'CREATE DATABASE "{scratch}"'))
        except Exception:                   # noqa: BLE001 -- a lesser drill, said so
            return {"restored": False, "readable": True,
                    "why": "the database's user may not make a database, so the copy was "
                           "read but not put back: give it CREATEDB for a whole drill"}
        try:
            code, said = await _program(
                "pg_restore", "--no-owner", "--no-privileges", "--no-password",
                "-h", p["host"], "-p", p["port"], "-U", p["user"],
                "-d", scratch, str(path), env=_pg_env(p), keep=65536)
            why = restore_failed(code, said)
            if why:
                raise OffsiteError("the database copy did not go back into a database: "
                                   + why[:300], 500)
            probe = create_async_engine(make_url(db.url()).set(database=scratch))
            try:
                async with probe.connect() as conn:
                    version = (await conn.execute(text(
                        "SELECT version_num FROM alembic_version"))).scalar()
                    users = (await conn.execute(text("SELECT count(*) FROM users"))).scalar()
            finally:
                await probe.dispose()
            return {"restored": True, "schema": version, "accounts": int(users or 0)}
        finally:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch}"'))
    finally:
        await admin.dispose()


async def _drill_panel(c: dict, keys: dict, part: int) -> dict[str, Any]:
    from app import nodes
    where = _where(c, keys, PANEL_HOST, keys["backup.password"] or "")
    await restic.ready(where, make=False)
    out: dict[str, Any] = {}
    folder = Path(tempfile.mkdtemp(prefix="bf-drill-"))
    try:
        # The secret: the copy must be the one the panel runs with.
        secret = await restic.must(where, "dump", "--host", PANEL_HOST, "--tag", "keys",
                                   "latest", "/" + SECRET_FILE)
        out["secret"] = {"ok": hmac.compare_digest(
            hashlib.sha256(secret).digest(), hashlib.sha256(nodes._secret()).digest())}
        if not out["secret"]["ok"]:
            out["secret"]["error"] = "the secret in the backup is not the one the panel runs with"
        # The database: back out, and into a database.
        name = DUMP_SQLITE if db.dialect() == "sqlite" else DUMP_PG
        dumped = folder / name
        code, _out, err = await restic.run(where, "restore", "latest", "--host", PANEL_HOST,
                                           "--tag", "db", "--target", str(folder), "--verify",
                                           timeout=restic.LONG)
        if code != 0 or not dumped.is_file():
            out["db"] = {"ok": False, "error": restic.last_line(err) or "not brought back"}
        else:
            try:
                got = await _db_check(dumped)
                async with db.session() as s:
                    live = (await s.execute(text("SELECT version_num FROM alembic_version"))
                            ).scalar()
                got["ok"] = True
                got["schema_now"] = live
                got["size"] = dumped.stat().st_size
                out["db"] = got
            except OffsiteError as e:
                out["db"] = {"ok": False, "error": str(e)}
            dumped.unlink(missing_ok=True)
        # The panel's settings folder (its state), brought back whole.
        target = folder / "files"
        code, _out, err = await restic.run(
            where, "restore", "latest", "--host", PANEL_HOST, "--tag", "files",
            "--target", str(target), "--include", str(config.STATE_DIR), "--verify",
            timeout=restic.LONG)
        brought = sum(1 for p in target.rglob("*") if p.is_file()) if target.is_dir() else 0
        out["files"] = {"ok": code == 0, "files": brought}
        if code != 0:
            out["files"]["error"] = restic.last_line(err) or f"exit {code}"
        checked = f"{part}/12"
        code, _out, err = await restic.run(where, "check", "--read-data-subset", checked,
                                           timeout=restic.LONG)
        out["check"] = {"ok": code == 0, "part": checked}
        if code != 0:
            out["check"]["error"] = restic.last_line(err) or f"exit {code}"
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    out["ok"] = all(v.get("ok") for v in out.values() if isinstance(v, dict))
    return out


async def drill(now: float | None = None) -> dict[str, Any] | None:
    """Bring backups back and check them. The result; None when a run is going."""
    stamp = time.time() if now is None else now
    if _lock.locked():
        return None
    async with _lock:
        c, keys = await conf(), await _keys()
        left = missing(c, keys, started=True)
        if left:
            raise OffsiteError("There is nothing to drill yet. Missing: " + "; ".join(left)
                               + ".", 409)
        month = dt.datetime.fromtimestamp(stamp, dt.timezone.utc).month
        result: dict[str, Any] = {"at": stamp}
        try:
            result["panel"] = await _drill_panel(c, keys, month)
        except (restic.ResticError, OffsiteError, OSError) as e:
            result["panel"] = {"ok": False, "error": str(e)[:restic.SAID]}
        result["nodes"] = await _nodes(c, keys, "drill", turn=month, part=month)
        result["finished"] = time.time()
        result["ok"] = result["panel"]["ok"] and all(n["ok"] for n in result["nodes"].values())
        await _put(DRILL_KEY, result)
        if not result["ok"]:
            await _alert("The restore drill failed: " + "; ".join(_drill_failures(result)) + ".")
        return result


def _drill_failures(result: dict[str, Any]) -> list[str]:
    said = []
    panel = result.get("panel") or {}
    if not panel.get("ok"):
        parts = [f"{k} ({v.get('error')})" for k, v in panel.items()
                 if isinstance(v, dict) and not v.get("ok")]
        said.append("the panel's " + (", ".join(parts) if parts else f"({panel.get('error')})"))
    said += [f"machine {nid} ({n.get('error')})"
             for nid, n in (result.get("nodes") or {}).items() if not n.get("ok")]
    return said


# --- the clock ------------------------------------------------------------------------


async def tick(now: float | None = None) -> None:
    """Run what is due. Never raises."""
    stamp = time.time() if now is None else now
    try:
        started = await _get(STARTED_KEY)
        if not started:
            return
        c = await conf()
        if not c["on"]:
            return
        if dt.datetime.fromtimestamp(stamp, dt.timezone.utc).hour >= int(c["hour"]):
            await night(stamp)
        status = await _get(STATUS_KEY)
        last_drill = (await _get(DRILL_KEY)).get("at") or started.get("at") or stamp
        if status.get("ok") and not status.get("running") \
                and stamp - float(last_drill) > DRILL_DAYS * 86400:
            await drill(stamp)
        last_ok = float(status.get("last_ok") or started.get("at") or stamp)
        if stamp - last_ok > STALE_HOURS * 3600 and status.get("stale_said") != last_ok:
            await _alert(f"No backup off the machine has succeeded for "
                         f"{int((stamp - last_ok) // 3600)} hours.")
            await _put(STATUS_KEY, {**(await _get(STATUS_KEY)), "stale_said": last_ok})
    except Exception as e:              # noqa: BLE001 -- the next look tries again
        log.warning("backups kept off the machine: %s", type(e).__name__)


async def run_forever() -> None:
    while True:
        await asyncio.sleep(EVERY)
        await tick()


# --- for the owner's screen -------------------------------------------------------------


async def view(live: dict[str, dict] | None = None) -> dict[str, Any]:
    c, keys = await conf(), await _keys()
    started = await _get(STARTED_KEY)
    machines = []
    for nid in sorted(_agents()):
        here = (live or {}).get(nid) or {}
        machines.append({"id": nid, "restic": (here.get("offsite") or {}).get("restic"),
                         "answering": bool(here)})
    return {"settings": c, "started": started or None,
            "keys": {name: bool(keys[name]) for name in SLOTS},
            "missing": missing(c, keys, started=bool(started)),
            "restic": restic.version_text(), "running": _lock.locked(),
            "night": await _get(STATUS_KEY) or None, "drill": await _get(DRILL_KEY) or None,
            "machines": machines, "keep_gone_days": GONE_DAYS, "stale_hours": STALE_HOURS,
            "drill_days": DRILL_DAYS}
