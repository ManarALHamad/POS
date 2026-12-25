"""Run the full migration chain inside a rolled-back transaction in a scratch schema.

Nothing is committed: PostgreSQL DDL is transactional, so the scratch schema,
its tables and the legacy rows disappear when the transaction is rolled back.
"""

import uuid

import pytest
from alembic import command
from sqlalchemy import text

from tests.conftest import alembic_config as _alembic_config


@pytest.fixture
def scratch_connection(db_connection):
    # Runs inside the per-test savepoint; rolling it back also restores search_path.
    schema = f"migration_check_{uuid.uuid4().hex[:12]}"
    db_connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    db_connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
    yield db_connection


def test_upgrade_backfills_pre_saas_data_into_legacy_tenant(scratch_connection) -> None:
    conn = scratch_connection
    config = _alembic_config(conn)
    command.upgrade(config, "0002_preserve_financial_records")

    admin_id, cashier_id, category_id, product_id, order_id = (uuid.uuid4() for _ in range(5))
    conn.execute(
        text(
            "INSERT INTO users (id, display_name, email, role, is_active) VALUES "
            "(:a, 'Legacy Admin', 'legacy-admin@example.test', 'admin', true), "
            "(:c, 'Legacy Cashier', NULL, 'cashier', true)"
        ),
        {"a": admin_id, "c": cashier_id},
    )
    conn.execute(text("INSERT INTO categories (id, name, is_active) VALUES (:id, 'Drinks', true)"), {"id": category_id})
    conn.execute(
        text("INSERT INTO products (id, category_id, sku, name, price, is_active) VALUES (:id, :c, 'SKU-1', 'Tea', 0.500, true)"),
        {"id": product_id, "c": category_id},
    )
    conn.execute(
        text(
            "INSERT INTO orders (id, order_number, idempotency_key, user_id, fulfillment_status, payment_status, "
            "currency, subtotal, tax_amount, discount_amount, total_amount) "
            "VALUES (:id, 'ORD-1', 'idem-1', :u, 'completed', 'paid', 'BHD', 0.500, 0, 0, 0.500)"
        ),
        {"id": order_id, "u": cashier_id},
    )

    command.upgrade(config, "head")

    tenant = conn.execute(text("SELECT id, status, owner_user_id FROM tenants")).one()
    assert tenant.status == "active"
    assert tenant.owner_user_id == admin_id
    shop_id = conn.execute(text("SELECT id FROM shops WHERE tenant_id = :t"), {"t": tenant.id}).scalar_one()

    conn.execute(text("SELECT set_config('app.bypass_rls', 'on', true)"))
    for table in ("categories", "products", "orders"):
        row = conn.execute(text(f"SELECT tenant_id, shop_id FROM {table}")).one()
        assert (row.tenant_id, row.shop_id) == (tenant.id, shop_id)

    roles = dict(conn.execute(text("SELECT user_id, role FROM tenant_memberships")).all())
    assert roles == {admin_id: "owner", cashier_id: "cashier"}
    assert conn.execute(text("SELECT count(*) FROM shop_assignments")).scalar_one() == 1
    assert conn.execute(text("SELECT legacy_role FROM users WHERE id = :id"), {"id": admin_id}).scalar_one() == "admin"
    plan = conn.execute(text("SELECT max_shops FROM subscription_plans WHERE code = 'starter'")).scalar_one()
    assert plan == 1


def test_upgrade_on_empty_database_creates_no_tenant(scratch_connection) -> None:
    conn = scratch_connection
    command.upgrade(_alembic_config(conn), "head")
    assert conn.execute(text("SELECT count(*) FROM tenants")).scalar_one() == 0
    assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0005_allow_negative_daily_net"
    forced = conn.execute(
        text(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relrowsecurity AND c.relforcerowsecurity"
        )
    ).scalar_one()
    assert forced == 11


def test_downgrade_of_tenant_foundation_refuses_when_tenants_exist(scratch_connection) -> None:
    conn = scratch_connection
    config = _alembic_config(conn)
    command.upgrade(config, "head")
    user_id = uuid.uuid4()
    conn.execute(text("INSERT INTO users (id, display_name, is_active) VALUES (:id, 'Owner', true)"), {"id": user_id})
    conn.execute(
        text(
            "INSERT INTO tenants (id, name, slug, contact_email, country, status, owner_user_id) "
            "VALUES (gen_random_uuid(), 'T', 't', 'o@example.test', 'BH', 'pending_approval', :u)"
        ),
        {"u": user_id},
    )
    command.downgrade(config, "0003_multi_tenant_foundation")  # RLS removal is safe
    with pytest.raises(Exception, match="Refusing to downgrade 0003"):
        command.downgrade(config, "0002_preserve_financial_records")


def test_models_match_migrated_schema(db_connection) -> None:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app.db.base import Base
    from app.db import models  # noqa: F401

    context = MigrationContext.configure(db_connection, opts={"compare_type": True})
    differences = [
        diff for diff in compare_metadata(context, Base.metadata)
        # alembic_version is Alembic's own bookkeeping table.
        if not (diff[0] == "remove_table" and diff[1].name == "alembic_version")
    ]
    assert differences == []
