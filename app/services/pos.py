"""Shop-level POS operations.

Every function takes a ``ShopContext`` produced by the authorization layer and
filters by ``ctx.shop_id``. Ids supplied by the client are only ever looked up
inside that shop, so another shop's records answer "not found". Prices and
totals are always computed server-side.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Category, DailyClosing, Order, OrderItem, Payment, Product, Refund, Shop
from app.db.money import calculate_line_total, calculate_order_total, quantize_money
from app.security.deps import ShopContext
from app.services.audit import record_shop_action


class PosError(ValueError):
    pass


class NotFoundError(LookupError):
    pass


class DayClosedError(PosError):
    """The business date is closed; maps to HTTP 409."""


def _owned(ctx: ShopContext) -> dict[str, uuid.UUID]:
    return {"tenant_id": ctx.tenant_id, "shop_id": ctx.shop_id}


def get_in_shop(db: Session, ctx: ShopContext, model, object_id: uuid.UUID):
    """Fetch a shop-level record only if it belongs to the authorized shop."""
    record = db.scalar(select(model).where(model.id == object_id, model.shop_id == ctx.shop_id))
    if record is None:
        raise NotFoundError(model.__name__)
    return record


# --------------------------------------------------------------------------- business days


def business_day_bounds(ctx: ShopContext, day: date) -> tuple[datetime, datetime]:
    """UTC-aware [start, end) of a business date in the shop's timezone."""
    start = datetime.combine(day, time.min, tzinfo=ZoneInfo(ctx.shop.timezone))
    return start, start + timedelta(days=1)


def shop_today(ctx: ShopContext) -> date:
    return datetime.now(ZoneInfo(ctx.shop.timezone)).date()


def ensure_day_open(db: Session, ctx: ShopContext, day: date) -> None:
    """Refuse money movements on a business date that has been closed.

    Takes a shared lock on the shop row: concurrent payments do not block each
    other, but a daily closing (which takes an exclusive lock) waits for them and
    blocks new ones, so nothing slips in while totals are being computed.
    """
    db.execute(select(Shop.id).where(Shop.id == ctx.shop_id).with_for_update(read=True))
    closed = db.scalar(
        select(DailyClosing.id).where(DailyClosing.shop_id == ctx.shop_id, DailyClosing.business_date == day)
    )
    if closed is not None:
        raise DayClosedError(f"Business day {day.isoformat()} is closed; no further transactions can be recorded for it.")


# --------------------------------------------------------------------------- catalog


def create_category(db: Session, ctx: ShopContext, *, name: str, description: str | None) -> Category:
    name = name.strip()
    if not name:
        raise PosError("Category name is required.")
    if db.scalar(select(Category.id).where(Category.shop_id == ctx.shop_id, Category.name == name)):
        raise PosError("A category with this name already exists in this shop.")
    category = Category(name=name, description=description, **_owned(ctx))
    db.add(category)
    db.flush()
    return category


def create_product(
    db: Session, ctx: ShopContext, *, category_id: uuid.UUID, sku: str, name: str,
    price: Decimal, cost: Decimal | None, description: str | None, ip_address: str | None,
) -> Product:
    category = get_in_shop(db, ctx, Category, category_id)
    sku = sku.strip()
    if db.scalar(select(Product.id).where(Product.shop_id == ctx.shop_id, Product.sku == sku)):
        raise PosError("A product with this SKU already exists in this shop.")
    product = Product(
        category_id=category.id, sku=sku, name=name.strip(), description=description,
        price=quantize_money(price), cost=quantize_money(cost) if cost is not None else None, **_owned(ctx),
    )
    db.add(product)
    db.flush()
    record_shop_action(
        db, **_owned(ctx), actor_id=ctx.user.id, action="product.created", entity_type="product",
        entity_id=product.id, details={"sku": sku, "price": str(product.price)}, ip_address=ip_address,
    )
    return product


def update_product(
    db: Session, ctx: ShopContext, product_id: uuid.UUID, *, changes: dict, ip_address: str | None
) -> Product:
    product = get_in_shop(db, ctx, Product, product_id)
    before = {key: str(getattr(product, key)) for key in changes}
    if "category_id" in changes:
        changes["category_id"] = get_in_shop(db, ctx, Category, changes["category_id"]).id
    for key in ("price", "cost"):
        if changes.get(key) is not None:
            changes[key] = quantize_money(changes[key])
    for key, value in changes.items():
        setattr(product, key, value)
    db.flush()
    record_shop_action(
        db, **_owned(ctx), actor_id=ctx.user.id, action="product.updated", entity_type="product",
        entity_id=product.id, details={"before": before, "after": {k: str(v) for k, v in changes.items()}},
        ip_address=ip_address,
    )
    return product


# --------------------------------------------------------------------------- orders and payments


@dataclass
class OrderLine:
    product_id: uuid.UUID
    quantity: Decimal


def create_order(
    db: Session, ctx: ShopContext, *, lines: list[OrderLine], idempotency_key: str,
    customer_name: str | None = None, notes: str | None = None,
) -> tuple[Order, bool]:
    """Create an order, or return the existing one for a repeated idempotency key."""
    existing = db.scalar(
        select(Order).where(Order.shop_id == ctx.shop_id, Order.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return existing, False
    if not lines:
        raise PosError("An order needs at least one item.")
    product_ids = {line.product_id for line in lines}
    products = {
        product.id: product
        for product in db.scalars(
            select(Product).where(Product.id.in_(product_ids), Product.shop_id == ctx.shop_id)
        )
    }
    if set(products) != product_ids:
        raise NotFoundError("Product")
    order = Order(
        order_number=f"ORD-{datetime.now(timezone.utc):%Y%m%d}-{secrets.token_hex(4).upper()}",
        idempotency_key=idempotency_key,
        user_id=ctx.user.id,
        customer_name=customer_name,
        notes=notes,
        currency=ctx.shop.currency,
        **_owned(ctx),
    )
    db.add(order)
    db.flush()
    subtotal = Decimal("0.000")
    for line in lines:
        product = products[line.product_id]
        if not product.is_active:
            raise PosError(f"{product.name} is not available.")
        line_total = calculate_line_total(line.quantity, product.price)
        subtotal += line_total
        db.add(
            OrderItem(
                order_id=order.id, product_id=product.id, product_name=product.name,
                quantity=line.quantity, unit_price=product.price, line_total=line_total, **_owned(ctx),
            )
        )
    order.subtotal = quantize_money(subtotal)
    order.total_amount = calculate_order_total(order.subtotal, Decimal("0.000"), Decimal("0.000"))
    db.flush()
    return order, True


def _paid_total(db: Session, order: Order) -> Decimal:
    paid = db.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.order_id == order.id, Payment.shop_id == order.shop_id, Payment.status != "voided"
        )
    )
    refunded = db.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0))
        .join(Payment, Payment.id == Refund.payment_id)
        .where(Payment.order_id == order.id, Refund.shop_id == order.shop_id, Refund.status == "recorded")
    )
    return Decimal(paid) - Decimal(refunded)


def record_payment(
    db: Session, ctx: ShopContext, order_id: uuid.UUID, *, method: str, amount: Decimal,
    idempotency_key: str, reference: str | None = None,
) -> tuple[Payment, bool]:
    existing = db.scalar(
        select(Payment).where(Payment.shop_id == ctx.shop_id, Payment.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return existing, False
    ensure_day_open(db, ctx, shop_today(ctx))
    order = db.scalar(
        select(Order).where(Order.id == order_id, Order.shop_id == ctx.shop_id).with_for_update()
    )
    if order is None:
        raise NotFoundError("Order")
    amount = quantize_money(amount)
    outstanding = order.total_amount - _paid_total(db, order)
    if amount <= 0 or amount > outstanding:
        raise PosError(f"Payment must be between 0.001 and the outstanding {outstanding} {order.currency}.")
    payment = Payment(
        order_id=order.id, idempotency_key=idempotency_key, method=method, amount=amount,
        currency=order.currency, reference=reference, recorded_by_id=ctx.user.id, **_owned(ctx),
    )
    db.add(payment)
    db.flush()
    order.payment_status = "paid" if amount == outstanding else "partially_paid"
    return payment, True


def record_refund(
    db: Session, ctx: ShopContext, payment_id: uuid.UUID, *, amount: Decimal, reason: str | None,
    idempotency_key: str, ip_address: str | None,
) -> tuple[Refund, bool]:
    existing = db.scalar(
        select(Refund).where(Refund.shop_id == ctx.shop_id, Refund.idempotency_key == idempotency_key)
    )
    if existing is not None:
        return existing, False
    ensure_day_open(db, ctx, shop_today(ctx))
    payment = db.scalar(
        select(Payment).where(Payment.id == payment_id, Payment.shop_id == ctx.shop_id).with_for_update()
    )
    if payment is None:
        raise NotFoundError("Payment")
    already = Decimal(
        db.scalar(
            select(func.coalesce(func.sum(Refund.amount), 0)).where(
                Refund.payment_id == payment.id, Refund.status == "recorded"
            )
        )
    )
    amount = quantize_money(amount)
    if amount <= 0 or already + amount > payment.amount:
        raise PosError("Refund exceeds the refundable amount of this payment.")
    refund = Refund(
        payment_id=payment.id, amount=amount, reason=reason, idempotency_key=idempotency_key,
        recorded_by_id=ctx.user.id, **_owned(ctx),
    )
    db.add(refund)
    db.flush()
    payment.status = "refunded" if already + amount == payment.amount else "partially_refunded"
    order = payment.order
    order.payment_status = "refunded" if _paid_total(db, order) == 0 else "partially_refunded"
    record_shop_action(
        db, **_owned(ctx), actor_id=ctx.user.id, action="refund.recorded", entity_type="refund",
        entity_id=refund.id, details={"payment_id": str(payment.id), "amount": str(amount)},
        ip_address=ip_address,
    )
    return refund, True


# --------------------------------------------------------------------------- reports


def daily_totals(db: Session, ctx: ShopContext, day: date) -> dict[str, Decimal | int]:
    """Exact Decimal totals for one business date of the authorized shop."""
    from app.db.models import Expense

    start, end = business_day_bounds(ctx, day)
    payments = db.scalar(
        select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.shop_id == ctx.shop_id, Payment.status != "voided",
            Payment.recorded_at >= start, Payment.recorded_at < end,
        )
    )
    refunds = db.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.shop_id == ctx.shop_id, Refund.status == "recorded",
            Refund.recorded_at >= start, Refund.recorded_at < end,
        )
    )
    orders = db.scalar(
        select(func.count(Order.id)).where(
            Order.shop_id == ctx.shop_id, Order.created_at >= start, Order.created_at < end
        )
    )
    expenses = db.scalar(
        select(func.coalesce(func.sum(Expense.amount), 0)).where(
            Expense.shop_id == ctx.shop_id, Expense.spent_at >= start, Expense.spent_at < end
        )
    )
    return {
        "order_count": orders or 0,
        "gross_sales": quantize_money(Decimal(payments)),
        "refunds_total": quantize_money(Decimal(refunds)),
        "expenses_total": quantize_money(Decimal(expenses)),
    }


def daily_sales(db: Session, ctx: ShopContext, day: date) -> dict:
    totals = daily_totals(db, ctx, day)
    gross, refunded, expenses = totals["gross_sales"], totals["refunds_total"], totals["expenses_total"]
    closed = db.scalar(
        select(DailyClosing.id).where(DailyClosing.shop_id == ctx.shop_id, DailyClosing.business_date == day)
    )
    return {
        "shop_id": str(ctx.shop_id),
        "business_date": day.isoformat(),
        "currency": ctx.shop.currency,
        "order_count": totals["order_count"],
        "gross_sales": str(gross),
        "refunds_total": str(refunded),
        "net_sales": str(quantize_money(gross - refunded)),
        "expenses_total": str(expenses),
        "net_after_expenses": str(quantize_money(gross - refunded - expenses)),
        "closed": closed is not None,
    }
