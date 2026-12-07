"""Support: tickets, their messages, staff's grants, the log a customer
reads, reports of abuse, and a server held for abuse.

The first schema made `tickets`, `ticket_messages`, `access_grants` and
`notices` before anything used them, in shapes that the support address
(app/support.py, app/abuse.py) does not fit. Nothing has ever written them,
so they are made again here, as the support address needs them. If one of
them has a row after all, this refuses to run rather than drop it.

`support_log` is new: what staff did on a customer's server, in the words
the customer reads. `servers.held_at` and `servers.held_why` hold a server
stopped for abuse, apart from a missed payment's `suspended_at`.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-07 09:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None

ID = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')
TS = sa.DateTime(timezone=True)


def _empty(*tables: str) -> None:
    conn = op.get_bind()
    for table in tables:
        rows = conn.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar()
        if rows:
            raise RuntimeError(
                f"{table} has {rows} row(s); this migration would drop them. Nothing in "
                "BlessForge writes that table before this version: look at where they "
                "came from before migrating.")


def upgrade() -> None:
    _empty('ticket_messages', 'access_grants', 'tickets', 'notices')
    op.drop_index('ix_ticket_messages_ticket_id', table_name='ticket_messages')
    op.drop_table('ticket_messages')
    op.drop_index('ix_access_grants_ticket_id', table_name='access_grants')
    op.drop_table('access_grants')
    op.drop_index('ix_tickets_user_id', table_name='tickets')
    op.drop_table('tickets')
    op.drop_table('notices')

    op.create_table(
        'tickets',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('number', sa.String(length=16), nullable=False),
        sa.Column('user_id', ID, nullable=False),
        sa.Column('server_id', sa.String(length=36), nullable=True),
        sa.Column('category', sa.String(length=16), nullable=False),
        sa.Column('subject', sa.String(length=120), nullable=False),
        sa.Column('status', sa.String(length=12), nullable=False),
        sa.Column('priority', sa.String(length=8), nullable=False),
        sa.Column('assignee_id', ID, nullable=True),
        sa.Column('asked_level', sa.String(length=8), nullable=False, server_default=''),
        sa.Column('created_at', TS, server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False),
        sa.Column('updated_at', TS, nullable=False),
        sa.Column('closed_at', TS, nullable=True),
        sa.Column('closed_by', sa.String(length=16), nullable=False, server_default=''),
        sa.CheckConstraint("status IN ('open', 'answered', 'closed')",
                           name='ck_tickets_status'),
        sa.CheckConstraint("priority IN ('low', 'normal', 'high', 'urgent')",
                           name='ck_tickets_priority'),
        sa.CheckConstraint("category IN ('server', 'billing', 'account', 'other')",
                           name='ck_tickets_category'),
        sa.CheckConstraint("(status = 'closed') = (closed_at IS NOT NULL)",
                           name='ck_tickets_closed'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['server_id'], ['servers.uuid'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['assignee_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('number'))
    op.create_index('ix_tickets_user_id', 'tickets', ['user_id'])
    op.create_index('ix_tickets_status_updated', 'tickets', ['status', 'updated_at'])

    op.create_table(
        'ticket_messages',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('ticket_id', ID, nullable=False),
        sa.Column('author_id', ID, nullable=True),
        sa.Column('author_kind', sa.String(length=8), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('internal', sa.Boolean(), nullable=False),
        sa.Column('created_at', TS, server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False),
        sa.CheckConstraint("author_kind IN ('customer', 'staff', 'system')",
                           name='ck_ticket_messages_author'),
        sa.CheckConstraint("NOT internal OR author_kind <> 'customer'",
                           name='ck_ticket_messages_internal'),
        sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['author_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_ticket_messages_ticket_id', 'ticket_messages', ['ticket_id'])

    op.create_table(
        'access_grants',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('ticket_id', ID, nullable=True),
        sa.Column('server_id', sa.String(length=36), nullable=False),
        sa.Column('level', sa.String(length=8), nullable=False),
        sa.Column('granted_by', ID, nullable=True),
        sa.Column('emergency', sa.Boolean(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False, server_default=''),
        sa.Column('created_at', TS, server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False),
        sa.Column('expires_at', TS, nullable=False),
        sa.Column('ended_at', TS, nullable=True),
        sa.Column('ended_why', sa.String(length=16), nullable=False, server_default=''),
        sa.CheckConstraint("level IN ('console', 'files', 'full')",
                           name='ck_access_grants_level'),
        sa.CheckConstraint("emergency OR ticket_id IS NOT NULL",
                           name='ck_access_grants_ticket'),
        sa.CheckConstraint("NOT emergency OR reason <> ''", name='ck_access_grants_reason'),
        sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['server_id'], ['servers.uuid'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['granted_by'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_access_grants_ticket_id', 'access_grants', ['ticket_id'])
    op.create_index('ix_access_grants_server', 'access_grants', ['server_id', 'ended_at'])

    op.create_table(
        'support_log',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('customer_id', ID, nullable=False),
        sa.Column('server_id', sa.String(length=36), nullable=False, server_default=''),
        sa.Column('server_name', sa.String(length=120), nullable=False, server_default=''),
        sa.Column('ticket_id', ID, nullable=True),
        sa.Column('grant_id', ID, nullable=True),
        sa.Column('actor', sa.String(length=64), nullable=False),
        sa.Column('words', sa.Text(), nullable=False),
        sa.Column('at', TS, nullable=False),
        sa.ForeignKeyConstraint(['customer_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['grant_id'], ['access_grants.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_support_log_customer_at', 'support_log', ['customer_id', 'at'])

    op.create_table(
        'notices',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('number', sa.String(length=16), nullable=False),
        sa.Column('category', sa.String(length=24), nullable=False),
        sa.Column('target', sa.String(length=300), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('reporter_name', sa.String(length=120), nullable=False, server_default=''),
        sa.Column('reporter_email', sa.String(length=254), nullable=False, server_default=''),
        sa.Column('server_id', sa.String(length=36), nullable=True),
        sa.Column('state', sa.String(length=12), nullable=False),
        sa.Column('decision', sa.String(length=16), nullable=True),
        sa.Column('statement', sa.Text(), nullable=False, server_default=''),
        sa.Column('ground', sa.String(length=8), nullable=False, server_default=''),
        sa.Column('decided_by', ID, nullable=True),
        sa.Column('created_at', TS, server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False),
        sa.Column('decided_at', TS, nullable=True),
        sa.Column('released_at', TS, nullable=True),
        sa.CheckConstraint("state IN ('new', 'decided')", name='ck_notices_state'),
        sa.CheckConstraint("decision IS NULL OR decision IN ('no_action', 'warned', 'held')",
                           name='ck_notices_decision'),
        sa.CheckConstraint("(state = 'decided') = (decision IS NOT NULL)",
                           name='ck_notices_decided'),
        sa.CheckConstraint("ground IN ('', 'law', 'terms')", name='ck_notices_ground'),
        sa.ForeignKeyConstraint(['server_id'], ['servers.uuid'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['decided_by'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('number'))
    op.create_index('ix_notices_state_created', 'notices', ['state', 'created_at'])

    with op.batch_alter_table('servers') as batch:
        batch.add_column(sa.Column('held_at', TS, nullable=True))
        batch.add_column(sa.Column('held_why', sa.Text(), nullable=False, server_default=''))


def downgrade() -> None:
    with op.batch_alter_table('servers') as batch:
        batch.drop_column('held_why')
        batch.drop_column('held_at')
    op.drop_index('ix_notices_state_created', table_name='notices')
    op.drop_table('notices')
    op.drop_index('ix_support_log_customer_at', table_name='support_log')
    op.drop_table('support_log')
    op.drop_index('ix_access_grants_server', table_name='access_grants')
    op.drop_index('ix_access_grants_ticket_id', table_name='access_grants')
    op.drop_table('access_grants')
    op.drop_index('ix_ticket_messages_ticket_id', table_name='ticket_messages')
    op.drop_table('ticket_messages')
    op.drop_index('ix_tickets_status_updated', table_name='tickets')
    op.drop_index('ix_tickets_user_id', table_name='tickets')
    op.drop_table('tickets')
    # The first schema's shapes, empty, as 0001 made them.
    op.create_table(
        'notices',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('reporter', sa.JSON(), nullable=False),
        sa.Column('target', sa.String(length=200), nullable=False),
        sa.Column('category', sa.String(length=32), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('decision', sa.String(length=32), nullable=True),
        sa.Column('statement_of_reasons', sa.Text(), nullable=True),
        sa.Column('created_at', TS, server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False),
        sa.Column('decided_at', TS, nullable=True),
        sa.PrimaryKeyConstraint('id'))
    op.create_table(
        'tickets',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('user_id', ID, nullable=False),
        sa.Column('server_id', sa.String(length=36), nullable=True),
        sa.Column('category', sa.String(length=24), nullable=False),
        sa.Column('subject', sa.String(length=200), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('priority', sa.String(length=8), nullable=False),
        sa.Column('sla_paused', sa.Boolean(), nullable=False),
        sa.Column('created_at', TS, server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False),
        sa.Column('closed_at', TS, nullable=True),
        sa.ForeignKeyConstraint(['server_id'], ['servers.uuid'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_tickets_user_id', 'tickets', ['user_id'])
    op.create_table(
        'access_grants',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('ticket_id', ID, nullable=False),
        sa.Column('server_id', sa.String(length=36), nullable=False),
        sa.Column('scopes', sa.JSON(), nullable=False),
        sa.Column('granted_by', ID, nullable=True),
        sa.Column('expires_at', TS, nullable=True),
        sa.Column('revoked_at', TS, nullable=True),
        sa.ForeignKeyConstraint(['granted_by'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['server_id'], ['servers.uuid'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_access_grants_ticket_id', 'access_grants', ['ticket_id'])
    op.create_table(
        'ticket_messages',
        sa.Column('id', ID, autoincrement=True, nullable=False),
        sa.Column('ticket_id', ID, nullable=False),
        sa.Column('author_id', ID, nullable=True),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('internal', sa.Boolean(), nullable=False),
        sa.Column('created_at', TS, server_default=sa.text('CURRENT_TIMESTAMP'),
                  nullable=False),
        sa.ForeignKeyConstraint(['author_id'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['ticket_id'], ['tickets.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'))
    op.create_index('ix_ticket_messages_ticket_id', 'ticket_messages', ['ticket_id'])
