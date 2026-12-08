"""Runtime configuration, sourced entirely from environment variables.

Every value has a sane default so the container starts even when half
configured -- the UI then shows a setup banner instead of crashing.
"""
import base64
import os
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


# --- The engine ---------------------------------------------------------
# What actually runs the servers. `agent` is every node registered with
# BlessForge, each reached through its BlessForge agent; `mock` keeps
# everything in memory, for tests and for clicking through the UI with no
# node at all. See app/engine/__init__.py.
ENGINE = (os.environ.get("ENGINE", "") or "mock").strip().lower()
# The mock starts with two example servers unless told not to.
ENGINE_MOCK_SEED = _bool("ENGINE_MOCK_SEED", True)

# The game ports a node's edge forwards, as "low-high". A port outside it
# binds on the node and is unreachable from outside, which the Port control
# warns about.
def _port_range(raw: str) -> tuple[int, int]:
    try:
        low, _, high = raw.partition("-")
        lo, hi = int(low), int(high)
        return (lo, hi) if 0 < lo <= hi < 65536 else (25500, 25600)
    except ValueError:
        return (25500, 25600)


GAME_PORT_RANGE = _port_range(os.environ.get("GAME_PORT_RANGE", "") or "25500-25600")

# Seconds a server gets to save and exit after its stop command before it is
# killed, unless the server sets its own (Tune -> Stopping). The agent's
# default, shown so the panel can say what an unset value means.
AGENT_STOP_TIMEOUT = 60

# The time zone a scheduled task's clock is read in when it does not name
# its own (the browser sends the viewer's). The container's TZ, else UTC.
SCHEDULE_TZ = (os.environ.get("TZ", "") or "UTC").strip()

# --- The database ---------------------------------------------------------
# postgresql+asyncpg://user:password@host:5432/blessforge in production.
# Blank falls back to a SQLite file under STATE_DIR, for a node-less dev run
# and the offline tests; /api/health says which is in use.
#
# POSTGRES_PASSWORD, when set, is the password: it replaces whatever the URL
# carries. The one-box compose sets the same field on the postgres service,
# the panel and the worker, so the password is typed once per service rather
# than also hidden inside two URLs that are easy to miss in the CasaOS dialog.


def _with_password(url: str, password: str) -> str:
    """`url` with its password replaced by `password`, URL-encoded.

    Only for postgres URLs; anything else (SQLite, blank) comes back as is.
    """
    if not password or not url.startswith("postgres") or "://" not in url:
        return url
    from urllib.parse import quote
    scheme, rest = url.split("://", 1)
    creds, at, host = rest.rpartition("@")
    if not at:
        return url
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:{quote(password, safe='')}@{host}"


def _database_password() -> str:
    """POSTGRES_PASSWORD, or the contents of the file POSTGRES_PASSWORD_FILE
    names (the same pair the Postgres image itself reads). The file is how
    deploy/kitsuden/docker-compose.yml passes it: its import step writes the
    password once, and nobody types it into three services."""
    value = os.environ.get("POSTGRES_PASSWORD", "") or ""
    path = (os.environ.get("POSTGRES_PASSWORD_FILE", "") or "").strip()
    if not value and path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
    return value


DATABASE_URL = _with_password(
    (os.environ.get("DATABASE_URL", "") or "").strip(), _database_password())

# --- Nodes ----------------------------------------------------------------------
# Encrypts what BlessForge stores for its nodes (their tokens) and the key it
# signs browser tokens with. Set it in production and keep it: losing it
# means registering every node again. Blank, a dev box generates one under
# STATE_DIR (and says so).
SECRET_KEY = (os.environ.get("BLESSFORGE_SECRET", "") or "").strip()
# How a node's agent reaches this panel (it goes into the agent's config).
PUBLIC_API_URL = (os.environ.get("PUBLIC_API_URL", "") or
                  f"http://127.0.0.1:{os.environ.get('PORT', '8710')}").rstrip("/")

# A node agent bundled with the panel (the one-box docker-compose.yml). Set,
# the panel registers it as "This machine" on its first start and writes its
# config where the agent reads it -- no manual node setup. All four come from
# the compose file; LOCAL_SERVERS_ROOT must be the same path on the host and
# in the agent's container, because the agent mounts server folders into game
# containers by host path.
LOCAL_AGENT_URL = (os.environ.get("LOCAL_AGENT_URL", "") or "").strip().rstrip("/")
LOCAL_AGENT_CONFIG = (os.environ.get("LOCAL_AGENT_CONFIG", "") or "").strip()
LOCAL_SERVERS_ROOT = (os.environ.get("LOCAL_SERVERS_ROOT", "") or "").strip()
# How that agent reaches this panel on the compose network.
LOCAL_PANEL_URL = (os.environ.get("LOCAL_PANEL_URL", "") or "").strip().rstrip("/")

# --- The job queue --------------------------------------------------------
# redis://host:6379/0. Set, long jobs (installs, provisioning, the update
# sweep) run in the worker process (`arq app.worker.WorkerSettings`) and
# survive the API restarting; blank, they run in the API process as they
# always did. See app/jobs.py.
REDIS_URL = (os.environ.get("REDIS_URL", "") or "").strip()
# How many jobs one worker runs at once. Installs are network- and
# disk-bound, so a few in parallel is fine; past that they only slow each
# other down.
WORKER_CONCURRENCY = _int("WORKER_CONCURRENCY", 3)
# The longest a single job may run before the worker gives up on it. A big
# pack over a slow line is tens of minutes; six hours is "it has hung".
JOB_TIMEOUT_SECONDS = _int("JOB_TIMEOUT_SECONDS", 6 * 3600)

# --- CurseForge --------------------------------------------------------
CURSEFORGE_API_KEY = (os.environ.get("CURSEFORGE_API_KEY", "") or "").strip()
if len(CURSEFORGE_API_KEY) >= 2 and (
    (CURSEFORGE_API_KEY.startswith("'") and CURSEFORGE_API_KEY.endswith("'"))
    or (CURSEFORGE_API_KEY.startswith('"') and CURSEFORGE_API_KEY.endswith('"'))
):
    CURSEFORGE_API_KEY = CURSEFORGE_API_KEY[1:-1]
# Replace escaped double-dollar if user escaped for compose
if "$$" in CURSEFORGE_API_KEY and not CURSEFORGE_API_KEY.startswith("$2a$"):
    CURSEFORGE_API_KEY = CURSEFORGE_API_KEY.replace("$$", "$")


def _looks_truncated(key: str) -> bool:
    """A bcrypt-shaped key always has three '$'. Fewer means it was eaten."""
    return key.startswith("$2") and key.count("$") < 3


# Escape-proof alternative. CurseForge keys contain '$', and every layer this
# app passes through wants to interpolate it: Compose expands '$name' in
# `environment:`, and CasaOS un-doubles '$$' when it stores an imported
# compose and then hands the file back to Compose, which expands it AGAIN --
# so no amount of doubling survives both. Base64 has no '$' at all, so it
# survives every layer untouched. Used when the plain key is missing or
# arrives damaged.
_KEY_B64 = (os.environ.get("CURSEFORGE_API_KEY_B64", "") or "").strip().strip("'\"")
if _KEY_B64 and (not CURSEFORGE_API_KEY or _looks_truncated(CURSEFORGE_API_KEY)):
    try:
        _decoded = base64.b64decode(_KEY_B64, validate=True).decode().strip()
        if _decoded:
            CURSEFORGE_API_KEY = _decoded
    except (ValueError, UnicodeDecodeError):
        pass

# A Docker secret (or any file) wins over both of the above: it is the one
# source that never passes through an environment block or a dialog at all,
# so nothing can expand or log it on the way in.
_KEY_FILE = (os.environ.get("CURSEFORGE_API_KEY_FILE", "") or "").strip()
if _KEY_FILE:
    try:
        _from_file = Path(_KEY_FILE).read_text(encoding="utf-8").strip()
        if _from_file:
            CURSEFORGE_API_KEY = _from_file
    except OSError:
        pass

CURSEFORGE_API_BASE = os.environ.get(
    "CURSEFORGE_API_BASE", "https://api.curseforge.com"
).rstrip("/")

# --- Modrinth ----------------------------------------------------------
MODRINTH_API_BASE = os.environ.get(
    "MODRINTH_API_BASE", "https://api.modrinth.com/v2"
).rstrip("/")
MODRINTH_ENABLED = _bool("MODRINTH_ENABLED", True)

# --- Behaviour ---------------------------------------------------------
# Parallel mod downloads during a manifest install. CurseForge tolerates
# this comfortably; lower it on slow links.
DOWNLOAD_CONCURRENCY = _int("DOWNLOAD_CONCURRENCY", 8)
# Chunk size for uploads pushed to a node (bytes).
UPLOAD_CHUNK_SIZE = _int("UPLOAD_CHUNK_SIZE", 8 * 1024 * 1024)
# Seconds to allow a loader install (a Forge installer can take minutes).
SERVER_READY_TIMEOUT = _int("SERVER_READY_TIMEOUT", 900)

# How fast the console follows a server.
#
# For a driver with no console socket of its own, the console is a
# poll-and-diff. The interval used to be a flat 1.5s, which is why output
# arrived in visible
# clumps rather than line by line -- a booting server writes hundreds of
# lines into a window where nothing is sent at all.
#
# It is now adaptive: fast while output is flowing, backing off to the idle
# interval when it stops, and snapping back to fast the moment a line
# appears. A poll costs a few milliseconds and under a kilobyte against a
# node on the same network, so the fast interval is affordable exactly when
# it matters and is not paid for when it does not.
CONSOLE_POLL_FAST = _float("CONSOLE_POLL_FAST", 0.2)
# 0.6s, not 1.5s. The backoff is there to be polite to a node across a
# slow link. At 0.6s that is under 2 requests a second and about 1 KB/s for
# an idle console, and it halves the worst case for the FIRST line of a
# burst -- which is the one that decides whether the console feels live.
# Raise it if the node is far away.
CONSOLE_POLL_IDLE = _float("CONSOLE_POLL_IDLE", 0.6)
# Whether the server is up changes on the scale of minutes, so it is asked
# for on a clock rather than every Nth poll -- at the fast interval, every
# fifth pass would be once a second.
CONSOLE_STATS_EVERY = _float("CONSOLE_STATS_EVERY", 5.0)
# Default RAM for new instances (GB). Modpacks override via manifest hints.
DEFAULT_MEM_MIN = _int("DEFAULT_MEM_MIN", 2)
DEFAULT_MEM_MAX = _int("DEFAULT_MEM_MAX", 6)

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CACHE_DIR = Path(os.environ.get("CACHE_DIR", str(DATA_DIR / "cache")))

# Small persistent state -- the client-only decision list, the chosen AI
# endpoint, the update-sweep record.
#
# It lives in a SUBDIRECTORY, and that is the whole point. CasaOS creates the
# bind mount as root and the app runs as uid 1000, so a file written straight
# into DATA_DIR cannot be created at all -- and every one of these writes is
# wrapped in a try/except, so the failure was silent. The entrypoint chowns
# the subdirectories this app owns and deliberately never chowns DATA_DIR
# itself (pointing the mount at another app's folder and taking ownership of
# it would turn a misconfiguration into someone else's outage), so anything
# that must survive a restart belongs under here.
STATE_DIR = Path(os.environ.get("STATE_DIR", str(DATA_DIR / "state")))


def state_path(name: str) -> Path:
    """Where a small state file lives, migrating one from the old location.

    Versions before 2.1 wrote these into DATA_DIR directly. On a host where
    that worked, the file is still there and still the user's data, so it is
    moved rather than abandoned.
    """
    target = STATE_DIR / name
    if target.exists():
        return target
    legacy = DATA_DIR / name
    if legacy.exists():
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            legacy.replace(target)
            return target
        except OSError:
            # Could not move it, but it is readable where it is.
            return legacy
    return target
# Keep downloaded modpack archives after install (useful for re-installs).
KEEP_CACHE = _bool("KEEP_CACHE", True)

# --- Imported modpack archives ----------------------------------------
# Where "Import a CurseForge export" parks uploaded .zip files. Kept apart
# from CACHE_DIR because these are the only files here the user cannot get
# back by re-downloading -- a private export exists nowhere else.
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", str(DATA_DIR / "uploads")))
# Ceiling for a single import. Exports carrying a world folder get big; the
# limit exists so a mis-drop cannot fill the volume, not to be restrictive.
MAX_UPLOAD_MB = _int("MAX_UPLOAD_MB", 4096)
# How many imports to keep on disk. The oldest are pruned past this.
MAX_UPLOADS = _int("MAX_UPLOADS", 12)

# Ceiling for the download cache, in GB. Everything under CACHE_DIR is a copy
# of something CurseForge or Modrinth will hand out again, so it is safe to
# delete -- but nothing ever did, and a few months of installs is several GB
# of jars for packs that are long gone, on the same disk as the worlds. Past
# this the least recently used files go first. Set 0 to never prune.
MAX_CACHE_GB = _int("MAX_CACHE_GB", 8)

# --- Undo --------------------------------------------------------------
# Snapshots kept per server before a destructive change. These hold mod
# names and enabled/disabled state, not the jars, so they cost kilobytes --
# the limit is about keeping the list readable, not about disk. 0 disables
# snapshots entirely.
MAX_BACKUPS = _int("MAX_BACKUPS", 20)

# --- Scheduled update checks -------------------------------------------
# How often to look for newer builds of installed mods, in hours. One pass
# covers every managed server and is a handful of API calls each, so this is
# cheap; it exists so "3 mods have updates" is waiting for you rather than
# something you have to go and ask for. 0 turns the schedule off.
UPDATE_CHECK_HOURS = _int("UPDATE_CHECK_HOURS", 12)

# --- Mod Roulette ------------------------------------------------------
# Catalogue pages (50 mods each) fetched per category when building a pool.
# Four gives roughly 3,000 candidates on a well-served version, which is
# ample for a 300-mod hand; raising it makes the first roll on a fresh
# version slower and the pool broader.
ROULETTE_POOL_PAGES = _int("ROULETTE_POOL_PAGES", 4)

PORT = _int("PORT", 8710)

# --- The front doors (app/surfaces.py) ----------------------------------
# Which address is which panel, as `door=host` pairs:
#
#   BLESSFORGE_HOSTS=home=example.com,home=www.example.com,
#                    console=console.example.com,panel=panel.example.com,
#                    config=config.example.com,dash=dash.example.com,
#                    support=support.example.com
#
# Blank is how every install ran before the doors existed, and still the
# right answer for a box on a home network: one panel, on whatever address
# the browser used. Set, a request for an address that is not listed is
# answered "not found", and each listed address serves only its own panel.
HOSTS = (os.environ.get("BLESSFORGE_HOSTS", "") or "").strip()
# Which doors THIS process answers: `all` (the default), `public` (home and
# console: what strangers reach), `private` (panel, config, dash, support)
# or a comma list of door names. A process that does not serve a door does
# not load that door's routes at all.
SERVE = (os.environ.get("BLESSFORGE_SERVE", "") or "").strip().lower()
# The reverse proxies whose X-Forwarded-* headers are believed, as addresses
# or networks (`172.20.0.0/16,10.0.0.2`). Anyone can send those headers; only
# a proxy in front of BlessForge knows the truth. Blank believes this machine
# only once BLESSFORGE_HOSTS is set, and this machine plus private addresses
# before that (a home network, where it has always been so). `none` believes
# nobody.
TRUSTED_PROXIES = (os.environ.get("TRUSTED_PROXIES", "") or "").strip()
# How the first account comes to exist.
#
#   default  the first start makes `admin` / `password` and forces a change at
#            the first sign-in. Fine on a home network, where the only people
#            who can reach the panel in that window are in the house.
#   code     no account is made. The server log shows a one-time setup code,
#            and whoever types it into the panel chooses the owner's name and
#            password. Nothing with a known password ever exists.
#
# Blank picks `code` as soon as BLESSFORGE_HOSTS is set, because that is an
# install with a public address, and `default` otherwise.
FIRST_RUN = (os.environ.get("BLESSFORGE_FIRST_RUN", "") or "").strip().lower()
if FIRST_RUN not in ("default", "code"):
    FIRST_RUN = "code" if HOSTS else "default"

# --- Customer accounts (app/accounts.py) ---------------------------------
# Whether a stranger may ask for an account at the console address. Off
# until it is turned on, and off whatever this says while there is no way
# to send mail: an account is made from a link sent to its address, so
# without mail there is nothing to make one with. The owner can always
# invite an address from the config panel.
CUSTOMER_SIGNUP = _bool("CUSTOMER_SIGNUP", False)
# The scheme of the links put in emails. `http` exists for a test rig on
# one machine; anything public is https.
LINK_SCHEME = (os.environ.get("BLESSFORGE_LINK_SCHEME", "") or "https").strip().lower()
if LINK_SCHEME not in ("https", "http"):
    LINK_SCHEME = "https"

# --- Mail (app/mail.py) ---------------------------------------------------
# Any SMTP service. MAIL_FROM and SMTP_HOST together are "mail is set up".
#
#   MAIL_FROM      the sender, `Kitsuden Hosting <no-reply@example.com>` or a bare
#                  address
#   SMTP_HOST      the server, and SMTP_PORT its port (587, or 465 for `tls`)
#   SMTP_TLS       starttls (default), tls (encrypted from the first byte),
#                  or none. `none` is for a relay on this machine: a name
#                  and password are never sent over it.
#   SMTP_USER / SMTP_PASSWORD (or SMTP_PASSWORD_FILE, a file holding it)
MAIL_FROM = (os.environ.get("MAIL_FROM", "") or "").strip()
SMTP_HOST = (os.environ.get("SMTP_HOST", "") or "").strip()
SMTP_TLS = (os.environ.get("SMTP_TLS", "") or "starttls").strip().lower()
if SMTP_TLS not in ("starttls", "tls", "none"):
    SMTP_TLS = "starttls"
SMTP_PORT = _int("SMTP_PORT", 465 if SMTP_TLS == "tls" else 587)
SMTP_USER = (os.environ.get("SMTP_USER", "") or "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "") or ""
_SMTP_PASSWORD_FILE = (os.environ.get("SMTP_PASSWORD_FILE", "") or "").strip()
if _SMTP_PASSWORD_FILE and not SMTP_PASSWORD:
    try:
        SMTP_PASSWORD = Path(_SMTP_PASSWORD_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        SMTP_PASSWORD = ""
SMTP_TIMEOUT = _int("SMTP_TIMEOUT", 20)

# --- "Are you a person" (app/turnstile.py) --------------------------------
# Cloudflare Turnstile, when both are set: asked for with a sign-up and a
# password reset, and with a sign-in once wrong passwords pile up. Blank,
# the limits in app/throttle.py stand on their own.
TURNSTILE_SITE_KEY = (os.environ.get("TURNSTILE_SITE_KEY", "") or "").strip()
TURNSTILE_SECRET = (os.environ.get("TURNSTILE_SECRET", "") or "").strip()

GAME_ID_MINECRAFT = 432
CLASS_ID_MODPACKS = 4471
CLASS_ID_MODS = 6

# Marker file written into every instance we touch, recording exactly which
# project/file each jar came from. This is what makes version switching and
# update checks possible later on.
STUDIO_MANIFEST = ".blessforge.json"
# Read-only fallback for instances created before the rename, so an existing
# server keeps its mod history instead of silently looking unmanaged.
LEGACY_MANIFESTS = (".modpack-studio.json",)


def curseforge_key_warning() -> str | None:
    """Detect a CurseForge key mangled by shell/compose variable expansion.

    Keys are bcrypt-style ("$2a$10$<22 chars><31 chars>"), so they always
    contain '$'. Docker Compose expands '$NAME' inside a substituted value,
    which quietly eats part of the key and leaves a 403 with no clue as to
    why. Catching the shape here turns a mystery into a one-line fix.
    """
    key = CURSEFORGE_API_KEY
    if not key:
        return None
    fix = (
        "Set CURSEFORGE_API_KEY_B64 instead -- base64 contains no '$', so it "
        "survives Compose and CasaOS untouched. Generate it with: "
        "echo -n '<your key>' | base64 -w0"
    )
    if _looks_truncated(key):
        return (
            "CURSEFORGE_API_KEY was truncated by variable expansion -- it "
            f"starts like a bcrypt key but is missing '$' segments. {fix}"
        )
    if len(key) < 40:
        return (
            "CURSEFORGE_API_KEY looks too short; part of it was probably eaten "
            f"by variable expansion. {fix}"
        )
    # The check above only fires when SOME of the bcrypt prefix survived. A
    # key eaten completely -- `$2a$10$...` sourced by bash, where every
    # `$...` is a positional parameter -- comes out with no `$` at all and
    # still passes a length test. That mangled key then fails every request
    # with a 403 that reads like a revoked key rather than a quoting bug,
    # which is exactly what happened on 2026-09-11.
    if not key.startswith("$2"):
        return (
            "CURSEFORGE_API_KEY does not start with '$2'. Every CurseForge "
            "key is bcrypt-shaped, so this one has had its $-segments eaten "
            f"by shell expansion. {fix}"
        )
    return None


def configured() -> dict:
    """Report which integrations are usable, for the UI setup banner."""
    return {
        "engine": ENGINE,
        "curseforge": bool(CURSEFORGE_API_KEY),
        "modrinth": MODRINTH_ENABLED,
        "curseforge_key_warning": curseforge_key_warning(),
    }


def write_state(path: Path, text: str) -> bool:
    """Write a small state file so a power cut cannot destroy it.

    Every state writer in this app used to be one `write_text` straight
    over the live file. That has two failure modes, and a user hit the
    second one on 2026-09-11:

      1. **Not atomic.** A crash part-way through leaves a truncated file.
         `json.loads` then rejects it and the data is silently gone --
         someone's client-only decisions, or their rack layout.
      2. **Not durable.** Writing to a temp file and renaming fixes (1),
         but the rename can still reach the disk BEFORE the bytes do.
         Pull the power and the directory entry points at a correct-length
         file full of zeros. That is exactly what came back after a hard
         restart: 559 bytes of NUL where the fleet state had been.

    So: write the temp file, force it to the platform, then rename. The
    rename itself is atomic on both POSIX and Windows (`Path.replace`).
    The directory fsync afterwards is what makes the RENAME durable too;
    it is POSIX-only and simply unavailable on Windows, where the rename
    is already ordered, hence the guard.

    Returns whether it reached disk. Callers decide whether to tell the
    user -- most of them can carry on in memory, and refusing to let
    someone make a rack because /data is read-only would be worse than
    losing the rack on restart.
    """
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
        if hasattr(os, "O_DIRECTORY"):          # POSIX only
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def read_state(path: Path) -> str | None:
    """Read a state file, treating a corrupt one as absent.

    A file of NUL bytes is what a torn write leaves behind (see
    `write_state`), and it is not the same as a missing file: it will not
    parse, and the caller has to decide that "cannot read" means "start
    empty" rather than crashing the route that touched it.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    # chr(0) rather than an escape: a literal NUL in this source is
    # exactly the corruption being guarded against.
    if not text.strip() or not text.strip(chr(0)).strip():
        return None
    return text
