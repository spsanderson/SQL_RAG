"""
Unit tests for scoped TTL query result cache (src/core/query_cache.py).
"""

import copy
import threading

import pytest

from src.core.query_cache import QueryResultCache, normalize_sql
from src.database.models import QueryResult


def _make_result(value: int = 1, name: str = "Alice") -> QueryResult:
    return QueryResult(
        columns=["id", "name"],
        rows=[{"id": value, "name": name}],
        row_count=1,
        execution_time=0.05,
        metadata={"nested": [1, 2]},
        truncated=False,
    )


def test_normalize_sql_canonicalizes_whitespace_and_keywords():
    """Equivalent SQL with different whitespace/casing/semicolons normalizes identically."""
    q1 = "  select   id,  name   from   Patients  where  id = 1 ; "
    q2 = "SELECT id, name FROM Patients WHERE id = 1"
    assert normalize_sql(q1, dialect="tsql") == normalize_sql(q2, dialect="tsql")


def test_normalize_sql_preserves_string_literal_case_and_whitespace():
    """String literals must not have case or internal whitespace altered."""
    q1 = "SELECT name FROM Patients WHERE name = 'John   Doe'"
    q2 = "SELECT name FROM Patients WHERE name = 'john doe'"
    assert normalize_sql(q1, dialect="tsql") != normalize_sql(q2, dialect="tsql")
    assert "'John   Doe'" in normalize_sql(q1, dialect="tsql")


def test_normalize_sql_fallback_outside_quotes():
    """Unparseable SQL falls back to whitespace collapse outside quotes without corrupting literals."""
    q1 = "SELECT * FROM ((('a   b'  +  \"c   d\" ;;;"
    q2 = "SELECT * FROM ((('a   b' + \"c   d\""
    n1 = normalize_sql(q1, dialect="tsql")
    n2 = normalize_sql(q2, dialect="tsql")
    assert n1 == n2
    assert "'a   b'" in n1
    assert '"c   d"' in n1


def test_cache_validation_rejects_non_positive_limits():
    """Non-positive ttl_seconds or max_entries raises ValueError."""
    with pytest.raises(ValueError):
        QueryResultCache(enabled=True, ttl_seconds=0)
    with pytest.raises(ValueError):
        QueryResultCache(enabled=True, ttl_seconds=-5)
    with pytest.raises(ValueError):
        QueryResultCache(enabled=True, max_entries=0)
    with pytest.raises(ValueError):
        QueryResultCache(enabled=True, max_entries=-1)


def test_cache_disabled_by_default_is_noop():
    """Disabled cache returns None on get and ignores set."""
    cache = QueryResultCache()
    assert cache.enabled is False
    cache.set("SELECT 1", _make_result(), user_id="u1", role="viewer")
    assert cache.size() == 0
    assert cache.get("SELECT 1", user_id="u1", role="viewer") is None


def test_cache_hit_and_rbac_scope_isolation():
    """Hits for same scope & normalized SQL; misses across user_id, role, dialect, or None vs str."""
    cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=16)
    res = _make_result(value=42)

    cache.set(
        "select  id, name  from Patients;",
        res,
        user_id=" alice ",
        role="clinician",
        dialect="tsql",
    )

    # Same scope with different SQL formatting -> HIT
    hit = cache.get(
        "SELECT id, name FROM Patients",
        user_id="alice",
        role="clinician",
        dialect="tsql",
    )
    assert hit is not None
    assert hit.rows == [{"id": 42, "name": "Alice"}]

    # Different user_id -> MISS
    assert (
        cache.get(
            "SELECT id, name FROM Patients",
            user_id="bob",
            role="clinician",
            dialect="tsql",
        )
        is None
    )

    # Different role -> MISS
    assert (
        cache.get(
            "SELECT id, name FROM Patients",
            user_id="alice",
            role="viewer",
            dialect="tsql",
        )
        is None
    )

    # Different dialect -> MISS
    assert (
        cache.get(
            "SELECT id, name FROM Patients",
            user_id="alice",
            role="clinician",
            dialect="sqlite",
        )
        is None
    )

    # None vs sentinel strings never collide
    cache.set("SELECT 1", _make_result(value=1), user_id=None, role=None)
    assert cache.get("SELECT 1", user_id=None, role=None) is not None
    assert cache.get("SELECT 1", user_id="__anonymous__", role=None) is None
    assert cache.get("SELECT 1", user_id=None, role="__default_role__") is None
    assert cache.get("SELECT 1", user_id="", role="") is None


def test_cache_ttl_expiration(monkeypatch):
    """Entries expire after ttl_seconds using time.monotonic()."""
    now = [100.0]
    monkeypatch.setattr("src.core.query_cache.time.monotonic", lambda: now[0])

    cache = QueryResultCache(enabled=True, ttl_seconds=10.0, max_entries=8)
    cache.set("SELECT 1", _make_result(value=7), user_id="u1", role="viewer")
    assert cache.size() == 1

    now[0] = 109.9
    assert cache.get("SELECT 1", user_id="u1", role="viewer") is not None

    now[0] = 110.0
    assert cache.get("SELECT 1", user_id="u1", role="viewer") is None
    assert cache.size() == 0


def test_cache_lru_eviction(monkeypatch):
    """Oldest least-recently-used entry is evicted when max_entries is reached."""
    now = [10.0]
    monkeypatch.setattr("src.core.query_cache.time.monotonic", lambda: now[0])

    cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=2)
    cache.set("SELECT 1", _make_result(value=1), user_id="u1", role="viewer")
    cache.set("SELECT 2", _make_result(value=2), user_id="u1", role="viewer")

    # Touch SELECT 1 so SELECT 2 becomes least-recently-used
    assert cache.get("SELECT 1", user_id="u1", role="viewer") is not None

    cache.set("SELECT 3", _make_result(value=3), user_id="u1", role="viewer")
    assert cache.size() == 2
    assert cache.get("SELECT 1", user_id="u1", role="viewer") is not None
    assert cache.get("SELECT 2", user_id="u1", role="viewer") is None
    assert cache.get("SELECT 3", user_id="u1", role="viewer") is not None


def test_cache_deep_copy_isolation():
    """Mutating caller's input or retrieved QueryResult does not mutate cached copy."""
    cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=8)
    original = _make_result(value=5, name="Bob")
    snapshot = copy.deepcopy(original)

    cache.set("SELECT 5", original, user_id="u1", role="viewer")
    original.columns.append("extra")
    original.rows[0]["name"] = "MUTATED"
    original.metadata["nested"].append(999)

    fetched1 = cache.get("SELECT 5", user_id="u1", role="viewer")
    assert fetched1 == snapshot

    fetched1.rows[0]["name"] = "MUTATED_AGAIN"
    fetched1.columns.clear()
    fetched2 = cache.get("SELECT 5", user_id="u1", role="viewer")
    assert fetched2 == snapshot


def test_cache_bypass_and_clear():
    """bypass_cache=True skips both read and write; clear() empties cache."""
    cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=8)
    cache.set(
        "SELECT 1",
        _make_result(value=1),
        user_id="u1",
        role="viewer",
        bypass_cache=True,
    )
    assert cache.size() == 0

    cache.set("SELECT 1", _make_result(value=1), user_id="u1", role="viewer")
    assert cache.size() == 1
    assert cache.get("SELECT 1", user_id="u1", role="viewer", bypass_cache=True) is None
    assert cache.get("SELECT 1", user_id="u1", role="viewer") is not None

    cache.clear()
    assert cache.size() == 0


def test_cache_thread_safety():
    """Concurrent set/get/clear calls are thread-safe and honor max_entries."""
    cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=16)
    errors = []

    def worker(worker_id: int) -> None:
        try:
            for i in range(40):
                sql = f"SELECT {i % 25}"
                cache.set(
                    sql,
                    _make_result(value=i),
                    user_id=f"u{worker_id % 3}",
                    role="viewer",
                )
                cache.get(sql, user_id=f"u{worker_id % 3}", role="viewer")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(idx,)) for idx in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert cache.size() <= 16
