"""
Unit tests for scripts/ingest_schema.py.
"""
from unittest.mock import MagicMock, patch

import pytest

from scripts.ingest_schema import (
    build_table_documents,
    ingest_schema,
    main as ingest_main,
)
from src.database.models import DatabaseConfig, SchemaElement
from src.rag.models import RAGConfig


def test_build_table_documents_table_level_chunking_and_none_metadata():
    """H19 / H20: Aggregates columns into table-level docs, handles metadata=None."""
    elements = [
        # Column arriving before its table + None metadata on another element
        SchemaElement(
            name="Patients.PatientID",
            type="column",
            description="Primary key",
            metadata={"table": "Patients", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Patients",
            type="table",
            description="Master patient table",
            metadata=None,
        ),
        SchemaElement(
            name="Patients.FirstName",
            type="column",
            description="Column: FirstName (TEXT)",
            metadata={"table": "Patients", "dtype": "TEXT"},
        ),
        SchemaElement(
            name="healthyR_data",
            type="table",
            description="Table: healthyR_data",
            metadata=None,
        ),
        SchemaElement(
            name="ActiveVisits",
            type="view",
            description="Active visits view",
            metadata=None,
        ),
        SchemaElement(
            name="orphan_col",
            type="column",
            description="No table metadata",
            metadata=None,
        ),
    ]

    docs = build_table_documents(elements)
    by_id = {doc.id: doc for doc in docs}

    assert "Patients" in by_id
    patients_doc = by_id["Patients"]
    assert "Table: Patients" in patients_doc.content
    assert "Description: Master patient table" in patients_doc.content
    assert "  - PatientID (INTEGER): Primary key" in patients_doc.content
    assert "  - FirstName (TEXT)" in patients_doc.content
    assert "Patients.FirstName" not in patients_doc.content
    assert patients_doc.metadata == {
        "type": "table",
        "name": "Patients",
        "column_count": 2,
    }

    # Hardcoded demo descriptions must be gone
    assert "length of stay" not in by_id["healthyR_data"].content.lower()

    assert "ActiveVisits" in by_id
    assert "View: ActiveVisits" in by_id["ActiveVisits"].content


@patch("scripts.ingest_schema.ConnectionPool")
@patch("scripts.ingest_schema.SchemaLoader")
@patch("scripts.ingest_schema.EmbeddingService")
@patch("scripts.ingest_schema.VectorStore")
def test_ingest_schema_success(
    mock_vector_store_cls,
    mock_embedding_cls,
    mock_loader_cls,
    mock_pool_cls,
    tmp_path,
):
    """Test successful table-level schema ingestion with mocked RAG & DB."""
    mock_pool = MagicMock()
    mock_pool.get_adapter().validate_connection.return_value = True
    mock_pool_cls.return_value = mock_pool

    mock_loader = MagicMock()
    mock_loader.load_schema.return_value = [
        SchemaElement(name="table1", type="table", description="desc"),
        SchemaElement(
            name="table1.col1",
            type="column",
            metadata={"table": "table1", "dtype": "INTEGER"},
        ),
    ]
    mock_loader_cls.return_value = mock_loader

    mock_vector_store = MagicMock()
    mock_vector_store_cls.return_value = mock_vector_store

    db_config = DatabaseConfig(
        host="localhost", database="db", username="u", password="p"
    )
    rag_config = RAGConfig(persist_directory=str(tmp_path / "vector_db"))

    result = ingest_schema(db_config, rag_config)

    assert result is True
    mock_pool.get_adapter().validate_connection.assert_called_once()
    mock_loader.load_schema.assert_called_once()
    mock_embedding_cls.assert_called_once_with(rag_config)
    mock_vector_store.add_documents.assert_called_once()
    mock_pool.dispose.assert_called_once()

    docs = mock_vector_store.add_documents.call_args[0][0]
    assert len(docs) == 1
    assert docs[0].id == "table1"
    assert "col1 (INTEGER)" in docs[0].content


@patch("scripts.ingest_schema.VectorStore")
@patch("scripts.ingest_schema.EmbeddingService")
@patch("scripts.ingest_schema.ConnectionPool")
def test_ingest_schema_connection_failure(
    mock_pool_cls, mock_embedding_cls, mock_vector_store_cls, tmp_path
):
    """H22: Connection failure returns False and never creates VectorStore on disk."""
    mock_pool = MagicMock()
    mock_pool.get_adapter().validate_connection.return_value = False
    mock_pool_cls.return_value = mock_pool

    db_config = DatabaseConfig(
        host="localhost", database="db", username="u", password="p"
    )
    rag_config = RAGConfig(persist_directory=str(tmp_path / "vector_db"))

    result = ingest_schema(db_config, rag_config)

    assert result is False
    mock_pool.get_adapter().validate_connection.assert_called_once()
    mock_pool.dispose.assert_called_once()
    mock_embedding_cls.assert_not_called()
    mock_vector_store_cls.assert_not_called()
    assert not (tmp_path / "vector_db").exists()


@patch("scripts.ingest_schema.load_dotenv")
@patch("scripts.ingest_schema.ingest_schema", return_value=True)
def test_ingest_cli_allows_empty_password_for_sqlite_and_empty_db_port(
    mock_ingest, _mock_dotenv, monkeypatch, tmp_path
):
    """H20: --type sqlite allows empty password and empty DB_PORT env var."""
    monkeypatch.setenv("DB_PORT", "")
    monkeypatch.delenv("DB_PASSWORD", raising=False)

    ingest_main(
        [
            "--type",
            "SQLite",
            "--database",
            str(tmp_path / "demo.db"),
            "--persist-dir",
            str(tmp_path / "vec"),
        ]
    )

    mock_ingest.assert_called_once()
    db_cfg, rag_cfg = mock_ingest.call_args[0]
    assert db_cfg.type == "SQLite"
    assert db_cfg.password.get_secret_value() == ""
    assert db_cfg.port == 1433
    assert rag_cfg.persist_directory == str(tmp_path / "vec")


@patch("scripts.ingest_schema.load_dotenv")
@patch("scripts.ingest_schema.ingest_schema", return_value=False)
def test_ingest_cli_exits_nonzero_on_failure(
    _mock_ingest, _mock_dotenv, monkeypatch, tmp_path
):
    """CLI exits with non-zero status when ingest_schema returns False."""
    monkeypatch.delenv("DB_PORT", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        ingest_main(
            [
                "--type",
                "sqlite",
                "--database",
                str(tmp_path / "demo.db"),
                "--persist-dir",
                str(tmp_path / "vec"),
            ]
        )
    assert exc_info.value.code == 1
