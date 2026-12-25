"""Receipts, expenses and daily closings: behaviour, permissions and tenant isolation."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.db.models import DailyClosing, Receipt, ShopAuditLog
from tests.factories import add_member, login, make_business, make_catalog, make_user, unique


@pytest.fixture
def shop(make_client, db_session):
    """An approved shop with a manager and a cashier signed in on separate clients.

    make_catalog records one paid order of 0.500 today, so daily totals start at 0.500.
    """
    business = make_business(db_session)
    catalog = make_catalog(db_session, business.shop)
    manager, cashier = make_user(db_session, name="Manager"), make_user(db_session, name="Cashier")
    add_member(db_session, business.tenant, manager, "manager")
    add_member(db_session, business.tenant, cashier, "cashier", shops=(business.shop,))
    clients = {}
    for role, user in (("manager", manager), ("cashier", cashier)):
        clients[role] = make_client()
        login(clients[role], user.email)
    return business, catalog, clients["manager"], clients["cashier"]


def base(business) -> str:
    return f"/api/shops/{business.shop.id}"


def paid_order(client, business, product_id, quantity="2") -> dict:
    order = client.post(
        f"{base(business)}/orders",
        json={"idempotency_key": unique("o"), "items": [{"product_id": str(product_id), "quantity": quantity}]},
    ).json()
    payment = client.post(
        f"{base(business)}/orders/{order['id']}/payments",
        json={"idempotency_key": unique("p"), "method": "cash", "amount": order["total_amount"]},
    )
    assert payment.status_code == 201, payment.text
    return {**order, "payment_id": payment.json()["id"]}


# --------------------------------------------------------------------------- receipts


def test_receipt_requires_full_payment(shop) -> None:
    business, catalog, _, cashier = shop
    order = cashier.post(
        f"{base(business)}/orders",
        json={"idempotency_key": unique("o"), "items": [{"product_id": str(catalog.product.id), "quantity": "1"}]},
    ).json()
    response = cashier.post(f"{base(business)}/orders/{order['id']}/receipt")
    assert response.status_code == 409
    assert "fully paid" in response.json()["detail"]


def test_receipt_is_issued_once_as_an_immutable_snapshot(shop, db_session) -> None:
    business, catalog, manager, cashier = shop
    order = paid_order(cashier, business, catalog.product.id)
    first = cashier.post(f"{base(business)}/orders/{order['id']}/receipt")
    assert first.status_code == 201, first.text
    receipt = first.json()
    snapshot = receipt["snapshot"]
    assert snapshot["total"] == "1.000" and snapshot["currency"] == "BHD"
    assert snapshot["items"] == [{"name": "Karak Tea", "quantity": "2", "unit_price": "0.500", "line_total": "1.000"}]
    assert snapshot["payments"] == [{"method": "cash", "amount": "1.000"}]
    assert len(receipt["access_token"]) >= 40

    again = cashier.post(f"{base(business)}/orders/{order['id']}/receipt")
    assert again.status_code == 200 and again.json()["id"] == receipt["id"]

    # Later catalogue changes do not rewrite an issued receipt.
    manager.patch(f"{base(business)}/products/{catalog.product.id}", json={"name": "Renamed", "price": "9.000"})
    fetched = cashier.get(f"{base(business)}/orders/{order['id']}/receipt").json()
    assert fetched["snapshot"]["items"][0]["name"] == "Karak Tea"
    assert fetched["snapshot"]["total"] == "1.000"


def test_public_receipt_link_shows_snapshot_without_login(shop, make_client, db_session) -> None:
    business, catalog, _, cashier = shop
    order = paid_order(cashier, business, catalog.product.id)
    token = cashier.post(f"{base(business)}/orders/{order['id']}/receipt").json()["access_token"]

    customer = make_client()  # not signed in
    page = customer.get(f"/receipts/{token}")
    assert page.status_code == 200
    assert "Karak Tea" in page.text and "1.000" in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "noindex" in page.headers["x-robots-tag"]
    assert 'name="csrf-token"' not in page.text

    assert customer.get(f"/receipts/{'x' * 43}").status_code == 404
    receipt = db_session.scalar(select(Receipt).where(Receipt.access_token == token))
    receipt.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.flush()
    assert customer.get(f"/receipts/{token}").status_code == 404


def test_cannot_issue_or_read_another_tenants_receipt(shop, make_client, db_session) -> None:
    business, catalog, _, cashier = shop
    order = paid_order(cashier, business, catalog.product.id)
    cashier.post(f"{base(business)}/orders/{order['id']}/receipt")

    other = make_business(db_session)
    intruder = make_client()
    login(intruder, other.owner.email)
    assert intruder.post(f"{base(other)}/orders/{order['id']}/receipt").status_code == 404
    assert intruder.get(f"{base(other)}/orders/{order['id']}/receipt").status_code == 404
    assert intruder.get(f"{base(business)}/orders/{order['id']}/receipt").status_code == 404


# --------------------------------------------------------------------------- expenses


def test_manager_records_expense_and_it_is_audited(shop, db_session) -> None:
    business, _, manager, _ = shop
    response = manager.post(
        f"{base(business)}/expenses",
        json={"description": "Milk", "category": "Supplies", "amount": "0.200", "notes": "Morning delivery"},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["amount"] == "0.200" and body["currency"] == "BHD"
    listed = manager.get(f"{base(business)}/expenses").json()
    assert [e["id"] for e in listed] == [body["id"]]
    assert db_session.scalar(
        select(ShopAuditLog).where(ShopAuditLog.action == "expense.recorded", ShopAuditLog.entity_id == body["id"])
    ) is not None


def test_cashier_cannot_record_or_list_expenses(shop) -> None:
    business, _, _, cashier = shop
    assert cashier.post(
        f"{base(business)}/expenses", json={"description": "x", "category": "y", "amount": "1.000"}
    ).status_code == 403
    assert cashier.get(f"{base(business)}/expenses").status_code == 403


@pytest.mark.parametrize(
    "spent_at",
    [
        (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),  # future
        datetime.now().replace(tzinfo=None).isoformat(),  # no timezone
    ],
)
def test_expense_rejects_future_or_naive_dates(shop, spent_at) -> None:
    business, _, manager, _ = shop
    response = manager.post(
        f"{base(business)}/expenses",
        json={"description": "x", "category": "y", "amount": "1.000", "spent_at": spent_at},
    )
    assert response.status_code == 422


def test_expenses_are_tenant_isolated(shop, make_client, db_session) -> None:
    business, _, manager, _ = shop
    manager.post(f"{base(business)}/expenses", json={"description": "Rent", "category": "Fixed", "amount": "5.000"})
    other = make_business(db_session)
    intruder = make_client()
    login(intruder, other.owner.email)
    assert intruder.get(f"{base(business)}/expenses").status_code == 404
    assert intruder.get(f"{base(other)}/expenses").json() == []


# --------------------------------------------------------------------------- daily closing


def test_close_day_freezes_totals_and_blocks_further_transactions(shop, db_session) -> None:
    business, catalog, manager, cashier = shop
    order = paid_order(cashier, business, catalog.product.id)  # +1.000
    refund = manager.post(
        f"{base(business)}/payments/{order['payment_id']}/refunds",
        json={"idempotency_key": unique("r"), "amount": "0.100"},
    )
    assert refund.status_code == 201
    manager.post(f"{base(business)}/expenses", json={"description": "Milk", "category": "Supplies", "amount": "0.200"})
    unpaid = cashier.post(
        f"{base(business)}/orders",
        json={"idempotency_key": unique("o"), "items": [{"product_id": str(catalog.product.id), "quantity": "1"}]},
    ).json()

    closing = manager.post(f"{base(business)}/daily-closings", json={"notes": "All good"})
    assert closing.status_code == 201, closing.text
    body = closing.json()
    # 0.500 (fixture order) + 1.000 sale; 0.100 refunded; 0.200 expense.
    assert (body["gross_sales"], body["refunds_total"], body["expenses_total"], body["net_total"]) == (
        "1.500", "0.100", "0.200", "1.200",
    )
    assert body["order_count"] == 3

    assert manager.post(f"{base(business)}/daily-closings", json={}).status_code == 409
    report = manager.get(f"{base(business)}/reports/daily-sales").json()
    assert report["closed"] is True and report["net_after_expenses"] == "1.200"

    late_payment = cashier.post(
        f"{base(business)}/orders/{unpaid['id']}/payments",
        json={"idempotency_key": unique("p"), "method": "card", "amount": "0.500"},
    )
    assert late_payment.status_code == 409 and "closed" in late_payment.json()["detail"]
    assert manager.post(
        f"{base(business)}/payments/{order['payment_id']}/refunds",
        json={"idempotency_key": unique("r"), "amount": "0.100"},
    ).status_code == 409
    assert manager.post(
        f"{base(business)}/expenses", json={"description": "Late", "category": "x", "amount": "0.100"}
    ).status_code == 409

    # The frozen closing does not change after attempted late activity.
    day = body["business_date"]
    assert manager.get(f"{base(business)}/daily-closings/{day}").json()["net_total"] == "1.200"
    assert [c["business_date"] for c in manager.get(f"{base(business)}/daily-closings").json()] == [day]
    assert db_session.scalar(
        select(ShopAuditLog).where(ShopAuditLog.action == "day.closed", ShopAuditLog.entity_id == body["id"])
    ) is not None


def test_closing_rules(shop) -> None:
    business, _, manager, cashier = shop
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=2)).date().isoformat()
    future = manager.post(f"{base(business)}/daily-closings", json={"business_date": tomorrow})
    assert future.status_code == 409 and "future" in future.json()["detail"]
    assert cashier.post(f"{base(business)}/daily-closings", json={}).status_code == 403
    assert cashier.get(f"{base(business)}/daily-closings").status_code == 403
    assert manager.get(f"{base(business)}/daily-closings/2000-01-01").status_code == 404


def test_closing_records_negative_net_when_expenses_exceed_sales(shop, db_session) -> None:
    business, _, manager, _ = shop
    manager.post(f"{base(business)}/expenses", json={"description": "Rent", "category": "Fixed", "amount": "50.000"})
    response = manager.post(f"{base(business)}/daily-closings", json={})
    assert response.status_code == 201, response.text
    body = response.json()
    # 0.500 fixture sale - 50.000 rent
    assert (body["gross_sales"], body["expenses_total"], body["net_total"]) == ("0.500", "50.000", "-49.500")


def test_closing_components_still_cannot_be_negative(db_session) -> None:
    from datetime import date
    from decimal import Decimal

    from sqlalchemy.exc import IntegrityError

    from tests.factories import own

    business = make_business(db_session)
    with pytest.raises(IntegrityError, match="ck_daily_closings_amounts_nonnegative"):
        with db_session.begin_nested():
            db_session.add(DailyClosing(
                business_date=date(2026, 1, 1), gross_sales=Decimal("-1.000"), refunds_total=Decimal("0"),
                expenses_total=Decimal("0"), net_total=Decimal("-1.000"), **own(business.shop),
            ))
            db_session.flush()
    with pytest.raises(IntegrityError, match="ck_daily_closings_net_matches_components"):
        with db_session.begin_nested():
            db_session.add(DailyClosing(
                business_date=date(2026, 1, 2), gross_sales=Decimal("1.000"), refunds_total=Decimal("0"),
                expenses_total=Decimal("3.000"), net_total=Decimal("0.000"), **own(business.shop),
            ))
            db_session.flush()


def test_closings_are_per_shop_and_tenant_isolated(shop, make_client, db_session) -> None:
    business, _, manager, _ = shop
    assert manager.post(f"{base(business)}/daily-closings", json={}).status_code == 201
    other = make_business(db_session)
    make_catalog(db_session, other.shop)
    owner = make_client()
    login(owner, other.owner.email)
    assert owner.get(f"{base(business)}/daily-closings").status_code == 404
    # Closing one tenant's day does not close another tenant's day.
    assert owner.post(f"{base(other)}/daily-closings", json={}).status_code == 201
