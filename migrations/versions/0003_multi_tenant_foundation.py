"""Multi-tenant SaaS foundation.

Adds platform tables (tenants, shops, memberships, applications, plans,
subscriptions, sessions, audit and notifications), gives every shop-level
table ``tenant_id``/``shop_id`` ownership columns with composite foreign keys,
and turns global business identifiers into per-shop identifiers.

Non-destructive: no table or row is dropped. ``audit_logs`` and
``business_settings`` are renamed, ``users.role`` is renamed to ``legacy_role``,
and global unique constraints are relaxed to per-shop ones. If pre-SaaS shop data
or staff users exist, they are attached to a single "Legacy business" tenant.

Revision ID: 0003_multi_tenant_foundation
Revises: 0002_preserve_financial_records
"""
from alembic import op

revision = "0003_multi_tenant_foundation"
down_revision = "0002_preserve_financial_records"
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

PLATFORM_DDL = (
    """CREATE TABLE subscription_plans (
        id UUID NOT NULL,
        code VARCHAR(40) NOT NULL,
        name VARCHAR(120) NOT NULL,
        max_shops INTEGER NOT NULL,
        max_staff INTEGER,
        monthly_price NUMERIC(12, 3) NOT NULL,
        currency VARCHAR(3) NOT NULL,
        is_active BOOLEAN NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_subscription_plans PRIMARY KEY (id),
        CONSTRAINT ck_subscription_plans_max_shops_positive CHECK (max_shops >= 1),
        CONSTRAINT ck_subscription_plans_max_staff_positive CHECK (max_staff IS NULL OR max_staff >= 1),
        CONSTRAINT ck_subscription_plans_price_nonnegative CHECK (monthly_price >= 0),
        CONSTRAINT uq_subscription_plans_code UNIQUE (code)
    )""",
    """CREATE TABLE email_verification_tokens (
        id UUID NOT NULL,
        user_id UUID NOT NULL,
        token_hash VARCHAR(64) NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        used_at TIMESTAMP WITH TIME ZONE,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_email_verification_tokens PRIMARY KEY (id),
        CONSTRAINT fk_email_verification_tokens_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
        CONSTRAINT uq_email_verification_tokens_token_hash UNIQUE (token_hash)
    )""",
    "CREATE INDEX ix_email_verification_tokens_user_id ON email_verification_tokens (user_id)",
    """CREATE TABLE user_sessions (
        id UUID NOT NULL,
        user_id UUID NOT NULL,
        token_hash VARCHAR(64) NOT NULL,
        csrf_token VARCHAR(64) NOT NULL,
        scope VARCHAR(16) NOT NULL,
        ip_address VARCHAR(45),
        user_agent VARCHAR(255),
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        last_seen_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
        revoked_at TIMESTAMP WITH TIME ZONE,
        CONSTRAINT pk_user_sessions PRIMARY KEY (id),
        CONSTRAINT ck_user_sessions_scope_valid CHECK (scope IN ('tenant', 'platform')),
        CONSTRAINT fk_user_sessions_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
        CONSTRAINT uq_user_sessions_token_hash UNIQUE (token_hash)
    )""",
    "CREATE INDEX ix_user_sessions_user_id ON user_sessions (user_id)",
    """CREATE TABLE platform_roles (
        id UUID NOT NULL,
        user_id UUID NOT NULL,
        role VARCHAR(32) NOT NULL,
        granted_by_id UUID,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_platform_roles PRIMARY KEY (id),
        CONSTRAINT uq_platform_roles_user_id_role UNIQUE (user_id, role),
        CONSTRAINT ck_platform_roles_role_valid CHECK (role IN ('superadmin')),
        CONSTRAINT fk_platform_roles_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE RESTRICT,
        CONSTRAINT fk_platform_roles_granted_by_id_users FOREIGN KEY(granted_by_id) REFERENCES users (id) ON DELETE RESTRICT
    )""",
    """CREATE TABLE tenants (
        id UUID NOT NULL,
        name VARCHAR(160) NOT NULL,
        slug VARCHAR(80) NOT NULL,
        registration_number VARCHAR(64),
        contact_email VARCHAR(254) NOT NULL,
        contact_phone VARCHAR(40),
        country VARCHAR(2) NOT NULL,
        status VARCHAR(24) NOT NULL,
        status_reason TEXT,
        owner_user_id UUID NOT NULL,
        activated_at TIMESTAMP WITH TIME ZONE,
        suspended_at TIMESTAMP WITH TIME ZONE,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_tenants PRIMARY KEY (id),
        CONSTRAINT ck_tenants_status_valid CHECK (status IN ('pending_approval', 'active', 'rejected', 'suspended')),
        CONSTRAINT uq_tenants_slug UNIQUE (slug),
        CONSTRAINT fk_tenants_owner_user_id_users FOREIGN KEY(owner_user_id) REFERENCES users (id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX ix_tenants_status ON tenants (status)",
    "CREATE UNIQUE INDEX uq_tenants_registration_number ON tenants (registration_number) WHERE registration_number IS NOT NULL",
    """CREATE TABLE shops (
        id UUID NOT NULL,
        tenant_id UUID NOT NULL,
        name VARCHAR(160) NOT NULL,
        code VARCHAR(32) NOT NULL,
        address TEXT,
        phone VARCHAR(40),
        timezone VARCHAR(64) NOT NULL,
        currency VARCHAR(3) NOT NULL,
        status VARCHAR(16) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_shops PRIMARY KEY (id),
        CONSTRAINT uq_shops_tenant_id_code UNIQUE (tenant_id, code),
        CONSTRAINT uq_shops_id_tenant_id UNIQUE (id, tenant_id),
        CONSTRAINT ck_shops_status_valid CHECK (status IN ('pending', 'active', 'inactive', 'suspended')),
        CONSTRAINT fk_shops_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX ix_shops_tenant_id ON shops (tenant_id)",
    """CREATE TABLE tenant_memberships (
        id UUID NOT NULL,
        tenant_id UUID NOT NULL,
        user_id UUID NOT NULL,
        role VARCHAR(16) NOT NULL,
        status VARCHAR(16) NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_tenant_memberships PRIMARY KEY (id),
        CONSTRAINT uq_tenant_memberships_tenant_id_user_id UNIQUE (tenant_id, user_id),
        CONSTRAINT uq_tenant_memberships_id_tenant_id UNIQUE (id, tenant_id),
        CONSTRAINT ck_tenant_memberships_role_valid CHECK (role IN ('owner', 'manager', 'cashier')),
        CONSTRAINT ck_tenant_memberships_status_valid CHECK (status IN ('active', 'disabled')),
        CONSTRAINT fk_tenant_memberships_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT,
        CONSTRAINT fk_tenant_memberships_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX ix_tenant_memberships_user_id ON tenant_memberships (user_id)",
    """CREATE TABLE shop_assignments (
        id UUID NOT NULL,
        tenant_id UUID NOT NULL,
        membership_id UUID NOT NULL,
        shop_id UUID NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_shop_assignments PRIMARY KEY (id),
        CONSTRAINT uq_shop_assignments_membership_id_shop_id UNIQUE (membership_id, shop_id),
        CONSTRAINT fk_shop_assignments_membership_tenant FOREIGN KEY(membership_id, tenant_id) REFERENCES tenant_memberships (id, tenant_id) ON DELETE CASCADE,
        CONSTRAINT fk_shop_assignments_shop_tenant FOREIGN KEY(shop_id, tenant_id) REFERENCES shops (id, tenant_id) ON DELETE RESTRICT
    )""",
    """CREATE TABLE business_applications (
        id UUID NOT NULL,
        tenant_id UUID NOT NULL,
        applicant_user_id UUID NOT NULL,
        business_name VARCHAR(160) NOT NULL,
        registration_number VARCHAR(64),
        contact_email VARCHAR(254) NOT NULL,
        contact_phone VARCHAR(40),
        shop_name VARCHAR(160) NOT NULL,
        shop_address TEXT,
        shop_phone VARCHAR(40),
        status VARCHAR(24) NOT NULL,
        decision_reason TEXT,
        admin_notes TEXT,
        submitted_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        reviewed_at TIMESTAMP WITH TIME ZONE,
        reviewed_by_id UUID,
        CONSTRAINT pk_business_applications PRIMARY KEY (id),
        CONSTRAINT ck_business_applications_status_valid CHECK (status IN ('pending_approval', 'approved', 'rejected')),
        CONSTRAINT uq_business_applications_tenant_id UNIQUE (tenant_id),
        CONSTRAINT fk_business_applications_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT,
        CONSTRAINT fk_business_applications_applicant_user_id_users FOREIGN KEY(applicant_user_id) REFERENCES users (id) ON DELETE RESTRICT,
        CONSTRAINT fk_business_applications_reviewed_by_id_users FOREIGN KEY(reviewed_by_id) REFERENCES users (id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX ix_business_applications_status ON business_applications (status)",
    "CREATE UNIQUE INDEX uq_business_applications_one_pending_per_user ON business_applications (applicant_user_id) WHERE status = 'pending_approval'",
    """CREATE TABLE subscriptions (
        id UUID NOT NULL,
        tenant_id UUID NOT NULL,
        plan_id UUID NOT NULL,
        status VARCHAR(16) NOT NULL,
        started_at TIMESTAMP WITH TIME ZONE,
        current_period_end TIMESTAMP WITH TIME ZONE,
        cancelled_at TIMESTAMP WITH TIME ZONE,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_subscriptions PRIMARY KEY (id),
        CONSTRAINT ck_subscriptions_status_valid CHECK (status IN ('pending', 'trialing', 'active', 'past_due', 'suspended', 'cancelled')),
        CONSTRAINT fk_subscriptions_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT,
        CONSTRAINT fk_subscriptions_plan_id_subscription_plans FOREIGN KEY(plan_id) REFERENCES subscription_plans (id) ON DELETE RESTRICT
    )""",
    "CREATE UNIQUE INDEX uq_subscriptions_one_live_per_tenant ON subscriptions (tenant_id) WHERE status <> 'cancelled'",
    """CREATE TABLE platform_audit_logs (
        id UUID NOT NULL,
        actor_user_id UUID,
        action VARCHAR(80) NOT NULL,
        target_type VARCHAR(40) NOT NULL,
        target_id VARCHAR(64),
        tenant_id UUID,
        reason TEXT,
        details JSON,
        ip_address VARCHAR(45),
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        CONSTRAINT pk_platform_audit_logs PRIMARY KEY (id),
        CONSTRAINT fk_platform_audit_logs_actor_user_id_users FOREIGN KEY(actor_user_id) REFERENCES users (id) ON DELETE RESTRICT,
        CONSTRAINT fk_platform_audit_logs_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX ix_platform_audit_logs_created_at ON platform_audit_logs (created_at)",
    "CREATE INDEX ix_platform_audit_logs_target ON platform_audit_logs (target_type, target_id)",
    "CREATE INDEX ix_platform_audit_logs_tenant_id ON platform_audit_logs (tenant_id)",
    """CREATE TABLE notifications (
        id UUID NOT NULL,
        user_id UUID NOT NULL,
        tenant_id UUID,
        kind VARCHAR(40) NOT NULL,
        title VARCHAR(200) NOT NULL,
        body TEXT NOT NULL,
        created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
        read_at TIMESTAMP WITH TIME ZONE,
        CONSTRAINT pk_notifications PRIMARY KEY (id),
        CONSTRAINT fk_notifications_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
        CONSTRAINT fk_notifications_tenant_id_tenants FOREIGN KEY(tenant_id) REFERENCES tenants (id) ON DELETE RESTRICT
    )""",
    "CREATE INDEX ix_notifications_user_id_created_at ON notifications (user_id, created_at)",
)

# Pre-SaaS data, if present, becomes one approved tenant with one shop.
LEGACY_BACKFILL = """
DO $$
DECLARE
    has_data boolean;
    owner_id uuid;
    tenant uuid := gen_random_uuid();
    shop uuid := gen_random_uuid();
    plan uuid;
    t text;
BEGIN
    SELECT EXISTS (SELECT 1 FROM users WHERE legacy_role IS NOT NULL)
        OR EXISTS (SELECT 1 FROM categories) OR EXISTS (SELECT 1 FROM products)
        OR EXISTS (SELECT 1 FROM orders) OR EXISTS (SELECT 1 FROM expenses)
        OR EXISTS (SELECT 1 FROM daily_closings) OR EXISTS (SELECT 1 FROM shop_settings)
        OR EXISTS (SELECT 1 FROM shop_audit_logs)
      INTO has_data;
    IF NOT has_data THEN
        RETURN;
    END IF;

    SELECT id INTO owner_id FROM users
     ORDER BY (legacy_role = 'admin') DESC NULLS LAST, created_at, id LIMIT 1;
    IF owner_id IS NULL THEN
        owner_id := gen_random_uuid();
        INSERT INTO users (id, display_name, is_active, failed_login_attempts, created_at, updated_at)
        VALUES (owner_id, 'Legacy business owner', false, 0, now(), now());
    END IF;

    SELECT id INTO plan FROM subscription_plans WHERE code = 'starter';

    INSERT INTO tenants (id, name, slug, contact_email, country, status, owner_user_id, activated_at, created_at, updated_at)
    VALUES (tenant, 'Legacy business', 'legacy-business',
            COALESCE((SELECT email FROM users WHERE id = owner_id), 'legacy-owner@invalid.local'),
            'BH', 'active', owner_id, now(), now(), now());
    INSERT INTO shops (id, tenant_id, name, code, timezone, currency, status, created_at, updated_at)
    VALUES (shop, tenant, 'Main shop', 'MAIN', 'Asia/Bahrain', 'BHD', 'active', now(), now());
    INSERT INTO subscriptions (id, tenant_id, plan_id, status, started_at, created_at, updated_at)
    VALUES (gen_random_uuid(), tenant, plan, 'active', now(), now(), now());
    INSERT INTO business_applications (id, tenant_id, applicant_user_id, business_name, contact_email,
                                       shop_name, status, admin_notes, submitted_at, reviewed_at)
    VALUES (gen_random_uuid(), tenant, owner_id, 'Legacy business',
            COALESCE((SELECT email FROM users WHERE id = owner_id), 'legacy-owner@invalid.local'),
            'Main shop', 'approved', 'Created by migration 0003 from pre-SaaS data.', now(), now());

    INSERT INTO tenant_memberships (id, tenant_id, user_id, role, status, created_at)
    SELECT gen_random_uuid(), tenant, u.id,
           CASE WHEN u.id = owner_id THEN 'owner'
                WHEN u.legacy_role = 'cashier' THEN 'cashier'
                ELSE 'manager' END,
           CASE WHEN u.is_active THEN 'active' ELSE 'disabled' END,
           now()
      FROM users u
     WHERE u.id = owner_id OR u.legacy_role IS NOT NULL;
    INSERT INTO shop_assignments (id, tenant_id, membership_id, shop_id, created_at)
    SELECT gen_random_uuid(), tenant, m.id, shop, now()
      FROM tenant_memberships m WHERE m.tenant_id = tenant AND m.role = 'cashier';

    FOREACH t IN ARRAY ARRAY['categories','products','orders','order_items','payments','refunds',
                             'receipts','expenses','daily_closings','shop_settings','shop_audit_logs'] LOOP
        EXECUTE format('UPDATE %I SET tenant_id = $1, shop_id = $2 WHERE tenant_id IS NULL', t)
          USING tenant, shop;
    END LOOP;
END
$$;
"""


def upgrade() -> None:
    # --- users: identity columns; the global role becomes a legacy attribute.
    op.execute("ALTER TABLE users DROP CONSTRAINT ck_users_role_valid")
    op.execute("ALTER TABLE users RENAME COLUMN role TO legacy_role")
    op.execute("ALTER TABLE users ALTER COLUMN legacy_role DROP NOT NULL")
    op.execute(
        "ALTER TABLE users ADD CONSTRAINT ck_users_legacy_role_valid "
        "CHECK (legacy_role IS NULL OR legacy_role IN ('admin', 'manager', 'cashier'))"
    )
    op.execute(
        """ALTER TABLE users
            ADD COLUMN password_hash VARCHAR(255),
            ADD COLUMN email_verified_at TIMESTAMP WITH TIME ZONE,
            ADD COLUMN failed_login_attempts INTEGER DEFAULT 0 NOT NULL,
            ADD COLUMN locked_until TIMESTAMP WITH TIME ZONE,
            ADD COLUMN last_login_at TIMESTAMP WITH TIME ZONE"""
    )
    op.execute(
        "ALTER TABLE users ADD CONSTRAINT ck_users_failed_logins_nonnegative CHECK (failed_login_attempts >= 0)"
    )
    op.execute("CREATE UNIQUE INDEX uq_users_email_lower ON users (lower(email))")

    # --- platform tables.
    for statement in PLATFORM_DDL:
        op.execute(statement)
    op.execute(
        """INSERT INTO subscription_plans
            (id, code, name, max_shops, max_staff, monthly_price, currency, is_active, created_at, updated_at)
           VALUES (gen_random_uuid(), 'starter', 'Starter', 1, NULL, 0.000, 'BHD', true, now(), now())"""
    )

    # --- rename shop-level tables that previously had business-wide names.
    op.execute("ALTER TABLE audit_logs RENAME TO shop_audit_logs")
    op.execute("ALTER TABLE shop_audit_logs RENAME CONSTRAINT pk_audit_logs TO pk_shop_audit_logs")
    op.execute(
        "ALTER TABLE shop_audit_logs RENAME CONSTRAINT fk_audit_logs_actor_id_users TO fk_shop_audit_logs_actor_id_users"
    )
    op.execute("ALTER INDEX ix_audit_logs_created_at RENAME TO ix_shop_audit_logs_created_at")
    op.execute("ALTER INDEX ix_audit_logs_entity RENAME TO ix_shop_audit_logs_entity")
    op.execute(
        "ALTER TRIGGER trg_immutable_delete_audit_logs ON shop_audit_logs RENAME TO trg_immutable_delete_shop_audit_logs"
    )
    op.execute("ALTER TABLE business_settings RENAME TO shop_settings")
    op.execute("ALTER TABLE shop_settings RENAME CONSTRAINT pk_business_settings TO pk_shop_settings")
    op.execute("ALTER TABLE shop_settings DROP CONSTRAINT uq_business_settings_key")

    op.execute(
        "ALTER TABLE refunds ADD COLUMN recorded_by_id UUID, "
        "ADD CONSTRAINT fk_refunds_recorded_by_id_users FOREIGN KEY (recorded_by_id) "
        "REFERENCES users (id) ON DELETE RESTRICT"
    )

    # --- ownership columns, backfilled before they become NOT NULL.
    for table in SHOP_TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN tenant_id UUID, ADD COLUMN shop_id UUID")
    op.execute(LEGACY_BACKFILL)
    for table in SHOP_TABLES:
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN tenant_id SET NOT NULL, ALTER COLUMN shop_id SET NOT NULL"
        )
        op.execute(f"CREATE INDEX ix_{table}_tenant_id ON {table} (tenant_id)")
        op.execute(f"CREATE INDEX ix_{table}_shop_id ON {table} (shop_id)")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT fk_{table}_shop_tenant "
            "FOREIGN KEY (shop_id, tenant_id) REFERENCES shops (id, tenant_id) ON DELETE RESTRICT"
        )

    # --- business identifiers become unique per shop instead of platform-wide.
    for table, old, new_name, columns in (
        ("categories", "uq_categories_name", "uq_categories_shop_id_name", "shop_id, name"),
        ("products", "uq_products_sku", "uq_products_shop_id_sku", "shop_id, sku"),
        ("orders", "uq_orders_order_number", "uq_orders_shop_id_order_number", "shop_id, order_number"),
        ("orders", "uq_orders_idempotency_key", "uq_orders_shop_id_idempotency_key", "shop_id, idempotency_key"),
        ("payments", "uq_payments_idempotency_key", "uq_payments_shop_id_idempotency_key", "shop_id, idempotency_key"),
        ("refunds", "uq_refunds_idempotency_key", "uq_refunds_shop_id_idempotency_key", "shop_id, idempotency_key"),
        ("receipts", "uq_receipts_receipt_number", "uq_receipts_shop_id_receipt_number", "shop_id, receipt_number"),
        ("daily_closings", "uq_daily_closings_business_date", "uq_daily_closings_shop_id_business_date", "shop_id, business_date"),
    ):
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {new_name} UNIQUE ({columns})")
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {old}")
    op.execute("ALTER TABLE shop_settings ADD CONSTRAINT uq_shop_settings_shop_id_key UNIQUE (shop_id, key)")

    # --- parent links must stay inside one shop.
    for table in ("categories", "products", "orders", "payments"):
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT uq_{table}_id_shop_id UNIQUE (id, shop_id)")
    for table, column, parent, old_fk in (
        ("products", "category_id", "categories", "fk_products_category_id_categories"),
        ("order_items", "order_id", "orders", "fk_order_items_order_id_orders"),
        ("order_items", "product_id", "products", "fk_order_items_product_id_products"),
        ("payments", "order_id", "orders", "fk_payments_order_id_orders"),
        ("refunds", "payment_id", "payments", "fk_refunds_payment_id_payments"),
        ("receipts", "order_id", "orders", "fk_receipts_order_id_orders"),
    ):
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT fk_{table}_{column}_same_shop "
            f"FOREIGN KEY ({column}, shop_id) REFERENCES {parent} (id, shop_id) ON DELETE RESTRICT"
        )
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {old_fk}")


def downgrade() -> None:
    # Reverting would discard tenant ownership, so refuse once tenants exist.
    op.execute(
        """DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM tenants) THEN
                RAISE EXCEPTION 'Refusing to downgrade 0003: tenant data exists. Restore from backup instead.';
            END IF;
        END $$"""
    )
    for table, column, parent in (
        ("products", "category_id", "categories"),
        ("order_items", "order_id", "orders"),
        ("order_items", "product_id", "products"),
        ("payments", "order_id", "orders"),
        ("refunds", "payment_id", "payments"),
        ("receipts", "order_id", "orders"),
    ):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT fk_{table}_{column}_same_shop")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT fk_{table}_{column}_{parent} "
            f"FOREIGN KEY ({column}) REFERENCES {parent} (id) ON DELETE RESTRICT"
        )
    for table in ("categories", "products", "orders", "payments"):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT uq_{table}_id_shop_id")
    for table, old, new_name, column in (
        ("categories", "uq_categories_name", "uq_categories_shop_id_name", "name"),
        ("products", "uq_products_sku", "uq_products_shop_id_sku", "sku"),
        ("orders", "uq_orders_order_number", "uq_orders_shop_id_order_number", "order_number"),
        ("orders", "uq_orders_idempotency_key", "uq_orders_shop_id_idempotency_key", "idempotency_key"),
        ("payments", "uq_payments_idempotency_key", "uq_payments_shop_id_idempotency_key", "idempotency_key"),
        ("refunds", "uq_refunds_idempotency_key", "uq_refunds_shop_id_idempotency_key", "idempotency_key"),
        ("receipts", "uq_receipts_receipt_number", "uq_receipts_shop_id_receipt_number", "receipt_number"),
        ("daily_closings", "uq_daily_closings_business_date", "uq_daily_closings_shop_id_business_date", "business_date"),
    ):
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {new_name}")
        op.execute(f"ALTER TABLE {table} ADD CONSTRAINT {old} UNIQUE ({column})")
    op.execute("ALTER TABLE shop_settings DROP CONSTRAINT uq_shop_settings_shop_id_key")
    for table in SHOP_TABLES:
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT fk_{table}_shop_tenant")
        op.execute(f"DROP INDEX ix_{table}_tenant_id")
        op.execute(f"DROP INDEX ix_{table}_shop_id")
        op.execute(f"ALTER TABLE {table} DROP COLUMN tenant_id, DROP COLUMN shop_id")
    op.execute("ALTER TABLE refunds DROP COLUMN recorded_by_id")

    op.execute("ALTER TABLE shop_settings ADD CONSTRAINT uq_business_settings_key UNIQUE (key)")
    op.execute("ALTER TABLE shop_settings RENAME CONSTRAINT pk_shop_settings TO pk_business_settings")
    op.execute("ALTER TABLE shop_settings RENAME TO business_settings")
    op.execute(
        "ALTER TRIGGER trg_immutable_delete_shop_audit_logs ON shop_audit_logs RENAME TO trg_immutable_delete_audit_logs"
    )
    op.execute("ALTER INDEX ix_shop_audit_logs_entity RENAME TO ix_audit_logs_entity")
    op.execute("ALTER INDEX ix_shop_audit_logs_created_at RENAME TO ix_audit_logs_created_at")
    op.execute(
        "ALTER TABLE shop_audit_logs RENAME CONSTRAINT fk_shop_audit_logs_actor_id_users TO fk_audit_logs_actor_id_users"
    )
    op.execute("ALTER TABLE shop_audit_logs RENAME CONSTRAINT pk_shop_audit_logs TO pk_audit_logs")
    op.execute("ALTER TABLE shop_audit_logs RENAME TO audit_logs")

    for table in (
        "notifications",
        "platform_audit_logs",
        "subscriptions",
        "business_applications",
        "shop_assignments",
        "tenant_memberships",
        "shops",
        "tenants",
        "platform_roles",
        "user_sessions",
        "email_verification_tokens",
        "subscription_plans",
    ):
        op.execute(f"DROP TABLE {table}")

    op.execute("DROP INDEX uq_users_email_lower")
    op.execute("ALTER TABLE users DROP CONSTRAINT ck_users_failed_logins_nonnegative")
    op.execute(
        """ALTER TABLE users
            DROP COLUMN password_hash, DROP COLUMN email_verified_at, DROP COLUMN failed_login_attempts,
            DROP COLUMN locked_until, DROP COLUMN last_login_at"""
    )
    op.execute("ALTER TABLE users DROP CONSTRAINT ck_users_legacy_role_valid")
    op.execute("UPDATE users SET legacy_role = 'cashier' WHERE legacy_role IS NULL")
    op.execute("ALTER TABLE users ALTER COLUMN legacy_role SET NOT NULL")
    op.execute("ALTER TABLE users RENAME COLUMN legacy_role TO role")
    op.execute(
        "ALTER TABLE users ADD CONSTRAINT ck_users_role_valid CHECK (role IN ('admin', 'manager', 'cashier'))"
    )
