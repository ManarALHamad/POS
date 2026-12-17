import pytest

from app.core.config import Settings
from app.db.session import database_url_for


def test_test_mode_selects_only_local_marked_test_database() -> None:
    settings = Settings(
        app_env="test",
        database_url="postgresql+psycopg://user:secret@localhost:5432/pos_development",
        test_database_url="postgresql+psycopg://user:secret@localhost:5432/pos_test",
    )
    target = database_url_for(settings)
    assert target.database == "pos_test"


@pytest.mark.parametrize(
    "test_url",
    [
        "postgresql+psycopg://user:secret@localhost:5432/pos_development",
        "postgresql+psycopg://user:secret@db.example.com:5432/pos_test",
        "sqlite:///pos_test.db",
    ],
)
def test_test_mode_rejects_unsafe_database_target(test_url: str) -> None:
    settings = Settings(
        app_env="test",
        database_url="postgresql+psycopg://user:secret@localhost:5432/pos_development",
        test_database_url=test_url,
    )
    with pytest.raises(RuntimeError):
        database_url_for(settings)
