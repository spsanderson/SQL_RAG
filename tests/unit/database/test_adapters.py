"""
Tests for Database Adapters and QueryExecutor.
"""
import os
import sqlite3
import threading
import time

import pytest

from src.core.exceptions import DatabaseError, SecurityError
from src.database.adapters.sqlite_adapter import SQLiteAdapter
from src.database.connection_pool import ConnectionPool
from src.database.models import DatabaseConfig, SchemaElement
from src.database.query_executor import QueryExecutor
from src.validation.validator import SQLValidator


@pytest.fixture
def sqlite_memory_config():
    return DatabaseConfig(
        database=":memory:",
        type="sqlite",
    )


@pytest.fixture
def seeded_sqlite_db(tmp_path):
    """Create a populated SQLite database file with a table and a view."""
    db_file = tmp_path / "seeded.db"
    conn = sqlite3.connect(str(db_file))
    try:
        conn.execute(
            "CREATE TABLE patients (id INTEGER PRIMARY KEY, name TEXT, note TEXT)"
        )
        rows = [(i, f"Patient_{i}", f"time:12:00:{i:02d}") for i in range(1, 26)]
        conn.executemany(
            "INSERT INTO patients (id, name, note) VALUES (?, ?, ?)", rows
        )
        conn.execute(
            "CREATE VIEW active_patients AS SELECT id, name FROM patients WHERE id <= 5"
        )
        conn.commit()
    finally:
        conn.close()
    return str(db_file)


def test_sqlite_adapter_connection(sqlite_memory_config):
    adapter = SQLiteAdapter(sqlite_memory_config)
    try:
        assert adapter.validate_connection() is True
    finally:
        adapter.dispose()


def test_sqlite_adapter_read_only_blocks_writes_memory(sqlite_memory_config):
    """Default read_only=True enforces PRAGMA query_only = ON on :memory:."""
    adapter = SQLiteAdapter(sqlite_memory_config)
    try:
        with pytest.raises(DatabaseError):
            adapter.execute_query(
                "CREATE TABLE should_fail (id INTEGER PRIMARY KEY)"
            )
    finally:
        adapter.dispose()


def test_sqlite_adapter_read_only_blocks_writes_file(seeded_sqlite_db):
    """File-based SQLite opens with mode=ro&uri=true + PRAGMA query_only=ON."""
    config = DatabaseConfig(database=seeded_sqlite_db, type="sqlite", read_only=True)
    adapter = SQLiteAdapter(config)
    try:
        # Read works
        res = adapter.execute_query("SELECT id, name FROM patients LIMIT 3")
        assert res.row_count == 3
        assert res.columns == ["id", "name"]
        assert res.truncated is False

        # All writes must fail
        for write_sql in [
            "INSERT INTO patients (id, name) VALUES (999, 'Hacker')",
            "UPDATE patients SET name = 'Hacker' WHERE id = 1",
            "DELETE FROM patients WHERE id = 1",
            "DROP TABLE patients",
        ]:
            with pytest.raises(DatabaseError):
                adapter.execute_query(write_sql)

        # Verify data is intact
        count_res = adapter.execute_query("SELECT COUNT(*) AS cnt FROM patients")
        assert count_res.rows[0]["cnt"] == 25
    finally:
        adapter.dispose()


def test_sqlite_adapter_read_only_missing_file_not_created(tmp_path):
    """Opening a missing DB in read-only mode fails instead of creating an empty file."""
    missing_path = str(tmp_path / "does_not_exist.db")
    config = DatabaseConfig(database=missing_path, type="sqlite", read_only=True)
    adapter = SQLiteAdapter(config)
    try:
        assert adapter.validate_connection() is False
        assert not os.path.exists(missing_path)
    finally:
        adapter.dispose()


def test_sqlite_adapter_execute_query_params_and_colon_literals(seeded_sqlite_db):
    """exec_driver_sql handles :colons safely when params=None; params work when provided."""
    config = DatabaseConfig(database=seeded_sqlite_db, type="sqlite", read_only=True)
    adapter = SQLiteAdapter(config)
    try:
        # Colon inside SQL string literal with params=None (no bind-param crash)
        res = adapter.execute_query(
            "SELECT id, name, note FROM patients WHERE note = 'time:12:00:01'"
        )
        assert res.row_count == 1
        assert res.rows[0]["name"] == "Patient_1"
        assert res.execution_time >= 0

        # Parameterized query with params dict
        param_res = adapter.execute_query(
            "SELECT id, name FROM patients WHERE id = :pid",
            params={"pid": 2},
        )
        assert param_res.row_count == 1
        assert param_res.rows[0]["name"] == "Patient_2"
    finally:
        adapter.dispose()


def test_sqlite_adapter_fetchmany_row_cap(seeded_sqlite_db):
    """Enforce hard row cap via fetchmany(max_rows + 1) and set truncated flag."""
    config = DatabaseConfig(
        database=seeded_sqlite_db,
        type="sqlite",
        read_only=True,
        max_rows=10,
    )
    adapter = SQLiteAdapter(config)
    try:
        # 25 rows exist -> capped at 10 with truncated=True
        res = adapter.execute_query("SELECT id, name FROM patients")
        assert res.row_count == 10
        assert len(res.rows) == 10
        assert res.truncated is True

        # Exact boundary: 10 rows returned -> truncated=False
        exact_res = adapter.execute_query(
            "SELECT id, name FROM patients LIMIT 10"
        )
        assert exact_res.row_count == 10
        assert exact_res.truncated is False
    finally:
        adapter.dispose()


def test_sqlite_adapter_get_schema_includes_tables_and_views(seeded_sqlite_db):
    """get_schema() returns both tables and views along with their columns."""
    config = DatabaseConfig(database=seeded_sqlite_db, type="sqlite", read_only=True)
    adapter = SQLiteAdapter(config)
    try:
        schema = adapter.get_schema()
        tables = {e.name for e in schema if e.type == "table"}
        views = {e.name for e in schema if e.type == "view"}
        columns = {e.name for e in schema if e.type == "column"}

        assert "patients" in tables
        assert "active_patients" in views
        assert "patients.id" in columns
        assert "patients.name" in columns
        assert "active_patients.id" in columns
    finally:
        adapter.dispose()


def test_sqlite_adapter_get_schema_error_sanitized(tmp_path):
    """get_schema() wraps SQLAlchemy errors into sanitized DatabaseError."""
    missing_path = str(tmp_path / "missing_schema.db")
    config = DatabaseConfig(database=missing_path, type="sqlite", read_only=True)
    adapter = SQLiteAdapter(config)
    try:
        with pytest.raises(DatabaseError, match="Failed to retrieve database schema"):
            adapter.get_schema()
    finally:
        adapter.dispose()


def test_sqlite_adapter_real_timeout(sqlite_memory_config):
    """set_progress_handler actually aborts a long-running SQLite query."""
    adapter = SQLiteAdapter(sqlite_memory_config)
    try:
        # Infinite recursive CTE in SQLite; must abort after ~1s
        start = time.monotonic()
        with pytest.raises(DatabaseError, match="timed out"):
            adapter.execute_query(
                "WITH RECURSIVE cnt(x) AS ("
                "  SELECT 1 UNION ALL SELECT x + 1 FROM cnt"
                ") SELECT COUNT(*) FROM cnt",
                timeout=1,
            )
        elapsed = time.monotonic() - start
        assert elapsed < 5.0

        # Progress handler must be cleared in finally so subsequent queries work
        ok_res = adapter.execute_query("SELECT 1 AS ok", timeout=5)
        assert ok_res.row_count == 1
        assert ok_res.rows[0]["ok"] == 1
    finally:
        adapter.dispose()


def test_sqlite_adapter_thread_safe_connect_and_dispose(seeded_sqlite_db):
    """Concurrent connect() calls share one engine; dispose() clears it."""
    config = DatabaseConfig(database=seeded_sqlite_db, type="sqlite", read_only=True)
    adapter = SQLiteAdapter(config)
    engines = []

    def _connect():
        engines.append(adapter.connect())

    threads = [threading.Thread(target=_connect) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len({id(e) for e in engines}) == 1

    adapter.dispose()
    assert adapter._engine is None


def test_query_executor_enforces_validator(seeded_sqlite_db):
    """QueryExecutor enforces SQLValidator.validate() before hitting DB."""
    config = DatabaseConfig(database=seeded_sqlite_db, type="sqlite", read_only=True)
    pool = ConnectionPool(config)
    schema = [
        SchemaElement(name="patients", type="table"),
        SchemaElement(
            name="patients.id",
            type="column",
            metadata={"table": "patients", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="patients.name",
            type="column",
            metadata={"table": "patients", "dtype": "TEXT"},
        ),
    ]
    validator = SQLValidator(schema, dialect="sqlite", max_rows=100)
    executor = QueryExecutor(pool, validator=validator)

    try:
        # Valid bounded query succeeds
        result = executor.execute("SELECT id, name FROM patients LIMIT 2")
        assert result.row_count == 2

        # Unbounded query rejected by validator
        with pytest.raises(SecurityError):
            executor.execute("SELECT id, name FROM patients")

        # Write / unauthorized table rejected by validator
        with pytest.raises(SecurityError):
            executor.execute("DROP TABLE patients")

        with pytest.raises(SecurityError):
            executor.execute("SELECT * FROM sqlite_master LIMIT 1")

        # set_validator replaces validator cleanly
        strict_validator = SQLValidator(
            schema_elements=[], dialect="sqlite", require_schema=True
        )
        executor.set_validator(strict_validator)
        with pytest.raises(SecurityError):
            executor.execute("SELECT id FROM patients LIMIT 1")
    finally:
        pool.dispose()
