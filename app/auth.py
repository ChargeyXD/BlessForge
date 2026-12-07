"""Who is using this BlessForge, and what they are allowed to touch.

BlessForge shipped with no authentication at all: anyone who could reach
the port could delete a world. This is the accounts, sessions, permission
model and audit trail that fixed that.

The shape of it
---------------
  users       accounts, scrypt password records, permissions and scope
  sessions    live sessions, keyed by a HASH of the token
  audit_log   everything anyone did

All three are database tables (app/db/models.py). They used to be JSON
files under /data/state; app/db/importer.py carries an existing install's
files across on its first start with a database, and renames them
`*.imported` so the import cannot run twice.

This module is security code, so it keeps NO cache of accounts or sessions:
every request reads the session row and its user. A cache would make
"disable this account" mean "disable it in a while".

Passwords
---------
scrypt, which is memory-hard and therefore expensive to attack with a GPU
farm in a way PBKDF2 is not. n=2^14 costs about 60ms per verification on
the kind of box this runs on: slow enough to make an offline attack on a
stolen database painful, fast enough that nobody notices logging in. Every
password gets its own 16-byte salt, and the parameters are stored WITH the
hash so they can be raised later without invalidating existing accounts.

Verification is `hmac.compare_digest`, not `==`. A plain comparison
returns early on the first wrong byte, and the time it takes is a
measurement of how much of the hash you guessed.

Sessions
--------
A token is 32 bytes from `secrets.token_urlsafe`. The SERVER STORES ONLY
ITS SHA-256: a leaked sessions table is then a list of useless hashes
rather than a set of working keys, exactly as for passwords. Tokens expire
after 30 days and are checked against that on every request.

Two-factor sign-in, API tokens and per-server grants live in app/access.py;
the permission checks here take them into account.

What is deliberately NOT here (yet)
-----------------------------------
No self-service signup and no password reset by email: those arrive with
public accounts (WP-07), with email verification and rate limits in front of
them. Until then an admin sets passwords.
"""
from __future__ import annotations

import contextvars
import datetime as dt
import hashlib
import hmac
import re
import secrets
import time
import unicodedata
from typing import Any

from sqlalchemy import delete, func, or_, select, text, update

from app import config, db
from app.db.models import AuditEntry, Meta, ServerUser, Session as SessionRow, User

# scrypt parameters. Stored alongside every hash so these can be raised
# without locking anyone out -- an old hash keeps verifying with the
# numbers it was made with, and is re-hashed on the next correct login.
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SALT_BYTES = 16
KEY_BYTES = 32

SESSION_DAYS = 30
SESSION_TTL = SESSION_DAYS * 24 * 3600
TOKEN_BYTES = 32

# Failed-login throttling. Per account, not per IP: an attacker behind a
# rotating proxy defeats an IP counter, and locking the ACCOUNT is what
# actually protects the account. Admins can clear it.
MAX_FAILURES = 8
LOCKOUT_SECONDS = 15 * 60

# How often a session's `last_seen` is written. It changes on every
# request, and a write per API call for a field nobody reads in real time
# is load for nothing.
LAST_SEEN_EVERY = 300

DEFAULT_ADMIN = "admin"
DEFAULT_PASSWORD = "password"


# --- permissions --------------------------------------------------------

# Named for the action, not for the screen: a permission that means "can
# see the Files tab" rots the moment the tab moves.
PERMISSIONS: dict[str, str] = {
    "server.view": "See the server, its status and its details",
    "server.power": "Start, stop and restart",
    "server.kill": "Force-kill a server that will not stop",
    "console.read": "Read the console",
    "console.command": "Send commands to the console",
    "files.read": "Browse and download files",
    "files.write": "Edit, upload, rename and delete files",
    "mods.manage": "Install, update, toggle and remove mods or plugins",
    "config.edit": "Edit server.properties and mod configs",
    "players.manage": "Ops, whitelist, bans and kicks",
    "backups.make": "Take backups",
    "backups.restore": "Restore a backup over the live server",
    "tune.apply": "Change memory, JVM flags and tuning",
    "schedules.manage": "Create, change and run scheduled tasks",
    "server.create": "Create new servers",
    "server.delete": "Delete servers and worlds",
    "roulette.use": "Use Mod Roulette",
    "racks.manage": "Make and rearrange racks",
}

# What a new account gets when nobody says otherwise: enough to look, not
# enough to break anything.
DEFAULT_PERMISSIONS = ["server.view", "console.read", "files.read"]

# Permissions that are not about one server, so scope does not apply.
GLOBAL_PERMISSIONS = {"server.create", "roulette.use", "racks.manage"}

# Roles are a shorthand over the permission set, not a parallel system.
ROLES: dict[str, str] = {
    "admin": "Full control, including accounts and the audit log",
    "operator": "Run and maintain the servers they are given",
    "member": "Look, and use the console",
    "guest": "Look only",
}
# Roles that are not about the house servers at all (app/surfaces.py says
# which door each opens). They hold no permission here on purpose: billing
# and support staff work at the business doors, and a customer's rights are
# the per-server grants on the servers they own -- none of them has any
# business with a server at the panel.
STAFF_ROLES: dict[str, str] = {
    "billing": "Invoices, refunds and billing tickets; no servers",
    "support": "Tickets, and a customer's server under that customer's grant",
}
CUSTOMER_ROLE = "customer"
REALMS = ("house", "customer")
# Everything a customer can ever hold, and only on a server that is theirs
# (a grant, written when the server is made in their allowance). Not here
# on purpose: memory and JVM tuning (the size is what was bought), deleting
# the server (it would free room that belongs to the allowance, not to
# them), and everything that is not about one server.
CUSTOMER_PERMISSIONS = frozenset({
    "server.view", "server.power", "server.kill", "console.read",
    "console.command", "files.read", "files.write", "mods.manage",
    "config.edit", "players.manage", "backups.make", "backups.restore",
    "schedules.manage",
})

ROLE_PERMISSIONS: dict[str, list[str]] = {
    "billing": [],
    "support": [],
    CUSTOMER_ROLE: [],
    "admin": list(PERMISSIONS),
    "operator": [
        "server.view", "server.power", "server.kill", "console.read",
        "console.command", "files.read", "files.write", "mods.manage",
        "config.edit", "players.manage", "backups.make", "tune.apply",
        "schedules.manage", "roulette.use",
    ],
    "member": ["server.view", "console.read", "console.command", "files.read"],
    "guest": ["server.view"],
}


class AuthError(Exception):
    """Something the user is allowed to be told."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- passwords ----------------------------------------------------------

def hash_password(password: str) -> dict[str, Any]:
    """scrypt, with its parameters recorded beside the hash."""
    if not isinstance(password, str) or len(password) < 1:
        raise AuthError("A password is required.")
    salt = secrets.token_bytes(SALT_BYTES)
    key = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=SCRYPT_N,
                         r=SCRYPT_R, p=SCRYPT_P, dklen=KEY_BYTES)
    return {"algo": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P,
            "salt": salt.hex(), "hash": key.hex()}


def verify_password(stored: Any, password: str) -> bool:
    """Constant-time check against a stored hash.

    Returns False for a malformed record rather than raising: a corrupt
    record must not become a way in, and must not become a 500 that tells
    an attacker the account exists.
    """
    if not isinstance(stored, dict) or stored.get("algo") != "scrypt":
        return False
    try:
        salt = bytes.fromhex(stored["salt"])
        expected = bytes.fromhex(stored["hash"])
        key = hashlib.scrypt(
            (password or "").encode("utf-8"), salt=salt,
            n=int(stored.get("n", SCRYPT_N)), r=int(stored.get("r", SCRYPT_R)),
            p=int(stored.get("p", SCRYPT_P)), dklen=len(expected))
    except (KeyError, ValueError, TypeError):
        return False
    return hmac.compare_digest(key, expected)


def password_problem(password: str) -> str | None:
    """Why this password will not do, or None.

    Deliberately short of a policy nobody can satisfy. Length is the only
    property that reliably buys anything; forced symbol classes mostly buy
    `Password1!`. The one specific rejection is the default, because
    leaving it in place is the whole risk the first-run account creates.
    """
    if not isinstance(password, str) or len(password) < 10:
        return "Use at least 10 characters."
    if password.lower() == DEFAULT_PASSWORD:
        return "That is the default password. Pick another one."
    if password.strip() != password:
        return "It cannot start or end with a space."
    return None


# --- users: the pure half ----------------------------------------------------

def normalise_username(name: str) -> str:
    base = unicodedata.normalize("NFKC", str(name or "")).strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{2,32}", base):
        raise AuthError(
            "A username is 2-32 characters, letters, digits, dot, dash or "
            "underscore.")
    return base


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    """A user as the front end may see it. Never the password record."""
    return {
        "username": user.get("username"),
        "display": user.get("display") or user.get("username"),
        "role": user.get("role", "member"),
        "permissions": sorted(effective_permissions(user)),
        # What was given on top of the role, on its own. The account editor
        # used to start from `permissions` (role included) and save all of it
        # back as extras, so once an operator had been edited, demoting them
        # to guest took nothing away.
        "extra_permissions": sorted(p for p in (user.get("permissions") or [])
                                    if p in PERMISSIONS),
        "scope": user.get("scope") or {"all": False, "servers": [], "racks": []},
        "must_change_password": bool(user.get("must_change")),
        "disabled": bool(user.get("disabled")),
        "created_at": user.get("created_at"),
        "last_login": user.get("last_login"),
        "locked_until": user.get("locked_until") or 0,
        "is_admin": user.get("role") == "admin",
        "is_owner": bool(user.get("owner")),
        "realm": user.get("realm") or "house",
        # A customer signs in with their address, so their own console shows
        # it back to them. A house account has a username instead.
        "email": (user.get("email") or None) if user.get("realm") == "customer" else None,
        "two_factor": bool(user.get("two_factor")),
        # Per-server grants (app/access.py), so the front end can show a
        # server's controls to somebody whose role alone would hide them.
        "server_permissions": {sid: sorted(effective_permissions(user, sid))
                               for sid in (user.get("grants") or {})},
        "via_token": ({k: user["via_token"][k] for k in ("name", "prefix")}
                      if user.get("via_token") else None),
    }


def effective_permissions(user: dict[str, Any], server_id: str | None = None) -> set[str]:
    """Role grants, plus anything named explicitly; on one server, plus what
    the account was granted on that server (app/access.py). Through an API
    token, only what the token was given as well.

    An admin is every permission by definition rather than by a list that
    can drift out of date as permissions are added.
    """
    acting = user.get("acting_under")
    if acting:
        # Staff at the support address, let into one customer's server by
        # that customer's grant (app/support.py): that server alone, and of
        # it only what the grant's level holds -- whatever the role says,
        # an admin's "everything" included.
        if server_id is None or str(server_id) != acting.get("server"):
            return set()
        return set(acting.get("perms") or ()) & CUSTOMER_PERMISSIONS
    if (user.get("realm") or "house") == "customer":
        # A customer holds nothing by role, by extras or anywhere "in
        # general": only what was granted on this one server, and of that
        # only what a customer can hold. Whatever else the row says.
        if server_id is None:
            return set()
        return {p for p in (user.get("grants") or {}).get(server_id, [])
                if p in CUSTOMER_PERMISSIONS}
    if user.get("role") == "admin":
        granted = set(PERMISSIONS)
    else:
        granted = set(ROLE_PERMISSIONS.get(user.get("role", "member"), []))
        extra = user.get("permissions")
        if isinstance(extra, list):
            granted |= {p for p in extra if p in PERMISSIONS}
        denied = user.get("denied")
        if isinstance(denied, list):
            granted -= set(denied)
        if server_id is not None:
            granted |= {p for p in (user.get("grants") or {}).get(server_id, [])
                        if p in PERMISSIONS}
    token = user.get("via_token")
    if token is not None:
        granted &= set(token.get("permissions") or [])
    return granted


def may(user: dict[str, Any] | None, permission: str,
        server_id: str | None = None) -> bool:
    if not user or user.get("disabled"):
        return False
    return permission in effective_permissions(user, server_id)


def in_scope(user: dict[str, Any] | None, server_id: str | None,
             rack_of: Any = None) -> bool:
    """Whether this user may touch this server at all.

    Scope is separate from permission on purpose: "may restart things" and
    "may restart THAT thing" are different questions, and collapsing them
    means a permission list per server, which nobody will maintain.

    `rack_of` is a callable returning a server's rack id, so a scope given
    as a rack follows servers moved onto it without anybody re-granting.
    """
    if not user or user.get("disabled"):
        return False
    token = user.get("via_token")
    if token and token.get("servers") and server_id is not None \
            and server_id not in token["servers"]:
        return False                    # a token kept to some servers
    acting = user.get("acting_under")
    if acting:
        # Under a customer's grant: that one server (app/support.py).
        return server_id is None or str(server_id) == acting.get("server")
    if (user.get("realm") or "house") == "customer":
        # Their own servers, by grant, and nothing a scope or a rack says.
        return server_id is None or server_id in (user.get("grants") or {})
    if user.get("role") == "admin":
        return True
    scope = user.get("scope") or {}
    if scope.get("all"):
        return True
    if server_id is None:
        return True                     # not a per-server action
    if server_id in (scope.get("servers") or []):
        return True
    if server_id in (user.get("grants") or {}):
        return True                     # granted rights on this one server
    racks = scope.get("racks") or []
    if racks and callable(rack_of):
        try:
            return rack_of(server_id) in racks
        except Exception:
            return False
    return False


def _clean_quota(quota: Any) -> dict[str, int]:
    """How much an account may create (app/ownership.py): a count of servers
    and their memory between them. Zero, absent or nonsense means no limit,
    and is not stored."""
    out: dict[str, int] = {}
    if not isinstance(quota, dict):
        return out
    for key, top in (("servers", 1000), ("memory_mb", 4 * 1024 * 1024)):
        try:
            value = int(float(quota.get(key) or 0))
        except (TypeError, ValueError):
            continue
        if value > 0:
            out[key] = min(value, top)
    return out


def _clean_scope(scope: Any) -> dict[str, Any]:
    if not isinstance(scope, dict):
        return {"all": False, "servers": [], "racks": []}
    out = {
        "all": bool(scope.get("all")),
        "servers": [str(s) for s in (scope.get("servers") or [])][:200],
        "racks": [str(r) for r in (scope.get("racks") or [])][:80],
    }
    quota = _clean_quota(scope.get("quota"))
    if quota:
        out["quota"] = quota
    return out


def _as_dict(row: User) -> dict[str, Any]:
    """A user row in the shape the rest of the app has always used."""
    return {
        "id": row.id,
        "username": row.username,
        "email": row.email,
        "display": row.display or row.username,
        "role": row.role,
        "realm": row.realm or "house",
        "owner": bool(row.owner),
        "password": row.password_hash,
        "permissions": list(row.permissions or []),
        "denied": list(row.denied or []),
        "scope": dict(row.scope or {}),
        "must_change": bool(row.must_change),
        "password_expires": db.epoch(row.password_expires_at),
        "created_at": db.epoch(row.created_at),
        "last_login": db.epoch(row.last_login),
        "failures": int(row.failures or 0),
        "locked_until": db.epoch(row.locked_until) or 0,
        "disabled": bool(row.disabled),
        "two_factor": bool(row.totp_secret and row.totp_enabled_at),
        "totp_enabled_at": db.epoch(row.totp_enabled_at),
        "grants": {},
    }


# --- users: storage --------------------------------------------------------------

async def _row(s, username: str, *, lock: bool = False) -> User | None:
    try:
        want = normalise_username(username)
    except AuthError:
        return None
    q = select(User).where(User.username == want)
    if lock:
        q = q.with_for_update()
    return (await s.execute(q)).scalar_one_or_none()


async def find_user(username: str) -> dict[str, Any] | None:
    async with db.session() as s:
        row = await _row(s, username)
        return _as_dict(row) if row else None


async def create_user(*, username: str, password: str, role: str = "member",
                      display: str = "", permissions: list[str] | None = None,
                      scope: dict[str, Any] | None = None,
                      must_change: bool = True,
                      enforce_policy: bool = True,
                      realm: str = "house", owner: bool = False,
                      staff: bool = False,
                      good_for: float | None = None) -> dict[str, Any]:
    """Make an account.

    `good_for` (seconds): with `must_change`, how long the password given
    here signs in before it has to have been replaced (see `set_password`).

    `realm` is the kind of account: `house` (the default, and all there was)
    or `customer`. A customer's role is always `customer`, and nothing else
    is. `staff` lets the role be one of STAFF_ROLES; only the owner's own
    screens pass it, so the panel's account editor cannot hand out a way
    into the business doors.

    `enforce_policy` exists for exactly one caller. `bootstrap` has to
    create an account whose password is `password`, which is precisely
    what `password_problem` refuses -- the policy and the first run want
    opposite things, and the honest way to say so is a named exemption
    rather than a policy with a hole in it. Everything else goes through
    the gate.
    """
    name = normalise_username(username)
    if realm not in REALMS:
        raise AuthError(f"Unknown kind of account {realm!r}.")
    if realm == "customer":
        role, owner = CUSTOMER_ROLE, False
    elif role not in ROLES and not (staff and role in STAFF_ROLES):
        raise AuthError(f"Unknown role {role!r}.")
    if owner and role != "admin":
        raise AuthError("The owner is an admin.")
    if enforce_policy:
        problem = password_problem(password)
        if problem:
            raise AuthError(problem)
    async with db.session() as s:
        if await _row(s, name):
            raise AuthError(f"There is already a user called {name}.", 409)
        row = User(
            username=name,
            display=str(display or "").strip()[:60] or name,
            realm=realm,
            owner=bool(owner),
            role=role,
            password_hash=hash_password(password),
            permissions=([] if realm == "customer" else
                         [p for p in (permissions or DEFAULT_PERMISSIONS)
                          if p in PERMISSIONS]),
            denied=[],
            scope=_clean_scope(None if realm == "customer" else scope),
            must_change=bool(must_change),
            password_expires_at=(db.from_epoch(time.time() + good_for)
                                 if must_change and good_for else None),
        )
        s.add(row)
        await s.flush()
        return _as_dict(row)


async def add_customer(s, *, email: str, password: str, display: str = "") -> User:
    """Make a customer's account inside the caller's transaction
    (app/accounts.py: the same one that spends the emailed link, so the
    link is spent exactly when the account exists).

    A customer signs in with their address, which the link has just proved
    is theirs; `username` is a handle nobody types, there because every
    other table knows an account by one. No role permissions, no scope, no
    extras: everything a customer may do comes from a server being theirs.
    """
    problem = password_problem(password)
    if problem:
        raise AuthError(problem)
    for _ in range(8):
        handle = "c-" + secrets.token_hex(6)
        if not await _row(s, handle):
            break
    else:
        raise AuthError("Could not make the account. Try again.", 500)
    shown = " ".join(unicodedata.normalize("NFKC", str(display or "")).split())
    shown = "".join(ch for ch in shown if ch.isprintable())[:60]
    row = User(
        username=handle,
        email=email,
        email_verified_at=_now(),
        display=shown or email.partition("@")[0][:60],
        realm="customer",
        owner=False,
        role=CUSTOMER_ROLE,
        password_hash=hash_password(password),
        permissions=[],
        denied=[],
        scope=_clean_scope(None),
        must_change=False,
    )
    s.add(row)
    await s.flush()
    return row


async def _guard_last_admin(s, row: User) -> None:
    """Refuse to remove the last way back in.

    Locking every admin out of a self-hosted panel is unrecoverable from
    the UI by design. The admin rows are locked while they are counted, so
    two admins demoting each other at the same moment cannot both win.
    """
    admins = (await s.execute(
        select(User).where(User.role == "admin", User.disabled.is_(False))
        .order_by(User.id).with_for_update())).scalars().all()
    if len(admins) <= 1 and any(a.id == row.id for a in admins):
        raise AuthError(
            "That is the only admin left. Make somebody else an admin first, "
            "or you will lock yourself out with no way back in from here.", 409)


async def _guard_last_owner(s, row: User) -> None:
    """Refuse to remove the last account that can open the config panel.

    The same trap as the last admin, one door further in: with no owner,
    nobody can change a price, a key or the staff, and nothing in the
    interface can make a new one. Called with the admin rows already locked
    (`_lock_admins`), which every owner is one of.
    """
    if not row.owner:
        return
    owners = (await s.execute(
        select(User.id).where(User.owner.is_(True), User.disabled.is_(False))
    )).scalars().all()
    if len(owners) <= 1 and row.id in owners:
        raise AuthError(
            "That is the only owner. Make somebody else the owner first, or "
            "nobody will be able to open the config panel.", 409)


async def _lock_admins(s) -> None:
    """Lock every admin row, in id order, before touching any one of them.

    A change that could remove an admin has to count the admins with their
    rows locked. Locking the target first and the set second lets two such
    changes each hold one row and wait on the other -- a deadlock, which
    Postgres resolves by failing one of them with a 500. Taking the whole
    set first, always in the same order, makes them queue instead.

    SQLite has no row locks, and its driver only opens a transaction at the
    first write, so there the SELECT ... FOR UPDATE locks nothing and two
    demotions both counted two admins. A write that changes nothing takes
    the database's write lock first; the second change waits for the first
    to commit, then counts what it left.
    """
    if db.dialect() == "sqlite":
        await s.execute(update(User).where(User.role == "admin").values(role=User.role))
    await s.execute(select(User.id).where(User.role == "admin")
                    .order_by(User.id).with_for_update())


async def update_user(username: str, **changes: Any) -> dict[str, Any]:
    async with db.session() as s:
        if changes.get("role") is not None or changes.get("disabled"):
            await _lock_admins(s)
        row = await _row(s, username, lock=True)
        if not row:
            raise AuthError("No such user.", 404)
        if "role" in changes and changes["role"] is not None:
            wanted = changes["role"]
            if row.realm == "customer":
                raise AuthError("A customer account has no role to change.")
            if wanted not in ROLES and not (changes.get("staff") and wanted in STAFF_ROLES):
                raise AuthError(f"Unknown role {wanted!r}.")
            if row.role in STAFF_ROLES and wanted != row.role and not changes.get("staff"):
                # Taking a staff role away is the owner's call too: an admin
                # at the panel must not be able to turn the billing clerk
                # into a guest, or into another admin.
                raise AuthError("Staff roles are changed from the config panel.", 403)
            if row.role == "admin" and wanted != "admin":
                if row.owner:
                    raise AuthError(
                        "That account is the owner, and the owner is an admin. "
                        "Pass ownership to somebody else first.", 409)
                await _guard_last_admin(s, row)
            row.role = wanted
        if changes.get("display") is not None:
            row.display = str(changes["display"]).strip()[:60] or row.username
        if changes.get("permissions") is not None:
            row.permissions = [p for p in changes["permissions"] if p in PERMISSIONS]
        if changes.get("scope") is not None:
            cleaned = _clean_scope(changes["scope"])
            # A caller that says nothing about the quota leaves it alone: an
            # older client rewriting "which racks" must not quietly lift a
            # limit it has never heard of. Sending `quota: {}` clears it.
            incoming = changes["scope"] if isinstance(changes["scope"], dict) else {}
            if "quota" not in incoming and (row.scope or {}).get("quota"):
                cleaned["quota"] = dict(row.scope["quota"])
            row.scope = cleaned
        if changes.get("disabled") is not None:
            if changes["disabled"] and row.role == "admin":
                await _guard_last_admin(s, row)
                await _guard_last_owner(s, row)
            row.disabled = bool(changes["disabled"])
            if row.disabled:
                await s.execute(delete(SessionRow).where(SessionRow.user_id == row.id))
        if changes.get("unlock"):
            row.failures = 0
            row.locked_until = None
        await s.flush()
        return _as_dict(row)


async def set_password(username: str, password: str, *,
                       must_change: bool = False,
                       good_for: float | None = None) -> dict[str, Any]:
    """Set an account's password. `good_for` (seconds) is for a password
    handed to somebody who must replace it: after that long it no longer
    signs in. It means nothing without `must_change`, and a password the
    holder chose never expires."""
    problem = password_problem(password)
    if problem:
        raise AuthError(problem)
    async with db.session() as s:
        row = await _row(s, username, lock=True)
        if not row:
            raise AuthError("No such user.", 404)
        row.password_hash = hash_password(password)
        row.must_change = bool(must_change)
        row.password_expires_at = (db.from_epoch(time.time() + good_for)
                                   if must_change and good_for else None)
        row.failures = 0
        row.locked_until = None
        await s.flush()
        return _as_dict(row)


async def delete_user(username: str) -> None:
    async with db.session() as s:
        await _lock_admins(s)
        row = await _row(s, username, lock=True)
        if not row:
            raise AuthError("No such user.", 404)
        if row.role == "admin":
            await _guard_last_admin(s, row)
            await _guard_last_owner(s, row)
        await s.delete(row)             # sessions go with it (ON DELETE CASCADE)


async def set_owner(username: str, owner: bool) -> dict[str, Any]:
    """Make an admin the owner, or take it away while another owner remains."""
    async with db.session() as s:
        await _lock_admins(s)
        row = await _row(s, username, lock=True)
        if not row:
            raise AuthError("No such user.", 404)
        if owner:
            if row.role != "admin" or row.realm != "house" or row.disabled:
                raise AuthError("Only a working admin account can be the owner.", 409)
            row.owner = True
        else:
            await _guard_last_owner(s, row)
            row.owner = False
            # What being the owner opened closes now, not in thirty days.
            await s.execute(delete(SessionRow).where(
                SessionRow.user_id == row.id, SessionRow.door == "config"))
        await s.flush()
        return _as_dict(row)


async def list_users(realm: str | None = None) -> list[dict[str, Any]]:
    """Every account, or the accounts of one kind ("house", "customer")."""
    async with db.session() as s:
        q = select(User).order_by(User.username)
        if realm:
            q = q.where(User.realm == realm)
        rows = (await s.execute(q)).scalars().all()
        # Per-server grants too, in one query: an account that reaches a
        # server only by a grant read "nothing yet" in the register.
        grants: dict[int, dict[str, list[str]]] = {}
        for sid, uid, perms in (await s.execute(select(
                ServerUser.server_id, ServerUser.user_id, ServerUser.permissions))).all():
            grants.setdefault(uid, {})[sid] = list(perms or [])
        out = []
        for r in rows:
            user = _as_dict(r)
            user["grants"] = grants.get(r.id, {})
            out.append(public_user(user))
        return out


# --- sessions -----------------------------------------------------------

def _token_key(token: str) -> str:
    """Sessions are stored under the token's hash, never the token.

    Same argument as for passwords: a leaked sessions table should be a
    list of useless strings, not a drawer of working keys.
    """
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


async def start_session(user: dict[str, Any], *, agent: str = "",
                        ip: str = "", door: str = "panel") -> tuple[str, float]:
    """Open a session at one door (app/surfaces.py). It is a session there
    and nowhere else."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    expires = time.time() + SESSION_TTL
    async with db.session() as s:
        s.add(SessionRow(token_sha256=_token_key(token), user_id=user["id"],
                         expires_at=db.from_epoch(expires),
                         user_agent=str(agent or "")[:200],
                         ip=str(ip or "")[:64], door=str(door)[:16]))
    return token, expires


async def session_user(token: str | None, door: str = "panel") -> dict[str, Any] | None:
    """The account behind a token at this door, or None. Expired sessions
    are dropped. A token from another door is not found, exactly as a
    made-up one is not: the door is part of the lookup, not a check after
    it that somebody could forget."""
    if not token:
        return None
    key = _token_key(token)
    async with db.session() as s:
        found = (await s.execute(
            select(SessionRow, User).join(User, User.id == SessionRow.user_id)
            .where(SessionRow.token_sha256 == key,
                   SessionRow.door == door))).first()
        if not found:
            return None
        rec, user = found
        now = time.time()
        if (db.epoch(rec.expires_at) or 0) <= now:
            await s.delete(rec)
            return None
        if user.disabled:
            return None
        if now - (db.epoch(rec.last_seen) or 0) > LAST_SEEN_EVERY:
            rec.last_seen = _now()
        out = _as_dict(user)
        out["grants"] = await _grants_of(s, user.id)
        return out


async def _grants_of(s, user_id: int) -> dict[str, list[str]]:
    """Per-server grants (server_users), read with the session like the
    rest of the account: no cache, so taking one away takes effect at once."""
    rows = (await s.execute(select(ServerUser.server_id, ServerUser.permissions)
                            .where(ServerUser.user_id == user_id))).all()
    return {sid: list(perms or []) for sid, perms in rows}


async def revoke(token: str) -> None:
    async with db.session() as s:
        await s.execute(delete(SessionRow)
                        .where(SessionRow.token_sha256 == _token_key(token)))


async def revoke_all(username: str) -> int:
    """Drop every session for one account. Used on disable and on reset."""
    async with db.session() as s:
        row = await _row(s, username)
        if not row:
            return 0
        result = await s.execute(delete(SessionRow)
                                 .where(SessionRow.user_id == row.id))
        return int(result.rowcount or 0)


async def sessions_for(username: str) -> list[dict[str, Any]]:
    async with db.session() as s:
        row = await _row(s, username)
        if not row:
            return []
        rows = (await s.execute(select(SessionRow)
                                .where(SessionRow.user_id == row.id))).scalars().all()
        return [{"created": db.epoch(r.created_at), "expires": db.epoch(r.expires_at),
                 "agent": r.user_agent, "ip": r.ip, "door": r.door,
                 "last_seen": db.epoch(r.last_seen)} for r in rows]


def _device_id(key: str) -> str:
    """A name for one signed-in device that can be shown and sent back:
    neither the token nor the hash it is stored under."""
    return hashlib.sha256(b"device:" + key.encode("ascii", "replace")).hexdigest()[:16]


async def devices(user_id: int, current_token: str | None = None) -> list[dict[str, Any]]:
    """Where this account is signed in, newest activity first. `current`
    marks the one asking."""
    mine = _token_key(current_token) if current_token else ""
    now = time.time()
    async with db.session() as s:
        rows = (await s.execute(select(SessionRow)
                                .where(SessionRow.user_id == user_id))).scalars().all()
    out = [{"id": _device_id(r.token_sha256), "created": db.epoch(r.created_at),
            "last_seen": db.epoch(r.last_seen), "expires": db.epoch(r.expires_at),
            "agent": r.user_agent, "ip": r.ip, "door": r.door,
            "current": r.token_sha256 == mine}
           for r in rows if (db.epoch(r.expires_at) or 0) > now]
    return sorted(out, key=lambda d: (not d["current"], -(d["last_seen"] or 0)))


async def end_device(user_id: int, device_id: str) -> bool:
    """Sign one device out. Only ever one of this account's own."""
    async with db.session() as s:
        rows = (await s.execute(select(SessionRow)
                                .where(SessionRow.user_id == user_id))).scalars().all()
        for r in rows:
            if hmac.compare_digest(_device_id(r.token_sha256).encode(),
                                   str(device_id or "").encode("utf-8", "replace")):
                await s.delete(r)
                return True
    return False


async def end_other_devices(user_id: int, current_token: str) -> int:
    """Sign out everywhere but here."""
    async with db.session() as s:
        result = await s.execute(delete(SessionRow).where(
            SessionRow.user_id == user_id,
            SessionRow.token_sha256 != _token_key(current_token)))
        return int(result.rowcount or 0)


async def session_counts() -> dict[str, int]:
    """Live sessions per username, in one query (the admin register)."""
    async with db.session() as s:
        rows = (await s.execute(
            select(User.username, func.count(SessionRow.token_sha256))
            .join(SessionRow, SessionRow.user_id == User.id)
            .group_by(User.username))).all()
        return {name: int(n) for name, n in rows}


# --- logging in ---------------------------------------------------------

def _password_lapsed(row: User, now: float) -> bool:
    """Whether this account's password was handed out, never replaced, and
    has passed the date it was good until."""
    return bool(row.must_change) and row.password_expires_at is not None \
        and (db.epoch(row.password_expires_at) or 0) <= now


def password_lapsed(user: dict[str, Any], now: float | None = None) -> bool:
    """The same, of an account as `find_user` gives it. A session that was
    opened with such a password while it was still good ends with it."""
    until = user.get("password_expires")
    return bool(user.get("must_change")) and until is not None \
        and until <= (time.time() if now is None else now)


async def authenticate(username: str, password: str) -> dict[str, Any]:
    """Check a house account's username and password, with throttling.

    The failure message is the same whether the account does not exist or
    the password is wrong. Saying which would turn the login form into a
    tool for discovering usernames.

    House accounts only. A customer signs in with their address, at the
    console, under different rules (app/accounts.py `sign_in`); here a
    customer's handle is an account that does not exist -- which also means
    nobody can run this function's lock against a customer.
    """
    now = time.time()
    async with db.session() as s:
        row = await _row(s, username, lock=True)
        if row is not None and (row.realm or "house") != "house":
            row = None
        if row and (db.epoch(row.locked_until) or 0) > now:
            wait = int((db.epoch(row.locked_until) - now) / 60) + 1
            raise AuthError(
                f"Too many failed attempts. Try again in {wait} minute"
                f"{'s' if wait != 1 else ''}, or ask an admin to unlock it.", 429)

        # A password somebody else chose, never replaced and past its date,
        # is a wrong password: same answer, same count, nothing to tell them
        # apart by. (Checked after the hash, so it takes the same time too.)
        ok = bool(row) and not row.disabled \
            and verify_password(row.password_hash, password) \
            and not _password_lapsed(row, now)
        if not ok:
            if row:
                row.failures = int(row.failures or 0) + 1
                if row.failures >= MAX_FAILURES:
                    row.locked_until = db.from_epoch(now + LOCKOUT_SECONDS)
                    row.failures = 0
            else:
                # Spend roughly the same time as a real verification would,
                # so a fast rejection cannot be read as "no such user".
                hashlib.scrypt(b"decoy", salt=b"decoy-salt-16byt", n=SCRYPT_N,
                               r=SCRYPT_R, p=SCRYPT_P, dklen=KEY_BYTES)
            failure = AuthError("That username and password do not match.", 401)
        elif row.totp_secret and row.totp_enabled_at:
            # The password was right but the sign-in is not done: the code
            # step (app/access.py) clears the count. Clearing it here would
            # let "password, seven wrong codes, password, ..." run for ever.
            failure = None
        else:
            row.failures = 0
            row.locked_until = None
            row.last_login = db.from_epoch(now)
            failure = None
        await s.flush()
        result = _as_dict(row) if row else None
    # Raised after the session commits, so a failure still counts.
    if failure:
        raise failure
    return result


# --- first run ----------------------------------------------------------

def first_run_by_code() -> bool:
    """Whether the first account is made with the setup code (config.FIRST_RUN)
    rather than shipped with a known password."""
    return config.FIRST_RUN == "code"


async def bootstrap() -> dict[str, Any]:
    """Make sure there is a way in, exactly once.

    An install with no accounts has no credentials to hand anyone. On a home
    network the first start creates `admin` / `password` and marks it
    must-change -- the next screen after that first login is a password
    change that cannot be skipped. It is a real risk for as long as it
    lasts, which is why it is reported loudly by `/api/auth/session` and why
    the default password is the one value `password_problem` refuses to
    accept as a replacement.

    An install with a public address does not take that risk at all: no
    account is made here, and the first one is made by whoever can read the
    setup code from the server's log (`first_owner`).
    """
    if not await needs_bootstrap():
        async with db.session() as s:
            count = (await s.execute(select(func.count(User.id)))).scalar_one()
        return {"created": False, "users": int(count)}
    if first_run_by_code():
        return {"created": False, "users": 0, "setup": True}
    try:
        await create_user(username=DEFAULT_ADMIN, password=DEFAULT_PASSWORD,
                          role="admin", display="Administrator", must_change=True,
                          enforce_policy=False, owner=True)
    except AuthError as e:
        if e.status == 409:             # a concurrent first request got there
            return {"created": False, "users": 1}
        raise
    await audit(actor="system", action="auth.bootstrap",
                detail="created the first admin account")
    return {"created": True, "username": DEFAULT_ADMIN,
            "password": DEFAULT_PASSWORD}


async def setup_pending() -> bool:
    """True while the install is waiting for its setup code to be used."""
    return first_run_by_code() and await needs_bootstrap()


async def first_owner(*, username: str, password: str,
                      display: str = "") -> dict[str, Any]:
    """The first account, for whoever proved they hold the setup code.

    It is the owner, with the name and password they chose, so nothing with
    a known password ever exists. Only while there are no accounts at all:
    the table is locked while it is counted, so two first requests cannot
    both find it empty and each make an owner.
    """
    name = normalise_username(username)
    problem = password_problem(password)
    if problem:
        raise AuthError(problem)
    async with db.session() as s:
        if db.dialect() == "sqlite":
            # No table locks; a write that changes nothing takes the
            # database's write lock (see _lock_admins).
            await s.execute(update(User).values(role=User.role))
        else:
            await s.execute(text("LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"))
        if (await s.execute(select(func.count(User.id)))).scalar_one():
            raise AuthError("This install is already set up. Sign in instead.", 409)
        row = User(
            username=name, display=str(display or "").strip()[:60] or name,
            realm="house", owner=True, role="admin",
            password_hash=hash_password(password),
            permissions=[], denied=[], scope=_clean_scope(None),
            must_change=False,
        )
        s.add(row)
        # The code has done its one job; what it was derived from goes.
        await s.execute(delete(Meta).where(Meta.key == "setup"))
        await s.flush()
        made = _as_dict(row)
    await audit(actor=name, action="auth.setup",
                detail="set the install up and became its owner")
    return made


async def owner_ready() -> bool:
    """Whether an owner has finished setting up: a password of their own and
    two-factor sign-in on."""
    async with db.session() as s:
        n = (await s.execute(select(func.count(User.id)).where(
            User.owner.is_(True), User.disabled.is_(False),
            User.must_change.is_(False), User.totp_secret.is_not(None),
            User.totp_enabled_at.is_not(None)))).scalar_one()
    return bool(n)


async def public_open() -> bool:
    """Whether the public addresses (home, console) answer yet.

    They stay shut until an owner is ready (`owner_ready`): the account that
    holds the keys to a business should not be one password away from a
    stranger on the day the doors open. Once open they stay open -- it is
    recorded, not recomputed -- so an owner moving two-factor to a new phone
    does not take the shop down for every customer.
    """
    from sqlalchemy.exc import IntegrityError
    async with db.session() as s:
        if await s.get(Meta, "public_open") is not None:
            return True
    if not await owner_ready():
        return False
    try:
        async with db.session() as s:
            s.add(Meta(key="public_open", value={"at": int(time.time())}))
    except IntegrityError:
        pass                        # another process recorded it first
    await audit(actor="system", action="doors.open",
                detail="an owner has two-factor on: the public addresses now answer")
    return True


async def needs_bootstrap() -> bool:
    async with db.session() as s:
        return (await s.execute(select(func.count(User.id)))).scalar_one() == 0


async def using_default_password() -> bool:
    """True while any admin still has the shipped password."""
    async with db.session() as s:
        rows = (await s.execute(select(User).where(
            User.role == "admin", User.must_change.is_(True)))).scalars().all()
    return any(verify_password(r.password_hash, DEFAULT_PASSWORD) for r in rows)


# --- audit --------------------------------------------------------------

# The door the current request arrived at, set by the guard (app/main.py)
# so that every entry written while answering it says where it happened
# without each of two hundred call sites having to.
audit_door: contextvars.ContextVar[str] = contextvars.ContextVar("audit_door", default="")
# ...and the account it was authorised as, for what is started on its behalf
# (a job is its account's, app/jobs.py).
audit_actor: contextvars.ContextVar[str] = contextvars.ContextVar("audit_actor", default="")
# What the panel's own log shows: the panel's, and everything from before
# there were doors.
PANEL_LOG = ("", "panel")
# ...and what the owner reads at the config address: everything that
# happened at the addresses the business is run from, and at the customers'.
BUSINESS_LOG = ("config", "dash", "support", "console", "home")
# Every change at config writes its own entry, in words ("fox-2, per month:
# 6.00 USD (was 5.00 USD)"). The guard's catch-all also notes the bare
# request beside it; the owner's log leaves that second line out unless
# asked, so one change reads as one line. Nothing is deleted.
BARE_CONFIG_REQUESTS = ("post.api.config", "put.api.config", "delete.api.config",
                        "patch.api.config")


async def audit(*, actor: str, action: str, server_id: str = "", detail: str = "",
                ip: str = "", ok: bool = True, ticket_id: str | None = None,
                before: dict | None = None, after: dict | None = None,
                door: str | None = None) -> None:
    """Record one action. Never raises.

    Nothing in the app should fail because the audit log could not be
    written, but everything interesting should try. `before`/`after` carry
    the values an admin write changed.
    """
    try:
        async with db.session() as s:
            s.add(AuditEntry(
                actor=(actor or "?")[:64], action=(action or "?")[:64],
                target=(server_id or "")[:64], detail=(detail or "")[:2000],
                ip=(ip or "")[:64], ok=bool(ok), ticket_id=ticket_id,
                door=str(audit_door.get() if door is None else door)[:16],
                before=before, after=after))
    except Exception:       # noqa: BLE001 -- the audit must never break an action
        return


def _entry(r: AuditEntry, with_door: bool = False) -> dict[str, Any]:
    out = {"at": round(db.epoch(r.at) or 0, 3), "actor": r.actor,
           "action": r.action, "server_id": r.target, "detail": r.detail,
           "ip": r.ip, "ok": bool(r.ok)}
    if with_door:
        out["door"] = r.door or ""
    if r.ticket_id:
        out["ticket_id"] = r.ticket_id
    if r.before is not None or r.after is not None:
        out["before"], out["after"] = r.before, r.after
    return out


async def audit_entries(*, limit: int = 200, actor: str = "", action: str = "",
                        server_id: str = "", since: float = 0.0,
                        query: str = "",
                        doors: tuple[str, ...] | None = None,
                        with_door: bool = False,
                        without: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Newest first, filtered in the database. `doors` keeps it to what
    happened at those addresses (PANEL_LOG for the panel's own log);
    `with_door` says on each entry which address that was; `without`
    leaves out actions that start with one of those."""
    q = select(AuditEntry)
    if doors is not None:
        q = q.where(AuditEntry.door.in_(doors))
    for prefix in without:
        q = q.where(~AuditEntry.action.startswith(prefix, autoescape=True))
    if actor:
        q = q.where(AuditEntry.actor == actor)
    if action:
        q = q.where(AuditEntry.action.startswith(action, autoescape=True))
    if server_id:
        q = q.where(AuditEntry.target == server_id)
    if since:
        q = q.where(AuditEntry.at >= db.from_epoch(since))
    if query:
        needle = f"%{query.lower()}%"
        q = q.where(or_(*(func.lower(col).like(needle) for col in (
            AuditEntry.actor, AuditEntry.action, AuditEntry.target,
            AuditEntry.detail, AuditEntry.ip))))
    q = q.order_by(AuditEntry.at.desc(), AuditEntry.id.desc()).limit(
        max(1, min(int(limit or 200), 2000)))
    async with db.session() as s:
        return [_entry(r, with_door) for r in (await s.execute(q)).scalars().all()]


async def audit_actions(doors: tuple[str, ...] | None = None,
                        without: tuple[str, ...] = ()) -> list[str]:
    """Every action name that actually appears, for the filter dropdown."""
    q = select(AuditEntry.action).distinct()
    if doors is not None:
        q = q.where(AuditEntry.door.in_(doors))
    for prefix in without:
        q = q.where(~AuditEntry.action.startswith(prefix, autoescape=True))
    async with db.session() as s:
        rows = (await s.execute(q)).scalars().all()
    return sorted(a for a in rows if a)
