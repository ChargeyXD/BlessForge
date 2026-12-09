#!/usr/bin/env python3
"""deploy/kitsuden/import_old.py, against an old install made up on disk.

What this pins down:

  * a look (`inspect`) names every server, counts what there is to copy and
    writes nothing anywhere;
  * the import refuses while the old install is running, names the
    containers that are, and has copied nothing by then;
  * told to, it stops them (game servers first), and never removes one;
  * every part arrives complete: the database folder, the panel's data, the
    node's records and backups, each server's folder, byte for byte, with
    modes, times and links kept, and a planted link is copied as a link and
    never followed;
  * what is rebuilt by itself is left behind: caches, the agent's token, the
    job queue;
  * the old database's password, the CurseForge key and the app secret are
    carried into files only their own user can read, and never printed;
  * run again, nothing is copied twice; cut short, it carries on, and a
    half-copied server is not in the servers folder in the meantime;
  * a copy that does not match its original stops the import, and so does an
    old install that changes while it is read;
  * too little room is found before a single file is copied;
  * a Kitsuden install that is already in use is never copied over;
  * no old install at all is a new install: a password is made, once;
  * an install from before 2.2, or one whose folders are somewhere else, or
    a database from another Postgres, is refused in words;
  * through all of it the old install is only ever read: every file's
    contents, mode and time are the same afterwards.

Offline: no Docker, no database. The Docker the import asks is a stand-in.
"""
import base64
import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "kitsuden"))

import import_old as imp  # noqa: E402

results = []
TMP = pathlib.Path(tempfile.mkdtemp(prefix="kitsuden-import-"))
OLD_HOST = "/DATA/AppData/blessforge"
NEW_HOST = "/DATA/AppData/kitsuden"
ALPHA = "11111111-1111-4111-8111-111111111111"
BETA = "22222222-2222-4222-8222-222222222222"
STRAY = "33333333-3333-4333-8333-333333333333"
DB_PASSWORD = "old-db-pass-9f2c"
# Built from pieces: a guard (test_blocked_downloads) refuses any tracked file
# that holds something shaped like a real key.
CF_KEY = "$2a" + "$10$" + "notARealKeyJustTheShapeOfOne"
APP_SECRET = "app-secret-from-the-old-compose"


def check(name, cond, extra=""):
    results.append(bool(cond))
    # What the import said is long: shown only when the check fails.
    print(f"{'PASS' if cond else 'FAIL'}  {name}"
          + (f"  — {extra}" if extra and not cond else ""), flush=True)


def put(path: pathlib.Path, data: bytes | str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)
    os.chmod(path, mode)


def make_old(root: pathlib.Path) -> None:
    """An old install as 2.2 lays it out, small but with every kind of thing."""
    put(root / "postgres" / "PG_VERSION", "16\n", 0o600)
    put(root / "postgres" / "base" / "1" / "1259", os.urandom(8192), 0o600)
    put(root / "postgres" / "global" / "pg_control", os.urandom(8192), 0o600)
    put(root / "postgres" / "pg_wal" / "000000010000000000000001", os.urandom(65536), 0o600)
    put(root / "postgres" / "postmaster.opts", "postgres\n", 0o600)
    put(root / "data" / "state" / "secret.key", "the-file-secret", 0o600)
    put(root / "data" / "state" / "ai.json", '{"endpoint": "local"}')
    put(root / "data" / "uploads" / "pack.zip", os.urandom(4096))
    put(root / "data" / "backups" / ALPHA / "undo-1.tar", os.urandom(2048))
    put(root / "data" / "cache" / "mods" / "big.jar", os.urandom(50_000))
    put(root / "node" / "agent.toml",
        f'[agent]\nnode_id = "local"\ntoken_id = "abc"\ntoken = "old-token"\n'
        f'panel_url = "http://blessforge:8710"\npanel_public_key = "k"\n'
        f'servers_root = "{OLD_HOST}/servers"\nstate_dir = "/var/lib/blessforge-agent"\n',
        0o600)
    put(root / "redis" / "appendonly.aof", "queue")
    for uuid, name, port, auto in ((ALPHA, "Sakura SMP", 25565, True),
                                   (BETA, "Creative Plots", 25570, False)):
        put(root / "agent" / "servers" / f"{uuid}.json", json.dumps({
            "uuid": uuid, "name": name, "port": port, "java_major": 21,
            "memory_mb": 4096, "auto_start": auto, "execution_command": "java -jar server.jar"}))
        base = root / "servers" / uuid
        put(base / "server.properties", f"server-port={port}\nmotd={name}\n")
        put(base / "eula.txt", "eula=true\n")
        put(base / "server.jar", os.urandom(30_000), 0o755)
        put(base / "world" / "level.dat", os.urandom(2000))
        put(base / "world" / "region" / "r.0.0.mca", os.urandom(120_000))
        put(base / "mods" / "lithium.jar", os.urandom(9000))
        put(base / "config" / "deep" / "nested" / "thing.toml", "a = 1\n")
        (base / "logs").mkdir()          # an empty folder comes along too
    # A link pointing out of the install: copied as a link, never followed.
    put(TMP / "outside-secret.txt", "not part of any server")
    os.symlink(str(TMP / "outside-secret.txt"), root / "servers" / ALPHA / "planted-link")
    os.symlink("world/level.dat", root / "servers" / ALPHA / "level-link")
    os.utime(root / "servers" / ALPHA / "world" / "level.dat", ns=(10**18, 10**18))
    # A folder nobody has a record for.
    put(root / "servers" / STRAY / "leftover.txt", "kept anyway")
    put(root / "servers" / ".probe" / "x", "the agent's own")
    put(root / "agent" / "backups" / ALPHA / "world-1.tar.zst", os.urandom(20_000))
    put(root / "agent" / "memory.json", "{}")
    put(root / "agent" / "cache" / "ab" / "abcdef.jar", os.urandom(40_000))
    put(root / "agent" / "tls" / "agent.key", "old key", 0o600)


def snapshot(root: pathlib.Path) -> dict:
    """Every entry's contents (or link target), mode and modified time."""
    out = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(folder, name)
            st = os.lstat(path)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                out[rel] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                out[rel] = ("dir", st.st_mode, st.st_mtime_ns)
            else:
                with open(path, "rb") as fh:
                    out[rel] = ("file", hashlib.sha256(fh.read()).hexdigest(),
                                st.st_mode, st.st_mtime_ns)
    return out


class FakeDocker:
    """The old stack as Docker would describe it."""

    def __init__(self, running=True, there=True, mounts=None, env=None):
        self.there = there
        self.stopped: list[str] = []
        self.removed: list[str] = []
        mounts = mounts or {}
        env = {"POSTGRES_PASSWORD": DB_PASSWORD, "GAME_PORT_RANGE": "25560-25580",
               "TZ": "Asia/Kolkata", "OLLAMA_API_KEY": "sk-ollama",
               "CURSEFORGE_API_KEY_B64": base64.b64encode(CF_KEY.encode()).decode(),
               **(env or {})}

        def box(name, service, binds, extra=None):
            return {"Id": name + "-id", "Names": ["/" + name],
                    "State": "running" if running else "exited",
                    "Labels": {"com.docker.compose.project": "blessforge",
                               "com.docker.compose.service": service},
                    "Mounts": [{"Type": "volume" if s.startswith("/var/lib/docker/volumes/")
                                else "bind", "Source": s, "Destination": d}
                               for s, d in binds],
                    "_env": {**env, **(extra or {})}}

        self.items = [
            box("blessforge", "blessforge", [(mounts.get("data", f"{OLD_HOST}/data"), "/data")]),
            box("blessforge-worker", "worker", [(f"{OLD_HOST}/data", "/data")]),
            box("blessforge-agent", "agent",
                [(f"{OLD_HOST}/servers", f"{OLD_HOST}/servers"),
                 (f"{OLD_HOST}/agent", "/var/lib/blessforge-agent"),
                 # What the image gives a container that mounts nothing at
                 # /data: an unnamed volume. Not the panel's data folder.
                 ("/var/lib/docker/volumes/1b7ea395/_data", "/data")],
                {"LOCAL_SERVERS_ROOT": f"{OLD_HOST}/servers"}),
            # Redis keeps its own files at /data as well.
            box("blessforge-redis", "redis", [(f"{OLD_HOST}/redis", "/data")]),
            box("blessforge-postgres", "postgres",
                [(mounts.get("postgres", f"{OLD_HOST}/postgres"), "/var/lib/postgresql/data")]),
            # One of the old install's game servers...
            {"Id": "game-alpha", "Names": [f"/bf-{ALPHA}"],
             "State": "running" if running else "exited",
             "Labels": {"io.blessforge.server": ALPHA, "io.blessforge.node": "local"},
             "Mounts": [{"Source": f"{OLD_HOST}/servers/{ALPHA}", "Destination": "/server"}],
             "_env": {}},
            # ...one of Kitsuden's own, and somebody else's container: not ours to judge.
            {"Id": "game-new", "Names": ["/bf-new"], "State": "running",
             "Labels": {"io.blessforge.server": "x", "io.blessforge.node": "local"},
             "Mounts": [{"Source": f"{NEW_HOST}/servers/x", "Destination": "/server"}],
             "_env": {}},
            {"Id": "other", "Names": ["/nextcloud"], "State": "running", "Labels": {},
             "Mounts": [], "_env": {"POSTGRES_PASSWORD": "not ours"}},
        ]

    def available(self):
        return self.there

    def containers(self):
        return [{k: v for k, v in item.items() if k != "_env"} for item in self.items]

    def inspect(self, ident):
        item = next(i for i in self.items if i["Id"] == ident)
        return {"Config": {"Env": [f"{k}={v}" for k, v in item["_env"].items()]},
                "Mounts": item["Mounts"]}

    def stop(self, ident, seconds):
        self.stopped.append(ident)
        next(i for i in self.items if i["Id"] == ident)["State"] = "exited"


def settings(old, new, **kw):
    return imp.Settings(old=old, new=new, old_host=OLD_HOST, new_host=NEW_HOST, **kw)


def go(s, docker):
    """Run the import; (exit code, everything it said)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            code = imp.run_import(s, docker)
        except imp.Problem as e:
            print(f"STOPPED: {e}")
            code = 1
    return code, out.getvalue()


def same_tree(a: pathlib.Path, b: pathlib.Path, skip=()) -> list[str]:
    """What differs between two trees, by contents, link target and mode."""
    diffs = []
    for folder, dirs, files in os.walk(a):
        rel_folder = os.path.relpath(folder, a)
        if rel_folder == ".":
            dirs[:] = [d for d in dirs if d not in skip]
        for name in dirs + files:
            src = os.path.join(folder, name)
            dst = os.path.join(b, os.path.relpath(src, a))
            if os.path.islink(src):
                if not os.path.islink(dst) or os.readlink(src) != os.readlink(dst):
                    diffs.append(f"link {dst}")
            elif os.path.isdir(src):
                if not os.path.isdir(dst):
                    diffs.append(f"folder {dst}")
            elif not os.path.isfile(dst) or open(src, "rb").read() != open(dst, "rb").read():
                diffs.append(f"contents {dst}")
            elif (os.stat(src).st_mode != os.stat(dst).st_mode
                  or os.stat(src).st_mtime_ns != os.stat(dst).st_mtime_ns):
                diffs.append(f"mode or time {dst}")
    return diffs


def main() -> bool:
    old = TMP / "old"
    make_old(old)
    before = snapshot(old)

    # --- 1. a look ---------------------------------------------------------------
    new = TMP / "new1"
    new.mkdir()
    s = settings(old, new)
    rep = imp.inspect_old(s, FakeDocker(running=True))
    names = {x["name"] for x in rep["servers"]}
    check("a look finds both servers and the folder with no record",
          {"Sakura SMP", "Creative Plots"} <= names and len(rep["servers"]) == 3
          and any(x.get("orphan") for x in rep["servers"]), str(names))
    alpha = next(x for x in rep["servers"] if x["uuid"] == ALPHA)
    check("...with each one's port, files and size",
          alpha["port"] == 25565 and alpha["auto_start"] and alpha["files"] == 9
          and alpha["bytes"] > 160_000, str(alpha))
    check("...says the old install is running, and which containers",
          set(rep["running"]) == {f"bf-{ALPHA}", "blessforge", "blessforge-worker",
                                  "blessforge-agent", "blessforge-redis",
                                  "blessforge-postgres"}, str(rep["running"]))
    check("...counts caches out of what there is to copy",
          rep["parts"]["panel data"][1] < 50_000 and rep["parts"]["database"][0] == 5)
    check("...and writes nothing: Kitsuden's folder is still empty", not any(new.iterdir()))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        imp.print_report(rep, s)
    check("the printed look never shows a password or a key",
          DB_PASSWORD not in out.getvalue() and CF_KEY not in out.getvalue()
          and "Sakura SMP" in out.getvalue())

    # --- 2. refused while running -------------------------------------------------
    docker = FakeDocker(running=True)
    code, said = go(s, docker)
    check("the import refuses while the old install runs",
          code == 1 and "still running" in said and "blessforge-postgres" in said, said[-300:])
    check("...having stopped nothing and copied nothing",
          docker.stopped == [] and not (new / "postgres").exists()
          and not (new / "servers").exists())

    # --- 3. told to stop it -------------------------------------------------------
    docker = FakeDocker(running=True)
    code, said = go(settings(old, new, stop_old=True), docker)
    check("told to, it stops the old install and carries on", code == 0, said[-400:])
    check("...the game server first, the database last, nothing of anybody else's",
          docker.stopped[0] == "game-alpha" and docker.stopped[-1] == "blessforge-postgres-id"
          and "other" not in docker.stopped and "game-new" not in docker.stopped,
          str(docker.stopped))
    check("...and removes no container", docker.removed == [])

    # --- 4. what arrived ----------------------------------------------------------
    check("the database folder arrived whole",
          not same_tree(old / "postgres", new / "postgres"),
          str(same_tree(old / "postgres", new / "postgres")[:3]))
    for uuid in (ALPHA, BETA, STRAY):
        diffs = same_tree(old / "servers" / uuid, new / "servers" / uuid)
        check(f"server folder {uuid[:8]} arrived byte for byte, modes and times kept",
              not diffs, str(diffs[:3]))
    link = new / "servers" / ALPHA / "planted-link"
    check("a link is copied as a link and never followed",
          link.is_symlink() and os.readlink(link) == str(TMP / "outside-secret.txt")
          and os.readlink(new / "servers" / ALPHA / "level-link") == "world/level.dat")
    check("an empty folder comes along", (new / "servers" / BETA / "logs").is_dir())
    check("the panel's data arrived, without its cache",
          not same_tree(old / "data", new / "data", skip=("cache",))
          and not (new / "data" / "cache").exists())
    check("the node's records and world backups arrived",
          (new / "agent" / "servers" / f"{ALPHA}.json").is_file()
          and (new / "agent" / "backups" / ALPHA / "world-1.tar.zst").is_file()
          and (new / "agent" / "memory.json").is_file())
    check("...without its cache or its old certificate",
          not (new / "agent" / "cache").exists() and not (new / "agent" / "tls").exists())
    check("the agent's token and the job queue stay behind",
          not (new / "node").exists() and not (new / "redis").exists())
    check("the agent's own probe folder is not taken for a server",
          not (new / "servers" / ".probe").exists())
    check("nothing is left in staging", not any((new / ".import" / "stage").iterdir()))

    # --- 5. secrets ---------------------------------------------------------------
    pw = new / "secrets" / "db-password"
    check("the old database password is carried, in two files nobody else can read",
          pw.read_text().strip() == DB_PASSWORD
          and (new / "secrets" / "db-password.pg").read_text().strip() == DB_PASSWORD
          and (os.stat(pw).st_mode & 0o777) == 0o400)
    check("the CurseForge key is carried, decoded",
          (new / "secrets" / "curseforge-key").read_text().strip() == CF_KEY)
    check("the app secret stays the one the old install kept in its state folder",
          (new / "data" / "state" / "secret.key").read_text().strip() == "the-file-secret")
    check("no secret is printed",
          DB_PASSWORD not in said and CF_KEY not in said and "sk-ollama" not in said)
    check("the old install's plain settings are listed for the new compose file",
          "GAME_PORT_RANGE=25560-25580" in said and "TZ=Asia/Kolkata" in said
          and "GAME_PORT_RANGE=25560-25580" in (new / ".import" / "old-settings.txt").read_text()
          and "OLLAMA_API_KEY" in said)
    journal = json.loads((new / ".import" / "journal.json").read_text())
    check("the journal records every part and the servers",
          journal.get("finished") and len(journal["parts"]) == 6
          and {x["uuid"] for x in journal["servers"]} == {ALPHA, BETA, STRAY})
    manifest = (new / ".import" / "manifests" / f"server-{ALPHA}.sha256").read_text()
    region = hashlib.sha256((old / "servers" / ALPHA / "world" / "region" / "r.0.0.mca")
                            .read_bytes()).hexdigest()
    check("a SHA-256 list of every copied file is kept",
          f"{region}  world/region/r.0.0.mca" in manifest)
    check("the report says the old install is untouched and when it may go",
          "was not changed" in said and "Never start the old panel" in said)

    # --- 6. again ------------------------------------------------------------------
    stamp = os.stat(new / "servers" / ALPHA / "server.jar").st_ino
    code, said = go(settings(old, new), FakeDocker(running=False))
    check("run again, there is nothing to do and nothing is copied twice",
          code == 0 and "Nothing to do" in said
          and os.stat(new / "servers" / ALPHA / "server.jar").st_ino == stamp)

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = imp.run_verify(settings(old, new))
    check("verify finds everything the old install holds brought over and checked",
          code == 0 and "MISSING" not in out.getvalue() and "CHANGED" not in out.getvalue()
          and "Everything the old install holds" in out.getvalue(), out.getvalue()[-200:])
    # Kitsuden goes on to use what it was given: a server rewrites a file and
    # removes another. That is its business, and the old install is still whole.
    os.unlink(new / "servers" / BETA / "world" / "level.dat")
    kept_props = (new / "servers" / ALPHA / "server.properties").read_bytes()
    (new / "servers" / ALPHA / "server.properties").write_text("server-port=25565\nmotd=new\n")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = imp.run_verify(settings(old, new))
    check("...and does not hold against Kitsuden what Kitsuden changed or removed since",
          code == 0 and "changed 1" in out.getvalue() and "removed 1" in out.getvalue(),
          out.getvalue()[-400:])
    # The old install used again after the import: new or changed files there
    # are not in Kitsuden, and verify must say so.
    # (This test's own tampering is undone to the nanosecond: a later check
    # holds the old install to being exactly as it was.)
    def times(path):
        st = os.stat(path)
        return (st.st_atime_ns, st.st_mtime_ns)

    late = old / "servers" / ALPHA / "world" / "played-after-the-import.dat"
    world_times = times(late.parent)
    late.write_bytes(b"new chunk")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = imp.run_verify(settings(old, new))
    check("an old install that was used after the import is caught: a new file",
          code == 1 and "CHANGED" in out.getvalue() and "Do not delete" in out.getvalue()
          and "1 files that were not there" in out.getvalue(), out.getvalue()[-400:])
    late.unlink()
    os.utime(late.parent, ns=world_times)
    old_props = old / "servers" / ALPHA / "server.properties"
    was, props_times = old_props.read_bytes(), times(old_props)
    old_props.write_bytes(was[:-1] + (b"X" if was[-1:] != b"X" else b"Y"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = imp.run_verify(settings(old, new))
    check("...and a file of the same size with other contents",
          code == 1 and "1 that have changed since" in out.getvalue(), out.getvalue()[-400:])
    old_props.write_bytes(was)
    os.utime(old_props, ns=props_times)
    # A part that is gone from Kitsuden, or that the import has no record of.
    moved = new / "servers" / (BETA + ".aside")
    os.rename(new / "servers" / BETA, moved)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = imp.run_verify(settings(old, new))
    check("a server's folder that is gone from Kitsuden is MISSING",
          code == 1 and "MISSING  Creative Plots" in out.getvalue(), out.getvalue()[-300:])
    os.rename(moved, new / "servers" / BETA)
    listing = new / ".import" / "manifests" / f"server-{BETA}.sha256"
    held = listing.read_bytes()
    listing.unlink()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = imp.run_verify(settings(old, new))
    check("...and so is one the import has no record of",
          code == 1 and "no record" in out.getvalue(), out.getvalue()[-300:])
    listing.write_bytes(held)
    (new / "servers" / ALPHA / "server.properties").write_bytes(kept_props)
    (new / "servers" / BETA / "world" / "level.dat").write_bytes(
        (old / "servers" / BETA / "world" / "level.dat").read_bytes())

    # --- 7. cut short, then carried on ----------------------------------------------
    new = TMP / "new2"
    new.mkdir()
    s = settings(old, new)
    real_copy = imp._copy_file
    calls = {"n": 0}

    def dies(src, dst, st, hashing):
        if src.endswith("r.0.0.mca") and BETA in src:
            raise KeyboardInterrupt
        calls["n"] += 1
        return real_copy(src, dst, st, hashing)

    imp._copy_file = dies
    try:
        go(s, FakeDocker(running=False))
    except KeyboardInterrupt:
        pass
    finally:
        imp._copy_file = real_copy
    check("cut short mid-server, that server is not in the servers folder",
          (new / "servers" / ALPHA).is_dir() and not (new / "servers" / BETA).exists()
          and (new / ".import" / "stage" / f"server-{BETA}").is_dir())
    check("...and no secrets were written yet", not (new / "secrets").exists())
    first = calls["n"]
    (new / ".import" / "stage" / f"server-{BETA}" / "torn.kitsuden-part").write_text("half")
    calls["n"] = 0

    def counting(src, dst, st, hashing):
        calls["n"] += 1
        return real_copy(src, dst, st, hashing)

    imp._copy_file = counting
    try:
        code, said = go(s, FakeDocker(running=False))
    finally:
        imp._copy_file = real_copy
    check("started again, it carries on and finishes", code == 0 and "already here" in said,
          said[-300:])
    check("...copying only what was not there yet", 0 < calls["n"] < first,
          f"{calls['n']} files the second time, {first} the first")
    check("...and the half-written leftover did not come along",
          not same_tree(old / "servers" / BETA, new / "servers" / BETA)
          and not (new / "servers" / BETA / "torn.kitsuden-part").exists())

    # --- 8. a copy that does not match ----------------------------------------------
    new = TMP / "new3"
    new.mkdir()

    def corrupts(src, dst, st, hashing):
        digest = real_copy(src, dst, st, hashing)
        if src.endswith("lithium.jar") and ALPHA in src:
            mtime = os.stat(dst).st_mtime_ns
            with open(dst, "r+b") as fh:
                fh.write(b"\x00\x01\x02")
            os.utime(dst, ns=(mtime, mtime))
        return digest

    imp._copy_file = corrupts
    try:
        code, said = go(settings(old, new), FakeDocker(running=False))
    finally:
        imp._copy_file = real_copy
    check("a copied file that differs from its original stops the import",
          code == 1 and "does not match" in said and "lithium.jar" in said, said[-300:])
    check("...and that server never reaches the servers folder",
          not (new / "servers" / ALPHA).exists())
    check("...nor does a password file, so nothing starts on a partial copy",
          not (new / "secrets").exists())

    new = TMP / "new3b"
    new.mkdir()

    def grows(src, dst, st, hashing):
        digest = real_copy(src, dst, st, hashing)
        if src.endswith("level.dat") and BETA in src:
            with open(src, "ab") as fh:           # the old server is still writing
                fh.write(b"more")
        return digest

    imp._copy_file = grows
    try:
        code, said = go(settings(old, new), FakeDocker(running=False))
    finally:
        imp._copy_file = real_copy
        level = old / "servers" / BETA / "world" / "level.dat"
        data = level.read_bytes()[:-4]            # put the stand-in's change back
        mode, when = before[f"servers/{BETA}/world/level.dat"][2:]
        level.write_bytes(data)
        os.utime(level, ns=(when, when))
        for parent in (level.parent,):
            os.utime(parent, ns=(before[f"servers/{BETA}/world"][2],) * 2)
    check("an old install that changes while it is read stops the import",
          code == 1 and "changed while it was being copied" in said, said[-300:])

    # --- 9. room ----------------------------------------------------------------------
    new = TMP / "new4"
    new.mkdir()
    real_usage = shutil.disk_usage
    imp.shutil.disk_usage = lambda p: type("U", (), {"free": 600 * 1024 * 1024})()
    big = imp.tree_size
    imp.tree_size = lambda root, skip=frozenset(), unreadable=None: (
        (1, 200 * 1024 * 1024) if "stage" not in str(root) else (0, 0))
    try:
        code, said = go(settings(old, new), FakeDocker(running=False))
    finally:
        imp.shutil.disk_usage = real_usage
        imp.tree_size = big
    check("too little room is found before anything is copied",
          code == 1 and "not enough room" in said and not (new / "postgres").exists()
          and not (new / "servers").exists(), said[-300:])

    # --- 10. a Kitsuden that is already in use ---------------------------------------
    new = TMP / "new5"
    put(new / "postgres" / "PG_VERSION", "16\n")
    put(new / "postgres" / "base" / "own", "kitsuden's own database")
    put(new / "secrets" / "db-password", "its-own")
    code, said = go(settings(old, new), FakeDocker(running=False))
    check("a Kitsuden install already in use is not copied over",
          code == 0 and "NOT imported" in said
          and (new / "postgres" / "base" / "own").read_text() == "kitsuden's own database"
          and not (new / "servers").exists()
          and (new / "secrets" / "db-password").read_text() == "its-own", said[-300:])

    new = TMP / "new6"
    put(new / "servers" / ALPHA / "mine.txt", "a server Kitsuden already has")
    code, said = go(settings(old, new), FakeDocker(running=False))
    check("a server folder that is already there is never overwritten",
          code == 1 and "did not put it there" in said
          and (new / "servers" / ALPHA / "mine.txt").read_text()
          == "a server Kitsuden already has", said[-300:])
    check("...and that is found before anything else is copied",
          not (new / "postgres").exists() and not (new / "data").exists())

    # Docker makes the mount points ahead of time: empty folders are fine.
    new = TMP / "new7"
    for name in ("postgres", "data", "agent", "servers", "node", "redis"):
        (new / name).mkdir(parents=True)
    code, said = go(settings(old, new), FakeDocker(running=False))
    check("empty folders Docker made for the mounts do not stand in the way",
          code == 0 and (new / "postgres" / "PG_VERSION").is_file(), said[-300:])

    # --- 11. no old install -----------------------------------------------------------
    new = TMP / "new8"
    new.mkdir()
    code, said = go(settings(TMP / "nothing-here", new), FakeDocker(running=False))
    made = (new / "secrets" / "db-password").read_text().strip()
    check("no old install is a new install: a database password is made",
          code == 0 and "nothing to bring over" in said and len(made) >= 24
          and (new / "secrets" / "db-password.pg").read_text().strip() == made
          and made not in said)
    (TMP / "empty-old").mkdir()
    code, said = go(settings(TMP / "empty-old", new), FakeDocker(running=False))
    check("...once: an empty old folder later changes nothing",
          code == 0 and (new / "secrets" / "db-password").read_text().strip() == made)

    # --- 12. installs it cannot take ---------------------------------------------------
    older = TMP / "older"
    put(older / "data" / "state" / "users.json", "{}")
    new = TMP / "new9"
    new.mkdir()
    code, said = go(settings(older, new), FakeDocker(there=False))
    check("an install from before 2.2 is refused, with where to go instead",
          code == 1 and "before BlessForge 2.2" in said and "Crafty import" in said,
          said[-300:])

    other_pg = TMP / "pg15"
    shutil.copytree(old, other_pg, symlinks=True)
    (other_pg / "postgres" / "PG_VERSION").chmod(0o600)
    (other_pg / "postgres" / "PG_VERSION").write_text("15\n")
    code, said = go(settings(other_pg, new), FakeDocker(running=False))
    check("a database from another Postgres is refused, not tried",
          code == 1 and "Postgres 15" in said and not (new / "postgres").exists())

    code, said = go(settings(old, new),
                    FakeDocker(running=False, mounts={"postgres": "/mnt/ssd/bf-db"}))
    check("an old install whose folders are somewhere else is refused, naming the folder",
          code == 1 and "/mnt/ssd/bf-db" in said and not (new / "postgres").exists(),
          said[-300:])

    # --- 13. without Docker's socket ----------------------------------------------------
    new = TMP / "new10"
    new.mkdir()
    code, said = go(settings(old, new), FakeDocker(there=False))
    check("without Docker's socket and without the password, it asks for the password",
          code == 1 and "IMPORT_OLD_DB_PASSWORD" in said and not (new / "postgres").exists())
    pid = old / "postgres" / "postmaster.pid"
    pid.write_text("1\n")
    code, said = go(settings(old, new, db_password="typed-in"), FakeDocker(there=False))
    pid.unlink()
    os.utime(old / "postgres", ns=(before["postgres"][2],) * 2)
    check("...and a database that looks running is refused",
          code == 1 and "postmaster.pid" in said and not (new / "postgres").exists())
    code, said = go(settings(old, new, db_password="typed-in", verify="size"),
                    FakeDocker(there=False))
    check("...given the password it imports, and uses the one typed in",
          code == 0 and (new / "secrets" / "db-password").read_text().strip() == "typed-in"
          and not same_tree(old / "servers" / ALPHA, new / "servers" / ALPHA), said[-300:])

    # The app secret, when the old install was given it as a setting.
    new = TMP / "new11"
    new.mkdir()
    code, said = go(settings(old, new),
                    FakeDocker(running=False, env={"BLESSFORGE_SECRET": APP_SECRET}))
    key = new / "data" / "state" / "secret.key"
    check("an app secret the old install was given as a setting is carried into the state folder",
          code == 0 and key.read_text().strip() == APP_SECRET and APP_SECRET not in said
          and (os.stat(key).st_mode & 0o777) == 0o600)

    # --- 14. the old install, afterwards --------------------------------------------------
    after = snapshot(old)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    check("through all of it the old install was only read: nothing in it changed",
          not changed, ", ".join(changed[:5]))

    # --- 15. the command line and the compose file ----------------------------------------
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = imp.main(["inspect", "--old", str(old), "--old-host", OLD_HOST, "--json"])
    shown = json.loads(out.getvalue())
    check("inspect --json is a report with no settings in it",
          code == 0 and len(shown["servers"]) == 3 and DB_PASSWORD not in out.getvalue())

    compose = (ROOT / "deploy" / "kitsuden" / "docker-compose.yml").read_text()
    check("the compose file mounts the old install read-only",
          "- /DATA/AppData/blessforge:/old:ro" in compose)
    check("...makes every service that touches data wait for the import",
          compose.count("condition: service_completed_successfully") == 4)
    check("...gives the import no network", "network_mode: none" in compose)
    check("...and always fetches the image, on every service that uses it: a machine that "
          "ran the old panel holds an old 'latest' with no import in it",
          compose.count("image: ghcr.io/chargeyxd/blessforge:latest") == 4
          and compose.count("pull_policy: always") == 4)
    worker = compose[compose.index("\n  worker:"):compose.index("\n  agent:")]
    check("...and starts the worker after the panel, which writes the node's new token first",
          "kitsuden:\n        condition: service_healthy" in worker)
    check("...names its network's range, for a machine with no address pools left",
          "subnet: 10.212.71.0/24" in compose)
    check("...carries no password and no key",
          "CHANGE-ME" not in compose and 'POSTGRES_PASSWORD: "' not in compose
          and 'CURSEFORGE_API_KEY_B64: ""' in compose)
    check("...and shares no folder or container name with the old install",
          "/DATA/AppData/blessforge/" not in compose
          and "container_name: blessforge" not in compose)
    dockerfile = (ROOT / "Dockerfile").read_text()
    check("the image carries the importer where the compose file runs it",
          "COPY deploy/kitsuden/import_old.py ./deploy/kitsuden/import_old.py" in dockerfile
          and "/app/deploy/kitsuden/import_old.py" in compose)

    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed")
    shutil.rmtree(TMP, ignore_errors=True)
    return passed == len(results)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
