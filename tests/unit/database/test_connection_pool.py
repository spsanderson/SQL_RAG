"""
Test Connection Pool.
"""
from unittest.mock import patch

import pytest

from src.database.adapters.sqlite_adapter import SQLiteAdapter
from src.database.adapters.sqlserver_adapter import SQLServerAdapter
from src.database.connection_pool import ConnectionPool
from src.database.models import DatabaseConfig


@pytest.fixture
def db_config():
    return DatabaseConfig(
        host="localhost",
        database="test_db",
        username="user",
        password="password",
    )


def test_connection_pool_initialization(db_config):
    """Test that the connection pool initializes correctly."""
    pool = ConnectionPool(db_config)
    assert pool.config == db_config
    assert pool._engine is None
    assert isinstance(pool.get_adapter(), SQLServerAdapter)


@pytest.mark.parametrize(
    "db_type,expected_cls",
    [
        ("sqlite", SQLiteAdapter),
        ("SQLite", SQLiteAdapter),
        ("  SQLITE  ", SQLiteAdapter),
        ("sqlserver", SQLServerAdapter),
        ("SQLServer", SQLServerAdapter),
        ("mssql", SQLServerAdapter),
        ("MSSQL", SQLServerAdapter),
    ],
)
def test_connection_pool_case_insensitive_type(db_type, expected_cls):
    """ConnectionPool resolves sqlite/sqlserver/mssql case-insensitively."""
    cfg = DatabaseConfig(
        host="localhost",
        database="test_db",
        username="user",
        password="password",
        type=db_type,
    )
    pool = ConnectionPool(cfg)
    assert isinstance(pool.get_adapter(), expected_cls)


def test_connection_pool_unknown_type_raises():
    """Unknown database type raises ValueError instead of silent fallback."""
    cfg = DatabaseConfig(
        host="localhost",
        database="test_db",
        username="user",
        password="password",
        type="postgresql",
    )
    with pytest.raises(ValueError, match="Unsupported database type"):
        ConnectionPool(cfg)


@patch("src.database.adapters.sqlserver_adapter.create_engine")
def test_get_engine_creates_engine(mock_create_engine, db_config):
    """Test that get_engine creates an engine if one doesn't exist."""
    pool = ConnectionPool(db_config)
    engine = pool.get_engine()

    assert mock_create_engine.called
    assert engine is not None
    assert pool._engine is not None


@patch("src.database.adapters.sqlserver_adapter.create_engine")
def test_get_engine_returns_existing(mock_create_engine, db_config):
    """Test that get_engine returns the existing engine if called twice."""
    pool = ConnectionPool(db_config)
    engine1 = pool.get_engine()
    engine2 = pool.get_engine()

    assert mock_create_engine.call_count == 1
    assert engine1 is engine2


@patch("src.database.adapters.sqlserver_adapter.create_engine")
def test_dispose_delegates_to_adapter_even_without_get_engine(
    mock_create_engine, db_config
):
    """dispose() must dispose adapter's engine even if get_engine() was never called."""
    pool = ConnectionPool(db_config)
    adapter = pool.get_adapter()
    engine = adapter.connect()
    assert pool._engine is None  # get_engine() was never called

    pool.dispose()
    engine.dispose.assert_called_once()
    assert adapter._engine is None
    assert pool._engine is None
