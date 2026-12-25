"""Test data builders and HTTP helpers. All data is fictional."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    Category,
    Order,
    Payment,
    PlatformRole,
    Product,
    Shop,
    ShopAssignment,
    Subscription,
    SubscriptionPlan,
    Tenant,
    TenantMembership,
    User,
)
from app.security.passwords import hash_password

PASSWORD = "Correct-Horse-Battery-9"
_HASH_CACHE: dict[str, str] = {}

CSRF_FIELD = re.compile(r'name="csrf_token" value="([^"]+)"')
CSRF_META = re.compile(r'name="csrf-token" content="([^"]+)"')


def _hash(password: str) -> str:
    # Argon2 is deliberately slow; reuse one hash per password across tests.
    if password not in _HASH_CACHE:
        _HASH_CACHE[password] = hash_password(password)
    return _HASH_CACHE[password]


def unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def make_user(
    db: Session, *, email: str | None = None, verified: bool = True, name: str = "Test User",
    password: str = PASSWORD, active: bool = True,
) -> User:
    user = User(
        email=email or f"{unique('user')}@example.test",
        display_name=name,
        password_hash=_hash(password),
        email_verified_at=datetime.now(timezone.utc) if verified else None,
        is_active=active,
    )
    db.add(user)
    db.flush()
    return user


def make_superadmin(db: Session, **kwargs) -> User:
    user = make_user(db, name="Platform Admin", **kwargs)
    db.add(PlatformRole(user_id=user.id, role="superadmin"))
    db.flush()
    return user


def starter_plan(db: Session) -> SubscriptionPlan:
    return db.scalars(select(SubscriptionPlan).where(SubscriptionPlan.code == "starter")).one()


def make_plan(db: Session, *, max_shops: int, max_staff: int | None = None) -> SubscriptionPlan:
    plan = SubscriptionPlan(code=unique("plan"), name=f"Plan {max_shops}", max_shops=max_shops, max_staff=max_staff)
    db.add(plan)
    db.flush()
    return plan


@dataclass
class Business:
    tenant: Tenant
    shop: Shop
    owner: User
    subscription: Subscription


def make_business(
    db: Session,
    *,
    owner: User | None = None,
    status: str = "active",
    shop_status: str | None = None,
    subscription_status: str | None = None,
    plan: SubscriptionPlan | None = None,
) -> Business:
    owner = owner or make_user(db, name="Owner")
    tenant = Tenant(
        name=unique("Business"), slug=unique("biz"), contact_email=owner.email or "owner@example.test",
        status=status, owner_user_id=owner.id,
    )
    db.add(tenant)
    db.flush()
    shop = Shop(
        tenant_id=tenant.id, name="Main shop", code="MAIN",
        status=shop_status or ("active" if status == "active" else "pending"),
    )
    subscription = Subscription(
        tenant_id=tenant.id, plan_id=(plan or starter_plan(db)).id,
        status=subscription_status or ("active" if status == "active" else "pending"),
    )
    db.add_all([shop, subscription, TenantMembership(tenant_id=tenant.id, user_id=owner.id, role="owner")])
    db.flush()
    return Business(tenant=tenant, shop=shop, owner=owner, subscription=subscription)


def add_shop(db: Session, business: Business, *, code: str = "SECOND", status: str = "active") -> Shop:
    shop = Shop(tenant_id=business.tenant.id, name=f"Shop {code}", code=code, status=status)
    db.add(shop)
    db.flush()
    return shop


def add_member(db: Session, tenant: Tenant, user: User, role: str, shops: tuple[Shop, ...] = ()) -> TenantMembership:
    membership = TenantMembership(tenant_id=tenant.id, user_id=user.id, role=role)
    db.add(membership)
    db.flush()
    for shop in shops:
        db.add(ShopAssignment(tenant_id=tenant.id, membership_id=membership.id, shop_id=shop.id))
    db.flush()
    return membership


def own(shop: Shop) -> dict:
    return {"tenant_id": shop.tenant_id, "shop_id": shop.id}


@dataclass
class Catalog:
    category: Category
    product: Product
    order: Order
    payment: Payment


def make_catalog(db: Session, shop: Shop, *, price: str = "0.500") -> Catalog:
    category = Category(name=unique("Drinks"), **own(shop))
    db.add(category)
    db.flush()
    product = Product(category_id=category.id, sku=unique("SKU"), name="Karak Tea", price=Decimal(price), **own(shop))
    db.add(product)
    db.flush()
    order = Order(
        order_number=unique("ORD"), idempotency_key=unique("order"), subtotal=Decimal(price),
        total_amount=Decimal(price), payment_status="paid", **own(shop),
    )
    db.add(order)
    db.flush()
    payment = Payment(
        order_id=order.id, idempotency_key=unique("pay"), method="cash", amount=Decimal(price), **own(shop)
    )
    db.add(payment)
    db.flush()
    return Catalog(category=category, product=product, order=order, payment=payment)


# --------------------------------------------------------------------------- HTTP helpers


def form_csrf(html: str) -> str:
    match = CSRF_FIELD.search(html)
    assert match, "CSRF field not found in page"
    return match.group(1)


def login(client, email: str, password: str = PASSWORD) -> str:
    """Sign in through the real form and return the session CSRF token (also set as a default header)."""
    page = client.get("/login")
    response = client.post(
        "/login", data={"email": email, "password": password, "csrf_token": form_csrf(page.text)}
    )
    assert response.status_code == 303, response.text
    token = client.get("/api/me").json()["csrf_token"]
    client.headers["X-CSRF-Token"] = token
    return token


def admin_login(client, email: str, password: str = PASSWORD) -> str:
    page = client.get("/superadmin/login")
    response = client.post(
        "/superadmin/login", data={"email": email, "password": password, "csrf_token": form_csrf(page.text)}
    )
    assert response.status_code == 303, response.text
    dashboard = client.get("/superadmin")
    assert dashboard.status_code == 200, dashboard.text
    match = CSRF_META.search(dashboard.text)
    assert match
    return match.group(1)
