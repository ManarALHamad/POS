"""User registration, email verification, login, sessions and CSRF."""

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.db.models import EmailVerificationToken, PlatformRole, User, UserSession
from app.security.passwords import verify_password
from tests.factories import PASSWORD, form_csrf, login, make_user, unique

TOKEN_LINK = re.compile(r"/verify-email\?token=([A-Za-z0-9_\-%]+)")


def register(client, email: str, password: str = PASSWORD, name: str = "New Person"):
    page = client.get("/register")
    return client.post(
        "/register",
        data={
            "display_name": name, "email": email, "password": password, "password_confirm": password,
            "csrf_token": form_csrf(page.text),
        },
    )


def test_registration_creates_unverified_user_with_argon2_hash(app_client, db_session, outbox) -> None:
    email = f"{unique('new')}@Example.TEST"
    response = register(app_client, email)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?notice=registered"

    user = db_session.scalar(select(User).where(User.email == email.lower()))
    assert user is not None
    assert user.email_verified_at is None
    assert user.password_hash.startswith("$argon2id$")
    assert PASSWORD not in user.password_hash
    assert verify_password(user.password_hash, PASSWORD)
    assert len(outbox) == 1 and outbox[0].to == email.lower()
    assert TOKEN_LINK.search(outbox[0].body)


def test_public_registration_never_creates_superadmin(app_client, db_session) -> None:
    email = f"{unique('sneaky')}@example.test"
    page = app_client.get("/register")
    app_client.post(
        "/register",
        data={
            "display_name": "Sneaky", "email": email, "password": PASSWORD, "password_confirm": PASSWORD,
            "csrf_token": form_csrf(page.text), "role": "superadmin", "is_superadmin": "true",
        },
    )
    user = db_session.scalar(select(User).where(User.email == email))
    assert user is not None
    assert db_session.scalar(select(func.count()).select_from(PlatformRole).where(PlatformRole.user_id == user.id)) == 0
    assert not any(route.path.startswith("/superadmin/register") for route in app_client.app.routes if hasattr(route, "path"))


def test_registration_rejects_weak_password_and_mismatch(app_client, db_session) -> None:
    email = f"{unique('weak')}@example.test"
    assert register(app_client, email, password="short").status_code == 400
    page = app_client.get("/register")
    mismatch = app_client.post(
        "/register",
        data={"display_name": "X", "email": email, "password": PASSWORD, "password_confirm": PASSWORD + "x",
              "csrf_token": form_csrf(page.text)},
    )
    assert mismatch.status_code == 400
    assert db_session.scalar(select(User).where(User.email == email)) is None


def test_duplicate_registration_does_not_reveal_existing_account(app_client, db_session, outbox) -> None:
    existing = make_user(db_session)
    response = register(app_client, existing.email.upper())
    assert response.status_code == 303  # identical to a fresh registration
    assert db_session.scalar(select(func.count(User.id)).where(func.lower(User.email) == existing.email)) == 1
    assert outbox[-1].subject == "Someone tried to register with your email"


def test_registration_requires_csrf_token(app_client) -> None:
    app_client.get("/register")
    response = app_client.post(
        "/register",
        data={"display_name": "X", "email": f"{unique('x')}@example.test", "password": PASSWORD,
              "password_confirm": PASSWORD},
    )
    assert response.status_code == 403


def test_email_verification_is_single_use(app_client, db_session, outbox) -> None:
    email = f"{unique('verify')}@example.test"
    register(app_client, email)
    token = TOKEN_LINK.search(outbox[-1].body).group(1)

    first = app_client.get(f"/verify-email?token={token}")
    assert first.status_code == 303
    user = db_session.scalar(select(User).where(User.email == email))
    db_session.refresh(user)
    assert user.email_verified_at is not None

    assert app_client.get(f"/verify-email?token={token}").status_code == 400


def test_verification_token_is_stored_hashed_and_expires(app_client, db_session, outbox) -> None:
    email = f"{unique('expire')}@example.test"
    register(app_client, email)
    token = TOKEN_LINK.search(outbox[-1].body).group(1)
    record = db_session.scalar(
        select(EmailVerificationToken).join(User).where(User.email == email)
    )
    assert record.token_hash != token and len(record.token_hash) == 64
    record.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.flush()
    assert app_client.get(f"/verify-email?token={token}").status_code == 400
    assert app_client.get("/verify-email?token=not-a-real-token").status_code == 400


def test_login_sets_hardened_session_cookie_and_stores_only_token_hash(app_client, db_session) -> None:
    user = make_user(db_session)
    page = app_client.get("/login")
    response = app_client.post(
        "/login", data={"email": user.email, "password": PASSWORD, "csrf_token": form_csrf(page.text)}
    )
    assert response.status_code == 303
    cookie_header = response.headers["set-cookie"]
    assert "pos_session=" in cookie_header
    assert "HttpOnly" in cookie_header and "samesite=lax" in cookie_header.lower()
    raw_token = app_client.cookies.get("pos_session")
    stored = db_session.scalars(select(UserSession.token_hash).where(UserSession.user_id == user.id)).all()
    assert stored and raw_token not in stored


def test_login_failure_is_generic_and_locks_after_repeated_attempts(app_client, db_session) -> None:
    user = make_user(db_session)
    unknown = None
    for _ in range(5):
        page = app_client.get("/login")
        bad = app_client.post(
            "/login", data={"email": user.email, "password": "wrong-password-123", "csrf_token": form_csrf(page.text)}
        )
        assert bad.status_code == 400
    page = app_client.get("/login")
    unknown = app_client.post(
        "/login", data={"email": "nobody@example.test", "password": "x" * 12, "csrf_token": form_csrf(page.text)}
    )
    db_session.refresh(user)
    assert user.locked_until is not None
    # Correct password is refused while locked, with the same generic message.
    page = app_client.get("/login")
    locked = app_client.post(
        "/login", data={"email": user.email, "password": PASSWORD, "csrf_token": form_csrf(page.text)}
    )
    assert locked.status_code == 400
    assert "Incorrect email or password" in locked.text and "Incorrect email or password" in unknown.text


def test_logout_revokes_session_server_side(app_client, db_session) -> None:
    user = make_user(db_session)
    login(app_client, user.email)
    stolen_cookie = app_client.cookies.get("pos_session")
    assert app_client.post("/logout").status_code == 303
    app_client.cookies.set("pos_session", stolen_cookie)
    assert app_client.get("/api/me").status_code == 401


def test_deactivated_user_cannot_use_existing_session(app_client, db_session) -> None:
    user = make_user(db_session)
    login(app_client, user.email)
    user.is_active = False
    db_session.flush()
    assert app_client.get("/api/me").status_code == 401


def test_authenticated_writes_require_session_csrf_token(app_client, db_session) -> None:
    user = make_user(db_session)
    login(app_client, user.email)
    del app_client.headers["X-CSRF-Token"]
    assert app_client.post("/verify-email/resend").status_code == 403
    assert app_client.post("/verify-email/resend", headers={"X-CSRF-Token": "forged"}).status_code == 403


def test_unauthenticated_html_redirects_and_api_returns_401(app_client) -> None:
    assert app_client.get("/dashboard").status_code == 303
    assert app_client.get("/api/me").status_code == 401


def test_security_headers_present(app_client) -> None:
    response = app_client.get("/login")
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
