"""Alerts that reach the staff where they are: by mail and in a Discord
channel, a minute after something goes wrong.

What goes out: an order that needs a look, a billing or tax alert (each
already said once in the owner's log, app/orders.py, app/billing.py and
the rest), a sold server that crash-looped or filled its disk, and a
machine that stopped answering or is running out of disk. The last two are
noticed here (`watch`): every minute each machine's agent is asked, and one
that has not answered for OFFLINE_AFTER seconds is said once, and once more
when it is back.

How it goes out, so that it is said once and a burst is one message:

  * `collect` reads the new alert entries of the log since its cursor and,
    in ONE transaction with moving the cursor, puts one message in the mail
    outbox (app/mail.py sends it) and one in the Discord outbox here. A
    message at most every `alerts.quiet` minutes: what happens in between
    waits and goes in the next one. A crash of the process between the two
    halves cannot send a message twice or lose one.
  * `push` posts the Discord outbox: a failure is tried again later, and
    an alert that cannot be posted after DISCORD_TRIES tries is given up
    and said in the owner's log.

The Discord address is a key (app/vault.py "alerts.discord", set at config
under Keys): it holds the webhook's secret, so it is never shown, logged or
sent anywhere but Discord. Only Discord's own webhook addresses are taken.
Messages leave out email addresses (Discord is somebody else's service) and
mention nobody, whatever a server's name says.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import or_, select, text

from app import auth, db, engine, mail, settings, surfaces, vault
from app.db.models import AuditEntry, Meta, Node, Server

log = logging.getLogger("blessforge.staffalerts")

EVERY = 60                      # seconds between rounds
OFFLINE_AFTER = 180             # a machine silent this long is said to be down
TLS_ALERT_DAYS = 30             # an agent certificate this close to its end is said
DISK_LOW_PCT = 10               # a machine's disk with less free than this is said
DISK_OK_PCT = 15                # ...and said again once it is back above this
LOOK_BACK = 120                 # entries this far before the cursor are read again
MOST = 200                      # entries taken in one round
LINES = 20                      # lines in one message; the rest are counted
DISCORD_TRIES = 6
DISCORD_WAIT = (60, 300, 900, 1800, 3600)
DISCORD_LIMIT = 1900            # characters (Discord's own limit is 2000)
KEPT_OUTBOX = 50                # messages waiting for Discord, at most
SENT_KEY, MACHINES_KEY, OUTBOX_KEY = "alerts.sent", "alerts.machines", "alerts.outbox"
# What is sent, and what each is called in a message.
MONEY = {"orders.alert": "Order", "billing.alert": "Billing", "tax.alert": "Tax"}
SERVERS = {"agent.crash_loop": "Crash loop", "agent.disk_full": "Disk full",
           "machines.alert": "Machine", "tickets.alert": "Ticket",
           "abuse.alert": "Abuse report", "backups.alert": "Backups"}
DISCORD_HOSTS = frozenset({"discord.com", "discordapp.com", "ptb.discord.com",
                           "canary.discord.com"})
_EMAIL = re.compile(r"[^\s@<>()\[\]\"',;:]+@[^\s@<>()\[\]\"',;:]+\.[A-Za-z]{2,}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f`]")

# Tests replace this with a stand-in Discord.
transport: httpx.AsyncBaseTransport | None = None


class AlertError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --- where they go ------------------------------------------------------------------------


async def _conf() -> dict[str, Any]:
    values = await settings.everything()
    return {"email": str(values.get("alerts.email") or ""),
            "money": bool(values.get("alerts.money")),
            "quiet": int(values.get("alerts.quiet") or 10),
            "discord": await vault.has("alerts.discord")}


async def where_to() -> dict[str, Any]:
    """What the owner is told about where alerts go."""
    conf = await _conf()
    return {"email": conf["email"], "discord": conf["discord"], "money": conf["money"],
            "quiet": conf["quiet"], "mail_works": mail.configured(),
            "nowhere": not conf["email"] and not conf["discord"]}


def discord_ok(url: str) -> bool:
    """Whether this is one of Discord's own webhook addresses (and so
    nothing else is ever sent a message, whatever was typed)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.hostname in DISCORD_HOSTS
            and parts.port in (None, 443) and not parts.username and not parts.password
            and re.fullmatch(r"/api/webhooks/\d{5,30}/[A-Za-z0-9_\-]{20,200}",
                             parts.path or "") is not None and not parts.fragment)


# --- the words ----------------------------------------------------------------------------


def _clean(value: Any, most: int = 300) -> str:
    """Text as it may go out: no email addresses, control characters or
    code marks, on one line, not too long."""
    words = _EMAIL.sub("(an email address)", str(value or ""))
    words = " ".join(_CONTROL.sub(" ", words).split())
    return words[:most]


def _field(detail: str, name: str) -> str:
    found = re.search(rf"(?:^|, ){name}=([^,]*)", detail or "")
    return found.group(1).strip() if found else ""


def words_of(action: str, detail: str, server: str, *, leaving: bool = True) -> str:
    """What an alert says, in words: a server's event from its machine is
    put into a sentence. `leaving`: on its way out of BlessForge (a mail, a
    Discord message), so cleaned of email addresses and code marks."""
    name = _clean(server, 60) or "a sold server"
    if action == "agent.crash_loop":
        return (f"\"{name}\" crashed three times in ten minutes and was left stopped "
                "until its customer starts it.")
    if action == "agent.disk_full":
        used, limit = _field(detail, "used_mb"), _field(detail, "limit_mb")
        return (f"\"{name}\" used {used} MB of its {limit} MB disk and was stopped."
                if used.isdigit() and limit.isdigit()
                else f"\"{name}\" filled its disk and was stopped.")
    if action == "agent.memory_restart":
        return (f"\"{name}\" was restarted before its memory ran out: its plan may be "
                "too small for what it runs.")
    return _clean(detail) if leaving else str(detail or "")


def line_of(action: str, detail: str, server: str, at: float) -> str:
    """One alert, as a line of a message."""
    when = dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime("%d %b %H:%M UTC")
    label = MONEY.get(action) or SERVERS.get(action) or action
    return f"{when} · {label}: {words_of(action, detail, server)}"


def _link() -> str:
    at = surfaces.origin(surfaces.DASH)
    return f"{at}/#/alerts" if at else ""


def compose(lines: list[str], more: int = 0) -> tuple[str, str, str]:
    """(mail subject, mail body, Discord text) for these lines."""
    count = len(lines) + more
    subject = f"BlessForge: {count} alert{'s' if count != 1 else ''}"
    tail = [f"...and {more} more."] if more else []
    link = _link()
    body = "\n".join(["What happened:", ""] + [f"- {x}" for x in lines] + tail
                     + ([f"", f"The dashboard has the details: {link}"] if link else []))
    chat = [f"**{subject}**"]
    used = len(chat[0])
    shown = 0
    for x in lines:
        if used + len(x) + 3 > DISCORD_LIMIT - 80:
            break
        chat.append(f"- {x}")
        used += len(x) + 3
        shown += 1
    left = count - shown
    if left:
        chat.append(f"...and {left} more.")
    if link:
        chat.append(link)
    return subject, body + "\n", "\n".join(chat)[:DISCORD_LIMIT]


# --- the state rows --------------------------------------------------------------------------


async def _row(s, key: str) -> Meta:
    """The row, locked for this transaction; made if it is not there."""
    if db.dialect() == "sqlite":
        await s.execute(text("UPDATE meta SET key = key WHERE key = ''"))
    row = await s.get(Meta, key, with_for_update=True)
    if row is None:
        row = Meta(key=key, value={})
        s.add(row)
        await s.flush()
    return row


# --- machines ---------------------------------------------------------------------------------


def _gb(mb: float) -> str:
    return f"{round(float(mb) / 1024, 1):g} GB"


async def watch(now: float | None = None, live: dict[str, dict] | None = None
                ) -> list[str]:
    """Ask each machine; say a machine that went quiet or is running out of
    disk, once, and again when it is well. Returns what was said."""
    from app import dashboard
    now = time.time() if now is None else now
    live = await dashboard.machines_now() if live is None else live
    said: list[tuple[bool, str]] = []
    async with db.session() as s:
        nodes = (await s.execute(select(Node).order_by(Node.id))).scalars().all()
        row = await _row(s, MACHINES_KEY)
        state = dict(row.value or {})
        kept: dict[str, Any] = {}
        for node in nodes:
            if not engine.is_agent(node.id) or node.last_seen_at is None:
                continue                # never set up: nothing to miss yet
            name = _clean(node.name or node.id, 60)
            mine = dict(state.get(node.id) or {})
            here = live.get(node.id)
            if here is None:
                down = float(mine.setdefault("down_since", now))
                if not mine.get("down_said") and now - down >= OFFLINE_AFTER:
                    mine["down_said"] = True
                    said.append((False, f"machine {name} has not answered for "
                                        f"{int((now - down) // 60)} minutes: its servers "
                                        "may be down, and nothing on it is being watched."))
            else:
                if mine.get("down_said"):
                    said.append((True, f"machine {name} answers again, after "
                                       f"{int((now - float(mine['down_since'])) // 60)} "
                                       "minutes."))
                mine.pop("down_since", None)
                mine.pop("down_said", None)
                total, free = here.get("disk_total_mb"), here.get("disk_free_mb")
                if total and free is not None:
                    pct = free * 100 / total
                    if pct < DISK_LOW_PCT and not mine.get("disk_said"):
                        mine["disk_said"] = True
                        said.append((False, f"machine {name} has {_gb(free)} of disk left "
                                            f"({pct:.0f}%): servers stop when it is full."))
                    elif pct >= DISK_OK_PCT and mine.get("disk_said"):
                        mine.pop("disk_said", None)
                        said.append((True, f"machine {name} has room on its disk again "
                                           f"({pct:.0f}% free)."))
                ends = here.get("tls_not_after")
                if ends:
                    left = (float(ends) - now) / 86400
                    if left < TLS_ALERT_DAYS and not mine.get("tls_said"):
                        mine["tls_said"] = True
                        said.append((False, f"machine {name}'s agent certificate ends in "
                                            f"{max(0, int(left))} days: the panel cannot "
                                            "reach it after that. Make a new one under "
                                            "Nodes and put it on the machine."))
                    elif left >= TLS_ALERT_DAYS and mine.get("tls_said"):
                        mine.pop("tls_said", None)
                        said.append((True, f"machine {name} has a new agent certificate "
                                           f"({int(left)} days left)."))
            if mine:
                kept[node.id] = mine
        row.value = kept
    for ok, words in said:
        await auth.audit(actor="blessforge", action="machines.alert", ok=ok, detail=words,
                         door=surfaces.DASH)
    return [w for _ok, w in said]


# --- into the outboxes ---------------------------------------------------------------------


async def collect(now: float | None = None) -> int:
    """New alerts since the last round, as one message, into the outboxes.
    Returns how many alerts it held (0: nothing went out)."""
    now = time.time() if now is None else now
    conf = await _conf()
    # Every kind is read, so that one not sent (money, while that is off) is
    # passed over for good rather than sent when it is switched back on.
    kinds = list(MONEY) + list(SERVERS)
    queued_mail = False
    async with db.session() as s:
        row = await _row(s, SENT_KEY)
        st = dict(row.value or {})
        cursor = float(st.get("cursor") or now)
        recent = {int(i): float(at) for i, at in st.get("ids") or []}
        last = float(st.get("last") or 0)
        going = bool(conf["email"] or conf["discord"])
        if going and now - last < conf["quiet"] * 60:
            return 0                    # quiet: these wait for the next message
        found = (await s.execute(
            select(AuditEntry, Server.name)
            .outerjoin(Server, Server.uuid == AuditEntry.target)
            .where(AuditEntry.action.in_(kinds),
                   AuditEntry.at >= db.from_epoch(cursor - LOOK_BACK),
                   AuditEntry.at <= db.from_epoch(now),
                   or_(~AuditEntry.action.startswith("agent."),
                       AuditEntry.door == surfaces.CONSOLE))
            .order_by(AuditEntry.at, AuditEntry.id).limit(MOST + len(recent)))).all()
        fresh = [(a, name) for a, name in found if a.id not in recent][:MOST]
        for a, _name in fresh:
            recent[a.id] = db.epoch(a.at) or now
        full = len(fresh) == MOST
        st["cursor"] = (db.epoch(fresh[-1][0].at) or now) if full else now
        st["ids"] = [[i, at] for i, at in sorted(recent.items())
                     if at >= st["cursor"] - 2 * LOOK_BACK]
        if not conf["money"]:
            fresh = [(a, name) for a, name in fresh if a.action not in MONEY]
        if fresh and going:
            lines = [line_of(a.action, a.detail, name or "", db.epoch(a.at) or now)
                     for a, name in fresh]
            subject, body, chat = compose(lines[:LINES], max(0, len(lines) - LINES))
            if conf["email"]:
                try:
                    await mail.queue(s, to=conf["email"], subject=subject, body=body,
                                     kind="alert")
                    queued_mail = True
                except mail.MailError as e:
                    log.warning("an alert could not be mailed: %s", e)
            if conf["discord"]:
                box = await _row(s, OUTBOX_KEY)
                items = list((box.value or {}).get("items") or [])
                items.append({"text": chat, "tries": 0, "next": now, "made": now})
                box.value = {"items": items[-KEPT_OUTBOX:]}
            st["last"] = now
        row.value = st
    if queued_mail:
        mail.kick()
    return len(fresh) if going else 0


# --- out to Discord ----------------------------------------------------------------------------


async def _post(url: str, content: str) -> tuple[bool, float | None, str]:
    """(posted, wait asked for, why not). Never raises; the address is
    never part of what is said about it."""
    if not discord_ok(url):
        return False, None, "that is not a Discord webhook address"
    try:
        async with httpx.AsyncClient(transport=transport, timeout=10,
                                     follow_redirects=False) as client:
            answer = await client.post(url, json={
                "content": content, "username": "BlessForge",
                # Nobody is pinged, whatever a server's name says.
                "allowed_mentions": {"parse": []}})
    except httpx.HTTPError as e:
        return False, None, type(e).__name__
    if 200 <= answer.status_code < 300:
        return True, None, ""
    wait = None
    if answer.status_code == 429:
        try:
            wait = float(answer.json().get("retry_after"))
        except (ValueError, TypeError, AttributeError):
            wait = 60.0
    return False, wait, f"Discord answered {answer.status_code}"


async def push(now: float | None = None) -> dict[str, int]:
    """Post what is due in the Discord outbox. A message is claimed for a
    minute before it is posted, so two rounds never post it twice."""
    now = time.time() if now is None else now
    url = await vault.use("alerts.discord")
    async with db.session() as s:
        box = await _row(s, OUTBOX_KEY)
        items = list((box.value or {}).get("items") or [])
        if not url:
            box.value = {"items": []}       # nowhere to post them any more
            return {"posted": 0, "waiting": 0, "given_up": 0}
        due = [i for i, item in enumerate(items)
               if float(item.get("next") or 0) <= now
               and float(item.get("claimed") or 0) <= now]
        for i in due:
            items[i] = {**items[i], "claimed": now + 60}
        box.value = {"items": items}
        taken = [dict(items[i]) for i in due]
    results = []
    for item in taken:
        results.append(await _post(url, str(item.get("text") or "")))
    given_up: list[str] = []
    posted = 0
    async with db.session() as s:
        box = await _row(s, OUTBOX_KEY)
        items = list((box.value or {}).get("items") or [])
        done = {}
        for item, (ok, wait, why) in zip(taken, results):
            done[(item.get("made"), item.get("text"))] = (ok, wait, why)
        left = []
        for item in items:
            outcome = done.get((item.get("made"), item.get("text")))
            if outcome is None:
                left.append(item)
                continue
            ok, wait, why = outcome
            if ok:
                posted += 1
                continue
            tries = int(item.get("tries") or 0) + 1
            # A 4xx other than "slow down": the webhook was deleted or the key
            # is wrong. Trying again will not change that.
            gone = why.startswith("Discord answered 4") and not why.endswith("429")
            if tries >= DISCORD_TRIES or gone or why.startswith("that is not"):
                given_up.append(why)
                continue
            pause = wait if wait is not None else DISCORD_WAIT[min(tries, len(DISCORD_WAIT)) - 1]
            left.append({**item, "tries": tries, "next": now + max(1.0, pause),
                         "claimed": 0, "why": why})
        box.value = {"items": left}
    for why in given_up:
        log.warning("an alert could not be posted to Discord: %s", why)
        await auth.audit(actor="blessforge", action="alerts.undelivered", ok=False,
                         detail=f"an alert could not be posted to Discord ({why}). Look "
                                "at the dashboard for it, and at the Discord key at config.",
                         door=surfaces.CONFIG)
    return {"posted": posted, "waiting": len(left), "given_up": len(given_up)}


async def test(now: float | None = None) -> dict[str, Any]:
    """A message to every place alerts go, now, whatever the quiet time:
    so the owner sees that they arrive. Says where it was sent."""
    now = time.time() if now is None else now
    conf = await _conf()
    if not conf["email"] and not conf["discord"]:
        raise AlertError("Alerts go nowhere yet: set an address or a Discord key first.",
                         409)
    when = dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%d %b %H:%M UTC")
    subject, body, chat = compose([f"{when} · Test: alerts reach this place."])
    subject = "BlessForge: a test alert"
    async with db.session() as s:
        if conf["email"]:
            try:
                await mail.queue(s, to=conf["email"], subject=subject, body=body,
                                 kind="alert")
            except mail.MailError as e:
                raise AlertError(f"The alert address: {e}") from e
        if conf["discord"]:
            box = await _row(s, OUTBOX_KEY)
            items = list((box.value or {}).get("items") or [])
            items.append({"text": chat.replace("BlessForge: 1 alert", subject),
                          "tries": 0, "next": now, "made": now})
            box.value = {"items": items[-KEPT_OUTBOX:]}
    mail.kick()
    pushed = await push(now) if conf["discord"] else {"posted": 0}
    return {"email": conf["email"], "discord": conf["discord"],
            "posted": pushed.get("posted", 0)}


async def round_(now: float | None = None) -> None:
    for step in (watch, collect, push):
        try:
            await step(now)
        except Exception as e:      # noqa: BLE001 -- the next round tries again
            log.warning("staff alerts: %s failed: %s", step.__name__, type(e).__name__)


async def run_forever() -> None:
    """Every minute, in the process that serves the private addresses."""
    while True:
        await asyncio.sleep(EVERY)
        await round_()
