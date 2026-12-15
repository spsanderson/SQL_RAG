"""
Scoped TTL Query Result Cache.

Provides thread-safe, bounded LRU + monotonic TTL caching keyed by
SHA-256 of JSON-serialized (user_id, role, dialect, normalized_sql) to
enforce HIPAA/RBAC isolation across users and roles.
"""

import copy
import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Dict, Optional

import sqlglot
from sqlglot.errors import SqlglotError

from ..database.models import QueryResult

_DIALECT_MAP: Dict[str, str] = {
    "tsql": "tsql",
    "t-sql": "tsql",
    "sqlserver": "tsql",
    "mssql": "tsql",
    "sqlite": "sqlite",
    "postgresql": "postgres",
    "postgres": "postgres",
    "mysql": "mysql",
}

_QUOTE_OR_CODE_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[^'\"]+")
_WHITESPACE_RE = re.compile(r"\s+")
_TRAILING_SEMICOLONS_RE = re.compile(r"[\s;]+$")


def _resolve_sqlglot_dialect(dialect: str) -> str:
    """Normalize dialect string to a sqlglot dialect identifier."""
    cleaned = dialect.strip().lower() if isinstance(dialect, str) else "tsql"
    return _DIALECT_MAP.get(cleaned, cleaned or "tsql")


def _regex_normalize_sql(sql: str) -> str:
    """Collapse whitespace outside single/double quotes and strip trailing semicolons."""
    parts = []
    for match in _QUOTE_OR_CODE_RE.finditer(sql):
        token = match.group(0)
        if token.startswith("'") or token.startswith('"'):
            parts.append(token)
        else:
            parts.append(_WHITESPACE_RE.sub(" ", token))
    collapsed = "".join(parts).strip()
    return _TRAILING_SEMICOLONS_RE.sub("", collapsed).strip()


def normalize_sql(sql: str, dialect: str = "tsql") -> str:
    """
    Canonicalize SQL for cache keying without mutating string literal contents.

    Uses sqlglot AST round-tripping when parseable and falls back to quote-aware
    regex whitespace normalization otherwise.
    """
    stripped = sql.strip() if isinstance(sql, str) else ""
    if not stripped:
        return ""

    target_dialect = _resolve_sqlglot_dialect(dialect)
    try:
        parsed = sqlglot.parse_one(stripped, read=target_dialect)
        if parsed is not None:
            canonical = parsed.sql(dialect=target_dialect)
            return _TRAILING_SEMICOLONS_RE.sub("", canonical).strip()
    except (SqlglotError, ValueError, TypeError):
        pass

    return _regex_normalize_sql(stripped)


@dataclass
class _CacheEntry:
    """Internal cache entry storing a copied QueryResult and monotonic expiry."""

    result: QueryResult
    expires_at: float


def _copy_query_result(result: QueryResult) -> QueryResult:
    """Create an isolated deep copy of a QueryResult."""
    return QueryResult(
        columns=list(result.columns),
        rows=[copy.deepcopy(dict(row)) for row in result.rows],
        row_count=result.row_count,
        execution_time=result.execution_time,
        metadata=copy.deepcopy(result.metadata),
        truncated=result.truncated,
    )


class QueryResultCache:
    """Thread-safe bounded LRU + monotonic TTL cache scoped by user and role."""

    def __init__(
        self,
        enabled: bool = False,
        ttl_seconds: float = 300.0,
        max_entries: int = 128,
    ):
        """
        Initialize the query result cache.

        Args:
            enabled: Whether caching is active.
            ttl_seconds: Time-to-live for cached results in seconds (> 0).
            max_entries: Maximum entries retained before LRU eviction (> 0).
        """
        if isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be greater than 0.")
        if isinstance(max_entries, bool) or max_entries <= 0:
            raise ValueError("max_entries must be greater than 0.")

        self.enabled: bool = bool(enabled)
        self.ttl_seconds: float = float(ttl_seconds)
        self.max_entries: int = int(max_entries)
        self._lock = threading.Lock()
        self._entries: "OrderedDict[str, _CacheEntry]" = OrderedDict()

    def make_key(
        self,
        sql: str,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        dialect: str = "tsql",
    ) -> str:
        """
        Build a SHA-256 scope-isolated cache key.

        Preserves ``None`` as JSON ``null`` (distinct from empty or sentinel strings)
        and strips surrounding whitespace on string scopes.
        """
        user_scope = user_id.strip() if isinstance(user_id, str) else None
        role_scope = role.strip() if isinstance(role, str) else None
        dialect_scope = dialect.strip().lower() if isinstance(dialect, str) else "tsql"
        normalized = normalize_sql(sql, dialect=dialect_scope)

        payload = json.dumps(
            [user_scope, role_scope, dialect_scope, normalized],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def get(
        self,
        sql: str,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        dialect: str = "tsql",
        bypass_cache: bool = False,
    ) -> Optional[QueryResult]:
        """Retrieve a deep copy of a cached QueryResult if enabled, present, and fresh."""
        if not self.enabled or bypass_cache:
            return None

        key = self.make_key(sql, user_id=user_id, role=role, dialect=dialect)
        now = time.monotonic()

        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if now >= entry.expires_at:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return _copy_query_result(entry.result)

    def set(
        self,
        sql: str,
        result: QueryResult,
        user_id: Optional[str] = None,
        role: Optional[str] = None,
        dialect: str = "tsql",
        bypass_cache: bool = False,
    ) -> None:
        """Store a deep copy of QueryResult under the user/role-scoped key."""
        if not self.enabled or bypass_cache:
            return

        key = self.make_key(sql, user_id=user_id, role=role, dialect=dialect)
        entry = _CacheEntry(
            result=_copy_query_result(result),
            expires_at=time.monotonic() + self.ttl_seconds,
        )

        with self._lock:
            if key in self._entries:
                self._entries[key] = entry
                self._entries.move_to_end(key)
            else:
                while len(self._entries) >= self.max_entries:
                    self._entries.popitem(last=False)
                self._entries[key] = entry

    def clear(self) -> None:
        """Remove all cached entries."""
        with self._lock:
            self._entries.clear()

    def size(self) -> int:
        """Return the number of currently stored entries."""
        with self._lock:
            return len(self._entries)
