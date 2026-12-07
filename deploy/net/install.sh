#!/bin/sh
# BlessForge: wall in the network that sold servers run on.
#
#     sudo sh deploy/net/install.sh              install it
#     sh deploy/net/install.sh --show            print what would be installed; changes nothing
#     sudo sh deploy/net/install.sh --remove     take it all out again
#
# Run once on a machine that will run SOLD servers, by whoever owns the
# machine. A machine that only runs your own servers does not need it. It is
# the only part of the closed network that needs root, which is why it is
# here and not in the agent: the agent never loads a firewall rule and never
# makes a privileged container, with no exception.
#
# What it installs (and nothing else; --show prints every byte first):
#
#   /usr/local/sbin/blessforge-net            loads one firewall table; takes no input
#   /etc/systemd/system/
#       blessforge-net.service                runs it (as root, locked down), before Docker
#       blessforge-net.timer                  ...at boot, and again every minute
#
# The table is nftables' `inet blessforge_sold` (and `bridge blessforge_sold`
# where the kernel can). It is about the interfaces named bfs-* only: the
# bridges of the Docker networks the agent makes, one for each sold server
# and one for its check. Your own servers,
# other containers and any firewall you already run are not touched; nothing
# here opens a port, adds a user or changes Docker's configuration.
#
# The agent then proves the wall from inside a container before it starts
# any sold server, and the config address shows what it found.
#
# Needs: systemd and nftables (the `nft` command).
set -eu
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
LC_ALL=C
export LC_ALL

HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SBIN=/usr/local/sbin/blessforge-net
UNITS=/etc/systemd/system
OURS="blessforge-net.service blessforge-net.timer"

say() { printf '%s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

mode=install
while [ $# -gt 0 ]; do
    case $1 in
        --show)    mode=show ;;
        --remove)  mode=remove ;;
        -h | --help) sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) die "unknown option $1 (see --help)" ;;
    esac
    shift
done

unit_service() {
    cat <<EOF
# Installed by BlessForge (deploy/net/install.sh).
[Unit]
Description=BlessForge: wall in the network sold servers run on
Before=docker.service
# Run every minute by its timer: systemd's default (five starts in ten
# seconds, then refuse) must never switch it off.
StartLimitIntervalSec=0

[Service]
Type=oneshot
ExecStart=$SBIN apply
TimeoutStartSec=30
# Said in the journal when something is wrong, not once a minute.
LogLevelMax=notice
RuntimeDirectory=blessforge-net
RuntimeDirectoryPreserve=yes
# It loads one table into the kernel's firewall. It needs nothing else.
NoNewPrivileges=yes
CapabilityBoundingSet=CAP_NET_ADMIN
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_NETLINK AF_UNIX
RestrictSUIDSGID=yes
LockPersonality=yes
MemoryDenyWriteExecute=yes
SystemCallArchitectures=native

[Install]
WantedBy=multi-user.target
EOF
}

unit_timer() {
    cat <<EOF
# Installed by BlessForge (deploy/net/install.sh). Something else on the
# machine can empty the kernel's firewall (a firewall reload that starts
# from nothing does); this puts the table back within a minute.
[Unit]
Description=BlessForge: keep the sold servers' firewall table loaded

[Timer]
OnBootSec=30s
OnUnitActiveSec=1min
AccuracySec=10s
Unit=blessforge-net.service

[Install]
WantedBy=timers.target
EOF
}

unit() {
    case $1 in
        blessforge-net.service) unit_service ;;
        blessforge-net.timer)   unit_timer ;;
    esac
}

need_root() {
    [ "$(id -u)" = 0 ] || die "this changes the system: run it with sudo (or read it first with --show)"
    [ -d /run/systemd/system ] || die \
        "this machine does not run systemd, which is what keeps the table loaded. Nothing was installed; the agent goes on refusing to start sold servers here."
}

if [ "$mode" = show ]; then
    say "# ---- $SBIN (mode 0755, root) ----"
    cat "$HERE/blessforge-net"
    for u in $OURS; do
        say
        say "# ---- $UNITS/$u (mode 0644, root) ----"
        unit "$u"
    done
    exit 0
fi

if [ "$mode" = remove ]; then
    need_root
    systemctl disable --now blessforge-net.timer blessforge-net.service >/dev/null 2>&1 || true
    if [ -x "$SBIN" ]; then
        "$SBIN" remove || die "the table could not be removed; nothing else was changed"
    elif command -v nft >/dev/null 2>&1; then
        sh "$HERE/blessforge-net" remove || die "the table could not be removed; nothing else was changed"
    fi
    for u in $OURS; do rm -f "$UNITS/$u"; done
    rm -f "$SBIN"
    systemctl daemon-reload
    say "Removed. From now the agent refuses to start a sold server on this machine."
    say "Sold servers that are running right now keep running, WITHOUT the wall:"
    say "stop them, or install this again."
    exit 0
fi

# ---- install ----------------------------------------------------------------------------
need_root
command -v nft >/dev/null 2>&1 || die \
    "this machine has no 'nft' command. Install nftables first (Debian or Ubuntu: apt install nftables); nothing was installed."
[ -f "$HERE/blessforge-net" ] || die "blessforge-net is missing beside this script"

install -d -m 0755 -o root -g root "$(dirname "$SBIN")"
install -m 0755 -o root -g root "$HERE/blessforge-net" "$SBIN"
for u in $OURS; do
    unit "$u" > "$UNITS/$u.new"
    chown root:root "$UNITS/$u.new"
    chmod 0644 "$UNITS/$u.new"
    mv -f "$UNITS/$u.new" "$UNITS/$u"
done
systemctl daemon-reload
systemctl enable blessforge-net.service >/dev/null 2>&1
# Now, through the unit, so that what runs at every boot is what is tried.
systemctl start blessforge-net.service || die \
    "installed, but the table did not load: see 'systemctl status blessforge-net'. The agent goes on refusing to start sold servers here."
systemctl enable --now blessforge-net.timer >/dev/null 2>&1

say "Installed. The table, as the kernel has it now:"
"$SBIN" show | sed 's/^/    /'
say
say "From here the agent checks the wall from inside a container before it starts"
say "a sold server, and again every few minutes. The Memory screen in config shows"
say "what it found for this machine (press \"Check again\" there to see it now)."
