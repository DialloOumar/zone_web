"""A company account holds GNF or USD

Revision ID: d4a6c8e0f2b5
Revises: c7e3a9f1b5d4
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = 'd4a6c8e0f2b5'
down_revision = 'c7e3a9f1b5d4'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('cash_accounts') as b:
        b.add_column(sa.Column('currency', sa.String(3), nullable=False, server_default='GNF'))


def downgrade():
    with op.batch_alter_table('cash_accounts') as b:
        b.drop_column('currency')
