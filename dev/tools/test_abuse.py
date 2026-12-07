"""Reports of abuse, holds, the owner's emergency access, and the dashboard's
"busy with nobody on" look (app/abuse.py, app/dashboard.py).

What has to hold:

  * anybody can report from the home page, with the "are you a person"
    check when it is set up, a few an hour from one network; a name and an
    address are needed except for child sexual abuse material, and the good
    faith statement always; the receipt holds nothing that was typed;
  * only the owner and admins read and decide reports; a decision can stop
    a sold server (a HOLD) that then cannot be started until it is lifted;
    the customer is mailed the statement of reasons, the reporter only the
    outcome; every step is in the customer's log;
  * emergency access is the owner's alone, with a fresh code and a reason
    the customer is mailed, full control of one server for an hour, used
    by the owner only and logged like any grant.

    python dev/tools/test_abuse.py
"""
import asyncio
import os
import sys
import time

import test_support as ts  # noqa: E402 -- sets the environment and a temp database
import _dbtest  # noqa: E402,F401 -- the same temp database; marks a database suite

import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import (abuse, access, allowances, auth, config, dashboard, db, engine,  # noqa: E402
                 fleetgroups, mail, pools, support, throttle, turnstile)
from app import main  # noqa: E402
from app.db.models import (AccessGrant, AuditEntry, Node, Notice, Server,  # noqa: E402
                           ServerStat, User)

check, out, PW, GB = ts.check, ts.out, ts.PW, ts.GB
MARK = "<script>zz-typed-by-a-stranger</script>"


async def refused(call, status=None):
    try:
        await call
    except abuse.AbuseError as e:
        return status is None or e.status == status
    return False


def form(**over):
    base = {"category": "illegal", "target": "play.example.org:25500",
            "body": f"There is something illegal on this server. {MARK}",
            "name": "Rita Reporter", "email": "rita@example.net", "good_faith": True}
    base.update(over)
    return base


async def main_():
    print(f"(database: {ts._dbtest.label()})")
    await ts._dbtest.fresh()
    fleetgroups.reset_for_tests()
    mail.transport = lambda to, subject, body: None
    async with db.session() as s:
        s.add(Node(id="n1", name="n1", fqdn="n1.test", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    agent = ts.FakeAgent()
    engine.configure("agent", drivers={"n1": ts.drive("n1", agent)})
    await pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                           must_change=False)
    await auth.create_user(username="adam", password=PW, role="admin", must_change=False)
    await auth.create_user(username="sue", password=PW, role="support", display="Sue",
                           must_change=False, staff=True)
    await auth.create_user(username="bill", password=PW, role="billing",
                           must_change=False, staff=True)
    ann, ben = await ts.customer("ann@example.org"), await ts.customer("ben@example.org")
    house = await engine.create_server(name="House-One", port=25510, memory_mb=2 * GB,
                                       node="n1", mc_version="1.21.1", loader="paper")
    sa = await ts.sold_server(ann, "Ann's world")
    sb = await ts.sold_server(ben, "Ben's world")
    ann = await auth.find_user(ann["username"])
    chief, adam = await auth.find_user("chief"), await auth.find_user("adam")
    sue, bill = await auth.find_user("sue"), await auth.find_user("bill")
    async with db.session() as s:
        port_a = (await s.get(Server, sa)).port

    # --- 1. a report ---------------------------------------------------------------------------
    check("a report needs a kind, a place, what is wrong, a name and an address, and the "
          "good faith statement",
          await refused(abuse.report(form(category="nope")))
          and await refused(abuse.report(form(target="")))
          and await refused(abuse.report(form(body="short")))
          and await refused(abuse.report(form(name="")))
          and await refused(abuse.report(form(email="")))
          and await refused(abuse.report(form(email="not an address")))
          and await refused(abuse.report(form(good_faith=False)))
          and await refused(abuse.report(form(good_faith="yes"))))
    nameless = await abuse.report(form(category="csam", name="", email=""))
    check("...except child sexual abuse material, which may be reported by nobody in "
          "particular", nameless["number"].startswith("R-"))
    r1 = await abuse.report(form(), ip="198.51.100.7")
    async with db.session() as s:
        row = (await s.execute(select(Notice).where(Notice.number == r1["number"]))
               ).scalar_one()
    check("it is kept as typed, new, with no server yet",
          row.state == "new" and MARK in row.body and row.server_id is None
          and row.reporter_email == "rita@example.net")
    sent = await ts.mails()
    receipt = [m for m in sent if m[3] == "report_received"]
    check("whoever reported it gets a receipt with its number and when, and nothing they "
          "typed (the address could be anybody's)",
          len(receipt) == 1 and receipt[0][0] == "rita@example.net"
          and r1["number"] in receipt[0][1] + receipt[0][2]
          and "zz-typed" not in receipt[0][1] + receipt[0][2]
          and "play.example.org" not in receipt[0][2], receipt)
    async with db.session() as s:
        alerts = (await s.execute(select(AuditEntry).where(
            AuditEntry.action == "abuse.alert"))).scalars().all()
    check("staff are alerted, at the support address",
          any(r1["number"] in a.detail and a.door == "support" for a in alerts))
    for i in range(3):
        await abuse.report(form(email="flood@example.net"), ip=f"203.0.113.{i + 1}")
    many = await abuse.report(form(email="flood@example.net"), ip="203.0.113.9")
    to_flood = [m for m in await ts.mails() if m[0] == "flood@example.net"]
    check("one address gets at most a few receipts an hour; the reports are kept anyway",
          len(to_flood) == 3 and many["number"].startswith("R-"), len(to_flood))
    for _ in range(abuse.REPORTS_NETWORK.free):
        await abuse.report(form(), ip="192.0.2.50")
    check("a network sends a few reports an hour, then waits",
          await refused(abuse.report(form(), ip="192.0.2.50"), 429)
          and (await abuse.report(form(), ip="192.0.2.51"))["number"])

    # --- 2. handling it -----------------------------------------------------------------------
    check("reports are the owner's and admins': support and billing staff are refused",
          await refused(abuse.reports(sue), 403) and await refused(abuse.reports(bill), 403)
          and await refused(abuse.one(sue, r1["number"]), 403)
          and (await abuse.reports(adam))["counts"]["new"] >= 1)
    found = await abuse.find(adam, f"play.example.org:{port_a}")
    by_name = await abuse.find(adam, "ann's")
    house_port = await abuse.find(adam, "25510")
    check("a sold server is found by its port (an address's last part) or its name; the "
          "house's own are not there",
          [x["id"] for x in found] == [sa] and [x["id"] for x in by_name] == [sa]
          and house_port == [] and found[0]["customer"] == "ann"
          and "ann@example.org" not in str(found), (found, house_port))
    check("a report is not linked to the house's server, nor to one that is not there",
          await refused(abuse.link(adam, r1["number"], house), 404)
          and await refused(abuse.link(adam, r1["number"], "nope"), 404))
    linked = await abuse.link(adam, r1["number"], sa)
    check("...and is linked to a sold one", linked["server"]["id"] == sa)
    check("a warning or a stop needs what it breaks and reasons of some length",
          await refused(abuse.decide(adam, r1["number"], decision="held", ground="",
                                     statement="A long enough statement of reasons."))
          and await refused(abuse.decide(adam, r1["number"], decision="held", ground="law",
                                         statement="too short"))
          and await refused(abuse.decide(adam, r1["number"], decision="maybe", ground="law",
                                         statement="A long enough statement of reasons.")))
    unlinked = await abuse.report(form(), ip="192.0.2.60")
    check("...and a server: an unlinked report can only be closed with nothing to do",
          await refused(abuse.decide(adam, unlinked["number"], decision="warned",
                                     ground="terms", statement="A long statement here."),
                        409))
    before = len(agent.calls)
    why = "It hosts a phishing page copying a bank's sign-in."
    held = await abuse.decide(adam, r1["number"], decision="held", ground="law",
                              statement=why)
    async with db.session() as s:
        srv = await s.get(Server, sa)
        held_at, held_why = srv.held_at, srv.held_why
    check("stopping it: the server is held, with why, and told to stop",
          held["state"] == "decided" and held["decision"] == "held"
          and held_at is not None and held_why == why
          and any(path.endswith("/power") and (j or {}).get("action") == "stop"
                  for _m, path, j in agent.calls[before:]),
          agent.calls[before:])
    check("a held server cannot be started: the start is refused, with what the customer "
          "is told",
          await allowances.suspended(sa)
          and "stopped by us" in (await allowances.held_why(sa)))
    sent = await ts.mails()
    to_ann = [m for m in sent if m[0] == "ann@example.org" and m[3] == "server_held"]
    to_rita = [m for m in sent if m[0] == "rita@example.net" and m[3] == "report_decided"]
    check("the customer is mailed the statement of reasons: what, why, the ground, no "
          "automated means, how to disagree",
          len(to_ann) == 1 and why in to_ann[0][2] and "the law" in to_ann[0][2]
          and "not by automated means" in to_ann[0][2] and "#/support/new" in to_ann[0][2],
          to_ann)
    check("whoever reported it is told it was acted on, and not the reasons or whose it is",
          len(to_rita) == 1 and "acted on" in to_rita[0][2] and why not in to_rita[0][2]
          and "Ann" not in to_rita[0][2], to_rita)
    lines = await ts.log_of(ann)
    check("it is in the customer's log", any(w.startswith("We stopped this server after a "
                                                          "report") for w in lines), lines)
    check("a decided report stays decided, and stays about its server",
          await refused(abuse.decide(adam, r1["number"], decision="no_action",
                                     statement="Changed my mind about this."), 409)
          and await refused(abuse.link(adam, r1["number"], sb), 409))
    nothing_ = await abuse.decide(chief, unlinked["number"], decision="no_action",
                                  statement="Nothing at that address breaks anything.")
    told = [m for m in await ts.mails() if m[3] == "report_decided"]
    check("nothing to do: the reporter is told so, and nothing is held",
          nothing_["decision"] == "no_action" and nothing_["ground"] == ""
          and "nothing was done" in told[-1][2])

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{ts.surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, door, cookie=None, body=None):
            heads = {"host": ts.HOSTS[door]}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads,
                                   json=body if method != "GET" else None)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {"text": r.text}

        main._open_state.update(open=True, at=time.monotonic())
        secrets_ = {}
        for who in ("chief", "adam", "sue", "bill"):
            setup = await access.begin_setup(who, PW)
            secrets_[who] = setup["secret"]
            await access.enable(who, access.code_at(setup["secret"], time.time()))
        c = {who: await sign_in(await auth.find_user(who), "support")
             for who in ("chief", "adam", "sue", "bill")}
        c_ann = await sign_in(ann, "console")

        async def new_code(who):
            async with db.session() as s:
                (await s.execute(select(User).where(User.username == who))
                 ).scalar_one().totp_last_step = None
            return access.code_at(secrets_[who], time.time())

        s1, mine = await call("GET", f"/api/console/servers/{sa}", "console", c_ann)
        st_start, b_start = await call("POST", f"/api/instances/{sa}/action/start_server",
                                       "console", c_ann)
        check("the customer's console says it is stopped by us, and why; a start is refused "
              "with it",
              s1 == 200 and mine["server"]["stopped_by_us"] is True
              and mine["server"]["stopped_why"] == why
              and st_start >= 400 and "stopped by us" in str(b_start), (st_start, b_start))

        s_over, b_over = await call("POST", f"/api/console/servers/{sa}/start-over",
                                    "console", c_ann, {"confirm": "Ann's world"})
        check("...and it cannot be started over: a new server in its place would not be "
              "stopped, and what was reported would be gone",
              s_over == 409 and "stopped by us" in str(b_over), (s_over, b_over))

        # The report form, over HTTP.
        g1, f1 = await call("GET", "/api/home/report", "home")
        p1, r_http = await call("POST", "/api/home/report", "home", None, form())
        p2, _b = await call("POST", "/api/home/report", "console", c_ann, form())
        check("the form is at the home address only, for anybody",
              g1 == 200 and "csam" in f1["nameless"] and f1["turnstile"] is None
              and p1 == 200 and r_http["number"].startswith("R-") and p2 == 404, (p1, p2))
        p3, _b = await call("POST", "/api/home/report", "home", None,
                            {**form(), "target": ["a", "list"]})
        check("a field that is not plain words is refused before anything reads it", p3 == 400)
        config.TURNSTILE_SITE_KEY, config.TURNSTILE_SECRET = "site-key", "secret"

        async def fake_verify(token, ip_):
            return token == "a-real-person"
        turnstile.verifier = fake_verify
        g2, f2 = await call("GET", "/api/home/report", "home")
        p4, b4 = await call("POST", "/api/home/report", "home", None, form())
        p5, _b = await call("POST", "/api/home/report", "home", None,
                            {**form(), "turnstile": "a-real-person"})
        check("with the 'are you a person' check set up, the form hands out its key and a "
              "report needs the check",
              f2["turnstile"] == "site-key" and p4 == 403 and b4.get("error") == "challenge"
              and p5 == 200, (p4, p5))
        config.TURNSTILE_SITE_KEY = config.TURNSTILE_SECRET = ""
        turnstile.verifier = None

        # The staff routes.
        q = {who: (await call("GET", "/api/support/reports", "support", c[who]))[0]
             for who in ("chief", "adam", "sue", "bill")}
        front = {who: (await call("GET", "/api/support", "support", c[who]))[1]
                 for who in ("adam", "sue")}
        check("at the support address the reports are the owner's and admins'; the front "
              "page says so",
              q == {"chief": 200, "adam": 200, "sue": 403, "bill": 403}
              and front["adam"]["reports"]["new"] >= 1 and front["sue"]["reports"] is None, q)
        for path in ("/api/support/reports", "/api/support/servers?find=1"):
            s_p, _b = await call("GET", path, "panel", await sign_in(adam, "panel"))
            s_c, _b = await call("GET", path, "console", c_ann)
            check(f"{path} is nowhere but the support address", s_p == 404 and s_c == 404)
        s_r, rel = await call("POST", f"/api/support/reports/{r1['number']}/release",
                              "support", c["sue"], {"statement": "The page is gone now."})
        check("support staff cannot lift a stop", s_r == 403)
        s_r, rel = await call("POST", f"/api/support/reports/{r1['number']}/release",
                              "support", c["adam"], {"statement": "The phishing page is gone."})
        async with db.session() as s:
            srv = await s.get(Server, sa)
        check("an admin lifts the stop: the server can be started, the customer is mailed and "
              "it is in their log",
              s_r == 200 and rel["released"] and srv.held_at is None and srv.held_why == ""
              and not await allowances.suspended(sa)
              and any(m[3] == "server_released" and m[0] == "ann@example.org"
                      for m in await ts.mails())
              and any(w.startswith("We lifted the stop") for w in await ts.log_of(ann)), rel)
        s_r2, _b = await call("POST", f"/api/support/reports/{r1['number']}/release",
                              "support", c["adam"], {"statement": "The phishing page is gone."})
        check("...once", s_r2 == 409)

        # Emergency access.
        reason = "A court order needs the server's logs today."
        e1, _b = await call("POST", "/api/support/emergency", "support", c["adam"],
                            {"server_id": sa, "reason": reason,
                             "code": await new_code("adam")})
        e2, _b = await call("POST", "/api/support/emergency", "support", c["chief"],
                            {"server_id": sa, "reason": reason, "code": "000000"})
        e3, _b = await call("POST", "/api/support/emergency", "support", c["chief"],
                            {"server_id": sa, "reason": "short", "code": await new_code("chief")})
        e4, _b = await call("POST", "/api/support/emergency", "support", c["chief"],
                            {"server_id": house, "reason": reason,
                             "code": await new_code("chief")})
        check("emergency access is the owner's, with a right code, a reason, and a sold server",
              e1 == 403 and e2 == 403 and e3 == 400 and e4 == 404, (e1, e2, e3, e4))
        check("...and abuse.py says so itself, whatever called it",
              await refused(abuse.emergency(adam, sa, reason), 403)
              and await refused(abuse.end_emergency(adam, sa), 403))
        e5, opened = await call("POST", "/api/support/emergency", "support", c["chief"],
                                {"server_id": sa, "reason": reason,
                                 "code": await new_code("chief")})
        async with db.session() as s:
            g = (await s.execute(select(AccessGrant).where(
                AccessGrant.emergency.is_(True), AccessGrant.ended_at.is_(None)))).scalar_one()
        check("the owner opens it: full control, for an hour, with no ticket",
              e5 == 200 and g.level == "full" and g.ticket_id is None and g.reason == reason
              and 3590 <= (db.epoch(g.expires_at) - db.epoch(g.created_at)) <= 3610, e5)
        to_ann = [m for m in await ts.mails() if m[3] == "emergency_access"]
        check("the customer is mailed why, at once, and where to read what is done",
              len(to_ann) == 1 and reason in to_ann[0][2] and "#/support/log" in to_ann[0][2])
        lines = await ts.log_of(ann)
        check("...and it is the first line of their log", "(the owner)" in str(
            (await support.my_log(ann))[0]["who"]) and reason in lines[0], lines[:2])
        st = {who: (await call("GET", f"/api/instances/{sa}/stats", "support", c[who]))[0]
              for who in ("chief", "adam", "sue")}
        check("it lets the owner in, and nobody else: not an admin, not support",
              st == {"chief": 200, "adam": 404, "sue": 404}, st)
        await call("POST", f"/api/instances/{sa}/command", "support", c["chief"],
                   {"command": "save-all"})
        check("what the owner does is written as theirs, under emergency access",
              any(x["who"].endswith("(emergency access)") and "save-all" in x["words"]
                  for x in await support.my_log(ann)))
        e6, ended = await call("POST", "/api/support/emergency/end", "support", c["adam"],
                               {"server_id": sa})
        e7, ended = await call("POST", "/api/support/emergency/end", "support", c["chief"],
                               {"server_id": sa})
        st_after, _b = await call("GET", f"/api/instances/{sa}/stats", "support", c["chief"])
        check("the owner ends it (an admin cannot), and the server is not there any more",
              e6 == 403 and e7 == 200 and ended["ended"] == 1 and st_after == 404,
              (e6, e7, st_after))
        check("...which the customer reads",
              (await ts.log_of(ann))[0] == "The owner's emergency access ended.")
        await abuse.emergency(chief, sa, reason)
        later = time.time() + abuse.EMERGENCY_MINUTES * 60 + 5
        check("an hour later it is over without anybody ending it",
              await support.acting_for(chief, sa, now=later) is None
              and await support.sweep(now=later) == 1
              and (await ts.log_of(ann))[0] == "The owner's emergency access ended.")

    # --- 3. the dashboard's look at a busy server with nobody on ---------------------------------
    now = time.time()

    async def readings(sid, cpu, online, n):
        async with db.session() as s:
            await s.execute(ServerStat.__table__.delete().where(ServerStat.server_id == sid))
            for i in range(n):
                s.add(ServerStat(server_id=sid, at=db.from_epoch(now - 60 * (i + 1)), res=1,
                                 samples=1, up=1, online=online(i), max_players=20,
                                 cpu=cpu(i), mem=GB * 1048576, mem_limit=4 * GB * 1048576))

    async def look(sid):
        got = await dashboard.servers(now=now, live={})
        return next(x["look"] for x in got["servers"] if x["id"] == sid)

    await readings(sa, lambda i: 96.0, lambda i: 0, 25)
    flagged = await look(sa)
    await readings(sa, lambda i: 96.0, lambda i: 1 if i == 12 else 0, 25)
    someone = await look(sa)
    await readings(sa, lambda i: 60.0, lambda i: 0, 25)
    quiet = await look(sa)
    await readings(sa, lambda i: 99.0, lambda i: 0, 10)
    short = await look(sa)
    check("the dashboard marks a server busy near its limit for half an hour with nobody "
          "on, and not one that had a player, was not that busy, or was not up long enough",
          any("nobody on" in w for w in flagged) and not any("nobody on" in w for w in someone)
          and not any("nobody on" in w for w in quiet)
          and not any("nobody on" in w for w in short), (flagged, someone, quiet, short))

    print(f"\n{sum(out)}/{len(out)} checks passed")
    return all(out)


if __name__ == "__main__":
    ok = asyncio.run(main_())
    sys.exit(0 if ok else 1)
