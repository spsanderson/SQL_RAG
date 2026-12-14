"""
Schema Ingestion Script.

Extracts database schema elements, builds table-level schema documents,
and upserts them into the RAG vector store.
"""
import argparse
import os
import sys
from typing import Dict, List, Optional, Tuple

from dotenv import load_dotenv

# Add project root to path when invoked as a standalone script
sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

from src.database.connection_pool import ConnectionPool
from src.database.models import DatabaseConfig, SchemaElement
from src.database.schema_loader import SchemaLoader
from src.rag.embedding_service import EmbeddingService
from src.rag.models import Document, RAGConfig
from src.rag.vector_store import VectorStore


def _parse_port(raw_port: Optional[str], default: int = 1433) -> int:
    """Safely parse a port string, falling back to default when empty."""
    if raw_port is None or not str(raw_port).strip():
        return default
    try:
        return int(str(raw_port).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid DB_PORT value: '{raw_port}'") from exc


def _is_meaningful_description(
    description: Optional[str],
    name: str,
    dtype: Optional[str] = None,
) -> bool:
    """Return True if description adds information beyond auto-generated text."""
    if not description:
        return False
    cleaned = description.strip()
    if not cleaned or cleaned.lower() == "no description":
        return False
    generics = {
        f"table: {name}".lower(),
        f"view: {name}".lower(),
        f"column: {name}".lower(),
    }
    if dtype is not None:
        generics.add(f"column: {name} ({dtype})".lower())
    return cleaned.lower() not in generics


def build_table_documents(
    schema_elements: List[SchemaElement],
) -> List[Document]:
    """
    Aggregate schema elements into table-level (and view-level) documents.

    Each resulting Document contains the object name, optional description,
    and full list of columns with data types and column descriptions.

    Args:
        schema_elements: Schema elements loaded from the database.

    Returns:
        List of table-level Document objects ready for vector store ingestion.
    """
    # table_name -> (elem_type, description)
    table_info: Dict[str, Tuple[str, Optional[str]]] = {}
    columns_by_table: Dict[str, List[str]] = {}
    other_documents: List[Document] = []

    for element in schema_elements:
        elem_type = (element.type or "").lower()
        meta = element.metadata or {}

        if elem_type in ("table", "view"):
            table_info[element.name] = (elem_type, element.description)
            columns_by_table.setdefault(element.name, [])
        elif elem_type == "column":
            table_name = meta.get("table")
            if not table_name and "." in element.name:
                table_name = element.name.split(".", 1)[0]

            if table_name:
                columns_by_table.setdefault(table_name, [])
                table_info.setdefault(table_name, ("table", None))

                col_name = element.name
                prefix = f"{table_name}."
                if col_name.startswith(prefix):
                    col_name = col_name[len(prefix) :]

                dtype = str(meta.get("dtype") or "unknown")
                if _is_meaningful_description(
                    element.description, col_name, dtype
                ):
                    col_entry = (
                        f"  - {col_name} ({dtype}): "
                        f"{(element.description or '').strip()}"
                    )
                else:
                    col_entry = f"  - {col_name} ({dtype})"
                columns_by_table[table_name].append(col_entry)
            else:
                desc = (element.description or "").strip()
                content = (
                    f"Column: {element.name}"
                    + (f"\nDescription: {desc}" if desc else "")
                )
                other_documents.append(
                    Document(
                        id=element.name,
                        content=content,
                        metadata={
                            "type": "column",
                            "name": element.name,
                            **meta,
                        },
                    )
                )
        else:
            desc = (element.description or "").strip()
            content = (
                f"{element.name}: {desc}" if desc else element.name
            )
            other_documents.append(
                Document(
                    id=element.name,
                    content=content,
                    metadata={
                        "type": elem_type or "unknown",
                        "name": element.name,
                        **meta,
                    },
                )
            )

    documents: List[Document] = []
    for table_name, (elem_type, description) in table_info.items():
        label = "View" if elem_type == "view" else "Table"
        cols = columns_by_table.get(table_name, [])

        lines = [f"{label}: {table_name}"]
        if _is_meaningful_description(description, table_name):
            lines.append(f"Description: {(description or '').strip()}")
        if cols:
            lines.append("Columns:")
            lines.extend(cols)

        documents.append(
            Document(
                id=table_name,
                content="\n".join(lines),
                metadata={
                    "type": elem_type,
                    "name": table_name,
                    "column_count": len(cols),
                },
            )
        )

    documents.extend(other_documents)
    return documents


def ingest_schema(db_config: DatabaseConfig, rag_config: RAGConfig) -> bool:
    """
    Extract schema from database and upsert table-level docs into vector store.

    Args:
        db_config: Database connection configuration.
        rag_config: RAG / vector store configuration.

    Returns:
        True if ingestion succeeded, False otherwise.
    """
    print("Initializing services...")
    pool = ConnectionPool(db_config)
    schema_loader = SchemaLoader(pool)

    print("Connecting to database...")
    try:
        if not pool.get_adapter().validate_connection():
            print(
                "Error: Could not connect to the database. "
                "Please check your configuration."
            )
            return False

        print("Loading schema...")
        schema_elements = schema_loader.load_schema()
        print(f"Found {len(schema_elements)} schema elements.")

        print("Building table-level documents...")
        documents = build_table_documents(schema_elements)

        embedding_service = EmbeddingService(rag_config)
        vector_store = VectorStore(rag_config, embedding_service)

        print(f"Ingesting {len(documents)} documents into vector store...")
        vector_store.add_documents(documents)

        print("Ingestion complete!")
        return True

    except Exception as exc:  # pylint: disable=broad-exception-caught
        print(f"An error occurred during ingestion: {exc}")
        return False
    finally:
        pool.dispose()


def main(argv: Optional[List[str]] = None) -> None:
    """CLI entrypoint for schema ingestion."""
    load_dotenv()

    try:
        default_port = _parse_port(os.getenv("DB_PORT"), default=1433)
    except ValueError as exc:
        print(f"Error: {exc}")
        sys.exit(1)

    parser = argparse.ArgumentParser(
        description="Ingest database schema into RAG vector store."
    )
    parser.add_argument(
        "--host",
        default=os.getenv("DB_HOST", "localhost"),
        help="Database host",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help="Database port",
    )
    parser.add_argument(
        "--database",
        default=os.getenv("DB_NAME", "MedicalDB"),
        help="Database name",
    )
    parser.add_argument(
        "--username",
        default=os.getenv("DB_USER", "sa"),
        help="Database username",
    )
    parser.add_argument(
        "--password",
        default=os.getenv("DB_PASSWORD"),
        help="Database password",
    )
    parser.add_argument(
        "--persist-dir",
        default=os.getenv("RAG_PERSIST_DIRECTORY", "./data/vector_db"),
        help="Vector store persistence directory",
    )
    parser.add_argument(
        "--type",
        default=os.getenv("DB_TYPE", "sqlserver"),
        help="Database type (sqlserver, sqlite)",
    )

    args = parser.parse_args(argv)

    is_sqlite = args.type.strip().lower() == "sqlite"
    if not is_sqlite and not args.password:
        print(
            "Error: Password is required via --password or DB_PASSWORD "
            "env var for non-sqlite databases."
        )
        sys.exit(1)

    db_config = DatabaseConfig(
        host=args.host,
        port=args.port,
        database=args.database,
        username=args.username or "",
        password=args.password or "",
        type=args.type,
    )
    rag_config = RAGConfig(persist_directory=args.persist_dir)

    if not ingest_schema(db_config, rag_config):
        sys.exit(1)


if __name__ == "__main__":
    main()
