"""Suppliers and clients may open a dollar account

Revision ID: f6c8e0a2b4d7
Revises: e5b7d9f1a3c6
Create Date: 2026-12-09

Those already billed in dollars have it open.
"""
from alembic import op
import sqlalchemy as sa

revision = 'f6c8e0a2b4d7'
down_revision = 'e5b7d9f1a3c6'
branch_labels = None
depends_on = None


def upgrade():
    for table in ('suppliers', 'clients'):
        with op.batch_alter_table(table) as b:
            b.add_column(sa.Column('has_usd', sa.Boolean(), nullable=False, server_default=sa.false()))
            b.add_column(sa.Column('ledger_code_usd', sa.String(12), nullable=True))
    op.execute("UPDATE suppliers SET has_usd = true WHERE id IN "
               "(SELECT supplier_id FROM supplier_invoices WHERE currency = 'USD')")
    op.execute("UPDATE clients SET has_usd = true WHERE id IN "
               "(SELECT client_id FROM client_invoices WHERE currency = 'USD')")


def downgrade():
    for table in ('suppliers', 'clients'):
        with op.batch_alter_table(table) as b:
            b.drop_column('ledger_code_usd')
            b.drop_column('has_usd')
