"""Allow a daily closing whose net total is negative.

Expenses can exceed a day's net sales (for example rent paid on a quiet day).
The component totals must stay non-negative and the net must still equal
gross - refunds - expenses; only the net itself may now be below zero.

Non-destructive: it replaces one check constraint with a looser one.

Revision ID: 0005_allow_negative_daily_net
Revises: 0004_row_level_security
"""
from alembic import op

revision = "0005_allow_negative_daily_net"
down_revision = "0004_row_level_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE daily_closings ADD CONSTRAINT ck_daily_closings_amounts_nonnegative "
        "CHECK (gross_sales >= 0 AND refunds_total >= 0 AND expenses_total >= 0)"
    )
    op.execute("ALTER TABLE daily_closings DROP CONSTRAINT ck_daily_closings_totals_nonnegative")


def downgrade() -> None:
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM daily_closings WHERE net_total < 0) THEN
                RAISE EXCEPTION 'Refusing to downgrade 0005: closings with a negative net total exist.';
            END IF;
        END $$"""
    )
    op.execute(
        "ALTER TABLE daily_closings ADD CONSTRAINT ck_daily_closings_totals_nonnegative "
        "CHECK (gross_sales >= 0 AND refunds_total >= 0 AND expenses_total >= 0 AND net_total >= 0)"
    )
    op.execute("ALTER TABLE daily_closings DROP CONSTRAINT ck_daily_closings_amounts_nonnegative")
