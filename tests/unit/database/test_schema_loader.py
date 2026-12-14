"""
Unit tests for SchemaLoader.
"""
from unittest.mock import MagicMock, patch

import pytest

from src.database.connection_pool import ConnectionPool
from src.database.models import SchemaElement
from src.database.schema_loader import SchemaLoader


def test_load_schema():
    mock_pool = MagicMock(spec=ConnectionPool)
    mock_adapter = MagicMock()
    mock_pool.get_adapter.return_value = mock_adapter
    elem = SchemaElement(name="patients", type="table")
    mock_adapter.get_schema.return_value = [elem]

    loader = SchemaLoader(mock_pool)
    schema = loader.load_schema()

    assert schema == [elem]
    mock_pool.get_adapter.assert_called_once()
    mock_adapter.get_schema.assert_called_once()


def test_load_schema_caches_within_ttl():
    mock_pool = MagicMock(spec=ConnectionPool)
    mock_adapter = MagicMock()
    mock_pool.get_adapter.return_value = mock_adapter
    elem = SchemaElement(name="patients", type="table")
    mock_adapter.get_schema.return_value = [elem]

    loader = SchemaLoader(mock_pool, cache_ttl=60.0)
    first = loader.load_schema()
    second = loader.load_schema()

    assert first == second == [elem]
    assert first is not second  # Returns copy to protect cache
    mock_adapter.get_schema.assert_called_once()


def test_load_schema_force_refresh_and_invalidate():
    mock_pool = MagicMock(spec=ConnectionPool)
    mock_adapter = MagicMock()
    mock_pool.get_adapter.return_value = mock_adapter
    elem1 = SchemaElement(name="patients", type="table")
    elem2 = SchemaElement(name="visits", type="table")
    mock_adapter.get_schema.side_effect = [[elem1], [elem2], [elem1, elem2]]

    loader = SchemaLoader(mock_pool, cache_ttl=3600.0)
    assert loader.load_schema() == [elem1]
    assert loader.load_schema(force_refresh=True) == [elem2]
    assert mock_adapter.get_schema.call_count == 2

    loader.invalidate()
    assert loader.load_schema() == [elem1, elem2]
    assert mock_adapter.get_schema.call_count == 3


def test_load_schema_ttl_expiration():
    mock_pool = MagicMock(spec=ConnectionPool)
    mock_adapter = MagicMock()
    mock_pool.get_adapter.return_value = mock_adapter
    elem1 = SchemaElement(name="t1", type="table")
    elem2 = SchemaElement(name="t2", type="table")
    mock_adapter.get_schema.side_effect = [[elem1], [elem2]]

    loader = SchemaLoader(mock_pool, cache_ttl=10.0)
    with patch(
        "src.database.schema_loader.time.monotonic",
        side_effect=[100.0, 100.0, 105.0, 111.0, 111.0],
    ):
        assert loader.load_schema() == [elem1]
        assert loader.load_schema() == [elem1]  # still cached at t=105
        assert loader.load_schema() == [elem2]  # expired at t=111
    assert mock_adapter.get_schema.call_count == 2


def test_schema_loader_negative_ttl_raises():
    mock_pool = MagicMock(spec=ConnectionPool)
    with pytest.raises(ValueError):
        SchemaLoader(mock_pool, cache_ttl=-1.0)
