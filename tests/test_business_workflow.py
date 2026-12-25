"""Business application, Superadmin approval/rejection/suspension and POS gating."""

import pytest
from sqlalchemy import select

from app.db.models import (
    BusinessApplication,
    Notification,
    PlatformAuditLog,
    Shop,
    Subscription,
    Tenant,
    TenantMembership,
)
from tests.factories import admin_login, login, make_business, make_superadmin, make_user, unique

APPLICATION = {
    "business_name": "Fictional Karak House",
    "shop_name": "Seef branch",
    "registration_number": "",
    "contact_phone": "+973 1700 0000",
    "shop_address": "Road 1, Block 2",
    "shop_phone": "",
}


def apply(client, **overrides):
    return client.post("/business/apply", data={**APPLICATION, **overrides})


@pytest.fixture
def owner_client(make_client, db_session):
    owner = make_user(db_session, name="Applicant Owner")
    client = make_client()
    login(client, owner.email)
    client.owner = owner
    return client


@pytest.fixture
def admin_client(make_client, db_session):
    admin = make_superadmin(db_session)
    client = make_client()
    client.csrf = admin_login(client, admin.email)
    client.admin = admin
    return client


def submitted_tenant(db_session, owner) -> Tenant:
    return db_session.scalars(select(Tenant).where(Tenant.owner_user_id == owner.id)).one()


# --------------------------------------------------------------------------- submission


def test_unverified_user_cannot_submit_application(make_client, db_session) -> None:
    user = make_user(db_session, verified=False)
    client = make_client()
    login(client, user.email)
    response = apply(client)
    assert response.status_code == 400
    assert "Verify your email" in response.text
    assert db_session.scalar(select(Tenant).where(Tenant.owner_user_id == user.id)) is None


def test_application_creates_pending_tenant_shop_owner_membership_and_subscription(owner_client, db_session) -> None:
    response = apply(owner_client, registration_number=unique("CR"))
    assert response.status_code == 303

    tenant = submitted_tenant(db_session, owner_client.owner)
    assert tenant.status == "pending_approval"
    assert [shop.status for shop in tenant.shops] == ["pending"]
    membership = db_session.scalars(select(TenantMembership).where(TenantMembership.tenant_id == tenant.id)).one()
    assert (membership.user_id, membership.role) == (owner_client.owner.id, "owner")
    application = db_session.scalars(select(BusinessApplication).where(BusinessApplication.tenant_id == tenant.id)).one()
    assert application.status == "pending_approval"
    assert application.shop_name == "Seef branch"
    subscription = db_session.scalars(select(Subscription).where(Subscription.tenant_id == tenant.id)).one()
    assert subscription.status == "pending" and subscription.plan.code == "starter"


def test_owner_sees_pending_status_on_dashboard(owner_client) -> None:
    apply(owner_client)
    page = owner_client.get("/dashboard")
    assert "pending approval" in page.text
    assert "Open POS" not in page.text


def test_second_pending_application_is_refused(owner_client, db_session) -> None:
    assert apply(owner_client).status_code == 303
    second = apply(owner_client, business_name="Another")
    assert second.status_code == 400
    assert "already have an application" in second.text


def test_tenant_id_in_application_form_is_ignored(owner_client, db_session) -> None:
    victim = make_business(db_session)
    apply(owner_client, tenant_id=str(victim.tenant.id), owner_user_id=str(victim.owner.id))
    tenant = submitted_tenant(db_session, owner_client.owner)
    assert tenant.id != victim.tenant.id
    assert db_session.scalar(
        select(TenantMembership).where(
            TenantMembership.tenant_id == victim.tenant.id, TenantMembership.user_id == owner_client.owner.id
        )
    ) is None


# --------------------------------------------------------------------------- pending restrictions


def test_pending_business_cannot_access_pos(owner_client, db_session) -> None:
    apply(owner_client)
    shop = submitted_tenant(db_session, owner_client.owner).shops[0]
    for path in ("/products", "/orders", "/payments", "/categories"):
        response = owner_client.get(f"/api/shops/{shop.id}{path}")
        assert response.status_code == 403, path
        assert "awaiting approval" in response.json()["detail"]
    assert owner_client.post(f"/api/shops/{shop.id}/categories", json={"name": "Hot"}).status_code == 403
    assert owner_client.get("/api/me/shops").json() == []
    assert owner_client.get(f"/shops/{shop.id}").status_code == 403


# --------------------------------------------------------------------------- approval


def test_superadmin_approval_activates_and_notifies(owner_client, admin_client, db_session, outbox) -> None:
    apply(owner_client)
    tenant = submitted_tenant(db_session, owner_client.owner)

    response = admin_client.post(
        f"/superadmin/businesses/{tenant.id}/approve",
        data={"csrf_token": admin_client.csrf, "notes": "Documents checked"},
    )
    assert response.status_code == 303
    db_session.expire_all()
    assert tenant.status == "active" and tenant.activated_at is not None
    assert [shop.status for shop in tenant.shops] == ["active"]
    assert tenant.application.status == "approved"
    assert tenant.application.reviewed_by_id == admin_client.admin.id
    assert tenant.application.admin_notes == "Documents checked"
    assert db_session.scalars(select(Subscription).where(Subscription.tenant_id == tenant.id)).one().status == "active"

    notification = db_session.scalars(
        select(Notification).where(Notification.user_id == owner_client.owner.id)
    ).one()
    assert notification.kind == "business_approved"
    assert any(mail.to == owner_client.owner.email and "approved" in mail.subject for mail in outbox)
    audit = db_session.scalars(
        select(PlatformAuditLog).where(PlatformAuditLog.action == "business.approved", PlatformAuditLog.tenant_id == tenant.id)
    ).one()
    assert audit.actor_user_id == admin_client.admin.id

    shop = tenant.shops[0]
    assert owner_client.get(f"/api/shops/{shop.id}/products").status_code == 200
    assert "Open POS" in owner_client.get("/dashboard").text


def test_application_cannot_be_decided_twice(owner_client, admin_client, db_session) -> None:
    apply(owner_client)
    tenant = submitted_tenant(db_session, owner_client.owner)
    url = f"/superadmin/businesses/{tenant.id}"
    assert admin_client.post(f"{url}/approve", data={"csrf_token": admin_client.csrf}).status_code == 303
    again = admin_client.post(f"{url}/reject", data={"csrf_token": admin_client.csrf, "reason": "late"})
    assert again.status_code == 400
    db_session.expire_all()
    assert tenant.status == "active"


# --------------------------------------------------------------------------- rejection


def test_superadmin_rejection_records_reason_and_blocks_pos(owner_client, admin_client, db_session, outbox) -> None:
    apply(owner_client)
    tenant = submitted_tenant(db_session, owner_client.owner)

    missing_reason = admin_client.post(
        f"/superadmin/businesses/{tenant.id}/reject", data={"csrf_token": admin_client.csrf, "reason": ""}
    )
    assert missing_reason.status_code == 400

    response = admin_client.post(
        f"/superadmin/businesses/{tenant.id}/reject",
        data={"csrf_token": admin_client.csrf, "reason": "Registration document unreadable", "notes": "internal"},
    )
    assert response.status_code == 303
    db_session.expire_all()
    assert tenant.status == "rejected"
    assert tenant.application.status == "rejected"
    assert tenant.application.decision_reason == "Registration document unreadable"
    assert tenant.application.admin_notes == "internal"
    assert db_session.scalars(
        select(PlatformAuditLog).where(PlatformAuditLog.action == "business.rejected", PlatformAuditLog.tenant_id == tenant.id)
    ).one().reason == "Registration document unreadable"
    assert any("not approved" in mail.subject for mail in outbox)

    assert owner_client.get(f"/api/shops/{tenant.shops[0].id}/products").status_code == 403
    dashboard = owner_client.get("/dashboard").text
    assert "Registration document unreadable" in dashboard
    assert "internal" not in dashboard  # admin notes stay internal
    # The owner may apply again after a rejection.
    assert apply(owner_client, business_name="Second attempt").status_code == 303


# --------------------------------------------------------------------------- suspension


def test_suspension_blocks_pos_audits_and_notifies(make_client, admin_client, db_session, outbox) -> None:
    business = make_business(db_session)
    owner = make_client()
    login(owner, business.owner.email)
    shop_url = f"/api/shops/{business.shop.id}/products"
    assert owner.get(shop_url).status_code == 200

    no_reason = admin_client.post(
        f"/superadmin/businesses/{business.tenant.id}/suspend", data={"csrf_token": admin_client.csrf}
    )
    assert no_reason.status_code == 400

    response = admin_client.post(
        f"/superadmin/businesses/{business.tenant.id}/suspend",
        data={"csrf_token": admin_client.csrf, "reason": "Unpaid invoices"},
    )
    assert response.status_code == 303
    db_session.expire_all()
    assert business.tenant.status == "suspended"
    assert business.tenant.status_reason == "Unpaid invoices"

    blocked = owner.get(shop_url)
    assert blocked.status_code == 403 and "suspended" in blocked.json()["detail"]
    audit = db_session.scalars(
        select(PlatformAuditLog).where(
            PlatformAuditLog.action == "business.suspended", PlatformAuditLog.tenant_id == business.tenant.id
        )
    ).one()
    assert audit.reason == "Unpaid invoices" and audit.actor_user_id == admin_client.admin.id
    assert any("suspended" in mail.subject for mail in outbox)

    reactivate = admin_client.post(
        f"/superadmin/businesses/{business.tenant.id}/reactivate", data={"csrf_token": admin_client.csrf}
    )
    assert reactivate.status_code == 303
    assert owner.get(shop_url).status_code == 200


def test_inactive_shop_or_subscription_blocks_pos(make_client, admin_client, db_session) -> None:
    business = make_business(db_session)
    owner = make_client()
    login(owner, business.owner.email)
    url = f"/api/shops/{business.shop.id}/products"

    admin_client.post(
        f"/superadmin/shops/{business.shop.id}/status",
        data={"csrf_token": admin_client.csrf, "status": "inactive", "reason": "Renovation"},
    )
    assert owner.get(url).status_code == 403
    admin_client.post(
        f"/superadmin/shops/{business.shop.id}/status", data={"csrf_token": admin_client.csrf, "status": "active"}
    )
    assert owner.get(url).status_code == 200

    admin_client.post(
        f"/superadmin/businesses/{business.tenant.id}/subscription-status",
        data={"csrf_token": admin_client.csrf, "status": "past_due"},
    )
    assert owner.get(url).status_code == 402


# --------------------------------------------------------------------------- shops and plan limits


def test_starter_plan_limits_business_to_one_shop(make_client, admin_client, db_session) -> None:
    business = make_business(db_session)
    owner = make_client()
    login(owner, business.owner.email)
    url = f"/api/businesses/{business.tenant.id}/shops"

    refused = owner.post(url, json={"name": "Second", "code": "S2"})
    assert refused.status_code == 409
    assert "allows 1 shop" in refused.json()["detail"]

    plan = admin_client.post(
        "/superadmin/plans",
        data={"csrf_token": admin_client.csrf, "code": unique("growth").lower(), "name": "Growth", "max_shops": 3},
    )
    assert plan.status_code == 303
    from app.db.models import SubscriptionPlan

    growth = db_session.scalars(select(SubscriptionPlan).where(SubscriptionPlan.name == "Growth")).first()
    admin_client.post(
        f"/superadmin/businesses/{business.tenant.id}/plan",
        data={"csrf_token": admin_client.csrf, "plan_id": str(growth.id)},
    )
    created = owner.post(url, json={"name": "Second", "code": "S2"})
    assert created.status_code == 201, created.text
    assert created.json()["tenant_id"] == str(business.tenant.id)
    assert len(db_session.scalars(select(Shop).where(Shop.tenant_id == business.tenant.id)).all()) == 2
    assert owner.get(f"/api/shops/{created.json()['id']}/products").status_code == 200

    duplicate_code = owner.post(url, json={"name": "Third", "code": "s2"})
    assert duplicate_code.status_code == 422


def test_names_with_control_characters_are_rejected(owner_client, db_session) -> None:
    response = apply(owner_client, business_name="Evil\r\nBcc: victim@example.test")
    assert response.status_code == 400
    assert db_session.scalar(select(Tenant).where(Tenant.owner_user_id == owner_client.owner.id)) is None
    # Multi-line fields such as the address may contain newlines.
    assert apply(owner_client, shop_address="Building 1\nRoad 2").status_code == 303
