"""SQLAlchemy engine, session dependency, and guarded test URL selection."""

import uuid
from collections.abc import Generator
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any

from fastapi import Depends
from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings

RLS_INFO_KEY = "rls_context"


@dataclass(frozen=True)
class RLSContext:
    """Row-level security context for one SQLAlchemy session.

    ``tenant_id`` limits shop-level tables to one tenant. ``bypass`` is only for
    platform operations (Superadmin, migrations, seeding) and must be explicit.
    """

    tenant_id: uuid.UUID | None = None
    bypass: bool = False


def _apply_rls(connection: Connection, context: RLSContext) -> None:
    # is_local => true: the values vanish at COMMIT/ROLLBACK, so a pooled
    # connection can never carry one request's tenant into another request.
    connection.execute(
        text(
            "SELECT set_config('app.tenant_id', :tenant_id, true), "
            "set_config('app.bypass_rls', :bypass, true)"
        ),
        {
            "tenant_id": str(context.tenant_id) if context.tenant_id else "",
            "bypass": "on" if context.bypass else "off",
        },
    )


@event.listens_for(Session, "after_begin")
def _apply_rls_on_begin(session: Session, _transaction: Any, connection: Connection) -> None:
    """Re-apply the session's RLS context at the start of every transaction."""
    _apply_rls(connection, session.info.get(RLS_INFO_KEY, RLSContext()))


def set_rls_context(
    session: Session, *, tenant_id: uuid.UUID | None = None, bypass: bool = False
) -> None:
    """Set the tenant context for this session's current and future transactions."""
    if bypass and tenant_id is not None:
        raise ValueError("Use either a tenant context or a bypass, not both")
    context = RLSContext(tenant_id=tenant_id, bypass=bypass)
    session.info[RLS_INFO_KEY] = context
    if session.in_transaction():
        _apply_rls(session.connection(), context)


def database_url_for(settings: Settings) -> URL:
    """Resolve a database URL while enforcing test database isolation."""
    if settings.app_env.lower() == "test":
        if not settings.test_database_url:
            raise RuntimeError("TEST_DATABASE_URL must be configured in test mode")
        test_url = make_url(settings.test_database_url)
        dev_url = make_url(settings.database_url) if settings.database_url else None
        if test_url.drivername != "postgresql+psycopg":
            raise RuntimeError("Tests require a PostgreSQL database using Psycopg 3")
        if not test_url.database or not (
            test_url.database.lower().endswith("_test")
            or test_url.database.lower().startswith("test_")
            or "_test_" in test_url.database.lower()
        ):
            raise RuntimeError("Test database name must be clearly marked with 'test'")
        if test_url.host not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError("Automated tests may only connect to a local test database")
        if dev_url and (
            test_url.host,
            test_url.port or 5432,
            test_url.database,
        ) == (
            dev_url.host,
            dev_url.port or 5432,
            dev_url.database,
        ):
            raise RuntimeError("Test and development database URLs must be different")
        return test_url

    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is not configured")
    url = make_url(settings.database_url)
    if url.drivername != "postgresql+psycopg":
        raise RuntimeError("DATABASE_URL must use PostgreSQL with Psycopg 3")
    return url


@lru_cache(maxsize=8)
def _engine_for_url(
    url: str, pool_size: int, max_overflow: int, pool_recycle: int
) -> Engine:
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=pool_recycle,
        pool_timeout=30,
    )


def get_engine(settings: Settings | None = None) -> Engine:
    settings = settings or get_settings()
    url = database_url_for(settings)
    return _engine_for_url(
        url.render_as_string(hide_password=False),
        settings.database_pool_size,
        settings.database_max_overflow,
        settings.database_pool_recycle_seconds,
    )


def get_db() -> Generator[Session, None, None]:
    """Yield one session per request; it stays open until the response is sent.

    It does not commit: see ``transactional_db``. The session starts with no
    tenant context, so shop-level rows are invisible until an authorization
    dependency sets one.
    """
    engine = get_engine()
    with Session(engine, expire_on_commit=False) as session:
        try:
            yield session
        except Exception:
            session.rollback()
            raise


def transactional_db(session: Annotated[Session, Depends(get_db)]) -> Generator[Session, None, None]:
    """Commit when the endpoint returns successfully, before the response is sent.

    Use with ``Depends(transactional_db, scope="function")``. FastAPI runs the
    exit code of request-scoped ``yield`` dependencies after the response has been
    sent, so committing there would report success to the client even if the
    commit failed. Here a failed commit becomes a 500 instead.
    """
    yield session
    session.commit()


def session_factory(settings: Settings | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(settings), autoflush=False, expire_on_commit=False)
