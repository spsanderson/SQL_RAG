"""
Unit tests for src/main.py.
"""
from unittest.mock import MagicMock, patch

import pytest

from src.core.config import AppConfig, SecurityConfig
from src.core.exceptions import ConfigurationError, DatabaseError
from src.database.models import DatabaseConfig
from src.llm.models import LLMConfig
from src.main import main
from src.rag.models import RAGConfig


def _make_app_config(db_type: str = "sqlite", logging_cfg=None) -> AppConfig:
    return AppConfig(
        database=DatabaseConfig(
            host="localhost",
            port=1433,
            database="demo.db",
            username="readonly_user",
            password="pw" if db_type != "sqlite" else "",
            type=db_type,
        ),
        llm=LLMConfig(model_name="sqlcoder:7b"),
        rag=RAGConfig(),
        logging=logging_cfg if logging_cfg is not None else {},
        security=SecurityConfig(),
    )


@patch("src.main.load_dotenv")
@patch("src.main.configure_logging")
@patch("src.main.setup_logging")
@patch("src.main.load_config")
@patch("src.main.ConnectionPool")
@patch("src.main.QueryExecutor")
@patch("src.main.OllamaClient")
@patch("src.main.PromptBuilder")
@patch("src.main.SQLParser")
@patch("src.main.EmbeddingService")
@patch("src.main.VectorStore")
@patch("src.main.ContextRetriever")
@patch("src.main.RAGOrchestrator")
@patch("builtins.input")
@patch("builtins.print")
def test_main(
    mock_print,
    mock_input,
    mock_orchestrator,
    mock_retriever,
    mock_vector_store,
    mock_embedding,
    mock_parser,
    mock_prompt,
    mock_ollama,
    mock_executor,
    mock_pool,
    mock_load_config,
    mock_setup_logging,
    mock_configure_logging,
    mock_load_dotenv,
):
    """Test main function with successful query processing and history tracking."""
    mock_load_config.return_value = _make_app_config(
        db_type="SQLite",
        logging_cfg={"version": 1},
    )
    mock_input.side_effect = ["  test query  ", "follow up", "  exit  "]

    mock_orchestrator_instance = mock_orchestrator.return_value
    mock_orchestrator_instance.process_query.side_effect = [
        {
            "status": "success",
            "data": {"row_count": 1, "columns": ["id"], "rows": [{"id": 1}]},
            "generated_sql": "SELECT 1 LIMIT 10",
            "steps": [{"name": "test", "duration": 0.1}],
        },
        {
            "status": "no_sql_generated",
            "data": None,
            "generated_sql": "NO_SQL",
            "steps": [{"name": "test", "duration": 0.1}],
        },
    ]

    main()

    mock_load_dotenv.assert_called_once()
    mock_load_config.assert_called_once()
    mock_configure_logging.assert_called_once_with({"version": 1})
    mock_prompt.assert_called_once_with(dialect="SQLite")
    mock_orchestrator.assert_called_once()

    # First call has empty history; second call carries turn 1 + SQL in history
    first_call, second_call = mock_orchestrator_instance.process_query.call_args_list
    assert first_call.args == ("test query",)
    assert first_call.kwargs == {"history": []}
    assert second_call.args == ("follow up",)
    assert len(second_call.kwargs["history"]) == 2
    assert "SELECT 1 LIMIT 10" in second_call.kwargs["history"][1]["content"]

    # Connection pool disposed cleanly
    mock_pool.return_value.dispose.assert_called_once()


@patch("src.main.load_dotenv")
@patch("src.main.setup_logging")
@patch("src.main.load_config")
@patch("builtins.print")
def test_main_config_error_exits_nonzero(
    mock_print, mock_load_config, mock_setup_logging, mock_load_dotenv
):
    """Configuration errors exit with non-zero status."""
    mock_load_config.side_effect = ConfigurationError("Config Error")

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    mock_print.assert_any_call("Startup failed: Config Error")


@patch("src.main.load_dotenv")
@patch("src.main.setup_logging")
@patch("src.main.load_config")
@patch("src.main.ConnectionPool")
@patch("src.main.QueryExecutor")
@patch("src.main.OllamaClient")
@patch("builtins.print")
def test_main_service_init_error_disposes_pool_and_exits(
    mock_print,
    mock_ollama,
    mock_executor,
    mock_pool,
    mock_load_config,
    mock_setup_logging,
    mock_load_dotenv,
):
    """Startup errors during service initialization dispose pool and exit(1)."""
    mock_load_config.return_value = _make_app_config(db_type="sqlserver")
    mock_ollama.ensure_service_running.side_effect = DatabaseError("Init failed")

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    mock_pool.return_value.dispose.assert_called_once()


@patch("src.main.load_dotenv")
@patch("src.main.setup_logging")
@patch("src.main.load_config")
@patch("src.main.ConnectionPool")
@patch("src.main.QueryExecutor")
@patch("src.main.OllamaClient")
@patch("src.main.PromptBuilder")
@patch("src.main.SQLParser")
@patch("src.main.EmbeddingService")
@patch("src.main.VectorStore")
@patch("src.main.ContextRetriever")
@patch("src.main.RAGOrchestrator")
@patch("builtins.input")
@patch("builtins.print")
def test_main_handles_eof_cleanly(
    mock_print,
    mock_input,
    mock_orchestrator,
    mock_retriever,
    mock_vector_store,
    mock_embedding,
    mock_parser,
    mock_prompt,
    mock_ollama,
    mock_executor,
    mock_pool,
    mock_load_config,
    mock_setup_logging,
    mock_load_dotenv,
):
    """Piped stdin EOF exits loop cleanly instead of spinning infinitely."""
    mock_load_config.return_value = _make_app_config(db_type="sqlserver")
    mock_input.side_effect = EOFError()

    main()

    mock_prompt.assert_called_once_with(dialect="T-SQL")
    mock_orchestrator.return_value.process_query.assert_not_called()
    mock_pool.return_value.dispose.assert_called_once()


def test_main_does_not_import_streamlit():
    """CLI entry point src/main.py must not import streamlit."""
    import ast
    from pathlib import Path

    src_path = Path(__file__).resolve().parents[2] / "src" / "main.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert "streamlit" not in imported


@patch("src.main.load_dotenv")
@patch("src.main.configure_logging")
@patch("src.main.setup_logging")
@patch("src.main.load_config")
@patch("src.main.ConnectionPool")
@patch("src.main.QueryExecutor")
@patch("src.main.SchemaLoader")
@patch("src.main.QueryResultCache")
@patch("src.main.OllamaClient")
@patch("src.main.PromptBuilder")
@patch("src.main.SQLParser")
@patch("src.main.EmbeddingService")
@patch("src.main.VectorStore")
@patch("src.main.ContextRetriever")
@patch("src.main.RAGOrchestrator")
@patch("builtins.input")
@patch("builtins.print")
def test_main_wires_schema_loader_cache_prints_answer_and_live_prefix(
    mock_print,
    mock_input,
    mock_orchestrator,
    mock_retriever,
    mock_vector_store,
    mock_embedding,
    mock_parser,
    mock_prompt,
    mock_ollama,
    mock_cache_cls,
    mock_schema_loader_cls,
    mock_executor,
    mock_pool,
    mock_load_config,
    mock_setup_logging,
    mock_configure_logging,
    mock_load_dotenv,
):
    """main() wires SchemaLoader & QueryResultCache, prints NL answer, and supports /live prefix."""
    app_cfg = _make_app_config(db_type="sqlite")
    app_cfg.database.schema_cache_enabled = True
    app_cfg.database.schema_cache_ttl = 600.0
    app_cfg.cache.enabled = True
    app_cfg.cache.ttl_seconds = 90.0
    app_cfg.cache.max_entries = 32
    mock_load_config.return_value = app_cfg

    mock_input.side_effect = ["how many patients?", "/live how many patients?", "exit"]
    mock_orch_inst = mock_orchestrator.return_value
    mock_orch_inst.process_query.side_effect = [
        {
            "status": "success",
            "answer": "There are 10 patients in total.",
            "data": {"row_count": 1, "columns": ["cnt"], "rows": [{"cnt": 10}]},
            "generated_sql": "SELECT COUNT(*) AS cnt FROM Patients LIMIT 10",
            "cached": False,
            "steps": [{"name": "execution", "duration": 0.05}],
        },
        {
            "status": "success",
            "data": {"row_count": 1, "columns": ["cnt"], "rows": [{"cnt": 11}]},
            "generated_sql": "SELECT COUNT(*) AS cnt FROM Patients LIMIT 10",
            "cached": False,
            "steps": [{"name": "execution", "duration": 0.05}],
        },
    ]

    main()

    mock_schema_loader_cls.assert_called_once_with(
        mock_pool.return_value, cache_ttl=600.0
    )
    mock_cache_cls.assert_called_once_with(
        enabled=True, ttl_seconds=90.0, max_entries=32
    )
    orch_kwargs = mock_orchestrator.call_args.kwargs
    assert orch_kwargs["schema_loader"] is mock_schema_loader_cls.return_value
    assert orch_kwargs["query_cache"] is mock_cache_cls.return_value

    first_call, second_call = mock_orch_inst.process_query.call_args_list
    assert first_call.args == ("how many patients?",)
    assert first_call.kwargs == {"history": []}
    assert second_call.args == ("how many patients?",)
    assert second_call.kwargs["bypass_cache"] is True
    assert "There are 10 patients in total." in second_call.kwargs["history"][1]["content"]
    assert "SELECT COUNT(*) AS cnt FROM Patients LIMIT 10" in second_call.kwargs["history"][1]["content"]

    printed_output = "\n".join(
        " ".join(str(a) for a in call.args) for call in mock_print.call_args_list
    )
    assert "Answer: There are 10 patients in total." in printed_output
    assert "Row Count: 1" in printed_output


@patch("src.main.load_dotenv")
@patch("src.main.setup_logging")
@patch("src.main.load_config")
@patch("src.main.ConnectionPool")
@patch("src.main.QueryExecutor")
@patch("src.main.OllamaClient")
@patch("src.main.PromptBuilder")
@patch("src.main.SQLParser")
@patch("src.main.EmbeddingService")
@patch("src.main.VectorStore")
@patch("src.main.ContextRetriever")
@patch("src.main.RAGOrchestrator")
@patch("builtins.input")
@patch("builtins.print")
def test_main_sanitizes_query_errors_and_logs(
    mock_print,
    mock_input,
    mock_orchestrator,
    mock_retriever,
    mock_vector_store,
    mock_embedding,
    mock_parser,
    mock_prompt,
    mock_ollama,
    mock_executor,
    mock_pool,
    mock_load_config,
    mock_setup_logging,
    mock_load_dotenv,
    caplog,
):
    """Query-time error results and DatabaseError exceptions hide raw DB/PHI details."""
    mock_load_config.return_value = _make_app_config(db_type="sqlite")
    mock_input.side_effect = ["bad query 1", "bad query 2", "exit"]

    cause = RuntimeError(
        "mssql+pyodbc://sa:SecretPass@10.0.0.99/ClinicalDB: "
        "Invalid column 'SSN' for patient 'John Doe' 554433"
    )
    db_err = DatabaseError("Database query execution failed.")
    db_err.__cause__ = cause

    mock_orch_inst = mock_orchestrator.return_value
    mock_orch_inst.process_query.side_effect = [
        {
            "status": "error",
            "error": (
                "Query execution failed after 3 attempt(s): "
                "pyodbc [42S22] Invalid object 'dbo.Patients' 10.0.0.99"
            ),
            "generated_sql": "SELECT SSN FROM dbo.Patients",
            "steps": [],
        },
        db_err,
    ]

    with caplog.at_level("DEBUG"):
        main()

    printed_output = "\n".join(
        " ".join(str(a) for a in call.args) for call in mock_print.call_args_list
    )
    all_logs = "\n".join(r.getMessage() for r in caplog.records)

    assert "database query error" in printed_output.lower()
    for sensitive in (
        "SecretPass",
        "10.0.0.99",
        "ClinicalDB",
        "SSN",
        "John Doe",
        "554433",
        "pyodbc",
        "dbo.Patients",
        "42S22",
    ):
        assert sensitive not in printed_output
        assert sensitive not in all_logs
    for record in caplog.records:
        assert record.exc_info is None


@patch("src.main.load_dotenv")
@patch("src.main.setup_logging")
@patch("src.main.load_config")
@patch("src.main.ConnectionPool")
@patch("src.main.QueryExecutor")
@patch("src.main.OllamaClient")
@patch("src.main.PromptBuilder")
@patch("src.main.SQLParser")
@patch("src.main.EmbeddingService")
@patch("src.main.VectorStore")
@patch("src.main.ContextRetriever")
@patch("src.main.RAGOrchestrator")
@patch("builtins.input")
@patch("builtins.print")
def test_main_omits_generated_sql_line_for_metadata_response(
    mock_print,
    mock_input,
    mock_orchestrator,
    mock_retriever,
    mock_vector_store,
    mock_embedding,
    mock_parser,
    mock_prompt,
    mock_ollama,
    mock_executor,
    mock_pool,
    mock_load_config,
    mock_setup_logging,
    mock_load_dotenv,
):
    """CLI prints Answer and rows cleanly without 'Generated SQL: None' for metadata answers."""
    mock_load_config.return_value = _make_app_config(db_type="sqlite")
    mock_input.side_effect = ["what database tables are available?", "exit"]
    mock_orchestrator.return_value.process_query.return_value = {
        "status": "success",
        "answer": "Database 'demo.db' (SQLite) has 2 available table(s): Patients, Visits.",
        "data": {
            "row_count": 2,
            "columns": ["database", "name", "type"],
            "rows": [
                {"database": "demo.db", "name": "Patients", "type": "table"},
                {"database": "demo.db", "name": "Visits", "type": "table"},
            ],
        },
        "generated_sql": None,
        "metadata_response": True,
        "steps": [{"name": "schema_inspection", "duration": 0.001}],
    }

    main()

    printed_output = "\n".join(
        " ".join(str(a) for a in call.args) for call in mock_print.call_args_list
    )
    assert "Database 'demo.db' (SQLite) has 2 available table(s): Patients, Visits." in printed_output
    assert "Generated SQL: None" not in printed_output



