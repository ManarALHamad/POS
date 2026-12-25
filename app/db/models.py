"""Relational model layer for the multi-tenant POS.

Platform-level models live in ``app.db.platform_models`` and are re-exported here
so ``from app.db.models import ...`` keeps working for every model.

Every shop-level record carries ``tenant_id`` and ``shop_id``. A composite
foreign key ``(shop_id, tenant_id) -> shops(id, tenant_id)`` guarantees they agree,
and child records reference parents through ``(parent_id, shop_id)`` so they
cannot be attached to another shop's records. PostgreSQL row-level security
(migration 0004) additionally filters these tables by ``app.tenant_id``.

Financial amounts use fixed precision numerics. Operational records are
retained; foreign keys use RESTRICT except for optional actor attribution.
"""

import secrets
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    func,
)
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.db.base import Base
from app.db.platform_models import (  # noqa: F401 - re-exported public model API
    BusinessApplication,
    EmailVerificationToken,
    Notification,
    PlatformAuditLog,
    PlatformRole,
    Shop,
    ShopAssignment,
    Subscription,
    SubscriptionPlan,
    Tenant,
    TenantMembership,
    User,
    UserSession,
)

MONEY = Numeric(14, 3, asdecimal=True)
PRICE = Numeric(12, 3, asdecimal=True)

# Tables protected by RLS and owned by a shop; used by migrations and tests.
SHOP_SCOPED_TABLES = (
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


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _shop_fk(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        ["shop_id", "tenant_id"],
        ["shops.id", "shops.tenant_id"],
        name=f"fk_{table}_shop_tenant",
        ondelete="RESTRICT",
    )


def _parent_fk(table: str, column: str, parent: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(
        [column, "shop_id"],
        [f"{parent}.id", f"{parent}.shop_id"],
        name=f"fk_{table}_{column}_same_shop",
        ondelete="RESTRICT",
    )


def _id_shop_unique(table: str) -> UniqueConstraint:
    return UniqueConstraint("id", "shop_id", name=f"uq_{table}_id_shop_id")


class ShopOwnedMixin:
    """Ownership columns shared by every shop-level record."""

    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    shop_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)


class Category(ShopOwnedMixin, Base):
    __tablename__ = "categories"
    __table_args__ = (
        UniqueConstraint("shop_id", "name", name="uq_categories_shop_id_name"),
        _id_shop_unique("categories"),
        _shop_fk("categories"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    products: Mapped[list["Product"]] = relationship(
        back_populates="category",
        primaryjoin="Category.id == Product.category_id",
        foreign_keys="Product.category_id",
    )


class Product(ShopOwnedMixin, Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price >= 0", name="price_nonnegative"),
        CheckConstraint("cost IS NULL OR cost >= 0", name="cost_nonnegative"),
        UniqueConstraint("shop_id", "sku", name="uq_products_shop_id_sku"),
        _id_shop_unique("products"),
        _shop_fk("products"),
        _parent_fk("products", "category_id", "categories"),
        Index("ix_products_category_id", "category_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    category_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    sku: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    cost: Mapped[Decimal | None] = mapped_column(PRICE)
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    category: Mapped[Category] = relationship(
        back_populates="products",
        primaryjoin="Product.category_id == Category.id",
        foreign_keys=[category_id],
    )
    order_items: Mapped[list["OrderItem"]] = relationship(
        back_populates="product",
        primaryjoin="Product.id == OrderItem.product_id",
        foreign_keys="OrderItem.product_id",
    )


class Order(ShopOwnedMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("fulfillment_status IN ('pending', 'preparing', 'ready', 'completed', 'cancelled')", name="fulfillment_status_valid"),
        CheckConstraint("payment_status IN ('unpaid', 'partially_paid', 'paid', 'partially_refunded', 'refunded')", name="payment_status_valid"),
        CheckConstraint("subtotal >= 0 AND tax_amount >= 0 AND discount_amount >= 0 AND total_amount >= 0", name="amounts_nonnegative"),
        CheckConstraint("total_amount = subtotal + tax_amount - discount_amount", name="total_matches_components"),
        UniqueConstraint("shop_id", "order_number", name="uq_orders_shop_id_order_number"),
        UniqueConstraint("shop_id", "idempotency_key", name="uq_orders_shop_id_idempotency_key"),
        _id_shop_unique("orders"),
        _shop_fk("orders"),
        Index("ix_orders_created_at", "created_at"),
        Index("ix_orders_fulfillment_status", "fulfillment_status"),
        Index("ix_orders_payment_status", "payment_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    order_number: Mapped[str] = mapped_column(String(40), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    customer_name: Mapped[str | None] = mapped_column(String(120))
    customer_phone: Mapped[str | None] = mapped_column(String(40))
    fulfillment_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    payment_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unpaid")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BHD")
    subtotal: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    tax_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    discount_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    total_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    user: Mapped[User | None] = relationship()
    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order",
        primaryjoin="Order.id == OrderItem.order_id",
        foreign_keys="OrderItem.order_id",
    )
    payments: Mapped[list["Payment"]] = relationship(
        back_populates="order",
        primaryjoin="Order.id == Payment.order_id",
        foreign_keys="Payment.order_id",
    )
    receipt: Mapped["Receipt | None"] = relationship(
        back_populates="order",
        uselist=False,
        primaryjoin="Order.id == Receipt.order_id",
        foreign_keys="Receipt.order_id",
    )


class OrderItem(ShopOwnedMixin, Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price >= 0 AND line_total >= 0", name="amounts_nonnegative"),
        CheckConstraint("line_total = round(quantity * unit_price, 3)", name="line_total_matches_quantity"),
        _shop_fk("order_items"),
        _parent_fk("order_items", "order_id", "orders"),
        _parent_fk("order_items", "product_id", "products"),
        Index("ix_order_items_order_id", "order_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    product_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    product_name: Mapped[str] = mapped_column(String(160), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3, asdecimal=True), nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    line_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    order: Mapped[Order] = relationship(
        back_populates="items", primaryjoin="OrderItem.order_id == Order.id", foreign_keys=[order_id]
    )
    product: Mapped[Product] = relationship(
        back_populates="order_items", primaryjoin="OrderItem.product_id == Product.id", foreign_keys=[product_id]
    )


class Payment(ShopOwnedMixin, Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("method IN ('cash', 'card', 'benefitpay')", name="method_valid"),
        CheckConstraint("status IN ('recorded', 'voided', 'partially_refunded', 'refunded')", name="status_valid"),
        CheckConstraint("amount > 0", name="amount_positive"),
        UniqueConstraint("shop_id", "idempotency_key", name="uq_payments_shop_id_idempotency_key"),
        _id_shop_unique("payments"),
        _shop_fk("payments"),
        _parent_fk("payments", "order_id", "orders"),
        Index("ix_payments_order_id", "order_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="recorded")
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BHD")
    reference: Mapped[str | None] = mapped_column(String(120))
    recorded_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    order: Mapped[Order] = relationship(
        back_populates="payments", primaryjoin="Payment.order_id == Order.id", foreign_keys=[order_id]
    )
    refunds: Mapped[list["Refund"]] = relationship(
        back_populates="payment",
        primaryjoin="Payment.id == Refund.payment_id",
        foreign_keys="Refund.payment_id",
    )
    recorded_by: Mapped[User | None] = relationship()


class Refund(ShopOwnedMixin, Base):
    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("status IN ('recorded', 'voided')", name="status_valid"),
        UniqueConstraint("shop_id", "idempotency_key", name="uq_refunds_shop_id_idempotency_key"),
        _shop_fk("refunds"),
        _parent_fk("refunds", "payment_id", "payments"),
        Index("ix_refunds_payment_id", "payment_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    payment_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(240))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="recorded")
    recorded_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    payment: Mapped[Payment] = relationship(
        back_populates="refunds", primaryjoin="Refund.payment_id == Payment.id", foreign_keys=[payment_id]
    )


class Receipt(ShopOwnedMixin, Base):
    __tablename__ = "receipts"
    __table_args__ = (
        UniqueConstraint("order_id", name="uq_receipts_order_id"),
        UniqueConstraint("shop_id", "receipt_number", name="uq_receipts_shop_id_receipt_number"),
        _shop_fk("receipts"),
        _parent_fk("receipts", "order_id", "orders"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    receipt_number: Mapped[str] = mapped_column(String(48), nullable=False)
    access_token: Mapped[str] = mapped_column(String(96), nullable=False, unique=True, default=lambda: secrets.token_urlsafe(32))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship(
        back_populates="receipt", primaryjoin="Receipt.order_id == Order.id", foreign_keys=[order_id]
    )


class Expense(ShopOwnedMixin, Base):
    __tablename__ = "expenses"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        _shop_fk("expenses"),
        Index("ix_expenses_spent_at", "spent_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    description: Mapped[str] = mapped_column(String(240), nullable=False)
    category: Mapped[str] = mapped_column(String(100), nullable=False)
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BHD")
    spent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    recorded_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    recorded_by: Mapped[User | None] = relationship()


class DailyClosing(ShopOwnedMixin, Base):
    __tablename__ = "daily_closings"
    __table_args__ = (
        UniqueConstraint("shop_id", "business_date", name="uq_daily_closings_shop_id_business_date"),
        # net_total may be negative (expenses above net sales); its components may not (migration 0005).
        CheckConstraint("gross_sales >= 0 AND refunds_total >= 0 AND expenses_total >= 0", name="amounts_nonnegative"),
        CheckConstraint("net_total = gross_sales - refunds_total - expenses_total", name="net_matches_components"),
        _shop_fk("daily_closings"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    business_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BHD")
    order_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gross_sales: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    refunds_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    expenses_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    net_total: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0.000"))
    notes: Mapped[str | None] = mapped_column(Text)
    closed_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    closed_by: Mapped[User | None] = relationship()


class ShopAuditLog(ShopOwnedMixin, Base):
    __tablename__ = "shop_audit_logs"
    __table_args__ = (
        _shop_fk("shop_audit_logs"),
        Index("ix_shop_audit_logs_entity", "entity_type", "entity_id"),
        Index("ix_shop_audit_logs_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    actor: Mapped[User | None] = relationship()


class ShopSetting(ShopOwnedMixin, Base):
    __tablename__ = "shop_settings"
    __table_args__ = (
        UniqueConstraint("shop_id", "key", name="uq_shop_settings_shop_id_key"),
        _shop_fk("shop_settings"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    key: Mapped[str] = mapped_column(String(100), nullable=False)
    value: Mapped[Any] = mapped_column(JSON, nullable=False)
    description: Mapped[str | None] = mapped_column(String(240))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


# Backwards-compatible aliases for the pre-SaaS names.
AuditLog = ShopAuditLog
BusinessSetting = ShopSetting

_FINANCIAL_RECORD_TYPES = (
    Order,
    OrderItem,
    Payment,
    Refund,
    Receipt,
    Expense,
    DailyClosing,
    ShopAuditLog,
    PlatformAuditLog,
)


@event.listens_for(Session, "before_flush")
def prevent_financial_record_deletion(
    session: Session, _flush_context: Any, _instances: Any
) -> None:
    """Keep financial and audit rows append-only through the ORM."""
    if any(isinstance(record, _FINANCIAL_RECORD_TYPES) for record in session.deleted):
        raise ValueError("Financial and audit records cannot be deleted; record a reversal instead")
