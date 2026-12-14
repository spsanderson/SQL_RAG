"""
RAG Models.

Data models for the RAG (Retrieval Augmented Generation) module.
"""
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field


class RAGConfig(BaseModel):
    """Configuration for RAG module."""

    # Vector store settings
    persist_directory: str = Field(
        default="./data/vector_db",
        description="Directory to persist vector store",
    )
    collection_name: str = Field(
        default="sql_schema",
        description="Name of the collection",
    )

    # Embedding settings
    embedding_model: str = Field(
        default="all-MiniLM-L6-v2",
        description="HuggingFace embedding model name",
    )
    batch_size: int = Field(
        default=32,
        gt=0,
        description="Batch size for embedding generation",
    )
    normalize: bool = Field(
        default=True,
        description="Whether to L2-normalize generated embeddings",
    )

    # Search and context settings
    top_k: int = Field(
        default=5,
        gt=0,
        description="Number of results to return",
    )
    similarity_threshold: float = Field(
        default=0.7,
        ge=0.0,
        le=1.0,
        description="Minimum cosine similarity score (0.0 to 1.0) to retain",
    )
    max_context_tokens: int = Field(
        default=2000,
        gt=0,
        description="Maximum token budget for formatted retrieved context",
    )


@dataclass
class Document:
    """
    Represents a document to be indexed or retrieved.

    Attributes:
        content: Text content of the document.
        metadata: Optional scalar metadata associated with the document.
        id: Optional unique identifier for the document.
        score: Cosine similarity score in [0.0, 1.0] (higher is more similar).
    """

    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    id: Optional[str] = None
    score: Optional[float] = None
