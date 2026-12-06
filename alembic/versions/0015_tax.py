"""Tax and countries: what Stripe says of a customer and of an invoice.

A customer's business tax number now carries its kind and what Stripe's
check said of it (`customers.vat_type`, `customers.vat_state`: pending,
verified, unverified or unavailable). An order keeps the country of the
billing address it was paid with (`orders.billing_country`), and our copy
of an invoice why it carries the tax it does, when that is not the plain
rate (`invoices.tax_note`, Stripe's own word, such as reverse_charge).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-07 18:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = '0015'
down_revision = '0014'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table('customers') as batch:
        batch.add_column(sa.Column('vat_type', sa.String(length=16), nullable=True))
        batch.add_column(sa.Column('vat_state', sa.String(length=16), nullable=True))
    with op.batch_alter_table('orders') as batch:
        batch.add_column(sa.Column('billing_country', sa.String(length=2), nullable=True))
    with op.batch_alter_table('invoices') as batch:
        batch.add_column(sa.Column('tax_note', sa.String(length=40), nullable=False,
                                   server_default=''))


def downgrade() -> None:
    with op.batch_alter_table('invoices') as batch:
        batch.drop_column('tax_note')
    with op.batch_alter_table('orders') as batch:
        batch.drop_column('billing_country')
    with op.batch_alter_table('customers') as batch:
        batch.drop_column('vat_state')
        batch.drop_column('vat_type')
