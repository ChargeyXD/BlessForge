"""Sending mail: an outbox in the database, emptied over SMTP.

Mail is written to a table (`outbound_mail`) in the same transaction as
the thing it is about -- a sign-up link, a reset link -- and sent from
there. So a link exists exactly when its email does, a mail server that is
down for a minute costs a minute rather than an account, and the request
that asked for the mail answers at once and in the same time whether or
not anything was sent (which is half of not telling a stranger whether an
address has an account).

What this module will not do:

  * send without TLS and a password together. `SMTP_TLS=none` is for a
    relay on the same machine; a name and password are never put on it.
  * fall back. `starttls` against a server that stops offering it fails;
    it does not quietly continue in the clear.
  * keep what it sent. A body holds a working link, so it is blanked the
    moment the mail is handed over or given up on. The address, subject
    and outcome stay for 30 days, to answer "did my email go out".
  * take an address apart with anything clever. One plain form is
    accepted (`normalise`); everything else is refused before a row is
    written, and the message is built by the standard library, which
    refuses a header with a line break in it.
"""
from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import ssl
import time
import unicodedata
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid, parseaddr
from typing import Any, Callable

from sqlalchemy import delete, or_, select, text

from app import config, db, overrides
from app.db.models import OutboundMail, now as _utcnow

log = logging.getLogger("blessforge.mail")

MAX_ATTEMPTS = 8
# Seconds until the next try, after the 1st, 2nd, ... failure: about a day
# in all, which outlasts any outage worth waiting for (and the links).
RETRY_AFTER = (30, 120, 600, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600)
CLAIM_SECONDS = 180
KEEP_DAYS = 30
IDLE_SECONDS = 20


class MailError(ValueError):
    """An address that will not do, said so a person can fix it."""


# --- addresses ----------------------------------------------------------------

_LOCAL = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def normalise(address: Any) -> str:
    """An email address in the one form BlessForge keeps: trimmed and
    lower-cased, `name@host.tld`, plain ASCII.

    Lower-casing the part before the @ is, strictly, wrong: a mail server
    may tell `Sam@` from `sam@`. None that anybody uses does, and treating
    them as two accounts would let somebody sign up beside an existing
    customer under their own address.
    """
    text = unicodedata.normalize("NFKC", str(address or "")).strip().lower()
    if not text or len(text) > 254 or text.count("@") != 1:
        raise MailError("That is not an email address.")
    local, _, domain = text.partition("@")
    if not (1 <= len(local) <= 64) or not _LOCAL.fullmatch(local):
        raise MailError("That is not an email address.")
    labels = domain.split(".")
    if len(labels) < 2 or not all(_LABEL.fullmatch(part) for part in labels) \
            or labels[-1].isdigit():
        raise MailError("That is not an email address.")
    return f"{local}@{domain}"


def masked(address: str) -> str:
    """`s***@example.com`: enough for its owner to know it, in a place
    somebody else may read."""
    local, _, domain = str(address or "").partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def conf() -> overrides.MailConf:
    """Where mail goes out through: what the owner set at the config address
    if a server was set there, else the environment's -- one or the other,
    whole (app/overrides.py)."""
    return overrides.current().mail or overrides.MailConf(
        sender=config.MAIL_FROM, host=config.SMTP_HOST, port=int(config.SMTP_PORT),
        tls=config.SMTP_TLS, user=config.SMTP_USER, password=config.SMTP_PASSWORD,
        source="environment")


def sender() -> tuple[str, str] | None:
    """(display name, address) of who mail is from, or None if it will not do."""
    name, addr = parseaddr(conf().sender)
    try:
        addr = normalise(addr)
    except MailError:
        return None
    name = re.sub(r"[\r\n\"<>]", "", name).strip()[:60]
    return name, addr


def problem() -> str | None:
    """Why mail cannot be sent, or None when it can be tried."""
    c = conf()
    if c.source != "environment":
        # Set at the config address, where each field was checked when it
        # was typed; what can still be wrong is the sender.
        return None if sender() is not None else (
            "\"Who mail is from\" at the config address is not an email address.")
    if not c.sender and not c.host:
        return "Mail is not set up (MAIL_FROM and SMTP_HOST)."
    if not c.host:
        return "SMTP_HOST is not set."
    if sender() is None:
        return "MAIL_FROM is not an email address."
    if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", c.host):
        return "SMTP_HOST is not a host name."
    if not (0 < int(c.port) < 65536):
        return "SMTP_PORT is not a port."
    return None


def configured() -> bool:
    return problem() is None


# --- the outbox -----------------------------------------------------------------

_wake: asyncio.Event | None = None


def kick() -> None:
    """Something was queued: do not wait for the next round."""
    if _wake is not None:
        _wake.set()


async def queue(s, *, to: str, subject: str, body: str, kind: str = "") -> None:
    """Put one mail in the outbox, inside the caller's transaction. Call
    `kick()` once that has committed."""
    to = normalise(to)
    subject = " ".join(str(subject or "").split())[:200]
    if not subject:
        raise MailError("A mail needs a subject.")
    s.add(OutboundMail(kind=str(kind or "")[:24], to_addr=to, subject=subject,
                       body=str(body or ""), next_try_at=_utcnow(), attempts=0,
                       error=""))


def build(to: str, subject: str, body: str) -> EmailMessage:
    """The message as it goes on the wire. Plain text, and marked as
    written by a machine so an out-of-office does not answer it."""
    name, addr = sender() or ("", "")
    msg = EmailMessage()
    local, _, domain = addr.partition("@")
    msg["From"] = Address(display_name=name, username=local, domain=domain)
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = format_datetime(_utcnow())
    msg["Message-ID"] = make_msgid(domain=addr.partition("@")[2] or None)
    msg["Auto-Submitted"] = "auto-generated"
    msg["X-Auto-Response-Suppress"] = "All"
    msg.set_content(body)
    return msg


class _Permanent(Exception):
    """The receiving side said no and means it; trying again is noise."""


def _deliver(to: str, subject: str, body: str) -> None:
    """Hand one message to the SMTP server. Blocking; run in a thread."""
    msg = build(to, subject, body)
    _, envelope_from = sender() or ("", "")
    c = conf()          # read once: one mail goes out through one server
    host, port, mode = c.host, int(c.port), c.tls
    context = ssl.create_default_context()
    if mode == "tls":
        client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=config.SMTP_TIMEOUT,
                                                context=context)
    else:
        client = smtplib.SMTP(host, port, timeout=config.SMTP_TIMEOUT)
    try:
        client.ehlo()
        if mode == "starttls":
            # Raises if the server does not offer it: there is no going on
            # in the clear.
            client.starttls(context=context)
            client.ehlo()
        if c.user and mode != "none":
            client.login(c.user, c.password)
        try:
            client.send_message(msg, from_addr=envelope_from, to_addrs=[to])
        except smtplib.SMTPRecipientsRefused as e:
            code = next(iter(e.recipients.values()), (0, b""))[0]
            if 500 <= int(code) < 600:
                raise _Permanent(f"recipient refused ({code})") from None
            raise
    finally:
        try:
            client.quit()
        except Exception:       # noqa: BLE001 -- the mail is sent or it is not
            pass


# Tests put their own function here instead of a mail server.
transport: Callable[[str, str, str], None] | None = None


def _why(e: BaseException) -> str:
    """What went wrong, for the outbox: the kind of error and the server's
    code. Never its text, which can quote the message back."""
    code = getattr(e, "smtp_code", None)
    name = type(e).__name__
    if isinstance(e, _Permanent):
        return str(e)[:200]
    return f"{name} ({code})" if code else name


async def drain(limit: int = 20, now: float | None = None) -> dict[str, int]:
    """Send what is due. Safe to run in several processes at once: a mail
    is claimed before it is sent, and a claim lapses if its process dies."""
    stamp = time.time() if now is None else now
    out = {"sent": 0, "retry": 0, "failed": 0}
    await overrides.refresh(force=False)
    if not configured() and transport is None:
        return out
    async with db.session() as s:
        if db.dialect() == "sqlite":
            # No row locks there: a write that changes nothing takes the
            # database's write lock, so two rounds cannot claim the same mail.
            await s.execute(text("UPDATE outbound_mail SET attempts = attempts WHERE id < 0"))
        rows = (await s.execute(
            select(OutboundMail)
            .where(OutboundMail.sent_at.is_(None), OutboundMail.failed_at.is_(None),
                   OutboundMail.next_try_at <= db.from_epoch(stamp),
                   or_(OutboundMail.claimed_until.is_(None),
                       OutboundMail.claimed_until < db.from_epoch(stamp)))
            .order_by(OutboundMail.id).limit(limit)
            .with_for_update(skip_locked=True))).scalars().all()
        claimed = []
        for row in rows:
            row.claimed_until = db.from_epoch(stamp + CLAIM_SECONDS)
            claimed.append((row.id, row.to_addr, row.subject, row.body))
    for mail_id, to, subject, body in claimed:
        error, permanent = "", False
        try:
            await asyncio.to_thread(transport or _deliver, to, subject, body)
        except _Permanent as e:
            error, permanent = _why(e), True
        except Exception as e:      # noqa: BLE001 -- every failure is a retry
            error = _why(e)
        async with db.session() as s:
            row = await s.get(OutboundMail, mail_id, with_for_update=True)
            if row is None:
                continue
            row.claimed_until = None
            if not error:
                row.sent_at, row.body, row.error = db.from_epoch(stamp), "", ""
                out["sent"] += 1
                continue
            row.attempts = int(row.attempts or 0) + 1
            row.error = error
            if permanent or row.attempts >= MAX_ATTEMPTS:
                row.failed_at, row.body = db.from_epoch(stamp), ""
                out["failed"] += 1
                log.warning("mail %s to %s was given up on: %s",
                            row.kind or "?", masked(to), error)
            else:
                row.next_try_at = db.from_epoch(
                    stamp + RETRY_AFTER[min(row.attempts, len(RETRY_AFTER)) - 1])
                out["retry"] += 1
                log.warning("mail %s to %s did not go out (try %d): %s",
                            row.kind or "?", masked(to), row.attempts, error)
    return out


async def prune(now: float | None = None) -> int:
    """Forget finished mail after KEEP_DAYS."""
    stamp = time.time() if now is None else now
    cutoff = db.from_epoch(stamp - KEEP_DAYS * 86400)
    async with db.session() as s:
        result = await s.execute(delete(OutboundMail).where(or_(
            OutboundMail.sent_at < cutoff, OutboundMail.failed_at < cutoff)))
        return int(result.rowcount or 0)


async def send_test(to: str, *, brand: str = "Kitsuden Hosting") -> str:
    """Send one plain test mail NOW, not through the outbox, and say how it
    went: "" if the server took it, else why not (the kind of error and the
    server's code, never its text). For the owner setting mail up."""
    to = normalise(to)
    await overrides.refresh()
    why = problem()
    if why and transport is None:
        return why
    try:
        await asyncio.to_thread(
            transport or _deliver, to, f"A test from {brand}",
            f"This is a test mail from {brand}. If you are reading it, mail is "
            "set up and going out.\n")
    except Exception as e:      # noqa: BLE001 -- reported, not raised
        return _why(e)
    return ""


async def status() -> dict[str, Any]:
    """For the config panel: can mail go out, and is any stuck."""
    async with db.session() as s:
        waiting = (await s.execute(
            select(OutboundMail.attempts, OutboundMail.error)
            .where(OutboundMail.sent_at.is_(None), OutboundMail.failed_at.is_(None)))).all()
    stuck = [e for a, e in waiting if int(a or 0) > 0]
    await overrides.refresh(force=False)
    return {"configured": configured(), "problem": problem(), "source": conf().source,
            "waiting": len(waiting), "retrying": len(stuck),
            "last_error": stuck[-1] if stuck else ""}


async def run_forever() -> None:
    """The sender: empty the outbox, then sleep until kicked or a while has
    passed (a retry coming due, or mail queued by another process)."""
    global _wake
    _wake = asyncio.Event()
    last_prune = 0.0
    while True:
        try:
            await drain()
            if time.time() - last_prune > 6 * 3600:
                last_prune = time.time()
                await prune()
        except asyncio.CancelledError:
            raise
        except Exception as e:      # noqa: BLE001 -- the loop must outlive one bad round
            log.error("the mail sender hit %s", type(e).__name__)
        _wake.clear()
        try:
            await asyncio.wait_for(_wake.wait(), timeout=IDLE_SECONDS)
        except asyncio.TimeoutError:
            pass
