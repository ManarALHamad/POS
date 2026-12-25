"""Receipts, expenses and daily closings for one authorized shop.

Like ``app.services.pos``, every function takes a ``ShopContext`` and only
touches rows of ``ctx.shop_id``. Receipts and closings are snapshots: once
written they are never recomputed, so later edits (for example renaming a
product) cannot change a document that was already issued.
"""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import DailyClosing, Expense, Order, Payment, Receipt, Shop
from app.db.money import quantize_money
from app.security.deps import ShopContext
from app.services.audit import record_shop_action
from app.services.pos import (
    NotFoundError,
    PosError,
    business_day_bounds,
    daily_totals,
    ensure_day_open,
    get_in_shop,
    shop_today,
)

RECEIPTABLE_PAYMENT_STATUSES = ("paid", "partially_refunded", "refunded")


def _owned(ctx: ShopContext) -> dict:
    return {"tenant_id": ctx.tenant_id, "shop_id": ctx.shop_id}


def _money(value: Decimal) -> str:
    return str(quantize_money(Decimal(value)))


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- receipts


def issue_receipt(db: Session, ctx: ShopContext, order_id) -> tuple[Receipt, bool]:
    """Issue the receipt for a fully paid order, or return the one already issued."""
    order = db.scalar(select(Order).where(Order.id == order_id, Order.shop_id == ctx.shop_id).with_for_update())
    if order is None:
        raise NotFoundError("Order")
    if order.receipt is not None:
        return order.receipt, False
    if order.payment_status not in RECEIPTABLE_PAYMENT_STATUSES:
        raise PosError("A receipt can only be issued once the order is fully paid.")

    payments = db.scalars(
        select(Payment)
        .where(Payment.order_id == order.id, Payment.shop_id == ctx.shop_id, Payment.status != "voided")
        .order_by(Payment.recorded_at)
    ).all()
    issued_at = utcnow()
    receipt_number = f"RCPT-{issued_at:%Y%m%d}-{secrets.token_hex(4).upper()}"
    snapshot = {
        "receipt_number": receipt_number,
        "issued_at": issued_at.isoformat(),
        "business": {"name": ctx.tenant.name},
        "shop": {"name": ctx.shop.name, "address": ctx.shop.address, "phone": ctx.shop.phone},
        "order": {
            "order_number": order.order_number,
            "created_at": order.created_at.isoformat(),
            "customer_name": order.customer_name,
        },
        "items": [
            {
                "name": item.product_name,
                "quantity": str(item.quantity.normalize()),
                "unit_price": _money(item.unit_price),
                "line_total": _money(item.line_total),
            }
            for item in order.items
        ],
        "currency": order.currency,
        "subtotal": _money(order.subtotal),
        "tax": _money(order.tax_amount),
        "discount": _money(order.discount_amount),
        "total": _money(order.total_amount),
        "payments": [{"method": p.method, "amount": _money(p.amount)} for p in payments],
    }
    ttl_days = get_settings().receipt_link_ttl_days
    receipt = Receipt(
        order_id=order.id,
        receipt_number=receipt_number,
        snapshot=snapshot,
        expires_at=issued_at + timedelta(days=ttl_days) if ttl_days else None,
        **_owned(ctx),
    )
    try:
        with db.begin_nested():
            db.add(receipt)
            db.flush()
    except IntegrityError:  # issued concurrently; return the winner
        db.expire(order, ["receipt"])
        if order.receipt is None:
            raise
        return order.receipt, False
    return receipt, True


def get_receipt(db: Session, ctx: ShopContext, order_id) -> Receipt:
    order = get_in_shop(db, ctx, Order, order_id)
    if order.receipt is None:
        raise NotFoundError("Receipt")
    return order.receipt


def find_public_receipt(db: Session, access_token: str) -> Receipt | None:
    """Look up a receipt for the customer link. The caller must have set an explicit RLS bypass.

    Only the immutable snapshot is ever shown; the 256-bit token is the sole credential.
    """
    if not 20 <= len(access_token) <= 96:
        return None
    receipt = db.scalar(select(Receipt).where(Receipt.access_token == access_token))
    if receipt is None or (receipt.expires_at is not None and receipt.expires_at <= utcnow()):
        return None
    return receipt


# --------------------------------------------------------------------------- expenses


def record_expense(
    db: Session, ctx: ShopContext, *, description: str, category: str, amount: Decimal,
    spent_at: datetime | None, notes: str | None, ip_address: str | None,
) -> Expense:
    spent_at = spent_at or utcnow()
    if spent_at.tzinfo is None or spent_at.utcoffset() is None:
        raise PosError("spent_at must include a timezone offset.")
    if spent_at > utcnow() + timedelta(minutes=5):
        raise PosError("Expenses cannot be dated in the future.")
    day = spent_at.astimezone(ZoneInfo(ctx.shop.timezone)).date()
    ensure_day_open(db, ctx, day)
    expense = Expense(
        description=description.strip(),
        category=category.strip(),
        amount=quantize_money(amount),
        currency=ctx.shop.currency,
        spent_at=spent_at,
        notes=notes,
        recorded_by_id=ctx.user.id,
        **_owned(ctx),
    )
    db.add(expense)
    db.flush()
    record_shop_action(
        db, **_owned(ctx), actor_id=ctx.user.id, action="expense.recorded", entity_type="expense",
        entity_id=expense.id, details={"amount": str(expense.amount), "category": expense.category},
        ip_address=ip_address,
    )
    return expense


def list_expenses(db: Session, ctx: ShopContext, day: date) -> list[Expense]:
    start, end = business_day_bounds(ctx, day)
    return list(
        db.scalars(
            select(Expense)
            .where(Expense.shop_id == ctx.shop_id, Expense.spent_at >= start, Expense.spent_at < end)
            .order_by(Expense.spent_at)
        )
    )


# --------------------------------------------------------------------------- daily closing


def close_day(
    db: Session, ctx: ShopContext, *, day: date | None, notes: str | None, ip_address: str | None
) -> DailyClosing:
    """Freeze the totals of one business date. A date can be closed once per shop.

    The shop row is locked exclusively, so in-flight payments, refunds and
    expenses (which hold a shared lock) finish first and new ones wait, then see
    the closing and are refused.
    """
    day = day or shop_today(ctx)
    if day > shop_today(ctx):
        raise PosError("A future business day cannot be closed.")
    db.execute(select(Shop.id).where(Shop.id == ctx.shop_id).with_for_update())
    if db.scalar(
        select(DailyClosing.id).where(DailyClosing.shop_id == ctx.shop_id, DailyClosing.business_date == day)
    ):
        raise PosError(f"Business day {day.isoformat()} is already closed.")

    totals = daily_totals(db, ctx, day)
    net = totals["gross_sales"] - totals["refunds_total"] - totals["expenses_total"]
    closing = DailyClosing(
        business_date=day,
        currency=ctx.shop.currency,
        order_count=totals["order_count"],
        gross_sales=totals["gross_sales"],
        refunds_total=totals["refunds_total"],
        expenses_total=totals["expenses_total"],
        net_total=quantize_money(net),
        notes=notes,
        closed_by_id=ctx.user.id,
        **_owned(ctx),
    )
    db.add(closing)
    db.flush()
    record_shop_action(
        db, **_owned(ctx), actor_id=ctx.user.id, action="day.closed", entity_type="daily_closing",
        entity_id=closing.id, details={"business_date": day.isoformat(), "net_total": str(closing.net_total)},
        ip_address=ip_address,
    )
    return closing


def get_closing(db: Session, ctx: ShopContext, day: date) -> DailyClosing:
    closing = db.scalar(
        select(DailyClosing).where(DailyClosing.shop_id == ctx.shop_id, DailyClosing.business_date == day)
    )
    if closing is None:
        raise NotFoundError("DailyClosing")
    return closing


def list_closings(db: Session, ctx: ShopContext, limit: int = 60) -> list[DailyClosing]:
    return list(
        db.scalars(
            select(DailyClosing)
            .where(DailyClosing.shop_id == ctx.shop_id)
            .order_by(DailyClosing.business_date.desc())
            .limit(limit)
        )
    )
