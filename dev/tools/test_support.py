#!/usr/bin/env python3
"""Support: tickets, the conversation in each, and staff let into a
customer's server only while that customer says so (app/support.py).

What must hold:

  * a ticket is its customer's: another customer cannot read it, answer it
    or switch anything on it; it may be about one of the customer's own
    servers, and no other;
  * an internal note is staff's alone: the customer's side never shows one,
    not even as a count; a customer is mailed when staff answer, without the
    answer in the mail; a new ticket alerts staff;
  * a staff member reaches a sold server at the support address only under a
    live grant from its customer, for that server, on a ticket that is not
    closed; with only what the grant's level holds, whatever their role (an
    admin's "everything" included); billing staff never; the house's own
    servers never;
  * the grant ends when the customer switches it off, when the ticket
    closes, when it is replaced, or after 72 hours; a long-lived look (the
    console's socket or stream) ends with it;
  * everything staff do under a grant is in the customer's log, in words;
  * the support address's own routes are staff's, its server routes need a
    grant, and two-factor first.

    python dev/tools/test_support.py
"""
import asyncio
import os
import sys
import time

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
os.environ["GAME_PORT_RANGE"] = "25500-25520"
os.environ["MAIL_FROM"] = "Fox Hosting <hello@fox.example.org>"
os.environ["SMTP_HOST"] = "smtp.example.org"
os.environ.pop("REDIS_URL", None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402
from starlette.websockets import WebSocket  # noqa: E402

from app import (access, allowances, auth, db, engine, fleetgroups, mail,  # noqa: E402
                 policy, pools, support, surfaces, wall)
from app import main  # noqa: E402
from app.db.models import (AccessGrant, AuditEntry, OutboundMail, SupportLog,  # noqa: E402
                           Ticket, TicketMessage)
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402

out = []
PW = "a fine long passphrase"
GB = 1024


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


class FakeAgent:
    def __init__(self):
        self.calls, self.running = [], set()

    async def call(self, method, path, *, timeout=60, **kw):
        self.calls.append((method, path, kw.get("json")))
        if path == "/v1/system":
            return {"node": "n1", "ram_bytes": 32 * GB * 1048576, "memory_mode": "hard",
                    "kernel": "6.8.0", "pools": {"supported": True, "kernel": False,
                                                 "kernel_why": "counts", "active": [],
                                                 "running_mb": {}}}
        if path == "/v1/stats":
            return {"servers": {sid: {"running": True, "state": "running", "online": 1,
                                      "max": 20, "cpu": 3.0, "started": 1.0}
                                for sid in self.running}}
        if path == "/v1/ports":
            return {"ports": []}
        if path.endswith("/console"):
            return {"lines": ["[12:00:00] [Server thread/INFO]: Done (1.0s)!"], "seq": 1}
        if "/files" in path:
            return {"path": ".", "entries": [], "items": []}
        return {}


def drive(node_id, agent):
    drv = AgentEngine.__new__(AgentEngine)
    drv.node_id, drv.url, drv.header = node_id, "http://10.9.8.7:8443", "Bearer x"
    drv._call = agent.call
    return drv


async def customer(email):
    async with db.session() as s:
        row = await auth.add_customer(s, email=email, password=PW, display=email[:3])
        await s.flush()
        handle = row.username
    return await auth.find_user(handle)


async def sold_server(who, name, mb=4 * GB):
    room = await allowances.grant(customer_id=who["id"], node_id="n1", memory_mb=mb)
    sid = await engine.create_server(name=name, port=1, memory_mb=mb, node="n1",
                                     kind="customer", mc_version="1.21.1", loader="paper",
                                     allowance={"id": room["id"], "user_id": who["id"]})
    from app.db.models import Server
    async with db.session() as s:
        (await s.get(Server, sid)).status = "stopped"
    return sid


def socket_for(path, door, cookie):
    sent = []
    scope = {"type": "websocket", "path": path, "raw_path": path.encode(),
             "query_string": b"", "scheme": "ws", "subprotocols": [],
             "server": (HOSTS[door], 80), "client": ("203.0.113.9", 4000),
             "headers": [(b"host", HOSTS[door].encode()), (b"cookie", cookie.encode()),
                         (b"origin", f"http://{HOSTS[door]}".encode())]}

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)
    return WebSocket(scope, receive, send), sent


async def refused(call, status=None):
    try:
        await call
    except support.SupportError as e:
        return status is None or e.status == status
    return False


async def mails():
    async with db.session() as s:
        return [(m.to_addr, m.subject, m.body, m.kind) for m in (await s.execute(
            select(OutboundMail).order_by(OutboundMail.id))).scalars().all()]


async def log_of(user):
    return [x["words"] for x in await support.my_log(user)]


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    fleetgroups.reset_for_tests()
    mail.transport = lambda to, subject, body: None
    from app.db.models import Node
    async with db.session() as s:
        s.add(Node(id="n1", name="n1", fqdn="n1.test", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    agent = FakeAgent()
    engine.configure("agent", drivers={"n1": drive("n1", agent)})
    await pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    chief = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    adam = await auth.create_user(username="adam", password=PW, role="admin",
                                  must_change=False)
    sue = await auth.create_user(username="sue", password=PW, role="support",
                                 display="Sue", must_change=False, staff=True)
    bill = await auth.create_user(username="bill", password=PW, role="billing",
                                  must_change=False, staff=True)
    fred = await auth.create_user(username="fred", password=PW, role="operator",
                                  must_change=False)
    ann, ben = await customer("ann@example.org"), await customer("ben@example.org")
    house = await engine.create_server(name="House-One", port=25510, memory_mb=2 * GB,
                                       node="n1", mc_version="1.21.1", loader="paper")
    sa = await sold_server(ann, "Ann's world")
    sb = await sold_server(ben, "Ben's world")
    ann, ben = await auth.find_user(ann["username"]), await auth.find_user(ben["username"])

    # --- 1. the levels ----------------------------------------------------------------------
    check("each level is what the one below it is, and more: the console; then files; "
          "then power and players",
          support.LEVELS["console"] < support.LEVELS["files"] < support.LEVELS["full"]
          and support.LEVELS["console"] == {"server.view", "console.read",
                                            "console.command"}
          and support.LEVELS["full"] - support.LEVELS["files"]
          == {"server.power", "server.kill", "players.manage"})
    check("no level holds what a customer could not, nor memory, tuning, deleting, mods",
          all(level <= auth.CUSTOMER_PERMISSIONS for level in support.LEVELS.values())
          and not support.LEVELS["full"] & {"tune.apply", "server.delete", "server.create",
                                           "mods.manage", "backups.restore"})

    # --- 2. a customer's tickets ------------------------------------------------------------
    t1 = await support.open_ticket(ann, category="server", subject="It will not start",
                                   body="Hello,\nmy server stops at once.", server_id=sa)
    check("a customer opens a ticket about one of their servers: it is open, numbered, "
          "and says which server",
          t1["status"] == "open" and t1["server"] == {"id": sa, "name": "Ann's world"}
          and len(t1["number"]) == 11 and t1["number"].startswith("T-")
          and t1["messages"][0]["who"] == "customer"
          and t1["messages"][0]["body"] == "Hello,\nmy server stops at once.", t1)
    async with db.session() as s:
        alert = (await s.execute(select(AuditEntry).where(
            AuditEntry.action == "tickets.alert"))).scalars().all()
    check("...and staff are alerted, at the support address, with its subject",
          len(alert) == 1 and alert[0].door == "support" and t1["number"] in alert[0].detail
          and "It will not start" in alert[0].detail and "Ann's world" in alert[0].detail,
          [(a.door, a.detail) for a in alert])
    check("a ticket about somebody else's server is refused, as one that is not theirs",
          await refused(support.open_ticket(ann, category="server", subject="x", body="y",
                                            server_id=sb), 404)
          and await refused(support.open_ticket(ann, category="server", subject="x",
                                                body="y", server_id=house), 404))
    check("...and so are a category that is not one, an empty subject, a question too long",
          await refused(support.open_ticket(ann, category="ddos", subject="x", body="y"))
          and await refused(support.open_ticket(ann, category="other", subject=" ‮ ",
                                                body="y"))
          and await refused(support.open_ticket(ann, category="other", subject="x",
                                                body="y" * (support.BODY_MAX + 1))))
    check("staff and the house have no tickets of their own",
          await refused(support.open_ticket(sue, category="other", subject="x", body="y"),
                        403)
          and await refused(support.my_tickets(chief), 403))
    t2 = await support.open_ticket(ann, category="billing", subject="An invoice question",
                                   body="Which card?")
    check("a ticket need not be about a server", t2["server"] is None)
    check("another customer cannot read, answer, close or switch on one of Ann's",
          await refused(support.my_ticket(ben, t1["number"]), 404)
          and await refused(support.customer_reply(ben, t1["number"], "hi"), 404)
          and await refused(support.customer_close(ben, t1["number"]), 404)
          and await refused(support.switch(ben, t1["number"], "full"), 404)
          and [t["number"] for t in await support.my_tickets(ben)] == [])
    check("a number that is not one is 'no such ticket', not an error",
          await refused(support.my_ticket(ann, "T-0000-0000"), 404)
          and await refused(support.my_ticket(ann, "../etc"), 404))

    # --- 3. staff, the conversation, the mail -----------------------------------------------
    q = await support.queue(sue)
    check("the queue of those waiting on staff has both, and says whose, not their address",
          {t["number"] for t in q["tickets"]} == {t1["number"], t2["number"]}
          and all(t["customer"] == "ann" for t in q["tickets"])
          and "ann@example.org" not in str(q), q["tickets"][:1])
    await support.staff_reply(sue, t1["number"], "Checking the logs now. <b>bold</b>",
                              internal=True)
    seen = await support.my_ticket(ann, t1["number"])
    check("an internal note is not on the customer's side at all, not even as a count",
          len(seen["messages"]) == 1 and "Checking" not in str(seen)
          and seen["status"] == "open", seen["messages"])
    before = len(await mails())
    staff_view = await support.staff_reply(sue, t1["number"],
                                           "Could you <script>x</script> try again?")
    sent = (await mails())[before:]
    seen = await support.my_ticket(ann, t1["number"])
    check("staff answer: the customer reads it as written, from Sue, and it waits on them",
          seen["status"] == "answered" and seen["messages"][-1]["who"] == "staff"
          and seen["messages"][-1]["name"] == "Sue"
          and seen["messages"][-1]["body"] == "Could you <script>x</script> try again?"
          and "internal" not in seen["messages"][-1])
    check("...and is mailed that there is an answer, with the ticket's number and not the "
          "answer itself",
          len(sent) == 1 and sent[0][0] == "ann@example.org" and sent[0][3] == "ticket_reply"
          and t1["number"] in sent[0][1] and t1["number"] in sent[0][2]
          and "try again" not in sent[0][2] and "/#/support/" in sent[0][2], sent)
    check("...staff see the note and the answer, and who has the ticket now",
          [m.get("internal") for m in staff_view["messages"]] == [False, True, False]
          and staff_view["assignee"] == "Sue" and staff_view["customer"]["name"] == "ann"
          and "ann@example.org" not in str(staff_view), staff_view["messages"])
    await support.customer_reply(ann, t1["number"], "Tried, same thing.")
    check("the customer answers: it waits on staff again",
          (await support.my_ticket(ann, t1["number"]))["status"] == "open")
    check("billing staff answer tickets too; a friend of the house does not",
          (await support.staff_ticket(bill, t2["number"]))["number"] == t2["number"]
          and await refused(support.staff_ticket(fred, t2["number"]), 403)
          and await refused(support.queue(ann), 403))
    up = await support.staff_set(chief, t1["number"], priority="urgent", assignee=sue["id"])
    check("a ticket's priority and who has it are set by staff",
          up["priority"] == "urgent" and up["assignee"] == "Sue")
    check("...and only to somebody who answers tickets",
          await refused(support.staff_set(chief, t1["number"], assignee=fred["id"]))
          and await refused(support.staff_set(chief, t1["number"], assignee=ann["id"]))
          and await refused(support.staff_set(chief, t1["number"], priority="now")))

    # --- 4. the grant -------------------------------------------------------------------------
    nobody = [await support.acting_for(u, sa) for u in (chief, adam, sue, bill)]
    check("with no grant nobody is let in, the owner included",
          nobody == [None, None, None, None])
    asked = await support.ask_access(sue, t1["number"], "files")
    check("staff ask for access: a line in the conversation the customer reads, and the "
          "level asked for", asked["asked"] == "files"
          and "asks to be let into Ann's world" in
          (await support.my_ticket(ann, t1["number"]))["messages"][-1]["body"])
    check("billing staff cannot ask for access (they are never let in)",
          await refused(support.ask_access(bill, t1["number"], "console"), 403))
    check("access cannot be switched on for a ticket that is not about a server",
          await refused(support.switch(ann, t2["number"], "console"), 409))
    on = await support.switch(ann, t1["number"], "console")
    act = await support.acting_for(sue, sa)
    check("Ann switches on access to the console: Sue works under it, with the console's "
          "permissions and nothing more", on["grant"]["on"] and on["grant"]["level"] == "console"
          and act is not None and set(act["perms"]) == support.LEVELS["console"]
          and act["ticket"] == t1["number"] and act["customer_id"] == ann["id"]
          and on["asked"] == "", act)
    adam_act = await support.acting_for(adam, sa)
    as_adam = {**adam, "acting_under": adam_act}
    check("an admin under the same grant holds only what it holds, not an admin's everything",
          auth.effective_permissions(as_adam, sa) == support.LEVELS["console"]
          and not auth.may(as_adam, "files.read", sa) and not auth.may(as_adam, "server.power",
                                                                       sa))
    check("...and nothing on any other server, nor anything not about a server",
          auth.effective_permissions(as_adam, sb) == set()
          and auth.effective_permissions(as_adam, house) == set()
          and auth.effective_permissions(as_adam, None) == set()
          and not auth.in_scope(as_adam, house) and auth.in_scope(as_adam, sa))
    check("billing staff are never let in; a friend of the house and customers neither",
          await support.acting_for(bill, sa) is None
          and await support.acting_for(fred, sa) is None
          and await support.acting_for(ben, sa) is None
          and await support.acting_for(ann, sa) is None)
    check("Ann's grant opens Ann's server only",
          await support.acting_for(sue, sb) is None
          and await support.acting_for(sue, house) is None)
    check("the wall at the support address: the granted server, for a request carrying the "
          "grant, and nothing else",
          await wall.allows("support", {**sue, "acting_under": act}, sa)
          and not await wall.allows("support", {**sue, "acting_under": act}, sb)
          and not await wall.allows("support", {**sue, "acting_under": act}, house)
          and not await wall.allows("support", sue, sa)
          and not await wall.allows("support", {**sue, "acting_under": {**act, "server": sb}},
                                    sb))
    lines = await log_of(ann)
    check("the customer's log says they let support in, and how far", any(
        "You let support into Ann's world: its console" in w for w in lines), lines)
    await support.switch(ann, t1["number"], "files")
    async with db.session() as s:
        live = (await s.execute(select(AccessGrant).where(
            AccessGrant.ended_at.is_(None)))).scalars().all()
    check("switching on again replaces the grant: one live grant, at the new level",
          len(live) == 1 and live[0].level == "files"
          and set((await support.acting_for(sue, sa))["perms"]) == support.LEVELS["files"])
    off = await support.switch(ann, t1["number"], None)
    check("switched off: nobody is let in, and the log and the conversation say so",
          await support.acting_for(sue, sa) is None and off["grant"]["on"] is False
          and off["grant"]["ended_why"] == "switched off"
          and "You switched support's access off." in await log_of(ann)
          and off["messages"][-1]["body"] == "You switched support's access off.")
    later = time.time() + support.GRANT_HOURS * 3600 + 60
    await support.switch(ann, t1["number"], "full")
    check("a grant lasts 72 hours at most: after that it opens nothing",
          await support.acting_for(sue, sa) is not None
          and await support.acting_for(sue, sa, now=later) is None)
    ended = await support.sweep(now=later)
    check("...and the minute after, it is said to have ended in the customer's log",
          ended == 1 and any("its 72 hours were up" in w for w in await log_of(ann))
          and await support.sweep(now=later) == 0)
    await support.switch(ann, t1["number"], "full")
    check("full control: power and players too",
          set((await support.acting_for(sue, sa))["perms"]) == support.LEVELS["full"])

    cat = await customer("cat@example.org")
    was_new = support.NEW_TICKETS
    support.NEW_TICKETS = support.throttle.Limit("tickets.account.test", free=50, window=3600)
    try:
        extra = [await support.open_ticket(cat, category="other", subject=f"Question {i}",
                                           body="Hello?") for i in range(support.MAX_OPEN)]
        full = await refused(support.open_ticket(cat, category="other", subject="One more",
                                                 body="Hello?"), 409)
        await support.customer_close(cat, extra[0]["number"])
        room = (await support.open_ticket(cat, category="other", subject="One more",
                                          body="Hello?"))["status"] == "open"
    finally:
        support.NEW_TICKETS = was_new
    check("a customer has at most a few tickets open at once; closing one makes room",
          full and room)
    one_hour = [await refused(support.open_ticket(cat, category="other", subject=f"Q{i}",
                                                  body="Hello?"), 429) for i in range(6)]
    check("and opens only a few in an hour", one_hour[-1] and not one_hour[0], one_hour)
    was = support.MESSAGES
    support.MESSAGES = support.throttle.Limit("tickets.messages.test", free=2, window=600)
    try:
        for _ in range(2):
            await support.customer_reply(cat, extra[1]["number"], "Any news?")
        check("and writes only so many messages in a few minutes",
              await refused(support.customer_reply(cat, extra[1]["number"], "Any news?"), 429))
    finally:
        support.MESSAGES = was
    # Grants the code never makes, made by hand: whatever is in the table, a grant opens
    # a server only through an open ticket of that server's own customer, about it.
    stamp = time.time()

    async def by_hand(ticket_no, server_id, emergency=False):
        async with db.session() as s:
            tid = (await s.execute(select(Ticket.id).where(Ticket.number == ticket_no))
                   ).scalar_one() if ticket_no else None
            s.add(AccessGrant(ticket_id=tid, server_id=server_id, level="full",
                              granted_by=ann["id"], emergency=emergency,
                              reason="by hand" if emergency else "",
                              created_at=db.from_epoch(stamp),
                              expires_at=db.from_epoch(stamp + 3600)))

    async def clear():
        async with db.session() as s:
            for g in (await s.execute(select(AccessGrant).where(
                    AccessGrant.ended_at.is_(None)))).scalars().all():
                g.ended_at, g.ended_why = db.from_epoch(stamp), "test"

    await clear()
    t_ben = await support.open_ticket(ben, category="server", subject="Mine", body="Help",
                                      server_id=sb)
    t_closed = (await support.open_ticket(ben, category="other", subject="Done",
                                          body="Thanks"))["number"]
    await support.customer_close(ben, t_closed)
    async with db.session() as s:
        (await s.execute(select(Ticket).where(Ticket.number == t_closed))).scalar_one() \
            .server_id = sb
    await by_hand(t_ben["number"], sa)          # Ben's ticket, Ann's server
    other = await support.acting_for(sue, sa)
    await clear()
    await by_hand(t_ben["number"], sb)          # ...about Ben's server: the one real case
    real = await support.acting_for(sue, sb)
    await clear()
    await by_hand(t2["number"], sa)             # Ann's ticket that is about no server
    no_server = await support.acting_for(sue, sa)
    await clear()
    await by_hand(t_closed, sb)                 # Ben's closed ticket
    closed_ = await support.acting_for(sue, sb)
    await clear()
    t_odd = (await support.open_ticket(ben, category="server", subject="Odd", body="Hm",
                                       server_id=sb))["number"]
    async with db.session() as s:
        (await s.execute(select(Ticket).where(Ticket.number == t_odd))).scalar_one() \
            .server_id = sa                     # Ben's ticket, said to be about Ann's server
    await by_hand(t_odd, sa)
    not_hers = await support.acting_for(sue, sa)
    await clear()
    await by_hand(None, sa, emergency=True)     # an emergency grant: the owner's alone
    emergency_ = [await support.acting_for(u, sa) is not None for u in (chief, adam, sue)]
    await clear()
    check("a grant made by hand opens nothing unless it is through an open ticket of that "
          "server's customer about that server; an emergency one, for the owner only",
          other is None and real is not None and no_server is None and closed_ is None
          and not_hers is None and emergency_ == [True, False, False],
          (other, real is not None, no_server, closed_, not_hers, emergency_))
    await support.switch(ann, t1["number"], "full")

    # --- 5. over HTTP ---------------------------------------------------------------------------
    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, door, cookie=None, body=None):
            heads = {"host": HOSTS[door]}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads,
                                   json=body if method != "GET" else None)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {"text": r.text}

        main._open_state.update(open=True, at=time.monotonic())
        nofactor = await sign_in(await auth.find_user("sue"), "support")
        s_, b_ = await call("GET", "/api/support", "support", nofactor)
        st_, _b = await call("GET", f"/api/instances/{sa}/stats", "support", nofactor)
        sock, sent_ = socket_for(f"/api/instances/{sa}/console/ws", "support", nofactor)
        check("staff without two-factor see nothing at the support address, the server under "
              "a grant and its console's socket included", s_ == 403
              and b_.get("error") == "two_factor_required" and st_ == 403
              and await main._socket_user(sock, sa) is None
              and sent_ and sent_[-1].get("code") == 4403, (s_, st_, sent_[-1:]))
        for who in ("chief", "adam", "sue", "bill"):
            setup = await access.begin_setup(who, PW)
            await access.enable(who, access.code_at(setup["secret"], time.time()))
        c = {who: await sign_in(await auth.find_user(who), "support")
             for who in ("chief", "adam", "sue", "bill")}
        c_ann, c_ben = await sign_in(ann, "console"), await sign_in(ben, "console")
        c_fred = await sign_in(fred, "panel")
        c_chief_panel = await sign_in(await auth.find_user("chief"), "panel")

        # Every route the app has that names a server in its path.
        server_routes = sorted({
            (m, r.path) for r in main.app.routes
            if getattr(r, "path", "").startswith("/api/instances/{")
            for m in (getattr(r, "methods", None) or {"GET"}) - {"HEAD", "OPTIONS"}})

        def concrete(path, sid):
            first = path.index("}")
            path = "/api/instances/" + sid + path[first + 1:]
            while "{" in path:
                i = path.index("{")
                path = path[:i] + "x" + path[path.index("}", i) + 1:]
            return path

        at_support = {(m, p) for m, p in server_routes
                      if surfaces.SUPPORT in policy.doors_of(m, concrete(p, "s"))}
        check("the support address has the console's server routes, files, settings and "
              "players, and the server's card: nothing else that names a server",
              {p for _m, p in at_support} == {
                  "/api/instances/{server_id}/" + tail for tail in (
                      "action/{action}", "stats", "console", "console/socket",
                      "console/stream", "console/ws", "logs", "command", "files",
                      "files/read", "files/download", "files/transfer", "files/search",
                      "files/usage", "files/write", "files/create", "files/delete",
                      "files/rename", "files/extract", "files/upload",
                      # The console's upload, moving and packing files: the same
                      # file writes, under the same grant.
                      "files/upload-stream", "files/move", "files/compress", "configs",
                      "configs/read", "configs/write", "properties", "players",
                      "players/action", "players/bulk", "players/note",
                      "players/whitelist-mode", "support")}, sorted(at_support))

        async def sweep(cookie, sid):
            got = {}
            for method, path in server_routes:
                if (method, path) == ("GET", "/api/instances/{server_id}/console/stream"):
                    continue            # a stream: asked on its own below
                got[method, path] = (await call(method, concrete(path, sid), "support", cookie,
                                                None if method == "GET" else {}))[0]
            return got

        await support.switch(ann, t1["number"], None)
        got = await sweep(c["sue"], sa)
        check("with no grant, every server route at the support address is 'not found' for "
              "Ann's server", set(got.values()) == {404}, {k: v for k, v in got.items()
                                                          if v != 404})
        got = await sweep(c["chief"], house)
        check("...and for the house's own server, whoever asks, the owner included",
              set(got.values()) == {404})
        await support.switch(ann, t1["number"], "console")
        got = await sweep(c["sue"], sa)
        opened = {k for k, v in got.items() if v not in (403, 404)}
        check("under a console grant: the console's routes answer (and the list of players, "
              "a look); the rest of the support address's routes are refused for the grant; "
              "the others are not there",
              {p for _m, p in opened} == {"/api/instances/{server_id}/" + t for t in (
                  "stats", "console", "console/socket", "logs", "command", "support",
                  "players")}
              and all(got[k] == 403 for k in at_support - opened
                      if k[1] != "/api/instances/{server_id}/console/stream"
                      and k[1] != "/api/instances/{server_id}/console/ws")
              and all(got[k] == 404 for k in got if k not in at_support),
              sorted((k[1].split("}")[-1], v) for k, v in got.items() if k in at_support))
        got_b = await sweep(c["sue"], sb)
        check("...and Ben's server, with Ann's grant on, is still not there",
              set(got_b.values()) == {404})
        got = {who: (await call("GET", f"/api/instances/{sa}/stats", "support", c[who]))[0]
               for who in ("chief", "adam", "sue", "bill")}
        check("billing staff are not let in under it; the owner, an admin and support are",
              got == {"chief": 200, "adam": 200, "sue": 200, "bill": 404}, got)
        st_p, _b = await call("GET", f"/api/instances/{sa}/stats", "panel", c_chief_panel)
        check("at the panel Ann's server is still not there, grant or no grant", st_p == 404)
        before = len(agent.calls)
        s_, _b = await call("POST", f"/api/instances/{sa}/command", "support", c["sue"],
                            {"command": "say hello from support"})
        s2, _b = await call("POST", f"/api/instances/{sa}/action/start", "support", c["sue"],
                            {})
        check("a command goes to the server; a start is refused (the console's level has no "
              "power)", s_ == 200 and s2 == 403 and any(
                  "command" in path for _m, path, _j in agent.calls[before:]), (s_, s2))
        lines = await log_of(ann)
        check("the command is in Ann's log, word for word, with who sent it",
              any("Sent the command: say hello from support." == w for w in lines)
              and any(x["who"] == "Sue" for x in await support.my_log(ann)), lines[:5])
        for _ in range(3):
            await call("GET", f"/api/instances/{sa}/console", "support", c["sue"])
            await call("GET", f"/api/instances/{sa}/stats", "support", c["sue"])
        lines = await log_of(ann)
        check("looking at the console is written once, not once a poll; the numbers not at all",
              lines.count("Read the console.") == 1 and not any("stats" in w for w in lines),
              lines[:6])
        card_s, card = await call("GET", f"/api/instances/{sa}/support", "support", c["sue"])
        check("the server's card: whose, which ticket, how far, until when",
              card_s == 200 and card["customer"] == "ann" and card["level"] == "console"
              and card["ticket"]["number"] == t1["number"] and card["until"] > time.time()
              and "ann@example.org" not in str(card), card)
        sock, sent_ = socket_for(f"/api/instances/{sa}/console/ws", "support", c["sue"])
        opened_ws = await main._socket_user(sock, sa)
        check("the console's socket opens under the grant, carrying it",
              opened_ws is not None and opened_ws["acting_under"]["server"] == sa, sent_)
        sock, sent_ = socket_for(f"/api/instances/{sb}/console/ws", "support", c["sue"])
        check("...and not for a server with no grant",
              await main._socket_user(sock, sb) is None and sent_[-1].get("code") == 4404)
        check("a socket's look ends with the grant: 'still' says no once it is switched off",
              await support.still(await auth.find_user("sue"), sa, "console.read"))
        await support.switch(ann, t1["number"], None)
        check("...", not await support.still(await auth.find_user("sue"), sa, "console.read"))
        await support.switch(ann, t1["number"], "files")
        st_f, _b = await call("GET", f"/api/instances/{sa}/files?path=plugins", "support",
                              c["sue"])
        st_w, _b = await call("POST", f"/api/instances/{sa}/files/delete", "support",
                              c["sue"], {"paths": ["plugins/Old.jar"]})
        lines = await log_of(ann)
        check("under a files grant, files open, and what was done to which file is in the log",
              st_f == 200 and st_w not in (403, 404)
              and "Looked at the files in plugins." in lines
              and (st_w >= 400 or "Deleted plugins/Old.jar." in lines), (st_f, st_w, lines[:4]))

        await support.switch(ann, t1["number"], "full")
        st_sw, _b = await call("POST", f"/api/instances/{sa}/action/switch_server", "support",
                               c["sue"], {})
        st_go, _b = await call("POST", f"/api/instances/{sa}/action/stop_server", "support",
                               c["sue"], {})
        lines = await log_of(ann)
        check("under full control: power, in words in Ann's log; 'switch' (it stops whichever "
              "server holds the port) is not there at the support address",
              st_sw == 400 and st_go == 200 and "Stopped the server." in lines,
              (st_sw, st_go, lines[:3]))

        check("a folder named as '.' or not at all is the server's top folder in the words",
              support.words_for("GET", "/files", {"path": "."})[0]
              == "looked at the files in the top folder"
              and support.words_for("POST", "/files/upload", {})[0]
              == "uploaded a file to the top folder")

        # The support address's own routes.
        s1, q1 = await call("GET", "/api/support/tickets", "support", c["bill"])
        s2, q2 = await call("GET", f"/api/support/tickets/{t1['number']}", "support", c["sue"])
        s3, _b = await call("GET", "/api/support/tickets", "support", c_ann)
        s4, _b = await call("GET", "/api/support/tickets", "console", c_ann)
        s5, _b = await call("GET", "/api/support/tickets", "panel", c_fred)
        check("the queue and a ticket are staff's at the support address; a customer's and a "
              "friend's sessions are no good there, and the routes are nowhere else",
              s1 == 200 and s2 == 200 and q2["number"] == t1["number"] and s3 == 401
              and s4 == 404 and s5 == 404, (s1, s2, s3, s4, s5))
        s1, _b = await call("POST", f"/api/support/tickets/{t1['number']}/reply", "support",
                            c["sue"], {"body": ["a", "list"]})
        s2, made = await call("POST", "/api/console/tickets", "console", c_ann,
                              {"category": "account", "subject": "Two-factor",
                               "body": "How do I turn it on?"})
        s3, _b = await call("GET", f"/api/console/tickets/{made.get('number')}", "console",
                            c_ben)
        s4, _b = await call("POST", f"/api/console/tickets/{made.get('number')}/access",
                            "console", c_ann, {"level": "full"})
        s5, _b = await call("GET", f"/api/console/tickets/{made.get('number')}", "support",
                            c["sue"])
        check("over HTTP: words that are not words are refused; a customer opens a ticket; "
              "another customer cannot see it; access needs a server; console routes are "
              "not at the support address", s1 == 400 and s2 == 200 and s3 == 404
              and s4 == 409 and s5 == 404, (s1, s2, s3, s4, s5))
        s1, lg = await call("GET", "/api/console/support-log", "console", c_ann)
        s2, lg_b = await call("GET", "/api/console/support-log", "console", c_ben)
        check("each customer reads their own log of what support did, and no one else's",
              s1 == 200 and any("say hello from support" in x["words"] for x in lg["lines"])
              and s2 == 200 and lg_b["lines"] == [], (s1, s2))
        s1, closed = await call("POST", f"/api/console/tickets/{t1['number']}/close",
                                "console", c_ann)
        st_after, _b = await call("GET", f"/api/instances/{sa}/stats", "support", c["sue"])
        check("closing the ticket ends the grant at once: the server is not there any more",
              s1 == 200 and closed["status"] == "closed" and st_after == 404
              and closed["grant"]["ended_why"] == "closed", (s1, st_after))
        check("...and a closed ticket cannot be answered or switched on",
              await refused(support.customer_reply(ann, t1["number"], "more"), 409)
              and await refused(support.switch(ann, t1["number"], "full"), 409)
              and await refused(support.staff_reply(sue, t1["number"], "more"), 409))

    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    ok = asyncio.run(main_())
    sys.exit(0 if ok else 1)
