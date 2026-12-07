"""Every table BlessForge keeps, including the ones nothing writes yet.

The commercial plan (section 4 and 5A) names the tables; they are all
created now, in the first migration, so a later package adds behaviour
rather than schema churn. What each one is for is said once, on the class.

Types are chosen to run on Postgres -- the production database -- and on
SQLite, which a node-less dev run and the offline tests fall back to:

  * JSON columns are JSONB on Postgres and JSON text elsewhere.
  * Integer keys are BIGINT on Postgres; SQLite only auto-increments a
    column declared INTEGER PRIMARY KEY, so it gets that instead.
  * Times are timezone-aware. SQLite hands them back naive, so the code
    that reads them (app/db/__init__.py `epoch`) treats naive as UTC.
  * Money is integer minor units (cents, paise), never a float.

Nothing here holds a secret in the clear: passwords are scrypt records,
sessions are stored by the SHA-256 of their token, and a node's token is
stored encrypted.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import (JSON, BigInteger, Boolean, CheckConstraint, DateTime, Float,
                        ForeignKey, Index, Integer, String, Text, UniqueConstraint, false,
                        func)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

JSONType = JSON().with_variant(JSONB(), "postgresql")
BigID = BigInteger().with_variant(Integer(), "sqlite")
TS = DateTime(timezone=True)


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


def _pk() -> Mapped[int]:
    return mapped_column(BigID, primary_key=True, autoincrement=True)


def _created() -> Mapped[dt.datetime]:
    return mapped_column(TS, nullable=False, default=now, server_default=func.now())


# --- identity ------------------------------------------------------------------


class User(Base):
    """One identity for the storefront and the panel.

    `username` is how today's accounts sign in; `email` arrives with public
    sign-up (WP-07) and is optional until then. `password_hash` is the whole
    scrypt record -- algorithm, n, r, p, salt, hash -- so the parameters can
    be raised without invalidating anyone.
    """
    __tablename__ = "users"
    id: Mapped[int] = _pk()
    username: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    email: Mapped[str | None] = mapped_column(String(254), unique=True)
    email_verified_at: Mapped[dt.datetime | None] = mapped_column(TS)
    display: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    password_hash: Mapped[dict] = mapped_column(JSONType, nullable=False)
    # Two-factor sign-in (app/access.py): the secret is sealed with the app
    # secret; set but not yet enabled while the account is setting it up.
    # `totp_last_step` is the last code's time step, so a code works once.
    totp_secret: Mapped[str | None] = mapped_column(String(128))
    totp_enabled_at: Mapped[dt.datetime | None] = mapped_column(TS)
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger)
    recovery_codes: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    # Which kind of account this is (app/surfaces.py): `house` accounts are
    # made by an admin and sign in at the panel and the staff doors;
    # `customer` accounts sign themselves up and exist only at the console.
    # The two never cross.
    realm: Mapped[str] = mapped_column(String(16), nullable=False, default="house",
                                       server_default="house")
    role: Mapped[str] = mapped_column(String(24), nullable=False, default="member")
    # The one who may open the config panel: memory pools, prices, keys,
    # staff. A flag beside the role rather than a role above admin, so every
    # place that asks "is this an admin" keeps meaning what it meant.
    owner: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                        server_default=false())
    permissions: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    denied: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    scope: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    locale: Mapped[str] = mapped_column(String(16), nullable=False, default="en")
    must_change: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # When a password somebody else chose stops working (app/staff.py). Only
    # ever set together with `must_change`; cleared when the holder sets one.
    password_expires_at: Mapped[dt.datetime | None] = mapped_column(TS)
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[dt.datetime | None] = mapped_column(TS)
    last_login: Mapped[dt.datetime | None] = mapped_column(TS)
    disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[dt.datetime] = _created()


class ApiToken(Base):
    """A key for scripts and bots, acting as its owner with less: its own
    permission subset and, optionally, only some servers. Stored as the
    SHA-256 of the token, like a session; `prefix` is what a list shows."""
    __tablename__ = "api_tokens"
    id: Mapped[int] = _pk()
    user_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    permissions: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    servers: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    created_at: Mapped[dt.datetime] = _created()
    expires_at: Mapped[dt.datetime | None] = mapped_column(TS)
    last_used: Mapped[dt.datetime | None] = mapped_column(TS)
    last_ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class Session(Base):
    """A signed-in browser. Keyed by the SHA-256 of its token, never the token."""
    __tablename__ = "sessions"
    token_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at: Mapped[dt.datetime] = _created()
    last_seen: Mapped[dt.datetime] = mapped_column(TS, nullable=False, default=now)
    expires_at: Mapped[dt.datetime] = mapped_column(TS, nullable=False, index=True)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    user_agent: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # The door it was opened at (app/surfaces.py), and the only one it is a
    # session at: a cookie carried from the panel to the config address is
    # not a way in.
    door: Mapped[str] = mapped_column(String(16), nullable=False, default="panel",
                                      server_default="panel")
    # Until when this session may change the business's settings without
    # being asked for a code again (app/unlock.py). Set by a fresh
    # two-factor code and by nothing else; NULL is "locked".
    unlocked_until: Mapped[dt.datetime | None] = mapped_column(TS)


class Customer(Base):
    """Billing identity for a user. Country decides currency and tax."""
    __tablename__ = "customers"
    id: Mapped[int] = _pk()
    user_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    legal_name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    address: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    country: Mapped[str] = mapped_column(String(2), nullable=False, default="NL")
    # A business's tax number, as typed on Stripe's payment page, and what
    # Stripe's check of it said (app/taxes.py): its kind (eu_vat, gb_vat...)
    # and pending, verified, unverified or unavailable. Copied from Stripe,
    # never typed here. An account with one counts as a business.
    vat_id: Mapped[str | None] = mapped_column(String(32))
    vat_type: Mapped[str | None] = mapped_column(String(16))
    vat_state: Mapped[str | None] = mapped_column(String(16))
    vat_verified_at: Mapped[dt.datetime | None] = mapped_column(TS)
    stripe_customer_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    created_at: Mapped[dt.datetime] = _created()
    # A tester's orders always go through Stripe's test mode, whatever the
    # shop's switch says (app/orders.py): the owner's own rehearsals. Set by
    # the owner with a fresh code, because it means "pays with play money".
    tester: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                         server_default=false())
    # When the owner (or, later, a fraud warning) said this account may not
    # order, and why. NULL: it may.
    flagged_at: Mapped[dt.datetime | None] = mapped_column(TS)
    flag_note: Mapped[str] = mapped_column(String(200), nullable=False, default="",
                                           server_default="")


class AccountToken(Base):
    """A one-time link sent by email (app/accounts.py): `signup` finishes
    making an account, `reset` sets a new password on one.

    Stored by the SHA-256 of the token, like a session, so the table is not
    a drawer of working links. A sign-up has no account yet -- the account
    is made when the link is used, by whoever holds the mailbox -- so the
    link carries the address; a reset carries the account. `used_at` is
    what makes it work once.
    """
    __tablename__ = "account_tokens"
    id: Mapped[int] = _pk()
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False, index=True)
    user_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # The owner who asked for it, when it is an invitation.
    invited_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = _created()
    expires_at: Mapped[dt.datetime] = mapped_column(TS, nullable=False, index=True)
    used_at: Mapped[dt.datetime | None] = mapped_column(TS)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class OutboundMail(Base):
    """Mail waiting to go out, and what became of it (app/mail.py).

    Written in the same transaction as the thing it is about, so a link
    exists exactly when its email does. `claimed_until` is one process
    saying "I am sending this" so two do not; a body is blanked the moment
    it is sent or given up on, because it holds a working link.
    """
    __tablename__ = "outbound_mail"
    id: Mapped[int] = _pk()
    kind: Mapped[str] = mapped_column(String(24), nullable=False, default="")
    to_addr: Mapped[str] = mapped_column(String(254), nullable=False)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[dt.datetime] = _created()
    next_try_at: Mapped[dt.datetime | None] = mapped_column(TS, index=True)
    claimed_until: Mapped[dt.datetime | None] = mapped_column(TS)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sent_at: Mapped[dt.datetime | None] = mapped_column(TS)
    failed_at: Mapped[dt.datetime | None] = mapped_column(TS)
    error: Mapped[str] = mapped_column(String(200), nullable=False, default="")


class Throttle(Base):
    """How often something has been tried lately (app/throttle.py): wrong
    passwords for one address, sign-ups from one network, mail to one
    mailbox. `key` is a keyed hash of what is being counted, so the table
    is not a list of addresses. A row is forgotten when its window ends."""
    __tablename__ = "throttles"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    window_start: Mapped[dt.datetime] = mapped_column(TS, nullable=False, default=now)
    until: Mapped[dt.datetime | None] = mapped_column(TS, index=True)


class Allowance(Base):
    """Room for one server of a fixed size on one machine, given to a
    customer (app/allowances.py). Until billing exists the owner grants one
    by hand; a paid plan will grant one the same way.

    It holds its memory in the machine's commercial pool from the moment it
    is granted, used or not, so what has been promised can always start.
    `server_id` is the server made in it; that server then carries the
    memory and the allowance stops counting on its own.
    """
    __tablename__ = "allowances"
    id: Mapped[int] = _pk()
    user_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    node_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("nodes.id", ondelete="SET NULL"), index=True)
    memory_mb: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    granted_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = _created()
    revoked_at: Mapped[dt.datetime | None] = mapped_column(TS)
    server_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="SET NULL"), unique=True)
    # The plan this room was given by, and what that plan said THEN (CPU,
    # disk, backups): a plan edited later does not reach back into room
    # somebody already holds. Both NULL for room sized by hand.
    plan_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("plans.id", name="fk_allowances_plan_id_plans",
                          ondelete="SET NULL"))
    plan_limits: Mapped[dict | None] = mapped_column(JSONType)
    # Set: this is a HOLD, room kept for an order that has not been paid for
    # yet (app/orders.py). It counts against the pool like any other room,
    # so what is being paid for cannot be sold twice, but nothing can be
    # made in it and its customer is not shown it. Payment clears this and
    # the room is theirs; no payment and the hold is taken back.
    hold_until: Mapped[dt.datetime | None] = mapped_column(TS)
    # Set: this room is SUSPENDED, because what pays for it is not being
    # paid (app/billing.py). It still counts against the pool, so the server
    # can come back the moment the payment does, but nothing in it can be
    # started and nothing new can be made in it.
    suspended_at: Mapped[dt.datetime | None] = mapped_column(TS)


# --- capacity -------------------------------------------------------------------


class Region(Base):
    """Where servers can be sold. A new region is a row, not a deploy."""
    __tablename__ = "regions"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="EUR")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    created_at: Mapped[dt.datetime] = _created()


class Node(Base):
    """A machine running the BlessForge agent. Capacity is computed from this."""
    __tablename__ = "nodes"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    region: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("regions.code", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    fqdn: Mapped[str] = mapped_column(String(253), nullable=False)
    agent_port: Mapped[int] = mapped_column(Integer, nullable=False, default=8443)
    sftp_port: Mapped[int] = mapped_column(Integer, nullable=False, default=2022)
    scheme: Mapped[str] = mapped_column(String(8), nullable=False, default="https")
    token_id: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    agent_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    total_ram_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reserved_ram_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    headroom_ram_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    overhead_pct: Mapped[float] = mapped_column(Float, nullable=False, default=0.10)
    house_reserve_ram_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # When the split above was set (app/pools.py). NULL: never -- the machine
    # is all the house's, as before there were pools, and nothing is sold on it.
    pools_set_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # The commercial pool's CPU weight against the house's 100.
    commercial_cpu_weight: Mapped[int] = mapped_column(Integer, nullable=False, default=200,
                                                       server_default="200")
    cpu_threads: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    disk_gb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # Mutual TLS (app/nodetls.py): the SHA-256 of the certificate last issued
    # to this node's agent, and when it ends. Blank: the node is not reached
    # through the panel's own authority (plain HTTP inside one machine, or a
    # node registered before it existed).
    tls_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, default="",
                                                 server_default="")
    tls_expires_at: Mapped[dt.datetime | None] = mapped_column(TS)
    created_at: Mapped[dt.datetime] = _created()


class Allocation(Base):
    """A port on a node; the edge maps `public_port` to it."""
    __tablename__ = "allocations"
    __table_args__ = (UniqueConstraint("node_id", "ip", "port"),)
    id: Mapped[int] = _pk()
    node_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("nodes.id", ondelete="CASCADE"), nullable=False)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="0.0.0.0")
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    server_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="SET NULL"), index=True)
    public_port: Mapped[int | None] = mapped_column(Integer)


# --- catalogue and billing --------------------------------------------------------


class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[int] = _pk()
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    ram_mb: Mapped[int] = mapped_column(Integer, nullable=False)
    cpu_pct: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    disk_gb: Mapped[int] = mapped_column(Integer, nullable=False)
    backup_slots: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    max_databases: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_ram_on_node: Mapped[int | None] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # One line for the storefront, and where it sits in the list.
    blurb: Mapped[str] = mapped_column(String(200), nullable=False, default="",
                                       server_default="")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                          server_default="0")


class PlanPrice(Base):
    """A price is data, never code. A change is a new row (and a new Stripe Price)."""
    __tablename__ = "plan_prices"
    id: Mapped[int] = _pk()
    plan_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("plans.id", ondelete="CASCADE"), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    term: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stripe_price_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[dt.datetime] = _created()
    # When it stopped being offered. The row stays: whoever bought at this
    # price keeps it until they are moved (app/catalogue.py).
    retired_at: Mapped[dt.datetime | None] = mapped_column(TS)


class Subscription(Base):
    """What a customer pays for, month after month: one server's room.

    Made when an order is paid (app/orders.py) and kept in step with Stripe
    by its notices from then on. `status` is BlessForge's own word for it
    and what everything here reads; `stripe_status` is Stripe's, kept beside
    it for the owner. `current_period_end` is until when it is paid.

    `status`: active; past_due (a payment was missed and the server still
    runs); suspended (the server is stopped and cannot be started; its room
    is kept); ending (its time is up and it is being taken down: there is
    no way back from here); ended (over: the server and its room are gone);
    failed (paid for, and no room could be found: refunded); cancelled
    (over by its customer's wish or a refund, not for a missed payment: its
    room went back to the pool at once, and its server, if it had one, is
    KEPT stopped with its files until `servers.kept_until`, then deleted
    through `ending`); pending (not used yet).

    `cancel_at_period_end` says it is set to end, and `ends_at` when: its
    customer pressed "Cancel" (or somebody set it at Stripe), and until
    then it runs and can be resumed.

    A subscription that is not being paid for has a clock (app/billing.py):
    `unpaid_since` is the due date that was missed, and `suspend_at`,
    `warn_at` and `delete_at` are worked out from it ONCE, stored, and told
    to the customer. A date that was told does not move, whatever the
    settings become. All four are set together and cleared together
    (paying clears them; one that ended keeps them, as its history).
    """
    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint("mode IN ('test', 'live')", name="ck_subscriptions_mode"),
        CheckConstraint(
            "status IN ('pending', 'active', 'past_due', 'suspended', 'ending', 'ended', "
            "'failed', 'cancelled')", name="ck_subscriptions_status"),
        CheckConstraint(
            "(unpaid_since IS NULL AND suspend_at IS NULL AND warn_at IS NULL "
            "AND delete_at IS NULL) OR (unpaid_since IS NOT NULL AND suspend_at IS NOT NULL "
            "AND warn_at IS NOT NULL AND delete_at IS NOT NULL "
            "AND suspend_at <= warn_at AND warn_at <= delete_at)",
            name="ck_subscriptions_clock"),
        Index("ix_subscriptions_status", "status"))
    id: Mapped[int] = _pk()
    customer_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_id: Mapped[int] = mapped_column(BigID, ForeignKey("plans.id"), nullable=False)
    region: Mapped[str | None] = mapped_column(String(32), ForeignKey("regions.code"))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    stripe_subscription_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    current_period_end: Mapped[dt.datetime | None] = mapped_column(TS)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[dt.datetime] = _created()
    mode: Mapped[str] = mapped_column(String(4), nullable=False, default="test",
                                      server_default="test")
    stripe_status: Mapped[str] = mapped_column(String(24), nullable=False, default="",
                                               server_default="")
    # The order it began with, the price it was sold at, and the room it
    # pays for.
    order_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("orders.id", name="fk_subscriptions_order_id_orders",
                          ondelete="SET NULL"))
    price_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("plan_prices.id", name="fk_subscriptions_price_id_plan_prices"))
    allowance_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("allowances.id", name="fk_subscriptions_allowance_id_allowances",
                          ondelete="SET NULL"))
    # The clock of one that is not being paid for (see above).
    unpaid_since: Mapped[dt.datetime | None] = mapped_column(TS)
    suspend_at: Mapped[dt.datetime | None] = mapped_column(TS)
    warn_at: Mapped[dt.datetime | None] = mapped_column(TS)
    delete_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # Why: "failed" (the payment was turned down), "action" (the bank is
    # waiting for the customer), "ended" (Stripe ended it unpaid).
    unpaid_why: Mapped[str] = mapped_column(String(16), nullable=False, default="",
                                            server_default="")
    # What happened, and when.
    suspended_at: Mapped[dt.datetime | None] = mapped_column(TS)
    warned_at: Mapped[dt.datetime | None] = mapped_column(TS)
    ended_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # Stripe's invoice that is waiting to be paid: where "Pay now" leads.
    latest_invoice_id: Mapped[str | None] = mapped_column(String(64))
    # When Stripe will end it, as asked (see above).
    ends_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # What it is paid with, as the customer is shown it ("Visa ending
    # 4242"), and Stripe's id for that, to know when it changed.
    pay_method_id: Mapped[str | None] = mapped_column(String(64))
    pay_method: Mapped[str] = mapped_column(String(60), nullable=False, default="",
                                            server_default="")
    # When it was last compared with Stripe, and what the owner should know.
    checked_at: Mapped[dt.datetime | None] = mapped_column(TS)
    note: Mapped[str] = mapped_column(String(300), nullable=False, default="",
                                      server_default="")
    # A payment of it is disputed with the customer's bank (app/refunds.py):
    # since when. While set, it stays suspended whatever is paid; a dispute
    # that is won clears it.
    disputed_at: Mapped[dt.datetime | None] = mapped_column(TS)


class Order(Base):
    """One order for one server: what was agreed, and what became of it.

    Written when a customer presses "Pay" (app/orders.py), before Stripe is
    asked for anything, and never rewritten afterwards except to say what
    happened next. `plan` and `coupon` are what those said THEN; the amounts
    are what BlessForge worked out and told Stripe, and `tax_minor` and
    `paid_minor` are what Stripe says was charged. `number` is what the
    customer, the invoice and Stripe all call it.

    `state`: awaiting_payment (room is held until `hold_until`), paid (the
    room is the customer's), expired (not paid; the hold was taken back),
    setup_failed (paid, and there was no room to give: the money goes back)
    and refunded.
    """
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("mode IN ('test', 'live')", name="ck_orders_mode"),
        CheckConstraint("state IN ('awaiting_payment', 'paid', 'expired', "
                        "'setup_failed', 'refunded')", name="ck_orders_state"),
        CheckConstraint("list_minor >= 0 AND discount_minor >= 0 "
                        "AND discount_minor <= list_minor", name="ck_orders_amounts"),
        Index("ix_orders_user_id_state", "user_id", "state"),
        Index("ix_orders_state_hold_until", "state", "hold_until"))
    id: Mapped[int] = _pk()
    number: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)
    # Kept when the account goes: an order is a record of a sale.
    user_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    mode: Mapped[str] = mapped_column(String(4), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False,
                                       default="awaiting_payment")
    plan_id: Mapped[int] = mapped_column(BigID, ForeignKey("plans.id"), nullable=False)
    price_id: Mapped[int] = mapped_column(BigID, ForeignKey("plan_prices.id"),
                                          nullable=False)
    plan: Mapped[dict] = mapped_column(JSONType, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    term: Mapped[str] = mapped_column(String(16), nullable=False)
    list_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # Whether the price shown already had tax in it.
    tax_inclusive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tax_minor: Mapped[int | None] = mapped_column(BigInteger)
    paid_minor: Mapped[int | None] = mapped_column(BigInteger)
    coupon_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("coupons.id", ondelete="SET NULL"))
    coupon: Mapped[dict | None] = mapped_column(JSONType)
    country: Mapped[str] = mapped_column(String(2), nullable=False)
    # The country of the billing address it was paid with, as Stripe's page
    # collected it (app/taxes.py): what its tax was worked out from.
    billing_country: Mapped[str | None] = mapped_column(String(2))
    region: Mapped[str | None] = mapped_column(
        String(32), ForeignKey("regions.code", ondelete="SET NULL"))
    node_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("nodes.id", ondelete="SET NULL"))
    # The hold, and after payment the room itself.
    allowance_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("allowances.id", ondelete="SET NULL"))
    hold_until: Mapped[dt.datetime | None] = mapped_column(TS)
    checkout_session_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    stripe_invoice_id: Mapped[str | None] = mapped_column(String(64))
    # A KEPT server of this customer's (app/billing.py) that this order is
    # to bring back: its room is kept on that server's machine, and when it
    # is paid the server moves into it instead of a new one being made.
    bring_back: Mapped[str | None] = mapped_column(String(36))
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[dt.datetime] = _created()
    paid_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # When it reached expired, setup_failed or refunded.
    closed_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # The last time Stripe was asked what became of its payment page.
    checked_at: Mapped[dt.datetime | None] = mapped_column(TS)
    note: Mapped[str] = mapped_column(String(300), nullable=False, default="")


class Refund(Base):
    """Money going back, and whether it has gone yet (app/refunds.py, and
    app/orders.py for an order that was paid and could not be set up).

    One row is one credit note against one of Stripe's invoices, which
    carries the refund. Written in the same transaction as the reason for
    it, as `due`, with what is to go back (`asked_minor`; NULL: all that is
    left of what was paid) and whether the subscription ends with it
    (`ends`); a worker then makes it so at Stripe and marks it `done`.
    `failed`: Stripe said the money could not be sent back.

    `reason`: setup_failed (paid, and no room could be found), first_order
    (the customer's own refund of a first order, within the window),
    withdrawal (the EU right of withdrawal), owner (from config), fraud
    (refunded after a card network's fraud warning), outside (made in
    Stripe's own dashboard: recorded from its notice, never made here).
    `started_by` is who decided: nobody when BlessForge did, or Stripe.
    `stripe_status` is what Stripe says of the refund itself; `detail` how
    the amount was worked out, or the owner's reason, as said at the time.
    """
    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint("mode IN ('test', 'live')", name="ck_refunds_mode"),
        CheckConstraint("state IN ('due', 'done', 'failed')", name="ck_refunds_state"),
        CheckConstraint("asked_minor IS NULL OR asked_minor >= 0",
                        name="ck_refunds_asked"),
        Index("ix_refunds_state", "state"),
        Index("ix_refunds_subscription", "subscription_id"),
        Index("ix_refunds_invoice", "invoice_id"))
    id: Mapped[int] = _pk()
    mode: Mapped[str] = mapped_column(String(4), nullable=False)
    order_id: Mapped[int] = mapped_column(BigID, ForeignKey("orders.id"), nullable=False,
                                          index=True)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    # What went back, once Stripe has said.
    amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    started_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    state: Mapped[str] = mapped_column(String(8), nullable=False, default="due")
    credit_note_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    note: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    created_at: Mapped[dt.datetime] = _created()
    done_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # Which subscription and which of Stripe's invoices it is for.
    subscription_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("subscriptions.id", name="fk_refunds_subscription_id_subscriptions",
                          ondelete="SET NULL"))
    invoice_id: Mapped[str | None] = mapped_column(String(64))
    asked_minor: Mapped[int | None] = mapped_column(BigInteger)
    ends: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                       server_default=false())
    stripe_refund_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    stripe_status: Mapped[str] = mapped_column(String(16), nullable=False, default="",
                                               server_default="")
    detail: Mapped[str] = mapped_column(String(300), nullable=False, default="",
                                        server_default="")


class Withdrawal(Base):
    """A customer's withdrawal from a contract, under the EU's 14-day rule
    (app/refunds.py): the statement as it was sent, when it arrived, when
    it was confirmed by mail, and how the money going back was worked out.
    This row is the legal proof, so it is written once and kept when the
    account goes (`user_id` is then NULL; `name` and `email` are what the
    statement said).
    """
    __tablename__ = "withdrawals"
    __table_args__ = (
        CheckConstraint("mode IN ('test', 'live')", name="ck_withdrawals_mode"),
        CheckConstraint("rule IN ('full', 'deduct')", name="ck_withdrawals_rule"),
        UniqueConstraint("subscription_id", name="uq_withdrawals_subscription"))
    id: Mapped[int] = _pk()
    mode: Mapped[str] = mapped_column(String(4), nullable=False)
    subscription_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("subscriptions.id", name="fk_withdrawals_subscription_id_subscriptions",
                          ondelete="SET NULL"))
    order_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("orders.id", name="fk_withdrawals_order_id_orders"), nullable=False,
        index=True)
    user_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", name="fk_withdrawals_user_id_users", ondelete="SET NULL"))
    # The statement: who, which contract, where the confirmation goes.
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    contract: Mapped[str] = mapped_column(String(64), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    received_at: Mapped[dt.datetime] = mapped_column(TS, nullable=False)
    # When the confirmation was handed to the mail queue.
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # How the refund was worked out: the rule, and the figures.
    rule: Mapped[str] = mapped_column(String(8), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    paid_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    refund_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    worked: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class Dispute(Base):
    """A payment a customer's bank has questioned (app/refunds.py): a
    chargeback or an inquiry (`kind` dispute), or a card network's early
    warning that a payment looks like fraud (`kind` warning).

    `status` is Stripe's word for where it stands, kept in step with it;
    `due_by` the date by which the bank wants an answer. `held` says what
    BlessForge did about it: suspended (the server was stopped and the
    account may not order), alerted (only the owner was told), restored
    (won: the server is back), ended (lost: the subscription ended and the
    deletion clock runs), refunded (the owner refunded it and ended it).
    Kept when the account goes: it is part of the money trail.
    """
    __tablename__ = "disputes"
    __table_args__ = (
        CheckConstraint("mode IN ('test', 'live')", name="ck_disputes_mode"),
        CheckConstraint("kind IN ('dispute', 'warning')", name="ck_disputes_kind"),
        UniqueConstraint("mode", "stripe_id", name="uq_disputes_mode_stripe"),
        Index("ix_disputes_subscription", "subscription_id"))
    id: Mapped[int] = _pk()
    mode: Mapped[str] = mapped_column(String(4), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    stripe_id: Mapped[str] = mapped_column(String(64), nullable=False)
    subscription_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("subscriptions.id", name="fk_disputes_subscription_id_subscriptions",
                          ondelete="SET NULL"))
    customer_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("customers.id", name="fk_disputes_customer_id_customers",
                          ondelete="SET NULL"))
    invoice_id: Mapped[str | None] = mapped_column(String(64))
    payment_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="")
    reason: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    due_by: Mapped[dt.datetime | None] = mapped_column(TS)
    held: Mapped[str] = mapped_column(String(12), nullable=False, default="")
    opened_at: Mapped[dt.datetime] = _created()
    closed_at: Mapped[dt.datetime | None] = mapped_column(TS)
    note: Mapped[str] = mapped_column(String(300), nullable=False, default="")


# --- servers --------------------------------------------------------------------


class Server(Base):
    """The desired state of one server. The agent's container spec is made from this.

    `kind` is customer, personal or staff_test; a personal server has no
    subscription and never touches Stripe. `limits` holds ram, cpu, disk,
    swap, io, backup_slots, databases and extra_ports.
    """
    __tablename__ = "servers"
    uuid: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="personal")
    subscription_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("subscriptions.id", ondelete="SET NULL"))
    owner_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"), index=True)
    node_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("nodes.id", ondelete="SET NULL"), index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    template: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    mc_version: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    java_major: Mapped[int | None] = mapped_column(Integer)
    executable: Mapped[str] = mapped_column(Text, nullable=False, default="")
    execution_command: Mapped[str] = mapped_column(Text, nullable=False, default="")
    limits_source: Mapped[str] = mapped_column(String(8), nullable=False, default="custom")
    limits: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    capacity_class: Mapped[str] = mapped_column(String(8), nullable=False, default="reserved")
    expires_at: Mapped[dt.datetime | None] = mapped_column(TS)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    subdomain: Mapped[str | None] = mapped_column(String(63), unique=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="installing")
    auto_start: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Set with its room's `suspended_at` (app/allowances.py `suspend`), in
    # the same transaction: it is here as well so that the machine is told
    # with everything else it is told about the server (`spec_of`), and
    # refuses to start it by itself after a crash or a reboot.
    suspended_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # Set: KEPT. The subscription that paid for this server is over (its
    # customer cancelled it, or it was refunded), its room went back to the
    # pool, and the server is kept stopped, with its files, until
    # `kept_until`; then it is deleted (app/billing.py). It no longer counts
    # against any pool (app/pools.py), so it must never run: `suspended_at`
    # is set with it. `subscription_id` is the subscription it was kept
    # from; ordering again moves it into the new one's room. All three are
    # set together and cleared together.
    shelved_at: Mapped[dt.datetime | None] = mapped_column(TS)
    kept_until: Mapped[dt.datetime | None] = mapped_column(TS)
    shelf_warned_at: Mapped[dt.datetime | None] = mapped_column(TS)
    # Set: HELD by staff for abuse (app/abuse.py), with why, as the customer
    # was told. Like `suspended_at` it stops every start, the machine's own
    # included; unlike it, no payment lifts it: only staff do.
    held_at: Mapped[dt.datetime | None] = mapped_column(TS)
    held_why: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[dt.datetime] = _created()
    updated_at: Mapped[dt.datetime] = mapped_column(TS, nullable=False, default=now,
                                                    onupdate=now)

    __table_args__ = (
        CheckConstraint("(shelved_at IS NULL AND kept_until IS NULL) OR "
                        "(shelved_at IS NOT NULL AND kept_until IS NOT NULL "
                        "AND suspended_at IS NOT NULL)", name="ck_servers_shelf"),)


class ServerUser(Base):
    """Permissions one account has on one server, on top of its role: an
    account that is a guest everywhere can run its own server (app/access.py)."""
    __tablename__ = "server_users"
    server_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    permissions: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)


class ServerStat(Base):
    """One reading of a server: players, CPU and memory (app/history.py).

    `res` is the minutes the row stands for: 1 for the last 48 hours, then 15
    (averaged, peak players kept). `samples` is how many one-minute readings
    it holds and `up` how many of those found the server running, so uptime
    stays exact after the roll-up. Unique per server, time and resolution, so
    two processes recording the same minute insert it once."""
    __tablename__ = "server_stats"
    __table_args__ = (UniqueConstraint("server_id", "at", "res",
                                       name="uq_server_stats_server_at_res"),
                      Index("ix_server_stats_server_at", "server_id", "at"))
    id: Mapped[int] = _pk()
    server_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="CASCADE"), nullable=False)
    at: Mapped[dt.datetime] = mapped_column(TS, nullable=False)
    res: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    samples: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    up: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    online: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_players: Mapped[int | None] = mapped_column(Integer)
    cpu: Mapped[float | None] = mapped_column(Float)
    mem: Mapped[int | None] = mapped_column(BigInteger)
    mem_limit: Mapped[int | None] = mapped_column(BigInteger)


class Backup(Base):
    __tablename__ = "backups"
    id: Mapped[int] = _pk()
    server_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="CASCADE"), nullable=False, index=True)
    snapshot_id: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[dt.datetime] = _created()


class Schedule(Base):
    __tablename__ = "schedules"
    id: Mapped[int] = _pk()
    server_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="CASCADE"), nullable=False, index=True)
    cron: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    next_run: Mapped[dt.datetime | None] = mapped_column(TS, index=True)


# --- records ----------------------------------------------------------------------


class WebhookEvent(Base):
    """A payment notice: stored once, applied once (app/paynotices.py).

    The pair (provider, event_id) is what "once" rests on: a notice that
    arrives again finds its row. `state` goes received -> applied, ignored
    (nothing here acts on it) or failed (given up on, for a person to look
    at); only a received row is ever worked on. `claimed_until` is one
    process saying "I am applying this" so two do not, and lapses if that
    process dies. `subject` is whose business the notice is (the customer
    at the provider, when it names one): two notices with the same subject
    are never worked on at the same moment. `note` says why a row is where
    it is: the last failure, or why there was nothing to do. `payload` is
    what the provider sent, kept while it is of use and then blanked: it
    holds names and addresses.
    """
    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint("provider", "event_id"),
        CheckConstraint("mode IN ('test', 'live')", name="ck_webhook_events_mode"),
        CheckConstraint("state IN ('received', 'applied', 'ignored', 'failed')",
                        name="ck_webhook_events_state"),
        Index("ix_webhook_events_state_next_try_at", "state", "next_try_at"),
        Index("ix_webhook_events_object_id", "object_id"))
    id: Mapped[int] = _pk()
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    received_at: Mapped[dt.datetime] = _created()
    # Which of the provider's two worlds it came from. Never guessed: the
    # address it arrived at says, and the notice has to agree.
    mode: Mapped[str] = mapped_column(String(4), nullable=False, default="test",
                                      server_default="test")
    # When the provider says it happened, and in which of its API versions
    # the content is written.
    occurred_at: Mapped[dt.datetime | None] = mapped_column(TS)
    api_version: Mapped[str] = mapped_column(String(32), nullable=False, default="",
                                             server_default="")
    # The thing it is about (a subscription, an invoice, a payment page).
    object_id: Mapped[str] = mapped_column(String(128), nullable=False, default="",
                                           server_default="")
    subject: Mapped[str] = mapped_column(String(128), nullable=False, default="",
                                         server_default="")
    payload: Mapped[dict | None] = mapped_column(JSONType)
    state: Mapped[str] = mapped_column(String(12), nullable=False, default="received",
                                       server_default="received")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                          server_default="0")
    note: Mapped[str] = mapped_column(String(300), nullable=False, default="",
                                      server_default="")
    next_try_at: Mapped[dt.datetime | None] = mapped_column(TS)
    claimed_until: Mapped[dt.datetime | None] = mapped_column(TS)
    # When it reached applied, ignored or failed.
    done_at: Mapped[dt.datetime | None] = mapped_column(TS)


class PlanChange(Base):
    """One change of what a subscription pays for (app/planchange.py): a
    bigger plan (`up`), a smaller one (`down`), or the owner moving it to
    another price of the same plan (`price`). Written when the customer is
    shown what the change comes to, and never rewritten afterwards except
    to say what became of it.

    `state`: quoted (shown, not asked for: a quote is good for a few
    minutes); paying (an upgrade Stripe has been asked for, whose charge
    has not gone through yet: the extra memory is held in `hold_id` until
    `pay_until`); waiting (a downgrade or a move, set at Stripe for the
    renewal at `applies_at`); applying (in force for billing, the server
    still to be moved to its new size); done; failed (an upgrade that was
    not paid for: nothing changed); withdrawn (taken back before it
    applied: by its customer, by the owner, because the files no longer
    fit, or because the subscription ended).

    `plan` and `was` are what the new and the old plan said THEN; the
    amounts are what BlessForge worked out and told Stripe: `list_minor`
    the new price, `discount_minor` what a coupon still running takes off
    it, `due_minor` what an upgrade charges at once (Stripe's figure, shown
    before it was asked for).
    """
    __tablename__ = "plan_changes"
    __table_args__ = (
        CheckConstraint("mode IN ('test', 'live')", name="ck_plan_changes_mode"),
        CheckConstraint("kind IN ('up', 'down', 'price')", name="ck_plan_changes_kind"),
        CheckConstraint(
            "state IN ('quoted', 'paying', 'waiting', 'applying', 'done', 'failed', "
            "'withdrawn')", name="ck_plan_changes_state"),
        Index("ix_plan_changes_subscription_state", "subscription_id", "state"),
        Index("ix_plan_changes_state", "state"))
    id: Mapped[int] = _pk()
    number: Mapped[str] = mapped_column(String(24), unique=True, nullable=False)
    subscription_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("subscriptions.id", name="fk_plan_changes_subscription_id_subscriptions",
                          ondelete="CASCADE"), nullable=False)
    mode: Mapped[str] = mapped_column(String(4), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    state: Mapped[str] = mapped_column(String(12), nullable=False)
    # Who asked: "customer", or the owner's name.
    by: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    from_price_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("plan_prices.id", name="fk_plan_changes_from_price_id_plan_prices",
                          ondelete="SET NULL"))
    to_plan_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("plans.id", name="fk_plan_changes_to_plan_id_plans",
                          ondelete="SET NULL"))
    to_price_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("plan_prices.id", name="fk_plan_changes_to_price_id_plan_prices",
                          ondelete="SET NULL"))
    plan: Mapped[dict] = mapped_column(JSONType, nullable=False)
    was: Mapped[dict] = mapped_column(JSONType, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    term: Mapped[str] = mapped_column(String(16), nullable=False)
    list_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    discount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    due_minor: Mapped[int | None] = mapped_column(BigInteger)
    extra_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # What it is called at Stripe: the price it moves to, the coupon made
    # for a discount that runs on, the upgrade's invoice.
    stripe_price: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    stripe_coupon: Mapped[str | None] = mapped_column(String(64))
    invoice_id: Mapped[str | None] = mapped_column(String(64))
    prorate_at: Mapped[dt.datetime | None] = mapped_column(TS)
    hold_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("allowances.id", name="fk_plan_changes_hold_id_allowances",
                          ondelete="SET NULL"))
    pay_until: Mapped[dt.datetime | None] = mapped_column(TS)
    applies_at: Mapped[dt.datetime | None] = mapped_column(TS)
    checked_at: Mapped[dt.datetime | None] = mapped_column(TS)
    why: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    created_at: Mapped[dt.datetime] = _created()
    done_at: Mapped[dt.datetime | None] = mapped_column(TS)


class InvoiceCopy(Base):
    """BlessForge's copy of one of Stripe's invoices for a subscription
    (app/billing.py): what the customer's Billing page lists and what the
    dashboard's revenue will be summed from. Stripe's own is the invoice;
    this is kept in step with it (every invoice notice re-reads it, and so
    does every look at its subscription while it is not settled), and the
    link to its PDF is asked from Stripe each time and never kept.

    Amounts are in the currency's smallest unit: `before_tax_minor` after
    discounts, `tax_minor`, `total_minor` (what was billed), `paid_minor`
    and `credited_minor` (credit notes, part of a refund).

    Kept when the account goes: an invoice is a record of a sale.
    """
    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("mode", "stripe_invoice_id", name="uq_invoices_mode_stripe"),
        CheckConstraint("mode IN ('test', 'live')", name="ck_invoices_mode"),
        CheckConstraint("status IN ('draft', 'open', 'paid', 'void', 'uncollectible')",
                        name="ck_invoices_status"),
        Index("ix_invoices_customer_issued", "customer_id", "issued_at"),
        Index("ix_invoices_subscription", "subscription_id"))
    id: Mapped[int] = _pk()
    mode: Mapped[str] = mapped_column(String(4), nullable=False)
    customer_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("customers.id", name="fk_invoices_customer_id_customers",
                          ondelete="SET NULL"))
    subscription_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("subscriptions.id", name="fk_invoices_subscription_id_subscriptions",
                          ondelete="SET NULL"))
    stripe_invoice_id: Mapped[str] = mapped_column(String(64), nullable=False)
    number: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    before_tax_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    tax_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    total_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    paid_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    credited_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # Why its tax is what it is, when that is not the plain rate: Stripe's
    # own word for it (reverse_charge, not_collecting...), several with
    # commas between them. Empty: the plain rate, or no tax line at all.
    tax_note: Mapped[str] = mapped_column(String(40), nullable=False, default="",
                                          server_default="")
    issued_at: Mapped[dt.datetime | None] = mapped_column(TS)
    paid_at: Mapped[dt.datetime | None] = mapped_column(TS)
    created_at: Mapped[dt.datetime] = _created()
    updated_at: Mapped[dt.datetime] = mapped_column(TS, nullable=False, default=now,
                                                    onupdate=now)


class StripeRef(Base):
    """What a thing of ours is called at Stripe (app/stripelink.py).

    Stripe keeps two worlds, test and live, and nothing made in one exists
    in the other: a customer, a price, the address notices are sent to each
    have one number there and another here. So every number is kept with
    its mode, and a lookup always names the mode it means. `local_id` is our
    own id as text; the kinds there is one of per mode (the account itself,
    the notice address) leave it empty. `detail` is what was last read about
    it, for the owner's screen; nothing in it is a secret.
    """
    __tablename__ = "stripe_refs"
    __table_args__ = (
        UniqueConstraint("mode", "kind", "local_id"),
        UniqueConstraint("mode", "kind", "stripe_id"),
        CheckConstraint("mode IN ('test', 'live')", name="ck_stripe_refs_mode"))
    id: Mapped[int] = _pk()
    mode: Mapped[str] = mapped_column(String(4), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    local_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    stripe_id: Mapped[str] = mapped_column(String(128), nullable=False)
    detail: Mapped[dict | None] = mapped_column(JSONType)
    created_at: Mapped[dt.datetime] = _created()
    updated_at: Mapped[dt.datetime] = _created()


class Consent(Base):
    """Proof that a person accepted a document, at a version, for an order."""
    __tablename__ = "consents"
    id: Mapped[int] = _pk()
    user_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    order_id: Mapped[str | None] = mapped_column(String(64))
    document: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[str] = mapped_column(String(32), nullable=False)
    accepted_at: Mapped[dt.datetime] = _created()
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")


class JobRecord(Base):
    """History of the job queue (WP-04); the live state is in Redis."""
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    step: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    result: Mapped[dict | None] = mapped_column(JSONType)
    error: Mapped[str | None] = mapped_column(Text)
    server_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = _created()
    finished_at: Mapped[dt.datetime | None] = mapped_column(TS)


class AuditEntry(Base):
    """Everything anyone did. Admin writes carry before/after values."""
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_at_id", "at", "id"),)
    id: Mapped[int] = _pk()
    at: Mapped[dt.datetime] = mapped_column(TS, nullable=False, default=now, index=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target: Mapped[str] = mapped_column(String(64), nullable=False, default="", index=True)
    ticket_id: Mapped[str | None] = mapped_column(String(32))
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The address it happened at (app/surfaces.py); blank for what happened
    # before the doors, or outside a request. The panel's log shows the
    # panel's own: what customers do at the console, and what the owner
    # does at the business doors, is not for every admin in the house.
    door: Mapped[str] = mapped_column(String(16), nullable=False, default="",
                                      server_default="")
    before: Mapped[dict | None] = mapped_column(JSONType)
    after: Mapped[dict | None] = mapped_column(JSONType)


# --- the fleet, as the panel keeps it today --------------------------------------


class Rack(Base):
    """A user-made group of servers on the Racks screen."""
    __tablename__ = "racks"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(48), nullable=False)
    motif: Mapped[str] = mapped_column(String(16), nullable=False, default="sakura")
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class RackMember(Base):
    """Which rack a server hangs on. A server is on at most one."""
    __tablename__ = "rack_members"
    server_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    rack_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("racks.id", ondelete="CASCADE"), nullable=False, index=True)


class ServerActivity(Base):
    """When each server was last seen up, as the fleet poll witnessed it."""
    __tablename__ = "server_activity"
    server_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    record: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)


class ModDecision(Base):
    """An operator's allow/block decision about a jar in the client-only review."""
    __tablename__ = "mod_decisions"
    id: Mapped[int] = _pk()
    key: Mapped[str] = mapped_column(String(200), nullable=False, default="", index=True)
    verdict: Mapped[str] = mapped_column(String(8), nullable=False)
    scope: Mapped[str] = mapped_column(String(64), nullable=False, default="global")
    name: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    example_file: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    mod_id: Mapped[str | None] = mapped_column(String(128))
    project_id: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[str | None] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    added_at: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)


class Meta(Base):
    """Small facts about the database itself, e.g. when the JSON import ran."""
    __tablename__ = "meta"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)


# --- storefront and support (section 5A) -------------------------------------------


class ContentItem(Base):
    """Storefront content: draft -> preview -> publish, versioned."""
    __tablename__ = "content_items"
    __table_args__ = (UniqueConstraint("kind", "slug", "locale"),)
    id: Mapped[int] = _pk()
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    slug: Mapped[str] = mapped_column(String(120), nullable=False)
    locale: Mapped[str] = mapped_column(String(16), nullable=False, default="en")
    draft: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    published: Mapped[dict | None] = mapped_column(JSONType)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    published_at: Mapped[dt.datetime | None] = mapped_column(TS)


class Coupon(Base):
    __tablename__ = "coupons"
    id: Mapped[int] = _pk()
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="percent")
    value: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    currency: Mapped[str | None] = mapped_column(String(3))
    max_redemptions: Mapped[int | None] = mapped_column(Integer)
    expires_at: Mapped[dt.datetime | None] = mapped_column(TS)
    stripe_promotion_code_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    redeemed: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                          server_default="0")
    note: Mapped[str] = mapped_column(String(200), nullable=False, default="",
                                      server_default="")
    created_at: Mapped[dt.datetime] = _created()
    # How many payments of a subscription it comes off: 1 is the first
    # only, 3 the first three, 0 every payment for as long as it runs.
    payments: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                          server_default="1")


class Bundle(Base):
    __tablename__ = "bundles"
    id: Mapped[int] = _pk()
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    items: Mapped[list] = mapped_column(JSONType, nullable=False, default=list)
    discount: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    stripe_price_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class Ticket(Base):
    """One question a customer asked, and the conversation about it
    (app/support.py).

    `number` is what the customer, the staff and every mail call it; the id
    never leaves the database. `server_id` is the customer's own sold server
    the question is about, if any: the only server a grant on this ticket
    can ever open. `status`: open (waiting on staff), answered (waiting on
    the customer), closed. Closing ends every grant on it, in the same
    transaction.
    """
    __tablename__ = "tickets"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'answered', 'closed')", name="ck_tickets_status"),
        CheckConstraint("priority IN ('low', 'normal', 'high', 'urgent')",
                        name="ck_tickets_priority"),
        CheckConstraint("category IN ('server', 'billing', 'account', 'other')",
                        name="ck_tickets_category"),
        CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)",
                        name="ck_tickets_closed"),
        Index("ix_tickets_status_updated", "status", "updated_at"))
    id: Mapped[int] = _pk()
    number: Mapped[str] = mapped_column(String(16), nullable=False, unique=True)
    user_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    server_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="SET NULL"))
    category: Mapped[str] = mapped_column(String(16), nullable=False, default="other")
    subject: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="open")
    priority: Mapped[str] = mapped_column(String(8), nullable=False, default="normal")
    assignee_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    # The level of access staff last asked for, until the customer answers
    # by switching access on (or the ticket closes).
    asked_level: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    created_at: Mapped[dt.datetime] = _created()
    updated_at: Mapped[dt.datetime] = mapped_column(TS, nullable=False, default=now)
    closed_at: Mapped[dt.datetime | None] = mapped_column(TS)
    closed_by: Mapped[str] = mapped_column(String(16), nullable=False, default="")


class TicketMessage(Base):
    """One message in a ticket. `author_kind` says who wrote it as the
    customer sees it: the customer, staff, or BlessForge itself (a grant
    switched on, access asked for). An internal note is staff's alone and is
    never sent to the customer's side, not even as a count."""
    __tablename__ = "ticket_messages"
    __table_args__ = (
        CheckConstraint("author_kind IN ('customer', 'staff', 'system')",
                        name="ck_ticket_messages_author"),
        CheckConstraint("NOT internal OR author_kind <> 'customer'",
                        name="ck_ticket_messages_internal"),)
    id: Mapped[int] = _pk()
    ticket_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    author_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    internal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[dt.datetime] = _created()


class AccessGrant(Base):
    """Staff let into one sold server (app/support.py).

    Either a customer's grant, for one ticket about that server, switched on
    by the customer at a `level` (console, files or full) until `expires_at`
    at the latest; or the owner's emergency access (`emergency`), with no
    ticket and a written `reason` the customer is mailed. `ended_at` is set
    when it is switched off, its ticket closes, it is replaced or it runs
    out, and never cleared: a grant is not switched back on, a new one is
    made. At most one live grant per ticket (app/support.py, under the
    ticket's row lock).
    """
    __tablename__ = "access_grants"
    __table_args__ = (
        CheckConstraint("level IN ('console', 'files', 'full')", name="ck_access_grants_level"),
        CheckConstraint("emergency OR ticket_id IS NOT NULL",
                        name="ck_access_grants_ticket"),
        CheckConstraint("NOT emergency OR reason <> ''", name="ck_access_grants_reason"),
        Index("ix_access_grants_server", "server_id", "ended_at"))
    id: Mapped[int] = _pk()
    ticket_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    server_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="CASCADE"), nullable=False)
    level: Mapped[str] = mapped_column(String(8), nullable=False)
    granted_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    emergency: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[dt.datetime] = _created()
    expires_at: Mapped[dt.datetime] = mapped_column(TS, nullable=False)
    ended_at: Mapped[dt.datetime | None] = mapped_column(TS)
    ended_why: Mapped[str] = mapped_column(String(16), nullable=False, default="")


class SupportLog(Base):
    """What staff did on a customer's server, as that customer reads it in
    the console (app/support.py): every action under a grant or emergency
    access, a grant switched on or off, a server held for abuse. Written in
    plain words when it happens; never rewritten. Kept with the customer,
    not the server: a server that is deleted keeps its lines (by name)."""
    __tablename__ = "support_log"
    __table_args__ = (Index("ix_support_log_customer_at", "customer_id", "at"),)
    id: Mapped[int] = _pk()
    customer_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    server_id: Mapped[str] = mapped_column(String(36), nullable=False, default="")
    server_name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    ticket_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("tickets.id", ondelete="SET NULL"))
    grant_id: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("access_grants.id", ondelete="SET NULL"))
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    words: Mapped[str] = mapped_column(Text, nullable=False)
    at: Mapped[dt.datetime] = mapped_column(TS, nullable=False, default=now)


class Notice(Base):
    """A report of illegal content or abuse, made from the home page by
    anybody (the EU's notice and action), and what was decided
    (app/abuse.py). `number` is what the person who reported it is told.
    `server_id` is the sold server staff found it to be about, once they
    have; `decision`: no_action, warned or held, with the `statement` of
    reasons that was sent and its `ground` (the law, or the terms).
    `released_at`: when a hold this decided was lifted."""
    __tablename__ = "notices"
    __table_args__ = (
        CheckConstraint("state IN ('new', 'decided')", name="ck_notices_state"),
        CheckConstraint("decision IS NULL OR decision IN ('no_action', 'warned', 'held')",
                        name="ck_notices_decision"),
        CheckConstraint("(state = 'decided') = (decision IS NOT NULL)",
                        name="ck_notices_decided"),
        CheckConstraint("ground IN ('', 'law', 'terms')", name="ck_notices_ground"),
        Index("ix_notices_state_created", "state", "created_at"))
    id: Mapped[int] = _pk()
    number: Mapped[str] = mapped_column(String(16), nullable=False, unique=True)
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    target: Mapped[str] = mapped_column(String(300), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    reporter_name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    reporter_email: Mapped[str] = mapped_column(String(254), nullable=False, default="")
    server_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("servers.uuid", ondelete="SET NULL"))
    state: Mapped[str] = mapped_column(String(12), nullable=False, default="new")
    decision: Mapped[str | None] = mapped_column(String(16))
    statement: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ground: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    decided_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[dt.datetime] = _created()
    decided_at: Mapped[dt.datetime | None] = mapped_column(TS)
    released_at: Mapped[dt.datetime | None] = mapped_column(TS)


class FeatureFlag(Base):
    __tablename__ = "feature_flags"
    __table_args__ = (UniqueConstraint("plan_id", "flag"),)
    id: Mapped[int] = _pk()
    plan_id: Mapped[int] = mapped_column(
        BigID, ForeignKey("plans.id", ondelete="CASCADE"), nullable=False)
    flag: Mapped[str] = mapped_column(String(48), nullable=False)
    value: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)


class Announcement(Base):
    __tablename__ = "announcements"
    id: Mapped[int] = _pk()
    scope: Mapped[str] = mapped_column(String(8), nullable=False, default="panel")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    starts_at: Mapped[dt.datetime | None] = mapped_column(TS)
    ends_at: Mapped[dt.datetime | None] = mapped_column(TS)
    tone: Mapped[str] = mapped_column(String(8), nullable=False, default="info",
                                      server_default="info")
    created_at: Mapped[dt.datetime] = _created()


# --- what the owner sets at the config address -------------------------------------


class Setting(Base):
    """One of the business's settings (app/settings.py): a timing, the
    discount floor, maintenance mode, a mail template. Only keys that
    module declares are ever read or written, each checked for its type."""
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    updated_at: Mapped[dt.datetime] = _created()
    updated_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))


class Secret(Base):
    """A key somebody else issued (Stripe, the mail service, ...), sealed
    with the app secret (app/vault.py). It is written and used, and never
    read back out: the only thing shown again is `hint`, its last four
    characters, so the owner can tell which key is in place."""
    __tablename__ = "secrets"
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    sealed: Mapped[str] = mapped_column(Text, nullable=False)
    hint: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    set_at: Mapped[dt.datetime] = _created()
    set_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))


class LegalVersion(Base):
    """One published version of one legal document. Never edited and never
    deleted once written: a consent (`consents`) names a document and a
    version, and what was agreed to has to be exactly what is kept here."""
    __tablename__ = "legal_versions"
    __table_args__ = (UniqueConstraint("document", "version"),)
    id: Mapped[int] = _pk()
    document: Mapped[str] = mapped_column(String(16), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    note: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    published_at: Mapped[dt.datetime] = _created()
    published_by: Mapped[int | None] = mapped_column(
        BigID, ForeignKey("users.id", ondelete="SET NULL"))
