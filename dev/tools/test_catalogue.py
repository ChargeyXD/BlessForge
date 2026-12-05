#!/usr/bin/env python3
"""The catalogue: plans, prices that are never edited, coupons and the floor.

What must hold (app/catalogue.py has the rules):

  * a plan is edited and retired without a deploy, and what a storefront
    would show follows at once;
  * a price is never changed: a new amount is a NEW row, the old row is
    retired with its date and kept, and one price is on offer per plan,
    currency and term -- also when six changes race;
  * no discount brings a price below the floor: a coupon past it is refused
    when it is made, and the sum itself holds the floor, whatever the floor
    was when the coupon was made;
  * what a coupon is worth does not change once it exists;
  * room given by a plan has the plan's size and keeps the plan's limits as
    they were that day; a later edit to the plan does not reach it; and the
    server made in it is held to them, whatever a request says;
  * all of it is the owner's, at the config address, on an unlocked
    session: an admin, billing staff, support staff and a customer cannot
    change a price from any address ("support cannot change a price").

Offline. SQLite in a temp dir, or a real Postgres with TEST_DATABASE_URL:

    python dev/tools/test_catalogue.py
"""
import asyncio
import json
import os
import pathlib
import re
import sys
import time

HOSTS = {"home": "home.bf.test", "console": "console.bf.test", "panel": "panel.bf.test",
         "config": "config.bf.test", "dash": "dash.bf.test", "support": "support.bf.test"}
os.environ["BLESSFORGE_HOSTS"] = ",".join(f"{d}={h}" for d, h in HOSTS.items())
os.environ["BLESSFORGE_SERVE"] = "all"
os.environ["TRUSTED_PROXIES"] = ""
os.environ["ENGINE"] = "mock"
os.environ["GAME_PORT_RANGE"] = "25500-25520"
for name in ("MAIL_FROM", "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "CUSTOMER_SIGNUP",
             "TURNSTILE_SITE_KEY", "TURNSTILE_SECRET", "BLESSFORGE_LINK_SCHEME", "REDIS_URL"):
    os.environ.pop(name, None)

import _dbtest  # noqa: E402 -- a temp database; must come before `app`
import httpx  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import access, allowances, auth, catalogue, db, engine, pools, surfaces  # noqa: E402
from app import settings as st  # noqa: E402
from app import main  # noqa: E402
from app.db.models import (Allowance, AuditEntry, Coupon, Node, Plan, PlanPrice,  # noqa: E402
                           Server, User)
from app.engine.agent import AgentEngine  # noqa: E402
from app.engine.base import EngineError  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[2]
out = []
PW = "a fine long passphrase"
GB = 1024
# Made-up figures, to have something to do sums on. Not anybody's prices.
OAK = {"code": "oak-4", "name": "Oak", "ram_mb": 4 * GB, "disk_gb": 20}


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if not cond and extra else ""))


async def refused(coro):
    """(status, body, text) of what a call raises, else None."""
    try:
        await coro
    except catalogue.CatalogueError as e:
        return e.status, e.body, str(e)
    except (pools.PoolError, allowances.AllowanceError) as e:
        return e.status, e.body, str(e)
    except EngineError as e:
        return e.status, e.body if isinstance(e.body, dict) else {}, str(e)
    return None


class FakeAgent:
    """What a node's agent answers, and what it was asked."""

    def __init__(self, total_mb=32 * GB):
        self.total_mb, self.calls = total_mb, []

    async def call(self, method, path, *, timeout=60, **kw):
        self.calls.append((method, path, kw.get("json")))
        if path == "/v1/system":
            return {"ram_bytes": self.total_mb * 1048576, "memory_mode": "hard",
                    "pools": {"supported": True, "kernel": False, "kernel_why": "counts",
                              "active": []},
                    "sold_network": {"closed": True, "enforced": True, "why": "checked",
                                     "checked": 1.0, "outside": 0}}
        if path.startswith("/v1/sold-network"):
            return {"closed": True, "enforced": True, "why": "checked", "checked": 1.0,
                    "outside": 0}
        if path == "/v1/stats":
            return {"servers": {}}
        if path == "/v1/ports":
            return {"ports": []}
        return {}


def drive(node_id, agent):
    drv = AgentEngine.__new__(AgentEngine)
    drv.node_id, drv.url, drv.header = node_id, "http://fake", "Bearer x"
    drv._call = agent.call
    return drv


async def state():
    """Everything in the catalogue, as one comparable value."""
    async with db.session() as s:
        return json.dumps([
            [[p.id, p.code, p.name, p.ram_mb, p.cpu_pct, p.disk_gb, p.active, p.position]
             for p in (await s.execute(select(Plan).order_by(Plan.id))).scalars()],
            [[p.id, p.plan_id, p.currency, p.term, p.amount_minor, p.active,
              p.retired_at is None]
             for p in (await s.execute(select(PlanPrice).order_by(PlanPrice.id))).scalars()],
            [[c.id, c.code, c.kind, c.value, c.active, c.max_redemptions]
             for c in (await s.execute(select(Coupon).order_by(Coupon.id))).scalars()]])


async def price_rows(plan_id):
    async with db.session() as s:
        return (await s.execute(select(PlanPrice).where(PlanPrice.plan_id == plan_id)
                                .order_by(PlanPrice.id))).scalars().all()


async def main_():
    print(f"(database: {_dbtest.label()})")
    await _dbtest.fresh()
    now = time.time()
    owner = await auth.create_user(username="chief", password=PW, role="admin", owner=True,
                                   must_change=False)
    deputy = await auth.create_user(username="deputy", password=PW, role="admin",
                                    must_change=False)
    staff = {role: await auth.create_user(username=f"s-{role}", password=PW, role=role,
                                          staff=True, must_change=False)
             for role in sorted(auth.STAFF_ROLES)}
    async with db.session() as s:
        row = await auth.add_customer(s, email="ann@example.org", password=PW)
        await s.flush()
        handle = row.username
    ann = await auth.find_user(handle)

    # --- 1. plans -----------------------------------------------------------------------
    check("with nothing made, nothing is for sale",
          await catalogue.plans() == [] and await catalogue.offered() == [])
    bad = [await refused(catalogue.create_plan(b)) for b in (
        {**OAK, "code": "Oak 4"}, {**OAK, "code": "x"}, {**OAK, "code": "-oak"},
        {**OAK, "name": ""}, {**OAK, "name": "two\nlines"}, {**OAK, "ram_mb": 512},
        {**OAK, "ram_mb": "4096"}, {**OAK, "ram_mb": True}, {**OAK, "ram_mb": 4096.0},
        {**OAK, "ram_mb": 300 * GB}, {**OAK, "disk_gb": 0}, {**OAK, "cpu_pct": 5},
        {**OAK, "backup_slots": -1}, {**OAK, "active": "yes"}, {**OAK, "price": 5},
        {k: v for k, v in OAK.items() if k != "ram_mb"},
        {k: v for k, v in OAK.items() if k != "disk_gb"}, None, [], "oak")]
    check("a plan that is not one is refused: its code, its name, each size in its range, "
          "and no field of somebody's own",
          all(b and b[0] == 400 for b in bad), [b and b[0] for b in bad])
    oak = await catalogue.create_plan({**OAK, "blurb": "  For a few   friends. "})
    check("a plan is a size with a name; what was not said takes a plain default",
          oak["code"] == "oak-4" and oak["ram_mb"] == 4 * GB and oak["cpu_pct"] == 100
          and oak["backup_slots"] == 3 and oak["max_databases"] == 0 and oak["active"]
          and oak["blurb"] == "For a few friends." and oak["prices"] == []
          and oak["holders"] == 0, oak)
    r = await refused(catalogue.create_plan({**OAK, "name": "Another"}))
    check("two plans cannot have one code", r and r[0] == 409, r)
    check("a plan with no price is not for sale", await catalogue.offered() == [])
    before, oak = await catalogue.update_plan(oak["id"], {"name": "Oak", "cpu_pct": 200,
                                                          "position": 2})
    check("a plan is edited in place, and the edit says what it was before: only what "
          "changed",
          before == {"cpu_pct": 100, "position": 0} and oak["cpu_pct"] == 200, before)
    r1 = await refused(catalogue.update_plan(oak["id"], {"code": "elm-4"}))
    r2 = await refused(catalogue.update_plan(oak["id"], {}))
    r3 = await refused(catalogue.update_plan(987654, {"name": "x"}))
    r4 = await refused(catalogue.update_plan("oak-4", {"name": "x"}))
    r5 = await refused(catalogue.update_plan(oak["id"], {"holders": 9}))
    check("its code is not changed once it exists; nothing, nobody's plan and a made-up "
          "field are refused",
          [r and r[0] for r in (r1, r2, r3, r4, r5)] == [400, 400, 404, 404, 400],
          (r1, r2, r3, r4, r5))

    # --- 2. prices: never edited ---------------------------------------------------------
    bad = [await refused(catalogue.set_price(oak["id"], currency=c, term=t, amount_minor=a))
           for c, t, a in (("usd", "month", 49), ("usd", "month", 0), ("usd", "month", -500),
                           ("usd", "month", "500"), ("usd", "month", 5.0),
                           ("usd", "month", True), ("usd", "month", 10 ** 8),
                           ("usd", "week", 500), ("usd", None, 500), ("xxx", "month", 500),
                           ("isk", "month", 500), (None, "month", 500), ("jpy", "month", 49))]
    check("a price is a whole number of the smallest unit, not below what can be charged, "
          "in a currency and for a term BlessForge knows",
          all(b and b[0] == 400 for b in bad) and await price_rows(oak["id"]) == [],
          [b and b[0] for b in bad])
    r = await refused(catalogue.set_price(987654, currency="usd", term="month",
                                          amount_minor=500))
    check("no price for a plan that does not exist", r and r[0] == 404, r)
    first = await catalogue.set_price(oak["id"], currency=" USD ", term="month",
                                      amount_minor=800)
    rows = await price_rows(oak["id"])
    check("the first price of a plan is a row, on offer, replacing nothing",
          first["price"]["amount_minor"] == 800 and first["replaced"] is None
          and first["price"]["currency"] == "usd" and first["price"]["decimals"] == 2
          and len(rows) == 1 and rows[0].active and rows[0].retired_at is None, first)
    same = await catalogue.set_price(oak["id"], currency="usd", term="month", amount_minor=800)
    check("setting the price it already has changes nothing and writes nothing",
          same["price"] is None and same["replaced"] is None
          and len(await price_rows(oak["id"])) == 1)
    second = await catalogue.set_price(oak["id"], currency="usd", term="month",
                                       amount_minor=950)
    rows = await price_rows(oak["id"])
    check("a new amount is a NEW row; the old row is retired, dated and kept as it was",
          len(rows) == 2 and rows[0].id == first["price"]["id"]
          and int(rows[0].amount_minor) == 800 and not rows[0].active
          and rows[0].retired_at is not None and int(rows[1].amount_minor) == 950
          and rows[1].active and rows[1].retired_at is None
          and second["replaced"]["id"] == rows[0].id and second["price"]["id"] == rows[1].id,
          [(r.id, r.amount_minor, r.active) for r in rows])
    view = second["plan"]
    check("the plan shows one price on offer and the past one, with when it stopped",
          [p["amount_minor"] for p in view["prices"]] == [950]
          and [p["amount_minor"] for p in view["past_prices"]] == [800]
          and view["past_prices"][0]["retired"] and not view["past_prices"][0]["on_offer"],
          view)
    await catalogue.set_price(oak["id"], currency="usd", term="year", amount_minor=9500)
    await catalogue.set_price(oak["id"], currency="inr", term="month", amount_minor=70000)
    await catalogue.set_price(oak["id"], currency="jpy", term="month", amount_minor=1400)
    view = (await catalogue.plans())[0]
    check("each currency and each term has its own price, and the others are not touched",
          sorted((p["currency"], p["term"], p["amount_minor"], p["decimals"])
                 for p in view["prices"])
          == [("inr", "month", 70000, 2), ("jpy", "month", 1400, 0),
              ("usd", "month", 950, 2), ("usd", "year", 9500, 2)], view["prices"])
    amounts = [1000 + n for n in range(6)]
    got = await asyncio.gather(*(catalogue.set_price(
        oak["id"], currency="usd", term="month", amount_minor=a) for a in amounts),
        return_exceptions=True)
    rows = [r for r in await price_rows(oak["id"])
            if r.currency == "usd" and r.term == "month"]
    live = [r for r in rows if r.active and r.retired_at is None]
    check("six changes at once to one price: one is on offer afterwards, and every one "
          "that was ever on offer is kept",
          len(live) == 1 and int(live[0].amount_minor) in amounts
          and len(rows) == 2 + 6 and not [g for g in got if isinstance(g, Exception)],
          f"{len(live)} on offer of {len(rows)}; {got[:1]}")
    yearly = next(p for p in (await catalogue.plans())[0]["prices"] if p["term"] == "year")
    gone = await catalogue.retire_price(yearly["id"])
    r = await refused(catalogue.retire_price(yearly["id"]))
    r2 = await refused(catalogue.retire_price(987654))
    check("a price is taken off offer with nothing in its place: kept, and only once",
          gone["price"]["retired"] and not gone["price"]["on_offer"]
          and not [p for p in gone["plan"]["prices"] if p["term"] == "year"]
          and r and r[0] == 409 and r2 and r2[0] == 404, (r, r2))
    hits = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        for m in re.finditer(r"\.amount_minor\s*=[^=]", path.read_text(encoding="utf-8")):
            hits.append(path.relative_to(ROOT).as_posix())
    check("nowhere in the app is an existing price's amount assigned", hits == [], hits)

    # --- 3. what a storefront would show -----------------------------------------------
    shop = await catalogue.offered()
    check("a storefront gets plans on offer with their prices on offer, and nothing about "
          "past prices or who holds what",
          len(shop) == 1 and shop[0]["code"] == "oak-4"
          and {p["currency"] for p in shop[0]["prices"]} == {"usd", "inr", "jpy"}
          and not ({"holders", "past_prices", "id", "subscribers", "active", "position"}
                   & set(shop[0])) and "id" not in shop[0]["prices"][0], shop)
    elm = await catalogue.create_plan({"code": "elm-8", "name": "Elm", "ram_mb": 8 * GB,
                                       "disk_gb": 40, "cpu_pct": 300, "position": 1})
    await catalogue.set_price(elm["id"], currency="usd", term="month", amount_minor=2000)
    check("plans come in the order the owner gave them",
          [p["code"] for p in await catalogue.offered()] == ["elm-8", "oak-4"])
    await catalogue.update_plan(elm["id"], {"active": False})
    check("a plan taken off offer leaves the storefront at once, with no deploy; its "
          "prices stay",
          [p["code"] for p in await catalogue.offered()] == ["oak-4"]
          and len(await price_rows(elm["id"])) == 1)
    await catalogue.update_plan(elm["id"], {"active": True})

    # --- 4. the floor --------------------------------------------------------------------
    f = catalogue.floor_minor
    check("the floor is a share of the list price, rounded up to a whole unit",
          (f(1000, 50), f(999, 50), f(1, 50), f(1000, 0), f(1000, 100), f(333, 33))
          == (500, 500, 1, 0, 1000, 110))
    a = catalogue.after_discount
    table = [
        (a(1000, kind="percent", value=20, floor_pct=50), (800, 200, False)),
        (a(1000, kind="percent", value=50, floor_pct=50), (500, 500, False)),
        (a(1000, kind="percent", value=80, floor_pct=50), (500, 500, True)),
        (a(1000, kind="percent", value=100, floor_pct=0), (0, 1000, False)),
        (a(1000, kind="percent", value=100, floor_pct=100), (1000, 0, True)),
        (a(999, kind="percent", value=33, floor_pct=50), (670, 329, False)),
        (a(1000, kind="amount", value=300, floor_pct=50), (700, 300, False)),
        (a(1000, kind="amount", value=700, floor_pct=50), (500, 500, True)),
        (a(1000, kind="amount", value=5000, floor_pct=0), (0, 1000, False)),
        (a(1000, kind="percent", value=-5, floor_pct=50), (1000, 0, False)),
        (a(1000, kind="amount", value=-5, floor_pct=50), (1000, 0, False)),
        (a(1000, kind="percent", value=900, floor_pct=50), (500, 500, True)),
    ]
    check("a discount never brings a price below the floor, never below nothing, and "
          "never raises it; a percentage is rounded in the business's favour",
          all((got["pay_minor"], got["off_minor"], got["held_back"]) == want
              for got, want in table),
          [(g, w) for g, w in table if (g["pay_minor"], g["off_minor"], g["held_back"]) != w])
    worst = min(a(p, kind=k, value=v, floor_pct=fl)["pay_minor"] - f(p, fl)
                for p in (50, 99, 950, 1400, 70000) for fl in (0, 1, 33, 50, 99, 100)
                for k, v in (("percent", 1), ("percent", 50), ("percent", 100),
                             ("amount", 1), ("amount", 949), ("amount", 10 ** 7)))
    check("...for every price, floor and discount tried", worst >= 0, worst)

    # --- 5. coupons ------------------------------------------------------------------------
    FLOOR = 50
    mk = lambda body, floor=FLOOR: catalogue.create_coupon(body, floor_pct=floor, now=now)  # noqa: E731
    r = await refused(mk({"kind": "percent", "value": 60, "code": "TOOMUCH"}))
    check("a percentage past the floor is refused when the coupon is made, with the most "
          "that is allowed",
          r and r[0] == 409 and r[1].get("error") == "floor" and r[1].get("most_percent") == 50,
          r)
    half = await mk({"kind": "percent", "value": 50, "code": " half-off "})
    check("one exactly at the floor is made; its code is kept in capitals",
          half["code"] == "HALF-OFF" and half["value"] == 50 and half["state"] == "on"
          and half["redeemed"] == 0 and not half["held_back"], half)
    bad = [await refused(mk(b)) for b in (
        {"kind": "percent", "value": 0}, {"kind": "percent", "value": 101},
        {"kind": "percent", "value": "10"}, {"kind": "percent", "value": 10.0},
        {"kind": "percent", "value": True}, {"kind": "percent", "value": 10, "currency": "usd"},
        {"kind": "bogo", "value": 10}, {"value": 10},
        {"kind": "percent", "value": 10, "code": "a b"},
        {"kind": "percent", "value": 10, "code": "x"},
        {"kind": "percent", "value": 10, "code": ["A"]},
        {"kind": "percent", "value": 10, "max_redemptions": 0},
        {"kind": "percent", "value": 10, "max_redemptions": "5"},
        {"kind": "percent", "value": 10, "expires": now - 60},
        {"kind": "percent", "value": 10, "expires": now + 10 * 366 * 86400},
        {"kind": "percent", "value": 10, "expires": "tomorrow"},
        {"kind": "percent", "value": 10, "redeemed": 5},
        {"kind": "amount", "value": 100}, {"kind": "amount", "value": 100, "currency": "xxx"},
        {"kind": "amount", "value": 10, "currency": "usd"}, None, [])]
    check("a coupon that is not one is refused",
          all(b and b[0] == 400 for b in bad), [b and b[0] for b in bad])
    r = await refused(mk({"kind": "percent", "value": 10, "code": "half-OFF"}))
    check("two coupons cannot have one code, whatever the capitals", r and r[0] == 409, r)
    made_up = await mk({"kind": "percent", "value": 10})
    check("a coupon with no code given gets one nobody would guess",
          re.fullmatch(r"[A-HJ-NP-Z2-9]{10}", made_up["code"]) is not None
          and made_up["code"] != (await mk({"kind": "percent", "value": 10}))["code"],
          made_up["code"])
    r = await refused(mk({"kind": "amount", "value": 500, "currency": "eur"}))
    check("an amount off needs something on offer in its currency to come off",
          r and r[0] == 409 and r[1].get("error") == "no_price", r)
    # On offer in USD per month: oak at about 1000, elm at 2000. Half of elm is 1000.
    ok = await mk({"kind": "amount", "value": 900, "currency": "usd", "code": "NINE"})
    r = await refused(mk({"kind": "amount", "value": 1500, "currency": "usd"}))
    check("an amount off is made if at least one price can take all of it within the "
          "floor, and refused if the floor would hold it back on every price",
          ok["kind"] == "amount" and ok["currency"] == "usd" and ok["decimals"] == 2
          and r and r[0] == 409 and r[1].get("error") == "floor"
          and r[1].get("most_minor") == 1000, (ok, r))
    await catalogue.update_plan(elm["id"], {"active": False})
    r = await refused(mk({"kind": "amount", "value": 900, "currency": "usd"}))
    await catalogue.update_plan(elm["id"], {"active": True})
    check("...and a plan that is off offer does not count as a price it could come off",
          r and r[0] == 409 and r[1].get("error") == "floor", r)
    up = lambda cid, body: catalogue.update_coupon(cid, body, floor_pct=FLOOR, now=now)  # noqa: E731
    fixed = [await refused(up(half["id"], b)) for b in (
        {"value": 10}, {"kind": "amount"}, {"code": "OTHER"}, {"currency": "usd"},
        {"redeemed": 0}, {}, {"note": 5})]
    check("what a coupon is called and what it is worth do not change once it exists",
          all(b and b[0] == 400 for b in fixed)
          and (await catalogue.coupons(floor_pct=FLOOR, now=now))[-1]["value"] == 50, fixed)
    before, changed = await up(half["id"], {"note": " spring ", "max_redemptions": 3,
                                            "expires": now + 3600, "active": True})
    check("it can be limited, dated and annotated, and the change says what it was before",
          before == {"note": "", "max_redemptions": None, "expires": None}
          and changed["note"] == "spring" and changed["max_redemptions"] == 3
          and abs(changed["expires"] - (now + 3600)) < 1, (before, changed))
    states = {}
    async with db.session() as s:
        row = await s.get(Coupon, half["id"])
        states["on"] = catalogue.coupon_state(row, now)
        states["expired"] = catalogue.coupon_state(row, now + 3601)
        row.redeemed = 3
        states["used_up"] = catalogue.coupon_state(row, now)
        row.active = False
        states["off"] = catalogue.coupon_state(row, now)
        row.active = True
    check("a coupon is on, or says why not: expired, used up, switched off",
          states == {"on": "on", "expired": "expired", "used_up": "used_up", "off": "off"},
          states)
    r = await refused(up(half["id"], {"max_redemptions": 2}))
    check("its uses cannot be limited to fewer than it has already had",
          r and r[0] == 409, r)
    r = await refused(catalogue.delete_coupon(half["id"], floor_pct=FLOOR, now=now))
    gone = await catalogue.delete_coupon(made_up["id"], floor_pct=FLOOR, now=now)
    r2 = await refused(catalogue.delete_coupon(made_up["id"], floor_pct=FLOOR, now=now))
    check("a coupon nobody used is removed; a used one stays on the books and is switched "
          "off instead",
          r and r[0] == 409 and r[1].get("error") == "in_use" and gone["code"] == made_up["code"]
          and r2 and r2[0] == 404, (r, r2))
    as_made = {c["code"]: c for c in await catalogue.coupons(floor_pct=FLOOR, now=now)}
    raised = {c["code"]: c for c in await catalogue.coupons(floor_pct=70, now=now)}
    check("when the floor is raised later, a coupon made before says it is held back, and "
          "the sum holds the new floor",
          not as_made["HALF-OFF"]["held_back"] and raised["HALF-OFF"]["held_back"]
          and a(1000, kind="percent", value=50, floor_pct=70)["pay_minor"] == 700)
    # NINE takes 900 off. At the floor it was made under, elm (2000) takes all of it; at
    # 70 percent the most that comes off elm is 600, so every price holds some back.
    check("...and so does an amount off, once no price on offer can take all of it",
          not as_made["NINE"]["held_back"] and raised["NINE"]["held_back"]
          and not as_made["NINE"]["no_price"] and not raised["NINE"]["no_price"],
          (as_made["NINE"], raised["NINE"]))
    on_offer = [p for p in (await catalogue.plans())
                if p["active"] and any(x["currency"] == "usd" for x in p["prices"])]
    for p in on_offer:
        await catalogue.update_plan(p["id"], {"active": False})
    bare = {c["code"]: c for c in await catalogue.coupons(floor_pct=FLOOR, now=now)}
    for p in on_offer:
        await catalogue.update_plan(p["id"], {"active": True})
    check("an amount off with nothing left on offer in its currency says so, and a "
          "percentage is not touched by that",
          bare["NINE"]["no_price"] and not bare["NINE"]["held_back"]
          and not bare["HALF-OFF"]["no_price"] and len(on_offer) >= 2,
          (bare["NINE"], [p["code"] for p in on_offer]))

    # --- 6. room given by a plan ---------------------------------------------------------
    async with db.session() as s:
        s.add(Node(id="n1", name="n1", fqdn="n1.test", token_id="tid-n1",
                   token_encrypted="x", scheme="http", state="online"))
    agent = FakeAgent()
    engine.configure("agent", drivers={"n1": drive("n1", agent)})
    await pools.set_split("n1", total_mb=32 * GB, system_mb=3 * GB, headroom_mb=5 * GB,
                          house_mb=8 * GB)
    r1 = await refused(allowances.grant(customer_id=ann["id"], node_id="n1",
                                        memory_mb=4 * GB, plan_id=oak["id"]))
    r2 = await refused(allowances.grant(customer_id=ann["id"], node_id="n1", plan_id=987654))
    r3 = await refused(allowances.grant(customer_id=ann["id"], node_id="n1", plan_id="oak-4"))
    r4 = await refused(allowances.grant(customer_id=ann["id"], node_id="n1", plan_id=True))
    check("room is given by a size or by a plan, not both; and not by a plan that does "
          "not exist",
          [r and r[0] for r in (r1, r2, r3, r4)] == [400, 404, 404, 404], (r1, r2, r3, r4))
    room = await allowances.grant(customer_id=ann["id"], node_id="n1", plan_id=oak["id"],
                                  granted_by=owner)
    async with db.session() as s:
        row = await s.get(Allowance, room["id"])
        kept = dict(row.plan_limits or {})
        promised = await pools.promised(s, "n1")
    check("room given by a plan has the plan's size, holds it in the pool, and keeps what "
          "the plan said that day",
          room["memory_mb"] == 4 * GB and promised == 4 * GB and row.plan_id == oak["id"]
          and kept == {"code": "oak-4", "name": "Oak", "ram_mb": 4 * GB, "cpu_pct": 200,
                       "disk_gb": 20, "backup_slots": 3, "max_databases": 0}
          and room["plan"] == {"code": "oak-4", "name": "Oak"}, (room, kept))
    check("the plan counts who holds it",
          next(p for p in await catalogue.plans() if p["code"] == "oak-4")["holders"] == 1)
    await catalogue.update_plan(oak["id"], {"ram_mb": 6 * GB, "cpu_pct": 400, "name": "Oak+"})
    async with db.session() as s:
        row = await s.get(Allowance, room["id"])
        after = (int(row.memory_mb), dict(row.plan_limits))
        promised = await pools.promised(s, "n1")
    check("editing the plan afterwards does not reach room already given: same size, same "
          "limits, same promise in the pool",
          after == (4 * GB, kept) and promised == 4 * GB, after)
    mine = await allowances.of_customer(ann["id"])
    check("the customer sees which plan their room is, as it was called then, and "
          "nothing else about it",
          mine[0]["plan"] == {"code": "oak-4", "name": "Oak"}
          and "plan_limits" not in mine[0] and "node" not in mine[0], mine)
    sid = await engine.create_server(
        name="Ann's world", port=1, memory_mb=4 * GB, node="n1", kind="customer",
        limits={"cpu_pct": 6400, "disk_gb": 9999, "backup_slots": 99},
        allowance={"id": room["id"], "user_id": ann["id"]})
    async with db.session() as s:
        srv = await s.get(Server, sid)
        lim = dict(srv.limits or {})
    sent = next((j for m, p, j in agent.calls if m == "PUT" and p == f"/v1/servers/{sid}"), {})
    check("the server made in it is held to the plan's limits as they were that day, "
          "whatever the request asked for, and the machine is told so",
          lim.get("cpu_pct") == 200 and lim.get("disk_gb") == 20 and lim.get("backup_slots") == 3
          and lim.get("databases") == 0 and lim.get("memory_mb") == 4 * GB
          and (sent.get("limits") or {}).get("cpu_pct") == 200, (lim, sent))
    r = await refused(catalogue.delete_plan(oak["id"]))
    check("a plan somebody holds is not removed: it stays on the books",
          r and r[0] == 409 and r[1].get("error") == "in_use", r)
    await catalogue.update_plan(elm["id"], {"active": False})
    r = await refused(allowances.grant(customer_id=ann["id"], node_id="n1",
                                       plan_id=elm["id"]))
    check("a plan that is off offer is not given to anybody new", r and r[0] == 409, r)
    by_hand = await allowances.grant(customer_id=ann["id"], node_id="n1", memory_mb=2 * GB)
    async with db.session() as s:
        row = await s.get(Allowance, by_hand["id"])
        hand = (row.plan_id, row.plan_limits, allowances.server_limits(row))
    check("room sized by hand has no plan behind it and no limits of a plan's",
          hand == (None, None, {}) and by_hand["plan"] is None, hand)
    pine = await catalogue.create_plan({"code": "pine-2", "name": "Pine", "ram_mb": 2 * GB,
                                        "disk_gb": 10})
    await catalogue.set_price(pine["id"], currency="usd", term="month", amount_minor=500)
    gone = await catalogue.delete_plan(pine["id"])
    check("a plan nobody was ever given is removed, with its prices",
          gone["code"] == "pine-2" and await price_rows(pine["id"]) == []
          and "pine-2" not in [p["code"] for p in await catalogue.plans()])

    # --- 7. the routes: the owner's, at config, unlocked ---------------------------------
    setup = await access.begin_setup("chief", PW)
    secret = setup["secret"]
    await access.enable("chief", access.code_at(secret, time.time()))
    owner = await auth.find_user("chief")

    async def new_code():
        async with db.session() as s:
            (await s.execute(select(User).where(User.username == "chief"))
             ).scalar_one().totp_last_step = None
        return access.code_at(secret, time.time())

    transport = httpx.ASGITransport(app=main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as http:

        async def sign_in(user, door):
            token, _ = await auth.start_session(user, door=door)
            return f"{surfaces.cookie_name(door, False)}={token}"

        async def call(method, path, door, cookie=None, body=None):
            heads = {"host": HOSTS[door]}
            if cookie:
                heads["cookie"] = cookie
            r = await http.request(method, path, headers=heads, json=body)
            try:
                return r.status_code, r.json()
            except ValueError:
                return r.status_code, {}

        main._open_state.update(open=True, at=time.monotonic())
        usd = next(p for p in (await catalogue.plans()) if p["code"] == "oak-4")["prices"]
        usd = next(p for p in usd if p["currency"] == "usd")
        writes = (
            ("POST", "/api/config/plans", {"code": "ash-2", "name": "Ash", "ram_mb": 2 * GB,
                                           "disk_gb": 10}),
            ("PUT", f"/api/config/plans/{oak['id']}", {"name": "Free", "ram_mb": 64 * GB}),
            ("DELETE", f"/api/config/plans/{elm['id']}", None),
            ("PUT", f"/api/config/plans/{oak['id']}/prices",
             {"currency": "usd", "term": "month", "amount_minor": 50}),
            ("DELETE", f"/api/config/prices/{usd['id']}", None),
            ("POST", "/api/config/coupons", {"kind": "percent", "value": 50, "code": "FREEBIE"}),
            ("PUT", f"/api/config/coupons/{half['id']}", {"max_redemptions": 100000}),
            ("DELETE", f"/api/config/coupons/{ok['id']}", None),
            ("PUT", "/api/config/settings", {"changes": {"discount.floor_pct": 0}}))
        reads = (("GET", "/api/config/plans", None), ("GET", "/api/config/coupons", None))
        was = await state()
        floor_was = await st.get("discount.floor_pct")
        people = {"an admin who is not the owner": deputy, "a customer": ann,
                  **{f"{role} staff": user for role, user in staff.items()}}
        for who, user in people.items():
            seen = {}
            for door in HOSTS:
                cookie = (await sign_in(user, door)) if door != "home" else None
                for m, p, b in writes + reads:
                    seen[door, m, p] = (await call(m, p, door, cookie, b))[0]
            wrong = {k: v for k, v in seen.items()
                     if v != (401 if k[0] == "config" else 404)}
            check(f"{who} cannot read the catalogue or change a plan, a price, a coupon or "
                  "the floor, from any of the six addresses",
                  not wrong and await state() == was
                  and await st.get("discount.floor_pct") == floor_was, wrong)
        seen = [(await call(m, p, d, None, b))[0] for d in HOSTS for m, p, b in writes]
        check("nobody signed out can either",
              all(s in (401, 404) for s in seen) and seen.count(401) == len(writes)
              and await state() == was, seen)
        elsewhere = {d: await sign_in(owner, d) for d in ("panel", "dash", "support")}
        seen = [(await call(m, p, d, c, b))[0] for d, c in elsewhere.items()
                for m, p, b in writes + reads]
        check("the owner cannot from the panel, the dashboard or the support address: the "
              "catalogue is only at config",
              seen == [404] * len(seen) and await state() == was, seen)
        me = await sign_in(owner, "config")
        seen = [await call(m, p, "config", me, b) for m, p, b in writes]
        check("the owner at config, with the session still locked, changes nothing: every "
              "write asks for the unlock",
              all(s == 403 and b.get("error") == "locked" for s, b in seen)
              and await state() == was, [s for s, _ in seen])
        status, body = await call("GET", "/api/config/plans", "config", me)
        check("locked, the owner still reads the plans, the currencies and the terms",
              status == 200 and {p["code"] for p in body["plans"]} == {"oak-4", "elm-8"}
              and body["currencies"]["jpy"] == {"decimals": 0, "least_minor": 50}
              and body["terms"]["year"] == 12 and body["floor_pct"] == 50
              and body["unlock"]["unlocked"] is False, body)
        status, body = await call("POST", "/api/config/unlock", "config", me,
                                  {"code": await new_code()})
        check("a fresh code unlocks", status == 200, body)
        status, body = await call("PUT", f"/api/config/plans/{oak['id']}/prices", "config", me,
                                  {"currency": "usd", "term": "month", "amount_minor": 1200})
        rows = [r for r in await price_rows(oak["id"])
                if r.currency == "usd" and r.term == "month"]
        check("unlocked, the owner changes a price: a new row, the old one retired and kept",
              status == 200 and body["changed"] and body["price"]["amount_minor"] == 1200
              and body["replaced"]["id"] == usd["id"]
              and [int(r.amount_minor) for r in rows if r.active] == [1200]
              and len(rows) == 9 and int(rows[-2].amount_minor) == usd["amount_minor"], body)
        async with db.session() as s:
            last = (await s.execute(select(AuditEntry).where(
                AuditEntry.action == "config.prices").order_by(AuditEntry.id.desc())
            )).scalars().first()
        check("...on the record, at the config address, with the old amount and the new",
              last is not None and last.ok and last.door == "config" and last.actor == "chief"
              and last.before == {"price_id": usd["id"], "amount_minor": usd["amount_minor"]}
              and last.after["amount_minor"] == 1200 and "12.00 USD" in last.detail,
              last and (last.detail, last.before, last.after))
        status, body = await call("PUT", f"/api/config/plans/{oak['id']}/prices", "config", me,
                                  {"currency": "usd", "term": "month", "amount_minor": 1200})
        check("the same price again is not a change and not a new row",
              status == 200 and body["changed"] is False
              and len(await price_rows(oak["id"])) == len(rows) + 3, body)
        status, body = await call("POST", "/api/config/plans", "config", me,
                                  {"code": "ash-2", "name": "Ash", "ram_mb": 2 * GB,
                                   "disk_gb": 10})
        ash = body.get("plan", {})
        status2, body2 = await call("PUT", f"/api/config/plans/{ash.get('id')}", "config", me,
                                    {"blurb": "Small.", "active": False})
        status3, body3 = await call("DELETE", f"/api/config/plans/{ash.get('id')}", "config", me)
        check("the owner makes a plan, edits it and removes it again, by route",
              (status, status2, status3) == (200, 200, 200) and ash.get("code") == "ash-2"
              and body2["changed"] == ["active", "blurb"] and body3 == {"ok": True}
              and "ash-2" not in [p["code"] for p in await catalogue.plans()],
              (body, body2, body3))
        status, body = await call("DELETE", f"/api/config/plans/{oak['id']}", "config", me)
        check("...but not one somebody holds", status == 409 and body.get("error") == "in_use",
              body)
        status, body = await call("POST", "/api/config/coupons", "config", me,
                                  {"kind": "percent", "value": 60})
        check("a coupon past the floor is refused by the route too, and the refusal is "
              "on the record",
              status == 409 and body.get("error") == "floor" and body.get("most_percent") == 50,
              body)
        status, body = await call("PUT", "/api/config/settings", "config", me,
                                  {"changes": {"discount.floor_pct": 30}})
        status2, body2 = await call("POST", "/api/config/coupons", "config", me,
                                    {"kind": "percent", "value": 60, "note": "launch"})
        check("the floor is the owner's to move, and then the same coupon is made",
              status == 200 and status2 == 200 and body2["coupon"]["value"] == 60
              and body2["coupon"]["note"] == "launch", (body, body2))
        cid = body2["coupon"]["id"]
        status, body = await call("PUT", f"/api/config/coupons/{cid}", "config", me,
                                  {"active": False})
        status2, body2 = await call("PUT", f"/api/config/coupons/{cid}", "config", me,
                                    {"value": 90})
        status3, body3 = await call("GET", "/api/config/coupons", "config", me)
        listed = {c["code"]: c for c in body3.get("coupons", [])}
        check("a coupon is switched off by route; its worth is not changed by route",
              status == 200 and body["changed"] == ["active"] and status2 == 400
              and listed[body["coupon"]["code"]]["state"] == "off"
              and listed[body["coupon"]["code"]]["value"] == 60
              and body3["floor_pct"] == 30 and body3["most_percent"] == 70, (body, body2))
        check("the list says how each currency is written, and of every coupon whether "
              "the floor holds it back or it has no price to come off",
              body3["decimals"] == {code: places
                                    for code, (places, _) in catalogue.CURRENCIES.items()}
              and all(isinstance(c["held_back"], bool) and isinstance(c["no_price"], bool)
                      for c in body3["coupons"]) and len(body3["coupons"]) >= 2, body3)
        status, body = await call("DELETE", f"/api/config/coupons/{cid}", "config", me)
        status2, body2 = await call("DELETE", f"/api/config/coupons/{half['id']}", "config", me)
        check("an unused coupon is removed by route, a used one is not",
              status == 200 and status2 == 409, (body, body2))
        async with db.session() as s:
            logged = (await s.execute(select(AuditEntry).where(AuditEntry.action.in_(
                ("config.plans", "config.coupons"))).order_by(AuditEntry.id))).scalars().all()
        words = [(e.ok, e.detail) for e in logged]
        check("every change to a plan or a coupon is on the record, and so is each refusal",
              any(ok and d.startswith("made the plan ash-2") for ok, d in words)
              and any(ok and d == "changed the plan ash-2: active, blurb" for ok, d in words)
              and any(ok and d.startswith("removed the plan ash-2") for ok, d in words)
              and any(not ok and "refused" in d and "plan" in d for ok, d in words)
              and any(not ok and "make a coupon: refused" in d for ok, d in words)
              and any(ok and d.startswith("made the coupon") and "60% off" in d
                      for ok, d in words)
              and all(e.door == "config" and e.actor == "chief" for e in logged), words)

        # Room by a plan, by route: still a code of its own, unlocked or not.
        grant = {"customer_id": ann["id"], "node": "n1", "plan_id": oak["id"]}
        status, body = await call("POST", "/api/config/allowances", "config", me, grant)
        check("room is not given on the unlocked session alone: it needs its own code",
              status == 403 and body.get("error") != "locked", body)
        status, body = await call("POST", "/api/config/allowances", "config", me,
                                  {**grant, "code": await new_code()})
        given = body.get("allowance") or body
        check("with a code, room is given by the plan as it is today",
              status == 200 and given.get("memory_mb") == 6 * GB
              and given.get("plan") == {"code": "oak-4", "name": "Oak+"}, body)
        status, body = await call("POST", "/api/config/allowances", "config", me,
                                  {**grant, "memory_mb": 2 * GB, "code": await new_code()})
        check("a size and a plan together are refused", status == 400, body)
        status, body = await call("DELETE", "/api/config/unlock", "config", me)
        status2, body2 = await call("PUT", f"/api/config/plans/{oak['id']}/prices", "config",
                                    me, {"currency": "usd", "term": "month",
                                         "amount_minor": 100})
        check("locked again, a price is not changed",
              status == 200 and status2 == 403 and body2.get("error") == "locked")

    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed ({_dbtest.label()})")
    return passed == len(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main_()) else 1)
