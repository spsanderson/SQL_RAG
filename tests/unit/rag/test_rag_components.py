"""
Unit tests covering RAG components working together.
"""
from unittest.mock import MagicMock, patch

import pytest

from src.rag.context_retriever import ContextRetriever
from src.rag.embedding_service import EmbeddingService
from src.rag.models import Document, RAGConfig
from src.rag.vector_store import VectorStore


@pytest.fixture
def rag_config(tmp_path):
    return RAGConfig(
        persist_directory=str(tmp_path / "test_db"),
        collection_name="test_collection",
        embedding_model="test-model",
        top_k=2,
        similarity_threshold=0.5,
    )


@pytest.fixture
def mock_embedding_service(rag_config):
    service = MagicMock(spec=EmbeddingService)
    service.config = rag_config
    service.embed_query.return_value = [0.1, 0.2, 0.3]
    service.embed_documents.return_value = [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    return service


@pytest.fixture
def mock_chroma_client():
    with patch("src.rag.vector_store.chromadb.PersistentClient") as mock_client:
        yield mock_client


def test_embedding_service(rag_config):
    with patch("src.rag.embedding_service.SentenceTransformer") as mock_model:
        service = EmbeddingService(rag_config)

        # Lazy loading
        assert service._model is None
        model = service.model
        assert model == mock_model.return_value
        mock_model.assert_called_once()

        # Query & document embeddings
        mock_model.return_value.encode.return_value = MagicMock()
        mock_model.return_value.encode.return_value.__getitem__.return_value.tolist.return_value = [
            0.1,
            0.2,
        ]
        assert service.embed_query("test") == pytest.approx([0.1, 0.2])

        mock_model.return_value.encode.return_value = MagicMock()
        mock_model.return_value.encode.return_value.tolist.return_value = [
            [0.1, 0.2],
            [0.3, 0.4],
        ]
        doc_embs = service.embed_documents(["t1", "t2"])
        assert len(doc_embs) == 2
        assert doc_embs[0] == pytest.approx([0.1, 0.2])
        assert doc_embs[1] == pytest.approx([0.3, 0.4])


def test_vector_store(rag_config, mock_embedding_service, mock_chroma_client):
    store = VectorStore(rag_config, mock_embedding_service)

    docs = [
        Document(id="1", content="test1", metadata={"a": 1}),
        Document(id="2", content="test2", metadata={"b": 2}),
    ]
    store.add_documents(docs)
    store._collection.upsert.assert_called_once()

    store._collection.count.return_value = 2
    store._collection.query.return_value = {
        "documents": [["test1"]],
        "metadatas": [[{"a": 1}]],
        "ids": [["1"]],
        "distances": [[0.1]],
    }

    results = store.query("query")
    assert len(results) == 1
    assert results[0].content == "test1"
    assert results[0].id == "1"
    # Cosine distance 0.1 -> cosine similarity 0.9
    assert results[0].score == pytest.approx(0.9)


def test_context_retriever_enforces_similarity_threshold(rag_config):
    """H18 / H23: Real assertions verifying similarity_threshold filtering."""
    mock_store = MagicMock(spec=VectorStore)
    retriever = ContextRetriever(rag_config, mock_store)

    # VectorStore.query() returns higher-is-better cosine similarity scores
    mock_store.query.return_value = [
        Document(id="1", content="Table: Patients", score=0.9),
        Document(id="2", content="Table: AuditLogs", score=0.2),
    ]

    results = retriever.retrieve("query")
    mock_store.query.assert_called_with(query_text="query", n_results=2)
    assert len(results) == 1
    assert results[0].id == "1"
    assert results[0].content == "Table: Patients"

    context = retriever.format_context(results)
    assert context == "Table: Patients"
