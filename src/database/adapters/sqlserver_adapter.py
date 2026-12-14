"""
SQL Server Adapter.

SQLAlchemy-based adapter for SQL Server database connections.
"""
from typing import Dict

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, URL

from ..models import DatabaseConfig
from .sqlalchemy_adapter import SQLAlchemyAdapter


class SQLServerAdapter(SQLAlchemyAdapter):
    """SQL Server implementation of the BaseAdapter using SQLAlchemy."""

    def __init__(self, config: DatabaseConfig):
        """
        Initialize the SQL Server adapter.

        Args:
            config: Database configuration.
        """
        super().__init__(config)
        self._connection_string = self._build_connection_string()

    def _build_connection_string(self) -> URL:
        """
        Build the SQLAlchemy connection URL for SQL Server.

        Includes TLS encryption settings and ``ApplicationIntent=ReadOnly``
        when read-only mode is enabled.

        Returns:
            SQLAlchemy URL object for the connection.
        """
        query: Dict[str, str] = {
            "driver": self.config.driver,
            "Encrypt": "yes" if self.config.encrypt else "no",
            "TrustServerCertificate": (
                "yes" if self.config.trust_server_certificate else "no"
            ),
        }
        if self.config.read_only:
            query["ApplicationIntent"] = "ReadOnly"

        connection_url = URL.create(
            "mssql+pyodbc",
            username=self.config.username,
            password=self.config.password.get_secret_value(),
            host=self.config.host,
            port=self.config.port,
            database=self.config.database,
            query=query,
        )
        return connection_url

    def connect(self) -> Engine:
        """
        Create and return the SQLAlchemy engine in a thread-safe manner.

        Returns:
            SQLAlchemy Engine instance.
        """
        with self._lock:
            if self._engine is None:
                self._engine = create_engine(
                    self._connection_string,
                    pool_size=self.config.pool_size,
                    max_overflow=self.config.max_overflow,
                    pool_timeout=self.config.pool_timeout,
                    pool_recycle=self.config.pool_recycle,
                    pool_pre_ping=True,
                    connect_args={"timeout": self.config.pool_timeout},
                )
            return self._engine
