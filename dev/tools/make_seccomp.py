#!/usr/bin/env python3
"""Build agent/seccomp/game.json: Docker's default seccomp profile, with
`ioctl` allowed for every request except the ones that move a file out of
its disk quota project (agent/quotas.py).

    python dev/tools/make_seccomp.py path/to/moby/default.json

The base is moby's profile (github.com/moby/profiles, seccomp/default.json,
Apache License 2.0; see agent/seccomp/NOTICE). The one built in is the file
whose SHA-256 is BASE_SHA256 below; to take a newer one, run this on it and
update the hash.

Why the ioctl part is built this way: the kernel reads an ioctl's request as
32 bits, and seccomp compares all 64, so a plain "not equal" can be passed
by setting a high bit; and a rule with two conditions on one argument does
not hold both in Docker's profiles. So `ioctl` is allowed by a set of
"masked equal" rules that together cover every 32-bit request (with the high
half zero) except the refused ones, plus requests with bit 31 set as an int
caller sign-extends them (none of the refused ones has it). Anything else,
the refused requests included, gets the profile's default: EPERM.
"""
import hashlib
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "agent" / "seccomp" / "game.json"
BASE_SHA256 = "3320527d4568265ac97a077609b1bfd4cfd0d789eeb9239b7e094b1526675406"

# FS_IOC_FSSETXATTR sets a file's project id; FS_IOC_SETFLAGS (and its
# 32-bit twin) can clear a folder's project inheritance.
REFUSED = (0x401C5820, 0x40086602, 0x40046602)
HIGH = 0xFFFFFFFF00000000


def blocks(points, bits=32):
    """(value, prefix length) blocks covering every value but the points."""
    out = []
    stack = [(0, 0, sorted(set(points)))]
    while stack:
        prefix, length, members = stack.pop()
        if not members:
            out.append((prefix, length))
            continue
        if length == bits:
            continue
        shift = bits - 1 - length
        for bit in (1, 0):
            stack.append((prefix | (bit << shift), length + 1,
                          [m for m in members if (m >> shift) & 1 == bit]))
    return sorted(out)


def ioctl_rules():
    rules = []
    for value, length in blocks(REFUSED):
        mask = HIGH | ((((1 << length) - 1) << (32 - length)) if length else 0)
        rules.append({"names": ["ioctl"], "action": "SCMP_ACT_ALLOW",
                      "args": [{"index": 1, "value": mask, "valueTwo": value,
                                "op": "SCMP_CMP_MASKED_EQ"}]})
    rules.append({"names": ["ioctl"], "action": "SCMP_ACT_ALLOW",
                  "args": [{"index": 1, "value": 0xFFFFFFFF80000000,
                            "valueTwo": 0xFFFFFFFF80000000, "op": "SCMP_CMP_MASKED_EQ"}]})
    return rules


def build(base: dict) -> dict:
    profile = json.loads(json.dumps(base))
    for rule in profile["syscalls"]:
        rule["names"] = [n for n in rule["names"] if n not in ("ioctl", "file_setattr")]
    profile["syscalls"] = [r for r in profile["syscalls"] if r["names"]]
    profile["syscalls"].extend(ioctl_rules())
    return profile


def main():
    raw = pathlib.Path(sys.argv[1]).read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != BASE_SHA256:
        print(f"note: the base is {digest}, not {BASE_SHA256}; update BASE_SHA256 "
              "if this is the one to build in")
    OUT.write_text(json.dumps(build(json.loads(raw)), indent=1) + "\n")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
