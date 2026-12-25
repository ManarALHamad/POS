"""PostgreSQL row-level security for shop-level tables.

Every shop-level table is filtered by ``tenant_id = current_setting('app.tenant_id')``.
``FORCE`` makes the policy apply to the table owner too, because the
application role owns these tables. Platform operations must opt in explicitly
with ``app.bypass_rls = 'on'``. Both settings are transaction-local and are set
by ``app.db.session``; with no setting, no shop rows are visible (fail closed).

Also protects ``platform_audit_logs`` from DELETE using the existing trigger function.

Revision ID: 0004_row_level_security
Revises: 0003_multi_tenant_foundation
"""
from alembic import op

revision = "0004_row_level_security"
down_revision = "0003_multi_tenant_foundation"
branch_labels = None
depends_on = None

SHOP_TABLES = (
    "categories",
    "products",
    "orders",
    "order_items",
    "payments",
    "refunds",
    "receipts",
    "expenses",
    "daily_closings",
    "shop_settings",
    "shop_audit_logs",
)

POLICY_EXPRESSION = "(app_rls_bypass() OR tenant_id = app_current_tenant_id())"


def upgrade() -> None:
    op.execute(
        """CREATE FUNCTION app_current_tenant_id() RETURNS uuid
        LANGUAGE sql STABLE AS
        $$ SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid $$"""
    )
    op.execute(
        """CREATE FUNCTION app_rls_bypass() RETURNS boolean
        LANGUAGE sql STABLE AS
        $$ SELECT COALESCE(current_setting('app.bypass_rls', true), '') = 'on' $$"""
    )
    for table in SHOP_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING {POLICY_EXPRESSION} WITH CHECK {POLICY_EXPRESSION}"
        )
    op.execute(
        "CREATE TRIGGER trg_immutable_delete_platform_audit_logs "
        "BEFORE DELETE ON platform_audit_logs FOR EACH ROW "
        "EXECUTE FUNCTION reject_financial_record_delete()"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER trg_immutable_delete_platform_audit_logs ON platform_audit_logs")
    for table in SHOP_TABLES:
        op.execute(f"DROP POLICY tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP FUNCTION app_rls_bypass()")
    op.execute("DROP FUNCTION app_current_tenant_id()")
