"""Business (tenant) lifecycle: applications, approval, suspension, shops, staff and plans.

Every state change made by a Superadmin is written to ``platform_audit_logs``.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.money import quantize_money
from app.db.models import (
    BusinessApplication,
    Shop,
    ShopAssignment,
    Subscription,
    SubscriptionPlan,
    Tenant,
    TenantMembership,
    User,
)
from app.services.audit import record_platform_action, record_shop_action
from app.services.notifications import notify


class BusinessError(ValueError):
    """A rule violation that should be shown to the user."""


class PlanLimitError(BusinessError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_CONTROL_CHARS_EXCEPT_NEWLINES = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]")


def _clean(
    value: str | None, *, field: str, max_length: int, required: bool = False, multiline: bool = False
) -> str | None:
    """Trim and validate free text. Single-line values (names, codes) may not contain
    control characters, so they are safe to place in email subjects and headers."""
    value = (value or "").strip()
    if not value:
        if required:
            raise BusinessError(f"{field} is required.")
        return None
    if len(value) > max_length:
        raise BusinessError(f"{field} must be at most {max_length} characters.")
    pattern = _CONTROL_CHARS_EXCEPT_NEWLINES if multiline else _CONTROL_CHARS
    if pattern.search(value):
        raise BusinessError(f"{field} contains invalid characters.")
    return value


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")[:60]
    return slug or "business"


def _unique_slug(db: Session, name: str) -> str:
    base = slugify(name)
    candidate = base
    while db.scalar(select(Tenant.id).where(Tenant.slug == candidate)) is not None:
        candidate = f"{base}-{secrets.token_hex(3)}"
    return candidate


def live_subscription(db: Session, tenant_id: uuid.UUID) -> Subscription | None:
    return db.scalar(
        select(Subscription).where(Subscription.tenant_id == tenant_id, Subscription.status != "cancelled")
    )


# --------------------------------------------------------------------------- applications


@dataclass
class ApplicationInput:
    business_name: str
    shop_name: str
    registration_number: str | None = None
    contact_phone: str | None = None
    shop_address: str | None = None
    shop_phone: str | None = None


def submit_application(db: Session, *, applicant: User, data: ApplicationInput) -> BusinessApplication:
    """Create a pending tenant, its first pending shop, an owner membership and the application."""
    if not applicant.is_email_verified:
        raise BusinessError("Verify your email address before applying.")
    if not applicant.email:
        raise BusinessError("An email address is required to apply.")
    business_name = _clean(data.business_name, field="Business name", max_length=160, required=True)
    shop_name = _clean(data.shop_name, field="Shop name", max_length=160, required=True)
    registration_number = _clean(data.registration_number, field="Registration number", max_length=64)
    contact_phone = _clean(data.contact_phone, field="Contact phone", max_length=40)
    shop_address = _clean(data.shop_address, field="Shop address", max_length=500, multiline=True)
    shop_phone = _clean(data.shop_phone, field="Shop phone", max_length=40)

    pending = db.scalar(
        select(BusinessApplication.id).where(
            BusinessApplication.applicant_user_id == applicant.id,
            BusinessApplication.status == "pending_approval",
        )
    )
    if pending is not None:
        raise BusinessError("You already have an application awaiting review.")
    if registration_number and db.scalar(
        select(Tenant.id).where(Tenant.registration_number == registration_number)
    ):
        raise BusinessError("A business with this registration number is already registered.")

    plan = db.scalar(select(SubscriptionPlan).where(SubscriptionPlan.code == get_settings().default_plan_code))
    if plan is None:
        raise RuntimeError("Default subscription plan is missing; run the database migrations.")

    tenant = Tenant(
        name=business_name,
        slug=_unique_slug(db, business_name),
        registration_number=registration_number,
        contact_email=applicant.email,
        contact_phone=contact_phone,
        status="pending_approval",
        owner_user_id=applicant.id,
    )
    db.add(tenant)
    db.flush()
    shop = Shop(
        tenant_id=tenant.id,
        name=shop_name,
        code="MAIN",
        address=shop_address,
        phone=shop_phone,
        status="pending",
        timezone=get_settings().business_timezone,
        currency=get_settings().currency,
    )
    membership = TenantMembership(tenant_id=tenant.id, user_id=applicant.id, role="owner", status="active")
    subscription = Subscription(tenant_id=tenant.id, plan_id=plan.id, status="pending")
    application = BusinessApplication(
        tenant_id=tenant.id,
        applicant_user_id=applicant.id,
        business_name=business_name,
        registration_number=registration_number,
        contact_email=applicant.email,
        contact_phone=contact_phone,
        shop_name=shop_name,
        shop_address=shop_address,
        shop_phone=shop_phone,
        status="pending_approval",
    )
    db.add_all([shop, membership, subscription, application])
    try:
        with db.begin_nested():
            db.flush()
    except IntegrityError as exc:  # raced with another submission
        raise BusinessError("This application conflicts with an existing business or application.") from exc
    return application


def _pending_application(db: Session, tenant: Tenant) -> BusinessApplication:
    application = db.scalar(
        select(BusinessApplication).where(BusinessApplication.tenant_id == tenant.id).with_for_update()
    )
    if application is None or application.status != "pending_approval":
        raise BusinessError("This application has already been decided.")
    return application


def _lock_tenant(db: Session, tenant_id: uuid.UUID) -> Tenant:
    tenant = db.scalar(select(Tenant).where(Tenant.id == tenant_id).with_for_update())
    if tenant is None:
        raise BusinessError("Business not found.")
    return tenant


def approve_business(
    db: Session, *, tenant_id: uuid.UUID, admin: User, notes: str | None = None, ip_address: str | None = None
) -> Tenant:
    tenant = _lock_tenant(db, tenant_id)
    application = _pending_application(db, tenant)
    now = utcnow()
    application.status = "approved"
    application.reviewed_at = now
    application.reviewed_by_id = admin.id
    application.admin_notes = _clean(notes, field="Notes", max_length=2000, multiline=True)
    tenant.status = "active"
    tenant.status_reason = None
    tenant.activated_at = now
    for shop in tenant.shops:
        if shop.status == "pending":
            shop.status = "active"
    subscription = live_subscription(db, tenant.id)
    if subscription is not None and subscription.status == "pending":
        subscription.status = "active"
        subscription.started_at = now
    record_platform_action(
        db, actor_id=admin.id, action="business.approved", target_type="tenant",
        target_id=tenant.id, tenant_id=tenant.id, details={"notes": application.admin_notes},
        ip_address=ip_address,
    )
    notify(
        db, user=tenant.owner, tenant_id=tenant.id, kind="business_approved",
        title=f"{tenant.name} has been approved",
        body=f"Your business {tenant.name} has been approved. You can now sign in and use the POS.",
    )
    return tenant


def reject_business(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    admin: User,
    reason: str,
    notes: str | None = None,
    ip_address: str | None = None,
) -> Tenant:
    reason_text = _clean(reason, field="Rejection reason", max_length=2000, required=True, multiline=True)
    tenant = _lock_tenant(db, tenant_id)
    application = _pending_application(db, tenant)
    now = utcnow()
    application.status = "rejected"
    application.reviewed_at = now
    application.reviewed_by_id = admin.id
    application.decision_reason = reason_text
    application.admin_notes = _clean(notes, field="Notes", max_length=2000, multiline=True)
    tenant.status = "rejected"
    tenant.status_reason = reason_text
    for shop in tenant.shops:
        shop.status = "inactive"
    subscription = live_subscription(db, tenant.id)
    if subscription is not None:
        subscription.status = "cancelled"
        subscription.cancelled_at = now
    record_platform_action(
        db, actor_id=admin.id, action="business.rejected", target_type="tenant",
        target_id=tenant.id, tenant_id=tenant.id, reason=reason_text, ip_address=ip_address,
    )
    notify(
        db, user=tenant.owner, tenant_id=tenant.id, kind="business_rejected",
        title=f"{tenant.name} was not approved",
        body=f"Your application for {tenant.name} was not approved.\n\nReason: {reason_text}",
    )
    return tenant


def suspend_business(
    db: Session, *, tenant_id: uuid.UUID, admin: User, reason: str, ip_address: str | None = None
) -> Tenant:
    reason_text = _clean(reason, field="Suspension reason", max_length=2000, required=True, multiline=True)
    tenant = _lock_tenant(db, tenant_id)
    if tenant.status != "active":
        raise BusinessError("Only active businesses can be suspended.")
    tenant.status = "suspended"
    tenant.status_reason = reason_text
    tenant.suspended_at = utcnow()
    record_platform_action(
        db, actor_id=admin.id, action="business.suspended", target_type="tenant",
        target_id=tenant.id, tenant_id=tenant.id, reason=reason_text, ip_address=ip_address,
    )
    notify(
        db, user=tenant.owner, tenant_id=tenant.id, kind="business_suspended",
        title=f"{tenant.name} has been suspended",
        body=f"Access to the POS for {tenant.name} has been suspended.\n\nReason: {reason_text}",
    )
    return tenant


def reactivate_business(
    db: Session, *, tenant_id: uuid.UUID, admin: User, reason: str | None = None, ip_address: str | None = None
) -> Tenant:
    tenant = _lock_tenant(db, tenant_id)
    if tenant.status != "suspended":
        raise BusinessError("Only suspended businesses can be reactivated.")
    tenant.status = "active"
    tenant.status_reason = None
    tenant.suspended_at = None
    reason_text = _clean(reason, field="Reason", max_length=2000, multiline=True)
    record_platform_action(
        db, actor_id=admin.id, action="business.reactivated", target_type="tenant",
        target_id=tenant.id, tenant_id=tenant.id, reason=reason_text, ip_address=ip_address,
    )
    notify(
        db, user=tenant.owner, tenant_id=tenant.id, kind="business_reactivated",
        title=f"{tenant.name} has been reactivated",
        body=f"Access to the POS for {tenant.name} has been restored.",
    )
    return tenant


# --------------------------------------------------------------------------- shops and plans


def create_shop(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    name: str,
    code: str,
    actor: User,
    address: str | None = None,
    phone: str | None = None,
    ip_address: str | None = None,
) -> Shop:
    """Add a shop to an active tenant, enforcing the subscription plan's shop limit.

    The tenant row is locked so concurrent requests cannot both pass the limit check.
    """
    tenant = _lock_tenant(db, tenant_id)
    if tenant.status != "active":
        raise BusinessError("Shops can only be added to active businesses.")
    name_clean = _clean(name, field="Shop name", max_length=160, required=True)
    code_clean = (_clean(code, field="Shop code", max_length=32, required=True) or "").upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]*", code_clean):
        raise BusinessError("Shop code may contain only letters, digits, '-' and '_'.")
    subscription = live_subscription(db, tenant.id)
    if subscription is None:
        raise PlanLimitError("This business has no active subscription.")
    shop_count = db.scalar(select(func.count(Shop.id)).where(Shop.tenant_id == tenant.id)) or 0
    if shop_count >= subscription.plan.max_shops:
        raise PlanLimitError(
            f"The {subscription.plan.name} plan allows {subscription.plan.max_shops} shop(s). "
            "Upgrade the subscription to add more."
        )
    if db.scalar(select(Shop.id).where(Shop.tenant_id == tenant.id, Shop.code == code_clean)):
        raise BusinessError("Another shop in this business already uses that code.")
    shop = Shop(
        tenant_id=tenant.id,
        name=name_clean,
        code=code_clean,
        address=_clean(address, field="Address", max_length=500, multiline=True),
        phone=_clean(phone, field="Phone", max_length=40),
        status="active",
        timezone=get_settings().business_timezone,
        currency=get_settings().currency,
    )
    db.add(shop)
    db.flush()
    record_shop_action(
        db, tenant_id=tenant.id, shop_id=shop.id, actor_id=actor.id, action="shop.created",
        entity_type="shop", entity_id=shop.id, details={"code": shop.code}, ip_address=ip_address,
    )
    return shop


def change_plan(
    db: Session, *, tenant_id: uuid.UUID, plan_id: uuid.UUID, admin: User, ip_address: str | None = None
) -> Subscription:
    tenant = _lock_tenant(db, tenant_id)
    plan = db.get(SubscriptionPlan, plan_id)
    if plan is None or not plan.is_active:
        raise BusinessError("Choose an active plan.")
    shop_count = db.scalar(select(func.count(Shop.id)).where(Shop.tenant_id == tenant.id)) or 0
    if shop_count > plan.max_shops:
        raise PlanLimitError(f"The business has {shop_count} shops; {plan.name} allows {plan.max_shops}.")
    subscription = live_subscription(db, tenant.id)
    previous = subscription.plan.code if subscription else None
    if subscription is None:
        subscription = Subscription(
            tenant_id=tenant.id, plan_id=plan.id,
            status="active" if tenant.status == "active" else "pending",
            started_at=utcnow() if tenant.status == "active" else None,
        )
        db.add(subscription)
    else:
        subscription.plan_id = plan.id
    db.flush()
    db.refresh(subscription)
    record_platform_action(
        db, actor_id=admin.id, action="subscription.plan_changed", target_type="subscription",
        target_id=subscription.id, tenant_id=tenant.id,
        details={"from": previous, "to": plan.code}, ip_address=ip_address,
    )
    return subscription


def set_subscription_status(
    db: Session, *, tenant_id: uuid.UUID, status: str, admin: User, ip_address: str | None = None
) -> Subscription:
    if status not in ("trialing", "active", "past_due", "suspended", "cancelled"):
        raise BusinessError("Unknown subscription status.")
    _lock_tenant(db, tenant_id)
    subscription = live_subscription(db, tenant_id)
    if subscription is None:
        raise BusinessError("This business has no live subscription.")
    previous = subscription.status
    subscription.status = status
    if status == "cancelled":
        subscription.cancelled_at = utcnow()
    record_platform_action(
        db, actor_id=admin.id, action="subscription.status_changed", target_type="subscription",
        target_id=subscription.id, tenant_id=tenant_id, details={"from": previous, "to": status},
        ip_address=ip_address,
    )
    return subscription


def set_shop_status(
    db: Session, *, shop_id: uuid.UUID, status: str, admin: User, reason: str | None = None,
    ip_address: str | None = None,
) -> Shop:
    if status not in ("active", "inactive", "suspended"):
        raise BusinessError("Unknown shop status.")
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise BusinessError("Shop not found.")
    if status == "active" and shop.tenant.status != "active":
        raise BusinessError("Approve or reactivate the business before activating its shops.")
    previous = shop.status
    shop.status = status
    record_platform_action(
        db, actor_id=admin.id, action="shop.status_changed", target_type="shop", target_id=shop.id,
        tenant_id=shop.tenant_id, reason=_clean(reason, field="Reason", max_length=2000, multiline=True),
        details={"from": previous, "to": status}, ip_address=ip_address,
    )
    return shop


def set_plan_limits(
    db: Session, *, plan_id: uuid.UUID, max_shops: int, max_staff: int | None, admin: User,
    ip_address: str | None = None,
) -> SubscriptionPlan:
    plan = db.get(SubscriptionPlan, plan_id)
    if plan is None:
        raise BusinessError("Plan not found.")
    if max_shops < 1 or (max_staff is not None and max_staff < 1):
        raise BusinessError("Limits must be at least 1.")
    previous = {"max_shops": plan.max_shops, "max_staff": plan.max_staff}
    plan.max_shops = max_shops
    plan.max_staff = max_staff
    record_platform_action(
        db, actor_id=admin.id, action="plan.limits_changed", target_type="subscription_plan",
        target_id=plan.id, details={"from": previous, "to": {"max_shops": max_shops, "max_staff": max_staff}},
        ip_address=ip_address,
    )
    return plan


def set_plan_price(
    db: Session, *, plan_id: uuid.UUID, monthly_price: Decimal, admin: User,
    ip_address: str | None = None,
) -> SubscriptionPlan:
    plan = db.get(SubscriptionPlan, plan_id)
    if plan is None:
        raise BusinessError("Plan not found.")
    price = _validated_plan_price(monthly_price)
    previous = plan.monthly_price
    plan.monthly_price = price
    record_platform_action(
        db, actor_id=admin.id, action="plan.price_changed", target_type="subscription_plan",
        target_id=plan.id,
        details={"from": format(previous, ".3f"), "to": format(price, ".3f"), "currency": plan.currency},
        ip_address=ip_address,
    )
    return plan


def _validated_plan_price(value: Decimal) -> Decimal:
    try:
        price = quantize_money(value)
    except (TypeError, ValueError) as exc:
        raise BusinessError("Monthly price must be a valid nonnegative BHD amount.") from exc
    if price < 0:
        raise BusinessError("Monthly price cannot be negative.")
    if price != value:
        raise BusinessError("Monthly price supports up to three decimal places.")
    if price > Decimal("999999999.999"):
        raise BusinessError("Monthly price is too large.")
    return price


def create_plan(
    db: Session, *, code: str, name: str, max_shops: int, max_staff: int | None, admin: User,
    monthly_price: Decimal = Decimal("0.000"),
    ip_address: str | None = None,
) -> SubscriptionPlan:
    code_clean = (_clean(code, field="Plan code", max_length=40, required=True) or "").lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", code_clean):
        raise BusinessError("Plan code may contain only lowercase letters, digits, '-' and '_'.")
    if db.scalar(select(SubscriptionPlan.id).where(SubscriptionPlan.code == code_clean)):
        raise BusinessError("A plan with this code already exists.")
    if max_shops < 1 or (max_staff is not None and max_staff < 1):
        raise BusinessError("Limits must be at least 1.")
    monthly_price = _validated_plan_price(monthly_price)
    plan = SubscriptionPlan(
        code=code_clean,
        name=_clean(name, field="Plan name", max_length=120, required=True),
        max_shops=max_shops,
        max_staff=max_staff,
        monthly_price=monthly_price,
    )
    db.add(plan)
    db.flush()
    record_platform_action(
        db, actor_id=admin.id, action="plan.created", target_type="subscription_plan", target_id=plan.id,
        details={
            "code": plan.code,
            "max_shops": max_shops,
            "max_staff": max_staff,
            "monthly_price": format(monthly_price, ".3f"),
            "currency": plan.currency,
        },
        ip_address=ip_address,
    )
    return plan


# --------------------------------------------------------------------------- users and staff


def set_user_active(
    db: Session, *, user_id: uuid.UUID, active: bool, admin: User, reason: str | None = None,
    ip_address: str | None = None,
) -> User:
    from app.services.accounts import revoke_all_sessions

    user = db.get(User, user_id)
    if user is None:
        raise BusinessError("User not found.")
    if user.id == admin.id and not active:
        raise BusinessError("You cannot deactivate your own account.")
    user.is_active = active
    if not active:
        revoke_all_sessions(db, user.id)
    record_platform_action(
        db, actor_id=admin.id, action="user.activated" if active else "user.deactivated",
        target_type="user", target_id=user.id, reason=_clean(reason, field="Reason", max_length=2000, multiline=True),
        ip_address=ip_address,
    )
    return user


def add_staff_member(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    shop_id: uuid.UUID,
    email: str,
    role: str,
    actor: User,
    ip_address: str | None = None,
) -> TenantMembership:
    """Give an existing verified user a role in a tenant, assigned to one shop."""
    from app.services.accounts import find_user_by_email, normalize_email

    if role not in ("manager", "cashier"):
        raise BusinessError("Staff role must be manager or cashier.")
    tenant = _lock_tenant(db, tenant_id)
    user = find_user_by_email(db, normalize_email(email))
    if user is None or not user.is_email_verified or not user.is_active:
        raise BusinessError("No verified, active account uses that email. Ask the person to register first.")
    membership = db.scalar(
        select(TenantMembership).where(
            TenantMembership.tenant_id == tenant.id, TenantMembership.user_id == user.id
        )
    )
    if membership is None:
        subscription = live_subscription(db, tenant.id)
        member_count = db.scalar(
            select(func.count(TenantMembership.id)).where(TenantMembership.tenant_id == tenant.id)
        ) or 0
        if subscription and subscription.plan.max_staff is not None and member_count >= subscription.plan.max_staff:
            raise PlanLimitError(f"The {subscription.plan.name} plan allows {subscription.plan.max_staff} staff.")
        membership = TenantMembership(tenant_id=tenant.id, user_id=user.id, role=role, status="active")
        db.add(membership)
        db.flush()
    elif membership.role == "owner":
        raise BusinessError("That person is already an owner of this business.")
    else:
        membership.role = role
        membership.status = "active"
    if db.scalar(
        select(ShopAssignment.id).where(
            ShopAssignment.membership_id == membership.id, ShopAssignment.shop_id == shop_id
        )
    ) is None:
        db.add(ShopAssignment(tenant_id=tenant.id, membership_id=membership.id, shop_id=shop_id))
    db.flush()
    record_shop_action(
        db, tenant_id=tenant.id, shop_id=shop_id, actor_id=actor.id, action="staff.assigned",
        entity_type="membership", entity_id=membership.id, details={"user_id": str(user.id), "role": role},
        ip_address=ip_address,
    )
    return membership
