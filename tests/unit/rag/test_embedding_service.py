"""
Unit tests for EmbeddingService and RAGConfig.
"""
import threading
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from pydantic import ValidationError as PydanticValidationError

from src.rag.embedding_service import EmbeddingService
from src.rag.models import RAGConfig


@pytest.fixture
def rag_config(tmp_path):
    return RAGConfig(
        persist_directory=str(tmp_path / "vector_db"),
        batch_size=16,
        normalize=True,
    )


def test_rag_config_bounds():
    """Shared interface: RAGConfig bounds and new defaults."""
    cfg = RAGConfig()
    assert cfg.max_context_tokens == 2000
    assert cfg.batch_size == 32
    assert cfg.normalize is True

    with pytest.raises(PydanticValidationError):
        RAGConfig(top_k=0)
    with pytest.raises(PydanticValidationError):
        RAGConfig(similarity_threshold=-0.1)
    with pytest.raises(PydanticValidationError):
        RAGConfig(similarity_threshold=1.1)
    with pytest.raises(PydanticValidationError):
        RAGConfig(max_context_tokens=0)
    with pytest.raises(PydanticValidationError):
        RAGConfig(batch_size=0)


@patch("src.rag.embedding_service.SentenceTransformer")
def test_embed_query_passes_normalize(mock_transformer_cls, rag_config):
    """Test embedding a single query passes normalize_embeddings."""
    mock_model = MagicMock()
    mock_model.encode.return_value = np.array([[0.1, 0.2, 0.3]])
    mock_transformer_cls.return_value = mock_model

    service = EmbeddingService(rag_config)
    embedding = service.embed_query("test query")

    assert embedding == pytest.approx([0.1, 0.2, 0.3])
    mock_model.encode.assert_called_once_with(
        ["test query"], normalize_embeddings=True
    )


@patch("src.rag.embedding_service.SentenceTransformer")
def test_embed_documents_passes_batch_size_and_normalize(
    mock_transformer_cls, rag_config
):
    """Test embedding multiple documents passes batch_size and normalize."""
    mock_model = MagicMock()
    mock_model.encode.return_value = np.array([[0.1, 0.2], [0.3, 0.4]])
    mock_transformer_cls.return_value = mock_model

    service = EmbeddingService(rag_config)
    embeddings = service.embed_documents(["doc1", "doc2"])

    assert len(embeddings) == 2
    assert embeddings[0] == pytest.approx([0.1, 0.2])
    assert embeddings[1] == pytest.approx([0.3, 0.4])
    mock_model.encode.assert_called_once_with(
        ["doc1", "doc2"],
        batch_size=16,
        normalize_embeddings=True,
    )


@patch("src.rag.embedding_service.SentenceTransformer")
def test_embed_documents_empty_list_returns_empty_without_loading(
    mock_transformer_cls, rag_config
):
    """Empty texts list returns [] without loading model."""
    service = EmbeddingService(rag_config)
    assert service.embed_documents([]) == []
    mock_transformer_cls.assert_not_called()


@patch("src.rag.embedding_service.SentenceTransformer")
def test_lazy_model_load_is_thread_safe(mock_transformer_cls, rag_config):
    """Concurrent access to service.model loads SentenceTransformer once."""
    mock_transformer_cls.return_value = MagicMock()
    service = EmbeddingService(rag_config)

    barrier = threading.Barrier(6)
    models = []

    def worker():
        barrier.wait()
        models.append(service.model)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert mock_transformer_cls.call_count == 1
    assert all(m is models[0] for m in models)
