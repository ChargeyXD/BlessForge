"""Keys other services issue, kept sealed and never shown again.

The Stripe secret key, the mail service's password, the DNS token: each is
typed once at the config address, sealed with a key derived from the app
secret (BLESSFORGE_SECRET), and from then on only USED, by the code that
talks to that service (`use`). Nothing sends one back to a browser, not to
the owner either: a screen that can show a key again is a screen an open
session can read it from. What is shown is whether a slot is filled, when
and by whom, and for the long random kind its last four characters, so the
owner can tell which key is in place.

Only the slots declared in `SLOTS` exist. A value is sealed together with
the name of its slot, so a row moved under another name in the database
(the test key into the live slot, say) does not open.

Losing BLESSFORGE_SECRET loses every key here: a sealed value that will not
open reads as "not set" to the code that needs it and as "cannot be read,
set it again" to the owner.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app import db
from app.db.models import Secret, User, now as _utcnow


class VaultError(Exception):
    """Something the owner is allowed to be told. Never carries a value."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Slot:
    name: str
    group: str
    label: str
    help: str = ""
    # A long random string from a service's dashboard (no spaces, plain
    # ASCII), rather than something a person chose. Only these get a hint.
    token: bool = True
    starts: tuple[str, ...] = ()     # ...which starts with one of these
    never: tuple[str, ...] = ()      # ...and is in the wrong slot if with one of these
    # Whether anything reads it yet. A slot can be filled ahead of the part
    # of the program that will use it; the owner's screen says which those
    # are, so a key typed here is never taken for one that is at work.
    used: bool = True
    # The whole of it must look like this (a regular expression), when it
    # is a thing of a known shape such as an address.
    shape: str = ""


_STRIPE = "From Stripe's dashboard, Developers, API keys. A restricted key is better."
_HOOK = ("Connecting to Stripe puts this in place by itself. Type one here only for an "
         "address Stripe cannot reach on its own (a tunnel, Stripe's command-line forwarder).")
_SLOTS = (
    Slot("stripe.secret.test", "payments", "Stripe secret key, test", _STRIPE,
         starts=("sk_test_", "rk_test_"), never=("sk_live_", "rk_live_", "pk_", "sk_org_")),
    Slot("stripe.secret.live", "payments", "Stripe secret key, live", _STRIPE,
         starts=("sk_live_", "rk_live_"), never=("sk_test_", "rk_test_", "pk_", "sk_org_")),
    Slot("stripe.webhook.test", "payments", "Stripe webhook signing secret, test",
         _HOOK, starts=("whsec_",)),
    Slot("stripe.webhook.live", "payments", "Stripe webhook signing secret, live",
         _HOOK, starts=("whsec_",)),
    Slot("smtp.password", "mail", "Mail service password",
         "What the mail service gave for sending (SMTP).", token=False),
    Slot("turnstile.secret", "accounts", "Cloudflare Turnstile secret key",
         "For the check shown after repeated wrong sign-ins."),
    Slot("curseforge.key", "content", "CurseForge API key"),
    Slot("alerts.discord", "alerts", "Discord webhook for staff alerts",
         "In Discord: the channel's settings, Integrations, Webhooks, New Webhook, Copy "
         "Webhook URL. The whole address: it holds the webhook's secret.",
         starts=("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/",
                 "https://ptb.discord.com/api/webhooks/",
                 "https://canary.discord.com/api/webhooks/"),
         shape=r"https://(ptb\.|canary\.)?discord(app)?\.com/api/webhooks/\d{5,30}/"
               r"[A-Za-z0-9_\-]{20,200}"),
    Slot("dns.token", "network", "DNS service API token",
         "For giving servers a name of their own.", used=False),
    # Backups kept off the machine (app/offsite.py).
    Slot("backup.access_key", "backups", "Backup storage access key",
         "From the storage company: an S3 access key for the bucket the backups go to."),
    Slot("backup.secret_key", "backups", "Backup storage secret key",
         "The secret that goes with the access key above."),
    Slot("backup.node_access_key", "backups", "Backup storage access key for the machines",
         "Optional. Where the storage lets a key be kept to one folder, a key for the "
         "machines alone, so a machine broken into cannot reach the panel's backups. "
         "Empty: the machines use the key above."),
    Slot("backup.node_secret_key", "backups", "Backup storage secret key for the machines",
         "The secret that goes with the machines' access key."),
    Slot("backup.password", "backups", "Backup recovery key",
         "Made when backups are started and shown that once. Type one here only to "
         "carry on with backups an earlier install made, such as after a disaster.",
         token=False, shape=r"[a-z2-7]{4}(-[a-z2-7]{4}){7}"),
)
SLOTS: dict[str, Slot] = {slot.name: slot for slot in _SLOTS}

MAX_LENGTH = 4096
HINT_FROM = 20          # shorter than this, four characters would be too much of it
_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]")
_TOKEN = re.compile(r"[\x21-\x7e]+")


def _fernet() -> Fernet:
    # Its own key, apart from the one node tokens are sealed with: the two
    # kinds of sealed value cannot be passed off as each other.
    from app import nodes
    key = hashlib.sha256(b"blessforge:vault:" + nodes._secret()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _seal(name: str, value: str) -> str:
    return _fernet().encrypt(json.dumps({"n": name, "v": value}).encode()).decode()


def _open(name: str, sealed: str) -> str | None:
    """The value, or None if it will not open as THIS slot's."""
    try:
        got = json.loads(_fernet().decrypt(sealed.encode()))
    except (InvalidToken, ValueError, UnicodeError):
        return None
    if not isinstance(got, dict) or got.get("n") != name or not isinstance(got.get("v"), str):
        return None
    return got["v"]


def _slot(name: Any) -> Slot:
    slot = SLOTS.get(str(name))
    if slot is None:
        raise VaultError("There is no such key.", 404)
    return slot


def check(name: str, value: Any) -> str:
    """`value` as it will be kept, or VaultError saying what is wrong with
    it. The message never repeats any of the value."""
    slot = _slot(name)
    if not isinstance(value, str):
        raise VaultError(f"{slot.label}: that takes text.")
    text = value.strip() if slot.token else value.strip("\r\n")
    if not text:
        raise VaultError(f"{slot.label}: nothing was typed. To take a key away, remove it.")
    if len(text) > MAX_LENGTH:
        raise VaultError(f"{slot.label}: that is too long to be one.")
    if _CONTROL.search(text):
        raise VaultError(f"{slot.label}: that has a line break or a control character "
                         "in it.")
    if slot.token:
        if not _TOKEN.fullmatch(text):
            raise VaultError(f"{slot.label}: that has a space or an unusual character in "
                             "it. Copy it again from where it was issued.")
        if len(text) < 8:
            raise VaultError(f"{slot.label}: that is too short to be one.")
        if any(text.startswith(p) for p in slot.never):
            raise VaultError(f"{slot.label}: that is a different kind of key. This one "
                             f"starts with {' or '.join(slot.starts)}.")
        if slot.starts and not any(text.startswith(p) for p in slot.starts):
            raise VaultError(f"{slot.label}: one of those starts with "
                             f"{' or '.join(slot.starts)}.")
        if slot.shape and not re.fullmatch(slot.shape, text):
            raise VaultError(f"{slot.label}: that is not the whole of one. Copy it again "
                             "from where it was issued.")
    return text


def _hint(slot: Slot, value: str) -> str:
    return value[-4:] if slot.token and len(value) >= HINT_FROM else ""


async def put(name: str, value: Any, *, by: int | None) -> dict[str, Any]:
    """Seal a key into its slot, replacing what was there. Returns the
    slot's state (never the value)."""
    slot = _slot(name)
    text = check(name, value)
    try:
        async with db.session() as s:
            row = (await s.execute(select(Secret).where(Secret.name == slot.name)
                                   .with_for_update())).scalar_one_or_none()
            replaced = row is not None
            if row is None:
                row = Secret(name=slot.name, sealed="", hint="")
                s.add(row)
            row.sealed = _seal(slot.name, text)
            row.hint = _hint(slot, text)
            row.set_at = _utcnow()
            row.set_by = by
            await s.flush()
    except IntegrityError:
        # Two first-ever saves of the same slot at the same moment.
        raise VaultError(f"{slot.label}: that was set by somebody else just now. Look "
                         "again, then try again.", 409) from None
    return {"name": slot.name, "replaced": replaced}


async def clear(name: str) -> bool:
    """Take a key away. False if there was none."""
    slot = _slot(name)
    async with db.session() as s:
        result = await s.execute(delete(Secret).where(Secret.name == slot.name))
        return bool(result.rowcount)


async def use(name: str) -> str | None:
    """The key itself, for the code that talks to that service; None if it
    is not set or will not open.

    NEVER for a response, a log line or an error message: a caller keeps it
    in a local for as long as the call to the service takes.
    """
    slot = _slot(name)
    async with db.session() as s:
        row = await s.get(Secret, slot.name)
    return _open(slot.name, row.sealed) if row is not None else None


async def has(name: str) -> bool:
    """Whether a usable key is in this slot."""
    return await use(name) is not None


async def set_at(name: str) -> float | None:
    """When the key in this slot was put there, or None if there is none.
    It changes whenever the key does, so it tells "the same key as before"
    from "another one" without anything having to look at the key."""
    slot = _slot(name)
    async with db.session() as s:
        row = await s.get(Secret, slot.name)
    return db.epoch(row.set_at) if row is not None else None


async def status() -> list[dict[str, Any]]:
    """Every slot as the owner's screen shows it: filled or not, when, by
    whom, and a hint. No value, sealed or otherwise."""
    async with db.session() as s:
        rows = {row.name: (row, who) for row, who in (await s.execute(
            select(Secret, User.username).outerjoin(User, User.id == Secret.set_by))).all()}
    out = []
    for slot in _SLOTS:
        row, who = rows.get(slot.name, (None, None))
        readable = row is not None and _open(slot.name, row.sealed) is not None
        out.append({
            "name": slot.name, "group": slot.group, "label": slot.label, "help": slot.help,
            "used": slot.used, "set": row is not None, "readable": readable,
            "hint": row.hint if row is not None and readable else "",
            "set_at": db.epoch(row.set_at) if row is not None else None,
            "set_by": (who or "") if row is not None else ""})
    return out
