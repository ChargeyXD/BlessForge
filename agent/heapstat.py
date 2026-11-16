"""How much of its heap a server is actually using.

A container's memory reading is the wrong number to show for a Minecraft
server, twice over.

It is the resident set, and Aikar's flags -- which BlessForge writes -- include
`-XX:+AlwaysPreTouch`. That makes the JVM touch every page of its heap at
startup, so that later allocation never stalls on the kernel; a side effect
is that the whole heap is resident from the first second. An 8 GB server
then reads "8 GB used" while a single player stands in an empty world, and it
reads the same when the heap really is full. The gauge was pinned at the top
and said nothing.

And even without pre-touch, a JVM does not give pages back: a heap that
filled once and was then collected stays resident. The resident set is a
high-water mark, not a level.

What a person wants to know is how full the heap is -- and only the JVM
knows that. The runtime images are JREs (no jcmd, no jstat), and
`-XX:+PerfDisableSharedMem`, also one of Aikar's, removes the counters those
tools read anyway. So the JVM is asked to write it down itself: one line per
collection, into the server's own scratch folder, in the format every JVM
since 8 can produce. Nothing is attached, nothing is exec'd into the
container, and reading it back is the end of a small file.

    [12.345s] GC(7) Pause Young (Normal) (G1 Evacuation Pause) 3210M->1180M(8192M) 14.2ms
                                                                ^^^^^  ^^^^^  ^^^^^
                                                             before   after  committed

`after` is the reading: what survived the last collection is what the server
is really holding. It moves at each collection rather than continuously,
which on a busy server is every few seconds and on an idle one is as often as
it needs to be -- an idle heap is not changing.

The line is added through JAVA_TOOL_OPTIONS, before the command's own flags,
so a pack that sets up its own GC logging is not disturbed: unified logging
takes any number of outputs, and on Java 8 a later -Xloggc simply wins (and
this reading goes quiet, which every caller treats as "not known").
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from agent import files

GC_LOG = "gc.log"
# One megabyte of one-line summaries is about ten thousand collections: more
# than a day on a busy server before it rotates, and the newest are at the end.
LOG_BYTES = 1024 * 1024
TAIL_BYTES = 6 * 1024

_UNITS = {"B": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}

# before->after(committed). ZGC writes a share after each size and no
# committed figure: "104M(10%)->20M(2%)". Both shapes, one pattern.
_HEAP = re.compile(
    r"(\d+(?:\.\d+)?)([BKMGT])(?:\(\d+%\))?->"
    r"(\d+(?:\.\d+)?)([BKMGT])(?:\(\d+%\))?"
    r"(?:\((\d+(?:\.\d+)?)([BKMGT])\))?")


def jvm_options(java_major: int | None, tmp: str) -> list[str]:
    """The flags that make this JVM write its collections down, or none.

    None when the Java version is not known: an -Xlog on a Java 8 JVM, or an
    -Xloggc with rotation flags on a Java 17 one, is an option the JVM does
    not recognise, and a JVM that does not recognise an option does not
    start. A missing reading costs a gauge; a wrong flag costs the server.
    """
    try:
        major = int(java_major or 0)
    except (TypeError, ValueError):
        return []
    path = f"{tmp.rstrip('/')}/{GC_LOG}"
    if major >= 9:
        return [f"-Xlog:gc:file={path}:uptime:filecount=1,filesize={LOG_BYTES // 1024}k"]
    if major == 8:
        return [f"-Xloggc:{path}", "-XX:+UseGCLogFileRotation",
                "-XX:NumberOfGCLogFiles=1", f"-XX:GCLogFileSize={LOG_BYTES // 1024}K"]
    return []


def _size(number: str, unit: str) -> int:
    return int(float(number) * _UNITS[unit])


def parse(text: str) -> dict | None:
    """The newest collection in a piece of GC log: used after it, used before
    it, and the heap committed at the time (None where the collector does not
    say)."""
    for line in reversed((text or "").splitlines()):
        m = _HEAP.search(line)
        if not m:
            continue
        before, after = _size(m.group(1), m.group(2)), _size(m.group(3), m.group(4))
        committed = _size(m.group(5), m.group(6)) if m.group(5) else None
        if committed is not None and after > committed:
            continue                    # not a heap line after all
        return {"heap_used": after, "heap_before": before, "heap_committed": committed}
    return None


def read(folder: Path, tmp_name: str) -> dict | None:
    """This server's heap as of its last collection, or None when it has not
    collected yet (or is not writing the log at all).

    Through the file jail like every other read of a server's folder: the
    scratch folder belongs to the server and to every mod in it, so a log
    that turns out to be a link somewhere else is not followed.
    """
    # Java 8 with rotation writes gc.log.0.current; 9+ writes gc.log and
    # moves the old one to gc.log.0.
    for name in (GC_LOG, f"{GC_LOG}.0.current", f"{GC_LOG}.0"):
        rel = f"{tmp_name}/{name}"
        try:
            text = files.read_tail(folder, rel, TAIL_BYTES)
        except (files.JailError, OSError):
            continue
        found = parse(text)
        if found is None:
            continue
        try:
            found["heap_at"] = os.stat(files.resolve(folder, rel)).st_mtime
        except (files.JailError, OSError):
            found["heap_at"] = time.time()
        return found
    return None
