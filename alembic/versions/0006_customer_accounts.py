"""Customer accounts: emailed links, outgoing mail, throttles, allowances.

`users` has carried `realm`, `email` and `email_verified_at` since the
front doors (0004); what a customer account needs on top is everything
around it. An account is made by whoever holds the mailbox, from a link
(account_tokens), which has to be sent (outbound_mail) and must not be
askable for without limit (throttles). And a customer can make a server
only inside room the owner has given them (allowances).

Four new tables, and one column: the audit log learns which address a
thing happened at, so the panel's log can keep to the panel.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-05 18:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')
_TS = sa.DateTime(timezone=True)
_NOW = sa.text('now()')


def upgrade() -> None:
    # Blank for everything already there: it all happened at the one panel.
    op.add_column('audit_log', sa.Column('door', sa.String(length=16), nullable=False,
                                         server_default=''))

    op.create_table('account_tokens',
    sa.Column('id', _ID, autoincrement=True, nullable=False),
    sa.Column('purpose', sa.String(length=16), nullable=False),
    sa.Column('token_sha256', sa.String(length=64), nullable=False),
    sa.Column('email', sa.String(length=254), nullable=False),
    sa.Column('user_id', _ID, nullable=True),
    sa.Column('invited_by', _ID, nullable=True),
    sa.Column('created_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('expires_at', _TS, nullable=False),
    sa.Column('used_at', _TS, nullable=True),
    sa.Column('ip', sa.String(length=64), nullable=False),
    sa.ForeignKeyConstraint(['invited_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token_sha256')
    )
    op.create_index(op.f('ix_account_tokens_email'), 'account_tokens', ['email'], unique=False)
    op.create_index(op.f('ix_account_tokens_expires_at'), 'account_tokens', ['expires_at'], unique=False)
    op.create_index(op.f('ix_account_tokens_user_id'), 'account_tokens', ['user_id'], unique=False)

    op.create_table('outbound_mail',
    sa.Column('id', _ID, autoincrement=True, nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('to_addr', sa.String(length=254), nullable=False),
    sa.Column('subject', sa.String(length=200), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('created_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('next_try_at', _TS, nullable=True),
    sa.Column('claimed_until', _TS, nullable=True),
    sa.Column('attempts', sa.Integer(), nullable=False),
    sa.Column('sent_at', _TS, nullable=True),
    sa.Column('failed_at', _TS, nullable=True),
    sa.Column('error', sa.String(length=200), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_outbound_mail_next_try_at'), 'outbound_mail', ['next_try_at'], unique=False)

    op.create_table('throttles',
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('count', sa.Integer(), nullable=False),
    sa.Column('window_start', _TS, nullable=False),
    sa.Column('until', _TS, nullable=True),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_index(op.f('ix_throttles_until'), 'throttles', ['until'], unique=False)

    op.create_table('allowances',
    sa.Column('id', _ID, autoincrement=True, nullable=False),
    sa.Column('user_id', _ID, nullable=False),
    sa.Column('node_id', sa.String(length=64), nullable=True),
    sa.Column('memory_mb', sa.Integer(), nullable=False),
    sa.Column('note', sa.String(length=200), nullable=False),
    sa.Column('granted_by', _ID, nullable=True),
    sa.Column('created_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('revoked_at', _TS, nullable=True),
    sa.Column('server_id', sa.String(length=36), nullable=True),
    sa.ForeignKeyConstraint(['granted_by'], ['users.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['node_id'], ['nodes.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['server_id'], ['servers.uuid'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('server_id')
    )
    op.create_index(op.f('ix_allowances_node_id'), 'allowances', ['node_id'], unique=False)
    op.create_index(op.f('ix_allowances_user_id'), 'allowances', ['user_id'], unique=False)


def downgrade() -> None:
    op.drop_table('allowances')
    op.drop_table('throttles')
    op.drop_table('outbound_mail')
    op.drop_table('account_tokens')
    with op.batch_alter_table('audit_log') as batch:
        batch.drop_column('door')
