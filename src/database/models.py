"""
Database Models.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, SecretStr, model_validator


class DatabaseConfig(BaseModel):
    """Configuration for database connection."""

    host: str = Field(default="", description="Database host address")
    port: int = Field(default=1433, ge=1, le=65535, description="Database port")
    database: str = Field(..., min_length=1, description="Database name")
    username: str = Field(default="", description="Database username")
    password: SecretStr = Field(default=SecretStr(""), description="Database password")
    driver: str = Field(
        default="ODBC Driver 17 for SQL Server",
        description="ODBC driver name",
    )
    type: str = Field(
        default="sqlserver",
        description="Database type (sqlserver, mssql, sqlite)",
    )

    # Connection pool settings
    pool_size: int = Field(default=5, gt=0, description="Minimum pool size")
    max_overflow: int = Field(
        default=10, ge=0, description="Maximum overflow connections"
    )
    pool_timeout: int = Field(default=30, gt=0, description="Pool timeout in seconds")
    pool_recycle: int = Field(
        default=3600, gt=0, description="Pool recycle time in seconds"
    )

    # Query execution & security settings
    query_timeout: int = Field(
        default=30, gt=0, description="Query execution timeout in seconds"
    )
    max_rows: int = Field(
        default=10000, gt=0, description="Maximum rows returned per query"
    )
    encrypt: bool = Field(
        default=True, description="Enable TLS encryption for connections"
    )
    trust_server_certificate: bool = Field(
        default=False,
        description="Trust server TLS certificate without CA validation",
    )
    read_only: bool = Field(
        default=True, description="Enforce read-only database connections"
    )

    # Schema cache settings
    schema_cache_enabled: bool = Field(
        default=True,
        description="Enable in-memory TTL caching of database schema",
    )
    schema_cache_ttl: float = Field(
        default=3600.0,
        ge=0,
        description="Schema cache TTL in seconds (0 disables caching)",
    )

    @model_validator(mode="before")
    @classmethod
    def _validate_required_fields_for_type(cls, data: Any) -> Any:
        """Require host, username, and password for non-SQLite databases."""
        if isinstance(data, dict):
            db_type = str(data.get("type", "sqlserver")).strip().lower()
            if db_type != "sqlite":
                for field_name in ("host", "username", "password"):
                    if field_name not in data or data[field_name] is None:
                        raise ValueError(
                            f"'{field_name}' is required when database type "
                            f"is '{db_type}'"
                        )
        return data

    @model_validator(mode="after")
    def _validate_non_sqlite_fields(self) -> "DatabaseConfig":
        """Ensure host and username are non-empty for non-SQLite databases."""
        db_type = self.type.strip().lower()
        if db_type != "sqlite":
            if not self.host.strip():
                raise ValueError("'host' cannot be empty for non-SQLite databases")
            if not self.username.strip():
                raise ValueError("'username' cannot be empty for non-SQLite databases")
        return self


@dataclass
class QueryResult:
    """Result of a database query."""

    columns: List[str]
    rows: List[Dict[str, Any]]
    row_count: int
    execution_time: float
    metadata: Optional[Dict[str, Any]] = None
    truncated: bool = False


@dataclass
class SchemaElement:
    """Represents a database schema element (table, view, column, etc.)."""

    name: str
    type: str  # 'table', 'view', 'column'
    description: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
