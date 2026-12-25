"""Force tests onto an explicitly separate local PostgreSQL test database.

The schema is built by running the real Alembic migrations (not ``create_all``)
in a private, never-committed schema, so row-level security policies and
delete-protection triggers are exercised and nothing is left behind.
"""

import os
from collections.abc import Iterator
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
local_values = dotenv_values(ROOT / ".env")

os.environ["APP_ENV"] = "test"
os.environ["EMAIL_BACKEND"] = "memory"
test_url = os.environ.get("TEST_DATABASE_URL") or local_values.get("TEST_DATABASE_URL")
if test_url:
    os.environ["TEST_DATABASE_URL"] = test_url


import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import database_url_for, get_db, set_rls_context

get_settings.cache_clear()


@pytest.fixture(scope="session")
def test_engine() -> Iterator[Engine]:
    settings = Settings()
    url = database_url_for(settings)  # refuses anything that is not a local *test* database
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
    except Exception:
        engine.dispose()
        raise RuntimeError(
            "Dedicated test PostgreSQL database is unreachable. Verify TEST_DATABASE_URL and start PostgreSQL."
        ) from None

    yield engine
    engine.dispose()


def alembic_config(connection: Connection) -> Config:
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["connection"] = connection
    return config


@pytest.fixture(scope="session")
def migrated_connection(test_engine: Engine) -> Iterator[Connection]:
    """One connection holding a never-committed transaction for the whole run.

    A private schema is created and migrated to head inside that transaction,
    every test runs in a savepoint, and everything is rolled back at the end.
    The test database is left exactly as it was found.
    """
    connection = test_engine.connect()
    transaction = connection.begin()
    schema = f"pytest_{uuid.uuid4().hex[:12]}"
    try:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        command.upgrade(alembic_config(connection), "head")
        yield connection
    finally:
        transaction.rollback()
        connection.close()


@pytest.fixture
def db_connection(migrated_connection: Connection) -> Iterator[Connection]:
    savepoint = migrated_connection.begin_nested()
    try:
        yield migrated_connection
    finally:
        if savepoint.is_active:
            savepoint.rollback()


@pytest.fixture
def db_session(db_connection):
    """A session for arranging test data; it bypasses RLS explicitly."""
    session = Session(bind=db_connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    set_rls_context(session, bypass=True)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def make_client(db_connection):
    """Factory for HTTP clients (one per simulated browser) sharing the test transaction.

    Each request gets a fresh session with no RLS context, exactly like production.
    """
    from fastapi.testclient import TestClient

    from app.main import app
    from app.services import email as email_service

    def override_get_db():
        session = Session(bind=db_connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
        try:
            yield session  # app.db.session.transactional_db commits, as in production
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
            # Requests and the arranging session share one connection, so restore the
            # arranging session's explicit bypass after each request.
            db_connection.execute(
                text("SELECT set_config('app.tenant_id', '', true), set_config('app.bypass_rls', 'on', true)")
            )

    email_service.memory_outbox.clear()
    app.dependency_overrides[get_db] = override_get_db
    clients: list[TestClient] = []

    def factory(*, raise_server_exceptions: bool = True) -> TestClient:
        client = TestClient(
            app, base_url="http://testserver", follow_redirects=False,
            raise_server_exceptions=raise_server_exceptions,
        )
        client.__enter__()
        clients.append(client)
        return client

    try:
        yield factory
    finally:
        for client in clients:
            client.__exit__(None, None, None)
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def app_client(make_client):
    return make_client()


@pytest.fixture
def outbox():
    from app.services import email as email_service

    return email_service.memory_outbox
