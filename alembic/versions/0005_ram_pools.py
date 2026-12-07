"""RAM pools: when a machine's split was set, and how CPU is shared.

The sizes themselves have been columns since 0001 (reserved_ram_mb,
headroom_ram_mb, house_reserve_ram_mb) and nothing read them. What was
missing is the difference between "the house pool is 0" and "nobody has set
a split": a machine with no split behaves exactly as it always has, and
nothing on it can be sold.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-05 12:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # NULL: no split. Every machine that exists has none.
    op.add_column('nodes', sa.Column('pools_set_at', sa.DateTime(timezone=True), nullable=True))
    # The commercial pool's CPU weight against the house's 100, for when the
    # machine is busy. 200: sold servers get two shares to the house's one.
    op.add_column('nodes', sa.Column('commercial_cpu_weight', sa.Integer(), nullable=False,
                                     server_default='200'))


def downgrade() -> None:
    with op.batch_alter_table('nodes') as batch:
        batch.drop_column('commercial_cpu_weight')
        batch.drop_column('pools_set_at')
