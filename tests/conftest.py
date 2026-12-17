"""Force tests onto an explicitly separate local PostgreSQL test database."""

import os
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
local_values = dotenv_values(ROOT / ".env")

os.environ["APP_ENV"] = "test"
test_url = os.environ.get("TEST_DATABASE_URL") or local_values.get("TEST_DATABASE_URL")
if test_url:
    os.environ["TEST_DATABASE_URL"] = test_url


import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import Base
from app.db.session import database_url_for


@pytest.fixture(scope="session")
def test_engine() -> Engine:
    settings = Settings()
    url = database_url_for(settings)
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
    except Exception:
        engine.dispose()
        raise RuntimeError(
            "Dedicated test PostgreSQL database is unreachable. Verify TEST_DATABASE_URL and start PostgreSQL."
        ) from None
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(test_engine: Engine):
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()
