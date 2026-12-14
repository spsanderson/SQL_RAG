"""
Vector Store Service.

Manages interaction with ChromaDB for vector-based document storage and
similarity retrieval.
"""
import json
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

import chromadb

from .embedding_service import EmbeddingService
from .models import Document, RAGConfig

MetadataScalar = Union[str, int, float, bool]


def _sanitize_metadata(
    metadata: Optional[Mapping[str, Any]],
) -> Dict[str, MetadataScalar]:
    """
    Sanitize document metadata for ChromaDB compatibility.

    ChromaDB requires non-empty dictionaries whose values are scalar primitives
    (str, int, float, bool) with no None values.
    """
    sanitized: Dict[str, MetadataScalar] = {}
    if metadata:
        for key, value in metadata.items():
            if value is None:
                continue
            key_str = str(key)
            if isinstance(value, (str, int, float, bool)):
                sanitized[key_str] = value
            elif isinstance(value, (list, dict)):
                sanitized[key_str] = json.dumps(value, default=str)
            else:
                sanitized[key_str] = str(value)

    if not sanitized:
        sanitized["source"] = "unspecified"

    return sanitized


def _distance_to_similarity(distance: float) -> float:
    """
    Convert ChromaDB cosine distance to bounded cosine similarity [0.0, 1.0].

    In ChromaDB cosine space, distance = 1 - cosine_similarity, so lower
    distance means higher similarity. This converts it to a higher-is-better
    similarity score clamped to [0.0, 1.0].
    """
    return max(0.0, min(1.0, 1.0 - float(distance)))


class VectorStore:
    """Manages interaction with ChromaDB vector store."""

    DEFAULT_UPSERT_BATCH_SIZE = 100

    def __init__(self, config: RAGConfig, embedding_service: EmbeddingService):
        """
        Initialize the vector store.

        Args:
            config: RAG configuration settings.
            embedding_service: Service for generating embeddings.
        """
        self.config = config
        self.embedding_service = embedding_service
        self._client = chromadb.PersistentClient(
            path=self.config.persist_directory
        )
        self._collection = self._get_or_create_collection()

    def _get_or_create_collection(self) -> Any:
        """Create or retrieve the configured cosine-space collection."""
        return self._client.get_or_create_collection(
            name=self.config.collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def add_documents(
        self,
        documents: List[Document],
        batch_size: int = DEFAULT_UPSERT_BATCH_SIZE,
    ) -> None:
        """
        Upsert documents into the vector store in batches.

        Idempotent for documents with explicit IDs; generates UUID fallback IDs
        when ``doc.id`` is omitted so separate calls never collide.

        Args:
            documents: List of documents to upsert.
            batch_size: Maximum number of documents per upsert batch.
        """
        if not documents:
            return

        effective_batch_size = max(1, batch_size)

        # Deduplicate duplicate explicit IDs within a single call (keep last)
        deduped: Dict[str, Document] = {}
        for doc in documents:
            doc_id = doc.id if doc.id else str(uuid.uuid4())
            deduped[doc_id] = doc

        items = list(deduped.items())
        for start in range(0, len(items), effective_batch_size):
            batch = items[start : start + effective_batch_size]
            ids = [doc_id for doc_id, _ in batch]
            texts = [doc.content for _, doc in batch]
            metadatas: List[Dict[str, MetadataScalar]] = [
                _sanitize_metadata(doc.metadata) for _, doc in batch
            ]
            embeddings = self.embedding_service.embed_documents(texts)

            self._collection.upsert(
                ids=ids,
                documents=texts,
                embeddings=embeddings,
                metadatas=metadatas,
            )

    def query(
        self,
        query_text: str,
        n_results: Optional[int] = None,
    ) -> List[Document]:
        """
        Query the vector store for similar documents.

        Returned ``Document.score`` values are cosine similarity scores in
        ``[0.0, 1.0]`` where higher values indicate greater similarity.

        Args:
            query_text: The query string to search for.
            n_results: Optional number of results to return. Defaults to
                ``self.config.top_k``. Returns ``[]`` if ``<= 0`` or empty.

        Returns:
            List of matching documents with higher-is-better similarity scores.
        """
        effective_n = (
            self.config.top_k if n_results is None else n_results
        )
        if effective_n <= 0:
            return []

        count = self._collection.count()
        if isinstance(count, int):
            if count <= 0:
                return []
            effective_n = min(effective_n, count)

        query_embedding = self.embedding_service.embed_query(query_text)

        results: Any = self._collection.query(
            query_embeddings=[query_embedding],
            n_results=effective_n,
        )

        documents: List[Document] = []
        raw_docs: Optional[Sequence[Sequence[str]]] = results.get("documents")
        raw_metas: Optional[Sequence[Sequence[Optional[Mapping[str, Any]]]]] = (
            results.get("metadatas")
        )
        raw_ids: Optional[Sequence[Sequence[str]]] = results.get("ids")
        raw_distances: Optional[Sequence[Sequence[float]]] = results.get(
            "distances"
        )

        if raw_docs and raw_docs[0]:
            doc_list = raw_docs[0]
            meta_list = raw_metas[0] if raw_metas and raw_metas[0] else None
            id_list = raw_ids[0] if raw_ids and raw_ids[0] else None
            dist_list = (
                raw_distances[0]
                if raw_distances and raw_distances[0]
                else None
            )

            for i, content in enumerate(doc_list):
                raw_meta = (
                    meta_list[i]
                    if meta_list is not None and i < len(meta_list)
                    else None
                )
                metadata: Dict[str, Any] = dict(raw_meta) if raw_meta else {}
                doc_id = (
                    id_list[i]
                    if id_list is not None and i < len(id_list)
                    else None
                )
                score: Optional[float] = None
                if dist_list is not None and i < len(dist_list):
                    score = _distance_to_similarity(dist_list[i])

                documents.append(
                    Document(
                        content=content,
                        metadata=metadata,
                        id=doc_id,
                        score=score,
                    )
                )

        return documents

    def delete_collection(self) -> None:
        """
        Delete and recreate the collection so this VectorStore stays usable.
        """
        self._client.delete_collection(self.config.collection_name)
        self._collection = self._get_or_create_collection()
