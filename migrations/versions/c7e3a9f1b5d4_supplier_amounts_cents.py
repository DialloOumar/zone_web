"""Supplier bills and their instalments take cents: 1 500 000,50

- supplier_invoices.amount, supplier_payments.amount: whole numbers to
  NUMERIC(18, 2). Every amount already there keeps its value.

Revision ID: c7e3a9f1b5d4
Revises: b5d1f7a3c9e2
Create Date: 2026-12-04
"""
from alembic import op
import sqlalchemy as sa

revision = 'c7e3a9f1b5d4'
down_revision = 'b5d1f7a3c9e2'
branch_labels = None
depends_on = None

TABLES = ('supplier_invoices', 'supplier_payments')


def upgrade():
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.alter_column('amount', existing_type=sa.Integer(), type_=sa.Numeric(18, 2),
                               existing_nullable=False, postgresql_using='amount::numeric(18,2)')


def downgrade():
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.alter_column('amount', existing_type=sa.Numeric(18, 2), type_=sa.Integer(),
                               existing_nullable=False, postgresql_using='round(amount)::integer')
