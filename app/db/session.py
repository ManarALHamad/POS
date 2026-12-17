"""SQLAlchemy engine, session dependency, and guarded test URL selection."""

from collections.abc import Generator
from functools import lru_cache

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL, make_url
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings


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
    """Yield one transaction-scoped session per request."""
    engine = get_engine()
    with Session(engine) as session:
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise


def session_factory(settings: Settings | None = None) -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(settings), autoflush=False, expire_on_commit=False)
