"""What the owner sets at the config address, and nowhere else.

A setting is a row in `settings`: a key and a value. This module is the
only thing that reads or writes that table, and it only knows the keys
declared in `SPECS` below, each with a type and bounds. So:

  * a key nobody declared cannot be written (a request cannot grow the
    table), and one left behind by an older version is not read;
  * a value is checked for its type and range when it is written AND when
    it is read back: a row that no longer fits its declaration reads as the
    default, it does not take a page down;
  * nothing here is a secret. Keys other services issue live in the vault
    (app/vault.py), sealed; what is here may be shown again in full.

The defaults are neutral on purpose. The business's own numbers (what a
discount may go down to, how long a late payer is given) are the owner's to
type into the config address and live only in the database. The repository
is public.

Reading is cheap and may be a few seconds stale (`peek`, for anything asked
on every page); writing is one transaction over every key in the request,
all or nothing (`write`).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app import db, mailtext
from app.db.models import Setting, now as _utcnow


class SettingError(Exception):
    """Something the owner is allowed to be told."""

    def __init__(self, message: str, status: int = 400, key: str = ""):
        super().__init__(message)
        self.status = status
        self.key = key


@dataclass(frozen=True)
class Spec:
    key: str
    kind: str                       # bool | int | text | choice | template
    default: Any
    group: str
    label: str
    help: str = ""
    lo: int = 0
    hi: int = 0
    max_len: int = 0
    choices: tuple[str, ...] = ()
    pattern: str = ""               # for text: the whole value must match (or be empty)
    shape: str = ""                 # ...and what to say when it does not
    # Changing it needs a two-factor code in the request itself, not just an
    # unlocked session (app/unlock.py): the few switches that move money.
    code: bool = False


# The ways to pay BlessForge will name to Stripe. Every one confirms while
# the customer is still on the payment page; one that confirms days later
# would outlive the room kept for the order.
PAY_METHODS = ("card", "link")


def listed(value: Any) -> list[str]:
    """A setting kept as names with commas between them, as a list with
    nothing twice."""
    out: list[str] = []
    for part in str(value or "").split(","):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out


_SPECS = (
    # --- who sells --------------------------------------------------------
    # Shown on the home page under "About us" (app/storefront.py): who a
    # customer buys from, where to write to them and how to reach them. The
    # EU asks for all of it before a consumer pays, so live selling waits
    # for the name, the address and the email (app/orders.py).
    Spec("business.name", "text", "", "business", "Name of the business",
         "As it is registered, such as Fox Hosting B.V. or a sole trader's own name. "
         "Nothing is sold live until it is set.", max_len=120),
    Spec("business.address", "text", "", "business", "Postal address",
         "On one line, with commas: street and number, postcode and town, country. "
         "Nothing is sold live until it is set.", max_len=300),
    Spec("business.email", "text", "", "business", "Email address for customers",
         "Where a customer writes to with a question or a complaint. Nothing is sold "
         "live until it is set.", max_len=200,
         pattern=r"[^@\s]+@[^@\s]+\.[^@\s]+", shape="that is not an email address."),
    Spec("business.number", "text", "", "business", "Company registration number",
         "Such as the Chamber of Commerce (KVK) number. Empty if there is none yet.",
         max_len=40),
    # --- the shop ---------------------------------------------------------
    Spec("checkout.open", "bool", False, "shop", "Checkout is open",
         "Off, nobody can buy: the storefront shows the plans and says so."),
    Spec("discount.floor_pct", "int", 50, "shop",
         "The lowest a discount may bring a price to",
         "As a share of the list price, in percent. 100 allows no discount at all; "
         "0 allows giving a plan away.", lo=0, hi=100),
    Spec("orders.countries", "text", "", "shop", "Countries you sell to",
         "Two-letter codes with commas between them, such as NL, DE, BE. A customer "
         "says which country they live in, and can order only from one of these. "
         "Empty: nowhere yet, and nothing can be ordered.", max_len=1000,
         pattern=r"[A-Z]{2}(\s*,\s*[A-Z]{2})*",
         shape="that is two-letter country codes with commas between them, such as "
               "NL, DE."),
    Spec("orders.max_unpaid", "int", 1, "shop",
         "Unpaid orders one account may have at a time",
         "Each keeps room for half an hour while its customer is on the payment "
         "page.", lo=1, hi=5),
    # --- payments ---------------------------------------------------------
    Spec("stripe.mode", "choice", "test", "payments", "Stripe mode",
         "Test takes no real money. Live needs the live keys to be in place.",
         choices=("test", "live"), code=True),
    Spec("stripe.publishable.test", "text", "", "payments", "Publishable key, test",
         "Starts with pk_test_. Not a secret: the browser is given it.",
         max_len=200, pattern=r"pk_test_[A-Za-z0-9_]{8,190}",
         shape="a test publishable key starts with pk_test_."),
    Spec("stripe.publishable.live", "text", "", "payments", "Publishable key, live",
         "Starts with pk_live_. Not a secret: the browser is given it.",
         max_len=200, pattern=r"pk_live_[A-Za-z0-9_]{8,190}",
         shape="a live publishable key starts with pk_live_."),
    Spec("orders.methods", "text", "card", "payments",
         "Ways to pay that the payment page offers",
         "Names with commas between them. Known: " + ", ".join(PAY_METHODS) + ". "
         "\"card\" also covers Apple Pay and Google Pay. Only ways that confirm at "
         "once are known here: room is kept for half an hour, not for days.",
         max_len=100, pattern=r"[a-z_]+(\s*,\s*[a-z_]+)*",
         shape="that is names with commas between them, such as card, link."),
    # --- tax --------------------------------------------------------------
    Spec("tax.collect", "bool", False, "tax", "Collect tax at checkout",
         "On: Stripe Tax works the tax out on its payment page, from the billing "
         "address typed there, wherever a registration of yours is active at Stripe, "
         "and takes a business's tax number. Needs Stripe Tax set up in each mode "
         "you sell in. Off: no tax is charged anywhere."),
    Spec("tax.inclusive", "bool", False, "tax", "Prices shown already include tax",
         "On: the price shown is what a customer pays, tax and all. A business that "
         "pays no tax here (the EU's reverse charge) then pays that same price, with no "
         "tax on it. Off: tax is added on the payment page, and such a business pays "
         "the price shown. Changing it applies to new orders; whoever pays already "
         "keeps what they have."),
    Spec("tax.country", "text", "", "tax", "Country the business is registered in",
         "Two letters, such as NL or IN. Empty until it is: nothing can be sold live "
         "until then. With tax collection on, Stripe Tax's head office has to be in "
         "the same country.", max_len=2,
         pattern=r"[A-Z]{2}", shape="that is two capital letters, such as IN."),
    Spec("tax.registration", "text", "", "tax", "Tax registration number",
         "Printed on invoices. Empty if there is none.", max_len=64),
    # --- a late payer -----------------------------------------------------
    Spec("timings.grace_days", "int", 3, "timings",
         "Days a failed payment is given before the server is suspended", lo=0, hi=60),
    Spec("timings.suspended_days", "int", 14, "timings",
         "Days a suspended server is kept before it is deleted", lo=1, hi=365),
    Spec("timings.warn_days", "int", 3, "timings",
         "Days before deletion that the last warning is sent",
         "Not more than the days a suspended server is kept.", lo=0, hi=30),
    # --- money going back -------------------------------------------------
    Spec("refunds.first_hours", "int", 72, "refunds",
         "Hours a first order can be refunded in full",
         "A customer's first order, once per customer: the subscription ends, the "
         "whole payment goes back, and the server is stopped and kept for the time "
         "a suspended one is. 0 switches this off.", lo=0, hi=720, code=True),
    Spec("refunds.withdrawal", "choice", "deduct", "refunds",
         "What goes back when a consumer withdraws within 14 days",
         "\"deduct\": what was paid, less the days already used, which the law allows "
         "when the customer asked for the service to start at once (the box ticked "
         "at the order; without it, everything goes back). \"full\": always "
         "everything. A withdrawal inside the first-order window above always gets "
         "everything back.", choices=("deduct", "full"), code=True),
    # --- maintenance ------------------------------------------------------
    Spec("maintenance.on", "bool", False, "maintenance", "Maintenance mode",
         "A banner at the storefront and the console, and checkout is closed. "
         "Servers keep running."),
    Spec("maintenance.message", "text", "", "maintenance", "What the banner says",
         "One line. Empty shows a plain notice.", max_len=300),
    # --- customer accounts ------------------------------------------------
    Spec("signup.open", "choice", "environment", "accounts", "New customer accounts",
         "Open lets anybody ask for an account; closed is by invitation only. "
         "\"environment\" follows CUSTOMER_SIGNUP, as before there was this switch.",
         choices=("environment", "open", "closed")),
    Spec("turnstile.site_key", "text", "", "accounts", "Cloudflare Turnstile site key",
         "Not a secret: the browser is given it. Used together with the Turnstile "
         "secret key (under Keys); empty follows the environment.",
         max_len=100, pattern=r"[A-Za-z0-9_-]{10,100}",
         shape="that is not what a site key looks like."),
    # --- staff alerts -----------------------------------------------------
    # Where the dashboard's alerts go (app/staffalerts.py). The Discord
    # webhook holds a secret, so it is a key (under Keys), not a setting.
    Spec("alerts.email", "text", "", "alerts", "Mail alerts to",
         "One address, such as a shared inbox. Empty: alerts are not mailed.",
         max_len=200,
         pattern=r"[^@\s]+@[^@\s]+\.[^@\s]+", shape="that is not an email address."),
    Spec("alerts.money", "bool", True, "alerts", "Send order, billing and tax alerts too",
         "Off: only servers and machines. For a Discord channel that others can read."),
    Spec("alerts.quiet", "int", 10, "alerts", "Minutes between two alert messages",
         "What happens in between waits and goes in the next one, so a bad hour is a "
         "few messages and not a hundred.", lo=1, hi=240),
    # --- backups kept off the machine (app/offsite.py) ------------------------
    Spec("backup.repository", "text", "", "backups", "Where backups are kept",
         "The storage's address: s3:https://<endpoint>/<bucket>, such as "
         "s3:https://fsn1.your-objectstorage.com/fox-backups. The panel and each "
         "machine get a folder of their own in it. A folder's full path works for "
         "storage mounted at the same place on every machine.",
         max_len=400, pattern=r"(s3:(https://[A-Za-z0-9.\-]{1,253}|http://(127\.0\.0\.1|"
         r"localhost))(:\d{1,5})?/[A-Za-z0-9._\-]{3,63}(/[A-Za-z0-9_\-][A-Za-z0-9._\-]{0,99}){0,8}"
         r"|(/[A-Za-z0-9_\-][A-Za-z0-9._\-]{0,99}){1,16})",
         shape="that is s3:https://<endpoint>/<bucket>, or a folder's full path."),
    Spec("backup.region", "text", "", "backups", "The storage's region",
         "Only if the storage company names one for S3, such as fsn1 or eu-central-003. "
         "Empty: found by itself.", max_len=40, pattern=r"[A-Za-z0-9\-]{1,40}",
         shape="that is a region's name, such as fsn1."),
    Spec("backup.hour", "int", 2, "backups", "Hour of the nightly run (UTC)",
         "Servers save everything and pause writing their world while theirs is taken, "
         "so a quiet hour is best.", lo=0, hi=23),
    Spec("backup.on", "bool", True, "backups", "Back up every night",
         "Off: nothing runs by itself. Backing up now and the drill still work."),
    Spec("backup.keep_daily", "int", 7, "backups", "Days kept",
         "The newest backup of each of the last this many days.", lo=1, hi=90),
    Spec("backup.keep_weekly", "int", 4, "backups", "Weeks kept",
         "Then the newest of each of this many weeks.", lo=0, hi=52),
    Spec("backup.keep_monthly", "int", 6, "backups", "Months kept",
         "Then the newest of each of this many months. A deleted server's backups go "
         "30 days after its last.", lo=0, hi=36),
    # --- mail -------------------------------------------------------------
    # Set a server here and ALL of these apply, with the password under
    # Keys; leave the server empty and mail is as the environment says.
    Spec("mail.host", "text", "", "mail", "Mail server (SMTP)",
         "Its name, such as smtp.example.com. Empty: mail is as the environment "
         "has it (SMTP_HOST and the rest).", max_len=253,
         pattern=r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?",
         shape="that is a server's name, such as smtp.example.com."),
    Spec("mail.port", "int", 0, "mail", "Its port",
         "0 picks the usual one: 587, or 465 when encrypted from the first byte.",
         lo=0, hi=65535),
    Spec("mail.tls", "choice", "starttls", "mail", "How the connection is encrypted",
         "starttls is the usual. \"none\" is only for a relay on the same machine, "
         "and no password is ever sent that way.", choices=("starttls", "tls", "none")),
    Spec("mail.user", "text", "", "mail", "Name to sign in to it with", max_len=200),
    Spec("mail.from", "text", "", "mail", "Who mail is from",
         "Such as Fox Hosting <hello@example.com>. The name is what customers see "
         "as the sender, and in the texts below.", max_len=200),
) + tuple(
    Spec(f"mail.text.{name}", "template", mailtext.BUILTIN[name], "mail texts",
         mailtext.LABELS[name],
         "May use: " + ", ".join("{" + m + "} (" + mailtext.WORDS[m] + ")"
                                 for m in mailtext.FIELDS[name][1]) + ".")
    for name in mailtext.BUILTIN
)
SPECS: dict[str, Spec] = {spec.key: spec for spec in _SPECS}
GROUPS = ("business", "shop", "payments", "tax", "timings", "refunds", "maintenance", "accounts",
          "alerts", "backups", "mail", "mail texts")

# How stale `peek` may be. The owner's change is in the database at once;
# the other process (the storefront and the console run apart from config)
# sees it within this many seconds.
CACHE_SECONDS = 5.0

_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]")


def clean(key: str, value: Any) -> Any:
    """`value` as this key keeps it, or SettingError saying what is wrong."""
    spec = SPECS.get(str(key))
    if spec is None:
        raise SettingError("There is no such setting.", 404, str(key)[:64])

    def no(why: str) -> SettingError:
        return SettingError(f"{spec.label}: {why}", 400, spec.key)

    if spec.kind == "bool":
        if not isinstance(value, bool):
            raise no("that is a switch, on or off.")
        return value
    if spec.kind == "template":
        try:
            return mailtext.tidy(spec.key.rsplit(".", 1)[1], value)
        except ValueError as e:
            raise no(str(e)) from None
    if spec.kind == "int":
        # A boolean is an int in Python, and 1.0 is not what anybody typed.
        if isinstance(value, bool) or not isinstance(value, int):
            raise no("that takes a whole number.")
        if not spec.lo <= value <= spec.hi:
            raise no(f"that has to be from {spec.lo} to {spec.hi}.")
        return value
    if not isinstance(value, str):
        raise no("that takes text.")
    if spec.kind == "choice":
        if value not in spec.choices:
            raise no(f"that is one of: {', '.join(spec.choices)}.")
        return value
    text = value.strip()
    if _CONTROL.search(text):
        raise no("that is one line of plain text.")
    if len(text) > spec.max_len:
        raise no(f"that is too long (at most {spec.max_len} characters).")
    if text and spec.pattern and not re.fullmatch(spec.pattern, text):
        raise no(spec.shape or "that is not what one of those looks like.")
    return text


def _fits(key: str, value: Any) -> Any:
    """A stored value if it still fits its declaration, else the default."""
    try:
        return clean(key, value)
    except SettingError:
        return SPECS[key].default


def _together(values: dict[str, Any]) -> None:
    """What has to hold between settings, checked on the values as they
    would be after a write."""
    if values["timings.warn_days"] > values["timings.suspended_days"]:
        raise SettingError(
            "The last warning cannot be sent more days ahead than a suspended server "
            "is kept.", 400, "timings.warn_days")
    unknown = [m for m in listed(values["orders.methods"]) if m not in PAY_METHODS]
    if unknown or not listed(values["orders.methods"]):
        raise SettingError(
            ("BlessForge does not know " + ", ".join(unknown) + " as a way to pay. "
             if unknown else "The payment page needs at least one way to pay. ")
            + "Known: " + ", ".join(PAY_METHODS) + ".", 400, "orders.methods")
    mode = values["stripe.mode"]
    if mode == "live" and not values["stripe.publishable.live"]:
        raise SettingError("Stripe cannot go live without the live publishable key.",
                           409, "stripe.mode")
    if values["mail.host"]:
        # A server typed here takes over from the environment whole, so it
        # needs its own sender.
        from email.utils import parseaddr
        from app import mail
        try:
            mail.normalise(parseaddr(values["mail.from"])[1])
        except mail.MailError:
            raise SettingError(
                "With a mail server set here, \"Who mail is from\" has to hold an "
                "email address, such as Fox Hosting <hello@example.com>.", 400,
                "mail.from") from None


def describe() -> list[dict[str, Any]]:
    """Every setting as a screen needs it: what it is, never what it holds."""
    return [{"key": s.key, "kind": s.kind, "group": s.group, "label": s.label,
             "help": s.help, "default": s.default, "needs_code": s.code,
             **({"min": s.lo, "max": s.hi} if s.kind == "int" else {}),
             **({"max_length": s.max_len} if s.kind == "text" else {}),
             **({"choices": list(s.choices)} if s.kind == "choice" else {}),
             **({"needs": list(mailtext.FIELDS[s.key.rsplit(".", 1)[1]][0]),
                 "may": list(mailtext.FIELDS[s.key.rsplit(".", 1)[1]][1]),
                 "max_subject": mailtext.MAX_SUBJECT, "max_body": mailtext.MAX_BODY}
                if s.kind == "template" else {})}
            for s in _SPECS]


async def _stored(s, *, lock: bool = False) -> dict[str, Setting]:
    query = select(Setting).where(Setting.key.in_(list(SPECS)))
    if lock and db.dialect() == "sqlite":
        # SQLite has no row locks: a write that changes nothing takes the
        # database's write lock before the rows are read (as app/pools.py).
        await s.execute(text("UPDATE settings SET key = key WHERE key = ''"))
    elif lock:
        # One writer at a time, also for settings that have no row yet (a
        # row lock would hold nothing then, and what must be true BETWEEN
        # settings could be broken by two first writes at once).
        await s.execute(text("SELECT pg_advisory_xact_lock(hashtext('blessforge.settings'))"))
    return {row.key: row for row in (await s.execute(query)).scalars()}


async def everything() -> dict[str, Any]:
    """Every declared setting and its value now, straight from the database."""
    async with db.session() as s:
        rows = await _stored(s)
    return {key: (_fits(key, rows[key].value) if key in rows else spec.default)
            for key, spec in SPECS.items()}


async def get(key: str) -> Any:
    """One setting, straight from the database."""
    if key not in SPECS:
        raise KeyError(key)
    async with db.session() as s:
        row = await s.get(Setting, key)
    return _fits(key, row.value) if row is not None else SPECS[key].default


_cache: tuple[float, dict[str, Any]] | None = None


def forget() -> None:
    """Drop what `peek` remembers (after a write, and between tests)."""
    global _cache
    _cache = None


async def peek(key: str) -> Any:
    """One setting, possibly a few seconds old. For what is asked on every
    page (is there a banner to show); never for a decision about money."""
    global _cache
    if key not in SPECS:
        raise KeyError(key)
    now = time.monotonic()
    if _cache is None or now - _cache[0] > CACHE_SECONDS:
        _cache = (now, await everything())
    return _cache[1][key]


async def when() -> dict[str, dict[str, Any]]:
    """Who last changed what, and when: {key: {at, by}} for settings that
    have ever been set."""
    from app.db.models import User
    async with db.session() as s:
        rows = (await s.execute(
            select(Setting.key, Setting.updated_at, User.username)
            .outerjoin(User, User.id == Setting.updated_by)
            .where(Setting.key.in_(list(SPECS))))).all()
    return {key: {"at": db.epoch(at), "by": name or ""} for key, at, name in rows}


async def write(changes: Any, *, by: int | None) -> list[dict[str, Any]]:
    """Set several settings at once: all of them, or none.

    Returns what actually changed, `[{"key", "old", "new"}]`, for the log.
    A key set to the value it already has is not a change. A key set to
    None goes back to its default.
    """
    if not isinstance(changes, dict) or not changes:
        raise SettingError("Nothing to change.")
    if len(changes) > len(SPECS):
        raise SettingError("There are not that many settings.")
    for key in changes:
        if str(key) not in SPECS:
            raise SettingError("There is no such setting.", 404, str(key)[:64])
    # None is "back to what it is when nobody has set it".
    changes = {str(key): value for key, value in changes.items()}
    wanted = {key: (SPECS[key].default if value is None else clean(key, value))
              for key, value in changes.items()}
    changed: list[dict[str, Any]] = []
    try:
        async with db.session() as s:
            rows = await _stored(s, lock=True)
            before = {key: (_fits(key, rows[key].value) if key in rows else spec.default)
                      for key, spec in SPECS.items()}
            _together({**before, **wanted})
            for key, value in wanted.items():
                row = rows.get(key)
                if changes[key] is None and row is not None:
                    # Back to the default means no row: a default that is
                    # improved later then applies here too.
                    await s.delete(row)
                elif before[key] == value:
                    continue
                elif row is None:
                    s.add(Setting(key=key, value=value, updated_by=by))
                else:
                    row.value = value
                    row.updated_at = _utcnow()
                    row.updated_by = by
                if before[key] != value:
                    changed.append({"key": key, "old": before[key], "new": value})
            await s.flush()
    except IntegrityError:
        # Two first-ever writes of the same key at the same moment.
        raise SettingError("That was changed by somebody else just now. Look again, "
                           "then try again.", 409) from None
    finally:
        forget()
    return changed


def needs_code(keys: Any) -> list[str]:
    """Which of these keys cannot be changed on an unlocked session alone."""
    return sorted(k for k in map(str, keys or ()) if k in SPECS and SPECS[k].code)
