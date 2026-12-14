"""
Context Retriever Service.

Retrieves, threshold-filters, and formats relevant schema context documents
within configured token budgets.
"""
from typing import List

from .models import Document, RAGConfig
from .vector_store import VectorStore

_CHARS_PER_TOKEN = 4
_KNOWN_PREFIXES = (
    "table:",
    "table schema:",
    "view:",
    "view schema:",
    "column:",
    "column description:",
)


class ContextRetriever:
    """Retrieves relevant context for a given query."""

    def __init__(self, config: RAGConfig, vector_store: VectorStore):
        """
        Initialize the context retriever.

        Args:
            config: RAG configuration settings.
            vector_store: Backing vector store for similarity search.
        """
        self.config = config
        self.vector_store = vector_store

    def retrieve(self, query: str) -> List[Document]:
        """
        Retrieve relevant documents meeting ``config.similarity_threshold``.

        Expects ``Document.score`` to be a cosine similarity score in
        ``[0.0, 1.0]`` (higher is better).

        Args:
            query: User query text.

        Returns:
            Filtered list of documents with ``score >= similarity_threshold``.
        """
        candidates = self.vector_store.query(
            query_text=query,
            n_results=self.config.top_k,
        )
        return [
            doc
            for doc in candidates
            if doc.score is not None
            and doc.score >= self.config.similarity_threshold
        ]

    def format_context(self, documents: List[Document]) -> str:
        """
        Format retrieved documents into a single context string within budget.

        Avoids duplicating prefixes (such as ``Table Schema: Table: ...``) and
        enforces ``self.config.max_context_tokens``.

        Args:
            documents: Retrieved documents ordered by relevance.

        Returns:
            Formatted context string.
        """
        if not documents:
            return ""

        max_chars = self.config.max_context_tokens * _CHARS_PER_TOKEN
        context_parts: List[str] = []
        current_chars = 0
        separator = "\n\n"

        for doc in documents:
            formatted = self._format_single_document(doc)
            if not formatted:
                continue

            sep_len = len(separator) if context_parts else 0
            if current_chars + sep_len + len(formatted) <= max_chars:
                context_parts.append(formatted)
                current_chars += sep_len + len(formatted)
            elif not context_parts:
                # Truncate first document so caller still receives context
                suffix = "..."
                if max_chars <= len(suffix):
                    context_parts.append(formatted[:max_chars])
                else:
                    context_parts.append(
                        formatted[: max_chars - len(suffix)].rstrip() + suffix
                    )
                break
            else:
                break

        return separator.join(context_parts)

    @staticmethod
    def _format_single_document(doc: Document) -> str:
        """Format a single document cleanly without duplicate type prefixes."""
        content = (doc.content or "").strip()
        if not content:
            return ""

        lowered = content.lower()
        if lowered.startswith(_KNOWN_PREFIXES):
            return content

        metadata = doc.metadata or {}
        doc_type = str(metadata.get("type", "")).lower()
        if doc_type == "table":
            return f"Table: {content}"
        if doc_type == "view":
            return f"View: {content}"
        if doc_type == "column":
            return f"Column: {content}"
        return content
