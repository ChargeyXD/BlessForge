"""Front doors: which address a session belongs to, the two kinds of
account, and the owner.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-05 09:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Every session that exists was opened at the one panel there was.
    op.add_column('sessions', sa.Column('door', sa.String(length=16), nullable=False,
                                        server_default='panel'))
    # Every account that exists was made by an admin, for the house.
    op.add_column('users', sa.Column('realm', sa.String(length=16), nullable=False,
                                     server_default='house'))
    op.add_column('users', sa.Column('owner', sa.Boolean(), nullable=False,
                                     server_default=sa.false()))
    # The owner is whoever has been admin longest: on every install so far
    # that is the first-run account, or the person it was handed to. Without
    # one, nobody could open the config panel after this upgrade.
    users = sa.table('users', sa.column('id', sa.BigInteger), sa.column('role', sa.String),
                     sa.column('disabled', sa.Boolean), sa.column('owner', sa.Boolean))
    conn = op.get_bind()
    first = conn.execute(
        sa.select(sa.func.min(users.c.id))
        .where(users.c.role == 'admin', users.c.disabled.is_(False))).scalar()
    if first is None:
        first = conn.execute(
            sa.select(sa.func.min(users.c.id)).where(users.c.role == 'admin')).scalar()
    if first is not None:
        conn.execute(users.update().where(users.c.id == first).values(owner=True))


def downgrade() -> None:
    with op.batch_alter_table('users') as batch:
        batch.drop_column('owner')
        batch.drop_column('realm')
    with op.batch_alter_table('sessions') as batch:
        batch.drop_column('door')
