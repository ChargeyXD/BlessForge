"""Orders: what was agreed, the room held for it, and money going back.

`orders` is the record of a sale: written when a customer presses "Pay",
before Stripe is asked for anything, with the plan and the price as they
were at that moment. `refunds` is money going back for one, written as
"due" in the same transaction as the reason for it.

The rest is what an order needs from tables that were already there:

  * room can be a HOLD (`allowances.hold_until`): kept for an order that has
    not been paid for yet, counted against the pool like any other room;
  * a subscription says which of Stripe's two worlds it lives in, which
    order it began with and which room it pays for;
  * a coupon says how many payments it comes off (existing ones: the first
    only, which is what a coupon had meant until now);
  * a customer's billing identity can be marked as a tester's, or as one
    that may not order.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-06 14:00:00
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')
_TS = sa.DateTime(timezone=True)
_NOW = sa.text('now()')
_JSON = sa.JSON().with_variant(postgresql.JSONB(), 'postgresql')


def upgrade() -> None:
    op.add_column('allowances', sa.Column('hold_until', _TS, nullable=True))
    op.add_column('coupons', sa.Column('payments', sa.Integer(), nullable=False,
                                       server_default='1'))
    op.add_column('customers', sa.Column('tester', sa.Boolean(), nullable=False,
                                         server_default=sa.false()))
    op.add_column('customers', sa.Column('flagged_at', _TS, nullable=True))
    op.add_column('customers', sa.Column('flag_note', sa.String(length=200),
                                         nullable=False, server_default=''))

    op.create_table('orders',
    sa.Column('id', _ID, autoincrement=True, nullable=False),
    sa.Column('number', sa.String(length=24), nullable=False),
    sa.Column('user_id', _ID, nullable=True),
    sa.Column('mode', sa.String(length=4), nullable=False),
    sa.Column('state', sa.String(length=20), nullable=False),
    sa.Column('plan_id', _ID, nullable=False),
    sa.Column('price_id', _ID, nullable=False),
    sa.Column('plan', _JSON, nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('term', sa.String(length=16), nullable=False),
    sa.Column('list_minor', sa.BigInteger(), nullable=False),
    sa.Column('discount_minor', sa.BigInteger(), nullable=False),
    sa.Column('tax_inclusive', sa.Boolean(), nullable=False),
    sa.Column('tax_minor', sa.BigInteger(), nullable=True),
    sa.Column('paid_minor', sa.BigInteger(), nullable=True),
    sa.Column('coupon_id', _ID, nullable=True),
    sa.Column('coupon', _JSON, nullable=True),
    sa.Column('country', sa.String(length=2), nullable=False),
    sa.Column('region', sa.String(length=32), nullable=True),
    sa.Column('node_id', sa.String(length=64), nullable=True),
    sa.Column('allowance_id', _ID, nullable=True),
    sa.Column('hold_until', _TS, nullable=True),
    sa.Column('checkout_session_id', sa.String(length=128), nullable=True),
    sa.Column('stripe_invoice_id', sa.String(length=64), nullable=True),
    sa.Column('ip', sa.String(length=64), nullable=False),
    sa.Column('created_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('paid_at', _TS, nullable=True),
    sa.Column('closed_at', _TS, nullable=True),
    sa.Column('checked_at', _TS, nullable=True),
    sa.Column('note', sa.String(length=300), nullable=False),
    sa.CheckConstraint("mode IN ('test', 'live')", name='ck_orders_mode'),
    sa.CheckConstraint("state IN ('awaiting_payment', 'paid', 'expired', "
                       "'setup_failed', 'refunded')", name='ck_orders_state'),
    sa.CheckConstraint("list_minor >= 0 AND discount_minor >= 0 "
                       "AND discount_minor <= list_minor", name='ck_orders_amounts'),
    sa.ForeignKeyConstraint(['allowance_id'], ['allowances.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['coupon_id'], ['coupons.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['node_id'], ['nodes.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['plan_id'], ['plans.id']),
    sa.ForeignKeyConstraint(['price_id'], ['plan_prices.id']),
    sa.ForeignKeyConstraint(['region'], ['regions.code'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('checkout_session_id'),
    sa.UniqueConstraint('number')
    )
    op.create_index('ix_orders_user_id_state', 'orders', ['user_id', 'state'])
    op.create_index('ix_orders_state_hold_until', 'orders', ['state', 'hold_until'])

    op.create_table('refunds',
    sa.Column('id', _ID, autoincrement=True, nullable=False),
    sa.Column('mode', sa.String(length=4), nullable=False),
    sa.Column('order_id', _ID, nullable=False),
    sa.Column('reason', sa.String(length=32), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('amount_minor', sa.BigInteger(), nullable=True),
    sa.Column('started_by', _ID, nullable=True),
    sa.Column('state', sa.String(length=8), nullable=False),
    sa.Column('credit_note_id', sa.String(length=64), nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('note', sa.String(length=300), nullable=False),
    sa.Column('created_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('done_at', _TS, nullable=True),
    sa.CheckConstraint("mode IN ('test', 'live')", name='ck_refunds_mode'),
    sa.CheckConstraint("state IN ('due', 'done', 'failed')", name='ck_refunds_state'),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id']),
    sa.ForeignKeyConstraint(['started_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('credit_note_id')
    )
    op.create_index('ix_refunds_order_id', 'refunds', ['order_id'])
    op.create_index('ix_refunds_state', 'refunds', ['state'])

    # Nothing has ever written a subscription: every one that will exist is
    # made by an order, in a mode.
    with op.batch_alter_table('subscriptions') as batch:
        batch.add_column(sa.Column('mode', sa.String(length=4), nullable=False,
                                   server_default='test'))
        batch.add_column(sa.Column('stripe_status', sa.String(length=24), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('order_id', _ID, nullable=True))
        batch.add_column(sa.Column('price_id', _ID, nullable=True))
        batch.add_column(sa.Column('allowance_id', _ID, nullable=True))
        batch.create_check_constraint('ck_subscriptions_mode', "mode IN ('test', 'live')")
        batch.create_foreign_key('fk_subscriptions_order_id_orders', 'orders',
                                 ['order_id'], ['id'], ondelete='SET NULL')
        batch.create_foreign_key('fk_subscriptions_price_id_plan_prices', 'plan_prices',
                                 ['price_id'], ['id'])
        batch.create_foreign_key('fk_subscriptions_allowance_id_allowances', 'allowances',
                                 ['allowance_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    with op.batch_alter_table('subscriptions') as batch:
        batch.drop_constraint('fk_subscriptions_allowance_id_allowances', type_='foreignkey')
        batch.drop_constraint('fk_subscriptions_price_id_plan_prices', type_='foreignkey')
        batch.drop_constraint('fk_subscriptions_order_id_orders', type_='foreignkey')
        batch.drop_constraint('ck_subscriptions_mode', type_='check')
        for column in ('allowance_id', 'price_id', 'order_id', 'stripe_status', 'mode'):
            batch.drop_column(column)
    op.drop_index('ix_refunds_state', table_name='refunds')
    op.drop_index('ix_refunds_order_id', table_name='refunds')
    op.drop_table('refunds')
    op.drop_index('ix_orders_state_hold_until', table_name='orders')
    op.drop_index('ix_orders_user_id_state', table_name='orders')
    op.drop_table('orders')
    with op.batch_alter_table('customers') as batch:
        batch.drop_column('flag_note')
        batch.drop_column('flagged_at')
        batch.drop_column('tester')
    with op.batch_alter_table('coupons') as batch:
        batch.drop_column('payments')
    with op.batch_alter_table('allowances') as batch:
        batch.drop_column('hold_until')
