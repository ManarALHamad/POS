"""Cross-tenant and cross-shop access attempts, at the HTTP layer and in PostgreSQL (RLS, FKs)."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Category, Order, OrderItem, Payment, Product, Refund, ShopAuditLog
from app.db.session import set_rls_context
from tests.factories import add_member, add_shop, login, make_business, make_catalog, make_user, own, unique


@pytest.fixture
def two_tenants(db_session):
    a = make_business(db_session)
    b = make_business(db_session)
    return a, b, make_catalog(db_session, a.shop), make_catalog(db_session, b.shop)


@pytest.fixture
def owner_a(make_client, two_tenants):
    a, *_ = two_tenants
    client = make_client()
    login(client, a.owner.email)
    return client


# --------------------------------------------------------------------------- HTTP: other tenant's shop


@pytest.mark.parametrize(
    "path",
    ["/products", "/categories", "/orders", "/payments", "/reports/daily-sales", ""],
)
def test_cannot_read_another_tenants_shop(owner_a, two_tenants, path) -> None:
    _, b, _, _ = two_tenants
    prefix = "/api/shops" if path else "/shops"
    response = owner_a.get(f"{prefix}/{b.shop.id}{path}")
    assert response.status_code == 404


def test_cannot_write_to_another_tenants_shop(owner_a, two_tenants, db_session) -> None:
    _, b, _, cat_b = two_tenants
    base = f"/api/shops/{b.shop.id}"
    assert owner_a.post(f"{base}/categories", json={"name": "Injected"}).status_code == 404
    assert owner_a.post(
        f"{base}/orders", json={"idempotency_key": unique("k"), "items": [{"product_id": str(cat_b.product.id), "quantity": "1"}]}
    ).status_code == 404
    assert owner_a.post(f"{base}/staff", json={"email": "x@example.test", "role": "cashier"}).status_code == 404
    assert db_session.scalar(select(Category).where(Category.name == "Injected")) is None


@pytest.mark.parametrize("kind", ["products", "orders", "payments"])
def test_idor_other_tenants_record_through_own_shop_returns_404(owner_a, two_tenants, kind) -> None:
    a, _, _, cat_b = two_tenants
    foreign_id = {"products": cat_b.product.id, "orders": cat_b.order.id, "payments": cat_b.payment.id}[kind]
    response = owner_a.get(f"/api/shops/{a.shop.id}/{kind}/{foreign_id}")
    assert response.status_code == 404


def test_listings_contain_only_own_shop_records(owner_a, two_tenants) -> None:
    a, _, cat_a, cat_b = two_tenants
    base = f"/api/shops/{a.shop.id}"
    assert {p["id"] for p in owner_a.get(f"{base}/products").json()} == {str(cat_a.product.id)}
    assert {o["id"] for o in owner_a.get(f"{base}/orders").json()} == {str(cat_a.order.id)}
    assert {p["id"] for p in owner_a.get(f"{base}/payments").json()} == {str(cat_a.payment.id)}


def test_cannot_modify_other_tenants_product_order_or_payment(owner_a, two_tenants, db_session) -> None:
    a, _, cat_a, cat_b = two_tenants
    base = f"/api/shops/{a.shop.id}"
    assert owner_a.patch(f"{base}/products/{cat_b.product.id}", json={"price": "0.001"}).status_code == 404
    assert owner_a.post(
        f"{base}/orders/{cat_b.order.id}/payments",
        json={"idempotency_key": unique("p"), "method": "cash", "amount": "0.100"},
    ).status_code == 404
    assert owner_a.post(
        f"{base}/payments/{cat_b.payment.id}/refunds", json={"idempotency_key": unique("r"), "amount": "0.100"}
    ).status_code == 404
    # Moving our own product into the other tenant's category is refused too.
    assert owner_a.patch(
        f"{base}/products/{cat_a.product.id}", json={"category_id": str(cat_b.category.id)}
    ).status_code == 404
    db_session.expire_all()
    assert cat_b.product.price == Decimal("0.500")
    assert db_session.scalar(select(Refund).where(Refund.payment_id == cat_b.payment.id)) is None


def test_order_with_other_tenants_product_is_rejected(owner_a, two_tenants, db_session) -> None:
    a, _, cat_a, cat_b = two_tenants
    key = unique("order")
    response = owner_a.post(
        f"/api/shops/{a.shop.id}/orders",
        json={"idempotency_key": key, "items": [
            {"product_id": str(cat_a.product.id), "quantity": "1"},
            {"product_id": str(cat_b.product.id), "quantity": "1"},
        ]},
    )
    assert response.status_code == 422
    assert db_session.scalar(select(Order).where(Order.idempotency_key == key)) is None


def test_client_supplied_tenant_and_shop_ids_are_rejected(owner_a, two_tenants, db_session) -> None:
    a, b, cat_a, _ = two_tenants
    response = owner_a.post(
        f"/api/shops/{a.shop.id}/products",
        json={"category_id": str(cat_a.category.id), "sku": "SMUGGLE", "name": "X", "price": "1.000",
              "tenant_id": str(b.tenant.id), "shop_id": str(b.shop.id)},
    )
    assert response.status_code == 422
    assert db_session.scalar(select(Product).where(Product.sku == "SMUGGLE")) is None


def test_report_excludes_other_tenants_sales(owner_a, two_tenants) -> None:
    a, _, _, _ = two_tenants
    report = owner_a.get(f"/api/shops/{a.shop.id}/reports/daily-sales").json()
    assert report["shop_id"] == str(a.shop.id)
    assert report["gross_sales"] == "0.500"  # only tenant A's payment


def test_unknown_shop_and_foreign_shop_are_indistinguishable(owner_a, two_tenants) -> None:
    _, b, _, _ = two_tenants
    foreign = owner_a.get(f"/api/shops/{b.shop.id}/products")
    missing = owner_a.get(f"/api/shops/{uuid.uuid4()}/products")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()


def test_cannot_add_shop_to_another_tenant(owner_a, two_tenants) -> None:
    _, b, _, _ = two_tenants
    assert owner_a.post(f"/api/businesses/{b.tenant.id}/shops", json={"name": "X", "code": "X"}).status_code == 404


def test_user_in_two_tenants_sees_each_only_through_its_own_shop(make_client, db_session) -> None:
    person = make_user(db_session)
    a = make_business(db_session, owner=person)
    b = make_business(db_session)
    add_member(db_session, b.tenant, person, "manager")
    cat_a, cat_b = make_catalog(db_session, a.shop), make_catalog(db_session, b.shop)
    client = make_client()
    login(client, person.email)

    shops = {s["id"] for s in client.get("/api/me/shops").json()}
    assert shops == {str(a.shop.id), str(b.shop.id)}
    assert {p["id"] for p in client.get(f"/api/shops/{a.shop.id}/products").json()} == {str(cat_a.product.id)}
    assert {p["id"] for p in client.get(f"/api/shops/{b.shop.id}/products").json()} == {str(cat_b.product.id)}
    # Being a member of both still does not allow mixing them.
    assert client.get(f"/api/shops/{a.shop.id}/products/{cat_b.product.id}").status_code == 404


# --------------------------------------------------------------------------- HTTP: cross-shop inside one tenant


def test_cashier_is_limited_to_assigned_shop(make_client, db_session) -> None:
    business = make_business(db_session, plan=None)
    second = add_shop(db_session, business)
    cat_main, cat_second = make_catalog(db_session, business.shop), make_catalog(db_session, second)
    cashier = make_user(db_session, name="Cashier")
    add_member(db_session, business.tenant, cashier, "cashier", shops=(business.shop,))
    client = make_client()
    login(client, cashier.email)

    assert client.get(f"/api/shops/{business.shop.id}/products").status_code == 200
    assert client.get(f"/api/shops/{second.id}/products").status_code == 404
    assert client.get(f"/api/shops/{second.id}/orders").status_code == 404
    assert {s["id"] for s in client.get("/api/me/shops").json()} == {str(business.shop.id)}
    # A record of the sibling shop cannot be reached through the assigned shop either.
    for kind, record in (("products", cat_second.product), ("orders", cat_second.order), ("payments", cat_second.payment)):
        assert client.get(f"/api/shops/{business.shop.id}/{kind}/{record.id}").status_code == 404
    assert cat_main  # used for clarity


def test_owner_sees_each_shop_separately(make_client, db_session) -> None:
    business = make_business(db_session)
    second = add_shop(db_session, business)
    cat_main, cat_second = make_catalog(db_session, business.shop), make_catalog(db_session, second)
    client = make_client()
    login(client, business.owner.email)
    assert {p["id"] for p in client.get(f"/api/shops/{second.id}/products").json()} == {str(cat_second.product.id)}
    assert client.get(f"/api/shops/{business.shop.id}/products/{cat_second.product.id}").status_code == 404
    order = client.post(
        f"/api/shops/{business.shop.id}/orders",
        json={"idempotency_key": unique("k"), "items": [{"product_id": str(cat_second.product.id), "quantity": "1"}]},
    )
    assert order.status_code == 422
    assert cat_main


# --------------------------------------------------------------------------- PostgreSQL row-level security


def _tenant_session(db_connection, tenant_id=None, bypass=False) -> Session:
    session = Session(bind=db_connection, join_transaction_mode="create_savepoint")
    set_rls_context(session, tenant_id=tenant_id, bypass=bypass)
    return session


def test_rls_hides_other_tenants_rows_even_without_where_clause(db_connection, two_tenants) -> None:
    a, _, _, cat_b = two_tenants
    with _tenant_session(db_connection, a.tenant.id) as session:
        for model in (Category, Product, Order, Payment):
            tenants = {row.tenant_id for row in session.scalars(select(model))}
            assert tenants == {a.tenant.id}, model.__name__
        # Even a primary-key lookup of the other tenant's row finds nothing.
        assert session.get(Product, cat_b.product.id) is None


def test_rls_without_context_returns_no_shop_rows(db_connection, two_tenants) -> None:
    with _tenant_session(db_connection) as session:
        assert session.scalars(select(Product)).all() == []
        assert session.scalars(select(Payment)).all() == []


def test_rls_rejects_writing_rows_for_another_tenant(db_connection, two_tenants) -> None:
    a, b, _, _ = two_tenants
    with _tenant_session(db_connection, a.tenant.id) as session:
        session.add(Category(name="Planted", **own(b.shop)))
        with pytest.raises(DBAPIError, match="row-level security"):
            session.flush()


def test_rls_blocks_cross_tenant_update(db_connection, two_tenants) -> None:
    a, _, _, cat_b = two_tenants
    with _tenant_session(db_connection, a.tenant.id) as session:
        result = session.execute(text("UPDATE products SET price = 0 WHERE id = :id"), {"id": cat_b.product.id})
        assert result.rowcount == 0


def test_rls_context_survives_commit_and_is_transaction_local(db_connection, two_tenants) -> None:
    a, _, _, _ = two_tenants
    session = _tenant_session(db_connection, a.tenant.id)
    session.scalars(select(Product)).all()
    session.commit()  # new transaction begins on next use; context must be re-applied
    assert {p.tenant_id for p in session.scalars(select(Product))} == {a.tenant.id}
    current = session.scalar(text("SELECT current_setting('app.tenant_id', true)"))
    assert current == str(a.tenant.id)
    session.close()


def test_rls_is_forced_on_every_shop_table(db_connection) -> None:
    from app.db.models import SHOP_SCOPED_TABLES

    rows = db_connection.execute(
        text(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relrowsecurity AND c.relforcerowsecurity"
        )
    ).scalars().all()
    assert set(SHOP_SCOPED_TABLES) <= set(rows)


def test_set_rls_context_rejects_ambiguous_context(db_session) -> None:
    with pytest.raises(ValueError):
        set_rls_context(db_session, tenant_id=uuid.uuid4(), bypass=True)


# --------------------------------------------------------------------------- composite foreign keys


def test_payment_cannot_reference_another_shops_order(db_session, two_tenants) -> None:
    a, _, _, cat_b = two_tenants
    db_session.add(Payment(order_id=cat_b.order.id, idempotency_key=unique("p"), method="cash",
                           amount=Decimal("1.000"), **own(a.shop)))
    with pytest.raises(IntegrityError, match="fk_payments_order_id_same_shop"):
        db_session.flush()


def test_order_item_cannot_reference_another_shops_product(db_session, two_tenants) -> None:
    a, _, cat_a, cat_b = two_tenants
    db_session.add(OrderItem(order_id=cat_a.order.id, product_id=cat_b.product.id, product_name="x",
                             quantity=Decimal("1"), unit_price=Decimal("0.500"), line_total=Decimal("0.500"),
                             **own(a.shop)))
    with pytest.raises(IntegrityError, match="fk_order_items_product_id_same_shop"):
        db_session.flush()


def test_row_tenant_must_match_its_shops_tenant(db_session, two_tenants) -> None:
    a, b, _, _ = two_tenants
    db_session.add(Category(name="Mismatch", tenant_id=a.tenant.id, shop_id=b.shop.id))
    with pytest.raises(IntegrityError, match="fk_categories_shop_tenant"):
        db_session.flush()


def test_refund_cannot_reference_another_shops_payment(db_session, two_tenants) -> None:
    a, _, _, cat_b = two_tenants
    db_session.add(Refund(payment_id=cat_b.payment.id, idempotency_key=unique("r"), amount=Decimal("0.100"),
                          **own(a.shop)))
    with pytest.raises(IntegrityError, match="fk_refunds_payment_id_same_shop"):
        db_session.flush()


def test_shop_audit_log_rows_are_tenant_isolated(db_connection, db_session, two_tenants) -> None:
    a, b, _, _ = two_tenants
    db_session.add_all([
        ShopAuditLog(action="t", entity_type="x", **own(a.shop)),
        ShopAuditLog(action="t", entity_type="x", **own(b.shop)),
    ])
    db_session.flush()
    with _tenant_session(db_connection, b.tenant.id) as session:
        assert {row.tenant_id for row in session.scalars(select(ShopAuditLog))} == {b.tenant.id}
