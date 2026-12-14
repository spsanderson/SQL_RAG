"""
Embedding Service.

Generates text embeddings using SentenceTransformers with thread-safe
lazy model loading.
"""
import threading
from typing import List, Optional

from sentence_transformers import SentenceTransformer

from .models import RAGConfig


class EmbeddingService:
    """Generates embeddings for text using SentenceTransformers."""

    def __init__(self, config: RAGConfig):
        """
        Initialize the embedding service.

        Args:
            config: RAG configuration settings.
        """
        self.config = config
        self._model: Optional[SentenceTransformer] = None
        self._lock = threading.Lock()

    @property
    def model(self) -> SentenceTransformer:
        """Lazily load the SentenceTransformer model in a thread-safe manner."""
        if self._model is None:
            with self._lock:
                if self._model is None:
                    self._model = SentenceTransformer(
                        self.config.embedding_model
                    )
        return self._model

    def embed_query(self, text: str) -> List[float]:
        """
        Embed a single query string.

        Args:
            text: Query string to embed.

        Returns:
            Embedding vector as a list of floats.
        """
        embeddings = self.model.encode(
            [text],
            normalize_embeddings=self.config.normalize,
        )
        return [float(x) for x in embeddings[0].tolist()]

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        """
        Embed a list of documents.

        Args:
            texts: List of document texts to embed.

        Returns:
            List of embedding vectors, or [] if texts is empty.
        """
        if not texts:
            return []

        embeddings = self.model.encode(
            texts,
            batch_size=self.config.batch_size,
            normalize_embeddings=self.config.normalize,
        )
        return [
            [float(x) for x in row] for row in embeddings.tolist()
        ]
