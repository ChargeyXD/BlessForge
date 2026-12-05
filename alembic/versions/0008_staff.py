"""Staff: a password somebody else chose stops working if it is not replaced.

The owner makes billing and support accounts at the config address
(app/staff.py). Such an account starts with a password the program made up,
shown to the owner once and passed on by hand; the first thing it does is
make the holder choose their own. Until then it is a working key that
somebody other than its user has seen, so it gets an end:
`users.password_expires_at`. It is only ever set together with "must
change", and is cleared the moment the holder sets a password.

Nothing that exists changes meaning: no password in the table expires.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-06 00:30:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('users', sa.Column('password_expires_at', sa.DateTime(timezone=True),
                                     nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('users') as batch:
        batch.drop_column('password_expires_at')
