"""
Query Executor Service.

Provides an interface for executing SQL queries against the database.
"""
from typing import TYPE_CHECKING, Any, Dict, Optional

from .connection_pool import ConnectionPool
from .models import QueryResult

if TYPE_CHECKING:
    from ..validation.validator import SQLValidator


class QueryExecutor:
    """Executes SQL queries against the database using the connection pool."""

    def __init__(
        self,
        pool: ConnectionPool,
        validator: Optional["SQLValidator"] = None,
    ):
        """
        Initialize the query executor.

        Args:
            pool: Connection pool for database access.
            validator: Optional SQLValidator enforced before query execution.
        """
        self.pool = pool
        self.validator = validator

    def set_validator(self, validator: "SQLValidator") -> None:
        """
        Attach or replace the SQL validator enforced on execute().

        Args:
            validator: SQLValidator instance to enforce.
        """
        self.validator = validator

    def execute(
        self,
        query: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[int] = None,
    ) -> QueryResult:
        """
        Execute a query and return the results.

        If a validator is configured, the query is validated before execution.

        Args:
            query: SQL query to execute.
            params: Optional query parameters.
            timeout: Optional timeout in seconds.

        Returns:
            QueryResult containing the query results.
        """
        if self.validator is not None:
            self.validator.validate(query)
        adapter = self.pool.get_adapter()
        return adapter.execute_query(query, params, timeout)

    def validate_connection(self) -> bool:
        """
        Check if the database connection is valid.

        Returns:
            True if connection is valid, False otherwise.
        """
        adapter = self.pool.get_adapter()
        return adapter.validate_connection()
