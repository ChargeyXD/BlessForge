"""The clock: what a subscription that is not being paid for is waiting for.

A subscription that misses a payment is given dates: when its server is
suspended, when the last warning goes out, when the server is deleted. They
are worked out once, from the settings as they are on that day, stored here,
and told to the customer; a date that was told does not move.

Room can be SUSPENDED (`allowances.suspended_at`): it still counts against
the pool, so a customer who pays gets their server back at once, but nothing
in it can be started and nothing new can be made in it. The server in it is
marked too (`servers.suspended_at`), which is what its machine is told.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-06 18:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)
_STATUSES = ("pending", "active", "past_due", "suspended", "ending", "ended", "failed",
             "cancelled")


def upgrade() -> None:
    op.add_column('allowances', sa.Column('suspended_at', _TS, nullable=True))
    op.add_column('servers', sa.Column('suspended_at', _TS, nullable=True))
    with op.batch_alter_table('subscriptions') as batch:
        for name in ('unpaid_since', 'suspend_at', 'warn_at', 'delete_at',
                     'suspended_at', 'warned_at', 'ended_at', 'checked_at'):
            batch.add_column(sa.Column(name, _TS, nullable=True))
        batch.add_column(sa.Column('unpaid_why', sa.String(length=16), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('latest_invoice_id', sa.String(length=64),
                                   nullable=True))
        batch.add_column(sa.Column('note', sa.String(length=300), nullable=False,
                                   server_default=''))
        batch.create_check_constraint(
            'ck_subscriptions_status',
            "status IN (" + ", ".join(f"'{s}'" for s in _STATUSES) + ")")
        # The dates come as a set, in order, or not at all.
        batch.create_check_constraint(
            'ck_subscriptions_clock',
            "(unpaid_since IS NULL AND suspend_at IS NULL AND warn_at IS NULL "
            "AND delete_at IS NULL) OR (unpaid_since IS NOT NULL AND suspend_at IS NOT NULL "
            "AND warn_at IS NOT NULL AND delete_at IS NOT NULL "
            "AND suspend_at <= warn_at AND warn_at <= delete_at)")
        batch.create_index('ix_subscriptions_status', ['status'])


def downgrade() -> None:
    with op.batch_alter_table('subscriptions') as batch:
        batch.drop_index('ix_subscriptions_status')
        batch.drop_constraint('ck_subscriptions_clock', type_='check')
        batch.drop_constraint('ck_subscriptions_status', type_='check')
        for name in ('note', 'latest_invoice_id', 'unpaid_why', 'checked_at', 'ended_at',
                     'warned_at', 'suspended_at', 'delete_at', 'warn_at', 'suspend_at',
                     'unpaid_since'):
            batch.drop_column(name)
    with op.batch_alter_table('servers') as batch:
        batch.drop_column('suspended_at')
    with op.batch_alter_table('allowances') as batch:
        batch.drop_column('suspended_at')
