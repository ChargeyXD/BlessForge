"""Customer accounts: asking for one, the emailed link, signing in, a
forgotten password.

The shape, and why
------------------
**An account is made by whoever holds the mailbox.** Asking for one takes
an address and nothing else; the email carries a link, and the password is
chosen on the page the link opens. No account, and no password, exists for
an address until somebody who can read its mail has been there. The usual
order -- address and password first, then "confirm your email" -- lets a
stranger make an account under your address with their password and wait
for you to click the confirmation: you would have finished signing them up.

**Nothing here says whether an address has an account.** Asking for an
account and asking for a reset answer in the same words whatever is true,
and take the same time, because the mail goes out afterwards from an
outbox (app/mail.py). A wrong password and an unknown address are the same
answer, and the wait for too many wrong tries is counted per address
typed, account or no account (app/throttle.py).

**A link is a key.** It is random, works once, expires (two days for a new
account, an hour for a password), and is stored only as its hash. It is
put after the `#` of the address, which a browser never sends to a server,
so it is in nobody's access log and no Referer header.

**A customer is never locked out by somebody else.** Wrong passwords make
the next try wait -- at most a minute -- rather than lock the account;
with Turnstile set up, proving you are a person skips the wait.

Not here yet, on purpose: changing the address on an account, and closing
one. Both arrive with billing, where they have consequences.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import time
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app import auth, config, db, mail, mailtext, overrides, surfaces, throttle, turnstile
from app.auth import AuthError
from app.db.models import AccountToken, Session as SessionRow, User

log = logging.getLogger("blessforge.accounts")

SIGNUP_TTL = 48 * 3600
RESET_TTL = 3600
TOKEN_BYTES = 32

SIGNUP_SENT = ("If that address can have an account here, a link to finish "
               "making it is on its way. It works for two days.")
RESET_SENT = ("If that address has an account, a link to set a new password "
              "is on its way. It works for one hour.")
BAD_LINK = "That link has expired or has already been used. Ask for a new one."
NO_MATCH = "That email address and password do not match."


class Throttled(AuthError):
    """Too many tries. `wait` is seconds; `challenge` says a Turnstile
    answer would be taken instead of the wait."""

    def __init__(self, wait: float, challenge: bool = False):
        super().__init__(f"Too many tries. Try again {throttle.words(wait)}.", 429)
        self.wait = wait
        self.challenge = challenge


# --- what is possible on this install ---------------------------------------------

def links_problem() -> str | None:
    """Why no link can be sent at all, or None."""
    if not surfaces.origin(surfaces.CONSOLE):
        return ("The console has no address (BLESSFORGE_HOSTS), so there is "
                "nowhere for a link to lead.")
    return mail.problem()


def signup_switch() -> bool:
    """The switch itself: what the owner chose at the config address, or,
    while they have chosen nothing there, CUSTOMER_SIGNUP."""
    chosen = overrides.current().signup
    return chosen == "open" or (chosen == "environment" and bool(config.CUSTOMER_SIGNUP))


def signup_open() -> bool:
    """Whether a stranger may ask for an account. Needs the switch AND a way
    to send the link: without mail it is closed whatever the switch says."""
    return signup_switch() and links_problem() is None


def options() -> dict[str, Any]:
    """What the console's sign-in screen needs to know before anybody has
    signed in. Nothing here is a secret."""
    return {"signup": signup_open(), "reset": links_problem() is None,
            "turnstile": turnstile.site_key(), "brand": brand()}


async def options_now() -> dict[str, Any]:
    """`options`, with what the owner last set at the config address taken
    in, and what the console shows at the top of every page (maintenance,
    announcements: app/notices.py)."""
    from app import notices
    await overrides.refresh(force=False)
    return {**options(), "notices": await notices.current(surfaces.CONSOLE)}


def brand() -> str:
    who = mail.sender()
    return (who[0] if who and who[0] else "Kitsuden Hosting")


# --- tokens ----------------------------------------------------------------------

def _hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _link(kind: str, token: str) -> str:
    return f"{surfaces.origin(surfaces.CONSOLE)}/#/{kind}/{token}"


async def _token_row(s, token: str, purpose: str, now: float, *, lock: bool = False):
    """The live link behind `token`, or None: right kind, unused, unexpired."""
    token = str(token or "")
    if not (20 <= len(token) <= 128):
        return None
    q = select(AccountToken).where(AccountToken.token_sha256 == _hash(token))
    if lock:
        q = q.with_for_update()
    row = (await s.execute(q)).scalar_one_or_none()
    if row is None or row.purpose != purpose or row.used_at is not None \
            or (db.epoch(row.expires_at) or 0) <= now:
        return None
    return row


async def _customer(s, email: str, *, lock: bool = False) -> User | None:
    q = select(User).where(User.email == email, User.realm == "customer")
    if lock:
        q = q.with_for_update()
    return (await s.execute(q)).scalar_one_or_none()


# --- the mails ---------------------------------------------------------------------

async def _texts(*names: str) -> dict[str, dict[str, str]]:
    """The text of each of these mails: the owner's if they wrote one at the
    config address, else the built-in. Asked BEFORE the transaction that
    queues a mail, so no second connection is opened inside it. Never
    raises: the built-in text is always there."""
    from app import settings as bizsettings
    out = {}
    for name in names:
        try:
            out[name] = await bizsettings.peek(f"mail.text.{name}")
        except Exception as e:      # noqa: BLE001
            log.warning("could not read the text of the %s mail: %s", name,
                        type(e).__name__)
            out[name] = mailtext.BUILTIN[name]
    return out


def _mail(texts: dict[str, dict[str, str]], name: str, **values: str) -> tuple[str, str]:
    """(subject, body) of one mail, filled in."""
    return mailtext.render(texts[name], brand=brand(), **values)


# --- asking for an account ---------------------------------------------------------

async def request_signup(email: Any, *, ip: str = "", invited_by: dict | None = None,
                         now: float | None = None) -> str:
    """Send the link that makes an account. Says nothing about whether the
    address already has one: the email does. Returns the address as kept.

    `invited_by` is the owner asking from the config panel; that works with
    public sign-up closed, and tells the owner honestly when it cannot be
    sent. A stranger's request gets the same answer whatever happens.
    """
    now = time.time() if now is None else now
    address = mail.normalise(email)             # MailError: not an address
    problem = links_problem()
    if problem:
        raise AuthError(problem if invited_by else
                        "New accounts are not open here.", 503)
    if not invited_by:
        if not signup_open():
            raise AuthError("New accounts are not open here.", 503)
        wait = await throttle.attempt(throttle.SIGNUP_NETWORK, throttle.network(ip), now)
        if wait:
            raise Throttled(wait)
    # However it was asked for, one mailbox gets a few of these an hour.
    held = await throttle.attempt(throttle.MAIL_ADDRESS, address, now)
    if held:
        if invited_by:
            raise AuthError("That address was sent mail a moment ago. Try again "
                            f"{throttle.words(held)}.", 429)
        return address
    # Read whatever the address turns out to be, so the answer takes the
    # same time either way.
    texts = await _texts("signup", "invite", "exists")
    async with db.session() as s:
        taken = (await s.execute(select(User.realm).where(User.email == address))
                 ).scalar_one_or_none()
        if taken == "customer":
            if invited_by:
                raise AuthError("That address already has an account.", 409)
            subject, body = _mail(texts, "exists",
                                  signin=surfaces.origin(surfaces.CONSOLE) or "")
            await mail.queue(s, to=address, subject=subject, body=body, kind="signup.exists")
        elif taken is not None:
            # A house account's address. It is not a customer and cannot
            # become one; say nothing to a stranger, and the truth to the owner.
            if invited_by:
                raise AuthError("That address belongs to one of the house's own "
                                "accounts, which cannot also be a customer.", 409)
        else:
            token = secrets.token_urlsafe(TOKEN_BYTES)
            s.add(AccountToken(
                purpose="signup", token_sha256=_hash(token), email=address,
                invited_by=(invited_by or {}).get("id"),
                expires_at=db.from_epoch(now + SIGNUP_TTL), ip=str(ip or "")[:64]))
            subject, body = _mail(texts, "invite" if invited_by else "signup",
                                  link=_link("finish", token))
            await mail.queue(s, to=address, subject=subject, body=body, kind="signup")
    mail.kick()
    await auth.audit(actor=(invited_by or {}).get("username") or "?",
                     action="account.invite" if invited_by else "account.signup",
                     detail=f"a link to make an account was asked for {mail.masked(address)}",
                     ip=ip)
    return address


async def link_info(token: str, *, ip: str = "", now: float | None = None) -> dict[str, Any]:
    """What a link is for, without using it: the page asks before it shows
    a password box. Whoever holds the link holds the mailbox, so its
    address is theirs to see."""
    now = time.time() if now is None else now
    wait = await throttle.attempt(throttle.LINK_NETWORK, throttle.network(ip), now)
    if wait:
        raise Throttled(wait)
    async with db.session() as s:
        for purpose in ("signup", "reset"):
            row = await _token_row(s, token, purpose, now)
            if row is not None:
                return {"purpose": purpose, "email": row.email,
                        "expires": db.epoch(row.expires_at)}
    raise AuthError(BAD_LINK, 410)


async def finish_signup(token: str, password: str, display: str = "", *,
                        ip: str = "", now: float | None = None) -> dict[str, Any]:
    """Spend a sign-up link: make the account with this password. Returns
    the account, ready to be signed in."""
    now = time.time() if now is None else now
    wait = await throttle.attempt(throttle.LINK_NETWORK, throttle.network(ip), now)
    if wait:
        raise Throttled(wait)
    problem = auth.password_problem(password)
    if problem:
        raise AuthError(problem)
    try:
        async with db.session() as s:
            link = await _token_row(s, token, "signup", now, lock=True)
            if link is None:
                raise AuthError(BAD_LINK, 410)
            taken = (await s.execute(select(User.id).where(User.email == link.email))
                     ).scalar_one_or_none()
            if taken is not None:
                # Made from another link to the same mailbox in the meantime.
                link.used_at = db.from_epoch(now)
                await s.commit()
                raise AuthError(BAD_LINK, 410)
            row = await auth.add_customer(s, email=link.email, password=password,
                                          display=display)
            row.last_login = db.from_epoch(now)
            # This link, and any other sent to the same mailbox, is spent.
            await s.execute(update(AccountToken)
                            .where(AccountToken.email == link.email,
                                   AccountToken.purpose == "signup",
                                   AccountToken.used_at.is_(None))
                            .values(used_at=db.from_epoch(now)))
            await s.flush()
            user = auth._as_dict(row)
            invited = link.invited_by is not None
    except IntegrityError:
        # Two uses of one link at the same instant: the address is unique,
        # so one account was made and this was the other try.
        raise AuthError(BAD_LINK, 410) from None
    await auth.audit(actor=user["username"], action="account.created",
                     detail="made their account from "
                            + ("an invitation" if invited else "a sign-up link"),
                     ip=ip)
    return user


# --- signing in ----------------------------------------------------------------------

async def sign_in(email: Any, password: str, *, ip: str = "", human: bool = False,
                  now: float | None = None) -> dict[str, Any]:
    """Check an address and password at the console. Raises AuthError: 401
    for anything that does not match (one answer for all of it), Throttled
    when this address or this network must wait.

    `human` is the route saying a Turnstile answer came with the request and
    Cloudflare vouched for it: it stands in for the address's wait, never for
    the network's ceiling, and the try is counted all the same.
    """
    now = time.time() if now is None else now
    try:
        address = mail.normalise(email)
    except mail.MailError:
        address = ""
    wait = await throttle.attempt(throttle.SIGNIN_NETWORK, throttle.network(ip), now)
    if wait:
        raise Throttled(wait)
    # Counted under whatever was typed, so the wait is the same for an
    # address with an account and one without.
    subject = address or "?" + str(email or "")[:200].lower()
    wait = await throttle.attempt(throttle.SIGNIN_ADDRESS, subject, now, force=human)
    if wait:
        raise Throttled(wait, challenge=turnstile.enabled())

    locked: AuthError | None = None
    async with db.session() as s:
        row = await _customer(s, address, lock=True) if address else None
        ok = bool(row) and not row.disabled and row.email_verified_at is not None \
            and auth.verify_password(row.password_hash, password)
        if not row:
            # The same work as a real check, so "no such address" is not faster.
            hashlib.scrypt(b"decoy", salt=b"decoy-salt-16byt", n=auth.SCRYPT_N,
                           r=auth.SCRYPT_R, p=auth.SCRYPT_P, dklen=auth.KEY_BYTES)
        if not ok:
            raise AuthError(NO_MATCH, 401)
        # Only somebody with the right password gets this far, so only they
        # can learn the account is locked: by wrong two-factor codes, which
        # only somebody with the right password could have typed.
        until = db.epoch(row.locked_until) or 0
        if until > now:
            locked = AuthError("Too many wrong codes. Try again "
                               f"{throttle.words(until - now)}.", 429)
        elif not (row.totp_secret and row.totp_enabled_at):
            row.failures = 0
            row.locked_until = None
            row.last_login = db.from_epoch(now)
        await s.flush()
        user = auth._as_dict(row)
    if locked:
        raise locked
    await throttle.clear(throttle.SIGNIN_ADDRESS, subject)
    return user


# --- a forgotten password --------------------------------------------------------------

async def request_reset(email: Any, *, ip: str = "", now: float | None = None) -> None:
    """Send a link to set a new password, if the address has an account.
    The caller answers RESET_SENT whatever happened here."""
    now = time.time() if now is None else now
    address = mail.normalise(email)
    if links_problem():
        raise AuthError("Password links cannot be sent from here right now.", 503)
    wait = await throttle.attempt(throttle.RESET_NETWORK, throttle.network(ip), now)
    if wait:
        raise Throttled(wait)
    if await throttle.attempt(throttle.MAIL_ADDRESS, address, now):
        return
    sent = False
    texts = await _texts("reset")
    async with db.session() as s:
        row = await _customer(s, address)
        if row is not None and not row.disabled:
            token = secrets.token_urlsafe(TOKEN_BYTES)
            s.add(AccountToken(
                purpose="reset", token_sha256=_hash(token), email=address,
                user_id=row.id, expires_at=db.from_epoch(now + RESET_TTL),
                ip=str(ip or "")[:64]))
            subject, body = _mail(texts, "reset", link=_link("reset", token))
            await mail.queue(s, to=address, subject=subject, body=body, kind="reset")
            sent = True
            who = row.username
    if sent:
        mail.kick()
        await auth.audit(actor=who, action="account.reset",
                         detail="a link to set a new password was asked for", ip=ip)


async def finish_reset(token: str, password: str, *, ip: str = "",
                       now: float | None = None) -> None:
    """Spend a reset link: set the password, and sign every device out.

    It does not sign anybody in. An account with two-factor sign-in still
    needs its code -- a mailbox alone is not both factors -- and the plain
    way to get that right is for a reset to end at the sign-in page.
    """
    now = time.time() if now is None else now
    wait = await throttle.attempt(throttle.LINK_NETWORK, throttle.network(ip), now)
    if wait:
        raise Throttled(wait)
    problem = auth.password_problem(password)
    if problem:
        raise AuthError(problem)
    texts = await _texts("changed")
    async with db.session() as s:
        link = await _token_row(s, token, "reset", now, lock=True)
        if link is None or link.user_id is None:
            raise AuthError(BAD_LINK, 410)
        row = (await s.execute(select(User).where(User.id == link.user_id)
                               .with_for_update())).scalar_one_or_none()
        if row is None or row.disabled or row.realm != "customer" \
                or row.email != link.email:
            # The account went, or its address changed, after the link was sent.
            link.used_at = db.from_epoch(now)
            await s.commit()
            raise AuthError(BAD_LINK, 410)
        row.password_hash = auth.hash_password(password)
        row.must_change = False
        await s.execute(update(AccountToken)
                        .where(AccountToken.user_id == row.id,
                               AccountToken.purpose == "reset",
                               AccountToken.used_at.is_(None))
                        .values(used_at=db.from_epoch(now)))
        await s.execute(delete(SessionRow).where(SessionRow.user_id == row.id))
        subject, body = _mail(texts, "changed")
        await mail.queue(s, to=row.email, subject=subject, body=body, kind="password.changed")
        who, address = row.username, row.email
    mail.kick()
    await throttle.clear(throttle.SIGNIN_ADDRESS, address)
    await auth.audit(actor=who, action="account.password",
                     detail="set a new password from an emailed link; every "
                            "device was signed out", ip=ip)


async def password_changed(user: dict[str, Any]) -> None:
    """Tell a customer their password was changed from inside their account
    (app/main.py `auth_password`). Never raises: the change has happened."""
    if (user.get("realm") or "house") != "customer" or not user.get("email"):
        return
    try:
        subject, body = _mail(await _texts("changed"), "changed")
        async with db.session() as s:
            await mail.queue(s, to=user["email"], subject=subject, body=body,
                             kind="password.changed")
        mail.kick()
    except Exception as e:      # noqa: BLE001
        log.warning("could not queue the password notice: %s", type(e).__name__)


async def prune(now: float | None = None) -> int:
    """Forget links a week after they stopped working."""
    now = time.time() if now is None else now
    async with db.session() as s:
        result = await s.execute(delete(AccountToken).where(
            AccountToken.expires_at < db.from_epoch(now - 7 * 86400)))
        return int(result.rowcount or 0)
