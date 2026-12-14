"""
SQLAlchemy Adapter Base Class.

Base implementation for SQLAlchemy-based database adapters.
"""
import threading
import time
from typing import Any, Dict, List, Optional

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from ...core.exceptions import DatabaseError
from ...core.logger import get_logger
from ..models import DatabaseConfig, QueryResult, SchemaElement
from .base_adapter import BaseAdapter

logger = get_logger(__name__)


class SQLAlchemyAdapter(BaseAdapter):
    """Base adapter for SQLAlchemy-based database connections."""

    def __init__(self, config: DatabaseConfig):
        """
        Initialize the SQLAlchemy adapter.

        Args:
            config: Database configuration.
        """
        super().__init__(config)
        self._engine: Optional[Engine] = None
        self._lock = threading.Lock()

    def dispose(self) -> None:
        """Dispose of the SQLAlchemy engine and release pooled connections."""
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None

    def execute_query(
        self,
        query: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> QueryResult:
        """
        Execute a SQL query and return the result.

        Never auto-commits read queries, fetches rows while the connection
        cursor is active, enforces driver-level query timeouts, and caps
        returned rows at ``config.max_rows`` using ``fetchmany``.

        Args:
            query: SQL query to execute.
            params: Optional query parameters.
            timeout: Optional query timeout in seconds.

        Returns:
            QueryResult containing the query results.

        Raises:
            DatabaseError: If query execution fails or times out.
        """
        start_time = time.monotonic()
        query_timeout = (
            timeout if timeout is not None else self.config.query_timeout
        )
        if query_timeout <= 0:
            raise DatabaseError("Query timeout must be positive.")
        max_rows = self.config.max_rows

        timed_out = False

        try:
            engine = self.connect()
            dialect_name = getattr(getattr(engine, "dialect", None), "name", "")

            with engine.connect() as connection:
                raw_conn = self._get_raw_dbapi_connection(connection)
                prev_pyodbc_timeout: Optional[int] = None
                sqlite_progress_installed = False
                pyodbc_timeout_installed = False

                if (
                    dialect_name == "sqlite"
                    and raw_conn is not None
                    and hasattr(raw_conn, "set_progress_handler")
                ):
                    deadline = time.monotonic() + query_timeout

                    def _progress_handler() -> int:
                        nonlocal timed_out
                        if time.monotonic() >= deadline:
                            timed_out = True
                            return 1
                        return 0

                    raw_conn.set_progress_handler(_progress_handler, 1000)
                    sqlite_progress_installed = True
                elif (
                    dialect_name == "mssql"
                    and raw_conn is not None
                    and hasattr(raw_conn, "timeout")
                ):
                    prev_pyodbc_timeout = raw_conn.timeout
                    raw_conn.timeout = query_timeout
                    pyodbc_timeout_installed = True

                try:
                    if params is None:
                        result = connection.exec_driver_sql(query)
                    else:
                        result = connection.execute(text(query), params)

                    truncated = False
                    if result.returns_rows:
                        columns = list(result.keys())
                        fetched = result.fetchmany(max_rows + 1)
                        if len(fetched) > max_rows:
                            truncated = True
                            fetched = fetched[:max_rows]
                        rows = [dict(row._mapping) for row in fetched]
                        row_count = len(rows)
                    else:
                        columns = []
                        rows = []
                        row_count = result.rowcount
                finally:
                    if sqlite_progress_installed and raw_conn is not None:
                        try:
                            raw_conn.set_progress_handler(None, 0)
                        except Exception:  # pragma: no cover
                            logger.debug(
                                "Failed to clear SQLite progress handler",
                                exc_info=True,
                            )
                    if (
                        pyodbc_timeout_installed
                        and raw_conn is not None
                        and prev_pyodbc_timeout is not None
                    ):
                        try:
                            raw_conn.timeout = prev_pyodbc_timeout
                        except Exception:  # pragma: no cover
                            logger.debug(
                                "Failed to restore pyodbc timeout",
                                exc_info=True,
                            )

                execution_time = time.monotonic() - start_time
                return QueryResult(
                    columns=columns,
                    rows=rows,
                    row_count=row_count,
                    execution_time=execution_time,
                    truncated=truncated,
                )

        except SQLAlchemyError as e:
            logger.error("Database execution error: %s", e, exc_info=True)
            if timed_out:
                raise DatabaseError(
                    f"Query execution timed out after {query_timeout}s."
                ) from e
            raise DatabaseError("Database query execution failed.") from e

    @staticmethod
    def _get_raw_dbapi_connection(connection: Any) -> Any:
        """Extract the underlying DBAPI connection safely across SQLAlchemy."""
        try:
            fairy = connection.connection
            dbapi_conn = getattr(fairy, "dbapi_connection", None)
            if dbapi_conn is not None:
                return dbapi_conn
            return getattr(fairy, "connection", None)
        except Exception:
            return None

    def get_schema(self) -> List[SchemaElement]:
        """
        Retrieve the database schema (tables, views, and their columns)
        using SQLAlchemy inspector.

        Returns:
            List of schema elements (tables, views, and columns).

        Raises:
            DatabaseError: If schema inspection fails.
        """
        try:
            engine = self.connect()
            inspector = inspect(engine)
            schema_elements: List[SchemaElement] = []

            for table_name in inspector.get_table_names():
                schema_elements.append(
                    SchemaElement(
                        name=table_name,
                        type="table",
                        description=f"Table: {table_name}",
                    )
                )

                for column in inspector.get_columns(table_name):
                    col_name = column["name"]
                    col_type = str(column["type"])
                    schema_elements.append(
                        SchemaElement(
                            name=f"{table_name}.{col_name}",
                            type="column",
                            description=f"Column: {col_name} ({col_type})",
                            metadata={"table": table_name, "dtype": col_type},
                        )
                    )

            for view_name in inspector.get_view_names():
                schema_elements.append(
                    SchemaElement(
                        name=view_name,
                        type="view",
                        description=f"View: {view_name}",
                    )
                )

                for column in inspector.get_columns(view_name):
                    col_name = column["name"]
                    col_type = str(column["type"])
                    schema_elements.append(
                        SchemaElement(
                            name=f"{view_name}.{col_name}",
                            type="column",
                            description=f"Column: {col_name} ({col_type})",
                            metadata={
                                "table": view_name,
                                "dtype": col_type,
                                "object_type": "view",
                            },
                        )
                    )

            return schema_elements
        except SQLAlchemyError as e:
            logger.error("Failed to retrieve database schema: %s", e, exc_info=True)
            raise DatabaseError("Failed to retrieve database schema.") from e

    def validate_connection(self) -> bool:
        """
        Validate that the connection is working.

        Returns:
            True if connection is valid, False otherwise.
        """
        try:
            engine = self.connect()
            with engine.connect() as connection:
                connection.exec_driver_sql("SELECT 1")
            return True
        except (SQLAlchemyError, DatabaseError, OSError, ValueError) as e:
            logger.warning("Database connection validation failed: %s", e)
            return False
