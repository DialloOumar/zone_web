"""A client's payment is in GNF or USD

Revision ID: e5b7d9f1a3c6
Revises: d4a6c8e0f2b5
Create Date: 2026-12-09
"""
from alembic import op
import sqlalchemy as sa

revision = 'e5b7d9f1a3c6'
down_revision = 'd4a6c8e0f2b5'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('client_payments') as b:
        b.add_column(sa.Column('currency', sa.String(3), nullable=False, server_default='GNF'))


def downgrade():
    with op.batch_alter_table('client_payments') as b:
        b.drop_column('currency')
