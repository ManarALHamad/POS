"""Protect retained financial and audit records from SQL DELETE.

Revision ID: 0002_preserve_financial_records
Revises: 0001_initial_database
"""
from alembic import op

revision = "0002_preserve_financial_records"
down_revision = "0001_initial_database"
branch_labels = None
depends_on = None

PROTECTED_TABLES = (
    "orders",
    "order_items",
    "payments",
    "refunds",
    "receipts",
    "expenses",
    "daily_closings",
    "audit_logs",
)


def upgrade() -> None:
    op.execute(
        """CREATE FUNCTION reject_financial_record_delete() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'deletion of % records is prohibited; record a reversal instead', TG_TABLE_NAME
                USING ERRCODE = 'restrict_violation';
        END;
        $$"""
    )
    for table in PROTECTED_TABLES:
        op.execute(
            f"CREATE TRIGGER trg_immutable_delete_{table} "
            f"BEFORE DELETE ON {table} FOR EACH ROW "
            "EXECUTE FUNCTION reject_financial_record_delete()"
        )


def downgrade() -> None:
    for table in PROTECTED_TABLES:
        op.execute(f"DROP TRIGGER trg_immutable_delete_{table} ON {table}")
    op.execute("DROP FUNCTION reject_financial_record_delete()")
