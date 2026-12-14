"""
Unit and real-ChromaDB integration tests for VectorStore.
"""
from unittest.mock import MagicMock, patch

import pytest

from src.rag.models import Document, RAGConfig
from src.rag.vector_store import VectorStore


@pytest.fixture
def rag_config(tmp_path):
    return RAGConfig(
        persist_directory=str(tmp_path / "chroma_db"),
        collection_name="test_schema",
        top_k=5,
    )


@pytest.fixture
def mock_embedding_service():
    service = MagicMock()

    def _embed_docs(texts):
        # Deterministic 3D unit-ish vectors per text
        vectors = []
        for text in texts:
            if "patients" in text.lower():
                vectors.append([1.0, 0.0, 0.0])
            elif "visits" in text.lower():
                vectors.append([0.0, 1.0, 0.0])
            else:
                vectors.append([0.0, 0.0, 1.0])
        return vectors

    service.embed_documents.side_effect = _embed_docs
    service.embed_query.return_value = [1.0, 0.0, 0.0]
    return service


@patch("src.rag.vector_store.chromadb.PersistentClient")
def test_add_documents_uses_upsert_and_sanitizes_metadata(
    mock_client_cls, rag_config
):
    """add_documents uses upsert, generates unique fallback IDs, and sanitizes metadata."""
    mock_client = MagicMock()
    mock_collection = MagicMock()
    mock_client.get_or_create_collection.return_value = mock_collection
    mock_client_cls.return_value = mock_client

    embed_svc = MagicMock()
    embed_svc.embed_documents.return_value = [[0.1, 0.2], [0.3, 0.4]]

    store = VectorStore(rag_config, embed_svc)
    docs = [
        Document(content="doc1", metadata={}),
        Document(
            content="doc2",
            metadata={"type": "table", "drop_me": None, "tags": ["a", "b"]},
        ),
    ]
    store.add_documents(docs)

    mock_collection.upsert.assert_called_once()
    kwargs = mock_collection.upsert.call_args.kwargs
    assert len(set(kwargs["ids"])) == 2
    assert kwargs["metadatas"][0] == {"source": "unspecified"}
    assert kwargs["metadatas"][1] == {"type": "table", "tags": '["a", "b"]'}


@patch("src.rag.vector_store.chromadb.PersistentClient")
def test_query_converts_cosine_distance_to_similarity_and_guards_empty(
    mock_client_cls, rag_config
):
    """query converts cosine distance -> similarity and handles n_results=0 / empty."""
    mock_client = MagicMock()
    mock_collection = MagicMock()
    mock_collection.count.return_value = 1
    mock_collection.query.return_value = {
        "ids": [["doc1"]],
        "documents": [["content1"]],
        "metadatas": [[None]],
        "distances": [[0.15]],
    }
    mock_client.get_or_create_collection.return_value = mock_collection
    mock_client_cls.return_value = mock_client

    embed_svc = MagicMock()
    embed_svc.embed_query.return_value = [0.1, 0.2]

    store = VectorStore(rag_config, embed_svc)

    # n_results=0 returns [] immediately without querying Chroma
    assert store.query("query", n_results=0) == []
    mock_collection.query.assert_not_called()

    # Clamps n_results (5) to count (1) and converts distance 0.15 -> similarity 0.85
    results = store.query("query")
    assert len(results) == 1
    assert results[0].id == "doc1"
    assert results[0].metadata == {}
    assert results[0].score == pytest.approx(0.85)
    assert mock_collection.query.call_args.kwargs["n_results"] == 1

    # Empty collection returns []
    mock_collection.count.return_value = 0
    assert store.query("query") == []


def test_real_chroma_empty_query_upsert_similarity_and_delete(
    rag_config, mock_embedding_service
):
    """Integration test with real ChromaDB in tmp_path."""
    store = VectorStore(rag_config, mock_embedding_service)

    # Querying empty store returns [] instead of crashing
    assert store.query("patients") == []

    # Upsert idempotently, including empty metadata and None values
    store.add_documents(
        [
            Document(id="Patients", content="Table: Patients", metadata={}),
            Document(
                id="Visits",
                content="Table: Visits",
                metadata={"type": "table", "extra": None},
            ),
        ]
    )
    # Re-ingesting same ID updates in-place without DuplicateIDError
    store.add_documents(
        [
            Document(
                id="Patients",
                content="Table: Patients (updated)",
                metadata={"type": "table"},
            )
        ]
    )

    # Two calls without IDs do not collide
    store.add_documents([Document(content="Other info 1")])
    store.add_documents([Document(content="Other info 2")])

    # Querying with n_results > count succeeds and returns bounded similarity
    results = store.query("patients", n_results=10)
    assert len(results) == 4
    assert results[0].id == "Patients"
    assert results[0].content == "Table: Patients (updated)"
    assert results[0].score == pytest.approx(1.0, abs=1e-4)
    assert all(0.0 <= (doc.score or 0.0) <= 1.0 for doc in results)

    # delete_collection recreates collection so store remains usable
    store.delete_collection()
    assert store.query("patients") == []
    store.add_documents([Document(id="Patients", content="Table: Patients")])
    assert len(store.query("patients")) == 1
