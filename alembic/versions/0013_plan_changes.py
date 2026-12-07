"""Plan changes: a bigger plan, a smaller one, another price.

Each change of what a subscription pays for is a row (`plan_changes`):
what it was, what it becomes, what it came to, and what became of it. An
upgrade holds its extra memory in a hold (`hold_id`) until its charge has
gone through; a downgrade or a move waits for the renewal (`applies_at`).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-07 06:00:00
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)
_ID = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        'plan_changes',
        sa.Column('id', _ID, primary_key=True, autoincrement=True),
        sa.Column('number', sa.String(length=24), nullable=False, unique=True),
        sa.Column('subscription_id', _ID, sa.ForeignKey(
            'subscriptions.id', name='fk_plan_changes_subscription_id_subscriptions',
            ondelete='CASCADE'), nullable=False),
        sa.Column('mode', sa.String(length=4), nullable=False),
        sa.Column('kind', sa.String(length=8), nullable=False),
        sa.Column('state', sa.String(length=12), nullable=False),
        sa.Column('by', sa.String(length=80), nullable=False),
        sa.Column('from_price_id', _ID, sa.ForeignKey(
            'plan_prices.id', name='fk_plan_changes_from_price_id_plan_prices',
            ondelete='SET NULL'), nullable=True),
        sa.Column('to_plan_id', _ID, sa.ForeignKey(
            'plans.id', name='fk_plan_changes_to_plan_id_plans', ondelete='SET NULL'),
            nullable=True),
        sa.Column('to_price_id', _ID, sa.ForeignKey(
            'plan_prices.id', name='fk_plan_changes_to_price_id_plan_prices',
            ondelete='SET NULL'), nullable=True),
        sa.Column('plan', _JSON, nullable=False),
        sa.Column('was', _JSON, nullable=False),
        sa.Column('currency', sa.String(length=3), nullable=False),
        sa.Column('term', sa.String(length=16), nullable=False),
        sa.Column('list_minor', sa.BigInteger(), nullable=False),
        sa.Column('discount_minor', sa.BigInteger(), nullable=False),
        sa.Column('due_minor', sa.BigInteger(), nullable=True),
        sa.Column('extra_mb', sa.Integer(), nullable=False),
        sa.Column('stripe_price', sa.String(length=64), nullable=False),
        sa.Column('stripe_coupon', sa.String(length=64), nullable=True),
        sa.Column('invoice_id', sa.String(length=64), nullable=True),
        sa.Column('prorate_at', _TS, nullable=True),
        sa.Column('hold_id', _ID, sa.ForeignKey(
            'allowances.id', name='fk_plan_changes_hold_id_allowances', ondelete='SET NULL'),
            nullable=True),
        sa.Column('pay_until', _TS, nullable=True),
        sa.Column('applies_at', _TS, nullable=True),
        sa.Column('checked_at', _TS, nullable=True),
        sa.Column('why', sa.String(length=300), nullable=False),
        sa.Column('ip', sa.String(length=64), nullable=False),
        sa.Column('created_at', _TS, nullable=False, server_default=sa.func.now()),
        sa.Column('done_at', _TS, nullable=True),
        sa.CheckConstraint("mode IN ('test', 'live')", name='ck_plan_changes_mode'),
        sa.CheckConstraint("kind IN ('up', 'down', 'price')", name='ck_plan_changes_kind'),
        sa.CheckConstraint(
            "state IN ('quoted', 'paying', 'waiting', 'applying', 'done', 'failed', "
            "'withdrawn')", name='ck_plan_changes_state'))
    op.create_index('ix_plan_changes_subscription_state', 'plan_changes',
                    ['subscription_id', 'state'])
    op.create_index('ix_plan_changes_state', 'plan_changes', ['state'])


def downgrade() -> None:
    op.drop_index('ix_plan_changes_state', table_name='plan_changes')
    op.drop_index('ix_plan_changes_subscription_state', table_name='plan_changes')
    op.drop_table('plan_changes')
