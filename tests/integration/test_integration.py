"""
Integration tests for the full RAG flow.
"""
import json
import sqlite3
from unittest.mock import MagicMock

import pytest

from src.core.exceptions import ConfigurationError
from src.core.orchestrator import RAGOrchestrator
from src.core.query_cache import QueryResultCache
from src.database.connection_pool import ConnectionPool
from src.database.models import DatabaseConfig
from src.database.query_executor import QueryExecutor
from src.database.schema_loader import SchemaLoader
from src.llm.models import LLMConfig, LLMResponse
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


def test_full_flow_with_real_schema_loader_cache_and_answer_synthesis(
    db_config, mock_retriever
):
    """End-to-end flow with real SchemaLoader, QueryResultCache, and local OllamaClient."""
    pool = ConnectionPool(db_config)
    try:
        query_executor = QueryExecutor(pool)
        schema_loader = SchemaLoader(pool, cache_ttl=300.0)
        query_cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=16)
        llm_config = LLMConfig(
            base_url="http://localhost:11434",
            model_name="sqlcoder:7b",
            chat_model="qwen2.5-coder",
            local_only=True,
        )
        llm_client = OllamaClient(llm_config)

        gen_resp = MagicMock()
        gen_resp.raise_for_status.return_value = None
        gen_resp.json.return_value = {
            "response": "SELECT id, name FROM patients LIMIT 10",
            "model": "sqlcoder:7b",
        }
        chat_resp = MagicMock()
        chat_resp.raise_for_status.return_value = None
        chat_resp.json.return_value = {
            "message": {"content": "There is 1 patient named John Doe."},
            "model": "qwen2.5-coder",
        }

        def _fake_post(url, json=None, timeout=None, stream=False):
            if url.endswith("/api/generate"):
                return gen_resp
            if url.endswith("/api/chat"):
                return chat_resp
            raise AssertionError(f"Unexpected URL: {url}")

        llm_client.session.post = MagicMock(side_effect=_fake_post)

        orch = RAGOrchestrator(
            retriever=mock_retriever,
            llm_client=llm_client,
            prompt_builder=PromptBuilder(dialect="SQLite"),
            sql_parser=SQLParser(),
            query_executor=query_executor,
            schema_loader=schema_loader,
            query_cache=query_cache,
        )

        # First call: RAG bypassed via SchemaLoader, DB executed, answer synthesized
        r1 = orch.process_query("Show all patients", user_id="dr_jane", role="doctor")
        assert r1["status"] == "success"
        assert r1["cached"] is False
        assert r1["answer"] == "There is 1 patient named John Doe."
        assert r1["summary_stats"]["row_count"] == 1
        mock_retriever.retrieve.assert_not_called()

        # Second call same user/role: hits QueryResultCache
        r2 = orch.process_query("Show all patients", user_id="dr_jane", role="doctor")
        assert r2["status"] == "success"
        assert r2["cached"] is True

        # Third call different user: cache miss (RBAC/HIPAA isolation)
        r3 = orch.process_query("Show all patients", user_id="dr_bob", role="doctor")
        assert r3["status"] == "success"
        assert r3["cached"] is False

        # Live opt-out bypasses cache
        r4 = orch.process_query(
            "Show all patients", user_id="dr_jane", role="doctor", bypass_cache=True
        )
        assert r4["status"] == "success"
        assert r4["cached"] is False
    finally:
        pool.dispose()


def test_full_flow_execution_error_self_correction_with_real_sqlite(
    orchestrator, mock_llm_client
):
    """Real SQLite DatabaseError triggers self-correction and succeeds on corrected SQL."""
    # First SQL passes SQLite AST validator (GETDATE() is parsed as function call),
    # then fails execution in SQLite -> repaired to valid SQLite date('now') query.
    mock_llm_client.generate.side_effect = [
        LLMResponse(
            content="SELECT name FROM patients WHERE name != GETDATE() LIMIT 5",
            model="sqlcoder:7b",
        ),
        LLMResponse(
            content="SELECT name FROM patients WHERE name != date('now') LIMIT 5",
            model="sqlcoder:7b",
        ),
    ]

    result = orchestrator.process_query("Show patients")

    assert result["status"] == "success"
    assert result["data"]["rows"] == [{"name": "John Doe"}]
    assert (
        result["generated_sql"]
        == "SELECT name FROM patients WHERE name != date('now') LIMIT 5"
    )
    assert mock_llm_client.generate.call_count == 2


def test_full_flow_invalid_column_retry_injects_exact_sqlite_columns(
    orchestrator, mock_llm_client
):
    """Invalid-column SecurityError injects exact cached SQLite columns on retry."""
    mock_llm_client.generate.side_effect = [
        LLMResponse(
            content="SELECT nonexistent_col FROM patients LIMIT 5",
            model="sqlcoder:7b",
        ),
        LLMResponse(
            content="SELECT name FROM patients LIMIT 5",
            model="sqlcoder:7b",
        ),
    ]

    result = orchestrator.process_query("Show patient names")

    assert result["status"] == "success"
    assert result["data"]["rows"] == [{"name": "John Doe"}]
    retry_prompt = mock_llm_client.generate.call_args_list[1].args[0]
    assert "Available columns for patients:" in retry_prompt
    assert "id" in retry_prompt
    assert "name" in retry_prompt

