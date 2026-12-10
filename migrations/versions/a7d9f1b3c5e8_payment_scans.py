"""A payment, supplier's or client's, may carry its slip or cheque, scanned

Revision ID: a7d9f1b3c5e8
Revises: f6c8e0a2b4d7
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = 'a7d9f1b3c5e8'
down_revision = 'f6c8e0a2b4d7'
branch_labels = None
depends_on = None


def upgrade():
    for table in ('supplier_payments', 'client_payments'):
        with op.batch_alter_table(table) as b:
            b.add_column(sa.Column('photo_key', sa.String(200), nullable=True))


def downgrade():
    for table in ('supplier_payments', 'client_payments'):
        with op.batch_alter_table(table) as b:
            b.drop_column('photo_key')
