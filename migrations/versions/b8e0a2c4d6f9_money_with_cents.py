"""Money takes cents everywhere it is typed: whole-franc columns become
two-decimal numbers. Pay-slip results stay in whole francs.

Revision ID: b8e0a2c4d6f9
Revises: a7d9f1b3c5e8
Create Date: 2026-12-14
"""
from alembic import op
import sqlalchemy as sa

revision = 'b8e0a2c4d6f9'
down_revision = 'a7d9f1b3c5e8'
branch_labels = None
depends_on = None

# table -> money columns typed by someone (or derived from typed money)
COLUMNS = {
    'fleet_rates': ['rate_per_unit'],
    'vehicle_categories': ['default_cost_per_unit'],
    'vehicles': ['cost_per_unit_override'],
    'staff_salaries': ['amount'],
    'staff_salary_allowances': ['amount'],
    'pay_settings': ['cnss_ceiling', 'cnss_floor'],
    'pay_rts_brackets': ['lower'],
    'pay_run_adjustments': ['amount'],
    'service_part_purchases': ['amount'],
    'expenses': ['amount'],
    'expense_shares': ['amount'],
    'cash_accounts': ['opening_balance'],
    'account_deposits': ['amount'],
    'cash_transfers': ['amount'],
    'account_transfers': ['amount'],
    'cash_movements': ['amount'],
    'bank_charges': ['amount'],
    'client_rates': ['rate_per_unit'],
    'supplier_rates': ['rate'],
    'billing_tag_rates': ['rate_per_unit'],
    'stock_movements': ['unit_price', 'unit_value'],
    'purchase_orders': ['total_gross', 'total_discount', 'total'],
    'purchase_order_lines': ['unit_price', 'discount', 'amount'],
}


def _alter(to_type, from_type):
    for table, cols in COLUMNS.items():
        with op.batch_alter_table(table) as b:
            for c in cols:
                b.alter_column(c, type_=to_type, existing_type=from_type)


def upgrade():
    _alter(sa.Numeric(18, 2), sa.Integer())


def downgrade():
    _alter(sa.Integer(), sa.Numeric(18, 2))
