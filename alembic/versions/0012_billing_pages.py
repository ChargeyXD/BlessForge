"""Billing pages: invoice copies, the card on file, cancelling, kept servers.

A subscription can be set to end (`ends_at`), and says what it is paid
with (`pay_method`, as the customer is shown it). Each of Stripe's invoices
for it has a copy here (`invoices`), for the customer's Billing page and,
later, the dashboard's revenue.

A server whose subscription was cancelled is KEPT for a while
(`servers.shelved_at`, `kept_until`): stopped, its files on its machine,
its memory back in the pool. An order can bring it back (`orders.bring_back`).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-06 22:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)
_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    with op.batch_alter_table('servers') as batch:
        for name in ('shelved_at', 'kept_until', 'shelf_warned_at'):
            batch.add_column(sa.Column(name, _TS, nullable=True))
        batch.create_check_constraint(
            'ck_servers_shelf',
            "(shelved_at IS NULL AND kept_until IS NULL) OR "
            "(shelved_at IS NOT NULL AND kept_until IS NOT NULL "
            "AND suspended_at IS NOT NULL)")
    with op.batch_alter_table('subscriptions') as batch:
        batch.add_column(sa.Column('ends_at', _TS, nullable=True))
        batch.add_column(sa.Column('pay_method_id', sa.String(length=64), nullable=True))
        batch.add_column(sa.Column('pay_method', sa.String(length=60), nullable=False,
                                   server_default=''))
    with op.batch_alter_table('orders') as batch:
        batch.add_column(sa.Column('bring_back', sa.String(length=36), nullable=True))
    op.create_table(
        'invoices',
        sa.Column('id', _ID, primary_key=True, autoincrement=True),
        sa.Column('mode', sa.String(length=4), nullable=False),
        sa.Column('customer_id', _ID, sa.ForeignKey(
            'customers.id', name='fk_invoices_customer_id_customers', ondelete='SET NULL'),
            nullable=True),
        sa.Column('subscription_id', _ID, sa.ForeignKey(
            'subscriptions.id', name='fk_invoices_subscription_id_subscriptions',
            ondelete='SET NULL'), nullable=True),
        sa.Column('stripe_invoice_id', sa.String(length=64), nullable=False),
        sa.Column('number', sa.String(length=64), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('reason', sa.String(length=40), nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('before_tax_minor', sa.BigInteger(), nullable=False),
        sa.Column('tax_minor', sa.BigInteger(), nullable=False),
        sa.Column('total_minor', sa.BigInteger(), nullable=False),
        sa.Column('paid_minor', sa.BigInteger(), nullable=False),
        sa.Column('credited_minor', sa.BigInteger(), nullable=False),
        sa.Column('issued_at', _TS, nullable=True),
        sa.Column('paid_at', _TS, nullable=True),
        sa.Column('created_at', _TS, nullable=False),
        sa.Column('updated_at', _TS, nullable=False),
        sa.UniqueConstraint('mode', 'stripe_invoice_id', name='uq_invoices_mode_stripe'),
        sa.CheckConstraint("mode IN ('test', 'live')", name='ck_invoices_mode'),
        sa.CheckConstraint("status IN ('draft', 'open', 'paid', 'void', 'uncollectible')",
                           name='ck_invoices_status'))
    op.create_index('ix_invoices_customer_issued', 'invoices', ['customer_id', 'issued_at'])
    op.create_index('ix_invoices_subscription', 'invoices', ['subscription_id'])


def downgrade() -> None:
    op.drop_index('ix_invoices_subscription', table_name='invoices')
    op.drop_index('ix_invoices_customer_issued', table_name='invoices')
    op.drop_table('invoices')
    with op.batch_alter_table('orders') as batch:
        batch.drop_column('bring_back')
    with op.batch_alter_table('subscriptions') as batch:
        for name in ('pay_method', 'pay_method_id', 'ends_at'):
            batch.drop_column(name)
    with op.batch_alter_table('servers') as batch:
        batch.drop_constraint('ck_servers_shelf', type_='check')
        for name in ('shelf_warned_at', 'kept_until', 'shelved_at'):
            batch.drop_column(name)
