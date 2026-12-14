"""
Unit tests for ContextRetriever.
"""
from unittest.mock import MagicMock

import pytest

from src.rag.context_retriever import ContextRetriever
from src.rag.models import Document, RAGConfig


@pytest.fixture
def rag_config(tmp_path):
    return RAGConfig(
        persist_directory=str(tmp_path / "test_db"),
        top_k=5,
        similarity_threshold=0.7,
        max_context_tokens=50,
    )


def test_retrieve_filters_by_similarity_threshold(rag_config):
    """H18: retrieve() filters out documents below similarity_threshold."""
    mock_store = MagicMock()
    mock_store.query.return_value = [
        Document(id="t1", content="Table: Patients", score=0.92),
        Document(id="t2", content="Table: Visits", score=0.70),
        Document(id="t3", content="Table: Logs", score=0.69),
        Document(id="t4", content="Table: Temp", score=None),
    ]
    retriever = ContextRetriever(rag_config, mock_store)

    results = retriever.retrieve("patient visits")

    mock_store.query.assert_called_once_with(
        query_text="patient visits", n_results=5
    )
    assert [doc.id for doc in results] == ["t1", "t2"]


def test_format_context_avoids_duplicate_prefixes(rag_config):
    """H19: format_context does not duplicate Table:/Column: prefixes."""
    mock_store = MagicMock()
    retriever = ContextRetriever(rag_config, mock_store)

    docs = [
        Document(
            content="Table: Patients\nColumns:\n  - id (INTEGER)",
            metadata={"type": "table"},
        ),
        Document(content="Visits summary", metadata={"type": "table"}),
        Document(content="general info", metadata={"type": "doc"}),
    ]

    context = retriever.format_context(docs)

    assert "Table Schema: Table:" not in context
    assert "Table: Table:" not in context
    assert "Table: Patients\nColumns:\n  - id (INTEGER)" in context
    assert "Table: Visits summary" in context
    assert "general info" in context


def test_format_context_respects_max_context_tokens():
    """format_context enforces max_context_tokens budget."""
    cfg = RAGConfig(max_context_tokens=20)  # ~80 chars
    retriever = ContextRetriever(cfg, MagicMock())

    docs = [
        Document(content="Table: Patients\n  - id (INT)", metadata={"type": "table"}),
        Document(
            content="Table: VeryLongTable\n" + ("  - col (TEXT)\n" * 20),
            metadata={"type": "table"},
        ),
    ]

    context = retriever.format_context(docs)
    assert len(context) <= 20 * 4
    assert "Table: Patients" in context
    assert "VeryLongTable" not in context
