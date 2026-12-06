"""Money going back: refunds per invoice, withdrawals, disputes.

A refund (`refunds`) is now one credit note against one of Stripe's
invoices, for one subscription, with what is to go back and whether the
subscription ends with it; one made in Stripe's own dashboard is recorded
by its refund's id. A withdrawal under the EU's 14-day rule is kept as the
statement that was sent (`withdrawals`). A chargeback, an inquiry or a
card network's fraud warning is a row of `disputes`, and a subscription
whose payment is disputed says since when (`subscriptions.disputed_at`).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-07 12:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)
_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    with op.batch_alter_table('refunds') as batch:
        batch.add_column(sa.Column('subscription_id', _ID, nullable=True))
        batch.add_column(sa.Column('invoice_id', sa.String(length=64), nullable=True))
        batch.add_column(sa.Column('asked_minor', sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column('ends', sa.Boolean(), nullable=False,
                                   server_default=sa.false()))
        batch.add_column(sa.Column('stripe_refund_id', sa.String(length=64), nullable=True))
        batch.add_column(sa.Column('stripe_status', sa.String(length=16), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('detail', sa.String(length=300), nullable=False,
                                   server_default=''))
        batch.create_foreign_key('fk_refunds_subscription_id_subscriptions', 'subscriptions',
                                 ['subscription_id'], ['id'], ondelete='SET NULL')
        batch.create_unique_constraint('uq_refunds_stripe_refund_id', ['stripe_refund_id'])
        batch.create_check_constraint('ck_refunds_asked',
                                      'asked_minor IS NULL OR asked_minor >= 0')
    op.create_index('ix_refunds_subscription', 'refunds', ['subscription_id'])
    op.create_index('ix_refunds_invoice', 'refunds', ['invoice_id'])

    with op.batch_alter_table('subscriptions') as batch:
        batch.add_column(sa.Column('disputed_at', _TS, nullable=True))

    op.create_table(
        'withdrawals',
        sa.Column('id', _ID, primary_key=True, autoincrement=True),
        sa.Column('mode', sa.String(length=4), nullable=False),
        sa.Column('subscription_id', _ID, sa.ForeignKey(
            'subscriptions.id', name='fk_withdrawals_subscription_id_subscriptions',
            ondelete='SET NULL'), nullable=True),
        sa.Column('order_id', _ID, sa.ForeignKey(
            'orders.id', name='fk_withdrawals_order_id_orders'), nullable=False),
        sa.Column('user_id', _ID, sa.ForeignKey(
            'users.id', name='fk_withdrawals_user_id_users', ondelete='SET NULL'),
            nullable=True),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('contract', sa.String(length=64), nullable=False),
        sa.Column('email', sa.String(length=254), nullable=False),
        sa.Column('statement', sa.Text(), nullable=False),
        sa.Column('received_at', _TS, nullable=False),
        sa.Column('confirmed_at', _TS, nullable=True),
        sa.Column('rule', sa.String(length=8), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('paid_minor', sa.BigInteger(), nullable=False),
        sa.Column('refund_minor', sa.BigInteger(), nullable=False),
        sa.Column('worked', sa.String(length=300), nullable=False),
        sa.Column('ip', sa.String(length=64), nullable=False),
        sa.CheckConstraint("mode IN ('test', 'live')", name='ck_withdrawals_mode'),
        sa.CheckConstraint("rule IN ('full', 'deduct')", name='ck_withdrawals_rule'),
        sa.UniqueConstraint('subscription_id', name='uq_withdrawals_subscription'))
    op.create_index('ix_withdrawals_order_id', 'withdrawals', ['order_id'])

    op.create_table(
        'disputes',
        sa.Column('id', _ID, primary_key=True, autoincrement=True),
        sa.Column('mode', sa.String(length=4), nullable=False),
        sa.Column('kind', sa.String(length=8), nullable=False),
        sa.Column('stripe_id', sa.String(length=64), nullable=False),
        sa.Column('subscription_id', _ID, sa.ForeignKey(
            'subscriptions.id', name='fk_disputes_subscription_id_subscriptions',
            ondelete='SET NULL'), nullable=True),
        sa.Column('customer_id', _ID, sa.ForeignKey(
            'customers.id', name='fk_disputes_customer_id_customers', ondelete='SET NULL'),
            nullable=True),
        sa.Column('invoice_id', sa.String(length=64), nullable=True),
        sa.Column('payment_id', sa.String(length=64), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('reason', sa.String(length=40), nullable=False),
        sa.Column('status', sa.String(length=32), nullable=False),
        sa.Column('due_by', _TS, nullable=True),
        sa.Column('held', sa.String(length=12), nullable=False),
        sa.Column('opened_at', _TS, nullable=False, server_default=sa.func.now()),
        sa.Column('closed_at', _TS, nullable=True),
        sa.Column('note', sa.String(length=300), nullable=False),
        sa.CheckConstraint("mode IN ('test', 'live')", name='ck_disputes_mode'),
        sa.CheckConstraint("kind IN ('dispute', 'warning')", name='ck_disputes_kind'),
        sa.UniqueConstraint('mode', 'stripe_id', name='uq_disputes_mode_stripe'))
    op.create_index('ix_disputes_subscription', 'disputes', ['subscription_id'])


def downgrade() -> None:
    op.drop_index('ix_disputes_subscription', table_name='disputes')
    op.drop_table('disputes')
    op.drop_index('ix_withdrawals_order_id', table_name='withdrawals')
    op.drop_table('withdrawals')
    with op.batch_alter_table('subscriptions') as batch:
        batch.drop_column('disputed_at')
    op.drop_index('ix_refunds_invoice', table_name='refunds')
    op.drop_index('ix_refunds_subscription', table_name='refunds')
    with op.batch_alter_table('refunds') as batch:
        batch.drop_constraint('ck_refunds_asked', type_='check')
        batch.drop_constraint('uq_refunds_stripe_refund_id', type_='unique')
        batch.drop_constraint('fk_refunds_subscription_id_subscriptions',
                              type_='foreignkey')
        for name in ('detail', 'stripe_status', 'stripe_refund_id', 'ends', 'asked_minor',
                     'invoice_id', 'subscription_id'):
            batch.drop_column(name)
