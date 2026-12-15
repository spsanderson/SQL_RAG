"""
Unit tests for RAG Orchestrator (src/core/orchestrator.py).
"""
import logging
from unittest.mock import MagicMock, patch

import pytest

from src.core.exceptions import (
    ConfigurationError,
    DatabaseError,
    LLMGenerationError,
    SecurityError,
)
from src.core.orchestrator import RAGOrchestrator
from src.core.query_cache import QueryResultCache
from src.database.models import DatabaseConfig, QueryResult, SchemaElement
from src.database.schema_loader import SchemaLoader
from src.llm.models import LLMConfig, LLMResponse
from src.llm.ollama_client import OllamaClient
from src.llm.prompt_builder import PromptBuilder
from src.validation import SQLValidator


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


# =============================================================================
# M3 TDD Tests: R4 SchemaLoader Integration
# =============================================================================


def _sample_schema_elements():
    return [
        SchemaElement(name="Patients", type="table"),
        SchemaElement(
            name="Patients.PatientID",
            type="column",
            metadata={"table": "Patients", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Patients.FirstName",
            type="column",
            metadata={"table": "Patients", "dtype": "TEXT"},
        ),
    ]


def test_retrieve_context_bypasses_rag_when_schema_fits_budget(orchestrator_mocks):
    """Small cached schema fitting max_context_chars bypasses RAG retrieval."""
    schema_elements = _sample_schema_elements()
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite", max_context_chars=6000
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database="demo.db", type="sqlite"
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )
    schema_loader = SchemaLoader(orchestrator_mocks["query_executor"].pool)
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT PatientID FROM Patients LIMIT 5", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = (
        "SELECT PatientID FROM Patients LIMIT 5"
    )
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["PatientID"], rows=[{"PatientID": 1}], row_count=1, execution_time=0.02
    )

    orch = RAGOrchestrator(**orchestrator_mocks, schema_loader=schema_loader)
    result = orch.process_query("List patient IDs")

    assert result["status"] == "success"
    orchestrator_mocks["retriever"].retrieve.assert_not_called()
    retrieval_steps = [s for s in result["steps"] if s["name"] == "retrieval"]
    assert len(retrieval_steps) == 1
    assert retrieval_steps[0]["source"] == "schema_cache"
    assert retrieval_steps[0]["bypassed_rag"] is True
    gen_prompt = orchestrator_mocks["llm_client"].generate.call_args.args[0]
    assert "PatientID" in gen_prompt
    assert "FirstName" in gen_prompt


def test_retrieve_context_falls_back_to_rag_when_schema_exceeds_budget(
    orchestrator_mocks,
):
    """Oversized schema exceeding max_context_chars falls back to ChromaDB RAG."""
    schema_elements = _sample_schema_elements()
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite", max_context_chars=25
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database="demo.db", type="sqlite"
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )
    schema_loader = SchemaLoader(orchestrator_mocks["query_executor"].pool)
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = "rag ctx"
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT PatientID FROM Patients LIMIT 5", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = (
        "SELECT PatientID FROM Patients LIMIT 5"
    )
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["PatientID"], rows=[{"PatientID": 1}], row_count=1, execution_time=0.02
    )

    orch = RAGOrchestrator(**orchestrator_mocks, schema_loader=schema_loader)
    result = orch.process_query("List patient IDs")

    assert result["status"] == "success"
    orchestrator_mocks["retriever"].retrieve.assert_called_once_with("List patient IDs")


def test_retrieve_context_falls_back_to_rag_when_schema_loader_fails(
    orchestrator_mocks,
):
    """SchemaLoader failure during retrieval gracefully falls back to RAG."""
    schema_loader = MagicMock(spec=SchemaLoader)
    schema_loader.load_schema.side_effect = RuntimeError("schema cache unavailable")
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite", max_context_chars=6000
    )
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = "rag ctx"
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT 1 LIMIT 1", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "SELECT 1 LIMIT 1"
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["c"], rows=[{"c": 1}], row_count=1, execution_time=0.01
    )
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )

    orch = RAGOrchestrator(
        **orchestrator_mocks, validator=validator, schema_loader=schema_loader
    )
    result = orch.process_query("One")

    assert result["status"] == "success"
    orchestrator_mocks["retriever"].retrieve.assert_called_once()


def test_security_error_retry_injects_cached_columns_for_invalid_column(
    orchestrator_mocks,
):
    """Invalid-column SecurityError injects exact cached table columns into retry."""
    schema_elements = _sample_schema_elements()
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="T-SQL", max_context_chars=6000
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        host="localhost",
        database="MedicalDB",
        username="ro",
        password="pw",
        type="sqlserver",
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )
    schema_loader = SchemaLoader(orchestrator_mocks["query_executor"].pool)
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(
            content="SELECT TOP 5 p.WrongCol FROM dbo.Patients AS p", model="sqlcoder:7b"
        ),
        LLMResponse(
            content="SELECT TOP 5 p.FirstName FROM dbo.Patients AS p", model="sqlcoder:7b"
        ),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT TOP 5 p.WrongCol FROM dbo.Patients AS p",
        "SELECT TOP 5 p.FirstName FROM dbo.Patients AS p",
    ]
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["FirstName"], rows=[{"FirstName": "Alice"}], row_count=1, execution_time=0.02
    )

    orch = RAGOrchestrator(**orchestrator_mocks, schema_loader=schema_loader)
    result = orch.process_query("Show patient first names")

    assert result["status"] == "success"
    assert orchestrator_mocks["llm_client"].generate.call_count == 2
    retry_prompt = orchestrator_mocks["llm_client"].generate.call_args_list[1].args[0]
    assert "Available columns for" in retry_prompt
    assert "PatientID" in retry_prompt
    assert "FirstName" in retry_prompt


def test_security_error_retry_injects_available_tables_for_invalid_table(
    orchestrator_mocks,
):
    """Invalid-table SecurityError injects available tables from SchemaLoader."""
    schema_elements = _sample_schema_elements()
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite", max_context_chars=6000
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database="demo.db", type="sqlite"
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )
    schema_loader = SchemaLoader(orchestrator_mocks["query_executor"].pool)
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT * FROM MissingTable LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 5", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT * FROM MissingTable LIMIT 5",
        "SELECT FirstName FROM Patients LIMIT 5",
    ]
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["FirstName"], rows=[{"FirstName": "Bob"}], row_count=1, execution_time=0.02
    )

    orch = RAGOrchestrator(**orchestrator_mocks, schema_loader=schema_loader)
    result = orch.process_query("Show names")

    assert result["status"] == "success"
    retry_prompt = orchestrator_mocks["llm_client"].generate.call_args_list[1].args[0]
    assert "Available tables:" in retry_prompt
    assert "Patients" in retry_prompt


def test_retry_prompt_reanchors_sql_query_heading_for_completion_models(
    orchestrator_mocks,
):
    """Retry and DB-repair prompts end with '### SQL Query\\n' for completion models."""
    schema_elements = _sample_schema_elements()
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite", max_context_chars=6000
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database="demo.db", type="sqlite"
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )
    schema_loader = SchemaLoader(orchestrator_mocks["query_executor"].pool)
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT BadCol FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 10", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT BadCol FROM Patients LIMIT 5",
        "SELECT FirstName FROM Patients LIMIT 5",
        "SELECT FirstName FROM Patients LIMIT 10",
    ]
    orchestrator_mocks["query_executor"].execute.side_effect = [
        DatabaseError("syntax error"),
        QueryResult(
            columns=["FirstName"],
            rows=[{"FirstName": "Alice"}],
            row_count=1,
            execution_time=0.01,
        ),
    ]

    orch = RAGOrchestrator(**orchestrator_mocks, schema_loader=schema_loader)
    result = orch.process_query("Show patient first names")

    assert result["status"] == "success"
    assert orchestrator_mocks["llm_client"].generate.call_count == 3

    validation_retry_prompt = (
        orchestrator_mocks["llm_client"].generate.call_args_list[1].args[0]
    )
    assert validation_retry_prompt.endswith("### SQL Query\n")
    assert validation_retry_prompt.count("### SQL Query") == 1
    assert "Previous attempt failed with error:" in validation_retry_prompt

    exec_repair_prompt = (
        orchestrator_mocks["llm_client"].generate.call_args_list[2].args[0]
    )
    assert exec_repair_prompt.endswith("### SQL Query\n")
    assert exec_repair_prompt.count("### SQL Query") == 1
    assert "Previous SQL execution failed." in exec_repair_prompt


def test_retry_preserves_prior_schema_hint_when_retry_returns_empty_sql(
    orchestrator_mocks,
):
    """Empty retry output does not erase prior rejected SQL and schema hints."""
    schema_elements = _sample_schema_elements()
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite", max_context_chars=6000
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database="demo.db", type="sqlite"
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )
    schema_loader = SchemaLoader(orchestrator_mocks["query_executor"].pool)
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT BadCol FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="", model="sqlcoder:7b"),
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 5", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT BadCol FROM Patients LIMIT 5",
        "",
        "SELECT FirstName FROM Patients LIMIT 5",
    ]
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["FirstName"], rows=[{"FirstName": "Alice"}], row_count=1, execution_time=0.01
    )

    orch = RAGOrchestrator(**orchestrator_mocks, schema_loader=schema_loader)
    result = orch.process_query("Show patient first names")

    assert result["status"] == "success"
    attempt3_prompt = orchestrator_mocks["llm_client"].generate.call_args_list[2].args[0]
    assert "Available columns for Patients" in attempt3_prompt
    assert "SELECT BadCol FROM Patients LIMIT 5" in attempt3_prompt
    assert attempt3_prompt.endswith("### SQL Query\n")


def test_security_error_retry_suggests_owning_table_when_column_exists_elsewhere(
    orchestrator_mocks,
):
    """Invalid-column SecurityError points to another table that owns the column."""
    schema_elements = [
        SchemaElement(name="Visits", type="table"),
        SchemaElement(
            name="Visits.VisitID",
            type="column",
            metadata={"table": "Visits", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Visits.VisitDate",
            type="column",
            metadata={"table": "Visits", "dtype": "REAL"},
        ),
        SchemaElement(name="healthyR_data", type="table"),
        SchemaElement(
            name="healthyR_data.payer_grouping",
            type="column",
            metadata={"table": "healthyR_data", "dtype": "TEXT"},
        ),
        SchemaElement(
            name="healthyR_data.ip_op_flag",
            type="column",
            metadata={"table": "healthyR_data", "dtype": "TEXT"},
        ),
        SchemaElement(
            name="healthyR_data.visit_start_date_time",
            type="column",
            metadata={"table": "healthyR_data", "dtype": "REAL"},
        ),
    ]
    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite", max_context_chars=6000
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database="demo.db", type="sqlite"
    )
    orchestrator_mocks["query_executor"].pool.get_adapter().get_schema.return_value = (
        schema_elements
    )
    schema_loader = SchemaLoader(orchestrator_mocks["query_executor"].pool)
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(
            content="SELECT COUNT(*) FROM Visits WHERE payer_grouping = 'Medicare' LIMIT 10",
            model="sqlcoder:7b",
        ),
        LLMResponse(
            content=(
                "SELECT payer_grouping, COUNT(*) AS cnt FROM healthyR_data "
                "WHERE ip_op_flag = 'I' GROUP BY payer_grouping LIMIT 100"
            ),
            model="sqlcoder:7b",
        ),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT COUNT(*) FROM Visits WHERE payer_grouping = 'Medicare' LIMIT 10",
        (
            "SELECT payer_grouping, COUNT(*) AS cnt FROM healthyR_data "
            "WHERE ip_op_flag = 'I' GROUP BY payer_grouping LIMIT 100"
        ),
    ]
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["payer_grouping", "cnt"],
        rows=[{"payer_grouping": "Medicare", "cnt": 42}],
        row_count=1,
        execution_time=0.01,
    )

    orch = RAGOrchestrator(**orchestrator_mocks, schema_loader=schema_loader)
    result = orch.process_query("count inpatient visits by payer group")

    assert result["status"] == "success"
    retry_prompt = orchestrator_mocks["llm_client"].generate.call_args_list[1].args[0]
    assert "healthyR_data" in retry_prompt
    assert "Available columns for healthyR_data:" in retry_prompt
    assert "ip_op_flag" in retry_prompt
    assert "payer_grouping" in retry_prompt


# =============================================================================
# M3 TDD Tests: R2 Execution-Error Retry Loop
# =============================================================================


def test_execute_sql_retries_on_database_error_with_redacted_diag_and_dialect_hints(
    orchestrator_mocks,
):
    """DatabaseError triggers bounded LLM self-correction with dialect hints & redaction."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [
            SchemaElement(name="Patients", type="table"),
            SchemaElement(
                name="Patients.FirstName",
                type="column",
                metadata={"table": "Patients", "dtype": "TEXT"},
            ),
            SchemaElement(
                name="Patients.dob",
                type="column",
                metadata={"table": "Patients", "dtype": "TEXT"},
            ),
        ],
        dialect="sqlite",
    )
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(
            content="SELECT FirstName FROM Patients WHERE dob = GETDATE() LIMIT 5",
            model="sqlcoder:7b",
        ),
        LLMResponse(
            content="SELECT FirstName FROM Patients WHERE dob = date('now') LIMIT 5",
            model="sqlcoder:7b",
        ),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT FirstName FROM Patients WHERE dob = GETDATE() LIMIT 5",
        "SELECT FirstName FROM Patients WHERE dob = date('now') LIMIT 5",
    ]
    cause = RuntimeError("no such function: GETDATE for patient 'Jane Doe' id=998877")
    db_err = DatabaseError("Database query execution failed.")
    db_err.__cause__ = cause
    orchestrator_mocks["query_executor"].execute.side_effect = [
        db_err,
        QueryResult(
            columns=["FirstName"],
            rows=[{"FirstName": "Jane"}],
            row_count=1,
            execution_time=0.02,
        ),
    ]

    orch = RAGOrchestrator(**orchestrator_mocks, validator=validator)
    result = orch.process_query("Show patients today")

    assert result["status"] == "success"
    assert (
        result["generated_sql"]
        == "SELECT FirstName FROM Patients WHERE dob = date('now') LIMIT 5"
    )
    assert orchestrator_mocks["query_executor"].execute.call_count == 2
    assert orchestrator_mocks["llm_client"].generate.call_count == 2
    repair_prompt = orchestrator_mocks["llm_client"].generate.call_args_list[1].args[0]
    assert "GETDATE()" in repair_prompt
    assert "date('now')" in repair_prompt
    assert "<REDACTED>" in repair_prompt
    assert "<NUM>" in repair_prompt
    assert "Jane Doe" not in repair_prompt
    assert "998877" not in repair_prompt


def test_execute_sql_repair_must_pass_sql_validator_before_reexecution(
    orchestrator_mocks,
):
    """Repaired SQL failing SQLValidator is never executed and consumes retry budget."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [
            SchemaElement(name="Patients", type="table"),
            SchemaElement(
                name="Patients.FirstName",
                type="column",
                metadata={"table": "Patients", "dtype": "TEXT"},
            ),
            SchemaElement(
                name="Patients.dob",
                type="column",
                metadata={"table": "Patients", "dtype": "TEXT"},
            ),
        ],
        dialect="sqlite",
    )
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="DROP TABLE Patients", model="sqlcoder:7b"),
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 10", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT FirstName FROM Patients LIMIT 5",
        "DROP TABLE Patients",
        "SELECT FirstName FROM Patients LIMIT 10",
    ]
    orchestrator_mocks["query_executor"].execute.side_effect = [
        DatabaseError("syntax error"),
        QueryResult(
            columns=["FirstName"],
            rows=[{"FirstName": "Alice"}],
            row_count=1,
            execution_time=0.01,
        ),
    ]

    orch = RAGOrchestrator(
        **orchestrator_mocks, validator=validator, max_execution_retries=3
    )
    result = orch.process_query("Show names")

    assert result["status"] == "success"
    assert orchestrator_mocks["query_executor"].execute.call_count == 2
    executed_queries = [
        c.args[0] for c in orchestrator_mocks["query_executor"].execute.call_args_list
    ]
    assert "DROP TABLE Patients" not in executed_queries


def test_execute_sql_repair_validation_exhausted_hides_generated_sql(
    orchestrator_mocks,
):
    """Exhausting retries on invalid repair SQL removes generated_sql and fails closed."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT * FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="DROP TABLE Patients", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT * FROM Patients LIMIT 5",
        "DROP TABLE Patients",
    ]
    orchestrator_mocks["query_executor"].execute.side_effect = DatabaseError("DB Error")

    orch = RAGOrchestrator(
        **orchestrator_mocks, validator=validator, max_execution_retries=2
    )
    result = orch.process_query("Show patients")

    assert result["status"] == "error"
    assert "Security Violation" in result["error"]
    assert "generated_sql" not in result
    assert orchestrator_mocks["query_executor"].execute.call_count == 1


def test_execute_sql_exhausts_max_execution_retries(orchestrator_mocks):
    """Persistent DatabaseError stops after max_execution_retries attempts."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT * FROM Patients LIMIT 5", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "SELECT * FROM Patients LIMIT 5"
    orchestrator_mocks["query_executor"].execute.side_effect = DatabaseError("DB Error")

    orch = RAGOrchestrator(
        **orchestrator_mocks, validator=validator, max_execution_retries=3
    )
    result = orch.process_query("Show patients")

    assert result["status"] == "error"
    assert "DB Error" in result["error"]
    assert orchestrator_mocks["query_executor"].execute.call_count == 3
    # 1 initial SQL generation + 2 repair generations
    assert orchestrator_mocks["llm_client"].generate.call_count == 3


def test_execute_sql_repair_stops_on_llm_generation_error(orchestrator_mocks):
    """LLMGenerationError during execution repair exits cleanly without amplification."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT * FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMGenerationError("Ollama down"),
    ]
    orchestrator_mocks["sql_parser"].parse.return_value = "SELECT * FROM Patients LIMIT 5"
    orchestrator_mocks["query_executor"].execute.side_effect = DatabaseError("DB Error")

    orch = RAGOrchestrator(**orchestrator_mocks, validator=validator)
    result = orch.process_query("Show patients")

    assert result["status"] == "error"
    assert "Generation failed" in result["error"]
    assert orchestrator_mocks["llm_client"].generate.call_count == 2


def test_execute_sql_repair_handles_no_sql(orchestrator_mocks):
    """NO_SQL returned by execution repair terminates cleanly with no_sql_generated."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT * FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="NO_SQL", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT * FROM Patients LIMIT 5",
        "NO_SQL",
    ]
    orchestrator_mocks["query_executor"].execute.side_effect = DatabaseError("DB Error")

    orch = RAGOrchestrator(**orchestrator_mocks, validator=validator)
    result = orch.process_query("Show patients")

    assert result["status"] == "no_sql_generated"
    assert result["data"] is None
    assert result["generated_sql"] == "NO_SQL"


# =============================================================================
# M3 TDD Tests: R5 use_chat / chat_model & MagicMock Safety
# =============================================================================


def test_use_chat_true_routes_sql_generation_and_repair_to_chat(orchestrator_mocks):
    """When config.use_chat is True, SQL generation and execution repair use chat()."""
    llm_client = MagicMock(spec=OllamaClient)
    llm_client.config = LLMConfig(
        model_name="sqlcoder:7b",
        chat_model="qwen2.5-coder",
        use_chat=True,
        local_only=True,
    )
    llm_client.chat.side_effect = [
        LLMResponse(content="SELECT * FROM Patients LIMIT 5", model="qwen2.5-coder"),
        LLMResponse(content="SELECT * FROM Patients LIMIT 3", model="qwen2.5-coder"),
        LLMResponse(content="Found 1 patient.", model="qwen2.5-coder"),
    ]
    orchestrator_mocks["llm_client"] = llm_client
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT * FROM Patients LIMIT 5",
        "SELECT * FROM Patients LIMIT 3",
    ]
    orchestrator_mocks["query_executor"].execute.side_effect = [
        DatabaseError("syntax error"),
        QueryResult(
            columns=["id"], rows=[{"id": 1}], row_count=1, execution_time=0.01
        ),
    ]

    orch = RAGOrchestrator(**orchestrator_mocks, validator=validator)
    result = orch.process_query("Show patients")

    assert result["status"] == "success"
    assert result["answer"] == "Found 1 patient."
    llm_client.generate.assert_not_called()
    assert llm_client.chat.call_count == 3
    for call in llm_client.chat.call_args_list:
        assert call.kwargs["model"] == "qwen2.5-coder"


def test_magicmock_llm_client_stays_on_generate_for_sql(orchestrator_mocks):
    """Unconfigured MagicMock llm_client keeps SQL generation & repair on generate()."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT * FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="SELECT * FROM Patients LIMIT 3", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT * FROM Patients LIMIT 5",
        "SELECT * FROM Patients LIMIT 3",
    ]
    orchestrator_mocks["query_executor"].execute.side_effect = [
        DatabaseError("DB Error"),
        QueryResult(
            columns=["id"], rows=[{"id": 1}], row_count=1, execution_time=0.01
        ),
    ]

    orch = RAGOrchestrator(**orchestrator_mocks, validator=validator)
    result = orch.process_query("Show patients")

    assert result["status"] == "success"
    assert orchestrator_mocks["llm_client"].generate.call_count == 2


# =============================================================================
# M3 TDD Tests: R6 Scoped TTL Result Cache
# =============================================================================


def test_query_cache_hits_for_same_user_role_and_isolates_scopes(
    orchestrator_mocks,
):
    """QueryResultCache hits for same scope + normalized SQL and isolates users/roles."""
    cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=32)
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="select * from Patients limit 5", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "select   *  from Patients limit 5;",
        "SELECT * FROM Patients LIMIT 5",
        "SELECT * FROM Patients LIMIT 5",
        "SELECT * FROM Patients LIMIT 5",
    ]
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["id"], rows=[{"id": 1}], row_count=1, execution_time=0.02
    )

    orch = RAGOrchestrator(
        **orchestrator_mocks, validator=validator, query_cache=cache, synthesize_answers=False
    )

    r1 = orch.process_query("Show patients", user_id="alice", role="clinician")
    r2 = orch.process_query("Show patients", user_id="alice", role="clinician")
    r3 = orch.process_query("Show patients", user_id="bob", role="clinician")
    r4 = orch.process_query("Show patients", user_id="alice", role="admin")

    assert r1["cached"] is False
    assert r2["cached"] is True
    assert r3["cached"] is False
    assert r4["cached"] is False
    assert orchestrator_mocks["query_executor"].execute.call_count == 3


def test_query_cache_bypass_cache_skips_read_and_write(orchestrator_mocks):
    """bypass_cache=True skips reading from and writing to QueryResultCache."""
    cache = QueryResultCache(enabled=True, ttl_seconds=300.0, max_entries=32)
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [SchemaElement(name="Patients", type="table")], dialect="sqlite"
    )
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT * FROM Patients LIMIT 5", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = "SELECT * FROM Patients LIMIT 5"
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["id"], rows=[{"id": 1}], row_count=1, execution_time=0.02
    )

    orch = RAGOrchestrator(
        **orchestrator_mocks, validator=validator, query_cache=cache, synthesize_answers=False
    )

    r1 = orch.process_query(
        "Live query", user_id="alice", role="clinician", bypass_cache=True
    )
    assert r1["cached"] is False
    assert cache.size() == 0

    r2 = orch.process_query(
        "Cached query", user_id="alice", role="clinician", bypass_cache=False
    )
    assert r2["cached"] is False
    assert cache.size() == 1

    r3 = orch.process_query(
        "Live query again", user_id="alice", role="clinician", bypass_cache=True
    )
    assert r3["cached"] is False
    assert orchestrator_mocks["query_executor"].execute.call_count == 3


# =============================================================================
# M3 TDD Tests: R1 Answer Synthesis, Summary Stats & Streaming
# =============================================================================


def test_compute_summary_stats_scalar_and_numeric():
    """compute_summary_stats calculates scalar_value and numeric column stats."""
    scalar_stats = RAGOrchestrator.compute_summary_stats(
        {"columns": ["total"], "rows": [{"total": 42}], "row_count": 1, "truncated": False}
    )
    assert scalar_stats["row_count"] == 1
    assert scalar_stats["column_count"] == 1
    assert scalar_stats["scalar_value"] == 42
    assert scalar_stats["numeric_stats"]["total"] == {
        "count": 1,
        "min": 42,
        "max": 42,
        "mean": 42.0,
        "sum": 42,
    }

    multi_stats = RAGOrchestrator.compute_summary_stats(
        {
            "columns": ["name", "age", "active"],
            "rows": [
                {"name": "A", "age": 20, "active": True},
                {"name": "B", "age": 40, "active": False},
            ],
            "row_count": 2,
            "truncated": True,
        }
    )
    assert multi_stats["row_count"] == 2
    assert multi_stats["truncated"] is True
    assert "scalar_value" not in multi_stats
    assert multi_stats["numeric_stats"]["age"]["mean"] == 30.0
    assert "active" not in multi_stats["numeric_stats"]


def test_synthesize_answer_bounds_rows_and_chars_and_uses_local_chat(
    orchestrator_mocks,
):
    """synthesize_answer bounds rows/chars sent to local chat and populates answer."""
    llm_client = MagicMock(spec=OllamaClient)
    llm_client.config = LLMConfig(
        model_name="sqlcoder:7b", chat_model="qwen2.5-coder", local_only=True
    )
    llm_client.chat.return_value = LLMResponse(
        content="There are 10 matching patient records.", model="qwen2.5-coder"
    )
    orchestrator_mocks["llm_client"] = llm_client
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")

    orch = RAGOrchestrator(
        **orchestrator_mocks,
        validator=MagicMock(),
        max_summary_rows=2,
        max_summary_chars=250,
    )
    rows = [{"id": i, "notes": "Z" * 100} for i in range(10)]
    data = {"columns": ["id", "notes"], "rows": rows, "row_count": 10, "truncated": False}

    answer = orch.synthesize_answer("How many patients?", "SELECT id, notes FROM p", data)

    assert answer == "There are 10 matching patient records."
    sent_messages = llm_client.chat.call_args.args[0]
    user_msg = sent_messages[-1]["content"]
    assert len(user_msg) < 900
    assert "id': 9" not in user_msg and '"id": 9' not in user_msg


def test_synthesize_answer_and_stream_propagate_configuration_error(
    orchestrator_mocks,
):
    """ConfigurationError (e.g. local_only=True violation) must propagate immediately."""
    llm_client = MagicMock(spec=OllamaClient)
    llm_client.config = LLMConfig(model_name="sqlcoder:7b", local_only=True)
    llm_client.chat.side_effect = ConfigurationError(
        "Cloud model ':cloud' forbidden when local_only=True"
    )
    orchestrator_mocks["llm_client"] = llm_client
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")

    orch = RAGOrchestrator(**orchestrator_mocks, validator=MagicMock())
    data = {"columns": ["c"], "rows": [{"c": 1}], "row_count": 1, "truncated": False}

    with pytest.raises(ConfigurationError):
        orch.synthesize_answer("Count?", "SELECT 1", data)

    with pytest.raises(ConfigurationError):
        orch.stream_answer("Count?", "SELECT 1", data)


def test_synthesize_answer_falls_back_deterministically_on_llm_error(
    orchestrator_mocks,
):
    """LLMGenerationError during synthesis returns deterministic summary."""
    llm_client = MagicMock(spec=OllamaClient)
    llm_client.config = LLMConfig(model_name="sqlcoder:7b", local_only=True)
    llm_client.chat.side_effect = LLMGenerationError("Ollama timeout")
    orchestrator_mocks["llm_client"] = llm_client
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")

    orch = RAGOrchestrator(**orchestrator_mocks, validator=MagicMock())
    data = {"columns": ["cnt"], "rows": [{"cnt": 7}], "row_count": 1, "truncated": False}

    answer = orch.synthesize_answer("How many?", "SELECT COUNT(*) AS cnt FROM p", data)

    assert "7" in answer
    assert "cnt" in answer


def test_stream_answer_handles_normal_pre_error_and_mid_stream_error(
    orchestrator_mocks,
):
    """stream_answer yields chunks, falls back on pre-chunk error, stops on mid-stream error."""
    llm_client = MagicMock(spec=OllamaClient)
    llm_client.config = LLMConfig(
        model_name="sqlcoder:7b", chat_model="qwen2.5-coder", local_only=True
    )
    orchestrator_mocks["llm_client"] = llm_client
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orch = RAGOrchestrator(**orchestrator_mocks, validator=MagicMock())
    data = {"columns": ["cnt"], "rows": [{"cnt": 5}], "row_count": 1, "truncated": False}

    # 1. Normal stream
    llm_client.chat.return_value = iter(["There are ", "5 records."])
    chunks = list(orch.stream_answer("Count?", "SELECT 5", data))
    assert chunks == ["There are ", "5 records."]
    assert llm_client.chat.call_args.kwargs["stream"] is True

    # 2. Pre-first-chunk LLMGenerationError -> deterministic fallback
    def _fail_immediately():
        raise LLMGenerationError("stream start failed")
        yield ""  # pragma: no cover

    llm_client.chat.return_value = _fail_immediately()
    pre_err_chunks = list(orch.stream_answer("Count?", "SELECT 5", data))
    assert len(pre_err_chunks) == 1
    assert "5" in pre_err_chunks[0]

    # 3. Mid-stream LLMGenerationError -> stop cleanly without appending fallback
    def _fail_mid_stream():
        yield "Partial answer"
        raise LLMGenerationError("connection dropped")

    llm_client.chat.return_value = _fail_mid_stream()
    mid_err_chunks = list(orch.stream_answer("Count?", "SELECT 5", data))
    assert mid_err_chunks == ["Partial answer"]


# =============================================================================
# M3 TDD Tests: Log Hygiene
# =============================================================================


def test_orchestrator_logs_never_leak_db_errors_sql_or_phi(
    orchestrator_mocks, caplog
):
    """INFO/WARNING/ERROR/DEBUG logs must never leak DB internals, SQL, or PHI."""
    orchestrator_mocks["prompt_builder"] = PromptBuilder(dialect="SQLite")
    orchestrator_mocks["retriever"].retrieve.return_value = []
    orchestrator_mocks["retriever"].format_context.return_value = ""
    validator = SQLValidator(
        [
            SchemaElement(name="Patients", type="table"),
            SchemaElement(
                name="Patients.FirstName",
                type="column",
                metadata={"table": "Patients", "dtype": "TEXT"},
            ),
            SchemaElement(
                name="Patients.dob",
                type="column",
                metadata={"table": "Patients", "dtype": "TEXT"},
            ),
        ],
        dialect="sqlite",
    )
    orchestrator_mocks["llm_client"].generate.side_effect = [
        LLMResponse(content="SELECT BadPHI_Col FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 5", model="sqlcoder:7b"),
        LLMResponse(content="SELECT FirstName FROM Patients LIMIT 5", model="sqlcoder:7b"),
    ]
    orchestrator_mocks["sql_parser"].parse.side_effect = [
        "SELECT BadPHI_Col FROM Patients LIMIT 5",
        "SELECT FirstName FROM Patients LIMIT 5",
        "SELECT FirstName FROM Patients LIMIT 5",
    ]
    cause = RuntimeError(
        "ODBC Driver 17 pwd=TopSecret99 patient='Alice Wonderland' SSN=123456789"
    )
    db_err = DatabaseError("Database query execution failed.")
    db_err.__cause__ = cause
    orchestrator_mocks["query_executor"].execute.side_effect = db_err

    orch = RAGOrchestrator(
        **orchestrator_mocks, validator=validator, max_execution_retries=2
    )
    with caplog.at_level(logging.DEBUG, logger="src.core.orchestrator"):
        orch.process_query("Show patient names")

    combined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    for forbidden in (
        "TopSecret99",
        "Alice Wonderland",
        "123456789",
        "ODBC Driver 17",
        "BadPHI_Col",
        "SELECT FirstName FROM Patients",
    ):
        assert forbidden not in combined_logs


# =============================================================================
# Schema / Metadata Discovery TDD Tests
# =============================================================================


def _build_metadata_orchestrator(
    orchestrator_mocks,
    db_name: str = "demo.db",
    db_type: str = "sqlite",
    validator_schema=None,
):
    """Helper to construct an orchestrator with realistic schema metadata."""
    full_schema = [
        SchemaElement(name="Patients", type="table"),
        SchemaElement(
            name="Patients.PatientID",
            type="column",
            metadata={"table": "Patients", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Patients.FirstName",
            type="column",
            metadata={"table": "Patients", "dtype": "TEXT"},
        ),
        SchemaElement(name="Visits", type="table"),
        SchemaElement(
            name="Visits.VisitID",
            type="column",
            metadata={"table": "Visits", "dtype": "INTEGER"},
        ),
        SchemaElement(
            name="Visits.Diagnosis",
            type="column",
            metadata={"table": "Visits", "dtype": "TEXT"},
        ),
        SchemaElement(name="ActiveVisitsView", type="view"),
        SchemaElement(
            name="ActiveVisitsView.VisitID",
            type="column",
            metadata={"table": "ActiveVisitsView", "dtype": "INTEGER"},
        ),
    ]
    schema_loader = MagicMock(spec=SchemaLoader)
    schema_loader.load_schema.return_value = full_schema

    orchestrator_mocks["prompt_builder"] = PromptBuilder(
        dialect="SQLite" if db_type == "sqlite" else "T-SQL"
    )
    orchestrator_mocks["query_executor"].pool.config = DatabaseConfig(
        database=db_name,
        type=db_type,
        host="internal.db.local" if db_type != "sqlite" else "",
        username="readonly_svc" if db_type != "sqlite" else "",
        password="SuperSecretPassword" if db_type != "sqlite" else "",
    )
    val_elements = full_schema if validator_schema is None else validator_schema
    validator = SQLValidator(
        val_elements,
        dialect="sqlite" if db_type == "sqlite" else "tsql",
    )
    orch = RAGOrchestrator(
        **orchestrator_mocks,
        validator=validator,
        schema_loader=schema_loader,
    )
    return orch, schema_loader


@pytest.mark.parametrize(
    "question",
    [
        "what database tables are available?",
        "What tables are available?",
        "list tables",
        "show all tables",
        "which tables can I query?",
        "what tables and views exist?",
        "how many tables are in the database?",
        "what databases and tables are available?",
        "please tell me what database tables are available?",
    ],
)
def test_schema_discovery_tables_answers_without_llm_or_sql(
    orchestrator_mocks, question
):
    """Table discovery questions return available tables/views directly without LLM."""
    orch, _ = _build_metadata_orchestrator(orchestrator_mocks)

    result = orch.process_query(question)

    assert result["status"] == "success"
    assert result["generated_sql"] is None
    assert result["metadata_response"] is True
    assert result["data"]["row_count"] == 3
    names = [row["name"] for row in result["data"]["rows"]]
    assert names == ["Patients", "Visits", "ActiveVisitsView"]
    assert "demo.db" in result["answer"]
    assert "Patients" in result["answer"]
    assert "Visits" in result["answer"]
    assert "ActiveVisitsView" in result["answer"]
    assert any(s["name"] == "schema_inspection" for s in result["steps"])
    orchestrator_mocks["llm_client"].generate.assert_not_called()
    orchestrator_mocks["llm_client"].chat.assert_not_called()
    orchestrator_mocks["query_executor"].execute.assert_not_called()


@pytest.mark.parametrize(
    "question",
    [
        "what databases are available?",
        "which database am I connected to?",
        "show databases",
        "what is the current database?",
    ],
)
def test_schema_discovery_databases_sanitizes_path_and_credentials(
    orchestrator_mocks, question
):
    """Database discovery returns safe database basename without leaking host/path/secrets."""
    orch, _ = _build_metadata_orchestrator(
        orchestrator_mocks,
        db_name=r"C:\Users\private_user\secret_dir\demo.db",
        db_type="sqlite",
    )

    result = orch.process_query(question)

    assert result["status"] == "success"
    assert result["generated_sql"] is None
    assert result["metadata_response"] is True
    assert result["data"]["row_count"] == 1
    row = result["data"]["rows"][0]
    assert row["database"] == "demo.db"
    assert row["type"] == "SQLite"
    assert row["table_count"] == 2
    assert row["view_count"] == 1
    assert "demo.db" in result["answer"]
    assert "private_user" not in result["answer"]
    assert "secret_dir" not in result["answer"]
    assert "private_user" not in str(result["data"])
    orchestrator_mocks["llm_client"].generate.assert_not_called()


def test_schema_discovery_full_schema_overview(orchestrator_mocks):
    """Schema overview questions return table and column metadata."""
    orch, _ = _build_metadata_orchestrator(orchestrator_mocks)

    result = orch.process_query("show database schema")

    assert result["status"] == "success"
    assert result["generated_sql"] is None
    assert result["metadata_response"] is True
    assert result["data"]["columns"] == [
        "database",
        "table",
        "object_type",
        "column",
        "data_type",
    ]
    assert result["data"]["row_count"] == 5
    assert "Patients" in result["answer"]
    assert "Visits" in result["answer"]
    orchestrator_mocks["llm_client"].generate.assert_not_called()


@pytest.mark.parametrize(
    "question",
    [
        "what columns are in Visits?",
        "show columns for the Visits table",
        "what fields does Visits have?",
        "describe table Visits",
        "describe visits",
    ],
)
def test_schema_discovery_table_columns(orchestrator_mocks, question):
    """Single-table column discovery returns exact columns and types."""
    orch, _ = _build_metadata_orchestrator(orchestrator_mocks)

    result = orch.process_query(question)

    assert result["status"] == "success"
    assert result["generated_sql"] is None
    assert result["metadata_response"] is True
    assert result["data"]["columns"] == ["table", "column", "data_type"]
    col_names = [r["column"] for r in result["data"]["rows"]]
    assert col_names == ["VisitID", "Diagnosis"]
    assert "Visits" in result["answer"]
    assert "VisitID" in result["answer"]
    assert "Diagnosis" in result["answer"]
    orchestrator_mocks["llm_client"].generate.assert_not_called()


def test_schema_discovery_enforces_validator_allowlist(orchestrator_mocks):
    """Metadata discovery must NEVER expose tables excluded from validator allowlist."""
    restricted_schema = [
        SchemaElement(name="Patients", type="table"),
        SchemaElement(
            name="Patients.PatientID",
            type="column",
            metadata={"table": "Patients", "dtype": "INTEGER"},
        ),
    ]
    orch, _ = _build_metadata_orchestrator(
        orchestrator_mocks,
        validator_schema=restricted_schema,
    )

    tables_res = orch.process_query("what database tables are available?")
    assert tables_res["status"] == "success"
    assert [r["name"] for r in tables_res["data"]["rows"]] == ["Patients"]
    assert "Visits" not in tables_res["answer"]
    assert "ActiveVisitsView" not in tables_res["answer"]
    assert "FirstName" not in str(tables_res["data"])

    # Asking directly about a disallowed table does not confirm existence or expose columns
    col_res = orch.process_query("what columns are in Visits?")
    assert col_res["status"] == "success"
    assert "not available" in col_res["answer"].lower()
    assert "Diagnosis" not in col_res["answer"]
    assert "Patients" in col_res["answer"]
    orchestrator_mocks["llm_client"].generate.assert_not_called()


def test_schema_discovery_bypass_cache_forces_schema_refresh(orchestrator_mocks):
    """bypass_cache=True triggers schema_loader.load_schema(force_refresh=True)."""
    orch, schema_loader = _build_metadata_orchestrator(orchestrator_mocks)

    result = orch.process_query(
        "what database tables are available?", bypass_cache=True
    )

    assert result["status"] == "success"
    schema_loader.load_schema.assert_called_once_with(force_refresh=True)


@pytest.mark.parametrize(
    "data_question",
    [
        "count inpatient visits by payer grou and year",
        "how many rows are in Visits?",
        "show all patients from Patients",
        "what diagnoses are available in Visits?",
        "describe inpatient visits",
        "what tables are available? DROP TABLE Patients",
        "list all visits where Diagnosis = 'Flu'",
    ],
)
def test_schema_discovery_does_not_intercept_data_or_injection_queries(
    orchestrator_mocks, data_question
):
    """Normal data queries and injection payloads must still go through SQL pipeline."""
    orch, _ = _build_metadata_orchestrator(orchestrator_mocks)
    orchestrator_mocks["llm_client"].generate.return_value = LLMResponse(
        content="SELECT VisitID FROM Visits LIMIT 5", model="sqlcoder:7b"
    )
    orchestrator_mocks["sql_parser"].parse.return_value = (
        "SELECT VisitID FROM Visits LIMIT 5"
    )
    orchestrator_mocks["query_executor"].execute.return_value = QueryResult(
        columns=["VisitID"],
        rows=[{"VisitID": 1}],
        row_count=1,
        execution_time=0.01,
    )

    result = orch.process_query(data_question, synthesize=False)

    assert result.get("metadata_response") is not True
    assert orchestrator_mocks["llm_client"].generate.call_count == 1


