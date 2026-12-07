#!/usr/bin/env python3
"""Backups kept off the machine, and the restore drill (app/offsite.py,
agent/offsite.py, agent/restic.py).

With the real restic and a real agent process (`python -m agent`, on the
process runtime) backing up into a folder that stands in for the storage:

  * nothing starts before where and how are set; starting makes the
    recovery key once, and the panel's repository opens with it alone;
  * a night backs up the database, the panel's folder and its secret, and
    each server folder on the machine into that machine's own repository,
    which opens with the machine's key and not with the recovery key (nor
    the panel's with the machine's);
  * the storage's keys and the backups' keys are nowhere they should not
    be: not in the machine's job record or log, the stored status, the log
    of actions, or a process's arguments;
  * a second night adds only what changed; the excluded folders are left
    out; a deleted server's backups are let go after their time; Sunday's
    night prunes;
  * the drill brings the database back into a database, the secret back
    as the one in use, the panel's settings back, one server back whole and
    byte for byte; and a damaged repository fails the drill, said as an alert;
  * a wrong recovery key, a missing setting and nights with nothing done
    are alerts, each said once; the clock runs a night once a day, at the
    owner's hour;
  * over HTTP: starting needs a fresh code and shows the key once; "now"
    needs the session unlocked; none of it is anywhere but config.

Needs restic (0.14 or newer). Offline otherwise.
"""
import asyncio
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HOSTS = {"home": "shop.example.org", "console": "console.shop.example.org",
         "panel": "panel.example.org", "config": "config.example.org",
         "dash": "dash.example.org", "support": "support.example.org"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ.update({"ENGINE": "agent", "BLESSFORGE_SECRET": "offsite-test-secret-of-the-panel"})

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from agent import restic  # noqa: E402
from app import (access, auth, db, engine, main, nodes, offsite, settings,  # noqa: E402
                 staffalerts, surfaces, unlock, vault)
from app.db.models import AuditEntry, Meta  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
TMP = _dbtest.TMP
LOG_PATH = TMP / "agent.log"
LOG = open(LOG_PATH, "ab")
PW = "a fine long passphrase"
ACCESS, SECRET = "AKIATESTACCESSKEY0001", "test-secret-key-of-the-storage-0001"
A = "aaaaaaaa-0000-4000-8000-00000000000a"
B = "bbbbbbbb-0000-4000-8000-00000000000b"
results = []


def check(name, cond, extra=""):
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""),
          flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def plain(repository: str, password: str, *args: str) -> subprocess.CompletedProcess:
    """restic by hand, the way the owner would in a disaster."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("RESTIC_", "AWS_"))}
    env.update(RESTIC_REPOSITORY=repository, RESTIC_PASSWORD=password)
    return subprocess.run(["restic", *args], env=env, capture_output=True, timeout=300)


async def alerts() -> list[str]:
    async with db.session() as s:
        rows = (await s.execute(select(AuditEntry).where(
            AuditEntry.action == "backups.alert").order_by(AuditEntry.id))).scalars().all()
    return [r.detail for r in rows]


async def everything_said() -> str:
    """Every stored word the panel keeps about backups: status, log."""
    async with db.session() as s:
        metas = (await s.execute(select(Meta).where(Meta.key.like("offsite.%")))).scalars().all()
        log = (await s.execute(select(AuditEntry))).scalars().all()
    return json.dumps([m.value for m in metas]) + "".join(
        f"{a.action} {a.detail}" for a in log)


async def night_goes_on() -> bool:
    """The agent's night with restic stood in for: a server whose save cannot
    be asked for (it stopped at that moment) is said on its own line, the
    next one is still backed up, and saving is switched back on."""
    import types
    from agent import offsite as node_side

    class Running:
        def __init__(self):
            self.sent = []

        async def send(self, line):
            self.sent.append(line)

    class Console:
        def feed(self, line):
            pass

    folders = pathlib.Path(tempfile.mkdtemp(prefix="bf-night-"))
    servers = {}
    for uuid in (A, B):
        (folders / uuid).mkdir()
        servers[uuid] = types.SimpleNamespace(running=Running(), state="running",
                                              console=Console())
    locks: dict = {}

    async def flush(srv, say):
        if srv is servers[A]:
            raise BrokenPipeError("the server went away")
        return True

    sup = types.SimpleNamespace(
        servers=servers, cfg=types.SimpleNamespace(node_id="box", state_dir=str(folders)),
        folder=lambda uuid: folders / uuid,
        _backup_lock=lambda uuid: locks.setdefault(uuid, asyncio.Lock()),
        _flush_saves=flush)
    backed_up = []

    async def must(where, *args, **kw):
        if args[0] == "backup":
            backed_up.append(args[1])
            return b'{"message_type":"summary","snapshot_id":"abc","total_files_processed":1}'
        return b"[]"

    async def fine(*a, **kw):
        return "opened"

    async def ran(*a, **kw):
        return 0, b"", ""
    real = restic.must, restic.ready, restic.run
    restic.must, restic.ready, restic.run = must, fine, ran
    try:
        side = node_side.Offsite(sup)
        record = {"log": []}
        got = await side._night(restic.Where("/x/y", "p" * 20), {}, record)
    finally:
        restic.must, restic.ready, restic.run = real
        shutil.rmtree(folders, ignore_errors=True)
    by = {s["server"]: s for s in got["servers"]}
    return (got["ok"] is False and by[A]["ok"] is False and "BrokenPipeError" in by[A]["error"]
            and by[B]["ok"] is True and backed_up == [str(folders / B)]
            and servers[A].running.sent == ["save-on"] and servers[B].running.sent == ["save-on"]
            and any(A in line for line in record["log"]))


async def main_() -> None:
    await _dbtest.fresh()
    offsite.POLL = 0.3
    store = pathlib.Path(tempfile.mkdtemp(prefix="bf-store-"))
    nodebase = pathlib.Path(tempfile.mkdtemp(prefix="bf-node-"))
    port = free_port()

    # --- the pieces on their own -------------------------------------------------------
    keys_made = {offsite.recovery_key() for _ in range(20)}
    check("a recovery key is 32 letters and digits in eight groups, never the same twice",
          len(keys_made) == 20 and all(re.fullmatch(r"[a-z2-7]{4}(-[a-z2-7]{4}){7}", k)
                                       for k in keys_made))
    rk = next(iter(keys_made))
    by_hand = subprocess.run(["openssl", "dgst", "-sha256", "-hmac", rk],
                             input=b"blessforge node box", capture_output=True).stdout.decode()
    check("a machine's key comes from the recovery key, differs per machine, and can be "
          "worked out by hand with openssl",
          offsite.node_password(rk, "box") in by_hand
          and offsite.node_password(rk, "box") != offsite.node_password(rk, "box-2")
          and rk not in offsite.node_password(rk, "box"))
    shapes = {"s3:https://fsn1.your-objectstorage.com/fox-backups": True,
              "s3:https://s3.eu-central-003.backblazeb2.com/fox/nl": True,
              "/mnt/backups": True, "s3:http://storage.example.org/b": False,
              "sftp:me@host:/x": False, "rclone:remote:x": False, "/a/../b": False,
              "s3:https://h.example.org/b/../c": False, "/x;rm -rf": False}
    check("only S3 over https, or a folder, is taken as the storage (restic would run "
          "programs for some other kinds)",
          all(restic.shape_ok(k) == v for k, v in shapes.items()))
    refused = []
    for value in ("sftp:me@host:/x", "/a/../b", "s3:http://storage.example.org/b"):
        try:
            settings.clean("backup.repository", value)
        except settings.SettingError:
            refused.append(value)
    check("...and the setting says so before anything is saved", len(refused) == 3, refused)
    planted = {"AWS_SECRET_ACCESS_KEY": "from-somewhere-else", "AWS_SESSION_TOKEN": "t",
               "RESTIC_PASSWORD_COMMAND": "cat /etc/shadow", "B2_ACCOUNT_KEY": "k"}
    os.environ.update(planted)
    w = restic.Where("/x/y", "p" * 20, ACCESS, SECRET)
    env = w.env()
    for name in planted:
        del os.environ[name]
    check("restic gets its keys in its environment only, none inherited, and a Where never "
          "shows them", env["AWS_SECRET_ACCESS_KEY"] == SECRET
          and not any(k in env for k in ("AWS_SESSION_TOKEN", "RESTIC_PASSWORD_COMMAND",
                                         "B2_ACCOUNT_KEY"))
          and env["RESTIC_PASSWORD"] == "p" * 20 and SECRET not in repr(w)
          and "p" * 20 not in repr(w) and w.scrub(f"x {SECRET} y") == "x *** y")
    real = restic.BINARY
    restic.BINARY = "restic-is-not-here"
    try:
        restic.require()
        missing_said = ""
    except restic.ResticError as e:
        missing_said = (e.kind, str(e))
    restic.BINARY = real
    check("a machine without restic says so", missing_said and missing_said[0] == "missing",
          missing_said)
    newer = ('pg_restore: error: could not execute query: ERROR:  unrecognized configuration '
             'parameter "transaction_timeout"\nCommand was: SET transaction_timeout = 0;\n')
    broken = ('pg_restore: error: could not execute query: ERROR:  relation "users" already '
              'exists\nCommand was: CREATE TABLE public.users (...);\n')
    check("putting the database back: a newer pg_restore than the server, refused only "
          "the setting the server does not know, is a restore; any other error, or that one "
          "beside another, is not",
          offsite.restore_failed(0, "") is None
          and offsite.restore_failed(1, newer + "pg_restore: warning: errors ignored on "
                                     "restore: 1\n") is None
          and "already exists" in (offsite.restore_failed(1, newer + broken + "pg_restore: "
                                   "warning: errors ignored on restore: 2\n") or "")
          and "already exists" in (offsite.restore_failed(1, broken + "pg_restore: warning: "
                                   "errors ignored on restore: 1\n") or "")
          and offsite.restore_failed(1, newer) is not None
          and offsite.restore_failed(1, "") == "exit 1")

    check("one server that cannot be saved does not end the night for the others on its "
          "machine", await night_goes_on())

    # --- a machine and its servers ------------------------------------------------------
    made = await nodes.register(
        name="Box", fqdn="127.0.0.1", agent_port=port, scheme="http", runtime="process",
        extra={"listen_host": "127.0.0.1", "listen_port": port,
               "servers_root": str(nodebase / "servers"), "state_dir": str(nodebase / "state"),
               "allow_unsafe_process_runtime": True})
    cfg_path = TMP / "agent.toml"
    cfg_path.write_text(made["config"], encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "agent"], cwd=ROOT,
                            env={**os.environ, "BLESSFORGE_AGENT_CONFIG": str(cfg_path)},
                            stdout=LOG, stderr=subprocess.STDOUT)
    try:
        await engine.load_nodes()
        drv = engine.drivers()["box"]
        system = None
        for _ in range(80):
            try:
                system = await drv._call("GET", "/v1/system", timeout=5)
                break
            except Exception:       # noqa: BLE001 -- still starting
                await asyncio.sleep(0.5)
        check("the machine says which restic it has",
              (system or {}).get("offsite", {}).get("restic") == restic.version_text(),
              (system or {}).get("offsite"))
        for uuid, p in ((A, 25601), (B, 25602)):
            await drv._call("PUT", f"/v1/servers/{uuid}", json={"port": p, "limits": {}})
        fa, fb = nodebase / "servers" / A, nodebase / "servers" / B
        for folder in (fa, fb):
            (folder / "world" / "region").mkdir(parents=True, exist_ok=True)
            (folder / "world" / "level.dat").write_bytes(os.urandom(2048))
            (folder / "world" / "region" / "r.0.0.mca").write_bytes(os.urandom(300_000))
            (folder / "server.properties").write_text("motd=hello\n")
            (folder / "logs").mkdir(exist_ok=True)
            (folder / "logs" / "latest.log").write_text("noise\n" * 1000)
        os.symlink("/etc/passwd", fa / "a-link")

        chief = await auth.create_user(username="chief", password=PW, role="admin",
                                       owner=True, must_change=False)
        (TMP / "state").mkdir(parents=True, exist_ok=True)
        (TMP / "state" / "marker.json").write_text('{"kept": true}')
        (TMP / "cache").mkdir(parents=True, exist_ok=True)
        (TMP / "cache" / "big.jar").write_bytes(os.urandom(4096))

        # --- before it is set up -----------------------------------------------------
        try:
            await offsite.start(by=chief["id"], username="chief")
            said = ""
        except offsite.OffsiteError as e:
            said = str(e)
        check("nothing starts before where they go is set", "where to keep them" in said, said)
        await settings.write({"backup.repository": "s3:https://storage.example.org/fox"},
                             by=chief["id"])
        try:
            await offsite.start(by=chief["id"], username="chief")
            said = ""
        except offsite.OffsiteError as e:
            said = str(e)
        check("...nor before S3 storage has its keys", "access key" in said, said)
        await settings.write({"backup.repository": str(store)}, by=chief["id"])
        await vault.put("backup.access_key", ACCESS, by=chief["id"])
        await vault.put("backup.secret_key", SECRET, by=chief["id"])
        check("the clock does nothing before backups are started",
              await offsite.tick() is None and not await offsite._get(offsite.NIGHT_KEY))

        # --- starting --------------------------------------------------------------------
        first = await offsite.start(by=chief["id"], username="chief")
        rk = first["recovery_key"]
        check("starting makes the panel's repository and a recovery key, shown this once",
              first["storage"] == "made" and re.fullmatch(r"[a-z2-7]{4}(-[a-z2-7]{4}){7}", rk)
              and await vault.use("backup.password") == rk, first["storage"])
        again = await offsite.start(by=chief["id"], username="chief")
        check("...and starting again opens it, with no new key and nothing shown",
              again == {"storage": "opened", "recovery_key": None})
        check("the panel's repository opens with the recovery key by hand",
              plain(str(store / "panel"), rk, "cat", "config").returncode == 0)
        panel_audit = await everything_said()
        check("the log says a key was made, and not the key", "recovery key was made" in
              panel_audit and rk not in panel_audit)

        # --- a night -------------------------------------------------------------------------
        night = await offsite.night(force=True)
        box = (night or {}).get("nodes", {}).get("box", {})
        check("a night backs up the database, the panel's folder and its secret",
              night and night["panel"]["ok"] and all(
                  night["panel"][p]["ok"] and night["panel"][p]["snapshot"]
                  for p in ("db", "files", "keys")), night and night["panel"])
        check("...and every server folder on the machine, each its own",
              box.get("ok") and sorted(s["server"] for s in box["servers"]) == [A, B]
              and all(s["ok"] and s["snapshot"] for s in box["servers"]), box)
        check("...and says when it last all went well", night["ok"] and night["last_ok"])
        node_repo = str(store / "node-box")
        node_key = offsite.node_password(rk, "box")
        check("the machine's repository opens with the machine's key",
              plain(node_repo, node_key, "cat", "config").returncode == 0)
        check("...and not with the recovery key, nor the panel's with the machine's key",
              plain(node_repo, rk, "cat", "config").returncode != 0
              and plain(str(store / "panel"), node_key, "cat", "config").returncode != 0)
        listed = plain(node_repo, node_key, "ls", "--json", "latest", "--tag",
                       f"server:{A}").stdout.decode()
        names = {json.loads(x).get("path", "") for x in listed.splitlines() if x.startswith("{")}
        check("a server's backup holds its world and settings, its link as a link, and not "
              "its logs", any(n.endswith(f"{A}/world/region/r.0.0.mca") for n in names)
              and any(n.endswith(f"{A}/server.properties") for n in names)
              and any(n.endswith(f"{A}/a-link") for n in names)
              and not any("/logs" in n for n in names), len(names))
        secret = plain(str(store / "panel"), rk, "dump", "--tag", "keys", "latest",
                       "/" + offsite.SECRET_FILE).stdout
        check("the panel's secret is in its backup, so the sealed keys come back with it",
              secret == b"offsite-test-secret-of-the-panel")
        files = plain(str(store / "panel"), rk, "ls", "--json", "latest", "--tag",
                      "files").stdout.decode()
        paths = [json.loads(x).get("path", "") for x in files.splitlines()
                 if x.startswith("{") and '"path"' in x]
        live_db = db.url().split("///", 1)[1] if "///" in db.url() else "/no-such-file"
        check("the panel's folder is backed up without the download cache or the live "
              "database file", str(TMP / "state" / "marker.json") in paths
              and str(TMP / "cache" / "big.jar") not in paths
              and not any(p.startswith(live_db) for p in paths), paths)

        said = await everything_said()
        log_text = LOG_PATH.read_bytes().decode(errors="replace")
        leaked = [k for k in (SECRET, ACCESS, rk, node_key) if k in said or k in log_text]
        check("no key is in what the panel keeps, its log, or the machine's log", not leaked,
              leaked)
        started = await drv.offsite_start("night", offsite._node_body(
            await offsite.conf(), await offsite._keys(), "box", keep={"daily": 7}))
        try:
            await drv.offsite_start("night", offsite._node_body(
                await offsite.conf(), await offsite._keys(), "box", keep={"daily": 7}))
            twice = None
        except engine.EngineError as e:
            twice = e.status
        check("a machine runs one backup run at a time", twice == 409, twice)
        for _ in range(200):
            record = await drv.offsite_job(started["job_id"])
            if record["status"] != "running":
                break
            await asyncio.sleep(0.3)
        check("...nor in the machine's record of a run",
              not any(k in json.dumps(record) for k in (SECRET, ACCESS, node_key)),
              record["status"])
        args = [line for line in subprocess.run(["ps", "-eo", "args"], capture_output=True)
                .stdout.decode().splitlines() if "restic" in line]
        check("...nor on a command line (where every user of a machine can read it)",
              not any(k in a for a in args for k in (SECRET, node_key, rk)))

        before_a = json.loads(plain(node_repo, node_key, "snapshots", "--json", "--tag",
                                    f"server:{A}").stdout or b"[]")
        await settings.write({"backup.keep_daily": 1, "backup.keep_weekly": 0,
                              "backup.keep_monthly": 0}, by=chief["id"])
        second = await offsite.night(force=True)
        added = [s["added"] for s in second["nodes"]["box"]["servers"]]
        check("a second night adds only what changed", second["ok"]
              and all(a < 20_000 for a in added), added)
        after_a = json.loads(plain(node_repo, node_key, "snapshots", "--json", "--tag",
                                   f"server:{A}").stdout or b"[]")
        after_db = json.loads(plain(str(store / "panel"), rk, "snapshots", "--json", "--tag",
                                    "db").stdout or b"[]")
        check("old backups are let go by the owner's rule, each server and each of the "
              "panel's kinds on its own", len(before_a) >= 2 and len(after_a) == 1
              and len(after_db) == 1, (len(before_a), len(after_a), len(after_db)))
        await settings.write({"backup.keep_daily": 7, "backup.keep_weekly": 4,
                              "backup.keep_monthly": 6}, by=chief["id"])

        keys_dir = store / "node-box" / "keys"
        keys_dir.rename(store / "node-box" / "keys-away")
        half = await offsite.night(force=True)
        (store / "node-box" / "keys-away").rename(keys_dir)
        check("a night where one machine fails is not a good night, though the panel's went "
              "well", half["panel"]["ok"] and not half["nodes"]["box"]["ok"]
              and not half["ok"] and half["last_ok"] == second["last_ok"],
              half["nodes"]["box"].get("error"))

        # --- a deleted server, and Sunday --------------------------------------------
        await drv._call("DELETE", f"/v1/servers/{B}")
        sunday = dt.datetime(2026, 12, 13, 3, 0, tzinfo=dt.timezone.utc).timestamp()
        third = await offsite.night(now=sunday, force=True)
        snaps_b = plain(node_repo, node_key, "snapshots", "--json", "--tag",
                        f"server:{B}").stdout
        check("a deleted server's backups are kept for a while after its last",
              third["ok"] and json.loads(snaps_b or b"[]") and third["nodes"]["box"]["gone"]
              == [], third["nodes"]["box"].get("gone"))
        check("...Sunday's night takes what was let go out of the storage",
              third["pruned"] and third["nodes"]["box"]["pruned"]
              and third["panel"].get("pruned"))
        body = offsite._node_body(await offsite.conf(), await offsite._keys(), "box",
                                  gone_days=0)
        gone = await offsite._on_node("box", drv, "night", body)
        snaps_b = plain(node_repo, node_key, "snapshots", "--json", "--tag",
                        f"server:{B}").stdout
        check("...and let go once their time is up", gone.get("gone") == [B]
              and json.loads(snaps_b or b"[]") == [], gone.get("gone"))

        # --- the drill ---------------------------------------------------------------
        drill = await offsite.drill()
        panel = drill["panel"]
        check("the drill brings the database back as a database, at the schema in use",
              panel["db"]["ok"] and panel["db"]["schema"] == panel["db"]["schema_now"]
              and panel["db"]["accounts"] >= 1
              and (panel["db"]["restored"] or "CREATEDB" in panel["db"].get("why", "")),
              panel["db"])
        check("...the secret as the one the panel runs with, and its settings folder",
              panel["secret"]["ok"] and panel["files"]["ok"] and panel["files"]["files"] >= 1,
              (panel["secret"], panel["files"]))
        node = drill["nodes"]["box"]
        check("...one server whole and byte for byte, and a twelfth of what is stored read "
              "back", drill["ok"] and node["ok"] and node["whole"] and node["server"] == A
              and node["bytes"] == node["size"] and node["bytes"] > 300_000
              and panel["check"]["ok"], node)
        check("...and leaves nothing behind on the machine",
              not any((nodebase / "state" / "drill").iterdir()))

        wrong = TMP / "wrong-secret"
        wrong.write_bytes(b"not-the-secret-the-panel-runs-with")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("RESTIC_", "AWS_"))}
        env.update(RESTIC_REPOSITORY=str(store / "panel"), RESTIC_PASSWORD=rk)
        with open(wrong, "rb") as fh:
            subprocess.run(["restic", "backup", "--stdin", "--stdin-filename",
                            offsite.SECRET_FILE, "--host", "panel", "--tag", "keys"],
                           env=env, stdin=fh, capture_output=True, timeout=120)
        mismatch = await offsite.drill()
        check("a backed-up secret that is not the one in use fails the drill",
              not mismatch["ok"] and not mismatch["panel"]["secret"]["ok"], mismatch["panel"])
        await offsite.night(force=True)     # the right secret is the newest again

        # A store whose structure is damaged where the restored server does
        # not look: only the check over the whole of it can find that.
        data = store / "node-box" / "data"
        packs_before = {p for p in data.rglob("*") if p.is_file()}
        extra = nodebase / "only-c"
        extra.mkdir()
        (extra / "c.bin").write_bytes(os.urandom(50_000))
        plain(node_repo, node_key, "backup", str(extra), "--host", "box", "--tag",
              "server:cccccccc-0000-4000-8000-00000000000c")
        for pack in {p for p in data.rglob("*") if p.is_file()} - packs_before:
            pack.chmod(0o644)
            raw = bytearray(pack.read_bytes())
            for i in range(0, len(raw), 64):
                raw[i] ^= 0xFF
            pack.write_bytes(bytes(raw))
        body = offsite._node_body(await offsite.conf(), await offsite._keys(), "box",
                                  server=A, part=1)
        structure = await offsite._on_node("box", drv, "drill", body)
        check("a store damaged where the drill's server does not look still fails the drill, "
              "by the check over the whole of it", not structure["ok"]
              and "check" in str(structure.get("error")), structure.get("error"))

        before = len(await alerts())
        for pack in (store / "node-box" / "data").rglob("*"):
            if pack.is_file():
                pack.chmod(0o644)
                data = bytearray(pack.read_bytes())
                data[len(data) // 2] ^= 0xFF
                pack.write_bytes(bytes(data))
        broken = await offsite.drill()
        said = await alerts()
        check("a damaged repository fails the drill, and that is an alert",
              not broken["ok"] and not broken["nodes"]["box"]["ok"]
              and len(said) == before + 1 and "restore drill failed" in said[-1]
              and "machine box" in said[-1], said[-1:])

        # --- wrong key, missing pieces, stale nights --------------------------------
        other = offsite.recovery_key()
        await vault.put("backup.password", other, by=chief["id"])
        try:
            await offsite.start(by=chief["id"], username="chief")
            said = ""
        except offsite.OffsiteError as e:
            said = str(e)
        check("a recovery key that does not open what is kept is refused",
              "does not open" in said, said)
        n = len(await alerts())
        bad = await offsite.night(force=True)
        said = (await alerts())[n:]
        check("...and a night with it fails, said as an alert, for the panel and the machine",
              not bad["ok"] and any("panel failed" in x for x in said)
              and any("machine box failed" in x for x in said)
              and not any(other in x for x in said), said)
        await vault.clear("backup.password")
        n = len(await alerts())
        nothing = await offsite.night(force=True)
        said = await alerts()
        check("a night with the recovery key taken away does not run, and says what is missing",
              not nothing["ok"] and "recovery key" in nothing["error"]
              and len(said) == n + 1 and "did not run" in said[-1], nothing.get("error"))
        await vault.put("backup.password", rk, by=chief["id"])
        status = await offsite._get(offsite.STATUS_KEY)
        later = float(status["last_ok"]) + 37 * 3600
        await offsite._put(offsite.STATUS_KEY, {**status, "ok": False})
        await settings.write({"backup.on": False}, by=chief["id"])
        n = len(await alerts())
        await settings.write({"backup.on": True, "backup.hour": 23}, by=chief["id"])
        early = dt.datetime.fromtimestamp(later, dt.timezone.utc).replace(hour=1).timestamp()
        early = early if early > float(status["last_ok"]) + 36 * 3600 else early + 86400
        await offsite.tick(early)
        await offsite.tick(early + 60)
        said = await alerts()
        check("nothing done for 36 hours is said, once",
              len(said) == n + 1 and "has succeeded for" in said[-1], said[n:])
        claimed = await offsite._get(offsite.NIGHT_KEY)
        check("...and before the owner's hour no night runs",
              claimed.get("day") != dt.datetime.fromtimestamp(
                  early, dt.timezone.utc).date().isoformat())
        at_hour = dt.datetime.fromtimestamp(early, dt.timezone.utc).replace(
            hour=23, minute=5).timestamp()
        await offsite.tick(at_hour)
        ran = await offsite._get(offsite.STATUS_KEY)
        await offsite.tick(at_hour + 300)
        ran_again = await offsite._get(offsite.STATUS_KEY)
        check("at the owner's hour the night runs, once that day",
              ran.get("at") == at_hour and ran_again.get("at") == at_hour,
              (ran.get("at"), at_hour))
        check("staff alerts carry backups out by mail and Discord",
              staffalerts.SERVERS.get("backups.alert") == "Backups")

        # --- over HTTP ---------------------------------------------------------------
        transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:
            async def call(method, path, door, cookie, body=None):
                r = await http.request(method, path, json=body if method != "GET" else None,
                                       headers={"host": HOSTS[door], "cookie": cookie})
                try:
                    return r.status_code, r.json()
                except ValueError:
                    return r.status_code, {}
            main._open_state.update(open=True, at=time.monotonic())
            setup = await access.begin_setup("chief", PW)
            await access.enable("chief", access.code_at(setup["secret"], time.time()))
            token, _ = await auth.start_session(await auth.find_user("chief"), door="config")
            cookie = f"{surfaces.cookie_name('config', False)}={token}"
            s1, got = await call("GET", "/api/config/backups", "config", cookie)
            check("the owner's screen shows how backups stand, and no key",
                  s1 == 200 and got["backups"]["started"] and got["backups"]["keys"][
                      "backup.password"] is True and rk not in json.dumps(got)
                  and SECRET not in json.dumps(got)
                  and got["backups"]["machines"][0]["restic"] == restic.version_text(), s1)
            s2, no = await call("POST", "/api/config/backups/run", "config", cookie, {})
            s3, no_code = await call("POST", "/api/config/backups/start", "config", cookie,
                                     {"code": "000000"})
            check("\"now\" needs the session unlocked, and starting needs a fresh code",
                  s2 == 403 and no.get("error") == "locked" and s3 == 403, (s2, s3))
            async with db.session() as s:
                from app.db.models import User
                (await s.execute(select(User).where(User.username == "chief"))
                 ).scalar_one().totp_last_step = None
            await unlock.open_(token, "chief", access.code_at(setup["secret"], time.time()))
            s4, ran = await call("POST", "/api/config/backups/drill", "config", cookie, {})
            for _ in range(200):
                await asyncio.sleep(0.3)
                if not offsite._lock.locked():
                    break
            check("...unlocked, the drill runs now", s4 == 202 and ran["started"], s4)
            ptoken, _ = await auth.start_session(await auth.find_user("chief"), door="panel")
            s5, _b = await call("GET", "/api/config/backups", "panel",
                                f"{surfaces.cookie_name('panel', False)}={ptoken}")
            check("...and none of it is anywhere but config", s5 == 404, s5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(store, ignore_errors=True)
        shutil.rmtree(nodebase, ignore_errors=True)


async def run() -> bool:
    if restic.version() is None:
        print("restic is not installed: nothing was tested")
        return False
    try:
        await main_()
    finally:
        await db.dispose()
    print(f"\n{sum(results)}/{len(results)} checks passed ({_dbtest.label()})")
    return all(results)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
