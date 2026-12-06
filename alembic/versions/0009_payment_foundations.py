"""Payments, the ground floor: what things are called at Stripe, and notices kept.

Two things every later part of billing stands on.

`stripe_refs` is where a number Stripe gave is kept: the account a key
belongs to, the address notices are sent to, and later each customer, price
and coupon. Stripe's test and live worlds share nothing, so a number is
always kept with its mode.

`webhook_events` has been there, empty, since the first migration, with
just enough to say "seen". A payment notice has to be more than seen: it is
stored when it arrives and applied afterwards, by whichever process gets to
it, with retries. So the row gains what that takes (a state, the content,
whose business it is, tries, a claim), and `processed_at` gets the name of
what it has always recorded: when the notice was received.

Nothing that exists changes meaning. A notice that was recorded before had
been dealt with, and stays so. (No code has ever written one.)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-06 05:00:00
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')
_TS = sa.DateTime(timezone=True)
_NOW = sa.text('now()')
_JSON = sa.JSON().with_variant(postgresql.JSONB(), 'postgresql')


def upgrade() -> None:
    op.create_table('stripe_refs',
    sa.Column('id', _ID, autoincrement=True, nullable=False),
    sa.Column('mode', sa.String(length=4), nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('local_id', sa.String(length=64), nullable=False),
    sa.Column('stripe_id', sa.String(length=128), nullable=False),
    sa.Column('detail', _JSON, nullable=True),
    sa.Column('created_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('updated_at', _TS, server_default=_NOW, nullable=False),
    sa.CheckConstraint("mode IN ('test', 'live')", name='ck_stripe_refs_mode'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('mode', 'kind', 'local_id'),
    sa.UniqueConstraint('mode', 'kind', 'stripe_id')
    )

    with op.batch_alter_table('webhook_events') as batch:
        batch.alter_column('processed_at', new_column_name='received_at',
                           existing_type=_TS, existing_nullable=False,
                           existing_server_default=_NOW)
        batch.add_column(sa.Column('mode', sa.String(length=4), nullable=False,
                                   server_default='test'))
        batch.add_column(sa.Column('occurred_at', _TS, nullable=True))
        batch.add_column(sa.Column('api_version', sa.String(length=32), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('object_id', sa.String(length=128), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('subject', sa.String(length=128), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('payload', _JSON, nullable=True))
        batch.add_column(sa.Column('state', sa.String(length=12), nullable=False,
                                   server_default='received'))
        batch.add_column(sa.Column('attempts', sa.Integer(), nullable=False,
                                   server_default='0'))
        batch.add_column(sa.Column('note', sa.String(length=300), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('next_try_at', _TS, nullable=True))
        batch.add_column(sa.Column('claimed_until', _TS, nullable=True))
        batch.add_column(sa.Column('done_at', _TS, nullable=True))
        batch.create_check_constraint('ck_webhook_events_mode', "mode IN ('test', 'live')")
        batch.create_check_constraint(
            'ck_webhook_events_state',
            "state IN ('received', 'applied', 'ignored', 'failed')")
    # A row that was already there said "this one was dealt with", which is
    # all the old table could say. It stays that: finished, not waiting.
    events = sa.table('webhook_events', sa.column('state', sa.String),
                      sa.column('received_at', _TS), sa.column('done_at', _TS))
    op.execute(events.update().values(state='applied', done_at=events.c.received_at))
    op.create_index('ix_webhook_events_state_next_try_at', 'webhook_events',
                    ['state', 'next_try_at'])
    op.create_index('ix_webhook_events_object_id', 'webhook_events', ['object_id'])


def downgrade() -> None:
    op.drop_index('ix_webhook_events_object_id', table_name='webhook_events')
    op.drop_index('ix_webhook_events_state_next_try_at', table_name='webhook_events')
    with op.batch_alter_table('webhook_events') as batch:
        batch.drop_constraint('ck_webhook_events_state', type_='check')
        batch.drop_constraint('ck_webhook_events_mode', type_='check')
        for column in ('done_at', 'claimed_until', 'next_try_at', 'note', 'attempts',
                       'state', 'payload', 'subject', 'object_id', 'api_version',
                       'occurred_at', 'mode'):
            batch.drop_column(column)
        batch.alter_column('received_at', new_column_name='processed_at',
                           existing_type=_TS, existing_nullable=False,
                           existing_server_default=_NOW)
    op.drop_table('stripe_refs')
