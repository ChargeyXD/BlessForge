#!/usr/bin/env python3
"""Run every offline suite, the over-HTTP suites and the front-end checks.

Each `dev/tools/test_*.py` is its own program with its own temporary state,
so this only starts them one after another and adds up who failed. It is
what CI runs (.github/workflows/tests.yml), and what to run before a push.

    python dev/tools/run_all_tests.py              # everything
    python dev/tools/run_all_tests.py --database   # only what touches the database
    python dev/tools/run_all_tests.py test_doors   # by name

With TEST_DATABASE_URL set, the database suites use that Postgres -- and DROP
everything in it first, so point it at a database that exists only for tests.

Exit status is non-zero if anything failed.
"""
from __future__ import annotations

import pathlib
import subprocess
import sys
import time

TOOLS = pathlib.Path(__file__).resolve().parent
ROOT = TOOLS.parents[1]
# Longest any one file has taken, several times over: a hung suite should
# fail the run, not hold it until the CI job's own limit.
LIMIT = 900


def uses_database(path: pathlib.Path) -> bool:
    return "import _dbtest" in path.read_text(encoding="utf-8")


def run(label: str, argv: list[str]) -> bool:
    started = time.time()
    try:
        r = subprocess.run([sys.executable, *argv], cwd=ROOT, capture_output=True,
                           text=True, timeout=LIMIT)
        text, code = r.stdout + r.stderr, r.returncode
    except subprocess.TimeoutExpired as e:
        text = (e.stdout or b"").decode("utf-8", "replace") if isinstance(e.stdout, bytes) \
            else (e.stdout or "")
        text += f"\nTIMED OUT after {LIMIT}s"
        code = 1
    took = time.time() - started
    tally = [ln for ln in text.splitlines() if "checks passed" in ln]
    print(f"{'ok  ' if code == 0 else 'FAIL'}  {label:<28} {took:6.1f}s  "
          f"{'; '.join(t.strip() for t in tally)}", flush=True)
    if code != 0:
        # Only what failed, and the end of the output: the rest is noise in a
        # log somebody is reading to find one line.
        lines = text.splitlines()
        shown = [ln for ln in lines if not ln.startswith("PASS")][-60:]
        print("\n".join("      " + ln for ln in shown), flush=True)
    return code == 0


def main(argv: list[str]) -> int:
    only_db = "--database" in argv
    names = [a for a in argv if not a.startswith("--")]
    suites = sorted(p for p in TOOLS.glob("test_*.py") if not p.stem.endswith("_http"))
    if only_db:
        suites = [p for p in suites if uses_database(p)]
    if names:
        suites = [p for p in suites if p.stem in names]
    failed = [p.stem for p in suites if not run(p.stem, [str(p)])]
    if not names or any(n.endswith("_http") for n in names):
        http = [n for n in names if n.endswith("_http")]
        if not run("over HTTP", [str(TOOLS / "run_http_tests.py"), *http]):
            failed.append("run_http_tests")
    if not names and not only_db:
        if not run("front end", [str(TOOLS / "check_frontend.py")]):
            failed.append("check_frontend")
    print(f"\n{'FAILED: ' + ', '.join(failed) if failed else 'everything passed'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
