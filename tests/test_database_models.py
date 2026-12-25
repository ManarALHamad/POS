from datetime import datetime, timezone
from decimal import Decimal
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.business_time import business_date
from app.db.money import calculate_line_total, calculate_order_total
from app.db.models import Category, Order, OrderItem, Payment, Product, Receipt, User
from tests.factories import make_business, own


@pytest.fixture
def shop(db_session):
    return make_business(db_session).shop


def make_order(db_session, shop, *, order_number: str = "ORD-TEST-001") -> tuple[Order, Product]:
    category = Category(name=f"Category-{uuid.uuid4()}", **own(shop))
    user = User(display_name="Fictional Cashier")
    db_session.add_all([category, user])
    db_session.flush()
    product = Product(
        category=category, sku=f"SKU-{uuid.uuid4()}", name="Karak Tea", price=Decimal("0.500"), **own(shop)
    )
    order = Order(
        **own(shop),
        order_number=order_number,
        idempotency_key=f"order-{uuid.uuid4()}",
        user=user,
        customer_name="Optional Customer",
        customer_phone="+973 3000 0000",
        subtotal=Decimal("1.000"),
        total_amount=Decimal("1.000"),
    )
    db_session.add_all([product, order])
    db_session.flush()
    return order, product


def test_relationships_historical_snapshot_and_decimal_amounts(db_session, shop) -> None:
    order, product = make_order(db_session, shop)
    item = OrderItem(
        **own(shop),
        order=order,
        product=product,
        product_name=product.name,
        quantity=Decimal("2.000"),
        unit_price=Decimal("0.500"),
        line_total=Decimal("1.000"),
    )
    payment = Payment(**own(shop), order=order, idempotency_key=f"payment-{uuid.uuid4()}", method="benefitpay", amount=Decimal("1.000"))
    receipt = Receipt(
        **own(shop),
        order=order,
        receipt_number=f"RCPT-{uuid.uuid4()}",
        snapshot={"items": [{"name": "Karak Tea", "unit_price": "0.500"}], "total": "1.000"},
    )
    db_session.add_all([item, payment, receipt])
    db_session.flush()

    product.name = "Renamed Karak"
    product.price = Decimal("0.650")
    db_session.flush()
    db_session.expire(item, ["product_name", "unit_price", "line_total"])
    db_session.refresh(item)

    assert order.items[0].product_name == "Karak Tea"
    assert order.items[0].unit_price == Decimal("0.500")
    assert order.items[0].line_total == Decimal("1.000")
    assert order.payments[0].method == "benefitpay"
    assert order.receipt.receipt_number == receipt.receipt_number
    assert len(receipt.access_token) >= 40
    assert isinstance(order.total_amount, Decimal)


def test_unique_idempotency_and_receipt_constraints(db_session, shop) -> None:
    order, _ = make_order(db_session, shop)
    payment = Payment(**own(shop), order=order, idempotency_key="same-payment-key", method="cash", amount=Decimal("1.000"))
    db_session.add(payment)
    db_session.flush()
    db_session.add(Payment(**own(shop), order=order, idempotency_key="same-payment-key", method="card", amount=Decimal("1.000")))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()  # also discards the shop fixture's rows
    shop = make_business(db_session).shop

    first_order, _ = make_order(db_session, shop, order_number=f"ORD-{uuid.uuid4()}")
    second_order, _ = make_order(db_session, shop, order_number=f"ORD-{uuid.uuid4()}")
    db_session.add(Receipt(**own(shop), order=first_order, receipt_number="RCPT-UNIQUE-TEST", snapshot={}))
    db_session.flush()
    db_session.add(Receipt(**own(shop), order=second_order, receipt_number="RCPT-UNIQUE-TEST", snapshot={}))
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_rejects_nonpositive_order_quantity(db_session, shop) -> None:
    order, product = make_order(db_session, shop)
    db_session.add(
        OrderItem(
            **own(shop),
            order=order,
            product=product,
            product_name=product.name,
            quantity=Decimal("0.000"),
            unit_price=Decimal("0.500"),
            line_total=Decimal("0.000"),
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()


def test_transaction_rollback_removes_uncommitted_record(db_session, shop) -> None:
    category_name = f"Rollback-{uuid.uuid4()}"
    db_session.add(Category(name=category_name, **own(shop)))
    db_session.flush()
    db_session.rollback()
    assert db_session.scalar(select(Category).where(Category.name == category_name)) is None


def test_financial_records_cannot_be_deleted_through_orm(db_session, shop) -> None:
    order, _ = make_order(db_session, shop)
    db_session.delete(order)
    with pytest.raises(ValueError, match="cannot be deleted"):
        db_session.flush()


def test_business_date_uses_bahrain_timezone() -> None:
    utc_time = datetime(2026, 1, 1, 21, 30, tzinfo=timezone.utc)
    assert business_date(utc_time) == datetime(2026, 1, 2).date()
    with pytest.raises(ValueError):
        business_date(datetime(2026, 1, 1, 21, 30))


def test_bhd_money_math_uses_decimal_precision() -> None:
    line_total = calculate_line_total(Decimal("3.000"), Decimal("0.333"))
    assert line_total == Decimal("0.999")
    assert calculate_order_total(line_total, Decimal("0.050"), Decimal("0.001")) == Decimal("1.048")
    with pytest.raises(TypeError):
        calculate_line_total(3.0, Decimal("0.333"))  # type: ignore[arg-type]
