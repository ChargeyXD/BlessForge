#!/usr/bin/env python3
"""A live check of the move from BlessForge to Kitsuden, over the two panels' own API.

Two halves, run on a machine with Docker (the test workflow runs them on a
throwaway runner; nothing here is for a machine with real servers on it):

    check_import.py seed  --url http://127.0.0.1:8710 --out seed.json
        against the OLD panel: signs in to a brand-new install, sets a
        password, creates one Paper server and boots it once so it has a
        world, and writes down what it made.

    check_import.py check --url http://127.0.0.1:8710 --seed seed.json \
                          --old /DATA/AppData/blessforge --new /DATA/AppData/kitsuden
        against KITSUDEN, after its import step ran: the same account signs
        in, the same server is listed with its name and port, its files are
        in Kitsuden's folder and match the old ones, and it boots.

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request

PASSPHRASE = "live scripts passphrase"
results: list[bool] = []


def check(name: str, cond, extra: str = "") -> bool:
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}"
          + (f"  — {extra}" if extra and not cond else ""), flush=True)
    return bool(cond)


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method: str, path: str, body: dict | None = None, timeout: float = 60):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"detail": raw[:300].decode("utf-8", "replace")}

    def wait_up(self, seconds: int = 240) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                if self.call("GET", "/api/healthz", timeout=5)[0] == 200:
                    return True
            except OSError:
                pass
            time.sleep(2)
        return False

    def follow(self, job_id: str, seconds: int) -> dict:
        deadline = time.time() + seconds
        snap: dict = {}
        while time.time() < deadline:
            status, snap = self.call("GET", f"/api/jobs/{job_id}")
            if status == 200 and snap.get("status") in ("done", "error", "cancelled"):
                return snap
            time.sleep(3)
        return {**(snap or {}), "status": "timeout"}

    def instances(self) -> list[dict]:
        status, body = self.call("GET", "/api/instances")
        return (body or {}).get("items") or [] if status == 200 else []


def seed(args) -> bool:
    api = Api(args.url)
    if not check("the old panel answers", api.wait_up()):
        return False
    status, body = api.call("POST", "/api/auth/login",
                            {"username": "admin", "password": "password"})
    if not check("its first-run account signs in", status == 200, f"{status} {body}"):
        return False
    status, body = api.call("POST", "/api/auth/password",
                            {"current": "password", "password": PASSPHRASE})
    check("...and sets a password of its own", status == 200, f"{status} {body}")
    status, body = api.call("POST", "/api/auth/login",
                            {"username": "admin", "password": PASSPHRASE})
    check("...which then signs in", status == 200, f"{status} {body}")

    name = "Import Check"
    # A brand-new install's worker can start before the panel has registered
    # the machine's own agent, and then knows no node until it looks again.
    snap: dict = {}
    for attempt in range(8):
        status, body = api.call("POST", "/api/provision/server", {
            "name": name, "loader": "paper", "minecraft": args.minecraft,
            "port": args.port, "mem_max": 2, "online_mode": False})
        if not (status == 200 and body.get("job_id")):
            break
        snap = api.follow(body["job_id"], 900)
        if "no node" not in str(snap.get("error") or ""):
            break
        print(f"NOTE  no node yet (try {attempt + 1}); waiting", flush=True)
        time.sleep(15)
    if not check("a Paper server is asked for", status == 200 and body.get("job_id"),
                 f"{status} {body}"):
        return False
    made = snap.get("status") == "done"
    check("...and created", made,
          "" if made else json.dumps({"error": snap.get("error"), "log": [
              line.get("message") for line in (snap.get("log") or [])][-6:]})[:900])
    if not made:
        return False
    server = next((i for i in api.instances() if i.get("name") == name), None)
    if not check("it is in the old panel's list", server is not None):
        return False
    sid = server["server_id"]

    # Boot it once so the folder holds a real world. Not what is being
    # proved here (the old panel's own tests did that in their day), so a
    # boot that fails is noted and the move is still checked.
    booted = False
    status, body = api.call("POST", f"/api/instances/{sid}/smoke-test", {"timeout": 600})
    if status == 200 and body.get("job_id"):
        boot = api.follow(body["job_id"], 900)
        booted = ((boot.get("result") or {}).get("outcome") or boot.get("status")) == "ready"
    print(f"NOTE  the old panel {'booted it once' if booted else 'did not boot it'}", flush=True)

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump({"server_id": sid, "name": name, "port": server.get("port"),
                   "booted": booted}, fh)
    return all(results)


def sha256_tree(root: str) -> dict:
    out = {}
    for folder, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(folder, name)
            if os.path.islink(path):
                continue
            digest = hashlib.sha256()
            with open(path, "rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(block)
            out[os.path.relpath(path, root)] = digest.hexdigest()
    return out


def verify(args) -> bool:
    with open(args.seed, encoding="utf-8") as fh:
        made = json.load(fh)
    sid = made["server_id"]

    # The files first, before Kitsuden has started the server and changed any.
    old_files = sha256_tree(os.path.join(args.old, "servers", sid))
    new_files = sha256_tree(os.path.join(args.new, "servers", sid))
    check("the server's folder is in Kitsuden with every file of the old one",
          old_files and set(old_files) <= set(new_files),
          f"{len(old_files)} old, {len(new_files)} new")
    differ = sorted(k for k in old_files if new_files.get(k) != old_files[k])
    check("...each one identical", not differ, ", ".join(differ[:5]))
    if made.get("booted"):
        check("...its world among them",
              any(k.endswith("level.dat") for k in new_files), str(sorted(new_files)[:8]))
    check("the import says it finished",
          json.load(open(os.path.join(args.new, ".import", "journal.json"),
                         encoding="utf-8")).get("finished"))

    api = Api(args.url)
    if not check("Kitsuden answers", api.wait_up()):
        return False
    status, body = api.call("GET", "/api/healthz")
    check("it says it is Kitsuden", status == 200 and (body or {}).get("app") == "Kitsuden",
          f"{status} {str(body)[:200]}")
    status, body = api.call("POST", "/api/auth/login",
                            {"username": "admin", "password": PASSPHRASE})
    if not check("the old account signs in to Kitsuden with its old password",
                 status == 200 and not (body or {}).get("two_factor"), f"{status} {body}"):
        return False

    # The agent registers again with its new token; give it a moment.
    server = None
    deadline = time.time() + 180
    while time.time() < deadline:
        server = next((i for i in api.instances() if i.get("server_id") == sid), None)
        if server and server.get("state") not in (None, "orphan", "unknown") \
                and not server.get("node_down"):
            break
        time.sleep(3)
    if not check("the imported server is in Kitsuden's list", server is not None):
        return False
    check("...with its name and its port",
          server.get("name") == made["name"] and server.get("port") == made["port"],
          f"{server.get('name')} {server.get('port')}")
    check("...on a node that is reporting in",
          not server.get("node_down") and server.get("state") != "orphan",
          f"state {server.get('state')}")

    status, body = api.call("POST", f"/api/instances/{sid}/smoke-test", {"timeout": 600})
    if check("Kitsuden is asked to boot it", status == 200 and (body or {}).get("job_id"),
             f"{status} {body}"):
        boot = api.follow(body["job_id"], 900)
        result = boot.get("result") or {}
        outcome = result.get("outcome") or boot.get("status")
        check("...and it boots from the copied files", outcome == "ready",
              f"{outcome}: {(result.get('log_tail') or boot.get('error') or '')[-600:]}")
    return all(results)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="action", required=True)
    a = sub.add_parser("seed")
    a.add_argument("--url", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--port", type=int, default=25570)
    a.add_argument("--minecraft", default="1.21.4")
    b = sub.add_parser("check")
    b.add_argument("--url", required=True)
    b.add_argument("--seed", required=True)
    b.add_argument("--old", required=True)
    b.add_argument("--new", required=True)
    args = ap.parse_args()
    ok = seed(args) if args.action == "seed" else verify(args)
    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
