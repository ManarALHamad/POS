"""Initial POS database schema.

Revision ID: 0001_initial_database
Revises: None
"""
from alembic import op

revision = "0001_initial_database"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('CREATE TABLE business_settings (\n\tid UUID NOT NULL, \n\tkey VARCHAR(100) NOT NULL, \n\tvalue JSON NOT NULL, \n\tdescription VARCHAR(240), \n\tupdated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_business_settings PRIMARY KEY (id), \n\tCONSTRAINT uq_business_settings_key UNIQUE (key)\n)')
    op.execute('CREATE TABLE categories (\n\tid UUID NOT NULL, \n\tname VARCHAR(100) NOT NULL, \n\tdescription TEXT, \n\tis_active BOOLEAN NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_categories PRIMARY KEY (id), \n\tCONSTRAINT uq_categories_name UNIQUE (name)\n)')
    op.execute("CREATE TABLE users (\n\tid UUID NOT NULL, \n\tdisplay_name VARCHAR(120) NOT NULL, \n\temail VARCHAR(254), \n\trole VARCHAR(20) NOT NULL, \n\tis_active BOOLEAN NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_users PRIMARY KEY (id), \n\tCONSTRAINT ck_users_role_valid CHECK (role IN ('admin', 'manager', 'cashier')), \n\tCONSTRAINT uq_users_email UNIQUE (email)\n)")
    op.execute('CREATE TABLE audit_logs (\n\tid UUID NOT NULL, \n\tactor_id UUID, \n\taction VARCHAR(80) NOT NULL, \n\tentity_type VARCHAR(80) NOT NULL, \n\tentity_id VARCHAR(64), \n\tdetails JSON, \n\tip_address VARCHAR(45), \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_audit_logs PRIMARY KEY (id), \n\tCONSTRAINT fk_audit_logs_actor_id_users FOREIGN KEY(actor_id) REFERENCES users (id) ON DELETE SET NULL\n)')
    op.execute('CREATE INDEX ix_audit_logs_created_at ON audit_logs (created_at)')
    op.execute('CREATE INDEX ix_audit_logs_entity ON audit_logs (entity_type, entity_id)')
    op.execute('CREATE TABLE daily_closings (\n\tid UUID NOT NULL, \n\tbusiness_date DATE NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\torder_count INTEGER NOT NULL, \n\tgross_sales NUMERIC(14, 3) NOT NULL, \n\trefunds_total NUMERIC(14, 3) NOT NULL, \n\texpenses_total NUMERIC(14, 3) NOT NULL, \n\tnet_total NUMERIC(14, 3) NOT NULL, \n\tnotes TEXT, \n\tclosed_by_id UUID, \n\tclosed_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_daily_closings PRIMARY KEY (id), \n\tCONSTRAINT uq_daily_closings_business_date UNIQUE (business_date), \n\tCONSTRAINT ck_daily_closings_totals_nonnegative CHECK (gross_sales >= 0 AND refunds_total >= 0 AND expenses_total >= 0 AND net_total >= 0), \n\tCONSTRAINT ck_daily_closings_net_matches_components CHECK (net_total = gross_sales - refunds_total - expenses_total), \n\tCONSTRAINT fk_daily_closings_closed_by_id_users FOREIGN KEY(closed_by_id) REFERENCES users (id) ON DELETE RESTRICT\n)')
    op.execute('CREATE TABLE expenses (\n\tid UUID NOT NULL, \n\tdescription VARCHAR(240) NOT NULL, \n\tcategory VARCHAR(100) NOT NULL, \n\tamount NUMERIC(14, 3) NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\tspent_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\trecorded_by_id UUID, \n\tnotes TEXT, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_expenses PRIMARY KEY (id), \n\tCONSTRAINT ck_expenses_amount_positive CHECK (amount > 0), \n\tCONSTRAINT fk_expenses_recorded_by_id_users FOREIGN KEY(recorded_by_id) REFERENCES users (id) ON DELETE RESTRICT\n)')
    op.execute('CREATE INDEX ix_expenses_spent_at ON expenses (spent_at)')
    op.execute("CREATE TABLE orders (\n\tid UUID NOT NULL, \n\torder_number VARCHAR(40) NOT NULL, \n\tidempotency_key VARCHAR(128) NOT NULL, \n\tuser_id UUID, \n\tcustomer_name VARCHAR(120), \n\tcustomer_phone VARCHAR(40), \n\tfulfillment_status VARCHAR(24) NOT NULL, \n\tpayment_status VARCHAR(24) NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\tsubtotal NUMERIC(14, 3) NOT NULL, \n\ttax_amount NUMERIC(14, 3) NOT NULL, \n\tdiscount_amount NUMERIC(14, 3) NOT NULL, \n\ttotal_amount NUMERIC(14, 3) NOT NULL, \n\tnotes TEXT, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_orders PRIMARY KEY (id), \n\tCONSTRAINT ck_orders_fulfillment_status_valid CHECK (fulfillment_status IN ('pending', 'preparing', 'ready', 'completed', 'cancelled')), \n\tCONSTRAINT ck_orders_payment_status_valid CHECK (payment_status IN ('unpaid', 'partially_paid', 'paid', 'partially_refunded', 'refunded')), \n\tCONSTRAINT ck_orders_amounts_nonnegative CHECK (subtotal >= 0 AND tax_amount >= 0 AND discount_amount >= 0 AND total_amount >= 0), \n\tCONSTRAINT ck_orders_total_matches_components CHECK (total_amount = subtotal + tax_amount - discount_amount), \n\tCONSTRAINT uq_orders_order_number UNIQUE (order_number), \n\tCONSTRAINT uq_orders_idempotency_key UNIQUE (idempotency_key), \n\tCONSTRAINT fk_orders_user_id_users FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE RESTRICT\n)")
    op.execute('CREATE INDEX ix_orders_created_at ON orders (created_at)')
    op.execute('CREATE INDEX ix_orders_fulfillment_status ON orders (fulfillment_status)')
    op.execute('CREATE INDEX ix_orders_payment_status ON orders (payment_status)')
    op.execute('CREATE TABLE products (\n\tid UUID NOT NULL, \n\tcategory_id UUID NOT NULL, \n\tsku VARCHAR(64) NOT NULL, \n\tname VARCHAR(160) NOT NULL, \n\tdescription TEXT, \n\tprice NUMERIC(12, 3) NOT NULL, \n\tcost NUMERIC(12, 3), \n\tis_active BOOLEAN NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_products PRIMARY KEY (id), \n\tCONSTRAINT ck_products_price_nonnegative CHECK (price >= 0), \n\tCONSTRAINT ck_products_cost_nonnegative CHECK (cost IS NULL OR cost >= 0), \n\tCONSTRAINT fk_products_category_id_categories FOREIGN KEY(category_id) REFERENCES categories (id) ON DELETE RESTRICT, \n\tCONSTRAINT uq_products_sku UNIQUE (sku)\n)')
    op.execute('CREATE INDEX ix_products_category_id ON products (category_id)')
    op.execute('CREATE TABLE order_items (\n\tid UUID NOT NULL, \n\torder_id UUID NOT NULL, \n\tproduct_id UUID NOT NULL, \n\tproduct_name VARCHAR(160) NOT NULL, \n\tquantity NUMERIC(12, 3) NOT NULL, \n\tunit_price NUMERIC(12, 3) NOT NULL, \n\tline_total NUMERIC(14, 3) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_order_items PRIMARY KEY (id), \n\tCONSTRAINT ck_order_items_quantity_positive CHECK (quantity > 0), \n\tCONSTRAINT ck_order_items_amounts_nonnegative CHECK (unit_price >= 0 AND line_total >= 0), \n\tCONSTRAINT ck_order_items_line_total_matches_quantity CHECK (line_total = round(quantity * unit_price, 3)), \n\tCONSTRAINT fk_order_items_order_id_orders FOREIGN KEY(order_id) REFERENCES orders (id) ON DELETE RESTRICT, \n\tCONSTRAINT fk_order_items_product_id_products FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE RESTRICT\n)')
    op.execute('CREATE INDEX ix_order_items_order_id ON order_items (order_id)')
    op.execute("CREATE TABLE payments (\n\tid UUID NOT NULL, \n\torder_id UUID NOT NULL, \n\tidempotency_key VARCHAR(128) NOT NULL, \n\tmethod VARCHAR(20) NOT NULL, \n\tstatus VARCHAR(24) NOT NULL, \n\tamount NUMERIC(14, 3) NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\treference VARCHAR(120), \n\trecorded_by_id UUID, \n\trecorded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_payments PRIMARY KEY (id), \n\tCONSTRAINT ck_payments_method_valid CHECK (method IN ('cash', 'card', 'benefitpay')), \n\tCONSTRAINT ck_payments_status_valid CHECK (status IN ('recorded', 'voided', 'partially_refunded', 'refunded')), \n\tCONSTRAINT ck_payments_amount_positive CHECK (amount > 0), \n\tCONSTRAINT fk_payments_order_id_orders FOREIGN KEY(order_id) REFERENCES orders (id) ON DELETE RESTRICT, \n\tCONSTRAINT uq_payments_idempotency_key UNIQUE (idempotency_key), \n\tCONSTRAINT fk_payments_recorded_by_id_users FOREIGN KEY(recorded_by_id) REFERENCES users (id) ON DELETE RESTRICT\n)")
    op.execute('CREATE INDEX ix_payments_order_id ON payments (order_id)')
    op.execute('CREATE TABLE receipts (\n\tid UUID NOT NULL, \n\torder_id UUID NOT NULL, \n\treceipt_number VARCHAR(48) NOT NULL, \n\taccess_token VARCHAR(96) NOT NULL, \n\tsnapshot JSON NOT NULL, \n\tissued_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE, \n\tCONSTRAINT pk_receipts PRIMARY KEY (id), \n\tCONSTRAINT uq_receipts_order_id UNIQUE (order_id), \n\tCONSTRAINT fk_receipts_order_id_orders FOREIGN KEY(order_id) REFERENCES orders (id) ON DELETE RESTRICT, \n\tCONSTRAINT uq_receipts_receipt_number UNIQUE (receipt_number), \n\tCONSTRAINT uq_receipts_access_token UNIQUE (access_token)\n)')
    op.execute("CREATE TABLE refunds (\n\tid UUID NOT NULL, \n\tpayment_id UUID NOT NULL, \n\tidempotency_key VARCHAR(128) NOT NULL, \n\tamount NUMERIC(14, 3) NOT NULL, \n\treason VARCHAR(240), \n\tstatus VARCHAR(20) NOT NULL, \n\trecorded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, \n\tCONSTRAINT pk_refunds PRIMARY KEY (id), \n\tCONSTRAINT ck_refunds_amount_positive CHECK (amount > 0), \n\tCONSTRAINT ck_refunds_status_valid CHECK (status IN ('recorded', 'voided')), \n\tCONSTRAINT fk_refunds_payment_id_payments FOREIGN KEY(payment_id) REFERENCES payments (id) ON DELETE RESTRICT, \n\tCONSTRAINT uq_refunds_idempotency_key UNIQUE (idempotency_key)\n)")
    op.execute('CREATE INDEX ix_refunds_payment_id ON refunds (payment_id)')


def downgrade() -> None:
    op.execute('DROP TABLE "refunds"')
    op.execute('DROP TABLE "receipts"')
    op.execute('DROP TABLE "payments"')
    op.execute('DROP TABLE "order_items"')
    op.execute('DROP TABLE "products"')
    op.execute('DROP TABLE "orders"')
    op.execute('DROP TABLE "expenses"')
    op.execute('DROP TABLE "daily_closings"')
    op.execute('DROP TABLE "audit_logs"')
    op.execute('DROP TABLE "users"')
    op.execute('DROP TABLE "categories"')
    op.execute('DROP TABLE "business_settings"')
