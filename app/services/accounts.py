"""User registration, email verification, authentication and sessions."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.models import EmailVerificationToken, PlatformRole, User, UserSession
from app.security.passwords import hash_password, needs_rehash, verify_password
from app.security.tokens import hash_token, new_token
from app.services.email import send_email


class AccountError(ValueError):
    """A user-facing validation or authentication failure."""


class DuplicateEmailError(AccountError):
    """Raised so the caller can respond exactly as for a new registration."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_email(raw: str) -> str:
    try:
        # Deliverability (DNS) checks are skipped: they are slow and leak timing.
        # Reserved test domains (e.g. example.test) are accepted only in the test environment.
        result = validate_email(
            raw.strip(),
            check_deliverability=False,
            test_environment=get_settings().app_env.lower() == "test",
        )
    except EmailNotValidError as exc:
        raise AccountError("Enter a valid email address.") from exc
    return result.normalized.lower()


def find_user_by_email(db: Session, email: str) -> User | None:
    return db.scalar(select(User).where(func.lower(User.email) == email.lower()))


# --------------------------------------------------------------------------- registration


def register_user(db: Session, *, email: str, password: str, display_name: str) -> User:
    """Create an unverified, ordinary user. Never grants any platform role."""
    email = normalize_email(email)
    display_name = display_name.strip()
    if not 1 <= len(display_name) <= 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in display_name):
        raise AccountError("Enter your name (up to 120 characters, no control characters).")
    password_hash = hash_password(password)
    if find_user_by_email(db, email) is not None:
        raise DuplicateEmailError(email)
    user = User(email=email, display_name=display_name, password_hash=password_hash)
    try:
        with db.begin_nested():
            db.add(user)
            db.flush()
    except IntegrityError as exc:  # concurrent registration with the same email
        raise DuplicateEmailError(email) from exc
    send_verification_email(db, user)
    return user


def send_existing_account_notice(email: str, settings: Settings | None = None) -> None:
    """Tell an existing account holder about a registration attempt, without revealing it on screen."""
    settings = settings or get_settings()
    send_email(
        email,
        "Someone tried to register with your email",
        "An attempt was made to create a new account with this email address, which already has an "
        f"account. If this was you, sign in at {settings.public_base_url.rstrip('/')}/login instead.",
        settings,
    )


def send_verification_email(db: Session, user: User, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    if user.email is None or user.is_email_verified:
        return
    # Invalidate older outstanding links so only the newest one works.
    db.execute(
        update(EmailVerificationToken)
        .where(EmailVerificationToken.user_id == user.id, EmailVerificationToken.used_at.is_(None))
        .values(used_at=utcnow())
    )
    token = new_token()
    db.add(
        EmailVerificationToken(
            user_id=user.id,
            token_hash=hash_token(token),
            expires_at=utcnow() + timedelta(hours=settings.email_verification_ttl_hours),
        )
    )
    link = f"{settings.public_base_url.rstrip('/')}/verify-email?token={quote(token)}"
    send_email(
        user.email,
        "Verify your email address",
        f"Hello {user.display_name},\n\nConfirm your email address by opening this link:\n{link}\n\n"
        f"The link expires in {settings.email_verification_ttl_hours} hours. "
        "If you did not create an account, ignore this message.",
        settings,
    )


def verify_email(db: Session, token: str) -> User:
    record = db.scalar(
        select(EmailVerificationToken)
        .where(EmailVerificationToken.token_hash == hash_token(token))
        .with_for_update()
    )
    if record is None or record.used_at is not None or record.expires_at <= utcnow():
        raise AccountError("This verification link is invalid or has expired.")
    record.used_at = utcnow()
    user = db.get(User, record.user_id)
    assert user is not None
    if user.email_verified_at is None:
        user.email_verified_at = utcnow()
    return user


# --------------------------------------------------------------------------- authentication


def authenticate(db: Session, *, email: str, password: str, settings: Settings | None = None) -> User:
    """Return the user for valid credentials, applying lockout after repeated failures.

    The same generic error is raised for unknown emails, wrong passwords and
    disabled or locked accounts, so responses do not reveal which accounts exist.
    """
    settings = settings or get_settings()
    generic = AccountError("Incorrect email or password, or the account is temporarily locked.")
    try:
        email = normalize_email(email)
    except AccountError:
        verify_password(None, password)
        raise generic from None
    user = db.scalar(select(User).where(func.lower(User.email) == email).with_for_update())
    if user is None:
        verify_password(None, password)  # equalise timing
        raise generic
    now = utcnow()
    if user.locked_until and user.locked_until > now:
        verify_password(None, password)
        raise generic
    if not verify_password(user.password_hash, password) or not user.is_active:
        user.failed_login_attempts += 1
        if user.failed_login_attempts >= settings.max_failed_logins:
            user.locked_until = now + timedelta(minutes=settings.login_lockout_minutes)
            user.failed_login_attempts = 0
        raise generic
    user.failed_login_attempts = 0
    user.locked_until = None
    user.last_login_at = now
    if user.password_hash and needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    return user


def is_superadmin(db: Session, user_id: uuid.UUID) -> bool:
    return (
        db.scalar(
            select(PlatformRole.id).where(PlatformRole.user_id == user_id, PlatformRole.role == "superadmin")
        )
        is not None
    )


# --------------------------------------------------------------------------- sessions


@dataclass(frozen=True)
class IssuedSession:
    token: str
    record: UserSession


def create_session(
    db: Session,
    user: User,
    *,
    scope: str,
    ip_address: str | None,
    user_agent: str | None,
    settings: Settings | None = None,
) -> IssuedSession:
    settings = settings or get_settings()
    lifetime = (
        timedelta(minutes=settings.admin_session_ttl_minutes)
        if scope == "platform"
        else timedelta(hours=settings.session_ttl_hours)
    )
    token = new_token()
    record = UserSession(
        user_id=user.id,
        token_hash=hash_token(token),
        csrf_token=new_token(),
        scope=scope,
        ip_address=ip_address,
        user_agent=(user_agent or "")[:255] or None,
        expires_at=utcnow() + lifetime,
    )
    db.add(record)
    db.flush()
    return IssuedSession(token=token, record=record)


def resolve_session(db: Session, token: str | None, *, scope: str) -> UserSession | None:
    if not token:
        return None
    record = db.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    now = utcnow()
    if (
        record is None
        or record.scope != scope
        or record.revoked_at is not None
        or record.expires_at <= now
    ):
        return None
    user = db.get(User, record.user_id)
    if user is None or not user.is_active:
        return None
    record.last_seen_at = now
    return record


def revoke_session(db: Session, record: UserSession) -> None:
    record.revoked_at = utcnow()


def revoke_all_sessions(db: Session, user_id: uuid.UUID) -> None:
    db.execute(
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )
