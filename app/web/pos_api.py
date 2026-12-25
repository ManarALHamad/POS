"""Tenant-scoped JSON API used by the POS screen.

Route shape: ``/api/shops/{shop_id}/...``. The ``shop_id`` is only a lookup key.
``get_shop_context`` checks it against the caller's membership and sets the
tenant RLS context. Every query also filters by the authorized shop.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.db.models import Category, Order, Payment, Product, Shop, ShopAssignment, TenantMembership
from app.security.deps import (
    CurrentUser,
    DbSession,
    ManagerCtx,
    OwnerCtx,
    ShopCtx,
    client_ip,
    get_owned_tenant,
)
from app.db.session import set_rls_context
from app.services import pos, shop_ops
from app.services.businesses import BusinessError, PlanLimitError, add_staff_member, create_shop
from app.web.templating import render

router = APIRouter()

Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=3)]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
IdempotencyKey = Annotated[str, Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]


# --------------------------------------------------------------------------- schemas


class CategoryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=100)]
    description: Annotated[str | None, Field(max_length=2000)] = None


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    description: str | None
    is_active: bool


class ProductIn(BaseModel):
    # extra="forbid": a client cannot smuggle tenant_id/shop_id into the payload.
    model_config = ConfigDict(extra="forbid")
    category_id: uuid.UUID
    sku: Annotated[str, Field(min_length=1, max_length=64)]
    name: Annotated[str, Field(min_length=1, max_length=160)]
    price: Money
    cost: Money | None = None
    description: Annotated[str | None, Field(max_length=2000)] = None


class ProductPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category_id: uuid.UUID | None = None
    name: Annotated[str | None, Field(min_length=1, max_length=160)] = None
    price: Money | None = None
    cost: Money | None = None
    description: Annotated[str | None, Field(max_length=2000)] = None
    is_active: bool | None = None


class ProductOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    category_id: uuid.UUID
    sku: str
    name: str
    price: Decimal
    is_active: bool


class OrderLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: uuid.UUID
    quantity: Quantity


class OrderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: IdempotencyKey
    items: Annotated[list[OrderLineIn], Field(min_length=1, max_length=200)]
    customer_name: Annotated[str | None, Field(max_length=120)] = None
    notes: Annotated[str | None, Field(max_length=2000)] = None


class OrderItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    product_id: uuid.UUID
    product_name: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal


class OrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    order_number: str
    fulfillment_status: str
    payment_status: str
    currency: str
    subtotal: Decimal
    total_amount: Decimal
    created_at: datetime
    items: list[OrderItemOut]


class PaymentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: IdempotencyKey
    method: Literal["cash", "card", "benefitpay"]
    amount: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    reference: Annotated[str | None, Field(max_length=120)] = None


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    order_id: uuid.UUID
    method: str
    status: str
    amount: Decimal
    currency: str
    recorded_at: datetime


class RefundIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: IdempotencyKey
    amount: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    reason: Annotated[str | None, Field(max_length=240)] = None


class RefundOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    payment_id: uuid.UUID
    amount: Decimal
    status: str


class ReceiptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    order_id: uuid.UUID
    receipt_number: str
    access_token: str
    issued_at: datetime
    expires_at: datetime | None
    snapshot: dict[str, Any]


class ExpenseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: Annotated[str, Field(min_length=1, max_length=240)]
    category: Annotated[str, Field(min_length=1, max_length=100)]
    amount: Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=3)]
    spent_at: datetime | None = None
    notes: Annotated[str | None, Field(max_length=2000)] = None


class ExpenseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    description: str
    category: str
    amount: Decimal
    currency: str
    spent_at: datetime
    recorded_by_id: uuid.UUID | None


class ClosingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    business_date: date | None = None
    notes: Annotated[str | None, Field(max_length=2000)] = None


class ClosingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    business_date: date
    currency: str
    order_count: int
    gross_sales: Decimal
    refunds_total: Decimal
    expenses_total: Decimal
    net_total: Decimal
    notes: str | None
    closed_by_id: uuid.UUID | None
    closed_at: datetime


class StaffIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: Annotated[str, Field(max_length=254)]
    role: Literal["manager", "cashier"]


class ShopIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=160)]
    code: Annotated[str, Field(min_length=1, max_length=32)]
    address: Annotated[str | None, Field(max_length=500)] = None
    phone: Annotated[str | None, Field(max_length=40)] = None


class ShopOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    code: str
    status: str


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found.")


def _created(payload: BaseModel, created: bool) -> JSONResponse:
    return JSONResponse(payload.model_dump(mode="json"), status_code=201 if created else 200)


# --------------------------------------------------------------------------- my session


@router.get("/api/me")
def me(principal: CurrentUser) -> dict:
    """Current user and the CSRF token to send as ``X-CSRF-Token`` on writes."""
    return {
        "id": str(principal.user.id),
        "email": principal.user.email,
        "display_name": principal.user.display_name,
        "email_verified": principal.user.is_email_verified,
        "csrf_token": principal.session.csrf_token,
    }


# --------------------------------------------------------------------------- my shops


@router.get("/api/me/shops", response_model=list[ShopOut])
def my_shops(principal: CurrentUser, db: DbSession) -> list[Shop]:
    """Shops the caller may operate: active memberships in active businesses only."""
    memberships = db.scalars(
        select(TenantMembership).where(
            TenantMembership.user_id == principal.user.id, TenantMembership.status == "active"
        )
    ).all()
    result: list[Shop] = []
    for membership in memberships:
        if membership.tenant.status != "active":
            continue
        if membership.role == "cashier":
            assigned = set(
                db.scalars(select(ShopAssignment.shop_id).where(ShopAssignment.membership_id == membership.id))
            )
            result.extend(shop for shop in membership.tenant.shops if shop.id in assigned and shop.status == "active")
        else:
            result.extend(shop for shop in membership.tenant.shops if shop.status == "active")
    return result


# --------------------------------------------------------------------------- catalog


@router.get("/api/shops/{shop_id}/categories", response_model=list[CategoryOut])
def list_categories(ctx: ShopCtx, db: DbSession):
    return db.scalars(select(Category).where(Category.shop_id == ctx.shop_id).order_by(Category.name)).all()


@router.post("/api/shops/{shop_id}/categories", response_model=CategoryOut, status_code=201)
def add_category(body: CategoryIn, ctx: ManagerCtx, db: DbSession):
    try:
        return pos.create_category(db, ctx, name=body.name, description=body.description)
    except pos.PosError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/api/shops/{shop_id}/products", response_model=list[ProductOut])
def list_products(ctx: ShopCtx, db: DbSession):
    return db.scalars(select(Product).where(Product.shop_id == ctx.shop_id).order_by(Product.name)).all()


@router.post("/api/shops/{shop_id}/products", response_model=ProductOut, status_code=201)
def add_product(body: ProductIn, request: Request, ctx: ManagerCtx, db: DbSession):
    try:
        return pos.create_product(
            db, ctx, category_id=body.category_id, sku=body.sku, name=body.name, price=body.price,
            cost=body.cost, description=body.description, ip_address=client_ip(request),
        )
    except pos.NotFoundError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown category for this shop.") from exc
    except pos.PosError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/api/shops/{shop_id}/products/{product_id}", response_model=ProductOut)
def get_product(product_id: uuid.UUID, ctx: ShopCtx, db: DbSession):
    try:
        return pos.get_in_shop(db, ctx, Product, product_id)
    except pos.NotFoundError as exc:
        raise _not_found() from exc


@router.patch("/api/shops/{shop_id}/products/{product_id}", response_model=ProductOut)
def patch_product(product_id: uuid.UUID, body: ProductPatch, request: Request, ctx: ManagerCtx, db: DbSession):
    try:
        return pos.update_product(
            db, ctx, product_id, changes=body.model_dump(exclude_unset=True), ip_address=client_ip(request)
        )
    except pos.NotFoundError as exc:
        raise _not_found() from exc


# --------------------------------------------------------------------------- orders, payments, refunds


@router.get("/api/shops/{shop_id}/orders", response_model=list[OrderOut])
def list_orders(ctx: ShopCtx, db: DbSession):
    return db.scalars(
        select(Order).where(Order.shop_id == ctx.shop_id).order_by(Order.created_at.desc()).limit(100)
    ).all()


@router.post("/api/shops/{shop_id}/orders", response_model=OrderOut, status_code=201)
def add_order(body: OrderIn, ctx: ShopCtx, db: DbSession):
    lines = [pos.OrderLine(product_id=item.product_id, quantity=item.quantity) for item in body.items]
    try:
        order, created = pos.create_order(
            db, ctx, lines=lines, idempotency_key=body.idempotency_key,
            customer_name=body.customer_name, notes=body.notes,
        )
    except pos.NotFoundError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown product for this shop.") from exc
    except pos.PosError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    db.refresh(order)
    return _created(OrderOut.model_validate(order), created)


@router.get("/api/shops/{shop_id}/orders/{order_id}", response_model=OrderOut)
def get_order(order_id: uuid.UUID, ctx: ShopCtx, db: DbSession):
    try:
        return pos.get_in_shop(db, ctx, Order, order_id)
    except pos.NotFoundError as exc:
        raise _not_found() from exc


@router.post("/api/shops/{shop_id}/orders/{order_id}/payments", response_model=PaymentOut, status_code=201)
def add_payment(order_id: uuid.UUID, body: PaymentIn, ctx: ShopCtx, db: DbSession):
    try:
        payment, created = pos.record_payment(
            db, ctx, order_id, method=body.method, amount=body.amount,
            idempotency_key=body.idempotency_key, reference=body.reference,
        )
    except pos.NotFoundError as exc:
        raise _not_found() from exc
    except pos.DayClosedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except pos.PosError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return _created(PaymentOut.model_validate(payment), created)


@router.get("/api/shops/{shop_id}/payments", response_model=list[PaymentOut])
def list_payments(ctx: ShopCtx, db: DbSession):
    return db.scalars(
        select(Payment).where(Payment.shop_id == ctx.shop_id).order_by(Payment.recorded_at.desc()).limit(100)
    ).all()


@router.get("/api/shops/{shop_id}/payments/{payment_id}", response_model=PaymentOut)
def get_payment(payment_id: uuid.UUID, ctx: ShopCtx, db: DbSession):
    try:
        return pos.get_in_shop(db, ctx, Payment, payment_id)
    except pos.NotFoundError as exc:
        raise _not_found() from exc


@router.post("/api/shops/{shop_id}/payments/{payment_id}/refunds", response_model=RefundOut, status_code=201)
def add_refund(payment_id: uuid.UUID, body: RefundIn, request: Request, ctx: ManagerCtx, db: DbSession):
    try:
        refund, created = pos.record_refund(
            db, ctx, payment_id, amount=body.amount, reason=body.reason,
            idempotency_key=body.idempotency_key, ip_address=client_ip(request),
        )
    except pos.NotFoundError as exc:
        raise _not_found() from exc
    except pos.DayClosedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except pos.PosError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return _created(RefundOut.model_validate(refund), created)


# --------------------------------------------------------------------------- receipts


@router.post("/api/shops/{shop_id}/orders/{order_id}/receipt", response_model=ReceiptOut, status_code=201)
def issue_receipt(order_id: uuid.UUID, ctx: ShopCtx, db: DbSession):
    try:
        receipt, created = shop_ops.issue_receipt(db, ctx, order_id)
    except pos.NotFoundError as exc:
        raise _not_found() from exc
    except pos.PosError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return _created(ReceiptOut.model_validate(receipt), created)


@router.get("/api/shops/{shop_id}/orders/{order_id}/receipt", response_model=ReceiptOut)
def get_receipt(order_id: uuid.UUID, ctx: ShopCtx, db: DbSession):
    try:
        return shop_ops.get_receipt(db, ctx, order_id)
    except pos.NotFoundError as exc:
        raise _not_found() from exc


# --------------------------------------------------------------------------- expenses


@router.post("/api/shops/{shop_id}/expenses", response_model=ExpenseOut, status_code=201)
def add_expense(body: ExpenseIn, request: Request, ctx: ManagerCtx, db: DbSession):
    try:
        return shop_ops.record_expense(
            db, ctx, description=body.description, category=body.category, amount=body.amount,
            spent_at=body.spent_at, notes=body.notes, ip_address=client_ip(request),
        )
    except pos.DayClosedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except pos.PosError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


@router.get("/api/shops/{shop_id}/expenses", response_model=list[ExpenseOut])
def list_expenses(ctx: ManagerCtx, db: DbSession, day: date | None = None):
    return shop_ops.list_expenses(db, ctx, day or pos.shop_today(ctx))


# --------------------------------------------------------------------------- daily closing


@router.post("/api/shops/{shop_id}/daily-closings", response_model=ClosingOut, status_code=201)
def close_day(body: ClosingIn, request: Request, ctx: ManagerCtx, db: DbSession):
    try:
        return shop_ops.close_day(
            db, ctx, day=body.business_date, notes=body.notes, ip_address=client_ip(request)
        )
    except pos.PosError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


@router.get("/api/shops/{shop_id}/daily-closings", response_model=list[ClosingOut])
def list_closings(ctx: ManagerCtx, db: DbSession):
    return shop_ops.list_closings(db, ctx)


@router.get("/api/shops/{shop_id}/daily-closings/{business_date}", response_model=ClosingOut)
def get_closing(business_date: date, ctx: ManagerCtx, db: DbSession):
    try:
        return shop_ops.get_closing(db, ctx, business_date)
    except pos.NotFoundError as exc:
        raise _not_found() from exc


# --------------------------------------------------------------------------- reports


@router.get("/api/shops/{shop_id}/reports/daily-sales")
def daily_sales(ctx: ManagerCtx, db: DbSession, day: date | None = None) -> dict:
    return pos.daily_sales(db, ctx, day or pos.shop_today(ctx))


# --------------------------------------------------------------------------- owner administration


@router.post("/api/shops/{shop_id}/staff", status_code=201)
def add_staff(body: StaffIn, request: Request, ctx: OwnerCtx, db: DbSession) -> dict:
    try:
        membership = add_staff_member(
            db, tenant_id=ctx.tenant_id, shop_id=ctx.shop_id, email=body.email, role=body.role,
            actor=ctx.user, ip_address=client_ip(request),
        )
    except BusinessError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    return {"membership_id": str(membership.id), "role": membership.role}


@router.post("/api/businesses/{tenant_id}/shops", response_model=ShopOut, status_code=201)
def add_shop(body: ShopIn, request: Request, principal: CurrentUser, db: DbSession,
             tenant=Depends(get_owned_tenant)):
    try:
        return create_shop(
            db, tenant_id=tenant.id, name=body.name, code=body.code, actor=principal.user,
            address=body.address, phone=body.phone, ip_address=client_ip(request),
        )
    except PlanLimitError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except BusinessError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc


# --------------------------------------------------------------------------- customer receipt link


@router.get("/receipts/{access_token}", name="public_receipt")
def public_receipt(access_token: str, request: Request, db: DbSession) -> Response:
    """Customer-facing receipt. The unguessable token is the only credential, so the
    lookup is a deliberate, single-row RLS bypass and only the frozen snapshot is shown."""
    set_rls_context(db, bypass=True)
    receipt = shop_ops.find_public_receipt(db, access_token)
    if receipt is None:
        raise _not_found()
    response = render(request, "pos/receipt.html", {"receipt": receipt.snapshot})
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Cache-Control"] = "no-store"
    return response


# --------------------------------------------------------------------------- POS page


@router.get("/shops/{shop_id}", name="pos_screen")
def pos_screen(request: Request, ctx: ShopCtx) -> Response:
    return render(
        request, "pos/screen.html",
        {"shop": ctx.shop, "tenant": ctx.tenant, "role": ctx.role}, principal=ctx.principal,
    )
