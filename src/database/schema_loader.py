"""
Schema Loader Service.
"""
import threading
import time
from typing import List, Optional

from .connection_pool import ConnectionPool
from .models import SchemaElement


class SchemaLoader:
    """Loads and caches database schema information with TTL expiration."""

    def __init__(
        self,
        pool: ConnectionPool,
        cache_ttl: float = 3600.0,
    ):
        """
        Initialize the schema loader.

        Args:
            pool: Connection pool for database access.
            cache_ttl: Time-to-live for cached schema in seconds (0 disables).
        """
        if cache_ttl < 0:
            raise ValueError("cache_ttl must be non-negative.")
        self.pool = pool
        self.cache_ttl = cache_ttl
        self._cache: Optional[List[SchemaElement]] = None
        self._cache_timestamp: Optional[float] = None
        self._lock = threading.Lock()

    def load_schema(self, force_refresh: bool = False) -> List[SchemaElement]:
        """
        Load the current database schema, using cache when valid.

        Args:
            force_refresh: Bypass cache and reload directly from the database.

        Returns:
            List of SchemaElement objects.
        """
        with self._lock:
            now = time.monotonic()
            if (
                not force_refresh
                and self.cache_ttl > 0
                and self._cache is not None
                and self._cache_timestamp is not None
                and (now - self._cache_timestamp) < self.cache_ttl
            ):
                return list(self._cache)

            adapter = self.pool.get_adapter()
            schema = adapter.get_schema()
            self._cache = list(schema)
            self._cache_timestamp = time.monotonic()
            return list(self._cache)

    def invalidate(self) -> None:
        """Clear the cached schema so the next load refreshes from DB."""
        with self._lock:
            self._cache = None
            self._cache_timestamp = None
