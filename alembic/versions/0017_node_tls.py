"""Mutual TLS to the node agents: which certificate each node was given.

`nodes.tls_fingerprint` is the SHA-256 of the certificate last issued to the
node's agent by the panel's own authority (app/nodetls.py), blank for a node
that is not reached that way; `nodes.tls_expires_at` is when it ends.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-07 12:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('nodes') as batch:
        batch.add_column(sa.Column('tls_fingerprint', sa.String(length=64), nullable=False,
                                   server_default=''))
        batch.add_column(sa.Column('tls_expires_at', sa.DateTime(timezone=True),
                                   nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('nodes') as batch:
        batch.drop_column('tls_expires_at')
        batch.drop_column('tls_fingerprint')
