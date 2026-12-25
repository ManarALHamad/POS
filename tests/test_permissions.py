"""Owner, manager, cashier and Superadmin permissions."""

import pytest
from sqlalchemy import delete, select

from app.db.models import PlatformRole, ShopAuditLog, TenantMembership
from tests.factories import (
    add_member,
    admin_login,
    form_csrf,
    login,
    make_business,
    make_catalog,
    make_superadmin,
    make_user,
    unique,
)


@pytest.fixture
def shop_setup(db_session):
    business = make_business(db_session)
    catalog = make_catalog(db_session, business.shop)
    cashier = make_user(db_session, name="Cashier")
    manager = make_user(db_session, name="Manager")
    add_member(db_session, business.tenant, cashier, "cashier", shops=(business.shop,))
    add_member(db_session, business.tenant, manager, "manager")
    return business, catalog, cashier, manager


def client_for(make_client, user):
    client = make_client()
    login(client, user.email)
    return client


def sell(client, shop_id, product_id, quantity="2"):
    return client.post(
        f"/api/shops/{shop_id}/orders",
        json={"idempotency_key": unique("order"), "items": [{"product_id": str(product_id), "quantity": quantity}]},
    )


# --------------------------------------------------------------------------- cashier


def test_cashier_can_sell_and_take_payment(make_client, shop_setup) -> None:
    business, catalog, cashier, _ = shop_setup
    client = client_for(make_client, cashier)
    base = f"/api/shops/{business.shop.id}"
    assert client.get(f"{base}/products").status_code == 200

    order = sell(client, business.shop.id, catalog.product.id)
    assert order.status_code == 201, order.text
    body = order.json()
    assert body["total_amount"] == "1.000"  # 2 x 0.500 computed server-side
    payment = client.post(
        f"{base}/orders/{body['id']}/payments",
        json={"idempotency_key": unique("pay"), "method": "cash", "amount": "1.000"},
    )
    assert payment.status_code == 201
    assert client.get(f"{base}/orders/{body['id']}").json()["payment_status"] == "paid"


def test_cashier_cannot_manage_catalog_refund_report_or_staff(make_client, shop_setup) -> None:
    business, catalog, cashier, _ = shop_setup
    client = client_for(make_client, cashier)
    base = f"/api/shops/{business.shop.id}"
    assert client.post(f"{base}/categories", json={"name": "Nope"}).status_code == 403
    assert client.post(
        f"{base}/products",
        json={"category_id": str(catalog.category.id), "sku": "X1", "name": "X", "price": "1.000"},
    ).status_code == 403
    assert client.patch(f"{base}/products/{catalog.product.id}", json={"price": "0.001"}).status_code == 403
    assert client.post(
        f"{base}/payments/{catalog.payment.id}/refunds", json={"idempotency_key": unique("r"), "amount": "0.100"}
    ).status_code == 403
    assert client.get(f"{base}/reports/daily-sales").status_code == 403
    assert client.post(f"{base}/staff", json={"email": "a@example.test", "role": "cashier"}).status_code == 403
    assert client.post(f"/api/businesses/{business.tenant.id}/shops", json={"name": "S", "code": "S"}).status_code == 403


def test_cashier_cannot_overpay_or_tamper_with_price(make_client, shop_setup) -> None:
    business, catalog, cashier, _ = shop_setup
    client = client_for(make_client, cashier)
    base = f"/api/shops/{business.shop.id}"
    order = client.post(
        f"{base}/orders",
        json={"idempotency_key": unique("o"), "items": [
            {"product_id": str(catalog.product.id), "quantity": "1", "unit_price": "0.001"}
        ]},
    )
    assert order.status_code == 422  # unknown field: prices are never accepted from clients
    order = sell(client, business.shop.id, catalog.product.id, quantity="1").json()
    overpay = client.post(
        f"{base}/orders/{order['id']}/payments",
        json={"idempotency_key": unique("p"), "method": "cash", "amount": "9.000"},
    )
    assert overpay.status_code == 422


def test_order_creation_is_idempotent(make_client, shop_setup) -> None:
    business, catalog, cashier, _ = shop_setup
    client = client_for(make_client, cashier)
    payload = {"idempotency_key": unique("same"), "items": [{"product_id": str(catalog.product.id), "quantity": "1"}]}
    first = client.post(f"/api/shops/{business.shop.id}/orders", json=payload)
    second = client.post(f"/api/shops/{business.shop.id}/orders", json=payload)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]


def test_disabled_membership_loses_access(make_client, db_session, shop_setup) -> None:
    business, _, cashier, _ = shop_setup
    client = client_for(make_client, cashier)
    membership = db_session.scalars(
        select(TenantMembership).where(TenantMembership.user_id == cashier.id)
    ).one()
    membership.status = "disabled"
    db_session.flush()
    assert client.get(f"/api/shops/{business.shop.id}/products").status_code == 404


# --------------------------------------------------------------------------- manager


def test_manager_can_manage_catalog_refund_and_report(make_client, db_session, shop_setup) -> None:
    business, catalog, _, manager = shop_setup
    client = client_for(make_client, manager)
    base = f"/api/shops/{business.shop.id}"
    product = client.post(
        f"{base}/products",
        json={"category_id": str(catalog.category.id), "sku": unique("SKU"), "name": "Saffron Tea", "price": "0.750"},
    )
    assert product.status_code == 201
    assert client.patch(f"{base}/products/{product.json()['id']}", json={"price": "0.800"}).json()["price"] == "0.800"
    refund = client.post(
        f"{base}/payments/{catalog.payment.id}/refunds",
        json={"idempotency_key": unique("r"), "amount": "0.100", "reason": "Spilled"},
    )
    assert refund.status_code == 201
    assert client.get(f"{base}/reports/daily-sales").status_code == 200
    # Privileged shop actions are audited.
    actions = set(db_session.scalars(select(ShopAuditLog.action).where(ShopAuditLog.shop_id == business.shop.id)))
    assert {"product.created", "product.updated", "refund.recorded"} <= actions


def test_manager_cannot_add_staff_or_shops(make_client, shop_setup) -> None:
    business, _, _, manager = shop_setup
    client = client_for(make_client, manager)
    assert client.post(
        f"/api/shops/{business.shop.id}/staff", json={"email": "a@example.test", "role": "cashier"}
    ).status_code == 403
    assert client.post(f"/api/businesses/{business.tenant.id}/shops", json={"name": "S", "code": "S"}).status_code == 403


# --------------------------------------------------------------------------- owner


def test_owner_can_add_staff_who_then_gets_shop_access(make_client, db_session, shop_setup) -> None:
    business, _, _, _ = shop_setup
    newcomer = make_user(db_session, name="New Cashier")
    owner = client_for(make_client, business.owner)
    response = owner.post(
        f"/api/shops/{business.shop.id}/staff", json={"email": newcomer.email, "role": "cashier"}
    )
    assert response.status_code == 201, response.text
    staff = client_for(make_client, newcomer)
    assert staff.get(f"/api/shops/{business.shop.id}/products").status_code == 200
    audit = db_session.scalars(select(ShopAuditLog).where(ShopAuditLog.action == "staff.assigned")).all()
    assert any(entry.actor_id == business.owner.id for entry in audit)


def test_owner_cannot_add_unverified_user_or_grant_owner(make_client, db_session, shop_setup) -> None:
    business, _, _, _ = shop_setup
    unverified = make_user(db_session, verified=False)
    owner = client_for(make_client, business.owner)
    base = f"/api/shops/{business.shop.id}/staff"
    assert owner.post(base, json={"email": unverified.email, "role": "cashier"}).status_code == 422
    assert owner.post(base, json={"email": unverified.email, "role": "owner"}).status_code == 422


# --------------------------------------------------------------------------- superadmin


@pytest.fixture
def admin(db_session):
    return make_superadmin(db_session)


def test_superadmin_routes_reject_tenant_users_and_anonymous(make_client, db_session, shop_setup) -> None:
    business, *_ = shop_setup
    anonymous = make_client()
    assert anonymous.get("/superadmin").status_code == 303
    assert anonymous.get("/superadmin/api/stats").status_code == 401
    owner = client_for(make_client, business.owner)
    for path in ("/superadmin", "/superadmin/businesses", "/superadmin/users", "/superadmin/audit-logs"):
        assert owner.get(path).status_code == 303, path
    assert owner.get("/superadmin/api/stats").status_code == 401
    attempt = owner.post(f"/superadmin/businesses/{business.tenant.id}/suspend", data={"reason": "x"})
    assert attempt.status_code == 303 and attempt.headers["location"] == "/superadmin/login"
    db_session.refresh(business.tenant)
    assert business.tenant.status == "active"


def test_superadmin_tenant_login_does_not_grant_platform_access(make_client, admin) -> None:
    client = client_for(make_client, admin)  # ordinary /login creates a tenant-scoped session
    assert client.get("/superadmin/api/stats").status_code == 401


def test_non_superadmin_cannot_sign_in_to_console(make_client, db_session) -> None:
    user = make_user(db_session)
    client = make_client()
    page = client.get("/superadmin/login")
    response = client.post(
        "/superadmin/login", data={"email": user.email, "password": "Correct-Horse-Battery-9", "csrf_token": form_csrf(page.text)}
    )
    assert response.status_code == 400
    assert "pos_admin_session" not in client.cookies


def test_superadmin_session_is_scoped_and_revocable(make_client, db_session, admin) -> None:
    client = make_client()
    admin_login(client, admin.email)
    assert client.get("/superadmin/api/stats").status_code == 200
    # The platform cookie is not a tenant session.
    assert client.get("/api/me").status_code == 401
    # Revoking the platform role takes effect on the next request.
    db_session.execute(delete(PlatformRole).where(PlatformRole.user_id == admin.id))
    db_session.flush()
    assert client.get("/superadmin/api/stats").status_code == 401


def test_superadmin_actions_require_csrf(make_client, db_session, admin) -> None:
    business = make_business(db_session)
    client = make_client()
    admin_login(client, admin.email)
    response = client.post(f"/superadmin/businesses/{business.tenant.id}/suspend", data={"reason": "x"})
    assert response.status_code == 403
    db_session.refresh(business.tenant)
    assert business.tenant.status == "active"


def test_superadmin_can_view_all_management_pages_and_stats(make_client, db_session, admin, shop_setup) -> None:
    business, *_ = shop_setup
    client = make_client()
    admin_login(client, admin.email)
    for path in (
        "/superadmin", "/superadmin/applications", "/superadmin/businesses", f"/superadmin/businesses/{business.tenant.id}",
        "/superadmin/shops", "/superadmin/users", "/superadmin/plans", "/superadmin/audit-logs",
    ):
        assert client.get(path).status_code == 200, path
    stats = client.get("/superadmin/api/stats").json()
    assert stats["tenants"]["active"] >= 1
    assert stats["orders_total"] >= 1
    assert stats["payments_total"] != "0.000"


def test_superadmin_can_deactivate_user_and_their_sessions_end(make_client, db_session, admin, shop_setup) -> None:
    business, _, cashier, _ = shop_setup
    cashier_client = client_for(make_client, cashier)
    admin_client = make_client()
    csrf = admin_login(admin_client, admin.email)
    response = admin_client.post(f"/superadmin/users/{cashier.id}/deactivate", data={"csrf_token": csrf, "reason": "Left"})
    assert response.status_code == 303
    assert cashier_client.get(f"/api/shops/{business.shop.id}/products").status_code == 401
    own = admin_client.post(f"/superadmin/users/{admin.id}/deactivate", data={"csrf_token": csrf})
    assert own.status_code == 400


def test_failed_commit_is_reported_to_client_not_swallowed(make_client, db_session, shop_setup, monkeypatch) -> None:
    from sqlalchemy.orm import Session

    business, catalog, cashier, _ = shop_setup
    client = make_client(raise_server_exceptions=False)
    login(client, cashier.email)

    def failing_commit(self):
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(Session, "commit", failing_commit)
    response = sell(client, business.shop.id, catalog.product.id)
    assert response.status_code == 500
    assert "simulated" not in response.text  # internal details are not leaked


def test_pos_screen_renders_for_staff_with_csrf_meta(make_client, shop_setup) -> None:
    business, _, cashier, _ = shop_setup
    client = client_for(make_client, cashier)
    page = client.get(f"/shops/{business.shop.id}")
    assert page.status_code == 200
    assert 'name="csrf-token"' in page.text and "/static/js/pos.js" in page.text
    assert "Manage catalogue" not in page.text  # cashier sees no catalogue management
    assert client.get("/static/js/pos.js").status_code == 200
    assert page.headers["cache-control"] == "no-store"
