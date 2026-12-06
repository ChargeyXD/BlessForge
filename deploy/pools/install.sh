#!/bin/sh
# BlessForge: let this machine's kernel hold the two RAM pools apart.
#
#     sudo sh deploy/pools/install.sh                 the standard install
#     sudo sh deploy/pools/install.sh --state DIR     the agent's state folder, if elsewhere
#     sh deploy/pools/install.sh --show               print what would be installed; changes nothing
#     sudo sh deploy/pools/install.sh --remove        take it all out again
#
# Run once on a machine that runs servers, by whoever owns the machine. It is
# the only part of the pools that needs root, which is why it is here and not
# in the agent: the agent never writes a cgroup and never makes a privileged
# container, with no exception.
#
# What it installs (and nothing else; --show prints every byte first):
#
#   /usr/local/sbin/blessforge-pools           reads the agent's pools.env, sets two ceilings
#   /etc/systemd/system/
#       blessforge-house.slice                 the house's servers
#       blessforge-commercial.slice            sold servers
#       blessforge-pools.service               runs the script above (as root, locked down)
#       blessforge-pools.path                  ...whenever pools.env changes
#       blessforge-pools.timer                 ...and at boot, and every ten minutes
#
# The agent then puts each server's container under its pool's slice, and
# reads the ceilings back from the kernel before it says they hold. Nothing
# here opens a port, adds a user or touches Docker's configuration.
#
# Needs: systemd, cgroup v2, and Docker using its systemd cgroup driver (what
# Docker does by default on such a machine).
set -eu
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
LC_ALL=C
export LC_ALL

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
STANDARD_STATE=/DATA/AppData/blessforge/agent
SBIN=/usr/local/sbin/blessforge-pools
UNITS=/etc/systemd/system
OURS="blessforge-house.slice blessforge-commercial.slice blessforge-pools.service \
blessforge-pools.path blessforge-pools.timer"

say() { printf '%s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

mode=install
state=
while [ $# -gt 0 ]; do
    case $1 in
        --state)   [ $# -ge 2 ] || die "--state needs a folder"; state=$2; shift ;;
        --state=*) state=${1#--state=} ;;
        --show)    mode=show ;;
        --remove)  mode=remove ;;
        -h | --help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option $1 (see --help)" ;;
    esac
    shift
done

# The folder goes into unit files root's systemd reads, so it is held to what
# cannot mean anything else there: an absolute path of letters, digits, dot,
# dash, underscore and slash, with no `..` in it.
check_state() {
    if [ -z "$state" ]; then
        [ -d "$STANDARD_STATE" ] || [ "$mode" = show ] || die \
            "say where the agent keeps its state: --state DIR (the folder mounted at /var/lib/blessforge-agent in its container, or state_dir in agent.toml)"
        state=$STANDARD_STATE
    fi
    while [ "$state" != / ] && [ "${state%/}" != "$state" ]; do state=${state%/}; done
    case $state in
        /) die "--state cannot be /" ;;
        /*) ;;
        *) die "--state must be a full path, starting with /" ;;
    esac
    case $state in
        *[!A-Za-z0-9._/-]*) die "--state may hold only letters, digits, . _ - and /" ;;
    esac
    case $state/ in
        */../* | */./* | *//*) die "--state must be a plain path, without .. or // in it" ;;
    esac
    case $state/ in
        /tmp/* | /var/tmp/*) die \
            "--state is under /tmp: the unit that reads it is given a /tmp of its own and would never see it (and an agent's state does not belong where a reboot empties it)" ;;
    esac
    [ "$mode" = show ] || [ -d "$state" ] || die "$state is not a folder on this machine"
}

unit_slice() {     # $1: whose servers
    cat <<EOF
# Installed by BlessForge (deploy/pools/install.sh). Its ceiling is set by
# blessforge-pools.service, from the split chosen in the panel's config.
[Unit]
Description=BlessForge RAM pool: $1

[Slice]
MemoryAccounting=yes
CPUAccounting=yes
EOF
}

unit_service() {
    cat <<EOF
# Installed by BlessForge (deploy/pools/install.sh).
[Unit]
Description=BlessForge: set the RAM pools' ceilings from the agent's split
Wants=blessforge-house.slice blessforge-commercial.slice
After=blessforge-house.slice blessforge-commercial.slice
Before=docker.service
RequiresMountsFor=$state
# Run as often as the split changes. systemd's default (five starts in ten
# seconds, then refuse) would switch the watch off for good after a few
# quick changes; the path unit's own limit is what stops a runaway writer.
StartLimitIntervalSec=0

[Service]
Type=oneshot
ExecStart=$SBIN apply $state/pools.env
TimeoutStartSec=30
# It reads one file and talks to systemd. It needs nothing else.
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
PrivateDevices=yes
PrivateNetwork=yes
ProtectKernelModules=yes
ProtectKernelTunables=yes
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallArchitectures=native

[Install]
WantedBy=multi-user.target
EOF
}

unit_path() {
    cat <<EOF
# Installed by BlessForge (deploy/pools/install.sh).
[Unit]
Description=BlessForge: watch the agent's RAM split

[Path]
PathChanged=$state/pools.env
Unit=blessforge-pools.service

[Install]
WantedBy=paths.target
EOF
}

unit_timer() {
    cat <<EOF
# Installed by BlessForge (deploy/pools/install.sh). The path unit is what
# normally runs the service; this puts right anything that drifted.
[Unit]
Description=BlessForge: re-check the RAM pools' ceilings

[Timer]
OnBootSec=1min
OnUnitActiveSec=10min
Unit=blessforge-pools.service

[Install]
WantedBy=timers.target
EOF
}

unit() {
    case $1 in
        blessforge-house.slice)      unit_slice "the house's own servers" ;;
        blessforge-commercial.slice) unit_slice "sold servers" ;;
        blessforge-pools.service)    unit_service ;;
        blessforge-pools.path)       unit_path ;;
        blessforge-pools.timer)      unit_timer ;;
    esac
}

need_root() {
    [ "$(id -u)" = 0 ] || die "this changes the system: run it with sudo (or read it first with --show)"
    [ -d /run/systemd/system ] || die \
        "this machine does not run systemd, which is what holds the pools' groups. Nothing was installed; BlessForge still counts memory at every start."
}

if [ "$mode" = show ]; then
    check_state
    say "# ---- $SBIN (mode 0755, root) ----"
    cat "$HERE/blessforge-pools"
    for u in $OURS; do
        say
        say "# ---- $UNITS/$u (mode 0644, root) ----"
        unit "$u"
    done
    exit 0
fi

if [ "$mode" = remove ]; then
    need_root
    systemctl disable --now blessforge-pools.path blessforge-pools.timer \
        blessforge-pools.service >/dev/null 2>&1 || true
    for s in blessforge-house.slice blessforge-commercial.slice; do
        # Servers running in a slice stay in it until they stop; take its
        # ceiling off now, then forget what was set.
        systemctl set-property "$s" MemoryMax=infinity MemorySwapMax=infinity \
            >/dev/null 2>&1 || true
        systemctl revert "$s" >/dev/null 2>&1 || true
    done
    for u in $OURS; do rm -f "$UNITS/$u"; done
    rm -f "$SBIN"
    systemctl daemon-reload
    say "Removed. Servers that are running stay in their slice, without a ceiling, until"
    say "they are next restarted. The agent goes back to counting memory at each start."
    exit 0
fi

# ---- install ----------------------------------------------------------------------------
need_root
check_state
[ -f /sys/fs/cgroup/cgroup.controllers ] || die \
    "this machine uses cgroup v1, which cannot hold the pools apart. Nothing was installed; BlessForge still counts memory at every start."
if command -v docker >/dev/null 2>&1; then
    driver=$(docker info --format '{{.CgroupDriver}}' 2>/dev/null || true)
    [ -z "$driver" ] || [ "$driver" = systemd ] || die \
        "Docker here uses its '$driver' cgroup driver; the pools' groups need its systemd driver (\"exec-opts\": [\"native.cgroupdriver=systemd\"] in /etc/docker/daemon.json). Nothing was installed."
fi
[ -f "$HERE/blessforge-pools" ] || die "blessforge-pools is missing beside this script"

install -d -m 0755 -o root -g root "$(dirname "$SBIN")"
install -m 0755 -o root -g root "$HERE/blessforge-pools" "$SBIN"
for u in $OURS; do
    unit "$u" > "$UNITS/$u.new"
    chown root:root "$UNITS/$u.new"
    chmod 0644 "$UNITS/$u.new"
    mv -f "$UNITS/$u.new" "$UNITS/$u"
done
systemctl daemon-reload
systemctl start blessforge-house.slice blessforge-commercial.slice
systemctl enable blessforge-pools.service >/dev/null 2>&1
systemctl enable --now blessforge-pools.path blessforge-pools.timer >/dev/null 2>&1
# Now, with whatever split the agent already holds. The path unit above was
# started first, so a change from this moment on is not missed.
systemctl start blessforge-pools.service || die \
    "installed, but the first run failed: see 'systemctl status blessforge-pools'"

say "Installed. The two groups, as the kernel has them now:"
"$SBIN" show | sed 's/^/    /'
say
say "From here the agent places each server it starts in its pool's group. Servers"
say "that were already running stay outside until they are restarted; the Memory"
say "screen in config says when the kernel is holding the pools apart, and why not"
say "until then."
if [ ! -e "$state/pools.env" ]; then
    say
    say "Note: there is no pools.env in $state yet. An agent from before this"
    say "change does not write one; update the agent, and check that --state is"
    say "its state folder."
fi
