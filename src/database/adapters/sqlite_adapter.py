"""
SQLite Adapter.
"""
import os
from pathlib import Path
from typing import Any, Dict

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, URL

from ..models import DatabaseConfig
from .sqlalchemy_adapter import SQLAlchemyAdapter


class SQLiteAdapter(SQLAlchemyAdapter):
    """SQLite implementation of BaseAdapter using SQLAlchemy."""

    def __init__(self, config: DatabaseConfig):
        super().__init__(config)
        self._connection_url = self._build_connection_url()

    def _build_connection_url(self) -> URL:
        """
        Build a safe SQLAlchemy URL for SQLite.

        For file-based databases when ``config.read_only`` is True, uses
        SQLite URI mode with ``mode=ro&uri=true`` so the file is opened
        read-only at the OS/driver level and missing files are not silently
        created.
        """
        db_target = self.config.database
        if db_target == ":memory:" or db_target.startswith("file::memory:"):
            return URL.create("sqlite", database=db_target)

        if self.config.read_only:
            if db_target.startswith("file:"):
                file_uri = db_target
            else:
                file_uri = Path(os.path.abspath(db_target)).as_uri()
            return URL.create(
                "sqlite",
                database=file_uri,
                query={"mode": "ro", "uri": "true"},
            )

        return URL.create("sqlite", database=db_target)

    def connect(self) -> Engine:
        """
        Create and return the SQLAlchemy engine in a thread-safe manner.

        Applies ``PRAGMA query_only = ON`` on every new DBAPI connection
        when ``config.read_only`` is True.
        """
        with self._lock:
            if self._engine is None:
                connect_args: Dict[str, Any] = {
                    "timeout": self.config.pool_timeout,
                    "check_same_thread": False,
                }
                engine = create_engine(
                    self._connection_url,
                    connect_args=connect_args,
                )

                if self.config.read_only:

                    @event.listens_for(engine, "connect")
                    def _enforce_read_only(
                        dbapi_connection: Any, _connection_record: Any
                    ) -> None:
                        cursor = dbapi_connection.cursor()
                        try:
                            cursor.execute("PRAGMA query_only = ON")
                        finally:
                            cursor.close()

                self._engine = engine
            return self._engine
