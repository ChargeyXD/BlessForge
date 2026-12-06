"""The config panel: settings, sealed keys, legal versions, and a catalogue with a past.

The catalogue's tables (plans, plan_prices, coupons, announcements) have
been there, empty, since the first migration. What they lacked is what makes
them editable without losing history: a price that is retired rather than
changed, a coupon that counts its uses, a plan with a place in a list.

Three new tables hold what the owner sets at the config address and where
it used to live in environment variables or nowhere: `settings` (typed by
app/settings.py), `secrets` (sealed by app/vault.py, never read back out)
and `legal_versions` (every published version of every legal document,
kept for good).

And two columns elsewhere: a session can be unlocked for a few minutes by a
fresh two-factor code (`sessions.unlocked_until`), and room given to a
customer remembers the plan it was given by and what that plan said then.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-05 22:00:00
"""
import datetime as dt

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None

_ID = sa.BigInteger().with_variant(sa.Integer(), 'sqlite')
_TS = sa.DateTime(timezone=True)
_NOW = sa.text('now()')
_JSON = sa.JSON().with_variant(postgresql.JSONB(), 'postgresql')


def _dated(table: str) -> None:
    """Give a table that may hold rows a `created_at`.

    Not in one step: SQLite will not add a column whose default is worked
    out (now()) to a table with rows in it. So the column arrives empty, the
    rows that are there are dated with the moment of the upgrade (the only
    honest date there is for them), and then it becomes required."""
    op.add_column(table, sa.Column('created_at', _TS, nullable=True))
    rows = sa.table(table, sa.column('created_at', _TS))
    op.execute(rows.update().values(created_at=dt.datetime.now(dt.timezone.utc)))
    with op.batch_alter_table(table) as batch:
        batch.alter_column('created_at', existing_type=_TS, nullable=False,
                           server_default=_NOW)


def upgrade() -> None:
    # NULL: locked. Every session that exists is.
    op.add_column('sessions', sa.Column('unlocked_until', _TS, nullable=True))

    op.add_column('plans', sa.Column('blurb', sa.String(length=200), nullable=False,
                                     server_default=''))
    op.add_column('plans', sa.Column('position', sa.Integer(), nullable=False,
                                     server_default='0'))
    op.add_column('plan_prices', sa.Column('retired_at', _TS, nullable=True))
    op.add_column('coupons', sa.Column('redeemed', sa.Integer(), nullable=False,
                                       server_default='0'))
    op.add_column('coupons', sa.Column('note', sa.String(length=200), nullable=False,
                                       server_default=''))
    _dated('coupons')
    op.add_column('announcements', sa.Column('tone', sa.String(length=8), nullable=False,
                                             server_default='info'))
    _dated('announcements')

    # Room that exists was sized by hand: no plan, nothing remembered.
    with op.batch_alter_table('allowances') as batch:
        batch.add_column(sa.Column('plan_id', _ID, nullable=True))
        batch.add_column(sa.Column('plan_limits', _JSON, nullable=True))
        batch.create_foreign_key('fk_allowances_plan_id_plans', 'plans', ['plan_id'], ['id'],
                                 ondelete='SET NULL')

    op.create_table('settings',
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('value', _JSON, nullable=False),
    sa.Column('updated_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('updated_by', _ID, nullable=True),
    sa.ForeignKeyConstraint(['updated_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('key')
    )

    op.create_table('secrets',
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('sealed', sa.Text(), nullable=False),
    sa.Column('hint', sa.String(length=8), nullable=False),
    sa.Column('set_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('set_by', _ID, nullable=True),
    sa.ForeignKeyConstraint(['set_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('name')
    )

    op.create_table('legal_versions',
    sa.Column('id', _ID, autoincrement=True, nullable=False),
    sa.Column('document', sa.String(length=16), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=120), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('note', sa.String(length=200), nullable=False),
    sa.Column('published_at', _TS, server_default=_NOW, nullable=False),
    sa.Column('published_by', _ID, nullable=True),
    sa.ForeignKeyConstraint(['published_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('document', 'version')
    )


def downgrade() -> None:
    op.drop_table('legal_versions')
    op.drop_table('secrets')
    op.drop_table('settings')
    with op.batch_alter_table('allowances') as batch:
        batch.drop_constraint('fk_allowances_plan_id_plans', type_='foreignkey')
        batch.drop_column('plan_limits')
        batch.drop_column('plan_id')
    with op.batch_alter_table('announcements') as batch:
        batch.drop_column('created_at')
        batch.drop_column('tone')
    with op.batch_alter_table('coupons') as batch:
        batch.drop_column('created_at')
        batch.drop_column('note')
        batch.drop_column('redeemed')
    with op.batch_alter_table('plan_prices') as batch:
        batch.drop_column('retired_at')
    with op.batch_alter_table('plans') as batch:
        batch.drop_column('position')
        batch.drop_column('blurb')
    with op.batch_alter_table('sessions') as batch:
        batch.drop_column('unlocked_until')
