"""
Test Database Configuration.
"""
import pytest
from pydantic import SecretStr, ValidationError

from src.database.models import DatabaseConfig


def test_database_config_valid():
    """Test that a valid SQL Server configuration is accepted with secure defaults."""
    config = DatabaseConfig(
        host="localhost",
        database="test_db",
        username="user",
        password="password",
    )
    assert config.host == "localhost"
    assert config.port == 1433
    assert config.driver == "ODBC Driver 17 for SQL Server"
    assert isinstance(config.password, SecretStr)
    assert config.password.get_secret_value() == "password"
    assert config.query_timeout == 30
    assert config.max_rows == 10000
    assert config.encrypt is True
    assert config.trust_server_certificate is False
    assert config.read_only is True


def test_database_config_password_masked():
    """SecretStr password must not leak in repr, str, or JSON serialization."""
    config = DatabaseConfig(
        host="localhost",
        database="test_db",
        username="user",
        password="super-secret-password",
    )
    assert "super-secret-password" not in repr(config)
    assert "super-secret-password" not in str(config)
    assert "super-secret-password" not in config.model_dump_json()


def test_database_config_missing_required():
    """Test that missing required fields for non-SQLite raises ValidationError."""
    with pytest.raises(ValidationError):
        DatabaseConfig(
            host="localhost",
            username="user",
            # Missing database and password
        )

    with pytest.raises(ValidationError):
        DatabaseConfig(
            host="localhost",
            database="test_db",
            username="user",
            # Missing password for sqlserver
        )

    with pytest.raises(ValidationError):
        DatabaseConfig(
            host="",
            database="test_db",
            username="user",
            password="secret",
            type="sqlserver",
        )


def test_database_config_sqlite_allows_empty_credentials():
    """SQLite allows omitted or empty host, username, and password."""
    cfg1 = DatabaseConfig(database=":memory:", type="sqlite")
    assert cfg1.host == ""
    assert cfg1.username == ""
    assert cfg1.password.get_secret_value() == ""

    cfg2 = DatabaseConfig(
        host="",
        database="demo.db",
        username="",
        password="",
        type="SQLite",
    )
    assert cfg2.database == "demo.db"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"port": 0},
        {"port": 65536},
        {"pool_size": 0},
        {"max_overflow": -1},
        {"pool_timeout": 0},
        {"pool_recycle": 0},
        {"query_timeout": 0},
        {"max_rows": 0},
    ],
)
def test_database_config_numeric_bounds(kwargs):
    """Invalid numeric bounds must raise ValidationError."""
    base = {
        "host": "localhost",
        "database": "test_db",
        "username": "user",
        "password": "secret",
    }
    base.update(kwargs)
    with pytest.raises(ValidationError):
        DatabaseConfig(**base)
