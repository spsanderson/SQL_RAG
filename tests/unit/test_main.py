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
