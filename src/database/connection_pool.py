"""
Connection Pool Manager.
"""
from typing import Optional

from sqlalchemy.engine import Engine

from .adapters.base_adapter import BaseAdapter
from .adapters.sqlite_adapter import SQLiteAdapter
from .adapters.sqlserver_adapter import SQLServerAdapter
from .models import DatabaseConfig


class ConnectionPool:
    """Manages database connections using the appropriate adapter."""

    def __init__(self, config: DatabaseConfig):
        self.config = config
        self._adapter: BaseAdapter
        db_type = self.config.type.strip().lower()
        if db_type == "sqlite":
            self._adapter = SQLiteAdapter(config)
        elif db_type in ("sqlserver", "mssql"):
            self._adapter = SQLServerAdapter(config)
        else:
            raise ValueError(
                f"Unsupported database type: '{self.config.type}'. "
                "Supported types are: 'sqlite', 'sqlserver', 'mssql'."
            )
        self._engine: Optional[Engine] = None

    def get_engine(self) -> Engine:
        """Get the SQLAlchemy engine from the adapter."""
        self._engine = self._adapter.connect()
        return self._engine

    def get_adapter(self) -> BaseAdapter:
        """Get the underlying adapter instance."""
        return self._adapter

    def dispose(self) -> None:
        """Dispose of the connection pool and underlying adapter resources."""
        self._adapter.dispose()
        self._engine = None
