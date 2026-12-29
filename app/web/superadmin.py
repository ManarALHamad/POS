"""Superadmin console. Every route depends on ``require_superadmin`` (server-side)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import func, or_, select

from app.core.config import get_settings
from app.db.models import (
    BusinessApplication,
    Order,
    Payment,
    PlatformAuditLog,
    PlatformRole,
    Shop,
    SubscriptionPlan,
    Tenant,
    TenantMembership,
    User,
)
from app.security.deps import DbSession, Superadmin, client_ip, verify_anonymous_csrf
from app.services import accounts, businesses
from app.services.audit import record_platform_action
from app.web.templating import (
    anonymous_csrf_token,
    clear_session_cookie,
    redirect,
    render,
    set_session_cookie,
    with_anonymous_csrf,
)

router = APIRouter(prefix="/superadmin")
ADMIN_COOKIE_PATH = "/superadmin"
PAGE_SIZE = 50


# --------------------------------------------------------------------------- login


@router.get("/login", name="superadmin_login")
def login_form(request: Request) -> Response:
    token = anonymous_csrf_token(request)
    return with_anonymous_csrf(render(request, "superadmin/login.html", csrf_token=token), token)


@router.post("/login", dependencies=[Depends(verify_anonymous_csrf)])
def login_submit(
    request: Request,
    db: DbSession,
    email: Annotated[str, Form(max_length=254)],
    password: Annotated[str, Form(max_length=256)],
) -> Response:
    generic = "Incorrect credentials, or the account is temporarily locked."
    try:
        user = accounts.authenticate(db, email=email, password=password)
    except accounts.AccountError:
        user = None
    if user is None or not accounts.is_superadmin(db, user.id):
        token = anonymous_csrf_token(request)
        page = render(request, "superadmin/login.html", {"error": generic}, csrf_token=token, status_code=400)
        return with_anonymous_csrf(page, token)
    settings = get_settings()
    issued = accounts.create_session(
        db, user, scope="platform", ip_address=client_ip(request), user_agent=request.headers.get("user-agent")
    )
    record_platform_action(
        db, actor_id=user.id, action="superadmin.login", target_type="user", target_id=user.id,
        ip_address=client_ip(request),
    )
    response = redirect("/superadmin")
    set_session_cookie(
        response, name=settings.admin_session_cookie_name, token=issued.token,
        max_age=settings.admin_session_ttl_minutes * 60, path=ADMIN_COOKIE_PATH,
    )
    return response


@router.post("/logout")
def logout(request: Request, admin: Superadmin, db: DbSession) -> Response:
    accounts.revoke_session(db, admin.session)
    record_platform_action(
        db, actor_id=admin.user.id, action="superadmin.logout", target_type="user", target_id=admin.user.id,
        ip_address=client_ip(request),
    )
    response = redirect("/superadmin/login?notice=logged_out")
    clear_session_cookie(response, name=get_settings().admin_session_cookie_name, path=ADMIN_COOKIE_PATH)
    return response


# --------------------------------------------------------------------------- statistics


def platform_statistics(db) -> dict:
    def counts(column) -> dict[str, int]:
        return {status: count for status, count in db.execute(select(column, func.count()).group_by(column))}

    return {
        "tenants": counts(Tenant.status),
        "shops": counts(Shop.status),
        "applications_pending": db.scalar(
            select(func.count(BusinessApplication.id)).where(BusinessApplication.status == "pending_approval")
        ),
        "users_total": db.scalar(select(func.count(User.id))),
        "users_verified": db.scalar(select(func.count(User.id)).where(User.email_verified_at.is_not(None))),
        "orders_total": db.scalar(select(func.count(Order.id))),
        "payments_total": str(
            Decimal(db.scalar(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.status != "voided")))
            .quantize(Decimal("0.001"))
        ),
    }


@router.get("", name="superadmin_dashboard")
def dashboard(request: Request, admin: Superadmin, db: DbSession) -> Response:
    recent = db.scalars(select(PlatformAuditLog).order_by(PlatformAuditLog.created_at.desc()).limit(10)).all()
    return render(
        request, "superadmin/dashboard.html",
        {"stats": platform_statistics(db), "recent": recent}, principal=admin,
    )


@router.get("/api/stats")
def stats_json(admin: Superadmin, db: DbSession) -> dict:
    return platform_statistics(db)


# --------------------------------------------------------------------------- businesses and applications


@router.get("/applications", name="superadmin_applications")
def applications(
    request: Request, admin: Superadmin, db: DbSession, status: str = "pending_approval"
) -> Response:
    query = select(BusinessApplication).order_by(BusinessApplication.submitted_at)
    if status != "all":
        query = query.where(BusinessApplication.status == status)
    rows = db.scalars(query.limit(PAGE_SIZE)).all()
    return render(
        request, "superadmin/applications.html", {"applications": rows, "status": status}, principal=admin
    )


@router.get("/businesses", name="superadmin_businesses")
def business_list(
    request: Request, admin: Superadmin, db: DbSession, status: str = "all",
    q: Annotated[str, Query(max_length=100)] = "",
) -> Response:
    query = select(Tenant).order_by(Tenant.created_at.desc())
    if status != "all":
        query = query.where(Tenant.status == status)
    if q:
        pattern = f"%{q.strip()}%"
        query = query.where(or_(Tenant.name.ilike(pattern), Tenant.slug.ilike(pattern)))
    rows = db.scalars(query.limit(PAGE_SIZE)).all()
    return render(
        request, "superadmin/businesses.html", {"tenants": rows, "status": status, "q": q}, principal=admin
    )


def _business_detail(
    request: Request, admin, db, tenant_id: uuid.UUID, *, error: str | None = None, status_code: int = 200
) -> Response:
    tenant = db.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(404, "Business not found.")
    context = {
        "tenant": tenant,
        "application": tenant.application,
        "subscription": businesses.live_subscription(db, tenant.id),
        "plans": db.scalars(select(SubscriptionPlan).where(SubscriptionPlan.is_active).order_by(SubscriptionPlan.max_shops)).all(),
        "members": db.scalars(select(TenantMembership).where(TenantMembership.tenant_id == tenant.id)).all(),
        "audit": db.scalars(
            select(PlatformAuditLog).where(PlatformAuditLog.tenant_id == tenant.id)
            .order_by(PlatformAuditLog.created_at.desc()).limit(25)
        ).all(),
        "error": error,
    }
    return render(request, "superadmin/business_detail.html", context, principal=admin, status_code=status_code)


@router.get("/businesses/{tenant_id}", name="superadmin_business")
def business_detail(request: Request, tenant_id: uuid.UUID, admin: Superadmin, db: DbSession) -> Response:
    return _business_detail(request, admin, db, tenant_id)


def _business_action(request, admin, db, tenant_id, action, notice: str) -> Response:
    try:
        action()
    except businesses.BusinessError as exc:
        db.rollback()
        return _business_detail(request, admin, db, tenant_id, error=str(exc), status_code=400)
    return redirect(f"/superadmin/businesses/{tenant_id}?notice={notice}")


@router.post("/businesses/{tenant_id}/approve")
def approve(
    request: Request, tenant_id: uuid.UUID, admin: Superadmin, db: DbSession,
    notes: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    return _business_action(
        request, admin, db, tenant_id,
        lambda: businesses.approve_business(
            db, tenant_id=tenant_id, admin=admin.user, notes=notes, ip_address=client_ip(request)
        ),
        "approved",
    )


@router.post("/businesses/{tenant_id}/reject")
def reject(
    request: Request, tenant_id: uuid.UUID, admin: Superadmin, db: DbSession,
    reason: Annotated[str, Form(max_length=2000)] = "",
    notes: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    return _business_action(
        request, admin, db, tenant_id,
        lambda: businesses.reject_business(
            db, tenant_id=tenant_id, admin=admin.user, reason=reason, notes=notes, ip_address=client_ip(request)
        ),
        "rejected",
    )


@router.post("/businesses/{tenant_id}/suspend")
def suspend(
    request: Request, tenant_id: uuid.UUID, admin: Superadmin, db: DbSession,
    reason: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    return _business_action(
        request, admin, db, tenant_id,
        lambda: businesses.suspend_business(
            db, tenant_id=tenant_id, admin=admin.user, reason=reason, ip_address=client_ip(request)
        ),
        "suspended",
    )


@router.post("/businesses/{tenant_id}/reactivate")
def reactivate(
    request: Request, tenant_id: uuid.UUID, admin: Superadmin, db: DbSession,
    reason: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    return _business_action(
        request, admin, db, tenant_id,
        lambda: businesses.reactivate_business(
            db, tenant_id=tenant_id, admin=admin.user, reason=reason, ip_address=client_ip(request)
        ),
        "reactivated",
    )


@router.post("/businesses/{tenant_id}/plan")
def change_plan(
    request: Request, tenant_id: uuid.UUID, admin: Superadmin, db: DbSession,
    plan_id: Annotated[uuid.UUID, Form()],
) -> Response:
    return _business_action(
        request, admin, db, tenant_id,
        lambda: businesses.change_plan(
            db, tenant_id=tenant_id, plan_id=plan_id, admin=admin.user, ip_address=client_ip(request)
        ),
        "updated",
    )


@router.post("/businesses/{tenant_id}/subscription-status")
def subscription_status(
    request: Request, tenant_id: uuid.UUID, admin: Superadmin, db: DbSession,
    status: Annotated[str, Form(max_length=16)],
) -> Response:
    return _business_action(
        request, admin, db, tenant_id,
        lambda: businesses.set_subscription_status(
            db, tenant_id=tenant_id, status=status, admin=admin.user, ip_address=client_ip(request)
        ),
        "updated",
    )


# --------------------------------------------------------------------------- shops


@router.get("/shops", name="superadmin_shops")
def shops(request: Request, admin: Superadmin, db: DbSession, status: str = "all") -> Response:
    query = select(Shop).order_by(Shop.created_at.desc())
    if status != "all":
        query = query.where(Shop.status == status)
    return render(
        request, "superadmin/shops.html",
        {"shops": db.scalars(query.limit(PAGE_SIZE)).all(), "status": status}, principal=admin,
    )


@router.post("/shops/{shop_id}/status")
def shop_status(
    request: Request, shop_id: uuid.UUID, admin: Superadmin, db: DbSession,
    status: Annotated[str, Form(max_length=16)],
    reason: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    try:
        businesses.set_shop_status(
            db, shop_id=shop_id, status=status, admin=admin.user, reason=reason, ip_address=client_ip(request)
        )
    except businesses.BusinessError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    return redirect("/superadmin/shops?notice=updated")


# --------------------------------------------------------------------------- users


@router.get("/users", name="superadmin_users")
def users(
    request: Request, admin: Superadmin, db: DbSession, q: Annotated[str, Query(max_length=100)] = ""
) -> Response:
    query = select(User).order_by(User.created_at.desc())
    if q:
        pattern = f"%{q.strip()}%"
        query = query.where(or_(User.email.ilike(pattern), User.display_name.ilike(pattern)))
    rows = db.scalars(query.limit(PAGE_SIZE)).all()
    admin_ids = set(db.scalars(select(PlatformRole.user_id)))
    return render(
        request, "superadmin/users.html", {"users": rows, "q": q, "admin_ids": admin_ids}, principal=admin
    )


@router.post("/users/{user_id}/{action}")
def user_status(
    request: Request, user_id: uuid.UUID, action: str, admin: Superadmin, db: DbSession,
    reason: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    if action not in ("activate", "deactivate"):
        raise HTTPException(404, "Not found.")
    try:
        businesses.set_user_active(
            db, user_id=user_id, active=action == "activate", admin=admin.user, reason=reason,
            ip_address=client_ip(request),
        )
    except businesses.BusinessError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    return redirect("/superadmin/users?notice=updated")


# --------------------------------------------------------------------------- plans


@router.get("/plans", name="superadmin_plans")
def plans(request: Request, admin: Superadmin, db: DbSession) -> Response:
    rows = db.scalars(select(SubscriptionPlan).order_by(SubscriptionPlan.max_shops, SubscriptionPlan.code)).all()
    return render(request, "superadmin/plans.html", {"plans": rows}, principal=admin)


@router.post("/plans")
def create_plan(
    request: Request, admin: Superadmin, db: DbSession,
    code: Annotated[str, Form(max_length=40)],
    name: Annotated[str, Form(max_length=120)],
    max_shops: Annotated[int, Form(ge=1, le=10000)],
    monthly_price: Annotated[Decimal, Form(ge=Decimal("0"), le=Decimal("999999999.999"))] = Decimal("0.000"),
    max_staff: Annotated[int | None, Form(ge=1, le=100000)] = None,
) -> Response:
    try:
        businesses.create_plan(
            db, code=code, name=name, max_shops=max_shops, max_staff=max_staff,
            monthly_price=monthly_price, admin=admin.user,
            ip_address=client_ip(request),
        )
    except businesses.BusinessError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    return redirect("/superadmin/plans?notice=updated")


@router.post("/plans/{plan_id}/price")
def plan_price(
    request: Request,
    plan_id: uuid.UUID,
    admin: Superadmin,
    db: DbSession,
    monthly_price: Annotated[Decimal, Form(ge=Decimal("0"), le=Decimal("999999999.999"))],
) -> Response:
    try:
        businesses.set_plan_price(
            db, plan_id=plan_id, monthly_price=monthly_price, admin=admin.user,
            ip_address=client_ip(request),
        )
    except businesses.BusinessError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    return redirect("/superadmin/plans?notice=updated")


@router.post("/plans/{plan_id}/limits")
def plan_limits(
    request: Request, plan_id: uuid.UUID, admin: Superadmin, db: DbSession,
    max_shops: Annotated[int, Form(ge=1, le=10000)],
    max_staff: Annotated[int | None, Form(ge=1, le=100000)] = None,
) -> Response:
    try:
        businesses.set_plan_limits(
            db, plan_id=plan_id, max_shops=max_shops, max_staff=max_staff, admin=admin.user,
            ip_address=client_ip(request),
        )
    except businesses.BusinessError as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    return redirect("/superadmin/plans?notice=updated")


# --------------------------------------------------------------------------- audit


@router.get("/audit-logs", name="superadmin_audit")
def audit_logs(
    request: Request, admin: Superadmin, db: DbSession,
    page: Annotated[int, Query(ge=1, le=10000)] = 1,
    action: Annotated[str, Query(max_length=80)] = "",
) -> Response:
    query = select(PlatformAuditLog).order_by(PlatformAuditLog.created_at.desc())
    if action:
        query = query.where(PlatformAuditLog.action == action)
    rows = db.scalars(query.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1)).all()
    return render(
        request, "superadmin/audit_logs.html",
        {"logs": rows[:PAGE_SIZE], "page": page, "has_next": len(rows) > PAGE_SIZE, "action": action},
        principal=admin,
    )
