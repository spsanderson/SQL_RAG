"""
Unit tests for RAG Orchestrator (src/core/orchestrator.py).
"""
from unittest.mock import MagicMock, patch

import pytest

from src.core.exceptions import DatabaseError, LLMGenerationError, SecurityError
from src.core.orchestrator import RAGOrchestrator
from src.database.models import DatabaseConfig, QueryResult, SchemaElement
from src.llm.models import LLMResponse
from src.llm.prompt_builder import PromptBuilder


@pytest.fixture
def orchestrator_mocks():
    return {
        "retriever": MagicMock(),
        "llm_client": MagicMock(),
        "prompt_builder": MagicMock(),
        "sql_parser": MagicMock(),
        "query_executor": MagicMock(),
    }


@pytest.fixture
def orchestrator(orchestrator_mocks):
    with patch("src.core.orchestrator.SQLValidator") as mock_validator_cls:
        mock_validator_instance = mock_validator_cls.return_value
        mock_validator_instance.validate_query.return_value = True
        mock_validator_instance.validate_schema.return_value = True
        mock_validator_instance.validate_columns.return_value = True
        mock_validator_instance.validate_complexity.return_value = True
        mock_validator_instance.enforce_result_limit.return_value = True

        yield RAGOrchestrator(**orchestrator_mocks)


def test_process_query_success(orchestrator, orchestrator_mocks):
    """Test successful query processing flow and total_duration reporting."""
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = "context"
    orchestrator_mocks["prompt_builder"].build_prompt.return_value = "prompt"
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT * FROM t LIMIT 10", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "SELECT * FROM t LIMIT 10"
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["id"], rows=[{"id": 1}], row_count=1, execution_time=0.1
    )

    result = orchestrator.process_query("test question")

    assert result["status"] == "success"
    assert result["generated_sql"] == "SELECT * FROM t LIMIT 10"
    assert result["data"]["row_count"] == 1
    assert "total_duration" in result and result["total_duration"] >= 0

    orchestrator_mocks["retriever"].retrieve.assert_called_once()
    orchestrator_mocks["llm_client"].generate.assert_called_once()
    orchestrator_mocks["query_executor"].execute.assert_called_once()


def test_process_query_no_sql(orchestrator, orchestrator_mocks):
    """Test flow when no SQL is generated."""
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    orchestrator_mocks["prompt_builder"].build_prompt.return_value = "prompt"
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="NO_SQL", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "NO_SQL"

    result = orchestrator.process_query("test question")

    assert result["status"] == "no_sql_generated"
    assert result["data"] is None
    assert "total_duration" in result
    orchestrator_mocks["query_executor"].execute.assert_not_called()


def test_process_query_retrieval_error_handled(orchestrator, orchestrator_mocks):
    """Retrieval failure returns structured error with total_duration."""
    orchestrator_mocks["retriever"].retrieve.side_effect = RuntimeError("Chroma down")

    result = orchestrator.process_query("test question")

    assert result["status"] == "error"
    assert "Context retrieval failed" in result["error"]
    assert "total_duration" in result
    orchestrator_mocks["llm_client"].generate.assert_not_called()


def test_process_query_prompt_error_handled(orchestrator, orchestrator_mocks):
    """Prompt building failure (e.g., >500 char input) returns structured error."""
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    orchestrator_mocks["prompt_builder"].build_prompt.side_effect = ValueError(
        "Question exceeds 500 characters"
    )

    result = orchestrator.process_query("x" * 600)

    assert result["status"] == "error"
    assert "Prompt construction failed" in result["error"]
    assert "total_duration" in result
    orchestrator_mocks["llm_client"].generate.assert_not_called()


def test_process_query_llm_error_not_retried(orchestrator, orchestrator_mocks):
    """LLMGenerationError must NOT be retried in orchestrator (no 3x3 amplification)."""
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    orchestrator_mocks["prompt_builder"].build_prompt.return_value = "prompt"
    orchestrator_mocks["llm_client"].generate.side_effect = LLMGenerationError(
        "503 Service Unavailable"
    )

    result = orchestrator.process_query("test question")

    assert result["status"] == "error"
    assert "Generation failed" in result["error"]
    assert "total_duration" in result
    assert "generated_sql" not in result
    assert orchestrator_mocks["llm_client"].generate.call_count == 1


def test_process_query_security_retry_includes_sql_and_does_not_leak(
    orchestrator, orchestrator_mocks
):
    """SecurityError retries include failed SQL in prompt and never leak rejected SQL."""
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    orchestrator_mocks["prompt_builder"].build_prompt.return_value = "base prompt"
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="DROP TABLE patients", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "DROP TABLE patients"
    orchestrator.validator.validate_query.side_effect = SecurityError(
        "DROP prohibited"
    )

    result = orchestrator.process_query("drop everything")

    assert result["status"] == "error"
    assert "Security Violation after 3 attempts" in result["error"]
    assert "generated_sql" not in result
    assert "total_duration" in result
    assert orchestrator_mocks["llm_client"].generate.call_count == 3

    # Second prompt should contain both error reason and rejected SQL
    second_prompt = orchestrator_mocks["llm_client"].generate.call_args_list[1].args[0]
    assert "DROP prohibited" in second_prompt
    assert "DROP TABLE patients" in second_prompt


def test_process_query_uses_unified_validate_when_present(orchestrator_mocks):
    """Calls validator.validate() directly when defined on validator class."""

    class UnifiedValidator:
        def __init__(self):
            self.called_with = []

        def validate(self, sql_query: str) -> bool:
            self.called_with.append(sql_query)
            return True

    unified = UnifiedValidator()
    orch = RAGOrchestrator(**orchestrator_mocks, validator=unified)
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    orchestrator_mocks["prompt_builder"].build_prompt.return_value = "prompt"
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT 1 LIMIT 1", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "SELECT 1 LIMIT 1"
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["c"], rows=[{"c": 1}], row_count=1, execution_time=0.01
    )

    result = orch.process_query("one")
    assert result["status"] == "success"
    assert unified.called_with == ["SELECT 1 LIMIT 1"]


def test_process_query_execution_error(orchestrator, orchestrator_mocks):
    """Test flow when query execution fails."""
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    orchestrator_mocks["prompt_builder"].build_prompt.return_value = "prompt"
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT * FROM t LIMIT 5", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "SELECT * FROM t LIMIT 5"
    orchestrator_mocks["query_executor"].execute.side_effect = DatabaseError("DB Error")

    result = orchestrator.process_query("test question")

    assert result["status"] == "error"
    assert "DB Error" in result["error"]
    assert "total_duration" in result


def test_orchestrator_wires_sqlite_dialect_and_max_rows_to_validator(
    orchestrator_mocks,
):
    """Default SQLValidator receives sqlite dialect and max_rows from pool config."""
    schema_elements = [
        SchemaElement(name="Patients", type="table"),
        SchemaElement(
            name="Patients.FirstName",
            type="column",
            metadata={"table": "Patients"},
        ),
    ]
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database="demo.db",
        type="sqlite",
        max_rows=25,
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )

    orch = RAGOrchestrator(**orchestrator_mocks)

    assert orch.validator.dialect == "sqlite"
    assert orch.validator.max_rows == 25
    # SQLite accepts backtick identifiers and LIMIT <= max_rows
    assert orch.validator.validate("SELECT `FirstName` FROM `Patients` LIMIT 10") is True
    # SQLite rejects T-SQL TOP syntax
    with pytest.raises(SecurityError):
        orch.validator.validate("SELECT TOP 10 FirstName FROM Patients")
    # Enforces forwarded max_rows=25
    with pytest.raises(SecurityError):
        orch.validator.validate("SELECT FirstName FROM Patients LIMIT 50")


def test_orchestrator_wires_tsql_dialect_and_max_rows_to_validator(
    orchestrator_mocks,
):
    """Default SQLValidator receives tsql dialect and max_rows for SQL Server."""
    schema_elements = [
        SchemaElement(name="Patients", type="table"),
        SchemaElement(
            name="Patients.FirstName",
            type="column",
            metadata={"table": "Patients"},
        ),
    ]
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="T-SQL")
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        host="localhost",
        database="MedicalDB",
        username="readonly",
        password="secret",
        type="sqlserver",
        max_rows=50,
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )

    orch = RAGOrchestrator(**orchestrator_mocks)

    assert orch.validator.dialect == "tsql"
    assert orch.validator.max_rows == 50
    # T-SQL accepts TOP N <= max_rows
    assert orch.validator.validate("SELECT TOP 10 FirstName FROM Patients") is True
    # Enforces forwarded max_rows=50
    with pytest.raises(SecurityError):
        orch.validator.validate("SELECT TOP 100 FirstName FROM Patients")
