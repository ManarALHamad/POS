"""Platform-level models: identity, tenants, shops, membership and billing.

These tables are not tenant-scoped through RLS; access to them is enforced by
the authorization layer in ``app.security``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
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
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

TENANT_STATUSES = ("pending_approval", "active", "rejected", "suspended")
APPLICATION_STATUSES = ("pending_approval", "approved", "rejected")
SHOP_STATUSES = ("pending", "active", "inactive", "suspended")
SUBSCRIPTION_STATUSES = ("pending", "trialing", "active", "past_due", "suspended", "cancelled")
LIVE_SUBSCRIPTION_STATUSES = ("pending", "trialing", "active", "past_due", "suspended")
POS_ALLOWED_SUBSCRIPTION_STATUSES = ("trialing", "active")
MEMBERSHIP_ROLES = ("owner", "manager", "cashier")
MEMBERSHIP_STATUSES = ("active", "disabled")
PLATFORM_ROLES = ("superadmin",)
SESSION_SCOPES = ("tenant", "platform")


def _in(column: str, values: tuple[str, ...]) -> str:
    quoted = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({quoted})"


def _created() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "legacy_role IS NULL OR legacy_role IN ('admin', 'manager', 'cashier')",
            name="legacy_role_valid",
        ),
        CheckConstraint("failed_login_attempts >= 0", name="failed_logins_nonnegative"),
        Index("uq_users_email_lower", text("lower(email)"), unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    # Nullable only for staff rows that predate authentication; registration requires it.
    email: Mapped[str | None] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    failed_login_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Deprecated: pre-SaaS global staff role, kept for traceability only.
    legacy_role: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    memberships: Mapped[list[TenantMembership]] = relationship(
        back_populates="user", foreign_keys="TenantMembership.user_id"
    )
    platform_roles: Mapped[list[PlatformRole]] = relationship(
        back_populates="user", foreign_keys="PlatformRole.user_id"
    )

    @property
    def is_email_verified(self) -> bool:
        return self.email_verified_at is not None


class EmailVerificationToken(Base):
    __tablename__ = "email_verification_tokens"
    __table_args__ = (Index("ix_email_verification_tokens_user_id", "user_id"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()

    user: Mapped[User] = relationship()


class UserSession(Base):
    __tablename__ = "user_sessions"
    __table_args__ = (
        CheckConstraint(_in("scope", SESSION_SCOPES), name="scope_valid"),
        Index("ix_user_sessions_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = _created()
    last_seen_at: Mapped[datetime] = _created()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship()


class PlatformRole(Base):
    """Platform authority, deliberately separate from tenant membership roles."""

    __tablename__ = "platform_roles"
    __table_args__ = (
        UniqueConstraint("user_id", "role", name="uq_platform_roles_user_id_role"),
        CheckConstraint(_in("role", PLATFORM_ROLES), name="role_valid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    granted_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = _created()

    user: Mapped[User] = relationship(back_populates="platform_roles", foreign_keys=[user_id])


class Tenant(Base):
    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint(_in("status", TENANT_STATUSES), name="status_valid"),
        Index(
            "uq_tenants_registration_number",
            "registration_number",
            unique=True,
            postgresql_where=text("registration_number IS NOT NULL"),
        ),
        Index("ix_tenants_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    registration_number: Mapped[str | None] = mapped_column(String(64))
    contact_email: Mapped[str] = mapped_column(String(254), nullable=False)
    contact_phone: Mapped[str | None] = mapped_column(String(40))
    country: Mapped[str] = mapped_column(String(2), nullable=False, default="BH")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_approval")
    status_reason: Mapped[str | None] = mapped_column(Text)
    owner_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    owner: Mapped[User] = relationship(foreign_keys=[owner_user_id])
    shops: Mapped[list[Shop]] = relationship(back_populates="tenant", order_by="Shop.created_at")
    memberships: Mapped[list[TenantMembership]] = relationship(back_populates="tenant")
    subscriptions: Mapped[list[Subscription]] = relationship(back_populates="tenant")
    application: Mapped[BusinessApplication | None] = relationship(back_populates="tenant", uselist=False)


class Shop(Base):
    __tablename__ = "shops"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_shops_tenant_id_code"),
        # Target of composite FKs that pin every shop-level row to the right tenant.
        UniqueConstraint("id", "tenant_id", name="uq_shops_id_tenant_id"),
        CheckConstraint(_in("status", SHOP_STATUSES), name="status_valid"),
        Index("ix_shops_tenant_id", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    address: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(String(40))
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Bahrain")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BHD")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    tenant: Mapped[Tenant] = relationship(back_populates="shops")


class TenantMembership(Base):
    __tablename__ = "tenant_memberships"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_tenant_memberships_tenant_id_user_id"),
        UniqueConstraint("id", "tenant_id", name="uq_tenant_memberships_id_tenant_id"),
        CheckConstraint(_in("role", MEMBERSHIP_ROLES), name="role_valid"),
        CheckConstraint(_in("status", MEMBERSHIP_STATUSES), name="status_valid"),
        Index("ix_tenant_memberships_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = _created()

    tenant: Mapped[Tenant] = relationship(back_populates="memberships")
    user: Mapped[User] = relationship(back_populates="memberships", foreign_keys=[user_id])
    shop_assignments: Mapped[list[ShopAssignment]] = relationship(back_populates="membership")


class ShopAssignment(Base):
    """Grants a (typically cashier) membership access to one shop of the same tenant."""

    __tablename__ = "shop_assignments"
    __table_args__ = (
        UniqueConstraint("membership_id", "shop_id", name="uq_shop_assignments_membership_id_shop_id"),
        ForeignKeyConstraint(
            ["membership_id", "tenant_id"],
            ["tenant_memberships.id", "tenant_memberships.tenant_id"],
            name="fk_shop_assignments_membership_tenant",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["shop_id", "tenant_id"],
            ["shops.id", "shops.tenant_id"],
            name="fk_shop_assignments_shop_tenant",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    membership_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    shop_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    created_at: Mapped[datetime] = _created()

    membership: Mapped[TenantMembership] = relationship(
        back_populates="shop_assignments",
        primaryjoin="ShopAssignment.membership_id == TenantMembership.id",
        foreign_keys=[membership_id],
    )
    shop: Mapped[Shop] = relationship(
        primaryjoin="ShopAssignment.shop_id == Shop.id", foreign_keys=[shop_id]
    )


class BusinessApplication(Base):
    __tablename__ = "business_applications"
    __table_args__ = (
        CheckConstraint(_in("status", APPLICATION_STATUSES), name="status_valid"),
        UniqueConstraint("tenant_id", name="uq_business_applications_tenant_id"),
        # A user may hold only one undecided application at a time.
        Index(
            "uq_business_applications_one_pending_per_user",
            "applicant_user_id",
            unique=True,
            postgresql_where=text("status = 'pending_approval'"),
        ),
        Index("ix_business_applications_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False)
    applicant_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    business_name: Mapped[str] = mapped_column(String(160), nullable=False)
    registration_number: Mapped[str | None] = mapped_column(String(64))
    contact_email: Mapped[str] = mapped_column(String(254), nullable=False)
    contact_phone: Mapped[str | None] = mapped_column(String(40))
    shop_name: Mapped[str] = mapped_column(String(160), nullable=False)
    shop_address: Mapped[str | None] = mapped_column(Text)
    shop_phone: Mapped[str | None] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_approval")
    decision_reason: Mapped[str | None] = mapped_column(Text)
    admin_notes: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime] = _created()
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))

    tenant: Mapped[Tenant] = relationship(back_populates="application")
    applicant: Mapped[User] = relationship(foreign_keys=[applicant_user_id])
    reviewed_by: Mapped[User | None] = relationship(foreign_keys=[reviewed_by_id])


class SubscriptionPlan(Base):
    __tablename__ = "subscription_plans"
    __table_args__ = (
        CheckConstraint("max_shops >= 1", name="max_shops_positive"),
        CheckConstraint("max_staff IS NULL OR max_staff >= 1", name="max_staff_positive"),
        CheckConstraint("monthly_price >= 0", name="price_nonnegative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    max_shops: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    max_staff: Mapped[int | None] = mapped_column(Integer)
    monthly_price: Mapped[Decimal] = mapped_column(Numeric(12, 3, asdecimal=True), nullable=False, default=Decimal("0.000"))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BHD")
    is_active: Mapped[bool] = mapped_column(default=True, nullable=False)
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint(_in("status", SUBSCRIPTION_STATUSES), name="status_valid"),
        Index(
            "uq_subscriptions_one_live_per_tenant",
            "tenant_id",
            unique=True,
            postgresql_where=text("status <> 'cancelled'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False)
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("subscription_plans.id", ondelete="RESTRICT"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    tenant: Mapped[Tenant] = relationship(back_populates="subscriptions")
    plan: Mapped[SubscriptionPlan] = relationship()


class PlatformAuditLog(Base):
    __tablename__ = "platform_audit_logs"
    __table_args__ = (
        Index("ix_platform_audit_logs_created_at", "created_at"),
        Index("ix_platform_audit_logs_target", "target_type", "target_id"),
        Index("ix_platform_audit_logs_tenant_id", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    target_type: Mapped[str] = mapped_column(String(40), nullable=False)
    target_id: Mapped[str | None] = mapped_column(String(64))
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"))
    reason: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    created_at: Mapped[datetime] = _created()

    actor: Mapped[User | None] = relationship(foreign_keys=[actor_user_id])


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (Index("ix_notifications_user_id_created_at", "user_id", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _created()
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
