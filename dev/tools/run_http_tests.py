#!/usr/bin/env python3
"""Boot a disposable BlessForge and run the over-HTTP suites against it.

Each suite walks a FIRST-RUN path, so it needs a server whose state is
empty -- and pointing it at a real instance would create and delete accounts
there. This starts one PER SUITE on a spare port, with a fresh temporary
DATA_DIR / STATE_DIR and database and that suite's own settings (one panel
as on a home network, or six addresses as on a public install), runs the
suite, and tears the server down whatever happens. The database is a SQLite file in that directory, or
-- with TEST_DATABASE_URL set -- that Postgres, emptied first (so point it
at a database that exists only for tests).

    python dev/tools/run_http_tests.py              # every HTTP suite
    python dev/tools/run_http_tests.py test_auth_http

Exit status is non-zero if any suite failed or the server never came up.
"""
from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]

_DOORS = ("home", "console", "panel", "config", "dash", "support")
# suite -> the settings its server starts with
SUITES = {
    # One panel on whatever address was used: every install before the doors.
    "test_auth_http": {},
    # A public install: six addresses, no shipped account, setup by code.
    "test_doors_http": {
        "BLESSFORGE_HOSTS": ",".join(f"{d}={d}.bf.test" for d in _DOORS),
        "BLESSFORGE_SERVE": "all",
    },
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_up(url: str, seconds: float = 40) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url + "/api/healthz", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:      # noqa: BLE001 -- still starting
            time.sleep(0.4)
    return False


def empty_database(url: str) -> None:
    """Drop and recreate the public schema of a test-only Postgres."""
    import asyncio
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    async def go():
        eng = create_async_engine(url)
        async with eng.begin() as conn:
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
        await eng.dispose()
    asyncio.run(go())


def run_suite(name: str) -> bool:
    """One suite against its own fresh server. True if it passed."""
    data = pathlib.Path(tempfile.mkdtemp(prefix="bf-http-"))
    test_db = os.environ.get("TEST_DATABASE_URL", "").strip()
    if test_db:
        empty_database(test_db)
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "DATA_DIR": str(data),
        "STATE_DIR": str(data / "state"),
        "CACHE_DIR": str(data / "cache"),
        "PORT": str(port),
        # Nothing reachable: the suites test the gate, not the integrations,
        # and a key or endpoint inherited from the shell would only slow
        # the health check down.
        "CURSEFORGE_API_KEY": "", "CURSEFORGE_API_KEY_B64": "",
        "OLLAMA_URL": "", "MODRINTH_ENABLED": "false",
        "DATABASE_URL": test_db,
        # The doors are the suite's to choose, never the shell's.
        "BLESSFORGE_HOSTS": "", "BLESSFORGE_SERVE": "", "TRUSTED_PROXIES": "",
        "BLESSFORGE_FIRST_RUN": "",
        **SUITES.get(name, {}),
    }
    log_path = data / "server.log"
    log = open(log_path, "wb")
    # The fleet routes need something to list: the in-memory engine, seeded
    # with the two servers (aaaa1111, bbbb2222) the suites name.
    env.update(ENGINE="mock", ENGINE_MOCK_SEED="true")
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
         # As the image runs it: the app decides whose forwarded headers to
         # believe (app/surfaces.py), not the server in front of it.
         "--no-proxy-headers"],
        cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_up(url):
            print(f"FAIL  the server for {name} never answered on {url}")
            print(log_path.read_text(errors="replace")[-2000:])
            return False
        print(f"== {name} ({'postgres' if test_db else 'sqlite'})")
        r = subprocess.run(
            [sys.executable, str(ROOT / "dev" / "tools" / f"{name}.py")],
            cwd=ROOT, env={**env, "BF_URL": url, "BF_LOG": str(log_path)})
        if r.returncode != 0:
            print(f"-- the server's log, for {name}:")
            print(log_path.read_text(errors="replace")[-3000:])
        return r.returncode == 0
    finally:
        server.terminate()
        try:
            server.wait(10)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()


def main(argv: list[str]) -> int:
    failed = [name for name in (argv or list(SUITES)) if not run_suite(name)]
    if failed:
        print(f"\nFAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
