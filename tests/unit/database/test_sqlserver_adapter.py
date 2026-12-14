"""
Unit tests for SQLServerAdapter.
"""
import threading
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.engine import URL

from src.database.adapters.sqlserver_adapter import SQLServerAdapter
from src.database.models import DatabaseConfig


@pytest.fixture
def db_config():
    return DatabaseConfig(
        host="localhost",
        database="testdb",
        username="sa",
        password="password",
        type="sqlserver",
        driver="ODBC Driver 17 for SQL Server",
    )


def test_build_connection_string(db_config):
    adapter = SQLServerAdapter(db_config)
    conn_url = adapter._build_connection_string()

    assert isinstance(conn_url, URL)
    assert conn_url.drivername == "mssql+pyodbc"
    assert conn_url.host == "localhost"
    assert conn_url.database == "testdb"
    assert conn_url.username == "sa"
    assert conn_url.password == "password"
    assert conn_url.query["driver"] == "ODBC Driver 17 for SQL Server"
    assert conn_url.query["Encrypt"] == "yes"
    assert conn_url.query["TrustServerCertificate"] == "no"
    assert conn_url.query["ApplicationIntent"] == "ReadOnly"


def test_build_connection_string_custom_tls_and_rw():
    cfg = DatabaseConfig(
        host="db.internal",
        database="clinical",
        username="reader",
        password="secret",
        type="sqlserver",
        encrypt=False,
        trust_server_certificate=True,
        read_only=False,
    )
    adapter = SQLServerAdapter(cfg)
    conn_url = adapter._build_connection_string()

    assert conn_url.query["Encrypt"] == "no"
    assert conn_url.query["TrustServerCertificate"] == "yes"
    assert "ApplicationIntent" not in conn_url.query


@patch("src.database.adapters.sqlserver_adapter.create_engine")
def test_connect(mock_create_engine, db_config):
    adapter = SQLServerAdapter(db_config)
    engine = adapter.connect()

    mock_create_engine.assert_called_once()
    _, kwargs = mock_create_engine.call_args
    assert kwargs["pool_pre_ping"] is True
    assert kwargs["pool_size"] == db_config.pool_size
    assert kwargs["max_overflow"] == db_config.max_overflow
    assert kwargs["pool_timeout"] == db_config.pool_timeout
    assert kwargs["pool_recycle"] == db_config.pool_recycle
    assert kwargs["connect_args"] == {"timeout": db_config.pool_timeout}

    assert engine == mock_create_engine.return_value
    # Verify singleton
    assert adapter.connect() == engine
    mock_create_engine.assert_called_once()


@patch("src.database.adapters.sqlserver_adapter.create_engine")
def test_connect_thread_safe_and_dispose(mock_create_engine, db_config):
    adapter = SQLServerAdapter(db_config)
    engines = []

    def _connect():
        engines.append(adapter.connect())

    threads = [threading.Thread(target=_connect) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    mock_create_engine.assert_called_once()
    assert len({id(e) for e in engines}) == 1

    adapter.dispose()
    mock_create_engine.return_value.dispose.assert_called_once()
    assert adapter._engine is None


@patch("src.database.adapters.sqlserver_adapter.create_engine")
def test_pyodbc_query_timeout_set_and_restored(mock_create_engine, db_config):
    """execute_query sets raw_conn.timeout for mssql and restores it in finally."""
    mock_engine = MagicMock()
    mock_engine.dialect.name = "mssql"
    mock_conn = MagicMock()
    mock_raw = MagicMock()
    mock_raw.timeout = 0
    mock_conn.connection.dbapi_connection = mock_raw

    observed_timeouts = []

    def _fake_exec(sql):
        observed_timeouts.append(mock_raw.timeout)
        res = MagicMock()
        res.returns_rows = True
        res.keys.return_value = ["val"]
        row = MagicMock()
        row._mapping = {"val": 1}
        res.fetchmany.return_value = [row]
        return res

    mock_conn.exec_driver_sql.side_effect = _fake_exec
    mock_engine.connect.return_value.__enter__.return_value = mock_conn
    mock_create_engine.return_value = mock_engine

    adapter = SQLServerAdapter(db_config)
    result = adapter.execute_query("SELECT 1 AS val", timeout=12)

    assert result.row_count == 1
    assert observed_timeouts == [12]
    assert mock_raw.timeout == 0
