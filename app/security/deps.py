"""FastAPI dependencies for authentication, CSRF and tenant-scoped authorization.

Rules enforced here:

* Tenant and Superadmin sessions use different cookies and scopes. A tenant
  session never authorizes Superadmin routes, whatever roles the user holds.
* Superadmin access is re-checked against ``platform_roles`` on every request.
* A shop is resolved only from the server-side record. Its tenant comes from
  the database, never from client input. The caller must hold an active
  membership, and cashiers must also be assigned to that shop. Non-members get
  404, so the response does not reveal whether the shop exists.
* The tenant's approval status, the shop's operational status and the
  subscription status must all allow POS use.
* Once authorized, the session's RLS context is pinned to the shop's tenant.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Path, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import (
    Shop,
    ShopAssignment,
    Tenant,
    TenantMembership,
    User,
    UserSession,
)
from app.db.platform_models import POS_ALLOWED_SUBSCRIPTION_STATUSES
from app.db.session import set_rls_context, transactional_db
from app.security.tokens import tokens_match
from app.services.accounts import is_superadmin, resolve_session
from app.services.businesses import live_subscription

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CSRF_HEADER = "x-csrf-token"
CSRF_FORM_FIELD = "csrf_token"
ANON_CSRF_COOKIE = "pos_csrf"

# Function scope: commit happens before the response is sent (see transactional_db).
DbSession = Annotated[Session, Depends(transactional_db, scope="function")]


class AuthenticationRequired(Exception):
    def __init__(self, scope: str) -> None:
        self.scope = scope


@dataclass
class Principal:
    user: User
    session: UserSession


@dataclass
class ShopContext:
    principal: Principal
    tenant: Tenant
    shop: Shop
    membership: TenantMembership

    @property
    def user(self) -> User:
        return self.principal.user

    @property
    def role(self) -> str:
        return self.membership.role

    @property
    def tenant_id(self) -> uuid.UUID:
        return self.tenant.id

    @property
    def shop_id(self) -> uuid.UUID:
        return self.shop.id


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _submitted_csrf(request: Request) -> str | None:
    header = request.headers.get(CSRF_HEADER)
    if header:
        return header
    content_type = request.headers.get("content-type", "")
    if content_type.startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        form = await request.form()  # Starlette caches the parsed form for the endpoint
        value = form.get(CSRF_FORM_FIELD)
        return value if isinstance(value, str) else None
    return None


async def _check_csrf(request: Request, expected: str) -> None:
    if request.method in SAFE_METHODS:
        return
    if not tokens_match(expected, await _submitted_csrf(request)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "CSRF token missing or invalid.")


async def verify_anonymous_csrf(request: Request) -> None:
    """Double-submit check for forms shown before login (login, register)."""
    expected = request.cookies.get(ANON_CSRF_COOKIE)
    if not expected:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "CSRF token missing or invalid.")
    await _check_csrf(request, expected)


def optional_principal(request: Request, db: DbSession) -> Principal | None:
    settings = get_settings()
    record = resolve_session(db, request.cookies.get(settings.session_cookie_name), scope="tenant")
    if record is None:
        return None
    return Principal(user=db.get(User, record.user_id), session=record)  # type: ignore[arg-type]


async def require_user(
    request: Request, principal: Annotated[Principal | None, Depends(optional_principal)]
) -> Principal:
    if principal is None:
        raise AuthenticationRequired("tenant")
    await _check_csrf(request, principal.session.csrf_token)
    return principal


async def require_superadmin(request: Request, db: DbSession) -> Principal:
    settings = get_settings()
    record = resolve_session(db, request.cookies.get(settings.admin_session_cookie_name), scope="platform")
    if record is None or not is_superadmin(db, record.user_id):
        raise AuthenticationRequired("platform")
    await _check_csrf(request, record.csrf_token)
    # Platform administration legitimately spans tenants; opt in explicitly.
    set_rls_context(db, bypass=True)
    return Principal(user=db.get(User, record.user_id), session=record)  # type: ignore[arg-type]


CurrentUser = Annotated[Principal, Depends(require_user)]
Superadmin = Annotated[Principal, Depends(require_superadmin)]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")


def get_shop_context(
    shop_id: Annotated[uuid.UUID, Path()], principal: CurrentUser, db: DbSession
) -> ShopContext:
    shop = db.get(Shop, shop_id)
    if shop is None:
        raise _not_found()
    membership = db.scalar(
        select(TenantMembership).where(
            TenantMembership.tenant_id == shop.tenant_id,
            TenantMembership.user_id == principal.user.id,
            TenantMembership.status == "active",
        )
    )
    if membership is None:
        raise _not_found()
    if membership.role == "cashier" and db.scalar(
        select(ShopAssignment.id).where(
            ShopAssignment.membership_id == membership.id, ShopAssignment.shop_id == shop.id
        )
    ) is None:
        raise _not_found()

    tenant = shop.tenant
    if tenant.status != "active":
        messages = {
            "pending_approval": "This business is awaiting approval.",
            "rejected": "This business application was rejected.",
            "suspended": "This business is suspended.",
        }
        raise HTTPException(status.HTTP_403_FORBIDDEN, messages.get(tenant.status, "Business not active."))
    if shop.status != "active":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This shop is not active.")
    subscription = live_subscription(db, tenant.id)
    if subscription is None or subscription.status not in POS_ALLOWED_SUBSCRIPTION_STATUSES:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "The subscription for this business is not active.")

    set_rls_context(db, tenant_id=tenant.id)
    return ShopContext(principal=principal, tenant=tenant, shop=shop, membership=membership)


ShopCtx = Annotated[ShopContext, Depends(get_shop_context)]


def require_roles(*roles: str):
    """Dependency factory restricting a shop route to membership roles."""

    def dependency(ctx: ShopCtx) -> ShopContext:
        if ctx.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Your role does not allow this action.")
        return ctx

    return dependency


ManagerCtx = Annotated[ShopContext, Depends(require_roles("owner", "manager"))]
OwnerCtx = Annotated[ShopContext, Depends(require_roles("owner"))]


def get_owned_tenant(
    tenant_id: Annotated[uuid.UUID, Path()], principal: CurrentUser, db: DbSession
) -> Tenant:
    """Resolve a tenant for owner-only, tenant-level actions (for example adding a shop)."""
    membership = db.scalar(
        select(TenantMembership).where(
            TenantMembership.tenant_id == tenant_id,
            TenantMembership.user_id == principal.user.id,
            TenantMembership.status == "active",
        )
    )
    if membership is None:
        raise _not_found()
    if membership.role != "owner":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the business owner can do this.")
    tenant = db.get(Tenant, tenant_id)
    assert tenant is not None
    set_rls_context(db, tenant_id=tenant.id)
    return tenant
