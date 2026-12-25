"""Public account pages: registration, email verification, login and the owner dashboard."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import BusinessApplication, Notification, ShopAssignment, TenantMembership
from app.security.deps import (
    CurrentUser,
    DbSession,
    client_ip,
    verify_anonymous_csrf,
)
from app.security.passwords import PasswordPolicyError
from app.services import accounts
from app.services.businesses import ApplicationInput, BusinessError, submit_application
from app.web.templating import (
    anonymous_csrf_token,
    clear_session_cookie,
    redirect,
    render,
    set_session_cookie,
    with_anonymous_csrf,
)

router = APIRouter()


def _anonymous_form(request: Request, template: str, context: dict | None = None, status_code: int = 200) -> Response:
    token = anonymous_csrf_token(request)
    response = render(request, template, context, csrf_token=token, status_code=status_code)
    return with_anonymous_csrf(response, token)


# --------------------------------------------------------------------------- registration


@router.get("/register", name="register")
def register_form(request: Request) -> Response:
    return _anonymous_form(request, "auth/register.html")


@router.post("/register", dependencies=[Depends(verify_anonymous_csrf)])
def register_submit(
    request: Request,
    db: DbSession,
    display_name: Annotated[str, Form(max_length=120)],
    email: Annotated[str, Form(max_length=254)],
    password: Annotated[str, Form(max_length=256)],
    password_confirm: Annotated[str, Form(max_length=256)],
) -> Response:
    values = {"display_name": display_name, "email": email}
    if password != password_confirm:
        return _anonymous_form(request, "auth/register.html", {"error": "Passwords do not match.", **values}, 400)
    try:
        accounts.register_user(db, email=email, password=password, display_name=display_name)
    except accounts.DuplicateEmailError as exc:
        # Same response as a new registration, so the page does not reveal registered emails.
        accounts.send_existing_account_notice(str(exc))
    except (accounts.AccountError, PasswordPolicyError) as exc:
        db.rollback()
        return _anonymous_form(request, "auth/register.html", {"error": str(exc), **values}, 400)
    return redirect("/login?notice=registered")


@router.get("/verify-email", name="verify_email")
def verify_email(request: Request, db: DbSession, token: str = "") -> Response:
    try:
        accounts.verify_email(db, token)
    except accounts.AccountError as exc:
        db.rollback()
        return render(request, "auth/message.html", {"title": "Verification failed", "message": str(exc)}, status_code=400)
    return redirect("/dashboard?notice=verified")


@router.post("/verify-email/resend")
def resend_verification(principal: CurrentUser, db: DbSession) -> Response:
    accounts.send_verification_email(db, principal.user)
    return redirect("/dashboard?notice=verification_sent")


# --------------------------------------------------------------------------- login / logout


@router.get("/login", name="login")
def login_form(request: Request) -> Response:
    return _anonymous_form(request, "auth/login.html")


@router.post("/login", dependencies=[Depends(verify_anonymous_csrf)])
def login_submit(
    request: Request,
    db: DbSession,
    email: Annotated[str, Form(max_length=254)],
    password: Annotated[str, Form(max_length=256)],
) -> Response:
    try:
        user = accounts.authenticate(db, email=email, password=password)
    except accounts.AccountError as exc:
        # Not rolled back: the failed-attempt counter must be persisted.
        return _anonymous_form(request, "auth/login.html", {"error": str(exc), "email": email}, 400)
    settings = get_settings()
    issued = accounts.create_session(
        db, user, scope="tenant", ip_address=client_ip(request), user_agent=request.headers.get("user-agent")
    )
    response = redirect("/dashboard")
    set_session_cookie(
        response, name=settings.session_cookie_name, token=issued.token,
        max_age=settings.session_ttl_hours * 3600,
    )
    return response


@router.post("/logout")
def logout(principal: CurrentUser, db: DbSession) -> Response:
    accounts.revoke_session(db, principal.session)
    response = redirect("/login?notice=logged_out")
    clear_session_cookie(response, name=get_settings().session_cookie_name)
    return response


# --------------------------------------------------------------------------- owner / staff dashboard


@router.get("/dashboard", name="dashboard")
def dashboard(request: Request, principal: CurrentUser, db: DbSession) -> Response:
    memberships = db.scalars(
        select(TenantMembership)
        .where(TenantMembership.user_id == principal.user.id, TenantMembership.status == "active")
        .order_by(TenantMembership.created_at)
    ).all()
    businesses = []
    for membership in memberships:
        tenant = membership.tenant
        if membership.role == "cashier":
            assigned = set(
                db.scalars(select(ShopAssignment.shop_id).where(ShopAssignment.membership_id == membership.id))
            )
            shops = [shop for shop in tenant.shops if shop.id in assigned]
        else:
            shops = list(tenant.shops)
        application = db.scalar(select(BusinessApplication).where(BusinessApplication.tenant_id == tenant.id))
        businesses.append(
            {
                "tenant": tenant,
                "role": membership.role,
                "shops": shops,
                # Rejection reasons are shown to owners only.
                "application": application if membership.role == "owner" else None,
            }
        )
    notifications = db.scalars(
        select(Notification)
        .where(Notification.user_id == principal.user.id)
        .order_by(Notification.created_at.desc())
        .limit(20)
    ).all()
    return render(
        request, "account/dashboard.html",
        {"businesses": businesses, "notifications": notifications, "user": principal.user},
        principal=principal,
    )


@router.get("/business/apply", name="apply")
def apply_form(request: Request, principal: CurrentUser) -> Response:
    return render(request, "account/apply.html", {"user": principal.user}, principal=principal)


@router.post("/business/apply")
def apply_submit(
    request: Request,
    principal: CurrentUser,
    db: DbSession,
    business_name: Annotated[str, Form(max_length=160)],
    shop_name: Annotated[str, Form(max_length=160)],
    registration_number: Annotated[str, Form(max_length=64)] = "",
    contact_phone: Annotated[str, Form(max_length=40)] = "",
    shop_address: Annotated[str, Form(max_length=500)] = "",
    shop_phone: Annotated[str, Form(max_length=40)] = "",
) -> Response:
    data = ApplicationInput(
        business_name=business_name, shop_name=shop_name, registration_number=registration_number,
        contact_phone=contact_phone, shop_address=shop_address, shop_phone=shop_phone,
    )
    try:
        submit_application(db, applicant=principal.user, data=data)
    except BusinessError as exc:
        db.rollback()
        return render(
            request, "account/apply.html",
            {"user": principal.user, "error": str(exc), "form": data}, principal=principal, status_code=400,
        )
    return redirect("/dashboard?notice=applied")
