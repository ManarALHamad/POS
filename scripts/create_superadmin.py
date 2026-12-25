"""Create (or promote) a platform Superadmin from the command line.

This is the only way to obtain a Superadmin. Public registration never grants
platform roles. Credentials are never accepted as command-line arguments
(they would leak into shell history and process listings). The password is read
with a hidden prompt, or from standard input with ``--password-stdin``.

Usage:
    python -m scripts.create_superadmin --email admin@example.com --name "Platform Admin"
    printf '%s\n' "$PASSWORD" | python -m scripts.create_superadmin --email ... --name ... --password-stdin --yes
    python -m scripts.create_superadmin --email existing@example.com --promote-existing
"""

from __future__ import annotations

import argparse
import getpass
import sys
from datetime import datetime, timezone

from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import PlatformRole, User
from app.db.session import database_url_for, session_factory
from app.security.passwords import PasswordPolicyError, hash_password
from app.services.accounts import AccountError, find_user_by_email, normalize_email
from app.services.audit import record_platform_action


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        if not sys.stdin.isatty():
            raise SystemExit("No terminal available for a hidden prompt; use --password-stdin.")
        password = getpass.getpass("Password: ")
        if getpass.getpass("Confirm password: ") != password:
            raise SystemExit("Passwords do not match.")
    return password


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create or promote a platform Superadmin.")
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", help="Display name (required for a new account)")
    parser.add_argument("--password-stdin", action="store_true", help="Read the password from standard input")
    parser.add_argument("--promote-existing", action="store_true", help="Grant the role to an existing account")
    parser.add_argument("--yes", action="store_true", help="Do not ask for confirmation")
    args = parser.parse_args(argv)

    settings = get_settings()
    url = database_url_for(settings)
    try:
        email = normalize_email(args.email)
    except AccountError as exc:
        raise SystemExit(str(exc)) from None

    print(f"Target database: {url.database} on {url.host} (APP_ENV={settings.app_env})")
    if not args.yes:
        if not sys.stdin.isatty():
            raise SystemExit("Refusing to continue without confirmation; pass --yes in non-interactive use.")
        if input(f"Grant Superadmin to {email}? Type 'yes' to continue: ").strip().lower() != "yes":
            print("Aborted.")
            return 1

    SessionLocal = session_factory(settings)
    with SessionLocal.begin() as db:
        user = find_user_by_email(db, email)
        if user is not None and not args.promote_existing:
            raise SystemExit("An account with this email already exists. Use --promote-existing to grant the role.")
        if user is None:
            if args.promote_existing:
                raise SystemExit("No account with this email exists.")
            if not args.name or not args.name.strip():
                raise SystemExit("--name is required when creating a new account.")
            try:
                password_hash = hash_password(_read_password(args.password_stdin))
            except PasswordPolicyError as exc:
                raise SystemExit(str(exc)) from None
            user = User(
                email=email,
                display_name=args.name.strip()[:120],
                password_hash=password_hash,
                email_verified_at=datetime.now(timezone.utc),  # asserted by the operator
            )
            db.add(user)
            db.flush()
        elif not user.is_active:
            raise SystemExit("That account is deactivated.")

        if db.scalar(select(PlatformRole.id).where(PlatformRole.user_id == user.id, PlatformRole.role == "superadmin")):
            print("That account is already a Superadmin; nothing changed.")
            return 0
        db.add(PlatformRole(user_id=user.id, role="superadmin"))
        record_platform_action(
            db, actor_id=None, action="superadmin.granted_via_cli", target_type="user", target_id=user.id,
            details={"email": email, "operator": getpass.getuser(), "promoted_existing": args.promote_existing},
        )
    print(f"Superadmin ready: {email}. Sign in at {settings.public_base_url.rstrip('/')}/superadmin/login")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
