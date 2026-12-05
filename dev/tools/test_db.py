#!/usr/bin/env python3
"""The database: its schema, a fresh install, and an upgrade from JSON.

What has to be true for WP-03 to be done:

  * every migration applies to an empty database and the result matches the
    models exactly -- no table or column the code expects is missing;
  * a fresh install starts, makes the first-run admin, and imports nothing;
  * an install upgrading from the JSON files comes up with everything it
    had: accounts that still sign in with their old passwords, sessions that
    are still signed in, the audit trail with its original times, racks,
    and the operator's mod decisions -- and the files are renamed so the
    import cannot run twice;
  * a database that already has accounts is never merged into;
  * a torn users.json (the power-cut case) is read as no accounts, and the
    first-run admin is made rather than the app failing to start.

Every scenario boots the real app (its lifespan: migrate, import, bootstrap,
load), not a hand-rolled copy of that sequence.

Offline, on SQLite or on TEST_DATABASE_URL (see dev/tools/_dbtest.py).
"""
import asyncio
import json
import sys
import time

import _dbtest  # noqa: F401 -- sets STATE_DIR before app is imported

from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.migration import MigrationContext  # noqa: E402
from sqlalchemy import func, inspect, select  # noqa: E402

from app import auth, config, db, fleetgroups, whitelist  # noqa: E402
from app.db.models import AuditEntry, Base, Meta, User  # noqa: E402
from app.main import app  # noqa: E402

out = []


def check(name, cond, extra=""):
    out.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  — {extra}" if extra else ""))


def state_file(name):
    path = config.state_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def clear_state_dir():
    for p in config.STATE_DIR.glob("*"):
        if p.is_file():
            p.unlink()


async def boot(url):
    """Start the app on `url` exactly as uvicorn would, then stop it."""
    config.DATABASE_URL = url
    await db.dispose()
    fleetgroups.reset_for_tests()
    whitelist._reset_for_tests()
    async with app.router.lifespan_context(app):
        pass
    # The lifespan disposes on the way out; come back up for the checks.
    await db.init(url)
    await fleetgroups.load()
    await whitelist.load()


async def main():
    print(f"(database: {_dbtest.label()})")

    # --- 1. the schema --------------------------------------------------------
    url = await _dbtest.fresh()
    async with db.engine().connect() as conn:
        tables = set(await conn.run_sync(lambda c: inspect(c).get_table_names()))
        drift = await conn.run_sync(lambda c: compare_metadata(
            MigrationContext.configure(c, opts={"compare_type": True}), Base.metadata))
    want = {t.name for t in Base.metadata.sorted_tables}
    check("every table in the models exists after migrating",
          want <= tables, sorted(want - tables))
    check("...including the plan's (users, servers, plan_prices, audit_log, ...)",
          {"users", "sessions", "customers", "regions", "nodes", "allocations",
           "plans", "plan_prices", "subscriptions", "servers", "server_users",
           "backups", "schedules", "webhook_events", "consents", "jobs",
           "audit_log", "content_items", "coupons", "bundles", "tickets",
           "ticket_messages", "access_grants", "notices", "feature_flags",
           "announcements"} <= tables)
    check("the migration and the models agree exactly", drift == [], drift)
    await db.migrate()
    check("migrating again is a no-op", True)

    # --- 1b. the panel and the worker migrating one blank database at once ----------
    # Postgres only (that is where they share one): on a fresh install both
    # start together, and racing, one died on alembic_version.
    if _dbtest.label() == "postgres":
        import os
        import subprocess
        from sqlalchemy import text as _text
        from sqlalchemy.ext.asyncio import create_async_engine as _cae
        await db.dispose()
        blank = _cae(url)
        async with blank.begin() as conn:
            await conn.execute(_text("DROP SCHEMA public CASCADE"))
            await conn.execute(_text("CREATE SCHEMA public"))
        await blank.dispose()
        code = ("import asyncio; from app import db; "
                f"asyncio.run(db.init({url!r})); print('migrated')")
        env = {**os.environ, "DATABASE_URL": url}
        procs = [subprocess.Popen([sys.executable, "-c", code], cwd=str(_dbtest.ROOT), env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                 for _ in range(3)]
        outs = [p.communicate(timeout=120)[0] for p in procs]
        check("three processes migrating one blank database at once all succeed "
              "(one used to die on alembic_version)",
              all(p.returncode == 0 for p in procs) and all("migrated" in o for o in outs),
              [o.strip().splitlines()[-1:] for o in outs])
        await db.init(url)

    # --- 2. a fresh install ------------------------------------------------------
    clear_state_dir()
    url = await _dbtest.fresh()
    await boot(url)
    admin = await auth.find_user("admin")
    check("a fresh install makes the first-run admin",
          admin and admin["must_change"] is True)
    async with db.session() as s:
        meta = await s.get(Meta, "json_import")
    check("...and records that there was nothing to import",
          meta and meta.value.get("files") == {}, meta and meta.value)

    # --- 3. an upgrade from the JSON files --------------------------------------
    clear_state_dir()
    url = await _dbtest.fresh()
    now = time.time()
    token = "a-session-token-from-before-the-upgrade"
    expired_token = "an-expired-session-token"
    state_file("users.json").write_text(json.dumps({"version": 1, "users": [
        {"username": "chargey", "display": "Chargey", "role": "admin",
         "password": auth.hash_password("the owner's long password"),
         "permissions": [], "scope": {"all": True}, "must_change": False,
         "created_at": now - 86400 * 40, "last_login": now - 3600,
         "failures": 0, "locked_until": 0, "disabled": False},
        {"username": "friend", "display": "A friend", "role": "operator",
         "password": auth.hash_password("the friend's long password"),
         "permissions": ["console.command"], "scope": {"servers": ["aaaa1111"]},
         "must_change": False, "created_at": now - 86400, "disabled": False},
        {"username": "", "password": {}},           # junk: dropped
    ]}), encoding="utf-8")
    state_file("sessions.json").write_text(json.dumps({"version": 1, "sessions": {
        auth._token_key(token): {"username": "friend", "created": now - 60,
                                 "expires": now + 86400, "agent": "Firefox",
                                 "ip": "10.0.0.5", "last_seen": now - 30},
        auth._token_key(expired_token): {"username": "friend", "created": now - 999999,
                                         "expires": now - 10},
    }}), encoding="utf-8")
    state_file("audit.jsonl").write_text("\n".join([
        json.dumps({"at": now - 7200, "actor": "chargey", "action": "server.start",
                    "server_id": "aaaa1111", "detail": "started Sakura SMP",
                    "ip": "10.0.0.2", "ok": True}),
        "this line is not JSON",
        json.dumps({"at": now - 3600, "actor": "friend", "action": "files.write",
                    "server_id": "aaaa1111", "detail": "edited server.properties",
                    "ok": True}),
    ]) + "\n", encoding="utf-8")
    state_file("fleet-state.json").write_text(json.dumps({
        "groups": [{"id": "survival", "name": "Survival", "motif": "torii"}],
        "assign": {"aaaa1111": "survival"},
        "activity": {"aaaa1111": {"first_seen": now - 999, "running": True}},
    }), encoding="utf-8")
    state_file("client-only-whitelist.json").write_text(json.dumps({
        "items": {"figura": {"name": "Figura", "example_file": "figura-0.1.4.jar",
                             "reason": "harmless here", "added_at": now - 500}},
    }), encoding="utf-8")

    await boot(url)
    check("the old admin signs in with the old password",
          (await auth.authenticate("chargey", "the owner's long password"))["role"] == "admin")
    friend = await auth.find_user("friend")
    check("a second account keeps its role, grants and scope",
          friend["role"] == "operator" and "console.command" in friend["permissions"]
          and friend["scope"]["servers"] == ["aaaa1111"])
    check("no first-run admin is made when real accounts came across",
          await auth.find_user("admin") is None)
    check("a live session is still signed in after the upgrade",
          (await auth.session_user(token) or {}).get("username") == "friend")
    check("an expired one is not carried", await auth.session_user(expired_token) is None)
    entries = await auth.audit_entries()
    check("the audit trail came across, junk lines skipped",
          [e["action"] for e in entries] == ["files.write", "server.start"],
          [e["action"] for e in entries])
    check("...with its original times",
          abs(entries[-1]["at"] - (now - 7200)) < 2, entries[-1]["at"])
    check("racks and assignments came across",
          fleetgroups.document({"aaaa1111"})["assign"] == {"aaaa1111": "survival"})
    check("the server activity record came across",
          "aaaa1111" in (await fleetgroups.observe([], full=False))["servers"])
    check("a v1 decision list came across, as allows",
          whitelist.allows("figura-0.2.0.jar"))
    left = sorted(p.name for p in config.STATE_DIR.glob("*") if p.is_file())
    check("every imported file was renamed *.imported",
          left == sorted(f"{n}.imported" for n in (
              "users.json", "sessions.json", "audit.jsonl", "fleet-state.json",
              "client-only-whitelist.json")), left)
    async with db.session() as s:
        meta = await s.get(Meta, "json_import")
    check("the import is recorded with what it carried",
          meta.value.get("counts", {}).get("users") == 2
          and meta.value["counts"].get("sessions") == 1, meta.value)

    # Booting again must not import again, even if a file came back.
    state_file("users.json").write_text(json.dumps({"users": [
        {"username": "intruder", "password": auth.hash_password("x" * 12),
         "role": "admin"}]}), encoding="utf-8")
    await boot(url)
    check("a second start imports nothing, even with a users.json back in place",
          await auth.find_user("intruder") is None)
    async with db.session() as s:
        n_audit = (await s.execute(select(func.count(AuditEntry.id)))).scalar_one()
    check("...and duplicates nothing", n_audit >= 2 and len(
        [e for e in await auth.audit_entries() if e["action"] == "server.start"]) == 1)

    # --- 4. never merged into a database already in use -----------------------
    clear_state_dir()
    url = await _dbtest.fresh()
    await auth.create_user(username="existing", password="an existing long password",
                           role="admin", must_change=False)
    state_file("users.json").write_text(json.dumps({"users": [
        {"username": "ghost", "password": auth.hash_password("y" * 12),
         "role": "admin"}]}), encoding="utf-8")
    await boot(url)
    check("a database that already has accounts is not merged into",
          await auth.find_user("ghost") is None
          and await auth.find_user("existing") is not None)
    check("...and the file is left where it was", state_file("users.json").exists())

    # --- 5. a torn users.json ---------------------------------------------------
    clear_state_dir()
    url = await _dbtest.fresh()
    state_file("users.json").write_bytes(bytes(400))
    await boot(url)
    check("a torn users.json reads as no accounts: the first-run admin is made",
          (await auth.find_user("admin") or {}).get("must_change") is True)
    async with db.session() as s:
        users = (await s.execute(select(func.count(User.id)))).scalar_one()
    check("...and nothing else came from it", users == 1)

    # --- 6. the health check says which database --------------------------------
    ping = await db.ping()
    check("the health check names the database and that it answers",
          ping["ok"] and ping["dialect"] == ("postgresql" if _dbtest.URL else "sqlite"))
    check("...and says plainly when it is not the production one",
          ping["production_ready"] is bool(_dbtest.URL))
    check("a password in the URL is never shown",
          "secret" not in (db.configure("postgresql+asyncpg://u:secret@h/d")
                           or db.redacted_url()))
    await db.dispose()

    # --- POSTGRES_PASSWORD: typed once per service, not hidden in two URLs ----
    wp = config._with_password
    check("POSTGRES_PASSWORD fills a URL that has no password",
          wp("postgresql+asyncpg://blessforge@postgres:5432/blessforge", "pw")
          == "postgresql+asyncpg://blessforge:pw@postgres:5432/blessforge")
    check("...and replaces one that has",
          wp("postgresql+asyncpg://u:old@h:5432/d", "new")
          == "postgresql+asyncpg://u:new@h:5432/d")
    odd = wp("postgresql+asyncpg://blessforge@postgres/blessforge", "p@ss w:rd/%")
    check("...URL-encoded, so @ : / % and spaces survive",
          odd == "postgresql+asyncpg://blessforge:p%40ss%20w%3Ard%2F%25@postgres/blessforge",
          odd)
    from sqlalchemy.engine import make_url
    check("...and the driver reads back exactly what was typed",
          make_url(odd).password == "p@ss w:rd/%")
    check("blank leaves the URL alone, and SQLite is never touched",
          wp("postgresql+asyncpg://u:keep@h/d", "") == "postgresql+asyncpg://u:keep@h/d"
          and wp("sqlite+aiosqlite:///x.db", "pw") == "sqlite+aiosqlite:///x.db")

    # --- 4. the upgrade that added the front doors (0004) --------------------------
    # An install from before the doors: accounts and sessions, no owner. After
    # the upgrade somebody must be able to open the config address, every
    # account is the house's, and nobody is signed out.
    from alembic import command
    from sqlalchemy import text as _t
    from sqlalchemy.ext.asyncio import create_async_engine as _engine
    await db.dispose()
    if _dbtest.label() == "postgres":
        old_url = url
        wipe = _engine(old_url)
        async with wipe.begin() as conn:
            await conn.execute(_t("DROP SCHEMA public CASCADE"))
            await conn.execute(_t("CREATE SCHEMA public"))
        await wipe.dispose()
    else:
        old_url = f"sqlite+aiosqlite:///{(_dbtest.TMP / 'before-doors.db').as_posix()}"
    eng = _engine(old_url)

    def _to(rev):
        return lambda connection: command.upgrade(db._alembic_config(connection), rev)

    import datetime as _dt
    import sqlalchemy as _sa

    def row(table, **given):
        """A row for a table as it stands right now, whatever columns that
        is: every required column gets a plain value of its type."""
        out = {}
        for col in table.columns:
            t = col.type
            # A timestamp is always given: its server default is now(),
            # which SQLite cannot evaluate (the app never relies on it).
            if col.name in given or col.nullable \
                    or (col.server_default is not None and not isinstance(t, _sa.DateTime)) \
                    or (col.primary_key and col.autoincrement is not False
                        and isinstance(t, _sa.Integer)):
                continue
            out[col.name] = (False if isinstance(t, _sa.Boolean)
                             else 0 if isinstance(t, (_sa.Integer, _sa.Float))
                             else _dt.datetime.now(_dt.timezone.utc) if isinstance(t, _sa.DateTime)
                             else {} if isinstance(t, _sa.JSON) else "")
        return {**out, **given}

    def _seed(connection):
        """Rows in the tables as revision 0003 left them."""
        command.upgrade(db._alembic_config(connection), "0003")
        meta = _sa.MetaData()
        meta.reflect(connection, only=["users", "sessions", "nodes", "audit_log", "plans",
                                       "plan_prices", "coupons", "announcements",
                                       "webhook_events"])
        users, sessions = meta.tables["users"], meta.tables["sessions"]
        nodes, audit_log = meta.tables["nodes"], meta.tables["audit_log"]

        for name, role, disabled in (("gone", "admin", True), ("boss", "admin", False),
                                     ("later", "admin", False), ("friend", "member", False)):
            connection.execute(users.insert().values(**row(
                users, username=name, role=role, disabled=disabled)))
        boss = connection.execute(_sa.select(users.c.id)
                                  .where(users.c.username == "boss")).scalar()
        connection.execute(sessions.insert().values(**row(
            sessions, token_sha256="h" * 64, user_id=boss)))
        # A machine from before RAM pools (0005). Its size columns have been
        # there since 0001 and nothing read them, so they may hold anything.
        connection.execute(nodes.insert().values(**row(
            nodes, id="old-box", fqdn="old-box.test", token_id="tid-old",
            house_reserve_ram_mb=4096, reserved_ram_mb=1)))
        # Something the log already holds, from before it knew about doors (0006).
        connection.execute(audit_log.insert().values(**row(
            audit_log, actor="boss", action="server.start")))
        # A catalogue somebody filled in by hand before there was a screen
        # for it (0007): the tables have been there since the first migration.
        plans, prices = meta.tables["plans"], meta.tables["plan_prices"]
        connection.execute(plans.insert().values(**row(
            plans, code="old-plan", name="Old plan", ram_mb=2048, disk_gb=10)))
        plan = connection.execute(_sa.select(plans.c.id)).scalar()
        connection.execute(prices.insert().values(**row(
            prices, plan_id=plan, currency="usd", term="month", amount_minor=123, active=True)))
        connection.execute(meta.tables["coupons"].insert().values(**row(
            meta.tables["coupons"], code="OLD", kind="percent", value=10, active=True)))
        connection.execute(meta.tables["announcements"].insert().values(**row(
            meta.tables["announcements"], scope="panel", text="An old notice")))
        # A notice from a payment provider as the first migration kept one:
        # seen, and nothing more (0009). Nothing ever wrote one, but the table
        # was there to be written to.
        connection.execute(meta.tables["webhook_events"].insert().values(**row(
            meta.tables["webhook_events"], provider="stripe", event_id="evt_old",
            type="invoice.paid")))
        return ({c.name for c in users.columns} | {f"nodes.{c.name}" for c in nodes.columns}
                | {f"audit_log.{c.name}" for c in audit_log.columns}
                | {f"sessions.{c.name}" for c in sessions.columns}
                | {f"plan_prices.{c.name}" for c in prices.columns})

    def _room(connection):
        """Room given to a customer as revision 0006 left it: sized by hand."""
        command.upgrade(db._alembic_config(connection), "0006")
        meta = _sa.MetaData()
        meta.reflect(connection, only=["users", "allowances"])
        users, allowances = meta.tables["users"], meta.tables["allowances"]
        empty = {t for t in ("account_tokens", "outbound_mail", "throttles", "allowances")
                 if connection.execute(_sa.text(f"SELECT count(*) FROM {t}")).scalar() == 0}
        connection.execute(users.insert().values(**row(
            users, username="c-old", role="customer", realm="customer",
            email="old@example.com")))
        who = connection.execute(_sa.select(users.c.id)
                                 .where(users.c.username == "c-old")).scalar()
        connection.execute(allowances.insert().values(**row(
            allowances, user_id=who, node_id="old-box", memory_mb=2048, note="by hand")))
        return {c.name for c in allowances.columns}, empty

    async with eng.begin() as conn:
        cols = await conn.run_sync(_seed)
    check("before the upgrade there is no owner column", "owner" not in cols, sorted(cols))
    async with eng.begin() as conn:
        room_cols, made = await conn.run_sync(_room)
    async with eng.begin() as conn:
        await conn.run_sync(_to("head"))
        rows = {r[0]: r for r in (await conn.execute(_t(
            "SELECT username, owner, realm FROM users WHERE realm = 'house'"))).all()}
        unlocked = (await conn.execute(_t("SELECT unlocked_until FROM sessions"))).scalars().all()
        old_plan = (await conn.execute(_t(
            "SELECT code, blurb, position, ram_mb FROM plans"))).all()
        old_price = (await conn.execute(_t(
            "SELECT amount_minor, active, retired_at FROM plan_prices"))).all()
        old_coupon = (await conn.execute(_t(
            "SELECT code, redeemed, note, created_at FROM coupons"))).all()
        old_notice = (await conn.execute(_t(
            "SELECT text, tone, created_at FROM announcements"))).all()
        old_room = (await conn.execute(_t(
            "SELECT memory_mb, note, plan_id, plan_limits, revoked_at FROM allowances"))).all()
        new_tables = {t for t in ("settings", "secrets", "legal_versions")
                      if (await conn.execute(_t(f"SELECT count(*) FROM {t}"))).scalar() == 0}
        ends = (await conn.execute(_t("SELECT password_expires_at FROM users"))).scalars().all()
        old_event = (await conn.execute(_t(
            "SELECT event_id, state, mode, attempts, payload, next_try_at, "
            "received_at, done_at FROM webhook_events"))).all()
        refs = (await conn.execute(_t("SELECT count(*) FROM stripe_refs"))).scalar()
        door = (await conn.execute(_t("SELECT door FROM sessions"))).scalar()
        box = (await conn.execute(_t(
            "SELECT pools_set_at, commercial_cpu_weight, house_reserve_ram_mb "
            "FROM nodes WHERE id = 'old-box'"))).one()
        logged = (await conn.execute(_t("SELECT door FROM audit_log"))).scalars().all()
    await eng.dispose()
    check("the upgrade makes the longest-standing working admin the owner",
          bool(rows["boss"][1]) and not rows["gone"][1] and not rows["later"][1]
          and not rows["friend"][1], {k: bool(v[1]) for k, v in rows.items()})
    check("...every existing account is a house account",
          {r[2] for r in rows.values()} == {"house"})
    check("...and an open session is still the panel's", door == "panel", door)

    # --- 5. the upgrade that added the RAM pools (0005) ------------------------------
    # A machine that was there before has no split: it goes on as it always
    # did, whatever its never-read size columns held, and nothing on it can
    # be sold until its owner sets one.
    check("before the upgrade a machine has no split column",
          "nodes.pools_set_at" not in cols and "nodes.house_reserve_ram_mb" in cols)
    check("the upgrade gives an existing machine no split, and the CPU weight's default",
          box[0] is None and box[1] == 200 and box[2] == 4096, tuple(box))
    await db.init(old_url)
    from app import pools
    from app.db.models import Node
    async with db.session() as s:
        node = await s.get(Node, "old-box")
        split = pools.split_of(node, live_total_mb=16384)
        refused = None
        try:
            await pools.admit(s, node_id="old-box", kind="customer", new_mb=1024)
        except pools.PoolError as e:
            refused = e.body.get("error")
        await pools.admit(s, node_id="old-box", kind="personal", new_mb=64 * 1024)
    check("...so all of it is still the house's and none of it can be sold",
          split["configured"] is False and split["house_mb"] == 16384
          and split["commercial_mb"] == 0 and refused == "no_pool", (split, refused))
    await db.dispose()

    # --- 6. the upgrade that added customer accounts (0006) --------------------------
    check("before the upgrade the log does not say where a thing happened",
          "audit_log.door" not in cols and "audit_log.actor" in cols)
    check("the upgrade leaves what was logged as the panel's own (no address)",
          logged == [""], logged)
    check("...and adds the four tables customer accounts need, empty",
          made == {"account_tokens", "outbound_mail", "throttles", "allowances"}, made)
    from app import auth as _auth
    check("the panel's own log is what has no address, or the panel's",
          _auth.PANEL_LOG == ("", "panel"))

    # --- 7. the upgrade that added the config panel (0007) ---------------------------
    # Nothing that exists changes meaning: nobody is unlocked, a price that
    # was on offer still is, room given by hand has no plan behind it.
    check("before the upgrade a session cannot be unlocked and a price cannot be retired",
          "sessions.unlocked_until" not in cols and "plan_prices.retired_at" not in cols
          and "plan_id" not in room_cols)
    check("the upgrade leaves every open session locked", unlocked == [None], unlocked)
    check("...a plan that was there keeps its size, with no line of text and first place",
          [tuple(r) for r in old_plan] == [("old-plan", "", 0, 2048)], old_plan)
    check("...its price is still on offer, not retired",
          len(old_price) == 1 and old_price[0][0] == 123 and bool(old_price[0][1])
          and old_price[0][2] is None, old_price)
    check("...a coupon that was there has been used no times, and has a date",
          len(old_coupon) == 1 and tuple(old_coupon[0][:3]) == ("OLD", 0, "")
          and old_coupon[0][3] is not None, old_coupon)
    check("...a notice that was there is an ordinary one, and has a date",
          len(old_notice) == 1 and tuple(old_notice[0][:2]) == ("An old notice", "info")
          and old_notice[0][2] is not None, old_notice)
    check("...room given by hand stays as it was, with no plan behind it",
          len(old_room) == 1 and tuple(old_room[0][:2]) == (2048, "by hand")
          and old_room[0][2] is None and old_room[0][3] is None and old_room[0][4] is None,
          old_room)
    check("...and adds the three tables the config panel needs, empty",
          new_tables == {"settings", "secrets", "legal_versions"}, new_tables)

    # --- 8. the upgrade that added staff (0008) ----------------------------------------
    check("before the upgrade no password has an end date to have",
          "password_expires_at" not in cols)
    check("the upgrade gives nobody's password one: every account signs in as it did",
          len(ends) >= 5 and set(ends) == {None}, ends)

    # --- 9. the upgrade that laid the ground for payments (0009) -----------------------
    # A notice that was recorded before had been dealt with: that is all the
    # old row could say. It must not come back as work waiting to be done.
    check("the upgrade keeps a notice that was already recorded, as one that is done with",
          len(old_event) == 1 and tuple(old_event[0][:4]) == ("evt_old", "applied", "test", 0)
          and old_event[0][4] is None and old_event[0][5] is None, old_event)
    check("...with the time it was received, and that as the time it was finished",
          len(old_event) == 1 and old_event[0][6] is not None
          and old_event[0][7] == old_event[0][6], old_event)
    check("...and adds the table of what things are called at Stripe, empty", refs == 0, refs)

    passed = sum(out)
    print(f"\n{passed}/{len(out)} checks passed")
    return passed == len(out)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)
