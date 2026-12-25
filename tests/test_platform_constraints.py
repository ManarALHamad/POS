"""Database constraints for the platform model, audit-log immutability and the Superadmin CLI."""

import io
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import sessionmaker

from app.db.models import (
    BusinessApplication,
    Category,
    PlatformAuditLog,
    PlatformRole,
    Product,
    Shop,
    ShopAssignment,
    ShopAuditLog,
    Subscription,
    Tenant,
    TenantMembership,
    User,
)
from app.security.passwords import verify_password
from tests.factories import add_shop, make_business, make_user, own, starter_plan, unique


def flush_fails(db_session, *objects, match: str | None = None) -> None:
    """Assert the insert violates a constraint; the savepoint keeps the test transaction usable."""
    with pytest.raises(IntegrityError, match=match):
        with db_session.begin_nested():
            db_session.add_all(objects)
            db_session.flush()


def test_user_email_is_unique_case_insensitively(db_session) -> None:
    user = make_user(db_session)
    flush_fails(db_session, User(display_name="Dup", email=user.email.upper()), match="uq_users_email_lower")


def test_membership_is_unique_per_tenant_and_user(db_session) -> None:
    business = make_business(db_session)
    flush_fails(
        db_session, TenantMembership(tenant_id=business.tenant.id, user_id=business.owner.id, role="manager"),
        match="uq_tenant_memberships_tenant_id_user_id",
    )


def test_membership_role_and_platform_role_are_constrained(db_session) -> None:
    business = make_business(db_session)
    other = make_user(db_session)
    flush_fails(db_session, TenantMembership(tenant_id=business.tenant.id, user_id=other.id, role="superadmin"))
    flush_fails(db_session, PlatformRole(user_id=other.id, role="owner"))


def test_shop_code_unique_per_tenant_but_reusable_across_tenants(db_session) -> None:
    a = make_business(db_session)
    b = make_business(db_session)
    assert a.shop.code == b.shop.code == "MAIN"  # allowed across tenants
    flush_fails(db_session, Shop(tenant_id=a.tenant.id, name="Dup", code="MAIN"), match="uq_shops_tenant_id_code")


def test_a_tenant_can_hold_several_shops(db_session) -> None:
    business = make_business(db_session)
    add_shop(db_session, business, code="S2")
    add_shop(db_session, business, code="S3")
    assert len(db_session.scalars(select(Shop).where(Shop.tenant_id == business.tenant.id)).all()) == 3


def test_sku_unique_per_shop_only(db_session) -> None:
    a = make_business(db_session)
    b = make_business(db_session)
    categories = {}
    for shop in (a.shop, b.shop):
        categories[shop.id] = Category(name="Drinks", **own(shop))
        db_session.add(categories[shop.id])
    db_session.flush()
    for shop in (a.shop, b.shop):
        db_session.add(Product(category_id=categories[shop.id].id, sku="SAME", name="X", price=Decimal("1"), **own(shop)))
    db_session.flush()
    flush_fails(
        db_session,
        Product(category_id=categories[a.shop.id].id, sku="SAME", name="Y", price=Decimal("1"), **own(a.shop)),
        match="uq_products_shop_id_sku",
    )


def test_tenant_slug_and_registration_number_are_unique(db_session) -> None:
    owner = make_user(db_session)
    number = unique("CR")
    db_session.add(Tenant(name="One", slug="same-slug-x", registration_number=number, contact_email="a@example.test", owner_user_id=owner.id))
    db_session.flush()
    flush_fails(db_session, Tenant(name="Two", slug="same-slug-x", contact_email="b@example.test", owner_user_id=owner.id))
    flush_fails(
        db_session,
        Tenant(name="Three", slug="other-slug-x", registration_number=number, contact_email="c@example.test", owner_user_id=owner.id),
        match="uq_tenants_registration_number",
    )


def test_one_pending_application_per_user(db_session) -> None:
    owner = make_user(db_session)
    applications = []
    for _ in range(2):
        tenant = Tenant(name="T", slug=unique("t"), contact_email="o@example.test", owner_user_id=owner.id)
        db_session.add(tenant)
        db_session.flush()
        applications.append(BusinessApplication(
            tenant_id=tenant.id, applicant_user_id=owner.id, business_name="T",
            contact_email="o@example.test", shop_name="S",
        ))
    db_session.add(applications[0])
    db_session.flush()
    flush_fails(db_session, applications[1], match="uq_business_applications_one_pending_per_user")


def test_one_live_subscription_per_tenant(db_session) -> None:
    business = make_business(db_session)
    flush_fails(
        db_session, Subscription(tenant_id=business.tenant.id, plan_id=starter_plan(db_session).id, status="trialing"),
        match="uq_subscriptions_one_live_per_tenant",
    )
    # A cancelled subscription does not count toward the limit.
    db_session.add(Subscription(tenant_id=business.tenant.id, plan_id=starter_plan(db_session).id, status="cancelled"))
    db_session.flush()


def test_status_columns_reject_unknown_values(db_session) -> None:
    owner = make_user(db_session)
    flush_fails(db_session, Tenant(name="T", slug=unique("t"), contact_email="o@example.test", owner_user_id=owner.id, status="approved"))
    business = make_business(db_session)
    flush_fails(db_session, Shop(tenant_id=business.tenant.id, name="S", code="ZZ", status="open"))


def test_starter_plan_is_seeded_with_one_shop_limit(db_session) -> None:
    assert starter_plan(db_session).max_shops == 1


def test_shop_assignment_must_stay_inside_tenant(db_session) -> None:
    a = make_business(db_session)
    b = make_business(db_session)
    membership = db_session.scalars(select(TenantMembership).where(TenantMembership.tenant_id == a.tenant.id)).one()
    flush_fails(
        db_session, ShopAssignment(tenant_id=a.tenant.id, membership_id=membership.id, shop_id=b.shop.id),
        match="fk_shop_assignments_shop_tenant",
    )


# --------------------------------------------------------------------------- audit immutability


def test_platform_audit_logs_cannot_be_deleted(db_session) -> None:
    entry = PlatformAuditLog(action="test.action", target_type="test")
    db_session.add(entry)
    db_session.flush()
    with pytest.raises(ValueError, match="cannot be deleted"):
        db_session.delete(entry)
        db_session.flush()
    db_session.rollback()
    entry = PlatformAuditLog(action="test.action", target_type="test")
    db_session.add(entry)
    db_session.flush()
    with pytest.raises(DBAPIError, match="prohibited"):
        with db_session.begin_nested():
            db_session.execute(delete(PlatformAuditLog).where(PlatformAuditLog.id == entry.id))


def test_shop_audit_logs_cannot_be_deleted_with_sql(db_session) -> None:
    business = make_business(db_session)
    entry = ShopAuditLog(action="x", entity_type="y", **own(business.shop))
    db_session.add(entry)
    db_session.flush()
    with pytest.raises(DBAPIError, match="prohibited"):
        with db_session.begin_nested():
            db_session.execute(text("DELETE FROM shop_audit_logs WHERE id = :id"), {"id": entry.id})


# --------------------------------------------------------------------------- Superadmin CLI


@pytest.fixture
def cli(db_connection, monkeypatch):
    from scripts import create_superadmin

    factory = sessionmaker(bind=db_connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    monkeypatch.setattr(create_superadmin, "session_factory", lambda settings=None: factory)
    return create_superadmin


def test_cli_creates_verified_superadmin_with_argon2_and_audit(cli, db_session, monkeypatch) -> None:
    email = f"{unique('root')}@example.test"
    monkeypatch.setattr("sys.stdin", io.StringIO("A-very-long-passphrase-42\n"))
    assert cli.main(["--email", email, "--name", "Root", "--password-stdin", "--yes"]) == 0
    user = db_session.scalar(select(User).where(User.email == email))
    assert user.email_verified_at is not None
    assert user.password_hash.startswith("$argon2id$")
    assert verify_password(user.password_hash, "A-very-long-passphrase-42")
    assert db_session.scalar(select(PlatformRole).where(PlatformRole.user_id == user.id)).role == "superadmin"
    audit = db_session.scalar(select(PlatformAuditLog).where(PlatformAuditLog.target_id == str(user.id)))
    assert audit.action == "superadmin.granted_via_cli"


def test_cli_rejects_weak_password_and_existing_email(cli, db_session, monkeypatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))
    with pytest.raises(SystemExit, match="at least 12"):
        cli.main(["--email", f"{unique('w')}@example.test", "--name", "W", "--password-stdin", "--yes"])
    existing = make_user(db_session)
    monkeypatch.setattr("sys.stdin", io.StringIO("A-very-long-passphrase-42\n"))
    with pytest.raises(SystemExit, match="already exists"):
        cli.main(["--email", existing.email, "--name", "X", "--password-stdin", "--yes"])


def test_cli_can_promote_existing_user(cli, db_session) -> None:
    existing = make_user(db_session)
    assert cli.main(["--email", existing.email, "--promote-existing", "--yes"]) == 0
    assert db_session.scalar(select(PlatformRole).where(PlatformRole.user_id == existing.id)) is not None


def test_cli_has_no_password_argument() -> None:
    from scripts import create_superadmin

    with pytest.raises(SystemExit):
        create_superadmin.main(["--email", "a@example.test", "--password", "secret"])
