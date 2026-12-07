"""Backups kept off this machine: every server folder, each night, into
this node's own restic repository (agent/restic.py). The panel
(app/offsite.py) starts each run and reads how it went.

The panel sends where and how with each run: the repository, this node's
own key to it (derived from the owner's recovery key, so a node cannot
open another's backups or the panel's), and the storage keys. Nothing of
it is written on this machine; restic has them in its environment while
it runs, and a job's record never holds them.

A night, `night`:
  1. the repository is opened, or made the first time;
  2. each server folder is backed up, its own group in the repository
     (tag server:<uuid>). A running server saves everything first and
     stops writing its world until its backup is done (save-off, then
     save-on), as for a backup kept on the machine (agent/worldbackup.py);
  3. old backups are let go by the owner's rule (so many days, weeks,
     months), and every backup of a server this machine no longer has is
     let go GONE_DAYS after its last one;
  4. on the night the panel says, what was let go is taken out of the
     storage (prune), which takes longer.

A drill, `drill`: one server's newest backup is brought back into a
folder of the agent's own and checked byte by byte against what restic
says it holds (`restore --verify`), counted, and removed; then a twelfth
of everything stored is read back and checked (`check
--read-data-subset`), a different twelfth each month. A server too big to
bring back whole here has only its settings and its worlds' level.dat
brought back, and the drill says so.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import shutil
import stat
import time
import uuid as uuidlib
from pathlib import Path
from typing import Any

from agent import restic
from agent.worldbackup import DEFAULT_EXCLUDE

GONE_DAYS = 30                  # a deleted server's backups are kept this long after its last
DRILL_MOST = 20 * 1024 ** 3     # bytes a drill brings back whole, at most
JOBS_KEPT = 20                  # finished jobs remembered
SERVER_ID = "server:"


class OffsiteError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def where_from(body: dict, cache: Path) -> restic.Where:
    """The repository and what opens it, from the panel's request. ResticError
    (400) when any of it is not of the right shape."""
    if not isinstance(body, dict):
        raise OffsiteError("the request is not an object")

    def text(key: str, most: int = 4096) -> str:
        value = body.get(key) or ""
        if not isinstance(value, str) or len(value) > most:
            raise OffsiteError(f"{key} is not text")
        return value
    return restic.Where(text("repository", 400), text("password", 400),
                        text("access_key", 400), text("secret_key", 400),
                        text("region", 40), cache=cache)


def _count(folder: Path) -> tuple[int, int]:
    """Files and bytes under the folder, a file with several names once (as
    restic counts it); a link is counted, never followed."""
    files = size = 0
    seen: set[tuple[int, int]] = set()
    for root, _dirs, names in os.walk(folder):
        for name in names:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            files += 1
            if stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) not in seen:
                seen.add((st.st_dev, st.st_ino))
                size += st.st_size
    return files, size


def _when(stamp: str) -> float:
    """restic's time (RFC 3339 with nanoseconds) as epoch seconds."""
    try:
        head = stamp[:19]
        return dt.datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=dt.timezone.utc).timestamp() - _offset(stamp[19:])
    except (ValueError, TypeError):
        return 0.0


def _offset(rest: str) -> float:
    rest = rest.split(".", 1)[-1].lstrip("0123456789") if rest.startswith(".") else rest
    if not rest or rest == "Z":
        return 0.0
    sign = 1 if rest[0] == "+" else -1
    hours, _, minutes = rest[1:].partition(":")
    return sign * (int(hours or 0) * 3600 + int(minutes or 0) * 60)


def server_of(snap: dict) -> str | None:
    for tag in snap.get("tags") or []:
        if isinstance(tag, str) and tag.startswith(SERVER_ID):
            return tag[len(SERVER_ID):]
    return None


class Offsite:
    """The node's side: one run at a time, its jobs read by id."""

    def __init__(self, sup):
        self.sup = sup
        self.jobs: dict[str, dict[str, Any]] = {}
        self.busy = False
        self._task: asyncio.Task | None = None
        self._version: tuple[float, str | None] = (0.0, None)

    @property
    def cache(self) -> Path:
        return Path(self.sup.cfg.state_dir) / "restic-cache"

    def report(self) -> dict[str, Any]:
        # Asked every minute by the panel; restic is looked for every 10.
        at, found = self._version
        if time.time() - at > 600:
            found = restic.version_text()
            self._version = (time.time(), found)
        return {"restic": found, "busy": self.busy}

    def job(self, job_id: str) -> dict[str, Any] | None:
        return self.jobs.get(job_id)

    def start(self, kind: str, body: dict) -> str:
        where = where_from(body, self.cache)
        if self.busy:
            raise OffsiteError("a backup run is going on this machine already", 409)
        restic.require()
        job_id = uuidlib.uuid4().hex[:12]
        record = {"id": job_id, "kind": kind, "status": "running", "started": time.time(),
                  "finished": None, "error": None, "result": None, "log": []}
        self.jobs[job_id] = record
        for old in sorted(self.jobs, key=lambda k: self.jobs[k]["started"])[:-JOBS_KEPT]:
            if self.jobs[old]["status"] != "running":
                del self.jobs[old]
        self.busy = True
        work = self._night(where, body, record) if kind == "night" else \
            self._drill(where, body, record)
        # Held here: the loop itself keeps no hold on a task, and one nothing
        # holds can be collected in the middle of a night.
        self._task = asyncio.create_task(self._run(work, record))
        return job_id

    async def _run(self, work, record: dict) -> None:
        try:
            record["result"] = await work
            record["status"] = "done"
        except restic.ResticError as e:
            record["status"], record["error"] = "error", str(e)[:restic.SAID]
        except Exception as e:          # noqa: BLE001 -- said on the record
            record["status"], record["error"] = "error", f"{type(e).__name__}: {e}"[:300]
        finally:
            record["finished"] = time.time()
            self.busy = False

    @staticmethod
    def _say(record: dict, line: str) -> None:
        record["log"].append(line[:300])
        del record["log"][:-50]

    # --- a night -------------------------------------------------------------

    async def _night(self, where: restic.Where, body: dict, record: dict) -> dict:
        how = await restic.ready(where, make=True)
        self._say(record, f"the storage was {how}")
        # Locks left by a run that was cut off (a restart): only those restic
        # itself can tell are stale.
        await restic.run(where, "unlock")
        servers = []
        for uuid in sorted(self.sup.servers):
            servers.append(await self._one(where, uuid, record))
        keep = body.get("keep") or {}
        await restic.must(where, "forget", *restic.retention(
            keep.get("daily", 7), keep.get("weekly", 4), keep.get("monthly", 6)),
            timeout=restic.LONG)
        gone = await self._let_go_of_gone(where, float(body.get("gone_days", GONE_DAYS)))
        pruned = False
        if body.get("prune"):
            await restic.must(where, "prune", timeout=restic.LONG)
            pruned = True
        return {"servers": servers, "gone": gone, "pruned": pruned,
                "ok": all(s["ok"] for s in servers)}

    async def _one(self, where: restic.Where, uuid: str, record: dict) -> dict:
        srv = self.sup.servers.get(uuid)
        folder = self.sup.folder(uuid)
        out = {"server": uuid, "ok": False}
        if srv is None or not folder.is_dir():
            out.update(ok=True, skipped="no folder")
            return out
        saving_off = False
        started = time.time()
        try:
            async with self.sup._backup_lock(uuid):
                if srv.running is not None and srv.state == "running":
                    srv.console.feed("[BlessForge] Backing up off the machine: saving first")
                    saving_off = True
                    await self.sup._flush_saves(srv, lambda line: self._say(record, line))
                excludes = []
                for name in DEFAULT_EXCLUDE:
                    excludes += ["--exclude", str(folder / name)]
                got = await restic.must(
                    where, "backup", str(folder), "--json", "--host", self.sup.cfg.node_id,
                    "--tag", SERVER_ID + uuid, *excludes, timeout=restic.LONG)
                out.update(restic.summary(got), ok=True)
        except restic.ResticError as e:
            out["error"] = str(e)[:restic.SAID]
            self._say(record, f"{uuid}: {e}")
        except Exception as e:          # noqa: BLE001 -- this server's, not the night's
            # A server that stops or is deleted while it is being saved, a
            # folder that cannot be read: said for this one server, and the
            # night goes on to the others.
            out["error"] = f"{type(e).__name__}: {e}"[:300]
            self._say(record, f"{uuid}: {out['error']}")
        finally:
            if saving_off and srv.running is not None:
                try:
                    await srv.running.send("save-on")
                    srv.console.feed("[BlessForge] Backup off the machine done; saving is "
                                     "back on")
                except Exception:       # noqa: BLE001
                    pass
        out["took"] = round(time.time() - started, 1)
        return out

    async def _let_go_of_gone(self, where: restic.Where, days: float) -> list[str]:
        """Every backup of a server this machine no longer has, once its last
        is `days` old. The servers whose backups were let go."""
        snaps = await restic.snapshots(where, "--host", self.sup.cfg.node_id)
        newest: dict[str, float] = {}
        ids: dict[str, list[str]] = {}
        for snap in snaps:
            uuid = server_of(snap)
            if uuid is None or uuid in self.sup.servers:
                continue
            newest[uuid] = max(newest.get(uuid, 0.0), _when(str(snap.get("time") or "")))
            ids.setdefault(uuid, []).append(str(snap.get("id") or ""))
        old = [u for u, at in newest.items() if at < time.time() - days * 86400]
        let_go = [i for u in old for i in ids[u] if i]
        if let_go:
            await restic.must(where, "forget", *let_go, timeout=restic.LONG)
        return sorted(old)

    # --- a drill ------------------------------------------------------------

    async def _drill(self, where: restic.Where, body: dict, record: dict) -> dict:
        await restic.ready(where, make=False)
        snaps = await restic.snapshots(where, "--host", self.sup.cfg.node_id)
        latest: dict[str, dict] = {}
        for snap in snaps:
            uuid = server_of(snap)
            if uuid is None:
                continue
            if uuid not in latest or _when(snap.get("time") or "") > \
                    _when(latest[uuid].get("time") or ""):
                latest[uuid] = snap
        if not latest:
            raise OffsiteError("there is no backup of any server here yet", 404)
        wanted = str(body.get("server") or "")
        here = sorted(u for u in latest if u in self.sup.servers) or sorted(latest)
        turn = max(0, int(body.get("turn") or 0))
        uuid = wanted if wanted in latest else here[turn % len(here)]
        snap = latest[uuid]
        stats = restic.lines(await restic.must(where, "stats", snap["id"], "--mode",
                                               "restore-size", "--json"))
        size = int((stats[-1] if stats else {}).get("total_size") or 0)
        expected = int((stats[-1] if stats else {}).get("total_file_count") or 0)
        base = Path(self.sup.cfg.state_dir) / "drill"
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
        free = shutil.disk_usage(base).free
        whole = size <= min(free // 2, DRILL_MOST)
        target = base / uuidlib.uuid4().hex[:12]
        started = time.time()
        try:
            args = ["restore", snap["id"], "--target", str(target), "--verify"]
            if not whole:
                args += ["--include", "server.properties", "--include", "level.dat"]
            await restic.must(where, *args, timeout=restic.LONG)
            files, restored = await asyncio.to_thread(_count, target)
        finally:
            await asyncio.to_thread(shutil.rmtree, target, True)
        if whole and restored != size:
            raise OffsiteError(f"the drill brought back {restored} bytes of server {uuid}, "
                               f"and the backup holds {size}", 500)
        part = f"{min(12, max(1, int(body.get('part') or 1)))}/12"
        await restic.must(where, "check", "--read-data-subset", part, timeout=restic.LONG)
        return {"server": uuid, "snapshot": str(snap.get("short_id") or snap["id"][:8]),
                "taken": _when(snap.get("time") or ""), "whole": whole, "files": files,
                "entries": expected, "bytes": restored, "size": size,
                "took": round(time.time() - started, 1), "checked": part, "ok": True}
