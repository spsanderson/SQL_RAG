"""
Integration tests for the full RAG flow.
"""
import sqlite3
from unittest.mock import MagicMock

import pytest

from src.core.orchestrator import RAGOrchestrator
from src.database.connection_pool import ConnectionPool
from src.database.models import DatabaseConfig
from src.database.query_executor import QueryExecutor
from src.llm.models import LLMResponse
from src.llm.ollama_client import OllamaClient
from src.llm.prompt_builder import PromptBuilder
from src.llm.sql_parser import SQLParser
from src.rag.context_retriever import ContextRetriever


@pytest.fixture
def mock_llm_client():
    return MagicMock(spec=OllamaClient)


@pytest.fixture
def mock_retriever():
    retriever = MagicMock(spec=ContextRetriever)
    retriever.retrieve.return_value = []
    retriever.format_context.return_value = ""
    return retriever


@pytest.fixture
def db_config(tmp_path):
    db_file = tmp_path / "integration.db"
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute("CREATE TABLE patients (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO patients (id, name) VALUES (1, 'John Doe')")
        conn.commit()

    return DatabaseConfig(
        host="localhost",
        database=str(db_file),
        username="readonly_user",
        password="",
        type="sqlite",
    )


@pytest.fixture
def orchestrator(db_config, mock_llm_client, mock_retriever):
    pool = ConnectionPool(db_config)
    query_executor = QueryExecutor(pool)
    prompt_builder = PromptBuilder(dialect="SQLite")
    sql_parser = SQLParser()

    orch = RAGOrchestrator(
        retriever=mock_retriever,
        llm_client=mock_llm_client,
        prompt_builder=prompt_builder,
        sql_parser=sql_parser,
        query_executor=query_executor,
    )
    yield orch
    pool.dispose()


def test_full_flow_success(orchestrator, mock_llm_client):
    """End-to-end query execution succeeds with valid SQL."""
    mock_llm_client.generate.return_value = LLMResponse(
        content="SELECT * FROM patients LIMIT 10",
        model="sqlcoder:7b",
    )

    result = orchestrator.process_query("Show me all patients")

    assert result["status"] == "success"
    assert len(result["data"]["rows"]) == 1
    assert result["data"]["rows"][0]["name"] == "John Doe"
    assert result["generated_sql"] == "SELECT * FROM patients LIMIT 10"
    assert "total_duration" in result and result["total_duration"] >= 0


def test_full_flow_validation_error_retry(orchestrator, mock_llm_client):
    """Validation failure retries with rejected SQL feedback and succeeds on second try."""
    mock_llm_client.generate.side_effect = [
        LLMResponse(content="DROP TABLE patients", model="sqlcoder:7b"),
        LLMResponse(content="SELECT * FROM patients LIMIT 10", model="sqlcoder:7b"),
    ]

    result = orchestrator.process_query("Delete patients")

    assert result["status"] == "success"
    assert len(result["data"]["rows"]) == 1
    assert mock_llm_client.generate.call_count == 2
    retry_prompt = mock_llm_client.generate.call_args_list[1].args[0]
    assert "DROP TABLE patients" in retry_prompt


def test_full_flow_validation_exhausted_hides_rejected_sql(
    orchestrator, mock_llm_client
):
    """Exhausted security retries return error and do not leak rejected SQL."""
    mock_llm_client.generate.return_value = LLMResponse(
        content="DROP TABLE patients",
        model="sqlcoder:7b",
    )

    result = orchestrator.process_query("Delete patients")

    assert result["status"] == "error"
    assert "generated_sql" not in result
    assert "total_duration" in result
    assert mock_llm_client.generate.call_count == 3


def test_full_flow_no_sql(orchestrator, mock_llm_client):
    """NO_SQL response skips query execution cleanly."""
    mock_llm_client.generate.return_value = LLMResponse(
        content="NO_SQL",
        model="sqlcoder:7b",
    )

    result = orchestrator.process_query("Hello")

    assert result["status"] == "no_sql_generated"
    assert result["data"] is None
    assert "total_duration" in result
